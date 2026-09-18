# tests/test_server_report_merge.py
"""合并巡检报告：把主机巡检并进 HTTP/数据库巡检报告（风格以 HTTP 报告为标准）。

形态（用户拍板）：

1. **一个「一键巡检」按钮**跑齐三项（HTTP + DB + 主机），产出一份**合并报告**；
2. 主机部分按 HTTP 报告的样式：按类型分组 + `grid` 表格 + `badge` 结论 + `row-ok/warn/fail` 配色；
3. 现有「主机监控报告」（`/monitoring/report`）**保留**，不动它。

分工（**别再混**）：
- 报告渲染是**纯函数**问题 → 离线用例（`render_html` + 真写进 `host_metrics` 的摘）；
- 执行器编排（采主机、并进报告、单向降级）→ 真库 + 注入**假采集器**（绝不连 SSH）。

⚠️ 库必须建在 `paths.db_file()`：执行器按"现值"自开连接（见实施计划 Task 2 偏差记录）。
"""

from __future__ import annotations

import re
import time
from datetime import datetime

import pytest

from iims.core import auth as core_auth
from iims.core import secrets as core_secrets
from iims.core.models import InspectionReport, TargetCheck

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths, secretstore  # noqa: E402
from iims_server.dao import host_monitor as host_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402

_PASSWORD = "Secret123456"


def _seed_user(conn, username: str = "tester"):
    """库里的用户（执行器要 `User.id` 写审计；`triggered_by` 走 FK）。"""
    user = users_dao.get_by_username(conn, username)
    if user is None:
        user = users_dao.create(
            conn, username=username,
            password_record=core_auth.make_password_record(_PASSWORD),
            is_superadmin=True,
        )
    return user


@pytest.fixture(autouse=True)
def _master_key():
    """写一把主密钥到 `paths.secret_key_file()`：执行器要解密 SSH 凭据、报告要落盘。"""
    key = core_secrets.generate_key()
    path = paths.secret_key_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    core_secrets.write_key(path, key)
    return key


@pytest.fixture
def host_db(tmp_path):
    """已迁移的服务端库 + 一个项目（建在 `paths.db_file()`）。"""
    conn = db.connect(paths.db_file())
    db.migrate(conn)
    project = projects_dao.create(all_scope(), conn, name="合并报告项目")
    yield conn, project
    conn.close()


def _add_host(conn, slug: str, ip: str, *, type_: str = "应用服务器", enabled: bool = True) -> str:
    host_dao.upsert_asset(all_scope(), conn, slug, ip, type_, "腾讯云", "")
    if not enabled:
        conn.execute("UPDATE host_assets SET enabled = 0 WHERE scope = ? AND ip = ?", (slug, ip))
        conn.commit()
    return ip


def _put_metrics(conn, slug: str, ip: str, values: dict, *, at: str) -> None:
    """把一份"最新指标摘"写进 `host_metrics`（数值/文本都支持）。"""
    for name, value in values.items():
        numeric = float(value) if isinstance(value, (int, float)) else None
        text = None if numeric is not None else str(value)
        conn.execute(
            "INSERT INTO host_metrics(scope, ip, metric, value, text_value, collected_at) "
            "VALUES (?,?,?,?,?,?)",
            (slug, ip, name, numeric, text, at),
        )
    conn.commit()


def _norm(html: str) -> str:
    """去掉两处**合法的动态内容**再比对字节：生成时间、版本号。"""
    html = re.sub(r"生成时间[：:]?\s*[\d\-: ]+", "生成时间：T", html)
    return re.sub(r"IIMS v[\d.]+", "IIMS vX", html)


def _empty_http_report() -> InspectionReport:
    return InspectionReport(started_at=datetime(2026, 9, 18, 10, 0).astimezone())


_FULL_METRICS = {
    "system_type": "Linux",
    "kernel_version": "5.15.0-88-generic",
    "cpu_usage": 45.5,
    "memory_usage": 62.3,
    "disk_usage": 58.7,
    "inode_usage": 32.1,
    "cpu_loadavg": 1.25,
    "partition_usage": "/dev/sda1 45%\n/dev/sdb1 85%",
    "over_80_partitions": "/dev/sdb1 85.3%",
    "deployed_apps": "nginx, postgresql",
}


# ==================== 1. 纯渲染：主机分区 ====================


def test_render_html_shows_host_section_grouped_by_type(host_db):
    """主机分区：按类型分组的小标题 + 每台一行的 grid 表 + 结论徽标（HTTP 报告那套样式）。"""
    from iims.core.report import render_html
    from iims_server.executor import collect_hosts_for_report

    conn, project = host_db
    _add_host(conn, project.slug, "10.0.0.1")
    _put_metrics(conn, project.slug, "10.0.0.1", _FULL_METRICS, at="2026-09-18T09:00:00+08:00")

    hosts = collect_hosts_for_report(project.slug, conn)
    html = render_html(_empty_http_report(), None, project_name="合并报告项目", hosts=hosts)

    assert "主机巡检" in html
    assert 'class="grid"' in html                       # 与 HTTP 报告同款表格
    assert "badge" in html                              # 同款结论徽标
    assert re.search(r'<tr class="row-(ok|warn|fail)"', html), "主机行没有 row-* 配色"
    assert "10.0.0.1" in html
    assert "应用服务器" in html, "没有按主机类型分组的小标题"
    for label in ("CPU 使用率", "内存使用率", "磁盘使用率", "Inode", "各分区使用率", "已部署应用"):
        assert label in html, f"主机表里少了「{label}」列"
    assert "45.5" in html and "85" in html


def test_host_section_reports_degraded_collection_as_warning(host_db):
    """主机没采到（凭据坏 / SSH 不通）⇒ 报告里**如实说明**，而不是静默少一块。"""
    from iims.core.report import render_html
    from iims_server.executor import collect_hosts_for_report

    conn, project = host_db
    _add_host(conn, project.slug, "10.0.0.9")

    hosts = collect_hosts_for_report(project.slug, conn)
    html = render_html(_empty_http_report(), None, hosts=hosts)
    assert "未采集" in html, "没有说明主机指标缺失"


def test_host_section_marks_disk_warning(host_db):
    """磁盘超阈值的主机 → 行配色 warn + 数值可见（不改变可用性结论）。"""
    from iims.core.report import render_html
    from iims_server.executor import collect_hosts_for_report

    conn, project = host_db
    _add_host(conn, project.slug, "10.0.0.2")
    metrics = dict(_FULL_METRICS)
    metrics["disk_usage"] = 91.0
    metrics["over_80_partitions"] = "/dev/sdb1 91.0%"
    _put_metrics(conn, project.slug, "10.0.0.2", metrics, at="2026-09-18T09:00:00+08:00")

    html = render_html(
        _empty_http_report(), None,
        hosts=collect_hosts_for_report(project.slug, conn),
    )
    assert re.search(r'<tr class="row-warn"', html), "磁盘超阈值的主机行没标 warn"
    assert "91" in html


def test_hosts_param_is_optional_and_backward_compatible(host_db):
    """不传 `hosts` 时输出与原来**逐字一致**（桌面端 / CLI 的调用点一个字都不用改）。"""
    from iims.core.report import render_html

    before = render_html(_empty_http_report(), None, project_name="演示项目")
    after = render_html(_empty_http_report(), None, project_name="演示项目", hosts=None)
    assert _norm(before) == _norm(after)
    assert "主机巡检" not in after, "没传主机数据时不该冒出空的主机分区"


# ==================== 2. 执行器：一次跑齐三项 ====================


def _fake_collector(hosts, credentials_by_ip, **kwargs):
    """假采集器：每台主机返回 13 条成功指标（**绝不连真 SSH**）。"""
    from iims_server.collector.ssh_collector import COLLECTION_COMMANDS, MetricResult

    return {
        host.ip: [
            MetricResult(ip=host.ip, metric=spec.name, value=11.0) for spec in COLLECTION_COMMANDS
        ]
        for host in hosts
    }


def _fake_http_engine(kind, items, should_stop, progress=None):
    return InspectionReport(
        started_at=datetime.now().astimezone(),
        checks=[TargetCheck(target=item, verdict="ok") for item in items],
    )


def _wait(executor, run_id, conn, *, timeout=5.0):
    deadline = time.monotonic() + timeout
    row = None
    while time.monotonic() < deadline:
        row = executor.get_run(run_id, all_scope(), conn=conn)
        if row["status"] != "running":
            return row
        time.sleep(0.02)
    raise AssertionError(f"run_id={run_id} 没跑完：{dict(row) if row else None}")


class _Target:
    name = "门户系统-首页"
    url = "https://x/"
    expected_status = None
    timeout_seconds = 1.0
    enabled = True
    note = ""
    skip_verify = True


def test_executor_collects_hosts_and_merges_into_report(host_db, monkeypatch):
    """一次一键巡检：HTTP 检查项 + 主机指标**都**进同一份报告。"""
    from iims_server import executor

    conn, project = host_db
    user = _seed_user(conn)
    _add_host(conn, project.slug, "10.0.0.3")
    host_dao.upsert_credential(
        all_scope(), conn, project.slug, username="root", password="pw", key_path=None,
        master_key=secretstore.load_master_key(),
    )
    monkeypatch.setattr(
        executor, "_load_items", lambda slug, kind, conn: [] if kind == "db" else [_Target()]
    )
    monkeypatch.setattr(executor, "_run_core", _fake_http_engine)
    monkeypatch.setattr("iims_server.host_collect.collect_all_hosts", _fake_collector)

    run_id = executor.start_run(project.slug, "http", user, conn=conn)
    row = _wait(executor, run_id, conn)
    assert row["status"] == "ok", dict(row)

    html = (paths.data_dir() / row["report_path"]).read_text(encoding="utf-8")
    assert "门户系统" in html, "HTTP 部分丢了"
    assert "主机巡检" in html and "10.0.0.3" in html, "主机部分没并进报告"


def test_executor_host_failure_degrades_one_way(host_db, monkeypatch):
    """主机采集失败（凭据缺失）**不**把整轮判成 fail：HTTP 结论保留，主机部分如实说明。"""
    from iims_server import executor

    conn, project = host_db
    user = _seed_user(conn)
    _add_host(conn, project.slug, "10.0.0.4")
    # **不配** SSH 凭据 ⇒ CredentialUnavailable

    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_Target()])
    monkeypatch.setattr(executor, "_run_core", _fake_http_engine)

    run_id = executor.start_run(project.slug, "http", user, conn=conn)
    row = _wait(executor, run_id, conn)
    assert row["status"] == "ok", f"主机采集失败不该把整轮判成 fail：{dict(row)}"
    html = (paths.data_dir() / row["report_path"]).read_text(encoding="utf-8")
    assert "门户系统" in html
    assert "主机" in html and ("凭据" in html or "未采集" in html or "失败" in html), (
        "主机部分没如实说明失败原因"
    )
