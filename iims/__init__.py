"""IIMS（Intelligent Inspection Management System）—— 桌面 / 命令行智能巡检工具。

包结构：
- iims.core：巡检核心引擎（仅使用标准库 + requests，不依赖 Qt）
- iims.ui：PySide6 界面层（主窗口、巡检工作线程、编辑对话框等）
- iims.main / iims.__main__：桌面应用入口
- iims.cli：命令行入口（无 Qt 依赖，可在 Linux 服务器生成报告）
"""

__version__ = "0.1.0"
