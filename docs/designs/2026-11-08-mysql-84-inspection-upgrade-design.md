# MySQL 8.4 巡检适配与指标增补设计（一期 + 二期）——设计（规格）

日期：2026-11-08　状态：已定稿，随本提交落地
上游文档：[数据库指标口径](2026-09-11-database-metrics-monitoring-design.md) §6.1/§7、
[v1.1 API 契约](v1.1-api-spec.md)、AGENTS.md §4

## 1. 背景与目标

目标实例从 5.7/8.0 升级到 MySQL 8.4（LTS）后，现有巡检有两处会坏 / 缺位：

1. **8.4 移除了 `SHOW SLAVE STATUS`**（连同旧列名别名），`_collect_mysql_slave`
   的硬编码 SQL 在 8.4 上直接语法错误，主从三项全部失明。
2. **8.4 默认禁用 `mysql_native_password` 插件**，老账号升级后连接失败，报错只有
   驱动原文，用户不知道怎么处置。

同时补两项日常巡检的高价值指标（不引入会破坏 verdict 语义的新故障面）：

- **长事务**（`information_schema.innodb_trx`）+ 回滚段历史队列长度——长事务阻塞
  purge、拖大 undo，是巡检最容易发现的结构性隐患；黄标，不改变 verdict。
- **主从延迟主动告警档**——延迟数值早已进时序（`metric_timeseries`），但
  `alert_engine` 只检测主机三项，DB 侧没有检测通道；本设计补上 DB 检测路径。

**不做的**：错误日志增量（「上次巡检时间」跨桌面/CLI/服务端三形态难统一，另立设计）、
配置漂移（走服务端 `db_tools` 快照 diff，不进巡检引擎）、`db_connections` 的引擎接入
（存量决定，规格 §3 明确不展示，本次不动）。

## 2. 一期（1）：复制探测 8.4 兼容

### 2.1 版本分派

`SELECT VERSION()` 已是既有采集项，分派以它为准（`db_checkers._replica_probe_style`）：

| 版本串 | 判定 | 语句 | 列名 |
| --- | --- | --- | --- |
| 含 `MariaDB`（大小写不敏感） | MariaDB | `SHOW SLAVE STATUS` | 旧三列 |
| MySQL ≥ 8.4（按数字逐段比较，用 `iims.version_tuple` 同款语义） | 新 | `SHOW REPLICA STATUS` | `Replica_IO_Running` / `Replica_SQL_Running` / `Seconds_Behind_Source` |
| 其余（5.7 / 8.0.x）或解析失败 | 旧 | `SHOW SLAVE STATUS` | `Slave_IO_Running` / `Slave_SQL_Running` / `Seconds_Behind_Master` |

- 8.0.22+ 虽然两条语句都支持，但 8.0 继续走旧语句（行为零变化，既有测试不用动）。
- **解析失败默认旧语法**：旧语法覆盖 5.7/8.0/MariaDB，最坏情况是 8.4 上退化为
  「主从状态查询失败」messages（单向降级），不误判复制健康。
- 判定与故障语义不变：IO/SQL 线程非 `Yes` → fail；都 Yes 但延迟 NULL → fail；
  空结果集 = 未配置复制 → 只记 messages。
- 列取值继续走 `_column_positions` + `_column_value`（按列名定位），新列名天然兼容。

### 2.2 prometheus key 不改名

`mysql_slave_status_seconds_behind_master` 等**三个 key 保持旧名**——它们已进
`metric_timeseries`，改名会让趋势曲线断档。8.4 新列名只影响「取值」，不影响「落 key」。

## 3. 一期（2）：认证插件失败文案

`_describe_error` 的最前面加一个分支：异常文本含 `mysql_native_password`
（大小写不敏感）时输出可操作中文处置文案：

> 认证插件不可用：实例已禁用 mysql_native_password（MySQL 8.4 起默认关闭）。
> 处置：把巡检账号改为 caching_sha2_password（ALTER USER … IDENTIFIED WITH
> caching_sha2_password），或在 my.cnf 配 `mysql_native_password=ON` 临时启用。

放在「认证失败」分支**之前**（该错误文本可能同时含 "authentication"）。
只改文案分支，不引入任何新指标、新阈值。

## 4. 二期（1）：长事务预警

### 4.1 采集（`_collect_mysql_long_trx`，`_guard("长事务")` 包裹）

| # | SQL | 用途 |
| --- | --- | --- |
| A | `SELECT COUNT(*) FROM information_schema.innodb_trx` | 活动事务总数（进 prometheus，不进报告卡片） |
| B | `SELECT trx_mysql_thread_id, trx_id, TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS trx_age_seconds FROM information_schema.innodb_trx WHERE trx_started < NOW() - INTERVAL %s SECOND`（参数 = `DB_LONG_TRX_WARN_SECONDS`） | 超时事务清单（服务端算时长，避免客户端时钟漂移） |
| C | `SELECT \`COUNT\` FROM information_schema.innodb_metrics WHERE NAME = 'trx_rseg_history_len'` | 回滚段历史队列长度（purge 滞后信号） |

### 4.2 输出与判定

- `warnings`：B 有行时追加一条（**不改 verdict**，与容量预警同级）：
  「存在 {N} 个长事务（超过 {阈值}s）：最老已持续 {可读时长}（线程 {thread_id}）」
- `metrics`：`长事务` = 「{N} 个（最老 {时长}）」或「无」（B 查询成功才有此行；
  0 是查证过的 0，不是冒充）——复制慢 SQL「证据链」规则的**例外**：`innodb_trx`
  无 digest 表那种容量折叠问题，查询成功即可下结论，权限缺口见 §4.3
- `prometheus`（全部 float，自动进时序）：`mysql_innodb_trx_count` /
  `mysql_long_trx_count` / `mysql_long_trx_oldest_seconds` / `mysql_trx_rseg_history_len`
- A/B/C 任一失败：只记 messages 跳过该子项，互不影响（单向降级）。

### 4.3 口径限制（必须写进报告/设计）

- `innodb_trx` 在巡检账号**无 PROCESS 权限时只见自身事务**——此时「无长事务」
  可能是假阴性。巡检账号建议授予 PROCESS；本期不做权限探测，限制写进设计稿与
  报告口径说明。
- 历史队列长度**只展示不定级**（不设阈值；定级留给主动告警侧的未来指标）。

### 4.4 阈值唯一来源

`core/config.py` 新增 **`DB_LONG_TRX_WARN_SECONDS = 300`**（5 分钟），与
`DB_CONN_WARN_RATIO` 并列登记；设计稿 §7 阈值表与 AGENTS.md §4 同步挂号。
巡检侧黄标与主动告警各管各的（主动告警侧本期不含长事务，见 §5 范围）。

## 5. 二期（2）：主从延迟告警档（DB 检测通道）

### 5.1 数据流（复用既有链路，不改表结构）

```
DbCheck.prometheus_metrics["mysql_slave_status_seconds_behind_master"]（既有）
  → executor._worker 把 db_report 传给 alert_engine.process_alerts_for_run（新参 db_report）
  → check_db_alerts：对每个 check 取 float，按 alert_rules 阈值判档
  → 复用主机侧同一条「抑制判定 → A6 邮件 → create_record」流水线
```

- 线程断（IO/SQL ≠ Yes）**不**走告警引擎：那已经把整轮 verdict 判 fail，走
  轮次异常通知链路——两链路不重复报警。
- **对象标识 `ip` = `host:port`**：同主机多实例（3306/3307）的抑制键
  （scope+ip+metric+level）不会互相吞掉；`alert_records.ip` 是文本列，无格式约束。
- 邮件数值文案：主从延迟格式化为 `{value:g}s`（秒），其余指标维持 `{:.1f}%`——
  格式化收敛到一个 helper，主机循环与 DB 循环共用。
- `result["checked"]` 语义扩为主机数 + DB 实例数（只进日志行）。

### 5.2 阈值与规则页

- `DEFAULT_THRESHOLDS` 新增 **`db_replication_lag`：warning 60s / critical 300s**；
  `METRIC_LABELS["db_replication_lag"] = "主从延迟（秒）"`。
- **值域放宽**：`set_rule` / `set_rules` 的 `0–100` 校验改为**按指标取上限**
  （`db_replication_lag` 上限 86400，其余仍 100）——延迟是秒数不是百分比，300 存不进
  就是坏设计。规则页 `_parse_threshold` 同步按指标取上限；输入框 `pattern` 不变
  （`^\d+(\.\d)?$` 本就放行 300）。
- 规则页 `_RULE_METRICS` 扩为四指标（模板按 `rules_rows` 迭代渲染，表单字段自动跟）；
  代码注释同步改写（旧注释「db_connections 引擎未检查」的口径保留）。
- 错误文案「阈值必须是 0–100 的数字」改为带上各指标实际上限。

## 6. 不变量对照（AGENTS.md §4）

| 红线 | 本设计 |
| --- | --- |
| 容量/预警不改变 verdict | 长事务只写 warnings；延迟告警只产生 alert_records |
| 拿不到的指标不输出 key | 延迟 NULL / 驱动失败 / 权限不足时对应 key 不出现 |
| 单向降级 | 三条新查询各自 `_guard`；告警检测异常不拖垮巡检（executor 已有 try/except） |
| 阈值唯一来源 | `DB_LONG_TRX_WARN_SECONDS` 进 `core/config.py`；`db_replication_lag` 进 `DEFAULT_THRESHOLDS`（唯一支持项目级自定义的档） |
| 行结果可能是字典也可能是元组 | 新查询列名定位全走 `_column_positions`/`_column_value`/`_fetch_scalar` |
| 通道口径不混 | 告警引擎与展示定级互补：报告仍由 `host_verdict`/verdict 决定，引擎只管通知 |

## 7. 测试策略（全部离线，假连接注入）

- **db_checkers**（`tests/test_db_checkers.py`）：`_FAKE_DESCRIPTIONS` 增
  `show replica status`（8.4 真实列序）与 `innodb_trx`（所选三列）；默认 handler 增
  长事务三查询的默认返回（空长事务 / history=261）。新增：8.4 版本走新语句新列、
  MariaDB 版本走旧语句、版本串解析（8.4.6 / 11.4.3-MariaDB / 5.7.44 / 垃圾串）、
  长事务触发黄标不改 verdict、history 长度展示、native_password 文案。
- **alert_engine / 规则页**（既有 `server_conn` 夹具）：DB 触发（60/300 档）、
  抑制窗口生效、规则页四指标渲染、新指标 0–86400 校验与 warn<crit、恢复默认、
  主机三项行为不回归。
- **executor**：`db_report` 传参后告警失败仍不拖垮巡检（已有模式再加一例）。

## 8. 文档同步

1. 数据库指标设计 §6.1（新指标行 + 8.4 语句分派）、§7（`DB_LONG_TRX_WARN_SECONDS`）。
2. AGENTS.md §4.2/§4.5：告警检测范围改为「主机磁盘/内存/CPU + DB 主从延迟」，
   `db_connections` 标注为存量未接入；阈值清单加 `DB_LONG_TRX_WARN_SECONDS`。
3. 本设计稿 §2.2 的 prometheus key 决策，`v1.1-api-spec.md` 无需改（metric 为开放集合）。
