"""UI 层离屏（QT_QPA_PLATFORM=offscreen）单元测试。

仅覆盖无需真实网络/事件循环的逻辑：模型展示、对话框校验、配置恢复状态。
MainWindow 完整流程由 scripts/smoke_ui.py 离屏冒烟覆盖（不入 pytest）。
"""

import os
import time
from datetime import datetime

# 必须在创建 QApplication 之前指定离屏平台（无显示器环境亦可运行）
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit

import iims.core.config as config
from iims.core.db_models import (
    DbCheck,
    DbInstance,
    DbInspectionReport,
    SlowSqlEntry,
    SUPPORTED_KINDS,
)
from iims.core.db_engine import run_db_inspection
from iims.core.models import Target, TargetCheck
from iims.ui.report_preview import ReportPreviewDialog
from iims.ui.share_dialog import ShareDialog
from iims.ui.target_dialog import TargetDialog
from iims.ui.ui_models import TargetTableModel


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


# ============ core.config 补充的恢复状态接口 ============

def test_load_targets_with_status_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    targets, recovered = config.load_targets_with_status()
    assert [t.name for t in targets] == [t.name for t in config.default_targets()]
    assert recovered is False


def test_load_targets_with_status_corrupt(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    (tmp_path / "targets.json").write_text("not json {{{", encoding="utf-8")
    targets, recovered = config.load_targets_with_status()
    assert targets == [] and recovered is True
    # 损坏文件已被改名备份；再次 load 因文件缺失回退为内置默认清单
    assert [t.name for t in config.load_targets()] == [
        t.name for t in config.default_targets()
    ]
    assert len(list(tmp_path.glob("targets.json.corrupt-*.json"))) == 1


def test_load_targets_with_status_valid(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.save_targets([Target(name="甲", url="https://a.example.com")])
    targets, recovered = config.load_targets_with_status()
    assert [t.name for t in targets] == ["甲"] and recovered is False


# ============ TargetTableModel ============

def _model_with_targets():
    """两个系统（门户系统 / 数据系统）各 2 项，用于验证分组视图行。"""
    ok_t = Target(name="门户系统-正常站", url="https://ok.example.com")
    fail_t = Target(name="门户系统-异常站", url="https://fail.example.com", expected_status=200)
    warn_t = Target(name="数据系统-预警站", url="https://warn.example.com", note="证书临期")
    none_t = Target(name="数据系统-未巡检", url="https://none.example.com")
    model = TargetTableModel(targets=[ok_t, fail_t, warn_t, none_t])
    model.update_result("门户系统-正常站", TargetCheck(target=ok_t, verdict="ok",
                                              http_status=200, elapsed_ms=123.4,
                                              dns_ok=True, cert_not_after="2027-01-01 00:00"))
    model.update_result("门户系统-异常站", TargetCheck(target=fail_t, verdict="fail",
                                              http_status=500, dns_ok=True,
                                              messages=["状态码不符合预期"]))
    model.update_result("数据系统-预警站", TargetCheck(target=warn_t, verdict="ok", warning=True,
                                              http_status=200, dns_ok=True,
                                              cert_not_after="2026-09-20 00:00"))
    return model, [ok_t, fail_t, warn_t, none_t]


# 视图行布局：0=分组(门户系统) 1/2=门户目标 3=分组(数据系统) 4/5=数据目标
def test_table_model_basic(qapp):
    model, _ = _model_with_targets()
    # 2 个分组行 + 4 个目标行
    assert model.rowCount() == 6
    assert model.columnCount() == 6  # 移除 DNS、证书到期、备注三列
    headers = [model.headerData(i, Qt.Orientation.Horizontal) for i in range(6)]
    assert headers[0] == "名称" and headers[2] == "预期状态" and headers[5] == "耗时(ms)"


def test_table_model_grouping(qapp):
    model, _ = _model_with_targets()
    get = lambda r, c: model.data(model.index(r, c))  # noqa: E731
    # 分组行位置
    assert model.is_group_row(0) is True
    assert model.is_group_row(1) is False
    assert model.is_group_row(3) is True
    # 分组行文本：系统名 + 项数 + 正常/异常统计
    label = get(0, 0)
    assert label.startswith("门户系统") and "2 项" in label
    assert "正常 1" in label and "异常 1" in label
    # 分组行仅首列展示，其余列为空
    assert get(0, 1) == "" and get(0, 3) == ""
    # 分组行可显示但不可选中（避免被编辑/删除/停用）
    flags = model.flags(model.index(0, 0))
    assert (flags & Qt.ItemFlag.ItemIsEnabled) == Qt.ItemFlag.ItemIsEnabled
    assert (flags & Qt.ItemFlag.ItemIsSelectable) == Qt.ItemFlag.NoItemFlags
    # 视图行 → 目标下标映射；分组行返回 -1
    assert model.position_at(1) == 0 and model.position_at(2) == 1
    assert model.position_at(4) == 2 and model.position_at(5) == 3
    assert model.position_at(0) == -1 and model.position_at(3) == -1
    # 分组行无对应目标；find_row 返回视图行号
    assert model.target_at(0) is None
    assert model.target_at(1).name == "门户系统-正常站"
    assert model.find_row("门户系统-异常站") == 2


def test_table_model_display_texts(qapp):
    model, _ = _model_with_targets()
    get = lambda r, c: model.data(model.index(r, c))  # noqa: E731
    # 预期状态：None → 2xx；有值 → 数字
    assert get(1, 2) == "2xx"
    assert get(2, 2) == "200"
    # 结论文字：正常/异常
    assert get(1, 3) == "正常"
    assert get(2, 3) == "异常"
    # 预警行结论仍为"正常"
    assert get(4, 3) == "正常"
    # 未巡检行各列为空
    assert get(5, 3) == "" and get(5, 4) == ""
    # 数值列
    assert get(1, 4) == "200" and get(1, 5) == "123"
    # DNS、证书到期、备注列已移除，不再测试


def test_table_model_background_colors(qapp):
    model, _ = _model_with_targets()
    color = lambda r: model.data(model.index(r, 0), Qt.ItemDataRole.BackgroundRole)  # noqa: E731
    assert color(0).name() == "#e8edf5"  # 分组行底色
    assert color(1).name() == "#dff0d8"  # ok 绿
    assert color(2).name() == "#f2dede"  # fail 红
    assert color(4).name() == "#fcf8e3"  # warning 黄
    assert color(5) is None              # 未巡检无色


def test_table_model_clear_and_stale_result(qapp):
    model, (ok_t, *_rest) = _model_with_targets()
    # 清空结果
    model.clear_results()
    assert model.data(model.index(1, 3)) == ""
    # 清空后分组行统计消失，仅剩项数
    assert model.data(model.index(0, 0)) == "门户系统（2 项）"
    # 目标不存在时 update_result 静默忽略（防御：巡检期间被改名/删除）
    model.update_result("不存在的目标", TargetCheck(target=ok_t, verdict="ok"))
    assert model.find_row("不存在的目标") == -1


# ============ TargetDialog 校验 ============

def _fill_valid(dlg):
    dlg._name_edit.setText("测试站")
    dlg._url_edit.setText("https://example.com/ping")
    dlg._use_default_check.setChecked(False)
    dlg._status_spin.setValue(204)
    dlg._timeout_spin.setValue(3.5)
    dlg._enabled_check.setChecked(True)
    dlg._note_edit.setText("备注")


def test_target_dialog_collect(qapp):
    dlg = TargetDialog()
    _fill_valid(dlg)
    t = dlg.collect()
    assert t.name == "测试站"
    assert t.url == "https://example.com/ping"
    assert t.expected_status == 204
    assert t.timeout_seconds == 3.5
    assert t.enabled is True and t.note == "备注"
    assert dlg._skip_verify_check.isChecked() is True  # 新建默认跳过证书链校验
    assert t.skip_verify is True


def test_target_dialog_accept_valid(qapp):
    dlg = TargetDialog()
    _fill_valid(dlg)
    dlg.accept()
    assert dlg.result() == QDialog.DialogCode.Accepted
    assert dlg.collect().url == "https://example.com/ping"


def test_target_dialog_reject_invalid_url(qapp, monkeypatch):
    warned = []
    monkeypatch.setattr(
        "iims.ui.target_dialog.QMessageBox.warning",
        lambda *a, **k: warned.append(a),
    )
    dlg = TargetDialog()
    _fill_valid(dlg)
    # http:// 现在是合法的，测试真正的非法 URL（如 ftp）
    dlg._url_edit.setText("ftp://不安全的地址")
    dlg.accept()
    assert warned, "非法 URL 应触发警告"
    assert dlg.result() != QDialog.DialogCode.Accepted  # 未关闭
    # 修正后可保存（http 和 https 都合法）
    dlg._url_edit.setText("https://example.com")
    dlg.accept()
    assert dlg.result() == QDialog.DialogCode.Accepted


def test_target_dialog_edit_prefill(qapp):
    orig = Target(name="旧名字", url="https://old.example.com", expected_status=200,
                  timeout_seconds=7.0, enabled=False, note="原备注")
    dlg = TargetDialog(existing=orig)
    assert dlg._name_edit.text() == "旧名字"
    assert dlg._enabled_check.isChecked() is False  # 编辑时勾选态随原值
    assert dlg._status_spin.value() == 200
    assert dlg._use_default_check.isChecked() is False
    assert dlg.collect() == orig


# ============ ReportPreviewDialog 预览 ============

_SAMPLE_HTML = (
    "<!DOCTYPE html><html><head><meta charset='utf-8'>"
    "<style>h1{color:red}</style></head><body>"
    "<h1>IIMS 智能巡检管理系统报告</h1><p>正常 7 项</p></body></html>"
)


def test_report_preview_renders_html(qapp, tmp_path):
    html = tmp_path / "2026-09-11.html"
    html.write_text(_SAMPLE_HTML, encoding="utf-8")
    dlg = ReportPreviewDialog(html)
    text = dlg.plain_text()
    # HTML 被渲染为富文本（标签被解析掉，文本内容保留）
    assert "IIMS 智能巡检管理系统报告" in text
    assert "正常 7 项" in text
    assert "<h1>" not in text
    assert dlg.path() == html
    assert dlg.windowTitle() == "报告预览 - 2026-09-11"
    assert dlg._open_ext_btn.isEnabled() is True


def test_report_preview_missing_file(qapp, tmp_path):
    missing = tmp_path / "不存在.html"
    dlg = ReportPreviewDialog(missing)  # 不抛异常
    text = dlg.plain_text()
    assert "无法读取" in text or "不存在" in text
    assert str(missing) in text
    assert dlg.path() == missing
    assert dlg._open_ext_btn.isEnabled() is False  # 缺失文件禁用外部打开


def test_report_preview_load_switch(qapp, tmp_path):
    a = tmp_path / "a.html"
    a.write_text("<h1>报告甲</h1>", encoding="utf-8")
    b = tmp_path / "b.html"
    b.write_text("<h1>报告乙</h1>", encoding="utf-8")
    dlg = ReportPreviewDialog(a)
    assert "报告甲" in dlg.plain_text()
    dlg.load(b)
    assert dlg.path() == b
    assert "报告乙" in dlg.plain_text()
    assert "报告甲" not in dlg.plain_text()
    assert dlg._open_ext_btn.isEnabled() is True


def test_report_preview_open_requested_signal(qapp, tmp_path):
    html = tmp_path / "2026-09-11.html"
    html.write_text(_SAMPLE_HTML, encoding="utf-8")
    dlg = ReportPreviewDialog(html)
    emitted = []
    dlg.open_requested.connect(emitted.append)
    dlg._open_ext_btn.click()
    assert emitted == [str(html)]


# ============ ReportPreviewDialog 一键分享 ============

def test_report_preview_share_button_state(qapp, tmp_path):
    html = tmp_path / "2026-09-11.html"
    html.write_text(_SAMPLE_HTML, encoding="utf-8")
    dlg = ReportPreviewDialog(html)
    assert dlg._share_btn.isEnabled() is True  # 有报告 → 可分享

    missing = tmp_path / "不存在.html"
    dlg.load(missing)
    assert dlg._share_btn.isEnabled() is False  # 缺失文件禁用分享


def test_report_preview_share_requested_signal(qapp, tmp_path):
    html = tmp_path / "2026-09-11.html"
    html.write_text(_SAMPLE_HTML, encoding="utf-8")
    dlg = ReportPreviewDialog(html)
    emitted = []
    dlg.share_requested.connect(emitted.append)
    dlg._share_btn.click()
    assert emitted == [str(html)]


# ============ ShareDialog 分享设置 ============

def test_share_dialog_prefill_and_collect(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.save_share_config({"feishu_webhook": "https://open.feishu.cn/hook/x"})
    dlg = ShareDialog()
    assert dlg._webhook_edit.text() == "https://open.feishu.cn/hook/x"
    dlg._webhook_edit.setText("  https://open.feishu.cn/hook/y  ")
    assert dlg.collect() == {"feishu_webhook": "https://open.feishu.cn/hook/y"}


def test_share_dialog_accept_saves(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    dlg = ShareDialog()
    dlg._webhook_edit.setText("https://open.feishu.cn/hook/saved")
    dlg.accept()
    assert dlg.result() == QDialog.DialogCode.Accepted
    assert config.load_share_config()["feishu_webhook"] == (
        "https://open.feishu.cn/hook/saved"
    )


def test_share_dialog_reject_invalid_then_clear(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    warned = []
    monkeypatch.setattr(
        "iims.ui.share_dialog.QMessageBox.warning",
        lambda *a, **k: warned.append(a),
    )
    dlg = ShareDialog()
    dlg._webhook_edit.setText("not-a-url")
    dlg.accept()
    assert warned, "非法 Webhook 应触发警告"
    assert dlg.result() != QDialog.DialogCode.Accepted  # 未关闭
    assert not (tmp_path / "share.json").exists()  # 未落盘

    dlg._webhook_edit.setText("")  # 留空表示清空配置，允许保存
    assert dlg.validate_fields() == []
    dlg.accept()
    assert dlg.result() == QDialog.DialogCode.Accepted


# ============ DbInstanceTableModel ============


def _db_instances():
    """构造 2 个系统各 2 个数据库实例，用于验证分组视图行。"""
    m1 = DbInstance(name="财务系统-MySQL 主库", kind="mysql",
                    host="db1.example.com", port=3306, username="admin")
    m2 = DbInstance(name="财务系统-MySQL 备库", kind="mysql",
                    host="db2.example.com", port=3306, username="admin")
    r1 = DbInstance(name="缓存系统-Redis 集群", kind="redis",
                    host="cache.example.com", port=6379, username="")
    r2 = DbInstance(name="缓存系统-Redis 哨兵", kind="redis",
                    host="sentinel.example.com", port=6379, username="")
    return [m1, m2, r1, r2]


def _db_model_with_results():
    """两个系统（财务系统 / 缓存系统）各 2 项，用于验证分组视图行。"""
    m1 = DbInstance(name="财务系统-MySQL 主库", kind="mysql",
                    host="db1.example.com", port=3306, username="admin")
    m2 = DbInstance(name="财务系统-MySQL 备库", kind="mysql",
                    host="db2.example.com", port=3306, username="admin")
    r1 = DbInstance(name="缓存系统-Redis 集群", kind="redis",
                    host="cache.example.com", port=6379, username="")
    r2 = DbInstance(name="缓存系统-Redis 哨兵", kind="redis",
                    host="sentinel.example.com", port=6379, username="")
    from iims.ui.db_models import DbInstanceTableModel  # noqa: F811
    model = DbInstanceTableModel(instances=[m1, m2, r1, r2])
    ok_m = DbCheck(instance=m1, verdict="ok", elapsed_ms=12.3,
                   version="8.0.35", metrics={"连接": "42/100", "容量": "3.2 GB"})
    ok_r = DbCheck(instance=r1, verdict="ok", elapsed_ms=3.1,
                   metrics={"内存": "512 MB / 2 GB", "Key数": "12000"})
    fail_m = DbCheck(instance=m2, verdict="fail", elapsed_ms=5001.0,
                     messages=["连接超时"])
    warn_r = DbCheck(instance=r2, verdict="ok", elapsed_ms=4.5,
                     warnings=["内存使用率 85%"])
    model.update_result("财务系统-MySQL 主库", ok_m)
    model.update_result("财务系统-MySQL 备库", fail_m)
    model.update_result("缓存系统-Redis 集群", ok_r)
    model.update_result("缓存系统-Redis 哨兵", warn_r)
    return model, [m1, m2, r1, r2]


def test_db_table_model_basic(qapp):
    model, _ = _db_model_with_results()
    # 2 个分组行 + 4 个实例行
    assert model.rowCount() == 6
    # 8 列：名称 | 类型 | 主机:端口 | 用户名 | 结论 | 耗时(ms) | 关键指标 | 备注
    assert model.columnCount() == 8
    headers = [model.headerData(i, Qt.Orientation.Horizontal) for i in range(8)]
    assert headers[0] == "名称" and headers[1] == "类型"
    assert headers[2] == "主机:端口" and headers[4] == "结论"
    assert headers[5] == "耗时(ms)" and headers[7] == "备注"


def test_db_table_model_grouping(qapp):
    model, _ = _db_model_with_results()
    get = lambda r, c: model.data(model.index(r, c))  # noqa: E731
    # 分组行位置
    assert model.is_group_row(0) is True
    assert model.is_group_row(1) is False
    assert model.is_group_row(3) is True
    # 分组行文本：系统名 + 项数 + 正常/异常统计
    label = get(0, 0)
    assert "财务系统" in label and "2 实例" in label
    assert "正常 1" in label and "异常 1" in label
    # 「缓存系统」两项均为 ok（其中一项带容量预警，预警不改变 verdict）
    label2 = get(3, 0)
    assert "缓存系统" in label2 and "正常 2" in label2 and "异常 0" in label2
    # 分组行仅首列展示，其余列为空
    assert get(0, 1) == "" and get(0, 4) == ""
    # 分组行可显示但不可选中（避免被编辑/删除/停用）
    flags = model.flags(model.index(0, 0))
    assert (flags & Qt.ItemFlag.ItemIsEnabled) == Qt.ItemFlag.ItemIsEnabled
    assert (flags & Qt.ItemFlag.ItemIsSelectable) == Qt.ItemFlag.NoItemFlags
    # 视图行 → 实例下标映射；分组行返回 -1
    assert model.position_at(1) == 0 and model.position_at(2) == 1
    assert model.position_at(4) == 2 and model.position_at(5) == 3
    assert model.position_at(0) == -1 and model.position_at(3) == -1
    # 分组行无对应实例；find_row 返回视图行号
    assert model.instance_at(0) is None
    assert model.instance_at(1).name == "财务系统-MySQL 主库"
    assert model.find_row("财务系统-MySQL 备库") == 2


def test_db_table_model_display_texts(qapp):
    model, _ = _db_model_with_results()
    get = lambda r, c: model.data(model.index(r, c))  # noqa: E731
    # 类型列：mysql / redis → 中文标签
    assert get(1, 1) == "MySQL" and get(4, 1) == "Redis"
    # 主机:端口列
    assert get(1, 2) == "db1.example.com:3306"
    # 结论文字：正常/异常
    assert get(1, 4) == "正常" and get(2, 4) == "异常"
    # 预警行结论仍为"正常"
    assert get(5, 4) == "正常"
    # 耗时列
    assert get(1, 5) == "12" and get(2, 5) == "5001"
    # 关键指标列
    assert "连接" in get(1, 6) and "容量" in get(1, 6)
    assert "内存" in get(4, 6) and "Key数" in get(4, 6)
    # 无指标的实例显示 '-'
    assert get(2, 6) == "-"


def test_db_table_model_background_colors(qapp):
    model, _ = _db_model_with_results()
    color = lambda r: model.data(model.index(r, 0), Qt.ItemDataRole.BackgroundRole)  # noqa: E731
    assert color(0).name() == "#e8edf5"  # 分组行底色
    assert color(3).name() == "#e8edf5"  # 第二个分组行同样有底色
    assert color(1).name() == "#dff0d8"  # ok 绿
    assert color(2).name() == "#f2dede"  # fail 红
    assert color(5).name() == "#fcf8e3"  # warning 黄
    # 未巡检的实例行无色（新增一个实例但不写入结果）
    model.set_instances(model.instances() + [
        DbInstance(name="财务系统-新库", kind="mysql",
                   host="db3.example.com", port=3306)
    ])
    unchecked_row = model.find_row("财务系统-新库")
    assert unchecked_row > 0
    assert color(unchecked_row) is None


def test_db_table_model_clear_and_stale_result(qapp):
    model, (m1, *_rest) = _db_model_with_results()
    # 清空结果
    model.clear_results()
    assert model.data(model.index(1, 4)) == ""
    # 清空后分组行统计消失，仅剩项数
    assert model.data(model.index(0, 0)) == "财务系统（2 实例）"
    # 实例不存在时 update_result 静默忽略
    model.update_result("不存在的实例", DbCheck(instance=m1, verdict="ok"))
    assert model.find_row("不存在的实例") == -1


def test_db_table_model_instances_and_set(qapp):
    model, orig = _db_model_with_results()
    assert [i.name for i in model.instances()] == [i.name for i in orig]
    new_inst = DbInstance(name="新系统-新实例", kind="doris",
                          host="doris.example.com", port=9030)
    model.set_instances([new_inst])
    assert [i.name for i in model.instances()] == ["新系统-新实例"]
    # 旧结果被丢弃
    assert model.data(model.index(1, 4)) == ""


def test_db_table_model_slow_sql_tooltip(qapp):
    """「关键指标」列悬浮提示展示慢 SQL TopN 明细；显示文本保持汇总不变。"""
    inst = DbInstance(name="系统-主库", kind="mysql",
                      host="db.example.com", port=3306)
    from iims.ui.db_models import DbInstanceTableModel  # noqa: F811
    model = DbInstanceTableModel(instances=[inst])
    check = DbCheck(
        instance=inst, verdict="ok", elapsed_ms=12.0,
        metrics={"慢SQL": "2 条（最慢 4.2s）"},
        slow_queries=[
            SlowSqlEntry(sql_template="SELECT * FROM orders WHERE status = ?",
                         count=12, avg_ms=2000.0, max_ms=4200.0,
                         rows_examined=120000, rows_sent=3),
            SlowSqlEntry(sql_template="SELECT id FROM users WHERE name LIKE ?",
                         count=40, avg_ms=1200.5, max_ms=2500.0,
                         rows_examined=8000, rows_sent=40),
        ],
    )
    model.update_result("系统-主库", check)
    row = model.find_row("系统-主库")

    # 显示文本仍是汇总（不与既有断言冲突）
    assert model.data(model.index(row, 6)) == "慢SQL 2 条（最慢 4.2s）"
    tip = model.data(model.index(row, 6), Qt.ItemDataRole.ToolTipRole)
    assert "慢 SQL TopN" in tip
    assert "SELECT * FROM orders WHERE status = ?" in tip
    assert "2s 均" in tip and "4.2s 最大" in tip
    assert "12 次" in tip and "扫描 120000 行" in tip and "返回 3 行" in tip
    # 按平均耗时降序保留顺序
    assert tip.index("orders") < tip.index("users")
    # 无慢 SQL 明细时不产生提示
    model.update_result("系统-主库", DbCheck(instance=inst, verdict="ok"))
    assert model.data(model.index(row, 6), Qt.ItemDataRole.ToolTipRole) is None


def test_db_table_model_no_password_column(qapp):
    """密码列不应出现在表格中（安全要求）。"""
    inst = DbInstance(name="测试-MySQL", kind="mysql",
                      host="db.example.com", port=3306,
                      username="admin", password="secret123")
    from iims.ui.db_models import DbInstanceTableModel  # noqa: F811
    model = DbInstanceTableModel(instances=[inst])
    # 密码不应出现在任何列的显示文本中
    for c in range(model.columnCount()):
        text = model.data(model.index(1, c))
        assert "secret123" not in (text or ""), f"密码出现在列 {c}"


# ============ DbInstanceDialog 校验 ============


def _fill_db_valid(dlg):
    dlg._name_edit.setText("测试-MySQL")
    dlg._kind_combo.setCurrentText("MySQL")
    dlg._host_edit.setText("db.example.com")
    dlg._port_spin.setValue(3306)
    dlg._user_edit.setText("admin")
    dlg._password_edit.setText("secret")
    dlg._timeout_spin.setValue(5.0)
    dlg._enabled_check.setChecked(True)
    dlg._note_edit.setText("备注")


def test_db_dialog_collect(qapp):
    from iims.ui.db_instance_dialog import DbInstanceDialog  # noqa: F811
    dlg = DbInstanceDialog()
    _fill_db_valid(dlg)
    inst = dlg.collect()
    assert inst.name == "测试-MySQL"
    assert inst.kind == "mysql"
    assert inst.host == "db.example.com"
    assert inst.port == 3306
    assert inst.username == "admin"
    assert inst.password == "secret"
    assert inst.timeout_seconds == 5.0
    assert inst.enabled is True
    assert inst.note == "备注"


def test_db_dialog_accept_valid(qapp):
    from iims.ui.db_instance_dialog import DbInstanceDialog  # noqa: F811
    dlg = DbInstanceDialog()
    _fill_db_valid(dlg)
    dlg.accept()
    assert dlg.result() == QDialog.DialogCode.Accepted


def test_db_dialog_reject_invalid_name(qapp, monkeypatch):
    from iims.ui.db_instance_dialog import DbInstanceDialog  # noqa: F811
    warned = []
    monkeypatch.setattr(
        "iims.ui.db_instance_dialog.QMessageBox.warning",
        lambda *a, **k: warned.append(a),
    )
    dlg = DbInstanceDialog()
    _fill_db_valid(dlg)
    dlg._name_edit.setText("")  # 空名称非法
    dlg.accept()
    assert warned, "空名称应触发警告"
    assert dlg.result() != QDialog.DialogCode.Accepted


def test_db_dialog_reject_invalid_kind(qapp, monkeypatch):
    from iims.ui.db_instance_dialog import DbInstanceDialog  # noqa: F811
    warned = []
    monkeypatch.setattr(
        "iims.ui.db_instance_dialog.QMessageBox.warning",
        lambda *a, **k: warned.append(a),
    )
    dlg = DbInstanceDialog()
    _fill_db_valid(dlg)
    # 手动修改 kind 为非法值（绕过下拉框）
    dlg._kind_combo.setCurrentText("PostgreSQL")
    dlg.accept()
    assert warned, "非法类型应触发警告"


def test_db_dialog_reject_invalid_port(qapp, monkeypatch):
    from iims.ui.db_instance_dialog import DbInstanceDialog  # noqa: F811
    warned = []
    monkeypatch.setattr(
        "iims.ui.db_instance_dialog.QMessageBox.warning",
        lambda *a, **k: warned.append(a),
    )
    dlg = DbInstanceDialog()
    _fill_db_valid(dlg)
    # 超出 SpinBox 正常范围（1~65535）的端口必须被校验拒绝
    dlg._port_spin.setRange(1, 99999)
    dlg._port_spin.setValue(99999)
    dlg.accept()
    assert warned, "非法端口应触发警告"


def test_db_dialog_type_change_auto_fill_port(qapp):
    from iims.ui.db_instance_dialog import DbInstanceDialog  # noqa: F811
    dlg = DbInstanceDialog()
    _fill_db_valid(dlg)
    # 初始 MySQL 端口 3306
    assert dlg._port_spin.value() == 3306
    # 切换到 Redis → 端口自动变为 6379
    dlg._kind_combo.setCurrentText("Redis")
    assert dlg._port_spin.value() == 6379
    # 切换到 Doris → 端口自动变为 9030
    dlg._kind_combo.setCurrentText("Doris")
    assert dlg._port_spin.value() == 9030


def test_db_dialog_password_echo_mode(qapp):
    from iims.ui.db_instance_dialog import DbInstanceDialog  # noqa: F811
    dlg = DbInstanceDialog()
    _fill_db_valid(dlg)
    # 密码框应使用 EchoMode.Password
    assert dlg._password_edit.echoMode() == QLineEdit.EchoMode.Password


def test_db_dialog_redis_database_disabled(qapp):
    from iims.ui.db_instance_dialog import DbInstanceDialog  # noqa: F811
    dlg = DbInstanceDialog()
    _fill_db_valid(dlg)
    # 初始 MySQL → 库名编辑框应启用
    assert dlg._database_edit.isEnabled() is True
    # 切换到 Redis → 库名编辑框应禁用
    dlg._kind_combo.setCurrentText("Redis")
    assert dlg._database_edit.isEnabled() is False


def test_db_dialog_edit_prefill(qapp):
    from iims.ui.db_instance_dialog import DbInstanceDialog  # noqa: F811
    orig = DbInstance(name="编辑-MySQL", kind="mysql",
                      host="old.db.com", port=3307,
                      username="olduser", password="oldpass",
                      database="olddb", timeout_seconds=10.0,
                      enabled=False, note="原备注")
    dlg = DbInstanceDialog(existing=orig)
    assert dlg._name_edit.text() == "编辑-MySQL"
    assert dlg._kind_combo.currentText() == "MySQL"
    assert dlg._host_edit.text() == "old.db.com"
    assert dlg._port_spin.value() == 3307
    assert dlg._user_edit.text() == "olduser"
    assert dlg._password_edit.text() == "oldpass"
    assert dlg._database_edit.text() == "olddb"
    assert dlg._timeout_spin.value() == 10.0
    assert dlg._enabled_check.isChecked() is False


# ============ DbInspectionWorker 测试 ============


def test_db_worker_signals(qapp):
    from iims.ui.worker import DbInspectionWorker  # noqa: F811
    inst = DbInstance(name="测试-MySQL", kind="mysql",
                      host="db.example.com", port=3306, username="admin")
    worker = DbInspectionWorker([inst], parent=qapp)
    # 信号属性存在（Qt 信号）
    assert hasattr(worker, "progress")
    assert hasattr(worker, "item_done")
    assert hasattr(worker, "finished")
    assert hasattr(worker, "failed")


def test_db_worker_calls_run_db_inspection(qapp):
    from iims.ui.worker import DbInspectionWorker  # noqa: F811
    inst = DbInstance(name="测试-MySQL", kind="mysql",
                      host="db.example.com", port=3306, username="admin")
    worker = DbInspectionWorker([inst], parent=qapp)

    def fake_connect(instance, _now=None):
        return DbCheck(
            instance=instance, verdict="ok", elapsed_ms=10.0,
            version="8.0.35", metrics={"连接": "1/100"}
        )

    import iims.core.db_checkers as db_checkers_mod
    orig = db_checkers_mod.check_db_instance

    try:
        db_checkers_mod.check_db_instance = fake_connect

        progress_received = []
        finished_received = []

        def on_prog(done, total, name):
            progress_received.append((done, total, name))

        def on_fin(report):
            finished_received.append(report)

        worker.progress.connect(on_prog)
        worker.finished.connect(on_fin)
        worker.start()

        # 驱动事件循环
        for _ in range(400):
            qapp.processEvents()
            if worker._worker is None:
                break
            time.sleep(0.01)

        # 验证信号触发
        assert len(progress_received) == 1, f"应触发 1 次 progress，实际 {len(progress_received)}"
        assert len(finished_received) == 1, f"应触发 1 次 finished，实际 {len(finished_received)}"
        report = finished_received[0]
        assert isinstance(report, DbInspectionReport)
        assert report.ok_count() == 1
        assert report.fail_count() == 0
    finally:
        db_checkers_mod.check_db_instance = orig


def test_db_worker_request_stop(qapp):
    from iims.ui.worker import DbInspectionWorker  # noqa: F811
    inst = DbInstance(name="测试-MySQL", kind="mysql",
                      host="db.example.com", port=3306, username="admin")
    worker = DbInspectionWorker([inst], parent=qapp)
    # 应有 request_stop 方法
    assert hasattr(worker, "request_stop")
    # 初始应为 False
    assert worker.stop_requested is False


# ============ SlowSqlTableModel（慢 SQL Top10 面板） ============


def _slow_entry(index=1, *, avg_ms=2000.0, max_ms=4200.0):
    """构造一条慢 SQL 明细，序号仅用于区分模板。"""
    return SlowSqlEntry(
        sql_template=f"SELECT * FROM orders WHERE status = ? /* {index} */",
        schema="appdb", count=index * 12, avg_ms=avg_ms, max_ms=max_ms,
        rows_examined=120000, rows_sent=3,
        first_seen=datetime(2026, 9, 1, 8, 30, 0),
        last_seen=datetime(2026, 9, 13, 9, 30, 0),
        sources={"类型": "MySQL"},
    )


def test_slow_sql_model_columns_and_headers(qapp):
    from iims.ui.db_models import SlowSqlTableModel  # noqa: F811
    model = SlowSqlTableModel(entries=[_slow_entry()])

    assert model.rowCount() == 1
    assert model.columnCount() == 9
    headers = [model.headerData(i, Qt.Orientation.Horizontal) for i in range(9)]
    assert headers == ["SQL 模板", "库", "执行次数", "平均耗时", "最大耗时",
                       "扫描行数", "返回行数", "首次出现", "最近出现"]


def test_slow_sql_model_display_and_tooltip(qapp):
    from iims.ui.db_models import SlowSqlTableModel  # noqa: F811
    entry = _slow_entry()
    model = SlowSqlTableModel(entries=[entry])
    get = lambda c: model.data(model.index(0, c))  # noqa: E731

    assert get(0) == entry.sql_template
    assert get(1) == "appdb"
    assert get(2) == "12"
    assert get(3) == "2s" and get(4) == "4.2s"
    assert get(5) == "120000" and get(6) == "3"
    assert get(7) == "2026-09-01 08:30"
    assert get(8) == "2026-09-13 09:30"
    # SQL 模板列宽有限，悬浮显示完整语句
    assert model.data(model.index(0, 0), Qt.ItemDataRole.ToolTipRole) == entry.sql_template


def test_slow_sql_model_unavailable_metrics_show_dash(qapp):
    """Doris 审计日志口径：无平均耗时/返回行数 → 「-」，不得显示 0。"""
    from iims.ui.db_models import SlowSqlTableModel  # noqa: F811
    entry = SlowSqlEntry(sql_template="SELECT * FROM dws", schema="dws",
                         count=7, max_ms=5200.0, rows_examined=980000,
                         sources={"类型": "Doris"})
    model = SlowSqlTableModel(entries=[entry])

    get = lambda c: model.data(model.index(0, c))  # noqa: E731
    assert get(3) == "-"   # 平均耗时
    assert get(6) == "-"   # 返回行数
    assert get(7) == "-"   # 首次出现
    assert get(4) == "5.2s" and get(5) == "980000"


def test_slow_sql_model_lists_up_to_ten_entries_in_order(qapp):
    """有慢 SQL 时列出最慢的 10 条，且保持采集侧给出的顺序。"""
    from iims.ui.db_models import SlowSqlTableModel  # noqa: F811
    entries = [_slow_entry(i, avg_ms=3000.0 - i * 100) for i in range(1, 11)]
    model = SlowSqlTableModel(entries=entries)

    assert model.rowCount() == 10
    shown = [model.data(model.index(r, 0)) for r in range(10)]
    assert shown == [e.sql_template for e in entries]


def test_slow_sql_model_empty_by_default(qapp):
    from iims.ui.db_models import SlowSqlTableModel  # noqa: F811
    model = SlowSqlTableModel()
    assert model.rowCount() == 0
    assert model.entries() == []


def test_slow_sql_model_set_entries_replaces(qapp):
    from iims.ui.db_models import SlowSqlTableModel  # noqa: F811
    model = SlowSqlTableModel(entries=[_slow_entry(1), _slow_entry(2)])
    model.set_entries([_slow_entry(3)])
    assert model.rowCount() == 1
    model.set_entries(None)
    assert model.rowCount() == 0


def test_slow_sql_model_is_read_only(qapp):
    from iims.ui.db_models import SlowSqlTableModel  # noqa: F811
    model = SlowSqlTableModel(entries=[_slow_entry()])
    flags = model.flags(model.index(0, 0))
    assert (flags & Qt.ItemFlag.ItemIsEnabled) == Qt.ItemFlag.ItemIsEnabled
    assert (flags & Qt.ItemFlag.ItemIsSelectable) == Qt.ItemFlag.ItemIsSelectable
    # 只读展示：不提供可编辑标志
    assert (flags & Qt.ItemFlag.ItemIsEditable) == Qt.ItemFlag.NoItemFlags
