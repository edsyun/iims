# 周巡检报告（Excel 导出）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在主机监控页上加一个「导出周报（Excel）」按钮，导出**上一个完整自然周**的周巡检报告（4 个工作表：报告摘要 / 巡检详情 / 风险预判与建议 / 本周处置跟踪），格式与 `docs/req/零售终端平台巡检报告模板.xlsx` 一致。

**Architecture:** 三层，各管一件事：`iims_server/weekly_report.py` **装配**（读 DAO + 用 `host_thresholds` 的结论，产出 plain dataclass）；`iims_server/reporter/xlsx_weekly.py` **纯渲染**（`load_workbook(模板)` → 填单元格 → bytes，不碰 DB，与 `html_report` 同一包同一边界）；`web/routes_monitoring.py` 加一个 GET 下载口（`VIEW_REPORTS` + 审计）。模板是**清理过的派生版**（每张动态表只留一行空样式样板行），随包分发。

**Tech Stack:** Python 3.11 / `openpyxl`（**新依赖**，进 `[server]` extra）/ pytest（`.venv311`）

**Spec:** `docs/superpowers/specs/2026-09-19-weekly-inspection-report-design.md` §2–§6（本计划是它的后半；前半阈值统一见 `2026-09-19-host-thresholds-unified-tiers.md`，**必须先完成**——本计划直接消费 `host_verdict`）

---

## 前置

前半（`2026-09-19-host-thresholds-unified-tiers.md`）必须已全部落地并绿：
`iims/core/host_thresholds.py` 存在，且 `host_verdict` 返回带 `bad` / `watch` 结构化类别的 `HostVerdict`。
验证：`.venv311/bin/python -c "from iims.core.host_thresholds import host_verdict; print(host_verdict({'disk_usage': 85.0}).bad)"` → 打印 `('disk',)`。

---

## 文件结构

| 文件 | 职责 | 变更 |
| --- | --- | --- |
| `iims_server/collector/ssh_collector.py` | 采集清单：加第 14 个指标 | 改 |
| `iims/core/report.py` | 巡检报告主机分区列清单 | 加一列 |
| `iims_server/dao/host_monitor.py` | 主机指标 DAO：两个窗口查询 | 加 `weekly_peaks` / `weekly_latest` |
| `iims_server/weekly_report.py` | 周报**装配**（窗口、取数、四张表的数据） | **新建** |
| `iims_server/reporter/xlsx_weekly.py` | 周报**渲染**（openpyxl 填模板 → bytes） | **新建** |
| `iims_server/reporter/templates/weekly_report_template.xlsx` | 清理过的模板（随包分发） | **新建**（二进制） |
| `scripts/make_weekly_template.py` | 一次性清理脚本（可复核派生过程） | **新建** |
| `iims_server/web/routes_monitoring.py` | 周报下载路由 | 加路由 |
| `iims_server/web/templates/project_monitoring.html` | 导出入口 | 加 GET 表单 |
| `pyproject.toml` | `openpyxl` 依赖 + reporter 的 package-data | 改 |
| `scripts/smoke_server.py` | 冒烟加一项 | 改 |
| `tests/test_server_weekly_report.py` | 本计划的用例 | **新建** |

---

## Task 1: 第 14 个采集指标（未设开机自启）

**Files:**
- Modify: `iims_server/collector/ssh_collector.py`（`COLLECTION_COMMANDS` 里 `deployed_apps` 之后）
- Test: `tests/test_server_ssh_collector.py`、`tests/test_server_host_collect.py`、
  `tests/test_server_inspection.py`（后两个只有写死的 `13` 与散文要改）

- [ ] **Step 1: 先改既有契约测试（它们会因为多一个指标而红）**

`tests/test_server_ssh_collector.py`：

(a) `EXPECTED_METRICS` 元组里，在 `"deployed_apps",` 之后插入一行 `"autostart_missing",`。

(b) 把 `test_collection_specs_are_the_thirteen_documented_metrics` 改名为
`test_collection_specs_are_the_fourteen_documented_metrics`，并把
`assert len({s.name for s in sc.COLLECTION_COMMANDS}) == 13` 改成 `== 14`。

(c) `test_every_spec_has_a_unique_chinese_label_and_a_command` 里的
`assert len(set(labels)) == 13` 改成 `== 14`。

(d) 把 `test_five_text_metrics_and_eight_numeric` 改名为
`test_six_text_metrics_and_eight_numeric`，期望的文本清单里在 `"deployed_apps",` 之后插入
`"autostart_missing",`（数值仍是 8 个）。

(e) `test_only_the_generated_metrics_allow_empty_output` 的集合改成三个：

```python
    assert {s.name for s in sc.COLLECTION_COMMANDS if s.allow_empty} == {
        "deployed_apps",
        "over_80_partitions",
        "autostart_missing",
    }
```

(f) **把剩下 4 处写死的 `13` 改成派生**（`tests/test_server_ssh_collector.py` 的
`len(results) == 13`，分别在"单机采集全部指标""多机采集"等用例里）——**改动不止加 1**：

```python
    assert len(results) == len(sc.COLLECTION_COMMANDS)
```

（用派生而不是写 14：下一个指标加进来时这几条不该再红一次。对应地，
`tests/test_server_ssh_collector.py:29` 那句注释「13 个指标的**期望名单**」改成「14 个」，
但 `EXPECTED_METRICS` 那个元组**必须仍然逐个写死**——它是"顺序即采集顺序"的契约，
故意不派生。）

(g) `tests/test_server_host_collect.py` 两处：

```python
    assert outcomes[0].metrics_saved == len(COLLECTION_COMMANDS)
    assert len(host_dao.list_metrics(all_scope(), server_conn, server_project.slug, _IP)) == len(
        COLLECTION_COMMANDS
    )
```

（该文件若未 import `COLLECTION_COMMANDS`，从 `iims_server.collector.ssh_collector` 引入。）

(h) `tests/test_server_inspection.py` 的**注释/docstring**里的「13 个指标」改成「14 个」
（1148 / 1153 / 1230 / 1330 行附近；那里没有断言，只有散文）。

- [ ] **Step 2: 写新用例（追加到同一文件）**

```python
def test_autostart_command_is_posix_and_always_exits_zero():
    """命令末尾必须有 `; true`。

    **承重**：采集层"成败看退出码"（本模块 docstring 第 3 条），而 `while read … done` 的退出码
    是**循环体最后一次执行**的状态——最后一台服务恰好不是 disabled 时整条命令返回非 0，
    于是**健康主机被判成采集失败**（随机复现）。这条用例把它钉死。

    同时钉住"不许用 bash 专有语法"：`exec_command` 的执行环境不保证 bash，
    进程替换 `<(...)` 在 `sh` 下直接语法错。
    """
    command = _command_of("autostart_missing")
    assert command.rstrip().endswith("; true")
    assert "systemctl is-enabled" in command
    assert "<(" not in command and ">(" not in command


def test_autostart_metric_accepts_empty_output(monkeypatch):
    """一台服务都配好了自启 ⇒ 空输出是**正常结果**，不是"采集失败: 无输出"。"""
    client = _FakeSSHClient(_default_responses(autostart_missing=""))
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))}

    assert results["autostart_missing"].error is None
    assert results["autostart_missing"].text_value == ""


def test_autostart_metric_keeps_the_service_list(monkeypatch):
    client = _FakeSSHClient(_default_responses(autostart_missing="redis.service\npos-push.service"))
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))}

    assert "pos-push.service" in results["autostart_missing"].text_value
```

- [ ] **Step 3: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_ssh_collector.py -q`
Expected: FAIL —— 多处 `KeyError`/`AssertionError`（清单里还没有 `autostart_missing`）

- [ ] **Step 4: 加指标**

在 `iims_server/collector/ssh_collector.py` 的 `COLLECTION_COMMANDS` 里，`deployed_apps` 那个
`MetricSpec(...)` **之后**插入：

```python
    MetricSpec(
        name="autostart_missing",
        label="未设开机自启",
        # 运行中、但 `is-enabled` **明确**输出 disabled 的服务。
        # ⚠️ 末尾的 `; true` 承重：`while read … done` 的退出码是循环体最后一次执行的状态，
        # 最后一台服务恰好不是 disabled 时整条命令返回非 0，而采集层"成败看退出码"
        # ⇒ 健康主机会被判成采集失败（随机复现）。见 tests 里的
        # `test_autostart_command_is_posix_and_always_exits_zero`。
        # 口径：static / indirect / generated / alias **不算**——它们没有 [Install] 段，
        # `systemctl enable` 本身不适用，算进去会造出成片假告警。
        command=(
            "systemctl list-units --type=service --state=running --no-legend"
            " | awk '{print $1}'"
            " | while read -r u; do"
            " [ \"$(systemctl is-enabled \"$u\" 2>/dev/null)\" = disabled ] && echo \"$u\";"
            " done; true"
        ),
        is_numeric=False,
        allow_empty=True,
    ),
```

同时把该模块 docstring 与常量注释里的「13 个指标」改成「14 个」。

- [ ] **Step 5: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_ssh_collector.py tests/test_server_host_collect.py tests/test_server_inspection.py -q`
Expected: 全过（`_default_responses` 遍历 `COLLECTION_COMMANDS`，自动多造一条响应）

- [ ] **Step 6: 提交**

```bash
git add iims_server/collector/ssh_collector.py tests/test_server_ssh_collector.py \
        tests/test_server_host_collect.py tests/test_server_inspection.py
git commit -m "feat(collector): 第 14 个指标「未设开机自启」（运行中但 is-enabled=disabled）"
```

---

## Task 2: 报告列清单加一列 + 漂移守卫

**Files:**
- Modify: `iims/core/report.py:263-277`（`_HOST_COLUMNS`）
- Test: `tests/test_server_report_merge.py`

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_server_report_merge.py`）

```python
def test_host_columns_match_the_collection_inventory():
    """`core/report.py` 的主机列清单与服务端采集清单**不许漂移**。

    `_HOST_COLUMNS` 是**手写**的（`iims/core` 不许 import `iims_server`，派生不出来），
    所以只能靠这条守卫：加/删指标时两份清单必须一起改。此前全仓没有这条守卫，
    而 13→14 正是最容易漂移的时刻。
    """
    from iims.core.report import _HOST_COLUMNS
    from iims_server.collector.ssh_collector import COLLECTION_COMMANDS

    assert {name for name, _label in _HOST_COLUMNS} == {s.name for s in COLLECTION_COMMANDS}
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_report_merge.py -q -k host_columns`
Expected: FAIL —— 差集里正是 `autostart_missing`

- [ ] **Step 3: 加列**

`iims/core/report.py` 的 `_HOST_COLUMNS` 里，在 `("deployed_apps", "已部署应用"),` 之前插入：

```python
    ("autostart_missing", "未设开机自启"),
```

（`_HOST_COLUMNS` 是**策展过的展示顺序**，从来就与 `COLLECTION_COMMANDS` 不同——`deployed_apps` 一直挂在末尾。把新增的文本列放在 `已部署应用` 之前，让两个长文本列留在最后；守卫只比**集合**，两种放法都绿。）

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_report_merge.py -q`
Expected: 全过

- [ ] **Step 5: 提交**

```bash
git add iims/core/report.py tests/test_server_report_merge.py
git commit -m "feat(report): 主机列清单加「未设开机自启」+ 补两份清单的漂移守卫"
```

---

## Task 3: 两个窗口查询

**Files:**
- Modify: `iims_server/dao/host_monitor.py`（`list_metrics` 之后）
- Test: `tests/test_server_weekly_report.py`

- [ ] **Step 1: 写失败测试**（新建文件）

```python
# tests/test_server_weekly_report.py
"""周巡检报告：装配口径 + 渲染 + 下载口。

分三块钉：
1. **取数口径**（`weekly_peaks` 取峰值且并列取最早、`weekly_latest` 取最新、窗口左闭右开）；
2. **装配口径**（窗口归一到周一、未采集=未知、摘要计数、风险与处置行）；
3. **渲染**（读回校验单元格值与样板行样式、0 主机说明行、模板缺失时的中文错误）。
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
# ⚠️ **不要**在这里 `importorskip("openpyxl")`：openpyxl 是 Task 7 才加的依赖，模块级 skip 会让
# Task 3–6 的取数/装配用例**整片被跳过**（看起来全绿，其实一条没跑）。渲染用例自己在用例内 skip。

from iims_server.dao import host_monitor as host_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from iims_server.models import now_text  # noqa: E402

_IP_A = "10.0.0.1"
_IP_B = "10.0.0.2"
_MONDAY = date(2026, 9, 7)


def _window(monday: date = _MONDAY) -> tuple[str, str]:
    """测试用的窗口：周一 00:00 → 下周一 00:00（左闭右开），与实现同口径。"""
    start = datetime.combine(monday, time.min).astimezone()
    return now_text(start), now_text(start + timedelta(days=7))


def _insert(conn, slug, ip, metrics, when):  # noqa: ANN001, ANN202
    host_dao.insert_metrics(all_scope(), conn, slug, ip, metrics, now=when)


def test_weekly_peaks_takes_the_max_and_ignores_outside_the_window(server_conn, server_project):
    slug = server_project.slug
    base = datetime(2026, 9, 7, 9, 0)
    start, end = _window()
    _insert(server_conn, slug, _IP_A, [("disk_usage", 82.0, None)], base)
    _insert(server_conn, slug, _IP_A, [("disk_usage", 88.0, None)], base + timedelta(hours=1))
    _insert(server_conn, slug, _IP_A, [("disk_usage", 95.0, None)], base + timedelta(days=7))

    peaks = host_dao.weekly_peaks(all_scope(), server_conn, slug, "disk_usage", start, end)

    assert peaks[_IP_A].value == 88.0


def test_weekly_peaks_breaks_ties_with_the_earliest_moment(server_conn, server_project):
    """并列取**最早**那次：同一份数据渲染两次必须一致（报告重建的逐字节一致依赖它）。"""
    slug = server_project.slug
    first = datetime(2026, 9, 7, 9, 0)
    start, end = _window()
    _insert(server_conn, slug, _IP_A, [("disk_usage", 88.0, None)], first + timedelta(hours=3))
    _insert(server_conn, slug, _IP_A, [("disk_usage", 88.0, None)], first)

    peaks = host_dao.weekly_peaks(all_scope(), server_conn, slug, "disk_usage", start, end)

    assert peaks[_IP_A].collected_at == now_text(first)


def test_weekly_peaks_omits_hosts_without_data(server_conn, server_project):
    """窗口内没数据的主机**不出现在返回值里**——"这周没数据"由装配层按主机清单补行，
    不能靠"字典里恰好没有"隐式表达。"""
    start, end = _window()
    peaks = host_dao.weekly_peaks(all_scope(), server_conn, server_project.slug, "disk_usage", start, end)
    assert peaks == {}


def test_weekly_latest_takes_the_newest_per_host_and_metric(server_conn, server_project):
    slug = server_project.slug
    base = datetime(2026, 9, 7, 9, 0)
    start, end = _window()
    _insert(server_conn, slug, _IP_A, [("system_type", None, "Ubuntu22")], base)
    _insert(server_conn, slug, _IP_A, [("system_type", None, "Ubuntu24")], base + timedelta(days=1))
    _insert(server_conn, slug, _IP_A, [("cpu_cores", 8.0, None)], base + timedelta(days=2))
    _insert(server_conn, slug, _IP_B, [("cpu_cores", 4.0, None)], base + timedelta(days=3))

    latest = host_dao.weekly_latest(
        all_scope(), server_conn, slug, ("system_type", "cpu_cores"), start, end
    )

    assert latest[_IP_A]["system_type"].text_value == "Ubuntu24"
    assert latest[_IP_A]["cpu_cores"].value == 8.0
    assert latest[_IP_B]["cpu_cores"].value == 4.0


def test_weekly_latest_with_no_metrics_asked_returns_empty(server_conn, server_project):
    start, end = _window()
    assert host_dao.weekly_latest(all_scope(), server_conn, server_project.slug, (), start, end) == {}
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q`
Expected: FAIL —— `AttributeError: module 'iims_server.dao.host_monitor' has no attribute 'weekly_peaks'`

- [ ] **Step 3: 写实现**

在 `iims_server/dao/host_monitor.py` 的 `list_metrics` **之后**插入（`scope` 必须是第一个位置
参数、没有默认值——DAO 守卫会扫）：

```python
def weekly_peaks(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    metric: str,
    start: str,
    end: str,
) -> dict[str, MetricInfo]:
    """窗口内每台主机**峰值**那一条（``{ip: MetricInfo}``）。

    窗口**左闭右开** ``[start, end)``；``start`` / ``end`` 与 ``collected_at`` 同为
    :func:`iims_server.models.now_text` 口径（本地时区、秒精度、带偏移），沿用既有的
    **字符串比较**（与 :func:`list_metrics` 完全一致）。

    ``ORDER BY value DESC, collected_at ASC, id ASC``：并列时取**最早**出现的那次——
    确定性是承重的，报告"落盘那份"与"从 DB 重建那份"要求逐字节一致。
    窗口内没有任何数据的主机**不出现在返回值里**（由调用方按主机清单补「未采集」行）。
    """
    scope.require(project_id)

    rows = conn.execute(
        """SELECT ip, id, metric, value, text_value, collected_at FROM (
               SELECT ip, id, metric, value, text_value, collected_at,
                      ROW_NUMBER() OVER (
                          PARTITION BY ip ORDER BY value DESC, collected_at ASC, id ASC
                      ) AS rn
                 FROM host_metrics
                WHERE scope = ? AND metric = ? AND collected_at >= ? AND collected_at < ?
           ) WHERE rn = 1""",
        (project_id, metric, start, end),
    ).fetchall()
    return {row["ip"]: MetricInfo.from_row(row) for row in rows}


def weekly_latest(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    metrics: Sequence[str],
    start: str,
    end: str,
) -> dict[str, dict[str, MetricInfo]]:
    """窗口内**每台主机 × 每个指标**的最新一条（``{ip: {metric: MetricInfo}}``）。

    破并列口径与 :func:`list_metrics` 一致（``collected_at DESC, id DESC``）：``now_text``
    只到秒，同一秒补采两次时只按时间排序是未定义的。
    """
    scope.require(project_id)
    wanted = list(metrics)
    if not wanted:
        return {}

    placeholders = ",".join("?" * len(wanted))
    rows = conn.execute(
        f"""SELECT ip, id, metric, value, text_value, collected_at FROM (
                SELECT ip, id, metric, value, text_value, collected_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY ip, metric ORDER BY collected_at DESC, id DESC
                       ) AS rn
                  FROM host_metrics
                 WHERE scope = ? AND metric IN ({placeholders})
                   AND collected_at >= ? AND collected_at < ?
            ) WHERE rn = 1""",
        (project_id, *wanted, start, end),
    ).fetchall()

    result: dict[str, dict[str, MetricInfo]] = {}
    for row in rows:
        result.setdefault(row["ip"], {})[row["metric"]] = MetricInfo.from_row(row)
    return result
```

（`Sequence` 若未在该模块 import，加到 `typing` 的 import 行里。）

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q`
Expected: `5 passed`

- [ ] **Step 5: 提交**

```bash
git add iims_server/dao/host_monitor.py tests/test_server_weekly_report.py
git commit -m "feat(dao): 周报用的两个窗口查询（峰值并列取最早 / 每指标最新）"
```

---

## Task 4: `resolve_week` 窗口解析

**Files:**
- Create: `iims_server/weekly_report.py`
- Test: `tests/test_server_weekly_report.py`

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_server_weekly_report.py`）

```python
def test_default_window_is_the_previous_full_calendar_week():
    from iims_server.weekly_report import resolve_week

    window = resolve_week(None, now=datetime(2026, 9, 18, 10, 0))   # 周五
    assert window.monday == date(2026, 9, 7)
    assert window.label == "2026-09-07 ~ 2026-09-13"
    start = datetime.fromisoformat(window.start)
    # 时区无关的断言：本地 00:00 起、整 7 天、带偏移（不写死 +08:00，否则换台机器就红）
    assert (start.date(), start.hour, start.minute) == (date(2026, 9, 7), 0, 0)
    assert start.utcoffset() is not None
    assert datetime.fromisoformat(window.end) - start == timedelta(days=7)


def test_monday_itself_still_looks_at_the_previous_week():
    """周一导出的是**上一个完整周**，不是"本周至今"（否则周一早上导出来几乎是空的）。"""
    from iims_server.weekly_report import resolve_week

    assert resolve_week(None, now=datetime(2026, 9, 14, 8, 0)).monday == date(2026, 9, 7)


def test_week_parameter_picks_the_week_containing_that_day():
    from iims_server.weekly_report import resolve_week

    assert resolve_week("2026-09-13", now=datetime(2026, 9, 18, 10, 0)).monday == date(2026, 9, 7)   # 周日
    assert resolve_week("2026-09-14", now=datetime(2026, 9, 18, 10, 0)).monday == date(2026, 9, 14)  # 周一
    assert resolve_week("2026-08-31", now=datetime(2026, 9, 18, 10, 0)).label == "2026-08-31 ~ 2026-09-06"


def test_bad_week_parameter_falls_back_instead_of_422():
    """参数写坏 → 回落默认周，**不 422**（给浏览器看的下载口，收口优于框架报错）。"""
    from iims_server.weekly_report import resolve_week

    now = datetime(2026, 9, 18, 10, 0)
    for bad in ("", "  ", "上周", "2026-13-01", "2026-09-07T00:00:00"):
        assert resolve_week(bad, now=now).monday == date(2026, 9, 7), bad
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q -k week`
Expected: FAIL —— `ModuleNotFoundError: No module named 'iims_server.weekly_report'`

- [ ] **Step 3: 写实现**

```python
# iims_server/weekly_report.py
"""周巡检报告的**装配**：窗口、取数口径、四张表的数据。

为什么装配不放进 `reporter/`：那个包的既有边界是**纯渲染**
（`html_report.generate_monitoring_report` 只吃一个 plain list，自己不碰 DB）。装配要读 DAO、
要用阈值结论，属于应用层。

窗口口径：**上一个完整自然周**（周一 00:00 → 下周一 00:00，**左闭右开**）。所有时间文本都走
``models.now_text()``（本地时区、秒精度、带偏移），窗口比较沿用既有的**字符串比较**口径。

只统计**已启用**主机（停用 = 不纳入巡检范围）；窗口内没采到指标的主机**仍然出行**，
值显示「未采集」——"这台机器这周没数据"本身就是要看见的信息。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from .models import now_text

__all__ = ["WeeklyWindow", "resolve_week"]


@dataclass(frozen=True)
class WeeklyWindow:
    """一个**完整自然周**；``start`` 左闭、``end`` 右开（都是 ``now_text`` 口径）。"""

    monday: date
    start: str
    end: str
    label: str


def _window_for(monday: date) -> WeeklyWindow:
    start = datetime.combine(monday, time.min).astimezone()
    end = start + timedelta(days=7)
    return WeeklyWindow(
        monday=monday,
        start=now_text(start),
        end=now_text(end),
        label=f"{monday.isoformat()} ~ {(monday + timedelta(days=6)).isoformat()}",
    )


def resolve_week(raw: str | None, *, now: datetime | None = None) -> WeeklyWindow:
    """把 ``?week=`` 解析成窗口；**缺省/非法一律回落"上一个完整自然周"**。

    ``?week=YYYY-MM-DD`` 取**该日期所在的那一周**（归一化到周一），包括本周与未来周——
    这是刻意的：报告头永远写出解析后的**具体区间**，所以"导出了半周/空周"是看得见的，
    不会让人误以为拿到了完整周。参数写坏时**不 422**：这是给浏览器看的下载口，
    给"最近一个完整周"远比给一个框架 JSON 报错有用（与 ``?sort=`` / ``?days=`` 同一条收口原则）。
    """
    current = (now or datetime.now()).astimezone()
    this_monday = current.date() - timedelta(days=current.weekday())

    if raw:
        try:
            picked = date.fromisoformat(raw.strip())
        except ValueError:
            picked = None
        if picked is not None:
            return _window_for(picked - timedelta(days=picked.weekday()))

    return _window_for(this_monday - timedelta(days=7))
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q`
Expected: `9 passed`

- [ ] **Step 5: 提交**

```bash
git add iims_server/weekly_report.py tests/test_server_weekly_report.py
git commit -m "feat(weekly): 周报窗口解析（默认上一个完整自然周，参数非法即回落）"
```

---

## Task 5: 装配主机行与摘要

**Files:**
- Modify: `iims_server/weekly_report.py`
- Test: `tests/test_server_weekly_report.py`

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_server_weekly_report.py`）

```python
def _make_host(conn, slug, ip, *, capacity, disk=None, memory=None, extra=()):  # noqa: ANN001, ANN202
    """在窗口内给一台主机写一轮指标（`_MONDAY` 那周的周二）。"""
    when = datetime(2026, 9, 8, 9, 0)
    metrics = [("disk_capacity_tb", capacity, None)]
    if disk is not None:
        metrics.append(("disk_usage", disk, None))
    if memory is not None:
        metrics.append(("memory_usage", memory, None))
    _insert(conn, slug, ip, metrics + list(extra), when)


def _build(conn, project):
    from iims_server.weekly_report import build_weekly_report, resolve_week

    window = resolve_week(None, now=datetime(2026, 9, 18, 10, 0))
    return build_weekly_report(all_scope(), conn, project, window=window)


def test_detail_rows_carry_peaks_and_the_tiered_threshold(server_conn, server_project):
    slug = server_project.slug
    _make_host(server_conn, slug, _IP_A, capacity=0.5, disk=82.0, memory=76.0)
    _make_host(server_conn, slug, _IP_B, capacity=2.0, disk=82.0, memory=10.0)

    report = _build(server_conn, server_project)
    rows = {row["ip"]: row for row in report.hosts}

    assert rows[_IP_A]["disk_warn_percent"] == 80
    assert rows[_IP_B]["disk_warn_percent"] == 85
    assert rows[_IP_A]["risk"] == "高"        # <1T 82% ≥ 80
    assert rows[_IP_B]["risk"] == "中"        # >1T 82% 只是警戒档
    assert rows[_IP_B]["verdict"].kind == "watch"
    assert rows[_IP_A]["memory_usage"] == 76.0


def test_host_without_data_in_the_window_still_gets_a_row(server_conn, server_project):
    """窗口内没采到 ⇒ 仍出行、风险等级「未知」、建议写未采集（模板的"低"+资源正常是敷衍）。"""
    slug = server_project.slug
    host_dao.upsert_asset(all_scope(), server_conn, slug, _IP_A, "应用服务器", "腾讯云", "")

    report = _build(server_conn, server_project)
    row = report.hosts[0]

    assert row["ip"] == _IP_A
    assert row["risk"] == "未知"
    assert row["verdict"].kind == "unknown"
    assert "未采集" in row["suggestion"]
    assert row["memory_usage"] is None


def test_disabled_hosts_are_not_in_the_report(server_conn, server_project):
    slug = server_project.slug
    host_dao.upsert_asset(all_scope(), server_conn, slug, _IP_A, "应用服务器", "腾讯云", "")
    host_dao.set_enabled_many(all_scope(), server_conn, slug, [_IP_A], enabled=False)

    assert _build(server_conn, server_project).hosts == []


def test_assets_overview_counts_by_type_and_environment(server_conn, server_project):
    slug = server_project.slug
    host_dao.upsert_asset(all_scope(), server_conn, slug, _IP_A, "数据库服务器", "腾讯云", "")
    host_dao.upsert_asset(all_scope(), server_conn, slug, _IP_B, "应用服务器", "自建机房", "")

    report = _build(server_conn, server_project)

    assert report.assets["total"] == 2
    assert report.assets["by_type"] == {"数据库服务器": 1, "应用服务器": 1}
    assert report.assets["by_environment"] == {"腾讯云": 1, "自建机房": 1}


def test_anomaly_summary_counts_and_examples(server_conn, server_project):
    slug = server_project.slug
    _make_host(server_conn, slug, _IP_A, capacity=0.5, disk=86.0)
    _make_host(server_conn, slug, _IP_B, capacity=2.0, disk=86.0, extra=[("autostart_missing", None, "redis.service")])

    report = _build(server_conn, server_project)
    rows = {row["key"]: row for row in report.anomalies}

    assert rows["disk_small"]["count"] == 1
    assert _IP_A in rows["disk_small"]["examples"]
    assert rows["disk_large"]["count"] == 1
    assert rows["autostart"]["count"] == 1
    assert rows["memory"]["count"] == 0
    assert rows["memory"]["risk"] == "—"


def test_conclusion_says_so_when_nothing_was_collected(server_conn, server_project):
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, _IP_A, "应用服务器", "腾讯云", "")

    report = _build(server_conn, server_project)

    assert "没有采集到任何指标" in report.conclusion
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q -k "detail_rows or overview or anomaly or conclusion or without_data or disabled"`
Expected: FAIL —— `ImportError: cannot import name 'build_weekly_report'`

- [ ] **Step 3: 写实现**

在 `iims_server/weekly_report.py` 里追加：

```python
from typing import Any

from iims.core.host_thresholds import (
    DISK_WARN_PERCENT,
    DISK_WARN_PERCENT_LARGE,
    DISK_WATCH_PERCENT,
    KIND_BAD,
    KIND_OK,
    KIND_UNKNOWN,
    KIND_WATCH,
    MEMORY_WARN_PERCENT,
    disk_warn_percent,
    host_verdict,
    parse_partition_lines,
)

from .dao import host_monitor as host_dao
from .dao.scope import Scope

#: 取**峰值**的指标（"本周最危险的那一刻"）。
_PEAK_METRICS = ("memory_usage", "disk_usage")

#: 取**最新一次**的指标：文本/清单类没有"峰值"概念，容量类周内基本不变。
_LATEST_METRICS = (
    "system_type",
    "deployed_apps",
    "autostart_missing",
    "over_80_partitions",
    "cpu_cores",
    "memory_capacity_gb",
    "disk_capacity_tb",
)

#: 风险等级（模板的第 M 列）。未采集给「未知」——**刻意偏离**模板样例的"低"：
#: 一台这周压根没采到数据的机器不是"低风险"，是"不知道"。
_RISK_BY_KIND = {KIND_BAD: "高", KIND_WATCH: "中", KIND_OK: "低", KIND_UNKNOWN: "未知"}

#: 摘要「异常汇总」的固定五行（键, 指标文案, 阈值文案, 处置建议）。
_ANOMALY_ROWS = (
    ("memory", f"内存使用率 ≥ {MEMORY_WARN_PERCENT}%", f"{MEMORY_WARN_PERCENT}%", "排查内存占用，评估扩容"),
    (
        "disk_small",
        f"磁盘使用率 ≥ {DISK_WARN_PERCENT}%（≤1T）",
        f"{DISK_WARN_PERCENT}%",
        "清理日志/docker 镜像/旧 binlog；评估 LVM 扩容",
    ),
    (
        "disk_large",
        f"磁盘使用率 ≥ {DISK_WARN_PERCENT_LARGE}%（>1T）",
        f"{DISK_WARN_PERCENT_LARGE}%",
        "清理日志/镜像/旧 binlog；评估扩容",
    ),
    (
        "disk_watch",
        f"磁盘使用率 {DISK_WATCH_PERCENT}%~{DISK_WARN_PERCENT}%",
        f"{DISK_WATCH_PERCENT}%~{DISK_WARN_PERCENT}%",
        "本周内完成清理；下周观察",
    ),
    ("autostart", "关键服务未设开机自启", "必须开启", "补充 systemd 自启；并入变更管理"),
)


def _summary_of(latest: dict, peaks: dict) -> dict[str, Any]:
    """把窗口内的取数结果折成 ``host_verdict`` 吃的那种"指标摘"。

    **拿不到的指标不放 key**（AGENTS.md §4 第 3 条）——放 ``None`` 会让 ``host_verdict``
    把一台没数据的机器当成"有数据且正常"。
    """
    summary: dict[str, Any] = {}
    for metric in _LATEST_METRICS:
        item = latest.get(metric)
        if item is None:
            continue
        value = item.value if item.value is not None else item.text_value
        if value is not None and value != "":
            summary[metric] = value
    for metric in _PEAK_METRICS:
        peak = peaks.get(metric)
        if peak is not None and peak.value is not None:
            summary[metric] = peak.value
    return summary


def _suggestion(verdict, summary: dict[str, Any], warn_line: int) -> str:
    """「本周建议」：由 verdict 的**结构化命中类别**分派，不在这里重算阈值。"""
    if verdict.kind == KIND_UNKNOWN:
        return "本周未采集到指标，请检查采集凭据/主机可达性"

    parts: list[str] = []
    if "memory" in verdict.bad:
        parts.append(f"内存告警(≥{MEMORY_WARN_PERCENT}%):排查内存占用,评估扩容")
    if "disk" in verdict.bad:
        parts.append(f"磁盘告警(阈值 {warn_line}%):清理旧日志/镜像/binlog,评估分区扩容")
    if "memory" in verdict.watch:
        parts.append(f"内存已达警戒档(≥{DISK_WATCH_PERCENT}%):本周观察")
    if "disk" in verdict.watch:
        parts.append(f"磁盘已达警戒档(≥{DISK_WATCH_PERCENT}%):本周完成清理,下周观察")
    if "inode" in verdict.watch:
        parts.append(f"根分区 inode 偏高(≥{DISK_WARN_PERCENT}%):排查小文件堆积")
    if summary.get("disk_capacity_tb") is None:
        parts.append("容量未知,按更严的 80% 判")
    if summary.get("autostart_missing"):
        services = "、".join(str(summary["autostart_missing"]).split())
        parts.append(f"关键服务未设开机自启:{services},需 3 个工作日内整改")
    if not parts:
        parts.append("资源使用正常,保持当前巡检频次")
    return ";".join(parts)


@dataclass(frozen=True)
class WeeklyReport:
    """一份周报的**全部数据**；渲染层只读它，不碰 DB。"""

    window: WeeklyWindow
    project_name: str
    assets: dict[str, Any]
    hosts: list[dict[str, Any]]
    anomalies: list[dict[str, Any]]
    malformed_partition_lines: int
    conclusion: str
    risks: list[dict[str, Any]]
    followups: list[dict[str, Any]]


def build_weekly_report(
    scope: Scope, conn, project, *, window: WeeklyWindow
) -> WeeklyReport:
    """装配周报（**只读**：不采集、不写库）。"""
    assets = host_dao.list_assets(scope, conn, project.slug, only_enabled=True)
    peaks = {
        metric: host_dao.weekly_peaks(scope, conn, project.slug, metric, window.start, window.end)
        for metric in _PEAK_METRICS
    }
    latest = host_dao.weekly_latest(
        scope, conn, project.slug, _LATEST_METRICS, window.start, window.end
    )

    hosts: list[dict[str, Any]] = []
    malformed_total = 0
    for index, asset in enumerate(assets, 1):
        summary = _summary_of(latest.get(asset.ip, {}), {m: peaks[m].get(asset.ip) for m in _PEAK_METRICS})
        verdict = host_verdict(summary)
        usages, malformed = parse_partition_lines(summary.get("over_80_partitions"))
        malformed_total += malformed
        warn_line = disk_warn_percent(summary.get("disk_capacity_tb"))
        memory_peak = peaks["memory_usage"].get(asset.ip)
        disk_peak = peaks["disk_usage"].get(asset.ip)
        hosts.append(
            {
                "index": index,
                "ip": asset.ip,
                "environment": asset.environment,
                "type": asset.type,
                "system_type": summary.get("system_type"),
                "deployed_apps": summary.get("deployed_apps"),
                "cpu_cores": summary.get("cpu_cores"),
                "memory_capacity_gb": summary.get("memory_capacity_gb"),
                "disk_capacity_tb": summary.get("disk_capacity_tb"),
                "memory_usage": summary.get("memory_usage"),
                "memory_usage_at": memory_peak.collected_at if memory_peak else None,
                "disk_usage": summary.get("disk_usage"),
                "disk_usage_at": disk_peak.collected_at if disk_peak else None,
                "over_80_partitions": summary.get("over_80_partitions"),
                "partition_count": len(usages),
                "autostart_missing": summary.get("autostart_missing"),
                "disk_warn_percent": warn_line,
                "capacity_known": summary.get("disk_capacity_tb") is not None,
                "verdict": verdict,
                "risk": _RISK_BY_KIND[verdict.kind],
                "suggestion": _suggestion(verdict, summary, warn_line),
                "collected": bool(summary),
            }
        )

    by_type: dict[str, int] = {}
    by_environment: dict[str, int] = {}
    for asset in assets:
        by_type[asset.type] = by_type.get(asset.type, 0) + 1
        by_environment[asset.environment] = by_environment.get(asset.environment, 0) + 1

    anomalies = _anomaly_rows(hosts)
    collected = [row for row in hosts if row["collected"]]
    return WeeklyReport(
        window=window,
        project_name=project.name,
        assets={"total": len(assets), "by_type": by_type, "by_environment": by_environment},
        hosts=hosts,
        anomalies=anomalies,
        malformed_partition_lines=malformed_total,
        conclusion=_conclusion(window, len(hosts), len(collected), anomalies),
        risks=[],        # Task 6 填
        followups=[],    # Task 6 填
    )


def _examples(rows: list[dict[str, Any]], key: str = "ip") -> str:
    """严重主机示例：最多 3 台 + 「等」（模板的 D 列就是这么写的）。"""
    if not rows:
        return "无"
    shown = "、".join(str(row[key]) for row in rows[:3])
    return f"{shown} 等" if len(rows) > 3 else shown


def _anomaly_rows(hosts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    memory_bad = [row for row in hosts if "memory" in row["verdict"].bad]
    disk_bad = [row for row in hosts if "disk" in row["verdict"].bad]
    disk_large = [row for row in disk_bad if row["disk_warn_percent"] == DISK_WARN_PERCENT_LARGE]
    disk_small = [row for row in disk_bad if row["disk_warn_percent"] != DISK_WARN_PERCENT_LARGE]
    disk_watch = [row for row in hosts if "disk" in row["verdict"].watch]
    autostart = [row for row in hosts if row["autostart_missing"]]
    buckets = {
        "memory": (memory_bad, "高"),
        "disk_small": (disk_small, "高"),
        "disk_large": (disk_large, "高"),
        "disk_watch": (disk_watch, "中"),
        "autostart": (autostart, "中"),
    }
    rows: list[dict[str, Any]] = []
    for key, label, threshold, advice in _ANOMALY_ROWS:
        hits, risk = buckets[key]
        rows.append(
            {
                "key": key,
                "metric": label,
                "threshold": threshold,
                "count": len(hits),
                "examples": _examples(hits),
                "risk": risk if hits else "—",
                "advice": advice if hits else "本周无此类异常",
            }
        )
    return rows


def _conclusion(
    window: WeeklyWindow, total: int, collected: int, anomalies: list[dict[str, Any]]
) -> str:
    """「三、本周总体结论」：只用**已有数据**说话，没有数据就直说没有。"""
    if collected == 0:
        return (
            f"{window.label} 内没有采集到任何指标：请检查主机是否启用、SSH 凭据是否可读，"
            "以及服务器在该周是否运行（定时采集在服务器未运行时跳过且不补跑）。"
        )
    counts = {row["key"]: row["count"] for row in anomalies}
    lines = [
        f"本周巡检结论（阈值：内存 {MEMORY_WARN_PERCENT}% / 磁盘 >1T 主机 "
        f"{DISK_WARN_PERCENT_LARGE}%、其余 {DISK_WARN_PERCENT}%）：",
        f"• 内存：命中告警 {counts['memory']} 台；",
        f"• 磁盘：≤1T 主机命中告警 {counts['disk_small']} 台、>1T 主机 {counts['disk_large']} 台，"
        f"另有 {counts['disk_watch']} 台处于警戒档（≥{DISK_WATCH_PERCENT}%）；",
        f"• 自启：{counts['autostart']} 台应用服务器存在运行中但未设开机自启的关键服务。",
        f"本周共纳入 {total} 台已启用主机，其中 {collected} 台在窗口内采到了指标。",
    ]
    return "\n".join(lines)
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q`
Expected: `15 passed`

- [ ] **Step 5: 提交**

```bash
git add iims_server/weekly_report.py tests/test_server_weekly_report.py
git commit -m "feat(weekly): 装配主机行/资产总览/异常汇总/总体结论（未采集=未知）"
```

---

## Task 6: 风险行与处置跟踪行

**Files:**
- Modify: `iims_server/weekly_report.py`
- Test: `tests/test_server_weekly_report.py`

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_server_weekly_report.py`）

```python
def test_risks_are_derived_from_data_only(server_conn, server_project):
    """只放**推得出来**的风险行；人工背景说明（如"阈值口径变更"）不生成。"""
    slug = server_project.slug
    _make_host(server_conn, slug, _IP_A, capacity=0.5, disk=86.0)
    _make_host(server_conn, slug, _IP_B, capacity=2.0, disk=86.0, extra=[("autostart_missing", None, "redis.service")])

    risks = _build(server_conn, server_project).risks
    items = [risk["item"] for risk in risks]

    assert any("≥ 80%（≤1T）" in item for item in items)
    assert any("自启" in item for item in items)
    assert all(risk["priority"] in ("P0", "P1", "P2") for risk in risks)
    assert all(risk["action"] for risk in risks)


def test_risks_mention_hosts_without_data(server_conn, server_project):
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, _IP_A, "应用服务器", "腾讯云", "")

    risks = _build(server_conn, server_project).risks

    assert any("未采集" in risk["item"] for risk in risks)


def test_followups_expand_risks_per_host_with_blank_owner_and_status(server_conn, server_project):
    """处置跟踪表：**只**自动填「主机/IP」与「处置事项」，日期/负责人/状态留空给人填。"""
    slug = server_project.slug
    _make_host(server_conn, slug, _IP_A, capacity=0.5, disk=86.0)
    _make_host(server_conn, slug, _IP_B, capacity=0.5, disk=90.0)

    followups = _build(server_conn, server_project).followups

    assert followups, "两条磁盘告警至少各生成一行"
    assert {row["ip"] for row in followups} >= {_IP_A, _IP_B}
    for row in followups:
        assert row["item"]
        assert row["start"] == "" and row["end"] == "" and row["owner"] == "" and row["status"] == ""
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q -k "risks or followups"`
Expected: FAIL —— `risks == []`

- [ ] **Step 3: 写实现**

在 `iims_server/weekly_report.py` 里加两个函数，并在 `build_weekly_report` 的返回里把
`risks=[], followups=[]` 换成 `risks=risks, followups=followups`（在 `return` 之前先算）：

```python
    risks = _risk_rows(hosts, window, malformed_total)
    followups = _followup_rows(risks)
```

```python
#: 每一类异常的优先级（模板的 E 列）：到线是 P0，警戒/自启是 P1，数据缺口是 P2。
_RISK_PRIORITY = {"memory": "P0", "disk_small": "P0", "disk_large": "P0", "disk_watch": "P1", "autostart": "P1"}


def _risk_rows(
    hosts: list[dict[str, Any]], window: WeeklyWindow, malformed: int
) -> list[dict[str, Any]]:
    """「风险预判与建议」：**只由数据推出来的**行。

    模板里「阈值口径变更说明」那类人工背景行**不生成**——本系统不知道 SOP 里写了什么，
    编一条出来就是假数据。
    """
    risks: list[dict[str, Any]] = []
    for row in _anomaly_rows(hosts):
        if not row["count"]:
            continue
        risks.append(
            {
                "item": row["metric"],
                "description": f"命中 {row['count']} 台，例如 {row['examples']}。",
                "action": row["advice"],
                "priority": _RISK_PRIORITY[row["key"]],
                "hosts": [
                    host["ip"]
                    for host in hosts
                    if _host_hits(host, row["key"])
                ],
            }
        )

    silent = [host for host in hosts if not host["collected"]]
    if silent:
        risks.append(
            {
                "item": "窗口内未采集到指标",
                "description": f"{len(silent)} 台主机在 {window.label} 内没有任何指标：{_examples(silent)}。",
                "action": "检查主机是否启用、SSH 凭据是否可读、以及该周服务器是否在运行（定时采集不补跑）",
                "priority": "P2",
                "hosts": [host["ip"] for host in silent],
            }
        )
    if malformed:
        risks.append(
            {
                "item": "分区行无法解析",
                "description": f"{malformed} 个 df 行读不出使用率，未纳入容量判定。",
                "action": "核对采集命令输出格式是否被目标机的 df 变体改变",
                "priority": "P2",
                "hosts": [],
            }
        )
    return risks


def _host_hits(host: dict[str, Any], key: str) -> bool:
    """该主机是否命中某一类异常（与 `_anomaly_rows` 同一判据，避免两处口径漂移）。"""
    verdict = host["verdict"]
    if key == "memory":
        return "memory" in verdict.bad
    if key == "disk_small":
        return "disk" in verdict.bad and host["disk_warn_percent"] != DISK_WARN_PERCENT_LARGE
    if key == "disk_large":
        return "disk" in verdict.bad and host["disk_warn_percent"] == DISK_WARN_PERCENT_LARGE
    if key == "disk_watch":
        return "disk" in verdict.watch
    if key == "autostart":
        return bool(host["autostart_missing"])
    return False


def _followup_rows(risks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """「本周处置跟踪」：由风险行按主机展开；日期/负责人/状态**留空**给人填。"""
    rows: list[dict[str, Any]] = []
    for risk in risks:
        targets = risk["hosts"] or [""]
        for ip in targets:
            rows.append(
                {
                    "ip": ip,
                    "item": risk["item"],
                    "start": "",
                    "end": "",
                    "owner": "",
                    "status": "",
                }
            )
    return rows
```

同时把 `_anomaly_rows(hosts)` 的两次计算收成一次（`build_weekly_report` 里算一次、
`_risk_rows` 里复用）：把 `_risk_rows` 的签名改成 `_risk_rows(hosts, anomalies, window, malformed)`
并在内部直接用 `anomalies`，避免同一份分组算两遍（也保证两处判据只有一个来源）。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q`
Expected: `18 passed`

- [ ] **Step 5: 提交**

```bash
git add iims_server/weekly_report.py tests/test_server_weekly_report.py
git commit -m "feat(weekly): 风险行（只由数据推导）+ 处置跟踪行（其余字段留空）"
```

---

## Task 7: 模板清理 + xlsx 渲染

> ⚠️ **本任务计划里的代码有 6 处已被实施修正的缺陷，不要照抄本文的代码块** ——
> 以 `iims_server/reporter/xlsx_weekly.py`、`scripts/make_weekly_template.py` 的**现状**与文末
> **§10 实施记录**为准。照抄会得到"清空标题行 + 异常表与资产表重叠 + 直接 KeyError"。

**Files:**
- Create: `scripts/make_weekly_template.py`、`iims_server/reporter/templates/weekly_report_template.xlsx`、`iims_server/reporter/xlsx_weekly.py`
- Modify: `pyproject.toml`
- Test: `tests/test_server_weekly_report.py`

- [ ] **Step 1: 加依赖与 package-data**

`pyproject.toml`：

(a) `[server]` extras 里加（放在 `paramiko` 之后）：

```toml
    # 周巡检报告（Excel 导出）：纯 Python，只拖 et_xmlfile 一个小包。
    "openpyxl>=3.1",
```

(b) `[tool.setuptools.package-data]` 里加：

```toml
# 周报模板（清理过的派生版）：`docs/` 不进 wheel，所以必须随包分发。
"iims_server.reporter" = ["templates/*.xlsx"]
```

装依赖：`.venv311/bin/pip install -e '.[server,test]'`

- [ ] **Step 2: 写清理脚本并生成模板**

```python
# scripts/make_weekly_template.py
"""把需求原件清理成**随包分发**的周报模板（一次性脚本，产物入库）。

用法：`.venv311/bin/python scripts/make_weekly_template.py`

清理规则：每张动态表只留**一行空样式样板行**（渲染器靠"克隆样板行"铺数据，留着样例数据会
让"哪些是模板、哪些是渲染结果"分不清，也容易把样例值漏进真实报告）。
合并区按删除后的坐标**逐条写死重建**——`openpyxl` 不会自动平移 `merged_cells`
（已知限制），不重建就会让合并区错位，输出在 Excel 里看着像被撕开。

改完**必须**复核：`.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q -k template`
"""

from __future__ import annotations

from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs" / "req" / "零售终端平台巡检报告模板.xlsx"
TARGET = ROOT / "iims_server" / "reporter" / "templates" / "weekly_report_template.xlsx"

#: 每张表要保留的行（其余全部删除）。`报告摘要` 保留的是"标题 + 表头 + 一行样板 + 空行"，
#: 空行（3 / 11 / 19）是版式分隔，一并保留。
_KEEP = {
    "报告摘要": {1, 2, 3, 4, 5, 6, 11, 12, 13, 14, 19, 20, 21},
    "巡检详情": {1, 2, 3},
    "风险预判与建议": {1, 2, 3},
    "本周处置跟踪": {1, 2, 3},
}

#: 清理后每张表的合并区（由 `_KEEP` 唯一确定，写死是为了**可复核**）。
_MERGES_AFTER = {
    "报告摘要": [
        "A1:H1", "A2:H2", "A4:H4", "C5:H5", "C6:H6",
        "A8:H8", "F9:H9", "F10:H10", "A12:H12", "A13:H13",
    ],
    "巡检详情": ["A1:N1"],
    "风险预判与建议": ["A1:E1"],
    "本周处置跟踪": ["A1:G1"],
}


def main() -> None:
    workbook = load_workbook(SOURCE)
    for name, keep in _KEEP.items():
        sheet = workbook[name]
        for row in range(sheet.max_row, 0, -1):      # 从下往上删，否则行号会串
            if row not in keep:
                sheet.delete_rows(row, 1)
        for merged in list(sheet.merged_cells.ranges):
            sheet.unmerge_cells(str(merged))
        for coord in _MERGES_AFTER[name]:
            sheet.merge_cells(coord)
        for row in sorted(keep):                     # 样板行清空**内容**、保留样式
            for cell in sheet[row]:
                cell.value = None
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(TARGET)
    print(f"已写出 {TARGET.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
```

Run: `.venv311/bin/python scripts/make_weekly_template.py`
Expected: 打印 `已写出 iims_server/reporter/templates/weekly_report_template.xlsx`

- [ ] **Step 3: 写失败测试（模板形状 + 渲染读回）**（追加到 `tests/test_server_weekly_report.py`）

```python
_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def test_template_shape_is_one_sample_row_per_table():
    """模板必须是**清理过**的派生版：每张动态表恰好一行、且样板行是空的。

    这条守卫是"清理脚本跑没跑/跑对没有"的唯一自动判据。

    ⚠️ 渲染类用例的 `importorskip("openpyxl")` **放在用例内部**（不要提到模块级）：
    模块级会让本文件里**取数与装配**的用例一起被跳过。
    """
    pytest.importorskip("openpyxl")
    from openpyxl import load_workbook

    from iims_server.reporter.xlsx_weekly import TEMPLATE_PATH

    sheet = load_workbook(TEMPLATE_PATH)["巡检详情"]
    assert sheet.max_row == 3, f"巡检详情应当只剩 标题+表头+样板 三行，实际 {sheet.max_row}"
    assert sheet["A3"].value is None and sheet["B3"].value is None
    summary = load_workbook(TEMPLATE_PATH)["报告摘要"]
    assert sorted(str(m) for m in summary.merged_cells.ranges) == [
        "A12:H12", "A13:H13", "A1:H1", "A2:H2", "A4:H4", "A8:H8",
        "C5:H5", "C6:H6", "F9:H9", "F10:H10",
    ]


def _style_key(cell):  # noqa: ANN001, ANN202
    return (
        cell.font.name,
        cell.font.bold,
        cell.border.bottom.style,
        cell.border.top.style,
        cell.alignment.horizontal,
    )


def test_render_weekly_workbook_fills_values_and_clones_the_sample_style(
    server_conn, server_project
):
    pytest.importorskip("openpyxl")
    from io import BytesIO

    from openpyxl import load_workbook

    from iims_server.reporter.xlsx_weekly import render_weekly_workbook

    slug = server_project.slug
    _make_host(server_conn, slug, _IP_A, capacity=0.5, disk=86.0, memory=85.0)
    _make_host(server_conn, slug, _IP_B, capacity=2.0, disk=82.0, memory=10.0)

    report = _build(server_conn, server_project)
    book = load_workbook(BytesIO(render_weekly_workbook(report)))

    assert book.sheetnames == ["报告摘要", "巡检详情", "风险预判与建议", "本周处置跟踪"]
    detail = book["巡检详情"]
    assert detail["A3"].value == 1 and detail["B3"].value == _IP_A
    assert detail["L3"].value == 80 and detail["M3"].value == "高"     # 磁盘阈值 / 风险等级
    assert detail["B4"].value == _IP_B and detail["L4"].value == 85 and detail["M4"].value == "中"
    assert "内存告警" in detail["N3"].value
    # 克隆行的样式必须与样板行一致（否则新行是白底无边框）
    assert _style_key(detail.cell(row=3, column=2)) == _style_key(detail.cell(row=4, column=2))
    assert _style_key(detail.cell(row=3, column=14)) == _style_key(detail.cell(row=4, column=14))


def test_render_weekly_workbook_notes_an_empty_project(server_conn, server_project):
    pytest.importorskip("openpyxl")
    """0 台已启用主机 ⇒ 详情表插一行灰字说明，不留一片空白让人猜。"""
    from io import BytesIO

    from openpyxl import load_workbook

    from iims_server.reporter.xlsx_weekly import render_weekly_workbook

    book = load_workbook(BytesIO(render_weekly_workbook(_build(server_conn, server_project))))
    detail = book["巡检详情"]
    assert detail.max_row == 3
    assert "没有已启用的主机" in str(detail["B3"].value)


def test_render_weekly_workbook_reports_a_missing_template(monkeypatch, tmp_path, server_conn, server_project):
    pytest.importorskip("openpyxl")
    from iims_server.reporter import xlsx_weekly

    monkeypatch.setattr(xlsx_weekly, "TEMPLATE_PATH", tmp_path / "nope.xlsx")
    with pytest.raises(xlsx_weekly.WeeklyReportUnavailable) as excinfo:
        xlsx_weekly.render_weekly_workbook(_build(server_conn, server_project))
    assert "模板缺失" in str(excinfo.value)
```

- [ ] **Step 4: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q -k "template or render"`
Expected: FAIL —— `ModuleNotFoundError: No module named 'iims_server.reporter.xlsx_weekly'`

- [ ] **Step 5: 写渲染实现**

```python
# iims_server/reporter/xlsx_weekly.py
"""周巡检报告的 **xlsx 渲染**（纯函数：吃 `WeeklyReport`，吐 bytes）。

边界：**不碰 DB、不做业务判断**——与同包的 `html_report.generate_monitoring_report` 一致
（装配在 `iims_server/weekly_report.py`）。

模板是 `scripts/make_weekly_template.py` 由 `docs/req/零售终端平台巡检报告模板.xlsx` 清理出来的
**派生版**（每张动态表只留一行空样式样板行），随包分发。

两个 openpyxl 的已知限制决定了这里的形状：
1. `insert_rows()` **不复制样式** ⇒ 克隆行必须逐格 `copy(cell._style)` 并复制行高；
2. `insert_rows()` / `delete_rows()` **不平移 `merged_cells`** ⇒ 插入点之后的合并区要自己按
   行号偏移重建（`_fit_rows` 里的 `tail`）。
"""

from __future__ import annotations

from copy import copy
from dataclasses import asdict
from io import BytesIO
from pathlib import Path

from openpyxl.utils import get_column_letter

__all__ = ["TEMPLATE_PATH", "WeeklyReportUnavailable", "render_weekly_workbook"]

TEMPLATE_PATH = Path(__file__).parent / "templates" / "weekly_report_template.xlsx"


class WeeklyReportUnavailable(RuntimeError):
    """生成周报的前提不满足（模板缺失 / 依赖没装）。**不返回坏文件**，由路由转 500 + 中文原因。"""


def _fit_rows(sheet, *, sample_row: int, count: int, span: tuple[int, int] | None = None):  # noqa: ANN001, ANN202
    """把样板行铺成 ``count`` 行（``count`` 必须 ≥1；空表由调用方给一行说明文字）。

    ``span`` 是样板行的合并列区间 ``(min_col, max_col)``；有它就**逐行重建**这一列的合并。
    返回铺好的行号列表（调用方据此写值，不写死行号）。
    """
    delta = count - 1

    tail: list[tuple[int, int, int, int]] = []
    for merged in list(sheet.merged_cells.ranges):
        if merged.min_row > sample_row:
            tail.append((merged.min_row, merged.min_col, merged.max_row, merged.max_col))
            sheet.unmerge_cells(str(merged))
        elif span and merged.min_row == sample_row == merged.max_row:
            sheet.unmerge_cells(str(merged))

    if delta > 0:
        sheet.insert_rows(sample_row + 1, delta)

    template_height = sheet.row_dimensions[sample_row].height
    rows = list(range(sample_row, sample_row + count))
    for row in rows:
        if row != sample_row:
            sheet.row_dimensions[row].height = template_height
            for column in range(1, sheet.max_column + 1):
                sheet.cell(row=row, column=column)._style = copy(
                    sheet.cell(row=sample_row, column=column)._style
                )
        if span:
            low, high = span
            sheet.merge_cells(f"{get_column_letter(low)}{row}:{get_column_letter(high)}{row}")

    for min_row, min_col, max_row, max_col in tail:
        sheet.merge_cells(
            f"{get_column_letter(min_col)}{min_row + delta}:{get_column_letter(max_col)}{max_row + delta}"
        )
    return rows


def _put(sheet, row: int, column: int, value) -> None:  # noqa: ANN001
    """写一个单元格；``None`` 一律写成空串（免得 Excel 里出现 "None"）。"""
    sheet.cell(row=row, column=column, value="" if value is None else value)


def _detail_text(value) -> str:  # noqa: ANN001
    """多行文本（部署应用 / 超阈值分区）在单元格里用换行展示。"""
    if value is None or value == "":
        return "未采集"
    return str(value)


def _number_text(value, digits: int = 0) -> str:  # noqa: ANN001
    if value is None or value == "":
        return "未采集"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:.{digits}f}" if digits else f"{value:g}"
    return str(value)


def render_weekly_workbook(report) -> bytes:  # noqa: ANN001
    """把装配好的 `WeeklyReport` 渲染成 xlsx 字节。"""
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - 依赖漏装时的可操作提示
        raise WeeklyReportUnavailable(
            '未安装 openpyxl，请先安装：pip install "iims-server[server]"'
        ) from exc
    if not TEMPLATE_PATH.is_file():
        raise WeeklyReportUnavailable(
            f"周报模板缺失：{TEMPLATE_PATH}（打包时漏了 package-data 的 iims_server.reporter？）"
        )

    workbook = load_workbook(TEMPLATE_PATH)
    _fill_summary(workbook["报告摘要"], report)
    _fill_details(workbook["巡检详情"], report)
    _fill_risks(workbook["风险预判与建议"], report)
    _fill_followups(workbook["本周处置跟踪"], report)

    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
```

（`_fill_summary` / `_fill_details` / `_fill_risks` / `_fill_followups` 四个函数在**同一次提交**里
写全，见 Step 6。）

- [ ] **Step 6: 写四个填表函数**（追加到 `iims_server/reporter/xlsx_weekly.py`）

```python
def _fill_summary(sheet, report) -> None:  # noqa: ANN001
    """「报告摘要」：副标题、资产总览、异常汇总、总体结论。

    行锚点来自**清理后的模板**（见 `scripts/make_weekly_template.py` 的 `_KEEP`）：
    资产表样板=行 6、异常表样板=行 10、结论=行 13。
    """
    _put(sheet, 2, 1, f"报告周期:{report.window.label} | 项目:{report.project_name}")

    assets = report.assets
    lines: list[tuple[str, int, str]] = [("服务器总数", assets["total"], "已启用并纳入巡检的全部主机")]
    for type_name, count in assets["by_type"].items():
        lines.append((type_name, count, ""))
    for environment, count in assets["by_environment"].items():
        lines.append((f"机房分布:{environment}", count, ""))
    asset_rows = _fit_rows(sheet, sample_row=6, count=max(1, len(lines)), span=(3, 8))
    for row, (name, count, note) in zip(asset_rows, lines or [("（没有已启用的主机）", 0, "")]):
        _put(sheet, row, 1, name)
        _put(sheet, row, 2, count)
        _put(sheet, row, 3, note)

    # 异常表固定五行；插行后结论行会跟着下移，所以用偏移量算它的新位置。
    anomaly_rows = _fit_rows(sheet, sample_row=10, count=len(report.anomalies), span=(6, 8))
    for row, anomaly in zip(anomaly_rows, report.anomalies):
        _put(sheet, row, 1, anomaly["metric"])
        _put(sheet, row, 2, anomaly["threshold"])
        _put(sheet, row, 3, anomaly["count"])
        _put(sheet, row, 4, anomaly["examples"])
        _put(sheet, row, 5, anomaly["risk"])
        _put(sheet, row, 6, anomaly["advice"])

    conclusion_row = 13 + (max(1, len(lines)) - 1) + (max(1, len(report.anomalies)) - 1)
    _put(sheet, conclusion_row, 1, report.conclusion)


def _fill_details(sheet, report) -> None:  # noqa: ANN001
    """「巡检详情」：一行一台，列序与模板一致（A..N）。0 台时给一行说明。"""
    if report.hosts:
        rows = _fit_rows(sheet, sample_row=3, count=len(report.hosts))
    else:
        rows = _fit_rows(sheet, sample_row=3, count=1)

    if not report.hosts:
        _put(sheet, rows[0], 2, "本项目没有已启用的主机")
        return

    for row, host in zip(rows, report.hosts):
        _put(sheet, row, 1, host["index"])
        _put(sheet, row, 2, host["ip"])
        _put(sheet, row, 3, host["environment"])
        _put(sheet, row, 4, _detail_text(host["system_type"]))
        _put(sheet, row, 5, _detail_text(host["deployed_apps"]))
        _put(sheet, row, 6, _number_text(host["cpu_cores"]))
        _put(sheet, row, 7, _number_text(host["memory_capacity_gb"], 1))
        _put(sheet, row, 8, _number_text((host["disk_capacity_tb"] or 0) * 1024 if host["disk_capacity_tb"] else None))
        _put(sheet, row, 9, _percent_text(host["memory_usage"]))
        _put(sheet, row, 10, _percent_text(host["disk_usage"]))
        _put(sheet, row, 11, _detail_text(host["over_80_partitions"]))
        _put(sheet, row, 12, f"{host['disk_warn_percent']}%")
        _put(sheet, row, 13, host["risk"])
        _put(sheet, row, 14, host["suggestion"])


def _percent_text(value) -> str:  # noqa: ANN001
    if value is None or value == "":
        return "未采集"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:g}%"
    return str(value)


def _fill_risks(sheet, report) -> None:  # noqa: ANN001
    """「风险预判与建议」：A 序号 / B 风险项 / C 描述 / D 建议 / E 优先级。"""
    risks = report.risks or [{"item": "本周无需要预判的风险", "description": "", "action": "", "priority": "—"}]
    rows = _fit_rows(sheet, sample_row=3, count=len(risks))
    for index, (row, risk) in enumerate(zip(rows, risks), 1):
        _put(sheet, row, 1, index)
        _put(sheet, row, 2, risk["item"])
        _put(sheet, row, 3, risk["description"])
        _put(sheet, row, 4, risk["action"])
        _put(sheet, row, 5, risk["priority"])


def _fill_followups(sheet, report) -> None:  # noqa: ANN001
    """「本周处置跟踪」：**只**填 主机/IP 与 处置事项，其余留空给人填。"""
    followups = report.followups or [{"ip": "", "item": "本周无需跟踪的处置事项"}]
    rows = _fit_rows(sheet, sample_row=3, count=len(followups))
    for index, (row, item) in enumerate(zip(rows, followups), 1):
        _put(sheet, row, 1, index)
        _put(sheet, row, 2, item["ip"])
        _put(sheet, row, 3, item["item"])
        _put(sheet, row, 4, item["start"])
        _put(sheet, row, 5, item["end"])
        _put(sheet, row, 6, item["owner"])
        _put(sheet, row, 7, item["status"])
```

（`asdict` 若用不到就删掉那个 import；本文件**不允许**出现未使用的 import。）

- [ ] **Step 7: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q`
Expected: `22 passed`

- [ ] **Step 8: 提交**

```bash
git add pyproject.toml scripts/make_weekly_template.py iims_server/reporter/xlsx_weekly.py \
        iims_server/reporter/templates/weekly_report_template.xlsx tests/test_server_weekly_report.py
git commit -m "feat(reporter): 周报 xlsx 渲染（openpyxl 填清理过的模板 + 样式克隆 + 合并区重建）"
```

---

## Task 8: 下载路由 + 监控页入口 + 审计

**Files:**
- Modify: `iims_server/web/routes_monitoring.py`、`iims_server/web/templates/project_monitoring.html`
- Test: `tests/test_server_weekly_report.py`

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_server_weekly_report.py`）

```python
def _login_admin(login) -> None:  # noqa: ANN001
    """超管登录（`login` 夹具的真实签名是 `(username, password)`——**不是**把 `server_admin`
    那个 `(User, password)` 元组展开，`User` 不是用户名字符串）。"""
    response = login("root", "RootSecret123")
    assert response.status_code == 303, response.text


def test_weekly_report_route_downloads_xlsx(server_client, server_project, login):
    _login_admin(login)

    response = server_client.get(f"/projects/{server_project.slug}/monitoring/weekly-report")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith(_XLSX_MIME)
    assert response.content[:2] == b"PK", "响应不是 zip/xlsx"
    disposition = response.headers["content-disposition"]
    assert ".xlsx" in disposition and "filename*=UTF-8''" in disposition


def test_weekly_report_route_records_the_window_in_the_audit(
    server_client, server_conn, server_project, login
):
    _login_admin(login)
    server_client.get(f"/projects/{server_project.slug}/monitoring/weekly-report?week=2026-09-09")

    row = server_conn.execute(
        "SELECT detail_json FROM audit_log WHERE action = 'download_weekly_report'"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()

    assert row is not None, "下载周报没有写审计"
    detail = json.loads(row["detail_json"])
    assert detail["week"].startswith("2026-09-07"), detail
    assert "hosts" in detail
    assert "10.0.0" not in row["detail_json"], "审计里不该出现 IP 明细"


def test_weekly_report_route_needs_a_project_role(
    server_client, server_project, server_user, login
):
    """看不见这个项目的人拿到 **404**（与其它项目页同口径，不是 403）。"""
    assert login("alice", "Secret123456").status_code == 303
    response = server_client.get(f"/projects/{server_project.slug}/monitoring/weekly-report")
    assert response.status_code == 404


def test_monitoring_page_has_the_weekly_export_form(server_client, server_project, login):
    _login_admin(login)
    page = server_client.get(f"/projects/{server_project.slug}/monitoring")
    assert f'action="/projects/{server_project.slug}/monitoring/weekly-report"' in page.text
    assert "导出周报（Excel）" in page.text
```

（`server_user` 夹具（`alice` / `Secret123456`）只用来**建账号**——它建出的普通用户没有任何
项目授权，所以那条用例拿到 404；`server_admin` 夹具则不必出现在参数里：超管口令是
`login` 助手用的字面量。文件顶部补 `import json`。）
- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q -k route or export_form`
Expected: FAIL —— 404（路由还不存在）

- [ ] **Step 3: 加路由**

`iims_server/web/routes_monitoring.py`：在 `export_report` **之后**加：

```python
#: xlsx 的 MIME（`openpyxl` 产出的就是一个 zip 容器）。
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.get(
    "/projects/{project_id}/monitoring/weekly-report",
    dependencies=_REQUIRE_VIEW,
)
def export_weekly_report(
    request: Request,
    project_id: str,
    week: str = Query(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
):
    """导出**周巡检报告**（Excel）。

    - 默认周期 = **上一个完整自然周**；``?week=YYYY-MM-DD`` 取该日期所在的那一周。
    - 权限与其它报告一致（``VIEW_REPORTS``）；下载**写审计**（只记周区间与台数，不记 IP 明细）。
    - **按需生成、不落盘归档**（YAGNI）：要留档就把文件存到自己那儿。
    - 0 台已启用主机**也返回一份 xlsx**（详情表里有一行说明），不是错误页——与
      `/monitoring/report` 那个 HTML 提示页的取舍不同：周报是"给出去填的表"，空表也是表。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    from ..reporter.xlsx_weekly import WeeklyReportUnavailable, render_weekly_workbook
    from ..weekly_report import build_weekly_report, resolve_week

    window = resolve_week(week or None)
    report = build_weekly_report(scope, conn, project, window=window)
    try:
        content = render_weekly_workbook(report)
    except WeeklyReportUnavailable as exc:
        # 模板缺失 / 依赖漏装：**明确的中文原因 + 日志**，绝不 200 一个坏文件。
        logger.exception("周巡检报告生成失败：%s", exc)
        return PlainTextResponse(str(exc), status_code=500)

    audit_dao.record(
        conn,
        action="download_weekly_report",
        user_id=user.id,
        object_type="project",
        object_id=project.slug,
        project_id=project.slug,
        detail={"week": window.label, "hosts": len(report.hosts)},
        ip=deps.client_ip(request),
    )

    filename = (
        f"周巡检报告_{safe_name_component(project.name)}_{window.monday.isoformat()}.xlsx"
    )
    response = Response(content=content, media_type=XLSX_MIME)
    # RFC 5987：中文文件名只能用 filename*（裸 filename= 会被按 latin-1 糟蹋）。
    response.headers["Content-Disposition"] = (
        "attachment; filename=\"weekly-report.xlsx\"; "
        f"filename*=UTF-8''{quote(filename)}"
    )
    return response
```

补 import：`Query`（若未 import）、`Response` / `PlainTextResponse`（若未 import）、
`from ..dao import audit as audit_dao`。**验证**：`grep -n "HOST_DISK_WARN_PERCENT" iims_server/web/routes_monitoring.py`
应为空（Task 10 of 前半 已删）。

- [ ] **Step 4: 加页面入口**

`iims_server/web/templates/project_monitoring.html`：在 `{% if can_edit %}<section class="card">
<h2>导入 CSV</h2>` **之前**插入（**故意放在 `can_edit` 之外**：只读访客也有 `VIEW_REPORTS`，
应当能导出）：

```html
<section class="card">
  <h2>周巡检报告</h2>
  <p class="muted">
    导出<b>上一个完整自然周</b>（周一 00:00 → 下周一 00:00）的 Excel 周报：资产总览、
    本周异常汇总与结论、逐台巡检明细、风险预判与建议、本周处置跟踪。
    要导别的周，选一个<b>该周内</b>的日期即可（留空 = 上一个完整自然周）。
  </p>
  <form method="get" action="/projects/{{ project.slug }}/monitoring/weekly-report" class="actions">
    <label class="field"><span>报告周期（留空 = 上一个完整自然周）</span>
      <input type="date" name="week" value=""></label>
    <button type="submit" class="btn primary">导出周报（Excel）</button>
  </form>
</section>
```

- [ ] **Step 5: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_weekly_report.py tests/test_server_web_monitoring.py tests/test_server_projects_isolation.py tests/test_server_web_nested_forms.py -q`
Expected: 全过（监控页的 `<form>` 不嵌套，页面清单无需新增条目）

- [ ] **Step 6: 提交**

```bash
git add iims_server/web/routes_monitoring.py iims_server/web/templates/project_monitoring.html tests/test_server_weekly_report.py
git commit -m "feat(web): 周报下载口（VIEW_REPORTS + 审计）+ 监控页导出入口"
```

---

## Task 9: 冒烟、文档、整轮验证

**Files:**
- Modify: `scripts/smoke_server.py`、`AGENTS.md`、`docs/dev/testing.md`、`docs/dev/server-ops.md`

- [ ] **Step 1: 冒烟加一项**

`scripts/smoke_server.py`：在「主机监控报告 200、是自包含 HTML 且带下载文件名」那一项**之后**插入：

```python
    weekly = session.get(f"{monitoring_url}/weekly-report", allow_redirects=False, timeout=30)
    check(
        "周巡检报告 200、是 xlsx（PK 魔数）且带下载文件名",
        weekly.status_code == 200
        and weekly.content[:2] == b"PK"
        and "spreadsheetml" in weekly.headers.get("content-type", "")
        and ".xlsx" in weekly.headers.get("content-disposition", ""),
        f"HTTP {weekly.status_code}；type={weekly.headers.get('content-type')!r}",
    )
```

Run: `.venv311/bin/python scripts/smoke_server.py`
Expected: `冒烟结果：63 项通过，0 项失败`

- [ ] **Step 2: 改 `AGENTS.md`**

(a) §3 的模块清单段落里，`iims_server/reporter/` 那一处（若已有）加上周报渲染；并在
`executor.py` / `notify.py` 之后补一句：

```markdown
  **`weekly_report.py` 已建**（周巡检报告 Excel 导出的**装配**层：窗口 = 上一个完整自然周，
  内存/磁盘取窗口内**峰值**、其余指标取**最新**，只统计已启用主机；窗口内没采到的主机仍出行并
  标「未采集/未知」）。渲染在 `iims_server/reporter/xlsx_weekly.py`（**纯渲染**，吃装配结果吐
  bytes，不碰 DB）——模板是 `scripts/make_weekly_template.py` 由 `docs/req/零售终端平台巡检报告模板.xlsx`
  清理出的**派生版**（每张动态表一行空样式样板行），随包分发（`package-data` 的
  `iims_server.reporter`）。下载口 `GET /projects/{id}/monitoring/weekly-report`（`VIEW_REPORTS`，
  `?week=YYYY-MM-DD` 选周，**按需生成不落盘**，写 `download_weekly_report` 审计但不记 IP 明细）。
```

(b) §4 第 6 条里把「13 个 OS 指标」改成「14 个 OS 指标」，并补一句：

```markdown
   `autostart_missing`（未设开机自启）= **当前运行中且 `systemctl is-enabled` 明确为 `disabled`**
   的服务；`static`/`indirect`/`generated`/`alias` **不算**（没有 `[Install]` 段，enable 不适用）。
   命令末尾的 `; true` 是承重的：`while read … done` 的退出码会让健康主机被判采集失败
   （`tests/test_server_ssh_collector.py` 钉着）。
```

(c) §6 常用命令里，在主机监控那组之后加：

```bash
# 周巡检报告（Excel）：装配 + 渲染 + 下载口（不连真 SSH；模板缺失时报中文错而不是 200）
.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q
```

- [ ] **Step 3: 改 `docs/dev/testing.md`**

§7 的"服务端各模块自己定义的夹具"末尾追加：

```markdown
  - **周报用例**：`tests/test_server_weekly_report.py` 覆盖取数（峰值并列取最早）、窗口归一到周一、
    装配口径（未采集=未知）与 xlsx **读回校验**（单元格值 + 克隆行样式 == 样板行样式）。
    改模板必须跑 `scripts/make_weekly_template.py` 后再跑它。
```

- [ ] **Step 4: 改 `docs/dev/server-ops.md`**

在依赖/离线安装那一节补一句：`[server]` extra 现在含 `openpyxl`（周报导出用，纯 Python，
只多一个 `et_xmlfile`）——离线包与 Docker 构建都要带上它。

- [ ] **Step 5: 整轮验证（四条都要过）**

```bash
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py -m "not browser"
.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q
.venv311/bin/python scripts/smoke_server.py
.venv311/bin/python -m pytest -m browser -q --ignore=tests/test_ui.py
```
Expected: 默认套件 `0 failed`；周报用例全过；冒烟 `63 项通过，0 项失败`；浏览器车道 `26 passed`

- [ ] **Step 6: 手工看一眼（唯一无法自动化的部分）**

跑一次真服务，登录后打开监控页点「导出周报（Excel）」，用 Excel / Numbers 打开确认：
标题行、列宽、边框、合并单元格与模板一致，且数据行数与主机台数相符。

```bash
IIMS_DATA_DIR=/tmp/iims-weekly-check IIMS_SECRET_KEY_PATH=/tmp/iims-weekly-check/secret.key \
IIMS_ADMIN_PASSWORD='RootSecret123' IIMS_COOKIE_SECURE=0 \
.venv311/bin/python -m iims_server init --username root
IIMS_DATA_DIR=/tmp/iims-weekly-check IIMS_SECRET_KEY_PATH=/tmp/iims-weekly-check/secret.key \
IIMS_ADMIN_PASSWORD='RootSecret123' IIMS_COOKIE_SECURE=0 \
.venv311/bin/python -m uvicorn iims_server.web.asgi:app --port 8643
```
Expected: 下载到的 `.xlsx` 能打开，四张表都在，样式与模板目视一致

- [ ] **Step 7: 提交**

```bash
git add scripts/smoke_server.py AGENTS.md docs/dev/testing.md docs/dev/server-ops.md
git commit -m "docs+smoke: 周报导出（冒烟一项、模块清单、14 个指标、测试与运维说明）"
```

---

## 自审记录（写计划时逐条核对）

| 检查 | 结果 |
| --- | --- |
| spec §2 第 14 个指标 | Task 1（含 `; true` 与 `static/indirect` 口径的用例，并把全仓 6 处写死的 `13` 断言改成**派生**、散文改 14）+ Task 2（`_HOST_COLUMNS` 加列与漂移守卫） |
| spec §3.1 窗口 | Task 4（默认上一个完整周、`?week=` 归一到周一、非法回落、报告头写具体区间） |
| spec §3.2 两个 DAO | Task 3（`scope` 第一参数无默认、半开区间、并列取最早、空窗口不含主机） |
| spec §3.3 取数口径 | Task 5（`_PEAK_METRICS` / `_LATEST_METRICS`，拿不到不放 key） |
| spec §3.4 四张表 | Task 5（资产总览/异常汇总/结论/详情行）+ Task 6（风险/处置） |
| spec §3.4 偏离模板之处 | 未采集 → 风险等级「未知」+ 未采集建议（Task 5 有用例）；风险表不生成人工背景行（Task 6 有用例） |
| spec §4 渲染与模板 | Task 7（清理脚本 + package-data + `_fit_rows` 样式/合并区 + 读回校验） |
| spec §4.2 路由与入口 | Task 8（`VIEW_REPORTS` + 审计 + RFC 5987 + GET 表单） |
| spec §5 诚实降级 | 0 主机说明行（Task 7 用例）、模板缺失中文错误（Task 7 用例）、未采集（Task 5 用例）、峰值并列取最早（Task 3 用例）、参数非法回落（Task 4 用例） |
| spec §6 测试 | `tests/test_server_weekly_report.py` 新建 22 例；冒烟一项（Task 9） |
| spec §7 不做的事 | 计划里没有：落盘归档、CLI、继承上周、图表、多项目合并、推送 |
| 有无占位符 | 无 TBD/TODO；Task 5/6 给了完整实现；"实施提示"只出现在 Task 8 的 import 核对上（给了 grep 判据） |
| 类型一致性 | `WeeklyWindow` / `WeeklyReport` / `resolve_week` / `build_weekly_report` / `render_weekly_workbook` / `WeeklyReportUnavailable` / `TEMPLATE_PATH` / `weekly_peaks` / `weekly_latest` / `_fit_rows` 全程同名同签名；`WeeklyReport` 的 9 个字段在 Task 5 定义、Task 6 填全、Task 7 消费 |
| 前后半衔接 | Task 2 依赖前半的 `_HOST_COLUMNS` 现状；Task 5/6 依赖 `host_verdict().bad/.watch`（前半 Task 2 的 Step 3b 已定义）；Task 8 依赖前半删掉 `HOST_DISK_WARN_PERCENT` 的 web 引用 |

---

## 10. 实施记录（2026-09-19，B1–B9 执行期逐条记录）

计划是**一次性写出来的**，实施时被逐任务核对，下面这些是**计划本身的错**（不是实施者的自由发挥）。
每一条都已回写或已由代码注释永久记录；留此备忘，避免后续代理照抄。

| # | 任务 | 计划里的错 | 实际 | 怎么发现的 |
| --- | --- | --- | --- | --- |
| 1 | B1 | 只列了 4 个文件里写死的 `13`，漏了 `test_server_web_monitoring.py` 的 `assert "13" in response.text`、`test_server_host_collect.py` 的部分失败条数等 2 处 | 一并改成派生 | 实施时 RED 暴露 |
| 2 | B2 | 括注写「保持与 `COLLECTION_COMMANDS` 同一顺序」 | `_HOST_COLUMNS` 是**策展过的展示顺序**，从来就与采集顺序不同（`deployed_apps` 一直挂末尾）；新列放在 `已部署应用` 之前 | 实施者指出并保留更合理的一种 |
| 3 | B3 | 测试文件模块级写了 `pytest.importorskip("openpyxl")` | openpyxl 是 B7 才装的依赖，模块级 skip 会让 B3–B6 的用例**整片被跳过**（命令看着全绿，其实一条没跑）⇒ 已改成只在渲染用例内 skip | 派发前自查发现 |
| 4 | B5 | 测试里 `set_enabled_many(..., False)` 用位置参数 | 该参数是 **keyword-only**（`*, enabled: bool`）⇒ 必须 `enabled=False` | 实施时 `TypeError` |
| 5 | B5 | 代码块用了 `Any` 但没带 `from typing import Any` | 补上 | 实施时 |
| 6 | B7 | 清模板脚本**先删行再解合并** | openpyxl 的 `unmerge_cells` 会无条件 `del self._cells[坐标]`，而 `delete_rows` **不平移** `merged_cells` ⇒ `KeyError`。必须**先解合并、再删行** | 实施时崩溃 |
| 7 | B7 | 清样板行的循环写成清 `_KEEP` 里的**全部**行 | 那会把**标题行与表头行一起清空**（与 `_KEEP` 自己的注释、用例断言、验收条目全矛盾），且撞上 `MergedCell.value` 只读会 `AttributeError` ⇒ 只清 `_SAMPLE_ROWS`（摘要 6/10/13、另三表 3） | 实施时崩溃 + 逻辑自查 |
| 8 | B7 | `_fill_summary` 的异常表锚点写死 `sample_row=10` | 资产表插行后异常表整块下移，写死锚点会让**异常表与资产表重叠**、表头下没有数据 ⇒ 改成 `10 + (max(1, len(lines)) - 1)` | 实施时实测 |
| 9 | B7 | `_fill_followups` 的兜底字典缺 `start/end/owner/status` | 空项目用例直接 `KeyError` | 实施时 |
| 10 | B7 | 测试断言 `L3 == 80`（数值） | 实现写的是文本 `"80%"`，与模板"磁盘阈值"列的形态一致 ⇒ 改**测试** | 实施时 |
| 11 | B7 | 测试里合并区期望列表按 `F9` 在 `F10` 前 | `sorted()` 下 `'F10:H10' < 'F9:H9'` ⇒ 只调整期望顺序（集合不变） | 实施时 |

| 12 | B8 | 计划说「监控页新增的表单/路由**无需**登记页面清单」 | 隔离套件按 **AST 形状**判定"渲染页面的 GET"，`_PAGE_TEMPLATES`（密文扫描）+ `_PAGES_EXCEPTIONS`（非 form 页面）**都要登记**，计数 25→26；既有先例 `project_report_file` 逐字同款 | 实施时两条守卫双红 |
| 13 | B8 | 计划完全没提 `audit.ACTION_LABELS` | `tests/test_server_audit_labels.py::test_every_audit_action_has_a_label` 要求每个审计 action 有中文标签 ⇒ 补 `"download_weekly_report": "下载周巡检报告"` | 实施时全量套件红 |
| 14 | B8 | `_login_admin` 的用例签名漏了 `server_admin` 夹具 | 没有它，`root` 用户**根本不存在** ⇒ 登录静默失败、断言落在 200 的登录页上（症状是 "content-type 不是 xlsx"） | 实施时 RED 输出暴露 |
| 15 | B8 | 计划代码块用 `logger.exception`，但该模块**没有** `logger` | 按同目录 `routes_bundle.py` 的写法加模块级 `_logger = logging.getLogger(__name__)`（不新造日志基建） | 实施时 |
| 16 | B8 | 计划没给 `WeeklyReportUnavailable → 500` 路由分支的用例 | 已由 B9 补（模板缺失时断言 500 + 中文原因，覆盖 spec §5 的"绝不 200 一个坏文件"） | 终审/自审发现 |

**已额外验证、不再是风险的点**：

- **模板真的进了 wheel**（`pip wheel .` 后 `unzip -l` 可见
  `iims_server/reporter/templates/weekly_report_template.xlsx`）——`package-data` 对**非 editable** 构建生效，
  不是"只在源码树里能跑"。
- **`test_server_package.py::test_module_entry_point_prints_version` 会在"跑全量套件的同时提交"时假红**：
  它把进程内缓存的 `git rev-list --count HEAD` 与子进程现算值对比，提交会改计数。**这不是回归**，
  重跑即绿；已记入 `docs/dev/pitfalls.md` §7.6（连同"模块级 `importorskip` 会让整片用例被跳过"）。
- **模板确实进了 wheel**：`pip wheel . --no-deps` 后 `unzip -l` 可见
  `iims_server/reporter/templates/weekly_report_template.xlsx`（`package-data` 对**非 editable** 构建生效）。
