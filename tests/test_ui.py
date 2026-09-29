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


# ============ 项目化（v0.3）：选择器 / 切换 / 登录 ============


@pytest.fixture
def project_dirs(monkeypatch, tmp_path):
    """把数据/报告目录重定向到临时目录，并复位活动项目（避免用例互相污染）。

    同时固定 `storage.apply()` 会改写的全部路径全局（含 db_config / report 的
    monkeypatch 点），否则存储目录用例的副作用会泄漏给其它用例。
    """
    import iims.core.db_config as db_config
    import iims.core.projects as projects
    import iims.core.report as report_module

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "cfg")
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(config, "TARGETS_PATH", tmp_path / "cfg" / "targets.json")
    monkeypatch.setattr(config, "SHARE_PATH", tmp_path / "cfg" / "share.json")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path / "cfg")
    monkeypatch.setattr(report_module, "REPORTS_DIR", tmp_path / "reports")
    return projects


def test_project_picker_lists_and_preselects(qapp, project_dirs):
    from iims.ui.project_picker import ProjectPickerDialog

    project_dirs.create_project("甲项目", slug="p-0001")
    project_dirs.create_project("乙项目", slug="p-0002")

    dlg = ProjectPickerDialog(preselect="p-0002")

    assert dlg._list.count() == 2
    assert dlg.selected_slug() == "p-0002"
    assert dlg._open_btn.isEnabled() is True


def test_project_picker_empty_state_disables_open(qapp, project_dirs):
    from iims.ui.project_picker import ProjectPickerDialog

    dlg = ProjectPickerDialog()

    assert dlg.selected_project() is None
    assert dlg._open_btn.isEnabled() is False
    assert dlg._list.count() == 1  # 占位项


def test_project_picker_locked_slug_cannot_be_deleted(qapp, project_dirs):
    """当前打开的项目不能在对话框里删除（防止把脚下的目录删掉）。"""
    from iims.ui.project_picker import ProjectPickerDialog

    project_dirs.create_project("当前项目", slug="p-0001")
    project_dirs.create_project("其他项目", slug="p-0002")
    dlg = ProjectPickerDialog(preselect="p-0001", locked_slug="p-0001")

    assert dlg._delete_btn.isEnabled() is False
    assert "不能在这里删除" in dlg._delete_btn.toolTip()

    dlg._list.setCurrentRow(1)
    assert dlg._delete_btn.isEnabled() is True


def test_project_picker_detail_shows_counts(qapp, project_dirs):
    from iims.ui.project_picker import ProjectPickerDialog

    project_dirs.create_project("计数项目", slug="p-0001", seed_defaults=True)
    dlg = ProjectPickerDialog(preselect="p-0001")

    assert "46 个 HTTPS 目标" in dlg._detail.text()


def test_project_edit_dialog_rejects_empty_name(qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from iims.ui.project_picker import ProjectEditDialog

    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warned.append(a))

    dlg = ProjectEditDialog()
    dlg.accept()

    assert dlg.result() != QDialog.DialogCode.Accepted
    assert warned


def test_project_edit_dialog_collect_initial_options(qapp):
    from iims.ui.project_picker import ProjectEditDialog

    dlg = ProjectEditDialog()
    dlg._name_edit.setText("新项目")
    dlg._customer_edit.setText("客户甲")
    assert dlg.collect()["seed_defaults"] is False

    dlg._seed_radio.setChecked(True)
    fields = dlg.collect()
    assert fields["name"] == "新项目"
    assert fields["customer"] == "客户甲"
    assert fields["seed_defaults"] is True
    assert fields["copy_from"] is None

    # 互斥：勾选"复制"会取消"内置清单"
    dlg._copy_radio.setChecked(True)
    assert dlg._seed_radio.isChecked() is False


def test_project_edit_dialog_copy_from_returns_slug(qapp, project_dirs):
    from PySide6.QtWidgets import QMessageBox
    from iims.ui.project_picker import ProjectEditDialog

    source = project_dirs.create_project("来源项目", slug="p-0001")
    dlg = ProjectEditDialog(sources=[source])
    dlg._name_edit.setText("副本")
    dlg._copy_radio.setChecked(True)

    assert dlg.collect()["copy_from"] == "p-0001"


def test_login_dialog_accepts_correct_password(qapp, project_dirs):
    from iims.core import auth
    from iims.ui.login_dialog import LoginDialog

    auth.set_password("s3cret")
    dlg = LoginDialog()
    dlg._password_edit.setText("s3cret")
    dlg.try_login()

    assert dlg.result() == QDialog.DialogCode.Accepted


def test_login_dialog_counts_down_and_rejects_after_max(qapp, project_dirs, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from iims.core import auth
    from iims.ui.login_dialog import LoginDialog

    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: None)
    auth.set_password("right")

    dlg = LoginDialog(max_attempts=2)
    dlg._password_edit.setText("wrong")
    dlg.try_login()
    assert dlg.attempts_left() == 1
    assert dlg.result() != QDialog.DialogCode.Accepted

    dlg._password_edit.setText("wrong")
    dlg.try_login()
    assert dlg.result() == QDialog.DialogCode.Rejected


def test_set_password_dialog_rejects_mismatch(qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from iims.ui.login_dialog import SetPasswordDialog

    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: None)
    dlg = SetPasswordDialog()
    dlg._new_edit.setText("abc123")
    dlg._confirm_edit.setText("abc124")
    dlg.accept()

    assert dlg.result() != QDialog.DialogCode.Accepted


def test_set_password_dialog_skip_flag(qapp):
    from iims.ui.login_dialog import SetPasswordDialog

    dlg = SetPasswordDialog(allow_skip=True)
    dlg._skip()

    assert dlg.skipped() is True
    assert dlg.result() == QDialog.DialogCode.Rejected


# ============ MainWindow 项目加载与切换 ============


def _write_project_targets(project_dirs, slug, name):
    config.write_json_atomic(
        project_dirs.project_dir(slug) / "targets.json",
        [Target(name=name, url="https://a.example.com").to_dict()],
    )


def test_main_window_loads_selected_project(qapp, project_dirs):
    from iims.ui.main_window import MainWindow

    project = project_dirs.create_project("甲项目", slug="p-0001")
    _write_project_targets(project_dirs, "p-0001", "甲站")

    win = MainWindow(project=project)

    assert "甲项目" in win.windowTitle()
    assert win._project_label.text() == "当前项目：甲项目"
    assert "甲项目" in win._history_title.text()
    assert config.ACTIVE_PROJECT == "p-0001"
    assert [t.name for t in win._table_model.targets()] == ["甲站"]
    win.close()


def test_main_window_slow_sql_panel_reports_unavailable_detail(qapp, project_dirs, monkeypatch):
    """明细「拿不到」时面板不得提示「本次巡检未发现慢 SQL」。

    同一屏的「关键指标」列正显示 `慢SQL 明细不可得（…）`，面板却说"未发现"——自相矛盾
    （评审发现；与报告侧 `_slow_sql_unavailable_note` 同一条口径，判定只有一处实现）。
    """
    from iims.ui.main_window import MainWindow

    win = MainWindow()
    inst = DbInstance(name="门户系统-主库", kind="mysql", host="db.example.com", port=3306)
    win._db_model.set_instances([inst])
    win._db_results = {"门户系统-主库": DbCheck(
        instance=inst, verdict="ok",
        metrics={"慢SQL": "明细不可得（digest 表已满，已折叠 2616 条，最慢 3.2s）"},
    )}
    win._db_table.selectRow(win._db_model.find_row("门户系统-主库"))

    assert win._slow_sql_model.rowCount() == 0
    assert "明细不可得" in win._slow_sql_hint.text()
    assert "未发现慢 SQL" not in win._slow_sql_hint.text()

    # 确实没有慢 SQL 的实例仍是原来的提示
    win._db_results = {"门户系统-主库": DbCheck(
        instance=inst, verdict="ok", metrics={"慢SQL": "无"},
    )}
    win._refresh_slow_sql_panel()
    assert "未发现慢 SQL" in win._slow_sql_hint.text()
    win.close()


def test_main_window_without_project_uses_legacy_layout(qapp, project_dirs):
    """project=None 时退回旧布局（未设活动项目），保持单项目行为。"""
    from iims.ui.main_window import MainWindow

    config.ensure_dirs()
    config.write_json_atomic(
        config.DATA_DIR / "targets.json",
        [Target(name="旧站", url="https://old.example.com").to_dict()],
    )

    win = MainWindow()

    assert config.ACTIVE_PROJECT is None
    assert [t.name for t in win._table_model.targets()] == ["旧站"]
    assert "未选择项目" in win._project_label.text()
    win.close()


def test_main_window_switch_project_reloads(qapp, project_dirs, monkeypatch):
    from iims.ui.main_window import MainWindow
    from iims.ui.project_picker import ProjectPickerDialog

    first = project_dirs.create_project("甲项目", slug="p-0001")
    second = project_dirs.create_project("乙项目", slug="p-0002")
    _write_project_targets(project_dirs, "p-0002", "乙站")
    win = MainWindow(project=first)

    monkeypatch.setattr(ProjectPickerDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(ProjectPickerDialog, "selected_project", lambda self: second)
    win._switch_project()

    assert win._project == second
    assert config.ACTIVE_PROJECT == "p-0002"
    assert [t.name for t in win._table_model.targets()] == ["乙站"]
    assert project_dirs.load_last_slug() == "p-0002"
    win.close()


def test_main_window_switch_refused_while_running(qapp, project_dirs, monkeypatch):
    """巡检进行中禁止切换项目，避免报告写到一半换了目录。"""
    from PySide6.QtWidgets import QMessageBox
    from iims.ui.main_window import MainWindow

    project = project_dirs.create_project("甲项目", slug="p-0001")
    win = MainWindow(project=project)
    warned = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: warned.append(a))

    win._running = True
    win._switch_project()

    assert warned
    assert win._project == project
    win.close()


def test_main_window_running_disables_switch_button(qapp, project_dirs):
    from iims.ui.main_window import MainWindow

    project = project_dirs.create_project("甲项目", slug="p-0001")
    win = MainWindow(project=project)

    win._set_running(True)
    assert win._switch_btn.isEnabled() is False
    win._set_running(False)
    assert win._switch_btn.isEnabled() is True
    win.close()


def test_main_window_history_scoped_to_project(qapp, project_dirs):
    """历史报告只列当前项目目录下的报告。"""
    from iims.ui.main_window import MainWindow

    project = project_dirs.create_project("甲项目", slug="p-0001")
    own = project_dirs.project_reports_dir("p-0001")
    own.mkdir(parents=True, exist_ok=True)
    (own / "2026-09-14.html").write_text("x", encoding="utf-8")
    # 报告根目录下其他项目的报告不应出现
    other = project_dirs.project_reports_dir("p-0002")
    other.mkdir(parents=True, exist_ok=True)
    (other / "2026-09-13.html").write_text("x", encoding="utf-8")

    win = MainWindow(project=project)

    items = [win._history_list.item(i).text() for i in range(win._history_list.count())]
    assert items == ["2026-09-14"]
    win.close()


def test_main_window_history_shows_project_name_and_date(qapp, project_dirs):
    """历史列表显示「项目名_日期」；旧命名（纯日期）仍然兼容。"""
    from iims.ui.main_window import MainWindow

    project = project_dirs.create_project("海南日销品26版系统", slug="p-0001")
    own = project_dirs.project_reports_dir("p-0001")
    own.mkdir(parents=True, exist_ok=True)
    (own / "海南日销品26版系统_2026-09-14.html").write_text("x", encoding="utf-8")
    (own / "2026-09-13.html").write_text("x", encoding="utf-8")     # 旧命名
    (own / "说明.html").write_text("x", encoding="utf-8")            # 解析不出日期 → 忽略

    win = MainWindow(project=project)

    items = [win._history_list.item(i).text() for i in range(win._history_list.count())]
    assert items == ["海南日销品26版系统_2026-09-14", "2026-09-13"]
    win.close()


def test_main_window_history_prefers_named_report_for_same_day(qapp, project_dirs):
    """同一天同时存在两种命名时，只展示带项目名的那份。"""
    from pathlib import Path
    from iims.ui.main_window import MainWindow

    project = project_dirs.create_project("甲项目", slug="p-0001")
    own = project_dirs.project_reports_dir("p-0001")
    own.mkdir(parents=True, exist_ok=True)
    (own / "2026-09-14.html").write_text("旧命名", encoding="utf-8")
    (own / "甲项目_2026-09-14.html").write_text("新命名", encoding="utf-8")

    win = MainWindow(project=project)

    items = [win._history_list.item(i).text() for i in range(win._history_list.count())]
    assert items == ["甲项目_2026-09-14"]
    # 列表项指向的就是新命名那份
    item = win._history_list.item(0)
    assert Path(item.data(Qt.ItemDataRole.UserRole)).name == "甲项目_2026-09-14.html"
    win.close()


def test_main_window_report_file_named_after_project(qapp, project_dirs):
    """整轮巡检落盘的文件名 = 项目名_日期。"""
    from iims.core.models import InspectionReport
    from iims.ui.main_window import MainWindow

    project = project_dirs.create_project("海南日销品26版系统", slug="p-0001")
    own = project_dirs.project_dir("p-0001")
    config.write_json_atomic(
        own / "targets.json",
        [Target(name="海南日销品26版系统-站点", url="https://a.example.com").to_dict()],
    )
    win = MainWindow(project=project)

    started = datetime.now().astimezone()
    check = TargetCheck(target=Target(name="海南日销品26版系统-站点",
                                      url="https://a.example.com"),
                        verdict="ok", http_status=200, dns_ok=True)
    win._http_report = InspectionReport(started_at=started, finished_at=started,
                                        checks=[check])
    win._db_report = None
    win._finish_chain()

    written = list(project_dirs.project_reports_dir("p-0001").glob("*.html"))
    assert [p.name for p in written] == [
        f"海南日销品26版系统_{started:%Y-%m-%d}.html"
    ]
    win.close()


# ============ 启动装配（iims/main.py）============
# 登录与选项目都在 main.py：这里用桩替换对话框，验证装配分支（不进入事件循环）。


def _stub_main_dialog(result, *, password="", skipped=False, project=None):
    """构造一个替换 main.py 中对话框的桩类。"""

    class _Stub:
        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            return result

        def password(self):
            return password

        def skipped(self):
            return skipped

        def selected_project(self):
            return project

    return _Stub


def test_ensure_login_first_run_sets_password(qapp, project_dirs, monkeypatch):
    import iims.main as main_mod
    from iims.core import auth

    monkeypatch.setattr(
        main_mod, "SetPasswordDialog",
        _stub_main_dialog(QDialog.DialogCode.Accepted, password="pw123456"),
    )

    assert main_mod._ensure_login() is True
    assert auth.is_enabled() is True
    assert auth.verify_password("pw123456") is True


def test_ensure_login_first_run_skip_disables_and_continues(qapp, project_dirs, monkeypatch):
    """「暂不启用」= 继续使用但不设密码，且记录标记避免下次再打扰。"""
    import iims.main as main_mod
    from iims.core import auth

    monkeypatch.setattr(
        main_mod, "SetPasswordDialog",
        _stub_main_dialog(QDialog.DialogCode.Rejected, skipped=True),
    )

    assert main_mod._ensure_login() is True
    assert auth.is_configured() is True
    assert auth.is_enabled() is False


def test_ensure_login_first_run_cancel_quits(qapp, project_dirs, monkeypatch):
    """直接取消（非"暂不启用"）应退出程序。"""
    import iims.main as main_mod

    monkeypatch.setattr(
        main_mod, "SetPasswordDialog",
        _stub_main_dialog(QDialog.DialogCode.Rejected, skipped=False),
    )

    assert main_mod._ensure_login() is False


def test_ensure_login_login_dialog_required_when_enabled(qapp, project_dirs, monkeypatch):
    import iims.main as main_mod
    from iims.core import auth

    auth.set_password("pw123456")
    monkeypatch.setattr(
        main_mod, "LoginDialog", _stub_main_dialog(QDialog.DialogCode.Accepted)
    )
    assert main_mod._ensure_login() is True

    monkeypatch.setattr(
        main_mod, "LoginDialog", _stub_main_dialog(QDialog.DialogCode.Rejected)
    )
    assert main_mod._ensure_login() is False


def test_ensure_login_skips_dialog_when_disabled(qapp, project_dirs, monkeypatch):
    """已明确不启用密码时不应再弹任何对话框。"""
    import iims.main as main_mod
    from iims.core import auth

    auth.disable()
    monkeypatch.setattr(
        main_mod, "LoginDialog",
        _stub_main_dialog(QDialog.DialogCode.Rejected),
    )
    monkeypatch.setattr(
        main_mod, "SetPasswordDialog",
        _stub_main_dialog(QDialog.DialogCode.Rejected),
    )

    assert main_mod._ensure_login() is True


def test_choose_project_returns_selection(qapp, project_dirs, monkeypatch):
    import iims.main as main_mod

    project = project_dirs.create_project("甲项目", slug="p-0001")
    monkeypatch.setattr(
        main_mod, "ProjectPickerDialog",
        _stub_main_dialog(QDialog.DialogCode.Accepted, project=project),
    )

    assert main_mod._choose_project() == project


def test_choose_project_returns_none_on_cancel(qapp, project_dirs, monkeypatch):
    import iims.main as main_mod

    monkeypatch.setattr(
        main_mod, "ProjectPickerDialog", _stub_main_dialog(QDialog.DialogCode.Rejected)
    )

    assert main_mod._choose_project() is None


def test_offer_legacy_archive_moves_reports_on_yes(qapp, project_dirs, monkeypatch):
    import iims.main as main_mod
    from PySide6.QtWidgets import QMessageBox

    project = project_dirs.create_project("中免海南", slug="p-0001")
    config.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    legacy = config.REPORTS_DIR / "2026-09-13.html"
    legacy.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes
    )

    main_mod._offer_legacy_report_archive(project)

    assert (project_dirs.project_reports_dir("p-0001") / "2026-09-13.html").exists()
    assert not legacy.exists()


def test_offer_legacy_archive_keeps_reports_on_no(qapp, project_dirs, monkeypatch):
    import iims.main as main_mod
    from PySide6.QtWidgets import QMessageBox

    project = project_dirs.create_project("中免海南", slug="p-0001")
    config.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    legacy = config.REPORTS_DIR / "2026-09-13.html"
    legacy.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No
    )

    main_mod._offer_legacy_report_archive(project)

    assert legacy.exists()


def test_offer_legacy_archive_skips_when_project_has_reports(qapp, project_dirs, monkeypatch):
    """项目已有自己的报告时不再询问（避免每次启动都打扰）。"""
    import iims.main as main_mod
    from PySide6.QtWidgets import QMessageBox

    project = project_dirs.create_project("中免海南", slug="p-0001")
    own = project_dirs.project_reports_dir(project.slug)
    own.mkdir(parents=True, exist_ok=True)
    (own / "2026-09-14.html").write_text("x", encoding="utf-8")
    config.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    (config.REPORTS_DIR / "2026-09-13.html").write_text("x", encoding="utf-8")

    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: asked.append(a) or 0)

    main_mod._offer_legacy_report_archive(project)

    assert asked == []


def test_offer_legacy_archive_noop_without_reports_or_project(qapp, project_dirs, monkeypatch):
    """没有旧报告（或没有项目）时不弹询问框。"""
    import iims.main as main_mod
    from PySide6.QtWidgets import QMessageBox

    project = project_dirs.create_project("甲项目", slug="p-0001")
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: asked.append(a) or 0)

    main_mod._offer_legacy_report_archive(project)   # 无旧报告
    main_mod._offer_legacy_report_archive(None)      # 未选项目
    config.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    (config.REPORTS_DIR / "2026-09-13.html").write_text("x", encoding="utf-8")
    main_mod._offer_legacy_report_archive(None)      # 有旧报告但无项目

    assert asked == []


# ============ 数据存储目录（v0.3）============


def _stub_storage_dialog(result, layout):
    """替换 StorageDialog 的桩：只返回固定的 exec 结果与布局。"""

    class _Stub:
        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            return result

        def selected_layout(self):
            return layout

    return _Stub


def test_storage_dialog_defaults_to_default_layout(qapp):
    from iims.core import storage
    from iims.ui.storage_dialog import StorageDialog

    dlg = StorageDialog(first_run=True)

    assert dlg._default_radio.isChecked() is True
    assert dlg.selected_layout() == storage.default_layout()
    assert dlg._root_edit.isEnabled() is False
    assert "配置：" in dlg._preview.text()
    dlg.close()


def test_storage_dialog_custom_selection(qapp, tmp_path):
    from iims.core import storage
    from iims.ui.storage_dialog import StorageDialog

    dlg = StorageDialog(first_run=True)
    dlg._custom_radio.setChecked(True)
    dlg._root_edit.setText(str(tmp_path / "root"))

    layout = dlg.selected_layout()

    assert layout == storage.custom_layout(tmp_path / "root")
    assert dlg._root_edit.isEnabled() is True
    assert str(layout.data_dir) in dlg._preview.text()
    assert str(layout.reports_dir) in dlg._preview.text()
    dlg.close()


def test_storage_dialog_rejects_empty_custom(qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from iims.ui.storage_dialog import StorageDialog

    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warned.append(a))

    dlg = StorageDialog(first_run=True)
    dlg._custom_radio.setChecked(True)
    dlg._root_edit.setText("   ")
    dlg.accept()

    assert warned
    assert dlg.result() != QDialog.DialogCode.Accepted
    dlg.close()


def test_storage_dialog_accepts_writable_custom(qapp, tmp_path):
    from iims.ui.storage_dialog import StorageDialog

    dlg = StorageDialog(first_run=True)
    dlg._custom_radio.setChecked(True)
    dlg._root_edit.setText(str(tmp_path / "root"))
    dlg.accept()

    assert dlg.result() == QDialog.DialogCode.Accepted
    dlg.close()


def test_storage_dialog_preselects_custom_for_custom_current(qapp, tmp_path):
    """已是自定义布局时：预选自定义、预填根目录，并提示"重启生效"。"""
    from iims.core import storage
    from iims.ui.storage_dialog import StorageDialog

    current = storage.custom_layout(tmp_path / "root")
    dlg = StorageDialog(current=current, first_run=False)

    assert dlg._custom_radio.isChecked() is True
    assert dlg._root_edit.text() == str(tmp_path / "root")
    assert dlg.selected_layout() == current
    assert "重启" in dlg._hint.text()
    dlg.close()


def test_storage_dialog_warns_when_target_has_data(qapp, tmp_path):
    import json
    from iims.ui.storage_dialog import StorageDialog

    data_dir = tmp_path / "root" / "config"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "projects.json").write_text(
        json.dumps([{"slug": "p-0001", "name": "甲"}]), encoding="utf-8"
    )

    dlg = StorageDialog(first_run=True)
    dlg._custom_radio.setChecked(True)
    dlg._root_edit.setText(str(tmp_path / "root"))

    assert "1 个项目" in dlg._hint.text()
    dlg.close()


def test_project_picker_shows_storage_dir(qapp, project_dirs):
    from iims.core import storage
    from iims.ui.project_picker import ProjectPickerDialog

    dlg = ProjectPickerDialog()

    expected = str(storage.display_root(storage.default_layout()))
    assert expected in dlg._storage_label.text()
    dlg.close()


def test_project_picker_change_storage_saves(qapp, project_dirs, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QMessageBox
    from iims.core import storage
    from iims.ui.project_picker import ProjectPickerDialog
    import iims.ui.project_picker as picker_mod

    target = storage.custom_layout(tmp_path / "newroot")
    monkeypatch.setattr(
        picker_mod, "StorageDialog", _stub_storage_dialog(QDialog.DialogCode.Accepted, target)
    )
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)

    dlg = ProjectPickerDialog()
    dlg._change_storage_dir()

    assert storage.load() == target
    assert str(tmp_path / "newroot") in dlg._storage_label.text()
    dlg.close()


def test_project_picker_change_storage_cancel_keeps_settings(
    qapp, project_dirs, monkeypatch, tmp_path
):
    from iims.core import storage
    from iims.ui.project_picker import ProjectPickerDialog
    import iims.ui.project_picker as picker_mod

    target = storage.custom_layout(tmp_path / "newroot")
    monkeypatch.setattr(
        picker_mod, "StorageDialog", _stub_storage_dialog(QDialog.DialogCode.Rejected, target)
    )

    dlg = ProjectPickerDialog()
    dlg._change_storage_dir()

    assert storage.is_configured() is False
    dlg.close()


# ============ 启动装配：存储目录（iims/main.py）============


def test_ensure_storage_dir_first_run_applies_and_saves(qapp, project_dirs, monkeypatch, tmp_path):
    import iims.main as main_mod
    from iims.core import storage

    target = storage.custom_layout(tmp_path / "root")
    monkeypatch.setattr(
        main_mod, "StorageDialog", _stub_storage_dialog(QDialog.DialogCode.Accepted, target)
    )

    assert main_mod._ensure_storage_dir() is True
    assert storage.load() == target
    assert config.DATA_DIR == target.data_dir
    assert config.REPORTS_DIR == target.reports_dir
    assert config.DATA_DIR.is_dir()


def test_ensure_storage_dir_cancel_returns_false(qapp, project_dirs, monkeypatch, tmp_path):
    import iims.main as main_mod
    from iims.core import storage

    target = storage.custom_layout(tmp_path / "root")
    monkeypatch.setattr(
        main_mod, "StorageDialog", _stub_storage_dialog(QDialog.DialogCode.Rejected, target)
    )

    assert main_mod._ensure_storage_dir() is False
    assert storage.is_configured() is False


def test_ensure_storage_dir_reuses_saved_without_dialog(qapp, project_dirs, monkeypatch, tmp_path):
    """已保存过设置时不再弹窗，但仍要让路径生效。"""
    import iims.main as main_mod
    from iims.core import storage

    target = storage.custom_layout(tmp_path / "root")
    storage.save(target)

    def _boom(*args, **kwargs):
        raise AssertionError("已配置时不应再弹存储目录对话框")

    monkeypatch.setattr(main_mod, "StorageDialog", _boom)

    assert main_mod._ensure_storage_dir() is True
    assert config.DATA_DIR == target.data_dir
    assert config.REPORTS_DIR == target.reports_dir


def test_ensure_storage_dir_default_choice_keeps_legacy_paths(
    qapp, project_dirs, monkeypatch, tmp_path
):
    """选「默认位置」= 保持历史布局，不把老用户的数据搬走。"""
    import iims.main as main_mod
    from iims.core import storage

    monkeypatch.setattr(
        main_mod,
        "StorageDialog",
        _stub_storage_dialog(QDialog.DialogCode.Accepted, storage.default_layout()),
    )

    assert main_mod._ensure_storage_dir() is True
    assert storage.load() == storage.default_layout()
    assert config.DATA_DIR == config._default_data_dir()


# ============ 同一天多份报告的取舍（回归：项目改名会留下新旧两份）============


def test_main_window_history_prefers_current_project_name_on_same_day(qapp, project_dirs):
    """项目改名后同一天有两份报告：列表展示与当前项目名一致的那份。"""
    from iims.ui.main_window import MainWindow

    project = project_dirs.create_project("乙项目", slug="p-0001")
    own = project_dirs.project_reports_dir("p-0001")
    own.mkdir(parents=True, exist_ok=True)
    (own / "甲项目_2026-09-14.html").write_text("改名前的报告", encoding="utf-8")
    (own / "乙项目_2026-09-14.html").write_text("改名后的报告", encoding="utf-8")

    win = MainWindow(project=project)

    items = [win._history_list.item(i).text() for i in range(win._history_list.count())]
    assert items == ["乙项目_2026-09-14"]
    win.close()


def test_main_window_history_falls_back_to_newest_report(qapp, project_dirs):
    """两份都不匹配当前项目名时：取最近修改的那份（结果与 glob 顺序无关）。"""
    import os
    from iims.ui.main_window import MainWindow

    project = project_dirs.create_project("丙项目", slug="p-0001")
    own = project_dirs.project_reports_dir("p-0001")
    own.mkdir(parents=True, exist_ok=True)
    older = own / "甲_2026-09-14.html"
    newer = own / "乙_2026-09-14.html"
    older.write_text("old", encoding="utf-8")
    newer.write_text("new", encoding="utf-8")
    os.utime(older, (1_700_000_000, 1_700_000_000))
    os.utime(newer, (1_800_000_000, 1_800_000_000))

    win = MainWindow(project=project)

    items = [win._history_list.item(i).text() for i in range(win._history_list.count())]
    assert items == ["乙_2026-09-14"]
    win.close()


# ============ 项目配置包：导出/导入界面（v0.4）============


def _bundle_project(project_dirs, name, *, targets=("甲-1",), instance_password=""):
    """在当前数据目录里造一个项目 + 检查项。"""
    import iims.core.db_config as db_config

    project = project_dirs.create_project(name)
    directory = project_dirs.project_dir(project.slug)
    config.write_json_atomic(directory / "targets.json", [
        {"name": t, "url": f"https://{t}.example.com", "timeout_seconds": 5.0, "enabled": True}
        for t in targets
    ])
    if instance_password:
        config.write_json_atomic(directory / db_config.INSTANCES_FILENAME, [
            {"name": f"{name}-库", "kind": "mysql", "host": "10.0.0.1",
             "port": 3306, "username": "root", "password": instance_password},
        ])
    return project


def _stub_passphrase_dialog(passphrases):
    """按顺序返回口令的桩。"""
    remaining = list(passphrases)

    class _Stub:
        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            return QDialog.DialogCode.Accepted

        def passphrase(self):
            return remaining.pop(0) if remaining else ""

    return _Stub


def _stub_import_dialog(modes):
    class _Stub:
        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            return QDialog.DialogCode.Accepted

        def selected_modes(self):
            return dict(modes)

    return _Stub


def _stub_file_dialog(open_path=None, save_path=None):
    class _Stub:
        @staticmethod
        def getOpenFileName(*args, **kwargs):
            return (str(open_path or ""), "")

        @staticmethod
        def getSaveFileName(*args, **kwargs):
            return (str(save_path or ""), "")

    return _Stub


def test_export_dialog_defaults(qapp, project_dirs):
    from iims.ui.bundle_dialogs import BundleExportDialog

    current = _bundle_project(project_dirs, "甲项目")
    other = _bundle_project(project_dirs, "乙项目", targets=("乙-1",))

    dlg = BundleExportDialog(current=current, all_projects=[current, other])

    assert dlg._current_radio.isChecked() is True
    assert dlg._secrets_check.isChecked() is True          # 默认包含凭据（加密保存）
    assert dlg._path_edit.text().endswith(".iims.json")
    assert "甲项目" in dlg._path_edit.text()
    assert [p.slug for p in dlg.selected_projects()] == [current.slug]

    dlg._all_radio.setChecked(True)
    assert len(dlg.selected_projects()) == 2
    dlg.close()


def test_export_dialog_requires_matching_passphrase(qapp, project_dirs, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from iims.ui.bundle_dialogs import BundleExportDialog

    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warned.append(a[2]))

    current = _bundle_project(project_dirs, "甲项目")
    dlg = BundleExportDialog(current=current, all_projects=[current])

    dlg.accept()                                            # 没填口令
    assert dlg.result() != QDialog.DialogCode.Accepted
    assert any("口令" in text for text in warned)

    dlg._passphrase_edit.setText("pw1")
    dlg._confirm_edit.setText("pw2")
    dlg.accept()                                            # 两次不一致
    assert dlg.result() != QDialog.DialogCode.Accepted
    assert any("不一致" in text for text in warned)

    dlg._confirm_edit.setText("pw1")
    dlg.accept()
    assert dlg.result() == QDialog.DialogCode.Accepted
    assert dlg.collect()["passphrase"] == "pw1"
    dlg.close()


def test_export_dialog_without_current_disables_current_scope(qapp, project_dirs):
    from iims.ui.bundle_dialogs import BundleExportDialog

    other = _bundle_project(project_dirs, "乙项目")
    dlg = BundleExportDialog(current=None, all_projects=[other])

    assert dlg._current_radio.isEnabled() is False
    assert dlg._all_radio.isChecked() is True
    assert [p.slug for p in dlg.selected_projects()] == [other.slug]
    dlg.close()


def test_passphrase_dialog_rejects_empty(qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from iims.ui.bundle_dialogs import BundlePassphraseDialog

    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: None)
    dlg = BundlePassphraseDialog(hint="提示")
    dlg.accept()

    assert dlg.result() != QDialog.DialogCode.Accepted
    dlg._passphrase_edit.setText("pw")
    dlg.accept()
    assert dlg.result() == QDialog.DialogCode.Accepted
    assert dlg.passphrase() == "pw"
    dlg.close()


def test_import_dialog_mode_defaults_and_options(qapp, project_dirs, tmp_path):
    """id 命中 → 预选合并；仅同名 → 预选新建；全新 → 只能新建（下拉禁用）。"""
    from iims.core import project_bundle as pb
    from iims.ui.bundle_dialogs import BundleImportDialog

    local = _bundle_project(project_dirs, "甲项目", targets=("甲-1",))
    same_name = _bundle_project(project_dirs, "乙项目", targets=("乙-1",))
    bundle = pb.Bundle(
        projects=(
            pb.BundleProject(name="甲项目", project_id=local.project_id,
                             targets=(pb.Target(name="甲-1", url="https://a.example.com"),)),
            pb.BundleProject(name="乙项目", project_id="",
                             targets=(pb.Target(name="乙-1", url="https://b.example.com"),)),
            pb.BundleProject(name="全项目", project_id="brand-new",
                             targets=(pb.Target(name="新-1", url="https://c.example.com"),)),
        ),
        encrypted=True, contains_secrets=True, skipped=1,
    )
    plans = pb.classify(bundle)
    dlg = BundleImportDialog(bundle, plans)

    modes = dlg.selected_modes()
    assert modes[plans[0].key] == "merge"          # id 命中
    assert modes[plans[1].key] == "new"            # 仅同名
    assert modes[plans[2].key] == "new"            # 全新
    # 冲突行有 3 个选项，非冲突行被禁用
    assert dlg._combos[plans[0].key].count() == 3
    assert dlg._combos[plans[2].key].count() == 1
    assert dlg._combos[plans[2].key].isEnabled() is False
    # 摘要与警告
    assert "3 个项目" in dlg._summary.text()
    assert "数据库密码" in dlg._warning.text()
    assert "1 条非法项" in dlg._warning.text()
    dlg.close()


def test_import_dialog_overwrite_asks_for_confirmation(qapp, project_dirs, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from iims.core import project_bundle as pb
    from iims.ui.bundle_dialogs import BundleImportDialog

    local = _bundle_project(project_dirs, "甲项目", targets=("甲-1", "本地独有"))
    bundle = pb.Bundle(projects=(
        pb.BundleProject(name="甲项目", project_id=local.project_id,
                         targets=(pb.Target(name="甲-1", url="https://a.example.com"),)),
    ))
    plans = pb.classify(bundle)
    dlg = BundleImportDialog(bundle, plans)
    dlg._combos[plans[0].key].setCurrentIndex(
        dlg._combos[plans[0].key].findData("overwrite")
    )

    asked = []
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.No,
    )
    dlg.accept()

    assert asked and "整组替换" in asked[0]
    assert dlg.result() != QDialog.DialogCode.Accepted      # 选"否"则不关
    dlg.close()


def test_picker_export_disabled_without_projects(qapp, project_dirs):
    from iims.ui.project_picker import ProjectPickerDialog

    dlg = ProjectPickerDialog()
    assert dlg._export_btn.isEnabled() is False
    assert dlg._import_btn.isEnabled() is True              # 首次启动就要能导入
    dlg.close()


def test_picker_export_writes_encrypted_bundle(qapp, project_dirs, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QMessageBox
    from iims.core import project_bundle as pb
    from iims.ui.project_picker import ProjectPickerDialog
    import iims.ui.project_picker as picker_mod

    project = _bundle_project(project_dirs, "甲项目", targets=("甲-1", "甲-2"))
    package = tmp_path / "包.iims.json"

    class _ExportStub:
        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            return QDialog.DialogCode.Accepted

        def collect(self):
            return {"path": str(package), "passphrase": "pw", "include_secrets": True}

        def selected_projects(self):
            return [project]

    monkeypatch.setattr(picker_mod, "BundleExportDialog", _ExportStub)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)

    dlg = ProjectPickerDialog()
    dlg._export_bundle()

    assert package.exists()
    bundle = pb.read_bundle(package, passphrase="pw")
    assert [p.name for p in bundle.projects] == ["甲项目"]
    assert bundle.item_count() == 2
    dlg.close()


def test_picker_import_creates_project(qapp, project_dirs, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QMessageBox
    from iims.core import project_bundle as pb
    from iims.ui.project_picker import ProjectPickerDialog
    import iims.ui.project_picker as picker_mod

    source = _bundle_project(project_dirs, "甲项目", targets=("甲-1",))
    package = tmp_path / "包.iims.json"
    pb.export_bundle([source], package, passphrase="pw")
    project_dirs.delete_project(source.slug)                # 模拟"包来自别的机器"

    monkeypatch.setattr(picker_mod, "QFileDialog", _stub_file_dialog(open_path=package))
    # 加密包必须桩住口令对话框：离屏环境下真弹模态框会一直阻塞
    monkeypatch.setattr(picker_mod, "BundlePassphraseDialog", _stub_passphrase_dialog(["pw"]))
    monkeypatch.setattr(picker_mod, "BundleImportDialog", _stub_import_dialog({}))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)

    dlg = ProjectPickerDialog()
    dlg._import_bundle()

    names = [p.name for p in project_dirs.load_projects()]
    assert names == ["甲项目"]
    assert dlg.selected_slug() == project_dirs.load_projects()[0].slug
    dlg.close()


def test_picker_import_retries_passphrase(qapp, project_dirs, monkeypatch, tmp_path):
    """口令错一次后再输对：仍能导入。"""
    from PySide6.QtWidgets import QMessageBox
    from iims.core import project_bundle as pb
    from iims.ui.project_picker import ProjectPickerDialog
    import iims.ui.project_picker as picker_mod

    source = _bundle_project(project_dirs, "甲项目", targets=("甲-1",))
    package = tmp_path / "包.iims.json"
    pb.export_bundle([source], package, passphrase="对的")
    project_dirs.delete_project(source.slug)

    monkeypatch.setattr(picker_mod, "QFileDialog", _stub_file_dialog(open_path=package))
    monkeypatch.setattr(picker_mod, "BundlePassphraseDialog",
                        _stub_passphrase_dialog(["错的", "对的"]))
    monkeypatch.setattr(picker_mod, "BundleImportDialog", _stub_import_dialog({}))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)

    dlg = ProjectPickerDialog()
    dlg._import_bundle()

    assert [p.name for p in project_dirs.load_projects()] == ["甲项目"]
    dlg.close()


def test_picker_import_gives_up_after_attempts(qapp, project_dirs, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QMessageBox
    from iims.core import project_bundle as pb
    from iims.ui.project_picker import ProjectPickerDialog
    import iims.ui.project_picker as picker_mod

    source = _bundle_project(project_dirs, "甲项目", targets=("甲-1",))
    package = tmp_path / "包.iims.json"
    pb.export_bundle([source], package, passphrase="对的")
    project_dirs.delete_project(source.slug)

    monkeypatch.setattr(picker_mod, "QFileDialog", _stub_file_dialog(open_path=package))
    monkeypatch.setattr(picker_mod, "BundlePassphraseDialog",
                        _stub_passphrase_dialog(["错1", "错2", "错3"]))
    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warned.append(a[2]))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)

    dlg = ProjectPickerDialog()
    dlg._import_bundle()

    assert project_dirs.load_projects() == []
    assert any("次数过多" in text for text in warned)
    dlg.close()


def test_picker_import_broken_file_warns(qapp, project_dirs, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QMessageBox
    from iims.ui.project_picker import ProjectPickerDialog
    import iims.ui.project_picker as picker_mod

    bad = tmp_path / "坏.iims.json"
    bad.write_text("{ 不是 json", encoding="utf-8")
    monkeypatch.setattr(picker_mod, "QFileDialog", _stub_file_dialog(open_path=bad))
    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warned.append(a[2]))

    dlg = ProjectPickerDialog()
    dlg._import_bundle()

    assert warned and "JSON" in warned[0]
    dlg.close()


# ============ 导入即替代默认初始化（v0.4）============


def test_picker_import_replaces_auto_initialized_defaults(qapp, project_dirs, monkeypatch, tmp_path):
    """首次启动会先建默认项目；用户导入配置包后，这些默认项目应让位。"""
    from PySide6.QtWidgets import QMessageBox
    from iims.core import project_bundle as pb
    from iims.ui.project_picker import ProjectPickerDialog
    import iims.ui.project_picker as picker_mod

    defaults = project_dirs.initialize_projects()
    default_slugs = [p.slug for p in defaults.created]
    assert len(default_slugs) == 3

    source = _bundle_project(project_dirs, "外部项目", targets=("外-1",))
    package = tmp_path / "包.iims.json"
    pb.export_bundle([source], package, passphrase="pw")
    project_dirs.delete_project(source.slug)                # 模拟"包来自别的机器"

    monkeypatch.setattr(picker_mod, "QFileDialog", _stub_file_dialog(open_path=package))
    monkeypatch.setattr(picker_mod, "BundlePassphraseDialog", _stub_passphrase_dialog(["pw"]))
    monkeypatch.setattr(picker_mod, "BundleImportDialog", _stub_import_dialog({}))
    messages = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: messages.append(a[2]))

    dlg = ProjectPickerDialog(retire_on_import=default_slugs)
    dlg._import_bundle()

    assert [p.name for p in project_dirs.load_projects()] == ["外部项目"]
    for slug in default_slugs:
        assert not project_dirs.project_dir(slug).exists()
    assert any("默认项目" in text for text in messages), messages
    dlg.close()


def test_picker_import_keeps_default_that_was_overwritten(qapp, project_dirs, monkeypatch, tmp_path):
    """被本次导入覆盖过的默认项目**不能**让位——它就是导入目标，删了等于删结果。"""
    from PySide6.QtWidgets import QMessageBox
    import json as _json
    from iims.core import project_bundle as pb
    from iims.ui.project_picker import ProjectPickerDialog
    import iims.ui.project_picker as picker_mod

    defaults = project_dirs.initialize_projects()
    default_slugs = [p.slug for p in defaults.created]
    overwritten_slug = defaults.created[0].slug
    overwritten_name = defaults.created[0].name

    # 明文包：一个与默认项目同名（将被覆盖）+ 一个全新
    package = tmp_path / "混合.iims.json"
    package.write_text(_json.dumps({
        "format": pb.FORMAT, "format_version": pb.FORMAT_VERSION, "encrypted": False,
        "contains_secrets": False,
        "projects": [
            {"name": overwritten_name, "db_instances": [],
             "targets": [{"name": "覆盖项-1", "url": "https://o.example.com"}]},
            {"name": "全新项目", "db_instances": [],
             "targets": [{"name": "新-1", "url": "https://n.example.com"}]},
        ],
    }, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(picker_mod, "QFileDialog", _stub_file_dialog(open_path=package))
    monkeypatch.setattr(picker_mod, "BundleImportDialog",
                        _stub_import_dialog({overwritten_name: "overwrite"}))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)

    dlg = ProjectPickerDialog(retire_on_import=default_slugs)
    dlg._import_bundle()

    names = sorted(p.name for p in project_dirs.load_projects())
    # 被覆盖的那个默认项目保留（现在装的是包里的内容），其余两个默认项目让位
    assert names == sorted([overwritten_name, "全新项目"]), names
    assert project_dirs.project_dir(overwritten_slug).exists()
    contents = config.load_targets_from(
        project_dirs.project_dir(overwritten_slug) / "targets.json")
    assert [t.name for t in contents] == ["覆盖项-1"]
    dlg.close()


def test_picker_import_without_created_projects_keeps_defaults(qapp, project_dirs, monkeypatch, tmp_path):
    """导入只做了覆盖/合并（没新建）时不让位：那本身就已经"替代"过了。"""
    from PySide6.QtWidgets import QMessageBox
    import json as _json
    from iims.core import project_bundle as pb
    from iims.ui.project_picker import ProjectPickerDialog
    import iims.ui.project_picker as picker_mod

    defaults = project_dirs.initialize_projects()
    default_slugs = [p.slug for p in defaults.created]
    name = defaults.created[0].name

    package = tmp_path / "同名.iims.json"
    package.write_text(_json.dumps({
        "format": pb.FORMAT, "format_version": pb.FORMAT_VERSION, "encrypted": False,
        "contains_secrets": False,
        "projects": [{"name": name, "db_instances": [],
                      "targets": [{"name": "合并项", "url": "https://m.example.com"}]}],
    }, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(picker_mod, "QFileDialog", _stub_file_dialog(open_path=package))
    monkeypatch.setattr(picker_mod, "BundleImportDialog",
                        _stub_import_dialog({name: "merge"}))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)

    dlg = ProjectPickerDialog(retire_on_import=default_slugs)
    dlg._import_bundle()

    assert sorted(p.slug for p in project_dirs.load_projects()) == sorted(default_slugs)
    dlg.close()


def test_choose_project_forwards_retire_list(qapp, project_dirs, monkeypatch):
    """main.py 必须把本轮初始化的默认项目 slug 传给选择器。"""
    import iims.main as main_mod

    captured = {}

    class _Stub:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

        def exec(self):
            return QDialog.DialogCode.Rejected

        def selected_project(self):
            return None

    monkeypatch.setattr(main_mod, "ProjectPickerDialog", _Stub)

    assert main_mod._choose_project(["p-0001", "p-0002"]) is None
    assert captured.get("retire_on_import") == ["p-0001", "p-0002"]


# ============ 版本号展示（v0.5）============


def test_version_label_shows_full_version(qapp):
    from iims import version_string
    from iims.ui.about_dialog import version_label

    label = version_label()

    assert label.text() == f"IIMS v{version_string()}"
    assert "IIMS v" in label.toolTip()


def test_about_dialog_info_text(qapp):
    from iims import __version__, version_string
    from iims.ui.about_dialog import AboutDialog

    dialog = AboutDialog()
    text = dialog.info_text()

    assert f"v{version_string()}" in text
    assert f"发布版本 {__version__}" in text
    assert "Python：" in text
    assert "Qt：" in text
    assert "数据目录：" in text and "报告目录：" in text
    # 对话框里也确实渲染出来了
    assert version_string() in dialog._detail.text()
    dialog.close()


def test_about_dialog_copy_info_puts_text_on_clipboard(qapp):
    from iims.ui.about_dialog import AboutDialog

    dialog = AboutDialog()
    dialog.copy_info()

    clipboard_text = QApplication.clipboard().text()
    assert "IIMS v" in clipboard_text and "Python：" in clipboard_text
    dialog.close()


def test_main_window_shows_version_in_header_and_status_bar(qapp, project_dirs):
    from iims import version_string
    from iims.ui.main_window import MainWindow

    win = MainWindow()

    assert f"v{version_string()}" in win._subtitle.text()
    assert win._version_label.text() == f"IIMS v{version_string()}"
    win.close()


def test_main_window_has_about_menu(qapp, project_dirs, monkeypatch):
    from iims.ui.main_window import MainWindow

    opened = []
    import iims.ui.main_window as mw_mod

    class _StubAbout:
        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            opened.append(True)
            return QDialog.DialogCode.Accepted

    monkeypatch.setattr(mw_mod, "AboutDialog", _StubAbout)
    win = MainWindow()

    menus = [action.text() for action in win.menuBar().actions()]
    assert "帮助" in menus
    about = [a for a in win.menuBar().actions() if a.text() == "帮助"][0].menu().actions()
    assert [a.text() for a in about] == ["关于 IIMS"]

    about[0].trigger()
    assert opened == [True]
    win.close()


@pytest.mark.parametrize(
    "module_name,class_name",
    [
        ("iims.ui.storage_dialog", "StorageDialog"),
        ("iims.ui.login_dialog", "LoginDialog"),
        ("iims.ui.login_dialog", "SetPasswordDialog"),
        ("iims.ui.project_picker", "ProjectPickerDialog"),
    ],
)
def test_first_run_dialogs_show_version(qapp, project_dirs, module_name, class_name):
    """首次启动链路上的每个窗口都要能读到版本号（报障时用户还没进主界面）。"""
    import importlib

    from PySide6.QtWidgets import QLabel
    from iims import version_string

    dialog_class = getattr(importlib.import_module(module_name), class_name)
    dialog = dialog_class()

    labels = [w.text() for w in dialog.findChildren(QLabel)]
    assert f"IIMS v{version_string()}" in labels
    dialog.close()


def test_import_preview_shows_bundle_app_version(qapp, project_dirs, tmp_path):
    """导入预览要显示"这个包来自哪个版本"（app_version 在加密 payload 里）。"""
    from iims import version_string
    from iims.core import project_bundle as pb
    from iims.ui.bundle_dialogs import BundleImportDialog

    package = tmp_path / "包.iims.json"
    project = _bundle_project(project_dirs, "甲项目")
    pb.export_bundle([project], package, passphrase="pw")
    bundle = pb.read_bundle(package, passphrase="pw")
    assert bundle.app_version == version_string()

    dialog = BundleImportDialog(bundle, pb.classify(bundle))

    assert f"来自 IIMS v{version_string()}" in dialog._summary.text()
    dialog.close()
