# tests/test_server_web_table_stats.py
"""数据库表空间一览页（routes_table_stats）：最近一轮快照渲染 / 空态 / 隔离 / 坏形状。

硬约束（与页面对齐，AGENTS §2）：
1. **绝不连真实数据库**：页面只读 SQLite 的 item_result 快照——本文件全部用假行播种；
2. **「拿不到」不显示 0**：无轮次 → 中文空态；坏形状 detail → 「-」，绝不 500；
3. **口径脚注逐字钉住**：估算值 / 与「数据容量」同口径 / TopN 余量给条数不给明细；
4. **项目隔离**：scope 第一参数（latest_completed 内部 `scope.require`），A 项目的
   轮次对 B 项目不可见。
"""

from __future__ import annotations

import json
import re

import pytest

from iims_server import db, paths
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope

_MB = 1024 * 1024


def _compact(text: str) -> str:
    """剥掉标签间空白（Jinja 缩进），便于整行断言（与模板渲染产物同形）。"""
    return re.sub(r">\s+<", "><", text)


@pytest.fixture
def admin_client(server_client, login, server_admin):
    """已登录超管的 TestClient（与入口守卫测试同款登录链）。"""
    _, password = server_admin
    assert login("root", password).status_code in (200, 303), "超管登录失败"
    return server_client


def _seed_run(conn, slug: str, run_id: int, *, day: str = "2026-11-19", status: str = "ok"):
    conn.execute(
        "INSERT INTO inspection_run(id, project_slug, kind, triggered_by,"
        " started_at, finished_at, status)"
        f" VALUES ({run_id}, ?, 'db', 'root',"
        f" '{day}T10:00:00', '{day}T10:01:00', ?)",
        (slug, status),
    )


def _seed_db_row(conn, run_id: int, ordinal: int, name: str, detail: dict, *, verdict: str = "ok"):
    conn.execute(
        "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict,"
        " elapsed_ms, detail_json) VALUES (?, 'db', ?, ?, ?, ?, 100, ?)",
        (run_id, ordinal, name, name.split("-")[0], verdict,
         json.dumps(detail, ensure_ascii=False)),
    )


def _db_detail(summary: str, tables: list | None, total: int | None) -> dict:
    detail = {
        "instance": {"name": "订单系统-主库", "kind": "mysql", "host": "10.0.0.1", "port": 3306},
        "metrics": {"表统计": summary},
    }
    if tables is not None:
        detail["table_stats"] = tables
    if total is not None:
        detail["table_stats_total"] = total
    return detail


def _standard_tables() -> list[dict]:
    return [
        {"table_name": "t_orders", "table_rows": 300,
         "data_bytes": 2 * 1024**3, "index_bytes": 20 * _MB, "data_free_bytes": 4 * _MB},
        {"table_name": "t_logs", "table_rows": None,
         "data_bytes": 512 * _MB, "index_bytes": 0, "data_free_bytes": None},
    ]


def test_page_renders_latest_run_snapshot(admin_client, server_conn, server_project):
    """最近一轮的快照按实例分段渲染：汇总行、表级行、碎片列、TopN 余量、口径脚注。"""
    conn = server_conn
    _seed_run(conn, server_project.slug, 7)
    _seed_db_row(conn, 7, 0, "订单系统-主库", _db_detail(
        "2 张表 · 约 450 行 · 数据 2.5 GB + 索引 20.0 MB · 共 2.5 GB",
        _standard_tables(), total=5,
    ))
    conn.commit()

    page = admin_client.get(f"/projects/{server_project.slug}/table-stats")
    assert page.status_code == 200
    text = _compact(page.text)
    assert "订单系统-主库" in text
    assert "2 张表 · 约 450 行 · 数据 2.5 GB + 索引 20.0 MB · 共 2.5 GB" in text
    # 表级行：None → 「-」；0 是真实测量值 → "0.00"；总占用 = 数据 + 索引
    # （数字列 td 带 class="num"——右对齐样式钩子，与 app.css 的 .table td.num 成对）
    assert ('<td>t_orders</td><td class="num">300</td><td class="num">2048.00</td>'
            '<td class="num">20.00</td><td class="num">2068.00</td>') in text
    assert ('<td>t_logs</td><td class="num">-</td><td class="num">512.00</td>'
            '<td class="num">0.00</td><td class="num">512.00</td><td class="num">-</td>') in text
    # 有任一 DATA_FREE 才渲染碎片列（动态列集）
    assert text.count('<th class="num">碎片空间(MB)</th>') == 1
    # TopN 余量给条数不给明细（total=5 > 明细 2）
    assert "还有 3 张未列出" in text
    # 口径脚注逐字（与日报同句）
    assert "估算值" in text and "与「数据容量」同口径" in text
    # 二级导航有入口（可达性另有 entries 守卫）
    assert "/table-stats" in text and "表空间一览" in text


def test_page_uses_latest_completed_run(admin_client, server_conn, server_project):
    """多轮并存 → 只取最近完成轮次（旧轮次的表不出现在页面上）。"""
    conn = server_conn
    _seed_run(conn, server_project.slug, 7, day="2026-11-17")
    _seed_db_row(conn, 7, 0, "订单系统-主库", _db_detail(
        "1 张表", [{"table_name": "old_t", "table_rows": 1,
                    "data_bytes": 1, "index_bytes": 0, "data_free_bytes": None}], total=1,
    ))
    _seed_run(conn, server_project.slug, 8, day="2026-11-19")
    _seed_db_row(conn, 8, 0, "订单系统-主库", _db_detail(
        "1 张表", [{"table_name": "new_t", "table_rows": 2,
                    "data_bytes": 2, "index_bytes": 0, "data_free_bytes": None}], total=1,
    ))
    conn.commit()

    text = admin_client.get(f"/projects/{server_project.slug}/table-stats").text
    assert "new_t" in text
    assert "old_t" not in text


def test_page_empty_state_without_runs(admin_client, server_conn, server_project):
    """无完成轮次 → 中文空态（不显示 0、不白屏）。"""
    page = admin_client.get(f"/projects/{server_project.slug}/table-stats")
    assert page.status_code == 200
    assert "还没有完成的巡检轮次" in page.text


def test_page_bad_shape_detail_renders_dash(admin_client, server_conn, server_project):
    """detail_json 是任意形状（历史行/手改数据）→ 单元格降级「-」，绝不 500。"""
    conn = server_conn
    _seed_run(conn, server_project.slug, 7)
    _seed_db_row(conn, 7, 0, "订单系统-主库", {
        "instance": {"name": "订单系统-主库", "kind": "mysql", "host": "h", "port": 3306},
        "table_stats": [
            "not-a-dict",
            {"bogus_key": 1},
            {"table_name": "t1", "table_rows": "oops", "data_bytes": "x"},
        ],
        "table_stats_total": "not-an-int",
    })
    conn.commit()

    page = admin_client.get(f"/projects/{server_project.slug}/table-stats")
    assert page.status_code == 200
    assert ('<td>t1</td><td class="num">-</td><td class="num">-</td>'
            '<td class="num">-</td><td class="num">-</td>') in _compact(page.text)
    assert "张未列出" not in page.text  # total 非 int → 无余量提示


def test_json_api_shape(admin_client, server_conn, server_project):
    """JSON 通道与页面同款载荷（逐键一致），供程序化消费。"""
    conn = server_conn
    _seed_run(conn, server_project.slug, 7)
    _seed_db_row(conn, 7, 0, "订单系统-主库", _db_detail(
        "2 张表", _standard_tables(), total=5,
    ))
    conn.commit()

    resp = admin_client.get(f"/projects/{server_project.slug}/table-stats.json")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["state"] == "ok"
    assert payload["run_id"] == 7
    assert payload["collected_at"]
    assert len(payload["instances"]) == 1
    inst = payload["instances"][0]
    assert inst["name"] == "订单系统-主库"
    assert inst["kind_label"] == "MySQL"
    assert inst["rest"] == 3 and inst["has_free"] is True
    assert inst["tables"][0] == {
        "name": "t_orders", "rows_text": "300",
        "data_mb": "2048.00", "index_mb": "20.00",
        "total_mb": "2068.00", "free_mb": "4.00",
    }
    assert inst["tables"][1]["rows_text"] == "-"


def test_json_project_isolation(admin_client, server_conn, server_project):
    """A 项目的轮次对 B 项目不可见（scope 第一参数，latest_completed 内部 require）。"""
    conn = server_conn
    _seed_run(conn, server_project.slug, 7)
    _seed_db_row(conn, 7, 0, "订单系统-主库", _db_detail("2 张表", _standard_tables(), total=5))
    conn.commit()

    other_conn = db.connect(paths.db_file())
    try:
        other = projects_dao.create(all_scope(), other_conn, name="隔离项目").slug
    finally:
        other_conn.close()

    payload = admin_client.get(f"/projects/{other}/table-stats.json").json()
    assert payload["state"] == "no_run" and payload["instances"] == []
    payload_a = admin_client.get(f"/projects/{server_project.slug}/table-stats.json").json()
    assert payload_a["state"] == "ok" and len(payload_a["instances"]) == 1


def test_missing_project_404(admin_client, server_client):
    """不存在的项目 → 404（页面与 JSON 同口径）。"""
    assert admin_client.get("/projects/no-such-project/table-stats").status_code == 404
    assert admin_client.get("/projects/no-such-project/table-stats.json").status_code == 404
