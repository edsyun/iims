# iims/core/trend_chart.py
"""日报趋势图 SVG 渲染（v1.1 趋势基线）。

纯 Python 计算 + inline SVG，不引第三方 JS 库（内网交付环境不一定能出公网）。
与 `iims_server/web/overview.py` 的 `donut_geometry()` 同源：坐标在 Python 端算完，
模板只负责把数字填进 SVG 标签。

**数据格式**：
- 输入：`[{"date": "2026-11-01", "value": 72.5}, ...]`，按日期升序
- 输出：SVG HTML 字符串，可直接嵌入日报

**视觉规范**（与现有系统一致）：
- 折线蓝 `#2E75B6`、均值橙 `#E08E31`、上升红 `#b4232a`、下降绿 `#1f7a4d`
- 字体：SF Mono / Menlo / Consolas / monospace
"""

from __future__ import annotations

import math
from typing import Sequence

__all__ = [
    "trend_line_geometry",
    "render_trend_svg",
    "render_trend_section",
    "format_deviation",
]

# 配色（与 overview.py / app.css 同源）
COLOR_LINE = "#2E75B6"  # 品牌蓝
COLOR_FILL = "rgba(46,117,182,0.08)"  # 品牌蓝 8% 透明
COLOR_AVG = "#E08E31"  # 对比橙
COLOR_POINT = "#1F497D"  # 深蓝
COLOR_UP = "#b4232a"  # 异常红
COLOR_DOWN = "#1f7a4d"  # 正常绿
COLOR_FLAT = "#8a99ad"  # 中性灰
COLOR_WARN = "rgba(224,142,49,0.08)"  # 警戒黄
COLOR_FAIL = "rgba(192,80,77,0.08)"  # 告警红
COLOR_GRID = "#e8e8e8"
COLOR_LABEL = "#5a6a80"


def trend_line_geometry(
    data: Sequence[dict],
    *,
    avg_value: float | None = None,
    width: float = 560.0,
    height: float = 180.0,
    pad_left: float = 48.0,
    pad_right: float = 16.0,
    pad_top: float = 20.0,
    pad_bottom: float = 32.0,
    y_min: float | None = None,
    y_max: float | None = None,
    unit: str = "%",
    threshold_warn: float | None = None,
    threshold_fail: float | None = None,
) -> dict:
    """计算趋势图 SVG 所需的全部几何参数。

    Args:
        data: [{"date": "2026-11-01", "value": 72.5}, ...]，按日期升序
        avg_value: 历史平均值（None 则不渲染均值线）
        width/height: SVG 画布尺寸
        pad_*: 内边距（留给坐标轴标签）
        y_min/y_max: Y 轴范围（None 则自动从数据推导）
        unit: 数值单位（用于 tooltip 和 Y 轴标签）
        threshold_warn: 警戒阈值（黄色带）
        threshold_fail: 告警阈值（红色带）

    Returns:
        包含所有 SVG 渲染所需几何参数的字典。
    """
    if not data:
        return {"empty": True}

    # 提取有效数据点
    points = [(d["date"], d.get("value")) for d in data if d.get("value") is not None]
    if not points:
        return {"empty": True}

    values = [v for _, v in points]

    # Y 轴范围
    if y_min is None:
        y_min = min(values)
        if avg_value is not None:
            y_min = min(y_min, avg_value)
        if threshold_warn is not None:
            y_min = min(y_min, threshold_warn)
        y_min = max(0, y_min - 5)  # 留 5% 下边距

    if y_max is None:
        y_max = max(values)
        if avg_value is not None:
            y_max = max(y_max, avg_value)
        if threshold_fail is not None:
            y_max = max(y_max, threshold_fail)
        y_max = min(100 if unit == "%" else y_max * 1.2, y_max + 10)  # 留 10% 上边距

    # 绘图区域
    plot_width = width - pad_left - pad_right
    plot_height = height - pad_top - pad_bottom

    # X 坐标：均匀分布
    n = len(points)
    x_step = plot_width / max(1, n - 1) if n > 1 else 0

    def to_y(v: float) -> float:
        """数值转 Y 坐标（SVG 坐标系 Y 轴向下）。"""
        if y_max == y_min:
            return pad_top + plot_height / 2
        ratio = (v - y_min) / (y_max - y_min)
        return pad_top + plot_height * (1 - ratio)

    def to_x(i: int) -> float:
        """索引转 X 坐标。"""
        return pad_left + i * x_step

    # 数据点坐标
    coords = [(to_x(i), to_y(v)) for i, (_, v) in enumerate(points)]

    # 折线路径
    polyline = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)

    # 填充区域路径（闭合到底部）
    if coords:
        bottom_y = pad_top + plot_height
        area_path = (
            f"M{coords[0][0]:.1f},{coords[0][1]:.1f} "
            + " ".join(f"L{x:.1f},{y:.1f}" for x, y in coords)
            + f" L{coords[-1][0]:.1f},{bottom_y:.1f} L{coords[0][0]:.1f},{bottom_y:.1f} Z"
        )
    else:
        area_path = ""

    # 数据点（带 tooltip）
    point_elements = [
        {"cx": x, "cy": y, "title": f"{date}：{v}{unit}"}
        for (x, y), (date, v) in zip(coords, points)
    ]

    # X 轴标签（日期）
    x_labels = []
    # 最多显示 7 个标签，避免拥挤
    label_step = max(1, n // 7)
    for i in range(0, n, label_step):
        date_str = points[i][0]
        # 只显示月-日
        short_date = date_str[5:] if len(date_str) >= 10 else date_str
        x_labels.append({"x": to_x(i), "text": short_date})

    # Y 轴标签（3-4 个刻度）
    y_lines = []
    y_labels = []
    n_ticks = 4
    for i in range(n_ticks + 1):
        ratio = i / n_ticks
        y_val = y_min + (y_max - y_min) * ratio
        y_pos = to_y(y_val)
        y_lines.append({"y": y_pos})
        y_labels.append({"y": y_pos, "text": f"{y_val:.0f}{unit}"})

    # 均值线
    avg_line = None
    if avg_value is not None:
        avg_y = to_y(avg_value)
        avg_line = {
            "y1": avg_y,
            "y2": avg_y,
            "label": f"均值 {avg_value:.1f}{unit}",
        }

    # 阈值警戒带
    threshold_bands = []
    if threshold_fail is not None and threshold_fail <= y_max:
        fail_y = to_y(threshold_fail)
        top_y = to_y(y_max)
        threshold_bands.append({
            "y": top_y,
            "height": fail_y - top_y,
            "fill": COLOR_FAIL,
            "class": "threshold-fail",
        })
    if threshold_warn is not None and threshold_warn <= y_max:
        warn_y = to_y(threshold_warn)
        fail_y = to_y(threshold_fail) if threshold_fail else to_y(y_max)
        threshold_bands.append({
            "y": fail_y,
            "height": warn_y - fail_y,
            "fill": COLOR_WARN,
            "class": "threshold-warn",
        })

    # 趋势箭头与偏离度
    trend = _compute_trend(values, avg_value, unit)

    return {
        "empty": False,
        "viewBox": f"0 0 {width:.0f} {height:.0f}",
        "width": width,
        "height": height,
        "polyline": polyline,
        "area_path": area_path,
        "points": point_elements,
        "x_labels": x_labels,
        "y_lines": y_lines,
        "y_labels": y_labels,
        "avg_line": avg_line,
        "threshold_bands": threshold_bands,
        "trend": trend,
        "y_axis": {"min": y_min, "max": y_max},
    }


def _compute_trend(
    values: list[float], avg_value: float | None, unit: str
) -> dict:
    """计算趋势箭头和偏离度。"""
    if not values:
        return {"arrow": "·", "text": "-", "color": COLOR_FLAT}

    latest = values[-1]

    if avg_value is None or avg_value == 0:
        return {"arrow": "·", "text": "-", "color": COLOR_FLAT}

    deviation = (latest - avg_value) / avg_value * 100

    if deviation > 2:
        arrow, color = "▲", COLOR_UP
    elif deviation < -2:
        arrow, color = "▼", COLOR_DOWN
    else:
        arrow, color = "·", COLOR_FLAT

    sign = "+" if deviation >= 0 else ""
    text = f"{sign}{deviation:.1f}%"

    return {"arrow": arrow, "text": text, "color": color, "deviation": deviation}


def render_trend_svg(geo: dict) -> str:
    """把 trend_line_geometry() 的返回值渲染成 SVG HTML 字符串。"""
    if geo.get("empty"):
        return '<svg class="trend-chart" viewBox="0 0 560 180"><text x="280" y="90" text-anchor="middle" fill="#8a99ad">暂无趋势数据</text></svg>'

    parts = [f'<svg class="trend-chart" viewBox="{geo["viewBox"]}" preserveAspectRatio="xMidYMid meet">']

    # 背景网格线
    for line in geo["y_lines"]:
        parts.append(
            f'<line x1="48" y1="{line["y"]:.1f}" x2="544" y2="{line["y"]:.1f}" '
            f'stroke="{COLOR_GRID}" stroke-width="0.5"/>'
        )

    # 阈值警戒带
    for band in geo["threshold_bands"]:
        parts.append(
            f'<rect x="48" y="{band["y"]:.1f}" width="496" height="{band["height"]:.1f}" '
            f'fill="{band["fill"]}"/>'
        )

    # 填充区域
    if geo["area_path"]:
        parts.append(f'<path d="{geo["area_path"]}" fill="{COLOR_FILL}"/>')

    # 均值线
    if geo["avg_line"]:
        avg = geo["avg_line"]
        parts.append(
            f'<line x1="48" y1="{avg["y1"]:.1f}" x2="544" y2="{avg["y2"]:.1f}" '
            f'stroke="{COLOR_AVG}" stroke-width="1.5" stroke-dasharray="6 4"/>'
        )
        # 均值标签：text-anchor=end 确保文字向左延伸、不溢出 viewBox 右缘；
        # paint-order=stroke + 白色描边光晕，保证压在虚线上仍清晰可读
        parts.append(
            f'<text x="556" y="{avg["y1"] + 4:.1f}" text-anchor="end" font-size="10" '
            f'fill="{COLOR_AVG}" font-weight="600" '
            f'paint-order="stroke" stroke="#FFFFFF" stroke-width="3" stroke-linejoin="round">'
            f'{_escape(avg["label"])}</text>'
        )

    # 折线
    parts.append(
        f'<polyline points="{geo["polyline"]}" fill="none" '
        f'stroke="{COLOR_LINE}" stroke-width="2" stroke-linejoin="round"/>'
    )

    # 数据点
    for pt in geo["points"]:
        parts.append(
            f'<circle cx="{pt["cx"]:.1f}" cy="{pt["cy"]:.1f}" r="3.5" '
            f'fill="{COLOR_POINT}"><title>{_escape(pt["title"])}</title></circle>'
        )

    # X 轴标签
    for label in geo["x_labels"]:
        parts.append(
            f'<text x="{label["x"]:.1f}" y="168" text-anchor="middle" '
            f'font-size="9.5" fill="{COLOR_LABEL}">{_escape(label["text"])}</text>'
        )

    # Y 轴标签
    for label in geo["y_labels"]:
        parts.append(
            f'<text x="42" y="{label["y"] + 4:.1f}" text-anchor="end" '
            f'font-size="10" fill="{COLOR_LABEL}">{_escape(label["text"])}</text>'
        )

    parts.append("</svg>")
    return "\n".join(parts)


def render_trend_section(
    title: str,
    data: Sequence[dict],
    *,
    avg_value: float | None = None,
    unit: str = "%",
    threshold_warn: float | None = None,
    threshold_fail: float | None = None,
    show_summary: bool = True,
) -> str:
    """完整的趋势图分区 HTML（标题 + SVG + 图例 + 趋势说明）。

    Args:
        title: 分区标题（如 "192.168.1.10 · 内存使用率"）。
        data: 时序数据 [{"date": ..., "value": ...}, ...]。
        avg_value: 历史平均值。
        unit: 数值单位。
        threshold_warn: 警戒阈值。
        threshold_fail: 告警阈值。
        show_summary: 是否显示趋势摘要。

    Returns:
        完整的 HTML 字符串。
    """
    geo = trend_line_geometry(
        data,
        avg_value=avg_value,
        unit=unit,
        threshold_warn=threshold_warn,
        threshold_fail=threshold_fail,
    )

    svg = render_trend_svg(geo)

    parts = [
        f'<div class="trend-section">',
        f'<h4 class="trend-title">{_escape(title)}</h4>',
        svg,
    ]

    if show_summary and not geo.get("empty"):
        trend = geo.get("trend", {})
        arrow = trend.get("arrow", "·")
        text = trend.get("text", "-")
        color = trend.get("color", COLOR_FLAT)
        deviation = trend.get("deviation")

        if deviation is not None:
            arrow_class = "up" if deviation > 2 else ("down" if deviation < -2 else "flat")
            parts.append(
                f'<div class="trend-summary">'
                f'<span class="trend-arrow {arrow_class}">{arrow}</span>'
                f'<span class="trend-delta" style="color: {color}">{_escape(text)}</span>'
                f'<span class="trend-desc">较历史均值</span>'
                f'</div>'
            )

    parts.append("</div>")
    return "\n".join(parts)


def format_deviation(current: float, avg: float, unit: str = "%") -> str:
    """格式化偏离度显示。

    Args:
        current: 当前值。
        avg: 历史平均值。
        unit: 数值单位。

    Returns:
        格式化的偏离度字符串，如 "+15.2%" 或 "-8.3%"。
    """
    if avg == 0:
        return "-"
    deviation = (current - avg) / avg * 100
    sign = "+" if deviation >= 0 else ""
    return f"{sign}{deviation:.1f}{unit}"


def _escape(text: str) -> str:
    """HTML 转义。"""
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )
