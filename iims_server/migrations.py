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


def _wrap(version: int, name: str, body: str, *, fk_off: bool = False) -> str:
    """包上事务与版本登记。``name`` 只允许是代码里的字面量（会被拼进 SQL）。

    ``fk_off=True`` 时在 BEGIN 前关闭外键检查（COMMIT 后恢复），
    用于重建被其他表外键引用的表（如 inspection_run）。
    """
    if "'" in name:
        raise ValueError(f"迁移名不允许包含单引号：{name}")
    fk_head = "PRAGMA foreign_keys = OFF;\n" if fk_off else ""
    fk_tail = "PRAGMA foreign_keys = ON;\n" if fk_off else ""
    return (
        fk_head
        + "BEGIN;\n"
        + _PRELUDE
        + body.strip()
        + "\n"
        + "INSERT INTO schema_version(version, name, applied_at) "
        + f"VALUES ({int(version)}, '{name}', strftime('%Y-%m-%dT%H:%M:%S','now'));\n"
        + "COMMIT;\n"
        + fk_tail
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


# 0023：RocketMQ 运维巡检 P0（A 面，见 docs/designs/2026-11-09-rocketmq-inspection-design.md §6）
#
# 四张表的分工（与 flink_cdc 同构）：
# - `rocketmq_cluster`：集群配置（表为唯一权威，不写项目 JSON）。一个项目登记 1 个集群；
#   `pv_paths` 存 `host→路径` 对（含 store/logs 子目录与独立 FS 判定结果，人工取证登记）；
#   `broker_groups` **只存预期形状**（组数与组内 master+slave 配对）——Pod 名与节点每轮
#   现算（设计 J8：拓扑不缓存）；`pv_hosts` 要求已装 agent 且 collection_method='agent'。
# - `rocketmq_cluster_credential`：KubeSphere 只读 token + Dashboard 专用账号（P1 的 B1 用，
#   P0 只存不用）；走 secretstore，AAD record_id 绑 cluster_id。
# - `rocketmq_check`：**只由巡检轮次写**（车道 a：定时车道一行都不写），`run_id NOT NULL`、
#   `verdict` 是 IIMS 二值 ok/fail；卡片三色由 `severity` 单独承载。
# - `rocketmq_metrics`：定时车道的裸指标快照（numeric_metrics() 的 JSON + lane_* 健康位），
#   **不含任何结论字段**（test_rocketmq_collect 钉住）。
_M0023_ROCKETMQ = """\
CREATE TABLE IF NOT EXISTS rocketmq_cluster (
    scope              TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id                 TEXT NOT NULL,
    name               TEXT NOT NULL,
    ks_api_url         TEXT NOT NULL DEFAULT '',
    dashboard_url      TEXT NOT NULL DEFAULT '',
    nodeport_endpoints TEXT NOT NULL DEFAULT '',
    namespace          TEXT NOT NULL DEFAULT 'rocketmq',
    pv_paths           TEXT NOT NULL DEFAULT '[]',
    broker_groups      TEXT NOT NULL DEFAULT '{}',
    pv_hosts           TEXT NOT NULL DEFAULT '[]',
    core_topics        TEXT NOT NULL DEFAULT '[]',
    core_consumer_groups TEXT NOT NULL DEFAULT '[]',
    expected_broker_groups INTEGER NOT NULL DEFAULT 0,
    r20_business_impact INTEGER NOT NULL DEFAULT 0,
    enabled            INTEGER NOT NULL DEFAULT 1,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (scope, id),
    UNIQUE (scope, name)
);
CREATE INDEX IF NOT EXISTS idx_rocketmq_cluster_scope ON rocketmq_cluster(scope);

CREATE TABLE IF NOT EXISTS rocketmq_cluster_credential (
    scope                 TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id            TEXT NOT NULL,
    dashboard_user        TEXT NOT NULL DEFAULT '',
    ks_token_enc          TEXT NOT NULL DEFAULT '',
    dashboard_password_enc TEXT NOT NULL DEFAULT '',
    updated_at            TEXT NOT NULL,
    PRIMARY KEY (scope, cluster_id),
    FOREIGN KEY (scope, cluster_id) REFERENCES rocketmq_cluster(scope, id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS rocketmq_check (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    scope              TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id         TEXT NOT NULL,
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
CREATE INDEX IF NOT EXISTS idx_rocketmq_check_query
    ON rocketmq_check(scope, cluster_id, collected_at);

CREATE TABLE IF NOT EXISTS rocketmq_metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scope        TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id   TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_rocketmq_metrics_query
    ON rocketmq_metrics(scope, cluster_id, collected_at);
"""


# 0024：K8s 集群巡检 S2 Web 层（S1 核心引擎见 merge 8898861c；表契约来自
# `k8s_verdict.K8sScopeConfig` docstring——"全部来自 k8s_cluster / k8s_expect_empty /
# k8s_entry_service 表，不来自代码"）。
#
# 六张表的分工（与 rocketmq/flink 同构）：
# - `k8s_cluster`：集群连接与范围配置（表为唯一权威）。`in_scope_json` 是命名空间白名单
#   （空 = 全集群范围，平台级车道）；`fail_keys_json` 是 fail 口径的**项目级覆盖**
#   （`k8s_verdict.K8S_FAIL_KEYS` 的闭集子集，空 = 默认口径）；`token_file_path` 是
#   挂载目录 token 文件的兜底通道③（k8s_auth.load_token_file，权限位 600 才收）。
# - `k8s_expect_empty` / `k8s_entry_service`：人工事实白名单（「预期为 0」/ 对外入口），
#   行式存储、元素 = 三段式标识 `工作空间/命名空间/名称`（判定层 `split_entry_ident`
#   的输入形态）；判定层把抑制规则 1 / K17 建立在它们之上。
# - `k8s_cluster_credential`：只读 SA token（密文，AAD record_id 绑 cluster_id）。
# - `k8s_check`：**只由巡检轮次写**（车道 a），`run_id NOT NULL`、对 run 无外键
#   （轮次清理不级联带走，必须登记进 retention）。**刻意没有 verdict / severity 列**
#   （k8s_verdict 模块约束 1：档位与 verdict 一律现算、不入库）——表里只存
#   `hits_json` + `fail_keys_fingerprint`（§4.8：采集那一刻的口径指纹），读取方
#   用 `k8s_verdict.derive_status()` 重建结论、比对指纹出"口径已变更"标注。
# - `k8s_metrics`：定时车道的裸指标快照（numeric_metrics() + lane_* 健康位），
#   **不含任何结论字段**（车道 a 边界，与 rocketmq_metrics 同款）。
_M0024_K8S = """\
CREATE TABLE IF NOT EXISTS k8s_cluster (
    scope                 TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id                    TEXT NOT NULL,
    name                  TEXT NOT NULL,
    base_url              TEXT NOT NULL DEFAULT '',
    auth_mode             TEXT NOT NULL DEFAULT 'static_token',
    monitoring_namespace  TEXT NOT NULL DEFAULT 'kubesphere-monitoring-system',
    prometheus_service    TEXT NOT NULL DEFAULT 'prometheus-k8s',
    prometheus_port       INTEGER NOT NULL DEFAULT 9090,
    deadline_seconds      REAL NOT NULL DEFAULT 60.0,
    expected_master_count INTEGER,
    expected_worker_count INTEGER,
    event_window_seconds  REAL NOT NULL DEFAULT 86400.0,
    fail_keys_json        TEXT NOT NULL DEFAULT '[]',
    in_scope_json         TEXT NOT NULL DEFAULT '[]',
    token_file_path       TEXT NOT NULL DEFAULT '',
    enabled               INTEGER NOT NULL DEFAULT 1,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    PRIMARY KEY (scope, id),
    UNIQUE (scope, name)
);
CREATE INDEX IF NOT EXISTS idx_k8s_cluster_scope ON k8s_cluster(scope);

CREATE TABLE IF NOT EXISTS k8s_expect_empty (
    scope      TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id TEXT NOT NULL,
    ident      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, cluster_id, ident),
    FOREIGN KEY (scope, cluster_id) REFERENCES k8s_cluster(scope, id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS k8s_entry_service (
    scope      TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id TEXT NOT NULL,
    ident      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, cluster_id, ident),
    FOREIGN KEY (scope, cluster_id) REFERENCES k8s_cluster(scope, id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS k8s_cluster_credential (
    scope      TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id TEXT NOT NULL,
    token_enc  TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (scope, cluster_id),
    FOREIGN KEY (scope, cluster_id) REFERENCES k8s_cluster(scope, id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS k8s_check (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    scope                   TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id              TEXT NOT NULL,
    run_id                  INTEGER NOT NULL,
    collected_at            TEXT NOT NULL,
    hits_json               TEXT NOT NULL DEFAULT '[]',
    fail_keys_fingerprint   TEXT NOT NULL DEFAULT '',
    metrics_json            TEXT NOT NULL DEFAULT '{}',
    warnings_json           TEXT NOT NULL DEFAULT '[]',
    alerts_json             TEXT NOT NULL DEFAULT '[]',
    messages_json           TEXT NOT NULL DEFAULT '[]',
    actions_json            TEXT NOT NULL DEFAULT '[]',
    fail_reasons_json       TEXT NOT NULL DEFAULT '[]',
    pending_manual_json     TEXT NOT NULL DEFAULT '[]',
    state_json              TEXT NOT NULL DEFAULT '{}',
    alert_keys_json         TEXT NOT NULL DEFAULT '[]',
    warning_keys_json       TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_k8s_check_query
    ON k8s_check(scope, cluster_id, collected_at);

CREATE TABLE IF NOT EXISTS k8s_metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scope        TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id   TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_k8s_metrics_query
    ON k8s_metrics(scope, cluster_id, collected_at);
"""


# 0025：CMDB 资产台账（定位 A：纯引用层，见
# `docs/designs/2026-11-12-cmdb-asset-management-design.md` §3）。
#
# 两张表的分工：
# - `cmdb_asset`：台账行 = 六类巡检资产的业务元数据（环境/负责人/部门/重要性/备注）+
#   关系载体。`(scope, asset_type, asset_key)` 唯一——同一源资产至多一行台账。
#   **弱引用**：`asset_key` 对 `host` 存 ip（`host_assets` 是 `(scope, ip)` 自然键、没有
#   id 列），对其余五类存源表 `id`——分派只许 `cmdb_ledger.ASSET_TYPES` 一处实现。
#   **名称与一切结论现算不落库**（AGENTS.md §4.2「结论一律现算」同一纪律）：装配层读
#   六表左连解析，台账行不存资产名称，杜绝第二权威。
# - `cmdb_relation`：列表级有向关系（部署在 / 连接 / 依赖三种闭集），from/to 都用
#   **复合外键** `(scope, id)` 引用台账行——台账内部强一致（删行级联清关系）；对
#   **源表**才是弱引用（源资产删除后台账行悬空，现算标记 + 显式清理，同步绝不自动删）。
# - 两张表都不是「每次巡检写一行」的追加型表，**不登记** `retention._TABLES`（与
#   `host_assets` 同一理由）；变更历史复用 `audit_log`（365 天保留，已登记）。
_M0025_CMDB = """\
CREATE TABLE IF NOT EXISTS cmdb_asset (
    scope       TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id          TEXT NOT NULL,
    asset_type  TEXT NOT NULL CHECK(asset_type IN (
                    'http_target', 'db_instance', 'host',
                    'flink_link', 'rocketmq_cluster', 'k8s_cluster')),
    asset_key   TEXT NOT NULL,
    environment TEXT NOT NULL DEFAULT '',
    owner       TEXT NOT NULL DEFAULT '',
    department  TEXT NOT NULL DEFAULT '',
    criticality TEXT NOT NULL DEFAULT 'normal'
                CHECK(criticality IN ('low', 'normal', 'high', 'critical')),
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (scope, id),
    UNIQUE (scope, asset_type, asset_key)
);
CREATE INDEX IF NOT EXISTS idx_cmdb_asset_scope ON cmdb_asset(scope);

CREATE TABLE IF NOT EXISTS cmdb_relation (
    scope      TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    from_id    TEXT NOT NULL,
    to_id      TEXT NOT NULL,
    rel_kind   TEXT NOT NULL CHECK(rel_kind IN ('deployed_on', 'connects_to', 'depends_on')),
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, from_id, to_id, rel_kind),
    FOREIGN KEY (scope, from_id) REFERENCES cmdb_asset(scope, id) ON DELETE CASCADE,
    FOREIGN KEY (scope, to_id)   REFERENCES cmdb_asset(scope, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_cmdb_relation_to ON cmdb_relation(scope, to_id);
"""


# 0026：周报定时邮件（2026-11-13 设计 §4）。project 表第三组调度配置——
# last-run 刻意独立成列（AGENTS §4.4：共用一列会串台，采集/巡检/周报互不覆盖）。
# `weekly_report_day` 用 ISO weekday（1=周一..7=周日），不用 cron 的 0-6（0/7 双义是
# 经典误配源）。纯 ALTER，无数据回填；project 非追加型表，不登记 `retention._TABLES`。
_M0026_WEEKLY_REPORT_EMAIL = """\
ALTER TABLE project ADD COLUMN weekly_report_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN weekly_report_day INTEGER NOT NULL DEFAULT 1;
ALTER TABLE project ADD COLUMN weekly_report_time TEXT NOT NULL DEFAULT '08:00';
ALTER TABLE project ADD COLUMN weekly_report_last_run_at TEXT NOT NULL DEFAULT '';
ALTER TABLE project ADD COLUMN weekly_report_last_error TEXT NOT NULL DEFAULT '';
"""

# 0027：日志监控快照（2026-11-13，log-monitor 提示词 §3.1；合入 develop 时
# 由 26 重编号为 27——26 已被 weekly_report_email 占用，且编号不得复用）
# 每轮巡检每个 Doris 实例的当天日志错误摘要；趋势/告警/首屏快照的唯一数据源。
# NULL = 不可得，0 = 确实是 0（页面与告警按三态解释，不许用 0 冒充不可得）。
_M0027_LOG_MONITOR = """\
CREATE TABLE IF NOT EXISTS log_error_snapshot (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL REFERENCES inspection_run(id) ON DELETE CASCADE,
    project_slug  TEXT    NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    instance_uuid TEXT    NOT NULL,
    gen_day       TEXT    NOT NULL,           -- 'YYYYMMDD'，对应 log_record.GEN_DAY
    tenant_id     INTEGER NOT NULL,
    total_count   INTEGER,                    -- NULL = 不可得，不是 0
    error_count   INTEGER,
    warn_count    INTEGER,
    error_rate    REAL,
    affected_apps INTEGER,
    reason_json   TEXT,                       -- [{"reason","count","first_seen","last_seen","sample_source"}]
    collected_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_log_snap_proj_day
    ON log_error_snapshot(project_slug, gen_day);
CREATE UNIQUE INDEX IF NOT EXISTS idx_log_snap_run
    ON log_error_snapshot(run_id, instance_uuid, gen_day);
"""

# 0028：服务端自监控（2026-11-13 设计 §5）。每检查项**一行 upsert** 的 KV 状态表：
# `notified_at` 是 12h 抑制窗口的依据（发送失败不写——持续故障不该静默）。
# 非追加型、不登记 `retention._TABLES`（状态表不是历史表，与 cmdb_asset 同一理由）。
_M0028_SYSTEM_HEALTH = """\
CREATE TABLE IF NOT EXISTS system_health (
    key         TEXT PRIMARY KEY,
    value_text  TEXT NOT NULL DEFAULT '',
    value_at    TEXT NOT NULL DEFAULT '',
    notified_at TEXT NOT NULL DEFAULT ''
);
"""

# 0029：运维待办闭环（2026-11-13 设计 §4）。巡检 fail 对象自动生成工作项（同对象
# 至多一行未结 = 部分唯一索引），人工认领/关闭闭环。`last_run_id` **刻意无外键**：
# 轮次 180 天清理后待办仍在（反链 404 可接受），与 flink_check / slow_sql_history
# 同款取舍——因此**必须**单独登记 `retention._TABLES`？不：待办不是「每次巡检追加」，
# 同键未结行只更新不追加，量有上界（对象数 × 轮次），不登记、由人工闭环消化。
_M0029_OPS_TODO = """\
CREATE TABLE IF NOT EXISTS ops_todo (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id    TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    source_kind   TEXT NOT NULL CHECK(source_kind IN (
                      'http_target','db_instance','flink_link',
                      'rocketmq_cluster','k8s_cluster')),
    source_key    TEXT NOT NULL,
    title         TEXT NOT NULL,
    detail        TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK(status IN ('pending','acknowledged','resolved')),
    claimed_by    TEXT NOT NULL DEFAULT '',
    claimed_at    TEXT NOT NULL DEFAULT '',
    resolved_by   TEXT NOT NULL DEFAULT '',
    resolved_at   TEXT NOT NULL DEFAULT '',
    resolve_note  TEXT NOT NULL DEFAULT '',
    first_run_id  INTEGER,
    last_run_id   INTEGER,
    first_seen_at TEXT NOT NULL DEFAULT '',
    last_seen_at  TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ops_todo_project
    ON ops_todo(project_id, status, updated_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ops_todo_open
    ON ops_todo(project_id, source_kind, source_key) WHERE status != 'resolved';
"""

# 0030：运维待办通知（2026-11-13 增量设计 §3.2）。`notified_at` 是 12h **跨行继承**
# 抑制的依据：新行插入时继承同键上一行的值（flappy 的 fail→ok→fail 只响一次）；
# 双通道任一成功才写（F-04 同款），通道明细只进日志不上列。
_M0030_OPS_TODO_NOTIFY = """\
ALTER TABLE ops_todo ADD COLUMN notified_at TEXT NOT NULL DEFAULT '';
"""

# 0031：OpenAPI Token（2026-11-14 设计 §4）。用户自有的机器凭据（只读 B8/B9）：
# **只存 sha256**（照 host_agent 先例，明文只在创建响应出现一次）；
# `token_prefix`（明文前 12 字符）供 /me 列表辨识，非机密；`revoked_at` 非空 = 已吊销
# （保留行供历史展示）；`last_used_at` 是使用痕迹。owner 失去某项目 VIEW_REPORTS
# ⇒ 令牌对该项目随之失效（能力/范围经 rbac 从 owner 派生，不落库）。
_M0031_API_TOKEN = """\
CREATE TABLE IF NOT EXISTS api_token (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    name         TEXT NOT NULL DEFAULT '',
    token_hash   TEXT NOT NULL UNIQUE,
    token_prefix TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    last_used_at TEXT NOT NULL DEFAULT '',
    revoked_at   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_api_token_user ON api_token(user_id, revoked_at);
"""

# 0032：接口调用分析（2026-11-17，口径已用生产 GEN_DAY=20261116 全天数据验证，
# 见 docs/_archive/2026-12-21-process/prompts/2026-11-17-api-call-stats-prompt.md）。
# `log_api_daily` 是夜间跑批的**聚合结果表**：每个 (scope, gen_day, instance, source, api) 一行，
# 看板只读这张表、首屏零 Doris 查询；`api = ''` 刻意保留——业务侧 LogAspect 未记录路径的
# 调用占 40%+，聚合成"未记录路径"组由页面单独呈现（不进排名）。
# avg_ms / p95_ms 可空：拿不到耗时的组（failure-only）不给 key，不用 0 冒充（AGENTS §4 第 3 条）。
# 追加型表：必须登记 retention.RETENTION_DAYS / _TABLES（90 天），漏登记就是只增不减。
# project 表的 last-run 刻意独立成列（AGENTS §4.4：与采集/巡检/周报互不覆盖）。
_M0032_API_CALL_STATS = """\
CREATE TABLE IF NOT EXISTS log_api_daily (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scope       TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    gen_day     INTEGER NOT NULL,
    instance_id TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',
    api         TEXT NOT NULL DEFAULT '',
    call_cnt    INTEGER NOT NULL DEFAULT 0,
    avg_ms      REAL,
    p95_ms      REAL,
    err_cnt     INTEGER NOT NULL DEFAULT 0,
    failure_cnt INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    UNIQUE (scope, gen_day, instance_id, source, api)
);
CREATE INDEX IF NOT EXISTS idx_log_api_daily_day ON log_api_daily(scope, gen_day);
ALTER TABLE project ADD COLUMN api_daily_last_run_at TEXT NOT NULL DEFAULT '';
ALTER TABLE project ADD COLUMN api_daily_last_error TEXT NOT NULL DEFAULT '';
"""


# 0033：数据同步对账（2026-11-18，docs/_archive/2026-12-21-process/prompts/2026-11-18-dts-reconciliation-prompt.md）。
# MySQL 8.4 → 腾讯云 TDSQL-C（DTS 链路）的每日库侧对账：链路配置 + 对账轮次 + 表级明细。
# - `sync_pair`：非追加型配置表；id 用 uuid hex（AAD 的 record_id 必须在加密前确定，
#   与 db_instance 同款，不能用 AUTOINCREMENT）；`source_instance_id` **刻意无外键**——
#   删实例不该静默带走链路配置（断链在跑批时以中文 error 暴露），与 ops_todo.last_run_id 同款取舍。
# - `sync_check_run` / `sync_check_table_result`：追加型，**必须登记 retention 两处**（90 天）；
#   `pair_id` 同样刻意无外键（链路删除后历史轮次仍可追溯，run 上冗余 pair_name）。
# - `sync_check_trigger` 列名避开 SQLite 关键字 TRIGGER。
# - project 表第四组调度列（AGENTS §4.4：采集/巡检/周报/接口跑批/对账 last-run 各记各的）。
_M0033_SYNC_RECONCILIATION = """\
CREATE TABLE IF NOT EXISTS sync_pair (
    id                  TEXT PRIMARY KEY,
    scope               TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    name                TEXT NOT NULL,
    source_instance_id  TEXT NOT NULL,
    source_database     TEXT NOT NULL DEFAULT '',
    target_host         TEXT NOT NULL DEFAULT '',
    target_port         INTEGER NOT NULL DEFAULT 3306,
    target_user         TEXT NOT NULL DEFAULT '',
    target_password_enc TEXT NOT NULL DEFAULT '',
    target_database     TEXT NOT NULL DEFAULT '',
    tables_json         TEXT NOT NULL DEFAULT '[]',
    enabled             INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (scope, name)
);
CREATE INDEX IF NOT EXISTS idx_sync_pair_scope ON sync_pair(scope, enabled);
CREATE TABLE IF NOT EXISTS sync_check_run (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scope         TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    pair_id       TEXT NOT NULL,
    pair_name     TEXT NOT NULL DEFAULT '',
    day           INTEGER NOT NULL,   -- 对账目标日 YYYYMMDD（与 log_api_daily.gen_day 同口径）
    sync_check_trigger TEXT NOT NULL DEFAULT 'scheduled'
                  CHECK(sync_check_trigger IN ('scheduled','manual')),
    started_at    TEXT NOT NULL,
    finished_at   TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'running'
                  CHECK(status IN ('ok','fail','error','running')),
    table_total   INTEGER NOT NULL DEFAULT 0,
    table_fail    INTEGER NOT NULL DEFAULT 0,
    table_warn    INTEGER NOT NULL DEFAULT 0,
    error         TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_check_run_scope ON sync_check_run(scope, id);
CREATE TABLE IF NOT EXISTS sync_check_table_result (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    scope                 TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    run_id                INTEGER NOT NULL,
    table_name            TEXT NOT NULL,
    source_rows           INTEGER,
    target_rows           INTEGER,
    row_diff              INTEGER,
    source_window_rows    INTEGER,
    target_window_rows    INTEGER,
    source_checksum       TEXT NOT NULL DEFAULT '',
    target_checksum       TEXT NOT NULL DEFAULT '',
    checksum_match        INTEGER,
    source_watermark      TEXT NOT NULL DEFAULT '',
    target_watermark      TEXT NOT NULL DEFAULT '',
    watermark_lag_seconds INTEGER,
    excluded_columns      TEXT NOT NULL DEFAULT '',
    verdict               TEXT NOT NULL DEFAULT 'unknown'
                          CHECK(verdict IN ('ok','warning','fail','unknown')),
    message               TEXT NOT NULL DEFAULT '',
    created_at            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_check_table_run ON sync_check_table_result(run_id);
ALTER TABLE project ADD COLUMN sync_check_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN sync_check_time TEXT NOT NULL DEFAULT '03:30';
ALTER TABLE project ADD COLUMN sync_check_last_run_at TEXT NOT NULL DEFAULT '';
ALTER TABLE project ADD COLUMN sync_check_last_error TEXT NOT NULL DEFAULT '';
"""

# 0034：AI 解读缓存（2026-11-19，docs/_archive/2026-12-21-process/plans/2026-11-18-llm-aiops-planning.md §4 / 设计稿）。
# 大模型解读层的三类产物落一行缓存（S1 轮次摘要 / S2 告警与待办解读），只进**展示层**：
# AI 绝不写回 verdict / warnings / 告警 / 待办任何判定字段（规划稿 §5 不建议清单第 2 条）。
# - 追加型（同键每次生成都插新行，读侧取最新一行），**必须登记 retention 两处**（90 天，
#   与巡检类数据同档）；`ref_key` 对 run_summary 是 `run:<id>`、刻意无外键——与
#   ops_todo.last_run_id 同款取舍（轮次清理后反链 404 可接受，历史摘要行随之过期）。
# - 上下文与产物都经 llm_redact 脱敏后才落库；status='unavailable' 的行是失败原因的
#   如实留痕（报告/页面按「AI 解读不可得：原因」展示），不是假数据。
_M0034_AI_INTERPRETATION = """\
CREATE TABLE IF NOT EXISTS ai_interpretation (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    scope      TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    kind       TEXT NOT NULL CHECK(kind IN ('run_summary','alert','ops_todo')),
    ref_key    TEXT NOT NULL,
    status     TEXT NOT NULL CHECK(status IN ('ok','unavailable')),
    content    TEXT NOT NULL DEFAULT '',
    reason     TEXT NOT NULL DEFAULT '',
    model      TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_interpretation_key
    ON ai_interpretation(scope, kind, ref_key, id);
"""

# 0035：AI 慢 SQL 优化建议（2026-11-19，docs/_archive/2026-12-21-process/prompts/2026-11-19-slow-sql-analysis-topic-prompt.md）。
# - `ai_slow_sql_advice`：追加型结果表，**必须登记 retention 两处**（90 天）。
# - 幂等键 (sql_digest, input_hash)：同一 SQL 的 DDL / 统计变了 → input_hash 变 → 重算。
# - 不存任何凭据；model / prompt_version 仅留痕；JSON 正文是已校验的建议结构。
# （rebase 重编号：原 0034 与 ai_interpretation 撞号，2026-11-19 让位顺延为 0035。）
_M0035_AI_SLOW_SQL_ADVICE = """\
CREATE TABLE IF NOT EXISTS ai_slow_sql_advice (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    scope          TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    run_id         INTEGER NOT NULL REFERENCES inspection_run(id),
    instance_id    TEXT NOT NULL DEFAULT '',
    sql_digest     TEXT NOT NULL,
    input_hash     TEXT NOT NULL,
    model          TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL DEFAULT '',
    advice_json    TEXT NOT NULL DEFAULT '[]',
    status         TEXT NOT NULL DEFAULT 'ok',
    reason         TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    UNIQUE (scope, sql_digest, input_hash)
);
CREATE INDEX IF NOT EXISTS idx_ai_advice_scope_digest ON ai_slow_sql_advice(scope, sql_digest);
CREATE INDEX IF NOT EXISTS idx_ai_advice_created ON ai_slow_sql_advice(created_at);
"""


# 0036：首页门户化（2026-11-21，docs/_archive/2026-12-21-process/prompts/2026-11-21-home-portal-prompt.md）。
# - user 表加 default_project 列：首页默认项目偏好（slug，空串 = 平铺视图）。
# - 刻意不设外键：这是"上次的选择"不是权威引用——项目被删/失权/停用时首页每次
#   GET 重新校验并静默回退平铺（fail-closed），列里留着旧值可随时改回来。
_M0036_USER_DEFAULT_PROJECT = """\
ALTER TABLE user ADD COLUMN default_project TEXT NOT NULL DEFAULT '';
"""


# 0037：告警详情慢 SQL 增强（2026-11-22，docs/_archive/2026-12-21-process/prompts/2026-11-22-slow-sql-alert-diagnosis-prompt.md）。
# 两张表同属一个特性，合成一个迁移：
# - alert_slow_sql_snapshot：slow_sql_count 告警**未被抑制**落库时同步快照当轮 TopN 明细
#   （JSON），alert_id 主键 + FK 级联——告警行被保留清理（180 天）删掉时快照随之消失，
#   **不需要单独登记 retention**（与 item_result 随 inspection_run 级联同一思路）。
#   刻意不存 run_id：triggered_at 已能定位轮次，快照语义 = "首条记录那一轮的明细"。
# - ai_slow_sql_diagnosis：「AI 深度诊断」点按产物的幂等缓存（证据面进 input_hash，
#   证据变了结论必须重算）。追加型，登记进 retention（90 天，照 ai_slow_sql_advice）。
_M0037_ALERT_SLOW_SQL_DIAGNOSIS = """\
CREATE TABLE IF NOT EXISTS alert_slow_sql_snapshot (
    alert_id   INTEGER PRIMARY KEY REFERENCES alert_records(id) ON DELETE CASCADE,
    entries    TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_slow_sql_diagnosis (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    scope          TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    instance_id    TEXT NOT NULL DEFAULT '',
    sql_digest     TEXT NOT NULL,
    input_hash     TEXT NOT NULL,
    model          TEXT NOT NULL DEFAULT '',
    prompt_version TEXT NOT NULL DEFAULT '',
    diagnosis_json TEXT NOT NULL DEFAULT '{}',
    status         TEXT NOT NULL DEFAULT 'ok',
    reason         TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    UNIQUE (scope, instance_id, sql_digest, input_hash)
);
CREATE INDEX IF NOT EXISTS idx_ai_diagnosis_scope_digest
    ON ai_slow_sql_diagnosis(scope, sql_digest);
CREATE INDEX IF NOT EXISTS idx_ai_diagnosis_created
    ON ai_slow_sql_diagnosis(created_at);
"""


# 0038：大模型供应商界面配置（2026-11-22，docs/designs/2026-11-22-llm-provider-settings-design.md）。
# 三件事合成一个迁移：
# - llm_provider：供应商清单（全局，超管在「系统设置-模型设置」页维护）。
#   API Key 密文走 secretstore（AAD = record_aad(<provider id>, GLOBAL_AAD_SCOPE)），
#   与项目 webhook / SMTP 同一套加密体系——这是 self_check D1（2026-11-13）推迟的
#   「全局凭据存储」首个落地点。
# - llm_model：供应商下的模型条目（照模型设置截图形态：模型 ID / 上下文窗口 /
#   最大输出 Token / 输入类型 / 模型能力 / 推理等级 / 推理参数映射）。
#   `is_default` 部分唯一索引保证全局默认模型至多一个（照 idx_ops_todo_open 先例）。
# - project.llm_model_id：项目级选择（空串 = 跟随全局默认）。刻意无外键——
#   模型被删时项目选择静默失效、回落全局默认（与 user.default_project 同款取舍）；
#   DAO 删供应商 / 模型时会在同一事务里清掉引用。
# 两张配置表都是 upsert 型（非追加），**不登记** retention._TABLES。
_M0038_LLM_PROVIDER_SETTINGS = """\
CREATE TABLE IF NOT EXISTS llm_provider (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    api_format  TEXT NOT NULL DEFAULT 'openai' CHECK(api_format IN ('openai', 'anthropic')),
    base_url    TEXT NOT NULL DEFAULT '',
    api_key_enc TEXT NOT NULL DEFAULT '',
    enabled     INTEGER NOT NULL DEFAULT 1,
    sort        INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_model (
    id                  TEXT PRIMARY KEY,
    provider_id         TEXT NOT NULL REFERENCES llm_provider(id) ON DELETE CASCADE,
    model_id            TEXT NOT NULL,
    context_window      INTEGER,
    max_output_tokens   INTEGER,
    input_kinds         TEXT NOT NULL DEFAULT 'text',
    capabilities        TEXT NOT NULL DEFAULT '',
    reasoning_levels    TEXT NOT NULL DEFAULT '',
    reasoning_param_map TEXT NOT NULL DEFAULT '',
    enabled             INTEGER NOT NULL DEFAULT 1,
    is_default          INTEGER NOT NULL DEFAULT 0,
    sort                INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_llm_model_provider ON llm_model(provider_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_llm_model_default
    ON llm_model(is_default) WHERE is_default = 1;

ALTER TABLE project ADD COLUMN llm_model_id TEXT NOT NULL DEFAULT '';
"""


# 0039：企业微信告警通知。Webhook 属于服务端项目事实，密文绑定项目 slug。
_M0039_WECOM_ALERT_NOTIFY = """\
ALTER TABLE project ADD COLUMN wecom_webhook_enc TEXT NOT NULL DEFAULT '';
"""


# 0040：组合鉴别（M1，设计 `docs/designs/2026-12-01-mfa-identity-design.md` §2）。
#
# 三条刻意的结构选择：
# 1. **MFA 失败计数与锁定是独立列**，不复用 `failed_attempts` / `locked_until`——
#    密码步成功会清密码计数，若两者共用一列，掌握密码即可把 TOTP 失败计数清零
#    （PRD MFA-05 的实现约束）。
# 2. **受限登录态不建 session 行**：`mfa_challenge` 独立成表，`iims_stepup` cookie
#    用另一把 salt 签名。`get_current_user` 只认 `iims_session`，于是"未完成第二因子
#    的 cookie 不能被业务认证接受"是结构性的，不靠任何 if 判断。
# 3. **四张表都不登记 `retention._TABLES`**：因子与恢复码是认证材料，必须与账号同生命周期；
#    挑战与许可按 `expires_at` 由独立小任务只删已过期行（见 `retention.purge_expired_mfa`）。
_M0040_MFA_IDENTITY = """\
ALTER TABLE user ADD COLUMN mfa_failed_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE user ADD COLUMN mfa_locked_until TEXT;
ALTER TABLE user ADD COLUMN credential_version INTEGER NOT NULL DEFAULT 1;

CREATE TABLE IF NOT EXISTS user_mfa_factor (
    user_id            TEXT PRIMARY KEY REFERENCES user(id) ON DELETE CASCADE,
    state              TEXT NOT NULL CHECK (state IN ('pending','active','reset')),
    -- 已确认的种子（唯一会被用于验证的一列）
    secret_enc         TEXT NOT NULL DEFAULT '',
    -- 待确认的新种子：首次绑定与"更换验证器"共用这一列。
    -- 换验证器时旧因子必须**继续有效**直到新因子确认成功（PRD §4.3 第 2 条），
    -- 所以候选种子不能覆盖 `secret_enc`，否则中途失败就把用户锁在门外。
    pending_secret_enc TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    activated_at       TEXT,
    reset_at           TEXT,
    -- 执行重置的管理员 id。`issue_permit` 用它拦"刚把旧因子删掉的人又来发新因子"，
    -- 是 M2 审批框架到来之前"发起人/审批人/目标两两不同"的最小落点。
    reset_by           TEXT NOT NULL DEFAULT '',
    pending_expires_at TEXT,
    last_used_step     INTEGER
);

CREATE TABLE IF NOT EXISTS mfa_recovery_code (
    user_id    TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    code_hash  TEXT NOT NULL,
    created_at TEXT NOT NULL,
    used_at    TEXT,
    PRIMARY KEY (user_id, code_hash)
);

CREATE TABLE IF NOT EXISTS mfa_challenge (
    id              TEXT PRIMARY KEY,
    user_id         TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    purpose         TEXT NOT NULL CHECK (purpose IN ('login','bind','password')),
    csrf_token      TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    consumed_at     TEXT,
    ip              TEXT NOT NULL DEFAULT '',
    user_agent      TEXT NOT NULL DEFAULT '',
    -- 受限态改密完成后该往哪走：'' / 'session'（直接签发会话）/ 'bind'（继续绑定）。
    -- 没有这一列的话，改密后重新判定登录要求会再次得到"需要验证第二因子"，
    -- 用户被钉在循环里（改密 → 要求验证 → 验证过 → 又要求改密）。
    next_step       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_mfa_challenge_user ON mfa_challenge(user_id);
CREATE INDEX IF NOT EXISTS idx_mfa_challenge_expires ON mfa_challenge(expires_at);

CREATE TABLE IF NOT EXISTS mfa_bind_permit (
    id                 TEXT PRIMARY KEY,
    user_id            TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    purpose            TEXT NOT NULL CHECK (purpose IN ('initial_bind','rebind')),
    token_digest       TEXT NOT NULL UNIQUE,
    credential_version INTEGER NOT NULL,
    issued_by          TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    expires_at         TEXT NOT NULL,
    consumed_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_mfa_permit_user ON mfa_bind_permit(user_id);
CREATE INDEX IF NOT EXISTS idx_mfa_permit_expires ON mfa_bind_permit(expires_at);
"""


_M0041_RBAC_SEPARATION = """\
-- 职责分离（M2，2026-12-01）：三类全局职责、审批记录、会话再鉴别时刻。
-- 设计：docs/designs/2026-12-01-rbac-separation-design.md §4。

-- 每个账号至多一个全局职责：PRIMARY KEY(user_id) 就是互斥的库层约束，
-- 不靠应用层 if 兜底（PRD v4 §5.2）。
CREATE TABLE IF NOT EXISTS user_global_role (
    user_id     TEXT PRIMARY KEY REFERENCES user(id) ON DELETE CASCADE,
    role_code   TEXT NOT NULL CHECK (role_code IN
                    ('system_admin','security_admin','audit_admin')),
    granted_by  TEXT NOT NULL DEFAULT '',
    granted_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_global_role_code ON user_global_role(role_code);

-- 审批记录：申请/审批/执行共用一行，payload_hash 绑定参数版本。
-- target_user_id / requested_by / decided_by **无外键**：审批证据必须比账号活得久。
CREATE TABLE IF NOT EXISTS approval_request (
    id             TEXT PRIMARY KEY,
    kind           TEXT NOT NULL CHECK (kind IN
                       ('grant_duty','revoke_duty','disable_user','enable_user',
                        'delete_user','mfa_reset','identity_policy_change')),
    target_user_id TEXT NOT NULL DEFAULT '',
    requested_by   TEXT NOT NULL,
    payload_json   TEXT NOT NULL,
    payload_hash   TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN
                       ('pending','executed','rejected','expired')),
    note           TEXT NOT NULL DEFAULT '',
    decision_note  TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    expires_at     TEXT NOT NULL,
    decided_by     TEXT NOT NULL DEFAULT '',
    decided_at     TEXT,
    executed_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_approval_pending ON approval_request(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_approval_target
    ON approval_request(kind, target_user_id, status);

-- 最近一次强鉴别的时刻（高风险操作 5 分钟窗口，设计 §7）。
-- 历史会话迁移后为空 = "从未再鉴别"，下一次高风险操作要求重新验证（失败方向安全）。
ALTER TABLE session ADD COLUMN reauth_at TEXT NOT NULL DEFAULT '';
"""


# 0042：系统消息批量操作（2026-12-01）。
# system_health 表加两列：read_at（标记已读时间戳）、archived（是否归档，0/1）。
# 非追加型状态表，不登记 retention._TABLES。
_M0042_SYSTEM_MESSAGE_BATCH = """\
ALTER TABLE system_health ADD COLUMN read_at TEXT NOT NULL DEFAULT '';
ALTER TABLE system_health ADD COLUMN archived INTEGER NOT NULL DEFAULT 0;
"""

# 0043：告警状态扩展"已归档"（2026-12-01）。
# alert_records.status 的 CHECK 约束从 ('pending','acknowledged','resolved')
# 扩展为 ('pending','acknowledged','resolved','archived')。
# SQLite 不支持 ALTER 修改 CHECK 约束，只能重建表（与迁移 0019 同款）。
# alert_slow_sql_snapshot 的外键按表名引用，重建后自动恢复。
_M0043_ALERT_STATUS_ARCHIVED = """\
CREATE TABLE alert_records_new (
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
    suppress_reason TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'acknowledged', 'resolved', 'archived'))
);
INSERT INTO alert_records_new SELECT * FROM alert_records;
DROP TABLE alert_records;
ALTER TABLE alert_records_new RENAME TO alert_records;
CREATE INDEX IF NOT EXISTS idx_alert_records_scope_time ON alert_records(scope, triggered_at DESC);
CREATE INDEX IF NOT EXISTS idx_alert_records_scope_ip_metric ON alert_records(scope, ip, metric);
CREATE INDEX IF NOT EXISTS idx_alert_records_status ON alert_records(scope, status);
"""


# 0044：运维待办状态扩展"已归档"（2026-12-07）。
# ops_todo.status 的 CHECK 约束从 ('pending','acknowledged','resolved')
# 扩展为 ('pending','acknowledged','resolved','archived')。
# SQLite 不支持 ALTER 修改 CHECK 约束，只能重建表（与迁移 0043 同款）。
# 部分唯一索引 idx_ops_todo_open 同步扩展：WHERE status NOT IN ('resolved','archived')。
_M0044_OPS_TODO_ARCHIVED = """\
CREATE TABLE ops_todo_new (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id    TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    source_kind   TEXT NOT NULL CHECK(source_kind IN (
                      'http_target','db_instance','flink_link',
                      'rocketmq_cluster','k8s_cluster')),
    source_key    TEXT NOT NULL,
    title         TEXT NOT NULL,
    detail        TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK(status IN ('pending','acknowledged','resolved','archived')),
    claimed_by    TEXT NOT NULL DEFAULT '',
    claimed_at    TEXT NOT NULL DEFAULT '',
    resolved_by   TEXT NOT NULL DEFAULT '',
    resolved_at   TEXT NOT NULL DEFAULT '',
    resolve_note  TEXT NOT NULL DEFAULT '',
    first_run_id  INTEGER,
    last_run_id   INTEGER,
    first_seen_at TEXT NOT NULL DEFAULT '',
    last_seen_at  TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    notified_at   TEXT NOT NULL DEFAULT ''
);
INSERT INTO ops_todo_new SELECT * FROM ops_todo;
DROP TABLE ops_todo;
ALTER TABLE ops_todo_new RENAME TO ops_todo;
CREATE INDEX IF NOT EXISTS idx_ops_todo_project
    ON ops_todo(project_id, status, updated_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ops_todo_open
    ON ops_todo(project_id, source_kind, source_key)
    WHERE status NOT IN ('resolved', 'archived');
"""

# 0045：巡检历史状态扩展"已归档"（2026-12-07）。
# inspection_run.status 的 CHECK 约束从 ('running','ok','fail','stopped','skipped')
# 扩展为 ('running','ok','fail','stopped','skipped','archived')。
# SQLite 不支持 ALTER 修改 CHECK 约束，只能重建表。
# triggered_by 外键在迁移 0011 已改为可空（REFERENCES ... ON DELETE RESTRICT），
# 重建时保持一致。
_M0045_INSPECTION_RUN_ARCHIVED = """\
CREATE TABLE inspection_run_new (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    project_slug    TEXT    NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    kind            TEXT    NOT NULL CHECK(kind IN ('http','db')),
    triggered_by    TEXT    REFERENCES user(username) ON DELETE RESTRICT,
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    status          TEXT    NOT NULL CHECK(status IN (
        'running','ok','fail','stopped','skipped','archived'
    )),
    progress_done   INTEGER NOT NULL DEFAULT 0,
    progress_total  INTEGER NOT NULL DEFAULT 0,
    stop_requested  INTEGER NOT NULL DEFAULT 0,
    report_path     TEXT,
    skip_reason     TEXT,
    notified_at     TEXT
);
INSERT INTO inspection_run_new SELECT * FROM inspection_run;
DROP TABLE inspection_run;
ALTER TABLE inspection_run_new RENAME TO inspection_run;
CREATE INDEX IF NOT EXISTS idx_inspection_run_project
    ON inspection_run(project_slug, started_at DESC);
"""

# 0046：审批记录状态扩展"已归档"（2026-12-07）。
# approval_request.status 的 CHECK 约束从 ('pending','executed','rejected','expired')
# 扩展为 ('pending','executed','rejected','expired','archived')。
# SQLite 不支持 ALTER 修改 CHECK 约束，只能重建表。
_M0046_APPROVAL_ARCHIVED = """\
CREATE TABLE approval_request_new (
    id             TEXT PRIMARY KEY,
    kind           TEXT NOT NULL CHECK (kind IN
                       ('grant_duty','revoke_duty','disable_user','enable_user',
                        'delete_user','mfa_reset','identity_policy_change')),
    target_user_id TEXT NOT NULL DEFAULT '',
    requested_by   TEXT NOT NULL,
    payload_json   TEXT NOT NULL,
    payload_hash   TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN
                       ('pending','executed','rejected','expired','archived')),
    note           TEXT NOT NULL DEFAULT '',
    decision_note  TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    expires_at     TEXT NOT NULL,
    decided_by     TEXT NOT NULL DEFAULT '',
    decided_at     TEXT,
    executed_at    TEXT
);
INSERT INTO approval_request_new SELECT * FROM approval_request;
DROP TABLE approval_request;
ALTER TABLE approval_request_new RENAME TO approval_request;
CREATE INDEX IF NOT EXISTS idx_approval_pending ON approval_request(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_approval_target
    ON approval_request(kind, target_user_id, status);
"""


# 0047：项目二级导航模块启用/关闭（2026-12-07 设计 §4.1，同日需求变更：6 → 16 入口）。
# project 表加 enabled_modules_json 列：JSON 数组，默认全 16 项。
# SQLite ADD COLUMN 带 DEFAULT：存量行自动回填，向后兼容。
_M0047_NAV_MODULE_TOGGLE = """\
ALTER TABLE project ADD COLUMN enabled_modules_json TEXT NOT NULL DEFAULT '["targets","instances","monitoring","flink","rocketmq","k8s","logs","ngx","api-stats","sync-check","table-stats","cmdb","alerts","todos","trend","reports"]';
"""


# 0048：项目级消息推送场景开关（2026-12-08 需求：巡检异常 / 运维待办 / 数据对账
# 三个场景各自可关）。project 表加 notify_scenes_json 列：JSON 数组，**默认全开**
# （存量行由 DEFAULT 自动回填，行为与升级前一致——不加开关不影响既有部署）。
# 只控制"是否推送"，不控制"是否生成"：报告、待办行、告警记录照常落库。
_M0048_NOTIFY_SCENE_TOGGLE = """\
ALTER TABLE project ADD COLUMN notify_scenes_json TEXT NOT NULL DEFAULT '["run_failure","ops_todo","sync_check"]';
"""


# 0049：邮箱绑定 + 邮件令牌 + 系统级 SMTP（密码重置 / 邮箱核验邮件，2026-12-19）。
# 三件事合成一个迁移：
# - user.email / email_verified_at：**可空、无默认**——历史用户两列为空
#   （NULL = 未绑定 / 未核验，与 mfa_locked_until 同款：用 NULL 不用 ''）。
#   写入端永远经 `dao.users.normalize_email` 规范化（去首尾空格 + 小写）后存储；
#   ``idx_user_email`` 是 lower(email) 表达式唯一索引，把"规范化后重复"挡在库层——
#   SQLite 唯一索引视 NULL 为互异，所以多个未绑定邮箱的用户照常共存。
# - user_email_token：邮件链接的一次性凭据。**库里只存哈希**（HMAC-SHA256，密钥 =
#   服务端主密钥，唯一构造点 `dao.tokens.token_digest`），令牌明文只出现在邮件里；
#   purpose 是 CHECK 闭集（新增值必须走新迁移，不许回改 0049）；"同一 user+purpose
#   签发新令牌时把旧令牌置 consumed_at（替换旧链接）"是**应用层约定**，由
#   `dao.tokens.create` 在单事务里实现，库层不表达。user_id 外键 CASCADE：
#   删用户连带清掉它的全部邮件令牌。
# - system_smtp：系统级 SMTP 发信通道的单行配置（``id='system'`` 由 CHECK 钉住，
#   行不存在 = 未配置）。密码密文走 secretstore，AAD = ``system_aad("smtp")``——
#   **系统级构造**，不复用项目 slug AAD（``record_aad(<id>,<slug>)`` 的形状会冒充项目，
#   见 core.secrets.system_aad 头注释）。密码重置发生在"还没登录"的时刻，
#   通道必须全局单例、不随项目增删变化，故独立于迁移 0017 的项目级 smtp_* 列。
# 幂等与回滚（db.migrate 约定）：本迁移由 schema_version 版本登记、只执行一次，
# CREATE TABLE/INDEX 另带 IF NOT EXISTS 作纵深；ALTER TABLE ADD COLUMN 不支持
# IF NOT EXISTS、半提交后重跑必挂——这正是 db.migrate 显式回滚"半成品迁移"的原因。
# 全程单事务（_wrap 的 BEGIN/COMMIT），中途失败整段回滚；已升级后**不提供反向迁移**，
# 回退 = 程序降级保护（SchemaTooNewError 拒启动）+ 恢复升级前备份（iims.db 与密钥成对）。
# 两列两表都是配置与凭据（非"每次巡检追加"型），不登记 retention._TABLES；
# 过期令牌由 `dao.tokens.purge_expired` 只删已过期行（照 retention 的 MFA 清理先例）。
_M0049_EMAIL_TOKENS_AND_SYSTEM_SMTP = """\
ALTER TABLE user ADD COLUMN email TEXT;
ALTER TABLE user ADD COLUMN email_verified_at TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_user_email
    ON user(lower(email)) WHERE email IS NOT NULL;

CREATE TABLE IF NOT EXISTS user_email_token (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    email_snapshot TEXT NOT NULL,            -- 签发时的地址（规范化后）；之后改邮箱不回写
    purpose        TEXT NOT NULL CHECK (purpose IN ('verify_email','password_reset')),
    token_hash     TEXT NOT NULL,            -- HMAC-SHA256(主密钥, 明文) 的 hex；明文绝不入库
    created_at     TEXT NOT NULL,
    expires_at     TEXT NOT NULL,
    consumed_at    TEXT,                     -- 空 = 未消费（被新令牌替换时也会置上）
    ip             TEXT                      -- 申请令牌的请求来源（排障用，可空）
);
CREATE INDEX IF NOT EXISTS idx_user_email_token_user ON user_email_token(user_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_user_email_token_hash ON user_email_token(token_hash);

CREATE TABLE IF NOT EXISTS system_smtp (
    id           TEXT PRIMARY KEY CHECK (id = 'system'),
    host         TEXT NOT NULL DEFAULT '',
    port         INTEGER NOT NULL DEFAULT 465,
    user         TEXT NOT NULL DEFAULT '',
    password_enc TEXT NOT NULL DEFAULT '',   -- secretstore 密文（AAD = system:smtp）
    from_addr    TEXT NOT NULL DEFAULT '',
    use_tls      INTEGER NOT NULL DEFAULT 1,
    enabled      INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL DEFAULT ''
);
"""


# 0050：匿名页限流账本持久化（Issue #6 A1，2026-12-22）。
# `routes_email` 的防枚举限流（IP / 目标邮箱 / 重置 IP / 重置令牌哈希四维、滑动窗口）
# 从进程内 dict（重启清零）改落本表：重启后窗口内计数保留，"重启"不再成为重置
# 计数的口子。语义与迁移前逐字一致：
# - **一次记账一行**（滑动窗口记录，不是计数器）：窗口内是否满格 = 数窗口内的行数，
#   与原 deque 的弹出语义等价（行存活条件 hit_at > now - 窗口）；
# - 窗口长度与阈值是策略，留在调用方（`routes_email` 的常量），本表不表达；
# - kind 是路由层维度名，**不加 CHECK 闭集**：令牌 purpose 是安全边界（0049 注释），
#   维度名不是——新增限流维度不该付迁移代价。
# key 存维度取值（规范化邮箱 / 来源 IP / HMAC 令牌哈希）：令牌哈希与
# `user_email_token.token_hash` 同款；规范化邮箱与 `user.email` 同款——这是功能表
# 不是审计行，审计的 PII 红线只管审计行与响应体（`test_server_audit_secrets` 的口径）。
# **明文 PII 边界（审查修复 P2-③）**：匿名 `/forgot-password` 在资格判定与格式校验
# 之前就按目标邮箱记账，所以匿名请求可写入任意邮箱输入（含不存在/格式不合法的地址）
# 进 key 列；当前接受，
# 因为写入被 IP 维度封顶（同 IP 15 分钟 ≤5 次、每请求 ≤2 行）、行只在 15 分钟窗口内
# 存活（闸前分批惰性清理即删）、无页面/API 读取该表，且 `user.email` 本就明文存已注册
# 邮箱；若将来收紧可改 HMAC 摘要或加密列（详见 `dao.rate_limit` 模块说明）。
# hit_at 用 **time.time() 纪元秒（REAL）**：进程内版本用 time.monotonic()，但
# monotonic 不跨进程、重启后无意义，持久化必须用墙钟。**墙钟跳变风险（审查修复
# P2-②，不改行为）**：时钟向后校正 Δ 会把已有窗口/计数延长约 Δ（最坏回拨多久就
# 多锁多久），向前校正 Δ 会让旧行提前出窗、累计次数一次性清零——最坏情形与缓解
# 思路见 `dao.rate_limit` 模块说明。
# 行只活在窗口内：闸前检查顺手（惰性）分批删掉窗口外的旧行（`dao.rate_limit`，与
# `dao.tokens.create` 的惰性清理同款先例），行数被"窗口 × 被放行请求数"自然封顶
# （被拒请求不记账；放行又被 IP 维度封顶）；窗口内键数另有 `routes_email._MAX_RATE_KEYS`
# 上限（4096，审查修复 P2-① 恢复），超限时按首次出现顺序淘汰最旧整个键，与进程内
# 实现同语义。不登记 retention._TABLES——短生命周期状态，与 MFA 挑战/许可同一类别
# （见 retention.py 组合鉴权的先例注释）。
# 幂等与回滚（db.migrate 约定）：本迁移由 schema_version 版本登记、只执行一次，
# CREATE TABLE/INDEX 另带 IF NOT EXISTS 作纵深，半成品重跑不炸（同 0049）。
# 全程单事务（_wrap 的 BEGIN/COMMIT），中途失败整段回滚；已升级后**不提供反向迁移**，
# 回退 = 程序降级保护（SchemaTooNewError 拒启动）+ 恢复升级前备份（iims.db 与密钥成对）。
_M0050_RATE_LIMIT_HIT = """\
CREATE TABLE IF NOT EXISTS rate_limit_hit (
    id     INTEGER PRIMARY KEY,
    kind   TEXT NOT NULL,        -- 维度名（routes_email：ip / email / reset_ip / reset_token）
    key    TEXT NOT NULL,        -- 维度取值（规范化邮箱 / 来源 IP / HMAC 令牌哈希）
    hit_at REAL NOT NULL         -- 记账时刻（time.time() 纪元秒；墙钟，跨重启可比）
);
CREATE INDEX IF NOT EXISTS idx_rate_limit_hit_key
    ON rate_limit_hit(kind, key, hit_at);
CREATE INDEX IF NOT EXISTS idx_rate_limit_hit_time ON rate_limit_hit(hit_at);
"""


# 0051：部署台账、需求单及执行证据。台账引用在语句结束时检查，
# 让项目删除在同一条语句内完成全部级联。历史单据只保存快照。
_M0051_DEPLOYMENT = """\
CREATE TABLE IF NOT EXISTS deploy_app (
    scope       TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id          TEXT NOT NULL,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'application' CHECK(kind IN ('application', 'service')),
    parent_id   TEXT,
    owner       TEXT NOT NULL DEFAULT '',
    department  TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (scope, id),
    UNIQUE (scope, name),
    CHECK (parent_id IS NULL OR (kind = 'service' AND parent_id <> id)),
    FOREIGN KEY (scope, parent_id) REFERENCES deploy_app(scope, id) ON DELETE NO ACTION
);
CREATE INDEX IF NOT EXISTS idx_deploy_app_parent ON deploy_app(scope, parent_id);

CREATE TABLE IF NOT EXISTS deploy_environment (
    scope       TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id          TEXT NOT NULL,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'other' CHECK(kind IN ('dev','test','staging','prod','dr','other')),
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (scope, id),
    UNIQUE (scope, name)
);

CREATE TABLE IF NOT EXISTS deploy_artifact (
    scope       TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id          TEXT NOT NULL,
    app_id      TEXT NOT NULL,
    version     TEXT NOT NULL CHECK(length(trim(version)) > 0),
    kind        TEXT NOT NULL CHECK(kind IN ('image','jar','war','package','chart','binary','other')),
    reference   TEXT NOT NULL CHECK(length(trim(reference)) > 0),
    digest      TEXT,
    note        TEXT NOT NULL DEFAULT '',
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (scope, id),
    UNIQUE (scope, app_id, version),
    FOREIGN KEY (scope, app_id) REFERENCES deploy_app(scope, id) ON DELETE NO ACTION
);

CREATE TABLE IF NOT EXISTS deploy_target (
    scope           TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id              TEXT NOT NULL,
    app_id          TEXT NOT NULL,
    environment_id  TEXT NOT NULL,
    asset_id        TEXT NOT NULL,
    role            TEXT NOT NULL DEFAULT '',
    note            TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (scope, id),
    UNIQUE (scope, app_id, environment_id, asset_id),
    FOREIGN KEY (scope, app_id) REFERENCES deploy_app(scope, id) ON DELETE NO ACTION,
    FOREIGN KEY (scope, environment_id) REFERENCES deploy_environment(scope, id) ON DELETE NO ACTION,
    FOREIGN KEY (scope, asset_id) REFERENCES cmdb_asset(scope, id) ON DELETE NO ACTION
);
CREATE INDEX IF NOT EXISTS idx_deploy_target_environment ON deploy_target(scope, environment_id);
CREATE INDEX IF NOT EXISTS idx_deploy_target_asset ON deploy_target(scope, asset_id);

CREATE TABLE IF NOT EXISTS deploy_template (
    scope              TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id                 TEXT NOT NULL,
    app_id             TEXT NOT NULL,
    name               TEXT NOT NULL,
    executor_kind      TEXT NOT NULL CHECK(executor_kind IN ('script','ansible','helm','kubectl')),
    definition_json    TEXT NOT NULL,
    param_schema_json  TEXT NOT NULL,
    note               TEXT NOT NULL DEFAULT '',
    created_by         TEXT NOT NULL,
    updated_by         TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (scope, id),
    UNIQUE (scope, name),
    FOREIGN KEY (scope, app_id) REFERENCES deploy_app(scope, id) ON DELETE NO ACTION
);
CREATE INDEX IF NOT EXISTS idx_deploy_template_app ON deploy_template(scope, app_id);

CREATE TABLE IF NOT EXISTS deploy_order (
    scope               TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id                  TEXT NOT NULL,
    title               TEXT NOT NULL CHECK(length(trim(title)) > 0),
    reason              TEXT NOT NULL CHECK(length(trim(reason)) > 0),
    status              TEXT NOT NULL DEFAULT 'pending_approval'
                        CHECK(status IN ('pending_approval','approved','rejected','cancelled','expired')),
    app_id              TEXT NOT NULL,
    environment_id      TEXT NOT NULL,
    template_id         TEXT NOT NULL,
    artifact_id         TEXT NOT NULL,
    spec_json           TEXT NOT NULL,
    spec_hash           TEXT NOT NULL,
    health_check        INTEGER NOT NULL DEFAULT 1 CHECK(health_check IN (0, 1)),
    requested_by        TEXT NOT NULL,
    requested_at        TEXT NOT NULL,
    expires_at          TEXT NOT NULL,
    decided_by          TEXT,
    decided_at          TEXT,
    decision_note       TEXT NOT NULL DEFAULT '',
    cancelled_by        TEXT,
    cancelled_at        TEXT,
    cancel_note         TEXT NOT NULL DEFAULT '',
    rollback_of_run_id  INTEGER,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (scope, id)
);
CREATE INDEX IF NOT EXISTS idx_deploy_order_requested ON deploy_order(scope, requested_at);
CREATE INDEX IF NOT EXISTS idx_deploy_order_retention ON deploy_order(updated_at);
CREATE INDEX IF NOT EXISTS idx_deploy_order_template ON deploy_order(scope, template_id);

CREATE TABLE IF NOT EXISTS deploy_order_target (
    scope       TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    order_id    TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    target_id   TEXT,
    asset_id    TEXT NOT NULL,
    asset_type  TEXT NOT NULL CHECK(asset_type IN (
                    'http_target','db_instance','host','flink_link','rocketmq_cluster','k8s_cluster')),
    asset_key   TEXT NOT NULL,
    asset_name  TEXT NOT NULL,
    role        TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (scope, order_id, seq),
    FOREIGN KEY (scope, order_id) REFERENCES deploy_order(scope, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_deploy_order_target_reference ON deploy_order_target(scope, target_id);

CREATE TABLE IF NOT EXISTS deploy_run (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    scope                   TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    order_id                TEXT NOT NULL UNIQUE,
    app_id                  TEXT NOT NULL,
    environment_id          TEXT NOT NULL,
    status                  TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed','interrupted')),
    executor_kind           TEXT NOT NULL CHECK(executor_kind IN ('script','ansible','helm','kubectl')),
    requested_by            TEXT NOT NULL,
    requested_ip            TEXT NOT NULL DEFAULT '',
    queued_at               TEXT NOT NULL,
    started_at              TEXT,
    finished_at             TEXT,
    exit_code               INTEGER,
    note                    TEXT NOT NULL DEFAULT '',
    rollback_source_run_id  INTEGER,
    rollback_spec_json      TEXT NOT NULL DEFAULT '',
    log_truncated           INTEGER NOT NULL DEFAULT 0 CHECK(log_truncated IN (0, 1)),
    log_line_count          INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (scope, order_id) REFERENCES deploy_order(scope, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_deploy_run_order ON deploy_run(scope, order_id);
CREATE INDEX IF NOT EXISTS idx_deploy_run_app_env ON deploy_run(scope, app_id, environment_id, finished_at);

CREATE TABLE IF NOT EXISTS deploy_run_log (
    scope       TEXT NOT NULL,
    run_id      INTEGER NOT NULL REFERENCES deploy_run(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    stream      TEXT NOT NULL CHECK(stream IN ('stdout','stderr','system')),
    line        TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (scope, run_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_deploy_run_log_run ON deploy_run_log(run_id);

CREATE TABLE IF NOT EXISTS deploy_run_health (
    scope              TEXT NOT NULL,
    run_id             INTEGER NOT NULL REFERENCES deploy_run(id) ON DELETE CASCADE,
    asset_type         TEXT NOT NULL CHECK(asset_type IN (
                           'http_target','db_instance','host','flink_link','rocketmq_cluster','k8s_cluster')),
    asset_key          TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','ok','fail','unknown')),
    verdict            TEXT NOT NULL DEFAULT '',
    inspection_run_id  INTEGER,
    checked_at         TEXT,
    note               TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (scope, run_id, asset_type, asset_key)
);
CREATE INDEX IF NOT EXISTS idx_deploy_run_health_run ON deploy_run_health(run_id);

-- CASE 先处理坏 JSON，避免 json_type/json_each 抛错中断升级。默认值固定为本迁移版本。
UPDATE project SET enabled_modules_json = CASE
    WHEN CASE WHEN json_valid(enabled_modules_json)
              THEN json_type(enabled_modules_json) ELSE '' END <> 'array'
        THEN '["targets","instances","monitoring","flink","rocketmq","k8s","logs","ngx","api-stats","sync-check","table-stats","cmdb","deploy","alerts","todos","trend","reports"]'
    WHEN EXISTS (SELECT 1 FROM json_each(enabled_modules_json) WHERE value = 'deploy')
        THEN enabled_modules_json
    ELSE json_insert(enabled_modules_json, '$[#]', 'deploy')
END;
"""


# 0052：统一部署资源（线下 VM 虚拟机 + 线上云资源）与需求单资源快照。
# 公共属性（class/kind/name/环境/IP/规格/部署应用/说明）落显式列；
# 类别专属属性（VM：OS/系统盘/数据盘/vSphere 集群/ESXi 主机/存储池；
# 云：厂商/购买方式/数量/必选性/地域/计费说明）统一进 ext_json，
# 键集合与取值口径由 deploy_ledger.validate_resource_ext 唯一收口。
_M0052_UNIFIED_RESOURCES = """\
CREATE TABLE IF NOT EXISTS deploy_resource (
    scope          TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id             TEXT NOT NULL,
    class          TEXT NOT NULL CHECK(class IN ('onprem_vm','cloud')),
    kind           TEXT NOT NULL DEFAULT '',
    name           TEXT NOT NULL CHECK(length(trim(name)) > 0),
    environment_id TEXT NOT NULL,
    ip             TEXT NOT NULL DEFAULT '',
    spec_text      TEXT NOT NULL DEFAULT '',
    apps           TEXT NOT NULL DEFAULT '',
    note           TEXT NOT NULL DEFAULT '',
    ext_json       TEXT NOT NULL DEFAULT '{}',
    created_by     TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (scope, id),
    UNIQUE (scope, name),
    FOREIGN KEY (scope, environment_id) REFERENCES deploy_environment(scope, id) ON DELETE NO ACTION
);
CREATE INDEX IF NOT EXISTS idx_deploy_resource_class ON deploy_resource(scope, class);

CREATE TABLE IF NOT EXISTS deploy_order_resource (
    scope       TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    order_id    TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    resource_id TEXT,
    class       TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT '',
    name        TEXT NOT NULL,
    ip          TEXT NOT NULL DEFAULT '',
    spec_text   TEXT NOT NULL DEFAULT '',
    apps        TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    ext_json    TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (scope, order_id, seq),
    FOREIGN KEY (scope, order_id) REFERENCES deploy_order(scope, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_deploy_order_resource_reference ON deploy_order_resource(scope, resource_id);
"""

# 0053：SSH 信任独立于资产清单，清单替换不清空已核对的连接目标。
_M0053_HOST_KEY_TRUST = """\
CREATE TABLE IF NOT EXISTS host_key_trust (
    scope       TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    ip          TEXT NOT NULL,
    port        INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535),
    fingerprint TEXT NOT NULL CHECK (length(fingerprint) = 50),
    revision    INTEGER NOT NULL DEFAULT 1 CHECK (typeof(revision) = 'integer' AND revision >= 1),
    PRIMARY KEY (scope, ip, port)
);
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
    Migration(
        23,
        "rocketmq_inspection",
        _wrap(23, "rocketmq_inspection", _M0023_ROCKETMQ),
    ),
    Migration(24, "k8s_inspection", _wrap(24, "k8s_inspection", _M0024_K8S)),
    Migration(25, "cmdb", _wrap(25, "cmdb", _M0025_CMDB)),
    Migration(
        26,
        "weekly_report_email",
        _wrap(26, "weekly_report_email", _M0026_WEEKLY_REPORT_EMAIL),
    ),
    Migration(
        27, "log_monitor", _wrap(27, "log_monitor", _M0027_LOG_MONITOR)
    ),
    Migration(
        28, "system_health", _wrap(28, "system_health", _M0028_SYSTEM_HEALTH)
    ),
    Migration(
        29, "ops_todo", _wrap(29, "ops_todo", _M0029_OPS_TODO)
    ),
    Migration(
        30, "ops_todo_notify", _wrap(30, "ops_todo_notify", _M0030_OPS_TODO_NOTIFY)
    ),
    Migration(
        31, "api_token", _wrap(31, "api_token", _M0031_API_TOKEN)
    ),
    Migration(
        32, "api_call_stats", _wrap(32, "api_call_stats", _M0032_API_CALL_STATS)
    ),
    Migration(
        33, "sync_reconciliation", _wrap(33, "sync_reconciliation", _M0033_SYNC_RECONCILIATION)
    ),
    Migration(
        34, "ai_interpretation", _wrap(34, "ai_interpretation", _M0034_AI_INTERPRETATION)
    ),
    Migration(
        35, "ai_slow_sql_advice", _wrap(35, "ai_slow_sql_advice", _M0035_AI_SLOW_SQL_ADVICE)
    ),
    Migration(
        36,
        "user_default_project",
        _wrap(36, "user_default_project", _M0036_USER_DEFAULT_PROJECT),
    ),
    Migration(
        37,
        "alert_slow_sql_diagnosis",
        _wrap(37, "alert_slow_sql_diagnosis", _M0037_ALERT_SLOW_SQL_DIAGNOSIS),
    ),
    Migration(
        38,
        "llm_provider_settings",
        _wrap(38, "llm_provider_settings", _M0038_LLM_PROVIDER_SETTINGS),
    ),
    Migration(
        39,
        "wecom_alert_notify",
        _wrap(39, "wecom_alert_notify", _M0039_WECOM_ALERT_NOTIFY),
    ),
    Migration(
        40,
        "mfa_identity",
        _wrap(40, "mfa_identity", _M0040_MFA_IDENTITY),
    ),
    Migration(
        41,
        "rbac_separation",
        _wrap(41, "rbac_separation", _M0041_RBAC_SEPARATION),
    ),
    Migration(
        42,
        "system_message_batch",
        _wrap(42, "system_message_batch", _M0042_SYSTEM_MESSAGE_BATCH),
    ),
    Migration(
        43,
        "alert_status_archived",
        _wrap(43, "alert_status_archived", _M0043_ALERT_STATUS_ARCHIVED),
    ),
    Migration(
        44,
        "ops_todo_archived",
        _wrap(44, "ops_todo_archived", _M0044_OPS_TODO_ARCHIVED, fk_off=True),
    ),
    Migration(
        45,
        "inspection_run_archived",
        _wrap(45, "inspection_run_archived", _M0045_INSPECTION_RUN_ARCHIVED, fk_off=True),
    ),
    Migration(
        46,
        "approval_archived",
        _wrap(46, "approval_archived", _M0046_APPROVAL_ARCHIVED, fk_off=True),
    ),
    Migration(
        47,
        "nav_module_toggle",
        _wrap(47, "nav_module_toggle", _M0047_NAV_MODULE_TOGGLE),
    ),
    Migration(
        48,
        "notify_scene_toggle",
        _wrap(48, "notify_scene_toggle", _M0048_NOTIFY_SCENE_TOGGLE),
    ),
    Migration(
        49,
        "email_tokens_and_system_smtp",
        _wrap(49, "email_tokens_and_system_smtp", _M0049_EMAIL_TOKENS_AND_SYSTEM_SMTP),
    ),
    Migration(
        50,
        "rate_limit_hit",
        _wrap(50, "rate_limit_hit", _M0050_RATE_LIMIT_HIT),
    ),
    Migration(51, "deployment", _wrap(51, "deployment", _M0051_DEPLOYMENT)),
    Migration(
        52,
        "unified_deploy_resources",
        _wrap(52, "unified_deploy_resources", _M0052_UNIFIED_RESOURCES),
    ),
    Migration(53, "host_key_trust", _wrap(53, "host_key_trust", _M0053_HOST_KEY_TRUST)),
)


#: 本程序支持的最高 schema 版本（降级保护用它比对）
SCHEMA_VERSION = MIGRATIONS[-1].version
