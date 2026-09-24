# tests/test_db_tools_artifacts.py
"""落盘与命名：唯一碰文件系统的模块（路径按调用时取，spec §8）。"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone

import pytest

from iims_server import paths
from iims_server.db_tools import artifacts

WHEN = datetime(2026, 9, 20, 15, 30, 5, tzinfo=timezone.utc)

# 文件名渲染的是**本地时间**（面向用户），所以期望值一律由 WHEN.astimezone() 推导，
# 不写死 153005 —— 同 tests/test_report.py 的口径，避免用例只在 UTC 机器上绿。
STAMP = f"{WHEN.astimezone():%Y-%m-%d_%H%M%S}"


def test_filename_carries_project_dbs_and_seconds():
    """带时分秒：报告那套"同日覆盖"语义在这里是错的（会静默销毁 DBA 已下载的脚本）。"""
    name = artifacts.script_filename("演示项目", "dfrhn_pos_test", "dfrhn_pos_test_1", WHEN)
    assert name == f"演示项目_变更脚本_dfrhn_pos_test_to_dfrhn_pos_test_1_{STAMP}.sql"
    # `_STAMP_FORMAT = "%Y-%m-%d_%H%M%S"`：日期带横线，所以是 `\d{4}-\d{2}-\d{2}_\d{6}`
    # （计划原文写的 `_\d{8}_\d{6}` 匹配不上自己的格式，UTC 机器上同样红）。
    assert re.search(r"_\d{4}-\d{2}-\d{2}_\d{6}\.sql$", name)


def test_filename_sanitises_project_name_and_db_names():
    """项目名走 `safe_name_component`；库名只留 MySQL 库名字符（防路径注入）。"""
    name = artifacts.script_filename("演示/项目", "db`1", "db 2", WHEN)
    assert "/" not in name and "`" not in name and " " not in name
    assert name.endswith(f"_{STAMP}.sql")


def test_write_script_is_atomic_and_lists_back():
    """写进去就能列出来；先写临时文件再 replace，失败不留半个文件。

    刻意**不依赖 `server_app`**：`tests/conftest.py` 的 autouse 夹具
    `_isolate_server_paths` 已经把 `IIMS_DATA_DIR` 指到本用例的临时目录，
    而 `paths.reports_dir()` 是按**调用时**的环境变量现算的。这样本文件在
    桌面端 venv（没有 fastapi）里也真跑，而不是被 skip。
    """
    path = artifacts.write_script("演示项目", "演示项目_变更脚本_a_to_b_2026-09-20_153005.sql",
                                  "ALTER TABLE `t` ENGINE=InnoDB;\n")
    assert path.is_file()
    assert path.read_text(encoding="utf-8").startswith("ALTER TABLE")
    assert path.parent == paths.reports_dir() / "演示项目"

    items = artifacts.list_scripts("演示项目")
    assert [item["name"] for item in items] == [path.name]
    assert items[0]["size_kb"] >= 1
    assert artifacts.list_scripts("不存在的项目") == []


def test_list_scripts_ignores_html_reports():
    """只列 `.sql`：历史报告页只 glob `*.html`，两边互不干扰。"""
    root = paths.reports_dir() / "演示项目"
    root.mkdir(parents=True, exist_ok=True)
    (root / "演示项目_2026-09-20.html").write_text("<html></html>", encoding="utf-8")
    artifacts.write_script("演示项目", "演示项目_变更脚本_a_to_b_2026-09-20_153005.sql", "select 1;\n")

    assert [item["name"] for item in artifacts.list_scripts("演示项目")] == [
        "演示项目_变更脚本_a_to_b_2026-09-20_153005.sql"
    ]


# ============ 回修 13：三处 Important ============

def test_list_scripts_orders_by_mtime_not_filename():
    """列表按 **mtime 倒序**，不是文件名字典序（时间戳在最后一段，库名对主导字典序）。

    刻意构造"字典序"与"时间顺序"相反的一对：``zdb..._100000`` 是**旧**的，
    ``adb..._120000`` 才是新的。字典序倒序先给 ``zdb``（旧脚本报成最新），
    只有按 mtime 才给 ``adb``。
    """
    root = paths.reports_dir() / "排序项目"
    root.mkdir(parents=True, exist_ok=True)
    older = root / "演示项目_变更脚本_zdb_to_t_2026-09-20_100000.sql"
    newer = root / "演示项目_变更脚本_adb_to_t_2026-09-20_120000.sql"
    older.write_text("select 1;\n", encoding="utf-8")
    newer.write_text("select 2;\n", encoding="utf-8")
    os.utime(older, (1_700_000_000, 1_700_000_000))
    os.utime(newer, (1_700_000_100, 1_700_000_100))

    assert [item["name"] for item in artifacts.list_scripts("排序项目")] == [
        newer.name, older.name
    ]


def test_list_scripts_size_kb_rounds_up_and_zero_stays_zero():
    """`(size + 1023) // 1024`：1025 B → 2 KB（`round` 会给出 1）；0 字节如实报 0。"""
    root = paths.reports_dir() / "大小项目"
    root.mkdir(parents=True, exist_ok=True)
    (root / "a_to_b_1025.sql").write_bytes(b"x" * 1025)
    (root / "a_to_b_empty.sql").write_bytes(b"")

    by_name = {item["name"]: item["size_kb"] for item in artifacts.list_scripts("大小项目")}
    assert by_name["a_to_b_1025.sql"] == 2
    assert by_name["a_to_b_empty.sql"] == 0


def test_filename_disambiguates_cleaned_db_names():
    """清洗撞名必须挂摘要区分；没改字的普通 ASCII 库名逐字保持可读名字。"""
    plain = artifacts.script_filename("演示项目", "postest", "postest", WHEN)
    assert plain == f"演示项目_变更脚本_postest_to_postest_{STAMP}.sql"

    dashed = artifacts.script_filename("演示项目", "pos-test", "postest", WHEN)
    spaced = artifacts.script_filename("演示项目", "pos test", "postest", WHEN)
    assert dashed != plain and spaced != plain and dashed != spaced

    # 两个不同的非 ASCII 库名对都清洗成 `db_to_db`：只能靠摘要区分。
    cn_a = artifacts.script_filename("演示项目", "库甲", "库乙", WHEN)
    cn_b = artifacts.script_filename("演示项目", "数据库一", "数据库二", WHEN)
    assert cn_a != cn_b
    assert "_db_to_db_" in cn_a and "_db_to_db_" in cn_b
    for name in (dashed, spaced, cn_a, cn_b):
        assert "/" not in name and "`" not in name and " " not in name
        assert name.endswith(f"_{STAMP}.sql")


def test_write_script_rejects_path_traversal_slug_and_creates_nothing():
    """slug 是 FS 边界：`../../x` 必须被中文 ValueError 挡下，且一个目录都不许建。

    `list_scripts` 的选择是**同样抛**（不是返回 ``[]``）：非法 slug 是调用方 bug 或
    探测，和"这个项目还没有脚本"不是一回事（文档写在 `list_scripts` 的 docstring 里）。
    """
    root = paths.reports_dir()
    root.mkdir(parents=True, exist_ok=True)
    escaped = (root / "../../x").resolve()
    assert not escaped.exists()

    with pytest.raises(ValueError) as excinfo:
        artifacts.write_script("../../x", "a_to_b_2026-09-20_153005.sql", "select 1;\n")
    assert "非法" in str(excinfo.value)
    assert not escaped.exists()

    with pytest.raises(ValueError):
        artifacts.list_scripts("../../x")
    assert not escaped.exists()


def test_write_script_rejects_nul_in_filename():
    """NUL 若漏过守卫，会在 `write_text` 里冒成英文 `embedded null byte`。"""
    with pytest.raises(ValueError) as excinfo:
        artifacts.write_script("demo", "bad\x00name.sql", "select 1;\n")
    assert "非法" in str(excinfo.value)
