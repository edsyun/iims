# 服务端 HTTP + DB 巡检执行器（项目页「立即巡检」）设计

- 日期：2026-09-18
- 状态：规格待评审
- 范围：v1.0 服务端主线缺失的 **S3 巡检执行器**——把 HTTP 巡检与数据库巡检的执行搬到服务端
  `iims_server/executor.py`，并在项目详情页加「HTTP 立即巡检 / 数据库立即巡检」两个按钮；
  桌面端不动（v1.0 起冻结，AGENTS.md §2 C7）；主机 OS 指标的采集已走 `host_collect.py` 与
  `scheduler.py`，与本设计**互不影响**（两把独立的进程内锁）。

---

## 1. 现状（都是实测/读码确认过的）

| 事实 | 证据 |
| --- | --- |
| `iims_server/executor.py` 与 `notify.py` 尚未创建；HTTP/DB 巡检在服务端**没有**执行链路 | AGENTS.md §3：`executor.py` / `notify.py` 仍未创建 |
| 服务端 RBAC 已留出 `RUN_INSPECTION` 能力，落到 `project_admin` / `operator` | `iims_server/rbac.py` 枚举与 `ROLE_CAPABILITIES` |
| `core.engine.run_inspection` / `core.db_engine.run_db_inspection` 已是同步 + 协作式停止 + 进度回调，**直接复用** | `iims/core/engine.py` + `iims/core/db_engine.py`，共用 `core/inspection_runner.py` |
| 桌面端「一键巡检」链式执行 HTTP → DB → 落盘合并报告 | `iims/ui/main_window.py`（仅 v1.0 冻结前的存量路径） |
| 报告落盘工具已就位：`iims/core/report.py` 的 `write_report()` + `report_filename()` | `iims/core/report.py` |
| `internal_scope()` 只许 `executor` / `scheduler` 引用（白名单**已预留**） | `iims_server/dao/scope.py` + `INTERNAL_ALLOWED` 守卫 |
| `INTERNAL` 行级 scope 单写者：`internal_scope()` 读 / `dao.*` 写；新增模块**必须**走同样套路 | `iims_server/scheduler.py`（同款） |
| `host_collect.COLLECTION_LOCK` 是 SSH 采集专用锁；本设计**不复用**它，新加 `INSPECTION_LOCK` | `iims_server/host_collect.py` |
| 单 worker 是硬约束（uvicorn 拒绝 `--workers != 1`） | `iims_server/cli.py::_cmd_serve` |
| 检查项以 SQLite 表为唯一权威：`http_target` / `db_instance` 都不再有运行时 json | AGENTS.md §3 + `dao/targets.py` / `dao/instances.py` |
| `audit.log()` 已就位 + `ACTION_LABELS` 收录了「立即采集」同款位置 | `iims_server/dao/audit.py` |
| `routes_targets.py` / `routes_instances.py` 已分别提供项目下 HTTP 检查项与数据库实例的列表入口；DAO `list_for_project(scope, conn, project_id)` 是 scope-first 函数（已带 `enabled=1` 过滤） | `iims_server/dao/targets.py` + `dao/instances.py` |

---

## 2. 决策记录（用户已逐条拍板）

| # | 议题 | 结论 |
| --- | --- | --- |
| D1 | 主战场 | **服务端 Web**（`iims_server`） |
| D2 | 手动巡检入口 | **项目页两个按钮**：「HTTP 立即巡检」「数据库立即巡检」（分开展示，逻辑同源） |
| D3 | 跳页/原地 | **跳转到「轮次详情」页**看进度（与 SSH 「立即采集」体验一致） |
| D4 | 并发策略 | **全局并发 1 + 重入跳过 + 停止不落盘**（v1.0 §2 D12/D13/D20） |
| D5 | 审计 | 手动「启动」与「停止」**两个动作都记**（定时启动不记，与现有主机调度一致） |
| D6 | 报告承载 | 落盘 `reports/<slug>/<项目名>_<当地日>.html` + 轮次详情页给摘要 + 报告链接 |
| D7 | 与桌面端 | 桌面端 v1.0 起冻结，**本设计不涉及**桌面端代码 |
| D8 | 检查项子集 | 不做勾选子集（YAGNI）：本次只支持"项目下全部 enabled" |
| D9 | 历史轮次展示 | 项目页摘要行只展示**最近一次 `ok` / `fail` 轮次**；详情列表在本期不做（YAGNI） |
| D10 | 与主机调度的关系 | 两把独立进程内锁，互不阻塞；调度器本期**不**自动调度 HTTP/DB 巡检 |

---

## 3. 架构

```
浏览器
  │  POST /projects/<slug>/inspect/http
  │  POST /projects/<slug>/inspect/db
  ▼
routes_inspection
  │  RBAC: require RUN_INSPECTION on this project
  │  audit.log("start_manual_inspection", ...)
  │
  ▼
executor.start_run(slug, kind, user)
  │  INSPECTION_LOCK（非阻塞）
  │  ├─ 抢不到 → 入库 status=skipped, skip_reason="上一轮 {kind} 巡检还在跑 run_id=N"
  │  │           返回 run_id（前端视为"已受理"）
  │  │
  │  └─ 抢到   → 入库 status=running
  │             → _current_run_id = run_id
  │             → 启动后台线程 _worker(run_id, slug, kind)
  │             → 返回 run_id
  │
  │  [后台线程]
  │  dao.targets.list_enabled(scope=internal_scope(), slug)  ──  HTTP kind
  │  dao.instances.list_enabled(scope=internal_scope(), slug) ──  DB  kind
  │  core.engine.run_inspection(...)            ──  HTTP kind
  │  core.db_engine.run_db_inspection(...)      ──  DB  kind
  │      on_progress → dao.inspection_runs.update_progress(run_id, done, total)
  │      should_stop → threading.Event.is_set()
  │  完成后：
  │     - stop_requested=1 → status=stopped, report_path=NULL（不落盘）
  │     - 否则            → core.report.write_report(...) → status=ok/fail, report_path=...
  │
  ▼
GET /runs/<run_id>    轮询详情页（2s 一次，含「停止」按钮）
POST /runs/<run_id>/stop
```

### 3.1 与既有约定的对齐

| 既有约定 | 本设计的落位 |
| --- | --- |
| `core` 与 `iims_server` 绝不 import Qt（AGENTS.md §2 第 1 条） | `executor.py` 只 `import iims.core.engine / db_engine / report`，**不**碰 PySide6 |
| `INTERNAL` 哨兵只许 executor / scheduler 引用（`tests/test_server_scope.py` 守卫） | `INTERNAL_ALLOWED` 白名单**新增** `iims_server/executor.py` |
| 行级过滤只在 DAO 层，`scope` 必须第一位置参数（AGENTS.md §2 第 9 条） | `dao.inspection_runs.list_for_project(scope, slug, ...)` 等严格 scope-first |
| 单 worker（AGENTS.md §2 第 9 条末尾） | 设计**假设**单 worker；锁只在进程内（与 `host_collect.COLLECTION_LOCK` 同款限制，文档中已记录） |
| 落盘前必须重定向数据目录（AGENTS.md §2 第 3 条） | `core.report.write_report()` 走 `config.active_root()` 链式解析；不在执行器里写死 |
| 检查项以表为唯一权威（AGENTS.md §3） | 不读不写 `targets.json` / `db_instances.json`；只读 `http_target` / `db_instance` |
| 报告命名走 `core/report.py::report_filename()`（AGENTS.md §5） | 复用现成函数，**不**另写正则 |
| `internal_scope()` 的使用套路（`scheduler.py` 同款） | 线程体读 `http_target` / `db_instance` 时显式传 `scope=internal_scope()`；项目页路由读 `inspection_run` 时传用户的真实 scope |

---

## 4. 数据模型：v9 迁移 + 新表 `inspection_run`

迁移位置：`iims_server/migrations.py` 追加 `Migration(version=9, ...)`（沿用既有 `Migration` 框架；当前最新是 v8）。

```sql
CREATE TABLE inspection_run (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    project_slug    TEXT    NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    kind            TEXT    NOT NULL CHECK(kind IN ('http','db')),
    triggered_by    TEXT    NOT NULL REFERENCES user(username) ON DELETE RESTRICT,
    started_at      TEXT    NOT NULL,                        -- 本地时区 ISO，now_text()
    finished_at     TEXT,
    status          TEXT    NOT NULL CHECK(status IN (
                        'running','ok','fail','stopped','skipped'
                    )),
    progress_done   INTEGER NOT NULL DEFAULT 0,
    progress_total  INTEGER NOT NULL DEFAULT 0,
    stop_requested  INTEGER NOT NULL DEFAULT 0,
    report_path     TEXT,                                     -- NULL when stopped/skipped
    skip_reason     TEXT                                      -- 仅 skipped 时有值
);
CREATE INDEX inspection_run_project_idx ON inspection_run(project_slug, started_at DESC);
```

要点：
- `report_path` 用**项目级相对路径**（`reports/<slug>/<项目名>_<当地日>.html`），不存绝对路径，避免数据目录迁移后失效。
- `triggered_by = user.username`：与 `host_collect_now` 审计同款。**不存密码、不存原始 SQL**。
- `status='running'` 的行会被 `start_run` 自身清理：启动时若发现孤儿（上次进程 crash 留下），按 v1.0 设计 D14 心跳语义转成 `fail` + `finished_at=now`（详见 §6.1）。
- 不放失败明细 / 慢 SQL / 指标明细——查 `report_path` 的 HTML。

---

## 5. 执行器 `iims_server/executor.py`

### 5.0 连接传递的"唯一路径"（**已于 2026-09-18 修正，见文末《实施回修》**）

> ⚠️ **本节原文（`thread._iims_conn` + ContextVar + `_set_load_conn`）实现不出来，已废弃**。
> 现行为：**worker 自己开一条连接** `db.connect(paths.db_file())`，`finally` 关。
> 理由与最终口径见文末《实施回修（2026-09-18）》第 1 条。

| 调用方 | 连接来源 |
| --- | --- |
| 同步路径：`start_run` / `request_stop` / `runs_dao.create` / `audit_dao.record` | 形参 `conn: sqlite3.Connection`（routes 注入的每请求连接） |
| 异步路径：worker 线程体及其全部内部助手（`_load_items` / `_write_report` / `_finish` / `_project_name`） | worker **自开** `db.connect(paths.db_file())`，`finally` 关闭 |

**铁律**：worker **不碰**请求连接，也**不碰** `INSPECTION_LOCK`（见《实施回修》第 1/2 条）。

### 5.1 模块级状态（**进程内**）

```python
INSPECTION_LOCK = threading.Lock()                # 全局并发 1
_current_run_id: int | None = None                # 启动时设、worker 退出时清
_stop_events: dict[int, threading.Event] = {}     # run_id → Event；worker 退出即 pop

#: worker 线程内部的"当前连接"槽——只在 worker 内 set/reset（finally 必 reset）。
_LOAD_CONN: contextvars.ContextVar[sqlite3.Connection] = contextvars.ContextVar(
    "executor_load_conn",
)
```

### 5.2 公开函数

```python
def start_run(
    slug: str,
    kind: str,                  # 'http' | 'db'
    user: User,
    *,
    conn: sqlite3.Connection,
) -> int:
    """启动一轮巡检；返回 run_id。

    行为：
    1. 校验 kind。
    2. INSERT 一行 status='running'（走同步路径，用 conn）。
    3. 非阻塞抢 INSPECTION_LOCK：
       - 抢到 → 起后台线程，把 conn 挂到 thread._iims_conn 后 start；返回 run_id。
       - 抢不到 → UPDATE 同一行为 status='skipped' + skip_reason；
                  仍返回 run_id（routes 302 到详情页，详情页显示「被跳过」）。
    4. 写 audit 'start_manual_inspection'（走同步路径，用 conn；无论 skipped 与否都记）。
    """

def request_stop(
    run_id: int,
    *,
    conn: sqlite3.Connection,
) -> None:
    """协同停止：置 stop_requested=1 并发 Event（走同步路径）。

    若 status 已不在 running → 抛 RunNotStoppableError（routes 转 409）。
    写 audit 'stop_manual_inspection'。
    """

def get_run(
    run_id: int,
    scope: Scope,
    *,
    conn: sqlite3.Connection,
) -> sqlite3.Row:
    """轮次详情；按 scope 过滤（用户只看得到自己被授权的项目）。

    非超管、run 不在其项目 → 抛 PermissionError（routes 转 404，与 TargetNotFoundError 同款）。
    """

def current_run_id() -> int | None:
    """供诊断 / 模板「当前是否有轮次在跑」徽标使用；不暴露内部锁。"""
```

### 5.3 后台线程 `_worker`

```python
def _worker(run_id: int, slug: str, kind: str, stop_event: threading.Event) -> None:
    """后台线程体。绝不抛异常出来（外层 try 兜底 → status='fail'）。"""
    thread = threading.current_thread()
    conn = thread._iims_conn                                       # noqa: SLF001
    conn_token = _LOAD_CONN.set(conn)
    try:
        with INSPECTION_LOCK:                                      # 阻塞——start_run 已判重入
            items = _load_items(slug, kind)
            if not items:                                          # 没 enabled 项 → 立即 ok
                _finish_ok(run_id, report_path="")
                return
            report = _run_core(kind, items, stop_event)
            if stop_event.is_set():
                _finish_stopped(run_id)                            # 不落盘
                return
            rel_path = _write_report(report, slug, _project_name(slug))
            verdict = "ok" if report.fail_count() == 0 else "fail"
            _finish_done(run_id, verdict, rel_path)
    except Exception:                                               # noqa: BLE001 - 兜底
        _finish_failed(run_id)
    finally:
        global _current_run_id
        with INSPECTION_LOCK:
            if _current_run_id == run_id:
                _current_run_id = None
        _stop_events.pop(run_id, None)
        _LOAD_CONN.reset(conn_token)
```

### 5.4 加载与执行（worker 内部，走 ContextVar）

```python
def _load_items(slug: str, kind: str) -> list:
    scope = internal_scope()
    conn = _LOAD_CONN.get()
    if kind == "http":
        rows = dao.targets.list_for_project(scope, conn=conn, project_id=slug)
        return [dao.targets.row_to_core_target(r) for r in rows]
    rows = dao.instances.list_for_project(scope, conn=conn, project_id=slug)
    return [dao.instances.row_to_core_instance(r) for r in rows]


def _run_core(kind: str, items: list, stop_event: threading.Event):
    """执行 core 引擎；返回 InspectionReport 或 DbInspectionReport。"""
    progress_cb = lambda d, t, _c: dao.inspection_runs.update_progress(
        _current_run_id(), d, t, conn=_LOAD_CONN.get(),
    )
    if kind == "http":
        return engine.run_inspection(
            items, should_stop=stop_event.is_set, on_progress=progress_cb,
        )
    return db_engine.run_db_inspection(
        items, should_stop=stop_event.is_set, on_progress=progress_cb,
    )
```

### 5.4 落盘

```python
def _write_report(result, slug: str, project_name: str) -> str:
    # ⚠️ 报告对象**没有** report_filename()/write_report() 方法：真实 API 是
    # `iims.core.report` 的两个模块级函数。reports_dir 传**调用时**的现值（§2 第 5 条）。
    abs_path = core_report.write_html_report(
        result, reports_dir=paths.reports_dir() / slug, project_name=project_name,
    )
    return f"reports/{slug}/{abs_path.name}"                # 写库用相对路径
```

### 5.5 `core` 数据类构造

服务端 `HttpTarget`（`iims_server/models.py`）与 `core.Target`（`iims/core/models.py`）是两套类：
- 前者是 iims_server 自己的 ORM-ish 模型（来自 SQLite row），字段含 `enabled / created_at / updated_at` 等元数据；
- 后者才是 `core.engine.run_inspection(...)` 接受的对象。

二者字段大致一致但**不能直接互换**。⚠️ **映射器早已存在**——S2 为 S3 预留的
`iims_server/models.py::as_core_target(row)` / `as_core_instance(row, plaintext_password)`
就是同一份口径（`tests/test_server_models.py` 已钉住字段），**不要**在 DAO 里再造一份。

```python
# iims_server/models.py（既有）
def as_core_target(row: HttpTarget) -> core_models.Target: ...
def as_core_instance(row: DbInstance, plaintext_password: str) -> core_db_models.DbInstance: ...
```

注意：
- `list_for_project` 返回**全量（含停用）**：过滤 `enabled` 是 core 引擎的事（它会跳过 disabled
  但仍把停用项放进报告），执行器**不**再过滤一遍，否则"停用项显示成从未巡检过"与桌面端口径不一致；
- DB 路径要逐条解密：`secretstore.decrypt_secret(row.password_enc, key, record_id=row.id,
  project_id=slug)` —— AAD 必须是 `(行主键, slug)`，写错会解不开。

`executor._load_items` 用法（见实际实现 `iims_server/executor.py`）：

```python
def _load_items(slug: str, kind: str, conn: sqlite3.Connection) -> list:
    scope = internal_scope()
    if kind == "http":
        return [as_core_target(r) for r in targets_dao.list_for_project(scope, conn, slug)]
    rows = instances_dao.list_for_project(scope, conn, slug)
    key = secretstore.load_master_key()
    return [
        as_core_instance(
            r, secretstore.decrypt_secret(r.password_enc, key, record_id=r.id, project_id=slug)
        )
        for r in rows
    ]
```

明确**不做**的事：
- **不**在 `core/models.py` 加 `from_http_target_row` 之类的方法（AGENTS.md §2 第 1 条：`core` 必须能在无图形环境运行；混入服务端 row 形状反而拖累桌面端的 `from_dict`）。
- **不**在 `executor.py` 里直接 `core_models.Target(name=r.name, url=r.url, ...)` 一条条构造——逻辑写在 DAO 里更可测，且 `executor` 不应该知道两套模型的字段差异。

---

## 6. 启动清理 & 进程生命周期

### 6.1 启动时清理孤儿 running 行

`web/app.py::lifespan` 启动段（防御性是硬要求，schema 不符直接跳过）追加：

```python
with db.transaction() as conn:
    stuck = dao.inspection_runs.list_stuck(conn)
    for row in stuck:
        dao.inspection_runs.mark_orphan_fail(row["id"], conn)
        # status='fail', finished_at=now_text(), report_path=NULL
```

判断标准：`status='running' AND started_at < now - 15min`（与主机心跳 15min 一致；详见 v1.0 设计 D14）。

### 6.2 进程退出

后台线程是 `daemon=True`；进程退出时它们随之中止。**不**做 graceful join（与现有 `host_collect` 后台线程同款）。

### 6.3 多副本防线（已知限制，本期接受）

`INSPECTION_LOCK` 与 `_current_run_id` 只在**单进程内**互斥。若以后真的起了多 worker（如未来出现 nginx 多 upstream），A 副本的手动与 B 副本的手动会并发跑同一项目，触发 `inspection_run` 重复行 + `http_target` 并发采集，**没有数据库级唯一索引兜底**。

本期接受这个限制（理由与 `host_collect.COLLECTION_LOCK` 的已知限制同款——AGENTS.md §4 第 6 条已明确记录了主机锁的"进程内"限制），**不**为本期引入文件锁或 SQL 级并发控制；待真要支持多副本时再升级。

---

## 7. DAO `iims_server/dao/inspection_runs.py`

```python
def create(slug, kind, triggered_by, *, conn) -> int:
    """INSERT 一行 status='running'；返回 id。"""

def mark_skipped(run_id, skip_reason, *, conn) -> None:
    """status='skipped', finished_at=now_text(), report_path=NULL。"""

def update_progress(run_id, done, total, *, conn) -> None:
    """只更新 progress_done/progress_total；不触 finished_at。"""

def request_stop(run_id, *, conn) -> None:
    """stop_requested=1。"""

def get(scope, run_id, *, conn) -> dict:
    """scope-first：用户 scope 不含该项目 → ScopeViolationError。"""

def latest_completed(scope, slug, *, conn) -> dict | None:
    """项目页摘要用：该项目最近一条 status IN ('ok','fail') 的轮次；LIMIT 1。"""

def list_stuck(*, conn) -> Iterable[dict]:
    """启动期清理：status='running' AND started_at < now-15min。"""

def mark_orphan_fail(run_id, *, conn) -> None:
    """启动期把孤儿 running 行改写成 status='fail', finished_at=now。"""
```

**行级过滤**严格 scope-first，**没有默认值**（AGENTS.md §2 第 9 条）；`get` / `latest_completed` 都要求第一位置参数为 `scope`（守卫 `tests/test_server_memberships.py::test_every_scoped_dao_function_puts_scope_first_without_default`）。

---

## 8. 路由 & 模板

### 8.1 路由 `iims_server/web/routes_inspection.py`

```
POST /projects/<slug>/inspect/http
POST /projects/<slug>/inspect/db   （两者都先 deps.check_csrf）
    鉴权：rbac.require(RUN_INSPECTION, project_id=slug, roles=...)
    audit.log('start_manual_inspection', target=str(run_id), detail={'kind': kind})
    executor.start_run(slug, kind, current_user, conn=...)
    → 302 /runs/<run_id>

POST /runs/<run_id>/stop
    ⚠️ 这条（以及下面两条 GET）**不能**挂 deps.require_project：它只从 request.path_params
    取 project_id，而这些路径里没有该参数 → 依赖解析期 RuntimeError(500)。
    鉴权：先 executor.get_run(run_id, user_scope)（行级过滤），再用 row['project_slug'] 判能力；
    已结束的轮次 → 409。→ 303 /runs/<run_id>

GET /runs/<run_id>
    鉴权：同上（先查行、后判能力；行不存在/越权都 → 404）
    渲染 templates/run_detail.html

GET /runs/<run_id>/report
    鉴权同上；report_path 解析后必须落在 paths.reports_dir() 内（包含性校验，防篡改路径
    变任意文件读取），FileResponse 附件下载；**写 download_report 审计**（v1.0 §8.1）
```

路由注册顺序：`app.py` 里挂在 `routes_home` 之后、`routes_admin` 之前；与 v1.0 §3.2 路由顺序一致。

### 8.2 模板

- `templates/run_detail.html`：状态徽标（`running` 黄色、`ok` 绿色、`fail` 红色、`stopped` 灰、`skipped` 灰）+ 进度条（`progress_done/progress_total`）+ 「停止」按钮（仅 `running` 显示） + 报告链接（`report_path` 非空时）+ 失败原因（`skip_reason` / `finished_at`）。
- `templates/_run_status_macro.html`：项目页内嵌的小卡片，复用详情页的徽标 + 进度。
- `templates/project_detail.html`：在「主机监控」卡片**之上**加两张卡片「HTTP 巡检」「数据库巡检」，右上角「立即巡检」按钮（RBAC 不足不渲染）。下方一行小字：上次完成时间 / 今日报告链接（`latest_completed`）。

进度轮询：模板内联 30 行的 JS（每 2s 拉一次 `/runs/<run_id>.json` 拿 JSON 摘要），**不**引入 SSE / WS（v1.0 §2 D15）。**不**加新依赖。

### 8.3 给轮询用的 JSON 端点

```
GET /runs/<run_id>/status.json
    鉴权同 GET /runs/<run_id>
    返回 {"status": "running", "done": 24, "total": 46, "kind": "http"}

⚠️ 路径**不是** `/runs/<run_id>.json`：`{run_id}` 段在 Starlette 里是 `[^/]+`，带点号的后缀
会与详情路由抢匹配，能否命中取决于注册顺序（靠顺序侥幸）。
```

---

## 9. 审计

`audit.py::ACTION_LABELS` 新增：

```python
"start_manual_inspection": "启动手动巡检",
"stop_manual_inspection": "停止手动巡检",
```

`_EXPECTED_WRITE_PATHS`（`tests/test_server_audit_secrets.py`）新增：

```
iims_server/executor.py
iims_server/web/routes_inspection.py
iims_server/dao/inspection_runs.py
```

---

## 10. 测试

`tests/test_server_inspection.py`（新文件）：

| 用例 | 覆盖点 |
| --- | --- |
| `test_executor_http_run_writes_html_report` | 假 `core.checkers.check_target` → 1 轮 HTTP → 落盘 HTML + DB `status='ok'` |
| `test_executor_db_run_writes_html_report` | 同上，DB kind |
| `test_executor_global_concurrency_one` | 第 1 轮 worker 还在跑时点第 2 次 → 第 2 次 `status='skipped'`，`skip_reason` 含第 1 轮的 run_id |
| `test_executor_stop_does_not_persist_report` | 跑 1 轮中 stop → `status='stopped'` + `report_path=NULL` + 磁盘无新增 HTML |
| `test_executor_failed_run_persists_partial_report` | 部分 fail → `status='fail'` + 落盘（与停止区别：失败但跑完了就要落盘） |
| `test_route_redirects_to_run_detail` | POST 启动端点 → 302 `/runs/<id>` |
| `test_route_stop_returns_409_when_not_running` | 已 `ok` 的轮次再 stop → 409 |
| `test_route_detail_renders_progress` | GET 详情页 → 含 done/total |
| `test_rbac_viewer_cannot_run_inspection` | viewer 角色 → 404 |
| `test_rbac_viewer_cannot_see_run_detail` | viewer 看其它项目 run → 404 |
| `test_audit_records_start_and_stop` | 启动 + 停止 2 条 audit |
| `test_run_dao_scope_first_guard` | `tests/test_server_memberships.py` 守卫对本 DAO 同样生效 |
| `test_internal_scope_allowed_files` | `tests/test_server_scope.py::test_internal_scope_only_referenced_by_allowed_files` 对 `executor.py` 放行 |
| `test_stuck_run_marked_orphan_on_startup` | lifespan 启动 → 15 分钟前的 `running` 行被改成 `fail` |
| `test_route_polling_json_endpoint` | `/runs/<id>.json` → 状态对象 |

更新现有：
- `tests/test_server_scope.py::INTERNAL_ALLOWED` 加 `iims_server/executor.py`
- `tests/test_server_web_monitoring.py` 类似"按钮可见性"测试新增 2 条（HTTP / DB）

---

## 11. 文档同步

- `AGENTS.md` §3：「`executor.py` / `notify.py` 仍未创建」改为「**已建 S3 巡检执行器**（HTTP+DB），复用 `iims/core` 引擎；`notify.py` 仍未创建」。
- `docs/_archive/v1.0/designs/2026-09-14-v1.0-server-web-multi-user-design.md` §3.2 标记 `executor.py` 「已实现」并加链接到本设计。
- 本设计文档落 `docs/superpowers/specs/2026-09-18-server-inspection-executor-design.md`。

---

## 12. 范围之外（本期明确不做）

1. 调度器自动触发 HTTP/DB 巡检（仍是单独 spec）。
2. 检查项 / 实例的勾选子集巡检（YAGNI）。
3. 飞书通知（`notify.py` 还没建；本设计里 `status='fail'` 不主动推送，由后续 spec 处理）。
4. 轮次历史列表 / 翻页 / 筛选（项目页只显示「最近一次」）。
5. 多副本并发防线（已知限制）。
6. 报告分享（现有飞书 webhook 是项目级 `share`，本设计不动它；本轮次的"复制报告链接给飞书"留待 `share_reports` 整合）。

---

## 13. 实施拆分（供 writing-plans 进一步切）

1. v9 迁移 + `dao/inspection_runs.py` + 守卫测试
2. `executor.py` 主体（start_run / request_stop / get_run / _worker + 假 core 注入）
3. `routes_inspection.py` + 模板（含 JSON 端点）
4. `project_detail.html` 加两张卡片 + 摘要行
5. lifespan 启动期清理
6. 审计 / ACTION_LABELS / `_EXPECTED_WRITE_PATHS`
7. 文档同步（AGENTS.md / v1.0 设计 §3.2）

---

## 实施回修（2026-09-18，Task 2/3 落地后）

实施时按 TDD 走，抓到本文档 4 处**写错/过时**的地方。**以代码 + 实施计划为准**：
`iims_server/executor.py` / `web/routes_inspection.py`，
`docs/_archive/v1.0/superpowers-plans/2026-09-18-server-inspection-executor.md`（§0 修订记录 + Task 2 偏差记录）。

1. **worker 自持连接（推翻 §5.0 原文的 thread/ContextVar 方案）**：`sqlite3.connect()` 的
   `check_same_thread` 默认 True（`iims_server/db.py` 没关），跨线程 `execute` 抛
   `ProgrammingError`；且 `deps.get_conn` 是每请求连接、响应结束即 `close()`。所以 worker
   自开 `db.connect(paths.db_file())` 并在 `finally` 关闭；`_LOAD_CONN` / `thread._iims_conn` /
   `_set_load_conn` 三样**全部不需要**。
2. **全局并发 1 的锁只有 `start_run` 碰**：原文让请求线程抢锁、worker 再 `with` 同一把 ——
   `threading.Lock` 不可重入，worker 会**永久死锁**（行停在 running）。现为：`start_run`
   非阻塞抢一次并一直持有到 worker 收尾 `release()`；"抢执行权 + 登记 `_current_run_id`"
   放进 `_META_LOCK` 同一临界区（否则并发请求可能各起一个 worker）。
3. **报告落盘是模块级函数**：`core_report.write_html_report(result, reports_dir=..., project_name=...)`，
   报告对象没有这两个方法（§5.4 已回修）。
4. **`/runs/*` 不能用 `deps.require_project`**：它只从 path_params 取 `project_id`，这些路径
   没有该参数 → 依赖解析期 `RuntimeError`（500）。改为"先查行（scope 过滤）、再用
   `row['project_slug']` 判能力"（§8.1 已回修）。

另外两处与本文档无关、但实施时必须知道的事实：
- 审计 `action=` 必须在调用点写成**字面量**（`tests/test_server_audit_labels.py` 用 AST 扫调用点）；
- `tests/conftest.py::server_conn` 建在 `paths.db_file()`（与执行器的自开连接同一个库）——
  夹具若另开一个文件，执行器会对着空库跑。

## 实施回修 2（2026-09-18）：报告三合一

用户拍板：项目页只留**一个「一键巡检」按钮**（`POST /projects/{id}/inspect/http`），一次跑齐
HTTP + 数据库 + **主机**三项，产出一份**合并报告**；主机分区**以 HTTP 报告的样式为准**
（按主机类型分组 + `grid` 表 + `badge` + `row-ok/warn/fail`，14 个指标各一列）。

> **2026-09-24 修订**：上面的「14 个指标各一列」已废弃 —— 17 列宽表实测 1670px 而正文只有
> 960px（`main{overflow:hidden}` 把右半边直接裁掉），多行清单还把单行撑到 900px 以上。
> 现改为**按类型分组 + 每台一张卡片**（顶部仍复用 `grid` 汇总表 + `badge`），长清单折成
> 「前 5 项 + 等 N 项」、全文进 `title`；口径与数据形状（`hosts` 参数）不变。

- `core.report.render_html(report, db_report, project_name, hosts=None)` 新增 `hosts` 参数：
  **可选**，不传时输出与旧版逐字一致（桌面端 / CLI 一个字都不用改）；
  `write_html_report(..., hosts=...)` 同步透传。
- `hosts` 的形状由 `iims_server/executor.collect_hosts_for_report()` 组装（`core` 不认识服务端）：
  `{"hosts": [{"ip","type","environment","summary"}], "total","ok","warn","unseen","note"}`；
  `summary` 就是 `host_dao.get_metrics_summary()` 的既有形状；`ok`/`warn` 等结论由
  `iims.core.host_thresholds.host_verdict()` **现算**，不落库。
- 主机采集失败（`CredentialUnavailable` 或任何异常）**单向降级**：整轮不判 fail，
  报告里以 `note`（"主机指标未采集：<原因>"）如实说明——与"单个指标失败只写 messages"同一条精神。
- 既有「主机监控报告」（`/monitoring/report`）**保留**，不动。
- 三张结果卡片（HTTP / 数据库 / 主机）不再各带按钮：三个按钮提交的是同一个动作，
  摆在一起只会让人以为要各点一次；主机卡片保留「采集详情」入口（挑单台 / 看逐台明细）。
