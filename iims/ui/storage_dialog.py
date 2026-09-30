"""数据存储目录对话框（v0.3）。

首次启动时引导用户选择「配置 + 每日报告」的存放位置；之后也可从项目选择器再次打开修改。

两种选择：
- **使用默认位置**：配置放平台默认应用目录，报告放 `~/Documents/巡检报告`（升级用户的历史布局，不搬迁）；
- **自定义目录**：配置放 `<根目录>/config`，报告放 `<根目录>/reports`。

对话框只负责收集与校验，**不负责落盘与生效**——由调用方 `storage.save()` / `storage.apply()`，
这样界面层不产生副作用，也便于测试。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
)

from iims.core import storage
from iims.ui import icons, theme
from iims.ui.about_dialog import version_label

__all__ = ["StorageDialog"]

#: 非首次运行时始终显示的警示（更换目录不会自动搬数据）
_CHANGE_WARNING = (
    "⚠️ 更换目录后，原目录里的数据不会自动搬移；请先手动复制，或在新目录重新初始化项目。"
    "修改在重启程序后生效。"
)


class StorageDialog(QDialog):
    """选择数据存储目录；`selected_layout()` 返回校验通过的布局。"""

    def __init__(self, parent=None, *, current=None, first_run: bool = True) -> None:
        super().__init__(parent)
        self._first_run = first_run
        self.setWindowTitle("设置数据存储目录" if first_run else "数据存储目录")
        self.setMinimumWidth(620)

        default = storage.default_layout()
        custom_root = storage.suggested_root()
        if current is not None and current != default:
            # 当前已是自定义布局：反推根目录（报告目录的上一级）作为预填值
            custom_root = Path(current.reports_dir).parent

        # —— 说明 ——
        intro = QLabel(
            "请选择本工具的数据存放位置：配置文件（项目、目标、数据库巡检、登录密码）"
            "与每日报告都会放在这里。"
            if first_run
            else "数据存储目录决定配置文件与每日报告放在哪里。"
        )
        intro.setWordWrap(True)

        # —— 选项一：默认位置 ——
        self._default_radio = QRadioButton("使用默认位置")
        default_hint = QLabel(storage.describe(default).replace("\n", "；"))
        default_hint.setProperty("role", "muted")
        default_hint.setWordWrap(True)
        default_box = QVBoxLayout()
        default_box.setSpacing(2)
        default_box.addWidget(self._default_radio)
        default_box.addWidget(default_hint)

        # —— 选项二：自定义目录 ——
        self._custom_radio = QRadioButton("自定义数据存储目录")
        self._root_edit = QLineEdit(str(custom_root))
        self._root_edit.setPlaceholderText("例如：/Users/you/IIMS数据 或 D:\\IIMS数据")
        self._root_edit.setClearButtonEnabled(True)
        browse_btn = QPushButton("浏览…")
        browse_btn.setIcon(icons.button_icon(browse_btn, "folder"))
        browse_btn.clicked.connect(self._browse)
        custom_row = QHBoxLayout()
        custom_row.setSpacing(8)
        custom_row.addWidget(self._root_edit, 1)
        custom_row.addWidget(browse_btn)
        custom_box = QVBoxLayout()
        custom_box.setSpacing(6)
        custom_box.addWidget(self._custom_radio)
        custom_box.addLayout(custom_row)

        # —— 预览与提示 ——
        self._preview = QLabel("")
        self._preview.setWordWrap(True)
        self._hint = QLabel("")
        self._hint.setProperty("role", "muted")
        self._hint.setWordWrap(True)
        if not first_run:
            self._hint.setText(_CHANGE_WARNING)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(20, 18, 20, 18)
        card_layout.setSpacing(12)
        card_layout.addWidget(intro)
        card_layout.addLayout(default_box)
        card_layout.addLayout(custom_box)
        card_layout.addWidget(self._preview)
        card_layout.addWidget(self._hint)
        theme.add_shadow(card)

        # —— 按钮 ——
        self._buttons = QDialogButtonBox()
        ok_btn = self._buttons.addButton(
            "开始使用" if first_run else "保存",
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        ok_btn.setProperty("variant", "primary")
        self._buttons.addButton("退出" if first_run else "取消",
                                QDialogButtonBox.ButtonRole.RejectRole)
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)
        layout.addWidget(card)
        layout.addWidget(self._buttons)
        layout.addWidget(version_label())      # 首次启动就能读到版本，便于报障

        # 默认选中：已是自定义布局则选自定义；否则沿用默认位置（升级用户不会被悄悄搬动数据）
        if current is not None and current != default:
            self._custom_radio.setChecked(True)
        else:
            self._default_radio.setChecked(True)

        for widget in (self._default_radio, self._custom_radio):
            widget.toggled.connect(self._refresh_preview)
        self._root_edit.textChanged.connect(self._refresh_preview)
        self._refresh_preview()

    # —— 取值 ——
    def selected_layout(self) -> storage.StorageLayout:
        """当前选择对应的布局（自定义时按输入框求值）。"""
        if self._custom_radio.isChecked():
            text = self._root_edit.text().strip()
            return storage.custom_layout(text) if text else storage.default_layout()
        return storage.default_layout()

    # —— 交互 ——
    def _browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "选择数据存储目录", self._root_edit.text().strip() or str(Path.home())
        )
        if chosen:
            self._custom_radio.setChecked(True)
            self._root_edit.setText(chosen)

    def _refresh_preview(self) -> None:
        """按当前选择刷新预览与"已有数据"提示。"""
        custom = self._custom_radio.isChecked()
        self._root_edit.setEnabled(custom)
        if custom and not self._root_edit.text().strip():
            self._preview.setText("请填写或选择一个目录")
            self._hint.setText(_CHANGE_WARNING if not self._first_run else "")
            return
        layout = self.selected_layout()
        self._preview.setText(storage.describe(layout))
        self._hint.setText(
            storage.existing_data_hint(layout)
            or ("" if self._first_run else _CHANGE_WARNING)
        )

    def accept(self) -> None:  # noqa: N802 - 覆写 Qt
        if self._custom_radio.isChecked() and not self._root_edit.text().strip():
            QMessageBox.warning(self, "输入有误", "请填写自定义数据存储目录")
            return
        errors = storage.validate(self.selected_layout())
        if errors:
            QMessageBox.warning(self, "目录不可用", "\n".join(errors))
            return
        super().accept()
