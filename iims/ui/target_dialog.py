"""监控项新增/编辑对话框。

静态校验复用 core.models.validate_target；重名校验由调用方（MainWindow）
负责，本对话框不感知目标列表。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QSpinBox,
    QVBoxLayout,
)

from iims.core.models import Target, validate_target
from iims.ui import theme

__all__ = ["TargetDialog"]


class TargetDialog(QDialog):
    """新增（existing=None）或编辑（existing 非空）监控项。"""

    def __init__(self, existing: Target | None = None, parent=None) -> None:
        super().__init__(parent)
        self._existing = existing
        self.setWindowTitle("编辑监控项" if existing is not None else "新增监控项")
        self.setMinimumWidth(560)
        self.resize(640, self.sizeHint().height())

        # —— 字段控件 ——
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("例如：内网门户")
        self._name_edit.setMinimumWidth(360)

        self._url_edit = QLineEdit()
        self._url_edit.setPlaceholderText("https://")
        self._url_edit.setMinimumWidth(360)
        self._url_edit.setClearButtonEnabled(True)

        self._status_spin = QSpinBox()
        self._status_spin.setRange(100, 599)
        self._status_spin.setValue(200)
        self._use_default_check = QCheckBox("使用默认 2xx")
        self._use_default_check.setChecked(True)  # 默认不指定精确状态码
        self._use_default_check.toggled.connect(self._status_spin.setDisabled)
        status_row = QHBoxLayout()
        status_row.addWidget(self._status_spin)
        status_row.addWidget(self._use_default_check)
        status_row.addStretch(1)

        self._timeout_spin = QDoubleSpinBox()
        self._timeout_spin.setRange(0.5, 120.0)
        self._timeout_spin.setSingleStep(0.5)
        self._timeout_spin.setDecimals(1)
        self._timeout_spin.setValue(5.0)
        self._timeout_spin.setSuffix(" 秒")

        self._enabled_check = QCheckBox("启用该监控项")
        self._enabled_check.setChecked(True)

        self._skip_verify_check = QCheckBox("跳过证书链校验（内网/自签名证书）")
        self._skip_verify_check.setChecked(Target(name="", url="").skip_verify)
        self._skip_verify_check.setToolTip(
            "默认勾选：不再校验证书链/主机名，仅适用于确认安全的 VPN 内网应用；"
            "仍会读取证书到期时间用于预警。取消勾选则做严格校验。"
        )

        self._note_edit = QLineEdit()
        self._note_edit.setMinimumWidth(360)

        # —— 表单布局 ——
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.addRow("名称：", self._name_edit)
        form.addRow("URL：", self._url_edit)
        form.addRow("预期状态码：", status_row)
        form.addRow("超时时间：", self._timeout_spin)
        form.addRow("", self._enabled_check)
        form.addRow("", self._skip_verify_check)
        form.addRow("备注：", self._note_edit)

        # —— 按钮 ——
        self._buttons = QDialogButtonBox()
        self._ok_btn = self._buttons.addButton("保存", QDialogButtonBox.ButtonRole.AcceptRole)
        self._ok_btn.setProperty("variant", "primary")
        self._cancel_btn = self._buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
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

        if existing is not None:
            self._prefill(existing)

    # —— 预填 ——
    def _prefill(self, target: Target) -> None:
        self._name_edit.setText(target.name)
        self._url_edit.setText(target.url)
        self._enabled_check.setChecked(target.enabled)
        self._skip_verify_check.setChecked(target.skip_verify)
        self._note_edit.setText(target.note)
        if target.expected_status is None:
            self._use_default_check.setChecked(True)
            self._status_spin.setValue(200)
        else:
            self._use_default_check.setChecked(False)
            self._status_spin.setValue(target.expected_status)
        self._timeout_spin.setValue(float(target.timeout_seconds))

    # —— 取值与校验 ——
    def collect(self) -> Target:
        """读取当前字段值并构造 Target（不做校验）。"""
        expected = None if self._use_default_check.isChecked() else self._status_spin.value()
        return Target(
            name=self._name_edit.text().strip(),
            url=self._url_edit.text().strip(),
            expected_status=expected,
            timeout_seconds=float(self._timeout_spin.value()),
            enabled=self._enabled_check.isChecked(),
            note=self._note_edit.text().strip(),
            skip_verify=self._skip_verify_check.isChecked(),
        )

    def validate_fields(self) -> list[str]:
        """调用 core 校验规则，返回错误列表（空表示通过）。"""
        t = self.collect()
        return validate_target(t.name, t.url, t.expected_status, t.timeout_seconds)

    def accept(self) -> None:  # noqa: D102 - 覆写 Qt
        errors = self.validate_fields()
        if errors:
            # 可含多条错误；不关闭对话框
            QMessageBox.warning(self, "输入有误", "\n".join(errors))
            return
        super().accept()
