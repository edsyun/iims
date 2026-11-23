# MySQL 巡检指标扩展 设计

- 日期：2026-09-29
- 主题：在 MySQL 巡检里补齐 8 个告警级原子指标（`mysql_up` / 主从复制三项 / 连接数两项 / 慢查询计数与 5 分钟增量），对齐 Prometheus 习惯的告警语义
- 状态：设计已确认（含 review 修订），待实现计划
- 关联：[数据库指标巡检设计](../../2026-09-11-database-metrics-monitoring-design.md) §6.1（MySQL 章节的扩展）
- 修订记录：2026-09-29 review 后按 B1–B3 / S1–S7 / N1–N5 修订（双轨命名、项目感知路径、依赖注入、服务端往返等）

---

## 1. 背景与目标

现有 IIMS 的 MySQL 巡检（`iims/core/db_checkers.py::_check_mysql`）已经采集了：

- `版本` / `连接数使用率`（聚合）/ `缓冲池占用` / `运行时长` / `数据容量` / `慢 SQL TopN`

但缺少与 Prometheus 习惯对齐的**告警级原子指标**：

1. 没有 `mysql_up` 这个**最常用的存活指示器**
2. 没有主从复制三项（IO/SQL 线程 + 延迟）—— 主从中断是生产最高频故障之一
3. `Threads_connected` 与 `max_connections` 只**聚合**成「连接数使用率」，没有作为独立 key 暴露
4. `Slow_queries` 是 `SHOW GLOBAL STATUS` 的**累计值**，无法直接看出「近 5 分钟慢查询增长速率」

**目标**：在不动现有采集口径、不破坏现有报告/UI 的前提下，把以上指标补齐，并落地第一条**跨轮差分**指标。

## 2. 范围与非目标

**确认范围（本次做）**：

| 决策项 | 结论 |
| --- | --- |
| 采集范围 | 只动 MySQL；Redis/Doris 同类缺口留给后续 |
| 指标命名 | **双轨**：`metrics` 用中文展示名（遵循基设文档 §6），`prometheus_metrics` 另存 Prometheus 英文名（见 §5.1） |
| `mysql_up` 输出规则 | 只在采集成功时输出 `1`；`fail` 路径上不输出该 key（与「拿不到的指标不要输出 key」约定一致） |
| 未配置复制 | 三个 key 全不输出，`verdict=ok`，`messages` 写「未配置主从复制」 |
| 主从延迟阈值 | 本次**不做**阈值告警，只输出原值 |
| 跨轮快照存储 | JSONL 落盘（`DATA_DIR[/projects/<slug>]/db_metrics_history.jsonl`） |

**非目标（明示不做）**：

- 不做主从延迟阈值告警（YAGNI）
- 不做 Redis/Doris 同类缺口
- 不做 `Threads_created` / `Threads_running` / `Threads_cached` 等其他线程指标
- 不做 `Com_select/s` / `Innodb_rows_inserted` 等 QPS 类指标（口径复杂，本次聚焦「告警必需」）
- 不引入新依赖（JSONL 用标准库）
- 不做多源复制（多通道）的逐通道采集（见 §12）

## 3. 方案选型

针对「跨轮差分快照的读写边界」，澄清阶段比较了 3 个方案：

| 方案 | 说明 | 取舍 |
| --- | --- | --- |
| **A. Checker 内自管（采用）** | 新增 `iims/core/db_metrics_history.py`：纯函数模块，按显式路径读写 JSONL。`_check_mysql` 末尾自管「读基线 → 算差分 → 落新快照」 | 边界清晰，与现有「指标采集 = checker 职责」一致；CLI/GUI/服务端共用 |
| B. 引擎层负责 | `db_engine` 跑完一轮后写快照；下一轮启动前由 `db_checkers` 读 | checker 纯净但 engine 变重；跨进程（CLI 跑完、GUI 重启）需兼容 |
| C. 报告层补算 | `core/report.py` 写报告时再读快照算 rate | read/write 分散到两个模块，调试困难 |

**结论：采用方案 A**。理由：

1. 与现有约定一致（基设文档 §4「指标采集 = checker 职责」）。
2. 离屏测试只需注入临时 JSONL 路径，零真实 IO（注入方式见 §6.5）。
3. 后续若给 Redis/Doris 加跨轮指标，复用 `db_metrics_history.py` 即可。

## 4. 架构与模块划分

```
iims/core/
  db_metrics_history.py    新增：JSONL 快照读写（纯函数，按显式 path 参数）
  db_checkers.py           修改：新增 2 个采集器 + 扩展 1 个 + mysql_up 内联；_check_mysql 末尾落快照
  db_models.py             修改：DbCheck 新增 prometheus_metrics 字段
  config.py                修改：新增 db_metrics_history_path() 函数 + 2 个常量
  report.py                不动（只展示 metrics，不展示 prometheus_metrics）
iims_server/
  executor.py              修改：_result_row / _db_report_from_rows 增加 prometheus_metrics 往返（白名单式，必须显式加）
tests/
  test_db_metrics_history.py    新增
  test_db_checkers.py           扩展
  test_db_models.py             扩展（新字段默认值 / 往返）
  test_server_slow_sql_history.py  扩展（detail_json 往返含新字段）
docs/
  2026-09-11-database-metrics-monitoring-design.md  §6.1 表追加 8 行；新增 §6.1.x「跨轮差分快照」
```

> **为什么 `iims_server/executor.py` 必须在清单里**：`item_result.detail_json` 的读写都是**白名单式**手工挑字段——
> 写入见 [`_result_row`](../../../iims_server/executor.py#L676-L708)（只挑 `metrics`/`warnings`/`slow_queries`…），
> 读出见 [`_db_report_from_rows`](../../../iims_server/executor.py#L858-L886)。不显式加 `prometheus_metrics`，
> 该字段在服务端**落库即丢**，重建报告时为 `{}`。

## 5. 采集指标（`core/db_checkers.py::_check_mysql`）

### 5.1 双轨命名与采集来源

`metrics`（中文展示键，进报告/UI）与 `prometheus_metrics`（英文 Prometheus 名，仅另存）成对产出：

| # | 采集 SQL | 来源列 | `metrics` 展示键（中文） | `prometheus_metrics` 键（英文） | 是否进展示 |
| --- | --- | --- | --- | --- | --- |
| 1 | `SELECT 1` | — | （无） | `mysql_up` | **否**（与「结论」列重复） |
| 2 | `SHOW SLAVE STATUS` | `Slave_IO_Running` | `主从IO线程` | `mysql_slave_status_slave_io_running` | 是 |
| 3 | 同上 | `Slave_SQL_Running` | `主从SQL线程` | `mysql_slave_status_slave_sql_running` | 是 |
| 4 | 同上 | `Seconds_Behind_Master` | `主从延迟` | `mysql_slave_status_seconds_behind_master` | 是 |
| 5 | `SHOW GLOBAL STATUS LIKE 'Threads_connected'` | `Value` | （无） | `mysql_global_status_threads_connected` | **否**（已有「连接数使用率」） |
| 6 | `SHOW GLOBAL VARIABLES LIKE 'max_connections'` | `Value` | （无） | `mysql_global_variables_max_connections` | **否**（已有「连接数使用率」） |
| 7 | `SHOW GLOBAL STATUS LIKE 'Slow_queries'` | `Value` | `慢查询计数` | `mysql_global_status_slow_queries` | 是 |
| 8 | 本轮值 − JSONL 基线值 | — | `慢查询5分钟增量` | `mysql_global_status_slow_queries:rate5m` | 是 |

**命名依据（S3 修订）**：

- `max_connections` 属 `SHOW GLOBAL **VARIABLES**`，Prometheus 正确名是
  **`mysql_global_variables_max_connections`**（不是用户原稿里的 `mysql_global_status_max_connections`）；
  其余 `SHOW GLOBAL STATUS` 项才是 `mysql_global_status_*`。
- 「5 分钟增量」不是 exporter 原生指标，`...:rate5m` 是 **recording-rule 风格**名字（冒号为 Prometheus
  记录规则约定），且窗口是**实际观测间隔**（≤ `DB_METRICS_LOOKBACK_SECONDS`，不保证正好 300s），
  文档与实现注释都要写清这个近似。

**展示与否的取舍（B1 修订）**：`metrics` 是**全量展示**的（当时由 7 列明细表的
[report.py `_db_metrics_text`](../../../iims/core/report.py) 拼接；2026-09-30 起改为数据库卡片按
`metrics` 自动铺排的指标网格 `_db_card_rows`，见[卡片设计](../2026-09-30-db-inspection-cards-design.md)）、
[ui/db_models.py `_format_metrics`](../../../iims/ui/db_models.py#L138-L145)），键同时就是标签。
若无差别地把 8 个新 key 全塞进 `metrics`，MySQL 一行的指标数会从 6 涨到 14，其中 3 项（存活、连接数、最大连接数）
与既有展示**信息重复**。因此：**英文名一律进 `prometheus_metrics`；中文展示只加真正增量信息的 5 项**（#2/#3/#4/#7/#8；#1/#5/#6 与既有展示重复，不进）。此取舍可在实现前覆盖。

**展示格式**（`metrics` 中文值）：

| `metrics` 键 | 值示例 |
| --- | --- |
| `主从IO线程` / `主从SQL线程` | `Yes` / `No` / `Connecting` |
| `主从延迟` | `0s` / `12s` / `350ms` / `-`（SQL NULL） |
| `慢查询计数` | `12345` |
| `慢查询5分钟增量` | `+27`（差分为正；差分 ≤ 0 不输出该 key） |

**`prometheus_metrics` 的取值口径**：线程类指标按 exporter 惯例写 `1`/`0`（`Yes` → `1`）；
`Seconds_Behind_Master` 为 SQL NULL 时**不输出** `mysql_slave_status_seconds_behind_master`
（对齐「拿不到的指标不要输出 key」，不用 0 冒充）；其余为原值字符串。

**插入顺序（N1 修订）**：`metrics` 是保序 dict，新 key 追加在**现有 6 个 key 之后**（`版本` → … → `慢SQL` → 新 5 项），
保持既有一行前缀不变，便于既有报告/测试的稳定断言。

### 5.2 Verdict 规则

单点失败不污染 verdict（对齐 AGENTS.md §4.2 单向降级）：

| 情形 | verdict | messages |
| --- | --- | --- |
| `SELECT 1` 失败 | `fail`（外层 `_check_mysql` 异常分支） | 连接被拒绝 / 超时 / 认证失败 |
| IO 线程 `No` / `Connecting` | `fail` | 「主从 IO 线程未运行（<值>）」 |
| SQL 线程 `No` | `fail` | 「主从 SQL 线程未运行（No）」 |
| IO=Yes 且 SQL=Yes 但 `Seconds_Behind_Master=NULL` | `fail` | 「主从延迟不可读（疑似配置异常）」 |
| 未配置复制（`SHOW SLAVE STATUS` 空结果集） | `ok` | 「未配置主从复制」 |
| `Threads_connected` / `max_connections` / `Slow_queries` 失败 | `ok` | 「<指标名>查询失败：<异常>」 |
| 现有连接数使用率 ≥ `DB_CONN_WARN_RATIO`（0.8） | `ok` | warnings：「连接数使用率已达 X%」 |

**去重复查询（S4 修订）**：`Threads_connected` 与 `max_connections` 现由
[`_collect_mysql_connections`](../../../iims/core/db_checkers.py#L183-L198) 查过一次。新原子指标**复用**同一次
`gather()` 的返回值（一次查询同时产出「连接数使用率」与两个原子 key），**不再各查一遍**——避免多 2 次往返，
也避免同一轮的两次取值不一致。

## 6. 跨轮差分快照（`core/db_metrics_history.py`）

### 6.1 数据格式

JSONL 文件（项目感知路径，见 §7），每行一条：

```json
{"ts": 1759142400.123, "instance": "门户系统-主库", "slow_queries": 12345}
```

字段：
- `ts`：Unix 时间戳（秒，浮点）。**与 `check_db_instance(now=...)` 的口径关系**：`now` 是 `datetime`
  基准时刻，本模块统一用它换算出的时间戳，保证同一轮里 JSONL 与 `SHOW` 采集口径一致（N3 修订）
- `instance`：实例名（即 `DbInstance.name`，`validate_instance` 保证项目内唯一）
- `slow_queries`：本次采集的累计值

### 6.2 写入策略

- 单实例采集结束（`_check_mysql` 返回前）`append` 一行。
- 用 `Path.open("a", encoding="utf-8")`：POSIX `O_APPEND` 保证**行级**原子追加（多写者交错只保证整行不撕）。
- 文件不存在时自动创建；目录由 `config.ensure_dirs()` 创建。
- **不**做容量上限清理（5min 一行一年约 10 万行 / 约 4MB，可忽略；后续若需要可加滚动）。
- 并发说明（N2 修订）：桌面端同时只有一个巡检 worker；**服务端有 scheduler**，可能并发执行不同项目的巡检。
  路径按项目隔离（§7），同项目内并发写由 `O_APPEND` 行级原子性兜住，不做文件锁。

### 6.3 读取策略

- `_check_mysql` 拿到 `slow_queries` **当轮值**后，先查基线、再 append 新值（避免本轮自己当自己的基线）。
- 基线查找：从文件**末尾向前**扫 N 行（默认 `tail_lines=200`，约 16h 容量），找同 `instance` +
  `ts >= now - DB_METRICS_LOOKBACK_SECONDS` 的**最末**一条。
- 找不到基线 → 不输出「慢查询5分钟增量」key（约定 §4.3）。
- 差分 ≤ 0（实例重启）→ 不输出 key，下轮自然恢复。

### 6.4 容错

- 读取时单行 JSON 损坏 → 跳过该行继续扫描；扫描完仍无合法基线则返回 `None`。
- 写入失败（磁盘满等）→ 静默放弃本次落盘，**不影响 verdict**，`messages` 写「指标快照落盘失败」便于排查。
- 文件不存在 → 读取返回 `None`，**不**抛异常。

### 6.5 依赖注入与可测性（B3 修订）

- `db_metrics_history` 的两个函数都收**显式 path**：
  `read_baseline(path, instance_name, *, now_ts, lookback_seconds, tail_lines)`、
  `append_snapshot(path, instance_name, slow_queries, *, now_ts)`。
- `_check_mysql` 通过 `config.db_metrics_history_path()` 在**调用时**取路径（不在 `def` 时绑死），
  这样测试可 `monkeypatch.setattr(config, "db_metrics_history_path", lambda: tmp_path)`，或直接
  monkeypatch `db_metrics_history.read_baseline / append_snapshot`。
- 测试用 `tmp_path` 注入，**不触碰真实 `DATA_DIR`**（对齐 AGENTS.md §2.3 落盘测试必须重定向数据目录）。

## 7. 配置（`core/config.py` 新增）

**必须是函数**（B2 修订）——`ACTIVE_PROJECT` 是运行期可变全局，模块级常量在导入时求值，做不到项目感知：

```python
def db_metrics_history_path() -> Path:
    """当前项目的指标快照文件；未设项目时退回 DATA_DIR。"""
    return active_root() / "db_metrics_history.jsonl"

DB_METRICS_LOOKBACK_SECONDS = 300    # 「慢查询5分钟增量」的回看窗口
DB_METRICS_HISTORY_TAIL_LINES = 200  # 读基线时从末尾向前扫描的行数上限（约 16h 容量）
```

- `db_metrics_history_path()` 加入 `config.__all__`；仿 [`_targets_path()`](../../../iims/core/config.py#L304-L307)。
- 上述 2 个是**路径/窗口配置，不是告警阈值**（S5 修订）——不要写进基设文档的「阈值常量表」（那是
  `DB_CONN_WARN_RATIO` 那一节），应单列一节「指标快照配置」。

## 8. 测试策略

沿用既有 `pytest` + 离屏冒烟；所有数据库交互通过 monkeypatch 注入假连接，**零真实 IO**（基设文档 §12）。

### 8.1 新增 `tests/test_db_metrics_history.py`

- 写入一行 → 读基线（同实例 + 窗口内）能命中
- 跨实例隔离：A 实例的基线不会被 B 实例命中
- 窗口之外的旧基线不命中（即使同实例）
- 空文件 / 文件不存在 → 返回 `None`（不抛）
- 损坏行容错：中间夹杂坏 JSON 仍能返回尾部的合法基线
- `tail_lines` 生效：超过 N 行的旧基线不被扫描到

### 8.2 扩展 `tests/test_db_checkers.py`

主从：
- 正常（IO=Yes/SQL=Yes/延迟=12）→ 3 项均输出，verdict=ok，无 fail messages
- IO=No → verdict=fail + 「主从 IO 线程未运行（No）」
- SQL=No → verdict=fail + 「主从 SQL 线程未运行（No）」
- IO=Connecting → verdict=fail + 「主从 IO 线程未运行（Connecting）」
- IO=Yes/SQL=Yes/延迟=NULL → verdict=fail + 「主从延迟不可读」
- 空结果集 → 3 项均不输出，verdict=ok + 「未配置主从复制」

`mysql_up`：
- 正常路径 `prometheus_metrics["mysql_up"] == "1"`，且 `metrics` 里**没有**对应中文键
- 连接失败时 verdict=fail，且 `prometheus_metrics` 无 `mysql_up`

原子指标与去重：
- 单次 `gather()` 同时产出「连接数使用率」+ 两个英文原子 key（断言 `Threads_connected` 只被查一次）
- 三者失败 → 不输出对应 key，verdict=ok，messages 有说明

跨轮速率（注入 `tmp_path`）：
- 上一轮基线 + 本轮值 → `慢查询5分钟增量` = 差分
- 同实例基线但差分 ≤ 0 → key 不输出
- JSONL 不存在 → key 不输出，verdict=ok

### 8.3 扩展 `tests/test_db_models.py`

- `DbCheck()` 新字段默认为空 dict
- `prometheus_metrics` 不参与 `is_ok()` / `has_warning()`

### 8.4 扩展 `tests/test_server_slow_sql_history.py`（S7）

- `_result_row` 落库后 `detail_json` 含 `prometheus_metrics`
- `_db_report_from_rows` 重建出的 `DbCheck.prometheus_metrics` 与原值一致
- **旧行兼容**：`detail_json` 里没有该键时重建为 `{}`，不抛

## 9. 错误处理

| 异常 | 处置 |
| --- | --- |
| `SHOW SLAVE STATUS` 无结果集 | 3 项均不输出；verdict=ok，messages 写「未配置主从复制」 |
| `SHOW SLAVE STATUS` 权限不足 | 同上，messages 写「主从状态查询失败：<异常>」 |
| `Slave_IO_Running='Connecting'` | verdict=fail，messages 写「主从 IO 线程未运行（Connecting）」 |
| `Slave_SQL_Running='No'` | verdict=fail，messages 写「主从 SQL 线程未运行（No）」 |
| IO/SQL=Yes 但延迟=NULL | verdict=fail，messages 写「主从延迟不可读（疑似配置异常）」 |
| `SHOW SLAVE STATUS` 返回多行（多源复制） | 只取第一行（已知限制，§12）；messages 追加「存在 N 个复制通道，仅检查第一个」 |
| `Threads_connected` / `max_connections` / `Slow_queries` 失败 | `_guard` 路径，记 messages，不影响 verdict |
| JSONL 读取失败 / 文件损坏 / 文件不存在 | 静默当作「无基线」，不输出速率 key，不影响 verdict |
| JSONL append 失败（磁盘满） | 静默放弃本次落盘，不影响 verdict，messages 写「指标快照落盘失败」 |

所有失败一律走 AGENTS.md §4.2「单向降级」：单项失败 → 写 messages、跳过该指标，不影响可用性结论。

## 10. 影响文件清单

| 文件 | 变更 |
| --- | --- |
| `iims/core/db_metrics_history.py` | 新增（JSONL 读写，纯函数，收显式 path，约 80 行） |
| `iims/core/db_checkers.py` | 修改：①`_check_mysql` 签名加 `now`（与 `_check_doris` 对齐）并在 `SELECT 1` 成功后内联写 `mysql_up=1`；②新增 `_collect_mysql_slave`（返回失败原因供 `_check_mysql` 决定 verdict）；③扩展 `_collect_mysql_connections` 为一次 `gather()` 同时产出「连接数使用率」+ 两个英文原子 key；④新增 `_collect_mysql_slow_counter`（产「慢查询计数」+ 增量，并落快照）；⑤`_check_mysql` 按 ①②③④ 结果计算最终 verdict |
| `iims/core/db_models.py` | 修改：`DbCheck` 新增 `prometheus_metrics: dict[str, str]` 字段（默认空 dict） |
| `iims/core/config.py` | 修改：新增 `db_metrics_history_path()`（进 `__all__`）+ `DB_METRICS_LOOKBACK_SECONDS` / `DB_METRICS_HISTORY_TAIL_LINES` |
| `iims_server/executor.py` | 修改：`_result_row` 写入、`_db_report_from_rows` 读出（`or {}` 兼容旧行） |
| `tests/test_db_metrics_history.py` | 新增 |
| `tests/test_db_checkers.py` | 扩展 |
| `tests/test_db_models.py` | 扩展 |
| `tests/test_server_slow_sql_history.py` | 扩展 |
| `docs/2026-09-11-database-metrics-monitoring-design.md` | §6.1 表追加 8 行 + 双轨命名说明；新增 §6.1.x「跨轮差分快照」；新增「指标快照配置」小节（**不**进阈值表） |

> 不需要改：`iims/core/report.py`、`iims/ui/db_models.py`、`iims/ui/main_window.py`（只读 `metrics`，
> 新 key 自动随全量拼接出现）；`pyproject.toml`（新增的是模块，不是子包，无需同步 `packages`）。

## 11. 验收

```bash
.venv/bin/python -m pytest -q -k "db_checkers or db_metrics_history or db_models or server_slow_sql_history"
.venv/bin/python -m pytest -q
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py
```

关键冒烟断言：
- 假驱动返回 `IO=Yes/SQL=Yes/延迟=12` → 报告「关键指标」出现 `主从IO线程 Yes · 主从SQL线程 Yes · 主从延迟 12s`
- 假驱动返回 `IO=No` → verdict=fail + 中文 messages
- 预置 `tmp_path` JSONL（同实例 `slow_queries=1000`，窗口内），本轮返回 `1027` → 出现 `慢查询5分钟增量 +27`
- 服务端往返：`_result_row` → 落库 → `_db_report_from_rows` 后 `prometheus_metrics` 不丢

## 12. 后续可扩展（非本次范围）

- 多源复制（多通道）逐通道采集与展示
- 把 JSONL 模式复用到 Redis 的 `used_cpu_sys/user` 差分（算 CPU 占用率）、Doris 磁盘余量趋势
- JSONL 文件滚动清理（按大小或行数）
- 主从延迟阈值（YAGNI，待真有需求时再做）
- 用 `prometheus_metrics` 对接 Prometheus / 监控导出
