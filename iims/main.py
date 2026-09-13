"""桌面应用入口：创建 QApplication 并启动主窗口。"""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from iims.ui import icons, theme
from iims.ui.main_window import MainWindow

__all__ = ["main"]


def main() -> int:
    """创建应用与主窗口并进入事件循环。"""
    app = QApplication(sys.argv)
    app.setApplicationName("智能巡检管理系统")
    app.setOrganizationName("IIMS")
    theme.apply_theme(app)
    icons.apply_app_icon(app)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    main()
