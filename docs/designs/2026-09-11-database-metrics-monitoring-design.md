# 数据库指标巡检 —— 设计文档

- 日期：2026-09-11
- 主题：在智能巡检系统（IIMS）桌面应用中，扩展对 MySQL / Redis / Doris 常用指标的巡检能力
- 状态：设计已确认，待实现计划

## 1. 背景与目标

现有 IIMS（Intelligent Inspection Management System）桌面应用每天连接 VPN 后对 46 个 HTTPS 应用做可用性巡检，生成
自包含的 HTML 日报。运维日常还需要确认「数据库是否可用、容量是否健康」，目前
需要手工逐个登录数据库查看。

本设计的目标是：**在既有的每日巡检流程内，增加对数据库（MySQL / Redis / Doris）
的可用性与基础容量巡检，并输出到同一份日报中**，让用户一次操作即可掌握应用与
数据库的整体状况。

## 2. 范围与非目标

经与用户确认，本次设计遵循以下六条边界约束：

1. **形态**：融入现有每日巡检，轻量扩展；不新增独立的实时监控界面或后台常驻。
2. **采集方式**：使用官方驱动直连数据库（MySQL / Doris 走 MySQL 协议，Redis 用
   `redis-py`），不依赖外部 exporter 或中间件。
3. **指标范围**：仅「可用性 + 基础容量」，不做慢查询、性能趋势、告警规则引擎等。
4. **呈现**：同一份日报内新增独立「数据库巡检」分区，界面上是单独一块区域。
5. **凭据**：数据库连接信息保存在本地明文 JSON 中（与 `targets.json` 同目录）。
6. **统计口径**：报告顶部总览的统计仍只计算 HTTP 目标；数据库分区内单独汇总。

**非目标（明确不做）**：

- 不做定时/实时采集与趋势存储；
- 不做告警通知（短信/邮件/IM）；
- 不做数据库写操作、SQL 执行控制台、备份等运维动作；
- 不对单个实例做阈值个性化配置（阈值统一为常量，见第 7 节）。

## 3. 方案选型

在澄清阶段比较了三种实现路径：

| 方案 | 说明 | 取舍 |
| --- | --- | --- |
| **A. 平行镜像模块**（采用） | 在 `core` 下新增一套与 HTTP 巡检平行的 DB 模块（`db_models` / `db_checkers` / `db_engine` / `db_config`），报告与界面做增量扩展 | 回归风险最低；DB 模块边界清晰、可独立测试；与既有代码风格一致 |
| B. 统一抽象 | 把 HTTP 与 DB 抽象为统一的「检查项」接口，共用引擎与模型 | 抽象成本高，需改动大量既有稳定代码，短期收益不明显 |
| C. 最小侵入 | 直接把 DB 探测塞进现有 `checkers.py` / `engine.py` | 会让 `Target` 模型承担异构职责，后续难以维护 |

**结论：采用方案 A。** 理由：在满足「融入每日巡检」这一核心诉求的同时，以最低的
回归风险交付；DB 侧代码自成一套，可独立演进与测试，未来若要扩展 PostgreSQL 等
只需新增一个 checker 分支，不影响 HTTP 巡检。

## 4. 架构与模块划分

沿用现有分层：`iims.core` 为纯 Python（仅标准库 + 第三方纯 Python 驱动，
**严禁 import Qt**）；`iims.ui` 为 PySide6 层。

```
iims/core/
  db_models.py      # 新增：DbInstance / DbCheck / DbInspectionReport + validate_instance
  db_checkers.py    # 新增：按 kind 分派的数据库探测（纯函数 + 可注入依赖）
  db_engine.py      # 新增：并发执行 + 进度回调 + 协作式停止
  db_config.py      # 新增：db_instances.json 读写 + 校验 + 损坏备份
  config.py         # 修改：新增 DB 阈值常量与默认端口
  report.py         # 修改：report 渲染新增可选 db_report 分区
iims/ui/
  db_models.py      # 新增：DbInstanceTableModel（按系统分组，含结果列）
  db_instance_dialog.py  # 新增：新增/编辑数据库实例对话框
  main_window.py    # 修改：改为 QTabWidget（HTTPS / 数据库 两个页签）
  worker.py         # 修改：新增 DbInspectionWorker(QThread)
```

数据流：

```
db_instances.json ──load──> list[DbInstance]
        │
        └─ run_db_inspection(instances, ...) ──ThreadPoolExecutor──> list[DbCheck]
                                                                        │
                          DbInspectionReport <──────────────────────────┘
                                │
                ┌───────────────┴────────────────┐
        report.render_html                   ui.db_models（表格展示）
        （新增「数据库巡检」分区）
```

与 HTTP 巡检的关系：两者相互独立、可分别触发；在主界面上由同一次「一键巡检」
链式执行（先 HTTP 后 DB），共用顶部进度条与状态栏，最终落盘一份合并报告。

## 5. 数据模型（`core/db_models.py`）

与 `core/models.py` 保持同构风格：`@dataclass` + `to_dict` / `from_dict` 容错解析；
复用 `system_of()` / `app_of()` 的「系统名-应用名」命名约定。

```python
@dataclass
class DbInstance:
    name: str                     # 「系统名-实例名」，复用 system_of/app_of
    kind: str                     # 'mysql' | 'redis' | 'doris'
    host: str
    port: int                     # mysql 3306 / redis 6379 / doris FE 9030
    username: str = ""
    password: str = ""
    database: str = ""            # MySQL/Doris 可选；Redis 忽略
    timeout_seconds: float = 5.0
    enabled: bool = True
    note: str = ""

    def to_dict(self) -> dict: ...
    @classmethod
    def from_dict(cls, data: dict) -> "DbInstance": ...   # 缺失字段取默认值

@dataclass
class DbCheck:
    instance: DbInstance
    verdict: str                  # 'ok' | 'fail'
    elapsed_ms: float | None = None
    version: str | None = None
    metrics: dict[str, str] = field(default_factory=dict)  # 指标名→可读值（保序）
    warnings: list[str] = field(default_factory=list)      # 容量预警，不改变 ok
    messages: list[str] = field(default_factory=list)

    def is_ok(self) -> bool: ...
    def has_warning(self) -> bool: ...

@dataclass
class DbInspectionReport:
    started_at: datetime
    finished_at: datetime | None = None
    checks: list[DbCheck] = field(default_factory=list)
    stopped: bool = False

    def ok_count(self) -> int: ...
    def fail_count(self) -> int: ...
    def warn_count(self) -> int: ...
    def total(self) -> int: ...
```

**关键取舍**：`DbCheck.metrics` 采用通用 `dict[str, str]`（指标名 → 已格式化的
可读值），而不是为每种数据库定义专属字段。这样模型与渲染层、界面层都与具体
数据库类型解耦：新增数据库类型时无需改动模型/报告/UI。代价是指标没有强类型，
由 checker 负责格式化并保证顺序。

`validate_instance(instance)`：校验名称非空、`kind` 属于已支持集合、`host` 非空、
`port` 在 1–65535、`timeout_seconds` 为正数、名称在列表内唯一。返回错误信息字符串
（合法时返回空串），供对话框与配置加载共用。

## 6. 采集指标（`core/db_checkers.py`）

统一入口：

```python
def check_db_instance(
    instance: DbInstance,
    now: datetime | None = None,
    _connect=None,      # 依赖注入，便于测试 monkeypatch
) -> DbCheck
```

内部按 `instance.kind` 分派到 `_check_mysql` / `_check_redis` / `_check_doris`。
所有驱动导入与连接调用都放在函数内部（延迟导入），并在顶层 `try/except` 兜底，
将任何异常转换为中文 `messages` 且 `verdict='fail'`——与 `checkers.check_target`
的处理方式一致。

### 6.1 MySQL

| 指标 | 来源 | 说明 |
| --- | --- | --- |
| 可用性 / 版本 | `SELECT 1`、`VERSION()` | 连接成功即 `ok` |
| 连接数使用率 | `Threads_connected` / `max_connections`（`SHOW GLOBAL STATUS/VARIABLES`） | 使用率 ≥ `DB_CONN_WARN_RATIO`（0.8）产生容量预警 |
| 运行时长 | `Uptime` | 格式化为可读时长 |
| 数据容量 | `information_schema.TABLES` 汇总 `DATA_LENGTH + INDEX_LENGTH` | 指定 `database` 时仅统计该库；未指定时汇总当前可见库 |
| 缓冲池占用 | `Innodb_buffer_pool_pages_data` / `Innodb_buffer_pool_pages_total` | 实例**内部**内存占用率（MySQL 侧唯一可得的内存指标），非主机内存 |
| 存活 | `SELECT 1` 成功即 1（`prometheus_metrics["mysql_up"]`） | 连接失败时不输出该 key |
| 主从 IO 线程 | 复制状态探测（语句按版本分派，见下）→ `Slave_IO_Running` / `Replica_IO_Running` | 非 `Yes` → `fail`；未配置复制则不输出 |
| 主从 SQL 线程 | 同上 → `Slave_SQL_Running` / `Replica_SQL_Running` | 非 `Yes` → `fail`；未配置复制则不输出 |
| 主从延迟 | 同上 → `Seconds_Behind_Master` / `Seconds_Behind_Source` | 原值展示；`NULL` 且两线程均 `Yes` → `fail`。**主动告警**走 `alert_engine` 的 `db_replication_lag` 档（默认 60/300 秒，[8.4 适配设计](2026-11-08-mysql-84-inspection-upgrade-design.md) §5） |
| 长事务 | `information_schema.innodb_trx`（`TIMESTAMPDIFF` 服务端算时长） | 持续 ≥ `DB_LONG_TRX_WARN_SECONDS`（300s）→ 黄标（不改 verdict）；无 PROCESS 权限时只见自身事务（假阴性可能，见 8.4 适配设计 §4.3） |
| 回滚段历史队列 | `innodb_metrics` 的 `trx_rseg_history_len` | 只展示不定级（purge 滞后信号） |
| 认证插件失败文案 | 连接异常文本含 `mysql_native_password` | 输出可操作处置文案（8.4 起默认禁用该插件），不引入新指标 |

**主从探测语句按 `VERSION()` 分派**（8.4 适配设计 §2.1）：MySQL ≥ 8.4 用
`SHOW REPLICA STATUS` + `Replica_*`/`Seconds_Behind_Source` 新列名（8.4 已移除旧语句
与旧列名别名）；MariaDB / 5.7 / 8.0.x / 解析失败一律 `SHOW SLAVE STATUS` 旧列名。
**prometheus key 保持旧名**（`mysql_slave_status_seconds_behind_master` 等）——已进
时序，改名会让趋势曲线断档。
| 连接数（原子） | `SHOW GLOBAL STATUS` → `Threads_connected` | 与「连接数使用率」同源一次查询 |
| 最大连接数（原子） | `SHOW GLOBAL VARIABLES` → `max_connections` | 同上 |
| 慢查询计数 | `SHOW GLOBAL STATUS` → `Slow_queries`（自启动累计值） | 与上面的「慢 SQL」来源不同：这是计数器，不是 digest 明细 |
| 慢查询近 5 分钟增量 | 本轮计数 − 快照基线（见下方「跨轮差分快照」） | 无基线/计数回落则不输出 |
| 慢 SQL 跨轮突增提示（2026-11-10 起） | 本轮 digest `count` vs 上一轮（数据源 `slow_sql_history`）；≥3 倍且增量 ≥5 条才触发（`config.DB_SLOW_SQL_SPIKE_*`，AGENTS §4.4 挂号） | 判定唯一实现在 `core/slow_sql_view`（与耗时涨跌独立）；不改 verdict、不写 warnings。与 Doris 按天口径（`DB_DORIS_SLOW_SQL_SPIKE_*`）不通用、不横比。2026-12-08 起告警侧只统计命中条数（`slow_sql_spike_digests`），判定仍复用同一实现 |
| 慢 SQL 四维告警指标（2026-12-08 起，方案 C + 速率） | 规模 `slow_sql_count`（本轮 TopN 明细条数）/ 严重度 `slow_sql_max_ms`（MySQL 取「本轮新增峰值」——与上一轮同 digest 比较、仅在本轮刷新峰值时产出；Doris 取本轮窗口峰值）/ 趋势 `slow_sql_spike_digests`（命中突增的 digest 数）/ 速率 `slow_sql_exec_per_hour`（本轮窗口内 TopN 执行次数 ÷ 窗口小时数，窗口 = 上次巡检间隔） | 四维各自按 `alert_rules` 判定与抑制，同一实例同一轮合并为一封邮件；严重度阈值派生自展示分档（1s / 5s），速率默认 60 / 600 次每小时；MySQL 与 Doris **不横比**；速率的 Doris 分子用采集侧 `window_count`（分析窗口 `COUNT(*)` 不参与，否则展示设置会改写告警口径）。设计：[2026-12-08 三维告警](2026-12-08-slow-sql-three-dimension-alert-design.md) |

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

### 6.2 Redis

| 指标 | 来源 | 说明 |
| --- | --- | --- |
| 可用性 / 版本 | `PING`、`INFO server`（`redis_version`） | `PING` 返回 PONG 即 `ok` |
| 内存使用率 | `INFO memory`：`used_memory` / `maxmemory` | `maxmemory` 为 0（不限制）时只展示用量，不预警；否则使用率 ≥ `DB_MEM_WARN_RATIO`（0.8）预警 |
| 客户端连接数 | `INFO clients`：`connected_clients` | 直接展示 |
| 键数量 | `INFO keyspace`：各 db 的 `keys` 汇总 | 汇总展示 |
| 命中率 | `INFO stats`：`keyspace_hits` / (`keyspace_hits`+`keyspace_misses`) | 有请求时展示百分比 |
| 累计 CPU | `INFO cpu`：`used_cpu_sys` + `used_cpu_user` | **自启动以来的累计秒数**（含后台线程），不是占用率；单次巡检无法求差分 |
| 持久化文件 | `INFO persistence`：`aof_current_size`；未开 AOF 时退 `rdb_last_bgsave_time_sec` | AOF 当前文件大小（或 RDB 最近一次保存耗时），**不作为磁盘余量** |

### 6.3 Doris

| 指标 | 来源 | 说明 |
| --- | --- | --- |
| 可用性 / 版本 | `SELECT 1`、`VERSION()` | 连接成功即 `ok` |
| FE 节点 | `SHOW FRONTENDS` | 展示 Alive 数 / 总数；存在非 Alive 节点 → `fail` 并在 messages 说明 |
| FE Master | `SHOW FRONTENDS`：`Role` / `IsMaster` | 展示 Master 主机名；0 个（选主失败）或多个（脑裂）→ `fail`。兼容两代列型（`Role` 直写 MASTER / `IsMaster=true`）；整份结果两列都取不到 → 无法判断，静默跳过不影响 verdict |
| BE 节点 | `SHOW BACKENDS` | 展示 Alive 数 / 总数；BE 可用率 < `DB_BE_ALIVE_WARN_RATIO`（0.8）→ 容量预警 |
| 数据容量 | `information_schema` 汇总 | 与 MySQL 同法；若账号无 `information_schema` 权限导致查询失败，仅跳过该指标并写入 `messages`，不影响可用性结论 |
| 剩余磁盘 | `SHOW BACKENDS`：`AvailCapacity` | 取所有 BE 中**最紧张**的一台；多台时标注 `/ N 台 BE`。BE 数据盘余量，非整机磁盘 |
| 磁盘使用率 | `SHOW BACKENDS`：`UsedPct` | 取最大值（口径为「所有磁盘中最高的那个盘」），标注「单盘最高」 |
| BE 内存 | `SHOW BACKENDS`：`MemUsed` | 取最小值（最吃紧的 BE 进程内存），按 bytes 展示 |
| CPU 核心 | `SHOW BACKENDS`：`CpuCores` | 取最大值；静态配置，仅作上下文，**不代表负载** |
| BE 回收站 | `SHOW BACKENDS`：`TrashUsedCapacity`（老版本拼写 `TrashUsedCapCacity` 一并兼容） | 取最大值（最占盘的一台）；展示型、无阈值。回收站挤占数据盘配额，是磁盘「没满却写不进」的常见根因 |
| 不健康 Tablet | `SHOW PROC '/statistic'`（需 `ADMIN_PRIV`，权限不足走单向降级） | 跨库求和 `UnhealthyTabletNum` / `UnhealthyNum`（哪个在用哪个）；只有老版 `HealthyNum` 列时用 `TabletNum − HealthyNum` 派生；列集里没有任何健康列（如 3.x 文档列型）→ 不输出。求和只累加 `DbId` 为整数的行（排除末尾 Total 汇总行，否则翻倍）。> 0 → `warnings` 黄标（副本补齐是瞬常态），不改变 `verdict` |
| 慢 SQL | `__internal_schema.audit_log` | 按 `sql_digest` 聚合近 `DB_DORIS_SLOW_SQL_LOOKBACK_DAYS`（7）天的慢查询，只统计成功状态（`EOF`/`OK`）的查询语句，按最慢耗时降序取 `DB_DORIS_SLOW_SQL_TOP_N` 条；命中为性能预警（`warnings`），不改变 `verdict` |

Doris 通过 MySQL 协议访问（FE 查询端口默认 9030），因此复用 `PyMySQL` 驱动，
不引入额外依赖。

**Doris 的 fail 条件**（比容量预警更硬的元数据/可用性故障，共三类）：
连接失败、FE 存在非 Alive 节点、FE Master 数量 ≠ 1。其余一切（BE 可用率、
不健康 Tablet、慢 SQL）都只是黄标或展示，不改变 `verdict`。

**SHOW 命令列解析的行型口径**（2026-11 一期修复）：真实 PyMySQL 默认 cursor 返回
**元组行**，`row_field` / 按名直取对它一律取不到值——所有 Doris SHOW 命令
（`SHOW FRONTENDS` / `SHOW BACKENDS` / `SHOW PROC`）与 MySQL `SHOW SLAVE STATUS`
统一走「`cursor.description` 建「列名小写 → 下标」映射 + `cell()`（名优先、非字典行
回退下标）」，实现只有 `_column_value` 一处。此前「扫描行里第一个布尔值」的 Alive
兜底已删除：`IsMaster` / `Join` 等布尔列排在 `Alive` 前面时会取错列，把健康集群
误判成 FE 大面积掉线。列缺失/无法判断时该指标不输出、不冒充 0（§6.3 各行同此口径）。

**资源指标（CPU / 内存 / 磁盘）的来源与边界**：

- 这些指标一律取**数据库自带**口径，不引入 SSH / exporter / 主机侧采集；
- 只有 Doris 能在协议内给出**真实磁盘余量**（`AvailCapacity`）；Redis 给不到主机
  磁盘，MySQL 既给不到磁盘也给不到主机内存与 CPU；
- 拿不到的指标**不输出该 `metrics` 键**（报告中「关键指标」自然不显示），
  不使用 0 或「-」伪装成已采集；
- 这些是展示型信息，**不新增预警阈值**——容量预警仍然只由
  `DB_CONN_WARN_RATIO` / `DB_MEM_WARN_RATIO` / `DB_BE_ALIVE_WARN_RATIO` 产生；
- 主机级 CPU / 内存 / 磁盘需要 OS 侧采集（如 SSH 或 node_exporter），不在本设计范围。

**MySQL 慢 SQL 的边界（digest 表会满：「拿不到」≠「没有」）**：

- 明细来自 `performance_schema.events_statements_summary_by_digest`（自实例启动以来的
  累计快照）；阈值取实例的 `long_query_time`，读不到时回退 `DB_SLOW_SQL_DEFAULT_SECONDS`，
  明细按 `AVG_TIMER_WAIT` 降序取 `DB_SLOW_SQL_TOP_N` 条，计数按 `MAX_TIMER_WAIT` 与阈值比较；
- digest 表容量由 `performance_schema_digests_size`（默认 10000）限制。**表满之后**，MySQL
  把新 digest 的统计全部累加到 index 0 那一行（`DIGEST` / `DIGEST_TEXT` 均为 NULL、
  `Performance_schema_digest_lost` 递增，见 perfschema/`pfs_digest.cc`），而明细查询按
  `DIGEST_TEXT IS NOT NULL` 过滤，正好把这一行滤掉——只看明细会得出「慢 SQL 无」的
  **假阴性**（实测现场：实例累计慢查询 2616 条，报告却写「无」且 TopN 分区整段消失）；
- 采集侧因此一次查出四个事实（`_DIGEST_SCAN_SQL`）：慢 digest 条数、digest 表总行数、
  被折叠的语句数与其中最大耗时（外加 `Performance_schema_digest_lost`）。**只有**「表在正常
  记录、没有折叠、且 `Slow_queries` 计数器为 0」时才写「无」；否则写「明细不可得（原因）」
  并在 `messages` 记一条中文说明（含处置建议）——不可得**绝不**用 0/「无」冒充；
- **计数器 > 0 就是"有慢查询"**，此时哪怕 `long_query_time` 读不到 / 为 0（本次用的是兜底阈值）
  也不能写「无」——`long_query_time = 0` 时 `Slow_queries` 会计入所有语句，两种口径无法比对，
  于是写「明细不可得（阈值不可用，累计计数 N 条）」并说明原因。报告里「慢SQL 无」与
  「慢查询计数 2616」并排出现是自相矛盾的（评审发现）；
- 有明细但表已满（采集不完整）时，折叠条数**必须进指标值**
  （`N 条（最慢 X，另有 M 条被折叠）`）：只写 `messages` 等于没写——`_db_notes` 对 `ok` 实例
  不渲染 `messages`；
- 报告侧：明细不可得时**不再整段静默**——「慢 SQL」分区照样渲染并输出一行说明，
  判定只有一处实现（`iims/core/slow_sql_format.slow_sql_unavailable_note`，只认「明细不可得」
  前缀；桌面端「慢 SQL Top10」面板共用它，**正常的「N 条」不得被当成采集故障**）；
- 处置（**手工**，系统全程只读、绝不代改库）：
  `TRUNCATE performance_schema.events_statements_summary_by_digest;` 或调大
  `performance_schema_digests_size`（需重启）。这段处置必须写在**报告里可见的文案**中
  （ok 实例的 `messages` 不会渲染）。

**Doris 慢 SQL 的边界**（与 MySQL 侧口径不同，报告中会标注来源）：

- 数据源是审计日志表，**Doris 默认未开启审计**（需 `set global enable_audit_plugin = true`）；
  读不到该变量或表不存在/无权限时，只记 `messages` 并跳过该指标，不影响可用性结论；
- 审计日志表按天分区、默认保留 30 天，故「执行次数/扫描行数」是**窗口内**的值，
  而非 MySQL 那种自实例启动以来的累计值；
- 审计日志**不记录平均耗时与返回行数**，因此 `avg_ms`、`rows_sent` 保持 0，
  报告与界面统一显示为「-」（含义为「该数据库不提供该指标」），不得显示为 0；
- `first_seen`/`last_seen` 为该窗口内的首次/最近一次执行时间。

> **展示层口径**（采集口径不变，但页面/报告上看到的数字不是原样照搬）：
> MySQL 的 `count` / `rows_examined` / `rows_sent` 是**实例启动以来**的累计快照，
> 慢 SQL 监控页把它们换算成**窗口内增量**（相邻观测正差之和；计数回落视为实例重启）
> 再展示，**不是**把各轮的累计值相加；Doris 的窗口值则取最近一次观测。
> 完整规则见[慢 SQL 展示重构设计](2026-09-27-slow-sql-presentation-design.md) §8.3.1。
> 单次观测（缺基线）算不出增量 → 显示「-」，**不得**把累计值冒充成窗口值。

**指标呈现约定**：每条 `metrics` 的键为中文指标名（如「连接数使用率」），值为已
格式化的短字符串（如「42/100（42%）」）。`warnings` 中的容量预警为人类可读中文
句子（如「连接数使用率已达 85%，接近上限」），用于在报告/表格中以黄色标注，但
**不改变 `verdict`**（容量预警仍算 `ok`）。

> **双轨命名**：`DbCheck.metrics` 的键一律是中文展示名（报告/UI 直接拼接展示）；
> 需要 Prometheus 风格英文名的指标另存于 `DbCheck.prometheus_metrics`
> （仅落库/另存，不参与展示、不影响 verdict）。名字以官方 exporter 为准——
> `max_connections` 属 `SHOW GLOBAL VARIABLES`，故为 `mysql_global_variables_max_connections`。

## 7. 配置持久化与阈值常量

### 7.1 实例配置（`core/db_config.py`）

- 存储路径：`DATA_DIR / "db_instances.json"`（与 `targets.json` 同目录）。
- 文件结构：JSON 数组，元素为 `DbInstance.to_dict()` 的结果；默认内容为空数组。
- 复用 `config.py` 的既有模式：
  - 目录缺失时 `ensure_dirs()` 自动创建；
  - 解析失败/结构非法时，把损坏文件备份改名（`*.corrupt-<时间戳>.json`）并静默
    回退为空列表，同时通过 `load_instances_with_status()` 返回 `(instances, recovered)`
    标志，供界面弹窗提示；
  - 保存采用「写临时文件 + 原子替换」，避免中途失败损坏配置。
- 对外 API：`load_instances_with_status()`、`load_instances()`、`save_instances(...)`。

> 安全说明：按用户确认，连接信息（含密码）以明文存储在本地 JSON。设计上通过
> 「界面表格不显示密码列、报告不输出密码」降低意外泄露面；不在本设计内引入加密
> 或系统钥匙串（如需可作为后续独立增强）。

### 7.2 阈值常量（`core/config.py` 新增）

```python
DB_DEFAULT_TIMEOUT_SECONDS = 5.0
DB_DEFAULT_CONCURRENCY = 4
DB_CONN_WARN_RATIO = 0.8        # MySQL 连接数使用率预警阈值
DB_MEM_WARN_RATIO = 0.8         # Redis 内存使用率预警阈值
DB_BE_ALIVE_WARN_RATIO = 0.8    # Doris BE 可用率预警阈值
DB_LONG_TRX_WARN_SECONDS = 300  # MySQL 长事务预警阈值（事务持续秒数，黄标不改 verdict）
DB_DEFAULT_PORTS = {"mysql": 3306, "redis": 6379, "doris": 9030}
```

阈值统一为常量、不做逐实例覆盖，以保持轻量与实现简单（YAGNI）。

### 7.x 慢 SQL 展示分档（唯一来源：`iims/core/slow_sql_thresholds.py`）

| 档 | 区间（按 `max_ms`） | 色 | 含义 |
| --- | --- | --- | --- |
| `fine` | `< 1000ms` | 青 | 低于慢查询兜底阈值（`DB_SLOW_SQL_DEFAULT_SECONDS = 1.0`） |
| `notice` | `[1000ms, 5000ms)` | 黄 | 慢，用户可感知 |
| `severe` | `≥ 5000ms` | 红 | 严重，可能触发超时 / 连接池耗尽 |

青/黄分界**不引入新数字**（就是 `DB_SLOW_SQL_DEFAULT_SECONDS` 的毫秒换算）；
`5000ms` 是唯一新增数字。**分档只影响展示，不参与 `verdict`**。
页面徽标与报告**一律**走 `slow_query_tier()`，任何地方都不许再写一套 1000/5000。

## 8. 巡检引擎（`core/db_engine.py`）

与 `core/engine.py` 同构，但更精简：

```python
def run_db_inspection(
    instances: list[DbInstance],
    concurrency: int = DB_DEFAULT_CONCURRENCY,
    should_stop: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int, DbCheck], None] | None = None,
) -> DbInspectionReport
```

- 使用 `ThreadPoolExecutor` 并发执行；默认并发 4（数据库连接相对昂贵，低于 HTTP
  的 8）。
- 不做分批与批间 `sleep`（DB 实例数量远小于 HTTP 目标，且单次连接已带超时）。
- 单实例异常由 `_guard` 兜底转换为 `fail`，保证单点失败不中断整轮。
- `should_stop` 为协作式停止：不再提交新任务，等待已提交任务自然结束。
- 结果按输入顺序排序后写入 `DbInspectionReport.checks`。
- `stopped=True` 时同样遵循「不落盘报告」的既有约定（由 UI 层判断）。

## 9. 报告集成（`core/report.py`）

扩展渲染函数，新增**可选**参数（缺省 `None`，保持既有行为完全不变）：

```python
def render_html(report, db_report: DbInspectionReport | None = None) -> str
def write_html_report(report, db_report: DbInspectionReport | None = None, reports_dir=None) -> Path
```

> **报告格式**：原设计同时产出 Markdown 与 HTML 两份报告。后续按用户要求**去掉了
> Markdown**——报告统一为自包含 HTML（`YYYY-MM-DD.html`），`render_markdown` /
> `write_report` 已从 `core/report.py` 删除；CLI 的 `--format` 选项一并移除
> （只剩一种格式，选项无意义）。分享文案改为始终解析 HTML。

DB 分区位置：放在 HTTP 部分的「证书预警」之后、页脚之前，标题为「数据库巡检」。

分区内容：

1. **数据库汇总表**（按系统分组，多系统时追加合计行）——列：
   `系统 | 实例数 | 正常 | 异常 | 容量预警`；
2. **数据库巡检明细**（按系统分组，每组一个小标题）——**每实例一张卡片**（2026-09-30 由 7 列
   明细表改来，见[卡片设计](2026-09-30-db-inspection-cards-design.md)）：
   - 卡头：`实例（去系统前缀） · 类型 · 耗时 · 结论徽标`（正常 / 容量预警 / 异常）；
     版本优先作为指标留在网格里，网格里没有该键时才在卡头补一段；
   - 指标网格：`metrics` 的每个键值各占「标签 + 值」两格，**短指标两两并排、长值独占整行**
     （判据：标签 > 7 字或值 > 24 字）；铺排**自动**进行，**不硬编码指标清单**——
     `metrics` 是各 kind 自由拼的中文 key，写死清单会让新增指标从报告里静默消失；
   - 说明：`warnings` 与异常 `messages` 逐条列出（口径不变）；
   - 卡片配色复用既有语义：`ok` 绿、`fail` 红、有 `warnings` 黄；`metrics` 为空时网格显示
     「未采集到指标」（**不得**用 0 冒充，见 §4 第 3 条）。
   为什么不沿用表格：一个实例有 8~12 个指标，全塞进「关键指标」一格会挤成一段没有结构的散文，
   还会把「说明」列压到看不见。

HTML 复用现有 `_HTML_STYLE` 的类（`.summary` / `.sys-title` / `.badge` / `.db-card` 等；
卡片骨架与主机卡片**并列选择器共用同一段规则**），不引入 flex/grid，保证 Qt 富文本预览兼容。
**报告顶部总览不变**（仍只统计 HTTP），DB 汇总仅出现在「数据库巡检」分区内，落实第 2 节第 6 条口径约束。

> 若某轮巡检未启用数据库实例（`db_report is None` 或 `checks` 为空），报告不渲染
> 该分区，保证与旧报告的兼容性。

## 10. 界面集成

### 10.1 页签化主窗口（`ui/main_window.py`）

中央区域改为 `QTabWidget`：

- **页签 1「HTTPS 巡检」**：内容为现有的目标表格 + 历史报告分栏（`QSplitter`）；
- **页签 2「数据库巡检」**：内容为数据库实例表格 + 实例管理按钮，下半部分为
  「慢 SQL Top10」面板（见 10.4）。

顶部的「一键巡检 / 停止 / 进度条 / 状态栏」保持全局共用：点击「一键巡检」后**链式**
执行——先跑 HTTP 巡检，再跑 DB 巡检，进度条按「HTTP 目标数 + 已启用 DB 实例数」
的总量推进并显示当前阶段文案（如「数据库巡检 3/5：…」）。任一阶段请求停止时，
同时向两个 worker 发出停止请求。整轮结束后，若均未停止，则一次性写入**一份合并
报告**（HTTP + DB 分区）。

> 整轮结束后**不自动弹出预览窗口**：报告落盘后在状态栏提示已写入的文件名并刷新
> 历史报告列表，预览由用户在历史列表中按需触发（「预览」按钮 / 双击 / 右键菜单）。

### 10.2 数据库实例表格模型（`ui/db_models.py`）

`DbInstanceTableModel`，风格复刻 `ui/ui_models.py`（按系统分组、分组行统计、
结论行背景色）：

- 列：`名称 | 类型 | 主机:端口 | 用户名 | 结论 | 耗时(ms) | 关键指标 | 备注`；
- **不显示密码列**；
- 分组行显示「系统名（N 实例 · 正常 x · 异常 y）」；
- 提供 `instances()`、`set_instances()`、`update_result()`、`clear_results()`、
  `is_group_row()`、`instance_at()`、`position_at()` 等与 HTTP 模型对称的方法。

### 10.3 实例编辑对话框（`ui/db_instance_dialog.py`）

`DbInstanceDialog`，参照 `target_dialog.py` 风格：

- 字段：名称、类型（下拉：MySQL / Redis / Doris）、主机、端口、用户名、密码
  （`EchoMode.Password`）、库名（Redis 时禁用）、超时、启用、备注；
- 类型切换时自动填充默认端口（来自 `DB_DEFAULT_PORTS`）；
- 确定前调用 `validate_instance()`，非法则就地提示。

### 10.4 慢 SQL Top10 面板（`ui/db_models.py` + `ui/main_window.py`）

数据库页签下半部分是「慢 SQL Top10」面板（上下 `QSplitter`，可拖动调整高度、
可折叠以让出竖向空间）：

- 模型 `SlowSqlTableModel`，列：`SQL 模板 | 库 | 执行次数 | 平均耗时 | 最大耗时 |
  扫描行数 | 返回行数 | 首次出现 | 最近出现`，与报告「慢 SQL TopN」表同一组字段；
- **只读展示**（不可编辑、可选中以便复制 SQL）；SQL 模板列宽有限，悬浮显示完整语句；
- 数据来自 `DbCheck.slow_queries`——采集侧已按 `DB_SLOW_SQL_TOP_N` /
  `DB_DORIS_SLOW_SQL_TOP_N`（均为 10）截断并排好序，**界面不再二次排序或截断**，
  避免界面与报告出现两套口径；
- 交互：选中实例行 → 装载该实例明细；无慢 SQL → 列表清空并提示「本次巡检未发现慢 SQL」；
  提示行区分「共 N 条」与「共 N 条，已列出最慢 10 条」；
  **明细「拿不到」时显示原因，而不是「未发现慢 SQL」**：判据与报告侧同源
  （`slow_sql_format.slow_sql_unavailable_note`，只认「明细不可得」前缀）——否则同一屏的
  「关键指标」列写着「明细不可得」、面板却提示未发现，自相矛盾（评审发现）；
- 整轮巡检结束后，若存在命中慢 SQL 的实例，自动选中第一个并展开列表（放在整轮结束时
  执行，避免巡检过程中反复抢走用户的选中行）；
- 不可得指标沿用 `slow_sql_format` 的约定显示「-」（如 Doris 无平均耗时与返回行数）。

### 10.5 后台线程（`ui/worker.py`）

新增 `DbInspectionWorker(QThread)`，信号与 `InspectionWorker` 对称：

```python
progress  = Signal(int, int, str)   # done, total, name
item_done = Signal(object)          # DbCheck
finished  = Signal(object)          # DbInspectionReport
failed    = Signal(str)
```

`run()` 内部调用 `run_db_inspection`，通过 `on_progress` 转发 `progress`，
并提供 `request_stop()`。

## 11. 错误处理

- **连接失败 / 认证失败 / 超时**：捕获驱动异常 → `verdict='fail'`，`messages` 写入
  面向用户的中文说明（如「连接被拒绝」「认证失败」「连接超时」），`elapsed_ms` 仍
  记录实际耗时。
- **驱动缺失**：延迟导入失败 → `fail`，`messages` 提示「未安装 PyMySQL / redis 驱动」。
- **部分指标查询失败**：不影响可用性结论——`verdict` 仍可为 `ok`，失败项写入
  `messages`，对应指标留空或标注「不可用」。
- **配置损坏**：备份改名 + 回退空列表 + 界面提示（复用既有 `recovered` 模式）。
- **报告写入失败**：`OSError` 弹出警告，不改变已完成的巡检结果展示。
- **单实例异常**：引擎 `_guard` 兜底，不中断整轮。

## 12. 测试策略

沿用既有 `pytest` 与离屏冒烟方式；所有数据库交互在测试中通过 monkeypatch 注入假
连接，**不依赖真实数据库**。

新增测试：

- `tests/test_db_models.py`：`to_dict`/`from_dict` 容错、`validate_instance` 各边界、
  `DbCheck.is_ok()/has_warning()`、报告计数。
- `tests/test_db_checkers.py`：monkeypatch `pymysql.connect` / `redis.Redis`，覆盖
  每种 `kind` 的正常路径、容量预警路径、连接异常路径、驱动缺失路径。
  Doris 另有**元组行**用例组（真实默认 cursor 形状 + 假 `cursor.description`）钉住
  FE Master 唯一性（0/1/多 Master、Role 与 IsMaster 两代列型、列缺失静默跳过）、
  不健康 Tablet（求和排除 Total 行、`HealthyNum` 派生、无健康列不输出、权限降级）、
  BE 回收站（两代列拼写、0 渲染「0 B」、缺列不输出），以及 Alive 统计取 `Alive`
  列本身而非行内第一个布尔值的回归。
- `tests/test_db_config.py`：加载默认空列表、保存/读取往返、损坏文件备份回退。
- `tests/test_db_engine.py`：并发结果顺序、进度回调、`should_stop` 协作式停止、
  单实例异常隔离。

扩展测试：

- `tests/test_report.py`：`db_report=None` 时输出与旧版逐字节一致（兼容性）；
  传入 DB 报告时包含「数据库巡检」分区、汇总与明细表、容量预警着色。
  报告去掉 Markdown 后，原 `test_render_markdown_*` 用例已删除，其中**计数 /
  明细字段 / 各系统汇总数字 / 口径说明**等断言已并入对应 `test_render_html_*`
  用例，避免删渲染器时静默丢失覆盖；断言按 `_flat()` 折叠标签间空白后、
  以「单元格序列」比对（渲染器只在每行首个 `<td>` 前换行，原始空白不可靠）。
- `tests/test_ui.py`：两个页签可切换、DB 表格分组建模、密码列不可见、
  新增/编辑对话框校验；`ReportPreviewDialog` 只渲染 HTML（格式切换已移除）。
- `scripts/smoke_ui.py`：新增离屏检查项（页签存在、DB 表格可渲染、开始/停止联动）；
  历史列表只列 HTML、`.md` 一律忽略，巡检后**不自动弹预览**。

验证命令：

```bash
.venv/bin/python -m pytest -q
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py
```

## 13. 依赖变更

`pyproject.toml` / 打包脚本新增两个纯 Python 依赖（打包友好）：

- `PyMySQL`（MySQL 与 Doris 共用）
- `redis`

## 14. 影响文件清单

| 文件 | 变更 |
| --- | --- |
| `iims/core/db_models.py` | 新增 |
| `iims/core/db_checkers.py` | 新增 |
| `iims/core/db_engine.py` | 新增 |
| `iims/core/db_config.py` | 新增 |
| `iims/core/config.py` | 新增 DB 阈值常量与默认端口 |
| `iims/core/report.py` | 渲染函数新增可选 `db_report` 参数与分区 |
| `iims/ui/db_models.py` | 新增 |
| `iims/ui/db_instance_dialog.py` | 新增 |
| `iims/ui/main_window.py` | 改为页签结构 + 链式巡检编排 |
| `iims/ui/worker.py` | 新增 `DbInspectionWorker` |
| `tests/test_db_*.py` | 新增 |
| `tests/test_report.py`、`tests/test_ui.py`、`scripts/smoke_ui.py` | 扩展 |
| `pyproject.toml`、`scripts/build_app*.sh/.bat` | 新增依赖 |

## 15. 后续可扩展（非本次范围）

- 支持 PostgreSQL / MongoDB 等（只需新增 `db_checkers` 分支）；
- 阈值按实例个性化配置；
- 凭据加密存储（系统钥匙串）；
- 指标趋势留存与基线对比。
