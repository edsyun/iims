"""db_models 模块离线测试：序列化容错、字段校验、结果计数。"""

from datetime import datetime

import pytest

from iims_server.core.db_models import (
    DbCheck,
    DbInstance,
    DbInspectionReport,
    SlowSqlEntry,
    validate_instance,
)


def _instance(**overrides) -> DbInstance:
    data = dict(name="门户系统-主库", kind="mysql", host="10.0.0.1", port=3306)
    data.update(overrides)
    return DbInstance(**data)


# ---------------- DbInstance 序列化 ----------------

def test_to_dict_roundtrip():
    inst = DbInstance(
        name="门户系统-主库",
        kind="mysql",
        host="10.0.0.1",
        port=3306,
        username="ops",
        password="secret",
        database="portal",
        timeout_seconds=3.5,
        enabled=False,
        note="主库",
    )
    assert DbInstance.from_dict(inst.to_dict()) == inst


def test_from_dict_missing_fields_use_defaults():
    inst = DbInstance.from_dict({"name": "数据系统-缓存", "kind": "redis", "host": "10.0.0.2", "port": 6379})
    assert inst.username == ""
    assert inst.password == ""
    assert inst.database == ""
    assert inst.timeout_seconds == 5.0
    assert inst.enabled is True
    assert inst.note == ""


def test_from_dict_missing_port_falls_back_to_kind_default():
    inst = DbInstance.from_dict({"name": "n", "kind": "redis", "host": "h"})
    assert inst.port == 6379


def test_from_dict_coerces_types():
    inst = DbInstance.from_dict(
        {"name": "n", "kind": "mysql", "host": "h", "port": "3306", "timeout_seconds": "2.5"}
    )
    assert inst.port == 3306
    assert inst.timeout_seconds == 2.5


def test_from_dict_invalid_port_raises():
    with pytest.raises((TypeError, ValueError)):
        DbInstance.from_dict({"name": "n", "kind": "mysql", "host": "h", "port": "not-a-port"})


# ---------------- validate_instance ----------------

def test_validate_instance_ok_returns_empty_string():
    assert validate_instance(_instance()) == ""


def test_validate_instance_requires_name():
    assert validate_instance(_instance(name="   ")) != ""


def test_validate_instance_rejects_unknown_kind():
    assert validate_instance(_instance(kind="oracle")) != ""


def test_validate_instance_requires_host():
    assert validate_instance(_instance(host="")) != ""


def test_validate_instance_port_bounds():
    assert validate_instance(_instance(port=0)) != ""
    assert validate_instance(_instance(port=65536)) != ""
    assert validate_instance(_instance(port=True)) != ""
    assert validate_instance(_instance(port=65535)) == ""


def test_validate_instance_timeout_must_be_positive():
    assert validate_instance(_instance(timeout_seconds=0)) != ""
    assert validate_instance(_instance(timeout_seconds=-1)) != ""
    assert validate_instance(_instance(timeout_seconds="x")) != ""
    assert validate_instance(_instance(timeout_seconds=0.5)) == ""


def test_validate_instance_name_unique_when_existing_given():
    existing = [_instance(name="门户系统-主库")]
    assert validate_instance(_instance(name="门户系统-主库"), existing) != ""
    assert validate_instance(_instance(name="门户系统-备库"), existing) == ""


# ---------------- DbCheck ----------------

def test_db_check_is_ok_and_has_warning():
    ok = DbCheck(instance=_instance(), verdict="ok")
    assert ok.is_ok() is True
    assert ok.has_warning() is False

    warned = DbCheck(instance=_instance(), verdict="ok", warnings=["连接数使用率已达 85%，接近上限"])
    assert warned.is_ok() is True
    assert warned.has_warning() is True

    failed = DbCheck(instance=_instance(), verdict="fail", messages=["连接被拒绝"])
    assert failed.is_ok() is False
    assert failed.has_warning() is False


def test_db_check_defaults():
    check = DbCheck(instance=_instance(), verdict="ok")
    assert check.elapsed_ms is None
    assert check.version is None
    assert check.metrics == {}
    assert check.warnings == []
    assert check.messages == []


def test_db_check_metrics_keep_insertion_order():
    check = DbCheck(
        instance=_instance(),
        verdict="ok",
        metrics={"连接数使用率": "42/100（42%）", "数据容量": "3.2 GB"},
    )
    assert list(check.metrics) == ["连接数使用率", "数据容量"]


# ---------------- 慢 SQL 明细（SlowSqlEntry / DbCheck.slow_queries） ----------------

def test_db_check_slow_queries_default_empty():
    check = DbCheck(instance=_instance(), verdict="ok")
    assert check.slow_queries == []
    assert check.has_slow_queries() is False


def test_slow_sql_entry_defaults():
    entry = SlowSqlEntry()
    assert entry.sql_template == ""
    assert entry.schema == ""
    assert entry.count == 0
    assert entry.avg_ms == 0.0
    assert entry.max_ms == 0.0
    assert entry.rows_examined == 0
    assert entry.rows_sent == 0
    assert entry.first_seen is None


def test_slow_sql_entries_do_not_affect_verdict_or_warning():
    """慢 SQL 明细与 warnings 解耦：只有明细、无 warnings 时不算预警。"""
    check = DbCheck(
        instance=_instance(),
        verdict="ok",
        slow_queries=[SlowSqlEntry(sql_template="SELECT 1", count=1, avg_ms=1500.0)],
    )
    assert check.is_ok() is True
    assert check.has_warning() is False
    assert check.has_slow_queries() is True


def test_db_report_warn_count_ignores_slow_queries():
    """报告级容量预警计数只看 warnings，慢 SQL 明细不参与。"""
    report = DbInspectionReport(started_at=datetime(2026, 9, 10, 2, 0, 0))
    report.checks = [
        DbCheck(instance=_instance(), verdict="ok",
                slow_queries=[SlowSqlEntry(sql_template="SELECT 1", count=1)]),
    ]
    assert report.warn_count() == 0
    assert report.ok_count() == 1


# ---------------- DbInspectionReport ----------------

def test_db_report_counts():
    report = DbInspectionReport(started_at=datetime(2026, 9, 10, 2, 0, 0))
    report.checks = [
        DbCheck(instance=_instance(), verdict="ok"),
        DbCheck(instance=_instance(), verdict="ok", warnings=["w"]),
        DbCheck(instance=_instance(), verdict="fail", messages=["e"]),
    ]
    assert report.total() == 3
    assert report.ok_count() == 2
    assert report.fail_count() == 1
    assert report.warn_count() == 1


def test_db_report_empty_defaults():
    report = DbInspectionReport(started_at=datetime(2026, 9, 10, 2, 0, 0))
    assert report.total() == 0
    assert report.finished_at is None
    assert report.stopped is False


def test_dbcheck_prometheus_metrics_default_is_empty():
    check = DbCheck(instance=_instance(), verdict="ok")
    assert check.prometheus_metrics == {}


def test_dbcheck_prometheus_metrics_instances_are_isolated():
    first = DbCheck(instance=_instance(), verdict="ok")
    first.prometheus_metrics["mysql_up"] = "1"
    assert DbCheck(instance=_instance(), verdict="ok").prometheus_metrics == {}


def test_dbcheck_prometheus_metrics_does_not_affect_verdict():
    check = DbCheck(
        instance=_instance(),
        verdict="ok",
        prometheus_metrics={"mysql_up": "1"},
    )
    assert check.is_ok()
    assert not check.has_warning()
