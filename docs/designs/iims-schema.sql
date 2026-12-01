-- =============================================================================
-- IIMS 服务端 SQLite 建库 / 表结构初始化脚本
-- =============================================================================
-- 用途：一次性创建全新空库的全部表与索引（等价于从空库重放全部迁移）。
-- 来源：iims_server/migrations.py 的全部 36 条迁移（schema_version=38，末条 llm_provider_settings）。
--       由空库执行 `iims-server init` / `db.migrate()` 后的 sqlite_master 导出。
-- 生成方法（重建本文件）：
--   .venv/bin/python - <<'PYEOF'
--   import sqlite3, tempfile, os
--   from iims_server.migrations import MIGRATIONS
--   fd, path = tempfile.mkstemp(suffix='.db'); os.close(fd)
--   con = sqlite3.connect(path)
--   for m in MIGRATIONS: con.executescript(m.script)
--   rows = con.execute("SELECT type,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' AND sql IS NOT NULL ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 END, name").fetchall()
--   print('\n'.join(sql + ';' for _, sql in rows))
--   PYEOF
--
-- ⚠️ 不要用它对已有库"升级"——升级一律走 iims-server 的迁移机制（只追加、按版本执行）。
--    本文件仅用于：新建空库、灾难恢复、离线审阅表结构、外部工具导入。
-- ⚠️ 本脚本不含数据；role 四行的种子数据在迁移 0001 中，空库重放后需另行 INSERT
--    （iims-server init 会自动完成）。如确需纯 SQL 建库，见文末"种子数据"。
-- =============================================================================

-- 运行时连接参数（iims_server/db.py open_connection 设置，非 schema 一部分，供参考）：
-- PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000; PRAGMA synchronous=NORMAL;



-- [table] ai_interpretation
CREATE TABLE ai_interpretation (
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

-- [table] ai_slow_sql_advice
CREATE TABLE ai_slow_sql_advice (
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

-- [table] ai_slow_sql_diagnosis
CREATE TABLE ai_slow_sql_diagnosis (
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

-- [table] alert_records
CREATE TABLE alert_records (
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
, status TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending', 'acknowledged', 'resolved')));

-- [table] alert_rules
CREATE TABLE "alert_rules" (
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

-- [table] alert_slow_sql_snapshot
CREATE TABLE alert_slow_sql_snapshot (
    alert_id   INTEGER PRIMARY KEY REFERENCES alert_records(id) ON DELETE CASCADE,
    entries    TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- [table] api_token
CREATE TABLE api_token (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    name         TEXT NOT NULL DEFAULT '',
    token_hash   TEXT NOT NULL UNIQUE,
    token_prefix TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    last_used_at TEXT NOT NULL DEFAULT '',
    revoked_at   TEXT NOT NULL DEFAULT ''
);

-- [table] app_setting
CREATE TABLE app_setting (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- [table] audit_log
CREATE TABLE audit_log (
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

-- [table] cmdb_asset
CREATE TABLE cmdb_asset (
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

-- [table] cmdb_relation
CREATE TABLE cmdb_relation (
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

-- [table] db_instance
CREATE TABLE db_instance (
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

-- [table] flink_check
CREATE TABLE flink_check (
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

-- [table] flink_link
CREATE TABLE flink_link (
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

-- [table] flink_link_credential
CREATE TABLE flink_link_credential (
    scope            TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    link_id          TEXT NOT NULL,
    auth_user        TEXT NOT NULL DEFAULT '',
    auth_password_enc TEXT NOT NULL DEFAULT '',
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (scope, link_id),
    FOREIGN KEY (scope, link_id) REFERENCES flink_link(scope, id) ON DELETE CASCADE
);

-- [table] flink_metrics
CREATE TABLE flink_metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scope        TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    link_id      TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);

-- [table] host_agent
CREATE TABLE host_agent (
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

-- [table] host_assets
CREATE TABLE host_assets (
    scope        TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    ip           TEXT NOT NULL,
    type         TEXT NOT NULL DEFAULT '未知',
    environment  TEXT NOT NULL DEFAULT '未知',
    notes        TEXT NOT NULL DEFAULT '',
    updated_at   TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, collection_method TEXT NOT NULL DEFAULT 'ssh',
    PRIMARY KEY (scope, ip)
);

-- [table] host_credential
CREATE TABLE host_credential (
    scope         TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    username      TEXT NOT NULL DEFAULT 'root',
    password_enc  TEXT NOT NULL DEFAULT '',
    key_path_enc  TEXT NOT NULL DEFAULT '',
    updated_at    TEXT NOT NULL, port INTEGER NOT NULL DEFAULT 22,
    PRIMARY KEY (scope)
);

-- [table] host_credential_override
CREATE TABLE host_credential_override (
    scope        TEXT NOT NULL,
    ip           TEXT NOT NULL,
    username     TEXT NOT NULL DEFAULT 'root',
    password_enc TEXT NOT NULL DEFAULT '',
    key_path_enc TEXT NOT NULL DEFAULT '',
    updated_at   TEXT NOT NULL, port INTEGER NOT NULL DEFAULT 22,
    PRIMARY KEY (scope, ip),
    FOREIGN KEY (scope, ip) REFERENCES host_assets(scope, ip) ON DELETE CASCADE
);

-- [table] host_metrics
CREATE TABLE host_metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scope        TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    ip           TEXT NOT NULL,
    metric       TEXT NOT NULL,
    value        REAL,
    text_value   TEXT,
    collected_at TEXT NOT NULL
);

-- [table] http_target
CREATE TABLE http_target (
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

-- [table] inspection_run
CREATE TABLE "inspection_run" (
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
, notified_at TEXT);

-- [table] item_result
CREATE TABLE item_result (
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

-- [table] k8s_check
CREATE TABLE k8s_check (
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

-- [table] k8s_cluster
CREATE TABLE k8s_cluster (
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

-- [table] k8s_cluster_credential
CREATE TABLE k8s_cluster_credential (
    scope      TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id TEXT NOT NULL,
    token_enc  TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (scope, cluster_id),
    FOREIGN KEY (scope, cluster_id) REFERENCES k8s_cluster(scope, id) ON DELETE CASCADE
);

-- [table] k8s_entry_service
CREATE TABLE k8s_entry_service (
    scope      TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id TEXT NOT NULL,
    ident      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, cluster_id, ident),
    FOREIGN KEY (scope, cluster_id) REFERENCES k8s_cluster(scope, id) ON DELETE CASCADE
);

-- [table] k8s_expect_empty
CREATE TABLE k8s_expect_empty (
    scope      TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id TEXT NOT NULL,
    ident      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, cluster_id, ident),
    FOREIGN KEY (scope, cluster_id) REFERENCES k8s_cluster(scope, id) ON DELETE CASCADE
);

-- [table] k8s_metrics
CREATE TABLE k8s_metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scope        TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id   TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);

-- [table] llm_model
CREATE TABLE llm_model (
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

-- [table] llm_provider
CREATE TABLE llm_provider (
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

-- [table] log_api_daily
CREATE TABLE log_api_daily (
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

-- [table] log_error_snapshot
CREATE TABLE log_error_snapshot (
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

-- [table] membership
CREATE TABLE membership (
    user_id    TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    role_code  TEXT NOT NULL REFERENCES role(code),
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, project_id),
    CHECK (role_code <> 'superadmin')
);

-- [table] metric_timeseries
CREATE TABLE metric_timeseries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id   TEXT    NOT NULL,
    scope        TEXT    NOT NULL,           -- 'host' | 'db_instance'
    scope_id     TEXT    NOT NULL,           -- 主机 IP 或数据库实例标识
    metric_name  TEXT    NOT NULL,           -- 指标名（如 cpu_usage, slow_sql_count）
    metric_value REAL    NOT NULL,           -- 指标值
    collected_at TEXT    NOT NULL,           -- 采集时间（ISO8601）
    created_at   TEXT    NOT NULL
);

-- [table] ops_todo
CREATE TABLE ops_todo (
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
, notified_at TEXT NOT NULL DEFAULT '');

-- [table] project
CREATE TABLE project (
    slug               TEXT PRIMARY KEY,
    project_id         TEXT NOT NULL UNIQUE,
    name               TEXT NOT NULL,
    customer           TEXT NOT NULL DEFAULT '',
    note               TEXT NOT NULL DEFAULT '',
    enabled            INTEGER NOT NULL DEFAULT 1,
    feishu_webhook_enc TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
, schedule_enabled INTEGER NOT NULL DEFAULT 0, schedule_time TEXT NOT NULL DEFAULT '02:00', schedule_last_run_at TEXT NOT NULL DEFAULT '', schedule_last_ok INTEGER NOT NULL DEFAULT 0, schedule_last_failed INTEGER NOT NULL DEFAULT 0, schedule_last_error TEXT NOT NULL DEFAULT '', inspect_last_run_at TEXT NOT NULL DEFAULT '', inspect_last_error TEXT NOT NULL DEFAULT '', smtp_host TEXT NOT NULL DEFAULT '', smtp_port INTEGER NOT NULL DEFAULT 465, smtp_user TEXT NOT NULL DEFAULT '', smtp_password_enc TEXT NOT NULL DEFAULT '', smtp_from TEXT NOT NULL DEFAULT '', smtp_use_tls INTEGER NOT NULL DEFAULT 1, smtp_recipients TEXT NOT NULL DEFAULT '', schedule_frequency TEXT NOT NULL DEFAULT 'daily', weekly_report_enabled INTEGER NOT NULL DEFAULT 0, weekly_report_day INTEGER NOT NULL DEFAULT 1, weekly_report_time TEXT NOT NULL DEFAULT '08:00', weekly_report_last_run_at TEXT NOT NULL DEFAULT '', weekly_report_last_error TEXT NOT NULL DEFAULT '', api_daily_last_run_at TEXT NOT NULL DEFAULT '', api_daily_last_error TEXT NOT NULL DEFAULT '', sync_check_enabled INTEGER NOT NULL DEFAULT 0, sync_check_time TEXT NOT NULL DEFAULT '03:30', sync_check_last_run_at TEXT NOT NULL DEFAULT '', sync_check_last_error TEXT NOT NULL DEFAULT '', llm_model_id TEXT NOT NULL DEFAULT '');

-- [table] rocketmq_check
CREATE TABLE rocketmq_check (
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

-- [table] rocketmq_cluster
CREATE TABLE rocketmq_cluster (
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

-- [table] rocketmq_cluster_credential
CREATE TABLE rocketmq_cluster_credential (
    scope                 TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id            TEXT NOT NULL,
    dashboard_user        TEXT NOT NULL DEFAULT '',
    ks_token_enc          TEXT NOT NULL DEFAULT '',
    dashboard_password_enc TEXT NOT NULL DEFAULT '',
    updated_at            TEXT NOT NULL,
    PRIMARY KEY (scope, cluster_id),
    FOREIGN KEY (scope, cluster_id) REFERENCES rocketmq_cluster(scope, id) ON DELETE CASCADE
);

-- [table] rocketmq_metrics
CREATE TABLE rocketmq_metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scope        TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    cluster_id   TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);

-- [table] role
CREATE TABLE role (
    code        TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    is_builtin  INTEGER NOT NULL DEFAULT 1,
    rank        INTEGER NOT NULL DEFAULT 0
);

-- [table] schema_version
CREATE TABLE schema_version (
  version    INTEGER PRIMARY KEY,
  name       TEXT NOT NULL,
  applied_at TEXT NOT NULL
);

-- [table] session
CREATE TABLE session (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    csrf_token  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    ip          TEXT NOT NULL DEFAULT '',
    user_agent  TEXT NOT NULL DEFAULT '',
    revoked     INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    reauth_at   TEXT NOT NULL DEFAULT ''   -- 迁移 0041：M2 高风险操作的再鉴别时刻
);

-- [table] slow_sql_history
CREATE TABLE "slow_sql_history" (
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

-- [table] sync_check_run
CREATE TABLE sync_check_run (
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

-- [table] sync_check_table_result
CREATE TABLE sync_check_table_result (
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

-- [table] sync_pair
CREATE TABLE sync_pair (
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

-- [table] system_health
CREATE TABLE system_health (
    key         TEXT PRIMARY KEY,
    value_text  TEXT NOT NULL DEFAULT '',
    value_at    TEXT NOT NULL DEFAULT '',
    notified_at TEXT NOT NULL DEFAULT ''
);

-- [table] user
CREATE TABLE user (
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
, default_project TEXT NOT NULL DEFAULT '');

-- [table] zk_metrics
CREATE TABLE zk_metrics (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scope        TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    node_id      TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);

-- [index] idx_ai_advice_created
CREATE INDEX idx_ai_advice_created ON ai_slow_sql_advice(created_at);

-- [index] idx_ai_advice_scope_digest
CREATE INDEX idx_ai_advice_scope_digest ON ai_slow_sql_advice(scope, sql_digest);

-- [index] idx_ai_diagnosis_created
CREATE INDEX idx_ai_diagnosis_created
    ON ai_slow_sql_diagnosis(created_at);

-- [index] idx_ai_diagnosis_scope_digest
CREATE INDEX idx_ai_diagnosis_scope_digest
    ON ai_slow_sql_diagnosis(scope, sql_digest);

-- [index] idx_ai_interpretation_key
CREATE INDEX idx_ai_interpretation_key
    ON ai_interpretation(scope, kind, ref_key, id);

-- [index] idx_alert_records_scope_ip_metric
CREATE INDEX idx_alert_records_scope_ip_metric ON alert_records(scope, ip, metric);

-- [index] idx_alert_records_scope_time
CREATE INDEX idx_alert_records_scope_time ON alert_records(scope, triggered_at DESC);

-- [index] idx_alert_records_status
CREATE INDEX idx_alert_records_status ON alert_records(scope, status);

-- [index] idx_alert_rules_scope
CREATE INDEX idx_alert_rules_scope ON alert_rules(scope);

-- [index] idx_api_token_user
CREATE INDEX idx_api_token_user ON api_token(user_id, revoked_at);

-- [index] idx_audit_at
CREATE INDEX idx_audit_at ON audit_log(at DESC);

-- [index] idx_cmdb_asset_scope
CREATE INDEX idx_cmdb_asset_scope ON cmdb_asset(scope);

-- [index] idx_cmdb_relation_to
CREATE INDEX idx_cmdb_relation_to ON cmdb_relation(scope, to_id);

-- [index] idx_db_instance_project
CREATE INDEX idx_db_instance_project ON db_instance(project_id);

-- [index] idx_flink_check_query
CREATE INDEX idx_flink_check_query
    ON flink_check(scope, link_id, collected_at);

-- [index] idx_flink_link_scope
CREATE INDEX idx_flink_link_scope ON flink_link(scope);

-- [index] idx_flink_metrics_query
CREATE INDEX idx_flink_metrics_query
    ON flink_metrics(scope, link_id, collected_at);

-- [index] idx_host_agent_token
CREATE UNIQUE INDEX idx_host_agent_token
    ON host_agent (token_hash) WHERE token_hash <> '';

-- [index] idx_http_target_project
CREATE INDEX idx_http_target_project ON http_target(project_id);

-- [index] idx_inspection_run_project
CREATE INDEX idx_inspection_run_project
    ON inspection_run(project_slug, started_at DESC);

-- [index] idx_item_result_run
CREATE INDEX idx_item_result_run ON item_result(run_id, ordinal);

-- [index] idx_k8s_check_query
CREATE INDEX idx_k8s_check_query
    ON k8s_check(scope, cluster_id, collected_at);

-- [index] idx_k8s_cluster_scope
CREATE INDEX idx_k8s_cluster_scope ON k8s_cluster(scope);

-- [index] idx_k8s_metrics_query
CREATE INDEX idx_k8s_metrics_query
    ON k8s_metrics(scope, cluster_id, collected_at);

-- [index] idx_llm_model_default
CREATE UNIQUE INDEX idx_llm_model_default
    ON llm_model(is_default) WHERE is_default = 1;

-- [index] idx_llm_model_provider
CREATE INDEX idx_llm_model_provider ON llm_model(provider_id);

-- [index] idx_log_api_daily_day
CREATE INDEX idx_log_api_daily_day ON log_api_daily(scope, gen_day);

-- [index] idx_log_snap_proj_day
CREATE INDEX idx_log_snap_proj_day
    ON log_error_snapshot(project_slug, gen_day);

-- [index] idx_log_snap_run
CREATE UNIQUE INDEX idx_log_snap_run
    ON log_error_snapshot(run_id, instance_uuid, gen_day);

-- [index] idx_membership_project
CREATE INDEX idx_membership_project ON membership(project_id);

-- [index] idx_metric_ts_cleanup
CREATE INDEX idx_metric_ts_cleanup
    ON metric_timeseries(collected_at);

-- [index] idx_metric_ts_query
CREATE INDEX idx_metric_ts_query
    ON metric_timeseries(project_id, scope, scope_id, metric_name, collected_at);

-- [index] idx_metrics_scope_ip_time
CREATE INDEX idx_metrics_scope_ip_time ON host_metrics (scope, ip, collected_at);

-- [index] idx_ops_todo_open
CREATE UNIQUE INDEX idx_ops_todo_open
    ON ops_todo(project_id, source_kind, source_key) WHERE status != 'resolved';

-- [index] idx_ops_todo_project
CREATE INDEX idx_ops_todo_project
    ON ops_todo(project_id, status, updated_at DESC);

-- [index] idx_rocketmq_check_query
CREATE INDEX idx_rocketmq_check_query
    ON rocketmq_check(scope, cluster_id, collected_at);

-- [index] idx_rocketmq_cluster_scope
CREATE INDEX idx_rocketmq_cluster_scope ON rocketmq_cluster(scope);

-- [index] idx_rocketmq_metrics_query
CREATE INDEX idx_rocketmq_metrics_query
    ON rocketmq_metrics(scope, cluster_id, collected_at);

-- [index] idx_session_expires
CREATE INDEX idx_session_expires ON session(expires_at);

-- [index] idx_session_user
CREATE INDEX idx_session_user ON session(user_id);

-- [index] idx_ssh_digest
CREATE INDEX idx_ssh_digest   ON slow_sql_history(sql_digest);

-- [index] idx_ssh_instance
CREATE INDEX idx_ssh_instance ON slow_sql_history(instance_id);

-- [index] idx_ssh_run
CREATE INDEX idx_ssh_run      ON slow_sql_history(run_id);

-- [index] idx_sync_check_run_scope
CREATE INDEX idx_sync_check_run_scope ON sync_check_run(scope, id);

-- [index] idx_sync_check_table_run
CREATE INDEX idx_sync_check_table_run ON sync_check_table_result(run_id);

-- [index] idx_sync_pair_scope
CREATE INDEX idx_sync_pair_scope ON sync_pair(scope, enabled);

-- [index] idx_zk_metrics_query
CREATE INDEX idx_zk_metrics_query
    ON zk_metrics(scope, node_id, collected_at);

-- =============================================================================
-- 迁移 0041：职责分离（M2，2026-12-01）
-- =============================================================================

-- [table] user_global_role（一人一职责：PRIMARY KEY(user_id)）
CREATE TABLE user_global_role (
    user_id     TEXT PRIMARY KEY REFERENCES user(id) ON DELETE CASCADE,
    role_code   TEXT NOT NULL CHECK (role_code IN
                    ('system_admin','security_admin','audit_admin')),
    granted_by  TEXT NOT NULL DEFAULT '',
    granted_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- [index] idx_global_role_code
CREATE INDEX idx_global_role_code ON user_global_role(role_code);

-- [table] approval_request（申请/审批/执行共用一行；target/requested/decided 无外键）
CREATE TABLE approval_request (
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

-- [index] idx_approval_pending
CREATE INDEX idx_approval_pending ON approval_request(status, expires_at);

-- [index] idx_approval_target
CREATE INDEX idx_approval_target
    ON approval_request(kind, target_user_id, status);

-- =============================================================================
-- 种子数据（迁移 0001 自带；若不用 iims-server init 而纯 SQL 建库，请执行）
-- =============================================================================
-- INSERT INTO role(code, name, description, is_builtin, rank) VALUES
--   ('superadmin',    '超级管理员', '全部权限：用户、项目授权与全局设置仅此角色可操作', 1, 30),
--   ('project_admin', '项目管理员', '被授权项目内的检查项、调度与飞书通知配置，可触发与停止巡检', 1, 20),
--   ('operator',      '巡检执行者', '被授权项目内可触发/停止巡检、查看与下载报告', 1, 10),
--   ('viewer',        '只读访客',   '被授权项目内只能查看与下载报告', 1, 0);
