"""登录 / 设置密码对话框（v0.3）。

定位提醒：登录密码是桌面端的**使用门槛**，不是数据加密——本机文件（含明文数据库
密码）与命令行入口都不受它保护。忘记密码时删除 ``auth.json`` 即可重置。

两个对话框都只负责收集输入并调用 ``core.auth``，不持有任何密码状态：
- ``LoginDialog``：未通过校验不关闭（超过尝试次数则退出程序）；
- ``SetPasswordDialog``：首次运行设密，可显式选择「暂不启用」。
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

from iims.core import auth
from iims.ui import theme
from iims.ui.about_dialog import version_label

__all__ = ["LoginDialog", "SetPasswordDialog"]


class LoginDialog(QDialog):
    """输入登录密码；校验通过才 accept。"""

    #: 允许的连续失败次数，超过则直接退出程序
    MAX_ATTEMPTS = 5

    def __init__(self, parent=None, *, max_attempts: int | None = None) -> None:
        super().__init__(parent)
        self._remaining = max_attempts if max_attempts is not None else self.MAX_ATTEMPTS
        self.setWindowTitle("登录")
        self.setMinimumWidth(380)

        self._password_edit = QLineEdit()
        self._password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._password_edit.setPlaceholderText("请输入登录密码")
        self._password_edit.returnPressed.connect(self.try_login)

        form = QFormLayout()
        form.addRow("密码：", self._password_edit)

        self._hint = QLabel("")
        self._hint.setProperty("role", "muted")
        self._hint.setWordWrap(True)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(20, 18, 20, 18)
        card_layout.setSpacing(10)
        card_layout.addLayout(form)
        card_layout.addWidget(self._hint)
        theme.add_shadow(card)

        self._buttons = QDialogButtonBox()
        login_btn = self._buttons.addButton("登录", QDialogButtonBox.ButtonRole.AcceptRole)
        login_btn.setProperty("variant", "primary")
        self._buttons.addButton("退出", QDialogButtonBox.ButtonRole.RejectRole)
        self._buttons.accepted.connect(self.try_login)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)
        layout.addWidget(card)
        layout.addWidget(self._buttons)
        layout.addWidget(version_label())      # 首次启动就能读到版本，便于报障

    def attempts_left(self) -> int:
        """剩余可尝试次数（供测试与界面提示）。"""
        return self._remaining

    def try_login(self) -> None:
        """校验输入；失败时清空输入并提示剩余次数，次数用尽则退出。"""
        if auth.verify_password(self._password_edit.text()):
            self.accept()
            return
        self._remaining -= 1
        self._password_edit.clear()
        if self._remaining <= 0:
            QMessageBox.warning(self, "登录失败", "密码错误次数过多，程序将退出")
            self.reject()
            return
        self._hint.setText(f"密码错误，还可尝试 {self._remaining} 次")
        self._password_edit.setFocus()


class SetPasswordDialog(QDialog):
    """设置登录密码（首次运行）；allow_skip 时提供「暂不启用」。"""

    def __init__(self, parent=None, *, allow_skip: bool = False) -> None:
        super().__init__(parent)
        self._skipped = False
        self.setWindowTitle("设置登录密码")
        self.setMinimumWidth(420)

        self._new_edit = QLineEdit()
        self._new_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._confirm_edit = QLineEdit()
        self._confirm_edit.setEchoMode(QLineEdit.EchoMode.Password)

        form = QFormLayout()
        form.addRow("新密码：", self._new_edit)
        form.addRow("确认密码：", self._confirm_edit)

        hint = QLabel(
            f"建议至少 {auth.MIN_PASSWORD_LENGTH} 位。密码仅保存在本机，"
            "用于阻止他人随手打开本工具；忘记后删除 auth.json 即可重置。"
        )
        hint.setProperty("role", "muted")
        hint.setWordWrap(True)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(20, 18, 20, 18)
        card_layout.setSpacing(10)
        card_layout.addLayout(form)
        card_layout.addWidget(hint)
        theme.add_shadow(card)

        self._buttons = QDialogButtonBox()
        ok_btn = self._buttons.addButton("保存", QDialogButtonBox.ButtonRole.AcceptRole)
        ok_btn.setProperty("variant", "primary")
        self._buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)
        if allow_skip:
            skip_btn = self._buttons.addButton(
                "暂不启用", QDialogButtonBox.ButtonRole.ResetRole
            )
            skip_btn.setToolTip("本次不设置密码，之后可删除 auth.json 重新启用")
            skip_btn.clicked.connect(self._skip)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)
        layout.addWidget(card)
        layout.addWidget(self._buttons)
        layout.addWidget(version_label())      # 首次启动就能读到版本，便于报障

    def password(self) -> str:
        return self._new_edit.text()

    def skipped(self) -> bool:
        """用户是否选择了「暂不启用」（区别于直接取消退出）。"""
        return self._skipped

    def _skip(self) -> None:
        self._skipped = True
        self.reject()

    def accept(self) -> None:  # noqa: N802 - 覆写 Qt
        password = self._new_edit.text()
        if not password:
            QMessageBox.warning(self, "输入有误", "密码不能为空")
            return
        if password != self._confirm_edit.text():
            QMessageBox.warning(self, "输入有误", "两次输入的密码不一致")
            return
        super().accept()
