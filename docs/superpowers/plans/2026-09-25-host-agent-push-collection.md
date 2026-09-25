# 主机主动上报采集（Agent 心跳）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 为服务端 SSH 不到的主机新增第二种采集方式——主机侧脚本每分钟心跳领指令、自己跑命令并把原始输出回传，数据落进同一张 `host_metrics` 表，报告与页面零改动即生效。

**Architecture:** 服务端仍是调度唯一权威。新增三个模块：`agent_protocol.py`（纯编解码，`text/plain` + TAB + 字段 base64）、`agent_collect.py`（令牌 / 心跳 / 受理 / 下发编排）、`dao/host_agent.py`（纯 SQL）。HTTP 入口是独立的 `routes_agent.py`（令牌鉴权、不认 cookie、不调 `check_csrf`）。采集方式分流只有一处：`host_collect.dispatch_collection`。SSH 通道行为零变化（默认 `collection_method='ssh'`）。

**Tech Stack:** Python 3.11 / FastAPI / SQLite（append-only 迁移）/ Jinja2 服务端渲染 / POSIX sh（主机侧 agent）/ pytest（全部离线）

**设计依据：** `docs/superpowers/specs/2026-09-25-host-agent-push-collection-design.md`（下称"设计 §X"）

**通用约定（每个任务都适用）：**

- 测试命令：`.venv311/bin/python -m pytest <路径> -q`（服务端无 Qt 的 venv）；只在最后一步跑一次全量。
- 注释与用户可见文案**一律中文**；秘密（令牌明文）**绝不进日志/审计/异常文案**。
- 一个 DAO 函数一层事务（`db.transaction` **不可嵌套**）；不在事务里调用别的 DAO 函数。
- 每个任务末尾提交（`git commit`），提交信息用中文，形如 `feat(agent): …`。
- **夹具语义（已实测踩过）**：`tests/conftest.py` 的 `server_project` 返回的是 core 的 `Project`
  对象（同时带 `slug` 与 uuid 形式的 `project_id`）。任何把它当 `project_id` 用的地方**一律写
  `server_project.slug`**，否则 sqlite 绑定参数时会 `InterfaceError`。
- **DAO 用例的落点**：纯 DAO（不 import fastapi）的用例放 `tests/test_server_host_monitor_dao.py`
  这类文件里——它们刻意不写 `pytest.importorskip("fastapi")`，在桌面端 `.venv` 里也要**真跑**；
  放进 `tests/test_server_web_monitoring.py` 会被静默 skip。

---

## 文件结构（先定边界，再拆任务）

| 文件 | 职责 | 任务 |
| --- | --- | --- |
| `iims_server/migrations.py`（改） | 追加 v12：`host_assets.collection_method` + `host_agent` 表 | 1 |
| `iims_server/collector/ssh_collector.py`（改） | `_collect_one_metric` → 公开 `parse_metric_output`（唯一解析口径） | 2 |
| `iims_server/collector/__init__.py`（改） | 导出 `parse_metric_output` | 2 |
| `iims_server/dao/host_monitor.py`（改） | `AssetInfo` 加 `collection_method`；抽出 `insert_metrics_rows`（事务内可复用） | 3、4 |
| `iims_server/dao/host_agent.py`（新） | `host_agent` 表的一切读写 + `ReportConflict` | 4 |
| `iims_server/agent_protocol.py`（新） | 线协议编解码（纯函数，不碰 DB/HTTP） | 5 |
| `iims_server/agent_collect.py`（新） | 令牌 / 鉴权 / 心跳 / 受理 / 下发 | 6、7 |
| `iims_server/web/deps.py`（改） | `bearer_token` / `HostAgentAuth` / `require_host_agent` | 8 |
| `iims_server/web/routes_agent.py`（新） | 3 条 `/api/agent/*` 路由 | 8 |
| `iims_server/web/app.py`（改） | 注册 `agent_router` | 8 |
| `iims_server/agent_scripts/`（新包） | 主机侧 `iims-agent.sh` / `install.sh` + 渲染器 | 9 |
| `pyproject.toml`（改） | `packages` + `package-data` 加新子包 | 9 |
| `iims_server/host_collect.py`（改） | `DispatchResult` + `dispatch_collection`（**唯一分流点**） | 10 |
| `iims_server/scheduler.py`、`iims_server/executor.py`、`iims_server/web/routes_monitoring.py`（改） | 三个调用点改走分流 | 10 |
| `iims_server/web/templates/*.html`（改） | 列表页列、编辑页单选、详情页令牌卡片、采集页待上报段、项目页摘要 | 11–13 |
| `docs/dev/*.md`、`AGENTS.md`、`scripts/smoke_server.py`（改） | 文档同步 + 冒烟往返 | 14 |

---

### Task 1: v12 迁移 + schema 契约护栏

**Files:**
- Modify: `iims_server/migrations.py`（在 `_M0011_INSPECT_SCHEDULE` 之后追加，`MIGRATIONS` 末尾追加一条）
- Modify: `tests/test_server_db.py:284-318`
- Modify: `tests/test_server_projects_isolation.py:1289`

- [ ] **Step 1: 写失败的 schema 用例**

把 `tests/test_server_db.py` 里那张精确集合改掉（新增一条 `host_agent`、一个新索引），并在 `host_columns` 断言后追加 `host_agent` 的列契约断言：

```python
    assert tables == {
        "user", "role", "membership", "session", "audit_log", "app_setting", "schema_version",
        "project", "http_target", "db_instance",
        "host_assets", "host_metrics", "host_credential", "host_credential_override",
        "inspection_run", "item_result",
        # v12：主机上报（agent 心跳）的令牌与状态
        "host_agent",
    }
    indexes = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert indexes == {
        "idx_session_user", "idx_audit_at",
        "idx_http_target_project", "idx_db_instance_project",
        "idx_session_expires", "idx_membership_project",
        "idx_metrics_scope_ip_time", "idx_inspection_run_project",
        "idx_item_result_run",
        # v12：令牌 → 主机的查找路径（唯一），兼作"同一令牌不绑两台机器"的护栏
        "idx_host_agent_token",
    }
    host_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(host_assets)")
    }
    assert host_columns == {
        "scope", "ip", "type", "environment", "notes", "updated_at", "enabled",
        "collection_method",
    }
```

```python
    # `collection_method` 的**列契约**：NOT NULL + 默认 'ssh'（升级后零行为变化的那一条）。
    collection_column = next(
        row for row in conn.execute("PRAGMA table_info(host_assets)")
        if row["name"] == "collection_method"
    )
    assert (collection_column["notnull"], collection_column["dflt_value"]) == (1, "'ssh'")
    agent_columns = {
        row["name"]: row for row in conn.execute("PRAGMA table_info(host_agent)")
    }
    assert set(agent_columns) == {
        "scope", "ip", "token_hash", "token_created_at", "token_used_at", "agent_version",
        "last_heartbeat_at", "last_report_at", "last_error",
        "request_id", "request_kind", "request_at", "request_expires_at",
    }
    # 这一组列全是"没设过就是空串"：NOT NULL 是硬要求（空值会让字符串比较静默为假）。
    for name, column in agent_columns.items():
        assert column["notnull"] == 1, f"host_agent.{name} 必须 NOT NULL"
        if name not in ("scope", "ip"):
            assert column["dflt_value"] == "''", f"host_agent.{name} 默认值应为空串"
```

再把 `tests/test_server_projects_isolation.py` 的版本钉住改掉：

```python
    latest = db.SCHEMA_VERSION
    assert latest == 12  # …v9 = inspection_run，v10 = item_result，v11 = 巡检调度列，v12 = 主机上报（agent）
```

- [ ] **Step 2: 跑用例，确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_db.py tests/test_server_projects_isolation.py::test_migration_v1_to_v2_and_downgrade_protection -q`
Expected: FAIL（`assert 11 == 12`、表集合多/少一项）

- [ ] **Step 3: 加迁移**

在 `iims_server/migrations.py` 的 `_M0011_INSPECT_SCHEDULE` 定义之后追加：

```python
# 0012：主机主动上报采集（Agent 心跳）
#
# 说明：
# - `host_assets.collection_method`：采集方式闭集 {ssh, agent}，默认 ssh ⇒ 升级后零行为变化。
#   取值由路由层校验，**不用 SQL CHECK**（ALTER TABLE ADD COLUMN 带 CHECK 在老 SQLite 上
#   行为不一致）；读到非法值时按 ssh 处理并记 WARNING（失败方向 = 退回旧通道）。
# - `host_agent`：一行一机；**没生成过令牌就没有行**（稀疏）。
#   令牌**只存 sha256**——校验不需要还原明文，所以不用 secretstore 的密文形态；
#   明文只在"生成令牌"那一次出现在响应体里（页面刷新后不可再见）。
# - `request_*` 四列 = **单槽待采请求**（新请求覆盖旧请求，不排队）。幂等靠 `request_id`
#   一次性消费，**不靠** `host_metrics` 的唯一索引——那张表没有唯一索引。
# - 外键指向 `host_assets(scope, ip)`：删主机即连带吊销令牌（照 `host_credential_override` 的先例）。
_M0012_HOST_AGENT = """
ALTER TABLE host_assets ADD COLUMN collection_method TEXT NOT NULL DEFAULT 'ssh';

CREATE TABLE IF NOT EXISTS host_agent (
  scope              TEXT NOT NULL,
  ip                 TEXT NOT NULL,
  token_hash         TEXT NOT NULL DEFAULT '',
  token_created_at   TEXT NOT NULL DEFAULT '',
  token_used_at      TEXT NOT NULL DEFAULT '',
  agent_version      TEXT NOT NULL DEFAULT '',
  last_heartbeat_at  TEXT NOT NULL DEFAULT '',
  last_report_at     TEXT NOT NULL DEFAULT '',
  last_error         TEXT NOT NULL DEFAULT '',
  request_id         TEXT NOT NULL DEFAULT '',
  request_kind       TEXT NOT NULL DEFAULT '',
  request_at         TEXT NOT NULL DEFAULT '',
  request_expires_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (scope, ip),
  FOREIGN KEY (scope, ip) REFERENCES host_assets(scope, ip) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_host_agent_token
  ON host_agent (token_hash) WHERE token_hash <> '';
"""
```

> 实施补记（`9ac6d28`）：落地时给 `host_agent` 的每一列补回了设计 §3 的行内中文注释（`--` 注释，DDL 语义未变），
> 并把块首注释改成与 v9–v11 一致的 `#: v12：…` 形态。契约护栏另补了三条：索引的 `unique == 1` 与部分谓词、
> 外键 CASCADE、以及"老库既有行真的拿到 `'ssh'`"的行级断言。

在 `MIGRATIONS` 元组末尾追加：

```python
    Migration(12, "host_agent", _wrap(12, "host_agent", _M0012_HOST_AGENT)),
```

- [ ] **Step 4: 跑用例，确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_db.py tests/test_server_projects_isolation.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add iims_server/migrations.py tests/test_server_db.py tests/test_server_projects_isolation.py
git commit -m "feat(agent): v12 迁移——host_assets.collection_method 与 host_agent 表"
```

---

### Task 2: 解析口径公开化（`parse_metric_output`）

**Files:**
- Modify: `iims_server/collector/ssh_collector.py:310-333`、`:379-381`
- Modify: `iims_server/collector/__init__.py`
- Test: `tests/test_server_ssh_collector.py`

- [ ] **Step 1: 写失败的用例**

追加到 `tests/test_server_ssh_collector.py`：

```python
def test_parse_metric_output_is_public_and_matches_the_shared_spec():
    """两条采集通道（SSH / 主机上报）必须共用**同一个**解析函数。

    口径漂移的现实形态：上报通道自己写一份 float/空输出判定，于是"SSH 算失败、上报算成功"，
    同一台机器换条通道结论就变了。这条用例钉住"只有一个解析函数"。
    """
    spec = _spec("cpu_cores")
    ok = sc.parse_metric_output("10.0.0.1", spec, "8", "", 0)
    assert (ok.metric, ok.value, ok.text_value, ok.error) == ("cpu_cores", 8.0, None, None)

    # 空输出（且 allow_empty=False）算失败；stderr 非空但退出码 0 **不算**失败
    assert sc.parse_metric_output("10.0.0.1", spec, "", "warning: x", 0).error == "采集失败: 无输出"
    assert sc.parse_metric_output("10.0.0.1", spec, "8", "warning: x", 0).error is None

    # 传输层失败用 exit_code=None 表达（与 SSH 通道同语义）
    assert "采集失败" in sc.parse_metric_output("10.0.0.1", spec, "", "boom", None).error


def test_metric_scale_is_applied_by_the_parser_not_the_caller():
    """单位换算发生在解析层（`MetricSpec.scale`）——上报通道不许自己乘一遍。"""
    spec = _spec("memory_capacity_gb")
    result = sc.parse_metric_output("10.0.0.1", spec, str(16 * 1024**3), "", 0)
    assert result.value == 16.0
```

（`_spec(name)` 是本文件既有的助手，返回 `COLLECTION_COMMANDS` 里对应的一项。）

- [ ] **Step 2: 跑用例，确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_ssh_collector.py -q -k parse_metric_output`
Expected: FAIL with `AttributeError: module ... has no attribute 'parse_metric_output'`

- [ ] **Step 3: 改名并导出**

`iims_server/collector/ssh_collector.py`：

1. 把 `def _collect_one_metric(` 改为公开签名（函数体一字不改）：

```python
def parse_metric_output(
    ip: str, spec: MetricSpec, stdout: str, stderr: str, exit_code: int | None
) -> MetricResult:
    """把一条命令的执行结果翻成 :class:`MetricResult`（成败判定集中在这里）。

    **两条采集通道共用这一个函数**（SSH 直连与主机上报）——命令的输出形状是同一套，
    所以"退出码为准 / stderr 只是告警 / 空输出是否算失败 / 单位换算"只允许有一份实现。
    上报通道（`iims_server/agent_collect.py`）直接 import 它。
    """
```

2. `collect_host_metrics` 里那一行改成：

```python
            results.append(parse_metric_output(host.ip, spec, stdout, stderr, exit_code))
```

3. 在模块 `__all__` 里加 `"parse_metric_output"`。

`iims_server/collector/__init__.py`：import 列表与 `__all__` 各加一项 `parse_metric_output`。

- [ ] **Step 4: 跑用例，确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_ssh_collector.py tests/test_server_host_collect.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add iims_server/collector/ tests/test_server_ssh_collector.py
git commit -m "refactor(collector): 解析函数公开为 parse_metric_output（两条通道共用一份口径）"
```

---

### Task 3: `AssetInfo` 读模型加 `collection_method`

**Files:**
- Modify: `iims_server/dao/host_monitor.py:103-140`（`AssetInfo`）、`:304-350`（`upsert_asset`）
- Test: `tests/test_server_host_monitor_dao.py`（**已存在**：主机监控 DAO 的直测文件，刻意不写
  `pytest.importorskip("fastapi")`，DAO 用例在桌面端 `.venv` 里也真跑）

- [ ] **Step 1: 写失败的用例**

```python
def test_asset_carries_collection_method_defaulting_to_ssh(server_conn, server_project):
    """`collection_method` 是**每台主机**的采集方式：默认 ssh（升级后零行为变化）。"""
    slug = server_project.slug  # 夹具返回 Project 对象，当 project_id 用要取 .slug
    host_dao.upsert_asset(all_scope(), server_conn, slug, "10.0.0.9", "应用服务器", "腾讯云", "")
    asset = host_dao.get_asset(all_scope(), server_conn, slug, "10.0.0.9")
    assert asset.collection_method == "ssh"

    host_dao.upsert_asset(
        all_scope(), server_conn, slug, "10.0.0.9", "应用服务器", "腾讯云", "",
        collection_method="agent",
    )
    assert host_dao.get_asset(all_scope(), server_conn, slug, "10.0.0.9").collection_method == "agent"

    # `None` = 不改（表单只改 type/environment/notes 时不能顺手把采集方式重置回 ssh）
    host_dao.upsert_asset(all_scope(), server_conn, slug, "10.0.0.9", "数据库服务器", "腾讯云", "")
    asset = host_dao.get_asset(all_scope(), server_conn, slug, "10.0.0.9")
    assert (asset.collection_method, asset.type) == ("agent", "数据库服务器")
```

- [ ] **Step 2: 跑用例，确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q -k collection_method`
Expected: FAIL（`TypeError: upsert_asset() got an unexpected keyword argument`）

- [ ] **Step 3: 实现**

`AssetInfo`：`__slots__` 加 `"collection_method"`，构造参数加在 `enabled` 之后，`from_row` 里：

```python
            # 与 `enabled` 同样**不给默认值**：某个 SELECT 忘了带列时宁可在这里响亮失败，
            # 也不要静默退回 'ssh'，把一台上报模式的主机伪装成"该走 SSH"。
            collection_method=row["collection_method"],
```

`upsert_asset`：

```python
def upsert_asset(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    type: str,  # noqa: A002
    environment: str,
    notes: str,
    now: datetime | None = None,
    *,
    collection_method: str | None = None,
) -> AssetInfo:
    """…（既有 docstring）

    ``collection_method``：``None`` = **不改**（表单只改元数据时不许顺手重置采集方式）；
    给了值就一起写。合法性（闭集 ``{ssh, agent}``）由路由层校验——DAO 只负责落库，
    与 `enabled` 的分工一致。
    """
```

SQL 改成（`ON CONFLICT` 里用 `COALESCE`，一条语句同时支持"改"与"不改"）：

```python
            conn.execute(
                "INSERT INTO host_assets"
                " (scope, ip, type, environment, notes, updated_at, collection_method)"
                " VALUES (?, ?, ?, ?, ?, ?, COALESCE(?, 'ssh'))"
                " ON CONFLICT(scope, ip) DO UPDATE SET"
                "   type = excluded.type,"
                "   environment = excluded.environment,"
                "   notes = excluded.notes,"
                "   updated_at = excluded.updated_at,"
                "   collection_method = COALESCE(?, host_assets.collection_method)",
                (project_id, ip, type, environment, notes, ts, collection_method, collection_method),
            )
```

- [ ] **Step 4: 跑用例，确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py tests/test_server_host_collect.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add iims_server/dao/host_monitor.py tests/
git commit -m "feat(agent): 主机读模型与 upsert 支持 collection_method（默认 ssh、None=不改）"
```

---

### Task 4: `dao/host_agent.py`

**Files:**
- Create: `iims_server/dao/host_agent.py`
- Modify: `iims_server/dao/host_monitor.py`（抽出 `insert_metrics_rows`）
- Test: `tests/test_server_host_agent.py`（新建）

- [ ] **Step 1: 先抽公共插入助手（不改行为）**

`iims_server/dao/host_monitor.py`：把 `insert_metrics` 事务体内的两条 SQL 抽成模块级函数，`insert_metrics` 调用它。

```python
def insert_metrics_rows(
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    metrics: Sequence[tuple[str, float | None, str | None]],
    ts: str,
) -> None:
    """**不做 scope 校验、不开事务**的裸插入（调用方必须已经在事务里）。

    只为跨模块复用而公开：`insert_metrics`（自带事务）与
    `dao/host_agent.finish_report`（**必须与"消费待采请求"同一个事务**）共用同一段 SQL。
    抄第二份的话，"自动补资产行"这条语义迟早只在一个调用点成立。
    """
    conn.execute(
        "INSERT INTO host_assets (scope, ip, type, environment, notes, updated_at)"
        " VALUES (?, ?, '未知', '未知', '', ?)"
        " ON CONFLICT(scope, ip) DO NOTHING",
        (project_id, ip, ts),
    )
    metrics = list(metrics)
    if not metrics:
        return
    placeholders = ",".join(["(?, ?, ?, ?, ?, ?)"] * len(metrics))
    values: list[object] = []
    for metric_name, value, text_value in metrics:
        values.extend([project_id, ip, metric_name, value, text_value, ts])
    conn.execute(
        "INSERT INTO host_metrics (scope, ip, metric, value, text_value, collected_at)"
        f" VALUES {placeholders}",
        values,
    )
```

`insert_metrics` 的事务体变成：

```python
    with db.transaction(conn):
        _require_project(conn, project_id)
        insert_metrics_rows(conn, project_id, ip, metrics, ts)
```

Run: `.venv311/bin/python -m pytest tests/test_server_host_collect.py tests/test_server_report_merge.py -q`
Expected: PASS（纯重构，行为不变）

- [ ] **Step 2: 写失败的 DAO 用例**

新建 `tests/test_server_host_agent.py`：

```python
"""`host_agent` DAO：令牌哈希落库、单槽待采请求、上报的**原子**消费。

三条要守住的语义：

1. **只存哈希**：任何 DAO 函数都不接受明文令牌（明文只在 `agent_collect.generate_token` 的返回值里）；
2. **单槽请求**：新的待采请求**覆盖**旧的（不排队），且只有"有令牌的行"才写得进去；
3. **原子消费**：`finish_report` 要么"消费请求 + 写指标"同时成立，要么一行都不写——
   `host_metrics` 没有唯一索引，分成两个事务时进程崩在中间会让重试**灌重复行**。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from iims_server.dao import host_agent as agent_dao
from iims_server.dao import host_monitor as host_dao
from iims_server.dao.host_agent import ReportConflict
from iims_server.dao.scope import all_scope, for_projects
from iims_server.models import now_text

_NOW = datetime(2026, 9, 25, 10, 0, 0)


@pytest.fixture
def world(server_conn, server_project):
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, "10.0.0.9", "应用服务器", "腾讯云", "")
    agent_dao.upsert_token(
        all_scope(), server_conn, server_project.slug, "10.0.0.9", token_hash="a" * 64, now=_NOW
    )
    return server_project.slug


def test_upsert_token_flips_collection_method(server_conn, server_project):
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, "10.0.0.9", "应用服务器", "腾讯云", "")
    agent_dao.upsert_token(
        all_scope(), server_conn, server_project.slug, "10.0.0.9", token_hash="b" * 64, now=_NOW
    )
    asset = host_dao.get_asset(all_scope(), server_conn, server_project.slug, "10.0.0.9")
    assert asset.collection_method == "agent"
    assert agent_dao.get_agent(all_scope(), server_conn, server_project.slug, "10.0.0.9").token_hash == "b" * 64


def test_clear_token_also_returns_the_host_to_ssh(server_conn, world):
    assert agent_dao.clear_token(all_scope(), server_conn, world, "10.0.0.9") is True
    assert agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").token_hash == ""
    # 没有令牌却挂着 agent 方式 = 服务端会一直下发没人领的请求（页面永远"待上报"）
    assert host_dao.get_asset(all_scope(), server_conn, world, "10.0.0.9").collection_method == "ssh"


def test_set_request_overwrites_the_single_slot(server_conn, world):
    expires = now_text(_NOW + timedelta(hours=6))
    assert agent_dao.set_request(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r1", kind="scheduled", expires_at=expires, now=_NOW,
    )
    assert agent_dao.set_request(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r2", kind="manual", expires_at=expires, now=_NOW,
    )
    state = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9")
    assert (state.request_id, state.request_kind) == ("r2", "manual")
    assert [s.ip for s in agent_dao.list_pending(all_scope(), server_conn, world)] == ["10.0.0.9"]


def test_set_request_without_a_token_row_is_a_noop(server_conn, server_project):
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, "10.0.0.8", "应用服务器", "腾讯云", "")
    assert agent_dao.set_request(
        all_scope(), server_conn, server_project.slug, "10.0.0.8",
        request_id="r1", kind="manual", expires_at=now_text(_NOW + timedelta(hours=6)), now=_NOW,
    ) is False


def test_finish_report_consumes_the_request_and_writes_metrics_atomically(server_conn, world):
    expires = now_text(_NOW + timedelta(hours=6))
    agent_dao.set_request(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r1", kind="manual", expires_at=expires, now=_NOW,
    )
    saved = agent_dao.finish_report(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r1", metrics=[("cpu_cores", 8.0, None)], error="", now=_NOW,
    )
    assert saved == 1
    assert agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").request_id == ""
    assert host_dao.get_metrics_summary(all_scope(), server_conn, world, "10.0.0.9")["cpu_cores"] == 8.0


def test_finish_report_rejects_a_consumed_or_expired_request_without_writing(server_conn, world):
    """重复上报 / 过期 / id 不匹配：**一条指标都不许写**（幂等）。"""
    expires = now_text(_NOW + timedelta(hours=6))
    agent_dao.set_request(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r1", kind="manual", expires_at=expires, now=_NOW,
    )
    agent_dao.finish_report(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r1", metrics=[("cpu_cores", 8.0, None)], error="", now=_NOW,
    )
    with pytest.raises(ReportConflict):
        agent_dao.finish_report(
            all_scope(), server_conn, world, "10.0.0.9",
            request_id="r1", metrics=[("cpu_cores", 99.0, None)], error="", now=_NOW,
        )
    # 过期也要拒
    agent_dao.set_request(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r2", kind="manual", expires_at=now_text(_NOW - timedelta(seconds=1)), now=_NOW,
    )
    with pytest.raises(ReportConflict):
        agent_dao.finish_report(
            all_scope(), server_conn, world, "10.0.0.9",
            request_id="r2", metrics=[("cpu_cores", 77.0, None)], error="", now=_NOW,
        )
    summary = host_dao.get_metrics_summary(all_scope(), server_conn, world, "10.0.0.9")
    assert summary["cpu_cores"] == 8.0


def test_find_by_token_hash_is_the_only_function_without_a_scope(server_conn, world):
    """鉴权时还不知道项目，所以查找跨项目做；它不返回任何项目数据。

    （`idx_host_agent_token` 是**部分**唯一索引：SQLite 不认为 `token_hash = ?` 能推出
    `token_hash <> ''`，所以查询里那句 `AND token_hash <> ''` 不能被"优化"掉——
    去掉它就从索引查找退化成全表扫描。见 DAO 里的说明。）
    """
    state = agent_dao.find_by_token_hash(server_conn, "a" * 64)
    assert (state.scope, state.ip) == (world, "10.0.0.9")
    assert agent_dao.find_by_token_hash(server_conn, "") is None


def test_scope_isolation(server_conn, world):
    """别的项目拿不到这一行（`for_projects` 之外的 project_id 一律 PermissionError）。"""
    from iims_server.dao import projects as projects_dao

    other = projects_dao.create(all_scope(), server_conn, name="另一个项目")
    with pytest.raises(PermissionError):
        agent_dao.get_agent(for_projects([world]), server_conn, other.slug, "10.0.0.9")
```

- [ ] **Step 3: 跑用例，确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_host_agent.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'iims_server.dao.host_agent'`

- [ ] **Step 4: 实现 DAO**

新建 `iims_server/dao/host_agent.py`：

```python
"""iims_server/dao/host_agent.py — 主机上报通道的 DAO（`host_agent` 一行一机的令牌与状态）。

三条约定（与 `host_monitor` 同源，改这块前先读）：

1. **`scope` 是第一个位置参数且无默认值**（漏传即 `TypeError`，而不是静默返回全部数据）；
   **唯一的例外**是 :func:`find_by_token_hash`——鉴权时还不知道项目，它按唯一索引跨项目查，
   且**只回 `(scope, ip)`**，调用方随后自己造受限 `Scope`（见 `web/deps.py`）。
2. **时间戳一律 `models.now_text()`**（本地时区 + 偏移）：`request_expires_at` 与 `now` 的
   比较是**字符串比较**，两套口径混存会让过期判定悄悄出错。
3. **只存令牌的 sha256**：本模块任何函数都不接受、不返回明文令牌；明文只活在
   `agent_collect.generate_token` 的返回值里（一次性，页面刷新即不可再见）。

`host_agent` 的主键是 `(scope, ip)`（与 `host_assets` 一致，**没有 id 列**）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Sequence

from .. import db
from ..models import now_text
from .host_monitor import insert_metrics_rows
from .scope import Scope

__all__ = [
    "LAST_ERROR_MAX_CHARS",
    "AgentState",
    "ReportConflict",
    "get_agent",
    "find_by_token_hash",
    "upsert_token",
    "clear_token",
    "set_heartbeat",
    "set_request",
    "finish_report",
    "list_agents",
    "list_pending",
]

#: `last_error` 入库前的截断上限：一条超长多指标错误不该把行撑大（与
#: `project.schedule_last_error` 的 500 同口径）。
LAST_ERROR_MAX_CHARS = 500

_COLUMNS = (
    "scope", "ip", "token_hash", "token_created_at", "token_used_at", "agent_version",
    "last_heartbeat_at", "last_report_at", "last_error",
    "request_id", "request_kind", "request_at", "request_expires_at",
)


class ReportConflict(Exception):
    """待采请求不存在 / 不匹配 / 已过期 / 已消费；``str(err)`` 是中文原因（路由映射成 409）。"""


class AgentState:
    """`host_agent` 的一行。唯一预期构造入口是 :meth:`from_row`（逐列显式取值）。"""

    __slots__ = _COLUMNS

    def __init__(self, **values: str) -> None:
        for name in _COLUMNS:
            setattr(self, name, values[name])

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "AgentState":
        return cls(**{name: row[name] or "" for name in _COLUMNS})

    @property
    def pending(self) -> bool:
        """是否挂着未消费的待采请求（页面「待上报」用它）。"""
        return bool(self.request_id)


def _ts(now: datetime | None) -> str:
    return now_text(now)


def get_agent(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> AgentState | None:
    """取一台主机的上报状态；没生成过令牌时返回 ``None``（稀疏，不是错误）。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM host_agent WHERE scope = ? AND ip = ?", (project_id, ip)
    ).fetchone()
    return AgentState.from_row(row) if row is not None else None


def find_by_token_hash(conn: sqlite3.Connection, token_hash: str) -> AgentState | None:
    """按令牌哈希查一行（**本模块唯一没有 scope 的函数**，理由见模块 docstring）。

    空哈希一律返回 ``None``——否则会命中所有"还没生成令牌"的行（它们的 token_hash 是空串）。

    SQL 里那个 ``token_hash <> ''`` 是**承重的**（不只是防御）：`idx_host_agent_token` 是
    **部分**唯一索引，而 SQLite 的蕴含证明器不认 ``token_hash = ?`` 能推出 ``token_hash <> ''``
    （实测 `EXPLAIN QUERY PLAN`：不带这个条件时是 `SCAN host_agent`，带上才是
    `SEARCH … USING INDEX idx_host_agent_token`）。所以这个索引既是写约束、也只在这条查询里
    才真的被当查找路径用。
    """
    if not token_hash:
        return None
    row = conn.execute(
        "SELECT * FROM host_agent WHERE token_hash = ? AND token_hash <> ''", (token_hash,)
    ).fetchone()
    return AgentState.from_row(row) if row is not None else None


def upsert_token(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    *,
    token_hash: str,
    now: datetime | None = None,
) -> None:
    """写入（或轮换）令牌，并在**同一个事务**里把该主机切到 ``agent`` 方式。

    两个写必须同事务：只写令牌不切方式 ⇒ 服务端永远走 SSH（装了 agent 也没数据）；
    只切方式不写令牌 ⇒ 服务端一直下发没人领的请求（页面永远"待上报"）。
    轮换时清空 `token_used_at`：那是**旧**令牌的使用痕迹。
    """
    scope.require(project_id)
    ts = _ts(now)
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO host_agent (scope, ip, token_hash, token_created_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(scope, ip) DO UPDATE SET"
            "   token_hash = excluded.token_hash,"
            "   token_created_at = excluded.token_created_at,"
            "   token_used_at = '',"
            "   agent_version = '',"
            "   last_error = ''",
            (project_id, ip, token_hash, ts),
        )
        conn.execute(
            "UPDATE host_assets SET collection_method = 'agent', updated_at = ?"
            " WHERE scope = ? AND ip = ?",
            (ts, project_id, ip),
        )


def clear_token(scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str) -> bool:
    """吊销令牌，并把采集方式**切回 ssh**（同一事务）。返回是否命中一行。

    为什么吊销必须同时切回 SSH：留着 ``agent`` 方式而没人能上报，服务端会一直下发请求，
    页面上那台机器永远显示「待上报」——一个查不出原因的僵状态。
    """
    scope.require(project_id)
    ts = _ts(now=None)
    with db.transaction(conn):
        cur = conn.execute(
            "UPDATE host_agent SET token_hash = '', token_used_at = '',"
            " request_id = '', request_kind = '', request_at = '', request_expires_at = ''"
            " WHERE scope = ? AND ip = ? AND token_hash <> ''",
            (project_id, ip),
        )
        if cur.rowcount:
            conn.execute(
                "UPDATE host_assets SET collection_method = 'ssh', updated_at = ?"
                " WHERE scope = ? AND ip = ?",
                (ts, project_id, ip),
            )
    return cur.rowcount > 0


def set_heartbeat(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    *,
    agent_version: str,
    now: datetime | None = None,
) -> None:
    """写心跳（**一次三个字段**）：高频道调用，拆成多次 DAO 调用就是多个事务。"""
    scope.require(project_id)
    ts = _ts(now)
    with db.transaction(conn):
        conn.execute(
            "UPDATE host_agent SET last_heartbeat_at = ?, agent_version = ?, token_used_at = ?"
            " WHERE scope = ? AND ip = ?",
            (ts, agent_version, ts, project_id, ip),
        )


def set_request(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    *,
    request_id: str,
    kind: str,
    expires_at: str,
    now: datetime | None = None,
) -> bool:
    """写入单槽待采请求（**总是覆盖**旧的）。返回是否命中一行。

    ``token_hash <> ''`` 是承重条件：**没生成过令牌的行写不进去**，
    于是"方式被改成 agent 但没发令牌"这种半配置状态不会被下发（下发也没人领）。
    """
    scope.require(project_id)
    ts = _ts(now)
    with db.transaction(conn):
        cur = conn.execute(
            "UPDATE host_agent SET request_id = ?, request_kind = ?, request_at = ?,"
            " request_expires_at = ?"
            " WHERE scope = ? AND ip = ? AND token_hash <> ''",
            (request_id, kind, ts, expires_at, project_id, ip),
        )
    return cur.rowcount > 0


def finish_report(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    *,
    request_id: str,
    metrics: Sequence[tuple[str, float | None, str | None]],
    error: str,
    now: datetime | None = None,
) -> int:
    """**原子地**消费待采请求并写入指标；返回写入的指标条数。

    为什么必须原子：`host_metrics` **没有唯一索引**兜底，如果"写指标"与"清请求"分成两个事务，
    进程在中间挂掉时主机重试会把同一轮指标**再灌一遍**（图表同一时刻两条）。
    守卫是一条**条件 UPDATE**：`request_id` 与过期时间都对得上才动；`rowcount == 0`
    ⇒ 抛 :class:`ReportConflict`，事务随即回滚，**指标一条都没写**。
    """
    scope.require(project_id)
    ts = _ts(now)
    with db.transaction(conn):
        cur = conn.execute(
            "UPDATE host_agent SET request_id = '', request_kind = '', request_at = '',"
            " request_expires_at = '', last_report_at = ?, last_error = ?, token_used_at = ?"
            " WHERE scope = ? AND ip = ? AND request_id = ? AND request_expires_at > ?",
            (ts, (error or "")[:LAST_ERROR_MAX_CHARS], ts, project_id, ip, request_id, ts),
        )
        if cur.rowcount == 0:
            raise ReportConflict("该采集请求不存在、已过期或已被受理：请等下一次心跳重新领取")
        insert_metrics_rows(conn, project_id, ip, metrics, ts)
    return len(metrics)


def list_agents(scope: Scope, conn: sqlite3.Connection, project_id: str) -> list[AgentState]:
    """本项目全部上报状态（页面列表用；没生成过令牌的主机不在里面）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM host_agent WHERE scope = ? ORDER BY ip", (project_id,)
    ).fetchall()
    return [AgentState.from_row(row) for row in rows]


def list_pending(scope: Scope, conn: sqlite3.Connection, project_id: str) -> list[AgentState]:
    """本项目**未消费**的待采请求（采集页「待上报」与项目页摘要用它）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM host_agent WHERE scope = ? AND request_id <> '' ORDER BY ip",
        (project_id,),
    ).fetchall()
    return [AgentState.from_row(row) for row in rows]
```

- [ ] **Step 5: 跑用例，确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_host_agent.py tests/test_server_memberships.py -q`
Expected: PASS（`test_every_scoped_dao_function_puts_scope_first_without_default` 会自动扫到新模块）

- [ ] **Step 6: 提交**

```bash
git add iims_server/dao/host_agent.py iims_server/dao/host_monitor.py tests/test_server_host_agent.py
git commit -m "feat(agent): host_agent DAO（令牌哈希、单槽待采请求、原子消费）"
```

---

### Task 5: `agent_protocol.py`（线协议编解码）

**Files:**
- Create: `iims_server/agent_protocol.py`
- Test: `tests/test_server_agent_protocol.py`（新建）

- [ ] **Step 1: 写失败的用例**

新建 `tests/test_server_agent_protocol.py`：

```python
"""线协议编解码（`text/plain` + TAB + 字段 base64）。

为什么这份协议值得单独一堆用例：主机侧是 POSIX sh，**没有 JSON 库**，
所以格式必须"任何字节都不破坏结构"——多行输出、引号、反斜杠、空值都得能原样往返。
"""

from __future__ import annotations

import pytest

from iims_server import agent_protocol as proto


def test_plan_round_trips_multiline_commands():
    plan = proto.encode_plan(
        request_id="r1",
        expires_at="2026-09-25T16:00:00+08:00",
        metrics=[("system_type", "cat /etc/os-release | grep PRETTY_NAME"),
                 ("deployed_apps", "systemctl list-units | awk '{print $1}'")],
    )
    lines = [line.split("\t") for line in plan.strip().splitlines()]
    assert lines[0] == ["COLLECT", "yes"]
    assert lines[1] == ["REQUEST_ID", "r1"]
    assert lines[3][0] == "INTERVAL"
    metrics = [line for line in lines if line[0] == "METRIC"]
    assert [m[1] for m in metrics] == ["system_type", "deployed_apps"]
    assert proto.b64_decode(metrics[1][2]).decode() == "systemctl list-units | awk '{print $1}'"


def test_no_collect_carries_the_reason():
    body = proto.encode_no_collect(reason="disabled")
    assert body.splitlines() == ["COLLECT\tno", "REASON\tdisabled", "INTERVAL\t60"]


def test_heartbeat_request_decodes_base64_hostname():
    raw = (
        "agent_version\t1\n"
        f"hostname\t{proto.b64_encode('web-01'.encode())}\n"
        "host_time\t2026-09-25T10:00:03+08:00\n"
    ).encode()
    parsed = proto.decode_heartbeat_request(raw)
    assert (parsed.agent_version, parsed.hostname) == ("1", "web-01")


def test_report_round_trips_multiline_output_and_empty_stderr():
    raw = (
        "REQUEST_ID\tr1\n"
        "AGENT_VERSION\t1\n"
        f"RESULT\tsystem_type\t0\t{proto.b64_encode('CentOS 7.9\\n'.encode())}\t\n"
        f"RESULT\tcpu_cores\t1\t{proto.b64_encode(b'8')}\t{proto.b64_encode('权限不足'.encode())}\n"
    ).encode()
    parsed = proto.decode_report(raw)
    assert parsed.request_id == "r1"
    assert [m.name for m in parsed.results] == ["system_type", "cpu_cores"]
    assert parsed.results[0].stdout == "CentOS 7.9\n"
    assert parsed.results[0].stderr == ""
    assert parsed.results[1].exit_code == 1
    assert parsed.results[1].stderr == "权限不足"


@pytest.mark.parametrize(
    "raw,reason",
    [
        (b"AGENT_VERSION\t1\n", "REQUEST_ID"),
        (b"REQUEST_ID\tr1\n", "RESULT"),
        (b"REQUEST_ID\tr1\nRESULT\tcpu_cores\t8\n", "5 个字段"),
        (b"REQUEST_ID\tr1\nRESULT\tcpu_cores\tnot-a-number\t\t\n", "十进制整数"),
        (b"REQUEST_ID\tr1\nRESULT\tcpu_cores\t0\t！！！\t\n", "base64"),
    ],
)
def test_report_rejects_malformed_bodies_with_chinese_reasons(raw, reason):
    with pytest.raises(proto.ProtocolError) as exc:
        proto.decode_report(raw)
    assert reason in str(exc.value)


def test_ack_encodes_the_error_field():
    body = proto.encode_report_ack(saved=13, failed=1, error="1 个指标未采集：采集失败: 无输出")
    lines = dict(line.split("\t", 1) for line in body.strip().splitlines())
    assert lines["SAVED"] == "13"
    assert proto.b64_decode(lines["ERROR"]).decode() == "1 个指标未采集：采集失败: 无输出"
```

- [ ] **Step 2: 跑用例，确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_agent_protocol.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'iims_server.agent_protocol'`

- [ ] **Step 3: 实现**

新建 `iims_server/agent_protocol.py`：

```python
"""iims_server/agent_protocol.py — 主机上报通道的**线协议编解码**（纯函数）。

协议形态：``text/plain``，每行一条记录，字段用 TAB 分隔；**承载任意字节的字段一律 base64**。

**为什么不用 JSON**：主机侧是 POSIX sh（不保证有 python/jq），而它要编码的字段里有
``systemctl`` / ``df`` 的多行输出——在 sh 里手写 JSON 转义（引号 / 反斜杠 / 换行）是经典 bug 源。
TAB + base64 让格式对任何字节都成立，两端各十几行就够。

本模块**不碰 DB、不碰 HTTP、不 import FastAPI**：路由只负责取 body / 拼响应，
编排（谁该采、令牌对不对）在 `agent_collect`。

base64 注意：GNU/BSD 的 `base64` 命令会按 76 列**折行**，主机侧必须 `| tr -d '\\n'`；
本模块的 :func:`b64_encode` 用 ``base64.b64encode``（不折行）。
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass

__all__ = [
    "CONTENT_TYPE",
    "ProtocolError",
    "HeartbeatRequest",
    "ReportedMetric",
    "ReportRequest",
    "b64_encode",
    "b64_decode",
    "decode_heartbeat_request",
    "decode_report",
    "encode_plan",
    "encode_no_collect",
    "encode_report_ack",
]

#: 请求与响应的 Content-Type（心跳、上报、应答统一用它）。
CONTENT_TYPE = "text/plain; charset=utf-8"

_TAB = "\t"


class ProtocolError(Exception):
    """线协议不合法；``str(err)`` 是可直接回给主机的**中文**原因（路由映射成 400）。"""


def b64_encode(data: bytes) -> str:
    """编码为**不折行**的 base64。"""
    return base64.b64encode(data).decode("ascii")


def b64_decode(field: str) -> bytes:
    if not field:
        return b""
    try:
        return base64.b64decode(field, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ProtocolError(f"字段不是合法的 base64：{exc}") from exc


def _lines(raw: bytes) -> list[list[str]]:
    """按行切、按 TAB 切；忽略空行。非 UTF-8 直接拒绝（协议是 text/plain）。"""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError("请求体不是 UTF-8 文本（本协议的 Content-Type 是 text/plain）") from exc
    return [line.split(_TAB) for line in text.splitlines() if line.strip()]


def _field(parts: list[str], index: int) -> str:
    return parts[index] if len(parts) > index else ""


@dataclass(frozen=True)
class HeartbeatRequest:
    """主机自报的信息（只用于诊断：版本闸门与页面显示，**不落库主机时间**）。"""

    agent_version: str
    hostname: str
    host_time: str


def decode_heartbeat_request(raw: bytes) -> HeartbeatRequest:
    agent_version = hostname = host_time = ""
    for parts in _lines(raw):
        key = parts[0]
        if key == "agent_version":
            agent_version = _field(parts, 1)
        elif key == "hostname":
            hostname = b64_decode(_field(parts, 1)).decode("utf-8", "replace")
        elif key == "host_time":
            host_time = _field(parts, 1)
    return HeartbeatRequest(agent_version=agent_version, hostname=hostname, host_time=host_time)


def encode_plan(
    *,
    request_id: str,
    expires_at: str,
    metrics,
    interval: int = 60,
) -> str:
    """`COLLECT yes` + 待采请求 + **命令清单**（从 `COLLECTION_COMMANDS` 渲染，不手抄第二份）。"""
    lines = [
        f"COLLECT{_TAB}yes",
        f"REQUEST_ID{_TAB}{request_id}",
        f"EXPIRES_AT{_TAB}{expires_at}",
        f"INTERVAL{_TAB}{interval}",
    ]
    for name, command in metrics:
        lines.append(f"METRIC{_TAB}{name}{_TAB}{b64_encode(command.encode('utf-8'))}")
    return "\n".join(lines) + "\n"


def encode_no_collect(*, reason: str, interval: int = 60) -> str:
    return f"COLLECT{_TAB}no\nREASON{_TAB}{reason}\nINTERVAL{_TAB}{interval}\n"


@dataclass(frozen=True)
class ReportedMetric:
    """主机跑完一条命令的**原始**结果（解析与换算都在服务端，见 `parse_metric_output`）。"""

    name: str
    exit_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class ReportRequest:
    request_id: str
    agent_version: str
    results: tuple[ReportedMetric, ...]


def decode_report(raw: bytes) -> ReportRequest:
    request_id = agent_version = ""
    results: list[ReportedMetric] = []
    for parts in _lines(raw):
        key = parts[0]
        if key == "REQUEST_ID":
            request_id = _field(parts, 1)
        elif key == "AGENT_VERSION":
            agent_version = _field(parts, 1)
        elif key == "RESULT":
            if len(parts) != 5:
                raise ProtocolError(
                    "RESULT 行必须是 5 个字段（RESULT / 指标名 / 退出码 / stdout / stderr），"
                    f"实际 {len(parts)} 个"
                )
            name = parts[1]
            if not name:
                raise ProtocolError("RESULT 行的指标名不能为空")
            try:
                exit_code = int(parts[2])
            except ValueError as exc:
                raise ProtocolError(f"退出码必须是十进制整数（指标 {name}）") from exc
            results.append(
                ReportedMetric(
                    name=name,
                    exit_code=exit_code,
                    stdout=b64_decode(parts[3]).decode("utf-8", "replace"),
                    stderr=b64_decode(parts[4]).decode("utf-8", "replace"),
                )
            )
    if not request_id:
        raise ProtocolError("缺少 REQUEST_ID 行")
    if not results:
        raise ProtocolError("一次上报必须至少包含一条 RESULT 行")
    return ReportRequest(
        request_id=request_id, agent_version=agent_version, results=tuple(results)
    )


def encode_report_ack(saved: int, failed: int, error: str = "") -> str:
    """`SAVED` / `FAILED` / 可选 `ERROR`（base64；主机侧**不强制解码**，直接进 syslog）。"""
    lines = [f"SAVED{_TAB}{saved}", f"FAILED{_TAB}{failed}"]
    if error:
        lines.append(f"ERROR{_TAB}{b64_encode(error.encode('utf-8'))}")
    return "\n".join(lines) + "\n"
```

- [ ] **Step 4: 跑用例，确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_agent_protocol.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add iims_server/agent_protocol.py tests/test_server_agent_protocol.py
git commit -m "feat(agent): 线协议编解码模块（text/plain + TAB + 字段 base64）"
```

---

### Task 6: `agent_collect.py` —— 令牌与鉴权

**Files:**
- Create: `iims_server/agent_collect.py`
- Test: `tests/test_server_agent_collect.py`（新建）

- [ ] **Step 1: 写失败的用例**

新建 `tests/test_server_agent_collect.py`：

```python
"""上报通道编排层：令牌、鉴权、心跳判定、受理上报、下发请求。"""

from __future__ import annotations

from datetime import datetime

import pytest

from iims_server import agent_collect
from iims_server.dao import host_agent as agent_dao
from iims_server.dao import host_monitor as host_dao
from iims_server.dao.scope import all_scope

_NOW = datetime(2026, 9, 25, 10, 0, 0)


@pytest.fixture
def world(server_conn, server_project):
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, "10.0.0.9", "应用服务器", "腾讯云", "")
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, "10.0.0.8", "数据库服务器", "腾讯云", "")
    return server_project.slug


def test_generate_token_stores_only_the_hash_and_flips_method(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    assert issued.token.startswith(agent_collect.TOKEN_PREFIX)
    state = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9")
    assert state.token_hash == agent_collect.hash_token(issued.token)
    assert issued.token not in state.token_hash
    assert host_dao.get_asset(all_scope(), server_conn, world, "10.0.0.9").collection_method == "agent"


def test_authenticate_returns_the_identity_and_rejects_unknown_tokens(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    assert (identity.project_id, identity.ip) == (world, "10.0.0.9")
    assert agent_collect.authenticate(server_conn, "iims_agent_nope") is None
    assert agent_collect.authenticate(server_conn, "") is None


def test_regenerating_invalidates_the_old_token(server_conn, world):
    first = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    second = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    assert first.token != second.token
    assert agent_collect.authenticate(server_conn, first.token) is None
    assert agent_collect.authenticate(server_conn, second.token) is not None


def test_revoke_token_returns_host_to_ssh_and_invalidates(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    assert agent_collect.revoke_token(all_scope(), server_conn, world, "10.0.0.9") is True
    assert agent_collect.authenticate(server_conn, issued.token) is None
    assert host_dao.get_asset(all_scope(), server_conn, world, "10.0.0.9").collection_method == "ssh"


def test_deleting_a_host_revokes_its_token(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    host_dao.delete_asset(all_scope(), server_conn, world, "10.0.0.9")
    assert agent_collect.authenticate(server_conn, issued.token) is None
```

- [ ] **Step 2: 跑用例，确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_agent_collect.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'iims_server.agent_collect'`

- [ ] **Step 3: 实现（本任务只落常量 + 令牌 + 鉴权）**

新建 `iims_server/agent_collect.py`：

```python
"""iims_server/agent_collect.py — 主机上报通道的**编排层**（令牌 / 心跳 / 受理 / 下发）。

夹在 `agent_protocol`（纯编解码）、`dao/host_agent`（纯 SQL）、`collector`（纯解析）与
`web/routes_agent`（纯 HTTP）之间，放它们都不该管的事：

1. **令牌**：生成 / 轮换 / 吊销 / 鉴权。**只存 sha256**，明文只在 `generate_token` 的
   返回值里活一次（页面刷新即不可再见）；日志只打项目与 ip。
2. **心跳判定**：谁能采、谁不能采，判定优先级是**闭集**（disabled → method_not_agent →
   agent_outdated → 有待采请求 → no_request），要采时用 `COLLECTION_COMMANDS` 渲染命令清单。
3. **受理上报**：把主机的原始输出翻译成 `MetricResult`（**复用** `parse_metric_output`），
   再交给 `dao/host_agent.finish_report` 与"消费待采请求"**同事务**落库。

**服务端仍是调度唯一权威**：主机侧没有自己的时刻表，什么时候采由这里发。
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .agent_protocol import HeartbeatRequest, ReportRequest
from .collector.ssh_collector import (
    COLLECTION_COMMANDS,
    MetricResult,
    parse_metric_output,
)
from .dao import host_agent as agent_dao
from .dao import host_monitor as host_dao
from .dao.scope import Scope
from .models import now_text, parse_text

__all__ = [
    "AGENT_HEARTBEAT_SECONDS",
    "AGENT_MIN_VERSION",
    "AGENT_MAX_BODY_BYTES",
    "AGENT_REQUEST_KINDS",
    "AGENT_REQUEST_TTL_SECONDS",
    "AGENT_STALE_HOURS",
    "TOKEN_PREFIX",
    "AgentIdentity",
    "HeartbeatPlan",
    "ReportOutcome",
    "ReportRejected",
    "TokenIssued",
    "accept_report",
    "authenticate",
    "generate_token",
    "hash_token",
    "heartbeat",
    "issue_requests",
    "is_stale",
    # 从 collector 转出：两条通道共用同一个解析函数，"只有一个"这条要能一眼看到
    "parse_metric_output",
    "revoke_token",
]

logger = logging.getLogger(__name__)

#: 心跳周期（秒）。下发给主机，也决定"立即采集"的最迟响应时间：1 分钟。
AGENT_HEARTBEAT_SECONDS = 60
#: 待采请求的有效期（秒）。6 小时 = 主机断电/维护窗口错过当天时刻，开机后仍能补上；
#: 同一天的定时请求与手动请求**互相覆盖**（单槽，不排队）。
AGENT_REQUEST_TTL_SECONDS = 6 * 3600
#: 展示用的「逾期未上报」阈值（小时）：一天 + 2 小时容差。
#: **只用于页面黄标**，绝不进 `core/host_thresholds.host_verdict`（不改变任何红黄牌定级）。
AGENT_STALE_HOURS = 26
#: 服务端要求的最低 agent 版本（十进制整数比较；空值/非数字视为过旧）。
AGENT_MIN_VERSION = 1
#: 上报/心跳请求体上限（字节）。超限 413，不解析。
AGENT_MAX_BODY_BYTES = 1024 * 1024
#: 待采请求的 kind 闭集（`manual` = 页面上点的「立即采集/一键采集」，`scheduled` = 定时）。
AGENT_REQUEST_KINDS = ("manual", "scheduled")
#: 令牌前缀（便于在日志/配置里一眼认出它是什么，也便于将来加前缀扫描护栏）。
TOKEN_PREFIX = "iims_agent_"


@dataclass(frozen=True)
class AgentIdentity:
    """已通过令牌鉴权的主机身份（**不含令牌明文**）。"""

    project_id: str
    ip: str


@dataclass(frozen=True)
class TokenIssued:
    """一次令牌生成的返回值：``token`` 是**明文**，只在这一刻存在。"""

    token: str
    created_at: str


def hash_token(token: str) -> str:
    """令牌 → 落库用的 sha256 十六进制串。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_token(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str, *, now: datetime | None = None
) -> TokenIssued:
    """生成（或轮换）令牌：返回**明文一次**；库里只留哈希，同时把主机切到 agent 方式。"""
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    agent_dao.upsert_token(
        scope, conn, project_id, ip, token_hash=hash_token(token), now=now
    )
    logger.info("主机 %s（项目 %s）已生成上报令牌", ip, project_id)
    return TokenIssued(token=token, created_at=now_text(now))


def revoke_token(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> bool:
    """吊销令牌并把采集方式切回 ssh（同一事务，见 DAO 的说明）。"""
    removed = agent_dao.clear_token(scope, conn, project_id, ip)
    if removed:
        logger.info("主机 %s（项目 %s）的上报令牌已吊销", ip, project_id)
    return removed


def authenticate(conn: sqlite3.Connection, token: str) -> AgentIdentity | None:
    """令牌 → 身份；**只读**（心跳的时间戳由 `heartbeat` 写）。

    失败一律返回 ``None``（路由转 401 并给统一文案）：**不区分**"令牌不存在"与"主机已被删除"，
    因为后者会让攻击者知道某个令牌曾经存在。
    """
    token = (token or "").strip()
    if not token:
        return None
    state = agent_dao.find_by_token_hash(conn, hash_token(token))
    if state is None:
        return None
    return AgentIdentity(project_id=state.scope, ip=state.ip)
```

- [ ] **Step 4: 跑用例，确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_agent_collect.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add iims_server/agent_collect.py tests/test_server_agent_collect.py
git commit -m "feat(agent): 编排层令牌与鉴权（只存哈希、轮换即失效、删主机连带吊销）"
```

---

### Task 7: `agent_collect.py` —— 心跳、下发与受理

**Files:**
- Modify: `iims_server/agent_collect.py`（追加 `HeartbeatPlan` / `heartbeat` / `issue_requests` / `ReportOutcome` / `ReportRejected` / `accept_report` / `is_stale`）
- Test: `tests/test_server_agent_collect.py`（追加）

- [ ] **Step 1: 写失败的用例**

追加到 `tests/test_server_agent_collect.py`：

```python
from iims_server import agent_protocol as proto
from iims_server.collector.ssh_collector import COLLECTION_COMMANDS, parse_metric_output


def _hb(version="1"):
    return proto.decode_heartbeat_request(
        (
            f"agent_version\t{version}\n"
            f"hostname\t{proto.b64_encode('web-01'.encode())}\n"
            "host_time\t2026-09-25T10:00:00+08:00\n"
        ).encode()
    )


def _report(request_id, **overrides):
    rows = {spec.name: (0, "1", "") for spec in COLLECTION_COMMANDS}
    rows.update(overrides)
    body = "".join(
        f"RESULT\t{name}\t{exit_code}\t{proto.b64_encode(out.encode())}\t"
        f"{proto.b64_encode(err.encode())}\n"
        for name, (exit_code, out, err) in rows.items()
    )
    return proto.decode_report(f"REQUEST_ID\t{request_id}\nAGENT_VERSION\t1\n{body}".encode())


def test_heartbeat_says_no_request_when_nothing_is_pending(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    plan = agent_collect.heartbeat(all_scope(), server_conn, identity, _hb(), now=_NOW)
    assert (plan.collect, plan.reason) == (False, "no_request")
    # 心跳时间戳必须落库（页面「最近心跳」靠它）
    assert agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").last_heartbeat_at != ""


def test_heartbeat_reasons_are_a_closed_set_with_priority(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)

    # 版本过旧优先于"有请求"
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    plan = agent_collect.heartbeat(all_scope(), server_conn, identity, _hb(version="0"), now=_NOW)
    assert (plan.collect, plan.reason) == (False, "agent_outdated")

    # 切回 ssh ⇒ 不再下发（避免两种方式同时采）
    host_dao.upsert_asset(
        all_scope(), server_conn, world, "10.0.0.9", "应用服务器", "腾讯云", "",
        collection_method="ssh",
    )
    plan = agent_collect.heartbeat(all_scope(), server_conn, identity, _hb(), now=_NOW)
    assert (plan.collect, plan.reason) == (False, "method_not_agent")

    # 停用优先于一切
    host_dao.upsert_asset(
        all_scope(), server_conn, world, "10.0.0.9", "应用服务器", "腾讯云", "",
        collection_method="agent",
    )
    host_dao.set_enabled_many(all_scope(), server_conn, world, ["10.0.0.9"], enabled=False)
    plan = agent_collect.heartbeat(all_scope(), server_conn, identity, _hb(), now=_NOW)
    assert (plan.collect, plan.reason) == (False, "disabled")


def test_heartbeat_returns_the_command_list_derived_from_the_single_authority(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    plan = agent_collect.heartbeat(all_scope(), server_conn, identity, _hb(), now=_NOW)
    assert plan.collect is True
    assert plan.metrics == tuple((spec.name, spec.command) for spec in COLLECTION_COMMANDS)
    assert plan.expires_at != ""


def test_issue_requests_skips_hosts_without_a_token_or_disabled(server_conn, world):
    agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    issued = agent_collect.issue_requests(
        all_scope(), server_conn, world, ["10.0.0.9", "10.0.0.8"], kind="manual", now=_NOW
    )
    assert issued == ["10.0.0.9"]  # 10.0.0.8 没令牌 ⇒ 写不进请求槽


def test_accept_report_parses_with_the_ssh_parser_and_stores_metrics(server_conn, world):
    assert agent_collect.parse_metric_output is parse_metric_output  # 口径唯一
    # 包级重导出也要真的指向同一个函数（Task 2 的用例只调了模块属性，"从 __all__ 里被删掉"
    # 这件事它抓不到；这里补齐）
    from iims_server.collector import parse_metric_output as packaged

    assert packaged is parse_metric_output
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    state = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9")

    outcome = agent_collect.accept_report(
        all_scope(), server_conn, identity,
        _report(state.request_id, cpu_cores=(0, str(8), ""), memory_capacity_gb=(0, str(16 * 1024**3), "")),
        now=_NOW,
    )
    assert (outcome.saved, outcome.failed) == (len(COLLECTION_COMMANDS), 0)
    summary = host_dao.get_metrics_summary(all_scope(), server_conn, world, "10.0.0.9")
    assert (summary["cpu_cores"], summary["memory_capacity_gb"]) == (8.0, 16.0)
    # 消费后请求槽清空
    assert agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").request_id == ""


def test_accept_report_rejects_unknown_metrics_and_consumed_requests(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    request_id = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").request_id

    bogus = proto.decode_report(
        f"REQUEST_ID\t{request_id}\n"
        f"RESULT\tnot_a_metric\t0\t{proto.b64_encode(b'1')}\t\n".encode()
    )
    with pytest.raises(agent_collect.ReportRejected) as exc:
        agent_collect.accept_report(all_scope(), server_conn, identity, bogus, now=_NOW)
    assert exc.value.status == 400
    assert host_dao.get_metrics_summary(all_scope(), server_conn, world, "10.0.0.9") == {}

    agent_collect.accept_report(all_scope(), server_conn, identity, _report(request_id), now=_NOW)
    with pytest.raises(agent_collect.ReportRejected) as exc:
        agent_collect.accept_report(all_scope(), server_conn, identity, _report(request_id), now=_NOW)
    assert exc.value.status == 409


def test_accept_report_records_partial_failures_and_keeps_the_rest(server_conn, world):
    """单向降级：失败的指标写 `last_error`，成功的照常落库。

    只报了 2 个指标：`cpu_cores` 成功、`memory_capacity_gb` 失败，其余 12 个补成
    "主机未返回该指标" ⇒ saved=1、failed=13。
    """
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    request_id = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").request_id

    report = proto.decode_report(
        f"REQUEST_ID\t{request_id}\n"
        f"RESULT\tcpu_cores\t0\t{proto.b64_encode(b'8')}\t\n"
        f"RESULT\tmemory_capacity_gb\t1\t{proto.b64_encode(b'')}\t{proto.b64_encode('没有权限'.encode())}\n".encode()
    )
    outcome = agent_collect.accept_report(all_scope(), server_conn, identity, report, now=_NOW)
    assert (outcome.saved, outcome.failed) == (1, len(COLLECTION_COMMANDS) - 1)
    state = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9")
    assert state.last_error.startswith(str(len(COLLECTION_COMMANDS) - 1))
    summary = host_dao.get_metrics_summary(all_scope(), server_conn, world, "10.0.0.9")
    assert summary["cpu_cores"] == 8.0 and "memory_capacity_gb" not in summary


def test_accept_report_403_for_a_disabled_host(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    request_id = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").request_id
    host_dao.set_enabled_many(all_scope(), server_conn, world, ["10.0.0.9"], enabled=False)
    with pytest.raises(agent_collect.ReportRejected) as exc:
        agent_collect.accept_report(all_scope(), server_conn, identity, _report(request_id), now=_NOW)
    assert exc.value.status == 403


def test_is_stale_only_after_the_threshold(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    state = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9")
    assert agent_collect.is_stale(state, now=_NOW) is True  # 从未上报
    agent_collect.accept_report(
        all_scope(), server_conn, agent_collect.authenticate(server_conn, issued.token),
        _report(state.request_id), now=_NOW,
    )
    state = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9")
    assert agent_collect.is_stale(state, now=_NOW) is False
    assert agent_collect.is_stale(state, now=_NOW + timedelta(hours=27)) is True
```

（文件顶部补 `from datetime import timedelta` 的 import。）

- [ ] **Step 2: 跑用例，确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_agent_collect.py -q`
Expected: FAIL（`AttributeError: module 'iims_server.agent_collect' has no attribute 'heartbeat'`）

- [ ] **Step 3: 实现**

在 `iims_server/agent_collect.py` 追加（令牌部分之后）：

```python
@dataclass(frozen=True)
class HeartbeatPlan:
    """一次心跳的答复：要采就带待采请求与**命令清单**，不采就带闭集里的原因。"""

    collect: bool
    reason: str = ""
    request_id: str = ""
    expires_at: str = ""
    metrics: tuple[tuple[str, str], ...] = ()


#: 心跳"不采"的原因闭集（页面与主机日志都直接显示，所以是稳定的英文标识）。
_HEARTBEAT_REASONS = ("disabled", "method_not_agent", "agent_outdated", "no_request")


class ReportRejected(Exception):
    """上报被拒（HTTP 层用它决定状态码）：``status`` + 中文原因。"""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status


@dataclass(frozen=True)
class ReportOutcome:
    """一次受理的结果：写进库的条数、未采集的条数、以及给主机日志看的中文摘要。"""

    saved: int
    failed: int
    error: str = ""


def _parse_version(text: str) -> int | None:
    """agent 版本号 → 整数；空值/非数字返回 ``None``（视为过旧）。"""
    try:
        return int((text or "").strip())
    except ValueError:
        return None


def heartbeat(
    scope: Scope,
    conn: sqlite3.Connection,
    identity: AgentIdentity,
    request: HeartbeatRequest,
    *,
    now: datetime | None = None,
) -> HeartbeatPlan:
    """一次心跳：写心跳时间戳 → 判定"能不能采" → 要采就渲染命令清单。

    判定优先级是**闭集**（先命中先返回）：``disabled`` → ``method_not_agent`` →
    ``agent_outdated`` → 有未过期的待采请求 → ``no_request``。
    "停用优先"这条尤其重要：停用 = 不纳入巡检范围（服务端事实），它压过一切。
    """
    scope.require(identity.project_id)
    agent_dao.set_heartbeat(
        scope, conn, identity.project_id, identity.ip,
        agent_version=request.agent_version, now=now,
    )

    asset = host_dao.get_asset(scope, conn, identity.project_id, identity.ip)
    if asset is None or not asset.enabled:
        return HeartbeatPlan(collect=False, reason="disabled")
    if asset.collection_method != "agent":
        return HeartbeatPlan(collect=False, reason="method_not_agent")
    version = _parse_version(request.agent_version)
    if version is None or version < AGENT_MIN_VERSION:
        logger.info(
            "主机 %s 的 agent 版本过旧（%s），不下发采集", identity.ip, request.agent_version or "空"
        )
        return HeartbeatPlan(collect=False, reason="agent_outdated")

    state = agent_dao.get_agent(scope, conn, identity.project_id, identity.ip)
    if state is None or not state.pending:
        return HeartbeatPlan(collect=False, reason="no_request")
    if parse_text(state.request_expires_at) is None or not _not_expired(state.request_expires_at, now):
        return HeartbeatPlan(collect=False, reason="no_request")
    return HeartbeatPlan(
        collect=True,
        request_id=state.request_id,
        expires_at=state.request_expires_at,
        metrics=tuple((spec.name, spec.command) for spec in COLLECTION_COMMANDS),
    )


def _not_expired(expires_at: str, now: datetime | None) -> bool:
    """`request_expires_at` 是否还在未来（字符串比较，两端口径都是 `now_text`）。"""
    reference = now or datetime.now(timezone.utc).astimezone()
    return expires_at > now_text(reference)


def issue_requests(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ips: list[str],
    *,
    kind: str,
    now: datetime | None = None,
) -> list[str]:
    """为这些主机写下待采请求（**总是覆盖**旧槽），返回**真正写成功**的 ip 列表。

    写不进去的两种情形：没生成过令牌（`token_hash = ''`）、主机不存在。
    调用方（`host_collect.dispatch_collection`）据此把它们报成"还没生成令牌"，
    而不是静默消失。
    """
    if kind not in AGENT_REQUEST_KINDS:
        raise ValueError(f"未知的采集请求类型：{kind}（只支持 {AGENT_REQUEST_KINDS}）")
    scope.require(project_id)
    reference = now or datetime.now(timezone.utc).astimezone()
    expires_at = now_text(reference + timedelta(seconds=AGENT_REQUEST_TTL_SECONDS))
    issued: list[str] = []
    for ip in ips:
        if agent_dao.set_request(
            scope, conn, project_id, ip,
            request_id=uuid4().hex, kind=kind, expires_at=expires_at, now=reference,
        ):
            issued.append(ip)
        else:
            logger.info("主机 %s 没有上报令牌，跳过下发（项目 %s）", ip, project_id)
    return issued


def _summarize(failed: list[MetricResult]) -> str:
    """失败摘要（**不含任何凭据/命令原文**，只带指标名与第一句原因）。"""
    return f"{len(failed)} 个指标未采集：{failed[0].error}"


def accept_report(
    scope: Scope,
    conn: sqlite3.Connection,
    identity: AgentIdentity,
    request: ReportRequest,
    *,
    now: datetime | None = None,
) -> ReportOutcome:
    """受理一次上报：校验 → 解析（**复用 SSH 通道的解析函数**）→ 与消费请求同事务落库。

    三条规则：

    1. **未知指标名整批拒绝**（400）：脏数据进来会污染报告，且事后无法分辨；
    2. **缺失的指标补 `"主机未返回该指标"`**：报告要说真话，而不是"这台机器没这个指标"；
    3. **单向降级**：部分失败不影响其余指标的落库（AGENTS.md §4 第 2 条）。

    Raises:
        ReportRejected: 403（主机已停用）/ 400（未知指标）/ 409（请求不存在、已过期、已消费）。
    """
    scope.require(identity.project_id)
    asset = host_dao.get_asset(scope, conn, identity.project_id, identity.ip)
    if asset is None or not asset.enabled:
        raise ReportRejected(403, "该主机已停用或不存在：停用期间不接受上报（历史数据保留）")

    specs = {spec.name: spec for spec in COLLECTION_COMMANDS}
    unknown = sorted({item.name for item in request.results if item.name not in specs})
    if unknown:
        raise ReportRejected(
            400,
            f"未知的指标名：{', '.join(unknown)}（本服务端只接受 {len(specs)} 个指标，"
            "命令清单由心跳下发）",
        )

    seen: set[str] = set()
    results: list[MetricResult] = []
    for item in request.results:
        if item.name in seen:
            # 同一次上报里的重复指标行：只认第一条（否则一轮就灌两行）
            continue
        seen.add(item.name)
            # **关键字传参**：`stdout` / `stderr` 顺序传反是**静默错误**（对 allow_empty 的文本指标
        # 会得到"成功但空值"，告警清单被悄悄丢掉），而线协议数据类的字段序恰好与解析函数不同。
        results.append(
            parse_metric_output(
                identity.ip,
                specs[item.name],
                stdout=item.stdout,
                stderr=item.stderr,
                exit_code=item.exit_code,
            )
        )
    for spec in COLLECTION_COMMANDS:
        if spec.name not in seen:
            results.append(
                MetricResult(ip=identity.ip, metric=spec.name, error="主机未返回该指标")
            )

    failed = [item for item in results if item.error is not None]
    saved_rows = [(item.metric, item.value, item.text_value) for item in results if item.error is None]
    error = _summarize(failed) if failed else ""
    try:
        saved = agent_dao.finish_report(
            scope, conn, identity.project_id, identity.ip,
            request_id=request.request_id, metrics=saved_rows, error=error, now=now,
        )
    except agent_dao.ReportConflict as exc:
        raise ReportRejected(409, str(exc)) from exc
    logger.info(
        "主机 %s 上报受理：成功 %d / 失败 %d（项目 %s）",
        identity.ip, len(saved_rows), len(failed), identity.project_id,
    )
    return ReportOutcome(saved=saved, failed=len(failed), error=error)


def is_stale(state: agent_dao.AgentState, *, now: datetime | None = None) -> bool:
    """展示用：这台上报主机多久没上报了（`last_report_at` 为空 = 从未上报 ⇒ 逾期）。

    **只喂页面黄标**：绝不参与 `host_verdict` 的红黄牌定级（设计 §6 第 6 条）。
    """
    reference = now or datetime.now(timezone.utc).astimezone()
    last = parse_text(state.last_report_at)
    if last is None:
        return True
    return last < reference - timedelta(hours=AGENT_STALE_HOURS)
```

同时把 `from uuid import uuid4` 加进文件顶部 import。

- [ ] **Step 4: 跑用例，确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_agent_collect.py tests/test_server_host_agent.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add iims_server/agent_collect.py tests/test_server_agent_collect.py
git commit -m "feat(agent): 心跳判定、待采下发与上报受理（复用 SSH 解析口径、原子消费请求）"
```

---

### Task 8: HTTP 入口（`deps.require_host_agent` + `routes_agent.py`）

**Files:**
- Modify: `iims_server/web/deps.py`
- Create: `iims_server/web/routes_agent.py`
- Modify: `iims_server/web/app.py:145-160`
- Test: `tests/test_server_web_agent.py`（新建）

- [ ] **Step 1: 写失败的用例**

新建 `tests/test_server_web_agent.py`：

```python
"""`/api/agent/*`：令牌鉴权、线协议往返、错误码与"不认 cookie 会话"。

**本模块不调 `check_csrf`**：它只有令牌鉴权、不读 cookie，所以没有 CSRF 面。
下面的 `test_cookie_session_is_ignored_by_the_agent_api` 是这条的护栏——
一旦有人给这些路由加了会话回退，浏览器就能被第三方站点借道。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import agent_collect, agent_protocol as proto, db, paths  # noqa: E402
from iims_server.dao import host_agent as agent_dao  # noqa: E402
from iims_server.dao import host_monitor as host_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402

_IP = "10.0.0.9"


@pytest.fixture
def world(server_app, server_admin):
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="上报项目")
    host_dao.upsert_asset(all_scope(), conn, project.slug, _IP, "应用服务器", "腾讯云", "")
    token = agent_collect.generate_token(all_scope(), conn, project.slug, _IP).token
    conn.close()
    return {"slug": project.slug, "token": token}


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _heartbeat_body(version="1"):
    return (
        f"agent_version\t{version}\n"
        f"hostname\t{proto.b64_encode('web-01'.encode())}\n"
        "host_time\t2026-09-25T10:00:00+08:00\n"
    )


def test_heartbeat_requires_a_bearer_token(server_client, world):
    response = server_client.post("/api/agent/heartbeat", content=_heartbeat_body())
    assert response.status_code == 401
    assert "令牌" in response.text
    assert server_client.post(
        "/api/agent/heartbeat", content=_heartbeat_body(), headers=_auth("iims_agent_bogus")
    ).status_code == 401


def test_heartbeat_round_trip_collects_and_reports(server_client, server_admin, world):
    slug, token = world["slug"], world["token"]
    first = server_client.post("/api/agent/heartbeat", content=_heartbeat_body(), headers=_auth(token))
    assert first.status_code == 200
    assert first.headers["content-type"].startswith("text/plain")
    assert "COLLECT\tno" in first.text and "no_request" in first.text

    # 服务端下发一次采集请求（模拟页面上的「立即采集」）
    conn = db.connect(paths.db_file())
    agent_collect.issue_requests(all_scope(), conn, slug, [_IP], kind="manual")
    conn.close()

    plan = server_client.post("/api/agent/heartbeat", content=_heartbeat_body(), headers=_auth(token))
    lines = [line.split("\t") for line in plan.text.strip().splitlines()]
    assert lines[0] == ["COLLECT", "yes"]
    request_id = dict((line[0], line[1]) for line in lines if len(line) > 1)["REQUEST_ID"]
    metrics = [line[1] for line in lines if line[0] == "METRIC"]
    assert len(metrics) == len(agent_collect.COLLECTION_COMMANDS)

    body = f"REQUEST_ID\t{request_id}\nAGENT_VERSION\t1\n"
    for spec in agent_collect.COLLECTION_COMMANDS:
        out = "8" if spec.is_numeric else "x"
        body += f"RESULT\t{spec.name}\t0\t{proto.b64_encode(out.encode())}\t\n"
    report = server_client.post("/api/agent/metrics", content=body, headers=_auth(token))
    assert report.status_code == 200
    assert "SAVED" in report.text

    conn = db.connect(paths.db_file())
    summary = host_dao.get_metrics_summary(all_scope(), conn, slug, _IP)
    conn.close()
    assert len(summary) == len(agent_collect.COLLECTION_COMMANDS)


def test_report_rejects_unknown_metrics_and_duplicates(server_client, world):
    slug, token = world["slug"], world["token"]
    conn = db.connect(paths.db_file())
    request_id = agent_collect.issue_requests(all_scope(), conn, slug, [_IP], kind="manual")[0]
    state = agent_dao.get_agent(all_scope(), conn, slug, _IP)
    conn.close()

    bogus = (
        f"REQUEST_ID\t{state.request_id}\n"
        f"RESULT\tnot_a_metric\t0\t{proto.b64_encode(b'1')}\t\n"
    )
    assert server_client.post(
        "/api/agent/metrics", content=bogus, headers=_auth(token)
    ).status_code == 400

    good = (
        f"REQUEST_ID\t{state.request_id}\nAGENT_VERSION\t1\n"
        f"RESULT\tcpu_cores\t0\t{proto.b64_encode(b'8')}\t\n"
    )
    assert server_client.post(
        "/api/agent/metrics", content=good, headers=_auth(token)
    ).status_code == 200
    # 第二次同 request_id ⇒ 409（幂等；不重复落库）
    assert server_client.post(
        "/api/agent/metrics", content=good, headers=_auth(token)
    ).status_code == 409


def test_report_rejects_a_too_large_body(server_client, world):
    huge = "x" * (agent_collect.AGENT_MAX_BODY_BYTES + 1)
    response = server_client.post(
        "/api/agent/metrics", content=huge, headers=_auth(world["token"])
    )
    assert response.status_code == 413


def test_malformed_bodies_are_400_with_chinese_reason(server_client, world):
    response = server_client.post(
        "/api/agent/metrics", content="REQUEST_ID\tr1\nRESULT\tcpu_cores\tx\t\t\n",
        headers=_auth(world["token"]),
    )
    assert response.status_code == 400
    assert "退出码" in response.text


def test_cookie_session_is_ignored_by_the_agent_api(server_client, server_admin, world, login):
    """**没有会话回退**：登录态打这些路由也必须 401（否则 CSRF 面立刻回来）。"""
    login("root", "RootSecret123")
    response = server_client.post("/api/agent/heartbeat", content=_heartbeat_body())
    assert response.status_code == 401
```

（`GET /api/agent/install.sh` 的用例在 Task 9——那条路由依赖 Task 9 才建的脚本包。）

- [ ] **Step 2: 跑用例，确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_web_agent.py -q`
Expected: FAIL（404 / `ModuleNotFoundError`）

- [ ] **Step 3: 实现 deps**

`iims_server/web/deps.py`：import 区加 `from dataclasses import dataclass`、`from .. import agent_collect`，并把 `from ..dao.scope import Scope` 改成 `from ..dao.scope import Scope, for_projects`；`__all__` 加四个名字。文件末尾追加：

```python
@dataclass(frozen=True)
class HostAgentAuth:
    """已鉴权的主机上报身份：受限 scope + 项目 slug + ip（**不含令牌明文**）。

    令牌明文刻意不放进这里：它只被 `routes_agent.install_script` 当场用一次（客户端本来就有），
    放进一个带默认 ``repr`` 的数据类意味着某天 ``logger.info(auth)`` 就把令牌打进日志。
    """

    scope: Scope
    project_id: str
    ip: str


def bearer_token(request: Request) -> str:
    """从 ``Authorization: Bearer <令牌>`` 取令牌；缺失或格式不对返回空串。

    单独抽出来是因为安装脚本路由要把**明文令牌原样回填**进脚本，而 `require_host_agent`
    只返回身份、不带令牌——两处共用同一个解析，避免"两套头解析迟早漂移"。
    """
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def require_host_agent(
    request: Request, conn: sqlite3.Connection = Depends(get_conn)
) -> HostAgentAuth:
    """主机上报的令牌鉴权（**不认 cookie 会话**）。

    `Scope` 的构造仍然只在这里：令牌解析出 ``(项目 slug, ip)`` 后，用
    ``for_projects([slug])`` 造**受限** scope——**不用** ``internal_scope()``（那是
    executor / scheduler 的白名单，`tests/test_server_scope.py` 钉着）。
    """
    token = bearer_token(request)
    if not token:
        raise HTTPException(
            status_code=401, detail="缺少 Authorization: Bearer <上报令牌> 请求头"
        )
    identity = agent_collect.authenticate(conn, token)
    if identity is None:
        raise HTTPException(
            status_code=401,
            detail="上报令牌无效或已失效（主机可能已被删除）：请在服务端重新生成上报令牌",
        )
    return HostAgentAuth(
        scope=for_projects([identity.project_id]),
        project_id=identity.project_id,
        ip=identity.ip,
    )
```

- [ ] **Step 4: 实现路由 + 注册**

新建 `iims_server/web/routes_agent.py`：

```python
"""iims_server/web/routes_agent.py — 主机上报通道的 HTTP 入口（``/api/agent/*``）。

鉴权是**逐台令牌**，不是会话 cookie，因此有三条与其它路由不同的硬约定：

1. **不调用 `deps.check_csrf`**：这是"每条写路由都要 check_csrf"的**唯一例外**——
   请求不携带 cookie 也能通过，所以不存在 CSRF 面；反过来说，这里**绝不**回退到 cookie 会话
   （一旦回退，第三方站点就能借浏览器里的登录态打这些接口，CSRF 面立刻回来；
   `tests/test_server_web_agent.py::test_cookie_session_is_ignored_by_the_agent_api` 钉着）；
2. 令牌只从 ``Authorization: Bearer`` 头取，**绝不放 URL**（否则会写进 nginx access log）；
3. 令牌与上报正文**都不进日志、不进审计**：日志只打项目 + ip + 条数。

响应体是 ``text/plain``（协议见 `iims_server/agent_protocol.py`）；这些路由**不渲染页面**，
所以不进 `PAGES` / `_PAGE_TEMPLATES`，但仍在 `routes_*.py` 的密文扫描范围内——
匿名探测只会拿到 401。
"""

from __future__ import annotations

import logging
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse

from .. import agent_collect, agent_protocol
from . import deps

__all__ = ["router"]

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agent")


async def _body(request: Request) -> bytes:
    """取请求体并做大小闸门（1 MiB）：超限 413，**不解析**。"""
    raw = await request.body()
    if len(raw) > agent_collect.AGENT_MAX_BODY_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"请求体过大（上限 {agent_collect.AGENT_MAX_BODY_BYTES} 字节）",
        )
    return raw


@router.post("/heartbeat")
async def heartbeat(
    request: Request,
    auth: deps.HostAgentAuth = Depends(deps.require_host_agent),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """心跳：回「采吗 + 原因」，要采时连**命令清单**一起回（``COLLECTION_COMMANDS`` 派生）。"""
    try:
        parsed = agent_protocol.decode_heartbeat_request(await _body(request))
    except agent_protocol.ProtocolError as exc:
        return PlainTextResponse(str(exc), status_code=400)

    plan = agent_collect.heartbeat(auth.scope, conn, auth.identity, parsed)
    if plan.collect:
        body = agent_protocol.encode_plan(
            request_id=plan.request_id, expires_at=plan.expires_at, metrics=plan.metrics
        )
    else:
        body = agent_protocol.encode_no_collect(reason=plan.reason)
    return PlainTextResponse(body)


@router.post("/metrics")
async def metrics(
    request: Request,
    auth: deps.HostAgentAuth = Depends(deps.require_host_agent),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """受理一次上报：解析（复用 SSH 口径）→ 与消费待采请求**同事务**落库。"""
    try:
        parsed = agent_protocol.decode_report(await _body(request))
    except agent_protocol.ProtocolError as exc:
        return PlainTextResponse(str(exc), status_code=400)

    try:
        outcome = agent_collect.accept_report(auth.scope, conn, auth.identity, parsed)
    except agent_collect.ReportRejected as exc:
        return PlainTextResponse(str(exc), status_code=exc.status)
    return PlainTextResponse(
        agent_protocol.encode_report_ack(outcome.saved, outcome.failed, outcome.error)
    )
```

（`GET /api/agent/install.sh` 在 Task 9 追加——它依赖那一任务才建的脚本包。）

`iims_server/web/app.py`：import 区加 `from .routes_agent import router as agent_router`，并在 `app.include_router(db_tools_router)` 之后追加：

```python
    # 主机上报通道（`/api/agent/*`）：令牌鉴权的机器接口，与所有页面/会话路由互不干扰，
    # 所以注册顺序无关紧要（放在最后只为保持"先页面后机器接口"的阅读顺序）。
    app.include_router(agent_router)
```

- [ ] **Step 5: 跑用例，确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_web_agent.py -q`
Expected: 除 `test_install_script_*` 外全绿（那条要等 Task 9 的脚本包）

- [ ] **Step 6: 提交**

```bash
git add iims_server/web/deps.py iims_server/web/routes_agent.py iims_server/web/app.py tests/test_server_web_agent.py
git commit -m "feat(agent): /api/agent 三条路由 + 令牌鉴权依赖（不认 cookie、不调 check_csrf）"
```

---

### Task 9: 主机侧脚本 + 打包声明

**Files:**
- Create: `iims_server/agent_scripts/__init__.py`
- Create: `iims_server/agent_scripts/iims-agent.sh`
- Create: `iims_server/agent_scripts/install.sh`
- Modify: `pyproject.toml:60-88`
- Test: `tests/test_server_agent_scripts.py`（新建）

- [ ] **Step 1: 写失败的用例**

新建 `tests/test_server_agent_scripts.py`：

```python
"""主机侧脚本：渲染正确性 + 三条硬约束的静态校验（**不进 CI 真跑主机**）。"""

from __future__ import annotations

import base64
import re
import shutil
import subprocess

import pytest

from iims_server import agent_scripts


def test_read_script_rejects_paths_outside_the_package():
    with pytest.raises(ValueError):
        agent_scripts.read_script("../secrets.txt")


def test_render_install_script_bakes_server_token_and_agent_body():
    script = agent_scripts.render_install_script(
        server_url="https://iims.example.com/", token="iims_agent_abc"
    )
    assert "__IIMS_SERVER__" not in script and "__IIMS_TOKEN__" not in script
    assert "__IIMS_AGENT_B64__" not in script
    assert "IIMS_SERVER=https://iims.example.com" in script or "'https://iims.example.com'" in script
    assert "iims_agent_abc" in script
    body = base64.b64encode(
        agent_scripts.read_script(agent_scripts.AGENT_SCRIPT_NAME).encode()
    ).decode()
    assert body in script


def test_agent_script_never_exports_the_token_and_never_puts_it_in_argv():
    """三条硬约束（改动 agent 脚本前先读）：

    1. 令牌**不 export**（被采集的命令看不到它）；
    2. 令牌与正文**不进 argv**（否则 `ps` 能看到）——令牌只出现在 curl 的**配置文件**里；
    3. 脚本**永远 exit 0**（cron 下非 0 退出会天天发邮件）。
    """
    text = agent_scripts.read_script(agent_scripts.AGENT_SCRIPT_NAME)
    assert "export IIMS_TOKEN" not in text
    assert "--data-binary \"@" not in text  # 正文走 curl 配置文件，不挂在命令行上
    assert re.search(r"curl -K ", text), "令牌必须经 curl -K <0600 配置文件> 传递"
    assert text.rstrip().endswith("exit 0")


@pytest.mark.skipif(shutil.which("sh") is None, reason="需要 POSIX sh")
def test_both_scripts_are_syntactically_valid_posix_sh():
    for name in (agent_scripts.AGENT_SCRIPT_NAME, agent_scripts.INSTALL_SCRIPT_NAME):
        path = agent_scripts._DIR / name
        result = subprocess.run(["sh", "-n", str(path)], capture_output=True, text=True)
        assert result.returncode == 0, f"{name} 语法错误：{result.stderr}"
```

- [ ] **Step 2: 跑用例，确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_agent_scripts.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'iims_server.agent_scripts'`

- [ ] **Step 3: 写 `iims-agent.sh`**

新建 `iims_server/agent_scripts/iims-agent.sh`（**POSIX sh**，逐字照抄）：

```sh
#!/bin/sh
# iims-agent.sh —— IIMS 主机上报 agent（版本 1）
#
# 由服务端渲染的安装器落盘到 /usr/local/bin/，每分钟由 systemd timer 或 cron 触发一次。
# 一次运行 = 一次心跳（问服务端"现在采吗"）+（需要时）采集并回传原始输出。
#
# 三条硬约束（改动前先读，tests/test_server_agent_scripts.py 钉着前两条）：
# 1. 令牌**不 export**：用 sed 读成普通 shell 变量，被采集的命令看不到它；
# 2. 令牌与上报正文**都不进 argv**（`ps` 能看到命令行）：令牌走 curl 的 0600 配置文件
#    （`curl -K`），正文走 `data-binary = "@文件"`；配置目录 0700、配置 0600；
# 3. **永远 exit 0**：cron 下非 0 退出会天天发邮件，而失败原因已经写进 syslog。
#
# 依赖：POSIX sh + curl + base64 + awk/sed + logger（都是基础系统自带；不依赖 python/jq）。

set -u
umask 077

CONF=${IIMS_AGENT_CONF:-/etc/iims-agent/agent.conf}
AGENT_VERSION=1
LOG_TAG=iims-agent
CMD_TIMEOUT=${IIMS_AGENT_CMD_TIMEOUT:-10}

log() { logger -t "$LOG_TAG" "$*" 2>/dev/null || echo "$LOG_TAG: $*" >&2; }

if [ "${1:-}" = "--uninstall" ]; then
  systemctl disable --now iims-agent.timer >/dev/null 2>&1 || true
  rm -f /etc/systemd/system/iims-agent.service /etc/systemd/system/iims-agent.timer \
        /etc/cron.d/iims-agent
  systemctl daemon-reload >/dev/null 2>&1 || true
  rm -rf /etc/iims-agent
  log "已卸载（脚本 /usr/local/bin/iims-agent.sh 保留，可手动删除）"
  exit 0
fi

if [ ! -r "$CONF" ]; then
  log "配置不可读：$CONF（请重新运行服务端给出的安装命令）"
  exit 0
fi

# **不 export**：只在本进程内可见（第 1 条硬约束）
IIMS_SERVER=$(sed -n 's/^IIMS_SERVER=//p' "$CONF" | head -n 1)
IIMS_TOKEN=$(sed -n 's/^IIMS_TOKEN=//p' "$CONF" | head -n 1)
IIMS_CACERT=$(sed -n 's/^IIMS_CACERT=//p' "$CONF" | head -n 1)
if [ -z "$IIMS_SERVER" ] || [ -z "$IIMS_TOKEN" ]; then
  log "配置缺少 IIMS_SERVER 或 IIMS_TOKEN：$CONF"
  exit 0
fi
if ! command -v curl >/dev/null 2>&1; then
  log "未安装 curl（本 agent 需要 curl）：yum install -y curl"
  exit 0
fi

TMPD=$(mktemp -d 2>/dev/null) || { log "无法创建临时目录"; exit 0; }
trap 'rm -rf "$TMPD"' EXIT INT TERM

# 写一个 0600 的 curl 配置文件：令牌与正文都在里面，**不进 argv**（第 2 条硬约束）
# $1 = 请求体文件
curl_cfg() {
  CFG="$TMPD/curl.cfg"
  {
    printf 'header = "Authorization: Bearer %s"\n' "$IIMS_TOKEN"
    printf 'header = "Content-Type: text/plain; charset=utf-8"\n'
    printf 'data-binary = "@%s"\n' "$1"
    printf 'max-time = 20\n'
    printf 'silent\nshow-error\n'
    if [ -n "$IIMS_CACERT" ]; then
      printf 'cacert = "%s"\n' "$IIMS_CACERT"
    fi
  } > "$CFG"
  chmod 600 "$CFG"
}

# $1 = 路径；$2 = 请求体文件；$3 = 响应体文件；回显 HTTP 状态码
http_post() {
  curl_cfg "$2"
  curl -K "$TMPD/curl.cfg" -o "$3" -w '%{http_code}' "$IIMS_SERVER$1" || echo 000
}

# ---- 1. 心跳 ----
{
  printf 'agent_version\t%s\n' "$AGENT_VERSION"
  printf 'hostname\t%s\n' "$(hostname 2>/dev/null | base64 | tr -d '\n')"
  printf 'host_time\t%s\n' "$(date -Is 2>/dev/null || date)"
} > "$TMPD/hb.req"

CODE=$(http_post /api/agent/heartbeat "$TMPD/hb.req" "$TMPD/hb.res")
if [ "$CODE" != "200" ]; then
  log "心跳失败（HTTP $CODE）：$(head -c 200 "$TMPD/hb.res" 2>/dev/null)"
  exit 0
fi

COLLECT=$(awk -F'\t' '$1=="COLLECT"{print $2}' "$TMPD/hb.res")
if [ "$COLLECT" != "yes" ]; then
  REASON=$(awk -F'\t' '$1=="REASON"{print $2}' "$TMPD/hb.res")
  # `no_request` 是常态（每分钟心跳、一天只采一次），不写日志免得刷屏
  [ "$REASON" = "no_request" ] || log "本轮不采集：$REASON"
  exit 0
fi

REQUEST_ID=$(awk -F'\t' '$1=="REQUEST_ID"{print $2}' "$TMPD/hb.res")
if [ -z "$REQUEST_ID" ]; then
  log "心跳响应缺少 REQUEST_ID（服务端与 agent 版本不匹配？）"
  exit 0
fi

# ---- 2. 采集（命令清单由服务端下发；本脚本对指标语义一无所知）----
{
  printf 'REQUEST_ID\t%s\n' "$REQUEST_ID"
  printf 'AGENT_VERSION\t%s\n' "$AGENT_VERSION"
  awk -F'\t' '$1=="METRIC"{print $2 "\t" $3}' "$TMPD/hb.res" |
  while IFS='	' read -r NAME CMD_B64; do
    [ -n "$NAME" ] || continue
    CMD=$(printf '%s' "$CMD_B64" | base64 -d 2>/dev/null)
    if command -v timeout >/dev/null 2>&1; then
      timeout "$CMD_TIMEOUT" sh -c "$CMD" > "$TMPD/out" 2> "$TMPD/err" < /dev/null
      RC=$?
    else
      sh -c "$CMD" > "$TMPD/out" 2> "$TMPD/err" < /dev/null
      RC=$?
    fi
    OUT_B64=$(base64 < "$TMPD/out" | tr -d '\n')
    ERR_B64=$(base64 < "$TMPD/err" | tr -d '\n')
    printf 'RESULT\t%s\t%s\t%s\t%s\n' "$NAME" "$RC" "$OUT_B64" "$ERR_B64"
  done
} > "$TMPD/report.req"

# ---- 3. 回传 ----
CODE=$(http_post /api/agent/metrics "$TMPD/report.req" "$TMPD/rp.res")
if [ "$CODE" = "200" ]; then
  log "上报完成：$(tr '\n' ' ' < "$TMPD/rp.res" | head -c 200)"
else
  log "上报失败（HTTP $CODE）：$(head -c 200 "$TMPD/rp.res" 2>/dev/null)"
fi
exit 0
```

> 注意 `while IFS='<TAB>' read` 里那个分隔符必须是**真实制表符**（不是四个空格）——
> 用编辑器直接敲 Tab 键；`sh -n` 与静态用例都查不出"退化成空格"，只有真机跑才会发现
> 每个指标名都带着一列空白。实现时用 `printf` 核对一次：`grep -n "IFS=" iims_server/agent_scripts/iims-agent.sh | cat -A`。

- [ ] **Step 4: 写 `install.sh` 模板**

新建 `iims_server/agent_scripts/install.sh`（占位符由 `render_install_script` 替换；**逐字照抄**）：

```sh
#!/bin/sh
# IIMS 主机上报 agent 安装器。
#
# 由服务端按主机渲染后经 `curl … | sudo sh` 执行：__IIMS_SERVER__ / __IIMS_TOKEN__ /
# __IIMS_AGENT_B64__ 三个占位符已经在服务端替换完毕（令牌走请求头，不进 URL）。
set -eu

SERVER='__IIMS_SERVER__'
TOKEN='__IIMS_TOKEN__'
AGENT_B64='__IIMS_AGENT_B64__'
CONF_DIR=/etc/iims-agent
AGENT=/usr/local/bin/iims-agent.sh

if [ "$(id -u)" != "0" ]; then
  echo "请用 root 执行：curl … | sudo sh" >&2
  exit 1
fi
if ! command -v curl >/dev/null 2>&1; then
  echo "未安装 curl，请先安装：yum install -y curl" >&2
  exit 1
fi

umask 077
mkdir -p "$CONF_DIR"
chmod 700 "$CONF_DIR"
# 令牌落 0600 的配置文件（**不进 shell history 之外的地方**；history 里的那份
# 可以用服务端页面上的「重新生成」一键作废）
printf 'IIMS_SERVER=%s\nIIMS_TOKEN=%s\n' "$SERVER" "$TOKEN" > "$CONF_DIR/agent.conf"
chmod 600 "$CONF_DIR/agent.conf"

# agent 脚本正文用 base64 传：base64 字母表里没有引号/反斜杠/换行，
# 塞进单引号里对任何内容都安全（嵌套 heredoc 则要赌"正文里不出现结束标记"）
printf '%s' "$AGENT_B64" | base64 -d > "$AGENT"
chmod 755 "$AGENT"

if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  cat > /etc/systemd/system/iims-agent.service <<'EOF'
[Unit]
Description=IIMS 主机上报 agent（每分钟一次：心跳 + 按需采集）

[Service]
Type=oneshot
ExecStart=/usr/local/bin/iims-agent.sh
EOF
  cat > /etc/systemd/system/iims-agent.timer <<'EOF'
[Unit]
Description=每分钟触发 IIMS 主机上报 agent

[Timer]
OnCalendar=*:0/1
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF
  systemctl daemon-reload
  systemctl enable --now iims-agent.timer >/dev/null 2>&1 || true
  echo "已安装定时器：systemctl status iims-agent.timer"
else
  printf '* * * * * root /usr/local/bin/iims-agent.sh >/dev/null 2>&1\n' > /etc/cron.d/iims-agent
  chmod 644 /etc/cron.d/iims-agent
  echo "已安装 cron 任务：/etc/cron.d/iims-agent"
fi

echo "正在自检（一次心跳，约几秒）…"
"$AGENT" || true
echo "安装完成。卸载：sudo $AGENT --uninstall"
```

同时把 `IIMS_CACERT=/path/to/ca.crt` 写进 `server-ops.md`（Task 14）——自签内网证书时用它，
**不要**教人 `-k`。

- [ ] **Step 5: 写渲染器 + 打包声明**

新建 `iims_server/agent_scripts/__init__.py`：

```python
"""iims_server/agent_scripts/ —— **主机侧** agent 脚本（随包分发，服务端按主机渲染后下发）。

两个文件：

- ``iims-agent.sh``：主机上每分钟跑一次的 agent（心跳 → 采集 → 回传）；
- ``install.sh``：安装器**模板**（占位符由 :func:`render_install_script` 替换）。

⚠️ 新增这个子包**必须**同步 ``pyproject.toml`` 的 ``[tool.setuptools] packages`` 与
``package-data``：漏了不会报错，只在**非 editable 安装**（Docker 的 ``pip install '.[server]'``、
真实 wheel）静默缺文件，运行期才 ``FileNotFoundError``（AGENTS.md §6 已为此警告过一次）。
"""

from __future__ import annotations

import base64
from pathlib import Path

__all__ = [
    "AGENT_SCRIPT_NAME",
    "INSTALL_SCRIPT_NAME",
    "read_script",
    "render_install_script",
]

_DIR = Path(__file__).parent
AGENT_SCRIPT_NAME = "iims-agent.sh"
INSTALL_SCRIPT_NAME = "install.sh"

_PLACEHOLDER_SERVER = "__IIMS_SERVER__"
_PLACEHOLDER_TOKEN = "__IIMS_TOKEN__"
_PLACEHOLDER_BODY = "__IIMS_AGENT_B64__"


def read_script(name: str) -> str:
    """读包内脚本（UTF-8）。``name`` 只允许包内**文件名**：不接受路径分隔符。"""
    if "/" in name or "\\" in name or name.startswith("."):
        raise ValueError(f"脚本名必须是包内文件名（不含路径）：{name}")
    return (_DIR / name).read_text(encoding="utf-8")


def render_install_script(*, server_url: str, token: str) -> str:
    """渲染安装器：填入对外地址、明文令牌、agent 脚本正文的 base64。

    三个占位符**必须全部替换**：漏一个就会把 ``__IIMS_TOKEN__`` 这种字面量装到主机上，
    症状是"心跳永远 401 而看不出为什么"，所以这里残留占位符时直接抛异常（响亮失败）。
    """
    body = base64.b64encode(read_script(AGENT_SCRIPT_NAME).encode("utf-8")).decode("ascii")
    script = (
        read_script(INSTALL_SCRIPT_NAME)
        .replace(_PLACEHOLDER_SERVER, server_url.rstrip("/"))
        .replace(_PLACEHOLDER_TOKEN, token)
        .replace(_PLACEHOLDER_BODY, body)
    )
    for leftover in (_PLACEHOLDER_SERVER, _PLACEHOLDER_TOKEN, _PLACEHOLDER_BODY):
        if leftover in script:
            raise RuntimeError(f"安装器模板里还有未替换的占位符 {leftover}（模板与渲染器漂移了）")
    return script
```

`pyproject.toml`：`[tool.setuptools] packages` 列表里加 `"iims_server.agent_scripts"`；`[tool.setuptools.package-data]` 加：

```toml
# 主机侧 agent 脚本（pip 安装依赖这条；离线 tar 包是整树拷贝不依赖它）。
"iims_server.agent_scripts" = ["*.sh"]
```

- [ ] **Step 6: 追加 `GET /api/agent/install.sh` 与它的用例**

`iims_server/web/routes_agent.py`：import 区补三个（`os` / `notify` / `agent_scripts`）与 `Response`：

```python
import logging
import os
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response

from .. import agent_collect, agent_protocol, agent_scripts, notify
from . import deps
```

在 `metrics` 路由之后追加：

```python
def _server_base_url(request: Request) -> str:
    """服务端对外地址（拼安装命令与安装脚本用）。

    优先部署级 `IIMS_BASE_URL`（与飞书通知里的报告链接同一口径，`notify.BASE_URL_ENV`），
    否则用本次请求的 scheme+host——nginx 传了 `X-Forwarded-Proto` 时 uvicorn 会还原成 https。
    """
    configured = os.environ.get(notify.BASE_URL_ENV, "").strip()
    return (configured or str(request.base_url)).rstrip("/")


@router.get("/install.sh")
def install_script(
    request: Request,
    auth: deps.HostAgentAuth = Depends(deps.require_host_agent),
):
    """按主机渲染安装器（内嵌对外地址与**明文令牌**）。

    明文令牌是**从请求头原样回填**的：服务端只存 sha256，无从"取出"它；而请求方本来就有它。
    响应体含令牌 ⇒ 这条路由不进任何页面清单，也不写审计/日志（只打 401 的匿名探测）。
    """
    token = deps.bearer_token(request)
    script = agent_scripts.render_install_script(
        server_url=_server_base_url(request), token=token
    )
    return Response(content=script, media_type="text/x-shellscript")
```

追加到 `tests/test_server_web_agent.py`：

```python
def test_install_script_contains_the_token_and_the_server_url(server_client, world):
    """安装脚本要能"拿到就在主机上跑通"：含对外地址与明文令牌，且**只经请求头传输**。"""
    response = server_client.get("/api/agent/install.sh", headers=_auth(world["token"]))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/x-shellscript")
    assert "IIMS_SERVER=" in response.text
    assert world["token"] in response.text
    # agent 正文是 base64 内嵌的，明文脚本里不该出现它的任何一行
    assert "curl -K" not in response.text


def test_install_script_requires_a_token(server_client, world):
    assert server_client.get("/api/agent/install.sh").status_code == 401
```

- [ ] **Step 7: 跑用例（含 Task 8 的 `/api/agent/*` 用例）**

Run: `.venv311/bin/python -m pytest tests/test_server_agent_scripts.py tests/test_server_web_agent.py -q`
Expected: PASS

- [ ] **Step 8: 提交**

```bash
git add iims_server/agent_scripts iims_server/web/routes_agent.py pyproject.toml tests/
git commit -m "feat(agent): 主机侧 agent 脚本与安装器（令牌不进 argv、正文 base64 下发）"
```

---

### Task 10: 分流（`dispatch_collection`）与三个调用点

**Files:**
- Modify: `iims_server/host_collect.py`
- Modify: `iims_server/scheduler.py:275-322`
- Modify: `iims_server/executor.py:484-520`
- Modify: `iims_server/web/routes_monitoring.py:1488-1551`、`:1577-1636`
- Test: `tests/test_server_host_collect.py`（追加）

- [ ] **Step 1: 写失败的用例**

追加到 `tests/test_server_host_collect.py`：

```python
def test_dispatch_splits_ssh_and_agent_hosts(server_conn, server_project, monkeypatch):
    """**唯一分流点**：SSH 主机走同步采集，agent 主机只下发请求，两边互不干扰。"""
    slug = server_project.slug  # 夹具返回 Project 对象
    host_dao.upsert_asset(all_scope(), server_conn, slug, "10.0.0.1", "应用服务器", "腾讯云", "")
    host_dao.upsert_asset(all_scope(), server_conn, slug, "10.0.0.2", "应用服务器", "腾讯云", "")
    agent_collect.generate_token(all_scope(), server_conn, slug, "10.0.0.2")

    collected: list[list[str]] = []

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        collected.append(list(ips))
        return [
            host_collect.HostCollectOutcome(ip=ip, ok=True, metrics_saved=14, error=None)
            for ip in ips
        ]

    result = host_collect.dispatch_collection(
        all_scope(), server_conn, slug, ["10.0.0.1", "10.0.0.2"],
        kind="manual", collector=fake_collect,
    )
    assert collected == [["10.0.0.1"]]
    assert result.pending == ["10.0.0.2"]
    assert [outcome.ip for outcome in result.outcomes] == ["10.0.0.1"]


def test_dispatch_reports_agent_hosts_without_a_token_instead_of_dropping_them(
    server_conn, server_project, monkeypatch
):
    """方式被改成 agent 但还没生成令牌：**说出来**，不要静默消失。"""
    slug = server_project.slug  # 夹具返回 Project 对象
    host_dao.upsert_asset(
        all_scope(), server_conn, slug, "10.0.0.3", "应用服务器", "腾讯云", "",
        collection_method="agent",
    )
    result = host_collect.dispatch_collection(
        all_scope(), server_conn, slug, ["10.0.0.3"], kind="manual", collector=lambda *a, **k: []
    )
    assert result.pending == []
    assert len(result.outcomes) == 1
    assert "令牌" in result.outcomes[0].error


def test_dispatch_skips_disabled_hosts_on_both_channels(server_conn, server_project):
    slug = server_project.slug  # 夹具返回 Project 对象
    host_dao.upsert_asset(all_scope(), server_conn, slug, "10.0.0.4", "应用服务器", "腾讯云", "")
    host_dao.set_enabled_many(all_scope(), server_conn, slug, ["10.0.0.4"], enabled=False)
    result = host_collect.dispatch_collection(
        all_scope(), server_conn, slug, ["10.0.0.4"], kind="manual", collector=lambda *a, **k: []
    )
    assert result.pending == []
    assert result.outcomes[0].error.startswith("已停用")
```

（文件顶部补 `from iims_server import agent_collect`、`host_collect`、`host_dao`、`all_scope` 的 import——按本文件既有风格。）

- [ ] **Step 2: 跑用例，确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_host_collect.py -q -k dispatch`
Expected: FAIL with `AttributeError: module 'iims_server.host_collect' has no attribute 'dispatch_collection'`

- [ ] **Step 3: 实现分流**

`iims_server/host_collect.py`：import 区加 `from . import agent_collect`；`__all__` 加 `"DispatchResult"`、`"dispatch_collection"`；文件末尾追加：

```python
@dataclass(frozen=True)
class DispatchResult:
    """一次分流的两个结果桶。

    ``outcomes`` 只装**同步**（SSH）结果与"已停用，跳过采集"；
    ``pending`` 装"已下发、等待主机上报"的 ip。两者**刻意不混**：
    把"已下发"伪装成"成功"会让页面上的成功率说谎，伪装成"失败"会让人去查根本不存在的问题。
    """

    outcomes: list[HostCollectOutcome]
    pending: list[str]


def dispatch_collection(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ips: Sequence[str],
    *,
    kind: str,
    now: datetime | None = None,
    master_key: bytes | None = None,
    collector: Callable[..., dict[str, list[MetricResult]]] | None = None,
    issue: Callable[..., list[str]] | None = None,
    **collector_kwargs: object,
) -> DispatchResult:
    """**全仓唯一**的"按采集方式分流"入口（手动 / 定时 / 巡检三个调用点都走它）。

    绝不把这段判断抄到调用点：三份 ``if method == 'agent'`` 必然漂移，
    症状是"某条路径把 agent 主机也塞进 SSH 采集"，于是那几台永远报连接失败。

    - ``ssh`` 拨 → :func:`collect_hosts`（原样；``COLLECTION_LOCK`` 仍由调用点持有）；
    - ``agent`` 拨 → :func:`agent_collect.issue_requests`（**只写待采槽，不碰 `host_metrics`**，
      所以不需要那把采集锁）；
    - 停用主机两边都不进（与既有"已停用，跳过采集"的 outcome 一字不差）；
    - 方式是 agent 但**没有令牌**的主机 → 一条明确说明的 outcome（不静默消失）。
    """
    requested = list(dict.fromkeys(ip.strip() for ip in ips if ip and ip.strip()))
    if not requested:
        scope.require(project_id)
        return DispatchResult(outcomes=[], pending=[])

    assets = {asset.ip: asset for asset in host_dao.list_assets(scope, conn, project_id)}
    ssh_ips: list[str] = []
    agent_ips: list[str] = []
    skipped: list[str] = []
    for ip in requested:
        asset = assets.get(ip)
        if asset is not None and not asset.enabled:
            skipped.append(ip)
        elif asset is not None and asset.collection_method == "agent":
            agent_ips.append(ip)
        else:
            ssh_ips.append(ip)

    outcomes: list[HostCollectOutcome] = [
        HostCollectOutcome(
            ip=ip,
            ok=False,
            metrics_saved=0,
            error="已停用，跳过采集（如需采集请先在列表页启用该主机）",
        )
        for ip in skipped
    ]
    if ssh_ips:
        outcomes.extend(
            (collector or collect_hosts)(
                scope, conn, project_id, ssh_ips, master_key=master_key, now=now, **collector_kwargs
            )
        )

    pending: list[str] = []
    if agent_ips:
        pending = (issue or agent_collect.issue_requests)(
            scope, conn, project_id, agent_ips, kind=kind, now=now
        )
        for ip in agent_ips:
            if ip in pending:
                continue
            outcomes.append(
                HostCollectOutcome(
                    ip=ip,
                    ok=False,
                    metrics_saved=0,
                    error="该主机是上报模式但还没有令牌：请在主机详情页生成上报令牌后再采集",
                )
            )
    return DispatchResult(outcomes=outcomes, pending=pending)
```

- [ ] **Step 4: 接三个调用点**

1）`iims_server/web/routes_monitoring.py` 的 `run_collect`（`:1596-1610`）：

```python
    try:
        # 与定时采集共用一把锁：两路同时写 `host_metrics` 会灌重复行（该表没有唯一索引）。
        # 手动路径**阻塞获取**——用户点了「立即采集」就该等到结果（上报模式的主机是异步的，
        # 由 dispatch 分流后写进 pending，页面上显示「待上报」）。
        with host_collect.COLLECTION_LOCK:
            result = host_collect.dispatch_collection(
                scope, conn, project_id, selected, kind="manual"
            )
    except host_collect.CredentialUnavailable as exc:
        return _collect_page(request, conn, scope, project, error=str(exc), selected=selected)

    outcomes = result.outcomes
    saved = sum(outcome.metrics_saved for outcome in outcomes)
    ok_hosts = sum(1 for outcome in outcomes if outcome.ok)
    audit_dao.record(
        conn,
        action="collect_host_metrics",
        user_id=user.id,
        object_type="host",
        object_id="",
        project_id=project_id,
        detail={
            "hosts": len(outcomes) + len(result.pending),
            "ok_hosts": ok_hosts,
            "metrics_saved": saved,
            "pending": len(result.pending),
        },
        ip=deps.client_ip(request),
    )
    return _collect_page(
        request, conn, scope, project, outcomes=outcomes, selected=selected
    )
```

2）同文件的 `collect_all_hosts_now`：把 `with host_collect.COLLECTION_LOCK:` 那段换成同一形状，然后把结尾的 303 改成带上待上报台数：

```python
    try:
        with host_collect.COLLECTION_LOCK:
            result = host_collect.dispatch_collection(scope, conn, project_id, ips, kind="manual")
    except host_collect.CredentialUnavailable as exc:
        return RedirectResponse(
            f"/projects/{project_id}/monitoring/collect?error={quote(str(exc))}",
            status_code=303,
        )

    outcomes = result.outcomes
    ok_hosts = sum(1 for outcome in outcomes if outcome.ok)
    saved = sum(outcome.metrics_saved for outcome in outcomes)
    audit_dao.record(
        conn,
        action="collect_host_metrics",
        user_id=user.id,
        object_type="batch_hosts",
        object_id="",
        project_id=project_id,
        detail={
            "hosts": len(outcomes) + len(result.pending),
            "ok_hosts": ok_hosts,
            "metrics_saved": saved,
            "pending": len(result.pending),
        },
        ip=deps.client_ip(request),
    )
    return RedirectResponse(
        f"/projects/{project_id}/monitoring/collect?error=&ok={ok_hosts}"
        f"&short={len(outcomes) - ok_hosts}&pending={len(result.pending)}",
        status_code=303,
    )
```

3）`iims_server/scheduler.py` 的 `_collect_one`：把 `collect(scope, conn, project_id, ips, master_key=master_key, now=now)` 改成：

```python
        result = collect(
            scope, conn, project_id, ips, master_key=master_key, now=now, kind="scheduled"
        )
```

并把后面的统计改成：

```python
    outcomes = result.outcomes
    ok = sum(1 for item in outcomes if item.ok)
    # 待上报**不计失败**：它是"已受理、等主机回话"，不是错误（设计 §6 的调用点表）
    failed = len(outcomes) - ok
    error = next((item.error for item in outcomes if not item.ok and item.error), "")
    if result.pending:
        note = f"{len(result.pending)} 台为上报模式，已下发采集请求（等待主机上报）"
        error = f"{error}；{note}" if error else note
    return ok, failed, error
```

同时把 `run_due` 里 `collector = collect or host_collect.collect_hosts`（`:155`）改成：

```python
    # 默认实现是**分流入口**（而不是 `collect_hosts`）：定时路径必须与手动路径走同一条分流，
    # 否则 agent 主机会被塞进 SSH 采集，永远报连接失败。
    collector = collect or host_collect.dispatch_collection
```

4）`iims_server/executor.py` 的 `collect_hosts_for_report`（`:484-518`）：签名里的类型提示改成新的返回类型，采集段改成：

```python
def collect_hosts_for_report(
    slug: str,
    conn: sqlite3.Connection,
    *,
    collect: "Callable[..., host_collect.DispatchResult] | None" = None,
) -> dict:
```

```python
    assets = host_dao.list_assets(internal_scope(), conn, slug, only_enabled=True)
    note = ""
    pending: list[str] = []
    if assets:
        dispatcher = collect or host_collect.dispatch_collection
        try:
            # SSH 部分与手动/定时采集共用同一把锁（`host_metrics` 没有唯一索引兜底）；
            # 上报模式的主机只是被下发一次请求（不写 `host_metrics`，所以不占锁）。
            with host_collect.COLLECTION_LOCK:
                result = dispatcher(
                    internal_scope(), conn, slug, [asset.ip for asset in assets], kind="manual"
                )
            pending = list(result.pending)
        except host_collect.CredentialUnavailable as exc:
            note = f"主机指标未采集：{exc}"
        except Exception as exc:  # noqa: BLE001 —— 主机采集绝不拖垮整轮巡检
            logger.exception("巡检期间的主机采集失败")
            note = f"主机指标未采集（采集过程出错）：{exc}"
    if pending:
        # 上报模式的主机这一轮**不可能**当场有数据：如实说明，而不是假装采过
        # （AGENTS.md §4 单向降级：整轮结论不受影响，报告里讲真话）
        note = f"{note}；" if note else ""
        note += (
            f"其中 {len(pending)} 台为上报模式，已下发采集请求（等待主机上报）："
            "本轮报告不含它们的最新数据"
        )
```

- [ ] **Step 5: 更新既有测试里注入的 fake（**必须做，否则这批用例会红**）**

分流入口的返回类型变了（`list[HostCollectOutcome]` → `DispatchResult`），所以**凡是注入
`collect=` 假实现**的既有用例都要跟着改。两处：

1. `tests/test_server_scheduler.py`：约 10 个 `def fake_collect(scope, conn, project_id, ips, **kwargs):`
   都返回 `list`。在文件顶部加一个助手，然后把每个 `return [...]` 包一层：

```python
#: 分流入口（`host_collect.dispatch_collection`）的返回类型。**定时路径也走同一条分流**，
#: 所以注入的假实现必须回 `DispatchResult`——返回裸 list 会在 `result.pending` 上炸。
def _dispatched(outcomes):
    return host_collect.DispatchResult(outcomes=list(outcomes), pending=[])
```

```python
    def fake_collect(scope, conn, project_id, ips, **kwargs):
        called.append(project_id)
        return _dispatched([_FakeOutcome(ips[0], True)])
```

2. `tests/test_server_report_merge.py:1130`：

```python
    hosts = collect_hosts_for_report(
        project.slug, conn, collect=lambda *a, **k: host_collect.DispatchResult([], [])
    )
```

顺带补一条**新**用例，钉住"待上报不是失败"：

```python
def test_run_due_does_not_count_pending_agent_hosts_as_failures(scheduled_db):
    """上报模式的主机被下发请求 ⇒ 不计失败，但错误说明里必须**说清楚**。"""
    slug = _world(scheduled_db, enabled=True, time="02:00")

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        return host_collect.DispatchResult(outcomes=[], pending=list(ips))

    results = scheduler.run_due(_now(2, 0), collect=fake_collect)
    run = next(r for r in results if r.project_id == slug)
    assert (run.ok, run.failed) == (0, 0)
    assert "已下发采集请求" in run.error
```

- [ ] **Step 6: 跑用例，确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_host_collect.py tests/test_server_inspection.py tests/test_server_scheduler.py tests/test_server_report_merge.py -q`
Expected: PASS

- [ ] **Step 7: 提交**

```bash
git add iims_server/host_collect.py iims_server/scheduler.py iims_server/executor.py iims_server/web/routes_monitoring.py tests/
git commit -m "feat(agent): 唯一分流点 dispatch_collection + 手动/定时/巡检三个调用点接线"
```

---

### Task 11: 页面 —— 采集方式（列表页 + 编辑页）

**Files:**
- Modify: `iims_server/web/routes_monitoring.py`（`_list_page`、`_form_page`、`create_host`、`update_host`、新增 `_validated_collection_method`）
- Modify: `iims_server/web/templates/project_monitoring.html`、`iims_server/web/templates/host_form.html`
- Test: `tests/test_server_web_monitoring.py`（追加）

- [ ] **Step 1: 写失败的用例**

追加到 `tests/test_server_web_monitoring.py`：

```python
def test_list_page_shows_collection_method(server_client, server_admin, world, login):
    _login(server_client, login)
    conn = db.connect(paths.db_file())
    agent_collect.generate_token(all_scope(), conn, world["slug"], _IP)
    conn.close()
    page = server_client.get(f"/projects/{world['slug']}/monitoring")
    assert page.status_code == 200
    assert "上报" in page.text and "SSH" in page.text


def test_host_form_can_switch_collection_method(server_client, server_admin, world, login):
    _login(server_client, login)
    slug = world["slug"]
    edit = server_client.get(f"/projects/{slug}/monitoring/hosts/{_IP}/edit")
    assert 'name="collection_method"' in edit.text

    response = server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/edit",
        data={
            "type": "应用服务器", "environment": "腾讯云", "notes": "",
            "collection_method": "agent", "csrf_token": _csrf(server_client, slug),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, slug, _IP).collection_method == "agent"
    conn.close()


def test_host_form_rejects_an_unknown_collection_method(server_client, server_admin, world, login):
    _login(server_client, login)
    slug = world["slug"]
    response = server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/edit",
        data={
            "type": "应用服务器", "environment": "腾讯云", "notes": "",
            "collection_method": "telepathy", "csrf_token": _csrf(server_client, slug),
        },
    )
    assert response.status_code == 200  # 校验失败原地重渲染
    assert "采集方式" in response.text
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, slug, _IP).collection_method == "ssh"
    conn.close()
```

（**测试文件** `tests/test_server_web_monitoring.py` 顶部补 `from iims_server import agent_collect`、
`from iims_server.dao import host_agent as agent_dao`、`from iims_server.dao.scope import all_scope`。）

- [ ] **Step 2: 跑用例，确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q -k collection_method`
Expected: FAIL

- [ ] **Step 3: 实现路由与模板**

`iims_server/web/routes_monitoring.py`：import 区补两个（本任务与 Task 12 都要用），
然后加常量与校验函数：

```python
from .. import agent_collect, host_collect, host_csv, rbac, secretstore
from ..dao import host_agent as agent_dao
```

```python
#: 采集方式的闭集（值是落库值；中文标签给模板）。非法值一律**拒绝保存**并原地重渲染——
#: 猜成 ssh 会让用户以为"切到上报了"却什么都没发生（与 `_BATCH_ACTIONS` 同样的口径）。
COLLECTION_METHODS = {"ssh": "SSH（服务端主动采集）", "agent": "上报（主机侧 agent）"}


def _validated_collection_method(value: str, current: str) -> str:
    """表单来的采集方式 → 落库值；空串 = 不改（与 `upsert_asset(collection_method=None)` 对齐）。"""
    value = (value or "").strip()
    if not value:
        return current
    if value not in COLLECTION_METHODS:
        raise ValueError("采集方式不合法（只支持 SSH / 上报）")
    return value
```

`_form_page`：`values` 里加 `"collection_method": (raw or {}).get("collection_method", record.collection_method if record is not None else "ssh")`，`render(...)` 里加 `collection_methods=COLLECTION_METHODS`。

`update_host`：函数签名加 `collection_method: str = Form("")`，校验段改成：

```python
    fields, error = _validated_host_fields(record.ip, type, environment, notes)
    if not error:
        try:
            method = _validated_collection_method(collection_method, record.collection_method)
        except ValueError as exc:
            error = str(exc)
    if error:
        return _form_page(
            request,
            project,
            mode="edit",
            record=record,
            raw={
                "ip": record.ip, "type": type, "environment": environment, "notes": notes,
                "collection_method": collection_method or record.collection_method,
            },
            error=error,
        )
    assert fields is not None

    host_dao.upsert_asset(
        scope, conn, project_id, record.ip, fields["type"], fields["environment"], fields["notes"],
        collection_method=method,
    )
```

审计 `detail` 里加 `"collection_method": method`。

`_form_page` 的模板里（`host_form.html`）在「备注」之后、`<div class="actions">` 之前插入：

```html
    <label class="field"><span>采集方式</span>
      <select name="collection_method">
        {% for value, label in collection_methods.items() %}
        <option value="{{ value }}" {% if values.collection_method == value %}selected{% endif %}>{{ label }}</option>
        {% endfor %}
      </select>
    </label>
    {% if values.collection_method == 'agent' %}
    <p class="muted">上报模式：这台主机由主机侧 agent 主动心跳上报，服务端不再 SSH 连接它。
      切回 SSH 后，已生成的上报令牌会**保留**（切回来不必重装 agent），只是不再下发采集请求。</p>
    {% endif %}
```

`_list_page`：在 `override_ips = ...` 之后取一次上报状态映射（**一次查询**，不要逐行再查），
并在 `rows.append({...})` 里补两个键：

```python
    agents = {state.ip: state for state in agent_dao.list_agents(scope, conn, project.slug)}
    ...
        rows.append(
            {
                "ip": asset.ip,
                "type": asset.type,
                "environment": asset.environment,
                "notes": asset.notes,
                "updated_at": asset.updated_at,
                "enabled": asset.enabled,
                "has_override": asset.ip in override_ips,
                "status": status,
                "collection_method": asset.collection_method,
                # 键集必须恒定（缺键在 Jinja 里只静默渲染成空串）：没生成过令牌的主机
                # 也走同一个形状，只是 `configured=False`。
                "agent": _agent_row_view(agents.get(asset.ip)),
            }
        )
```

新增一个把 `AgentState | None` 翻成模板视图的纯函数（与 `_credential_view` 同款，放 `_list_page` 上方）：

```python
def _agent_row_view(state) -> dict[str, Any]:
    """列表页一行上的「上报状态」视图；``None`` = 这台主机还没生成过令牌。"""
    if state is None or not state.token_hash:
        return {
            "configured": False, "pending": False, "last_report": "", "stale": False,
        }
    return {
        "configured": True,
        "pending": state.pending,
        "last_report": state.last_report_at,
        "stale": agent_collect.is_stale(state),
    }
```

（`_agent_view` 那份给详情页用的完整视图在 Task 12 里加；两者的 `configured` 判据都必须是
"哈希非空"，**不要**用"行是否存在"——一行可能被吊销成空哈希。）

`project_monitoring.html`：主机表格加一列「采集方式 / 上报状态」（放在「环境」之后）：

```html
      <th>采集方式</th>
...
      <td>
        {% if host.collection_method == 'agent' %}
          <span class="badge">上报</span>
          {% if host.agent.pending %}<span class="warn-text">待上报</span>
          {% elif not host.agent.last_report %}<span class="muted">从未上报</span>
          {% elif host.agent.stale %}<span class="warn-text">已逾期未上报</span>
          {% else %}<span class="muted">{{ host.agent.last_report | format_datetime }}</span>{% endif %}
        {% else %}
          <span class="muted">SSH</span>
        {% endif %}
      </td>
```

（列名与列数必须与表头一致——模板里那张表的 `<thead>`/`<tbody>` 一起改，`<td>` 数量要对齐。）

- [ ] **Step 4: 跑用例，确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py tests/test_server_projects_isolation.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add iims_server/web/routes_monitoring.py iims_server/web/templates/ tests/test_server_web_monitoring.py
git commit -m "feat(web): 主机列表与编辑页支持采集方式（SSH / 上报）"
```

---

### Task 12: 页面 —— 详情页令牌卡片（生成 / 一次性显示 / 吊销）

**Files:**
- Modify: `iims_server/web/routes_monitoring.py`（新增 `_agent_view`、两条 POST 路由；`_host_detail_response` 补上下文）
- Modify: `iims_server/dao/audit.py`（两个新动作 + 中文标签）
- Modify: `iims_server/web/templates/host_detail.html`
- Modify: `tests/test_server_projects_isolation.py:558-587`（写路由清单）
- Test: `tests/test_server_web_monitoring.py`（追加）

- [ ] **Step 1: 写失败的用例**

追加到 `tests/test_server_web_monitoring.py`：

```python
def test_generate_token_shows_the_command_once_and_stores_only_the_hash(
    server_client, server_admin, world, login
):
    _login(server_client, login)
    slug = world["slug"]
    response = server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/agent-token",
        data={"action": "generate", "csrf_token": _csrf(server_client, slug)},
    )
    assert response.status_code == 200
    assert "/api/agent/install.sh" in response.text
    conn = db.connect(paths.db_file())
    state = agent_dao.get_agent(all_scope(), conn, slug, _IP)
    conn.close()
    assert state.token_hash and len(state.token_hash) == 64
    assert state.token_hash not in response.text  # 页面显示的是明文，不是哈希

    # 再 GET 一次详情页：**明文不可再见**（只显示"已生成"）
    again = server_client.get(f"/projects/{slug}/monitoring/hosts/{_IP}")
    assert "/api/agent/install.sh" not in again.text
    assert "已生成" in again.text
    # 生成令牌同时把采集方式切到 agent（避免"装了 agent 却还在走 SSH"）
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, slug, _IP).collection_method == "agent"
    conn.close()


def test_revoke_token_invalidates_and_returns_to_ssh(server_client, server_admin, world, login):
    _login(server_client, login)
    slug = world["slug"]
    server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/agent-token",
        data={"action": "generate", "csrf_token": _csrf(server_client, slug)},
    )
    response = server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/agent-token",
        data={"action": "revoke", "csrf_token": _csrf(server_client, slug)},
    )
    assert response.status_code == 200
    conn = db.connect(paths.db_file())
    assert agent_dao.get_agent(all_scope(), conn, slug, _IP).token_hash == ""
    assert host_dao.get_asset(all_scope(), conn, slug, _IP).collection_method == "ssh"
    conn.close()


def test_agent_token_actions_are_audited_without_the_secret(
    server_client, server_admin, world, login
):
    _login(server_client, login)
    slug = world["slug"]
    server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/agent-token",
        data={"action": "generate", "csrf_token": _csrf(server_client, slug)},
    )
    conn = db.connect(paths.db_file())
    row = conn.execute(
        "SELECT action, detail FROM audit_log WHERE action = 'generate_host_agent_token'"
    ).fetchone()
    conn.close()
    assert row is not None
    assert "iims_agent_" not in (row["detail"] or "")  # 审计里绝不放令牌明文
```

- [ ] **Step 2: 跑用例，确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q -k agent_token`
Expected: FAIL（404）

- [ ] **Step 3: 实现**

`iims_server/dao/audit.py` 的 `ACTION_LABELS` 里加两行（放在主机那组之后）：

```python
    "generate_host_agent_token": "生成主机上报令牌",
    "revoke_host_agent_token": "吊销主机上报令牌",
```

`iims_server/web/routes_monitoring.py`：

```python
#: 令牌卡片的动作闭集（一个 POST 的两个 submit 按钮）。
_AGENT_TOKEN_ACTIONS = {"generate", "revoke"}


def _agent_view(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> dict[str, Any]:
    """令牌卡片的三态视图（**绝不含明文令牌**：它只存在于"刚生成"的那一次响应里）。"""
    state = agent_dao.get_agent(scope, conn, project_id, ip)
    if state is None or not state.token_hash:
        return {
            "configured": False, "created_at": "", "used_at": "", "version": "",
            "last_heartbeat": "", "last_report": "", "last_error": "", "pending": False,
            "stale": False,
        }
    return {
        "configured": True,
        "created_at": state.token_created_at,
        "used_at": state.token_used_at,
        "version": state.agent_version,
        "last_heartbeat": state.last_heartbeat_at,
        "last_report": state.last_report_at,
        "last_error": state.last_error,
        "pending": state.pending,
        "stale": agent_collect.is_stale(state),
    }
```

`_host_detail_response` 的 `render(...)` 里加两个键：

```python
        agent=_agent_view(scope, conn, project.slug, asset.ip),
        agent_command=agent_command,
```

（`_host_detail_response` 签名加 `agent_command: str = ""`；`install_command` 由调用方算好传进来，
**不在渲染函数里拼**——它是"刚生成"那一次才有的东西。）

两条新路由（放在 `save_host_credential` 之后，保持"同资源相邻"的阅读顺序）：

```python
@router.post(
    "/projects/{project_id}/monitoring/hosts/{ip}/agent-token", dependencies=_REQUIRE_EDIT
)
def manage_agent_token(
    request: Request,
    project_id: str,
    ip: str,
    action: str = Form("generate"),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """生成 / 吊销本机的上报令牌（``EDIT_PROJECT``）。

    ``generate``：**当场 200 渲染**详情页并把一行安装命令显示出来（**不 303**——重定向会丢明文；
    令牌在服务端只留 sha256，没有任何"再取出来"的路径）。刷新结果页会**重新提交**并生成**新**
    令牌、作废旧令牌，按钮文案已提示这一点。

    ``revoke``：删哈希并把采集方式切回 ssh（同一事务，见 DAO）。

    审计只记结构事实与动作：**绝不记令牌明文**。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    asset = host_dao.get_asset(scope, conn, project_id, ip)
    if asset is None:
        return _not_found(request)
    if action not in _AGENT_TOKEN_ACTIONS:
        return _host_detail_response(
            request, conn, scope, project, asset, error="未知的令牌操作（只支持生成 / 吊销）"
        )

    if action == "revoke":
        removed = agent_collect.revoke_token(scope, conn, project_id, ip)
        audit_dao.record(
            conn,
            action="revoke_host_agent_token",
            user_id=user.id,
            object_type="host_agent",
            object_id=ip,
            project_id=project_id,
            detail={"ip": ip, "removed": removed},
            ip=deps.client_ip(request),
        )
        return _redirect(f"{_monitoring_of(project_id)}/hosts/{quote(ip)}")

    issued = agent_collect.generate_token(scope, conn, project_id, ip)
    audit_dao.record(
        conn,
        action="generate_host_agent_token",
        user_id=user.id,
        object_type="host_agent",
        object_id=ip,
        project_id=project_id,
        # 只记"这台机器生成过令牌"这个事实；明文与哈希都不放
        detail={"ip": ip},
        ip=deps.client_ip(request),
    )
    base = _server_base_url(request)
    command = (
        f"curl -fsSL {base}/api/agent/install.sh"
        f" -H 'Authorization: Bearer {issued.token}' | sudo sh"
    )
    return _host_detail_response(
        request, conn, scope, project, asset, agent_command=command
    )
```

`_server_base_url` 复用 `routes_agent._server_base_url`（避免两份"对外地址"口径）：

```python
from .routes_agent import _server_base_url
```

`host_detail.html`：在「SSH 凭据」卡片之后插入令牌卡片：

```html
<section class="card">
  <h2>主机上报（Agent）</h2>
  {% if agent.configured %}
  <p>令牌：<span class="ok-text">已生成</span>
    · 生成于 {{ agent.created_at | format_datetime }}
    · 最近使用 {{ agent.used_at | format_datetime }}
    {% if agent.version %}· agent 版本 <span class="mono">{{ agent.version }}</span>{% endif %}</p>
  <p class="muted">最近心跳 {{ agent.last_heartbeat | format_datetime }}
    · 最近上报 {% if agent.last_report %}{{ agent.last_report | format_datetime }}{% else %}从未{% endif %}
    {% if agent.stale %}<span class="warn-text">（已逾期未上报）</span>{% endif %}</p>
  {% if agent.pending %}<p class="warn-text">已下发采集请求，等待主机上报（最迟 1 分钟）。</p>{% endif %}
  {% if agent.last_error %}<div class="alert error">最近一次上报有问题：{{ agent.last_error }}</div>{% endif %}
  {% else %}
  <p class="muted">这台主机还没有上报令牌：生成后把安装命令拿到主机上执行，
    该主机就会改成「上报」模式（服务端不再 SSH 连接它）。</p>
  {% endif %}

  {% if agent_command %}
  <div class="alert">
    <p><strong>请立刻复制这行命令到主机上执行</strong>（刷新后不再显示；忘了就点「重新生成」）：</p>
    <pre class="mono">{{ agent_command }}</pre>
  </div>
  {% endif %}

  {% if can_edit %}
  <form method="post" action="/projects/{{ project.slug }}/monitoring/hosts/{{ asset.ip }}/agent-token"
        class="form">
    <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
    {% if agent.configured %}
    <button type="submit" name="action" value="generate" class="btn">重新生成（会作废旧令牌）</button>
    <button type="submit" name="action" value="revoke" class="btn">吊销令牌并切回 SSH</button>
    {% else %}
    <button type="submit" name="action" value="generate" class="btn primary">生成上报令牌</button>
    {% endif %}
  </form>
  {% endif %}
</section>
```

- [ ] **Step 4: 补写路由清单与审计标签用例**

`tests/test_server_projects_isolation.py` 的 `_EXPECTED_WRITE_PATHS` 里，在主机监控那组之后加：

```python
        # 主机上报（agent）：生成 / 吊销令牌是**同一条**路由的两个 action。
        "/projects/{project_id}/monitoring/hosts/{ip}/agent-token",
```

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py tests/test_server_projects_isolation.py tests/test_server_audit_labels.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add iims_server/web/ iims_server/dao/audit.py tests/
git commit -m "feat(web): 主机详情页令牌卡片（生成即切模式、明文只显示一次、吊销回 SSH）"
```

---

### Task 13: 页面 —— 采集页「待上报」与项目页摘要

**Files:**
- Modify: `iims_server/web/routes_monitoring.py`（`_collect_page`、`collect_page`）
- Modify: `iims_server/web/templates/host_collect.html`、`project_detail.html`
- Modify: `iims_server/web/routes_projects.py`（项目页上下文加 `pending_hosts`）
- Test: `tests/test_server_web_monitoring.py`（追加）

- [ ] **Step 1: 写失败的用例**

```python
def test_collect_page_shows_pending_hosts_and_auto_refreshes(
    server_client, server_admin, world, login
):
    _login(server_client, login)
    slug = world["slug"]
    conn = db.connect(paths.db_file())
    agent_collect.generate_token(all_scope(), conn, slug, _IP)
    agent_collect.issue_requests(all_scope(), conn, slug, [_IP], kind="manual")
    conn.close()

    page = server_client.get(f"/projects/{slug}/monitoring/collect")
    assert page.status_code == 200
    assert "待上报" in page.text
    assert 'http-equiv="refresh"' in page.text  # 有待上报 ⇒ 自动刷新

    # 没有待上报时不刷新（否则每次打开页面都自己跳一下）
    conn = db.connect(paths.db_file())
    agent_dao.finish_report(
        all_scope(), conn, slug, _IP,
        request_id=agent_dao.get_agent(all_scope(), conn, slug, _IP).request_id,
        metrics=[("cpu_cores", 1.0, None)], error="",
    )
    conn.close()
    page = server_client.get(f"/projects/{slug}/monitoring/collect")
    assert 'http-equiv="refresh"' not in page.text


def test_project_page_counts_pending_agent_hosts(server_client, server_admin, world, login):
    _login(server_client, login)
    slug = world["slug"]
    conn = db.connect(paths.db_file())
    agent_collect.generate_token(all_scope(), conn, slug, _IP)
    agent_collect.issue_requests(all_scope(), conn, slug, [_IP], kind="manual")
    conn.close()
    page = server_client.get(f"/projects/{slug}")
    assert page.status_code == 200
    assert "待上报 1 台" in page.text
```

- [ ] **Step 2: 跑用例，确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q -k "pending or auto_refresh"`
Expected: FAIL

- [ ] **Step 3: 实现**

`_collect_page`：加 `pending` 上下文：

```python
    pending = [
        {
            "ip": state.ip,
            "kind": "手动" if state.request_kind == "manual" else "定时",
            "requested_at": state.request_at,
            "expires_at": state.request_expires_at,
        }
        for state in agent_dao.list_pending(scope, conn, project.slug)
    ]
```
`render(...)` 里加 `pending=pending`。

`collect_page`：加查询参数 `pending: str = ""`（collect-all 的 303 会带 `&pending=N`），
在 `message` 里拼一句：

```python
    if pending.isdigit() and int(pending) > 0:
        message = (
            f"已向 {int(pending)} 台上报模式的主机下发采集请求："
            "它们会在下一次心跳（最迟 1 分钟）后上报，本页会自动刷新。"
        )
```

`host_collect.html`：在「本轮结果」卡片之后插入：

```html
{% if pending %}
<section class="card">
  <h2>待上报（{{ pending | length }} 台）</h2>
  <p class="muted">这些主机是「上报」模式：服务端已下发采集请求，等主机下一次心跳（最迟 1 分钟）
    把数据送回来。本页每 15 秒自动刷新。</p>
  <table class="table">
    <thead><tr><th>IP</th><th>来源</th><th>下发时间</th><th>最迟响应</th></tr></thead>
    <tbody>
      {% for item in pending %}
      <tr>
        <td class="mono">{{ item.ip }}</td>
        <td>{{ item.kind }}</td>
        <td>{{ item.requested_at | format_datetime }}</td>
        <td>{{ item.expires_at | format_datetime }}</td>
      </tr>
      {% endfor %}
    </tbody>
  </table>
</section>
{% endif %}
```

**自动刷新**：`base.html` 的 `<head>` 现在只有 `{% block title %}`，没有可插入 `<meta>` 的块，
所以先在 `iims_server/web/templates/base.html` 的 `</head>` 之前加一个空块：

```html
  {% block head_extra %}{% endblock %}
</head>
```

然后 `host_collect.html` 的第一行（`{% extends %}` 之后）写：

```html
{% block head_extra %}{% if pending %}<meta http-equiv="refresh" content="15">{% endif %}{% endblock %}
```

（无 JS，与仓库风格一致；`pending` 为空时不渲染 ⇒ 平时打开采集页不会自己跳。）

`routes_projects.py`：import 区加 `from ..dao import host_agent as agent_dao`，并在项目详情页的
`render(...)` 上下文里、`hosts=len(host_dao.list_assets(scope, conn, project.slug)),` 之后加：

```python
        # 上报模式主机里"已下发、等主机回话"的台数（页面摘要上说出来，免得看成没采）
        pending_hosts=len(agent_dao.list_pending(scope, conn, project.slug)),
```

`project_detail.html` 的「主机巡检」卡片是**宏**渲染的（`_run_status_macro.html::host_card`，
全仓只有这一个调用点），所以两处一起改：

1. 宏签名加一个带默认值的参数（默认 0 ⇒ 其它渲染路径行为不变），并在 `</section>` 之前插入一行：

```html
{% macro host_card(detail_href, summary, run, can_collect, csrf_token, pending=0) %}
```

```html
  {% if pending %}
  <p class="warn-text">待上报 {{ pending }} 台：已下发采集请求，等主机下一次心跳（最迟 1 分钟）送回来。</p>
  {% endif %}
</section>
```

2. `project_detail.html` 的调用点补上实参：

```html
{{ host_card('/projects/' ~ project.slug ~ '/monitoring/collect',
             host_summary, host_run, can_collect_hosts, csrf_token, pending_hosts) }}
```

- [ ] **Step 4: 跑用例，确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py tests/test_server_web_projects.py -q`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add iims_server/web/ tests/test_server_web_monitoring.py
git commit -m "feat(web): 采集页待上报列表与自动刷新、项目页待上报台数"
```

---

### Task 14: 文档同步 + 冒烟 + 全量验证

**Files:**
- Modify: `docs/dev/architecture.md`、`docs/dev/server-ops.md`、`docs/dev/pitfalls.md`、`AGENTS.md`
- Modify: `scripts/smoke_server.py`
- Modify: `docs/superpowers/specs/2026-09-25-host-agent-push-collection-design.md`（把实现期改名的地方对齐）

- [ ] **Step 1: 冒烟往返**

在 `scripts/smoke_server.py` 的主机监控段之后追加一段（**真 HTTP，不连真主机**；令牌从页面生成）。
文件顶部 import 区补三处：`from iims_server import agent_collect, agent_protocol`、
`from iims_server.dao.scope import all_scope`（若已有则跳过）。

```python
    # ---------- 主机上报通道（agent）：生成令牌 → 心跳 → 上报 → 页面可见 ----------
    # 全程走真 HTTP，一台上报主机都不需要（AGENTS.md §2 第 2 条：不连真主机/真 SSH）。
    conn = _connect()
    try:
        token = agent_collect.generate_token(all_scope(), conn, slug, host_ip).token
        agent_collect.issue_requests(all_scope(), conn, slug, [host_ip], kind="manual")
    finally:
        conn.close()
    hb = client.post(
        f"{base}/api/agent/heartbeat",
        content=f"agent_version\t1\nhostname\t{agent_protocol.b64_encode(b'smoke')}\n",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert hb.status_code == 200 and "COLLECT\tyes" in hb.text, hb.text
    request_id = next(
        line.split("\t")[1] for line in hb.text.splitlines() if line.startswith("REQUEST_ID\t")
    )
    body = f"REQUEST_ID\t{request_id}\nAGENT_VERSION\t1\n" + "".join(
        f"RESULT\t{spec.name}\t0\t{agent_protocol.b64_encode(b'1')}\t\n"
        for spec in agent_collect.COLLECTION_COMMANDS
    )
    rep = client.post(
        f"{base}/api/agent/metrics", content=body, headers={"Authorization": f"Bearer {token}"}
    )
    assert rep.status_code == 200 and "SAVED\t14" in rep.text, rep.text
    print("[smoke] 主机上报通道：心跳 → 上报 → 落库 14 个指标 ✓")
```

- [ ] **Step 2: 文档同步（逐条照写）**

1. `docs/dev/architecture.md`：模块清单加 `agent_protocol.py` / `agent_collect.py` / `dao/host_agent.py` / `web/routes_agent.py` / `agent_scripts/`；路由表加 3 条 `/api/agent/*` 与 2 条令牌写路由；加三句铁律：**"按采集方式分流只在 `host_collect.dispatch_collection` 一处"**、**"`/api/agent/*` 是唯一不调 `check_csrf` 的写路由（它没有 cookie 会话）"**、**"`COLLECTION_COMMANDS` 是指标清单的唯一权威，`parse_metric_output` 是输出解析的唯一权威（两条通道共用，谁都不许另写一份 float / 空输出判定）"**。第 105 行那句"`collector/ssh_collector.py` … `COLLECTION_COMMANDS` 是**指标清单的唯一权威**"要一起补上后半句——函数住在叫 *ssh* 的模块里，后人先读到的就是这一行。
2. `docs/dev/server-ops.md`：新增「主机上报（agent）」小节 —— 安装（一行命令）/ 自检成功与失败的输出 / 卸载（`iims-agent.sh --uninstall`）/ 令牌轮换（重新生成即作废旧令牌）/ 文件位置（`/etc/iims-agent/agent.conf` 0600、`/usr/local/bin/iims-agent.sh`、timer 或 `/etc/cron.d/iims-agent`）/ 日志（`journalctl -t iims-agent` 或 `/var/log/messages`）/ 自签证书用 `IIMS_CACERT=` 写进配置（**不要** `-k`）/ nginx 需允许 ≥1 MiB 请求体 / **shell history 暴露面**与"用 `read -s` 交互粘贴"的替代做法。
3. `docs/dev/pitfalls.md`：四条新坑 —— ① `base64` 默认 76 列折行，主机侧必须 `tr -d '\n'`；② 令牌一旦 `export` 就会被被采集的命令看到（`sed` 读成非导出变量）；③ 令牌明文只在生成那一次出现，刷新结果页会**重新生成并作废旧令牌**；④ `host_metrics` **没有唯一索引**，幂等只能靠 `request_id` 一次性消费（`finish_report` 的条件 UPDATE 是承重的）。
4. `AGENTS.md` §3 模块清单补一句（`agent_collect.py` / `agent_protocol.py` / `routes_agent.py` / `agent_scripts/`），§4 补一段：**两种采集方式（SSH 默认 / agent 上报）**、分流唯一入口、令牌只存 sha256、`/api/agent/*` 不认 cookie、上报数据同表同形状，并点名 **`parse_metric_output` 是两条通道共用的唯一解析口径**（不要只写"同表同形状"）。
5. 设计文档（`docs/superpowers/specs/2026-09-25-host-agent-push-collection-design.md`）**逐条对齐实现期的改名**：
   - §6.4/§10：`iims_server/agent/` → **`iims_server/agent_scripts/`**（避免与 `agent_collect.py` 混淆）；
   - §6/§10：补一行 **`iims_server/agent_protocol.py`**（线协议编解码，纯函数）；
   - §6.5：`require_host_agent` 的返回类型写明是 **`deps.HostAgentAuth`**（`scope` + `project_id` + `ip`，**不含令牌明文**）；
   - §6.2：`clear_token` 补上"**同时把 `collection_method` 置回 `ssh`**"（同一事务），并说明 `find_by_token_hash` 是唯一没有 scope 参数的函数；
   - §5.2：删掉"curl 无则 wget"——**只依赖 curl**（wget 的 `--header` 只能进 argv，会破坏"令牌不进 argv"）；
   - §4.1/§4.2：补上编码函数名（`encode_plan` / `encode_no_collect` / `encode_report_ack`）与 `ReportRejected(status)` 的状态码映射。

- [ ] **Step 3: 全量离线校验**

Run: `.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py`
Expected: 全绿（无 `failed`）

再跑一次桌面端 venv，确认没有把 Qt 边界踩坏：

Run: `.venv/bin/python -m pytest -q`
Expected: 全绿

- [ ] **Step 4: Qt import 自检（AGENTS.md §2 第 1 条）**

Run: `grep -rnE "^\s*(import\s+([A-Za-z0-9_.]+,\s*)*(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+iims\s+import\s+(\(|(ui|main)\b))" iims/core/ iims_server/ --include=*.py`
Expected: 空输出

- [ ] **Step 5: 服务端冒烟**

Run: `.venv311/bin/python scripts/smoke_server.py`
Expected: 末行包含 `[smoke] 主机上报通道：心跳 → 上报 → 落库 14 个指标 ✓`

- [ ] **Step 6: 提交**

```bash
git add docs/ AGENTS.md scripts/smoke_server.py
git commit -m "docs(agent): 主机上报通道的运维/架构/坑位同步 + 冒烟往返"
```

---

## 出口判据（做完这一条才算完成）

1. `.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py` 全绿；
2. `.venv311/bin/python scripts/smoke_server.py` 打印上报通道那行 ✓；
3. 在页面上走通一次真流程：新增主机 → 生成令牌 → 把 `curl … | sudo sh` 拷到一台 Linux 主机执行 → 主机详情页出现「最近心跳」→ 点「立即采集」→ 采集页出现「待上报」→ 15 秒内自动刷新出 14 个指标；
4. 把该主机切回 SSH、再点「立即采集」：它回到同步采集路径（不再显示待上报）；
5. `git log` 里每个任务一条提交，全部在 `develop` 上。
