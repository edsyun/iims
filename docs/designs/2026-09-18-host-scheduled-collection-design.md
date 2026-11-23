# 主机监控：定时采集（S4 调度器第一篇）

> 把 §14 第 1 项「把"采集"挂到 S4 调度器每天定时」落地。
> **范围**：只调度**主机 OS 指标采集**（复用现有 `host_collect.collect_hosts`），
> **不建** S3 巡检执行器（HTTP 检查项 / MySQL / Redis / Doris 那套执行链路仍不存在）。

## 1. 现状（都是实测/读码确认过的）

| 事实 | 位置 |
| --- | --- |
| `executor.py` / `scheduler.py` / `notify.py` **都不存在** | `ls iims_server/` |
| `apscheduler 3.11.3` 已是 `[server]` 依赖（`.venv311` 与镜像里都有），但**代码零引用** | `pyproject.toml`、`iims_server/` 全仓 grep |
| `INTERNAL_ALLOWED` 白名单**早就预留**了 `iims_server/scheduler.py` | `tests/test_server_scope.py` |
| `internal_scope()` 存在，语义"不受限，但只允许 executor / scheduler 引用" | `iims_server/dao/scope.py` |
| 可复用入口 `collect_hosts(scope, conn, project_id, ips, *, now, collector, **kwargs)` | `iims_server/host_collect.py` |
| 手动采集调用点 | `iims_server/web/routes_monitoring.py` |
| 每个 DAO 函数各开一层事务（`insert_metrics` 等），`db.transaction` **不可嵌套** | `iims_server/db.py` docstring + `dao/host_monitor.py` |
| 路径参数 `project_id` 的值 = **项目 slug** | `deps.require_project` docstring |
| `now_text()` 是**本地时区、带偏移**的 ISO 串（`YYYY-MM-DDTHH:MM:SS+08:00`） | `iims_server/models.py` |
| `lifespan` 的立场：**防御性是硬要求**，schema 不符直接跳过，绝不因启动期出错拒绝服务 | `iims_server/web/app.py` |
| RBAC 已写明调度是**项目级**配置 | `role` 表：`project_admin` "项目内的检查项、**调度**与飞书通知配置" |
| `reconcile()` 的既定模式：服务端独有列 json 里没有，**永远不被覆盖**（`enabled` / `feishu_webhook_enc` 是前例） | `dao/projects.py::reconcile` docstring |
| 单 worker 是硬约束，`_cmd_serve` 直接拒绝 `--workers != 1`；理由是"SQLite 单写者 + S4 进程内调度器" | `iims_server/cli.py` |

## 2. 已拍板的决策

1. **范围**：只调度主机 OS 指标采集，不建 S3。
2. **配置粒度**：**按项目**配（开关 + 每天执行时刻），由 `project_admin` 管——与 `role` 表描述一致。
3. **可见性**：最小。指标照常写 `host_metrics`；页面只多"上次/下次"一行。**不新增执行历史表**。
4. **错过的轮次不补跑**：服务器在预定时刻没运行，那一次就跳过，下次按下一个时刻。
5. **实现方式**：apscheduler `BackgroundScheduler` + **单个每分钟 tick** + **数据库驱动的到期判断**（不是给每个项目注册 cron job）。
6. **并发**：手动采集与定时采集**共享一把进程级锁**。手动路径阻塞获取，定时路径非阻塞、抢不到就跳过本轮。
7. **审计**：只有**配置变更**记 `audit_log`；定时自己跑的那一轮不记（它状态就在 `project` 行上，不是用户动作）。

## 3. 数据模型：v6 迁移给 `project` 加 6 列

`migrations.py` 追加 `_M0006_SCHEDULE` + `Migration(6, "schedule", ...)`（append-only，`SCHEMA_VERSION` 自动跟到 6）：

```sql
ALTER TABLE project ADD COLUMN schedule_enabled    INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN schedule_time       TEXT    NOT NULL DEFAULT '02:00';
ALTER TABLE project ADD COLUMN schedule_last_run_at TEXT   NOT NULL DEFAULT '';
ALTER TABLE project ADD COLUMN schedule_last_ok    INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN schedule_last_failed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN schedule_last_error TEXT    NOT NULL DEFAULT '';
```

- **默认关**（`0`）：opt-in。升级完不会所有项目突然在半夜对客户主机发 SSH。
- **时刻是本地墙钟时间**（容器 `TZ=Asia/Shanghai` 已设）。不做时区换算，不处理夏令时（该时区没有夏令时）。
- **为什么加列而不是新建稀疏表**：`reconcile()` 已经把"服务端独有列"确立为既定模式（`enabled` / `feishu_webhook_enc` 就是"json 里根本没有这两个字段，所以永远不被覆盖"）。加列后 `_row_to_json_project`（只取显式字段）不受影响；越权零副作用测试用的 `_SNAP_TABLES` **已含 `project`**，自动覆盖；新建表则要另外登记守卫。
- `schedule_last_error` 入库前**截断到 500 字符**，避免一条超长多主机错误把行撑大。**绝不放口令**（`CredentialUnavailable` 的中文文案本身不含凭据）。
- 新增守卫：`PRAGMA table_info(project)` 的列集合断言（镜像 `tests/test_server_db.py` 对 `host_assets` 的做法），钉住这 6 列的**存在 + NOT NULL + 默认值**。

## 4. 调度器 `iims_server/scheduler.py`

### 4.1 对外接口（只有这些）

```python
__all__ = ["GRACE", "TICK_SECONDS", "ScheduleRun",
           "due_projects", "next_run_at", "run_due", "start", "stop"]

GRACE = timedelta(minutes=10)   # 迟到的 tick 还认账的窗口
TICK_SECONDS = 60

@dataclass(frozen=True)
class ScheduleRun:
    """一个项目这一轮定时采集的结果（只用于日志与测试断言，不落库）。"""
    project_id: str
    ok: int
    failed: int
    error: str

def due_projects(rows, now) -> list[str]: ...          # 纯函数，返回该跑的项目 slug
def next_run_at(schedule_time: str, now) -> datetime: ...  # 页面"下次预计"用
def run_due(now=None, *, master_key=None, conn_factory=db.connect, collect=None) -> list[ScheduleRun]: ...
def start(*, master_key) -> bool: ...                  # 抢到文件锁才返回 True
def stop() -> None: ...                                # 幂等
```

### 4.2 到期判定 `due_projects`（纯函数，整个特性的判断核心）

一个项目"此刻到期"当且仅当三条同时成立：

1. `schedule_enabled`；
2. `schedule_time` 落在 **`(now - GRACE, now]`** 窗口内（`fire_at = now.replace(hour=H, minute=M, second=0, microsecond=0)`，比较 `now - GRACE < fire_at <= now`）；
3. `schedule_last_run_at[:10] != now.date().isoformat()`（**今天还没跑过**）。

**为什么要窗口、而不是"当前分钟恰好等于 schedule_time"**：tick 是 60 秒一次，而采集本身要跑好几分钟，`max_instances=1` 会把后续 tick 挤掉。若只匹配"当前分钟"，一个 02:05 该跑的项目会因为 02:00 那轮还在跑而**永久漏掉**。给 10 分钟容差即可覆盖"上一轮把它挤掉了"的情形。

**为什么窗口不会变成补跑**：`fire_at` 用的是**今天**的日期。服务器 09:00 才起来时，`fire_at` = 今天 02:00，已经在 `09:00 - 10min` 之前 → 不满足第 2 条 → **不跑**。这正是决策 4 要的语义，而且是**结构上**成立，不依赖 `misfire_grace_time` 配得对不对。

**比较用字符串前缀而不是时区运算**：`now_text()` 与 `now.date().isoformat()` 两边都是**本地时间**表示，取 `[:10]` 比日期既简单又不会踩"tz-aware 与 naive 相减"的坑。

**已知边界（照实写进测试）**：`schedule_time` 落在 23:5x 的项目，若 tick 延迟跨过午夜，那次会漏——因为 `fire_at` 会用**新一天**的日期而落在未来。这与"不补跑"一致，不是 bug。

### 4.3 单轮执行 `run_due`

顺序：开连接 → 读候选行 → `due_projects` → 逐个执行 → 关闭连接。**不包外层事务**——`collect_hosts` 内部的每个 DAO 调用自带一层事务，外面再包一层就是嵌套（`db.transaction` 明确不可嵌套）。

单个项目的处理：

1. 取该项目**已启用**主机（`list_assets(..., only_enabled=True)`）；一台都没有 → 记 `ok=0 / failed=0 / error="没有已启用的主机"`，**仍然写 last-run 状态**（否则窗口内每个 tick 都会重算一遍）。取清单本身抛异常（典型是瞬时的 `sqlite3.OperationalError`）→ 同样只记进本项目（`error="取主机清单失败：…"`）并**照常写状态**：若放它穿出，异常会中止 `run_due` 的循环，后面所有到期项目一个都不跑。
2. 调 `collect_hosts(internal_scope(), conn, slug, ips, master_key=..., now=...)`。
   - 它抛 `CredentialUnavailable` → 记 `error=str(exc)`（原样，不加前缀），**不中断其他项目**（该异常本身是"一个请求都不发"的语义，正是我们想要的失败方向）。
   - 其他异常 → 同样记进该项目（`error="采集失败：…"`），单项目失败**绝不**让整轮挂掉。
3. 汇总 `HostCollectOutcome`：`ok = sum(o.ok)`、`failed = sum(not o.ok)`、`error` = 首条失败原因（截断）。
4. 调新 DAO `set_schedule_state(scope, conn, project_id, *, ok, failed, error, now=now)` 写回（时刻由 `now` 决定并落 `schedule_last_run_at`，**没有 `last_run_at` 形参**）。写回本身失败（如瞬时库错）只记日志、**不再递归写一次"写失败"**：`schedule_last_run_at` 因此没落库 ⇒ 10 分钟窗口内后续 tick 会重试该项目，窗口一关就等到明天，重试有界。

**tick job 内部整体 try/except**：任何漏网异常只留一行中文日志。实测 apscheduler 3.11 对抛异常的 job 仍会**继续**后续触发，所以这里兜住**不是**因为"不兜住调度器就会停摆"，而是：① 不把行为寄托在第三方内部实现上（换执行器 / 换大版本都可能变）；② 每轮失败由我们给出带中文上下文的一行日志。

### 4.4 并发：共享采集锁

两路采集（手动点「立即采集」、定时 tick）会同时开 SSH 并同时写 `host_metrics`——那张表**没有唯一索引兜底**，重复行不会被挡。所以：

- 锁放在 `iims_server/host_collect.py`（`COLLECTION_LOCK: threading.Lock`），两处都 import 它。
- **手动路径**：阻塞获取（用户多等一会儿，但保证不并发）。
- **定时路径**：`acquire(blocking=False)`；抢不到就**直接跳过，什么都不写**——**不排队**，避免堆叠。原稿曾要求写 `error="上一轮采集仍在运行，本轮跳过"`，实现时改成不写：一旦写掉 `schedule_last_run_at`，一次与手动采集的撞车就会让**当天**的定时采集彻底作废；不写则 10 分钟窗口内后续 tick 还有机会补上。**代价是锁跳过在页面上不可见**（`schedule_view` 里不会出现这条原因），只有日志（`_logger.info`）能看到。
- **单项目隔离是"除 `BaseException` 外无异常能穿出"**：`_run_one` 依次抢锁 → 采集（`list_assets` 与 `collect_hosts` 都包在 `try` 里）→ 写回；采集与写回两段各自吞掉 `Exception`（`KeyboardInterrupt` / `SystemExit` 仍按惯例放行）。任何一段失败都只记进该项目的返回值，绝不让 `run_due` 的循环中止。
- **锁不在 `collect_hosts` 内部获取，而是由两个调用点各自获取**：`collect_hosts` 保持"纯干活"、不加隐式全局状态（测试注入假采集器时不该被锁影响）；手动路径在 `routes_monitoring` 里阻塞获取，定时路径在 `run_due` 里非阻塞获取。
- 这是本次唯一要改手动采集路径的地方（一行）。

**已知限制**（本期明确接受，先记录在案）：

1. **锁是进程内的**：`COLLECTION_LOCK` 只在单进程内互斥。§4.5 的文件锁只拦"调度器启动"，所以若真的起了多副本，A 副本的手动采集与 B 副本的定时采集仍会并发写 `host_metrics`（今天 compose 是单副本）。想真跨进程，得把锁换成数据库或文件级互斥，那是另一个任务。
2. **阻塞等待与 nginx 的 `proxy_read_timeout 60s` 有交互**：单次采集的预算本身就可能超过 60s（`COLLECT_BUDGET_SECONDS=120`），加锁后最坏情况变成"排队 + 采集"，等待中的用户可能先拿到 nginx 的 504，而采集仍会在服务端跑完。**这是既有问题（单次长采集就会触发），本任务只是把它变长了一点**；本期不改锁语义（手动路径仍按已拍板的「阻塞获取」），但记录在案，后续可考虑给这条 POST 单独放宽超时或把采集改成异步。

### 4.5 生命周期与多副本防线

`lifespan` 里：

- `yield` **前**：仅当 `db.schema_version(conn) == db.SCHEMA_VERSION` 且库能打开时才 `start(master_key=...)`；否则**不启动**（照 `reconcile` 现在的做法静默跳过）。启动失败一律吞掉并留一行中文日志——**不能让应用起不来**。
- `yield` **后**：`stop()`（幂等）。

**多副本防线**：`_cmd_serve` 已硬拒 `--workers != 1`，但 `docker compose` 起多个副本绕得过去。所以 `start()` 先在数据目录抢一把**文件锁**（`scheduler.lock`）：抢不到就留一行中文日志并**不启动**，返回 `False`。这是唯一能真正防住"多副本重复触发"的机制。

## 5. 页面与路由

- **不新增页面**：在现有主机监控列表页 `project_monitoring.html` 顶部加一块「定时采集」卡片——开关、`<input type="time">`、上次执行（时间 / 成功·失败台数 / 失败原因）、下次预计（`next_run_at`）。因此 **`_PAGE_TEMPLATES` 不用改**。
- 新增写路由 `POST /projects/{project_id}/monitoring/schedule`（沿用 `_REQUIRE_EDIT` 依赖，即 `project_admin`）。
  - **必须登记进 `_EXPECTED_WRITE_PATHS`**（`tests/test_server_projects_isolation.py`），否则"写路由清单与 `router.routes` 不一致"用例会红；登记后自动获得"越权者持有效会话 + 有效 CSRF → 404 且整库零副作用"覆盖（`project` 已在 `_SNAP_TABLES`）。
- 服务端校验时刻格式 `^([01]\d|2[0-3]):[0-5]\d$`，非法给中文错误；CSRF 与 303 跳转沿用现有表单模式。
- 审计：`audit_dao.record(conn, action="set_collect_schedule", ...)`，并在 `ACTION_LABELS` 补一行「设置定时采集」（AST 守卫既查缺失也查孤儿）。
- DAO 新增两个函数，都遵守"`scope` 必须是第一个位置参数、没有默认值"：`list_schedules(scope, conn)`（按 `scope.visible_ids()` 过滤；**返回 `None` 表示不受限 = 不过滤**，即 INTERNAL 下取全部项目——这里必须显式区分 `None` 与空集合，空集合是"什么都看不到"）、`set_schedule_config(scope, conn, project_id, *, enabled, time)`（先 `scope.require(project_id)`）。另加 `set_schedule_state(...)` 给调度器写回。

## 6. 边界与错误处理

| 情形 | 行为 |
| --- | --- |
| 服务器在预定时刻未运行 | 不补跑（窗口机制保证） |
| 上一轮采集还在跑 | 定时：非阻塞抢锁失败 → 跳过，**不写状态**（只在日志里可见）；手动：阻塞等待 |
| 项目没有已启用主机 | 记「没有已启用的主机」，仍写 last-run（不再重试） |
| 凭据缺失/不可用 | 记为该项目的失败原因，**一个请求都不发**，不中断其他项目 |
| 单个项目抛任何异常 | 只影响该项目，整轮继续 |
| schema 版本不符 / 库不可用 | **不启动调度器**，应用照常启动 |
| 多副本同时启动 | 文件锁挡住，只有一个进程启动调度器 |
| 时刻格式非法 | 路由层中文报错，不写库 |

## 7. 测试（绝不连真网 / 真 SSH）

- `due_projects` 纯函数：未启用 / 窗口内 / 窗口外（左开右闭）/ 今天已跑 / 跨天 / **服务器晚起不补跑** / 空行 / 输出排序稳定。
- `next_run_at`：今天还没到 → 今天；已过 → 明天。
- `run_due`：注入**假采集器** + 假时钟 → 只跑到期项目；写回 last-run 状态；一个项目抛错不牵连另一个；`CredentialUnavailable` 记成失败而不是崩；无启用主机的情形。
- 锁：定时路径抢不到锁 → 跳过且不调采集器。
- `lifespan`：schema 不符时**不启动**调度器（复用现有 `test_readyz_..._schema_missing` 的思路）。
- 迁移：v5→v6 升级 + 降级保护（照现有迁移用例）；`PRAGMA table_info(project)` 列集合守卫。
- 越权：新写路由由 `_EXPECTED_WRITE_PATHS` 自动覆盖。
- 私密性：现有的"响应体不含秘密"扫描自动延伸到新页面区块。
- **不测 apscheduler 内部**：`start/stop` 只测"注册了 1 个 job / `stop()` 幂等"。

## 8. 文档同步（实施时必须一起改）

- `AGENTS.md` §3 与 `docs/dev/architecture.md` 的"`executor.py` / `scheduler.py` / `notify.py` 属 S3/S4，**尚未创建**"——`scheduler.py` 落地后这句就错了，改成"`scheduler.py` 已建（S4 第一篇，只调度主机采集）；`executor.py` / `notify.py` 仍未创建"。
- `AGENTS.md` §4 补一句定时采集的口径（每天一次、按项目、错过不补跑）。
- `docs/dev/server-ops.md` 补"定时采集"的运维说明（`scheduler.lock`、单副本约束、怎么确认在跑）。
- `docs/plans/主机监控Web界面-实施规划.md` §14 第 1 项标记完成（保留原文作决策记录）。

## 9. 明确不做（YAGNI）

不补跑；不做执行历史表；不做 cron 表达式；不做逐主机/逐指标的调度；不做"选择采集范围"（固定 = 全部已启用主机）；**不做飞书推送**（§14 第 2 项，另开一篇）；不建 S3 执行器；不做时区换算与夏令时；不做"每项目多个时刻"。

## 10. 被否定的替代方案

| 方案 | 为什么否掉 |
| --- | --- |
| 每个启用项目注册一个 `CronTrigger` job | 要把"配置 → job"的增删改同步做对（新增/改时刻/改开关/删项目），这是最容易漏的 bug 面；且"不补跑"要靠 `misfire_grace_time` + `coalesce` 配对，不如窗口机制那样**结构上**不可能补跑 |
| 不用 apscheduler，手写 asyncio 轮询 | `apscheduler` 会继续是"声明了没人用"的悬空依赖，而 `role` 表 / `server-ops.md` / Dockerfile 里说的"S4 进程内调度器"都指向它；以后挂第二种任务（告警推送）还得回来补框架 |
| 新建稀疏表 `project_schedule` | 与 `reconcile()` 的"服务端独有列"既定模式相悖，且要额外登记守卫；`project` 表已经在 `_SNAP_TABLES` 里，加列反而更省 |
| 定时执行也写 `audit_log` | 不是用户动作；审计表会持续增长。要追溯看 `project` 行上的 last-run 状态即可 |
| 把 last-run 状态放进 `app_setting` | 那是**超管级全局**表，装不下按项目的状态 |

## 11. 实施顺序（细节由实施计划展开）

1. v6 迁移 + 列集合守卫 + 迁移用例
2. DAO：`list_schedules` / `set_schedule_config` / `set_schedule_state`（scope-first）
3. `scheduler.py`：`due_projects` / `next_run_at`（纯函数 + 测试）→ `run_due`（假采集器测试）→ `start`/`stop` + 文件锁
4. `host_collect` 共享锁 + 手动路径接锁
5. `lifespan` 接线（含 schema 守卫）
6. 路由 + 模板卡片 + `_EXPECTED_WRITE_PATHS` + `ACTION_LABELS`
7. 文档同步（§8）

---

## 后续（2026-09-18，S4 第二篇）：同一个时刻也跑「一键巡检」

原设计只定时**采主机**。用户要求"继续实现未实现的内容"后，把 v1.0 S4 的"每天到点自动跑
（一键）巡检"补上，落地在 `iims_server/scheduler.py::runs_due`：

- **共用** `project.schedule_enabled` / `schedule_time`（"到点"只该有一个时刻），复用纯函数
  `due_projects(..., last_run_field=...)`（每天一次 / 10 分钟宽限 / 不补跑）；
- **各记各的 last-run**：v11 给 `project` 加 `inspect_last_run_at` / `inspect_last_error`。
  共用一列会出现"巡检跑了导致今天的采集被跳过"；
- 巡检走执行器的入口（`start_run(slug, "http", user=None, triggered_by="scheduler")`），
  因此**自动获得**全局并发 1 / 进度 / 停止 / 逐项结果落库 / 报告重建；
- **执行器正忙 → 跳过并记原因**（不排队）；**单项目失败不影响其它项目**；
  `_tick` 里采集与巡检**各自吞异常**，互不牵连；
- v11 同时把 `inspection_run.triggered_by` 改成**可空**（表重建，历史数据不动）：
  定时轮次没有操作者，NULL 是诚实表示。**不种假用户**——那会让 `init` 跳过首个超管创建
  （v11 第一版这么写，被 CLI 用例当场抓到）。

### 补记：同一 tick 里所有到期项目都要跑（2026-09-18）

`runs_due` 里"执行器忙不忙"必须**每 tick 只看一次**：巡检是全局并发 1，而**本轮自己起的**
第一轮会立刻把锁占住。早先把 `busy()` 写在每个项目之前，于是同一 tick 里后面的项目会被
"自己刚起的那一轮"判成忙而全部跳过 —— 每个项目每天只有这一次机会，等于当天白丢。
现在：`busy_at_tick` 在循环外算一次；tick 内逐个起（执行器自己用非阻塞锁串行化，
抢不到的那一轮会被 `start_run` 记成 `skipped` 并写明原因）。
