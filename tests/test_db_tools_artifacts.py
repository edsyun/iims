# tests/test_db_tools_artifacts.py
"""落盘与命名：唯一碰文件系统的模块（路径按调用时取，spec §8）。"""

from __future__ import annotations

import re
from datetime import datetime, timezone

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
