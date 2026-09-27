# iims_server/migrations.py
"""数据库迁移清单。

规则（不要破坏）：
- **只在末尾追加**，绝不改写已发布的迁移——线上的库已经跑过旧脚本了；
- 每个迁移的脚本自带 ``BEGIN`` / ``COMMIT`` 与版本登记，因此是原子的
  （``executescript`` 会先提交挂起事务，所以事务必须写在脚本里，不能靠外层包）；
  **但 executescript 出错时不会替你回滚**——失败时由 ``db.migrate`` 显式
  ``ROLLBACK``，两者缺一不可（见 db.py 里的说明）；
- ``applied_at`` 交给 SQLite 的 ``strftime('now')`` 生成，**它是 UTC 且不带时区**
  （SQLite 的定义），而全仓库其它时间戳走 ``models.now_text()`` 的**本地时间 + 时区偏移**。
  即"两套口径"是客观存在的：``applied_at`` 目前**只写不读**（没有任何展示或比较），
  将来要显示它必须显式转成本地时间，别直接和其它时间戳混着比。
"""

from __future__ import annotations

from typing import NamedTuple

__all__ = ["Migration", "MIGRATIONS", "SCHEMA_VERSION"]


class Migration(NamedTuple):
    version: int
    name: str
    script: str


#: 每个迁移都带上它：第一个迁移要建它，之后的迁移重复执行是无害的。
_PRELUDE = """\
CREATE TABLE IF NOT EXISTS schema_version (
  version    INTEGER PRIMARY KEY,
  name       TEXT NOT NULL,
  applied_at TEXT NOT NULL
);
"""


def _wrap(version: int, name: str, body: str) -> str:
    """包上事务与版本登记。``name`` 只允许是代码里的字面量（会被拼进 SQL）。"""
    if "'" in name:
        raise ValueError(f"迁移名不允许包含单引号：{name}")
    return (
        "BEGIN;\n"
        + _PRELUDE
        + body.strip()
        + "\n"
        + "INSERT INTO schema_version(version, name, applied_at) "
        + f"VALUES ({int(version)}, '{name}', strftime('%Y-%m-%dT%H:%M:%S','now'));\n"
        + "COMMIT;\n"
    )


# 0001：身份与授权（S1）
#
# 说明：
# - membership.role_code 用 CHECK 挡住 'superadmin'——超管是 user.is_superadmin
#   这个用户级标志，不是项目角色（否则会推出"只在这个项目里是超管"这种无意义状态）；
# - membership.project_id 故意不加外键：project 表在 S2 才建，而 SQLite 事后无法
#   给已有表补外键（要重建表）；有效性由 DAO + S2 的启动对账保证；
# - session 里多一列 csrf_token：CSRF token 必须与登录态绑定才有意义；
# - user.password_json 整份存 core.auth 的密码记录（salt/hash/iterations），
#   这样桌面端与服务端共用同一份哈希实现，也能随时提升迭代次数。
_M0001_IDENTITY = """
CREATE TABLE IF NOT EXISTS user (
  id                   TEXT PRIMARY KEY,
  username             TEXT NOT NULL UNIQUE,
  display_name         TEXT NOT NULL DEFAULT '',
  password_json        TEXT NOT NULL,
  must_change_password INTEGER NOT NULL DEFAULT 0,
  is_superadmin        INTEGER NOT NULL DEFAULT 0,
  enabled              INTEGER NOT NULL DEFAULT 1,
  failed_attempts      INTEGER NOT NULL DEFAULT 0,
  locked_until         TEXT,
  last_login_at        TEXT,
  created_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS role (
  code        TEXT PRIMARY KEY,
  name        TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  is_builtin  INTEGER NOT NULL DEFAULT 1,
  rank        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS membership (
  user_id    TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
  project_id TEXT NOT NULL,
  role_code  TEXT NOT NULL REFERENCES role(code),
  created_at TEXT NOT NULL,
  PRIMARY KEY (user_id, project_id),
  CHECK (role_code <> 'superadmin')
);

CREATE TABLE IF NOT EXISTS session (
  id          TEXT PRIMARY KEY,
  user_id     TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
  csrf_token  TEXT NOT NULL,
  expires_at  TEXT NOT NULL,
  ip          TEXT NOT NULL DEFAULT '',
  user_agent  TEXT NOT NULL DEFAULT '',
  revoked     INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_session_user ON session(user_id);

CREATE TABLE IF NOT EXISTS audit_log (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  at          TEXT NOT NULL,
  user_id     TEXT,
  action      TEXT NOT NULL,
  object_type TEXT NOT NULL DEFAULT '',
  object_id   TEXT NOT NULL DEFAULT '',
  project_id  TEXT NOT NULL DEFAULT '',
  detail_json TEXT NOT NULL DEFAULT '{}',
  ip          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(at DESC);

CREATE TABLE IF NOT EXISTS app_setting (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

INSERT OR IGNORE INTO role(code, name, description, is_builtin, rank) VALUES
  ('superadmin',    '超级管理员', '全部权限：用户、项目授权与全局设置仅此角色可操作', 1, 30),
  ('project_admin', '项目管理员', '被授权项目内的检查项、调度与飞书通知配置，可触发与停止巡检', 1, 20),
  ('operator',      '巡检执行者', '被授权项目内可触发/停止巡检、查看与下载报告', 1, 10),
  ('viewer',        '只读访客',   '被授权项目内只能查看与下载报告', 1, 0);
"""


# 0002：项目与检查项（S2）
#
# 说明：
# - project.slug 是项目对外的稳定标识（报告目录 / membership.project_id / 审计都用它），
#   所以直接当主键；name 可改、slug 不可改（改名不换目录，规格 §10.1 的历史报告对齐依赖这点）；
# - project.project_id 是 core 的项目身份（uuid4 hex，projects.py:93-104）：配置包导入靠它
#   识别「同一个项目」（bundle_key = project_id or name，classify() 先按 id 再按 name 匹配），
#   不存它会让同一个包导两次变成两个项目。设计文档 §4.1 漏了这一列；
# - 两张检查项表都加 REFERENCES project(slug) ON DELETE CASCADE：新表能加外键就加，
#   删项目时自动清掉检查项。membership 是 S1 的历史表，SQLite 事后补外键要重建表，
#   S2 不重建（有效性由 DAO + 启动对账保证，见 S1 计划 §0.2），
#   tests/test_server_db.py::test_membership_project_id_has_no_foreign_key 会继续钉住这一点；
# - UNIQUE (project_id, name)：桌面端按名字识别检查项（报告分组用「系统名-实例名」），
#   重名会让报告与对账对不上，所以在库层挡住；
# - 默认值一律对齐 core 的磁盘模型：Target.skip_verify 默认 True（core/models.py:58）、
#   Target.expected_status 默认 None（NULL = 期望任意 2xx，checkers.py:288-290）、
#   两边 timeout_seconds 都是 float 5.0。写成 DEFAULT 0 / DEFAULT 200 / DEFAULT 10 会让
#   同一目标在桌面端与服务端行为不同；
# - db_instance.port NOT NULL：DbInstance 构造期必填（db_models.py:38），插入时按
#   config.DB_DEFAULT_PORTS[kind] 取默认；database 必须是 TEXT——Redis 把它当 db index
#   字符串解析（db_checkers.py:120-121），列类型写成 INTEGER 会改变存进去的文本；
# - system 只由 core.models.system_of(name) 推导写入，没有用户输入入口（规格 §4.2）；
#   「未分组」是合法值；
# - password_enc / feishu_webhook_enc 只存密文（AES-256-GCM，AAD 绑定记录与项目，见 Task 4），
#   明文永不落库、永不进日志；空串表示「没有密码 / 没有 webhook」；
# - 末尾两条索引是 S1 遗留（0001 已发布，只能靠新迁移补上）。
_M0002_PROJECTS = """
CREATE TABLE IF NOT EXISTS project (
  slug               TEXT PRIMARY KEY,
  project_id         TEXT NOT NULL UNIQUE,
  name               TEXT NOT NULL,
  customer           TEXT NOT NULL DEFAULT '',
  note               TEXT NOT NULL DEFAULT '',
  enabled            INTEGER NOT NULL DEFAULT 1,
  feishu_webhook_enc TEXT NOT NULL DEFAULT '',
  created_at         TEXT NOT NULL,
  updated_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS http_target (
  id              TEXT PRIMARY KEY,
  project_id      TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
  name            TEXT NOT NULL,
  system          TEXT NOT NULL DEFAULT '',
  url             TEXT NOT NULL,
  expected_status INTEGER,
  timeout_seconds REAL NOT NULL DEFAULT 5.0,
  skip_verify     INTEGER NOT NULL DEFAULT 1,
  enabled         INTEGER NOT NULL DEFAULT 1,
  note            TEXT NOT NULL DEFAULT '',
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  UNIQUE (project_id, name)
);
CREATE INDEX IF NOT EXISTS idx_http_target_project ON http_target(project_id);

CREATE TABLE IF NOT EXISTS db_instance (
  id              TEXT PRIMARY KEY,
  project_id      TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
  name            TEXT NOT NULL,
  system          TEXT NOT NULL DEFAULT '',
  kind            TEXT NOT NULL,
  host            TEXT NOT NULL,
  port            INTEGER NOT NULL,
  username        TEXT NOT NULL DEFAULT '',
  password_enc    TEXT NOT NULL DEFAULT '',
  database        TEXT NOT NULL DEFAULT '',
  timeout_seconds REAL NOT NULL DEFAULT 5.0,
  enabled         INTEGER NOT NULL DEFAULT 1,
  note            TEXT NOT NULL DEFAULT '',
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  UNIQUE (project_id, name)
);
CREATE INDEX IF NOT EXISTS idx_db_instance_project ON db_instance(project_id);

CREATE INDEX IF NOT EXISTS idx_session_expires ON session(expires_at);
CREATE INDEX IF NOT EXISTS idx_membership_project ON membership(project_id);
"""


# 0003：主机监控（S5）
#
# 说明：
# - host_assets：主机资产表（scope = project_id，type/environment/notes 从 hosts.json 导入）；
# - host_metrics：主机指标表（时序存储，支持历史对比和增长率计算）；
# - scope 列 = project_id（与现有表一致，行级可见范围）。
_M0003_MONITORING = """
CREATE TABLE IF NOT EXISTS host_assets (
  scope        TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
  ip           TEXT NOT NULL,
  type         TEXT NOT NULL DEFAULT '未知',
  environment  TEXT NOT NULL DEFAULT '未知',
  notes        TEXT NOT NULL DEFAULT '',
  updated_at   TEXT NOT NULL,
  PRIMARY KEY (scope, ip)
);

CREATE TABLE IF NOT EXISTS host_metrics (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  scope        TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
  ip           TEXT NOT NULL,
  metric       TEXT NOT NULL,
  value        REAL,
  text_value   TEXT,
  collected_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_metrics_scope_ip_time ON host_metrics (scope, ip, collected_at);
"""


# 0004：主机 SSH 凭据（S5 Web 界面落地）
#
# 设计要点：
# - 一条项目一行（PRIMARY KEY = scope），因为同一项目下多数主机用同一套凭据；
# - password_enc / key_path_enc 都是加密串，走 secretstore，与 webhook 共用同一把主密钥；
# - 留 updated_at 以便排查"什么时候改的"。
_M0004_HOST_CREDENTIAL = """
CREATE TABLE IF NOT EXISTS host_credential (
  scope         TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
  username      TEXT NOT NULL DEFAULT 'root',
  password_enc  TEXT NOT NULL DEFAULT '',
  key_path_enc  TEXT NOT NULL DEFAULT '',
  updated_at    TEXT NOT NULL,
  PRIMARY KEY (scope)
);
"""


# 0005：主机启用/停用 + 主机级 SSH 凭据覆盖（S5 后续）
#
# 说明：
# - `ALTER TABLE … ADD COLUMN` 只能加**常量默认值**的列。`DEFAULT 1` 是刻意的：升级前没有
#   "停用"概念，若默认 0，所有既有主机会在升级瞬间集体变"停用"，静默停掉线上巡检；
# - `host_credential_override` 是**新表**，所以能建复合外键指向 `host_assets(scope, ip)`：
#   删主机时覆盖行自动清掉（**依赖 `db.connect` 的 `PRAGMA foreign_keys=ON`**；关掉该 pragma 的
#   连接不会级联。`db.connect` 是全仓唯一的连接入口，所以这条前提是结构上成立的）。
#   `host_metrics` 没这个待遇是因为它是 v3 老表（SQLite 事后补外键
#   要重建表），那边靠 DAO 显式删除——新表不该重复踩那个坑；
# - 稀疏语义：**有行 = 覆盖，无行 = 回退 `host_credential`（项目级默认）**；
# - 两个密文列的 AAD 由 DAO 按 `ip` 绑定（见 `dao/host_monitor.py` 的
#   `override_password_record_id`），所以跨主机的密文搬运会响亮地解密失败。
_M0005_HOST_ENABLED_AND_OVERRIDE = """
ALTER TABLE host_assets ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1;

CREATE TABLE IF NOT EXISTS host_credential_override (
  scope        TEXT NOT NULL,
  ip           TEXT NOT NULL,
  username     TEXT NOT NULL DEFAULT 'root',
  password_enc TEXT NOT NULL DEFAULT '',
  key_path_enc TEXT NOT NULL DEFAULT '',
  updated_at   TEXT NOT NULL,
  PRIMARY KEY (scope, ip),
  FOREIGN KEY (scope, ip) REFERENCES host_assets(scope, ip) ON DELETE CASCADE
);
"""


#: v6：定时采集（S4 第一篇）。默认**关**——opt-in，升级完不会所有项目突然在半夜发 SSH。
#: `schedule_time` 是**本地墙钟时间**（容器 TZ=Asia/Shanghai），不做时区换算。
#: `schedule_last_*` 是调度器写回的上一轮结果（**不是用户动作，不记审计**）。
_M0006_SCHEDULE = """
ALTER TABLE project ADD COLUMN schedule_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN schedule_time TEXT NOT NULL DEFAULT '02:00';
ALTER TABLE project ADD COLUMN schedule_last_run_at TEXT NOT NULL DEFAULT '';
ALTER TABLE project ADD COLUMN schedule_last_ok INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN schedule_last_failed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN schedule_last_error TEXT NOT NULL DEFAULT '';
"""


#: v7：主机级 SSH 端口（S5 后续）
#:
#: 设计要点：
#: - 给 `host_credential_override` 加端口，范围 1-65535 由路由层校验；列存**整数**而不是
#:   字符串，下游采集器直接转 int 传 paramiko。
#: - `DEFAULT 22` 是刻意的：升级瞬间既有覆盖行自动拿到默认端口（不会"没端口采不动"）。
#: - 与 password_enc / key_path_enc 不同：**端口不是秘密**，不加密、不进 AAD。
#: - 当时的决议是"端口只在本机覆盖里改"、项目级默认保持 22；**v8 已推翻该决议**
#:   （项目级也要能改端口），见 `_M0008_HOST_CREDENTIAL_PORT`。端口现在**两级回退**：
#:   项目级是默认值，主机级覆盖可逐台覆盖。
_M0007_HOST_OVERRIDE_PORT = """
ALTER TABLE host_credential_override ADD COLUMN port INTEGER NOT NULL DEFAULT 22;
"""


#: v8：项目级 SSH 端口（S5 后续）
#:
#: 设计要点：
#: - 给 **项目级默认** `host_credential` 也加端口（v7 只加了主机级覆盖，用户在项目级凭据卡上
#:   找不到端口入口）：语义与 v7 的覆盖端口**完全对称**——范围 1-65535、路由层校验、存整数、
#:   不加密不进 AAD。生效端口 = 主机级覆盖非空时用覆盖端口，否则用项目级端口（两级回退）。
#: - `DEFAULT 22` 是刻意的：升级瞬间既有项目级行自动拿到 22（不会"没端口采不动"）。
#: - `from_row` 仍保留 `"port" in row.keys()` 的防御式判断（旧库/旧测试夹具可能没有该列）。
_M0008_HOST_CREDENTIAL_PORT = """
ALTER TABLE host_credential ADD COLUMN port INTEGER NOT NULL DEFAULT 22;
"""


#: v9：HTTP+DB 巡检轮次表（S3 执行器）
#:
#: 设计要点：
#: - `inspection_run` 是服务端"手动巡检"的主表：每点一次「立即巡检」插一行，worker
#:   后台线程更新 status / progress / report_path。
#: - `status='running'` 的行 15 分钟没动（心跳窗口）即成孤儿——lifespan 启动期改写成
#:   'fail'。参考 `host_collect` 心跳语义（v1.0 设计 §2 D14）。
#: - 进度更新（`progress_done` / `progress_total`）只 UPDATE 这两列，不动 finished_at，
#:   避免"还在跑"被显示成"已完成"。
#: - `report_path` 是**项目级相对路径**（`reports/<slug>/<项目名>_<当地日>.html`），
#:   存相对路径而非绝对路径：数据目录迁移后报告链接仍有效。
#: - `triggered_by` 是 username（FK → `user.username`，与 audit 同款；user 被删除时
#:   `ON DELETE RESTRICT` 保护历史记录不丢上下文）。
_M0009_INSPECTION_RUN = """
CREATE TABLE IF NOT EXISTS inspection_run (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    project_slug    TEXT    NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    kind            TEXT    NOT NULL CHECK(kind IN ('http','db')),
    triggered_by    TEXT    NOT NULL REFERENCES user(username) ON DELETE RESTRICT,
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    status          TEXT    NOT NULL CHECK(status IN (
        'running','ok','fail','stopped','skipped'
    )),
    progress_done   INTEGER NOT NULL DEFAULT 0,
    progress_total  INTEGER NOT NULL DEFAULT 0,
    stop_requested  INTEGER NOT NULL DEFAULT 0,
    report_path     TEXT,
    skip_reason     TEXT
);
CREATE INDEX IF NOT EXISTS idx_inspection_run_project
    ON inspection_run(project_slug, started_at DESC);
"""


#: v10：每轮巡检的**逐项结果**（S3+ 报告可追溯）。
#:
#: 设计要点：
#: - v1.0 §8.1 要求 `GET /runs/{id}/report` **从 DB 重建**后渲染，而不是指向"当天那份文件"：
#:   报告文件按 `<项目名>_<日期>.html` 落盘（与桌面端一致的"每天覆盖"），同一天跑两轮时
#:   第一轮的 `report_path` 会指向被覆盖后的内容 —— 通知说异常 2 项、点开却是正常。
#: - 一行 = 该轮的一个检查项（HTTP 检查项 / 数据库实例各一行），`detail_json` 放类型特有字段
#:   （状态码、证书、指标、慢 SQL……）；**快照类**数据（该轮的主机指标摘、采集失败原因）
#:   用 `kind='hosts'` 的单行存同一张表，避免再开一张只有一个用途的表。
#: - `verdict` 冗余成列（不只放在 JSON 里）：将来做"轮次历史/筛选/告警升级"都要按它查询。
#: - JSON 序列化在 DAO 里做（`ensure_ascii=False`），报表里全是中文，`\uXXXX` 会让人没法排查。
_M0010_ITEM_RESULT = """
CREATE TABLE IF NOT EXISTS item_result (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id      INTEGER NOT NULL REFERENCES inspection_run(id) ON DELETE CASCADE,
  kind        TEXT    NOT NULL CHECK(kind IN ('http','db','hosts')),
  ordinal     INTEGER NOT NULL DEFAULT 0,
  name        TEXT    NOT NULL DEFAULT '',
  system      TEXT    NOT NULL DEFAULT '',
  verdict     TEXT    NOT NULL DEFAULT '',
  elapsed_ms  REAL,
  detail_json TEXT    NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_item_result_run ON item_result(run_id, ordinal);
"""


#: v11：**定时一键巡检**的调度状态 + 允许"系统触发"（S4 第二篇）。
#:
#: 设计要点：
#: - 巡检复用既有的 `schedule_enabled` / `schedule_time`（与宿主定时采集同一份配置：
#:   "到点"这件事只该有一个时刻），但 last-run **另立两列**：巡检与采集是两件事，
#:   共用一列会出现"巡检跑了导致今天的采集被跳过"这种串台。
#: - `inspection_run.triggered_by` 改成**可空**：定时轮次没有操作者，NULL 是"系统触发"的
#:   诚实表示。**刻意不种一个假用户行**——那会让 `iims-server init` 认为"库里已有用户"而
#:   跳过首个超管的创建（`ensure_first_admin` 那条路），也会污染用户列表/计数。
#:   SQLite 不能把已有列改成可空（没有 `ALTER COLUMN`），所以按官方推荐做**表重建**：
#:   建新表 → 拷数据 → 换名。历史轮次一条不丢。
_M0011_INSPECT_SCHEDULE = """
ALTER TABLE project ADD COLUMN inspect_last_run_at TEXT NOT NULL DEFAULT '';
ALTER TABLE project ADD COLUMN inspect_last_error TEXT NOT NULL DEFAULT '';

CREATE TABLE inspection_run_new (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    project_slug    TEXT    NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    kind            TEXT    NOT NULL CHECK(kind IN ('http','db')),
    triggered_by    TEXT    REFERENCES user(username) ON DELETE RESTRICT,
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    status          TEXT    NOT NULL CHECK(status IN (
        'running','ok','fail','stopped','skipped'
    )),
    progress_done   INTEGER NOT NULL DEFAULT 0,
    progress_total  INTEGER NOT NULL DEFAULT 0,
    stop_requested  INTEGER NOT NULL DEFAULT 0,
    report_path     TEXT,
    skip_reason     TEXT
);
INSERT INTO inspection_run_new SELECT * FROM inspection_run;
DROP TABLE inspection_run;
ALTER TABLE inspection_run_new RENAME TO inspection_run;
CREATE INDEX IF NOT EXISTS idx_inspection_run_project
    ON inspection_run(project_slug, started_at DESC);
"""


#: v12：主机主动上报采集（Agent 心跳）
#:
#: 说明：
#: - `host_assets.collection_method`：采集方式闭集 {ssh, agent}，默认 ssh ⇒ 升级后零行为变化。
#:   取值由路由层校验，**不用 SQL CHECK**（ALTER TABLE ADD COLUMN 带 CHECK 在老 SQLite 上
#:   行为不一致）；读到非法值时按 ssh 处理并记 WARNING（失败方向 = 退回旧通道）。
#: - `host_agent`：一行一机；**没生成过令牌就没有行**（稀疏）。
#:   令牌**只存 sha256**——校验不需要还原明文，所以不用 secretstore 的密文形态；
#:   明文只在"生成令牌"那一次出现在响应体里（页面刷新后不可再见）。
#: - `request_*` 四列 = **单槽待采请求**（新请求覆盖旧请求，不排队）。幂等靠 `request_id`
#:   一次性消费，**不靠** `host_metrics` 的唯一索引——那张表没有唯一索引。
#: - 外键指向 `host_assets(scope, ip)`：删主机即连带吊销令牌（照 `host_credential_override` 的先例）。
_M0012_HOST_AGENT = """
ALTER TABLE host_assets ADD COLUMN collection_method TEXT NOT NULL DEFAULT 'ssh';

CREATE TABLE IF NOT EXISTS host_agent (
  scope              TEXT NOT NULL,
  ip                 TEXT NOT NULL,
  token_hash         TEXT NOT NULL DEFAULT '',   -- sha256(明文令牌) 的 hex；不可逆
  token_created_at   TEXT NOT NULL DEFAULT '',
  token_used_at      TEXT NOT NULL DEFAULT '',   -- 最近一次用该令牌成功通过鉴权
  agent_version      TEXT NOT NULL DEFAULT '',   -- 心跳自报，页面可诊断
  last_heartbeat_at  TEXT NOT NULL DEFAULT '',
  last_report_at     TEXT NOT NULL DEFAULT '',
  last_error         TEXT NOT NULL DEFAULT '',   -- 上报失败/部分失败的中文原因（截断 500）
  request_id         TEXT NOT NULL DEFAULT '',   -- 空 = 没有待采请求（单槽，新请求覆盖旧请求）
  request_kind       TEXT NOT NULL DEFAULT '',   -- manual | scheduled 闭集，**由 DAO/路由层校验**
                                                 -- （写入方只有 `agent_collect.issue_requests` 的
                                                 --  `kind` 调用点常量，不来自用户输入。新表本来
                                                 --  可以写 SQL CHECK——见 `item_result.kind`——
                                                 --  这里刻意只在应用层挡：与 collection_method
                                                 --  同一套"闭集在应用层校验、非法值退回安全默认"
                                                 --  的口径，不让一个内部笔误在 agent 通道上炸成
                                                 --  IntegrityError）
  request_at         TEXT NOT NULL DEFAULT '',
  request_expires_at TEXT NOT NULL DEFAULT '',   -- 过期由字符串比较判定（本地时间 + 时区偏移同格式）
  PRIMARY KEY (scope, ip),
  FOREIGN KEY (scope, ip) REFERENCES host_assets(scope, ip) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_host_agent_token
  ON host_agent (token_hash) WHERE token_hash <> '';
"""


#: v15：慢 SQL 历史表（服务端慢 SQL 监控 S+）。
#:
#: 设计要点：
#: - `sql_digest` 存完整归一化 SQL（不做截断），用于跨轮次聚合分析；
#:   `sql_template` 存 ≤200 字符截断版（用于列表展示）。
#: - `collected_at` 是巡检完成时间戳，用于"30 天分界"判断；
#:   近期轮次从 `item_result.detail_json` 实时提取，
#:   超过 30 天的从本表查询（混合方案）。
#: - 索引 `idx_ssh_digest` 用于汇总页按 SQL 模板聚合。
_M0015_SLOW_SQL_HISTORY = """
CREATE TABLE IF NOT EXISTS slow_sql_history (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL REFERENCES inspection_run(id),
    project_id    TEXT    NOT NULL,
    instance_id   INTEGER NOT NULL REFERENCES db_instance(id),
    sql_digest    TEXT    NOT NULL,
    sql_template  TEXT,
    schema_name   TEXT    DEFAULT '',
    count         INTEGER DEFAULT 0,
    avg_ms        REAL    DEFAULT 0,
    max_ms        REAL    DEFAULT 0,
    rows_examined INTEGER DEFAULT 0,
    rows_sent     INTEGER DEFAULT 0,
    first_seen    TEXT,
    last_seen     TEXT,
    collected_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ssh_run ON slow_sql_history(run_id);
CREATE INDEX IF NOT EXISTS idx_ssh_instance ON slow_sql_history(instance_id);
CREATE INDEX IF NOT EXISTS idx_ssh_digest ON slow_sql_history(sql_digest);
"""


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "identity", _wrap(1, "identity", _M0001_IDENTITY)),
    Migration(2, "projects", _wrap(2, "projects", _M0002_PROJECTS)),
    Migration(3, "monitoring", _wrap(3, "monitoring", _M0003_MONITORING)),
    Migration(4, "host_credential", _wrap(4, "host_credential", _M0004_HOST_CREDENTIAL)),
    Migration(
        5,
        "host_enabled_and_override",
        _wrap(5, "host_enabled_and_override", _M0005_HOST_ENABLED_AND_OVERRIDE),
    ),
    Migration(6, "schedule", _wrap(6, "schedule", _M0006_SCHEDULE)),
    Migration(7, "host_override_port", _wrap(7, "host_override_port", _M0007_HOST_OVERRIDE_PORT)),
    Migration(
        8,
        "host_credential_port",
        _wrap(8, "host_credential_port", _M0008_HOST_CREDENTIAL_PORT),
    ),
    Migration(
        9,
        "inspection_run",
        _wrap(9, "inspection_run", _M0009_INSPECTION_RUN),
    ),
    Migration(
        10,
        "item_result",
        _wrap(10, "item_result", _M0010_ITEM_RESULT),
    ),
    Migration(
        11,
        "inspect_schedule",
        _wrap(11, "inspect_schedule", _M0011_INSPECT_SCHEDULE),
    ),
    Migration(12, "host_agent", _wrap(12, "host_agent", _M0012_HOST_AGENT)),
    Migration(15, "slow_sql_history", _wrap(15, "slow_sql_history", _M0015_SLOW_SQL_HISTORY)),
    # 0016：`slow_sql_history.instance_id` 的类型修正（INTEGER → TEXT）。
    #
    # 背景：0015 把 ``instance_id`` 声明成 INTEGER，但 ``db_instance.id`` 是 TEXT
    # （``uuid.uuid4().hex``）。类型对不上导致两件事：写入端存进去的值变味、
    # 读取端 ``int(instance_id)`` 对 uuid 抛 ValueError。
    #
    # 生产环境该表**必为空**（0015 归档因缺 id 从未成功过），所以 ``INSERT ... SELECT``
    # 实际是空操作。两条 SQLite 约束决定了这里的写法（写错会静默出错或让升级回滚）：
    # 1. **不能在迁移里改 ``PRAGMA foreign_keys``** —— ``db.connect`` 设了 ON，
    #    而 ``_wrap`` 把每个迁移包在 BEGIN/COMMIT 里，SQLite 规定事务中改该 pragma
    #    是**静默 no-op**；
    # 2. 因此重建表时外键**始终生效**，``INSERT`` 必须自带**孤儿过滤**：
    #    让解析不到实例的行被丢掉，而不是让整个升级事务回滚。
    Migration(
        16,
        "slow_sql_instance_text",
        _wrap(
            16,
            "slow_sql_instance_text",
            """\
CREATE TABLE slow_sql_history_v16 (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL REFERENCES inspection_run(id),
    project_id    TEXT    NOT NULL,
    instance_id   TEXT    NOT NULL REFERENCES db_instance(id),
    sql_digest    TEXT    NOT NULL,
    sql_template  TEXT,
    schema_name   TEXT    DEFAULT '',
    count         INTEGER DEFAULT 0,
    avg_ms        REAL    DEFAULT 0,
    max_ms        REAL    DEFAULT 0,
    rows_examined INTEGER DEFAULT 0,
    rows_sent     INTEGER DEFAULT 0,
    first_seen    TEXT,
    last_seen     TEXT,
    collected_at  TEXT    NOT NULL
);
INSERT INTO slow_sql_history_v16
    SELECT * FROM slow_sql_history
    WHERE instance_id IN (SELECT id FROM db_instance);
DROP TABLE slow_sql_history;
ALTER TABLE slow_sql_history_v16 RENAME TO slow_sql_history;
CREATE INDEX IF NOT EXISTS idx_ssh_run      ON slow_sql_history(run_id);
CREATE INDEX IF NOT EXISTS idx_ssh_instance ON slow_sql_history(instance_id);
CREATE INDEX IF NOT EXISTS idx_ssh_digest   ON slow_sql_history(sql_digest);
"""),
        ),
    ),
)

#: 本程序支持的最高 schema 版本（降级保护用它比对）
SCHEMA_VERSION = MIGRATIONS[-1].version
