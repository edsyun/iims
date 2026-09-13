"""界面图标集：内联 SVG 线性图标 + 应用标记（窗口/任务栏图标）。

设计口径
- 线性风格：24×24 viewBox、1.8 线宽、圆头圆角线帽，与 ``pages/`` 设计稿同一套
  「细线 + 圆角」语汇，避免实心/描边混排；
- 配色只取主题令牌（``iims/ui/theme.py`` 的 ``COLORS``），不新增颜色；
- 每个图标同时登记 ``Normal`` 与 ``Disabled`` 两态位图，控件被禁用时 Qt 自动
  取灰色那一份，调用方不需要手动换色。

为什么内联而不是散落成 ``.svg`` 文件
    三个 Nuitka 构建脚本（``scripts/build_app_*.sh|.bat``）只通过
    ``--macos-app-icon`` / ``--linux-icon`` / ``--windows-icon-from-ico`` 把图标
    交给编译器，**没有任何 ``--include-data-files``**；也就是说 ``assets/`` 在打包
    产物里根本不存在，运行期按路径读图标必然失败。所以这里把图形内联成字符串。

关于 ``app_mark()``
    窗口图标由 ``app_mark()`` 程序化绘制（蓝色连续曲率方底 + 白色雷达波纹 + 对勾），
    几何与 ``assets/make_icon.py`` 对齐。那份脚本是应用图标产物
    （``.icns`` / ``.png`` / ``.ico``）的唯一来源，两份代码**刻意不共享**——脚本要
    保持「只依赖 PySide6 + 标准库」的独立可运行性，不能反向依赖本包。
    ``assets/make_icon.py`` 烘入 HIG 投影是产物要求；窗口图标不烘投影，交给系统绘制。
"""

from __future__ import annotations

from PySide6.QtCore import QByteArray, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QIcon,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTransform,
)
from PySide6.QtSvg import QSvgRenderer

from iims.ui.theme import COLORS

__all__ = ["ICON_NAMES", "icon", "button_icon", "app_mark", "apply_app_icon"]

# 按钮变体对应的图标配色；规则来自 theme.py 的按钮 QSS：
# 默认按钮文字 #0F172A、primary 文字白色、danger 文字 #EF4444
_COLOR_ON_PRIMARY = "#FFFFFF"
_COLOR_DANGER = COLORS["error"]

# —— 线性图标源：24×24 坐标系，``{color}`` 由 _svg() 注入当前前景色 ——
_ICONS = {
    # 全局主操作
    "play": (
        '<path d="M8 5 19 12 8 19Z" fill="{color}" stroke="{color}" />'
    ),
    "stop": '<rect x="6.5" y="6.5" width="11" height="11" rx="2.2" />',
    # 增删改
    "plus": '<path d="M12 5v14M5 12h14" />',
    "edit": (
        '<path d="M4 20h4.2L19 9.2 14.8 5 4 15.8Z" />'
        '<path d="M13.2 6.6 17.4 10.8" />'
    ),
    "trash": (
        '<path d="M4.5 7h15" />'
        '<path d="M9.5 7V5.6A1.6 1.6 0 0 1 11.1 4h1.8a1.6 1.6 0 0 1 1.6 1.6V7" />'
        '<path d="M6.8 7l.9 12.2A1.9 1.9 0 0 0 9.6 21h4.8a1.9 1.9 0 0 0 1.9-1.8L17.2 7" />'
        '<path d="M10.4 11v6.2M13.6 11v6.2" />'
    ),
    # 启用 / 停用
    "toggle-off": (
        '<rect x="2.6" y="7" width="18.8" height="10" rx="5" />'
        '<circle cx="7.6" cy="12" r="2.6" />'
    ),
    "toggle-on": (
        '<rect x="2.6" y="7" width="18.8" height="10" rx="5" />'
        '<circle cx="16.4" cy="12" r="2.6" />'
    ),
    # 查看 / 目录
    "eye": (
        '<path d="M2.6 12S6.2 5.9 12 5.9 21.4 12 21.4 12 17.8 18.1 12 18.1 2.6 12 2.6 12Z" />'
        '<circle cx="12" cy="12" r="2.8" />'
    ),
    "folder": (
        '<path d="M3.5 7.4A1.9 1.9 0 0 1 5.4 5.5h3.3l2.1 2.4h7.8a1.9 1.9 0 0 1 1.9 1.9v7.8'
        'a1.9 1.9 0 0 1-1.9 1.9H5.4a1.9 1.9 0 0 1-1.9-1.9Z" />'
    ),
    "external-link": (
        '<path d="M13.8 4h6.2v6.2" />'
        '<path d="M20 4 11.2 12.8" />'
        '<path d="M18 14.6v4.3A1.6 1.6 0 0 1 16.4 20.5H5.1A1.6 1.6 0 0 1 3.5 18.9V7.6'
        'A1.6 1.6 0 0 1 5.1 6h4.3" />'
    ),
    # 折叠 / 展开
    "chevron-down": '<path d="M6 9.4 12 15.4 18 9.4" />',
    "chevron-up": '<path d="M6 14.6 12 8.6 18 14.6" />',
    # 两个页签
    "globe": (
        '<circle cx="12" cy="12" r="8.5" />'
        '<path d="M3.5 12h17" />'
        '<path d="M12 3.5c2.4 2.4 3.6 5.4 3.6 8.5S14.4 18.1 12 20.5c-2.4-2.4-3.6-5.4-3.6-8.5S9.6 5.9 12 3.5Z" />'
    ),
    "database": (
        '<ellipse cx="12" cy="6.4" rx="7.5" ry="3.4" />'
        '<path d="M4.5 6.4v11.2c0 1.9 3.4 3.4 7.5 3.4s7.5-1.5 7.5-3.4V6.4" />'
        '<path d="M4.5 12c0 1.9 3.4 3.4 7.5 3.4s7.5-1.5 7.5-3.4" />'
    ),
    # 分享
    "send": (
        '<path d="M20.5 3.5 3.9 10.1c-.8.3-.8 1.4 0 1.7l6 2.2 2.2 6c.3.8 1.4.8 1.7 0Z" />'
        '<path d="M20.5 3.5 9.9 14.1" />'
    ),
    "copy": (
        '<rect x="8.6" y="8.6" width="11.6" height="11.6" rx="2.2" />'
        '<path d="M15.4 5.6A2.1 2.1 0 0 0 13.3 3.5H6.4A2.1 2.1 0 0 0 4.3 5.6v6.9'
        'a2.1 2.1 0 0 0 2.1 2.1" />'
    ),
}

ICON_NAMES = frozenset(_ICONS)

# QIcon 会按控件尺寸挑位图，多登记几档避免放大后发虚
_ICON_SIZES = (16, 20, 24, 32, 48)

# 图标按 2× 渲染并标注 DPR：即便运行在 1× 屏上也只是被缩小，不会发虚
_ICON_RATIO = 2.0

_icon_cache: dict[tuple[str, str], QIcon] = {}


def _svg(body: str, color: str) -> QByteArray:
    """把图形片段包成完整 SVG 字节串（线性风格 + 指定前景色）。"""
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        'fill="none" stroke-width="1.8" stroke-linecap="round" '
        f'stroke-linejoin="round" stroke="{color}">'
        f'{body.replace("{color}", color)}'
        "</svg>"
    ).encode("utf-8")


def _render_svg(source: QByteArray, size: int) -> QPixmap:
    """把 SVG 渲染成带 DPR 标注的透明位图。

    DPR 必须在**绘制完成之后**再设置：若提前设置，QPainter 会以逻辑坐标
    工作，SVG 只会铺满左上角（实测表现为右半边的图形整块消失）。
    """
    pixels = max(1, int(round(size * _ICON_RATIO)))
    pixmap = QPixmap(pixels, pixels)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    QSvgRenderer(source).render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(_ICON_RATIO)
    return pixmap


def icon(name: str, color: str | None = None) -> QIcon:
    """取一个线性图标；``color`` 缺省用前景色，禁用态自动转灰。"""
    foreground = color or COLORS["foreground"]
    cached = _icon_cache.get((name, foreground))
    if cached is not None:
        return cached

    try:
        body = _ICONS[name]
    except KeyError:
        raise KeyError(
            f"未知图标：{name!r}；可用图标：{', '.join(sorted(_ICONS))}"
        ) from None

    normal = _svg(body, foreground)
    disabled = _svg(body, COLORS["disabled_text"])
    result = QIcon()
    for size in _ICON_SIZES:
        result.addPixmap(_render_svg(normal, size), QIcon.Mode.Normal)
        result.addPixmap(_render_svg(disabled, size), QIcon.Mode.Disabled)
    _icon_cache[(name, foreground)] = result
    return result


def button_icon(button, name: str) -> QIcon:
    """按按钮的 ``variant`` 动态属性取图标，颜色随按钮文字走。

    ``primary`` 按钮文字是白色、``danger`` 按钮文字是红色，图标必须跟着变，
    否则同色相叠会看不清；由 ``theme.py`` 的按钮 QSS 决定，这里保持一致。
    """
    variant = button.property("variant")
    if variant == "primary":
        return icon(name, _COLOR_ON_PRIMARY)
    if variant == "danger":
        return icon(name, _COLOR_DANGER)
    return icon(name)


# —— 应用标记（窗口 / 任务栏图标）：几何与 assets/make_icon.py 对齐 ——
_CANVAS = 1024
_CONTENT = 824
_GUTTER = (_CANVAS - _CONTENT) / 2.0
_CORNER_RADIUS = 185.4
_PRIMARY_LIGHT = "#60A5FA"
_PRIMARY = "#3B82F6"
_PRIMARY_DARK = "#2563EB"

_A, _B, _C, _D, _E, _F, _G = (
    1.528665,
    1.08849296,
    0.86840694,
    0.63149379,
    0.07491139,
    0.37282383,
    0.16905956,
)

_MARK_MASTER = 512
_MARK_SIZES = (16, 24, 32, 48, 64, 128, 256, 512)

_mark_master: QImage | None = None
_mark_icon: QIcon | None = None


def _squircle_path(rect: QRectF, radius: float) -> QPainterPath:
    """Apple 风格「连续曲率」圆角矩形；四角共用一段代码，避免角间不对称。"""
    a, b, c, d, e, f, g = _A, _B, _C, _D, _E, _F, _G
    r = radius
    x0, y0 = rect.left(), rect.top()
    x1, y1 = rect.right(), rect.bottom()

    corners = (
        ((x1, y0), (-1.0, 0.0), (0.0, 1.0)),
        ((x1, y1), (0.0, -1.0), (-1.0, 0.0)),
        ((x0, y1), (1.0, 0.0), (0.0, -1.0)),
        ((x0, y0), (0.0, 1.0), (1.0, 0.0)),
    )

    path = QPainterPath()
    for index, ((cx, cy), (ix, iy), (ox, oy)) in enumerate(corners):
        place = QTransform(r * ix, r * iy, r * ox, r * oy, cx, cy).map
        start = place(QPointF(a, 0.0))
        if index == 0:
            path.moveTo(start)
        else:
            path.lineTo(start)
        path.cubicTo(
            place(QPointF(b, 0.0)), place(QPointF(c, 0.0)), place(QPointF(d, e))
        )
        path.cubicTo(place(QPointF(f, g)), place(QPointF(g, f)), place(QPointF(e, d)))
        path.cubicTo(
            place(QPointF(0.0, c)), place(QPointF(0.0, b)), place(QPointF(0.0, a))
        )

    path.closeSubpath()
    return path


def _draw_mark(painter: QPainter, rect: QRectF) -> None:
    """在图形框内绘制白色雷达波纹 + 对勾（相对边长 u 定位）。"""
    cx, cy = rect.center().x(), rect.center().y()
    u = rect.width()

    painter.setBrush(Qt.BrushStyle.NoBrush)
    for ratio, alpha, width in ((0.300, 104, 0.030), (0.418, 52, 0.024)):
        pen = QPen(QColor(255, 255, 255, alpha))
        pen.setWidthF(u * width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawEllipse(QPointF(cx, cy), u * ratio, u * ratio)

    check = QPainterPath()
    check.moveTo(QPointF(cx - u * 0.170, cy + u * 0.012))
    check.lineTo(QPointF(cx - u * 0.050, cy + u * 0.132))
    check.lineTo(QPointF(cx + u * 0.180, cy - u * 0.112))

    pen = QPen(QColor(255, 255, 255))
    pen.setWidthF(u * 0.074)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.drawPath(check)


def _render_app_mark(size: int) -> QImage:
    """按 HIG 网格比例绘制应用标记（不含投影，交给系统绘制）。"""
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)

    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    painter.scale(size / _CANVAS, size / _CANVAS)

    rect = QRectF(_GUTTER, _GUTTER, _CONTENT, _CONTENT)
    gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
    gradient.setColorAt(0.0, QColor(_PRIMARY_LIGHT))
    gradient.setColorAt(0.55, QColor(_PRIMARY))
    gradient.setColorAt(1.0, QColor(_PRIMARY_DARK))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(gradient)
    painter.drawPath(_squircle_path(rect, _CORNER_RADIUS))

    _draw_mark(painter, rect)
    painter.end()
    return image


def app_mark() -> QIcon:
    """取应用标记图标（窗口 / 任务栏用），含 16~512 各档位图。"""
    global _mark_master, _mark_icon
    if _mark_icon is not None:
        return _mark_icon

    if _mark_master is None:
        _mark_master = _render_app_mark(_MARK_MASTER)

    result = QIcon()
    for size in _MARK_SIZES:
        scaled = (
            _mark_master
            if size == _MARK_MASTER
            else _mark_master.scaled(
                size,
                size,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
        result.addPixmap(QPixmap.fromImage(scaled))
    _mark_icon = result
    return result


def apply_app_icon(app) -> None:
    """给 QApplication 设窗口图标；所有顶层窗口都会继承。"""
    app.setWindowIcon(app_mark())
