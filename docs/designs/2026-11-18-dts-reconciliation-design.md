# 数据同步对账设计（MySQL → 腾讯云 TDSQL-C，DTS 链路）——设计（规格）

- 日期：2026-11-18（**已实现**，合入 develop 后由提示词回写定稿）
- 上游：规划稿（`../_archive/2026-12-21-process/plans/2026-11-18-dts-reconciliation-planning.md`）（D1–D5 按建议档拍板）、
  实现提示词（`../_archive/2026-12-21-process/prompts/2026-11-18-dts-reconciliation-prompt.md`）
- 状态：已实现（模块清单以本文为准）；决策点见规划稿 §6，实现与规划稿的差异见本文 §8

---

## 1. 是什么

项目级「数据同步对账」：对经 DTS（或任何库级同步工具）同步到 TDSQL-C 的 MySQL 数据，
**夜间跑批**做源/目标双库对账（行数、水位延迟、增量校验和），结果落 SQLite 并在 Web 页面
展示；发现差异按「只报忧」推飞书 + SMTP 双通道聚合通知。**全程只读**（只发 SELECT），
**不进一键巡检、不进巡检报告、不接 alert_engine**（规划稿 D3/D5）。

三个与「直觉」相反、必须知道的事实：

1. **DTS 不是 MySQL 原生复制**：源库 `SHOW REPLICA STATUS` 看不到 DTS 进度与延迟——
   §4.5 的 `db_replication_lag` 口径不适用本模块；延迟的唯一库侧信号是**目标端水位比对**。
2. **对账窗口是滚动 24h**（两端同时内缩缓冲），不是自然日（见 §3——实现期订正了
   提示词的「只内缩右边界」初稿：那会每天留出一段永远没人对账的缺口）。
3. **对账是重查询**（COUNT / 聚合校验和可能扫大表）：独立跑批 + 手动触发，
   塞进巡检轮次会卡死「全局并发 1」的执行器。

## 2. 模块清单（全部已实现）

| 件 | 内容 |
| --- | --- |
| `iims_server/sync_check.py` | 编排 + 纯函数：`reconcile_window`（滚动窗口）/ `quote_ident`（白名单标识符）/ `parse_tables_text`（表清单文本）/ `checksum_columns`（浮点列排除）/ `checksum_sql` / `table_verdict`（verdict 唯一判定）/ `check_pair`（单链路编排）/ `run_pair_manual` / `probe_table_names` / `due_sync_checks` / `run_due_sync_checks`（调度入口）/ `_notify_differences` |
| `iims_server/dao/sync_check.py` | `sync_pair` CRUD（uuid 主键、口令密文 AAD 绑 slug、None=不改语义）+ run/明细读写 + `list_sync_check_projects`（候选）+ 第四组调度列读写；**scope 第一参数无默认值** |
| `iims_server/web/routes_sync_check.py` | `/projects/{id}/sync-check`：页面 + 写操作两段（链路保存/删除、探测、立即对账/全表校验和、调度配置）；**首屏零源/目标库**；模板上下文投影掉 `password_enc` |
| `web/templates/sync_check.html` | 调度卡 / 链路表单卡 / 链路清单卡 / 对账明细卡 / 历史轮次卡 + 口径脚注（测试逐字钉住） |
| 二级导航 | 「数据对账」第 15 入口（`_project_nav_macro.html` 三处同步 + 守卫） |
| `migrations.py` 0033 `sync_reconciliation` | `sync_pair` / `sync_check_run` / `sync_check_table_result` 三表 + `project` 四列（§4） |
| `scheduler.py` | `_sync_check_tick`（60s interval tick，id=`sync-check-tick`）+ 全局兜底键 `sync_check_error` |
| `self_check.py` | C8（项目级 `sync_check_fail:{slug}`，读 `sync_check_last_error`，25h 窗口）+ C9（全局 `sync_check_error`） |
| `retention.py` | `sync_check_run`（started_at）/ `sync_check_table_result`（created_at）各 90 天，两处登记 |
| `core/config.py` | `SYNC_CHECK_LAG_GRACE_SECONDS=300` / `SYNC_CHECK_WATERMARK_LAG_WARN_SECONDS=600` / `SYNC_CHECK_QUERY_TIMEOUT_SECONDS=300.0`（§4 第 4 条挂号，唯一来源） |
| 审计 | `create_sync_pair` / `update_sync_pair` / `delete_sync_pair` / `probe_sync_tables` / `run_sync_check` / `set_sync_check_schedule`（DETAIL_KEYS 已登记，调度跑批不走审计） |
| 测试 | `tests/test_server_sync_check.py`（30 项）+ `tests/test_server_routes_sync_check.py`（16 项）+ 守卫登记（audit_secrets / audit_labels / db 形状 / scope / scheduler / entries / isolation） |

## 3. 对账口径（承重，改前必读）

### 3.1 四层对账（C1–C4）

| 层 | SQL | 触发 | 判定 |
| --- | --- | --- | --- |
| C1 全表行数 | `SELECT COUNT(*)` 两边 | 夜间自动（每表可开关） | 行数差 ≠ 0 → fail |
| C2 水位差 | `SELECT MAX(wm)` 两边 | 夜间自动（有水位列） | lag > 600s 或 **< 0**（目标超前）→ warning |
| C3 窗口校验和 | §3.2 表达式 + `WHERE wm >= %s AND wm < %s` | 夜间自动（有水位列，可开关） | 校验和或窗口行数不一致 → fail |
| C4 全表校验和 | 同 C3 去 WHERE | 仅手动（单表） | 同 C3 |

### 3.2 校验和表达式（白名单式拼接，窗口字面值走参数）

```sql
SELECT COUNT(*) AS cnt,
       BIT_XOR(CRC32(CONCAT_WS('|',
           IFNULL(CAST(`col` AS CHAR), CONCAT(CHAR(1), 'N')), ...))) AS ck
FROM `t` [WHERE `wm` >= %s AND `wm` < %s]
```

- `BIT_XOR` 行序无关（两边不需要 ORDER BY，XOR 交换律）；
- **NULL 必须哨兵化**（`CONCAT_WS` 跳过 NULL，不同 NULL 模式会碰撞）；哨兵用
  `CONCAT(CHAR(1),'N')` 函数而不是字符串字面量（避免转义层歧义）；
- 每列显式 `CAST AS CHAR`；**FLOAT/DOUBLE 列排除**并写进结果行 `excluded_columns`
  （DECIMAL 保留：CAST 定长定点、两边确定）；
- 表名/列名来自用户配置，一律过 `quote_ident` 白名单（`[A-Za-z0-9_$]` + 反引号）——
  **配置面也要防注入**；校验和 SQL 是白名单式拼接，窗口字面值走 `%s` 参数。

### 3.3 滚动窗口（实现期订正，见 §8）

```
window(day) = [day 00:00 − 300s, day+1 00:00 − 300s)
```

- **两端同时内缩**：窗口连续、不重不漏——目标日尾部 5 分钟的行（同步可能仍在途）
  并入下一轮窗口的开头，把「同步延迟」从「对账差异」里剥出来；
- 只内缩右边界会每天留一段 5 分钟的**永久缺口**（提示词初稿的口径错误，已订正）；
- 连续性被测试 `test_window_is_contiguous_without_gap_or_overlap` 钉住；
- 页面脚注逐字：「对账窗口 = 目标日 [00:00 − 5 分钟, 次日 00:00 − 5 分钟)，
  尾部 5 分钟并入下一轮（剥离同步延迟，窗口连续不重不漏）」。

### 3.4 verdict（唯一判定在 `table_verdict`，五场景测试逐格钉住）

| verdict | 判定 |
| --- | --- |
| `fail` | 行数差 ≠ 0，或校验和/窗口行数不一致，或目标端表不存在 |
| `warning` | 水位差 > 600s 或 < 0（目标超前 = 时区/口径异常，也要对人说话） |
| `ok` | 启用的维度全部一致 |
| `unknown` | 所有请求的维度都拿不到（单向降级，不冒充假值——AGENTS §4 第 3 条） |

run 状态：`fail`（有 fail 表）> `error`（链路级无法对账：连接/凭据/密钥/空表清单）> `ok`；
`warning` / `unknown` 计入 `table_warn` 不改 status。「发现差异（fail）」**不是执行失败**：
不进 `sync_check_last_error`（那列只记「无法对账」，self_check C8 读它），差异走通知与页面。

### 3.5 单向降级（AGENTS §4 第 2 条的三层落地）

1. **维度级**：单表的行数/水位/校验和任一查询失败只写该维度失败说明，其它维度照算；
2. **表级**：单表任何未捕获异常（含 information_schema 列查询失败）折成该表 unknown 行，
   绝不拖垮链路里其余表（实现期补的口子——初稿列清单失败会炸整轮）；
3. **链路级**：连接失败 → run error + 项目列；**项目级**：单项目失败写它自己的
   `sync_check_last_error`，不影响其它项目；整轮崩溃 → 全局 `sync_check_error`（C9）。

## 4. 数据模型（迁移 0033 实际形态）

- `sync_pair`：**uuid TEXT 主键**（AAD 的 record_id 必须在加密前确定，db_instance 同款，
  不能用 AUTOINCREMENT）；`source_instance_id` 引用 `db_instance(id)` 但**刻意无外键**
  （删实例不静默带走链路配置，断链在跑批时以中文 error 暴露）；
  `target_password_enc` 项目级密文（AAD 绑 slug，record_id = 行 id）；
  `tables_json` 结构 `[{table, watermark, row_count, checksum, enabled}]`；
  `UNIQUE(scope, name)`。
- `sync_check_run`：`pair_id` **刻意无外键**（链路删除后历史轮次可追溯，
  `pair_name` 冗余列保证可读）；`day INTEGER YYYYMMDD`（与 `log_api_daily.gen_day` 同口径）；
  触发列名是 **`sync_check_trigger`**（避开 SQLite 关键字 `TRIGGER`）；
  status CHECK ∈ {ok, fail, error, running}。
- `sync_check_table_result`：行数/窗口行数/校验和/水位差三组维度列全部可空
  （NULL = 该维度未执行，不是 0）；`checksum_match INTEGER`（NULL = 未做）；
  `excluded_columns` 存浮点列清单。
- `project` 四列：`sync_check_enabled` / `sync_check_time`（默认 03:30）/
  `sync_check_last_run_at` / `sync_check_last_error`——与采集/巡检/周报/接口跑批
  **各记各的**（AGENTS §4.4 第五组）。
- 追加型的两张表**两处登记 retention**（90 天）；`sync_pair` 是配置表不登记。

## 5. 调度与通知

- **调度**：`sync-check-tick` interval 60s + `due_sync_checks` 纯函数三道闸
  （时刻窗口 `(scheduled, scheduled+10min]` / 同日判重 / 候选 = 项目启用 ∧ 对账启用 ∧
  有启用链路）。项目级时刻默认 03:30（错开 02:30 保留清理 / 03:10 接口跑批——
  对账是重查询，同刻叠跑加倍数据库压力）。**错过不补跑**，手动触发兜底。
- **通知（只报忧、手动不发）**：跑批结束 status ∈ {fail, error} 的链路 →
  `project_notify.send_project_notice` 双通道**聚合一条**；ok 不发；手动触发不发
  （结果当场可见）。发送失败不重试、不影响跑批结果。
- **self_check**：C8 项目级（执行失败，25h 窗口）+ C9 全局（整轮崩溃）——与 C6/C7
  同构互补，不合并。

## 6. 凭据与安全

- 源实例复用 `db_instance` 表（`secretstore` 解密，record_id = 实例行 id）；目标库口令
  是 `sync_pair.target_password_enc`（AAD 绑 slug，record_id = 链路行 id）；明文只活在
  core 模型与连接生命周期内；读接口无"顺手解密"；模板上下文投影掉密文字段。
- 全程只读 SELECT；查询超时用 `SYNC_CHECK_QUERY_TIMEOUT_SECONDS=300s`（独立于巡检的 5s，
  COUNT/校验和可能扫大表）。
- 目标端建议使用**只读账号**连 TDSQL-C 只读节点（TDSQL-C 限 super/shutdown/file 权限，
  普通 SELECT 足够）。

## 7. 测试策略（全部离线，绝不连真实 MySQL / TDSQL-C）

- 纯函数：窗口连续性、`quote_ident`、表清单解析、校验和 SQL 形态（哨兵/CAST/浮点排除/
  参数化窗口）、verdict 五场景、水位解析——用假脚本层钉住；
- 编排：假 `_connect` 工厂按 host 分发两侧假连接，一次跑齐 7 表混合场景
  （ok / 行数差 / 校验和差 / 水位差 / 无水位 / 目标缺表 / 全维度失败）+ 全表校验和 +
  连接失败 + 源实例缺失 + 单表隔离；
- 到期三道闸、通知只报忧、逐项目隔离、调度兜底全局键、C8/C9、retention 登记；
- 路由：首屏零连库、脚注逐字、密文落库、口令三态、探测/对账/删除/调度 303+审计、
  viewer 权限矩阵、404；
- 守卫登记：audit_secrets DETAIL_KEYS（6 动作，_run_every_write 真走一遍）、
  audit_labels、db 形状（3 表 3 索引）、scope INTERNAL_ALLOWED（sync_check.py）、
  scheduler job 清单（6 个）、entries（15 入口）、isolation 页面清单（58 条）。

## 8. 实现与提示词/规划稿的差异（均已回写）

1. **滚动窗口**：提示词初稿「窗口 = 昨日 00:00 ≤ wm < 今日 00:00 − 缓冲」只内缩右边界，
   会每天留 5 分钟永久缺口；实现改为**两端同时内缩**的滚动 24h，「残余并入下一轮」
   才字面成立（提示词已标注「唯一实现差异」）。
2. **表级隔离**：编排层补了单表 try/except（列清单查询失败折成该表 unknown），
   提示词未明确到这一层（单向降级的自然延伸）。
3. **审计口径**：调度跑批**不走审计**（与接口跑批/周报/保留清理同款，无操作者）；
   提示词「按 scheduled=True detail 口径放行」一句作废——对账跑批根本不写审计行，
   手动动作才写（6 个 action 已登记 DETAIL_KEYS 并在 _run_every_write 走通）。
4. **自监控编号**：C8（项目级 `sync_check_fail:{slug}`）/ C9（全局 `sync_check_error`）。
5. **触发列名** `sync_check_trigger`（SQLite 关键字 TRIGGER 不可作裸列名）。
6. **外键二选一**：run 与明细都**无外键**、各自登记 retention（flink_check 同款取舍），
   规划稿 §4 的「二选一」在此定稿。

## 9. 刻意不做（本版）

- 不接腾讯云 DTS API（任务状态/延迟）——需 CAM 只读凭据 + TC3 签名，列为 v2
  （规划稿 D2）；首版延迟信号 = 水位差。
- 不进一键巡检、不进巡检报告、不接 alert_engine（D3/D5）；周报 Excel 对账汇总列为 P3。
- 不用 `information_schema.TABLES.TABLE_ROWS` 对账（两边统计采样口径不同，
  只能粗筛不能精确比对——抹平口径即 bug）。
- 无逐实例阈值覆盖：`SYNC_CHECK_*` 三个常量全局一份（core/config.py 唯一来源）。
