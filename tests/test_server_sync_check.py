# tests/test_server_sync_check.py
"""数据同步对账（迁移 0033）：纯函数 / DAO / 假连接编排 / 到期判断 / 调度兜底 / 自监控。

**硬约束：全部离线，绝不连真实 MySQL / TDSQL-C**。两侧连接用注入的 `_connect`
工厂返回假连接（按 SQL 文本分发固定行）；SQLite 走 server_app 临时目录。

钉住的关键口径（改实现前先读 sync_check 模块 docstring）：

1. **窗口连续不重不漏**：滚动 24h（两端同时内缩缓冲）——只内缩右边界会每天留出
   一段永远没人对账的缺口；下一轮窗口起点必须等于本轮终点；
2. **校验和 SQL 形态**：BIT_XOR 行序无关 / 每列 IFNULL+CAST+CHAR(1) 哨兵 /
   浮点列排除 / 窗口字面值走参数不拼接；
3. **verdict 五场景逐格**：ok / 行数差 fail / 校验和不一致 fail / 水位差 warning
   （含目标超前的负差）/ 全部维度拿不到 unknown；
4. **DAO 密文红线**：目标口令只存密文、留空不修改、读接口无解密；
5. **编排单向降级**：单表单维度失败只影响该维度，全部失败 → unknown；
   链路级失败 → run status=error 不外抛；
6. **到期判断三道闸**：时刻窗口 / 同日判重 / 候选 = 启用 ∧ 有启用链路；
7. **通知只报忧**：fail/error 才发、聚合一条、手动触发不发；
8. **调度兜底与自监控**：全局键 set/clear；项目级 sync_check_fail 键。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from iims_server.core import config as core_config
from iims_server import db, paths, self_check, sync_check
from iims_server import scheduler as scheduler_mod
from iims_server.dao import instances as instances_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao import sync_check as sync_dao
from iims_server.dao.scope import Scope, all_scope, for_projects

# ---------------------------------------------------------------- 1. 窗口纯函数


def test_window_rolls_with_grace_on_both_ends():
    start, end = sync_check.reconcile_window(date(2026, 11, 18))
    assert start == "2026-11-17 23:55:00"
    assert end == "2026-11-18 23:55:00"


def test_window_is_contiguous_without_gap_or_overlap():
    """连续性是承重口径：只内缩右边界会每天留 5 分钟永远没人对账的缺口。"""
    grace = core_config.SYNC_CHECK_LAG_GRACE_SECONDS
    day = date(2026, 11, 18)
    prev_end = sync_check.reconcile_window(day)[1]
    for offset in range(1, 4):
        start, end = sync_check.reconcile_window(day + timedelta(days=offset))
        assert start == prev_end, f"第 {offset} 轮窗口起点必须等于上一轮终点"
        assert sync_check.reconcile_window(day + timedelta(days=offset + 1))[0] == end
        prev_end = end
    # 缓冲为 0 时退化为自然日边界（口径可调，不写死 300）
    assert sync_check.reconcile_window(day, grace_seconds=0) == (
        "2026-11-18 00:00:00", "2026-11-19 00:00:00"
    )
    assert grace == 300  # 默认值本身也是口径，被文档引用


# ---------------------------------------------------------------- 2. 标识符与表清单


def test_quote_ident_whitelist():
    assert sync_check.quote_ident("orders") == "`orders`"
    assert sync_check.quote_ident("t_1$x") == "`t_1$x`"
    with pytest.raises(ValueError):
        sync_check.quote_ident("orders; DROP TABLE users")
    with pytest.raises(ValueError):
        sync_check.quote_ident("")
    with pytest.raises(ValueError):
        sync_check.quote_ident("or`ders")


def test_parse_tables_text_flags_and_defaults():
    rows = sync_check.parse_tables_text(
        "# 注释行\n"
        "orders, update_time, 1, 1\n"
        "dict_config,,1,0\n"
        "logs,created_at\n"
        "plain\n"
    )
    assert rows == [
        {"table": "orders", "watermark": "update_time", "row_count": True, "checksum": True, "enabled": True},
        {"table": "dict_config", "watermark": "", "row_count": True, "checksum": False, "enabled": True},
        {"table": "logs", "watermark": "created_at", "row_count": True, "checksum": True, "enabled": True},
        {"table": "plain", "watermark": "", "row_count": True, "checksum": False, "enabled": True},
    ]


def test_parse_tables_text_rejects_bad_configs():
    with pytest.raises(ValueError, match="校验和"):
        sync_check.parse_tables_text("t1,,1,1")  # 校验和需要水位列
    with pytest.raises(ValueError, match="重复"):
        sync_check.parse_tables_text("t1,wm\nt1,wm")
    with pytest.raises(ValueError, match="非法"):
        sync_check.parse_tables_text("bad name,wm")
    with pytest.raises(ValueError, match="0/1"):
        sync_check.parse_tables_text("t1,wm,是啥")


# ---------------------------------------------------------------- 3. 校验和 SQL


def test_checksum_columns_excludes_floats():
    keep, excluded = sync_check.checksum_columns(
        [("id", "bigint"), ("amount", "double"), ("rate", "FLOAT"), ("name", "varchar")]
    )
    assert keep == ["id", "name"]
    assert excluded == ["amount", "rate"]


def test_checksum_sql_window_mode():
    sql, params = sync_check.checksum_sql(
        "orders", ["id", "name"],
        watermark="updated_at",
        window=("2026-11-17 23:55:00", "2026-11-18 23:55:00"),
    )
    assert "BIT_XOR(CRC32(CONCAT_WS('|'" in sql            # 行序无关聚合
    assert "IFNULL(CAST(`id` AS CHAR), CONCAT(CHAR(1), 'N'))" in sql  # NULL 哨兵
    assert "IFNULL(CAST(`name` AS CHAR), CONCAT(CHAR(1), 'N'))" in sql
    assert "FROM `orders`" in sql
    assert "WHERE `updated_at` >= %s AND `updated_at` < %s" in sql
    assert params == ("2026-11-17 23:55:00", "2026-11-18 23:55:00")  # 窗口走参数，不拼 SQL


def test_checksum_sql_full_table_mode_has_no_where():
    sql, params = sync_check.checksum_sql("orders", ["id"], watermark="updated_at", window=None)
    assert "WHERE" not in sql and params == ()


# ---------------------------------------------------------------- 4. verdict 逐格


def test_table_verdict_five_scenarios():
    verdict = sync_check.table_verdict
    ok = lambda: verdict(0, True, 0, computed=True)
    assert ok() == sync_check.VERDICT_OK
    # 行数差 ≠ 0 → fail
    assert verdict(5, True, 0, computed=True) == sync_check.VERDICT_FAIL
    # 校验和不一致 → fail
    assert verdict(0, False, 0, computed=True) == sync_check.VERDICT_FAIL
    # 水位差超阈值 → warning；目标超前（负差）同样 warning
    assert verdict(0, True, 601, computed=True) == sync_check.VERDICT_WARNING
    assert verdict(0, True, -60, computed=True) == sync_check.VERDICT_WARNING
    assert verdict(0, True, core_config.SYNC_CHECK_WATERMARK_LAG_WARN_SECONDS, computed=True) == sync_check.VERDICT_OK
    # 全部维度拿不到 → unknown（不用假值冒充）
    assert verdict(None, None, None, computed=False) == sync_check.VERDICT_UNKNOWN
    # 没做校验和（None）不算失败
    assert verdict(0, None, None, computed=True) == sync_check.VERDICT_OK


def test_watermark_lag_parsing():
    src = datetime(2026, 11, 18, 23, 0, 0)
    assert sync_check._watermark_lag_seconds(src, src - timedelta(seconds=3600)) == 3600
    assert sync_check._watermark_lag_seconds("2026-11-18 23:00:00", "2026-11-18 22:55:00") == 300
    assert sync_check._watermark_lag_seconds(None, None) is None
    assert sync_check._watermark_lag_seconds("not-a-time", src) is None


# ---------------------------------------------------------------- 夹具与假连接

COLS = [("id", "bigint"), ("name", "varchar"), ("updated_at", "datetime")]


class _FakeCursor:
    def __init__(self, script, executed: list):
        self._script = script
        self._executed = executed
        self._rows: list = []

    def execute(self, sql, params=None):
        self._executed.append((sql, params))
        self._rows = self._script(sql, params)

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _FakeConn:
    def __init__(self, script, executed: list):
        self._script = script
        self._executed = executed

    def cursor(self):
        return _FakeCursor(self._script, self._executed)

    def close(self):
        pass


def _script(
    *,
    columns: dict[str, list],
    counts: dict[str, object],
    maxes: dict[str, object],
    checksums: dict[str, object],
) -> object:
    """按 SQL 文本分发固定行的假查询层（information_schema / COUNT / MAX / BIT_XOR）。"""

    def _script_impl(sql: str, params=None):
        if "information_schema.COLUMNS" in sql:
            return columns.get(params[1], [])
        for table in columns:
            if f"`{table}`" in sql:
                if "BIT_XOR" in sql:
                    value = checksums.get(table)
                    if isinstance(value, Exception):
                        raise value
                    return [value]
                if "COUNT(*)" in sql:
                    value = counts[table]
                    if isinstance(value, Exception):
                        raise value
                    return [(value,)]
                if "MAX(" in sql:
                    value = maxes.get(table)
                    if isinstance(value, Exception):
                        raise value
                    return [(value,)]
        raise AssertionError(f"假连接收到意外 SQL：{sql}")

    return _script_impl


def _connect_factory(source_script, target_script, executed: list):
    def _connect(instance):
        if instance.host == "10.9.9.1":
            return _FakeConn(source_script, executed)
        return _FakeConn(target_script, executed)

    return _connect


@pytest.fixture
def project(server_app):
    conn = db.connect(paths.db_file())
    try:
        return projects_dao.create(all_scope(), conn, name="对账项目")
    finally:
        conn.close()


@pytest.fixture
def source_instance(server_app, project):
    conn = db.connect(paths.db_file())
    try:
        return instances_dao.create(
            all_scope(), conn, project.slug,
            name="prod-mysql", kind="mysql", host="10.9.9.1", port=3306,
            username="reader", password="S3cret-Pass", database="appdb",
            timeout_seconds=10, enabled=True, note="", master_key=server_app[1],
        )
    finally:
        conn.close()


def _make_pair(server_app, project, source_instance, tables):
    conn = db.connect(paths.db_file())
    try:
        return sync_dao.create_pair(
            all_scope(), conn, project.slug,
            name="主从对账", source_instance_id=source_instance.id, source_database="appdb",
            target_host="10.9.9.2", target_port=3306, target_user="ro",
            target_password="TDSQL-Pass", target_database="appdb",
            tables=tables, enabled=True, master_key=server_app[1],
        )
    finally:
        conn.close()


# ---------------------------------------------------------------- 5. DAO


def test_pair_password_is_stored_encrypted(server_app, project, source_instance):
    pair = _make_pair(server_app, project, source_instance, [
        {"table": "t1", "watermark": "wm", "row_count": True, "checksum": True, "enabled": True},
    ])
    assert "TDSQL-Pass" not in pair.password_enc
    assert pair.password_enc.startswith("v1.")
    with pytest.raises(sync_dao.DuplicateSyncPairError):
        _make_pair(server_app, project, source_instance, [])


def test_pair_password_update_three_states(server_app, project, source_instance):
    pair = _make_pair(server_app, project, source_instance, [])
    original = pair.password_enc
    # None = 不修改：密文逐字节不变
    conn = db.connect(paths.db_file())
    try:
        kept = sync_dao.update_pair(
            all_scope(), conn, project.slug, pair.id,
            name="改名", source_instance_id=source_instance.id, source_database="appdb",
            target_host="10.9.9.2", target_port=3306, target_user="ro",
            target_password=None, target_database="appdb", tables=[], enabled=True,
            master_key=server_app[1],
        )
        assert kept.password_enc == original
        # 非空 = 重新加密（用既有行 id，解得回）
        changed = sync_dao.update_pair(
            all_scope(), conn, project.slug, pair.id,
            name="改名", source_instance_id=source_instance.id, source_database="appdb",
            target_host="10.9.9.2", target_port=3306, target_user="ro",
            target_password="New-Pass", target_database="appdb", tables=[], enabled=True,
            master_key=server_app[1],
        )
        assert changed.password_enc != original
        from iims_server import secretstore
        assert secretstore.decrypt_secret(
            changed.password_enc, server_app[1], record_id=pair.id, project_id=project.slug
        ) == "New-Pass"
        # 空串 = 显式清空
        cleared = sync_dao.update_pair(
            all_scope(), conn, project.slug, pair.id,
            name="改名", source_instance_id=source_instance.id, source_database="appdb",
            target_host="10.9.9.2", target_port=3306, target_user="ro",
            target_password="", target_database="appdb", tables=[], enabled=True,
            master_key=server_app[1],
        )
        assert cleared.password_enc == ""
    finally:
        conn.close()


def test_pair_scoped_read_and_cross_project_isolation(server_app, project, source_instance):
    pair = _make_pair(server_app, project, source_instance, [])
    conn = db.connect(paths.db_file())
    try:
        other = projects_dao.create(all_scope(), conn, name="别的项目")
        # 跨项目取 = 不存在（没有存在性 oracle）
        assert sync_dao.get_pair(all_scope(), conn, other.slug, pair.id) is None
        # 受限 scope 看不到 → PermissionError（越权与不存在不可区分）
        with pytest.raises(PermissionError):
            sync_dao.get_pair(for_projects({other.slug}), conn, project.slug, pair.id)
    finally:
        conn.close()


def test_run_and_results_roundtrip(server_app, project, source_instance):
    pair = _make_pair(server_app, project, source_instance, [])
    conn = db.connect(paths.db_file())
    try:
        run_id = sync_dao.insert_run(
            all_scope(), conn, project.slug,
            pair_id=pair.id, pair_name=pair.name, day=20261118, trigger_kind="scheduled",
        )
        sync_dao.insert_table_results(
            all_scope(), conn, project.slug, run_id,
            [{"table_name": "t1", "verdict": "fail", "row_diff": 3, "message": "行数差 3"}],
        )
        sync_dao.finish_run(
            all_scope(), conn, project.slug, run_id,
            status="fail", table_total=1, table_fail=1, table_warn=0,
        )
        run = sync_dao.get_run(all_scope(), conn, project.slug, run_id)
        assert run["status"] == "fail" and run["pair_name"] == pair.name
        rows = sync_dao.list_results(all_scope(), conn, project.slug, run_id)
        assert rows[0]["verdict"] == "fail" and rows[0]["row_diff"] == 3
        assert sync_dao.latest_run_any(all_scope(), conn, project.slug)["id"] == run_id
        assert sync_dao.latest_run_by_pair(all_scope(), conn, project.slug, pair.id)["id"] == run_id
    finally:
        conn.close()


def test_candidates_require_enabled_pair_and_config(server_app, project, source_instance):
    conn = db.connect(paths.db_file())
    try:
        # 没配置调度 → 不是候选
        _make_pair(server_app, project, source_instance, [])
        assert sync_dao.list_sync_check_projects(all_scope(), conn) == []
        sync_dao.set_project_config(all_scope(), conn, project.slug, enabled=True, time="03:30")
        # 有配置有链路 → 候选
        assert [row["slug"] for row in sync_dao.list_sync_check_projects(all_scope(), conn)] == [
            project.slug
        ]
        # 链路停用 → 不是候选（不产生"失败"噪音）
        sync_dao.update_pair(
            all_scope(), conn, project.slug,
            sync_dao.list_pairs(all_scope(), conn, project.slug)[0].id,
            name="主从对账", source_instance_id=source_instance.id, source_database="appdb",
            target_host="10.9.9.2", target_port=3306, target_user="ro",
            target_password=None, target_database="appdb",
            tables=[{"table": "t", "watermark": "", "row_count": True, "checksum": False, "enabled": True}],
            enabled=False, master_key=server_app[1],
        )
        assert sync_dao.list_sync_check_projects(all_scope(), conn) == []
        # 时刻校验在 DAO 再挡一次
        with pytest.raises(ValueError, match="HH:MM"):
            sync_dao.set_project_config(all_scope(), conn, project.slug, enabled=True, time="25:00")
        sync_dao.set_project_state(all_scope(), conn, project.slug, error="连接失败")
        view = sync_dao.project_state_view(all_scope(), conn, project.slug)
        assert "连接失败" in view["last_error"] and view["last_run_at"]
        sync_dao.set_project_state(all_scope(), conn, project.slug, error="")
        assert sync_dao.project_state_view(all_scope(), conn, project.slug)["last_error"] == ""
    finally:
        conn.close()


# ---------------------------------------------------------------- 6. 编排（假连接）


def _scenario_pair(server_app, project, source_instance):
    tables = [
        {"table": "t_ok", "watermark": "updated_at", "row_count": True, "checksum": True, "enabled": True},
        {"table": "t_rowdiff", "watermark": "updated_at", "row_count": True, "checksum": True, "enabled": True},
        {"table": "t_ckdiff", "watermark": "updated_at", "row_count": True, "checksum": True, "enabled": True},
        {"table": "t_lag", "watermark": "updated_at", "row_count": True, "checksum": True, "enabled": True},
        {"table": "t_nowm", "watermark": "", "row_count": True, "checksum": False, "enabled": True},
        {"table": "t_missing", "watermark": "updated_at", "row_count": True, "checksum": False, "enabled": True},
        {"table": "t_broken", "watermark": "updated_at", "row_count": True, "checksum": True, "enabled": True},
    ]
    return _make_pair(server_app, project, source_instance, tables)


def _scenario_scripts():
    base_cols = {"t_ok": COLS, "t_rowdiff": COLS, "t_ckdiff": COLS, "t_lag": COLS,
                 "t_nowm": COLS, "t_broken": COLS, "t_missing": COLS}
    wm = datetime(2026, 11, 18, 20, 0, 0)
    source = _script(
        columns=base_cols,
        counts={"t_ok": 100, "t_rowdiff": 100, "t_ckdiff": 50, "t_lag": 10,
                "t_nowm": 7, "t_missing": 1, "t_broken": RuntimeError("源端炸了")},
        maxes={"t_ok": wm, "t_rowdiff": wm, "t_ckdiff": wm,
               "t_lag": datetime(2026, 11, 18, 23, 0, 0), "t_nowm": None,
               "t_missing": wm, "t_broken": RuntimeError("源端炸了")},
        checksums={"t_ok": (60, 12345), "t_rowdiff": (60, 12345), "t_ckdiff": (50, 111),
                   "t_lag": (10, 999), "t_nowm": (7, 1),
                   "t_missing": (1, 1), "t_broken": RuntimeError("源端炸了")},
    )
    target = _script(
        columns={**base_cols, "t_missing": []},  # 目标端缺表
        counts={"t_ok": 100, "t_rowdiff": 90, "t_ckdiff": 50, "t_lag": 10,
                "t_nowm": 7, "t_missing": RuntimeError("表不存在"),
                "t_broken": RuntimeError("目标炸了")},
        maxes={"t_ok": wm, "t_rowdiff": wm, "t_ckdiff": wm,
               "t_lag": datetime(2026, 11, 18, 22, 0, 0), "t_nowm": None,
               "t_missing": RuntimeError("表不存在"), "t_broken": RuntimeError("目标炸了")},
        checksums={"t_ok": (60, 12345), "t_rowdiff": (50, 222), "t_ckdiff": (50, 222),
                   "t_lag": (10, 999), "t_nowm": (7, 1),
                   "t_missing": RuntimeError("表不存在"), "t_broken": RuntimeError("目标炸了")},
    )
    return source, target


def test_check_pair_mixed_scenarios(server_app, project, source_instance):
    """五场景 + 缺表 + 单表降级，一次跑齐：verdict 与计数字段逐表断言。"""
    pair = _scenario_pair(server_app, project, source_instance)
    source_script, target_script = _scenario_scripts()
    executed: list = []
    conn = db.connect(paths.db_file())
    try:
        summary = sync_check.check_pair(
            all_scope(), conn, project.slug, pair,
            day=20261118, trigger_kind="manual", now=datetime(2026, 11, 19, 3, 31),
            _connect=_connect_factory(source_script, target_script, executed),
        )
        assert summary["status"] == "fail"
        assert summary["table_total"] == 7
        assert summary["table_fail"] == 3  # t_rowdiff / t_ckdiff / t_missing
        assert summary["table_warn"] == 2  # t_lag（延迟）+ t_broken（全维度失败 → unknown 计 warn）
        results = {row["table_name"]: dict(row) for row in
                   sync_dao.list_results(all_scope(), conn, project.slug, summary["run_id"])}
        assert results["t_ok"]["verdict"] == "ok"
        assert results["t_ok"]["checksum_match"] == 1
        assert results["t_ok"]["watermark_lag_seconds"] == 0
        assert results["t_rowdiff"]["verdict"] == "fail" and results["t_rowdiff"]["row_diff"] == 10
        assert results["t_ckdiff"]["verdict"] == "fail" and results["t_ckdiff"]["checksum_match"] == 0
        assert results["t_lag"]["verdict"] == "warning" and results["t_lag"]["watermark_lag_seconds"] == 3600
        assert results["t_nowm"]["verdict"] == "ok"  # 只做行数对账也能 ok
        assert "浮点列不参与" not in results["t_nowm"]["message"]
        assert results["t_missing"]["verdict"] == "fail"
        assert "目标端表不存在" in results["t_missing"]["message"]
        assert results["t_broken"]["verdict"] == "unknown"
        assert results["t_broken"]["message"]
        run = sync_dao.get_run(all_scope(), conn, project.slug, summary["run_id"])
        assert run["status"] == "fail" and run["sync_check_trigger"] == "manual"
        assert run["day"] == 20261118
    finally:
        conn.close()


def test_check_pair_excludes_float_columns(server_app, project, source_instance):
    """浮点列排除进 excluded_columns 并写说明（校验和表达式的构成被 SQL 测试钉住）。"""
    pair = _make_pair(server_app, project, source_instance, [
        {"table": "t_f", "watermark": "updated_at", "row_count": True, "checksum": True, "enabled": True},
    ])
    cols = [("id", "bigint"), ("amount", "double"), ("updated_at", "datetime")]
    wm = datetime(2026, 11, 18, 20, 0, 0)
    script = _script(
        columns={"t_f": cols}, counts={"t_f": 5}, maxes={"t_f": wm},
        checksums={"t_f": (5, 42)},
    )
    executed: list = []
    conn = db.connect(paths.db_file())
    try:
        summary = sync_check.check_pair(
            all_scope(), conn, project.slug, pair,
            day=20261118, trigger_kind="manual",
            _connect=_connect_factory(script, script, executed),
        )
        assert summary["status"] == "ok"
        rows = sync_dao.list_results(all_scope(), conn, project.slug, summary["run_id"])
        assert rows[0]["excluded_columns"] == "amount"
        assert "浮点列不参与校验和" in rows[0]["message"]
        # 校验和 SQL 只用了非浮点列（id + updated_at，没有 amount）
        checksum_sqls = [sql for sql, _ in executed if "BIT_XOR" in sql]
        assert checksum_sqls and all("`amount`" not in sql for sql in checksum_sqls)
    finally:
        conn.close()


def test_check_pair_full_checksum_mode(server_app, project, source_instance):
    """C4 全表校验和：window=None（校验和 SQL 无 WHERE），窗口行数字段装全表值。"""
    pair = _make_pair(server_app, project, source_instance, [
        {"table": "t_ok", "watermark": "updated_at", "row_count": True, "checksum": True, "enabled": True},
    ])
    wm = datetime(2026, 11, 18, 20, 0, 0)
    script = _script(
        columns={"t_ok": COLS}, counts={"t_ok": 500}, maxes={"t_ok": wm},
        checksums={"t_ok": (500, 7)},
    )
    executed: list = []
    conn = db.connect(paths.db_file())
    try:
        summary = sync_check.check_pair(
            all_scope(), conn, project.slug, pair,
            day=20261118, trigger_kind="manual", only_table="t_ok", full_checksum=True,
            _connect=_connect_factory(script, script, executed),
        )
        assert summary["status"] == "ok"
        checksum_sqls = [sql for sql, _ in executed if "BIT_XOR" in sql]
        assert checksum_sqls and all("WHERE" not in sql for sql in checksum_sqls)
        rows = sync_dao.list_results(all_scope(), conn, project.slug, summary["run_id"])
        assert rows[0]["source_window_rows"] == 500  # 全表值进窗口行数字段
    finally:
        conn.close()


def test_check_pair_connection_failure_becomes_run_error(server_app, project, source_instance):
    pair = _make_pair(server_app, project, source_instance, [
        {"table": "t1", "watermark": "", "row_count": True, "checksum": False, "enabled": True},
    ])

    def _boom(instance):
        raise RuntimeError("connection refused")

    conn = db.connect(paths.db_file())
    try:
        summary = sync_check.check_pair(
            all_scope(), conn, project.slug, pair,
            day=20261118, trigger_kind="scheduled", _connect=_boom,
        )
        assert summary["status"] == "error" and summary["error"]
        run = sync_dao.get_run(all_scope(), conn, project.slug, summary["run_id"])
        assert run["status"] == "error" and run["error"]
        assert "无法建立连接" in run["error"]
        assert sync_dao.list_results(all_scope(), conn, project.slug, summary["run_id"]) == []
    finally:
        conn.close()


def test_check_pair_source_instance_missing(server_app, project, source_instance):
    pair = _make_pair(server_app, project, source_instance, [
        {"table": "t1", "watermark": "", "row_count": True, "checksum": False, "enabled": True},
    ])
    # 把链路指向一个不存在的实例 id
    conn = db.connect(paths.db_file())
    try:
        sync_dao.update_pair(
            all_scope(), conn, project.slug, pair.id,
            name=pair.name, source_instance_id="no-such-instance", source_database="appdb",
            target_host="10.9.9.2", target_port=3306, target_user="ro",
            target_password=None, target_database="appdb", tables=list(pair.tables),
            enabled=True, master_key=server_app[1],
        )
        broken = sync_dao.get_pair(all_scope(), conn, project.slug, pair.id)
        summary = sync_check.check_pair(
            all_scope(), conn, project.slug, broken,
            day=20261118, trigger_kind="scheduled",
        )
        assert summary["status"] == "error" and "源实例" in summary["error"]
    finally:
        conn.close()


def test_check_pair_only_table_not_in_list(server_app, project, source_instance):
    pair = _make_pair(server_app, project, source_instance, [
        {"table": "t1", "watermark": "", "row_count": True, "checksum": False, "enabled": True},
    ])
    conn = db.connect(paths.db_file())
    try:
        summary = sync_check.check_pair(
            all_scope(), conn, project.slug, pair,
            day=20261118, trigger_kind="manual", only_table="nope",
        )
        assert summary["status"] == "error" and "不在链路" in summary["error"]
    finally:
        conn.close()


# ---------------------------------------------------------------- 7. 到期判断与跑批


def test_due_sync_checks_three_gates():
    rows = [
        {"slug": "p-due", "sync_check_time": "03:30", "sync_check_last_run_at": ""},
        {"slug": "p-ran", "sync_check_time": "03:30",
         "sync_check_last_run_at": "2026-11-19T03:31:00+08:00"},
        {"slug": "p-bad-time", "sync_check_time": "25:99", "sync_check_last_run_at": ""},
        {"slug": "p-late", "sync_check_time": "03:30", "sync_check_last_run_at": ""},
    ]
    now = datetime(2026, 11, 19, 3, 35)
    due = sync_check.due_sync_checks(rows, now)
    # p-ran 同日判重、p-bad-time 坏配置跳过；p-due 与 p-late 同刻、都在宽限窗内
    assert due == ["p-due", "p-late"]
    # 宽限窗外（04:30）不补跑
    late_rows = [rows[3]]
    assert sync_check.due_sync_checks(late_rows, datetime(2026, 11, 19, 4, 30)) == []
    # 宽限窗边界内（scheduled < now <= scheduled + grace）
    assert sync_check.due_sync_checks(late_rows, datetime(2026, 11, 19, 3, 40)) == ["p-late"]


def test_run_due_sync_checks_schedules_and_notifies(server_app, project, source_instance, monkeypatch):
    pair = _scenario_pair(server_app, project, source_instance)
    conn = db.connect(paths.db_file())
    try:
        sync_dao.set_project_config(all_scope(), conn, project.slug, enabled=True, time="03:30")
    finally:
        conn.close()

    seen: dict = {}

    def _fake_check(scope, conn_, slug, pair_, *, day, trigger_kind, **kwargs):
        seen["slug"], seen["day"], seen["trigger"] = slug, day, trigger_kind
        assert kwargs.get("_connect") is None
        return {"run_id": 1, "status": "fail", "table_total": 7,
                "table_fail": 2, "table_warn": 1, "error": ""}

    notices: list = []

    def _fake_notify(slug, *, conn, subject, text, html_body, **kwargs):
        notices.append({"slug": slug, "subject": subject, "text": text})
        from iims_server.project_notify import ProjectNoticeOutcome
        return ProjectNoticeOutcome(feishu_sent=True, email_sent=True, reasons=[])

    results = sync_check.run_due_sync_checks(
        now=datetime(2026, 11, 19, 3, 31), check=_fake_check, notify=_fake_notify,
    )
    assert [r["slug"] for r in results] == [project.slug]
    assert seen == {"slug": project.slug, "day": 20261118, "trigger": "scheduled"}
    assert len(notices) == 1  # 只报忧：fail 轮发一条聚合
    assert "主从对账" in notices[0]["text"] and "20261118" in notices[0]["text"]
    conn = db.connect(paths.db_file())
    try:
        view = sync_dao.project_state_view(all_scope(), conn, project.slug)
        assert view["last_error"] == ""  # fail（发现差异）不是执行失败，不进状态列
        # 同日判重：再次 run_due 不再触发（last_run_at 已是今天）
        results2 = sync_check.run_due_sync_checks(
            now=datetime(2026, 11, 19, 3, 40), check=_fake_check, notify=_fake_notify,
        )
        assert results2 == [] and len(notices) == 1
    finally:
        conn.close()


def test_run_due_sync_checks_skips_ok_without_notice(server_app, project, source_instance):
    pair = _make_pair(server_app, project, source_instance, [
        {"table": "t1", "watermark": "", "row_count": True, "checksum": False, "enabled": True},
    ])
    conn = db.connect(paths.db_file())
    try:
        sync_dao.set_project_config(all_scope(), conn, project.slug, enabled=True, time="03:30")
    finally:
        conn.close()
    notices: list = []

    def _fake_check(scope, conn_, slug, pair_, *, day, trigger_kind, **kwargs):
        return {"run_id": 1, "status": "ok", "table_total": 1,
                "table_fail": 0, "table_warn": 0, "error": ""}

    def _fake_notify(*args, **kwargs):
        notices.append(1)
        raise AssertionError("ok 轮不该发通知（只报忧）")

    results = sync_check.run_due_sync_checks(
        now=datetime(2026, 11, 19, 3, 31), check=_fake_check, notify=_fake_notify,
    )
    assert results and results[0]["pairs"][0]["status"] == "ok"
    assert notices == []


def test_run_due_sync_checks_isolates_projects(server_app, project, source_instance):
    pair = _make_pair(server_app, project, source_instance, [])
    conn = db.connect(paths.db_file())
    try:
        sync_dao.set_project_config(all_scope(), conn, project.slug, enabled=True, time="03:30")
        projects_dao.create(all_scope(), conn, name="另一个对账项目")
    finally:
        conn.close()

    def _boom(scope, conn_, slug, pair_, *, day, trigger_kind, **kwargs):
        raise RuntimeError("链路炸了")

    results = sync_check.run_due_sync_checks(
        now=datetime(2026, 11, 19, 3, 31), check=_boom,
    )
    assert [r["slug"] for r in results] == [project.slug]
    assert "链路炸了" in results[0]["error"]
    conn = db.connect(paths.db_file())
    try:
        view = sync_dao.project_state_view(all_scope(), conn, project.slug)
        assert "链路炸了" in view["last_error"]  # 执行失败进状态列（自监控 C8 读它）
    finally:
        conn.close()


# ---------------------------------------------------------------- 8. 调度兜底与自监控


def test_tick_success_clears_global_state(server_app, monkeypatch):
    monkeypatch.setattr(
        sync_check, "run_due_sync_checks",
        lambda *a, **k: [{"slug": "p", "day": 20261118, "pairs": [], "error": ""}],
    )
    scheduler_mod._sync_check_tick()
    conn = db.connect(paths.db_file())
    try:
        row = self_check.get_state(conn, "sync_check_error")
        assert row is not None and row["value_text"] == ""
    finally:
        conn.close()


def test_tick_failure_records_global_state(server_app, monkeypatch):
    def boom():
        raise RuntimeError("SQLite 磁盘满")

    monkeypatch.setattr(sync_check, "run_due_sync_checks", boom)
    scheduler_mod._sync_check_tick()
    conn = db.connect(paths.db_file())
    try:
        row = self_check.get_state(conn, "sync_check_error")
        assert row is not None and "磁盘满" in row["value_text"]
        findings = self_check.collect_findings(
            conn, datetime(2026, 11, 19, 9, 0).astimezone()
        )
        assert "sync_check_error" in {f.key for f in findings}
    finally:
        conn.close()


def test_self_check_reports_project_sync_check_failure(server_app, project):
    conn = db.connect(paths.db_file())
    try:
        now = datetime(2026, 11, 19, 9, 0).astimezone()
        sync_dao.set_project_state(
            all_scope(), conn, project.slug, error="链路无法对账：无法建立连接", now=now
        )
        findings = self_check.collect_findings(conn, now)
        keys = {f.key for f in findings}
        assert f"sync_check_fail:{project.slug}" in keys
        # 成功（error 清空）后不再报
        sync_dao.set_project_state(all_scope(), conn, project.slug, error="", now=now)
        findings = self_check.collect_findings(conn, now)
        assert f"sync_check_fail:{project.slug}" not in {f.key for f in findings}
    finally:
        conn.close()


def test_retention_registration():
    """追加型表必须两处登记（漏登记就是只增不减，AGENTS §4.5）。"""
    from iims_server import retention

    assert retention.RETENTION_DAYS["sync_check_run"] == 90
    assert retention.RETENTION_DAYS["sync_check_table_result"] == 90
    assert "started_at" in retention._TABLES["sync_check_run"]
    assert "created_at" in retention._TABLES["sync_check_table_result"]


def test_migration_0033_present():
    """0033 在迁移表里且**只能向后追加**（仓库规则：只在末尾追加，不许插队/改历史）。"""
    from iims_server import migrations

    assert migrations.SCHEMA_VERSION == migrations.MIGRATIONS[-1].version
    assert migrations.SCHEMA_VERSION >= 33
    names = {m.version: m.name for m in migrations.MIGRATIONS}
    assert names[33] == "sync_reconciliation"
