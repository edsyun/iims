# tests/test_slow_sql_special_report.py
"""慢 SQL 专项报告增强：统计总览 / 归因分布 / 优化建议三段。"""

from iims_server.reporter.slow_sql_special import render_special_report


def _items():
    return [
        {
            "sql_digest": "select * from t_order where name like '%abc%'",
            "sql_template": "select * from t_order where name like '%abc%'",
            "schema_name": "appdb",
            "instance_name": "订单-主库",
            "max_ms": 6500.0,
            "avg_ms": 3200.0,
            "window_count": 40,
            "window_rows_examined": 9_000_000,
            "window_rows_sent": 3,
            "collected_at": "2026-11-19T10:00:00",
            "no_index_used": 12,
            "select_scan": 8,
        },
        {
            "sql_digest": "update t_user set status=1 where id=2 limit 1",
            "sql_template": "update t_user set status=1 where id=2 limit 1",
            "schema_name": "appdb",
            "instance_name": "用户-从库",
            "max_ms": 1500.0,
            "avg_ms": 1100.0,
            "window_count": 5,
            "window_rows_examined": 30,
            "window_rows_sent": 1,
            "collected_at": "2026-11-18T10:00:00",
        },
    ]


def test_report_contains_three_new_sections():
    html = render_special_report(
        project_name="测试项目", project_slug="test", items=_items(), range_label="最近 30 天"
    )
    assert "统计总览" in html
    assert "归因分布" in html
    assert "优化建议" in html
    assert "按实例" in html and "按 SQL 类型" in html


def test_report_has_attribution_badges_and_evidence():
    html = render_special_report(
        project_name="测试项目", project_slug="test", items=_items()
    )
    assert "LIKE 前缀模糊" in html
    assert "扫描 / 返回" in html
    assert "仅供参考" in html


def test_report_escapes_sql_and_has_no_js():
    items = _items()
    items[0]["sql_template"] = "<script>alert(1)</script>select 1"
    html = render_special_report(project_name="<b>x</b>", project_slug="test", items=items)
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "<script" not in html.lower()


def test_report_empty_state():
    html = render_special_report(project_name="测试项目", project_slug="test", items=[])
    assert "没有慢 SQL 记录" in html
    assert "没有需要建议" in html
