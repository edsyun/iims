"""主窗口：HTTPS 巡检 / 数据库巡检两个页签 + 全局巡检控制 + 历史报告列表。

巡检在 InspectionWorker / DbInspectionWorker（QThread）中后台执行，所有更新经
Qt 信号跨线程（队列连接）送达主线程，主线程 UI 不阻塞。

「一键巡检」链式执行两个阶段：先 HTTP 巡检，再数据库巡检，共用顶部进度条与
状态栏；整轮结束后落盘一份合并报告（HTTP 部分 + 「数据库巡检」分区）。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableView,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from iims.core import config, db_config, projects, report, share
from iims.core.slow_sql_format import slow_sql_unavailable_note
from iims import version_string
from iims.ui import icons, theme
from iims.ui.about_dialog import AboutDialog, version_label
from iims.ui.db_instance_dialog import DbInstanceDialog
from iims.ui.db_models import DbInstanceTableModel, SlowSqlTableModel
from iims.ui.project_picker import ProjectPickerDialog
from iims.ui.report_preview import ReportPreviewDialog
from iims.ui.share_dialog import ShareDialog
from iims.ui.target_dialog import TargetDialog
from iims.ui.ui_models import TargetTableModel
from iims.ui.worker import (
    DbInspectionWorker,
    FeishuShareWorker,
    InspectionWorker,
)

__all__ = ["MainWindow"]


def _open_with_system(path: Path) -> None:
    """用系统默认程序打开文件/目录（跨平台）。

    Windows 用 os.startfile；macOS 用 open；其余类 Unix 用 xdg-open。
    """
    if sys.platform == "win32":
        os.startfile(str(path))  # type: ignore[attr-defined]  # 仅 Windows 提供
        return
    subprocess.run(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


class MainWindow(QMainWindow):
    """智能巡检管理系统主界面（HTTPS 页签 + 数据库页签）。

    project 为当前项目（v0.3）；为 None 时退回旧布局（单项目）行为。
    """

    def __init__(self, parent=None, *, project=None) -> None:
        super().__init__(parent)
        self._project = project
        self.setWindowTitle("智能巡检管理系统")
        # 默认高度略放大：数据库页签需要在实例列表下方再容纳慢 SQL Top10 列表
        # （约 10 行 × 30px + 卡片留白），避免开箱即用时还要滚动才能看全
        self.resize(1080, 860)

        self._worker: InspectionWorker | None = None
        self._db_worker: DbInspectionWorker | None = None
        self._running = False
        # —— 链式巡检的中间状态（仅运行期有意义）——
        self._phase = "http"          # 'http' | 'db'
        self._http_total = 0
        self._db_total = 0
        self._http_report = None      # InspectionReport | None
        self._db_report = None        # DbInspectionReport | None
        self._db_enabled = False      # 本轮是否需要跑数据库阶段
        # 实例名 → DbCheck：供「慢 SQL Top10」面板按选中实例取明细
        self._db_results: dict = {}

        self._report_preview: ReportPreviewDialog | None = None
        self._share_worker: FeishuShareWorker | None = None

        self._init_ui()

        # 启动：按项目加载目标与数据库实例（与「切换项目」共用同一条路径）
        self._load_project(project)

    def _show_about(self) -> None:
        """「帮助 → 关于」：版本、构建信息与运行环境。"""
        AboutDialog(self).exec()

    # ================= 项目加载与切换 =================
    def _load_project(self, project) -> None:
        """按项目重新加载配置与历史报告；启动与切换项目共用此入口。

        现有增删改都是即时落盘、没有内存缓冲区，因此切换项目不会丢失改动。
        """
        self._project = project
        config.set_active_project(project.slug if project is not None else None)
        targets, recovered = config.load_targets_with_status()
        self._table_model.set_targets(targets)
        instances, db_recovered = db_config.load_instances_with_status()
        self._db_model.set_instances(instances)
        # 清空上一轮结果与慢 SQL 缓存（换项目后旧结果已无意义）
        self._table_model.clear_results()
        self._db_model.clear_results()
        self._db_results = {}
        if recovered or db_recovered:
            QMessageBox.warning(
                self, "配置提示", "配置文件损坏，已备份并重置为空列表"
            )
        self._update_project_header()
        # 状态栏的"上次巡检"属于旧项目的结果，切换后重置以免误读
        self._last_run_label.setText("上次巡检：从未巡检")
        self.reload_history()
        self._refresh_slow_sql_panel()
        self._update_action_state()
        self._update_db_action_state()

    def _update_project_header(self) -> None:
        """刷新页头的当前项目名、窗口标题与历史报告标题。"""
        name = self._project.name if self._project is not None else "未选择项目"
        self.setWindowTitle(f"智能巡检管理系统 - {name}")
        self._project_label.setText(f"当前项目：{name}")
        self._history_title.setText(f"历史报告 · {name}")

    def _switch_project(self) -> None:
        """打开项目选择器并切换项目；巡检进行中禁止切换。"""
        if self._running:
            QMessageBox.information(self, "巡检进行中", "请先停止当前巡检，再切换项目")
            return
        current = self._project.slug if self._project is not None else None
        dialog = ProjectPickerDialog(self, preselect=current, locked_slug=current)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        project = dialog.selected_project()
        if project is None or project.slug == current:
            return
        self._load_project(project)
        projects.set_last_slug(project.slug)
        self.statusBar().showMessage(f"已切换到项目「{project.name}」")

    # ================= UI 搭建 =================
    def _init_ui(self) -> None:
        # —— 品牌页头 + 全局主操作 ——
        self._start_btn = QPushButton("一键巡检")
        self._start_btn.setProperty("variant", "primary")
        self._start_btn.setIcon(icons.button_icon(self._start_btn, "play"))
        self._start_btn.clicked.connect(self._start_inspection)

        self._stop_btn = QPushButton("停止")
        self._stop_btn.setIcon(icons.button_icon(self._stop_btn, "stop"))
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._stop_inspection)

        title = QLabel("智能巡检管理系统")
        title.setProperty("role", "title")
        self._subtitle = QLabel(f"一键巡检自动生成智能巡检报告 · v{version_string()}")
        self._subtitle.setProperty("role", "subtitle")
        header_text = QVBoxLayout()
        header_text.setSpacing(2)
        header_text.addWidget(title)
        header_text.addWidget(self._subtitle)

        # 进度条仅在巡检进行中显示且为确定进度；空闲/完成后隐藏，避免常驻动画
        self._progress = QProgressBar()
        self._progress.setRange(0, 1)
        self._progress.setValue(0)
        self._progress.setFixedWidth(220)
        self._progress.setVisible(False)

        self._status_label = QLabel("")
        self._status_label.setProperty("role", "muted")

        # 当前项目 + 切换入口（v0.3）：启动时先选项目，巡检后也可随时切换
        self._project_label = QLabel("当前项目：—")
        self._project_label.setProperty("role", "muted")
        self._switch_btn = QPushButton("切换项目")
        self._switch_btn.setIcon(icons.button_icon(self._switch_btn, "folder"))
        self._switch_btn.clicked.connect(self._switch_project)

        header_actions = QHBoxLayout()
        header_actions.setSpacing(8)
        header_actions.addWidget(self._project_label)
        header_actions.addSpacing(6)
        header_actions.addWidget(self._switch_btn)
        header_actions.addWidget(self._stop_btn)
        header_actions.addWidget(self._start_btn)

        header_row = QHBoxLayout()
        header_row.addLayout(header_text)
        header_row.addStretch(1)
        header_row.addLayout(header_actions)

        # —— 菜单栏：目前只有「帮助 → 关于」（版本与运行环境）——
        help_menu = self.menuBar().addMenu("帮助")
        about_action = help_menu.addAction("关于 IIMS")
        about_action.triggered.connect(self._show_about)

        # —— 中央：两个页签（HTTPS / 数据库），顶部控制全局共用 ——
        self._tabs = QTabWidget()
        self._tabs.addTab(self._build_https_tab(), icons.icon("globe"), "HTTPS 巡检")
        self._tabs.addTab(self._build_db_tab(), icons.icon("database"), "数据库巡检")

        central = QWidget()
        central_layout = QVBoxLayout(central)
        central_layout.setContentsMargins(20, 18, 20, 18)
        central_layout.setSpacing(16)
        central_layout.addLayout(header_row)
        central_layout.addWidget(self._tabs, 1)
        self.setCentralWidget(central)

        # —— 状态栏 ——
        self._last_run_label = QLabel("上次巡检：从未巡检")
        self._last_run_label.setProperty("role", "muted")
        self.statusBar().addPermanentWidget(self._last_run_label)
        # 右侧常驻版本号：随时可读，且不随状态栏消息被冲掉
        self._version_label = version_label()
        self.statusBar().addPermanentWidget(self._version_label)

        # 初始动作状态
        self._table.selectionModel().selectionChanged.connect(
            self._update_action_state
        )
        self._db_table.selectionModel().selectionChanged.connect(
            self._update_db_action_state
        )
        # 选中实例变化时同步刷新下方「慢 SQL Top10」列表
        self._db_table.selectionModel().selectionChanged.connect(
            self._on_db_selection_changed
        )
        self._update_action_state()
        self._update_db_action_state()
        self._refresh_slow_sql_panel()

    def _build_https_tab(self) -> QWidget:
        """页签 1：HTTPS 目标表格 + 历史报告列表。"""
        self._add_btn = QPushButton("新增")
        self._add_btn.setIcon(icons.button_icon(self._add_btn, "plus"))
        self._add_btn.clicked.connect(self._add_target)

        self._edit_btn = QPushButton("编辑")
        self._edit_btn.setIcon(icons.button_icon(self._edit_btn, "edit"))
        self._edit_btn.clicked.connect(self._edit_target)

        self._del_btn = QPushButton("删除")
        self._del_btn.setProperty("variant", "danger")
        self._del_btn.setIcon(icons.button_icon(self._del_btn, "trash"))
        self._del_btn.clicked.connect(self._delete_target)

        self._toggle_btn = QPushButton("停用")
        self._toggle_btn.setIcon(icons.button_icon(self._toggle_btn, "toggle-off"))
        self._toggle_btn.clicked.connect(self._toggle_target)

        # 巡检进度/状态文案放在 HTTPS 页签的工具条上（顶部右侧另有全局按钮）
        toolbar = QFrame()
        toolbar.setObjectName("card")
        toolbar_layout = QHBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(14, 10, 14, 10)
        toolbar_layout.setSpacing(8)
        for b in (
            self._add_btn, self._edit_btn, self._del_btn, self._toggle_btn,
        ):
            toolbar_layout.addWidget(b)
        toolbar_layout.addStretch(1)
        toolbar_layout.addWidget(self._status_label)
        toolbar_layout.addWidget(self._progress)
        theme.add_shadow(toolbar)

        # —— 左侧目标表格 ——
        self._table_model = TargetTableModel(parent=self)
        self._table = QTableView()
        self._table.setModel(self._table_model)
        self._table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self._table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self._table.verticalHeader().setVisible(False)

        # 隐藏 DNS、证书到期、备注三列
        self._table.hideColumn(6)  # 已移除：DNS
        self._table.hideColumn(7)  # 已移除：证书到期
        self._table.hideColumn(8)  # 已移除：备注

        # 调整列宽：名称固定，URL 拉伸填充，其他固定
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)  # 名称：固定
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)  # URL：拉伸填充
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)  # 预期状态：固定
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)  # 结论：固定
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)  # 状态码：固定
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)  # 耗时：固定

        # 设置各列宽度
        self._table.setColumnWidth(0, 150)  # 名称
        self._table.setColumnWidth(2, 80)   # 预期状态
        self._table.setColumnWidth(3, 70)   # 结论
        self._table.setColumnWidth(4, 80)   # 状态码
        self._table.setColumnWidth(5, 100)  # 耗时

        self._table.doubleClicked.connect(self._on_table_double_clicked)

        table_card = QFrame()
        table_card.setObjectName("card")
        table_card_layout = QVBoxLayout(table_card)
        table_card_layout.setContentsMargins(0, 0, 0, 0)
        table_card_layout.addWidget(self._table)
        theme.add_shadow(table_card)

        # —— 右侧历史报告列表 ——
        self._history_list = QListWidget()
        self._history_list.setSortingEnabled(False)
        self._history_list.itemDoubleClicked.connect(self._preview_history_report)
        self._history_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._history_list.customContextMenuRequested.connect(self._on_history_context_menu)
        self._history_list.itemSelectionChanged.connect(self._update_preview_action_state)

        self._history_title = QLabel("历史报告")
        self._history_title.setProperty("role", "section")
        self._preview_btn = QPushButton("预览")
        self._preview_btn.setIcon(icons.button_icon(self._preview_btn, "eye"))
        self._preview_btn.clicked.connect(self._preview_selected_report)
        self._open_dir_btn = QPushButton("打开报告目录")
        self._open_dir_btn.setIcon(icons.button_icon(self._open_dir_btn, "folder"))
        self._open_dir_btn.clicked.connect(self._open_reports_dir)
        history_head = QHBoxLayout()
        history_head.addWidget(self._history_title)
        history_head.addStretch(1)
        history_head.addWidget(self._preview_btn)
        history_head.addWidget(self._open_dir_btn)

        history_card = QFrame()
        history_card.setObjectName("card")
        history_card.setMinimumWidth(260)
        history_card_layout = QVBoxLayout(history_card)
        history_card_layout.setContentsMargins(14, 12, 14, 12)
        history_card_layout.setSpacing(10)
        history_card_layout.addLayout(history_head)
        history_card_layout.addWidget(self._history_list)
        theme.add_shadow(history_card)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(table_card)
        splitter.addWidget(history_card)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)

        tab = QWidget()
        tab_layout = QVBoxLayout(tab)
        tab_layout.setContentsMargins(0, 12, 0, 0)
        tab_layout.setSpacing(12)
        tab_layout.addWidget(toolbar)
        tab_layout.addWidget(splitter, 1)
        return tab

    def _build_db_tab(self) -> QWidget:
        """页签 2：数据库实例表格 + 实例管理按钮。"""
        self._db_add_btn = QPushButton("新增实例")
        self._db_add_btn.setIcon(icons.button_icon(self._db_add_btn, "plus"))
        self._db_add_btn.clicked.connect(self._add_db_instance)

        self._db_edit_btn = QPushButton("编辑")
        self._db_edit_btn.setIcon(icons.button_icon(self._db_edit_btn, "edit"))
        self._db_edit_btn.clicked.connect(self._edit_db_instance)

        self._db_del_btn = QPushButton("删除")
        self._db_del_btn.setProperty("variant", "danger")
        self._db_del_btn.setIcon(icons.button_icon(self._db_del_btn, "trash"))
        self._db_del_btn.clicked.connect(self._delete_db_instance)

        self._db_toggle_btn = QPushButton("停用")
        self._db_toggle_btn.setIcon(icons.button_icon(self._db_toggle_btn, "toggle-off"))
        self._db_toggle_btn.clicked.connect(self._toggle_db_instance)

        hint = QLabel("仅采集可用性与基础容量指标；列表中不显示密码")
        hint.setProperty("role", "muted")

        toolbar = QFrame()
        toolbar.setObjectName("card")
        toolbar_layout = QHBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(14, 10, 14, 10)
        toolbar_layout.setSpacing(8)
        for b in (
            self._db_add_btn, self._db_edit_btn, self._db_del_btn,
            self._db_toggle_btn,
        ):
            toolbar_layout.addWidget(b)
        toolbar_layout.addStretch(1)
        toolbar_layout.addWidget(hint)
        theme.add_shadow(toolbar)

        self._db_model = DbInstanceTableModel(parent=self)
        self._db_table = QTableView()
        self._db_table.setModel(self._db_model)
        self._db_table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self._db_table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self._db_table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self._db_table.verticalHeader().setVisible(False)
        # 备注列默认隐藏（可在编辑对话框中查看/修改），避免表格过宽
        self._db_table.hideColumn(7)

        header = self._db_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)    # 名称
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)    # 主机:端口
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)  # 关键指标
        self._db_table.setColumnWidth(0, 200)  # 名称
        self._db_table.setColumnWidth(1, 80)   # 类型
        self._db_table.setColumnWidth(2, 200)  # 主机:端口
        self._db_table.setColumnWidth(3, 100)  # 用户名
        self._db_table.setColumnWidth(4, 70)   # 结论
        self._db_table.setColumnWidth(5, 90)   # 耗时(ms)
        self._db_table.doubleClicked.connect(self._on_db_table_double_clicked)

        table_card = QFrame()
        table_card.setObjectName("card")
        table_card_layout = QVBoxLayout(table_card)
        table_card_layout.setContentsMargins(0, 0, 0, 0)
        table_card_layout.addWidget(self._db_table)
        theme.add_shadow(table_card)

        panel = self._build_slow_sql_panel()

        # 上：实例列表；下：选中实例的慢 SQL Top10（可拖动分隔条调整高度）
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(table_card)
        splitter.addWidget(panel)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        # 下部留出约 10 行（约 380px），避免列出 Top10 时只能看到几行还要滚动
        splitter.setSizes([380, 380])

        tab = QWidget()
        tab_layout = QVBoxLayout(tab)
        tab_layout.setContentsMargins(0, 12, 0, 0)
        tab_layout.setSpacing(12)
        tab_layout.addWidget(toolbar)
        tab_layout.addWidget(splitter, 1)
        return tab

    def _build_slow_sql_panel(self) -> QWidget:
        """页签 2 下半部分：选中实例的慢 SQL Top10 列表。

        采集侧已按 TOP_N=10 截断并排好序，这里只按行展示；可折叠以让出竖向空间。
        """
        self._slow_sql_title = QLabel("慢 SQL Top10")
        self._slow_sql_title.setProperty("role", "section")
        self._slow_sql_hint = QLabel("")
        self._slow_sql_hint.setProperty("role", "muted")

        self._slow_sql_toggle_btn = QPushButton("折叠")
        self._slow_sql_toggle_btn.setIcon(icons.icon("chevron-down"))
        self._slow_sql_toggle_btn.clicked.connect(self._toggle_slow_sql_panel)

        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self._slow_sql_title)
        head.addWidget(self._slow_sql_hint)
        head.addStretch(1)
        head.addWidget(self._slow_sql_toggle_btn)

        self._slow_sql_model = SlowSqlTableModel(parent=self)
        self._slow_sql_table = QTableView()
        self._slow_sql_table.setModel(self._slow_sql_model)
        self._slow_sql_table.setSelectionBehavior(
            QTableView.SelectionBehavior.SelectRows
        )
        self._slow_sql_table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self._slow_sql_table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self._slow_sql_table.verticalHeader().setVisible(False)
        # 略收紧行高：让 Top10 的十条在默认窗口高度内基本一屏可见（不足时自然出现滚动条）
        self._slow_sql_table.verticalHeader().setDefaultSectionSize(26)
        # SQL 模板列拉伸填充，其余按内容固定宽度
        slow_header = self._slow_sql_table.horizontalHeader()
        slow_header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        slow_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column, width in (
            (1, 90), (2, 80), (3, 90), (4, 90),
            (5, 100), (6, 90), (7, 130), (8, 130),
        ):
            self._slow_sql_table.setColumnWidth(column, width)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(10)
        card_layout.addLayout(head)
        card_layout.addWidget(self._slow_sql_table)
        theme.add_shadow(card)

        self._slow_sql_panel = card
        self._slow_sql_collapsed = False
        self._refresh_slow_sql_panel()
        return card

    def _toggle_slow_sql_panel(self) -> None:
        """折叠/展开慢 SQL 列表（折叠时只留标题行）。"""
        self._slow_sql_collapsed = not self._slow_sql_collapsed
        collapsed = self._slow_sql_collapsed
        self._slow_sql_table.setVisible(not collapsed)
        self._slow_sql_toggle_btn.setText("展开" if collapsed else "折叠")
        self._slow_sql_toggle_btn.setIcon(
            icons.icon("chevron-up" if collapsed else "chevron-down")
        )

    def _selected_instance_check(self):
        """当前选中实例对应的巡检结果；未选中、分组行或未巡检时返回 None。"""
        if not hasattr(self, "_db_model"):
            return None
        row = self._selected_db_row()
        if row is None:
            return None
        instance = self._db_model.instance_at(row)
        if instance is None:
            return None
        return self._db_results.get(instance.name)

    def _refresh_slow_sql_panel(self) -> None:
        """按当前选中实例刷新慢 SQL 列表与标题提示。"""
        check = self._selected_instance_check()
        if check is None:
            self._slow_sql_model.set_entries([])
            self._slow_sql_title.setText("慢 SQL Top10")
            self._slow_sql_hint.setText("在上方选中一个已巡检的实例查看明细")
            return
        entries = list(check.slow_queries)
        self._slow_sql_model.set_entries(entries)
        name = check.instance.name
        if entries:
            self._slow_sql_title.setText(f"慢 SQL Top10 · {name}")
            total = self._slow_sql_count(check)
            suffix = f"（共 {total} 条，已列出最慢 {len(entries)} 条）" if total > len(
                entries
            ) else f"（共 {len(entries)} 条）"
            self._slow_sql_hint.setText(suffix)
        else:
            self._slow_sql_title.setText(f"慢 SQL Top10 · {name}")
            # 明细「拿不到」时不能写"未发现慢 SQL"：同一屏的「关键指标」列正显示
            # 「慢SQL 明细不可得（…）」（判定与报告侧共用 slow_sql_format 的同一处实现）
            note = slow_sql_unavailable_note(check.metrics.get("慢SQL"))
            self._slow_sql_hint.setText(note or "本次巡检未发现慢 SQL")

    @staticmethod
    def _slow_sql_count(check) -> int:
        """该实例本轮命中的慢 SQL 条数（取自汇总指标，缺失时退化为明细条数）。"""
        text = str(check.metrics.get("慢SQL", ""))
        match = re.match(r"(\d+)\s*条", text)
        if match:
            return int(match.group(1))
        return len(check.slow_queries)

    def _on_db_selection_changed(self, *_args) -> None:
        """实例表格选中行变化：同步刷新慢 SQL 列表。"""
        self._refresh_slow_sql_panel()

    # ================= HTTPS 表格/动作辅助 =================
    def _selected_row(self) -> int | None:
        """当前选中行号；无选中或选中分组行返回 None。"""
        indexes = self._table.selectionModel().selectedRows()
        if not indexes:
            return None
        row = indexes[0].row()
        # 分组行不参与增删改，视为未选中
        if self._table_model.is_group_row(row):
            return None
        return row

    def _update_action_state(self) -> None:
        """按运行状态与选中行刷新按钮可用性与文字。"""
        row = self._selected_row()
        has = row is not None and not self._running
        self._edit_btn.setEnabled(has)
        self._del_btn.setEnabled(has)
        self._toggle_btn.setEnabled(has)
        if has:
            target = self._table_model.target_at(row)
            if target is not None:
                # 已启用 → 显示“停用”；已停用 → 显示“启用”
                self._toggle_btn.setText("停用" if target.enabled else "启用")
                self._toggle_btn.setIcon(
                    icons.icon("toggle-off" if target.enabled else "toggle-on")
                )

    def _ensure_unique_name(self, name: str, exclude_idx: int | None = None) -> bool:
        """检查 name 是否与其它目标重名（exclude_idx 用于编辑时排除自身）。"""
        for i, t in enumerate(self._table_model.targets()):
            if i == exclude_idx:
                continue
            if t.name == name:
                return False
        return True

    # ================= 数据库表格/动作辅助 =================
    def _selected_db_row(self) -> int | None:
        """当前选中行号；无选中或选中分组行返回 None。"""
        indexes = self._db_table.selectionModel().selectedRows()
        if not indexes:
            return None
        row = indexes[0].row()
        # 分组行不参与增删改，视为未选中
        if self._db_model.is_group_row(row):
            return None
        return row

    def _update_db_action_state(self) -> None:
        """按运行状态与选中行刷新数据库实例管理按钮的可用性与文字。"""
        row = self._selected_db_row()
        # 选中行被清空/删除时（如 set_instances 重建模型），同步清掉慢 SQL 列表
        if row is None and hasattr(self, "_slow_sql_model"):
            self._slow_sql_model.set_entries([])
        has = row is not None and not self._running
        self._db_edit_btn.setEnabled(has)
        self._db_del_btn.setEnabled(has)
        self._db_toggle_btn.setEnabled(has)
        if has:
            instance = self._db_model.instance_at(row)
            if instance is not None:
                # 已启用 → 显示“停用”；已停用 → 显示“启用”
                self._db_toggle_btn.setText("停用" if instance.enabled else "启用")
                self._db_toggle_btn.setIcon(
                    icons.icon("toggle-off" if instance.enabled else "toggle-on")
                )

    def _persist_instances(self) -> None:
        """把模型当前实例列表写盘。"""
        db_config.save_instances(self._db_model.instances())

    # ================= 运行状态 =================
    def _set_running(self, running: bool) -> None:
        """切换运行态：开始/停止按钮互斥，运行中禁行列表改动与项目切换。"""
        self._running = running
        self._start_btn.setEnabled(not running)
        self._stop_btn.setEnabled(running)
        self._add_btn.setEnabled(not running)
        self._db_add_btn.setEnabled(not running)
        # 巡检中禁止切换项目：避免报告写到一半换了项目目录
        self._switch_btn.setEnabled(not running)
        # 进度条只在巡检进行中显示；结束后隐藏，不再保留动画
        self._progress.setVisible(running)
        if not running:
            # 工作线程已结束：释放线程对象（延迟到事件循环再真正销毁，安全退出、不泄漏）
            if self._worker is not None:
                self._worker.deleteLater()
                self._worker = None
            if self._db_worker is not None:
                self._db_worker.deleteLater()
                self._db_worker = None
            self._status_label.setText("")
        self._update_action_state()
        self._update_db_action_state()

    def _persist_targets(self) -> None:
        """把模型当前目标列表写盘并刷新历史无关的 UI 状态。"""
        config.save_targets(self._table_model.targets())

    # ================= 巡检控制（链式：HTTP → 数据库） =================
    def _start_inspection(self) -> None:
        if self._running:
            return
        targets = self._table_model.targets()
        enabled = [t for t in targets if t.enabled]
        instances = self._db_model.instances()
        self._db_enabled = any(i.enabled for i in instances)
        if not enabled and not self._db_enabled:
            QMessageBox.information(
                self, "提示", "请先新增并启用监控项或数据库实例"
            )
            return

        # 清空上一轮结果、重置进度条与中间态
        self._table_model.clear_results()
        self._db_model.clear_results()
        self._db_results = {}
        self._http_report = None
        self._db_report = None
        self._http_total = len(enabled)
        self._db_total = len([i for i in instances if i.enabled])
        self._progress.setRange(0, max(1, self._http_total + self._db_total))
        self._progress.setValue(0)

        self._set_running(True)
        if not enabled:
            # 无 HTTP 目标：直接进入数据库阶段，避免空跑一轮
            self._start_db_phase()
            return
        self._phase = "http"
        worker = InspectionWorker(targets, parent=self)
        worker.progress.connect(self._on_progress)
        worker.item_done.connect(self._on_item_done)
        worker.finished.connect(self._on_http_finished)
        worker.failed.connect(self._on_worker_failed)
        self._worker = worker
        worker.start()

    def _start_db_phase(self) -> None:
        """启动数据库巡检阶段（HTTP 阶段结束或跳过时调用）。"""
        self._phase = "db"
        self._progress.setValue(self._http_total)
        worker = DbInspectionWorker(self._db_model.instances(), parent=self)
        worker.progress.connect(self._on_db_progress)
        worker.item_done.connect(self._on_db_item_done)
        worker.finished.connect(self._on_db_finished)
        worker.failed.connect(self._on_worker_failed)
        self._db_worker = worker
        worker.start()

    def _stop_inspection(self) -> None:
        # 链式巡检：同时向两个阶段的工作线程发出停止请求（未启动者无副作用）
        if self._worker is not None:
            self._worker.request_stop()
        if self._db_worker is not None:
            self._db_worker.request_stop()
        self._stop_btn.setEnabled(False)
        self._status_label.setText("正在停止…")

    # —— HTTP 阶段回调 ——
    def _on_progress(self, done: int, total: int, name: str) -> None:
        self._progress.setValue(done)
        self._status_label.setText(f"HTTP 巡检 {done}/{total}：{name}")

    def _on_item_done(self, check) -> None:
        self._table_model.update_result(check.target.name, check)

    def _on_http_finished(self, inspection_report) -> None:
        """HTTP 阶段结束：保留结果，按需进入数据库阶段或收尾。"""
        self._http_report = inspection_report
        if inspection_report.stopped:
            # 已请求停止：不再启动数据库阶段，且按既有约定不落盘报告
            self._finish_chain()
            return
        if self._db_enabled and self._db_total:
            # 链式执行第二段：数据库巡检
            self._start_db_phase()
            return
        self._finish_chain()

    # —— 数据库阶段回调 ——
    def _on_db_progress(self, done: int, total: int, name: str) -> None:
        self._progress.setValue(self._http_total + done)
        self._status_label.setText(f"数据库巡检 {done}/{total}：{name}")

    def _on_db_item_done(self, check) -> None:
        self._db_model.update_result(check.instance.name, check)
        # 缓存结果供「慢 SQL Top10」面板取明细（不在此处刷新界面，避免打扰用户选择）
        self._db_results[check.instance.name] = check

    def _on_db_finished(self, db_report) -> None:
        self._db_report = db_report
        self._finish_chain()

    # —— 整轮收尾 ——
    def _finish_chain(self) -> None:
        """链式巡检结束（含提前停止）：刷新状态栏、落盘合并报告、恢复按钮态。"""
        stopped = bool(
            (self._http_report is not None and self._http_report.stopped)
            or (self._db_report is not None and self._db_report.stopped)
            or (self._http_report is None and self._db_report is None)
        )
        if self._http_report is not None:
            ended = (
                self._http_report.finished_at or self._http_report.started_at
            ).astimezone()
            summary = (
                f"上次巡检：{ended:%Y-%m-%d %H:%M:%S} | "
                f"正常 {self._http_report.ok_count()} "
                f"异常 {self._http_report.fail_count()}"
            )
        else:
            ended = datetime.now().astimezone()
            summary = f"上次巡检：{ended:%Y-%m-%d %H:%M:%S} | 未执行 HTTP 巡检"
        if self._db_report is not None and self._db_report.total():
            summary += (
                f" | 数据库 正常 {self._db_report.ok_count()} "
                f"异常 {self._db_report.fail_count()}"
            )
        self._last_run_label.setText(summary)

        if stopped or self._http_report is None:
            # 已停止（或异常终止）时不覆盖报告：本次不落盘
            self.statusBar().showMessage("已停止，未生成报告")
        else:
            try:
                html_path = report.write_html_report(
                    self._http_report,
                    self._db_report,
                    reports_dir=config.reports_dir(),
                    project_name=self._project.name if self._project is not None else "",
                )
            except OSError as exc:
                QMessageBox.warning(self, "写入失败", f"报告写入失败：{exc}")
            else:
                self.reload_history()
                # 不自动弹出预览窗口：报告已落盘并出现在历史列表，由用户按需预览
                self.statusBar().showMessage(
                    f"报告已写入 {html_path.name}（可在历史报告中预览）"
                )
        self._set_running(False)
        self._autoselect_slow_sql_instance()

    def _autoselect_slow_sql_instance(self) -> None:
        """整轮结束后：若有实例命中慢 SQL，自动选中第一个并展开列表。

        放在整轮结束而不是每项完成时执行，避免巡检过程中反复抢走用户的选中行。
        """
        for row in range(self._db_model.rowCount()):
            if self._db_model.is_group_row(row):
                continue
            instance = self._db_model.instance_at(row)
            if instance is None:
                continue
            check = self._db_results.get(instance.name)
            if check is not None and check.slow_queries:
                self._db_table.selectRow(row)
                if self._slow_sql_collapsed:
                    self._toggle_slow_sql_panel()
                return
        self._refresh_slow_sql_panel()

    def _on_worker_failed(self, message: str) -> None:
        QMessageBox.critical(self, "巡检异常", f"巡检过程发生错误：{message}")
        self._http_report = None if self._phase == "http" else self._http_report
        self._db_report = None if self._phase == "db" else self._db_report
        self._finish_chain()

    # ================= 监控项增删改 =================
    def _add_target(self) -> None:
        dlg = TargetDialog(parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        new = dlg.collect()
        if not self._ensure_unique_name(new.name):
            QMessageBox.warning(
                self, "名称重复", f"已存在同名监控项「{new.name}」，请修改名称"
            )
            return
        targets = self._table_model.targets() + [new]
        self._table_model.set_targets(targets)
        self._persist_targets()

    def _edit_target(self) -> None:
        row = self._selected_row()
        if row is None:
            return
        self._edit_row(row)

    def _edit_row(self, row: int) -> None:
        target = self._table_model.target_at(row)
        idx = self._table_model.position_at(row)
        if target is None or idx < 0:
            return
        dlg = TargetDialog(existing=target, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        new = dlg.collect()
        if not self._ensure_unique_name(new.name, exclude_idx=idx):
            QMessageBox.warning(
                self, "名称重复", f"已存在同名监控项「{new.name}」，请修改名称"
            )
            return
        targets = self._table_model.targets()
        targets[idx] = new
        self._table_model.set_targets(targets)
        self._persist_targets()

    def _on_table_double_clicked(self, index) -> None:
        if self._running:
            return
        self._edit_row(index.row())

    def _delete_target(self) -> None:
        row = self._selected_row()
        if row is None:
            return
        target = self._table_model.target_at(row)
        idx = self._table_model.position_at(row)
        if target is None or idx < 0:
            return
        answer = QMessageBox.question(
            self,
            "删除确认",
            f"确定删除监控项「{target.name}」吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        targets = self._table_model.targets()
        del targets[idx]
        self._table_model.set_targets(targets)
        self._persist_targets()

    def _toggle_target(self) -> None:
        row = self._selected_row()
        if row is None:
            return
        idx = self._table_model.position_at(row)
        if idx < 0:
            return
        targets = self._table_model.targets()
        target = targets[idx]
        target.enabled = not target.enabled
        self._table_model.set_targets(targets)
        self._persist_targets()

    # ================= 数据库实例增删改 =================
    def _add_db_instance(self) -> None:
        if self._running:
            return
        dlg = DbInstanceDialog(
            parent=self, existing_others=self._db_model.instances()
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        new = dlg.collect()
        if not self._ensure_unique_instance_name(new.name):
            QMessageBox.warning(
                self, "名称重复", f"已存在同名实例「{new.name}」，请修改名称"
            )
            return
        instances = self._db_model.instances() + [new]
        self._db_model.set_instances(instances)
        self._persist_instances()

    def _edit_db_instance(self) -> None:
        row = self._selected_db_row()
        if row is None:
            return
        self._edit_db_row(row)

    def _on_db_table_double_clicked(self, index) -> None:
        if self._running:
            return
        self._edit_db_row(index.row())

    def _edit_db_row(self, row: int) -> None:
        instance = self._db_model.instance_at(row)
        idx = self._db_model.position_at(row)
        if instance is None or idx < 0:
            return
        instances = self._db_model.instances()
        others = [i for n, i in enumerate(instances) if n != idx]
        dlg = DbInstanceDialog(existing=instance, parent=self, existing_others=others)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        new = dlg.collect()
        if not self._ensure_unique_instance_name(new.name, exclude_idx=idx):
            QMessageBox.warning(
                self, "名称重复", f"已存在同名实例「{new.name}」，请修改名称"
            )
            return
        instances = self._db_model.instances()
        instances[idx] = new
        self._db_model.set_instances(instances)
        self._persist_instances()

    def _delete_db_instance(self) -> None:
        if self._running:
            return
        row = self._selected_db_row()
        if row is None:
            return
        instance = self._db_model.instance_at(row)
        idx = self._db_model.position_at(row)
        if instance is None or idx < 0:
            return
        answer = QMessageBox.question(
            self,
            "删除确认",
            f"确定删除数据库实例「{instance.name}」吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        instances = self._db_model.instances()
        del instances[idx]
        self._db_model.set_instances(instances)
        self._persist_instances()

    def _toggle_db_instance(self) -> None:
        if self._running:
            return
        row = self._selected_db_row()
        if row is None:
            return
        idx = self._db_model.position_at(row)
        if idx < 0:
            return
        instances = self._db_model.instances()
        instances[idx].enabled = not instances[idx].enabled
        self._db_model.set_instances(instances)
        self._persist_instances()

    def _ensure_unique_instance_name(
        self, name: str, exclude_idx: int | None = None
    ) -> bool:
        """检查 name 是否与其它实例重名（exclude_idx 用于编辑时排除自身）。"""
        for i, inst in enumerate(self._db_model.instances()):
            if i == exclude_idx:
                continue
            if inst.name == name:
                return False
        return True

    # ================= 历史报告 =================
    def reload_history(self) -> None:
        """扫描当前项目报告目录下的 *.html，按日期倒序刷新历史列表。

        报告只有 HTML 一种格式；文件名是「项目名_YYYY-MM-DD.html」
        （无项目名/旧数据退化为 YYYY-MM-DD.html），列表直接显示文件名（不含扩展名）。
        无法解析日期的文件忽略；一个日期只列一条，取舍规则见 `_pick_report_for_day`。
        项目化后只扫当前项目的子目录。
        """
        self._history_list.clear()
        reports_dir = Path(config.reports_dir())
        by_day: dict[datetime, list[Path]] = {}
        if reports_dir.is_dir():
            for p in reports_dir.glob("*.html"):
                day = report.report_date_of(p.name)
                if day is None:
                    continue  # 无法解析日期的文件忽略
                by_day.setdefault(day, []).append(p)
        entries = sorted(
            ((day, self._pick_report_for_day(day, paths)) for day, paths in by_day.items()),
            key=lambda e: e[0],
            reverse=True,
        )

        for _day, path in entries:
            item = QListWidgetItem(path.stem)   # 例如「海南日销品26版系统_2026-09-14」
            item.setData(Qt.ItemDataRole.UserRole, str(path))
            item.setToolTip(str(path))
            self._history_list.addItem(item)
        if not entries:
            placeholder = QListWidgetItem("暂无报告")
            placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
            self._history_list.addItem(placeholder)
        self._update_preview_action_state()

    def _pick_report_for_day(self, day: datetime, paths: list[Path]) -> Path:
        """同一天有多份报告时挑一份展示（正常情况下只有一份；paths 非空）。

        出现多份的现实原因：**项目改过名**——改名后同日重跑会生成新名字的文件，
        旧名字那份不会被覆盖。取舍规则（确定性，与 glob 顺序无关）：

        1. 文件名与「当前项目名_日期」完全一致的那份（本项目当前命名，最可信）；
        2. 带项目名的命名优先于纯日期的旧命名（旧命名是升级前/无项目时留下的）；
        3. 仍并列时按修改时间取最新（同日重跑写的必然最新），再并列则按文件名排序取第一份。
        """
        date_text = f"{day:%Y-%m-%d}"
        if self._project is not None:
            expected = f"{report.safe_name_component(self._project.name)}_{date_text}.html"
            for path in paths:
                if path.name == expected:
                    return path

        named = [path for path in paths if path.stem != date_text]
        candidates = named or paths

        def _mtime(path: Path) -> float:
            try:
                return path.stat().st_mtime
            except OSError:
                return 0.0

        return max(sorted(candidates), key=_mtime)

    def _history_path_of(self, item: QListWidgetItem | None) -> Path | None:
        """从列表项取报告路径；无数据（占位项）返回 None。"""
        if item is None:
            return None
        data = item.data(Qt.ItemDataRole.UserRole)
        return Path(data) if data else None

    def _selected_history_path(self) -> Path | None:
        """当前选中的历史报告路径；无选中或占位项返回 None。"""
        item = self._history_list.currentItem()
        if item is None or not (item.flags() & Qt.ItemFlag.ItemIsSelectable):
            return None
        return self._history_path_of(item)

    def _update_preview_action_state(self) -> None:
        """按是否选中有效历史报告刷新「预览」按钮可用性。"""
        self._preview_btn.setEnabled(self._selected_history_path() is not None)

    def _preview_history_report(self, item: QListWidgetItem) -> None:
        """双击历史项：应用内预览对应报告。"""
        path = self._history_path_of(item)
        if path is not None:
            self._show_preview(path)

    def _preview_selected_report(self) -> None:
        """「预览」按钮：预览当前选中的历史报告。"""
        path = self._selected_history_path()
        if path is None:
            self.statusBar().showMessage("请先在历史列表中选择一份报告")
            return
        self._show_preview(path)

    def _show_preview(self, path: Path) -> None:
        """打开/复用预览窗口展示报告；文件缺失时仅状态栏提示。"""
        if not path.exists():
            self.statusBar().showMessage(f"报告文件不存在：{path}")
            return
        if self._report_preview is None:
            self._report_preview = ReportPreviewDialog(path, parent=self)
            self._report_preview.open_requested.connect(self._open_external)
            self._report_preview.share_requested.connect(self._on_share_requested)
        else:
            self._report_preview.load(path)
        self._report_preview.show()
        self._report_preview.raise_()
        self._report_preview.activateWindow()

    def _open_external(self, path_str: str) -> None:
        """预览窗口请求：用系统默认程序打开报告。"""
        self._open_path(Path(path_str), "报告文件不存在")

    def _on_history_context_menu(self, pos) -> None:
        """历史列表右键菜单：预览 / 用系统程序打开 / 一键分享。"""
        path = self._history_path_of(self._history_list.itemAt(pos))
        if path is None:
            return
        menu = QMenu(self._history_list)
        preview_action = menu.addAction(icons.icon("eye"), "预览")
        open_action = menu.addAction(icons.icon("external-link"), "用系统程序打开")
        menu.addSeparator()
        feishu_action = menu.addAction(icons.icon("send"), "分享到飞书")
        wechat_action = menu.addAction(icons.icon("copy"), "复制分享文案（微信）")
        chosen = menu.exec(self._history_list.mapToGlobal(pos))
        if chosen == preview_action:
            self._show_preview(path)
        elif chosen == open_action:
            self._open_path(path, "报告文件不存在")
        elif chosen == feishu_action:
            self._share_to_feishu(path)
        elif chosen == wechat_action:
            self._share_to_wechat(path)

    # ================= 分享 =================
    def _on_share_requested(self, path_str: str) -> None:
        """预览窗口「一键分享」按钮：在鼠标位置弹出目标选择菜单。"""
        self._share_menu(Path(path_str), QCursor.pos())

    def _share_menu(self, path: Path, global_pos) -> None:
        """弹出分享目标菜单（飞书 / 微信）。"""
        menu = QMenu(self)
        feishu_action = menu.addAction(icons.icon("send"), "分享到飞书")
        wechat_action = menu.addAction(icons.icon("copy"), "复制分享文案（微信）")
        chosen = menu.exec(global_pos)
        if chosen == feishu_action:
            self._share_to_feishu(path)
        elif chosen == wechat_action:
            self._share_to_wechat(path)

    def _share_to_feishu(self, path: Path) -> None:
        """生成分享文案并发送到飞书机器人；未配置时先引导到分享设置。"""
        try:
            text = share.build_share_text(path)
        except share.ShareError as exc:
            QMessageBox.warning(self, "分享失败", str(exc))
            return

        webhook = config.load_share_config().get("feishu_webhook", "").strip()
        if not webhook:
            if not self._prompt_share_settings():
                self.statusBar().showMessage("尚未配置飞书机器人，已取消分享")
                return
            webhook = config.load_share_config().get("feishu_webhook", "").strip()
            if not webhook:
                self.statusBar().showMessage("尚未配置飞书机器人，已取消分享")
                return
        self._start_feishu_send(webhook, text)

    def _prompt_share_settings(self) -> bool:
        """打开分享设置对话框，返回是否已保存。"""
        dlg = ShareDialog(parent=self)
        return dlg.exec() == QDialog.DialogCode.Accepted

    def _start_feishu_send(self, webhook: str, text: str) -> None:
        """在后台线程中发送到飞书机器人，避免阻塞界面。"""
        if self._share_worker is not None and self._share_worker.isRunning():
            self.statusBar().showMessage("正在分享，请稍候…")
            return
        worker = FeishuShareWorker(webhook, text, parent=self)
        worker.succeeded.connect(self._on_share_succeeded)
        worker.failed.connect(self._on_share_failed)
        worker.finished.connect(self._on_share_worker_finished)
        self._share_worker = worker
        self.statusBar().showMessage("正在分享到飞书…")
        worker.start()

    def _on_share_succeeded(self) -> None:
        self.statusBar().showMessage("已分享到飞书群")

    def _on_share_failed(self, message: str) -> None:
        QMessageBox.warning(self, "分享失败", f"分享到飞书失败：{message}")

    def _on_share_worker_finished(self) -> None:
        """分享线程结束：释放线程对象（延迟到事件循环再真正销毁）。"""
        if self._share_worker is not None:
            self._share_worker.deleteLater()
            self._share_worker = None

    def _share_to_wechat(self, path: Path) -> None:
        """微信分享：把分享文案复制到剪贴板，由用户粘贴发送。"""
        try:
            text = share.build_share_text(path)
        except share.ShareError as exc:
            QMessageBox.warning(self, "分享失败", str(exc))
            return
        QApplication.clipboard().setText(text)
        self.statusBar().showMessage("分享文案已复制到剪贴板，可粘贴到微信发送")

    def _open_reports_dir(self) -> None:
        self._open_path(Path(config.reports_dir()), "报告目录不存在")

    def _open_path(self, path: Path, missing_msg: str) -> None:
        """用系统默认程序打开文件/目录；失败时在状态栏提示。"""
        if not path.exists():
            self.statusBar().showMessage(f"{missing_msg}：{path}")
            return
        try:
            _open_with_system(path)
        except OSError as exc:
            self.statusBar().showMessage(f"无法打开：{exc}")

    # ================= 关闭 =================
    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """窗口关闭时若巡检线程仍在运行，协作式停止并等待其安全退出。"""
        if self._worker is not None:
            self._worker.request_stop()
            # 停止是协作式的：引擎不再提交新任务，仅等已提交的单项请求
            # 自然结束（请求自带超时）。先限时等待，极端情况（如个别平台
            # DNS 阻塞）下继续等待，避免“线程运行中被销毁”导致崩溃。
            self._worker.wait(5000)
            if self._worker.isRunning():
                self._worker.wait()
            self._worker.deleteLater()
            self._worker = None
        if self._db_worker is not None:
            # 数据库单项连接自带超时，同样先限时等待再兜底等待
            self._db_worker.request_stop()
            self._db_worker.wait(5000)
            if self._db_worker.isRunning():
                self._db_worker.wait()
            self._db_worker.deleteLater()
            self._db_worker = None
        # 分享线程无法中断（单次 HTTP 请求自带超时），等待其自然结束
        if self._share_worker is not None:
            self._share_worker.wait()
            self._share_worker = None
        event.accept()
