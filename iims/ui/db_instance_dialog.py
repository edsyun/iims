"""数据库实例新增/编辑对话框。

静态校验复用 core.db_models.validate_instance；重名校验由调用方（MainWindow）
负责传入 existing_others，本对话框不感知完整实例列表。
"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QLineEdit,
    QMessageBox,
    QSpinBox,
    QVBoxLayout,
)

from iims.core.config import DB_DEFAULT_PORTS, DB_DEFAULT_TIMEOUT_SECONDS
from iims.core.db_models import KIND_LABELS, SUPPORTED_KINDS, DbInstance, validate_instance
from iims.ui import theme

__all__ = ["DbInstanceDialog"]

#: 下拉框选项顺序（同时用于「中文标签 → kind」映射）
_KIND_ORDER = ("mysql", "redis", "doris")
#: 中文标签 → kind
_LABEL_TO_KIND = {KIND_LABELS[k]: k for k in _KIND_ORDER}
#: kind → 中文标签（未知 kind 回退为原值）
_KIND_TO_LABEL = {k: KIND_LABELS.get(k, k) for k in SUPPORTED_KINDS}


class DbInstanceDialog(QDialog):
    """新增（existing=None）或编辑（existing 非空）数据库实例。"""

    def __init__(
        self,
        existing: DbInstance | None = None,
        parent=None,
        existing_others: list[DbInstance] | None = None,
    ) -> None:
        super().__init__(parent)
        self._existing = existing
        # 重名校验的比较列表：编辑场景应传入「去掉自身」后的列表
        self._existing_others = list(existing_others or [])
        self.setWindowTitle("编辑数据库实例" if existing is not None else "新增数据库实例")
        self.setMinimumWidth(560)

        # 记录上一次的 kind，用于「类型切换时自动填充默认端口」的判断
        self._last_kind = "mysql"

        # —— 字段控件 ——
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("例如：财务系统-MySQL 主库")
        self._name_edit.setMinimumWidth(360)

        self._kind_combo = QComboBox()
        # 允许手工输入：便于修正被外部改坏的类型值，越界值由 validate_instance 拒绝
        self._kind_combo.setEditable(True)
        for kind in _KIND_ORDER:
            self._kind_combo.addItem(_KIND_TO_LABEL[kind], kind)

        self._host_edit = QLineEdit()
        self._host_edit.setPlaceholderText("数据库主机名或 IP")
        self._host_edit.setMinimumWidth(360)

        self._port_spin = QSpinBox()
        self._port_spin.setRange(1, 65535)
        self._port_spin.setValue(DB_DEFAULT_PORTS.get("mysql", 3306))

        self._user_edit = QLineEdit()
        self._user_edit.setMinimumWidth(360)

        self._password_edit = QLineEdit()
        self._password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._password_edit.setMinimumWidth(360)

        self._database_edit = QLineEdit()
        self._database_edit.setPlaceholderText("留空表示汇总当前可见库")
        self._database_edit.setMinimumWidth(360)

        self._timeout_spin = QDoubleSpinBox()
        self._timeout_spin.setRange(0.5, 120.0)
        self._timeout_spin.setSingleStep(0.5)
        self._timeout_spin.setDecimals(1)
        self._timeout_spin.setValue(float(DB_DEFAULT_TIMEOUT_SECONDS))
        self._timeout_spin.setSuffix(" 秒")

        self._enabled_check = QCheckBox("启用该实例")
        self._enabled_check.setChecked(True)

        self._note_edit = QLineEdit()
        self._note_edit.setMinimumWidth(360)

        # —— 表单布局 ——
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.addRow("名称：", self._name_edit)
        form.addRow("类型：", self._kind_combo)
        form.addRow("主机：", self._host_edit)
        form.addRow("端口：", self._port_spin)
        form.addRow("用户名：", self._user_edit)
        form.addRow("密码：", self._password_edit)
        form.addRow("库名：", self._database_edit)
        form.addRow("超时时间：", self._timeout_spin)
        form.addRow("", self._enabled_check)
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

        # 预填完成后再接线，避免预填期间触发端口自动改写
        self._kind_combo.currentTextChanged.connect(self._on_kind_changed)
        self._last_kind = self.current_kind()
        self._apply_kind_side_effects(self._last_kind)

    # —— 预填 ——
    def _prefill(self, instance: DbInstance) -> None:
        self._name_edit.setText(instance.name)
        label = _KIND_TO_LABEL.get(instance.kind)
        if label is not None:
            self._kind_combo.setCurrentText(label)
        else:
            # 未知类型（配置被手工改动）：保留原值以便用户看到并修正
            self._kind_combo.setCurrentText(instance.kind)
        self._host_edit.setText(instance.host)
        self._port_spin.setValue(int(instance.port))
        self._user_edit.setText(instance.username)
        self._password_edit.setText(instance.password)
        self._database_edit.setText(instance.database)
        self._timeout_spin.setValue(float(instance.timeout_seconds))
        self._enabled_check.setChecked(bool(instance.enabled))
        self._note_edit.setText(instance.note)

    # —— 类型联动 ——
    def current_kind(self) -> str:
        """当前选择的类型（kind 原值）；手工改成非法文本时原样返回。"""
        text = self._kind_combo.currentText()
        return _LABEL_TO_KIND.get(text, text)

    def _on_kind_changed(self, _text: str) -> None:
        """类型切换：自动填充默认端口，并按类型调整库名可用性。"""
        kind = self.current_kind()
        if kind != self._last_kind:
            default_port = DB_DEFAULT_PORTS.get(kind)
            if default_port is not None:
                self._port_spin.setValue(default_port)
            self._last_kind = kind
        self._apply_kind_side_effects(kind)

    def _apply_kind_side_effects(self, kind: str) -> None:
        """Redis 无「库名」概念，禁用该字段（仅置灰，不清空已填值）。"""
        self._database_edit.setEnabled(kind != "redis")

    # —— 取值与校验 ——
    def collect(self) -> DbInstance:
        """读取当前字段值并构造 DbInstance（不做校验）。"""
        return DbInstance(
            name=self._name_edit.text().strip(),
            kind=self.current_kind(),
            host=self._host_edit.text().strip(),
            port=int(self._port_spin.value()),
            username=self._user_edit.text().strip(),
            password=self._password_edit.text(),
            database=self._database_edit.text().strip(),
            timeout_seconds=float(self._timeout_spin.value()),
            enabled=self._enabled_check.isChecked(),
            note=self._note_edit.text().strip(),
        )

    def validate_fields(self) -> list[str]:
        """调用 core 校验规则，返回错误列表（空表示通过）。"""
        error = validate_instance(self.collect(), existing=self._existing_others)
        return [error] if error else []

    def accept(self) -> None:  # noqa: D102 - 覆写 Qt
        errors = self.validate_fields()
        if errors:
            # 可含多条错误；不关闭对话框
            QMessageBox.warning(self, "输入有误", "\n".join(errors))
            return
        super().accept()
