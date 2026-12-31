# tests/test_db_migrate_fastpath.py
"""守卫 ``tests/conftest.py`` 的迁移快路径（session 级模板库复制）与逐条迁移等价。

模板库只由 ``db.migrate`` 全量跑一次生成，后续用例复制它来省掉重复执行 48 条迁移。
这里用一次真实全量迁移对照模板库的完整 schema 与版本记录，防止快路径与
``iims_server/migrations.py`` 漂移；若将来新增迁移而模板未同步，本用例立刻红。
"""

from iims_server import db
from iims_server.migrations import SCHEMA_VERSION


def _schema_snapshot(conn):
    master = conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "ORDER BY type, name, tbl_name"
    ).fetchall()
    # applied_at 是迁移执行时的墙钟时间（跨秒会不同），只比版本与名称；
    # 非空性由本用例单独断言，避免把"时间戳不同"误判为 schema 漂移。
    versions = conn.execute(
        "SELECT version, name FROM schema_version ORDER BY version"
    ).fetchall()
    return (
        [tuple(row) for row in master],
        [tuple(row) for row in versions],
    )


def test_db_template_matches_full_migration(_migrated_db_template, tmp_path):
    """模板库与逐条 ``db.migrate`` 的 sqlite_master / schema_version 完全一致。"""
    full = tmp_path / "full" / "iims.db"
    conn = db.connect(full)
    try:
        assert db.migrate(conn) == SCHEMA_VERSION
        expected = _schema_snapshot(conn)
    finally:
        conn.close()

    tpl = db.connect(_migrated_db_template)
    try:
        assert db.schema_version(tpl) == SCHEMA_VERSION
        assert tpl.execute(
            "SELECT COUNT(*) FROM schema_version WHERE applied_at IS NULL OR applied_at = ''"
        ).fetchone()[0] == 0, "模板库存在空的 applied_at"
        actual = _schema_snapshot(tpl)
    finally:
        tpl.close()

    assert actual == expected, "模板库 schema 与逐条迁移产物不一致（快路径已漂移）"


def test_seeded_db_is_independent_from_template(_migrated_db_template, tmp_path):
    """复制出的用例库可独立写入，且不影响模板库（并行/多用例隔离前提）。"""
    from tests.conftest import _seed_db_from_template

    db_file = tmp_path / "case" / "iims.db"
    _seed_db_from_template(db_file, _migrated_db_template)

    conn = db.connect(db_file)
    try:
        assert db.schema_version(conn) == SCHEMA_VERSION
        conn.execute("CREATE TABLE _probe_isolation (x INTEGER)")
    finally:
        conn.close()

    # 同一用例的 server_app / server_conn 可能指向同一个库：再次播种不得覆盖已有数据。
    _seed_db_from_template(db_file, _migrated_db_template)
    again = db.connect(db_file)
    try:
        assert again.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = '_probe_isolation'"
        ).fetchone() is not None, "重复播种覆盖了已存在的用例库"
    finally:
        again.close()

    tpl = db.connect(_migrated_db_template)
    try:
        has_probe = tpl.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = '_probe_isolation'"
        ).fetchone()
        assert has_probe is None, "用例库的写入污染了模板库"
    finally:
        tpl.close()


def test_seeded_db_repairs_empty_placeholder(_migrated_db_template, tmp_path):
    """已有空库占位文件时，播种补齐 schema（等价于旧实现的幂等 db.migrate）。"""
    from tests.conftest import _seed_db_from_template

    db_file = tmp_path / "placeholder" / "iims.db"
    db_file.parent.mkdir(parents=True)
    db.connect(db_file).close()  # 只建文件，不带任何表

    _seed_db_from_template(db_file, _migrated_db_template)
    conn = db.connect(db_file)
    try:
        assert db.schema_version(conn) == SCHEMA_VERSION
    finally:
        conn.close()
