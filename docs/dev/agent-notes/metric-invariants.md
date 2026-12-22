# 数据与指标不变量（从 AGENTS.md §4 下沉）

> **这些是不许违反的不变量**，不是可选建议。AGENTS.md 保留总原则与指针，这里保存完整清单。
> 阈值定义与完整口径另见 `docs/designs/2026-09-11-database-metrics-monitoring-design.md`。

---

## 4. 数据与指标的不变量（改指标前必读）

阈值定义与完整口径见[数据库巡检设计文档](../../designs/2026-09-11-database-metrics-monitoring-design.md)
（§6 采集指标 / §7 阈值）。本节只列**不许违反的**——任何"顺手引入新阈值 / 抹平口径差异 /
把派生结论落库"的改动都是 bug。

1. **容量预警不改变 `verdict`**：`warnings` 只是黄标，`verdict='ok'` + 有 `warnings` 仍是「正常」；
   只有连接失败 / FE 节点不存活 / FE Master 数量 ≠ 1（选主失败或脑裂，Doris）才 `fail`。
   Doris SHOW 命令（FRONTENDS/BACKENDS/PROC）列解析统一走 `_column_value`
   （`cursor.description` 列名定位，真实驱动返回元组行）；口径见数据库指标设计 §6.3。
2. **单向降级**：单个指标查询失败只写 `messages` 并跳过该指标，**不影响可用性结论**
   （用 `_guard(messages, "指标名", gather)` 包住每个指标）。
3. **拿不到的指标不要输出该 key**，也不要用 `0` 或假值冒充；展示统一走 `slow_sql_format`
   （**0 = 不可得 → 显示「-」**）。
4. **每类阈值只有一个来源，别处不许复刻**。数据库容量预警阈值只在 `core/config.py`
   （`DB_CONN_WARN_RATIO` / `DB_MEM_WARN_RATIO` / `DB_BE_ALIVE_WARN_RATIO` /
   `DB_LONG_TRX_WARN_SECONDS`（MySQL 长事务，300s 黄标），**不做逐实例覆盖**）；
   主机展示定级只在 `core/host_thresholds.py`（§4.2）；慢 SQL 展示分档只在
   `core/slow_sql_thresholds.py`（1s 黄 / 5s 红，青黄分界复用采集侧
   `DB_SLOW_SQL_DEFAULT_SECONDS` 换算，**5s 是唯一新增数字**）；主动告警默认阈值只在
   `dao/alert_rules.DEFAULT_THRESHOLDS`——**唯一刻意支持按项目自定义的一档**（v1.1.2 起
   `alert_rules` 表覆盖默认值，页面走 `set_rules` 批量接口；`db_replication_lag` 是秒数
   指标，阈值上限按指标放宽到 86400，其余百分比指标仍 0–100）。新增展示型指标**不要**顺手
   引入新阈值；确需新增，必须登记进上述唯一来源并在本条挂上号。
   已挂号：**RocketMQ 展示定级**（2026-11-11 并入）——唯一来源
   `rocketmq_verdict.DEFAULT_ROCKETMQ_THRESHOLDS`（固定、不可按项目覆盖），告警侧只
   **派生登记「纯阈值」指标**（`rocketmq_pod_restarts_delta` / `rocketmq_warning_events_1h` /
   `rocketmq_nodeport_unreachable`）；三类刻意例外：R20 只有 warning 档（设计 A3：业务
   影响未确认不判红，红档走 `r20_business_impact` 事件直发）、`pv_partition_used_pct` /
   `broker_heap_ratio` 是 `warning_only` 封顶黄（黄档走 `verdict.warning_keys` 直发）——
   三者都不进引擎的阈值比较，登记进 `alert_rules` 就会按 critical 发邮件、与卡片分叉
   （照 Flink `checkpoint_duration_ratio` 先例）；引擎读档走
   `alert_rules.get_threshold_or_none`，缺档整档跳过、绝不靠 80.0 兜底。
   已挂号：**K8s 展示定级**（2026-11-12 并入）——唯一来源
   `k8s_verdict.DEFAULT_K8S_THRESHOLDS`（**固定，`k8s_verdict.verdict()` 不接受
   thresholds 参数**：报告三色不随项目漂，主动告警的项目级覆盖只影响邮件、不跟改卡片色）；
   告警侧**派生登记纯阈值指标**（上限见 `alert_rules.METRIC_MAX_THRESHOLDS` 的 k8s 段：
   超配率语义放宽到 1000.0——承诺量可超可分配量，`k8s_pending_seconds` 秒数放宽到
   86400）；`k8s_workspace_limits_pct` **只有 critical 档**，引擎读它的 warning 档必须
   走 `get_threshold_or_none` 缺档跳过、绝不吃 80.0 兜底。K 码判据表 `K_ITEM_PHASE`、
   fail 键集合 `K8S_FAIL_KEYS` 同样只住 `k8s_verdict.py`（P0 项数话一律引用表，
   不许各处写数字）。**引擎全部读档统一走 `get_threshold_or_none`**（2026-11-13 起，
   含主机三指标与 `_threshold_triggers` 共用路径）；`dao.get_threshold`（80.0 兜底）
   已无调用方，仅保留兼容导出。
   已挂号：慢 SQL **跨轮突增**（2026-11-10）——`DB_SLOW_SQL_SPIKE_RATIO`（×3）与
   `DB_SLOW_SQL_SPIKE_MIN_DELTA`（≥5 条）只在 `core/config.py`，判定实现在
   `core/slow_sql_view.py`（本轮 vs 上轮同 digest 次数，数据源 `slow_sql_history`，
   不改 verdict、不写 warnings）；与 Doris 按天口径
   （`DB_DORIS_SLOW_SQL_SPIKE_*`）语义不同，不通用、不横比。
   **2026-12-08 起**：告警侧只**统计命中条数**（`slow_sql_view.spike_count`，判定仍由
   `_trend_of` 单一实现），不再只是「展示文案」——「几条突增值得通知」是另一类数字，
   住 `dao/alert_rules.DEFAULT_THRESHOLDS` 的 `slow_sql_spike_digests`（1 / 3），
   **不得**由 R / Δ 推导，也不得混用。
   已挂号：**慢 SQL 三维告警**（2026-12-08 方案 C）——规模 `slow_sql_count`（既有）、
   严重度 `slow_sql_max_ms`、趋势 `slow_sql_spike_digests`；三个默认阈值唯一来源
   `dao/alert_rules.DEFAULT_THRESHOLDS`，其中严重度**派生**自
   `core/slow_sql_thresholds.SLOW_SQL_WATCH_MS` / `SLOW_SQL_SEVERE_MS`（1s / 5s，
   改红档时告警线必须跟着变，等值守卫 `tests/test_slow_sql_three_dimension_alerts.py`）；
   突增档 1 / 3 是告警判定新字面量。`slow_sql_max_ms` 的口径**按库类型分叉**（2026-12-08
   路径 A）：MySQL 的 `MAX_TIMER_WAIT` 是累计值、只增不减，直接判阈值会让历史尖峰长期挂红，
   因此只在**与上一轮同 digest 的 `max_ms` 严格变大**时产出（`alert_engine._mysql_new_peak_ms`；
   持平视为本轮没有更慢的语句，变小视为重启/truncate 按无基线放行）；Doris 的
   `MAX(query_time)` 本就是窗口值，**不套该过滤**（否则会吞掉「本轮依然很慢」的真实劣化）。
   两者**不横比**，无基线时放行并在邮件注明。四维各自按 `scope+ip+metric+level` 开抑制窗口，
   但同一实例同一轮**合并为一封邮件**（`email_notify.send_slow_sql_grouped_email`，级别取最高）；
   明细快照只挂在 `slow_sql_count` 上（防多份重复）。设计：
   `docs/designs/2026-12-08-slow-sql-three-dimension-alert-design.md`。
   已挂号：**慢 SQL 速率**（2026-12-08 第四维）——`slow_sql_exec_per_hour`（次/小时，
   默认 60 / 600，上限 3600000，同样唯一来源 `DEFAULT_THRESHOLDS`）。**窗口分母**是
   「上一轮巡检开始时间 → 本轮」，唯一来源 `dao/inspection_runs.previous_started_at`
   （按 `id` 倒序取，不按时间比较），采集侧（Doris `window_count`）与告警侧共用同一份，
   不得各算一套。**分子按库类型分叉**：Doris 用采集侧 `SUM(CASE WHEN time >= since ...)`
   ——**不能**用 `COUNT(*)`，那是分析窗口（today/7d/30d）的计数，会让页面展示设置改写告警口径；
   MySQL 用 `slow_sql_history` 上一轮 `count` 差分（回落 / 无上轮则跳过该 digest）。
   窗口 < 0.25h 或一个 digest 都算不出 → 该档不产出（不写 0）。指标只覆盖 TopN，
   不是全库慢查询总数。阈值依据见设计稿附录 A。
   已挂号：慢 SQL **归因判据**（2026-11-19）——`SLOW_SQL_SCAN_SENT_RATIO`（100，高扫描比）、
   `SLOW_SQL_PERSIST_ROUNDS`（3，持续标签）、`SLOW_SQL_ATTRIBUTION_TOP_N`（20，展示条数非阈值）
   只在 `core/config.py`，归因唯一实现 `core/slow_sql_attribution.py`（纯函数）；均为展示型、
   不改 verdict / warnings、不进 alert_rules。AI 生成属展示型增强，默认关闭、不改上述任何口径。
   已挂号：**HTTPS 证书剩余天数**（2026-11-13）——唯一来源
   `dao/alert_rules.DEFAULT_THRESHOLDS` 的 `cert_days_left`（warning 30 是新数字；
   critical 派生 `core/config.py` 的 `CERT_WARN_DAYS`，报告黄标线与告警红线共用
   同一个 7，等值守卫 `tests/test_cert_alerts.py`）。lower-is-worse
   （`value <= threshold`）走 `get_threshold_or_none` 缺档跳过；数据源是内存
   `TargetCheck.cert_days_left`（不读 item_result）；非链路模式「过期 ∧ verdict=fail」
   的目标跳过（轮次异常通知负责该现象），其余 fail 目标照常检测；时序
   scope=`http_target`、scope_id=目标名。设计：
   `docs/designs/2026-11-13-cert-expiry-alerting-design.md`。
   已挂号：**数据同步对账**（2026-11-18，迁移 0033）——唯一来源 `core/config.py` 的
   `SYNC_CHECK_LAG_GRACE_SECONDS`（300，窗口两端内缩缓冲）/ `SYNC_CHECK_WATERMARK_LAG_WARN_SECONDS`
   （600，水位差 warning 档；负值同档）/ `SYNC_CHECK_QUERY_TIMEOUT_SECONDS`（300，对账查询超时）；
   首版不进 `alert_rules`、不接告警引擎（对账是每日一次性结论，差异走只报忧通知）；
   阈值与 verdict 判定唯一实现 `sync_check.table_verdict`，别处不许复刻。
   设计：`docs/designs/2026-11-18-dts-reconciliation-design.md`。
   已挂号：**慢 SQL 告警诊断超时**（2026-11-22，迁移 0037）——唯一来源 `core/config.py` 的
   `SLOW_SQL_DIAG_QUERY_TIMEOUT_SECONDS`（10，告警详情「AI 深度诊断」系统代查证据的
   单条只读查询超时）与 `SLOW_SQL_DIAG_COLLECT_TIMEOUT_SECONDS`（30，采集总预算）；
   超时预算非阈值、不进 `alert_rules`；证据采集是**只读白名单**（EXPLAIN / SHOW /
   information_schema，禁 `EXPLAIN ANALYZE`、禁 `COUNT(*)`），模型**不连库**——证据面
   （EXPLAIN 摘要 / DDL / 索引 / 规模估算）由系统代查并脱敏后才进提示词；诊断
   input_hash 含证据面摘要（证据变了结论必须重算），缓存键用**脱敏后 digest**
   （Doris digest 兜底形态是 SQL 原文）。唯一实现 `iims_server/slow_sql_diagnostics.py`
   （采集）+ `llm/diagnosis.py`（组包校验）。
   已挂号：**慢 SQL 分析窗口**（2026-11-22）——枚举唯一来源
   `core/slow_audit_view.RANGES`（today / 7d / 30d，与实时审计页共用措辞），默认值唯一来源
   `core/config.py` 的 `DB_SLOW_SQL_WINDOW_DEFAULT`（"7d"）；全局存储 = `app_setting` 的
   `slow_sql_window` 键（写入端点 `POST /projects/{id}/instances/slow-sql-window`，
   EDIT_PROJECT + 审计 `set_slow_sql_window`，全局动作 project_id 留空）；executor 现读后
   经 `run_db_inspection(slow_sql_window=…)` → `check_db_instance` 传给采集层，**core 绝不读
   app_setting**。窗口判定（MySQL `LAST_SEEN` 过滤 / Doris 自然日 cutoff）唯一实现
   `core/db_checkers.py`；窗口内 0 条 + 计数器>0 = 「N 天无慢 SQL」正常空态，不是
   「明细不可得」。窗口不是阈值、不进 `alert_rules`。
   已挂号：**职责分离（M2）**（2026-12-01，迁移 0041）——审批有效期唯一来源
   `dao/approvals.DEFAULT_TTL_HOURS`（24h）；近期再鉴别窗口唯一来源
   `web/deps.REAUTH_WINDOW_SECONDS`（300 秒）；"最后一名有效职责人员"的唯一判定
   `dao/global_roles.is_valid_holder` / `count_valid`（有效 = 启用 ∧ 已完成 MFA）。
   三者都是安全策略常量，**不是指标阈值、不进 `alert_rules`**；强制模式开关沿用
   M1 的 `app_setting.mfa_mode`（不新增第二个 RBAC 开关，两套开关必然漂移）。
5. **面向用户的文案一律中文**，且要可操作（如「未安装 PyMySQL 驱动，请先安装：pip install PyMySQL」）。
6. **口径差异必须写进报告**，不要"抹平"。下面按 §4.1-§4.5 分述（指标 → 阈值 → 主机 → 通道 → 巡检/定时 → 趋势/告警）。

### 4.1 数据库指标口径（MySQL / Redis / Doris）

- MySQL 慢 SQL：`performance_schema` 的**分析窗口快照**（2026-11-22 起窗口可全局配置，
  见 §4 第 4 条挂号）：`LAST_SEEN >= 窗口起点` 只淘汰「窗口内不再执行」的死 digest，
  **存留行的 COUNT_STAR / AVG / MAX 仍是实例启动以来累计**（summary 表无窗口内统计）——
  文案的「近 N 天」指"窗口内仍在执行"，不是"窗口内发生的次数"；按**平均耗时**降序。
- 慢 SQL 归因（2026-11-19）：`core/slow_sql_attribution.py` 纯函数，证据来自 SQL 模板文本 +
  MySQL 专属 perf_schema 信号列（`SUM_NO_INDEX_USED` 等）；Doris 无这些信号 → 保持 None
  → 相关标签（缺索引 / 排序临时表）**不输出**，不抹平口径。证据不足标「其他 / 证据不足」，
  疑似类标「疑似…待 EXPLAIN」。AI 建议（默认关闭）只消费脱敏后的查询文本快照，
  结论不影响 `metrics` / verdict / 分档；无证据不臆断、拿不到不冒充。
- Doris 慢 SQL：`__internal_schema.audit_log` 的**分析窗口**（2026-11-22 起与 MySQL
  共用一套窗口枚举且按**自然日对齐**，默认近 7 天；`DB_DORIS_SLOW_SQL_LOOKBACK_DAYS`
  常量已删，被 `core/slow_audit_view.RANGES` 取代）（按**最慢一次**降序）。
  分组键是 `COALESCE(NULLIF(sql_digest,''), sql_hash)`——生产实测 `sql_digest` 可全为空串，
  此时退到「SQL 原文」粒度（**不是模板**，故 `count` 多为 1、趋势键会随参数漂移，
  见 [评估稿](../../designs/2026-11-10-doris-slow-sql-inspection-assessment.md) §9.3）；
  模板用 `MAX_BY(stmt, query_time)` 取自组内最慢那一行，`is_internal=0` 排除 FE 列统计采集。
  **新版本审计表提供**平均耗时 / 返回行数 / 客户端 IP / CPU / 内存峰值 / 扫描字节，
  缺列时按「不可得」降级（旧版本文「Doris 不提供平均耗时与返回行数」已作废）。
  审计日志关闭或查询失败必须写 `metrics["慢SQL"] = "明细不可得：原因"`，
  走既有报告通道**显式说明**，不许让慢 SQL 分区整段消失。
  另有「慢SQL突增」按天分布提示（阈值见 §4.4），只写展示指标与 messages，
  不改 verdict、不写 `warnings`（容量预警徽标口径专用）。
- **`performance_schema_digests_size` 用尽**后新语句被折叠进 `DIGEST IS NULL`，
  明细查询按 `DIGEST_TEXT IS NOT NULL` 过滤正好把它滤掉——所以「0 条明细」**不等于**「没有慢 SQL」。
  只有「表在正常记录 + 没有折叠 + `Slow_queries` 计数器为 0」才写「无」；
  计数器 > 0（**哪怕 `long_query_time` 读不到或为 0**）就必须写「明细不可得（原因）」——
  报告里「慢SQL 无」与「慢查询计数 2616」并排出现是自相矛盾（评审发现）。
  「拿不到」的判定只有一处实现（`slow_sql_format.slow_sql_unavailable_note`，只认「明细不可得」前缀），
  报告分区与 Web 面板都调它；**正常的「N 条（最慢 …）」不得被当成采集故障**（假阳性）。
  处置（`TRUNCATE …events_statements_summary_by_digest` 或调大 `performance_schema_digests_size`）
  必须写进**报告可见的文案**（ok 实例的 `messages` 不会渲染）；系统全程只读、绝不代改库。
- 资源指标一律是**数据库自带口径**（Doris = BE 数据盘余量 + BE 进程内存，**非整机**；
  Redis CPU = 累计秒数，**非占用率**）。
- **表空间统计是估算口径**（2026-11-19）：`TABLE_ROWS` 是存储引擎估算值（information_schema
  统计含缓存延迟，可能与真实行数有偏差），明细只存 TopN（`DB_TABLE_STATS_TOP_N`，
  展示条数非阈值）；表级总占用与「数据容量」同口径（DATA_LENGTH + INDEX_LENGTH），
  两个口径并存、各自展示，不合并；None → 「-」绝不 0 冒充；不进时序、不接告警
  （展示型指标，将来要趋势曲线再按第 4 条挂号）。

### 4.2 主机指标口径与阈值（SSH / agent 两条通道）

- `cpu_usage` 来自 `top -bn1`，是**开机以来均值**而非瞬时值；
  `inode_usage` 与 `disk_usage` **只覆盖根分区**；`over_80_partitions` 才是**全分区磁盘**。
- 阈值**唯一来源**：`iims_server/core/host_thresholds.py`（内存 80%；磁盘 >1T 主机 85%、其余 80%；
  70% 起算警戒档）。`collector/ssh_collector.py` 的 `HOST_DISK_WARN_PERCENT` 是它的**同名别名**。
  页面徽标、对比页红黄牌、HTML 报告与巡检报告的主机分区**全部**走
  `host_thresholds.host_verdict()`；**单指标**上色与该函数对指标的定级一致
  （bad → 红 / watch → 琥珀 / 其余 → 青）。**不要**在任何地方再写一套 80/85/70，
  也**不要**把阈值加进 `core/config.py`。
- `autostart_missing` = **当前运行中、且 `systemctl is-enabled` 明确输出 `disabled`** 的服务；
  `static` / `indirect` / `generated` / `alias` **不算**。命令末尾的 `; true` 是承重的
  （`while read … done` 的退出码会让健康主机被判采集失败，`tests/test_server_ssh_collector.py` 钉着）。
- **主机摘里不再有 `over_threshold` 字段**（早先由执行器落库的派生状态）：结论一律**现算**，
  这样"落盘那份"与"从 DB 重建那份"不可能分叉。
- **主机的启用 / 停用**是服务端事实（`host_assets.enabled`）：停用 = 不采集、不进报告、
  不计入磁盘告警，但历史数据保留（采集端还会再挡一次，不靠"页面不勾"）。
- **SSH 凭据两级回退**：`host_credential` 项目默认 + `host_credential_override` 主机级稀疏覆盖
  （覆盖的密文 AAD 绑 ip）；覆盖坏掉时**不回退**——那会以错误身份登录，比直接失败更糟。
- **SSH 端口（v8 起）两级都有**：项目级默认值 + 主机级覆盖（两列 DDL 默认 22）。
  端口**不是秘密**：不加密、不进 AAD；范围 1-65535 由路由层校验，留空 = 保留现有值
  （端口**永远有值**，没有"清空"语义）。

### 4.3 采集通道与并发

- **两条采集通道共用同一口径**：SSH（`iims_server/collector/ssh_collector.py`）和 agent 上报
  （`web/routes_agent.py` + `agent_collect.py` + `agent_scripts/`）都进同一张 `host_metrics`、
  都调 `collector.parse_metric_output`——**谁都不许另写一份 float / 空输出判定**
  （另写一份必然与 SSH 通道漂移，症状是"同一条命令两种结论"）。
- **采集方式分流只在 `host_collect.dispatch_collection` 一处**：SSH 拨走 `collect_hosts`，
  agent 拨只写"待采槽"（**不碰 `host_metrics`**，所以不占采集锁），停用主机两边都不进。
- **手动 + 定时采集共用一把 `host_collect.COLLECTION_LOCK`**（`host_metrics` 没有唯一索引兜底，
  两路并发会灌重复行）；调度器**只允许单副本**（靠数据目录里的 `scheduler.lock` 挡，
  `--workers` 那层只管得住 uvicorn）。
- agent 令牌**只存 sha256**（明文只在生成那一次响应里出现）；安装命令**刷新即不可再现**。
  `/api/agent/*` 不认 cookie 会话、唯一不调 `check_csrf` 的写路由——**绝不**回退到 cookie。
- **令牌哈希随配置包迁移**（v1.1.4，`host_assets[*]` 的 `agent_token_hash` 两键，非空才写）：
  导入端 `host_dao.restore_token` 还原哈希后，已装 agent（持原明文）在新服务器上直接心跳成功、
  零重装——这是 SSH 凭据"不随包迁移"（密文 AAD 绑 ip）之外**唯一刻意开出的例外**
  （哈希不可逆、不绑本机密钥）。导入语义：overwrite/new 以包为准（同哈希 no-op 保运行时痕迹）、
  merge 只填空、键缺失/为空**绝不清空**本地令牌、哈希被别的 (scope, ip) 占用则跳过+计数不失败；
  还原**不切** `collection_method`（方式由包内主机条目经 `replace_assets` 决定）。
  哈希不受 `include_secrets` 控制、不计入 `contains_secrets`；预览/展示件/审计/日志只许出现计数。
  口径见 [docs/designs/2026-11-08-agent-token-bundle-migration-design.md](../../designs/2026-11-08-agent-token-bundle-migration-design.md)。

### 4.4 巡检与定时（项目级事实）

- **巡检是三合一的**：项目页的「一键巡检」（`POST /projects/{id}/inspect/http`）一次跑齐
  HTTP + 数据库 + 主机，产出一份合并报告。`executor._run_core` 一次调用跑**两个引擎**
  （HTTP 检查项当 `items`、数据库实例当 `db_items`），主机指标另由 `collect_hosts_for_report` 采集。
  `inspection_run.kind` **只决定报告的"主视图"**，不再决定"跑哪个引擎"——
  早先按 `kind` 只跑一个引擎，于是点一键巡检**根本不碰数据库实例**。
- **巡检是全局并发 1**。定时轮次正忙时记录跳过原因，并在 10 分钟宽限窗口内重试。
  调度器根据 `start_run_with_status` 的抢锁结果更新 `inspect_last_run_at`。
  停止请求在采集阶段之间生效，进入告警和报告收尾后返回 409。
- **定时配置**是项目级事实（`project.schedule_enabled` / `schedule_time`）：
  每天到点对**已启用**主机采一次，**服务器在预定时刻没运行就跳过那一次、不补跑**。
  同一个时刻也跑一轮「一键巡检」（`scheduler.runs_due`：HTTP + DB + 主机）。
  两件事共用一份"到点"配置，但 **last-run 各记各的**
  （`schedule_last_*` vs `inspect_last_run_at` / `inspect_last_error`）——共用一列会出现
  "巡检跑了导致今天的采集被跳过"的串台。配置入口有两个（项目页 + 主机监控页）、
  同一个写入端点 `POST /projects/{id}/monitoring/schedule`，卡片 markup 共用
  `web/templates/_schedule_macro.html`。
  **周报定时邮件是第三份独立调度**（迁移 0026，2026-11-13 起）：`weekly_report_*` 五列
  （enabled / day=ISO weekday / time / last_run_at / last_error），配置入口在监控页
  「周巡检报告」卡片（`POST /projects/{id}/weekly-report/schedule`，写入端点在
  `routes_monitoring_forms`）。装配与渲染复用 `weekly_report` / `xlsx_weekly` 纯函数；
  收件人**复用 SMTP 配置的收件人**（刻意不设第二份清单）；窗口 = 上一个完整自然周；
  **失败只记 `weekly_report_last_error` 不重试**（订阅类不适用「只报忧」，但
  「发送失败绝不影响巡检」照旧——tick 全兜底）；错过窗口不补发。
  设计：`docs/designs/2026-11-13-weekly-report-email-design.md`。
  此后还有**第四份**（接口调用聚合，0032，全局 cron 03:10，`api_daily_last_*`）与
  **第五份**（数据同步对账，0033，项目级时刻默认 03:30，`sync_check_last_*`）——
  同一原则：各记各的 last-run、错过不补跑、失败不重试、`self_check` 各有项目级+全局键。
- **服务端自监控**（迁移 0028，2026-11-13 起）：`self_check.py` 每 5 分钟把「库里已有、
  只在页面被动可见」的系统异常（采集失败 / 巡检未成功 / 周报发送失败 / 保留清理失败 /
  告警邮件投递失败）推一条飞书消息——通道是**环境变量 `IIMS_SELF_NOTIFY_WEBHOOK`**
  （D1 拍板：webhook/SMTP 密文都是项目级 AAD 语义，全局凭据存储 v1.3 单独设计；
  未配置时降级为纯落库）。`system_health` 表每检查项一行 upsert（**非追加型，不登记
  `retention._TABLES`**），value_text 语义 =「当前未恢复的异常」（恢复即清空，
  `notified_at` 抑制记录保留）；per key 12h 抑制、**发送失败不写 notified_at**
  （F-04 同款）。**不走 Scope 体系**（系统级全表只读，非 §2.9 的项目作用域查询）。
  结构性盲区如实声明：APScheduler 线程整体死亡时自检 job 同样不跑——调度器活性
  监督是进程外看门狗的事（CLI `iims-server self-check` 退出码 0/1 供脚本当门禁）。
  设计：`docs/designs/2026-11-13-server-self-monitoring-design.md`。
- **定时轮次没有操作者**：`inspection_run.triggered_by` 存 NULL、审计 `user_id` / `ip` 留空
  并以 `detail.scheduled=True` 标记——这是"带 project_id 的审计行必须凑齐 user_id + ip"的
  **唯一例外**（`tests/test_server_audit_secrets.py` 按 detail 标记放行）。
  **刻意不种"系统用户"**：那会让 `iims-server init` 认为库里已有用户而跳过首个超管的创建。

### 4.5 趋势时序与主动告警（v1.1，服务端事实）

- **时序写入时机唯一**：`timeseries.collect_and_store_timeseries` 由 `executor._worker`
  在主机采集与告警检测之后、写报告之前调用；**写入失败绝不拖垮巡检**（try/except 包住，
  单向降级同 §4 第 2 条）。只有 **float** 值才写：主机指标取每台 `summary`、
  数据库取 `DbCheck.prometheus_metrics` 里可解析为 float 的键。
- **慢 SQL 明细不拆进时序**：明细/分档是累计快照 / 窗口口径（§4.1），与瞬时指标混进同一条曲线就是
  口径混合（契约见 `docs/designs/v1.1-api-spec.md`）；**派生 float 量（条数类，如
  `slow_sql_count`）不受此限**，照常适用上一条「只有 float 才写」规则。
- **告警与展示定级互补、不互替**：`host_thresholds.host_verdict()` 判主机整体结论
  （报告 / 页面上色），`alert_engine` 按 `alert_rules`（默认 + 项目级自定义）判**单指标**
  是否触发 warning / critical 并主动通知。检测范围与 `DEFAULT_THRESHOLDS` 对齐：
  主机磁盘 / 内存 / CPU 三项 + 数据库**主从延迟**一项（`db_replication_lag`，单位秒，
  默认 60/300，2026-11 起；数据源 `DbCheck.prometheus_metrics`，对象标识 `host:port`，
  复制线程断不走告警引擎——那已把整轮判 fail，归轮次异常通知链路）；
  + HTTPS **证书剩余天数**一项（`cert_days_left`，warning 30 / critical 派生
  `CERT_WARN_DAYS`，lower-is-worse，2026-11 起；数据源内存 `TargetCheck`，对象标识
  目标名；「过期 ∧ verdict=fail」跳过——轮次异常已负责）；
  `db_connections` 是存量档位，引擎未接入、规则页不展示。
- **MySQL 主从探测语句按 `VERSION()` 分派**（2026-11 起）：MySQL ≥ 8.4 用
  `SHOW REPLICA STATUS` + `Replica_*` 新列名（8.4 移除了旧语句与旧列名别名），
  MariaDB / 5.7 / 8.0.x / 解析失败一律旧语句旧列名；**prometheus key 保持旧名**
  （已进时序，改名断曲线）。8.4 默认禁用 `mysql_native_password`，连接报错含该插件名时
  `db_checkers._describe_error` 输出可操作处置文案。
- **告警状态流转**：`pending → acknowledged → resolved`；读走 `VIEW_REPORTS`、
  写（含批量）走 `RUN_INSPECTION`，JSON API 契约锁定在 `v1.1-api-spec.md`
  （错误格式 `{"error": {"code", "message"}}`，写路由全部 `check_csrf`）。
- **分级保留清理**（`retention.py`）：`metric_timeseries` / `host_metrics` / `slow_sql_history` /
  `flink_check` / `flink_metrics` / `zk_metrics` / `rocketmq_check` / `rocketmq_metrics` /
  `k8s_check` / `k8s_metrics` / `log_error_snapshot` / `log_api_daily`（0032）/
  `sync_check_run` / `sync_check_table_result`（0033）
  90 天、`alert_records` / `inspection_run` 180 天、`audit_log` 365 天；`approval_request`
  （0041）的已终结行（executed/rejected/expired）也按 365 天清理。清理任务先将到期
  的 pending 标记为 expired 并写审计，过期记录按实际到期时间起算。审批表单独清理。
  每天凌晨 2:30 由
  `scheduler` cron 触发，**每批 `_BATCH_SIZE` 行逐批提交**（WAL 下大 DELETE 会长锁阻塞读）；
  `item_result` 靠外键级联随 `inspection_run` 删。**`flink_check` / `rocketmq_check` 的
  `run_id` 刻意无外键**（轮次清理不级联带走它们），所以必须单独登记进 `retention._TABLES`——
  新增"每次巡检写一行"的追加型表时同理，漏登记就是只增不减。90 天后旧轮次的**重建**报告
  不再含这两类分区（与 `slow_sql_history` 同款取舍），磁盘按日文件不受影响。清理审计行没有
  操作者——与定时轮次同一例外口径（project_id 为空的行不要求 user_id + ip）。

7. **行结果可能是字典也可能是元组**（PyMySQL 普通 cursor 返回元组、DictCursor 返回字典）：
   按列名取值用 `db_checkers.cell`（按名优先，非字典行自动回退位置索引）/ `db_checkers.row_field`，**不要**用 `row[index]`；`_row_number` 是 core 内部名，服务端不要 import。

---
