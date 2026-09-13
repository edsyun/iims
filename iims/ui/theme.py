"""设计系统主题：把 colors_and_type.css 的设计 token 落成 Qt 样式。

设计稿（pages/index.html + colors_and_type.css）用 CSS 变量（RGB 三元组）
定义浅色主题。Qt QSS 不支持变量、阴影与渐变，因此这里把 token 展开为字面
十六进制色值，并用 QSS 的“动态属性选择器”（variant / role）表达按钮层次与
文本层级，使界面与设计稿保持同一套视觉语言：

- 背景 #F8FAFC / 前景 #0F172A / 卡片 #FFFFFF
- 主色 #3B82F6，成功 #22C55E，警告 #F59E0B，错误 #EF4444
- 边框 #E2E8F0，弱化文字 #64748B
- 圆角 8px（控件）/ 12px（卡片）

页面里所有“卡片”容器统一用 ``objectName="card"`` 的 QFrame 承载；按钮用
``setProperty("variant", "primary" | "danger")`` 区分主次；文本标签用
``setProperty("role", "title" | "subtitle" | "section" | "muted")`` 分级。
"""

from __future__ import annotations

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QGraphicsDropShadowEffect, QWidget

__all__ = ["COLORS", "STYLESHEET", "apply_theme", "add_shadow"]

# —— 设计 token：colors_and_type.css 的 RGB 三元组 → 十六进制 ——
COLORS = {
    "background": "#F8FAFC",
    "foreground": "#0F172A",
    "card": "#FFFFFF",
    "muted": "#F1F5F9",
    "muted_foreground": "#64748B",
    "border": "#E2E8F0",
    "primary": "#3B82F6",
    "primary_hover": "#2563EB",
    "primary_active": "#1D4ED8",
    "primary_disabled": "#93C5FD",
    "secondary": "#64748B",
    "success": "#22C55E",
    "warning": "#F59E0B",
    "error": "#EF4444",
    "info": "#3B82F6",
    "disabled_text": "#94A3B8",
}

_FONT_FAMILIES = [
    "Inter",
    "Noto Sans SC",
    "PingFang SC",
    "Microsoft YaHei",
    "Segoe UI",
]

STYLESHEET = """
/* ========== 基础 ========== */
QWidget {
    color: #0F172A;
    font-family: 'Inter', 'Noto Sans SC', 'PingFang SC', 'Microsoft YaHei', 'Segoe UI', sans-serif;
}
QMainWindow, QDialog, QMessageBox {
    background-color: #F8FAFC;
}

/* ========== 卡片 ========== */
QFrame#card {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 12px;
}
QFrame#card QTableView,
QFrame#card QListWidget {
    border: none;
    background-color: transparent;
}
QFrame#card QTextBrowser {
    border: none;
    background-color: #FFFFFF;
}

/* ========== 文本层级 ========== */
QLabel[role="title"] {
    font-size: 20px;
    font-weight: 700;
    color: #0F172A;
}
QLabel[role="subtitle"] {
    font-size: 12px;
    color: #64748B;
}
QLabel[role="section"] {
    font-size: 14px;
    font-weight: 600;
    color: #0F172A;
}
QLabel[role="muted"] {
    font-size: 12px;
    color: #64748B;
}

/* ========== 按钮 ========== */
QPushButton {
    background-color: #FFFFFF;
    color: #0F172A;
    border: 1px solid #E2E8F0;
    border-radius: 8px;
    padding: 5px 14px;
    min-height: 22px;
    font-weight: 500;
}
QPushButton:hover {
    background-color: #F1F5F9;
}
QPushButton:pressed {
    background-color: #E2E8F0;
}
QPushButton:disabled {
    color: #94A3B8;
    background-color: #F8FAFC;
    border-color: #E2E8F0;
}

QPushButton[variant="primary"] {
    background-color: #3B82F6;
    color: #FFFFFF;
    border: 1px solid #3B82F6;
}
QPushButton[variant="primary"]:hover {
    background-color: #2563EB;
    border-color: #2563EB;
}
QPushButton[variant="primary"]:pressed {
    background-color: #1D4ED8;
    border-color: #1D4ED8;
}
QPushButton[variant="primary"]:disabled {
    background-color: #93C5FD;
    border-color: #93C5FD;
    color: #FFFFFF;
}

QPushButton[variant="danger"] {
    background-color: #FFFFFF;
    color: #EF4444;
    border: 1px solid #FECACA;
}
QPushButton[variant="danger"]:hover {
    background-color: #FEF2F2;
    border-color: #EF4444;
}
QPushButton[variant="danger"]:disabled {
    color: #FCA5A5;
    background-color: #FFFFFF;
    border-color: #FEE2E2;
}

/* ========== 输入类控件 ========== */
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 8px;
    padding: 5px 10px;
    min-height: 22px;
    selection-background-color: #3B82F6;
    selection-color: #FFFFFF;
}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {
    border: 1px solid #3B82F6;
}
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {
    background-color: #F1F5F9;
    color: #94A3B8;
}
QComboBox::drop-down {
    border: none;
    width: 20px;
}

/* ========== 复选 / 单选 ========== */
QCheckBox, QRadioButton {
    spacing: 8px;
}

/* ========== 表格 ========== */
QTableView {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 12px;
    gridline-color: #F1F5F9;
    selection-background-color: #EFF6FF;
    selection-color: #0F172A;
    outline: none;
}
QTableView::item {
    padding: 6px 8px;
    border: none;
}
QHeaderView::section {
    background-color: #F8FAFC;
    color: #64748B;
    padding: 8px;
    border: none;
    border-bottom: 1px solid #E2E8F0;
    font-size: 12px;
    font-weight: 600;
}
QHeaderView::section:first {
    border-top-left-radius: 12px;
}
QHeaderView::section:last {
    border-top-right-radius: 12px;
}

/* ========== 历史列表 ========== */
QListWidget {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 12px;
    outline: none;
    padding: 4px;
}
QListWidget::item {
    padding: 8px 10px;
    border-radius: 8px;
    color: #0F172A;
}
QListWidget::item:hover {
    background-color: #F1F5F9;
}
QListWidget::item:selected {
    background-color: #EFF6FF;
    color: #1D4ED8;
}

/* ========== 进度条 ========== */
QProgressBar {
    background-color: #F1F5F9;
    border: none;
    border-radius: 4px;
    min-height: 8px;
    max-height: 8px;
}
QProgressBar::chunk {
    background-color: #3B82F6;
    border-radius: 4px;
}

/* ========== 状态栏 ========== */
QStatusBar {
    background-color: #FFFFFF;
    color: #64748B;
    border-top: 1px solid #E2E8F0;
}
QStatusBar::item {
    border: none;
}

/* ========== 分隔器 ========== */
QSplitter::handle {
    background-color: transparent;
}
QSplitter::handle:horizontal {
    width: 12px;
}
QSplitter::handle:vertical {
    height: 12px;
}

/* ========== 右键菜单 ========== */
QMenu {
    background-color: #FFFFFF;
    border: 1px solid #E2E8F0;
    border-radius: 8px;
    padding: 4px;
}
QMenu::item {
    padding: 6px 18px;
    border-radius: 6px;
}
QMenu::item:selected {
    background-color: #F1F5F9;
    color: #0F172A;
}

/* ========== 滚动条 ========== */
QScrollBar:vertical {
    background: transparent;
    width: 10px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: #CBD5E1;
    border-radius: 5px;
    min-height: 32px;
}
QScrollBar::handle:vertical:hover {
    background: #94A3B8;
}
QScrollBar:horizontal {
    background: transparent;
    height: 10px;
    margin: 2px;
}
QScrollBar::handle:horizontal {
    background: #CBD5E1;
    border-radius: 5px;
    min-width: 32px;
}
QScrollBar::handle:horizontal:hover {
    background: #94A3B8;
}
QScrollBar::add-line, QScrollBar::sub-line {
    width: 0;
    height: 0;
}
QScrollBar::add-page, QScrollBar::sub-page {
    background: transparent;
}

/* ========== 提示气泡 ========== */
QToolTip {
    background-color: #0F172A;
    color: #FFFFFF;
    border: none;
    border-radius: 6px;
    padding: 6px 8px;
}
"""


def _build_palette() -> QPalette:
    """按设计 token 构造调色板（让 Fusion 绘制的原生部件同色系）。"""
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(COLORS["background"]))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(COLORS["foreground"]))
    palette.setColor(QPalette.ColorRole.Base, QColor(COLORS["card"]))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(COLORS["muted"]))
    palette.setColor(QPalette.ColorRole.Text, QColor(COLORS["foreground"]))
    palette.setColor(QPalette.ColorRole.Button, QColor(COLORS["card"]))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(COLORS["foreground"]))
    palette.setColor(QPalette.ColorRole.BrightText, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(COLORS["primary"]))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(COLORS["foreground"]))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(COLORS["disabled_text"]))
    disabled = QPalette.ColorGroup.Disabled
    for role in (
        QPalette.ColorRole.Text,
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(disabled, role, QColor(COLORS["disabled_text"]))
    return palette


def apply_theme(app) -> None:
    """对 QApplication 应用设计系统：Fusion 风格 + 字体 + 调色板 + 全局样式表。"""
    app.setStyle("Fusion")
    font = QFont()
    font.setFamilies(_FONT_FAMILIES)
    font.setPointSize(13)
    app.setFont(font)
    app.setPalette(_build_palette())
    app.setStyleSheet(STYLESHEET)


def add_shadow(
    widget: QWidget, blur: int = 20, dy: int = 2, alpha: int = 22
) -> None:
    """给卡片类容器加一层柔和投影（QSS 不支持 box-shadow，用图形效果替代）。"""
    effect = QGraphicsDropShadowEffect(widget)
    effect.setBlurRadius(blur)
    effect.setXOffset(0.0)
    effect.setYOffset(dy)
    effect.setColor(QColor(15, 23, 42, alpha))
    widget.setGraphicsEffect(effect)
