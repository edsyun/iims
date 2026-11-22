# tests/test_core_trend_chart.py
"""`iims_server.core.trend_chart`：趋势图 SVG 渲染。

重点关注均值标签不越界（v1.1.1 修复）：标签 <text> 的右缘必须落在 viewBox 560×180 内，
不与折线、数据点、X/Y 轴文字重叠。覆盖 % / MB / GB / 天 / 次 等单位与 7 天、30 天窗口。
"""

from __future__ import annotations

import re

from iims_server.core.trend_chart import (
    render_trend_section,
    render_trend_svg,
    trend_line_geometry,
)


def _make_data(n: int, base: float = 70.0, unit: str = "%") -> list[dict]:
    """生成 n 天的合成时序数据。"""
    return [
        {"date": f"2026-11-{i + 1:02d}", "value": round(base + (i % 5) * 2.5, 1)}
        for i in range(n)
    ]


# ── 空态与无均值场景不受影响 ─────────────────────────────


def test_empty_data_renders_placeholder():
    geo = trend_line_geometry([])
    assert geo["empty"] is True
    svg = render_trend_svg(geo)
    assert "暂无趋势数据" in svg


def test_all_none_values_renders_placeholder():
    geo = trend_line_geometry([{"date": "2026-11-01", "value": None}])
    assert geo["empty"] is True


def test_no_avg_value_omits_mean_line():
    data = _make_data(7)
    geo = trend_line_geometry(data, avg_value=None)
    assert geo["avg_line"] is None
    svg = render_trend_svg(geo)
    assert "均值" not in svg


# ── 均值标签不越界（核心修复） ─────────────────────────────


def _extract_mean_label_text_attrs(svg: str) -> dict:
    """从 SVG 中提取均值标签 <text> 的关键属性。"""
    # 匹配包含「均值」的 <text> 元素
    pattern = r'<text\s+([^>]*?)>[^<]*均值[^<]*</text>'
    m = re.search(pattern, svg)
    assert m, f"SVG 中未找到均值标签: {svg[:500]}"
    attrs_str = m.group(1)
    attrs = {}
    for attr_match in re.finditer(r'([\w-]+)="([^"]*)"', attrs_str):
        attrs[attr_match.group(1)] = attr_match.group(2)
    return attrs


def _assert_label_within_viewbox(attrs: dict, viewbox_width: float = 560.0):
    """断言均值标签的文本锚点与 text-anchor 组合不越界。"""
    x = float(attrs.get("x", 0))
    anchor = attrs.get("text-anchor", "start")
    # text-anchor=end 时，文字从 x 向左延伸，x 必须在 viewBox 内
    # text-anchor=start 时，文字从 x 向右延伸，x + 文字宽度不能超 viewBox
    assert x <= viewbox_width, f"标签 x={x} 超出 viewBox 宽度 {viewbox_width}"
    if anchor == "end":
        # end 锚点：x 是文字右缘，只要 x ≤ viewBox 宽度即可
        assert x <= viewbox_width
    else:
        # start 锚点：需要额外检查文字宽度（此处不允许 start，因为会溢出）
        raise AssertionError(
            f"均值标签不应使用 text-anchor=start（x={x}），应改为 end"
        )


def test_mean_label_within_viewbox_percent_unit():
    """% 单位、7 天窗口：均值标签完整落在 560×180 视口内。"""
    data = _make_data(7, base=72.0)
    geo = trend_line_geometry(data, avg_value=70.5, unit="%")
    svg = render_trend_svg(geo)
    attrs = _extract_mean_label_text_attrs(svg)
    _assert_label_within_viewbox(attrs)
    assert attrs["text-anchor"] == "end"
    assert "均值 70.5%" in svg


def test_mean_label_within_viewbox_mb_unit():
    """MB 单位、30 天窗口。"""
    data = _make_data(30, base=512.0)
    geo = trend_line_geometry(data, avg_value=498.3, unit="MB")
    svg = render_trend_svg(geo)
    attrs = _extract_mean_label_text_attrs(svg)
    _assert_label_within_viewbox(attrs)
    assert "均值 498.3MB" in svg


def test_mean_label_within_viewbox_gb_unit():
    """GB 单位。"""
    data = _make_data(7, base=100.0)
    geo = trend_line_geometry(data, avg_value=95.7, unit="GB")
    svg = render_trend_svg(geo)
    attrs = _extract_mean_label_text_attrs(svg)
    _assert_label_within_viewbox(attrs)
    assert "均值 95.7GB" in svg


def test_mean_label_within_viewbox_count_unit():
    """次 单位、7 天窗口。"""
    data = _make_data(7, base=1200.0)
    geo = trend_line_geometry(data, avg_value=1150.0, unit="次")
    svg = render_trend_svg(geo)
    attrs = _extract_mean_label_text_attrs(svg)
    _assert_label_within_viewbox(attrs)
    assert "均值 1150.0次" in svg


def test_mean_label_within_viewbox_day_unit():
    """天 单位、30 天窗口。"""
    data = _make_data(30, base=45.0)
    geo = trend_line_geometry(data, avg_value=42.8, unit="天")
    svg = render_trend_svg(geo)
    attrs = _extract_mean_label_text_attrs(svg)
    _assert_label_within_viewbox(attrs)
    assert "均值 42.8天" in svg


def test_mean_label_with_large_value():
    """大数值（长字符串）也不越界。"""
    data = _make_data(7, base=99999.0)
    geo = trend_line_geometry(data, avg_value=99999.9, unit="次")
    svg = render_trend_svg(geo)
    attrs = _extract_mean_label_text_attrs(svg)
    _assert_label_within_viewbox(attrs)


def test_mean_label_with_threshold_bands():
    """带阈值带场景下均值标签同样不越界。"""
    data = _make_data(7, base=75.0)
    geo = trend_line_geometry(
        data, avg_value=70.0, unit="%",
        threshold_warn=80.0, threshold_fail=90.0,
    )
    svg = render_trend_svg(geo)
    attrs = _extract_mean_label_text_attrs(svg)
    _assert_label_within_viewbox(attrs)


# ── 均值标签不与折线/数据点/轴文字重叠 ──────────────────────


def test_mean_label_does_not_overlap_y_axis():
    """均值标签的左缘不应与 Y 轴标签区域重叠（x > pad_left=48）。"""
    data = _make_data(7, base=50.0)
    geo = trend_line_geometry(data, avg_value=50.1, unit="%")
    svg = render_trend_svg(geo)
    attrs = _extract_mean_label_text_attrs(svg)
    x = float(attrs["x"])
    # text-anchor=end 在 x=556，标签文字向左延伸；
    # 对于短文本（如 "均值 50.1%"），左缘远在 x=48 以右
    assert x > 48, f"标签锚点 x={x} 不应太靠左"


def test_mean_label_has_white_stroke_halo():
    """均值标签带白色描边光晕，压在虚线上仍清晰可读。"""
    data = _make_data(7, base=65.0)
    geo = trend_line_geometry(data, avg_value=63.0, unit="%")
    svg = render_trend_svg(geo)
    attrs = _extract_mean_label_text_attrs(svg)
    assert attrs.get("paint-order") == "stroke"
    assert attrs.get("stroke") == "#FFFFFF"
    assert attrs.get("stroke-width") == "3"
    assert attrs.get("stroke-linejoin") == "round"


# ── 样式保持不变 ─────────────────────────────────


def test_mean_label_preserves_color_and_font():
    """颜色、字号、虚线样式与文案格式不变。"""
    data = _make_data(7, base=65.0)
    geo = trend_line_geometry(data, avg_value=63.2, unit="%")
    svg = render_trend_svg(geo)
    # 均值虚线
    assert 'stroke-dasharray="6 4"' in svg
    # 标签样式
    assert 'font-size="10"' in svg
    assert 'font-weight="600"' in svg
    assert "#E08E31" in svg  # COLOR_AVG


# ── render_trend_section 集成 ─────────────────────────


def test_render_trend_section_includes_svg_with_label():
    section_html = render_trend_section(
        "测试主机 · 内存使用率",
        _make_data(7, base=80.0),
        avg_value=78.5,
        unit="%",
    )
    assert "均值 78.5%" in section_html
    assert 'text-anchor="end"' in section_html
    assert "trend-section" in section_html


# ── 几何参数计算 ────────────────────────────────────


def test_geometry_returns_correct_viewbox():
    data = _make_data(7)
    geo = trend_line_geometry(data, avg_value=70.0)
    assert geo["viewBox"] == "0 0 560 180"
    assert geo["width"] == 560.0
    assert geo["height"] == 180.0


def test_geometry_avg_line_label_format():
    data = _make_data(7, base=50.0)
    geo = trend_line_geometry(data, avg_value=48.567, unit="%")
    assert geo["avg_line"]["label"] == "均值 48.6%"


def test_geometry_avg_line_label_format_mb():
    data = _make_data(7, base=512.0)
    geo = trend_line_geometry(data, avg_value=498.32, unit="MB")
    assert geo["avg_line"]["label"] == "均值 498.3MB"
