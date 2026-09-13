#!/usr/bin/env python
"""生成「自动巡检系统」应用图标（macOS HIG 口径 + 各平台尺寸）。

设计（依据 Apple Human Interface Guidelines 的 macOS 图标规范）
- 网格：1024×1024 画布，图形占 824×824 居中（四边留白 100）；
- 圆角：半径 185.4（相对 824 图形），用**连续曲率**三次贝塞尔（Apple squircle）
  连接，而不是圆弧或普通圆角矩形——这正是 HIG 与「随手画圆角」的差异所在；
- 投影：28 模糊 / Y 偏移 12 / 黑色 50%，结果仍落在 1024 画布内；
- 主图形：蓝色对角渐变底 + 白色**雷达波纹**（同心圆环）+ 白色**对勾**——
  波纹表示持续探测，对勾表示探测通过；
- 配色沿用界面设计令牌（iims/ui/theme.py）：primary #3B82F6 → #2563EB。

产物（写入 assets/）
    app-icon-1024.png      母版（macOS iconset / Linux 用）
    app.icns               macOS（含 16~1024 各尺寸与 @2x）
    app.png                Linux（512×512）
    app.ico                Windows（多尺寸）
    AppIcon.iconset/       中间产物，自动清理

依赖：只用 PySide6（项目已有运行依赖）与 macOS 自带的 iconutil；
无需 Pillow、无需 Xcode。
用法：.venv/bin/python assets/make_icon.py
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QTransform,
)

ASSETS = Path(__file__).resolve().parent

# —— macOS HIG 图标网格 ——
CANVAS = 1024  # 画布
CONTENT = 824  # 图形边长（居中，四边各留白 100）
GUTTER = (CANVAS - CONTENT) / 2.0
CORNER_RADIUS = 185.4  # 相对 824 图形的 HIG 圆角半径
SHADOW_BLUR = 28.0  # 投影模糊半径
SHADOW_OFFSET_Y = 12.0  # 投影 Y 偏移（向下）
SHADOW_ALPHA = 128  # 黑色 50%

# —— 设计令牌（与 ui/theme.py 保持一致）——
PRIMARY_LIGHT = "#60A5FA"
PRIMARY = "#3B82F6"
PRIMARY_DARK = "#2563EB"

# 连续曲率圆角的贝塞尔常量（单位：圆角半径 r 的倍数）。
# 依次为：直边起点系数、以及拐角三段三次贝塞尔的各控制点系数。
_A, _B, _C, _D, _E, _F, _G = (
    1.528665,
    1.08849296,
    0.86840694,
    0.63149379,
    0.07491139,
    0.37282383,
    0.16905956,
)


def squircle_path(rect: QRectF, radius: float) -> QPainterPath:
    """构造 Apple 风格「连续曲率」圆角矩形（squircle）。

    与 `QPainterPath.addRoundedRect`（四段圆弧 + 直线）不同，这里每个拐角由
    **三段三次贝塞尔**拼成，曲率连续变化，视觉上更「顺」——这是 HIG 的要求。

    单个拐角只取决于「拐角点 + 两条相邻边的外向单位向量」：ein 指来路（我们沿哪条
    边走过来的），eout 指去路。把拐角形状写成一个 (u, v) 局部坐标下的固定点集，
    再用 `QTransform` 映射到画布——四角因此共用同一段代码，不会出现「某个角的
    控制点顺序写反」这类不对称缺陷。拐角之间必须用 `lineTo` 补回直边，否则前一拐角
    的末端会被一条贝塞尔直接连到后一拐角的起点，几何上就错了。
    """
    a, b, c, d, e, f, g = _A, _B, _C, _D, _E, _F, _G
    r = radius
    x0, y0 = rect.left(), rect.top()
    x1, y1 = rect.right(), rect.bottom()

    # 顺时针一圈：(拐角点, 来路边方向, 去路边方向)
    corners = (
        ((x1, y0), (-1.0, 0.0), (0.0, 1.0)),  # 右上：从顶边来，往右边去
        ((x1, y1), (0.0, -1.0), (-1.0, 0.0)),  # 右下：从右边来，往底边去
        ((x0, y1), (1.0, 0.0), (0.0, -1.0)),  # 左下：从底边来，往左边去
        ((x0, y0), (0.0, 1.0), (1.0, 0.0)),  # 左上：从左边来，往顶边去
    )

    path = QPainterPath()
    for index, ((cx, cy), (ix, iy), (ox, oy)) in enumerate(corners):
        # (u, v) → 画布：u 沿来路边量、v 沿去路边量，单位都是圆角半径 r
        place = QTransform(r * ix, r * iy, r * ox, r * oy, cx, cy).map

        start = place(QPointF(a, 0.0))
        if index == 0:
            path.moveTo(start)
        else:
            path.lineTo(start)
        path.cubicTo(place(QPointF(b, 0.0)), place(QPointF(c, 0.0)), place(QPointF(d, e)))
        path.cubicTo(place(QPointF(f, g)), place(QPointF(g, f)), place(QPointF(e, d)))
        path.cubicTo(place(QPointF(0.0, c)), place(QPointF(0.0, b)), place(QPointF(0.0, a)))

    path.closeSubpath()
    return path


def blur(image: QImage, radius: float) -> QImage:
    """用「降采样 → 升采样」逼近高斯模糊（纯 QImage，不依赖 QtWidgets）。

    缩小时 QImage 的平滑采样会对邻域加权平均，放大时再做一次平滑插值，
    合起来就是一次低通滤波；缩放系数越大越模糊。尺寸为 1 的极端情况会退化成
    常量图，因此这里把系数夹在 2 与边长之间。
    """
    size = image.width()
    factor = max(2, min(int(round(radius)), size))
    small = image.scaled(
        max(1, size // factor),
        max(1, size // factor),
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    return small.scaled(
        size,
        size,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )


def draw_mark(painter: QPainter, rect: QRectF) -> None:
    """在给定图形框内绘制白色雷达波纹 + 对勾（全部用相对边长 u 的比例定位）。"""
    cx, cy = rect.center().x(), rect.center().y()
    u = rect.width()

    # 雷达波纹：由内向外逐层衰减的同心圆环
    painter.setBrush(Qt.BrushStyle.NoBrush)
    for ratio, alpha, width in ((0.300, 104, 0.030), (0.418, 52, 0.024)):
        pen = QPen(QColor(255, 255, 255, alpha))
        pen.setWidthF(u * width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawEllipse(QPointF(cx, cy), u * ratio, u * ratio)

    # 对勾：圆头圆角折线，居中略偏上，压住波纹成为视觉重心
    check = QPainterPath()
    check.moveTo(QPointF(cx - u * 0.170, cy + u * 0.012))
    check.lineTo(QPointF(cx - u * 0.050, cy + u * 0.132))
    check.lineTo(QPointF(cx + u * 0.180, cy - u * 0.112))

    pen = QPen(QColor(255, 255, 255))
    pen.setWidthF(u * 0.074)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPath(check)


def render_shape(size: int = CANVAS) -> QImage:
    """绘制圆角方底 + 主图形（不含投影），返回给定边长的方形图。"""
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)

    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    scale = size / CANVAS
    painter.scale(scale, scale)

    rect = QRectF(GUTTER, GUTTER, CONTENT, CONTENT)
    body = squircle_path(rect, CORNER_RADIUS)

    gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
    gradient.setColorAt(0.0, QColor(PRIMARY_LIGHT))
    gradient.setColorAt(0.55, QColor(PRIMARY))
    gradient.setColorAt(1.0, QColor(PRIMARY_DARK))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(gradient)
    painter.drawPath(body)

    draw_mark(painter, rect)
    painter.end()
    return image


def render_master(size: int = CANVAS) -> QImage:
    """渲染母版：先画图形，再按 HIG 参数在其下方叠加投影。"""
    shape = render_shape(size)

    # 投影：用图形自身的 alpha 轮廓做模糊，再整体染黑，向下偏移后垫在图形下面
    shadow = blur(shape, SHADOW_BLUR * (size / CANVAS))
    painter = QPainter(shadow)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(shadow.rect(), QColor(0, 0, 0, SHADOW_ALPHA))
    painter.end()

    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    painter.drawImage(QPointF(0.0, SHADOW_OFFSET_Y * (size / CANVAS)), shadow)
    painter.drawImage(QPointF(0.0, 0.0), shape)
    painter.end()
    return image


# —— 各平台需要的尺寸 ——
ICNS_SIZES = {
    "icon_16x16.png": 16,
    "icon_16x16@2x.png": 32,
    "icon_32x32.png": 32,
    "icon_32x32@2x.png": 64,
    "icon_128x128.png": 128,
    "icon_128x128@2x.png": 256,
    "icon_256x256.png": 256,
    "icon_256x256@2x.png": 512,
    "icon_512x512.png": 512,
    "icon_512x512@2x.png": 1024,
}
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)


def _scaled(master: QImage, size: int) -> QImage:
    return master.scaled(
        size,
        size,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )


def _write(image: QImage, path: Path) -> None:
    if not image.save(str(path), "PNG"):
        raise RuntimeError(f"写入失败：{path}")


def build_icns(master: QImage, out: Path) -> bool:
    """用 macOS 自带 iconutil 打包 .icns；非 macOS 或缺工具时跳过。

    注意：iconutil 只接受**目录名以 `.iconset` 结尾**的输入，
    否则报 `Invalid Iconset`（这是脚本层的硬要求，不是 PNG 格式问题）。
    """
    iconutil = shutil.which("iconutil")
    if iconutil is None:
        print("  跳过 .icns：未找到 iconutil（仅 macOS 提供）")
        return False
    iconset = ASSETS / "AppIcon.iconset"  # 必须以 .iconset 结尾
    if iconset.exists():
        shutil.rmtree(iconset)
    iconset.mkdir()
    try:
        for name, size in ICNS_SIZES.items():
            _write(_scaled(master, size), iconset / name)
        subprocess.run(
            [iconutil, "-c", "icns", str(iconset), "-o", str(out)],
            check=True,
            capture_output=True,
        )
    finally:
        shutil.rmtree(iconset, ignore_errors=True)
    return True


def build_ico(master: QImage, out: Path) -> bool:
    """多尺寸 .ico：优先用 Pillow；没有则跳过（Nuitka 也可只用 PNG）。

    注意：Pillow 的 ICO 写入只接受**单个基础图**并按 `sizes` 自行重采样，
    因此必须拿最大尺寸当基础图——若误用最小帧，产物会只含 16×16。
    """
    try:
        from PIL import Image  # noqa: PLC0415 - 可选依赖，仅在需要 .ico 时导入
    except ImportError:
        print("  跳过多尺寸 .ico：未安装 Pillow（pip install Pillow 可生成）")
        return False
    largest = max(ICO_SIZES)
    buf = ASSETS / f".ico-base-{largest}.png"
    _write(_scaled(master, largest), buf)
    with Image.open(buf) as base:
        base.save(out, format="ICO", sizes=[(s, s) for s in ICO_SIZES])
    buf.unlink(missing_ok=True)
    return True


def main() -> int:
    # QImage 绘画需要 QGuiApplication 实例
    app = QGuiApplication.instance() or QGuiApplication([])
    assert app is not None

    master = render_master()
    master_path = ASSETS / "app-icon-1024.png"
    _write(master, master_path)
    print(f"✔ 母版：{master_path.relative_to(ASSETS.parent)}（{master.width()}×{master.height()}）")

    linux_path = ASSETS / "app.png"
    _write(_scaled(master, 512), linux_path)
    print(f"✔ Linux 图标：{linux_path.relative_to(ASSETS.parent)}（512×512）")

    icns_path = ASSETS / "app.icns"
    if build_icns(master, icns_path):
        print(f"✔ macOS 图标：{icns_path.relative_to(ASSETS.parent)}")
        rc = 0
    else:
        rc = 0 if sys.platform != "darwin" else 1

    ico_path = ASSETS / "app.ico"
    if build_ico(master, ico_path):
        print(f"✔ Windows 图标：{ico_path.relative_to(ASSETS.parent)}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
