"""服务端数据库：连接 pragma、迁移、幂等、降级保护、库层约束。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from iims_server import db, migrations, paths


def _migrated(tmp_path) -> sqlite3.Connection:
    conn = db.connect(tmp_path / "iims.db")
    db.migrate(conn)
    return conn


def _insert_user(conn, user_id: str = "u1") -> None:
    conn.execute(
        "INSERT INTO user(id, username, password_json, created_at) VALUES (?,?,?,?)",
        (user_id, f"user-{user_id}", "{}", "2026-09-14T00:00:00"),
    )


_STAMP = "2026-09-16T00:00:00"


def _insert_project(conn, slug: str, project_id: str | None = None) -> None:
    conn.execute(
        "INSERT INTO project(slug, project_id, name, created_at, updated_at) VALUES (?,?,?,?,?)",
        (slug, project_id if project_id is not None else f"pid-{slug}", slug, _STAMP, _STAMP),
    )


def _insert_target(conn, item_id: str, project_id: str, name: str) -> None:
    conn.execute(
        "INSERT INTO http_target(id, project_id, name, url, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        (item_id, project_id, name, "https://example.test/", _STAMP, _STAMP),
    )


def _insert_instance(
    conn, item_id: str, project_id: str, name: str, *, database: str = ""
) -> None:
    conn.execute(
        "INSERT INTO db_instance"
        "(id, project_id, name, kind, host, port, database, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (item_id, project_id, name, "redis", "127.0.0.1", 6379, database, _STAMP, _STAMP),
    )


# ---------- paths：按调用时读环境变量 ----------

def test_paths_respect_env(monkeypatch, tmp_path):
    monkeypatch.setenv("IIMS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(tmp_path / "etc" / "secret.key"))
    assert paths.data_dir() == tmp_path / "data"
    assert paths.db_file() == tmp_path / "data" / "iims.db"
    assert paths.reports_dir() == tmp_path / "data" / "reports"
    assert paths.secret_key_file() == tmp_path / "etc" / "secret.key"


def test_secret_key_default_is_outside_data_dir(monkeypatch, tmp_path):
    """密钥默认在 /etc/iims（与数据分开放）——这是规格 §6.2 的硬要求。"""
    monkeypatch.setenv("IIMS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("IIMS_SECRET_KEY_PATH", raising=False)
    assert paths.secret_key_file() == Path("/etc/iims/secret.key")


# ---------- 连接 ----------

def test_connect_sets_pragmas(tmp_path):
    conn = db.connect(tmp_path / "iims.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_connect_creates_missing_parent_dir(tmp_path):
    conn = db.connect(tmp_path / "nested" / "iims.db")
    assert conn.execute("SELECT 1").fetchone()[0] == 1


# ---------- 迁移 ----------

def test_schema_version_is_zero_on_fresh_db(tmp_path):
    assert db.schema_version(db.connect(tmp_path / "iims.db")) == 0


def test_migrate_creates_identity_tables(tmp_path):
    conn = _migrated(tmp_path)
    names = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "user", "role", "membership", "session", "audit_log", "app_setting", "schema_version"
    } <= names


def test_migrate_returns_latest_and_is_idempotent(tmp_path):
    conn = _migrated(tmp_path)
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    assert db.migrate(conn) == db.SCHEMA_VERSION  # 再跑一次不报错
    assert conn.execute("SELECT COUNT(*) AS c FROM role").fetchone()["c"] == 4


def test_role_seeds_are_the_four_builtin_roles(tmp_path):
    conn = _migrated(tmp_path)
    codes = [
        row["code"]
        for row in conn.execute("SELECT code FROM role ORDER BY rank DESC")
    ]
    assert codes == ["superadmin", "project_admin", "operator", "viewer"]


def test_migrate_rejects_newer_schema(tmp_path):
    """降级保护：库比程序新 → 拒绝启动，而不是带着半懂的 schema 跑。"""
    conn = _migrated(tmp_path)
    conn.execute(
        "INSERT INTO schema_version(version, name, applied_at) VALUES (?,?,?)",
        (db.SCHEMA_VERSION + 1, "from-the-future", "2030-01-01T00:00:00"),
    )
    with pytest.raises(db.SchemaTooNewError):
        db.migrate(conn)


def test_migrate_v1_to_v2_adds_projects_and_items(tmp_path):
    """v1 库升到最新：新表 + S1 遗留的两条索引都在，0001 的数据原样保留，重复迁移幂等。

    用 ``migrate(conn, target=1)`` 造"线上已跑过 0001 的旧库"——走的是真实的已发布脚本，
    而不是把 0001 另抄一遍（抄的那份迟早与 ``_M0001_IDENTITY`` 漂移）。
    """
    conn = db.connect(tmp_path / "iims.db")
    assert db.migrate(conn, target=1) == 1
    _insert_user(conn)
    conn.execute(
        "INSERT INTO membership(user_id, project_id, role_code, created_at) "
        "VALUES ('u1','p-0001','viewer','2026-09-14T00:00:00')"
    )
    conn.execute("INSERT INTO audit_log(at, action) VALUES ('2026-09-14T00:00:00','login')")

    assert db.migrate(conn) == db.SCHEMA_VERSION  # v15 慢 SQL 历史表 巡检调度列 + triggered_by 可空，v12 主机上报（agent）
    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert {
        "project", "http_target", "db_instance",
        "host_assets", "host_metrics", "host_credential", "host_credential_override",
    } <= tables
    # 1…12 + 15 都在：升级不是"跳到最新"，历史版本记录保留。
# 注意：v13、v14 暂未发布（直接跳到 v15），所以缺两行；将来补 v13/v14 时这行也要扩。
    versions = [row["version"] for row in conn.execute("SELECT version FROM schema_version")]
    # 1...N 全部在：升级不是"跳到最新"，历史版本记录保留
    # （v13/v14 暂未发布，但 M16 加进来了；将来补 v13/v14 时此断言自然覆盖）
    assert sorted(versions) == [m.version for m in __import__("iims_server.migrations", fromlist=["MIGRATIONS"]).MIGRATIONS]
    # S1 遗留的两条索引只能靠新迁移补（0001 已发布，绝不回改）
    indexes = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert {"idx_session_expires", "idx_membership_project", "idx_metrics_scope_ip_time"} <= indexes
    # 0001 的数据原样还在
    assert conn.execute("SELECT COUNT(*) AS c FROM user").fetchone()["c"] == 1
    assert conn.execute("SELECT COUNT(*) AS c FROM membership").fetchone()["c"] == 1
    assert conn.execute("SELECT COUNT(*) AS c FROM audit_log").fetchone()["c"] == 1
    # 幂等：再跑一次不新增 schema_version 行、也不报错
    assert db.migrate(conn) == db.SCHEMA_VERSION
    assert conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION


def test_transaction_commits_and_rolls_back(tmp_path):
    conn = _migrated(tmp_path)
    with db.transaction(conn):
        conn.execute("INSERT INTO app_setting(key, value) VALUES ('a','1')")
    with pytest.raises(RuntimeError):
        with db.transaction(conn):
            conn.execute("INSERT INTO app_setting(key, value) VALUES ('b','2')")
            raise RuntimeError("boom")
    keys = [row["key"] for row in conn.execute("SELECT key FROM app_setting")]
    assert keys == ["a"]


def test_migrate_failure_rolls_back_the_whole_script(tmp_path, monkeypatch):
    """脚本中途失败必须整段回滚，且不能把悬挂事务留在连接上。

    ``executescript`` 不会因为脚本出错就替你回滚：失败后事务仍开着、写锁不释放，
    下一次 ``executescript`` 还会先把这份半成品迁移**隐式提交**掉——对非幂等迁移
    （如 ``ALTER TABLE ADD COLUMN``）来说，重跑必挂。这里断言连接被清干净、
    写锁已释放（另一个连接能立刻拿到写锁）。
    """
    conn = db.connect(tmp_path / "iims.db")
    broken = migrations.Migration(
        1,
        "broken",
        "BEGIN;\n"
        "CREATE TABLE half(x INTEGER);\n"
        "THIS IS NOT SQL;\n"
        "COMMIT;\n",
    )
    monkeypatch.setattr(db, "MIGRATIONS", (broken,))
    with pytest.raises(sqlite3.OperationalError):
        db.migrate(conn)

    assert conn.in_transaction is False  # 没有悬挂事务
    assert db.schema_version(conn) == 0  # 半成品没有落盘
    assert conn.execute(
        "SELECT COUNT(*) AS c FROM sqlite_master WHERE name='half'"
    ).fetchone()["c"] == 0
    other = db.connect(tmp_path / "iims.db")  # 写锁已释放，否则这里会等满 busy_timeout
    with db.transaction(other):
        other.execute("CREATE TABLE probe(x INTEGER)")


# ---------- 库层约束（把"无意义的状态"挡在库外） ----------

def test_foreign_keys_are_enforced(tmp_path):
    conn = _migrated(tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO session(id, user_id, csrf_token, expires_at, created_at) "
            "VALUES ('s1','nobody','c','2030-01-01T00:00:00','2026-09-14T00:00:00')"
        )


def test_membership_rejects_superadmin_role(tmp_path):
    """超管是用户级标志，不是项目角色（见计划 §0.1）——库层直接挡住。"""
    conn = _migrated(tmp_path)
    _insert_user(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO membership(user_id, project_id, role_code, created_at) "
            "VALUES ('u1','p-0001','superadmin','2026-09-14T00:00:00')"
        )


def test_membership_accepts_the_three_project_roles(tmp_path):
    conn = _migrated(tmp_path)
    _insert_user(conn)
    for index, role in enumerate(("project_admin", "operator", "viewer")):
        conn.execute(
            "INSERT INTO membership(user_id, project_id, role_code, created_at) "
            "VALUES ('u1', ?, ?, '2026-09-14T00:00:00')",
            (f"p-{index:04d}", role),
        )
    assert conn.execute("SELECT COUNT(*) AS c FROM membership").fetchone()["c"] == 3


def test_username_is_unique(tmp_path):
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO user(id, username, password_json, created_at) VALUES (?,?,?,?)",
            ("u2", "user-u1", "{}", "2026-09-14T00:00:00"),
        )


def test_schema_shape_is_exactly_expected_at_v6(tmp_path):
    """把 schema 形状钉死（精确集合，不是子集）：**加表/加索引必须显式更新本条**。

    S1 特意把它从"子集"收紧成"相等"，就是为了让后续加表时绕不过这一步；
    ``audit_log`` 的 AUTOINCREMENT 会建内部表 ``sqlite_sequence``，所以必须过滤
    ``sqlite_%``（UNIQUE 约束生成的 ``sqlite_autoindex_*`` 也一并被筛掉）。

    名字里的版本号要跟着 ``db.SCHEMA_VERSION`` 走：v3 加了两张主机监控表、
    v4 加了 ``host_credential``、v5 加了 ``host_credential_override``（名字曾长期停在 v2，
    容易让人以为当前形状是 10 张表）；v6 只给 ``project`` 加 6 个 ``schedule_*`` 列、
    不动表集合与索引集合；v9 加了 ``inspection_run`` 与索引 ``idx_inspection_run_project``
    （S3 巡检执行器）；v10 加了 ``item_result``；v11 只给 ``project`` 加两列巡检调度、
    不动表集合；v12 加 ``host_assets.collection_method`` 与 ``host_agent`` 表
    及唯一索引 ``idx_host_agent_token``；v17 加 ``alert_rules`` / ``alert_records``；
    v18 加 ``metric_timeseries``（B1 时序指标）与 ``alert_records.status`` 列
    及 ``idx_alert_records_status`` 索引（B8 告警状态）；v25 加 ``cmdb_asset`` /
    ``cmdb_relation``（CMDB 资产台账，引用层：元数据 + 关系，弱引用六类源资产）；
    v49 加 ``user_email_token`` / ``system_smtp`` 及三个邮件索引；v50 加
    ``rate_limit_hit``（匿名页限流账本持久化，Issue #6 A1）与
    ``idx_rate_limit_hit_key`` / ``idx_rate_limit_hit_time`` 两个索引。
    """
    conn = _migrated(tmp_path)
    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert tables == {
        "user", "role", "membership", "session", "audit_log", "app_setting", "schema_version",
        "project", "http_target", "db_instance",
        "host_assets", "host_metrics", "host_credential", "host_credential_override",
        "inspection_run", "item_result",
        # v12：主机上报（agent 心跳）的令牌与状态
        "host_agent",
        # v15：慢 SQL 历史表（项目级 Top10 监控）
        "slow_sql_history",
        # v17：告警规则与告警记录表（趋势基线 v1.1 + 主动告警 v1.1）
        "alert_rules", "alert_records",
        # v18：时序指标表（B1，趋势基线）
        "metric_timeseries",
        # v22：Flink CDC 数据同步链路巡检（车道 a：check 只由轮次写、metrics 只装裸值；
        # ZK 端点唯一权威是 flink_link.zk_endpoints，不单建 zk_node）
        "flink_link", "flink_link_credential", "flink_check", "flink_metrics", "zk_metrics",
        # v23：RocketMQ 集群巡检（集群配置 + 凭据密文 + 轮次结论 + 定时裸指标）
        "rocketmq_cluster", "rocketmq_cluster_credential", "rocketmq_check", "rocketmq_metrics",
        # v24：K8s 集群巡检（集群连接与范围配置 + 两份人工事实白名单 + 凭据密文
        # + 轮次命中集[无 verdict 列，结论现算] + 定时裸指标）
        "k8s_cluster", "k8s_expect_empty", "k8s_entry_service",
        "k8s_cluster_credential", "k8s_check", "k8s_metrics",
        # v25：CMDB 资产台账（定位 A 纯引用层：台账只存业务元数据 + 关系，
        # 弱引用六类源资产；名称与结论现算不落库）
        "cmdb_asset", "cmdb_relation",
        # v27：日志错误快照（随巡检轮次落库；趋势/告警/首屏快照的唯一数据源；
        # 合入 develop 时从 26 重编号为 27——26 已被 weekly_report_email 占用）
        "log_error_snapshot",
        # v28：服务端自监控 KV 状态表（每检查项一行 upsert，非追加型不进 retention）
        "system_health",
        # v29：运维待办（巡检 fail 对象自动生成工作项，人工认领/关闭闭环）
        "ops_todo",
        # v31：OpenAPI Token（用户自有的只读机器凭据，只存 sha256）
        "api_token",
        # v32：接口调用分析聚合表（夜间跑批写入；api='' 的"未记录路径"组刻意保留）
        "log_api_daily",
        # v33：数据同步对账——链路配置（非追加型）+ 对账轮次与表级明细（追加型，进 retention）
        "sync_pair", "sync_check_run", "sync_check_table_result",
        # v34：AI 解读缓存（S1 轮次摘要 / S2 告警与待办解读；追加型，进 retention）
        "ai_interpretation",
        # v35：AI 慢 SQL 优化建议（追加型，幂等键 scope+digest+input_hash，进 retention；
        # rebase 重编号：原 0034 与 ai_interpretation 撞号，让位顺延为 0035）
        "ai_slow_sql_advice",
        # v37：慢 SQL 告警增强——明细快照（alert_id 主键 + FK 级联随 alert_records 删，
        # 不进 retention）+ AI 深度诊断缓存（追加型，进 retention）
        "alert_slow_sql_snapshot", "ai_slow_sql_diagnosis",
        # v38：大模型供应商界面配置——供应商 / 模型清单两张全局配置表
        # （upsert 型，不进 retention）；模型清单挂在供应商下、级联删除
        "llm_provider", "llm_model",
        # v40：组合鉴别（M1）——因子（一账号一行，含候选种子与重置执行人）、
        # 恢复码摘要、一次性绑定许可、登录/绑定/再鉴别挑战
        "user_mfa_factor", "mfa_recovery_code", "mfa_bind_permit", "mfa_challenge",
        # v41：职责分离（M2）——一人一职责的全局职责表 + 申请/审批/执行共用的审批记录表
        # （session.reauth_at 只加列，不改表集合）
        "user_global_role", "approval_request",
        # v49：邮箱绑定 + 邮件令牌 + 系统级 SMTP（密码重置 / 邮箱核验邮件）
        "user_email_token", "system_smtp",
        # v50：匿名页限流账本持久化（Issue #6 A1；滑动窗口记账，行只活在窗口内）
        "rate_limit_hit",
        # v51：项目部署台账、模板、冻结订单、运行、日志与健康登记
        "deploy_app", "deploy_environment", "deploy_artifact", "deploy_target", "deploy_template",
        "deploy_order", "deploy_order_target", "deploy_run", "deploy_run_log", "deploy_run_health",
        # v52：统一部署资源（线下 VM / 线上云资源）与需求单资源快照
        "deploy_resource", "deploy_order_resource",
        # v53：按项目、IP 和端口保存 SSH 主机信任
        "host_key_trust",
    }
    indexes = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert indexes == {
        "idx_session_user", "idx_audit_at",
        "idx_http_target_project", "idx_db_instance_project",
        "idx_session_expires", "idx_membership_project",
        "idx_metrics_scope_ip_time", "idx_inspection_run_project",
        "idx_item_result_run",
        # v12：令牌的**写约束**（同一令牌不绑两台机器）。注意它是**部分**唯一索引：
        # SQLite 不认为 `token_hash = ?` 蕴含 `token_hash <> ''`，所以只有查询里带上
        # `AND token_hash <> ''`（见 `dao/host_agent.find_by_token_hash`）才会被当查找路径用。
        "idx_host_agent_token",
        # v15：慢 SQL 历史表查询索引
        "idx_ssh_run", "idx_ssh_instance", "idx_ssh_digest",
        # v17：告警规则与告警记录表索引
        "idx_alert_rules_scope", "idx_alert_records_scope_time", "idx_alert_records_scope_ip_metric",
        # v18：metric_timeseries 查询与清理索引 + alert_records 状态筛选索引
        "idx_metric_ts_query", "idx_metric_ts_cleanup", "idx_alert_records_status",
        # v22：Flink 链路 / 轮次结论 / 裸指标 / ZK 裸指标的查询索引
        "idx_flink_link_scope", "idx_flink_check_query", "idx_flink_metrics_query",
        "idx_zk_metrics_query",
        # v23：RocketMQ 集群 / 轮次结论 / 裸指标的查询索引
        "idx_rocketmq_cluster_scope", "idx_rocketmq_check_query",
        "idx_rocketmq_metrics_query",
        # v24：K8s 集群 / 轮次命中集 / 裸指标的查询索引
        "idx_k8s_cluster_scope", "idx_k8s_check_query", "idx_k8s_metrics_query",
            # v25：CMDB 台账行 scope 索引 + 关系反向（入边）查询索引
            "idx_cmdb_asset_scope", "idx_cmdb_relation_to",
            # v26：日志错误快照——(project, day) 首屏查询 + (run, instance, day) 幂等 upsert
            "idx_log_snap_proj_day", "idx_log_snap_run",
            # v32：接口调用分析聚合表的按日查询索引
            "idx_log_api_daily_day",
            # v33：数据同步对账——链路 (scope, enabled) 候选查询 + 轮次/明细的 scope/run 查询
            "idx_sync_pair_scope", "idx_sync_check_run_scope", "idx_sync_check_table_run",
            # v34：AI 建议——(scope, digest) 下钻 + 按时间清理
            "idx_ai_advice_scope_digest", "idx_ai_advice_created",
            # v29：运维待办——(project, status, updated_at) 列表查询 +
            # (project, kind, key) WHERE status != 'resolved' 部分唯一（同对象至多一行未结）
            "idx_ops_todo_project", "idx_ops_todo_open",
            # v31：OpenAPI Token——(user, revoked) 列表查询（token_hash 的 UNIQUE 是
            # sqlite_autoindex，不在本扫描范围）
            "idx_api_token_user",
            # v34：AI 解读缓存——(scope, kind, ref_key, id) 最新一行查询
            "idx_ai_interpretation_key",
            # v37：AI 深度诊断缓存——(scope, digest) 下钻 + 按时间清理
            "idx_ai_diagnosis_scope_digest", "idx_ai_diagnosis_created",
            # v38：模型清单——供应商下查询 + 全局默认部分唯一（至多一个）
            "idx_llm_model_provider", "idx_llm_model_default",
            # v40：组合鉴别——按用户找许可/挑战 + 按到期清理（过期行由 clear_expired 扫）
            "idx_mfa_permit_user", "idx_mfa_permit_expires",
            "idx_mfa_challenge_user", "idx_mfa_challenge_expires",
            # v41：职责分离——按职责统计有效人员 + 待审/按目标查申请
            "idx_global_role_code", "idx_approval_pending", "idx_approval_target",
            # v49：邮箱唯一（lower(email) 表达式索引，多个 NULL 互不冲突）+
            # 邮件令牌按用户查 / 按哈希唯一查
            "idx_user_email", "idx_user_email_token_user", "idx_user_email_token_hash",
            # v50：限流账本按 (kind,key,hit_at) 计数 + 按 hit_at 惰性清理
            "idx_rate_limit_hit_key", "idx_rate_limit_hit_time",
            # v52：统一部署资源的类别检索与订单资源引用
            "idx_deploy_resource_class", "idx_deploy_order_resource_reference",
            # v51：台账引用、订单、运行和级联子表
            "idx_deploy_app_parent", "idx_deploy_target_environment", "idx_deploy_target_asset",
            "idx_deploy_template_app", "idx_deploy_order_requested", "idx_deploy_order_retention",
            "idx_deploy_order_template", "idx_deploy_order_target_reference", "idx_deploy_run_order",
            "idx_deploy_run_app_env", "idx_deploy_run_log_run", "idx_deploy_run_health_run",
        }
    # 列集合比表集合更容易被漏掉：`ALTER TABLE … ADD COLUMN` 加列不改表集合，
    # 只钉表集合的话"v5 没加 enabled"会静默通过。
    host_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(host_assets)")
    }
    assert host_columns == {
        "scope", "ip", "type", "environment", "notes", "updated_at", "enabled",
        "collection_method",
    }
    # ⚠️ 只断言"列名存在"不够：一个可空的 `enabled`（漏写 NOT NULL）能同时骗过上面两条断言，
    # 而 `bool(NULL)` 是 False ⇒ 某天有人写进 NULL 就静默停用该主机。用 pragma 把**列契约**
    # 也钉住（与 tests/test_server_host_credential.py 钉 `dflt_value` 同一手法）。
    enabled_column = next(
        row for row in conn.execute("PRAGMA table_info(host_assets)")
        if row["name"] == "enabled"
    )
    assert (enabled_column["notnull"], enabled_column["dflt_value"]) == (1, "1")
    # `collection_method` 的**列契约**：NOT NULL + 默认 'ssh'（升级后零行为变化的那一条）。
    collection_column = next(
        row for row in conn.execute("PRAGMA table_info(host_assets)")
        if row["name"] == "collection_method"
    )
    assert (collection_column["notnull"], collection_column["dflt_value"]) == (1, "'ssh'")
    agent_columns = {
        row["name"]: row for row in conn.execute("PRAGMA table_info(host_agent)")
    }
    assert set(agent_columns) == {
        "scope", "ip", "token_hash", "token_created_at", "token_used_at", "agent_version",
        "last_heartbeat_at", "last_report_at", "last_error",
        "request_id", "request_kind", "request_at", "request_expires_at",
    }
    # 这一组列全是"没设过就是空串"：NOT NULL 是硬要求（空值会让字符串比较静默为假）。
    for name, column in agent_columns.items():
        assert column["notnull"] == 1, f"host_agent.{name} 必须 NOT NULL"
        if name not in ("scope", "ip"):
            assert column["dflt_value"] == "''", f"host_agent.{name} 默认值应为空串"

    # 唯一索引**只断言名字是不够的**：把 `UNIQUE` 去掉、或把 `WHERE token_hash <> ''`
    # 去掉，名字集合断言都照样绿。谓词去掉的后果很具体——**第二次吊销令牌**时
    # （两行 `token_hash=''`）会在一个与吊销毫不相干的动作上抛 IntegrityError。
    index_row = next(
        row for row in conn.execute("PRAGMA index_list(host_agent)")
        if row["name"] == "idx_host_agent_token"
    )
    assert index_row["unique"] == 1, "idx_host_agent_token 必须是唯一索引"
    index_sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_host_agent_token'"
    ).fetchone()["sql"]
    assert "WHERE token_hash <> ''" in index_sql, (
        "idx_host_agent_token 必须带部分谓词（否则多行空串令牌会互相冲突）"
    )

    # v25：CMDB 两张表的**列契约**（`ALTER TABLE` 加列不改表集合，列集合单独钉；
    # 台账对源资产是弱引用，`asset_key` 的语义分型由 cmdb_ledger 注册表负责，这里只钉形状）。
    cmdb_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(cmdb_asset)")
    }
    assert cmdb_columns == {
        "scope", "id", "asset_type", "asset_key",
        "environment", "owner", "department", "criticality", "note",
        "created_at", "updated_at",
    }
    criticality_column = next(
        row for row in conn.execute("PRAGMA table_info(cmdb_asset)")
        if row["name"] == "criticality"
    )
    assert (criticality_column["notnull"], criticality_column["dflt_value"]) == (1, "'normal'")
    relation_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(cmdb_relation)")
    }
    assert relation_columns == {
        "scope", "from_id", "to_id", "rel_kind", "note", "created_at",
    }

    # 行为探测（断言写约束真的生效，而不是只看 DDL 文本）：
    # 两台"还没生成令牌"的主机（token_hash 都是空串）必须能共存；
    # 同一个非空 hash 绑两台机器必须被拒。
    #
    # 前置数据不能省：`host_agent` 对 `host_assets(scope, ip)` 有**复合外键**，而连接的
    # `PRAGMA foreign_keys=ON`（见 db.py），`host_assets.scope` 自己又引用 `project(slug)`
    # ——所以四台机器都得先有真实项目行 + 资产行，否则这里的 INSERT 会先被外键挡下来。
    _insert_project(conn, "p-x")
    conn.execute(
        "INSERT INTO host_assets(scope, ip, updated_at) VALUES"
        " ('p-x','10.0.0.1',?), ('p-x','10.0.0.2',?),"
        " ('p-x','10.0.0.3',?), ('p-x','10.0.0.4',?)",
        (_STAMP, _STAMP, _STAMP, _STAMP),
    )
    conn.execute(
        "INSERT INTO host_agent (scope, ip) VALUES ('p-x', '10.0.0.1'), ('p-x', '10.0.0.2')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO host_agent (scope, ip, token_hash) VALUES ('p-x', '10.0.0.3', 'dup')"
        )
        conn.execute(
            "INSERT INTO host_agent (scope, ip, token_hash) VALUES ('p-x', '10.0.0.4', 'dup')"
        )

    # v12 的外键真的写了 CASCADE（与 `host_credential_override` 同款：删主机必须连带吊销令牌）。
    cascades = {
        row["table"]: row["on_delete"]
        for row in conn.execute("PRAGMA foreign_key_list(host_agent)")
    }
    assert cascades == {"host_assets": "CASCADE"}, "删主机必须连带吊销它的上报令牌"


def test_duplicate_item_name_in_same_project_is_rejected(tmp_path):
    """UNIQUE (project_id, name) 真的生效：同项目同名 → IntegrityError，跨项目同名 → 可以。"""
    conn = _migrated(tmp_path)
    _insert_project(conn, "p-0001")
    _insert_project(conn, "p-0002")
    _insert_target(conn, "t1", "p-0001", "订单系统-门户")
    _insert_instance(conn, "d1", "p-0001", "订单系统-门户")
    # 跨项目同名允许：两张表各自独立
    _insert_target(conn, "t2", "p-0002", "订单系统-门户")
    _insert_instance(conn, "d2", "p-0002", "订单系统-门户")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_target(conn, "t3", "p-0001", "订单系统-门户")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_instance(conn, "d3", "p-0001", "订单系统-门户")


def test_deleting_project_cascades_items(tmp_path):
    """删 project 行会级联清掉它的 http_target / db_instance（PRAGMA foreign_keys=ON 生效），
    且不碰别的项目的检查项。"""
    conn = _migrated(tmp_path)
    _insert_project(conn, "p-0001")
    _insert_project(conn, "p-0002")
    _insert_target(conn, "t1", "p-0001", "订单系统-门户")
    _insert_instance(conn, "d1", "p-0001", "订单系统-缓存")
    _insert_target(conn, "t2", "p-0002", "库存系统-门户")
    # 传递级联：project → host_assets → host_credential_override（复合外键一路跟着走）。
    conn.execute(
        "INSERT INTO host_assets(scope, ip, updated_at)"
        " VALUES ('p-0001','10.0.0.1','2026-09-17T10:00:00+08:00')"
    )
    conn.execute(
        "INSERT INTO host_credential_override(scope, ip, updated_at)"
        " VALUES ('p-0001','10.0.0.1','2026-09-17T10:00:00+08:00')"
    )

    conn.execute("DELETE FROM project WHERE slug = 'p-0001'")
    remaining = [row["id"] for row in conn.execute("SELECT id FROM http_target")]
    assert remaining == ["t2"]
    assert conn.execute("SELECT COUNT(*) AS c FROM db_instance").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) AS c FROM host_assets").fetchone()["c"] == 0
    assert conn.execute(
        "SELECT COUNT(*) AS c FROM host_credential_override"
    ).fetchone()["c"] == 0


def test_item_defaults_match_the_core_disk_models(tmp_path):
    """库层默认值必须与 ``core`` 的磁盘模型一致，否则同一目标在桌面端与服务端行为不同：

    - ``Target.skip_verify`` 默认 **True**（内网/自签名场景本就跳过证书链校验）；
    - ``Target.expected_status`` 默认 **None** = 期望任意 2xx（``checkers.py:288-290``），
      写成 DEFAULT 200 会把"2xx 即正常"的目标判成 fail；
    - 两边 ``timeout_seconds`` 都是 **5.0**；
    - ``DbInstance.port`` 构造期必填 → 库层 NOT NULL；
    - ``database`` 是 **TEXT**：Redis 把它当 db index 字符串解析（``db_checkers.py:120-121``），
      存成 INTEGER 会改变 ``str(...).isdigit()`` 的判定文本。
    """
    conn = _migrated(tmp_path)
    _insert_project(conn, "p-0001")
    conn.execute(
        "INSERT INTO http_target(id, project_id, name, url, created_at, updated_at) "
        "VALUES ('t1','p-0001','门户-首页','https://example.test/',?,?)",
        (_STAMP, _STAMP),
    )
    row = conn.execute("SELECT * FROM http_target WHERE id='t1'").fetchone()
    assert row["skip_verify"] == 1
    assert row["expected_status"] is None
    assert row["timeout_seconds"] == 5.0

    with pytest.raises(sqlite3.IntegrityError):  # port NOT NULL：不给端口插不进去
        conn.execute(
            "INSERT INTO db_instance(id, project_id, name, kind, host, created_at, updated_at) "
            "VALUES ('d1','p-0001','缓存-主','redis','127.0.0.1',?,?)",
            (_STAMP, _STAMP),
        )
    _insert_instance(conn, "d2", "p-0001", "缓存-主", database="3")
    stored = conn.execute(
        "SELECT database, typeof(database) AS t FROM db_instance WHERE id='d2'"
    ).fetchone()
    assert stored["database"] == "3"
    assert stored["t"] == "text"


def test_project_id_is_not_null_and_unique(tmp_path):
    """``project_id`` 是 ``core.Project`` 的项目身份（配置包导入靠它识别"同一个项目"）——
    设计文档 §4.1 漏了这一列，但 ``bundle_key = project_id or name``，
    不存它会让同一个包导两次变成两个项目。库层必须 NOT NULL + UNIQUE。"""
    conn = _migrated(tmp_path)
    _insert_project(conn, "p-0001")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_project(conn, "p-0002", project_id="pid-p-0001")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO project(slug, name, created_at, updated_at) VALUES ('p-0003','n',?,?)",
            (_STAMP, _STAMP),
        )


def test_deleting_a_user_cascades_memberships_and_sessions(tmp_path):
    """Task 9 的 users.delete 声称"membership 与 session 由外键 CASCADE 一起清掉"——
    那条声明必须在这里就被证明，而不是等 Task 9 的用例去发现它不成立。"""
    conn = _migrated(tmp_path)
    _insert_user(conn)
    conn.execute(
        "INSERT INTO membership(user_id, project_id, role_code, created_at) "
        "VALUES ('u1','p-0001','viewer','2026-09-14T00:00:00')"
    )
    conn.execute(
        "INSERT INTO session(id, user_id, csrf_token, expires_at, created_at) "
        "VALUES ('s1','u1','c','2030-01-01T00:00:00','2026-09-14T00:00:00')"
    )
    conn.execute("DELETE FROM user WHERE id = 'u1'")
    assert conn.execute("SELECT COUNT(*) AS c FROM membership").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) AS c FROM session").fetchone()["c"] == 0


def test_membership_project_id_has_no_foreign_key(tmp_path):
    """故意不加外键：project 表 S2 才建，而 SQLite 事后无法给已有表补外键（要重建表）。

    这条断言把"故意"钉住——哪天有人顺手加上外键，这里会失败并提醒他去读迁移里的说明。
    """
    conn = _migrated(tmp_path)
    referenced = {
        row["table"] for row in conn.execute("PRAGMA foreign_key_list(membership)")
    }
    assert referenced == {"user", "role"}
    assert "project" not in referenced


def test_migration_v4_to_v5_keeps_data_and_defaults_hosts_to_enabled(tmp_path):
    """v4 库升 v5：老主机行自动 `enabled=1`（= 升级前行为），指标与凭据一条不丢。

    ⚠️ `ALTER TABLE … ADD COLUMN` **只能加常量默认值**；用 `DEFAULT 1` 而不是 `DEFAULT 0`
    是刻意的：升级前没有"停用"概念，若默认 0，所有既有主机在升级瞬间集体变成"停用"，
    会静默停掉线上巡检。
    """
    conn = db.connect(tmp_path / "iims.db")
    assert db.migrate(conn, target=4) == 4
    _insert_project(conn, "p-0001")
    conn.execute(
        "INSERT INTO host_assets(scope, ip, type, environment, notes, updated_at)"
        " VALUES ('p-0001','10.0.0.1','应用服务器','腾讯云','备注','2026-09-17T10:00:00+08:00')"
    )
    conn.execute(
        "INSERT INTO host_metrics(scope, ip, metric, value, text_value, collected_at)"
        " VALUES ('p-0001','10.0.0.1','cpu_usage',1.5,NULL,'2026-09-17T10:00:00+08:00')"
    )
    conn.execute(
        "INSERT INTO host_credential(scope, username, password_enc, key_path_enc, updated_at)"
        " VALUES ('p-0001','root','v1.abc','','2026-09-17T10:00:00+08:00')"
    )

    # 升到最新：v6 给 project 加调度列、v7 给 host_credential_override 加 port 列、
    # v8 给 host_credential 加 port 列、v9 inspection_run、v10 item_result、
    # v11 定时巡检两列 + inspection_run 表重建（triggered_by 可空）、v12 主机上报列 + host_agent，
    # 主机数据一条不动
    assert db.migrate(conn) == db.SCHEMA_VERSION

    row = conn.execute(
        "SELECT * FROM host_assets WHERE scope='p-0001' AND ip='10.0.0.1'"
    ).fetchone()
    assert row["enabled"] == 1
    assert (row["type"], row["notes"]) == ("应用服务器", "备注")   # 老数据没被改写
    # 「升级后零行为变化」这句话要落在**真实既有行**上，而不是只靠列默认值的契约断言
    assert row["collection_method"] == "ssh"
    assert conn.execute("SELECT COUNT(*) AS c FROM host_metrics").fetchone()["c"] == 1
    cred = conn.execute(
        "SELECT password_enc, port FROM host_credential WHERE scope='p-0001'"
    ).fetchone()
    assert cred["password_enc"] == "v1.abc"
    assert cred["port"] == 22, "老项目级凭据行在 v8 升级后自动拿到默认端口 22"
    # 幂等：再跑一次不新增 schema_version 行、也不报错
    assert db.migrate(conn) == db.SCHEMA_VERSION
    assert conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()["v"] == db.SCHEMA_VERSION


def test_deleting_a_host_cascades_its_credential_override(tmp_path):
    """新表的复合外键真的会级联——删主机时覆盖行跟着走（不像 host_metrics 要靠 DAO 手删）。"""
    conn = _migrated(tmp_path)
    _insert_project(conn, "p-0001")
    conn.execute(
        "INSERT INTO host_assets(scope, ip, updated_at)"
        " VALUES ('p-0001','10.0.0.1','2026-09-17T10:00:00+08:00')"
    )
    conn.execute(
        "INSERT INTO host_credential_override(scope, ip, username, password_enc, key_path_enc,"
        " updated_at) VALUES ('p-0001','10.0.0.1','root','v1.x','','2026-09-17T10:00:00+08:00')"
    )

    conn.execute("DELETE FROM host_assets WHERE scope='p-0001' AND ip='10.0.0.1'")

    assert conn.execute(
        "SELECT COUNT(*) AS c FROM host_credential_override"
    ).fetchone()["c"] == 0


def test_credential_override_requires_an_existing_host(tmp_path):
    """覆盖不能挂在不存在的资产上（外键兜住，避免又一种孤儿行）。"""
    conn = _migrated(tmp_path)
    _insert_project(conn, "p-0001")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO host_credential_override(scope, ip, updated_at)"
            " VALUES ('p-0001','10.9.9.9','2026-09-17T10:00:00+08:00')"
        )


def test_project_schedule_columns_have_safe_defaults(server_project, server_conn):
    """v6 的 6 个调度列：**存在**、**NOT NULL**、且默认是"没配置"（默认关，不补跑）。

    用户升级完不该有任何项目突然开始跑 SSH，所以 `schedule_enabled` 必须是 0；
    `schedule_time` 给个 02:00 只是"打开开关时的初值"，不是"已经排上了"。

    **刻意不用 `server_app`**：那个夹具里有 `importorskip("fastapi")`，会让本用例
    在桌面端 `.venv` 里被静默跳过——而本模块的约定是"DAO 用例在桌面端应当真跑"。
    改用两个 fastapi-free 的既有夹具：`server_conn`（已迁移到最新版本的库）+
    `server_project`（走 DAO 单一写入点建出的真实项目行）；两者都只 import stdlib 与 DAO。
    """
    columns = {row["name"]: row for row in server_conn.execute("PRAGMA table_info(project)")}
    for name in (
        "schedule_enabled",
        "schedule_time",
        "schedule_last_run_at",
        "schedule_last_ok",
        "schedule_last_failed",
        "schedule_last_error",
    ):
        assert name in columns, f"v6 应当加列 {name}"
        # ⚠️ 只断言"列名存在"不够：一个**可空**的调度列（漏写 NOT NULL）能骗过上面的断言，
        # 别人显式写进 NULL 时 `bool(NULL)` 是 False ⇒ "默认关"静默变成"另一种没配置"，
        # 而且 v6 是 `ALTER TABLE … ADD COLUMN`，列契约只能在迁移里钉死、事后补不上。
        # 与 host_assets.enabled 的守卫（见 test_schema_shape_is_exactly_expected_at_v6）同一手法：
        # 钉的是 notnull 这个**整数标志**，而不是去比 `dflt_value` 的字符串（引号写法太脆）。
        assert columns[name]["notnull"] == 1, f"{name} 必须 NOT NULL"

    row = server_conn.execute(
        "SELECT * FROM project WHERE slug = ?", (server_project.slug,)
    ).fetchone()

    assert row["schedule_enabled"] == 0
    assert row["schedule_time"] == "02:00"
    assert row["schedule_last_run_at"] == ""
    assert row["schedule_last_ok"] == 0
    assert row["schedule_last_failed"] == 0
    assert row["schedule_last_error"] == ""
