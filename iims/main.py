"""桌面应用入口：设置存储目录 → 登录 → 选择项目 → 启动主窗口。

装配顺序是本模块的核心约定（v0.3+）：
1. 首次运行引导选择**数据存储目录**（配置 + 每日报告放哪），并立即生效；
2. 确保数据目录、按系统初始化项目（**若随后用户导入配置包，这些默认项目会让位**）；
3. 校验登录密码（若有）——**未通过时 MainWindow 根本不会被构造**；
4. 选择项目（启动时先选项目，再进主界面）；
5. 询问是否把报告根目录下的旧报告归档到**最终选中的项目**（单一调用点，避免孤儿报告）；
6. 用选中的项目构造 MainWindow。

把存储目录、登录与选项目都放在这里而不是 MainWindow 内部，好处是离屏冒烟/测试可以直接
构造 MainWindow 而不受这些前置状态影响，也不会把认证逻辑耦合进界面主体。
"""

from __future__ import annotations

import sys
from typing import Sequence

from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from iims.core import auth, config, projects, storage
from iims.ui import icons, theme
from iims.ui.login_dialog import LoginDialog, SetPasswordDialog
from iims.ui.main_window import MainWindow
from iims.ui.project_picker import ProjectPickerDialog
from iims.ui.storage_dialog import StorageDialog

__all__ = ["main"]


def _ensure_storage_dir() -> bool:
    """首次运行引导选择数据存储目录；返回 False 表示用户放弃，应退出程序。

    已配置过时直接沿用（不弹窗）。无论哪条路径，返回 True 时路径都已生效。
    """
    saved = storage.load()
    if saved is not None:
        _apply_storage(saved)
        return True

    dialog = StorageDialog(first_run=True)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return False
    layout = dialog.selected_layout()
    _apply_storage(layout)
    try:
        storage.save(layout)
    except OSError as exc:
        QMessageBox.warning(
            None, "设置保存失败", f"无法保存数据存储目录设置：{exc}\n本次会话仍将使用该目录。"
        )
    return True


def _apply_storage(layout: storage.StorageLayout) -> None:
    """落盘由调用方负责，这里只负责让路径在进程内生效。"""
    storage.apply(layout)


def _ensure_login() -> bool:
    """处理首次设密与登录校验；返回 False 表示用户放弃，应退出程序。"""
    if not auth.is_configured():
        dialog = SetPasswordDialog(allow_skip=True)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            # 「暂不启用」= 明确不设密码但继续；直接取消 = 退出
            if not dialog.skipped():
                return False
            auth.disable()
            return True
        auth.set_password(dialog.password())
        return True

    if not auth.is_enabled():
        # 用户此前明确选择了不启用密码
        return True

    return LoginDialog().exec() == QDialog.DialogCode.Accepted


def _offer_legacy_report_archive(project: projects.Project | None) -> None:
    """询问是否把报告根目录下的旧报告归档到 project（只移动不解析）。

    两条路径都会调用：旧配置迁移后（归档到新建的默认项目），以及已有项目体系但报告根目录
    还残留旧报告时（归档到用户本次选择的项目）。为避免反复打扰，项目报告目录已非空时不再询问。
    """
    if project is None:
        return
    legacy = projects.legacy_report_files()
    if not legacy:
        return
    destination = projects.project_reports_dir(project.slug)
    if destination.is_dir() and any(destination.glob("*.html")):
        return
    answer = QMessageBox.question(
        None,
        "归档历史报告",
        f"检测到 {len(legacy)} 份历史报告位于报告根目录。\n"
        f"是否将它们归档到项目「{project.name}」？",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.Yes,
    )
    if answer == QMessageBox.StandardButton.Yes:
        projects.archive_legacy_reports(project.slug)


def _choose_project(retire_on_import: Sequence[str] = ()) -> projects.Project | None:
    """弹出项目选择器；用户取消时返回 None（应退出程序）。

    `retire_on_import` 传本轮自动初始化的默认项目 slug：用户在选择器里导入配置包成功后，
    这些默认项目会让位（「导入即替代默认初始化」）。
    """
    dialog = ProjectPickerDialog(
        preselect=projects.load_last_slug(), retire_on_import=retire_on_import
    )
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    return dialog.selected_project()


def main() -> int:
    """创建应用与主窗口并进入事件循环。"""
    app = QApplication(sys.argv)
    app.setApplicationName("智能巡检管理系统")
    app.setOrganizationName("IIMS")
    theme.apply_theme(app)
    icons.apply_app_icon(app)

    # 首次运行：先定数据存储位置（配置与报告放哪），再做任何读写
    if not _ensure_storage_dir():
        return 0

    config.ensure_dirs()
    # 按系统把初始数据拆成多个项目（每个项目各自带巡检项目）；幂等，已有注册表时不做任何事。
    # 若用户在随后的选择器里导入配置包，这些默认项目会让位（「导入即替代默认初始化」）。
    initialization = projects.initialize_projects()

    if not _ensure_login():
        return 0

    project = _choose_project([p.slug for p in initialization.created])
    if project is None:
        return 0
    projects.set_last_slug(project.slug)
    # 旧报告归档只在这里询问一次：此时项目集合已定（导入可能已替换掉默认项目），
    # 归档到用户真正要用的项目，避免报告落进随后被移除的目录变成孤儿。
    _offer_legacy_report_archive(project)

    window = MainWindow(project=project)
    window.show()
    return app.exec()


if __name__ == "__main__":
    main()
