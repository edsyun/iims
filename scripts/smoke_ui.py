"""IIMS UI 离屏冒烟测试（不入 pytest 集合，跑完即删）。

覆盖：窗口构造、表格行数、历史列表加载（仅 HTML，忽略 .md）、非法 URL 校验拒绝、
mock engine 的整轮巡检落盘 MD+HTML（真实 QThread 跨线程信号）、
巡检后不自动弹出预览、预览入口（按钮/双击/占位项/缺失文件）、
分享（微信复制剪贴板 / 飞书后台发送 / 失败提示 / 未配置兜底）、
数据库巡检（页签/表格建模/对话框校验/链式巡检与合并报告/停止联动）、
项目化（选项目 → 报告落 <reports>/<slug>/ → 报告带项目名 → 历史按项目）、
登录门槛（设密 / 校验 / 删除 auth.json 即重置）、
数据存储目录（配置 → <root>/config、报告 → <root>/reports，并按系统初始化 3 个项目）、
项目配置包（加密导出、干净目录导入、重复导入走合并、界面入口存在）、
版本号展示（页头 / 状态栏 / 帮助菜单 / 报告页脚 / 首次启动对话框 / 关于对话框）。

前 11 步走旧布局（不传项目、报告落报告根目录），第 12 步起走项目目录、第 14 步起换存储根目录、
第 15 步再换一次目录验证配置包搬运——四条路径都要保持可用。
"""

import os
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit

import iims.core.config as config
import iims.core.db_checkers as db_checkers_mod
import iims.core.db_config as db_config
import iims.core.engine as engine
import iims.core.report as report_module
from iims.core.db_models import (
    DbCheck,
    DbInstance,
    DbInspectionReport,
    SlowSqlEntry,
)
from iims.core.models import InspectionReport, Target, TargetCheck
from iims.ui.db_instance_dialog import DbInstanceDialog
from iims.ui.main_window import MainWindow
from iims.ui.target_dialog import TargetDialog


def main():
    # —— 临时目录隔离真实 ~/Library 配置 ——
    tmp_root = Path(tempfile.mkdtemp(prefix="iims_smoke_"))
    data_dir = tmp_root / "data"
    reports_dir = tmp_root / "reports"

    config.DATA_DIR = data_dir
    config.REPORTS_DIR = reports_dir
    # report.write_html_report 默认目录来自 report 模块导入期的绑定，一并重定向
    report_module.REPORTS_DIR = reports_dir
    # db_config 按 DATA_DIR 现值计算路径，同样重定向以免读写真实用户配置
    db_config.DATA_DIR = data_dir

    app = QApplication.instance() or QApplication([])

    # 拦截消息框，避免离屏下模态阻塞
    info_calls, warn_calls = [], []

    def fake_info(*a, **k):
        info_calls.append(a)

    def fake_warn(*a, **k):
        warn_calls.append(a)

    import iims.ui.main_window as mw_mod
    import iims.ui.target_dialog as td_mod
    import iims.ui.db_instance_dialog as did_mod
    mw_mod.QMessageBox.information = staticmethod(fake_info)
    mw_mod.QMessageBox.warning = staticmethod(fake_warn)
    mw_mod.QMessageBox.critical = staticmethod(fake_warn)
    td_mod.QMessageBox.warning = staticmethod(fake_warn)
    did_mod.QMessageBox.warning = staticmethod(fake_warn)

    t1 = Target(name="门户系统-门户站点", url="https://portal.example.com",
                expected_status=None, timeout_seconds=5.0, enabled=True, note="主站")
    t2 = Target(name="接口平台-健康检查", url="https://api.example.com/health",
                expected_status=200, timeout_seconds=3.0, enabled=True, note="")
    config.save_targets([t1, t2])

    # —— 1) 窗口构造（报告目录为空 → 占位“暂无报告”）——
    # 不传 project：走旧布局（未设活动项目），标题为「未选择项目」后缀
    win = MainWindow()
    assert win.windowTitle() == "智能巡检系统 - 未选择项目"
    # —— 版本号展示（v0.5）：页头副标题 + 状态栏常驻 + 帮助菜单 ——
    from iims import version_string
    assert f"v{version_string()}" in win._subtitle.text(), win._subtitle.text()
    assert win._version_label.text() == f"IIMS v{version_string()}"
    assert "帮助" in [a.text() for a in win.menuBar().actions()], "应有帮助菜单（关于）"
    # 按系统分组：2 个分组行 + 2 个目标行
    assert win._table_model.rowCount() == 4, "表格行数应为 4（2 分组 + 2 目标）"
    assert win._table_model.is_group_row(0) and win._table_model.is_group_row(2), \
        "分组行应位于每个系统之前"
    # 空闲时进度条应隐藏，避免常驻动画
    assert win._progress.isHidden(), "空闲状态进度条应隐藏（无动画）"
    placeholder = [win._history_list.item(i).text()
                   for i in range(win._history_list.count())]
    assert placeholder == ["暂无报告"], f"空目录应显示占位，实际 {placeholder}"
    print("[1] 窗口构造/表格行数/空历史占位 OK")

    # —— 2) 历史列表加载：只认 HTML 报告 ——
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "2025-01-01.html").write_text(
        "<h1>旧报告</h1>", encoding="utf-8"
    )
    (reports_dir / "2025-01-02.md").write_text("# 旧 Markdown", encoding="utf-8")
    (reports_dir / "not-a-date.html").write_text("x", encoding="utf-8")  # 应被忽略
    win.reload_history()
    texts = [win._history_list.item(i).text()
             for i in range(win._history_list.count())]
    assert texts == ["2025-01-01"], f"历史应只列 HTML 报告，实际 {texts}"
    item = win._history_list.item(0)
    assert item.data(Qt.ItemDataRole.UserRole) == str(reports_dir / "2025-01-01.html")
    print("[2] 历史列表 reload_history（仅 HTML，忽略 .md 与非法日期）OK")

    # —— 3) TargetDialog：非法 URL 校验拒绝 ——
    dlg = TargetDialog()
    dlg._name_edit.setText("坏站")
    dlg._url_edit.setText("ftp://plain-ftp.example.com")
    dlg._use_default_check.setChecked(True)
    dlg._timeout_spin.setValue(5.0)
    dlg.accept()
    assert warn_calls and dlg.result() != QDialog.DialogCode.Accepted, "非法 URL 应被拒绝"
    # http:// 已放宽为合法（内网目标常用），https:// 亦合法
    dlg._url_edit.setText("https://good.example.com")
    dlg.accept()
    assert dlg.result() == QDialog.DialogCode.Accepted, "合法 URL 应可保存"
    assert dlg.collect().name == "坏站"
    print("[3] TargetDialog 非法/合法校验 OK")

    # —— 4) 无启用目标提示 ——
    win._table_model.set_targets([Target(name=t.name, url=t.url, enabled=False)
                                  for t in (t1, t2)])
    win._start_inspection()
    assert info_calls and not win._running, "无启用目标应提示且不启动"
    print("[4] 无启用目标提示 OK")
    # 恢复启用目标
    win._table_model.set_targets([t1, t2])

    # —— 5) mock engine 整轮巡检：真实 InspectionWorker(QThread) + 跨线程信号 ——
    started = datetime.now().astimezone()
    ok_check = TargetCheck(target=t1, verdict="ok", warning=False,
                           http_status=200, elapsed_ms=88.0, dns_ok=True,
                           cert_not_after="2027-06-01 00:00", cert_days_left=260.0)
    fail_check = TargetCheck(target=t2, verdict="fail", warning=False,
                             http_status=503, elapsed_ms=12.0, dns_ok=True,
                             messages=["状态码不符合预期：实际 503，预期 200"])

    def fake_run_inspection(targets, concurrency=8, should_stop=None, on_progress=None):
        total = sum(1 for t in targets if t.enabled)
        rep = InspectionReport(started_at=started, stopped=False)
        for ch in [ok_check, fail_check]:
            rep.checks.append(ch)
            if on_progress is not None:
                on_progress(len(rep.checks), total, ch)
            if should_stop is not None and should_stop():
                rep.stopped = True
                break
        rep.finished_at = datetime.now().astimezone()
        return rep

    engine.run_inspection = fake_run_inspection

    win._start_inspection()
    assert win._running and not win._start_btn.isEnabled(), "运行中开始按钮应禁用"
    assert win._stop_btn.isEnabled(), "运行中停止按钮应可用"
    # 巡检中显示确定进度条（0..total），而非不确定动画
    assert not win._progress.isHidden() and win._progress.maximum() == 2, \
        "巡检中应显示确定进度条"

    # 驱动事件循环直至 finished 信号处理完成（worker 被置 None）
    for _ in range(400):
        app.processEvents()
        if win._worker is None:
            break
        time.sleep(0.01)
    assert win._worker is None, "巡检应已完成并清理 worker"

    # 历史列表条目文本为日期（YYYY-MM-DD，不带后缀），见 reload_history
    today_date = f"{started:%Y-%m-%d}"
    html_written = reports_dir / f"{today_date}.html"
    assert not (reports_dir / f"{today_date}.md").exists(), "不应再产出 Markdown 报告"
    assert html_written.exists(), f"HTML 报告应写入 {html_written}"
    html_text = html_written.read_text(encoding="utf-8")
    assert html_text.startswith("<!DOCTYPE html>")
    assert "IIMS 智能巡检系统报告" in html_text
    assert f"· IIMS v{version_string()}</footer>" in html_text, "报告页脚应带版本号"

    # 表格出现结果行：门户=正常 / API=异常（分组行占 0、2，目标行在 1、3）
    get = lambda r, c: win._table_model.data(win._table_model.index(r, c))  # noqa: E731
    assert win._table_model.is_group_row(0) and win._table_model.is_group_row(2)
    assert get(1, 3) == "正常" and get(3, 3) == "异常", "表格应出现逐项巡检结果"
    assert get(1, 4) == "200" and get(3, 4) == "503"
    # 分组行文本应含系统名与正常/异常统计
    assert "门户系统" in get(0, 0) and "接口平台" in get(2, 0), "分组行应显示系统名"

    texts = [win._history_list.item(i).text()
             for i in range(win._history_list.count())]
    assert today_date in texts, f"历史应含今日报告，实际 {texts}"
    # 历史按日期倒序：今日应排在最前
    assert texts[0] == today_date, f"历史应倒序排列，实际 {texts}"
    assert win._start_btn.isEnabled() and not win._stop_btn.isEnabled(), "结束后按钮态应恢复"
    # 巡检完成后进度条重新隐藏，不再保留动画
    assert win._progress.isHidden(), "巡检完成后进度条应隐藏（无动画）"
    assert "正常 1 异常 1" in win._last_run_label.text(), win._last_run_label.text()
    assert "报告已写入" in win.statusBar().currentMessage(), win.statusBar().currentMessage()
    # 巡检结束后不自动弹出预览窗口（也不新建预览实例）：报告只在历史列表中体现
    assert win._report_preview is None, "巡检完成后不应自动弹出预览窗口"
    print("[5] mock 整轮巡检 → HTML 落盘/历史/按钮态/状态栏/不自动预览 OK")

    # —— 6) 预览入口：选中态刷新按钮 + 双击预览 + 缺失文件兜底 ——
    win._history_list.setCurrentRow(0)  # 选中今日报告
    assert win._preview_btn.isEnabled(), "选中有效报告后「预览」按钮应可用"
    win._preview_btn.click()
    assert win._report_preview is not None, "点击「预览」应新建预览窗口"
    assert win._report_preview.path() == html_written
    assert "IIMS 智能巡检系统报告" in win._report_preview.plain_text()

    # 双击历史项触发预览（复用同一实例）
    same = win._report_preview
    win._preview_history_report(win._history_list.item(0))
    assert win._report_preview is same, "重复预览应复用同一窗口实例"

    # 空目录占位项：不可选中 → 按钮禁用、预览按钮点击仅状态栏提示
    empty_dir = tmp_root / "empty_reports"
    empty_dir.mkdir(parents=True, exist_ok=True)
    saved_reports_dir = config.REPORTS_DIR
    config.REPORTS_DIR = empty_dir
    win.reload_history()
    assert win._history_list.count() == 1
    assert win._history_list.item(0).text() == "暂无报告"
    assert not win._preview_btn.isEnabled(), "无有效报告时「预览」按钮应禁用"
    win._preview_selected_report()
    assert "请先在历史列表中选择" in win.statusBar().currentMessage()
    config.REPORTS_DIR = saved_reports_dir
    win.reload_history()

    # 缺失文件：仅状态栏提示，不新建预览窗口
    win._report_preview = None
    win._show_preview(reports_dir / "2099-01-01.html")
    assert win._report_preview is None, "缺失文件不应新建预览窗口"
    assert "报告文件不存在" in win.statusBar().currentMessage()
    print("[6] 预览入口/选中态/双击复用/缺失文件兜底 OK")

    # —— 7) 分享：微信剪贴板 + 飞书后台发送（mock 网络）+ 失败/未配置兜底 ——
    import iims.core.share as share_mod

    # 微信：把分享文案复制到剪贴板
    win._share_to_wechat(html_written)
    clip = QApplication.clipboard().text()
    assert "IIMS 智能巡检系统报告" in clip, "微信分享应把文案复制到剪贴板"
    assert "已复制到剪贴板" in win.statusBar().currentMessage()

    # 飞书：配置 webhook + mock 发送成功（真实 FeishuShareWorker(QThread) 跑一轮）
    config.save_share_config(
        {"feishu_webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/fake"}
    )
    sent = []
    share_mod.send_feishu_webhook = lambda url, text, **k: sent.append((url, text))
    win._share_to_feishu(html_written)
    for _ in range(400):
        app.processEvents()
        if win._share_worker is None:
            break
        time.sleep(0.01)
    assert win._share_worker is None, "分享线程应结束并清理"
    assert sent and sent[0][0].endswith("/fake"), "应把文案 POST 到配置的 webhook"
    assert "IIMS 智能巡检系统报告" in sent[0][1]
    assert "已分享到飞书群" in win.statusBar().currentMessage()

    # 飞书发送失败：mock 抛 ShareError → 弹窗提示（消息框已被拦截）
    def boom_share(url, text, **k):
        raise share_mod.ShareError("网络请求失败：模拟")

    share_mod.send_feishu_webhook = boom_share
    warn_before = len(warn_calls)
    win._share_to_feishu(html_written)
    for _ in range(400):
        app.processEvents()
        if win._share_worker is None:
            break
        time.sleep(0.01)
    assert len(warn_calls) > warn_before, "分享失败应弹提示"

    # 未配置 webhook：引导设置（模拟用户取消）→ 状态栏提示且不发请求
    config.save_share_config({"feishu_webhook": ""})
    win._prompt_share_settings = lambda: False
    win._share_to_feishu(html_written)
    assert "尚未配置飞书机器人" in win.statusBar().currentMessage()
    print("[7] 分享（微信剪贴板/飞书后台发送/失败提示/未配置兜底）OK")

    # —— 8) 页签结构：HTTPS / 数据库 两个页签 ——
    assert win._tabs.count() == 2, "中央区域应为两个页签"
    tabs = [win._tabs.tabText(i) for i in range(win._tabs.count())]
    assert tabs == ["HTTPS 巡检", "数据库巡检"], f"页签文案不符：{tabs}"
    win._tabs.setCurrentIndex(1)
    assert win._tabs.currentIndex() == 1, "应可切换到数据库页签"
    assert win._db_table.model() is win._db_model
    win._tabs.setCurrentIndex(0)
    # 密码不进入表格显示文本（安全要求）
    assert win._db_model.columnCount() == 8, "数据库表格应为 8 列（不含密码列）"
    print("[8] 页签结构（HTTPS / 数据库，不含密码列）OK")

    # —— 9) 实例对话框：类型联动默认端口 / Redis 禁用库名 / 密码框回显 / 校验 ——
    dlg_db = DbInstanceDialog()
    dlg_db._name_edit.setText("数据库系统-MySQL 主库")
    dlg_db._host_edit.setText("db.example.com")
    assert dlg_db._port_spin.value() == 3306, "默认类型 MySQL 端口应为 3306"
    dlg_db._kind_combo.setCurrentText("Redis")
    assert dlg_db._port_spin.value() == 6379, "切换 Redis 应自动填 6379"
    assert dlg_db._database_edit.isEnabled() is False, "Redis 应禁用库名"
    dlg_db._kind_combo.setCurrentText("Doris")
    assert dlg_db._port_spin.value() == 9030, "切换 Doris 应自动填 9030"
    assert dlg_db._database_edit.isEnabled() is True, "Doris 应启用库名"
    assert dlg_db._password_edit.echoMode() == QLineEdit.EchoMode.Password
    dlg_db.accept()
    assert dlg_db.result() == QDialog.DialogCode.Accepted, "合法实例应可保存"
    assert dlg_db.collect().kind == "doris"
    # 非法类型（下拉允许手工输入）应被校验拒绝
    dlg_bad = DbInstanceDialog()
    dlg_bad._name_edit.setText("坏实例")
    dlg_bad._kind_combo.setCurrentText("PostgreSQL")
    dlg_bad._host_edit.setText("db.example.com")
    warn_before = len(warn_calls)
    dlg_bad.accept()
    assert len(warn_calls) > warn_before and dlg_bad.result() != QDialog.DialogCode.Accepted, \
        "非法类型应被拒绝"
    print("[9] DbInstanceDialog（端口联动/Redis 禁用库名/密码回显/校验）OK")

    # —— 10) 链式巡检（HTTP → 数据库）→ 一份合并报告 ——
    inst_ok = DbInstance(name="数据库系统-MySQL 主库", kind="mysql",
                         host="db.example.com", port=3306, username="admin")
    inst_warn = DbInstance(name="数据库系统-Redis 缓存", kind="redis",
                           host="cache.example.com", port=6379)
    win._db_model.set_instances([inst_ok, inst_warn])
    db_config.save_instances([inst_ok, inst_warn])
    assert db_config.load_instances()[0].name == "数据库系统-MySQL 主库", \
        "实例配置应落盘并可回读"

    started_db = datetime.now().astimezone()

    def fake_check_db(instance, _now=None):
        if instance.kind == "redis":
            return DbCheck(instance=instance, verdict="ok", elapsed_ms=4.0,
                           version="7.2.4", metrics={"内存": "512 MB / 2 GB"},
                           warnings=["内存使用率已达 85%，接近上限"])
        slow = [
            SlowSqlEntry(sql_template="SELECT * FROM orders WHERE status = ?",
                         schema="appdb", count=12, avg_ms=2000.0, max_ms=4200.0,
                         rows_examined=120000, rows_sent=3,
                         first_seen=datetime(2026, 9, 1, 8, 30)),
            SlowSqlEntry(sql_template="SELECT id FROM users WHERE name LIKE ?",
                         schema="appdb", count=40, avg_ms=1200.5, max_ms=2500.0,
                         rows_examined=8000, rows_sent=40),
        ]
        return DbCheck(instance=instance, verdict="ok", elapsed_ms=9.0,
                       version="8.0.35",
                       metrics={"连接": "42/100", "慢SQL": "2 条（最慢 4.2s）"},
                       warnings=["存在 2 条慢 SQL，最慢 4.2s"],
                       slow_queries=slow)

    def fake_run_db(instances, concurrency=4, should_stop=None, on_progress=None):
        rep = DbInspectionReport(started_at=started_db, stopped=False)
        enabled = [i for i in instances if i.enabled]
        for inst in enabled:
            chk = fake_check_db(inst)
            rep.checks.append(chk)
            if on_progress is not None:
                on_progress(len(rep.checks), len(enabled), chk)
            if should_stop is not None and should_stop():
                rep.stopped = True
                break
        rep.finished_at = datetime.now().astimezone()
        return rep

    # 先留存真实实现，结束后恢复（否则后续收尾/关闭会走到 mock）
    real_check_db = db_checkers_mod.check_db_instance
    real_run_inspection = engine.run_inspection
    db_checkers_mod.check_db_instance = fake_check_db
    engine.run_inspection = fake_run_inspection

    win._start_inspection()
    assert win._running, "链式巡检应进入运行态"
    # 进度条范围为两阶段总量（2 个 HTTP 目标 + 2 个数据库实例）
    assert win._progress.maximum() == 4, f"进度条总量应为 4，实际 {win._progress.maximum()}"
    for _ in range(400):
        app.processEvents()
        if win._db_worker is None and win._worker is None:
            break
        time.sleep(0.01)
    assert win._worker is None and win._db_worker is None, "两个阶段的工作线程都应清理"

    # 合并报告：含 HTTP 总览与「数据库巡检」分区（报告只有 HTML）
    html_text = html_written.read_text(encoding="utf-8")
    assert "数据库巡检" in html_text, "报告应含「数据库巡检」分区"
    assert "数据库系统" in html_text, "报告应含数据库实例所在系统"
    assert "内存使用率" in html_text, "报告应含容量预警说明"
    # V2 健康评分的一句话总结统计**全部板块**目标（2 HTTP + 2 数据库 = 4）；
    # 旧 V1 的「共 N 个目标」页脚已随 V2 报告改版撤掉（report.py「不再写共 N 个目标」
    # 口径注释），冒烟断言随行更新——这不是口径回退，是脚本钉了过时文案（2026-11-19）。
    assert "共检查 4 个目标" in html_text, "总览一句话总结应统计全部板块目标（HTTP + DB）"

    # 数据库表格出现结果（分组行 0 + 实例行 1、2）
    get_db = lambda r, c: win._db_model.data(win._db_model.index(r, c))  # noqa: E731
    assert win._db_model.is_group_row(0)
    assert get_db(1, 4) == "正常" and get_db(2, 4) == "正常"
    assert "连接" in get_db(1, 6) and "内存" in get_db(2, 6)
    assert get_db(1, 1) == "MySQL" and get_db(2, 1) == "Redis"
    assert "数据库 正常 2 异常 0" in win._last_run_label.text(), win._last_run_label.text()
    print("[10] 链式巡检（HTTP → 数据库）→ 合并报告/表格结果/状态栏 OK")

    # —— 10b) 慢 SQL TopN：表格悬浮提示 + 报告分区 ——
    assert "<h3>慢 SQL TopN</h3>" in html_text, "报告应含慢 SQL TopN 分区"
    for header in ("<th>SQL 模板</th>", "<th>库</th>", "<th>执行次数</th>",
                   "<th>平均耗时</th>", "<th>最大耗时</th>", "<th>扫描 / 返回</th>",
                   "<th>首次 → 最近</th>", "<th>趋势</th>"):
        assert header in html_text, f"慢 SQL 表头应含 {header}"
    assert "SELECT * FROM orders WHERE status = ?" in html_text
    assert "09-01 08:30 → -" in html_text, "「首次 → 最近」应合并渲染且到分钟"
    tip = win._db_model.data(
        win._db_model.index(1, 6), Qt.ItemDataRole.ToolTipRole
    )
    assert tip and "慢 SQL TopN" in tip, "关键指标列应提供慢 SQL 明细提示"
    assert "SELECT * FROM orders" in tip
    # 无慢 SQL 的实例不产生提示
    assert win._db_model.data(
        win._db_model.index(2, 6), Qt.ItemDataRole.ToolTipRole
    ) is None
    print("[10b] 慢 SQL TopN（悬浮提示 + 报告分区）OK")

    # —— 10c) Doris 慢 SQL：审计日志口径（无平均耗时/返回行数）贯通到报告 ——
    doris_inst = DbInstance(name="新零售平台26版系统-分析库", kind="doris",
                            host="doris.example.com", port=9030)
    win._db_model.set_instances([doris_inst])
    db_config.save_instances([doris_inst])

    def fake_check_doris_only(instance, _now=None):
        return DbCheck(
            instance=instance, verdict="ok", elapsed_ms=30.0, version="5.1.0",
            metrics={"FE 节点": "3/3", "BE 节点": "3/3",
                     "剩余磁盘": "9.0 GB（最紧张 / 3 台 BE）",
                     "磁盘使用率": "91%（单盘最高）",
                     "BE 内存": "8.0 GB", "CPU 核心": "16",
                     "慢SQL": "1 条（最慢 5.2s · 近 7 天）"},
            warnings=["存在 1 条慢 SQL，最慢 5.2s，单次最多扫描 980000 行"],
            slow_queries=[SlowSqlEntry(
                sql_template="SELECT * FROM dws_orders WHERE dt = ?",
                schema="dws", count=7, max_ms=5200.0, rows_examined=980000,
                first_seen=datetime(2026, 9, 12, 8, 0),
                last_seen=datetime(2026, 9, 13, 9, 30),
                sources={"类型": "Doris", "来源": "__internal_schema.audit_log"},
            )],
        )

    db_checkers_mod.check_db_instance = fake_check_doris_only
    try:
        win._start_inspection()
        assert win._running, "Doris 单实例也应可启动巡检"
        for _ in range(400):
            app.processEvents()
            if win._db_worker is None and win._worker is None:
                break
            time.sleep(0.01)
        assert win._worker is None and win._db_worker is None, "工作线程应清理"
    finally:
        db_checkers_mod.check_db_instance = real_check_db

    doris_html = html_written.read_text(encoding="utf-8")
    # Doris 不提供的指标（平均耗时 / 返回行数）渲染为「-」，绝不能是 0
    assert "SELECT * FROM dws_orders WHERE dt = ?" in doris_html
    assert "<td>980000 / -</td>" in doris_html, "扫描行数可得、返回行数不可得"
    assert "<td>09-12 08:00 → 09-13 09:30</td>" in doris_html
    assert "<td>-</td><td>5.2s</td>" in doris_html, \
        "Doris 无平均耗时 → 「-」（不可得绝不用 0 冒充），其后紧邻的最大耗时是 5.2s"
    doris_row = win._db_model.find_row("新零售平台26版系统-分析库")
    assert doris_row > 0, "Doris 实例应出现在表格中"
    get_doris_metrics = win._db_model.data(win._db_model.index(doris_row, 6))
    tip_doris = win._db_model.data(
        win._db_model.index(doris_row, 6), Qt.ItemDataRole.ToolTipRole
    )
    assert tip_doris and "来源 Doris" in tip_doris, "提示应标注数据源"
    # 无平均耗时时不得出现「0ms 均」
    assert "0ms 均" not in tip_doris
    # 资源指标进入关键指标列，且报告带口径说明
    assert "剩余磁盘" in get_doris_metrics, get_doris_metrics
    assert "CPU 核心" in get_doris_metrics
    assert "SHOW BACKENDS" in doris_html, "报告应说明资源指标来自数据库自带口径"
    assert "非整机" in doris_html
    print("[10c] Doris 慢 SQL + 资源指标（磁盘/内存/CPU → 报告/提示）OK")

    # —— 10d) 「慢 SQL Top10」面板：列表展示 / 折叠 / 无慢 SQL 提示 / 最多 10 条 ——
    assert win._slow_sql_model.columnCount() == 9
    headers = [win._slow_sql_model.headerData(i, Qt.Orientation.Horizontal)
               for i in range(9)]
    assert headers[0] == "SQL 模板" and headers[3] == "平均耗时"
    assert headers[8] == "最近出现"

    # 整轮结束后应自动选中命中有慢 SQL 的实例并装载列表
    assert win._slow_sql_model.rowCount() == 1, \
        f"应装载 Doris 实例的 1 条慢 SQL，实际 {win._slow_sql_model.rowCount()}"
    assert "分析库" in win._slow_sql_title.text(), win._slow_sql_title.text()
    assert "共 1 条" in win._slow_sql_hint.text(), win._slow_sql_hint.text()
    cell = lambda c: win._slow_sql_model.data(win._slow_sql_model.index(0, c))  # noqa: E731
    assert cell(0) == "SELECT * FROM dws_orders WHERE dt = ?"
    assert cell(1) == "dws" and cell(2) == "7"
    assert cell(3) == "-" and cell(4) == "5.2s"   # Doris 无平均耗时
    assert cell(7) == "2026-09-12 08:00" and cell(8) == "2026-09-13 09:30"

    # 折叠/展开
    win._toggle_slow_sql_panel()
    assert win._slow_sql_collapsed is True
    assert win._slow_sql_table.isHidden(), "折叠后应隐藏列表"
    assert win._slow_sql_toggle_btn.text() == "展开"
    win._toggle_slow_sql_panel()
    assert win._slow_sql_collapsed is False and not win._slow_sql_table.isHidden()

    # 无慢 SQL 的实例：列表清空并给出提示
    mysql_inst = DbInstance(name="海南日销品26版系统-订单库", kind="mysql",
                            host="db.example.com", port=3306)
    win._db_model.set_instances([mysql_inst])
    win._db_results = {"海南日销品26版系统-订单库": DbCheck(
        instance=mysql_inst, verdict="ok", metrics={"慢SQL": "无"})}
    win._db_table.selectRow(win._db_model.find_row("海南日销品26版系统-订单库"))
    assert win._slow_sql_model.rowCount() == 0
    assert "未发现慢 SQL" in win._slow_sql_hint.text(), win._slow_sql_hint.text()

    # 最多列出 10 条：给 12 条明细也只展示 10 条（采集侧已截断，界面不再二次截断）
    ten = [
        SlowSqlEntry(sql_template=f"SELECT * FROM big_table WHERE id = ? /* {i} */",
                     schema="appdb", count=i, avg_ms=3000.0 - i * 100,
                     max_ms=5000.0, rows_examined=1000 * i, rows_sent=i)
        for i in range(1, 11)
    ]
    win._db_results["海南日销品26版系统-订单库"] = DbCheck(
        instance=mysql_inst, verdict="ok",
        metrics={"慢SQL": "12 条（最慢 5s）"}, slow_queries=ten)
    win._db_table.clearSelection()
    win._db_table.selectRow(win._db_model.find_row("海南日销品26版系统-订单库"))
    assert win._slow_sql_model.rowCount() == 10, \
        f"应列出 10 条，实际 {win._slow_sql_model.rowCount()}"
    assert "共 12 条，已列出最慢 10 条" in win._slow_sql_hint.text(), \
        win._slow_sql_hint.text()
    assert win._slow_sql_model.data(
        win._slow_sql_model.index(0, 0)
    ).endswith("/* 1 */"), "应保持采集侧的排序（最慢在前）"
    print("[10d] 慢 SQL Top10 面板（列表/折叠/无慢SQL提示/最多10条）OK")

    # —— 11) 停止联动：两个阶段的工作线程都收到停止请求 ——
    win._start_inspection()
    assert win._running
    win._stop_inspection()
    assert win._stop_btn.isEnabled() is False, "请求停止后停止按钮应禁用"
    assert win._db_worker is not None or win._worker is not None
    for _ in range(400):
        app.processEvents()
        if win._db_worker is None and win._worker is None:
            break
        time.sleep(0.01)
    assert win._worker is None and win._db_worker is None, "停止后线程应结束并清理"
    assert "已停止，未生成报告" in win.statusBar().currentMessage(), \
        win.statusBar().currentMessage()
    assert not win._running, "停止后应退出运行态"
    assert win._start_btn.isEnabled() and win._db_add_btn.isEnabled(), "停止后按钮态应恢复"
    print("[11] 停止联动（同时向两个线程发停止请求 → 不落盘报告）OK")

    # —— 12) 项目化：选项目 → 巡检 → 报告落在 <REPORTS_DIR>/<slug>/ ——
    import iims.core.projects as projects_mod
    from iims.ui.project_picker import ProjectPickerDialog

    project = projects_mod.create_project("冒烟项目", slug="p-smoke")
    config.write_json_atomic(
        projects_mod.project_dir(project.slug) / "targets.json",
        [t1.to_dict(), t2.to_dict()],
    )
    pwin = MainWindow(project=project)
    assert config.ACTIVE_PROJECT == "p-smoke"
    assert pwin.windowTitle() == "智能巡检系统 - 冒烟项目"
    assert pwin._project_label.text() == "当前项目：冒烟项目"
    assert "冒烟项目" in pwin._history_title.text()
    assert pwin._table_model.rowCount() == 4, "项目目标应按系统分组展示"
    # 项目报告目录初始为空 → 占位
    assert [pwin._history_list.item(i).text()
            for i in range(pwin._history_list.count())] == ["暂无报告"]
    # 项目选择器能列出并预选
    picker = ProjectPickerDialog(preselect=project.slug)
    assert picker.selected_slug() == project.slug
    picker.close()

    pwin._start_inspection()
    for _ in range(600):
        app.processEvents()
        if not pwin._running:
            break
        time.sleep(0.01)
    assert not pwin._running, "项目巡检应结束"
    project_reports = projects_mod.project_reports_dir(project.slug)
    written = sorted(project_reports.glob("*.html"))
    assert len(written) == 1, f"报告应落在项目目录，实际 {written}"
    assert written[0].name.startswith("冒烟项目_"), \
        f"报告文件名应为「项目名_日期」，实际 {written[0].name}"
    assert "冒烟项目" in written[0].read_text(encoding="utf-8"), \
        "报告内容应标注项目名"
    history = [pwin._history_list.item(i).text()
               for i in range(pwin._history_list.count())]
    assert history == [written[0].stem], f"历史列表应显示项目名_日期，实际 {history}"
    print("[12] 项目化（选项目/报告名「项目名_日期」/报告带项目名/历史按项目）OK")

    # —— 13) 登录门槛：core 行为 + 对话框（不触发 main.py 的模态装配）——
    import iims.core.auth as auth_mod
    from iims.ui.login_dialog import LoginDialog

    auth_mod.set_password("smoke-pass")
    assert auth_mod.is_enabled() is True
    assert auth_mod.verify_password("smoke-pass") is True
    assert auth_mod.verify_password("wrong") is False
    login = LoginDialog()
    login._password_edit.setText("smoke-pass")
    login.try_login()
    assert login.result() == QDialog.DialogCode.Accepted, "正确密码应通过登录"
    login.close()
    # 删除 auth.json 即重置（与文档承诺一致）
    auth_mod.clear_password()
    assert auth_mod.is_enabled() is False
    print("[13] 登录门槛（设密/校验/删除即重置）OK")

    # —— 14) 数据存储目录：切到自定义根目录 → 配置与报告都在那里 ——
    import iims.core.projects as projects_mod2
    import iims.core.storage as storage_mod

    custom_root = tmp_root / "自定义存储"
    config.set_active_project(None)
    storage_mod.apply(storage_mod.custom_layout(custom_root))
    assert config.DATA_DIR == custom_root / "config"
    assert config.REPORTS_DIR == custom_root / "reports"
    # 新位置是空的 → 初始化会按系统建 3 个项目（8 / 19 / 19）
    init = projects_mod2.initialize_projects()
    assert [p.name for p in init.created] == [
        "海南日销品26版系统", "新零售平台26版系统", "新零售平台26版系统市内店",
    ], [p.name for p in init.created]
    assert [projects_mod2.count_project_items(p.slug)[0] for p in init.created] == [8, 19, 19]

    swin = MainWindow(project=init.created[0])
    assert "海南日销品26版系统" in swin.windowTitle()
    assert swin._table_model.rowCount() == 9, "1 个分组行 + 8 个目标行"
    swin._start_inspection()
    for _ in range(600):
        app.processEvents()
        if not swin._running:
            break
        time.sleep(0.01)
    assert not swin._running, "自定义存储目录下的巡检应结束"
    custom_reports = sorted((custom_root / "reports" / init.created[0].slug).glob("*.html"))
    assert len(custom_reports) == 1, f"报告应落在自定义存储目录，实际 {custom_reports}"
    assert custom_reports[0].name.startswith(f"{init.created[0].name}_"), \
        f"报告名应为「项目名_日期」，实际 {custom_reports[0].name}"
    assert "海南日销品26版系统" in custom_reports[0].read_text(encoding="utf-8"), \
        "报告内容应标注项目名"
    print("[14] 数据存储目录（配置→<root>/config、报告→<root>/reports、名「项目名_日期」）OK")

    # —— 15) 项目配置包：导出（加密）→ 干净目录导入 → 校验 ——
    import iims.core.project_bundle as bundle_mod

    bundle_dir = tmp_root / "配置包"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    package = bundle_dir / "全部.iims.json"
    exported = bundle_mod.export_bundle(
        projects_mod2.load_projects(), package, passphrase="冒烟口令"
    )
    raw = package.read_text(encoding="utf-8")
    assert "encrypted" in raw and '"encrypted": true' in raw, "导出的包必须是加密形态"
    for secret in ("海南日销品26版系统", "posapi.cdf-hn.com"):
        assert secret not in raw, f"明文里不应出现 {secret}"

    # 换到干净数据目录：先按系统初始化（模拟首次启动），再导入 → 默认项目应让位
    fresh = tmp_root / "导入后"
    config.DATA_DIR = fresh
    config.REPORTS_DIR = tmp_root / "导入后报告"
    db_config.DATA_DIR = fresh
    config.ensure_dirs()
    defaults = projects_mod2.initialize_projects()
    default_slugs = [p.slug for p in defaults.created]
    assert len(default_slugs) == 3, "首次启动应先建 3 个默认项目"

    bundle = bundle_mod.read_bundle(exported, passphrase="冒烟口令")
    assert len(bundle.projects) == 3
    init_report = bundle_mod.import_bundle(bundle)
    assert len(init_report.created) == 3, init_report.summary()
    touched = {p.slug for p in init_report.overwritten} | {p.slug for p in init_report.merged}
    retired = projects_mod2.retire_default_projects(
        [slug for slug in default_slugs if slug not in touched]
    )
    assert len(retired) == 3, f"导入即替代默认初始化，应让位 3 个，实际 {retired}"
    assert len(projects_mod2.load_projects()) == 3, "让位后应只剩导入的项目"
    counts = sorted(projects_mod2.count_project_items(p.slug)[0] for p in init_report.created)
    assert counts == [8, 19, 19], counts
    # 再次导入同一个包：id 命中 → 默认合并，不产生重复项目
    again = bundle_mod.import_bundle(bundle_mod.read_bundle(exported, passphrase="冒烟口令"))
    assert not again.created and len(again.merged) == 3, again.summary()
    assert len(projects_mod2.load_projects()) == 3
    # 界面入口也在
    from iims.ui.bundle_dialogs import BundleExportDialog, BundleImportDialog

    assert BundleExportDialog and BundleImportDialog
    print("[15] 项目配置包（加密导出/一键导入/替代默认初始化/重复导入合并）OK")

    engine.run_inspection = real_run_inspection
    db_checkers_mod.check_db_instance = real_check_db

    # —— 收尾 ——
    config.set_active_project(None)
    swin.close()
    pwin.close()
    win.close()
    app.processEvents()
    del win
    shutil.rmtree(tmp_root, ignore_errors=True)
    print("\n冒烟全部通过 ✔")


if __name__ == "__main__":
    main()
