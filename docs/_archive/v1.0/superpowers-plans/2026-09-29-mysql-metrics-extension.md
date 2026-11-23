# MySQL 巡检指标扩展 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

> **环境提示（2026-09-29 实测）**：本机虚拟环境是 **`.venv311/`**（Python 3.11.15），
> `.venv/` **不存在**（`.gitignore` 同时忽略两者；`AGENTS.md` §6 写的 `.venv` 已过时）。
> 下文命令里的 `.venv/bin/python` 一律替换为 **`.venv311/bin/python`**。
> 另：本机没有 `superpowers:subagent-driven-development` 技能，执行时按「每个任务派一个
> 全新 subagent + 任务间 review」的方式手工等价实现即可。

**Goal:** 给 IIMS 的 MySQL 巡检补齐 8 个告警级原子指标（`mysql_up` / 主从复制三项 / 连接数两项 / 慢查询计数与近 5 分钟增量），并对齐 Prometheus 命名。

**Architecture:** 采集侧（`iims/core/db_checkers.py`）在现有 `_check_mysql` 里新增采集逻辑；指标**双轨**输出——`metrics` 保留中文展示键（报告/UI 直接展示），新增 `DbCheck.prometheus_metrics` 承载英文 Prometheus 名（仅另存，不展示）。跨轮差分靠新增的纯函数模块 `iims/core/db_metrics_history.py`（JSONL 快照），路径由 `config.db_metrics_history_path()` 按项目现值计算。服务端 `item_result.detail_json` 的读写是白名单式的，必须显式加上新字段。

**Tech Stack:** Python 3.11+、标准库（`json` / `pathlib`）、PyMySQL（延迟导入）、pytest（全部离线，注入假驱动）。

**Spec:** [docs/superpowers/specs/2026-09-29-mysql-metrics-extension-design.md](../specs/2026-09-29-mysql-metrics-extension-design.md)

---

## 文件结构

| 文件 | 职责 | 变更 |
| --- | --- | --- |
| `iims/core/db_metrics_history.py` | JSONL 快照读写（纯函数，收显式 `path`） | 新增 |
| `iims/core/config.py` | `db_metrics_history_path()` + 2 个常量 | 修改 |
| `iims/core/db_models.py` | `DbCheck.prometheus_metrics` 字段 | 修改 |
| `iims/core/db_checkers.py` | 3 项采集（主从 / 原子连接数 / 慢查询计数+增量）+ `mysql_up` 内联 | 修改 |
| `iims_server/executor.py` | `detail_json` 往返带上 `prometheus_metrics` | 修改 |
| `tests/test_db_metrics_history.py` | 快照模块离线用例 | 新增 |
| `tests/test_db_checkers.py` | 主从 / `mysql_up` / 原子 / 差分用例 | 修改 |
| `tests/test_db_models.py` | 新字段默认值用例 | 修改 |
| `tests/test_config.py` | 路径函数项目感知用例 | 修改 |
| `tests/test_server_slow_sql_history.py` | 服务端往返用例 | 修改 |
| `docs/2026-09-11-database-metrics-monitoring-design.md` | 基设文档同步 | 修改 |

**任务顺序**：Task 1–3 是纯新增（互不依赖、各自可独立提交），Task 4–6 逐个往 `_check_mysql` 上挂采集，Task 7 打通服务端持久化，Task 8 同步文档，Task 9 全量验收。

---

### Task 1: 配置——项目感知的快照路径函数

**Files:**
- Modify: `iims/core/config.py`（`__all__` 与 DB 常量区）
- Test: `tests/test_config.py`

- [ ] **Step 1: 写失败测试**

在 `tests/test_config.py` 末尾追加：

```python
def test_db_metrics_history_path_follows_project(tmp_path, monkeypatch):
    """快照路径按 DATA_DIR 与 ACTIVE_PROJECT 的现值计算（不是模块常量）。"""
    from iims.core import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.set_active_project(None)
    try:
        assert config.db_metrics_history_path() == tmp_path / "db_metrics_history.jsonl"
        config.set_active_project("demo")
        assert (
            config.db_metrics_history_path()
            == tmp_path / "projects" / "demo" / "db_metrics_history.jsonl"
        )
    finally:
        config.set_active_project(None)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_config.py::test_db_metrics_history_path_follows_project -q`
Expected: FAIL，`AttributeError: module 'iims.core.config' has no attribute 'db_metrics_history_path'`

- [ ] **Step 3: 实现**

在 `iims/core/config.py` 的 `__all__` 列表中，`"DB_BE_ALIVE_WARN_RATIO",` 之后插入三行：

```python
    "db_metrics_history_path",
    "DB_METRICS_LOOKBACK_SECONDS",
    "DB_METRICS_HISTORY_TAIL_LINES",
```

在 `DB_DEFAULT_PORTS` 那一行之后（`#: 分享配置默认值` 注释之前）插入：

```python
def db_metrics_history_path() -> Path:
    """当前项目的指标快照文件（JSONL）；未设项目时退回 DATA_DIR。

    必须是**函数**而非模块常量：`ACTIVE_PROJECT` 是运行期可变全局，模块级常量在导入时
    就求值了，做不到"切项目即换文件"。同理按 `DATA_DIR` 的现值现算，便于测试 monkeypatch
    重定向（与 `_targets_path()` 同一套路）。
    """
    return active_root() / "db_metrics_history.jsonl"


# 「慢查询5分钟增量」的回看窗口；读基线时从文件末尾向前扫描的行数上限
# （200 行 ≈ 16 小时容量，见设计 §6.2）
DB_METRICS_LOOKBACK_SECONDS = 300
DB_METRICS_HISTORY_TAIL_LINES = 200
```

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_config.py -q`
Expected: PASS（全部）

- [ ] **Step 5: 提交**

```bash
git add iims/core/config.py tests/test_config.py
git commit -m "feat(db): 新增项目感知的指标快照路径与窗口常量"
```

---

### Task 2: 快照模块 `db_metrics_history.py`

**Files:**
- Create: `iims/core/db_metrics_history.py`
- Test: `tests/test_db_metrics_history.py`

设计依据：spec §6。关键语义——**先读基线、再落新值**（避免本轮自己当基线，由调用方保证顺序）；读取从末尾向前扫、取窗口内**最末**一条；单行损坏跳过；读不到一律返回 `None` 不抛。

- [ ] **Step 1: 写失败测试**

创建 `tests/test_db_metrics_history.py`：

```python
"""db_metrics_history 离线测试：纯文件读写，不连数据库、不碰真实用户目录。"""

import json

from iims.core import config
from iims.core.db_metrics_history import append_snapshot, read_baseline


def _baseline(path, instance, *, now_ts, lookback=300.0, tail=200):
    return read_baseline(
        path, instance, now_ts=now_ts, lookback_seconds=lookback, tail_lines=tail
    )


def test_append_then_read_hits(tmp_path):
    path = tmp_path / "h.jsonl"
    append_snapshot(path, "门户系统-主库", 1000, now_ts=1000.0)
    assert _baseline(path, "门户系统-主库", now_ts=1100.0) == 1000


def test_append_creates_missing_parent_dir(tmp_path):
    path = tmp_path / "nested" / "h.jsonl"
    append_snapshot(path, "A", 1, now_ts=1.0)
    assert path.exists()


def test_record_shape(tmp_path):
    path = tmp_path / "h.jsonl"
    append_snapshot(path, "A", 7, now_ts=1234.5)
    record = json.loads(path.read_text(encoding="utf-8").strip())
    assert record == {"ts": 1234.5, "instance": "A", "slow_queries": 7}


def test_cross_instance_isolated(tmp_path):
    path = tmp_path / "h.jsonl"
    append_snapshot(path, "A", 10, now_ts=1000.0)
    assert _baseline(path, "B", now_ts=1010.0) is None


def test_outside_window_misses(tmp_path):
    path = tmp_path / "h.jsonl"
    append_snapshot(path, "A", 10, now_ts=1000.0)
    assert _baseline(path, "A", now_ts=1400.0) is None  # 400s > 300s 窗口


def test_picks_latest_in_window(tmp_path):
    path = tmp_path / "h.jsonl"
    append_snapshot(path, "A", 10, now_ts=1000.0)
    append_snapshot(path, "A", 20, now_ts=1100.0)
    assert _baseline(path, "A", now_ts=1150.0) == 20


def test_missing_file_returns_none(tmp_path):
    assert _baseline(tmp_path / "nope.jsonl", "A", now_ts=1.0) is None


def test_empty_file_returns_none(tmp_path):
    path = tmp_path / "h.jsonl"
    path.write_text("", encoding="utf-8")
    assert _baseline(path, "A", now_ts=1.0) is None


def test_corrupt_line_is_skipped(tmp_path):
    path = tmp_path / "h.jsonl"
    path.write_text(
        '{"ts": 1.0, "instance": "A", "slow_queries"\n', encoding="utf-8"
    )  # 损坏的「一行」必须自带换行，否则会与 append 的记录拼成同一行
    append_snapshot(path, "A", 42, now_ts=1000.0)
    assert _baseline(path, "A", now_ts=1010.0) == 42


def test_tail_lines_bounds_search(tmp_path):
    path = tmp_path / "h.jsonl"
    append_snapshot(path, "A", 10, now_ts=1000.0)  # 会被 tail=2 截掉
    append_snapshot(path, "B", 20, now_ts=1001.0)
    append_snapshot(path, "B", 30, now_ts=1002.0)
    assert _baseline(path, "A", now_ts=1010.0, tail=2) is None


def test_uses_project_scoped_default_path(tmp_path, monkeypatch):
    """未显式传 path 的调用方（db_checkers）拿到的是项目作用域文件。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.set_active_project(None)
    try:
        assert config.db_metrics_history_path() == tmp_path / "db_metrics_history.jsonl"
    finally:
        config.set_active_project(None)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_db_metrics_history.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'iims.core.db_metrics_history'`

- [ ] **Step 3: 实现**

创建 `iims/core/db_metrics_history.py`：

```python
"""数据库指标快照（JSONL）：跨轮差分所需的「上一轮基线」读写。

纯函数模块：不依赖 Qt、不依赖任何数据库驱动，所有函数都收**显式 path**，
便于测试注入临时文件（AGENTS.md §2 第 3 条：会落盘的测试必须先重定向数据目录）。

用途：`Slow_queries` 是自实例启动以来的累计计数器（Prometheus 里的 counter），
单轮快照只能看到总数、看不出「近 5 分钟涨了多少」，必须跨轮差分。本模块负责把每轮
取值按行追加落盘，并在下一轮读出窗口内最近的一条作基线。

调用约定：**先 read_baseline、再 append_snapshot**（由 db_checkers 保证）——
顺序反了会让本轮自己成为自己的基线，增量恒为 0。
"""

from __future__ import annotations

import json
from pathlib import Path

__all__ = ["read_baseline", "append_snapshot"]


def read_baseline(
    path: Path | str,
    instance_name: str,
    *,
    now_ts: float,
    lookback_seconds: float,
    tail_lines: int,
) -> int | None:
    """读窗口内同实例最近一次的 slow_queries 基线；找不到返回 None。

    从文件末尾向前扫最多 ``tail_lines`` 行（追加是时序的，越靠后越新），取第一条
    「同实例 + ``ts >= now_ts - lookback_seconds``」的记录并立即返回。单行损坏、
    字段非法或实例不匹配的行一律跳过；文件不存在/不可读、没有任何合法基线时返回
    ``None``，**不抛异常**（调用方据此跳过「增量」这一项，不影响 verdict）。
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    lines = text.splitlines()
    if tail_lines > 0:
        lines = lines[-tail_lines:]
    cutoff = now_ts - lookback_seconds
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if str(record.get("instance") or "") != instance_name:
            continue
        ts = record.get("ts")
        value = record.get("slow_queries")
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            continue
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        if ts < cutoff:
            # 追加是时序的：本条已早于窗口，更靠前的只会更早，无需继续扫
            return None
        return int(value)
    return None


def append_snapshot(
    path: Path | str,
    instance_name: str,
    slow_queries: int,
    *,
    now_ts: float,
) -> None:
    """把本轮的 slow_queries 追加为一行 JSONL（UTF-8，一行一条）。

    追加而非改写：POSIX 的 O_APPEND 保证整行原子写，多写者交错也不会撕裂行。
    目录不存在时自动创建；任何 OSError 原样抛出，由调用方决定是否降级
    （db_checkers 会转成中文 messages，不影响 verdict）。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": float(now_ts),
        "instance": str(instance_name),
        "slow_queries": int(slow_queries),
    }
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
```

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_db_metrics_history.py -q`
Expected: PASS（11 passed）

- [ ] **Step 5: 提交**

```bash
git add iims/core/db_metrics_history.py tests/test_db_metrics_history.py
git commit -m "feat(db): 新增指标快照模块（JSONL 跨轮基线读写）"
```

---

### Task 3: `DbCheck.prometheus_metrics` 字段

**Files:**
- Modify: `iims/core/db_models.py`（`DbCheck` dataclass）
- Test: `tests/test_db_models.py`

字段**加在最后**（`slow_queries` 之后）——`dataclass` 的位置参数顺序不变，任何按位置构造的调用方都不会被静默改义。

- [ ] **Step 1: 写失败测试**

在 `tests/test_db_models.py` 末尾追加：

```python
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
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_db_models.py -q -k prometheus`
Expected: FAIL，`TypeError: __init__() got an unexpected keyword argument 'prometheus_metrics'`

- [ ] **Step 3: 实现**

在 `iims/core/db_models.py` 的 `DbCheck` 里，`slow_queries` 字段之后追加：

```python
    # Prometheus 风格的指标名 → 值（如 {"mysql_up": "1"}）。
    # 与 metrics 的「中文展示键」双轨并存：metrics 负责报告/UI 展示（键同时就是标签），
    # 本字段只作另存，供后续监控/Prometheus 对接；**不参与展示、不影响 verdict**。
    # 放在最后是有意的：不改变 dataclass 既有字段的位置顺序。
    prometheus_metrics: dict[str, str] = field(default_factory=dict)
```

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_db_models.py -q`
Expected: PASS（全部）

- [ ] **Step 5: 提交**

```bash
git add iims/core/db_models.py tests/test_db_models.py
git commit -m "feat(db): DbCheck 新增 prometheus_metrics 双轨字段"
```

---

### Task 4: `mysql_up` 内联 + 主从复制三项

这是本计划**唯一会改动既有断言**的任务，原因是新增的主从查询会在「未配置复制」时写入一条 messages。

**Files:**
- Modify: `iims/core/db_checkers.py`
- Modify: `tests/test_db_checkers.py`（假驱动 + 既有断言 + 新增用例）

- [ ] **Step 1: 扩展假驱动（测试基础设施）**

在 `tests/test_db_checkers.py` 的 `_FakeMysqlCursor` **之前**插入列名表（顺序 = handler 返回行元组的顺序，这里用 MySQL 8.0 的真实列序）：

```python
#: 需要按列名取值的假查询：列名顺序必须与 handler 返回的**行元组顺序**一致。
#: 真实驱动由 cursor.description 提供这份信息；假驱动只能在这里手工给。
_FAKE_DESCRIPTIONS: dict[str, tuple[str, ...]] = {
    "show slave status": (
        "Slave_IO_State", "Master_Host", "Master_User", "Master_Port", "Connect_Retry",
        "Master_Log_File", "Read_Master_Log_Pos", "Relay_Log_File", "Relay_Log_Pos",
        "Relay_Master_Log_File", "Slave_IO_Running", "Slave_SQL_Running",
        "Replicate_Do_DB", "Replicate_Ignore_DB", "Replicate_Do_Table",
        "Replicate_Ignore_Table", "Replicate_Wild_Do_Table",
        "Replicate_Wild_Ignore_Table", "Last_Errno", "Last_Error", "Skip_Counter",
        "Exec_Master_Log_Pos", "Relay_Log_Space", "Until_Condition", "Until_Log_File",
        "Until_Log_Pos", "Master_SSL_Allowed", "Master_SSL_CA_File",
        "Master_SSL_CA_Path", "Master_SSL_Cert", "Master_SSL_Cipher", "Master_SSL_Key",
        "Seconds_Behind_Master",
    ),
}


def _description_for(sql):
    """按 SQL 片段给出 cursor.description 形状（仅 SHOW SLAVE STATUS 需要）。"""
    text = " ".join(str(sql).lower().split())
    for key, columns in _FAKE_DESCRIPTIONS.items():
        if key in text:
            return [(name,) + (None,) * 6 for name in columns]
    return None
```

把 `_FakeMysqlCursor.execute` 改成同时记录 `description`：

```python
    def execute(self, sql, params=None):
        self._rows = list(self._handler(sql, params))
        self.description = _description_for(sql)
        return len(self._rows)
```

在 `_mysql_handler` 的 `if "events_statements_summary_by_digest" in s:` 分支**之前**插入默认应答（未配置复制）：

```python
    if "show slave status" in s:
        return []
```

- [ ] **Step 2: 更新既有断言（未配置复制会写 messages）**

`tests/test_db_checkers.py::test_mysql_ok_path` 的 `assert check.messages == []` 改为：

```python
    # 未配置主从复制（单实例）属正常情形：不输出主从指标，仅记一句说明
    assert check.messages == ["未配置主从复制"]
```

- [ ] **Step 3: 写失败测试**

在 `tests/test_db_checkers.py` 的 `# ---------- MySQL 慢 SQL（performance_schema） ----------` 之前插入：

```python
# ---------- MySQL 主从复制 ----------


def _slave_row(**overrides):
    """按 SHOW SLAVE STATUS 的列顺序构造一行；未指定的列填空串。"""
    columns = _FAKE_DESCRIPTIONS["show slave status"]
    values = {name: "" for name in columns}
    values.update(overrides)
    return tuple(values[name] for name in columns)


def _slave_handler(row):
    """row=None 表示未配置复制（空结果集）。"""

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "show slave status" in s:
            return [] if row is None else [row]
        return _mysql_handler(sql, params)

    return handler


def test_mysql_slave_healthy(monkeypatch):
    row = _slave_row(
        Slave_IO_Running="Yes", Slave_SQL_Running="Yes", Seconds_Behind_Master=12
    )
    conn = _FakeMysqlConn(_slave_handler(row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert check.metrics["主从IO线程"] == "Yes"
    assert check.metrics["主从SQL线程"] == "Yes"
    assert check.metrics["主从延迟"] == "12s"
    assert check.prometheus_metrics["mysql_slave_status_slave_io_running"] == "1"
    assert check.prometheus_metrics["mysql_slave_status_slave_sql_running"] == "1"
    assert check.prometheus_metrics["mysql_slave_status_seconds_behind_master"] == "12"
    assert "未配置主从复制" not in check.messages


def test_mysql_slave_zero_lag_renders_as_0s(monkeypatch):
    """延迟为 0（完全同步）是最常见的健康值，必须渲染成 "0s" 而不是 "0us"。"""

    row = _slave_row(
        Slave_IO_Running="Yes", Slave_SQL_Running="Yes", Seconds_Behind_Master=0
    )
    conn = _FakeMysqlConn(_slave_handler(row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert check.metrics["主从延迟"] == "0s"
    assert check.prometheus_metrics["mysql_slave_status_seconds_behind_master"] == "0"


def test_mysql_slave_io_not_running_fails(monkeypatch):
    row = _slave_row(
        Slave_IO_Running="No", Slave_SQL_Running="Yes", Seconds_Behind_Master=0
    )
    conn = _FakeMysqlConn(_slave_handler(row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert not check.is_ok()
    assert any("主从 IO 线程未运行" in m for m in check.messages)
    assert check.prometheus_metrics["mysql_slave_status_slave_io_running"] == "0"


def test_mysql_slave_sql_not_running_fails(monkeypatch):
    row = _slave_row(
        Slave_IO_Running="Yes", Slave_SQL_Running="No", Seconds_Behind_Master=0
    )
    conn = _FakeMysqlConn(_slave_handler(row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert not check.is_ok()
    assert any("主从 SQL 线程未运行" in m for m in check.messages)


def test_mysql_slave_connecting_fails(monkeypatch):
    row = _slave_row(
        Slave_IO_Running="Connecting", Slave_SQL_Running="Yes", Seconds_Behind_Master=None
    )
    conn = _FakeMysqlConn(_slave_handler(row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert not check.is_ok()
    assert any("Connecting" in m for m in check.messages)
    assert check.prometheus_metrics["mysql_slave_status_slave_io_running"] == "0"


def test_mysql_slave_lag_null_fails(monkeypatch):
    row = _slave_row(
        Slave_IO_Running="Yes", Slave_SQL_Running="Yes", Seconds_Behind_Master=None
    )
    conn = _FakeMysqlConn(_slave_handler(row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert not check.is_ok()
    assert any("主从延迟不可读" in m for m in check.messages)
    assert check.metrics["主从延迟"] == "-"
    # 延迟不可得 → 该 Prometheus key 不输出（对齐「拿不到的指标不要输出 key」）
    assert "mysql_slave_status_seconds_behind_master" not in check.prometheus_metrics


def test_mysql_no_replication_keeps_ok(monkeypatch):
    conn = _FakeMysqlConn(_slave_handler(None))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    for key in ("主从IO线程", "主从SQL线程", "主从延迟"):
        assert key not in check.metrics
    for key in (
        "mysql_slave_status_slave_io_running",
        "mysql_slave_status_slave_sql_running",
        "mysql_slave_status_seconds_behind_master",
    ):
        assert key not in check.prometheus_metrics
    assert "未配置主从复制" in check.messages


def test_mysql_slave_query_failure_keeps_ok(monkeypatch):
    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "show slave status" in s:
            raise RuntimeError("no privilege")
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert any("主从状态查询失败" in m for m in check.messages)
    assert "主从IO线程" not in check.metrics


def test_mysql_up_present_on_success(monkeypatch):
    conn = _FakeMysqlConn(_mysql_handler)
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)
    assert check.prometheus_metrics["mysql_up"] == "1"


def test_mysql_up_absent_on_connection_failure(monkeypatch):
    def connect(**kw):
        raise ConnectionRefusedError(61, "Connection refused")

    _install_fake_pymysql(monkeypatch, connect)
    check = check_db_instance(_inst(kind="mysql"))

    assert not check.is_ok()
    assert "mysql_up" not in check.prometheus_metrics
```

- [ ] **Step 4: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_db_checkers.py -q -k "slave or mysql_up"`
Expected: FAIL（`KeyError: '主从IO线程'` 等；`mysql_up` 两条也不通过）

- [ ] **Step 5: 实现——列名定位助手**

在 `iims/core/db_checkers.py` 的 `row_field` 函数之后插入：

```python
def _column_positions(cur) -> dict[str, int]:
    """从 cursor.description 建立「列名小写 → 下标」映射。

    仅 `SHOW SLAVE STATUS` 这类**必须按列名取值**的查询需要它：默认 cursor 返回元组，
    `row_field` 只认字典行、取不到值；拿到 description 里的下标后交给 `cell()`
    （名优先、非字典行回退下标）。

    description 缺失（部分假驱动 / 未执行过语句）时返回空 dict——元组行于是取不到值，
    降级为 None，不会误取某一列。
    """
    positions: dict[str, int] = {}
    for index, column in enumerate(getattr(cur, "description", None) or []):
        try:
            name = str(column[0]).strip().lower()
        except (TypeError, IndexError):
            continue
        if name:
            positions[name] = index
    return positions


def _slave_state(row, positions: dict[str, int], name: str):
    """按列名取 SHOW SLAVE STATUS 的一列；取不到返回 None。

    用「越界哨兵」串起 `cell()` 的既有语义：description 里没有该列时传 `len(row)`
    作为下标，`row[len(row)]` 必然 IndexError 被 `cell` 吞掉返回 None——
    避免退化成 `row[-1]`（那会静默取到最后一列，即把别列的值当成本列的值）。
    """
    return cell(row, positions.get(name.strip().lower(), len(row)), name)
```

- [ ] **Step 6: 实现——主从采集器**

在 `_collect_mysql_uptime` 函数之后插入：

```python
def _collect_mysql_slave(
    cur, metrics: dict[str, str], prometheus: dict[str, str], messages: list[str]
) -> str | None:
    """采集主从复制三项；返回「应使 verdict=fail 的中文原因」，无问题返回 None。

    判定（对齐设计 §5.2）：IO 与 SQL 线程都必须为 'Yes'；两者都 Yes 却拿不到延迟
    （NULL）同样视为异常。未配置复制（空结果集）不是故障——不输出任何主从指标，
    只在 messages 记一句说明（与 Doris「审计日志未开启」的降级写法一致），
    不影响 verdict。
    """
    rows = _guard(messages, "主从状态", lambda: _fetch_rows(cur, "SHOW SLAVE STATUS"))
    if rows is None:
        return None
    if not rows:
        messages.append("未配置主从复制")
        return None
    if len(rows) > 1:
        # 多源复制会返回多行；本次只检查第一个通道（已知限制，见设计 §12）
        messages.append(f"存在 {len(rows)} 个复制通道，仅检查第一个")
    positions = _column_positions(cur)
    row = rows[0]
    io_state = _slave_state(row, positions, "Slave_IO_Running")
    sql_state = _slave_state(row, positions, "Slave_SQL_Running")
    lag_raw = _slave_state(row, positions, "Seconds_Behind_Master")
    io_text = str(io_state).strip() if io_state is not None else ""
    sql_text = str(sql_state).strip() if sql_state is not None else ""
    lag = _to_int(lag_raw)

    metrics["主从IO线程"] = io_text or "-"
    metrics["主从SQL线程"] = sql_text or "-"
    # 延迟为 0（完全同步）是最常见的健康值；`_format_seconds(0)` 会渲染成 "0us"
    # （它是为亚秒级慢 SQL 设计的），用在延迟上语义误导，故 0 显式写成 "0s"
    if lag is None:
        metrics["主从延迟"] = "-"
    elif lag <= 0:
        metrics["主从延迟"] = "0s"
    else:
        metrics["主从延迟"] = _format_seconds(lag)
    prometheus["mysql_slave_status_slave_io_running"] = "1" if io_text == "Yes" else "0"
    prometheus["mysql_slave_status_slave_sql_running"] = "1" if sql_text == "Yes" else "0"
    if lag is not None:
        prometheus["mysql_slave_status_seconds_behind_master"] = str(lag)

    if io_text != "Yes":
        return f"主从 IO 线程未运行（{io_text or '未知'}）"
    if sql_text != "Yes":
        return f"主从 SQL 线程未运行（{sql_text or '未知'}）"
    if lag is None:
        return "主从延迟不可读（疑似配置异常）"
    return None
```

- [ ] **Step 7: 实现——`_check_mysql` 接线（`now` 参数 + `mysql_up` + verdict）**

把 `_check_mysql` 整函数替换为：

```python
def _check_mysql(
    instance: DbInstance, start: float, _connect, now: datetime | None = None
) -> DbCheck:
    conn = open_mysql_connection(instance, _connect)
    try:
        cur = conn.cursor()
        try:
            _fetch_rows(cur, "SELECT 1")
            metrics: dict[str, str] = {}
            prometheus: dict[str, str] = {}
            warnings: list[str] = []
            messages: list[str] = []
            slow_entries: list[SlowSqlEntry] = []
            # SELECT 1 成功（连接已建立）→ 存活指示器固定为 1；
            # 连接失败时走外层异常分支，该 key 自然不出现（fail 路径不输出指标）
            prometheus["mysql_up"] = "1"

            version = _fetch_scalar(cur, "SELECT VERSION()")
            if version is not None:
                metrics["版本"] = str(version)
            _collect_mysql_connections(cur, metrics, warnings, messages)
            _collect_mysql_buffer_pool(cur, metrics, messages)
            _collect_mysql_uptime(cur, metrics, messages)
            _collect_capacity(cur, instance, metrics, messages)
            _collect_mysql_slow_queries(cur, metrics, warnings, messages, slow_entries)
            _collect_mysql_slave(cur, metrics, prometheus, messages)
        finally:
            cur.close()
        return DbCheck(
            instance=instance,
            verdict="ok",
            elapsed_ms=_elapsed_ms(start),
            version=str(version) if version is not None else None,
            metrics=metrics,
            prometheus_metrics=prometheus,
            warnings=warnings,
            messages=messages,
            slow_queries=slow_entries,
        )
    finally:
        conn.close()
```

> 注意：本步**先不接管 verdict**（主从失败暂仍为 `ok`），留给 Step 8 与用例一起改——这样 Step 7 结束时 `-k "slave or mysql_up"` 里除 verdict 断言外的用例已能过，改动面更小。

- [ ] **Step 8: 实现——让主从故障接管 verdict**

把 `_check_mysql` 中 Step 7 加的 `_collect_mysql_slave(...)` 一行与 `verdict="ok",` 改为：

```python
            slave_failure = _collect_mysql_slave(cur, metrics, prometheus, messages)
```

```python
            verdict="fail" if slave_failure else "ok",
```

并在 `_check_mysql` 的 `return DbCheck(` 之前补一行（把失败原因写进 messages）：

```python
        if slave_failure:
            messages.append(slave_failure)
```

- [ ] **Step 9: 更新 dispatch 传 `now`**

在 `iims/core/db_checkers.py::check_db_instance` 里：

```python
        if instance.kind == "mysql":
            return _check_mysql(instance, start, _connect, now)
```

- [ ] **Step 10: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_db_checkers.py -q`
Expected: PASS（全部，含旧的 `test_mysql_ok_path`）

- [ ] **Step 11: 提交**

```bash
git add iims/core/db_checkers.py tests/test_db_checkers.py
git commit -m "feat(db): MySQL 巡检新增 mysql_up 与主从复制三项指标"
```

---

### Task 5: 连接数原子指标（复用同一次查询）

**Files:**
- Modify: `iims/core/db_checkers.py`（`_collect_mysql_connections` 及其调用点）
- Test: `tests/test_db_checkers.py`

- [ ] **Step 1: 写失败测试**

在 `tests/test_db_checkers.py` 的 `# ---------- MySQL 主从复制 ----------` 之前插入：

```python
# ---------- MySQL 连接数原子指标 ----------


def test_mysql_atomic_connection_metrics(monkeypatch):
    conn = _FakeMysqlConn(_mysql_handler)
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.prometheus_metrics["mysql_global_status_threads_connected"] == "42"
    assert check.prometheus_metrics["mysql_global_variables_max_connections"] == "100"
    assert check.metrics["连接数使用率"] == "42/100（42%）"


def test_mysql_connection_queries_are_not_duplicated(monkeypatch):
    """原子指标必须复用同一次 gather：每个变量只查一次（避免多 2 次往返/取值不一致）。"""
    calls: list[str] = []

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "threads_connected" in s or "max_connections" in s:
            calls.append(s)
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert len(calls) == 2


def test_mysql_connection_atomic_metrics_skipped_on_failure(monkeypatch):
    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "threads_connected" in s:
            raise RuntimeError("no privilege")
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert "mysql_global_status_threads_connected" not in check.prometheus_metrics
    assert "mysql_global_variables_max_connections" not in check.prometheus_metrics
    assert "连接数使用率" not in check.metrics
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_db_checkers.py -q -k "atomic or duplicated"`
Expected: FAIL（`KeyError: 'mysql_global_status_threads_connected'`）

- [ ] **Step 3: 实现**

把 `_collect_mysql_connections` 整个替换为：

```python
def _collect_mysql_connections(cur, metrics, prometheus, warnings, messages) -> None:
    """采集连接数：一次查询同时产出「连接数使用率」聚合与两个原子指标。

    Threads_connected 与 max_connections 只查这一次——聚合值与原子值同源，
    既省往返，也不会出现「同一实例同一轮里两个数对不上」。
    """
    def gather():
        threads = _show_number(cur, "SHOW GLOBAL STATUS LIKE 'Threads_connected'")
        maximum = _show_number(cur, "SHOW GLOBAL VARIABLES LIKE 'max_connections'")
        return threads, maximum

    result = _guard(messages, "连接数使用率", gather)
    if not result:
        return
    threads, maximum = result
    if threads is not None:
        prometheus["mysql_global_status_threads_connected"] = str(threads)
    if maximum:
        prometheus["mysql_global_variables_max_connections"] = str(maximum)
    if threads is None or not maximum:
        return
    ratio = threads / maximum
    metrics["连接数使用率"] = f"{threads}/{maximum}（{ratio * 100:.0f}%）"
    if ratio >= DB_CONN_WARN_RATIO:
        warnings.append(f"连接数使用率已达 {ratio * 100:.0f}%，接近上限")
```

在 `_check_mysql` 里把调用改成传入 `prometheus`：

```python
            _collect_mysql_connections(cur, metrics, prometheus, warnings, messages)
```

- [ ] **Step 4: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_db_checkers.py -q`
Expected: PASS（全部）

- [ ] **Step 5: 提交**

```bash
git add iims/core/db_checkers.py tests/test_db_checkers.py
git commit -m "feat(db): 连接数原子指标复用同一次查询产出"
```

---

### Task 6: 慢查询计数与近 5 分钟增量

**Files:**
- Modify: `iims/core/db_checkers.py`（新增 `_collect_mysql_slow_counter` + 调用点 + imports）
- Test: `tests/test_db_checkers.py`

- [ ] **Step 1: 写失败测试**

先给共享假驱动 `_mysql_handler` 补一条默认应答（**必需**：新采集器会对每个用例发这条查询，
而 `_mysql_handler` 末尾是 `raise AssertionError("未预期的 SQL")`，不补就会让所有 happy-path
用例的 messages 被 `慢查询计数查询失败：…` 污染）——插在 `show slave status` 分支**之前**：

```python
    if "slow_queries" in s:
        return [("Slow_queries", "0")]
```

在 `tests/test_db_checkers.py` 的 `# ---------- MySQL 主从复制 ----------` 之前插入：

```python
# ---------- MySQL 慢查询计数与跨轮增量 ----------


def _slow_counter_handler(value):
    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "slow_queries" in s:
            return [("Slow_queries", value)]
        return _mysql_handler(sql, params)

    return handler


_NOW = datetime.fromtimestamp(1_700_000_100.0)


def test_mysql_slow_counter_and_delta(monkeypatch, tmp_path):
    from iims.core import config
    from iims.core.db_metrics_history import append_snapshot

    path = tmp_path / "h.jsonl"
    append_snapshot(path, "门户系统-主库", 1000, now_ts=1_700_000_000.0)
    monkeypatch.setattr(config, "db_metrics_history_path", lambda: path)

    conn = _FakeMysqlConn(_slow_counter_handler("1027"))
    check = check_db_instance(_inst(kind="mysql"), now=_NOW, _connect=lambda i: conn)

    assert check.metrics["慢查询计数"] == "1027"
    assert check.metrics["慢查询5分钟增量"] == "+27"
    assert check.prometheus_metrics["mysql_global_status_slow_queries"] == "1027"
    assert check.prometheus_metrics["mysql_global_status_slow_queries:rate5m"] == "27"


def test_mysql_slow_counter_delta_skipped_on_restart(monkeypatch, tmp_path):
    from iims.core import config
    from iims.core.db_metrics_history import append_snapshot

    path = tmp_path / "h.jsonl"
    append_snapshot(path, "门户系统-主库", 5000, now_ts=1_700_000_000.0)
    monkeypatch.setattr(config, "db_metrics_history_path", lambda: path)

    conn = _FakeMysqlConn(_slow_counter_handler("3"))  # 实例重启后计数回落
    check = check_db_instance(_inst(kind="mysql"), now=_NOW, _connect=lambda i: conn)

    assert check.is_ok()
    assert check.metrics["慢查询计数"] == "3"
    assert "慢查询5分钟增量" not in check.metrics
    assert "mysql_global_status_slow_queries:rate5m" not in check.prometheus_metrics


def test_mysql_slow_counter_without_baseline_still_appends(monkeypatch, tmp_path):
    from iims.core import config

    path = tmp_path / "h.jsonl"
    monkeypatch.setattr(config, "db_metrics_history_path", lambda: path)

    conn = _FakeMysqlConn(_slow_counter_handler("1027"))
    check = check_db_instance(_inst(kind="mysql"), now=_NOW, _connect=lambda i: conn)

    assert check.is_ok()
    assert check.metrics["慢查询计数"] == "1027"
    assert "慢查询5分钟增量" not in check.metrics
    assert path.exists()  # 本轮仍落盘，供下一轮做基线


def test_mysql_slow_counter_missing_metric_keeps_ok(monkeypatch, tmp_path):
    from iims.core import config

    monkeypatch.setattr(config, "db_metrics_history_path", lambda: tmp_path / "h.jsonl")

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "slow_queries" in s:
            raise RuntimeError("no privilege")
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check = check_db_instance(_inst(kind="mysql"), now=_NOW, _connect=lambda i: conn)

    assert check.is_ok()
    assert "慢查询计数" not in check.metrics
    assert any("慢查询计数查询失败" in m for m in check.messages)


def test_mysql_slow_counter_append_failure_keeps_ok(monkeypatch, tmp_path):
    from iims.core import config

    target = tmp_path / "blocked"  # 用文件占住目录名，mkdir 必然失败
    target.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        config, "db_metrics_history_path", lambda: target / "h.jsonl"
    )

    conn = _FakeMysqlConn(_slow_counter_handler("5"))
    check = check_db_instance(_inst(kind="mysql"), now=_NOW, _connect=lambda i: conn)

    assert check.is_ok()
    assert check.metrics["慢查询计数"] == "5"
    assert any("指标快照落盘失败" in m for m in check.messages)
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_db_checkers.py -q -k slow_counter`
Expected: FAIL（`KeyError: '慢查询计数'`）

- [ ] **Step 3: 实现——imports**

在 `iims/core/db_checkers.py` 顶部，把

```python
from .db_models import DbCheck, DbInstance, SlowSqlEntry
```

改为（其上一行插入模块级 import）：

```python
from . import config, db_metrics_history
from .db_models import DbCheck, DbInstance, SlowSqlEntry
```

> 为什么用 `from . import config`（而不是 `from .config import XXX`）：快照路径必须在**调用时**经
> `config.db_metrics_history_path()` 取现值，测试才能 monkeypatch 它；直接 import 符号会在
> 导入期绑死，patch 不生效。

- [ ] **Step 4: 实现——采集器**

在 `_collect_mysql_slow_queries` 函数之后插入：

```python
def _collect_mysql_slow_counter(
    cur, instance: DbInstance, metrics, prometheus, messages, *, now: datetime | None = None
) -> None:
    """采集 `Slow_queries` 累计计数器，并与 JSONL 基线差分出「近 5 分钟增量」。

    口径（见设计 §6）：`Slow_queries` 是自实例启动以来的累计值（counter），单轮只能看到
    总数。本函数先读快照基线、再追加本轮取值，供下一轮差分；**先读后写**是关键，
    顺序反了本轮会自己当自己的基线。

    增量不可得的情形一律只跳过「增量」这一项，累计值与 verdict 都不受影响
    （AGENTS.md §4 单向降级）：无基线 / 实例重启导致计数回落 / 快照读写失败。
    """
    current = _guard(
        messages,
        "慢查询计数",
        lambda: _show_number(cur, "SHOW GLOBAL STATUS LIKE 'Slow_queries'"),
    )
    if current is None:
        return
    metrics["慢查询计数"] = str(current)
    prometheus["mysql_global_status_slow_queries"] = str(current)

    now_ts = (now or datetime.now()).timestamp()
    path = config.db_metrics_history_path()
    instance_name = str(instance.name)
    # 读基线：找不到/损坏/文件不存在都由 read_baseline 内部吞掉并返回 None
    baseline = db_metrics_history.read_baseline(
        path,
        instance_name,
        now_ts=now_ts,
        lookback_seconds=config.DB_METRICS_LOOKBACK_SECONDS,
        tail_lines=config.DB_METRICS_HISTORY_TAIL_LINES,
    )
    if baseline is not None and current > baseline:
        delta = current - baseline
        metrics["慢查询5分钟增量"] = f"+{delta}"
        prometheus["mysql_global_status_slow_queries:rate5m"] = str(delta)
    try:
        db_metrics_history.append_snapshot(path, instance_name, current, now_ts=now_ts)
    except OSError as exc:
        messages.append(f"指标快照落盘失败：{exc}")
```

- [ ] **Step 5: 实现——接线**

在 `_check_mysql` 里，`_collect_mysql_slow_queries(...)` 之后、`_collect_mysql_slave(...)` 之前插入（保证新 key 追加在既有 6 个 key 之后）：

```python
            _collect_mysql_slow_counter(
                cur, instance, metrics, prometheus, messages, now=now
            )
```

- [ ] **Step 6: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_db_checkers.py -q`
Expected: PASS（全部）

- [ ] **Step 7: 提交**

```bash
git add iims/core/db_checkers.py tests/test_db_checkers.py
git commit -m "feat(db): 新增慢查询计数与近 5 分钟增量（跨轮快照差分）"
```

---

### Task 7: 服务端 `detail_json` 往返

**Files:**
- Modify: `iims_server/executor.py`（`_result_row` 写入、`_db_report_from_rows` 读出）
- Test: `tests/test_server_slow_sql_history.py`

- [ ] **Step 1: 写失败测试**

在 `tests/test_server_slow_sql_history.py` 末尾追加：

```python
def test_db_detail_json_round_trips_prometheus_metrics():
    """db 行的 detail_json 必须带上 prometheus_metrics，且能从行重建回 DbCheck。"""
    from iims.core.db_models import DbCheck, DbInstance
    from iims_server.executor import _db_report_from_rows, _result_row

    instance = DbInstance(name="门户系统-主库", kind="mysql", host="10.0.0.1", port=3306)
    check = DbCheck(
        instance=instance,
        verdict="ok",
        metrics={"版本": "8.0.36"},
        prometheus_metrics={"mysql_up": "1", "mysql_global_status_slow_queries": "1027"},
    )
    row = _result_row("db", check, 0)
    assert row["detail"]["prometheus_metrics"] == {
        "mysql_up": "1",
        "mysql_global_status_slow_queries": "1027",
    }

    rebuilt = _db_report_from_rows(
        {"started_at": "2026-09-29 10:00:00", "finished_at": None},
        [{"detail_json": json.dumps(row["detail"], ensure_ascii=False),
          "verdict": "ok", "elapsed_ms": 12.0}],
    )
    assert rebuilt.checks[0].prometheus_metrics == check.prometheus_metrics


def test_db_detail_json_without_prometheus_metrics_is_backward_compatible():
    """旧行没有该键时应重建为空 dict，而不是抛异常。"""
    from iims_server.executor import _db_report_from_rows

    detail = {"instance": {"name": "A-主库", "kind": "mysql", "host": "h", "port": 3306}}
    rebuilt = _db_report_from_rows(
        {"started_at": "2026-09-29 10:00:00", "finished_at": None},
        [{"detail_json": json.dumps(detail), "verdict": "ok", "elapsed_ms": 1.0}],
    )
    assert rebuilt.checks[0].prometheus_metrics == {}
```

> 若该文件已有的用例里 `_db_report_from_rows` 的入参不是 dict（而是 `sqlite3.Row`），就照抄该文件现有用例的调用形状；`sqlite3.Row` 支持 `row["detail_json"]`，本用例的 dict 也支持，行为一致。

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_server_slow_sql_history.py -q -k prometheus`
Expected: FAIL，`KeyError: 'prometheus_metrics'`（写入侧未加该键）

- [ ] **Step 3: 实现——写入**

在 `iims_server/executor.py::_result_row` 的 db 分支里，`"metrics"` 那一行之后插入：

```python
            "prometheus_metrics": dict(
                getattr(check, "prometheus_metrics", None) or {}
            ),
```

- [ ] **Step 4: 实现——读出**

在 `iims_server/executor.py::_db_report_from_rows` 里，`metrics=dict(detail.get("metrics") or {}),` 之后插入：

```python
                prometheus_metrics=dict(detail.get("prometheus_metrics") or {}),
```

- [ ] **Step 5: 运行测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_server_slow_sql_history.py -q`
Expected: PASS（全部）

- [ ] **Step 6: 提交**

```bash
git add iims_server/executor.py tests/test_server_slow_sql_history.py
git commit -m "feat(server): db 巡检结果持久化 prometheus_metrics 字段"
```

---

### Task 8: 同步基础设计文档

**Files:**
- Modify: `docs/2026-09-11-database-metrics-monitoring-design.md`（§6.1 MySQL 表追加 8 行、表后新增「跨轮差分快照」小节、§6 末尾追加「双轨命名」注）

AGENTS.md §8 要求「实现与文档必须同步」。

- [ ] **Step 1: 扩展 §6.1 MySQL 指标表**

在 `docs/2026-09-11-database-metrics-monitoring-design.md` 的 §6.1 表末（「缓冲池占用」那一行之后）追加 8 行：

```markdown
| 存活 | `SELECT 1` 成功即 1（`prometheus_metrics["mysql_up"]`） | 连接失败时不输出该 key |
| 主从 IO 线程 | `SHOW SLAVE STATUS` → `Slave_IO_Running` | 非 `Yes` → `fail`；未配置复制则不输出 |
| 主从 SQL 线程 | 同上 → `Slave_SQL_Running` | 非 `Yes` → `fail`；未配置复制则不输出 |
| 主从延迟 | 同上 → `Seconds_Behind_Master` | 原值展示（本次不设阈值）；`NULL` 且两线程均 `Yes` → `fail` |
| 连接数（原子） | `SHOW GLOBAL STATUS` → `Threads_connected` | 与「连接数使用率」同源一次查询 |
| 最大连接数（原子） | `SHOW GLOBAL VARIABLES` → `max_connections` | 同上 |
| 慢查询计数 | `SHOW GLOBAL STATUS` → `Slow_queries`（自启动累计值） | 与上面的「慢 SQL」来源不同：这是计数器，不是 digest 明细 |
| 慢查询近 5 分钟增量 | 本轮计数 − 快照基线（见下方「跨轮差分快照」） | 无基线/计数回落则不输出 |
```

- [ ] **Step 2: 新增「跨轮差分快照」小节**

在 §6.1 的「MySQL」小节的表格之后（`### 6.2 Redis` 之前）插入：

```markdown
**跨轮差分快照（仅 MySQL 慢查询增量使用）**

`Slow_queries` 是自实例启动以来的累计计数器，单轮快照只能看到总数、看不出增长，
因此「近 5 分钟增量」需要跨轮差分：

- 存储：`DATA_DIR[/projects/<slug>]/db_metrics_history.jsonl`，一行一条
  `{"ts": <unix 秒>, "instance": "<实例名>", "slow_queries": <累计值>}`；
  路径由 `config.db_metrics_history_path()` 按**现值**计算（项目感知，非模块常量）；
- 读写顺序：**先读基线、再追加本轮值**（顺序反了本轮会自己当自己的基线，增量恒为 0）；
- 基线选取：从文件末尾向前扫最多 `DB_METRICS_HISTORY_TAIL_LINES`（200）行，取同实例且
  `ts >= now - DB_METRICS_LOOKBACK_SECONDS`（300s）的**最末**一条；
- 降级：无基线 / 计数回落（实例重启）/ 文件损坏 / 落盘失败，一律**只跳过增量**这一项，
  不影响 verdict（AGENTS.md §4 单向降级）；落盘失败额外记一条 messages 便于排查。

> 该文件随项目隔离（`scoped_root`），**不是**阈值配置——不要写进 §7.2 的阈值常量表。
```

- [ ] **Step 3: 记录双轨命名**

在 §6 的「**指标呈现约定**」段落末尾追加一句：

```markdown
> **双轨命名**：`DbCheck.metrics` 的键一律是中文展示名（报告/UI 直接拼接展示）；
> 需要 Prometheus 风格英文名的指标另存于 `DbCheck.prometheus_metrics`
> （仅落库/另存，不参与展示、不影响 verdict）。名字以官方 exporter 为准——
> `max_connections` 属 `SHOW GLOBAL VARIABLES`，故为 `mysql_global_variables_max_connections`。
```

- [ ] **Step 4: 提交**

```bash
git add docs/2026-09-11-database-metrics-monitoring-design.md
git commit -m "docs(db): 同步 MySQL 指标扩展与跨轮快照设计"
```

---

### Task 9: 全量验收

**Files:** 无（只跑命令）

- [ ] **Step 1: 跑本次相关用例**

Run:
```bash
.venv/bin/python -m pytest -q -k "db_checkers or db_metrics_history or db_models or server_slow_sql_history or config"
```
Expected: PASS，无 failed

- [ ] **Step 2: 跑全量单测**

Run: `.venv/bin/python -m pytest -q`
Expected: PASS。若出现失败，最可能是两类：
1. 服务端对 `detail_json` 做全量键比对的用例 → 更新该断言；
2. 依赖「MySQL 巡检 messages 为空」的用例 → 改为 `["未配置主从复制"]`（Task 4 Step 2 已处理一处）。

- [ ] **Step 3: 界面离屏冒烟**

Run: `QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py`

实测（2026-09-29）：**步骤 [1]–[10] 全部 OK**，随后在 10b) 断言
`慢 SQL 表头应含 <th>扫描行数</th>` 处失败并中止（退出码 1）。

> **这是本次改动之外的既有失败，不是本计划的回归**：
> `iims/core/report.py:615-616` 自 2026-09-27 的慢 SQL 展示重构起，表头已合并为
> `扫描 / 返回` 与 `首次 → 最近`（并新增「趋势」列），而 `scripts/smoke_ui.py:417-420`
> 仍在断言重构前的 `扫描行数` / `返回行数` / `首次出现` / `最近出现`。
> 取证：`git diff --name-only` 显示这两个文件**均未被本计划改动**，即断言两侧都是未改动的代码。
>
> 因此本步骤的预期应改为：**「[1]–[10] OK；10b) 慢 SQL 表头断言因既有陈旧而失败」**。
> 修 `smoke_ui.py` 的陈旧断言属于独立修复，**不在本计划范围内**（需另行确认）。
>
> **后续（已解决）**：经确认后已单独修复 `scripts/smoke_ui.py` 的陈旧断言——
> 10b 表头改为重构后的 `扫描 / 返回`、`首次 → 最近`、`趋势`，日期断言改为合并列格式
> `09-01 08:30 → -`（`_SEEN_FMT = "%m-%d %H:%M"`，年份不再出现）；
> 10c 改为按合并列断言 `<td>980000 / -</td>` 与 `<td>09-12 08:00 → 09-13 09:30</td>`，
> 并把「不可得渲染为『-』」收紧为 `<td>-</td><td>5.2s</td>`（原 `count("<td>-</td>") >= 2`
> 在合并列下必然失真）。修复后离屏冒烟 **[1]–[15] 全部通过**。

- [ ] **Step 4: 确认 core 层没混进 Qt（AGENTS.md §2 硬性边界）**

Run: `grep -rnE "^\s*(import|from)\s+(PySide6|PyQt)" iims/core/ --include=*.py`
Expected: **无输出**

- [ ] **Step 5: 手工验证冒烟（可选，需要真实实例时跳过）**

用一个**未配置复制**的 MySQL 实例跑 CLI，确认：
- 报告「关键指标」列出现 `慢查询计数 N`（有基线时还有 `慢查询5分钟增量 +M`）；
- 「说明」列出现 `未配置主从复制`；
- 连续跑两次（间隔 < 5 分钟），第二次出现增量。

Run: `.venv/bin/python -m iims.cli --help`
Expected: 正常输出帮助（确认 CLI 入口未被破坏）

- [ ] **Step 6: 提交（若上一步有改动）**

```bash
git status --short
```

无未提交改动即结束。

---

## Self-Review

**1. Spec coverage**

| Spec 章节 | 覆盖任务 |
| --- | --- |
| §5.1 双轨命名（8 个 key，5 项进展示） | Task 3（字段）、Task 4（1/2/3/4）、Task 5（5/6）、Task 6（7/8） |
| §5.2 Verdict 规则 | Task 4 Step 8、Task 6（失败均不影响 verdict） |
| §5.2 去重复查询 | Task 5 Step 3 + `test_mysql_connection_queries_are_not_duplicated` |
| §6 跨轮快照（格式/写入/读取/容错） | Task 2 全部 + Task 6 |
| §6.5 依赖注入与可测性 | Task 2（显式 path）、Task 6 Step 3（`config.db_metrics_history_path()`）、Task 6 用例（monkeypatch） |
| §7 配置（函数 + 2 常量） | Task 1 |
| §8.1–8.4 测试策略 | Task 2 / 4 / 5 / 6 / 3 / 7 |
| §9 错误处理表 | Task 4（含多行通道提示、权限失败）、Task 6（读静默 / 落盘失败记 messages） |
| §10 影响文件清单 | Task 1–8 逐文件对应 |
| §11 验收 | Task 9 |

无遗漏。spec §5.1 未明确「`Seconds_Behind_Master` 为 NULL 时 `prometheus_metrics` 是否输出」，本计划定为**不输出**（Task 4 Step 6 + 用例断言），已在 spec 补一句说明。

**2. Placeholder scan**：无 TBD/TODO；每个代码步骤都给了完整代码与可执行命令。

**3. Type consistency**

- `read_baseline(path, instance_name, *, now_ts, lookback_seconds, tail_lines) -> int | None` — Task 2 定义、Task 6 调用、Task 2 用例调用，三处签名一致。
- `append_snapshot(path, instance_name, slow_queries, *, now_ts) -> None` — 同上。
- `config.db_metrics_history_path()` / `config.DB_METRICS_LOOKBACK_SECONDS` / `config.DB_METRICS_HISTORY_TAIL_LINES` — Task 1 定义，Task 6 使用，命名一致。
- `DbCheck.prometheus_metrics` — Task 3 定义，Task 4/5/6 写入，Task 7 读写，命名一致。
- `_collect_mysql_slave(cur, metrics, prometheus, messages) -> str | None` — Task 4 定义与调用一致。
- `_collect_mysql_slow_counter(cur, instance, metrics, prometheus, messages, *, now=None)` — Task 6 定义与调用一致。
- `_collect_mysql_connections(cur, metrics, prometheus, warnings, messages)` — Task 5 定义与调用一致（参数顺序：`prometheus` 在 `warnings` 之前）。
- `_column_positions` / `_slave_state` — Task 4 定义，仅 Task 4 使用。
