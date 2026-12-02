# tests/test_server_report_merge.py
"""合并巡检报告：把主机巡检并进 HTTP/数据库巡检报告（风格以 HTTP 报告为标准）。

形态（用户拍板）：

1. **一个「一键巡检」按钮**跑齐三项（HTTP + DB + 主机），产出一份**合并报告**；
2. 主机部分**按类型分组**渲染：顶部是 `grid` 汇总表，明细**一台主机一张卡片**
   （指标网格 + `badge` 结论 + `host-ok/warn/fail` 配色）。**改回 17 列宽表是退回已修的 bug**：
   实测 1670px 宽而正文只有 960px，`main{overflow:hidden}` 会把右半边直接裁掉，
   多行清单还会把单行撑到 900px 以上（见 `report._HOST_CARD_ROWS`）；
3. 现有「主机监控报告」（`/monitoring/report`）**保留**，不动它。

分工（**别再混**）：
- 报告渲染是**纯函数**问题 → 离线用例（`render_html` + 真写进 `host_metrics` 的摘）；
- 执行器编排（采主机、并进报告、单向降级）→ 真库 + 注入**假采集器**（绝不连 SSH）。

⚠️ 库必须建在 `paths.db_file()`：执行器按"现值"自开连接（见实施计划 Task 2 偏差记录）。
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta

import pytest

from iims_server.core import auth as core_auth
from iims_server.core import secrets as core_secrets
from iims_server.core.models import InspectionReport, TargetCheck

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, executor, paths, secretstore  # noqa: E402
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
    """主机分区：按类型分组的小标题 + **每台一张卡片**（指标网格）+ 结论徽标。

    历史：明细曾是 17 列宽表 —— 实测 1670px，而正文容器只有 960px 且
    `main{overflow:hidden}`，右半边（分区 / 未自启 / 应用）被**直接裁掉**；
    多行清单还把单行撑到 900px 以上。所以改成一台一张卡片（见 `report._HOST_CARD_ROWS`）。
    """
    from iims_server.core.report import _HOST_COLUMNS, render_html
    from iims_server.executor import collect_hosts_for_report

    conn, project = host_db
    _add_host(conn, project.slug, "10.0.0.1")
    _put_metrics(conn, project.slug, "10.0.0.1", _FULL_METRICS, at="2026-09-18T09:00:00+08:00")

    hosts = collect_hosts_for_report(project.slug, conn)
    html = render_html(_empty_http_report(), None, project_name="合并报告项目", hosts=hosts)

    assert "主机巡检" in html
    assert 'class="grid summary"' in html                # 顶部汇总表仍复用既有表格样式
    assert 'class="host-metrics"' in html                # 明细 = 卡片里的指标网格
    assert "badge" in html                               # 同款结论徽标
    assert re.search(r'<section class="host-card host-(ok|warn|fail)"', html), "主机卡片没有 host-* 配色"
    assert html.count('<section class="host-card') == 1, "卡片数应等于主机数"
    assert "10.0.0.1" in html
    assert "应用服务器" in html, "没有按主机类型分组的小标题"
    # 16 个采集指标的中文表头**一个都不能少**（布局清单与 `_HOST_COLUMNS` 的漂移另有守卫）
    for _name, label in _HOST_COLUMNS:
        assert label in html, f"主机卡片里少了「{label}」列"
    for label in ("CPU 使用率", "内存使用率", "磁盘使用率", "Inode", "各分区使用率", "已部署应用"):
        assert label in html, f"主机表里少了「{label}」列"
    assert "45.5" in html and "85" in html


def test_host_section_reports_degraded_collection_as_warning(host_db):
    """主机没采到（凭据坏 / SSH 不通）⇒ 报告里**如实说明**，而不是静默少一块。"""
    from iims_server.core.report import render_html
    from iims_server.executor import collect_hosts_for_report

    conn, project = host_db
    _add_host(conn, project.slug, "10.0.0.9")

    hosts = collect_hosts_for_report(project.slug, conn)
    html = render_html(_empty_http_report(), None, hosts=hosts)
    assert "未采集" in html, "没有说明主机指标缺失"


def test_host_section_marks_disk_warning(host_db):
    """磁盘超阈值的主机 → 卡片配色 warn + 数值可见（不改变可用性结论）。"""
    from iims_server.core.report import render_html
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
    assert re.search(r'<section class="host-card host-warn"', html), "磁盘超阈值的主机卡片没标 warn"
    assert "91" in html


def test_host_card_folds_long_lists_and_keeps_full_text_in_title(host_db):
    """长清单（应用 / 分区 / 未自启）在卡片里**折叠**，全文进 `title`——行高因此有界。"""
    from iims_server.core.report import render_html
    from iims_server.executor import collect_hosts_for_report

    conn, project = host_db
    _add_host(conn, project.slug, "10.0.0.3")
    apps = [f"svc{i:02d}.service" for i in range(12)]
    partitions = [f"/dev/sd{i} 40G 36G 2G 85% /data{i}" for i in range(9)]
    _put_metrics(
        conn, project.slug, "10.0.0.3",
        {
            "deployed_apps": "\n".join(apps),
            "over_80_partitions": "\n".join(partitions),
            "autostart_missing": "firewalld.service\nhttpd.service",
        },
        at="2026-09-18T09:00:00+08:00",
    )

    html = render_html(_empty_http_report(), None, hosts=collect_hosts_for_report(project.slug, conn))

    assert "等 12 项" in html, "超长应用清单没有折叠"
    assert "等 9 个分区" in html, "超长分区清单没有折叠"
    # 折叠**不丢信息**：被折掉的项仍能从悬停全文里读到
    assert 'title="svc00.service' in html, "折叠后的悬停全文丢了"
    assert "svc11.service" in html, "被折掉的应用没进悬停全文"
    assert "/data8" not in html, "分区悬停全文里混进了 df 整行"
    assert "/dev/sd8 85%" in html, "被折掉的分区没进悬停全文"
    # systemd 的 `.service` 后缀是纯噪声：正文去掉，悬停全文保留原文
    assert ">svc00、svc01" in html
    assert "svc00.service" in html


def test_host_over_80_partitions_is_not_the_raw_df_row(host_db):
    """`超 80% 分区` 只渲染「分区 使用率」，不再把 `df` 整行塞进报告。"""
    from iims_server.core.report import render_html
    from iims_server.executor import collect_hosts_for_report

    conn, project = host_db
    _add_host(conn, project.slug, "10.0.0.4")
    _put_metrics(
        conn, project.slug, "10.0.0.4",
        {"over_80_partitions": "/dev/sdb1 40G 36G 2G 91% /data"},
        at="2026-09-18T09:00:00+08:00",
    )

    html = render_html(_empty_http_report(), None, hosts=collect_hosts_for_report(project.slug, conn))

    assert "/dev/sdb1 91%" in html
    assert "40G" not in html and "36G" not in html, "df 整行仍然漏进报告"


def test_host_card_shows_the_verdict_reason(host_db):
    """卡头写出容量命中的**原因**（`host_verdict().detail`），结论仍是现算、不落库。"""
    from iims_server.core.report import render_html
    from iims_server.executor import collect_hosts_for_report

    conn, project = host_db
    _add_host(conn, project.slug, "10.0.0.5")
    _put_metrics(
        conn, project.slug, "10.0.0.5",
        {"memory_usage": 86.0, "partition_usage": "/ 58%"},
        at="2026-09-18T09:00:00+08:00",
    )

    html = render_html(_empty_http_report(), None, hosts=collect_hosts_for_report(project.slug, conn))

    assert '<div class="host-note">内存 86% ≥ 80%</div>' in html
    assert "/ 58%" in html, "分区使用率没渲染"


def test_host_card_layout_covers_every_collected_metric():
    """卡片布局清单（短指标排布 + 整行长清单）**恰好**覆盖 `_HOST_COLUMNS` 的全部 key。

    `_HOST_COLUMNS` 已经钉住"与服务端采集清单不许漂移"；这条再钉住"每个采集到的指标
    都真的会出现在卡片里、且只出现一次"——少一个就是报告缺数据，多一个就是渲染重复。
    """
    from iims_server.core.report import _HOST_CARD_ROWS, _HOST_CARD_WIDE, _HOST_COLUMNS

    keys = [key for row in _HOST_CARD_ROWS for key in row] + list(_HOST_CARD_WIDE)
    assert len(keys) == len(set(keys)), f"卡片布局里有重复指标：{keys}"
    assert set(keys) == {name for name, _label in _HOST_COLUMNS}


def test_hosts_param_is_optional_and_backward_compatible(host_db):
    """不传 `hosts` 时输出与原来**逐字一致**（桌面端 / CLI 的调用点一个字都不用改）。"""
    from iims_server.core.report import render_html

    before = render_html(_empty_http_report(), None, project_name="演示项目")
    after = render_html(_empty_http_report(), None, project_name="演示项目", hosts=None)
    assert _norm(before) == _norm(after)
    assert "主机巡检" not in after, "没传主机数据时不该冒出空的主机分区"


# ==================== 2. 执行器：一次跑齐三项 ====================


def _fake_collector(hosts, credentials_by_ip, **kwargs):
    """假采集器：每台主机返回 16 条成功指标（**绝不连真 SSH**）。"""
    from iims_server.collector.ssh_collector import COLLECTION_COMMANDS, MetricResult

    return {
        host.ip: [
            MetricResult(ip=host.ip, metric=spec.name, value=11.0) for spec in COLLECTION_COMMANDS
        ]
        for host in hosts
    }


def _fake_http_engine(kind, items, should_stop, **kw):
    report = InspectionReport(
        started_at=datetime.now().astimezone(),
        checks=[TargetCheck(target=item, verdict="ok") for item in items],
    )
    return _wrap(kind, report)


def _wrap(kind: str, http: InspectionReport, db=None):
    """按执行器的契约包成 `RunResults`（`_run_core` 的返回值）。"""
    from iims_server.executor import RunResults

    return RunResults(kind=kind, http=http, db=db)


def _fake_http_report() -> InspectionReport:
    """HTTP 部分的空报告（DB 主视图时报告仍要有一个 HTTP 占位）。"""
    return InspectionReport(started_at=datetime.now().astimezone())


def _fake_engine(kind: str, items: list, should_stop, **kw):
    """假引擎：按执行器的契约返回 `RunResults`。

    一键巡检会**先后调用它一次**（HTTP 检查项当 `items`、数据库实例当 `db_items`），
    两部分都从入参造出来 —— 这样"三部分都跑过"才是被这条用例真正验证的事。
    """
    from tests.test_server_inspection import _db_check as _make_db_check
    from tests.test_server_inspection import _db_report as _make_db_report

    db_items = list(kw.get("db_items") or [])
    db_report = (
        _make_db_report(
            [
                _make_db_check(name=item.name, verdict=getattr(item, "_verdict", "ok"))
                for item in db_items
            ]
        )
        if db_items
        else None
    )
    http_report = InspectionReport(
        started_at=datetime.now().astimezone(),
        checks=[TargetCheck(target=item, verdict="ok") for item in items],
    )
    return _wrap(kind, http_report, db=db_report)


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
    """`core.models.Target` 的最小替身。

    **必须带 `to_dict()`**：执行器把逐项结果落库时用它序列化（真 `Target` 是个 dataclass，
    本来就带这个方法）——替身少一个真实现有的方法会让"落库"这条路径直接炸。
    """

    name = "门户系统-首页"
    url = "https://x/"
    expected_status = None
    timeout_seconds = 1.0
    enabled = True
    note = ""
    skip_verify = True

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "url": self.url,
            "expected_status": self.expected_status,
            "timeout_seconds": self.timeout_seconds,
            "enabled": self.enabled,
            "note": self.note,
            "skip_verify": self.skip_verify,
        }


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


# ==================== 3. 每轮结果落库 + 报告从 DB 重建 ====================
#
# 为什么必须做（v1.0 §8.1 的原始要求）：报告文件是**按项目 + 日期**落盘的
# （`<项目名>_<日期>.html`，与桌面端一致）。同一天跑两轮，第二轮的**报告内容**当然更新，
# 但第一轮的 `report_path` 指向的还是**同一个文件** —— 于是"点开的是最新那份"。
# 设计文档对 `GET /runs/{id}/report` 的要求是"**从 DB 重建**后渲染，永久有效"，
# 正是为了"通知说异常 2 项、点开却是正常"这类事故。本组用例钉住这条。


def _runs_table():
    from iims_server.dao import inspection_runs as runs_dao

    return runs_dao


def test_run_report_is_rebuilt_from_db_not_overwritten_file(
    host_db, monkeypatch, server_app_for_reports
):
    """**核心**：同一天跑两轮，第一轮的 `/runs/<id>/report` 仍是**它自己**的结论。

    两轮的报告在**磁盘上同名**（按日覆盖，与桌面端一致）—— 正是靠"从 DB 重建"才不会串。
    """
    from iims_server import executor

    conn, project = host_db
    user = _seed_user(conn)

    # 第 1 轮：1 个检查项，结论 ok
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [] if kind == "db" else [_Target()])
    monkeypatch.setattr(executor, "_run_core", _fake_http_engine)
    first = executor.start_run(project.slug, "http", user, conn=conn)
    assert _wait(executor, first, conn)["status"] == "ok"

    # 第 2 轮：同一个检查项，结论 fail（同一天！）
    def failing_engine(kind, items, should_stop, **kw):
        from tests.test_server_inspection import _db_check, _db_report

        http = InspectionReport(
            started_at=datetime.now().astimezone(),
            checks=[TargetCheck(target=item, verdict="fail", messages=["连不上"]) for item in items],
        )
        db_items = list(kw.get("db_items") or [])
        db = (
            _db_report([_db_check(name=item.name) for item in db_items]) if db_items else None
        )
        return _wrap(kind, http, db=db)

    monkeypatch.setattr(executor, "_run_core", failing_engine)
    second = executor.start_run(project.slug, "http", user, conn=conn)
    assert _wait(executor, second, conn)["status"] == "fail"

    # 磁盘上确实只有一份文件（按日覆盖——这是**有意的**桌面端口径）
    files = sorted(p.name for p in (paths.reports_dir() / project.slug).glob("*.html"))
    assert len(files) == 1, files

    # 但从 DB 重建后：第 1 轮仍然是"正常"，第 2 轮是"异常"
    first_html = server_app_for_reports(conn, first)
    second_html = server_app_for_reports(conn, second)
    assert "异常 0" in first_html, "第一轮的报告被第二轮的结论串了"
    assert "异常 1" in second_html
    assert "连不上" in second_html and "连不上" not in first_html


def test_db_run_results_are_persisted_and_rebuilt(
    host_db, server_app_for_reports, monkeypatch
):
    """数据库轮的逐项结论（版本/指标/预警/结论）落库，重建后仍在报告里。"""
    from iims_server import executor

    conn, project = host_db
    user = _seed_user(conn)

    monkeypatch_engine = lambda kind, items, should_stop, **kw: _wrap(
        kind, _fake_http_report(), db=_db_report_two_instances()
    )
    executor_run = _persist_run_via_executor(
        executor, monkeypatch, conn, project.slug, user, monkeypatch_engine,
        kind="db", items=[],
    )
    assert _wait(executor, executor_run, conn)["status"] == "fail"  # 有一台异常

    html = server_app_for_reports(conn, executor_run, kind="db")
    assert "数据库巡检" in html
    assert "8.0.36" in html, "实例版本没落库/没重建"
    assert "缓存系统-甲" in html or "缓存系统" in html
    assert "85" in html, "容量预警没重建出来"


def test_rebuild_is_byte_identical_to_the_written_file(
    host_db, server_app_for_reports, monkeypatch
):
    """自包含 HTML ⇒ 从 DB 重建的那份必须与**当时落盘的那份逐字一致**。"""
    from iims_server import executor

    conn, project = host_db
    user = _seed_user(conn)
    run_id = _persist_run_via_executor(
        executor, monkeypatch, conn, project.slug, user, _fake_http_engine
    )
    row = _wait(executor, run_id, conn)

    on_disk = (paths.data_dir() / row["report_path"]).read_text(encoding="utf-8")
    rebuilt = server_app_for_reports(conn, run_id)
    import difflib

    diff = "\n".join(
        list(
            difflib.unified_diff(
                _norm(rebuilt).splitlines(), _norm(on_disk).splitlines(),
                "rebuilt", "on_disk", lineterm="", n=1,
            )
        )[:20]
    )
    assert _norm(rebuilt) == _norm(on_disk), f"重建的报告与落盘的不一致：\n{diff}"


def test_legacy_run_without_results_falls_back_to_the_file(
    host_db, server_client_for_reports
):
    """v10 之前的**老轮次**（没有 `item_result` 行）仍能下载到当天那份文件，不是 404。

    这条走**端点**而不是 `read_run_report`：回落逻辑在路由里
    （`read_run_report` 返回 None ⇒ 用磁盘文件）。
    """
    from tests.conftest import extract_csrf

    conn, project = host_db
    run_id = _runs_table().create(
        slug=project.slug, kind="http", triggered_by=_seed_user(conn).username, conn=conn,
    )
    assert run_id > 0
    report_dir = paths.reports_dir() / project.slug
    report_dir.mkdir(parents=True, exist_ok=True)
    legacy = report_dir / "旧报告_2026-09-18.html"
    legacy.write_text("<html><body>legacy</body></html>", encoding="utf-8")
    conn.execute(
        "UPDATE inspection_run SET status='ok', finished_at='2026-09-18T10:00:00+08:00', "
        "report_path=? WHERE id=?",
        (f"reports/{project.slug}/{legacy.name}", run_id),
    )
    conn.commit()

    # 登录超管（下载路由要过认证 + scope，未登录会 303 到 /login）
    user = _seed_user(conn, "legacy-admin")
    token = extract_csrf(server_client_for_reports.get("/login").text)
    server_client_for_reports.post(
        "/login",
        data={"username": user.username, "password": _PASSWORD, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )

    resp = server_client_for_reports.get(f"/runs/{run_id}/report")
    assert resp.status_code == 200, resp.text
    assert "legacy" in resp.text


def test_report_endpoint_serves_rebuilt_html(
    host_db, server_client_for_reports, monkeypatch
):
    """HTTP 端点：`/runs/<id>/report` 返回**从 DB 重建**的那份（附件下载）。"""
    from tests.conftest import extract_csrf

    from iims_server import executor

    conn, project = host_db
    user = _seed_user(conn)

    # 登录（超管）：下载路由要过认证与 scope，未登录会 303 到 /login
    token = extract_csrf(server_client_for_reports.get("/login").text)
    server_client_for_reports.post(
        "/login",
        data={"username": user.username, "password": _PASSWORD, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_Target()])
    monkeypatch.setattr(executor, "_run_core", _fake_http_engine)
    run_id = executor.start_run(project.slug, "http", user, conn=conn)
    _wait(executor, run_id, conn)

    resp = server_client_for_reports.get(f"/runs/{run_id}/report")
    assert resp.status_code == 200, resp.text
    assert "门户系统" in resp.text
    assert ".html" in resp.headers["content-disposition"]


# ---- 本组用例的夹具/助手 ----


@pytest.fixture
def report_app():
    """本模块专用的 app：**复用同一个 `IIMS_DATA_DIR`** 与主密钥。

    不用 conftest 的 `server_app`：它会 `monkeypatch.setenv("IIMS_DATA_DIR", tmp_path/"data")`
    把核心路径重绑到**另一个**库，而这里执行器写、报告读必须落在同一个库上。
    """
    from fastapi.testclient import TestClient

    from iims_server.web.app import create_app

    key = core_secrets.load_key(paths.secret_key_file())
    return TestClient(create_app(master_key=key, cookie_secure=False))


@pytest.fixture
def server_app_for_reports(report_app):
    """把"重建一轮的报告 HTML"包装成一个函数（夹具名沿用测试里的读法）。"""

    def _rebuild(conn, run_id, *, kind=None):
        from iims_server import executor

        rebuilt = executor.read_run_report(run_id, conn=conn)
        assert rebuilt is not None, f"run_id={run_id} 没有逐项结果（重建失败）"
        return rebuilt[0]

    return _rebuild


@pytest.fixture
def server_client_for_reports(report_app):
    """已进入生命周期的报告下载客户端。"""
    with report_app as client:
        yield client


def _persist_run_via_executor(
    executor, monkeypatch, conn, slug, user, engine, *, kind: str = "http", items=None
):
    """装好假引擎并跑一轮，返回 run_id。

    ⚠️ 引擎必须用 `monkeypatch` 装：worker 是**异步线程**，`try/finally` 里立刻还原会让它
    抢在还原之后跑**真引擎**（实测：真 HTTP 引擎去连了目标地址）。
    """
    loaded = [_Target()] if items is None else list(items)
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: loaded)
    monkeypatch.setattr(executor, "_run_core", engine)
    return executor.start_run(slug, kind, user, conn=conn)


def _db_report_two_instances():
    from iims_server.core.db_models import DbCheck, DbInspectionReport, DbInstance

    def inst(name, kind="mysql", host="127.0.0.1"):
        return DbInstance(
            name=name, kind=kind, host=host, port=3306, username="root", password="",
            database="", timeout_seconds=1.0, enabled=True, note="",
        )

    return DbInspectionReport(
        started_at=datetime.now().astimezone(),
        checks=[
            DbCheck(
                instance=inst("缓存系统-甲"), verdict="ok", elapsed_ms=12.0, version="8.0.36",
                metrics={"连接数": "3"}, warnings=[], messages=[],
            ),
            DbCheck(
                instance=inst("缓存系统-乙", host="10.0.0.2"), verdict="fail",
                elapsed_ms=5.0, version=None, metrics={}, warnings=["数据盘余量 85%"],
                messages=["连接超时"],
            ),
        ],
    )


# ==================== 4. 自动巡检调度（每天到点跑一键巡检） ====================
#
# v1.0 S4："配『每天 7:30』实测自动跑"。宿主侧定时采集已有（S4 第一篇），这里补上
# **一键巡检**（HTTP + DB + 主机）的定时触发：复用同一份 `schedule_enabled` / `schedule_time`
# 配置，只是把"采主机"换成"跑一轮完整巡检"。
#
# 设计口径（与宿主采集一致的地方刻意保持一致，别再造一套）：
# - 每天到点跑一次；**服务器在预定时刻没运行就跳过那一次、不补跑**（10 分钟宽限窗口）；
# - 巡检是**全局并发 1**（执行器的锁）：抢不到就让这一轮到点不跑（记下原因，留给明天）；
# - 失败/跳过**不抛出**到 tick：调度器必须活着，失败留给下一轮。


def _fresh_conn():
    """`runs_due` 会关掉它拿到的连接（与 `run_due` 同口径：工厂进来的连接由它负责关），
    所以注入的工厂要**每次开一条新的**，断言也要另开一条。"""
    return db.connect(paths.db_file())


def _set_schedule(conn, slug: str, *, enabled: bool = True, at: str = "07:30") -> None:
    conn.execute(
        "UPDATE project SET schedule_enabled=?, schedule_time=? WHERE slug=?",
        (1 if enabled else 0, at, slug),
    )
    conn.commit()


def test_v11_allows_system_triggered_runs_without_fake_user(host_db):
    """v11 让 `triggered_by` 可空（系统触发），且**不**种假用户。

    种假用户会让 `iims-server init` 认为"库里已有用户"而跳过首个超管的创建——
    v11 的第一版就是这么写的，被 `test_server_cli.py::test_init_rejects_bad_username` 当场抓到。
    """
    conn, project = host_db
    assert users_dao.get_by_username(conn, "scheduler") is None, "不该种假用户"
    info = {row[1]: row[3] for row in conn.execute("PRAGMA table_info(inspection_run)")}
    assert info["triggered_by"] == 0, "triggered_by 必须可空（系统触发 = NULL）"
    # 表重建不能丢历史数据（这里至少证明还能正常插一行 NULL 触发者）
    run_id = _runs_table().create(
        slug=project.slug, kind="http", triggered_by=None, conn=conn,
    )
    assert _runs_table().get(all_scope(), run_id, conn=conn)["triggered_by"] is None


def test_scheduler_starts_inspection_for_due_project(host_db, monkeypatch):
    """到点的项目 → 起一轮一键巡检；`triggered_by` 是系统用户；写回巡检的 last-run。"""
    from iims_server import scheduler

    conn, project = host_db
    _set_schedule(conn, project.slug, at="07:30")
    started = {}

    def fake_start(slug, kind, user, *, conn, ip="", triggered_by="manual"):
        started.update(slug=slug, kind=kind, user=user, ip=ip, triggered_by=triggered_by)
        return executor.RunStart(42)

    out = scheduler.runs_due(
        datetime(2026, 9, 18, 7, 30).astimezone(),
        conn_factory=lambda _p: _fresh_conn(),
        start=fake_start,
        lock=None,                      # 不注入锁：用真的 INSPECTION_LOCK（当前空闲）
    )
    assert [r.slug for r in out] == [project.slug]
    assert out[0].run_id == 42 and out[0].skipped == ""
    assert started["kind"] == "http"           # 一键巡检的入口端点就是 inspect/http
    assert started["user"] is None             # 系统触发：没有操作者
    assert started["triggered_by"] == "scheduler"
    check = _fresh_conn()
    try:
        row = check.execute(
            "SELECT inspect_last_run_at FROM project WHERE slug=?", (project.slug,)
        ).fetchone()
    finally:
        check.close()
    assert row["inspect_last_run_at"], "没有写回巡检的 last-run（明天会重复跑）"


def test_scheduler_skips_when_another_inspection_is_running(host_db):
    """执行器正忙（全局并发 1）→ 这一轮到点不跑，**记下原因**且不抛异常。"""
    import threading

    from iims_server import scheduler

    conn, project = host_db
    _set_schedule(conn, project.slug, at="07:30")
    called = []
    held = threading.Lock()

    with held:                                    # 假装手工巡检正在跑
        out = scheduler.runs_due(
            datetime(2026, 9, 18, 7, 30).astimezone(),
            conn_factory=lambda _p: _fresh_conn(),
            start=lambda *a, **kw: called.append(a) or executor.RunStart(1),
            lock=held,
        )
    assert called == [], "执行器正忙时不该起新一轮"
    assert out and out[0].skipped, "跳过必须留下原因"
    assert "忙" in out[0].skipped
    check = _fresh_conn()
    try:
        row = check.execute(
            "SELECT inspect_last_error FROM project WHERE slug=?", (project.slug,)
        ).fetchone()
    finally:
        check.close()
    assert out[0].skipped in row["inspect_last_error"]


def test_scheduler_does_not_repeat_within_the_same_day(host_db):
    """同一天跑过就不再跑（`inspect_last_run_at` 的日期 = 今天）。"""
    from iims_server import scheduler

    conn, project = host_db
    _set_schedule(conn, project.slug, at="07:30")
    fake = lambda *a, **kw: executor.RunStart(7)
    first = scheduler.runs_due(
        datetime(2026, 9, 18, 7, 30).astimezone(),
        conn_factory=lambda _p: _fresh_conn(), start=fake, lock=None,
    )
    second = scheduler.runs_due(
        datetime(2026, 9, 18, 7, 31).astimezone(),
        conn_factory=lambda _p: _fresh_conn(), start=fake, lock=None,
    )
    assert len(first) == 1
    assert second == [], "同一天到点两次不该跑两轮"


def test_scheduler_ignores_disabled_schedule(host_db):
    """没开定时（或时刻没到）的项目一个都不跑。"""
    from iims_server import scheduler

    conn, project = host_db
    _set_schedule(conn, project.slug, enabled=False, at="07:30")
    out = scheduler.runs_due(
        datetime(2026, 9, 18, 7, 30).astimezone(),
        conn_factory=lambda _p: _fresh_conn(), start=lambda *a, **kw: executor.RunStart(1), lock=None,
    )
    assert out == []


def test_scheduler_isolates_one_project_failure(host_db):
    """一个项目起不来**不**影响其它项目（与宿主采集的单项目隔离同口径）。"""
    from iims_server import scheduler

    conn, project = host_db
    other = projects_dao.create(all_scope(), conn, name="第二个项目")
    _set_schedule(conn, project.slug, at="07:30")
    _set_schedule(conn, other.slug, at="07:30")

    def flaky(slug, kind, user, *, conn, ip="", triggered_by="manual"):
        if slug == project.slug:
            raise RuntimeError("假装这个项目起不来")
        return executor.RunStart(9)

    out = scheduler.runs_due(
        datetime(2026, 9, 18, 7, 30).astimezone(),
        conn_factory=lambda _p: _fresh_conn(), start=flaky, lock=None,
    )
    by_slug = {r.slug: r for r in out}
    # 失败的项目**仍在结果里**（记下原因），成功的照常跑起来 —— 这才叫"单项目隔离"
    assert by_slug[project.slug].run_id is None and by_slug[project.slug].error
    assert "起不来" in by_slug[project.slug].error
    assert by_slug[other.slug].run_id == 9

# ==================== 5. 三张卡片都反映"同一轮一键巡检" ====================
#
# 用户口径（原话）："调度是，执行一键巡检，同时执行 http 巡检、数据库巡检和主机巡检"。
# 后台 `runs_due → start_run` 已经是这样；**页面**原来不是：
# `_latest_run(每张卡片)` 按 kind 过滤，所以一键巡检（kind='http'）跑完后
# **数据库卡片不更新**、主机卡片还在看"上一次采集"，看起来像只跑了 HTTP。


def _make_run_with_db_part(host_db, monkeypatch, *, db_verdict: str):
    """跑一轮一键巡检：HTTP 部分 1 项 + 数据库部分 1 台（结论可指定）。

    数据库那部分的报告对象直接复用 `tests/test_server_inspection.py` 的 `_db_check` / `_db_report`
    （**不另写一份**：两份假报告会各自漂移，而这里要验的正是"这一轮的结果里有 db 部分"）。
    """
    from iims_server import executor
    from tests.test_server_inspection import _db_check

    conn, project = host_db
    user = _seed_user(conn, "merge-card-user")

    def _load_items(slug, kind, conn):
        """给这一轮两套 items：HTTP 一个检查项、DB 一台实例（带期望结论）。"""
        if kind == "db":
            instance = _db_check(verdict=db_verdict).instance
            instance._verdict = db_verdict          # 由 `_fake_engine` 读出来造报告
            return [instance]
        return [_Target()]

    monkeypatch.setattr(executor, "_load_items", _load_items)
    monkeypatch.setattr(executor, "_run_core", _fake_engine)
    run_id = executor.start_run(project.slug, "http", user, conn=conn)
    return conn, project, run_id


def _wait_run(conn, run_id):
    import time

    for _ in range(300):
        if conn.execute(
            "SELECT status FROM inspection_run WHERE id=?", (run_id,)
        ).fetchone()["status"] != "running":
            return
        time.sleep(0.02)
    raise AssertionError(f"run_id={run_id} 没跑完")


def test_all_cards_reflect_the_same_one_click_run(host_db, monkeypatch):
    """一轮一键巡检（HTTP + DB + 主机）⇒ 三张卡片的摘要都指向**那一轮**。"""
    conn, project, run_id = _make_run_with_db_part(host_db, monkeypatch, db_verdict="ok")
    _wait_run(conn, run_id)

    from iims_server.web import routes_monitoring, routes_projects
    from iims_server.web.rendering import templates

    ctx = routes_projects._run_cards_context(all_scope(), conn, project.slug)
    assert ctx["latest_http_run"]["id"] == run_id
    # 关键：**数据库卡片也指向同一轮**（而不是"没有记录"）
    assert ctx["latest_db_run"] is not None and ctx["latest_db_run"]["id"] == run_id
    assert ctx["host_run"] is not None and ctx["host_run"]["id"] == run_id
    # 各部分的报数来自那一轮的逐项结果
    assert ctx["run_parts"]["http"] >= 1
    assert ctx["run_parts"]["db"] == 1

    html = templates.get_template("project_detail.html").render(
        user=None, csrf_token="t", capabilities=frozenset(), active="projects",
        project=project, targets=1, instances=1, hosts=1, webhook_set=False,
        webhook_reason="未设置", can_edit=True, can_manage=False, can_run=True,
        latest_http_run=ctx["latest_http_run"], latest_db_run=ctx["latest_db_run"],
        host_run=ctx["host_run"], host_summary=ctx["host_summary"],
        run_parts=ctx["run_parts"], can_collect_hosts=True,
        # 「定时巡检」卡片也要上下文（用**生产那份计算**，不手搓一份 dict——
        # 手搓的会随视图形状变化而失效）。
        schedule=routes_monitoring.schedule_view(all_scope(), conn, project.slug),
    )
    # 三张卡片都提到"上次巡检"（同一轮），数据库卡片不再说"还没有记录"
    assert html.count("上次巡检") >= 2, html[html.find("数据库巡检") :][:400]
    assert "该项目还没有数据库巡检记录" not in html
    assert "主机巡检" in html


def test_db_card_reports_db_part_verdict_not_http_verdict(host_db, monkeypatch):
    """数据库部分异常 ⇒ 数据库卡片跟着报异常（不因为"整轮 kind 是 http"就被当成没记录）。"""
    conn, project, run_id = _make_run_with_db_part(host_db, monkeypatch, db_verdict="fail")
    _wait_run(conn, run_id)

    from iims_server.web import routes_projects

    ctx = routes_projects._run_cards_context(all_scope(), conn, project.slug)
    assert ctx["run_parts"]["db"] == 1
    assert ctx["latest_db_run"]["status"] == "fail"

def test_one_click_runs_http_db_and_host_in_a_single_run(host_db, monkeypatch):
    """**一键巡检 = 一次运行里跑齐三项**（用户口径）。

    早先的实现只跑 `kind` 对应的那一个引擎（点 HTTP 巡检就不碰数据库实例），
    数据库卡片因此永远拿不到本轮结果。这条用例钉住"三个部分都在同一轮里跑过"。
    """
    conn, project, run_id = _make_run_with_db_part(host_db, monkeypatch, db_verdict="ok")
    _wait_run(conn, run_id)

    rows = conn.execute(
        "SELECT kind, COUNT(*) AS n FROM item_result WHERE run_id=? GROUP BY kind", (run_id,)
    ).fetchall()
    counts = {r["kind"]: r["n"] for r in rows}
    assert counts.get("http") == 1, f"HTTP 部分没跑：{counts}"
    assert counts.get("db") == 1, f"数据库部分没跑：{counts}"
    assert "hosts" in counts, f"主机快照没写：{counts}"

    row = conn.execute("SELECT * FROM inspection_run WHERE id=?", (run_id,)).fetchone()
    assert row["status"] == "ok", dict(row)


def test_one_click_db_failure_marks_the_run_failed(host_db, monkeypatch):
    """数据库部分异常 ⇒ 整轮 `fail`（三部分一起算结论），且报告里含数据库分区。"""
    conn, project, run_id = _make_run_with_db_part(host_db, monkeypatch, db_verdict="fail")
    _wait_run(conn, run_id)
    row = conn.execute("SELECT * FROM inspection_run WHERE id=?", (run_id,)).fetchone()
    assert row["status"] == "fail", dict(row)
    html = (paths.data_dir() / row["report_path"]).read_text(encoding="utf-8")
    assert "数据库巡检" in html and "门户系统" in html

def test_scheduler_retries_same_tick_skip_within_grace(host_db, monkeypatch):
    """真执行器的第二次抢锁会跳过，宽限期内应重试而非记为已跑。"""
    from iims_server import scheduler
    from tests.test_server_inspection import _await_registry_cleared

    conn, project = host_db
    other = projects_dao.create(all_scope(), conn, name="第二个项目")
    for slug in (project.slug, other.slug):
        _set_schedule(conn, slug, at="07:30")
    first_started, release = threading.Event(), threading.Event()

    def blocking_engine(*args, **kwargs):
        first_started.set()
        assert release.wait(5)
        return _fake_engine(*args, **kwargs)

    monkeypatch.setattr(executor, "_run_core", blocking_engine)
    now = datetime(2026, 9, 18, 7, 30).astimezone()
    try:
        first, skipped = scheduler.runs_due(now)
        assert first_started.wait(3)
        assert skipped.skipped and not first.skipped
        assert _runs_table().get(all_scope(), skipped.run_id, conn=conn)["status"] == "skipped"
        row = conn.execute(
            "SELECT inspect_last_run_at, inspect_last_error FROM project WHERE slug = ?",
            (skipped.slug,),
        ).fetchone()
        assert row["inspect_last_run_at"] == ""
        assert row["inspect_last_error"] == skipped.skipped
    finally:
        release.set()
    _wait_run(conn, first.run_id)
    _await_registry_cleared(first.run_id)
    [retried] = scheduler.runs_due(now + timedelta(minutes=1))
    assert retried.slug == skipped.slug and not retried.skipped
    _wait_run(conn, retried.run_id)
    _await_registry_cleared(retried.run_id)
    assert _runs_table().get(all_scope(), retried.run_id, conn=conn)["status"] == "ok"


def test_scheduler_skips_all_due_projects_when_executor_is_already_busy(host_db):
    """**已经**有轮次在跑（手工/上一轮）⇒ 这一 tick 全部到期项目都跳过并各记原因。"""
    import threading

    from iims_server import scheduler

    conn, project = host_db
    other = projects_dao.create(all_scope(), conn, name="第二个项目")
    _set_schedule(conn, project.slug, at="07:30")
    _set_schedule(conn, other.slug, at="07:30")
    started: list[str] = []
    held = threading.Lock()

    with held:
        out = scheduler.runs_due(
            datetime(2026, 9, 18, 7, 30).astimezone(),
            conn_factory=lambda _p: _fresh_conn(),
            start=lambda *a, **kw: started.append(a) or executor.RunStart(1),
            lock=held,
        )
    assert started == [], "执行器正忙时不该起任何一轮"
    assert [r.slug for r in out] == [project.slug, other.slug]
    assert all(r.skipped for r in out), out
    check = _fresh_conn()
    try:
        for slug in (project.slug, other.slug):
            row = check.execute(
                "SELECT inspect_last_run_at, inspect_last_error FROM project WHERE slug=?",
                (slug,),
            ).fetchone()
            assert row["inspect_last_run_at"] == "", "跳过的那天要留着今天再试，不算跑过"
            assert "忙" in row["inspect_last_error"]
    finally:
        check.close()


def test_scheduled_run_covers_http_db_and_host(host_db, monkeypatch):
    """**定时触发的**那一轮也跑齐三项（HTTP + 数据库 + 主机），与手工一键巡检同一条路径。"""
    from iims_server import executor, scheduler

    conn, project = host_db
    _set_schedule(conn, project.slug, at="07:30")

    def _load_items(slug, kind, conn):
        from tests.test_server_inspection import _db_check as _make_db_check

        return [_make_db_check().instance] if kind == "db" else [_Target()]

    monkeypatch.setattr(executor, "_load_items", _load_items)
    monkeypatch.setattr(executor, "_run_core", _fake_engine)

    out = scheduler.runs_due(
        datetime(2026, 9, 18, 7, 30).astimezone(),
        conn_factory=lambda _p: _fresh_conn(), lock=None,
    )
    assert [r.slug for r in out] == [project.slug]
    run_id = out[0].run_id
    _wait_run(conn, run_id)

    kinds = {
        r["kind"]
        for r in conn.execute("SELECT DISTINCT kind FROM item_result WHERE run_id=?", (run_id,))
    }
    assert {"http", "db", "hosts"} <= kinds, f"定时巡检没跑齐三项：{kinds}"
    row = conn.execute("SELECT * FROM inspection_run WHERE id=?", (run_id,)).fetchone()
    assert row["triggered_by"] is None, "定时轮次没有操作者"


def test_host_row_class_reads_the_verdict_not_a_stored_flag():
    """配色不再依赖 `over_threshold`（该字段已不再产出/落库），而是**现算** verdict。

    ⚠️ 行配色只有 ok/warn/fail 三档，所以"分档"在**这一层**的表现是：
    <1T 82%（告警 bad）与 >1T 82%（警戒 watch）**都是黄**——真正区分两者的是
    `host_verdict().kind`，由 `tests/test_core_host_thresholds.py` 钉。
    """
    from iims_server.core.report import _host_row_class

    def host(capacity, disk):  # noqa: ANN001, ANN202
        return {"summary": {"disk_capacity_tb": capacity, "disk_usage": disk}}

    assert _host_row_class(host(0.5, 82.0)) == "warn"      # <1T：bad → 黄
    assert _host_row_class(host(2.0, 82.0)) == "warn"      # >1T：watch → 仍黄
    assert _host_row_class(host(0.5, 50.0)) == "ok"
    assert _host_row_class({"summary": {}}) == "fail"      # 没采到 → 红
    # 旧的 `over_threshold` 字段**不得**再影响配色：没摘就是"未采集" → 红
    assert _host_row_class({"summary": {}, "over_threshold": "/dev/vdb 90% /"}) == "fail"


def test_host_row_class_flags_memory_now():
    """内存阈值是本次新增的：此前 85% 的内存在这张表里是绿的。"""
    from iims_server.core.report import _host_row_class

    assert _host_row_class({"summary": {"memory_usage": 85.0}}) == "warn"


# ==================== 3. 执行器：主机摘不落库派生结论 ====================


def test_collect_hosts_does_not_persist_derived_verdict(host_db):
    """主机摘里**不再**有 ``over_threshold``：派生状态不落库，渲染时现算。

    落库会让"落盘那份"与"从 DB 重建那份"有分叉风险（后者要从旧快照里读一个派生字段）。
    """
    from iims_server import host_collect
    from iims_server.executor import collect_hosts_for_report

    conn, project = host_db
    _add_host(conn, project.slug, "10.0.0.1")
    _put_metrics(
        conn,
        project.slug,
        "10.0.0.1",
        {"disk_capacity_tb": 0.5, "disk_usage": 86.0},
        at="2026-09-18T09:00:00+08:00",
    )

    # `collect=` 传**假实现**：这条用例绝不去连真 SSH（AGENTS.md §2 第 2 条）。摘本来就来自
    # `host_metrics`（`get_metrics_summary`），与本次采集无关。
    hosts = collect_hosts_for_report(
        project.slug, conn, collect=lambda *a, **k: host_collect.DispatchResult([], [])
    )

    assert [h["ip"] for h in hosts["hosts"]] == ["10.0.0.1"]
    assert "over_threshold" not in hosts["hosts"][0]
    assert (hosts["warn"], hosts["ok"], hosts["unseen"]) == (1, 0, 0)
    assert set(hosts) >= {"hosts", "total", "ok", "warn", "unseen", "note"}


def test_host_card_counts_use_the_tiered_verdict(host_db, monkeypatch):
    """卡片台数由 `host_verdict` **现算**：有摘但告警的主机不再被判成 "ok"（页面不再偏绿）。

    分档在**这一层**看不见：`_class` 只有 ok/warn/fail 三档，`bad`（<1T 82%）与
    `watch`（>1T 82%）**都是黄**——真正区分两者的是 `host_verdict().kind`，由
    `tests/test_core_host_thresholds.py` 钉。（计划 Task 6 初稿在这里断言 `warn == 1`、
    `ok == 1`，那是把"不再告警"错当成"正常"了，与 Task 4 已修正的口径矛盾。）

    摘要读的是**那一轮的主机快照**，而快照里存的是原始指标摘——结论**现算**，不落库。
    """
    from iims_server import executor
    from iims_server.web.routes_projects import host_run_summary

    conn, project = host_db
    user = _seed_user(conn, "tiered-card-user")
    _add_host(conn, project.slug, "10.0.0.1")
    _add_host(conn, project.slug, "10.0.0.2")
    _add_host(conn, project.slug, "10.0.0.3")
    _put_metrics(
        conn, project.slug, "10.0.0.1",
        {"disk_capacity_tb": 0.5, "disk_usage": 82.0}, at="2026-09-18T09:00:00+08:00",
    )
    _put_metrics(
        conn, project.slug, "10.0.0.2",
        {"disk_capacity_tb": 2.0, "disk_usage": 82.0}, at="2026-09-18T09:00:00+08:00",
    )
    _put_metrics(
        conn, project.slug, "10.0.0.3",
        {"disk_capacity_tb": 0.5, "disk_usage": 50.0}, at="2026-09-18T09:00:00+08:00",
    )

    monkeypatch.setattr(
        executor, "_load_items", lambda slug, kind, conn: [] if kind == "db" else [_Target()]
    )
    monkeypatch.setattr(executor, "_run_core", _fake_http_engine)
    # 假采集：这条用例只验"摘要怎么算"，绝不连真 SSH（AGENTS.md §2 第 2 条）。
    monkeypatch.setattr("iims_server.host_collect.collect_all_hosts", lambda *a, **k: [])

    run_id = executor.start_run(project.slug, "http", user, conn=conn)
    _wait(executor, run_id, conn)

    summary = host_run_summary(run_id, conn=conn)

    assert summary["hosts"] == 3
    assert summary["warn"] == 2, summary      # 两台 82% 都是黄（<1T bad / >1T watch）
    assert summary["ok"] == 1                 # 只有 50% 那台是绿


# ==================== 3. 两份清单不许漂移 ====================


def test_host_columns_match_the_collection_inventory():
    """`core/report.py` 的主机列清单与服务端采集清单**不许漂移**。

    `_HOST_COLUMNS` 是**手写**的（`iims_server/core` 不许 import `iims_server`，派生不出来），
    所以只能靠这条守卫：加/删指标时两份清单必须一起改。此前全仓没有这条守卫，
    而 13→14 正是最容易漂移的时刻。
    """
    from iims_server.core.report import _HOST_COLUMNS
    from iims_server.collector.ssh_collector import COLLECTION_COMMANDS

    assert {name for name, _label in _HOST_COLUMNS} == {s.name for s in COLLECTION_COMMANDS}



def test_rebuild_includes_flink_and_rocketmq_sections(host_db):
    """重建报告必须含 Flink 与 RocketMQ 分区（2026-11-11 修复 seq=118 的重建缺陷）。

    修复前 `read_run_report()` 不传 `flink_report` / `rocketmq_report`，而轮次页的
    下载/预览**优先走重建**——这两个分区只在磁盘那份按日文件里有，主消费入口反而看不到。
    耗时与分发级 note 未持久化（重建显示「-」/ 缺失），本用例只钉分区与卡片内容出现。
    """
    from iims_server import executor
    from iims_server.dao import flink_links as flink_dao
    from iims_server.dao import item_results as results_dao
    from iims_server.dao import rocketmq_clusters as rocketmq_dao
    from iims_server.flink_verdict import FlinkCheck
    from iims_server.rocketmq_verdict import MqCheck

    conn, project = host_db
    slug = project.slug
    user = _seed_user(conn)
    run_id = _runs_table().create(
        slug=slug, kind="http", triggered_by=user.username, conn=conn,
    )

    # 一条 item_result 行：没有行 read_run_report 直接返回 None（回落磁盘），到不了分区
    results_dao.replace_for_run(run_id, [
        {"kind": "http", "ordinal": 1, "name": "首页", "system": "演示",
         "verdict": "ok", "elapsed_ms": 12.0, "detail": {}},
    ], conn=conn)

    link = flink_dao.create_link(
        all_scope(), conn, slug, name="重建链路",
        rest_urls="http://10.0.0.8:8081", cluster="生产集群",
        job_name="orders", zk_endpoints="10.0.0.9:2181",
        shared_storage="/mnt/flink-shared",
    )
    flink_dao.insert_check(
        all_scope(), conn, slug, link.id, run_id=run_id,
        check=FlinkCheck(
            verdict="ok", severity="warning",
            metrics={"消费延迟": "128 s"},
            warnings=["延迟接近警戒线"], alerts=[], fail_reasons=[],
            messages=["本轮采集完整"], actions=[],
        ),
    )
    cluster = rocketmq_dao.create_cluster(
        all_scope(), conn, slug, name="重建集群",
        ks_api_url="http://ks.example:30880",
    )
    rocketmq_dao.insert_check(
        all_scope(), conn, slug, cluster.id, run_id=run_id,
        check=MqCheck(verdict="fail", severity="critical"),
    )

    html, filename = executor.read_run_report(run_id, conn=conn)
    assert filename.endswith(f"_run{run_id}.html")
    # 两个分区都在，且名字取自配置行现值（集群/链路后来改名/删掉也不影响本轮重建）
    assert "数据同步巡检详情 共 1 条链路" in html
    assert "RocketMQ 巡检详情 共 1 个集群" in html
    assert "重建链路" in html
    assert "重建集群" in html
    # 判级结论跟行走
    assert "延迟接近警戒线" in html


def test_rebuild_without_check_rows_has_no_new_sections(host_db):
    """该轮没采 Flink/RocketMQ（老轮次 / 未登记）→ 分区整体不出现，与旧版输出一致。"""
    from iims_server import executor
    from iims_server.dao import item_results as results_dao

    conn, project = host_db
    user = _seed_user(conn)
    run_id = _runs_table().create(
        slug=project.slug, kind="http", triggered_by=user.username, conn=conn,
    )
    results_dao.replace_for_run(run_id, [
        {"kind": "http", "ordinal": 1, "name": "首页", "system": "演示",
         "verdict": "ok", "elapsed_ms": 12.0, "detail": {}},
    ], conn=conn)

    html, _ = executor.read_run_report(run_id, conn=conn)
    assert "数据同步巡检详情" not in html
    assert "RocketMQ 巡检详情" not in html
