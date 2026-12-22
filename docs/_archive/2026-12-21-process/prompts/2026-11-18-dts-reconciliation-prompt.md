# 数据同步对账（MySQL → TDSQL-C）——实现提示词（2026-11-18）

> **状态：已实现**（2026-11-18 合入 develop）。实现后的真实形态（模块清单 / 架构 /
> 刻意取舍）以设计稿为准：[`docs/designs/2026-11-18-dts-reconciliation-design.md`](../designs/2026-11-18-dts-reconciliation-design.md)。
> 与本提示词的实现差异（均已回写设计稿 §8）：
> 1. **对账窗口改为滚动 24h 两端内缩**（初稿只内缩右边界，会每天留 5 分钟永久缺口——
>    「残余并入下一轮」要字面成立，必须两端同时内缩）；
> 2. 编排层补**单表 try/except**（information_schema 列清单失败折成该表 unknown，
>    不拖垮链路里其余表）；
> 3. 调度跑批**不走审计**（与接口跑批/周报/保留清理同款，无操作者）——
>    约束节「scheduled=True 放行」一句作废，手动动作才写审计（6 个 action 已登记）；
> 4. 自监控键编号 **C8**（项目级 `sync_check_fail:{slug}`）/ **C9**（全局 `sync_check_error`）；
>    触发列名 `sync_check_trigger`（SQLite 关键字 TRIGGER 不可作裸列名）。

> **用途**：投给编码代理的实现提示词，按「无人值守可执行」标准编写——决策点已按
> [规划稿](../plans/2026-11-18-dts-reconciliation-planning.md)建议档拍板（D1: C1–C3 自动 + C4 手动；
> D2: 首版不接腾讯云 API；D3: 不接 alert_engine；D4: 项目级时刻；D5: 独立跑批不进巡检），
> 若决策人改判，先改本提示词对应条目再开工。
> **本文件不含任何凭据**；实现产物（代码/日志/测试）中也不得出现。
> **实现后回写**：定稿设计落 `docs/designs/`，AGENTS.md 能力表补条目、§4 第 4 条挂阈值号。

---

# 需求：数据同步对账——夜间跑批（MySQL 8.4 → 腾讯云 TDSQL-C，DTS 链路）

## 背景与目标

生产 MySQL 8.4 经腾讯云 DTS 同步到 TDSQL-C（MySQL 兼容内核）。IIMS 新增「数据同步对账」能力：
夜间对**上一个自然日**的数据做源/目标双库对账（行数、水位延迟、增量校验和），结果落 SQLite；
Web 页面查看对账结果与历史轮次、手动配置同步链路、手动触发单表全表校验；发现差异按「只报忧」
推飞书 + 邮件。全程只读，绝不写任何被对账的数据库。

## 已核实的事实（实现期直接依据，无需重探）

### 库与协议
- **源**：MySQL 8.4（经 DTS 同步）；**目标**：TDSQL-C MySQL 版——计算层 100% 兼容原生
  MySQL 5.7/8.0，仅 InnoDB；限制 super/shutdown/file 权限，部分 SET 报错——普通
  `SELECT` + `COUNT/MAX/BIT_XOR/CRC32/CONCAT_WS/CAST` 可用，够对账全程使用。
- **DTS 不是 MySQL 原生复制**：源库 `SHOW REPLICA STATUS` 看不到 DTS 进度与延迟——
  **绝不要**把 `db_replication_lag` 口径套到本功能；延迟 = 目标端水位列比对（首版唯一手段）。

### 代码事实（先例与行号）
- 双库只读对比先例：`routes_db_tools._run_compare`（`secretstore.decrypt_secret` +
  `core.db_checkers.open_mysql_connection`，同实例两库只连一次）。
- 夜间跑批先例：`api-call-stats-tick`（scheduler.py cron 03:10）、逐项目隔离、失败写
  `project` 表列 + 全局 `system_health` 键、self_check 项目级/全局双键。
- 项目级时刻调度先例：`weekly_report_*` 五列（迁移 0026）+ interval tick +
  `due_weekly_reports` 纯函数（**照这个，不用 cron**——项目级时刻用 tick 到期判断）。
- 通知先例：`project_notify.send_project_notice(slug, *, conn, subject, text, html_body,
  send_feishu=None, send_email=None)`，双通道独立失败互不阻断，`outcome.sent` 才算已通知。
- 最新迁移 **0032**；新迁移 0033，只在末尾追加。
- 二级导航当前 14 入口（`_project_nav_macro.html:46-61`），注册需三处同步
  （entries / 注释清单与计数 / `_CAPABILITY_PATHS`），守卫 `test_server_web_project_entries.py`。
- DAO 守卫：项目作用域查询 **scope 第一参数、无默认值**（`test_server_memberships.py` 扫描）。

### 对账 SQL 口径（入库口径，直接照抄）
1. **C1 行数**：`SELECT COUNT(*) FROM t`（每表可开关；无 WHERE）。
2. **C2 水位**：`SELECT MAX(<watermark_col>) FROM t`；延迟秒数 = 源MAX − 目标MAX。
3. **C3 窗口校验和**（表达式由 `information_schema.COLUMNS` 自动生成）：
   ```sql
   SELECT COUNT(*) AS cnt,
          BIT_XOR(CRC32(CONCAT_WS('|',
              IFNULL(CAST(col1 AS CHAR), '\x01N'),
              IFNULL(CAST(col2 AS CHAR), '\x01N')  -- 每列 CAST AS CHAR + NULL 哨兵
          ))) AS ck
   FROM t
   WHERE <watermark_col> >= %s AND <watermark_col> < %s
   ```
   - 窗口 = **滚动 24h**：`[目标日 00:00 − 缓冲, 次日 00:00 − 缓冲)`（缓冲 =
     `SYNC_CHECK_LAG_GRACE_SECONDS`(默认 300s)），**源目标同窗口同字面值参数**。
     **两端同时内缩**：窗口连续、不重不漏——目标日尾部 5 分钟的行（同步可能仍在途）
     并入下一轮窗口的开头，把「同步延迟」从「对账差异」里剥出来；只内缩右边界会
     每天留一段 5 分钟的永久缺口（连续性被测试钉住，这是承重口径）。
   - `BIT_XOR` 行序无关，两边不需要 ORDER BY。
   - **NULL 必须哨兵化**（`CONCAT_WS` 跳过 NULL 会碰撞）；**每列显式 CAST AS CHAR**；
     **FLOAT/DOUBLE 列排除**并在结果行 message 写「浮点列不参与校验和」。
   - 哨兵串用常量（如 `\x01N`），源目标同表达式、同连接字符集（两边连接均显式
     `charset='utf8mb4'`）。
4. **C4 全表校验和**：同 C3 表达式去掉 WHERE，仅手动、单表、带超时。

### verdict 口径（对账工具自身结论）
| verdict | 判定 |
| --- | --- |
| `fail` | C1 行数差 ≠ 0，或 C3 窗口行数差 ≠ 0，或 C3 校验和不一致 |
| `warning` | C2 水位差 > `SYNC_CHECK_WATERMARK_LAG_WARN_SECONDS`（默认 600s） |
| `ok` | 全部一致 |
| `unknown` | 表无水位列（仅 C1 可用）/ 查询失败——写中文 message，不用假值冒充 |

链路级连接失败 → run.status=`error`（与 fail 分开，通知文案区分「无法对账」与「发现差异」）。

## 功能需求

### 1. 配置（页面 + 写操作）
- `sync_pair` 链路配置（每项目可多条）：源实例 = 该项目**已启用 MySQL 实例**下拉
  （复用 `db_instance` 表 + `secretstore` 解密通道）；目标连接独立字段
  （host/port/user/**密码密文 AAD 绑 slug**/database，**不进 `db_instance`**——
  目标库不是巡检对象，塞进去会被一键巡检误扫）。
- 表清单：显式配置（每表：表名、水位列可空、行数开关、校验和开关、启用开关）；
  提供「探测」动作——两边各查 `information_schema` 取交集 + 列清单，回填候选
  （探测也走写操作 `check_csrf`，只读 SELECT）。
- 表名/列名白名单字符集校验（`[A-Za-z0-9_$]`，反引号包裹）——配置面同样防注入，
  校验和 SQL 是**白名单式拼接**，不用 ORM。
- 删除链路先备份提示（结果表按 pair 保留历史，链路删了历史轮次仍可追溯）。

### 2. 夜间跑批
- `sync-check-tick` interval 60s + `due_sync_checks` 纯函数（项目级
  `sync_check_enabled`/`sync_check_time`，默认 03:30，错开 02:30 / 03:10）；
  错过不补跑（定时采集同款口径），手动触发兜底。
- 逐链路逐表执行 C1→C2→C3；单表失败只写该表 `unknown` + message，不影响其余表
  （单向降级，§4 第 2 条同款）。
- 落库：`sync_check_run`（每链路一次一）+ `sync_check_table_result`（每表一）；
  两表**追加型，登记 `retention` 两处**（90 天）；若给 `sync_check_table_result`
  加外键级联随 run 删，则明细可不单独登记——实现时定并回写设计稿。
- 项目列 `sync_check_last_run_at` / `sync_check_last_error`（周报同款，失败不重试）。
- self_check 新检查项：项目级 `sync_check_fail:{slug}`（error 或 fail 轮）+
  全局 `sync_check_error`（整轮崩溃），复用 12h 抑制与既有通知通道（C6/C7 同款）。
- 通知：跑批结束 status ∈ {fail, error} 的链路 → `send_project_notice` **聚合一条**
  （只报忧；ok 不发；**手动触发不通知**——结果当场可见）；发送失败不重试、不影响后续链路。

### 3. 页面（`/projects/{id}/sync-check`，二级导航第 15 入口「数据同步对账」）
- 首屏**零目标库查询**（只读 SQLite，api_stats 同款硬约束）。
- 最近一次对账结果卡：链路汇总（status / 表数 / fail / warn）+ 表级明细表
  （表名、源/目标行数与差值、窗口行数、校验和一致、水位差秒、verdict、说明）；
  verdict 上色沿用青/琥珀/红。
- 历史轮次列表（最近 N 次可展开单次）。
- 写操作（`check_csrf` + `EDIT_PROJECT`）：链路保存/删除、探测、立即对账
  （选链路可全跑，单表 C4 全表校验和）；读 `VIEW_REPORTS`；异常折成中文 flash 不 500。
- 口径脚注（逐字进模板，测试钉住）：窗口含 300s 延迟缓冲、浮点列不参与校验和、
  无水位列表仅行数对账、延迟 ≠ 数据丢失（水位差为 warning）。

### 4. 阈值与迁移
- 阈值唯一来源 `core/config.py`：`SYNC_CHECK_LAG_GRACE_SECONDS = 300`、
  `SYNC_CHECK_WATERMARK_LAG_WARN_SECONDS = 600`（AGENTS.md §4 第 4 条挂号；
  首版不进 `alert_rules`，不接告警引擎）。
- 迁移 0033 `sync_reconciliation`：`sync_pair` / `sync_check_run` /
  `sync_check_table_result` 三表 + `project` 四列（DDL 见规划稿 §4，按
  `_M0026_WEEKLY` 风格写）。

## 约束（违反即 bug）
- 全程只读：对账只发 `SELECT`；`iims/core` 与 `iims_server` 绝不 import Qt；
  面向用户文案一律中文、可操作。
- **测试与冒烟绝不连真实 MySQL / TDSQL-C**：SQL 构造、窗口计算、verdict 判定全走纯函数 +
  假 `fetch_impl` 注入（api_call_stats 先例）；smoke_server 不触发真实对账。
- 凭据不进 argv / 日志 / 模板 / URL；目标库密码项目级密文 AAD 绑 slug，解密后只在内存用一次。
- 不进一键巡检、不进巡检报告、不接 alert_engine（D3/D5 已拍板）；
  不用 `information_schema.TABLES.TABLE_ROWS` 做对账（两边统计口径不同，抹平即 bug）。
- 首屏零目标库查询；写路由全部 `check_csrf`；审计 action 的 user_id/ip 凑齐；
  **调度跑批不走审计**（与接口跑批/周报/保留清理同款，无操作者）。

## 验收标准
1. 到点自动对账昨日窗口，页面可查最近结果与历史轮次；手动「立即对账」当场出结果。
2. 单测全离线全绿：窗口边界与缓冲内缩纯函数、校验和 SQL 构造（NULL 哨兵 / CAST /
   浮点列排除，用固定假列清单钉住）、verdict 判定表逐格、DAO scope 守卫、
   页面脚注逐字、跑批逐链路隔离、self_check 双键、retention 两处登记、通知聚合。
3. 用假数据钉五个场景：全一致 ok / 行数差 fail / 校验和不一致 fail / 水位差 warning /
   无水位列 unknown——五个场景都有表级用例。
4. 目标库不可达时：链路 status=error、中文降级不白屏、项目列 last_error、self_check 可见、
   不影响其它定时任务与其它项目。
5. 首屏零目标库查询；对账结果 90 天保留清理已登记；页面脚注完整。
6. 设计稿落 `docs/designs/`（实现后回写）；AGENTS.md 能力表新增条目、§4 第 4 条挂
   `SYNC_CHECK_*` 号；规划稿 §4「外键级联二选一」回写定稿。
