# 数据同步对账（MySQL 8.4 → 腾讯云 TDSQL-C，DTS 链路）规划

- 日期：2026-11-18（初稿；同日按建议档实现，定稿见
  [设计稿](../designs/2026-11-18-dts-reconciliation-design.md)）
- 状态：**已按建议档实现**（D1–D5 见 §6；实现与规划稿的差异由设计稿 §8 承载）——
  初稿只出规划不改代码；实现提示词见
  [`docs/prompts/2026-11-18-dts-reconciliation-prompt.md`](../prompts/2026-11-18-dts-reconciliation-prompt.md)
- 需求原话（2026-11-18）：「mysql8.4 通过 dts 组件同步到腾讯云 tdsql-c 库中，如何进行每日数据对帐检查，
  此功能是否可以增加到 iims 巡检系统中」

> 标签：**【已核实】**＝有官方文档 / 代码行号 / 既有先例引证；**【建议】**＝本稿方案；
> **【待现场确认】**＝需在生产环境核实的环境事实；**【草案】**＝可直接试用的 DDL / SQL 初版。

---

## 0. 结论先行

1. **可以做进 IIMS，且是既有模式的直接套用**：仓库已有三个同构先例——
   `db_tools`（连两个库做只读对比）、`api_call_stats`（夜间跑批 + SQLite 落表 + 看板页 + 手动补算）、
   `weekly_report`（项目级时刻调度五列）。「数据同步对账」= 前者双库连接模式 × 后两者的调度与页面模式。
2. **对账方式分四层（C1–C4，§3）**：行数对账、水位对账、昨日窗口校验和、全表校验和（手动）。
   前三层夜间自动跑批，第四层手动触发——避免对生产库（尤其 TDSQL-C 计费存储）产生不可控扫描压力。
3. **DTS 不是 MySQL 原生复制**【已核实，架构事实】：源库 `SHOW REPLICA STATUS` / `SHOW SLAVE STATUS`
   **看不到 DTS 的同步进度与延迟**（AGENTS.md §4.5 的 `db_replication_lag` 口径只覆盖原生主从）。
   延迟只能走两条路：**目标端水位列比对**（轻、零云依赖）或 **DTS API `DescribeSyncJobs`**（准、但要腾讯云凭据）。
4. **首版不接腾讯云 API（D2 建议档）**：库侧对账不依赖云凭据、对任何同步工具（DTS / Canal / 自建）通用；
   DTS API 查任务状态与延迟列为 v2 增强。这也回避了全局凭据存储问题
   （AGENTS.md self-check D1 先例：全局凭据 v1.3 单独设计）。
5. **不进一键巡检（D5 建议档）**：对账是重查询（COUNT / 聚合校验和），塞进巡检轮次会把
   「全局并发 1」的巡检卡死；独立夜间跑批 + 页面手动触发，与 `api_call_stats` 同款。

---

## 1. 需求与解读边界

「每日数据对帐检查」拆成四个可验证的问题：

| # | 问题 | 对账层 | 结论 |
| --- | --- | --- | --- |
| 1 | 数据有没有丢 / 多？（完整性） | C1 行数、C3 窗口行数+校验和 | 行数差 ≠ 0 → fail |
| 2 | 同步过来的内容对不对？（一致性） | C3 窗口校验和、C4 全表校验和 | 校验和不一致 → fail |
| 3 | 现在同步延迟多大？（时效性） | C2 水位差（v2 加 DTS API） | 水位差 > 阈值 → warning |
| 4 | 同步链路本身还活着吗？ | v2 DTS API 任务状态 | 首版由 C2 间接覆盖（水位长期不动 → warning） |

解读边界：
1. **IIMS 全程只读**：对账只发 `SELECT`，绝不代改数据（§4 第 2 条同源）；
2. **对账不改变巡检 verdict**：巡检轮次、告警引擎、报告主流程零改动——对账是独立分区功能
   （CMDB 式零侵入，不动巡检模块的表结构与判定口径）；
3. **「对帐」≠「DTS 自带校验」**：DTS 数据一致性校验（独立/内置/GTID 三种，官方支持手动触发）
   是一次性任务形态，且结果只在其控制台/API 里；IIMS 做的是**自主、每日、可留痕**的库侧对账，两者互补。

## 2. 技术事实

### 2.1 已核实

| 事实 | 依据 |
| --- | --- |
| TDSQL-C MySQL 版计算层 100% 兼容原生 MySQL 5.7 / 8.0（TXSQL 内核），仅 InnoDB；限制 super/shutdown/file 权限、部分 SET 语句报错 | 腾讯云官方产品文档；普通 `SELECT` + 聚合函数（CRC32/CONCAT_WS/BIT_XOR/MAX）不在限制面内 |
| MySQL 8.4 源端：`SHOW REPLICA STATUS` 旧语句/新语句分派已在仓库实现（`db_checkers`），但**只覆盖原生复制**，不覆盖 DTS | AGENTS.md §4.5 |
| DTS 提供数据一致性校验（三种方式、可手动/自动创建，建议低峰期）与任务状态/延迟查询 API | 腾讯云 DTS 官方文档（来源见文末） |
| 双库只读对比先例：`routes_db_tools._run_compare` 用 `secretstore.decrypt_secret` + `core.db_checkers.open_mysql_connection` 开两个连接，同实例两库只连一次 | iims_server/web/routes_db_tools.py:294-320 |
| 夜间跑批先例：`api-call-stats-tick` cron 03:10、逐项目隔离、失败写项目列 + 全局 `system_health` 键、`self_check` C6/C7 | iims_server/scheduler.py:853-862、:736-766 |
| 项目级时刻调度先例：`weekly_report_*` 五列（迁移 0026）+ interval tick + `due_weekly_reports` 纯函数 | scheduler.py:866-873、migrations.py:863-870 |
| 通知先例：`project_notify.send_project_notice(slug, *, conn, subject, text, html_body, send_feishu, send_email)` 双通道独立失败互不阻断，`outcome.sent` 才写 notified_at | iims_server/project_notify.py:73-89 |
| 密文先例：webhook/SMTP 密码项目级密文 AAD 绑 slug，解密后只在内存用一次 | AGENTS.md「通知」节 |
| 最新迁移 0032 `api_call_stats`；追加型表必须登记 `retention.RETENTION_DAYS` + `_TABLES` 两处 | migrations.py:1094-1096、retention.py:53-73/:102-163 |
| 二级导航注册三处同步（entries / 注释清单与计数 / `_CAPABILITY_PATHS`），守卫 `test_server_web_project_entries.py` | `_project_nav_macro.html:29-61`（当前 14 入口） |

### 2.2 待现场确认（实现前或首次配置时核实，均为**配置**而非代码）

1. **表清单与量级**：同步了哪些表、最大表行数（决定该表是否开「全表行数对账」）；
2. **水位列**：哪些表有可靠的 `update_time`/`create_time` DATETIME 列（窗口校验和的前提）；
   无水位列表只能做 C1（且大表建议关全表行数）；
3. **目标端账号**：TDSQL-C 侧建**只读账号**（权限最小化；TDSQL-C 限制 super 等，
   普通 SELECT 足够）；源端同理用既有巡检只读账号；
4. **时区一致**：DATETIME 字面值比对要求源/目标 `system_time_zone` 一致（配置项核实，页面文案提示）;
5. **DTS 心跳**（可选）：若 DTS 任务配置了心跳表，C2 可升级为「心跳表水位」口径，精度更高。

## 3. 对账口径分层（C1–C4）

| 层 | 内容 | 触发 | 前提 | 代价 |
| --- | --- | --- | --- | --- |
| **C1 行数对账** | 源/目标各 `SELECT COUNT(*) FROM t`，差值 = 源−目标 | 夜间自动（每表可开关） | 无 | 大表慢（InnoDB 全索引扫描）；每表可关 |
| **C2 水位对账** | 源/目标各 `SELECT MAX(wm)`，延迟秒数 = 源MAX−目标MAX | 夜间自动（有水位列的表） | 表有 DATETIME 水位列 | 极轻 |
| **C3 窗口校验和** | 对「昨日窗口」两边各取 `COUNT(*)` + `BIT_XOR(CRC32(...))`，行数与校验和双比对 | 夜间自动（有水位列的表，每表可开关） | 表有水位列 | 中（只扫昨日增量行） |
| **C4 全表校验和** | 同 C3 表达式但无 WHERE（全表） | **仅手动**，单表单次 | 无 | 重；只读账号 + 超时保护 |

**C3 校验和表达式（草案，由 `information_schema.COLUMNS` 自动生成）**：

```sql
SELECT COUNT(*) AS cnt,
       BIT_XOR(CRC32(CONCAT_WS('|',
           IFNULL(CAST(col1 AS CHAR), '\x01N'),
           IFNULL(CAST(col2 AS CHAR), '\x01N'),
           ...  -- 每列 CAST AS CHAR + NULL 哨兵；FLOAT/DOUBLE 列排除并在 message 标注
       ))) AS ck
FROM t
WHERE wm >= '昨日 00:00' AND wm < '昨日 24:00 − 缓冲'
```

要点【已核实为通用 SQL 语义】：
- **BIT_XOR 行序无关**（XOR 交换律）——两边不需要 ORDER BY，行序差异不影响结果；
- **NULL 必须哨兵化**：`CONCAT_WS` 跳过 NULL，不同 NULL 模式会碰撞成同一校验和；
- **每列显式 `CAST AS CHAR`**：规避两边数值/时间类型隐式转换差异；DECIMAL 精度两边需一致（配置时核实）；
- **浮点列（FLOAT/DOUBLE）不参与校验和**并在结果行 `message` 标注「浮点列不参与」（拿不到就不算，不冒充）；
- **窗口 = 滚动 24h、两端同时内缩缓冲**（`SYNC_CHECK_LAG_GRACE_SECONDS`，默认 300s）：
  `[目标日 00:00 − 缓冲, 次日 00:00 − 缓冲)`，源目标同窗口同字面值参数——窗口**连续、
  不重不漏**，目标日尾部 5 分钟的行（同步可能仍在途）并入下一轮窗口的开头，
  把「同步延迟」从「对账差异」里剥出来。**只内缩右边界会每天留出一段 5 分钟的永久缺口**
  （初稿口径错误，实现期订正；连续性被测试钉住）。水位差 = 源MAX − 目标MAX。

**verdict 口径（对账工具自身结论，三色 + 不可得）**：

| verdict | 判定 |
| --- | --- |
| `fail` | C1 行数差 ≠ 0，或 C3 窗口行数差 ≠ 0，或 C3 校验和不一致 |
| `warning` | C2 水位差 > `SYNC_CHECK_WATERMARK_LAG_WARN_SECONDS`（建议默认 600s） |
| `ok` | 全部一致 |
| `unknown` | 表无水位列（只能部分对账）或查询失败——写 `message` 中文说明，不用假值冒充（§4 第 3 条） |

整链路 status = 最差表 verdict（error = 链路级连接失败，单独记 `error` 列）。

## 4. 数据模型（草案，迁移 0033 `sync_reconciliation`）

```sql
CREATE TABLE sync_pair (                 -- 链路配置，非追加型，不登记 retention
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scope TEXT NOT NULL,
  name TEXT NOT NULL,
  source_instance_id INTEGER NOT NULL,   -- 引用 db_instance(id)，复用既有解密通道
  source_database TEXT NOT NULL,
  target_host TEXT NOT NULL,
  target_port INTEGER NOT NULL DEFAULT 3306,
  target_user TEXT NOT NULL,
  target_password_enc TEXT NOT NULL,     -- 项目级密文，AAD 绑 slug（webhook/SMTP 先例）
  target_database TEXT NOT NULL,
  tables_json TEXT NOT NULL DEFAULT '[]',
  -- [{table, watermark_col, row_count: bool, checksum: bool, enabled}, ...]
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT, updated_at TEXT
);
CREATE TABLE sync_check_run (            -- 对账轮次，追加型
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scope TEXT NOT NULL, pair_id INTEGER NOT NULL,
  day TEXT NOT NULL,                     -- 对账目标日 YYYYMMDD
  trigger TEXT NOT NULL,                 -- scheduled / manual
  started_at TEXT NOT NULL, finished_at TEXT,
  status TEXT NOT NULL,                  -- ok / fail / error
  table_total INTEGER NOT NULL DEFAULT 0,
  table_fail INTEGER NOT NULL DEFAULT 0,
  table_warn INTEGER NOT NULL DEFAULT 0,
  error TEXT
);
CREATE TABLE sync_check_table_result (   -- 表级明细，追加型
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL, scope TEXT NOT NULL,
  table_name TEXT NOT NULL,
  source_rows INTEGER, target_rows INTEGER, row_diff INTEGER,
  source_window_rows INTEGER, target_window_rows INTEGER,
  source_checksum TEXT, target_checksum TEXT, checksum_match INTEGER,
  source_watermark TEXT, target_watermark TEXT, watermark_lag_seconds INTEGER,
  verdict TEXT NOT NULL, message TEXT
);
ALTER TABLE project ADD COLUMN sync_check_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN sync_check_time TEXT;        -- HH:MM，默认 03:30
ALTER TABLE project ADD COLUMN sync_check_last_run_at TEXT;
ALTER TABLE project ADD COLUMN sync_check_last_error TEXT;
```

- `sync_check_run` / `sync_check_table_result` 登记 `retention`（90 天，与巡检类数据一致）；
  结果表**无外键级联**口径照 `flink_check` 先例由 retention 单独清理（run 清理时级联带走明细亦可，
  取决于实现——若加外键级联则明细无需单独登记，二选一，实现时定并回写本文）。
  **【已定稿】**实现取「都无外键、两表各自登记 retention 两处」：链路删除后历史轮次仍可追溯
  （run 上冗余 `pair_name`），与 `flink_check` / `log_api_daily` 同款取舍。
- 阈值唯一来源：`core/config.py` 新增 `SYNC_CHECK_LAG_GRACE_SECONDS` / 
  `SYNC_CHECK_WATERMARK_LAG_WARN_SECONDS`（§4 第 4 条挂号；首版不进 `alert_rules`，见 D3）。

## 5. 模块清单与集成点

| 件 | 内容 | 照抄的先例 |
| --- | --- | --- |
| `iims_server/sync_check.py` | 编排 + 纯函数：窗口计算、校验和 SQL 构造、verdict 判定、行装配；连接复用 `open_mysql_connection` | `api_call_stats.py`（编排+纯函数分层） |
| `dao/sync_check.py` | `sync_pair` CRUD + run/明细读写；**scope 第一参数、无默认值** | `dao/log_api_daily.py` |
| `web/routes_sync_check.py` | `/projects/{id}/sync-check`：页面（首屏零目标库）+ 写操作（链路保存/删除、立即对账，`check_csrf` + `EDIT_PROJECT`；读 `VIEW_REPORTS`）；**无独立 JSON 段**（数据在 SQLite，api_stats 先例） | `routes_api_stats.py` |
| 模板 `sync_check.html` | 链路配置卡 + 最近对账结果卡 + 历史轮次 + 口径脚注 | `api_stats.html` |
| 二级导航 | 「数据同步对账」第 15 入口，三处同步 + 守卫测试 | `_project_nav_macro.html` |
| 迁移 0033 | §4 DDL | `_M0026_WEEKLY` 风格 |
| 调度 | `sync-check-tick` interval 60s + `due_sync_checks` 纯函数（项目级时刻，默认 03:30，错开 02:30 保留清理 / 03:10 api-stats） | `weekly-report-tick` |
| self_check | 项目级键 `sync_check_fail:{slug}`（C8）+ 全局键 `sync_check_error`（C9），12h 抑制复用 | api_call_stats C6/C7 |
| 通知 | 跑批发现 fail/error → `send_project_notice` 聚合一条（只报忧；**手动触发不通知**，结果当场可见）；失败不重试、不影响后续项目 | `ops_todo_notify` |
| 审计 | `sync_pair_save` / `sync_pair_delete` / `run_sync_check`，user_id/ip 凑齐 | `recompute_api_stats` |
| 测试 | 纯函数（窗口边界/SQL 构造/verdict）+ fake `fetch_impl` 注入 + 页面夹具用例；**绝不连真实库** | `test_server_api_call_stats.py` |

**刻意不做**（首版）：
- 不进一键巡检与巡检报告（D5）——对账不在轮次内，报告重建口径不适用；周报 Excel 加对账汇总列为 v2；
- 不接 `alert_engine`（D3）——对账是每日一次性结论而非连续指标，与告警引擎的持续检测模式不匹配；
  差异直接走「只报忧」通知；将来若要告警按 `alert_rules.DEFAULT_THRESHOLDS` 派生登记并挂号；
- 不用 `information_schema.TABLES.TABLE_ROWS` 对账——两边统计采样口径不同，只能做粗筛不能做精确比对
  （抹平口径即 bug）。

## 6. 决策点（D1–D5，已按建议档生成提示词；改判需同步改提示词）

| # | 决策 | 建议档 | 备选 |
| --- | --- | --- | --- |
| D1 | 对账深度 | C1+C2+C3 夜间自动、C4 手动 | 只 C1+C2（最轻，无内容级校验）；或 C3 扩到近 7 天滚动窗口 |
| D2 | 腾讯云 DTS API | 首版不接，v2 增强（需 CAM 只读凭据 + TC3 签名，`DescribeSyncJobs` 拿任务状态与延迟） | 首版即接（引入云凭据面，全局凭据存储问题未决） |
| D3 | 告警接入 | 首版不接 `alert_engine`，差异走只报忧通知 | 派生登记 `alert_rules`（须按 §4 第 4 条挂号） |
| D4 | 调度时刻 | 项目级可配（默认 03:30） | 全局固定时刻（多项目同刻会叠重查询） |
| D5 | 形态 | 独立跑批 + 独立页面，不进巡检报告 | 进巡检轮次（会卡全局并发 1，不可取） |

## 7. 风险与口径红线

1. **COUNT(\*) 大表代价**：InnoDB 全索引扫描，千万级表数十秒起——表清单由用户显式配置，
   页面文案提示「大表可关闭全表行数、仅窗口对账」；目标端（TDSQL-C 计费存储）建议用只读节点。
2. **DTS 延迟 ≠ 数据丢失**：窗口右边界内缩缓冲剥离延迟残余（§3）；水位差是 warning 不是 fail。
3. **时区/字符集/精度**：DATETIME 字面值比对要求两边时区一致；校验和表达式每列显式 CAST、
   NULL 哨兵化、浮点列排除——三项都在「表级配置时核实」清单里，不静默兜底。
4. **凭据红线**：目标库密码项目级密文 AAD 绑 slug、解密后只在内存用一次、不进日志/模板/URL/argv；
   对账 SQL 全部白名单式构造（表名/列名白名单字符集校验，防注入——配置面也要防）。
5. **跑批失败与差异是两件事**：连接失败 → run.status=error + 项目列 last_error + self_check；
   差异 → run.status=fail + 通知。两者都进 self_check，但通知文案区分「无法对账」与「发现差异」。

## 8. 分期

- **P1（本提示词范围）**：C1–C3 夜间自动 + C4 手动、链路配置页、对账结果页、通知、self_check、retention、迁移 0033、单测全离线。
- **P2（待 D2 拍板后另开窗）**：腾讯云 DTS API 接入（任务状态/延迟列）、目标端心跳表口径。
- **P3**：周报 Excel 对账汇总分区；C4 分块断点续扫（大表全表校验和）。

## 参考来源

- [腾讯云 DTS 产品简介（数据一致性校验）](https://cloud.tencent.com/document/product/571/18135)
- [腾讯云 TDSQL-C MySQL 版产品页（100% 兼容 MySQL 5.7/8.0）](https://cloud.tencent.com/product/cynosdb)
- [TDSQL-C 使用规范（权限与 SET 限制）](https://tencentcloud.com/zh/document/product/1098/60506)
