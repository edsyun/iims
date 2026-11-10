# iims_server/migrations.py
"""SQLite schema 迁移清单。

约定（详见 AGENTS.md §3 与 `iims_server/db.py`）：
- **只在末尾追加**，不许改既有迁移（生产环境靠名字识别版本、改了就漏升级）；
- 每个迁移 = ``(version, name, script)``，由 ``Migration`` 命名元组承载；
- ``_wrap`` 把脚本包成「``BEGIN`` + prelude + body + ``INSERT INTO schema_version`` + ``COMMIT``」；
- ``SCHEMA_VERSION`` = ``MIGRATIONS[-1].version``（不要硬编码）。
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
_M0001_IDENTITY = """\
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


# 0002：项目 + HTTP/DB 目标（S2）
_M0002_PROJECTS = """\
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


# 0003：主机巡检（host_assets + host_metrics）
_M0003_MONITORING = """\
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


# 0004：项目级 SSH 凭据（host_credential）
_M0004_HOST_CREDENTIAL = """\
CREATE TABLE IF NOT EXISTS host_credential (
    scope         TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    username      TEXT NOT NULL DEFAULT 'root',
    password_enc  TEXT NOT NULL DEFAULT '',
    key_path_enc  TEXT NOT NULL DEFAULT '',
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (scope)
);
"""


# 0005：主机启用开关 + 主机级凭据覆盖
_M0005_HOST_ENABLED_AND_OVERRIDE = """\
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


# 0006：项目级定时任务
_M0006_SCHEDULE = """\
ALTER TABLE project ADD COLUMN schedule_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN schedule_time TEXT NOT NULL DEFAULT '02:00';
ALTER TABLE project ADD COLUMN schedule_last_run_at TEXT NOT NULL DEFAULT '';
ALTER TABLE project ADD COLUMN schedule_last_ok INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN schedule_last_failed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN schedule_last_error TEXT NOT NULL DEFAULT '';
"""


# 0007：主机级覆盖新增 port 列
_M0007_HOST_OVERRIDE_PORT = """\
ALTER TABLE host_credential_override ADD COLUMN port INTEGER NOT NULL DEFAULT 22;
"""


# 0008：项目级凭据新增 port 列
_M0008_HOST_CREDENTIAL_PORT = """\
ALTER TABLE host_credential ADD COLUMN port INTEGER NOT NULL DEFAULT 22;
"""


# 0009：巡检轮次表
_M0009_INSPECTION_RUN = """\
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


# 0010：检查项逐项结果表
_M0010_ITEM_RESULT = """\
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


# 0011：巡检调度（区分调度与触发的轮次）
_M0011_INSPECT_SCHEDULE = """\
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


# 0012：主机主动上报通道（host_agent）
_M0012_HOST_AGENT = """\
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
    request_at         TEXT NOT NULL DEFAULT '',
    request_expires_at TEXT NOT NULL DEFAULT '',   -- 过期由字符串比较判定
    PRIMARY KEY (scope, ip),
    FOREIGN KEY (scope, ip) REFERENCES host_assets(scope, ip) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_host_agent_token
    ON host_agent (token_hash) WHERE token_hash <> '';
"""


# 0015：慢 SQL 历史归档表（slow_sql_history）
_M0015_SLOW_SQL_HISTORY = """\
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
_M0016_SLOW_SQL_INSTANCE_TEXT = """\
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
"""


# 0017：SMTP 邮件通知配置 + 告警规则表
_M0017_SMTP_AND_ALERT_RULES = """\
-- 项目级 SMTP 邮件通知配置（与 feishu_webhook_enc 同模式：密码加密存储）
ALTER TABLE project ADD COLUMN smtp_host TEXT NOT NULL DEFAULT '';
ALTER TABLE project ADD COLUMN smtp_port INTEGER NOT NULL DEFAULT 465;
ALTER TABLE project ADD COLUMN smtp_user TEXT NOT NULL DEFAULT '';
ALTER TABLE project ADD COLUMN smtp_password_enc TEXT NOT NULL DEFAULT '';
ALTER TABLE project ADD COLUMN smtp_from TEXT NOT NULL DEFAULT '';
ALTER TABLE project ADD COLUMN smtp_use_tls INTEGER NOT NULL DEFAULT 1;
ALTER TABLE project ADD COLUMN smtp_recipients TEXT NOT NULL DEFAULT '';

-- 告警规则表：默认阈值 + 超级管理员自定义
CREATE TABLE IF NOT EXISTS alert_rules (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scope       TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    metric      TEXT NOT NULL,
    threshold   REAL NOT NULL,
    level       TEXT NOT NULL DEFAULT 'warning' CHECK(level IN ('warning', 'critical')),
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE(scope, metric)
);
CREATE INDEX IF NOT EXISTS idx_alert_rules_scope ON alert_rules(scope);

-- 告警记录表：每次触发的告警历史
CREATE TABLE IF NOT EXISTS alert_records (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    scope           TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    ip              TEXT NOT NULL,
    metric          TEXT NOT NULL,
    value           REAL NOT NULL,
    threshold       REAL NOT NULL,
    level           TEXT NOT NULL CHECK(level IN ('warning', 'critical')),
    triggered_at    TEXT NOT NULL,
    notified        INTEGER NOT NULL DEFAULT 0,
    notified_at     TEXT,
    notify_channel  TEXT NOT NULL DEFAULT '',
    notify_error    TEXT NOT NULL DEFAULT '',
    suppressed      INTEGER NOT NULL DEFAULT 0,
    suppress_reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_alert_records_scope_time ON alert_records(scope, triggered_at DESC);
CREATE INDEX IF NOT EXISTS idx_alert_records_scope_ip_metric ON alert_records(scope, ip, metric);
"""


# 0018：时序指标表 + 告警状态字段
_M0018_METRIC_TIMESERIES = """\
-- 告警状态字段（B8 告警状态管理）
ALTER TABLE alert_records ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending', 'acknowledged', 'resolved'));
CREATE INDEX IF NOT EXISTS idx_alert_records_status ON alert_records(scope, status);

-- 时序指标表：存储每次巡检采集的指标数据，用于趋势分析
CREATE TABLE IF NOT EXISTS metric_timeseries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id   TEXT    NOT NULL,
    scope        TEXT    NOT NULL,           -- 'host' | 'db_instance'
    scope_id     TEXT    NOT NULL,           -- 主机 IP 或数据库实例标识
    metric_name  TEXT    NOT NULL,           -- 指标名（如 cpu_usage, slow_sql_count）
    metric_value REAL    NOT NULL,           -- 指标值
    collected_at TEXT    NOT NULL,           -- 采集时间（ISO8601）
    created_at   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_metric_ts_query
    ON metric_timeseries(project_id, scope, scope_id, metric_name, collected_at);
CREATE INDEX IF NOT EXISTS idx_metric_ts_cleanup
    ON metric_timeseries(collected_at);
"""


# 0019：alert_rules 唯一约束升级 —— 从 (scope, metric) 改为 (scope, metric, level)。
#
# 背景：v17 的约束让同一指标只能存一行（warning 或 critical 二选一），无法支持
# 「两档都能自定义」的产品需求（v1.1.2 告警规则设置）。
#
# SQLite 不支持 ALTER 修改 UNIQUE 约束，只能重建表。迁移步骤：
# 1. 建新表（约束改为三列唯一）；
# 2. 复制旧数据（旧行保留其 level，另一档由代码回落默认值）；
# 3. 删旧表、改名、重建索引；
# 4. 全程单事务（_wrap 已包好），失败自动回滚。
_M0019_ALERT_RULES_TWO_LEVELS = """\
CREATE TABLE alert_rules_new (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scope       TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    metric      TEXT NOT NULL,
    threshold   REAL NOT NULL,
    level       TEXT NOT NULL DEFAULT 'warning' CHECK(level IN ('warning', 'critical')),
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE(scope, metric, level)
);
INSERT INTO alert_rules_new SELECT * FROM alert_rules;
DROP TABLE alert_rules;
ALTER TABLE alert_rules_new RENAME TO alert_rules;
CREATE INDEX IF NOT EXISTS idx_alert_rules_scope ON alert_rules(scope);
"""

# 0020：调度频率扩展（每小时巡检改造）
#
# 为 project 表新增 schedule_frequency 列，支持 daily（默认）/ hourly 两种模式。
# hourly 模式下调度器按整点触发（14:00/15:00/...），daily 模式保持原有行为。
# 默认 'daily' 确保向后兼容：现有项目无需迁移数据即可保持每日一次的行为。
_M0020_SCHEDULE_FREQUENCY = """\
ALTER TABLE project ADD COLUMN schedule_frequency TEXT NOT NULL DEFAULT 'daily';
"""

# 0021：通知抑制支持（每小时巡检改造）
#
# 为 inspection_run 表新增 notified_at 列，记录该轮通知实际发出的时间。
# 用于抑制窗口判定：同一项目在窗口内已有失败轮次且通知实际发出时，抑制本轮通知。
# 若窗口内那轮通知发送失败（notified_at 为空），不应据此抑制本轮。
_M0021_NOTIFY_SUPPRESSION = """\
ALTER TABLE inspection_run ADD COLUMN notified_at TEXT;
"""


# 0022：Flink CDC 数据同步链路巡检（车道 a，见 docs/designs/2026-11-08-flink-cdc-implementation-plan.md §0.1）
#
# 六张表的分工：
# - `flink_link`：链路配置（表为唯一权威，不写项目 JSON）；`rest_urls` 逗号分隔**多地址**
#   （现场两台 JM，每轮全部探测，单台不通判红——HA 冗余已失）；`job_name` 是承重的
#   （session cluster 多作业共存，靠它从 /jobs/overview 里挑出本链路）。
# - `flink_link_credential`：可选的反向代理 Basic Auth（现场 REST 无认证，留空即不带
#   Authorization 头）；密码走 secretstore，AAD record_id 绑 link_id。
# - `flink_check`：**只由巡检轮次写**（车道 a：定时车道一行都不写），因此
#   `run_id NOT NULL`、`verdict` 是 IIMS 二值 ok/fail；卡片三色由 `severity` 单独承载。
# - `flink_metrics`：定时车道的裸指标快照（numeric_metrics() 的 JSON），**不含任何
#   结论字段**（无 verdict / severity / warnings / alerts——test_flink_lane_split 钉住）。
# - `zk_metrics`：每台 ZK 的 srvr/mntr 裸值（P0 保证 Z1/Z2 字段），`node_id` 存
#   `host:port`——ZK 端点的唯一权威是 `flink_link.zk_endpoints`（表为唯一权威，
#   不再单建 zk_node 清单表形成第二权威）。
_M0022_FLINK_CDC = """\
CREATE TABLE IF NOT EXISTS flink_link (
    scope                  TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id                     TEXT NOT NULL,
    name                   TEXT NOT NULL,
    rest_urls              TEXT NOT NULL DEFAULT '',
    cluster                TEXT NOT NULL DEFAULT '',
    job_name               TEXT NOT NULL DEFAULT '',
    zk_endpoints           TEXT NOT NULL DEFAULT '',
    source_kind            TEXT NOT NULL DEFAULT 'mysql',
    target_kind            TEXT NOT NULL DEFAULT 'doris',
    db_instance_id         TEXT NOT NULL DEFAULT '',
    schema_change_behavior TEXT NOT NULL DEFAULT '',
    consistency_tables     TEXT NOT NULL DEFAULT '[]',
    shared_storage         TEXT NOT NULL DEFAULT '',
    enabled                INTEGER NOT NULL DEFAULT 1,
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL,
    PRIMARY KEY (scope, id),
    UNIQUE (scope, name)
);
CREATE INDEX IF NOT EXISTS idx_flink_link_scope ON flink_link(scope);

CREATE TABLE IF NOT EXISTS flink_link_credential (
    scope            TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    link_id          TEXT NOT NULL,
    auth_user        TEXT NOT NULL DEFAULT '',
    auth_password_enc TEXT NOT NULL DEFAULT '',
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (scope, link_id),
    FOREIGN KEY (scope, link_id) REFERENCES flink_link(scope, id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS flink_check (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    scope              TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    link_id            TEXT NOT NULL,
    run_id             INTEGER NOT NULL,
    collected_at       TEXT NOT NULL,
    verdict            TEXT NOT NULL CHECK(verdict IN ('ok','fail')),
    severity           TEXT NOT NULL CHECK(severity IN ('ok','warning','critical')),
    metrics_json       TEXT NOT NULL DEFAULT '{}',
    warnings_json      TEXT NOT NULL DEFAULT '[]',
    alerts_json        TEXT NOT NULL DEFAULT '[]',
    fail_reasons_json  TEXT NOT NULL DEFAULT '[]',
    messages_json      TEXT NOT NULL DEFAULT '[]',
    actions_json       TEXT NOT NULL DEFAULT '[]',
    state_json         TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_flink_check_query
    ON flink_check(scope, link_id, collected_at);

CREATE TABLE IF NOT EXISTS flink_metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scope        TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    link_id      TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_flink_metrics_query
    ON flink_metrics(scope, link_id, collected_at);

CREATE TABLE IF NOT EXISTS zk_metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scope        TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    node_id      TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_zk_metrics_query
    ON zk_metrics(scope, node_id, collected_at);
"""


# 0023：K8s 集群巡检（方案见 docs/designs/2026-11-10-k8s-cluster-inspection-design.md §4）
#
# 三张表的分工（与 Flink 的 0022 同构，但**没有定时车道**——一期 K8s 只在巡检轮次采集，
# 不做分钟级裸指标快照，G5 事件/配额按 §3 只观察不计分）：
# - `k8s_cluster`：集群配置（表为唯一权威，不落项目 JSON）。`api_server` 必须 https://；
#   `ca_cert` 存 PEM **明文**（CA 是公开资料不是秘密，同 SSH port 不加密的口径）；
#   `namespaces` 逗号分隔（空 = 全部命名空间）；`last_test_*` 三列是「测试连接」的结果
#   留痕——启用门槛（未测试通过不许启用）由路由层执行，这里只存事实。
# - `k8s_cluster_credential`：SA token 只存密文（secretstore，AAD record_id 绑 cluster_id，
#   搬运到别的集群会响亮解密失败）；**绝不回显**，轮换走「更换 Token」独立入口。
# - `k8s_check`：**只由巡检轮次写**（`run_id NOT NULL`，与 flink_check 同一口径）；
#   `groups_json` 是 G1–G5 五组结论（ok/fail/warn/skip），findings 是变长明细列表。
#
# 另外放宽两处 kind CHECK（方案 §4 第 1 条 ★）：`item_result.kind` 加 'k8s'
# （每集群一行落 `item_result`），`inspection_run.kind` 同步放宽；SQLite 改不了 CHECK
# 只能重建表。重建顺序刻意**先父表后子表**（与 0011 同款：DROP 父表时子表行还在，
# 隐式 DELETE 的 FK 校验该顺序已被 0011 验证过）；`inspection_run_v23` 的列序必须与
# 0021 补列后的现表完全一致（notified_at 在最后），否则 INSERT SELECT * 会错位。
_M0023_K8S_CLUSTER = """\
CREATE TABLE IF NOT EXISTS k8s_cluster (
    scope             TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id                TEXT NOT NULL,
    name              TEXT NOT NULL,
    api_server        TEXT NOT NULL,
    ca_cert           TEXT NOT NULL DEFAULT '',
    namespaces        TEXT NOT NULL DEFAULT '',
    timeout_seconds   REAL NOT NULL DEFAULT 10.0,
    list_limit        INTEGER NOT NULL DEFAULT 500,
    kubesphere_url    TEXT NOT NULL DEFAULT '',
    enabled           INTEGER NOT NULL DEFAULT 0,
    last_test_ok      INTEGER NOT NULL DEFAULT 0,
    last_test_at      TEXT NOT NULL DEFAULT '',
    last_test_message TEXT NOT NULL DEFAULT '',
    version           TEXT NOT NULL DEFAULT '',
    node_count        INTEGER NOT NULL DEFAULT 0,
    note              TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    PRIMARY KEY (scope, id),
    UNIQUE (scope, name)
);
CREATE INDEX IF NOT EXISTS idx_k8s_cluster_scope ON k8s_cluster(scope);

CREATE TABLE IF NOT EXISTS k8s_cluster_credential (
    scope            TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id       TEXT NOT NULL,
    token_enc        TEXT NOT NULL DEFAULT '',
    token_updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (scope, cluster_id),
    FOREIGN KEY (scope, cluster_id) REFERENCES k8s_cluster(scope, id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS k8s_check (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    scope             TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id        TEXT NOT NULL,
    run_id            INTEGER NOT NULL,
    collected_at      TEXT NOT NULL,
    verdict           TEXT NOT NULL CHECK(verdict IN ('ok','fail')),
    metrics_json      TEXT NOT NULL DEFAULT '{}',
    groups_json       TEXT NOT NULL DEFAULT '{}',
    findings_json     TEXT NOT NULL DEFAULT '[]',
    warnings_json     TEXT NOT NULL DEFAULT '[]',
    fail_reasons_json TEXT NOT NULL DEFAULT '[]',
    messages_json     TEXT NOT NULL DEFAULT '[]',
    actions_json      TEXT NOT NULL DEFAULT '[]',
    state_json        TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_k8s_check_query
    ON k8s_check(scope, cluster_id, collected_at);

CREATE TABLE inspection_run_v23 (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    project_slug    TEXT    NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    kind            TEXT    NOT NULL CHECK(kind IN ('http','db','k8s')),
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
    skip_reason     TEXT,
    notified_at     TEXT
);
INSERT INTO inspection_run_v23 SELECT * FROM inspection_run;
DROP TABLE inspection_run;
ALTER TABLE inspection_run_v23 RENAME TO inspection_run;
CREATE INDEX IF NOT EXISTS idx_inspection_run_project
    ON inspection_run(project_slug, started_at DESC);

CREATE TABLE item_result_v23 (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER NOT NULL REFERENCES inspection_run(id) ON DELETE CASCADE,
    kind        TEXT    NOT NULL CHECK(kind IN ('http','db','hosts','k8s')),
    ordinal     INTEGER NOT NULL DEFAULT 0,
    name        TEXT    NOT NULL DEFAULT '',
    system      TEXT    NOT NULL DEFAULT '',
    verdict     TEXT    NOT NULL DEFAULT '',
    elapsed_ms  REAL,
    detail_json TEXT    NOT NULL DEFAULT '{}'
);
INSERT INTO item_result_v23 SELECT * FROM item_result;
DROP TABLE item_result;
ALTER TABLE item_result_v23 RENAME TO item_result;
CREATE INDEX IF NOT EXISTS idx_item_result_run ON item_result(run_id, ordinal);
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
    Migration(
        16,
        "slow_sql_instance_text",
        _wrap(16, "slow_sql_instance_text", _M0016_SLOW_SQL_INSTANCE_TEXT),
    ),
    Migration(
        17,
        "smtp_and_alert_rules",
        _wrap(17, "smtp_and_alert_rules", _M0017_SMTP_AND_ALERT_RULES),
    ),
    Migration(
        18,
        "metric_timeseries",
        _wrap(18, "metric_timeseries", _M0018_METRIC_TIMESERIES),
    ),
    Migration(
        19,
        "alert_rules_two_levels",
        _wrap(19, "alert_rules_two_levels", _M0019_ALERT_RULES_TWO_LEVELS),
    ),
    Migration(
        20,
        "schedule_frequency",
        _wrap(20, "schedule_frequency", _M0020_SCHEDULE_FREQUENCY),
    ),
    Migration(
        21,
        "notify_suppression",
        _wrap(21, "notify_suppression", _M0021_NOTIFY_SUPPRESSION),
    ),
    Migration(22, "flink_cdc", _wrap(22, "flink_cdc", _M0022_FLINK_CDC)),
    Migration(23, "k8s_cluster", _wrap(23, "k8s_cluster", _M0023_K8S_CLUSTER)),
)


#: 本程序支持的最高 schema 版本（降级保护用它比对）
SCHEMA_VERSION = MIGRATIONS[-1].version