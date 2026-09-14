"""版本号展示（v0.5）：常驻小标签 + 「关于」对话框。

两个入口，各司其职：

- `version_label()`：muted 风格的小标签（`IIMS v0.4.0.7`），给**首次启动流程**的对话框
  与主窗口状态栏复用——用户还没进主界面、或需要报障时就能读到版本号；
- `AboutDialog`：主窗口「帮助 → 关于」，展示完整版本、构建时间、提交号与运行环境，
  并提供「复制信息」——支持人员收集环境信息时不用让用户手抄。

版本号本身全部来自 `iims.version_string()`（唯一来源见 `iims/__init__.py` 的模块说明）。
"""

from __future__ import annotations

import platform

from PySide6.QtCore import Qt, qVersion
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from iims import build_time, git_revision, version_string
from iims.core import config
from iims.ui import icons, theme

__all__ = ["version_label", "AboutDialog"]


def version_label(parent=None) -> QLabel:
    """一行 muted 版本标签（右对齐），供各对话框页脚 / 状态栏复用。"""
    label = QLabel(f"IIMS v{version_string()}", parent)
    label.setProperty("role", "muted")
    label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    label.setToolTip(AboutDialog.tooltip_text())
    return label


class AboutDialog(QDialog):
    """关于 IIMS：版本、构建信息与运行环境。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("关于 IIMS")
        self.setMinimumWidth(520)

        title = QLabel("智能巡检管理系统")
        title.setProperty("role", "title")
        version = QLabel(f"版本 v{version_string()}")
        version.setProperty("role", "subtitle")

        self._detail = QLabel(self.info_text())
        self._detail.setProperty("role", "muted")
        self._detail.setWordWrap(True)
        self._detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(20, 18, 20, 18)
        card_layout.setSpacing(8)
        card_layout.addWidget(title)
        card_layout.addWidget(version)
        card_layout.addSpacing(6)
        card_layout.addWidget(self._detail)
        theme.add_shadow(card)

        self._buttons = QDialogButtonBox()
        copy_btn = self._buttons.addButton("复制信息", QDialogButtonBox.ButtonRole.ActionRole)
        copy_btn.setIcon(icons.button_icon(copy_btn, "copy"))
        copy_btn.clicked.connect(self.copy_info)
        close_btn = self._buttons.addButton("关闭", QDialogButtonBox.ButtonRole.AcceptRole)
        close_btn.setProperty("variant", "primary")
        self._buttons.accepted.connect(self.accept)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)
        layout.addWidget(card)
        layout.addWidget(self._buttons)

    # —— 文本内容 ——
    @classmethod
    def info_text(cls) -> str:
        """完整环境信息（对话框展示 + 复制）。"""
        lines = [
            f"版本：v{version_string()}（发布版本 {config_version()} + 构建号）",
            f"构建时间：{build_time() or '开发运行（未注入构建信息）'}",
            f"提交：{git_revision() or '未知'}",
            f"Python：{platform.python_version()}",
            f"Qt：{qVersion()}（PySide6）",
            f"平台：{platform.system()} {platform.release()}",
            f"数据目录：{config.DATA_DIR}",
            f"报告目录：{config.REPORTS_DIR}",
        ]
        return "\n".join(lines)

    @classmethod
    def tooltip_text(cls) -> str:
        """给 `version_label()` 用的简短提示。"""
        stamp = build_time()
        return f"IIMS v{version_string()}" + (f"（构建于 {stamp}）" if stamp else "（开发运行）")

    def copy_info(self) -> None:
        """把环境信息复制到剪贴板（报障时直接粘贴）。"""
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(f"IIMS v{version_string()}\n{self.info_text()}")


def config_version() -> str:
    """发布版本（前三段），供文案里区分"发布版本 + 构建号"。"""
    from iims import __version__

    return __version__
