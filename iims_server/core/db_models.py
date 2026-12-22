"""数据库巡检数据模型：实例、单项结果与整体报告的数据结构（dataclass）。

不依赖任何 Qt 符号，仅使用标准库；与 core/models.py 保持同构风格，
并复用「系统名-应用名」命名约定（system_of / app_of）。
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import datetime

from .config import DB_DEFAULT_PORTS

__all__ = [
    "SUPPORTED_KINDS",
    "KIND_LABELS",
    "SlowSqlEntry",
    "DbInstance",
    "DbCheck",
    "DbInspectionReport",
    "validate_instance",
]

#: 支持的数据库类型（与 db_checkers 的分派分支保持一致）
SUPPORTED_KINDS: tuple[str, ...] = ("mysql", "redis", "doris")

#: 类型中文名（仅供界面展示）
KIND_LABELS: dict[str, str] = {"mysql": "MySQL", "redis": "Redis", "doris": "Doris"}


@dataclass
class DbInstance:
    """一个待巡检的数据库巡检。"""

    name: str  # 「系统名-实例名」，复用 system_of / app_of
    kind: str  # 'mysql' | 'redis' | 'doris'
    host: str
    port: int  # mysql 3306 / redis 6379 / doris FE 9030
    username: str = ""
    password: str = ""
    database: str = ""  # MySQL/Doris 可选；Redis 忽略
    timeout_seconds: float = 5.0
    enabled: bool = True
    note: str = ""

    def to_dict(self) -> dict:
        """序列化为可写入 JSON 的字典（含密码，仅落本地明文配置）。"""
        return {
            "name": self.name,
            "kind": self.kind,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "password": self.password,
            "database": self.database,
            "timeout_seconds": self.timeout_seconds,
            "enabled": self.enabled,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DbInstance":
        """从字典还原；缺失字段使用默认值容错，端口缺失时按类型取默认端口。"""
        kind = str(data.get("kind") or "")
        port_raw = data.get("port")
        if port_raw is None or port_raw == "":
            port = DB_DEFAULT_PORTS.get(kind, 0)
        else:
            port = int(port_raw)
        return cls(
            name=str(data.get("name") or ""),
            kind=kind,
            host=str(data.get("host") or ""),
            port=port,
            username=str(data.get("username") or ""),
            password=str(data.get("password") or ""),
            database=str(data.get("database") or ""),
            timeout_seconds=float(data.get("timeout_seconds") or 5.0),
            enabled=bool(data.get("enabled", True)),
            note=str(data.get("note") or ""),
        )


def validate_instance(instance: DbInstance, existing: list[DbInstance] | None = None) -> str:
    """校验单个实例，返回错误信息字符串（合法时返回空串）。

    规则：名称非空；kind 属于 SUPPORTED_KINDS；host 非空；port 在 1~65535；
    timeout_seconds 为正数。existing 给定时额外校验「名称在列表内唯一」——
    校验只对单个实例进行，故唯一性需由调用方提供待比较的列表（编辑场景应传入
    去掉自身后的列表）。对话框与配置加载共用此函数。
    """
    name = str(getattr(instance, "name", "") or "").strip()
    if not name:
        return "名称不能为空"
    if getattr(instance, "kind", "") not in SUPPORTED_KINDS:
        return "类型必须是 MySQL、Redis 或 Doris"
    if not str(getattr(instance, "host", "") or "").strip():
        return "主机不能为空"
    port = getattr(instance, "port", None)
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        return "端口必须是 1~65535 的整数"
    timeout = getattr(instance, "timeout_seconds", None)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or timeout <= 0
    ):
        return "超时时间必须大于 0 秒"
    if existing:
        for other in existing:
            if str(getattr(other, "name", "") or "").strip() == name:
                return "名称已存在，请换一个"
    return ""


@dataclass
class SlowSqlEntry:
    """一条慢 SQL（按 digest 归一后的 SQL 模板）的统计。

    数据来源按数据库类型不同，两者都是**只读快照**，不做跨次差分：
    - MySQL：`performance_schema.events_statements_summary_by_digest` 的累计快照
      （自实例启动以来），因此 `count/avg_ms/rows_*` 是累计值，`first_seen` 有值；
    - Doris：`__internal_schema.audit_log` 在查询窗口内按 `sql_digest` 聚合
      （digest 为空时退到 `sql_hash`），因此 `count/avg_ms/rows_*` 是**窗口内**的值，
      `first_seen/last_seen` 表示窗口内的首次/最近一次执行。

    Doris 审计表的 `avg_query_time_ms` / `return_rows` 等列只有新版本才有，采集侧
    拿不到时 `avg_ms` / `rows_sent` 保持 0（报告以「-」展示）。客户端 IP、CPU 累计、
    内存峰值、扫描字节等增强维度放在 `sources` 里，同样按「不可得则不写」处理。
    数据源可用 `sources` 中的「类型」判断。

    计时统一由采集侧换算为**毫秒**，便于直接展示。
    `sql_template` 是已归一的 SQL 模板（不含真实参数值），只读采集，不执行任何语句。
    """

    sql_template: str = ""
    schema: str = ""
    count: int = 0                  # 执行次数（MySQL COUNT_STAR / Doris 窗口内计数）
    avg_ms: float = 0.0             # 平均耗时（毫秒；Doris 审计日志无此列时为 0）
    max_ms: float = 0.0             # 最大耗时（毫秒）
    rows_examined: int = 0          # 扫描行数（MySQL SUM_ROWS_EXAMINED / Doris scan_rows）
    rows_sent: int = 0              # 返回行数（MySQL SUM_ROWS_SENT；Doris 不可用）
    first_seen: datetime | None = None   # 首次出现
    last_seen: datetime | None = None    # 最近一次出现（Doris 窗口内有值）
    sources: dict[str, str] = field(default_factory=dict)  # 采集来源说明（如 {"类型": "MySQL"})
    # —— 归因证据字段（2026-11-19，追加在末尾以保持既有字段位置顺序不变）——
    # MySQL 来自 performance_schema.events_statements_summary_by_digest 的 SUM_* 累计计数；
    # Doris 审计表无对应口径 → 保持 None（报告显示「-」，归因模块据此不输出相关标签）。
    no_index_used: int | None = None       # SUM_NO_INDEX_USED：未使用索引的执行次数
    no_good_index_used: int | None = None  # SUM_NO_GOOD_INDEX_USED：索引选择不佳的次数
    select_scan: int | None = None         # SUM_SELECT_SCAN：全表扫描次数
    sort_rows: int | None = None           # SUM_SORT_ROWS：排序行数
    tmp_disk_tables: int | None = None     # SUM_CREATED_TMP_DISK_TABLES：磁盘临时表次数
    #: **本轮巡检窗口内**的执行次数（2026-12-08 起）。与 ``count`` 的区别是分母：
    #: ``count`` 是采集侧口径（MySQL 累计 / Doris 分析窗口），本字段只覆盖
    #: 「上一轮巡检 → 本轮巡检」这一段。Doris 由采集侧按 ``since`` 现算；
    #: MySQL 的 summary 表给不出窗口计数（只有累计 COUNT_STAR），由告警侧用
    #: `slow_sql_history` 的相邻两轮差分得到，因此这里恒为 ``None``。
    #: ``None`` = 不可得，**绝不**用 0 冒充（AGENTS §4 第 3 条）。
    window_count: int | None = None

    def source_label(self) -> str:
        """采集来源的可读说明；无来源信息时返回空串。"""
        return self.sources.get("类型", "")


@dataclass
class LogErrorEntry:
    """一个 Doris 实例当天日志错误的采集快照（`log_error_snapshot` 的行来源）。

    **NULL 与 0 的语义分界**（AGENTS §4.3 同款要求）：`total_count` 等字段为 `None`
    表示"取不到"（如审计相关查询失败），为 `0` 表示"确实是 0"——页面与告警都按
    三态解释，不许用 0 冒充不可得。

    `reasons` 是已归一化的原因模板列表（UUID→`<UUID>`、数字→`<N>`），**不存原始正文**
    （正文可能含客户手机号/令牌，且归一化模板才是"同类错误"的分组键）。归一化与
    实时通道共用同一条 SQL 文本（`iims_server/core/log_view.REASON_TOP_SQL`），口径单源。
    """

    gen_day: str                      # 'YYYYMMDD'，对应 log_record.GEN_DAY
    tenant_id: int = 0
    total_count: int | None = None
    error_count: int | None = None
    warn_count: int | None = None
    error_rate: float | None = None   # error_count/total_count；任一为 None 时为 None
    affected_apps: int | None = None
    reasons: list[dict] = field(default_factory=list)  # [{"reason","count","first_seen","last_seen","sample_source"}]


@dataclass
class TableStatEntry:
    """一张表的记录数与存储空间快照（information_schema.TABLES，只读估算口径）。

    字段存**原始字节**（不在 SQL 里 ROUND——PyMySQL 对 ROUND 返回 Decimal，
    Python 统一换算 MB，避免两套单位换算分叉）；MB / 可读格式由渲染层换算。

    **None 与 0 的语义分界**（AGENTS §4.3 / LogErrorEntry 同款）：字段为 None 表示
    "取不到"（引擎不提供 / 列为 NULL，如 Doris 的估算列），为 0 表示"确实是 0"
    ——展示层按 None → 「-」渲染，绝不 0 冒充。`data_free_bytes` 仅 MySQL 采集
    （Doris 无碎片空间口径），两份 SQL 常量分开定义、不抹平。
    """

    table_name: str = ""
    table_rows: int | None = None       # 引擎估算行数（TABLE_ROWS）
    data_bytes: int | None = None       # 数据空间（DATA_LENGTH，字节）
    index_bytes: int | None = None      # 索引空间（INDEX_LENGTH，字节）
    data_free_bytes: int | None = None  # 碎片空间（DATA_FREE）；Doris 恒 None


def table_stats_from_detail(raw) -> list[TableStatEntry]:
    """detail_json 的 ``table_stats`` → 明细列表（坏形状不 500）。

    detail_json 是磁盘上的任意形状（历史轮次行 / 手改数据）：非 dict 项与未知键
    直接忽略——未知键进 dataclass 会 TypeError，重建报告页 / Web 一览页绝不能
    因为一个坏行 500。executor 还原与 Web 页共用这一份实现，谁都不许另写一份。
    """
    known = {f.name for f in fields(TableStatEntry)}
    entries: list[TableStatEntry] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        entries.append(TableStatEntry(**{k: item[k] for k in known if k in item}))
    return entries


def table_stats_total_from_detail(value) -> int | None:
    """detail_json 的 ``table_stats_total`` 守卫：非 int（含 bool——
    ``isinstance(True, int)`` 为真）一律按未采集处理。"""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass
class DbCheck:
    """单个数据库巡检的一次巡检结果。"""

    instance: DbInstance
    verdict: str  # 取值 'ok' | 'fail'
    elapsed_ms: float | None = None
    version: str | None = None
    metrics: dict[str, str] = field(default_factory=dict)  # 指标名→可读值（保序）
    warnings: list[str] = field(default_factory=list)  # 容量预警，不改变 verdict
    messages: list[str] = field(default_factory=list)  # 可读中文提示/原因
    # 慢 SQL TopN 明细（按平均耗时降序）；未采集/无命中时为空列表。
    # 与 metrics["慢SQL"] 的汇总文本并存：汇总用于列表展示，明细用于报告与详情。
    slow_queries: list[SlowSqlEntry] = field(default_factory=list)
    # Prometheus 风格的指标名 → 值（如 {"mysql_up": "1"}）。
    # 与 metrics 的「中文展示键」双轨并存：metrics 负责报告/UI 展示（键同时就是标签），
    # 本字段只作另存，供后续监控/Prometheus 对接；**不参与展示、不影响 verdict**。
    # 放在最后是有意的：不改变 dataclass 既有字段的位置顺序。
    prometheus_metrics: dict[str, str] = field(default_factory=dict)
    # 当天日志错误快照（仅 Doris 实例采集，2026-11-13）。与 slow_queries 同一模式：
    # 随 item_result.detail_json 落库 → 归档线程写 log_error_snapshot。
    # 采集失败/主动关闭时为空列表——"没采"与"采到 0"由 LogErrorEntry 内部字段区分。
    log_errors: list[LogErrorEntry] = field(default_factory=list)
    # 表空间统计（2026-11-19）：与 slow_queries 同模式——汇总一行进 metrics["表统计"]，
    # 明细挂本字段；随 item_result.detail_json 落库 → 报告重建可还原（不建独立历史表）。
    # 只存 TopN（DB_TABLE_STATS_TOP_N，按总占用降序）；`table_stats_total` 是统计到的
    # 表总数（含 TopN 外），供报告折叠块「还有 N 张」。未采集/失败时为空列表 + None
    # ——「没采」与「采到 0 张表」由 metrics["表统计"] 区分（「明细不可得：…」 vs 「无表」）。
    table_stats: list[TableStatEntry] = field(default_factory=list)
    table_stats_total: int | None = None

    def is_ok(self) -> bool:
        """verdict == 'ok' 即视为正常。"""
        return self.verdict == "ok"

    def has_warning(self) -> bool:
        """存在容量预警即视为需要以黄色标注（不影响 ok 判定）。"""
        return bool(self.warnings)

    def has_slow_queries(self) -> bool:
        """是否采集到慢 SQL 明细。"""
        return bool(self.slow_queries)


@dataclass
class DbInspectionReport:
    """一次数据库巡检的整体结果。"""

    started_at: datetime
    finished_at: datetime | None = None
    checks: list[DbCheck] = field(default_factory=list)
    stopped: bool = False

    def ok_count(self) -> int:
        return sum(1 for c in self.checks if c.is_ok())

    def fail_count(self) -> int:
        return sum(1 for c in self.checks if not c.is_ok())

    def warn_count(self) -> int:
        """容量预警数：带 warnings 的实例数量（预警不改变 ok）。"""
        return sum(1 for c in self.checks if c.has_warning())

    def total(self) -> int:
        return len(self.checks)
