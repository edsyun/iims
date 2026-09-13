"""分享设置对话框：配置飞书自定义机器人 Webhook。

只负责读写分享配置（core.config 的 load_share_config / save_share_config），
字段校验复用 core.share.validate_feishu_webhook。允许保存空值，用于清空配置。
"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QLabel,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
)

from iims.core.config import load_share_config, save_share_config
from iims.core.share import validate_feishu_webhook
from iims.ui import theme

__all__ = ["ShareDialog"]


class ShareDialog(QDialog):
    """填写并保存飞书机器人 Webhook 地址。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("分享设置")
        self.setMinimumWidth(560)
        self.resize(680, self.sizeHint().height())

        # —— 字段控件 ——
        self._webhook_edit = QLineEdit()
        self._webhook_edit.setPlaceholderText(
            "https://open.feishu.cn/open-apis/bot/v2/hook/..."
        )
        self._webhook_edit.setMinimumWidth(420)
        self._webhook_edit.setClearButtonEnabled(True)

        hint = QLabel(
            "在飞书群中添加「自定义机器人」，将其 Webhook 地址粘贴到此处。"
            "配置后即可在历史报告上一键分享到飞书群。留空表示不启用飞书分享。"
        )
        hint.setWordWrap(True)
        hint.setProperty("role", "muted")

        # —— 表单布局 ——
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.addRow("飞书 Webhook：", self._webhook_edit)
        form.addRow("", hint)

        # —— 按钮 ——
        self._buttons = QDialogButtonBox()
        self._ok_btn = self._buttons.addButton(
            "保存", QDialogButtonBox.ButtonRole.AcceptRole
        )
        self._ok_btn.setProperty("variant", "primary")
        self._cancel_btn = self._buttons.addButton(
            "取消", QDialogButtonBox.ButtonRole.RejectRole
        )
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)

        # 表单放入卡片，与主界面视觉一致
        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(20, 18, 20, 18)
        card_layout.addLayout(form)
        theme.add_shadow(card)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(16)
        layout.addWidget(card)
        layout.addWidget(self._buttons)

        self._prefill()

    def _prefill(self) -> None:
        """用已保存的配置预填输入框。"""
        self._webhook_edit.setText(load_share_config().get("feishu_webhook", ""))

    # —— 取值与校验 ——
    def collect(self) -> dict[str, str]:
        """读取当前字段值（不做校验）。"""
        return {"feishu_webhook": self._webhook_edit.text().strip()}

    def validate_fields(self) -> list[str]:
        """校验 Webhook 地址，返回错误列表（空表示通过）。

        留空视为“清空配置”，允许通过；非空时复用 core 校验规则。
        """
        value = self._webhook_edit.text().strip()
        if not value:
            return []
        return validate_feishu_webhook(value)

    def accept(self) -> None:  # noqa: D102 - 覆写 Qt
        errors = self.validate_fields()
        if errors:
            QMessageBox.warning(self, "输入有误", "\n".join(errors))
            return
        save_share_config(self.collect())
        super().accept()
