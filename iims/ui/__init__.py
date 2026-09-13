"""iims.ui —— PySide6 界面层。

包含：
- worker.InspectionWorker / worker.DbInspectionWorker：巡检后台线程
- ui_models.TargetTableModel：目标/结果表格模型
- db_models.DbInstanceTableModel：数据库实例/结果表格模型
- target_dialog.TargetDialog：监控项新增/编辑对话框
- db_instance_dialog.DbInstanceDialog：数据库实例新增/编辑对话框
- share_dialog.ShareDialog：分享设置（飞书机器人）对话框
- main_window.MainWindow：主窗口
"""

from iims.ui.db_instance_dialog import DbInstanceDialog
from iims.ui.db_models import DbInstanceTableModel
from iims.ui.main_window import MainWindow
from iims.ui.share_dialog import ShareDialog
from iims.ui.target_dialog import TargetDialog
from iims.ui.ui_models import TargetTableModel
from iims.ui.worker import DbInspectionWorker, InspectionWorker

__all__ = [
    "MainWindow",
    "TargetDialog",
    "DbInstanceDialog",
    "ShareDialog",
    "TargetTableModel",
    "DbInstanceTableModel",
    "InspectionWorker",
    "DbInspectionWorker",
]
