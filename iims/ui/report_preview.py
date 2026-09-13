"""巡检报告预览对话框：把 HTML 巡检报告渲染为只读富文本展示。

对话框自身不调用外部进程：「用系统程序打开」按钮仅发出 open_requested
信号，由调用方（MainWindow）决定如何打开，便于离线测试与复用。

渲染策略：报告只有 HTML 一种格式，改用 QWebEngineView（真 Chromium）渲染。
原因是报头/卡片样式依赖 CSS 变量、圆角、阴影、渐变与 HTML5 语义标签，Qt 内置
富文本引擎仅支持 CSS 子集，直接 setHtml 会与浏览器打开的效果明显不一致。
macOS 下 Chromium 渲染子进程需要关闭沙箱（--no-sandbox）才能正常启动，故此处在
导入前设置启动参数；若环境已显式指定 QTWEBENGINE_CHROMIUM_FLAGS 则不覆盖。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

if sys.platform == "darwin":
    _flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
    if "--no-sandbox" not in _flags:
        os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = f"{_flags} --no-sandbox".strip()

from PySide6.QtCore import QUrl, Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
)

try:
    from PySide6.QtWebEngineWidgets import QWebEngineView
except ImportError:
    QWebEngineView = None

from iims.ui import theme

__all__ = ["ReportPreviewDialog"]


class ReportPreviewDialog(QDialog):
    """只读预览一份 HTML 巡检报告。

    优先使用 QWebEngineView 渲染（与浏览器打开效果一致），在 QtWebEngine
    不可用时回退为 QTextBrowser。两种情况下都会同步写入 QTextBrowser，
    使 plain_text() 始终可同步取值。文件缺失/不可读时降级为可读提示，不抛异常。
    """

    #: 请求用系统默认程序打开当前报告，携带报告文件路径
    open_requested = Signal(str)
    #: 请求分享当前报告，携带报告文件路径
    share_requested = Signal(str)

    def __init__(self, path: str | Path, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumSize(600, 420)
        self.resize(860, 660)

        # QTextBrowser 承担纯文本提取（同步，供断言/复制）与无 WebEngine 时的兜底渲染
        self._browser = QTextBrowser()
        self._browser.setOpenExternalLinks(True)

        # HTML 视图按需创建 QWebEngineView，避免仅取纯文本时也启动渲染进程
        self._web: QWebEngineView | None = None
        self._stack = QStackedWidget()
        self._stack.addWidget(self._browser)

        self._buttons = QDialogButtonBox()
        self._share_btn = self._buttons.addButton(
            "一键分享", QDialogButtonBox.ButtonRole.ActionRole
        )
        self._open_ext_btn = self._buttons.addButton(
            "用系统程序打开", QDialogButtonBox.ButtonRole.ActionRole
        )
        self._close_btn = self._buttons.addButton(
            "关闭", QDialogButtonBox.ButtonRole.RejectRole
        )
        self._share_btn.clicked.connect(self._on_share)
        self._open_ext_btn.clicked.connect(self._on_open_external)
        self._buttons.rejected.connect(self.reject)

        # 报告正文放入卡片，与主界面视觉一致
        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(10, 10, 10, 10)
        card_layout.addWidget(self._stack)
        theme.add_shadow(card)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(card, 1)
        layout.addWidget(self._buttons)

        self._path = Path(path)
        self.load(path)

    # —— 加载与渲染 ——
    def load(self, path: str | Path) -> None:
        """读取并渲染指定报告文件；路径不可读时展示提示。"""
        self._path = Path(path)
        self.setWindowTitle(f"报告预览 - {self._path.stem}")
        self._render()

    def _html_view(self) -> QWebEngineView | None:
        """惰性创建并返回 HTML 渲染视图（QWebEngine 不可用时返回 None）。"""
        if QWebEngineView is None:
            return None
        if self._web is None:
            try:
                view = QWebEngineView()
            except Exception:
                return None
            self._web = view
            self._stack.addWidget(view)
        return self._web

    def _render(self) -> None:
        """渲染报告内容；读取失败则降级为提示文本。"""
        try:
            text = self._path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            self._browser.setPlainText(f"报告文件不存在或无法读取：\n{self._path}")
            self._stack.setCurrentWidget(self._browser)
            self._open_ext_btn.setEnabled(False)
            self._share_btn.setEnabled(False)
            return
        # QTextBrowser 同步保存一份，保证 plain_text() 立即可用
        self._browser.setHtml(text)
        view = self._html_view()
        if view is None:
            self._stack.setCurrentWidget(self._browser)
        else:
            view.setHtml(text, QUrl.fromLocalFile(str(self._path)))
            self._stack.setCurrentWidget(view)
        self._open_ext_btn.setEnabled(True)
        self._share_btn.setEnabled(True)

    def plain_text(self) -> str:
        """返回渲染后的纯文本（供断言/复制使用）。"""
        return self._browser.toPlainText()

    def path(self) -> Path:
        """当前预览的报告文件路径。"""
        return self._path

    # —— 外部打开 ——
    def _on_open_external(self) -> None:
        self.open_requested.emit(str(self._path))

    # —— 一键分享 ——
    def _on_share(self) -> None:
        self.share_requested.emit(str(self._path))
