# iims_server/flink_verdict.py
"""Flink CDC 巡检的**判定层**：把一轮原始指标翻成三色结论与处置建议。

刻意做成零 I/O 纯函数（只依赖标准库）：不连 Flink、不碰 SQLite、不读配置、不打日志。
四类误报抑制与「取不到 ≠ 正常」必须有自己的单测，靠伪造 HTTP 响应覆盖不了。

**车道 a（2026-11-09 拍板，见监控方案 §6.0 / §12.3 第 10 项）**：
判级与通知只在**巡检轮次**发生；定时采集车道只写裸指标与时序，**不调用本模块、
不产生 verdict / warnings / alerts、不发通知**。本模块给定时车道的唯一出口是
:func:`numeric_metrics`——返回裸值副本，不含任何结论字段。红色预警的时效等于
巡检周期，这是车道 a 明确接受的取舍，分钟级实时告警属于外部 Prometheus。

**阈值来源（§6.2 声明表 / 第 11 项采纳「展示不漂移」）**：
:data:`DEFAULT_FLINK_THRESHOLDS` 是**卡片三色展示定级**的唯一来源，固定、不可按项目
覆盖——报告颜色对同一项目下所有 viewer 必须一致。主动告警的默认初值由 T4 从本模块
**派生登记**到 ``dao/alert_rules.DEFAULT_THRESHOLDS``，那一侧允许项目级覆盖；两处默认值
刻意相同，但存储位置是两处、不许互相复刻。因此 :func:`verdict` 没有 ``thresholds``
参数：给了就等于让项目配置改报告颜色。

**数据契约由本模块定义**：``collector/flink_collector.py``（T2）产出 :class:`FlinkRaw`，
``flink_collect.py``（T3）消费 :class:`FlinkCheck`。方向只能是 collector → verdict，
本模块**不许** import collector / dao / web，否则纯函数边界立刻破掉。

四条不可让步的口径：

1. **取不到 ≠ 正常**：关键指标缺 key 时至少 warn，并在 ``messages`` 写明原因；
   绝不把缺失当成 0、也绝不静默跳过（沿用 DB 巡检既有口径）。
2. **IIMS 的 ``verdict`` 只有 ``ok`` / ``fail`` 两值**（§6.1）：只有
   :data:`FAIL_HIT_KEYS` 里的命中项升级为 ``fail`` 并触发飞书轮次异常通知；其余红灯是
   「红色预警」，进 ``alerts`` 走 ``alert_engine`` 邮件。不这么拆，偶发 checkpoint
   失败和反压会把值班群刷屏。默认集合按 §6.1 建议表，第 1 项结论映射拍板后只需换一组
   ``fail_keys``，机制不动。
3. **红灯必须带处置建议**：``verdict='fail'`` 时 ``actions`` 必非空，且是可执行动作。
4. **跨轮状态只走 ``FlinkCheck.state``**：斜率、重启宽限窗、checkpoint 连续失败都需要
   上一轮的观测；没有 ``prior`` 时只判绝对值，不判变化率（宁可少报一次，不造假红灯）。

现场事实（方案 §5.0，2026-11-08 实测）：Flink 1.20.5 / Standalone / 2 JM + 2 TM /
3 台 ZK / RocksDB / REST 无认证 / ``fixed-delay`` attempts=3 **终身不回血** /
``tolerable_failed_checkpoints=0`` / G1 GC 锯齿形**不看瞬时堆%** /
Standalone 没有 ``OOMKilled`` 可查。策略类配置取不到时按这套缺省值保守判，并在
``messages`` 说明，不静默当成「无风险」。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable

__all__ = [
    "FlinkRaw",
    "FlinkCheck",
    "DEFAULT_FLINK_THRESHOLDS",
    "MANDATORY_METRICS",
    "FAIL_HIT_KEYS",
    "RESTART_GRACE_SECONDS",
    "SNAPSHOT_STALL_SECONDS",
    "ITEM_LABELS",
    "verdict",
    "numeric_metrics",
]

# ---------------------------------------------------------------------------
# 数据契约
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FlinkRaw:
    """采集器一轮的原始输出（T2 产出）。

    ``numeric`` 的 key 是**规范英文名**（见 ``_RULES`` / ``_EVENTS``），值为 float；
    采集不到的指标**不许放进来**（缺 key 本身就是信息，见模块说明第 1 条）。
    ``metrics`` 是中文展示名 → 已格式化短字符串，保序，供报告卡片直接铺排。
    ``flags`` 是阶段/事件标记，目前认这五个：

    - ``snapshot``：处于全量快照阶段，延迟类判据不适用；
    - ``restarting``：作业正在重启，触发 30 分钟宽限窗；
    - ``checkpoint_in_progress``：本轮有未完成的 checkpoint（采集侧已排除，这里只是兜底）；
    - ``consistency_reconfirmed``：一致性差异已经二次复核，可以判红；
    - ``source_active``：源端确认仍有 binlog 流量（用于判断 sink 是否停摆）。

    策略/配置类字段走 ``numeric``（不是 flags），便于同一套浮点解析：
    ``restart_policy_fixed_delay``（1=现场 fixed-delay，0=会回血的策略）、
    ``restart_attempts``（默认 3）、``checkpoint_tolerable_failed``（默认 0）。
    TM id 集合变化、共享存储两机比对、ZK quorum 角色由**采集器**算好，
    以 ``tm_oom_signal`` / ``shared_storage_mismatch`` / ``zk_quorum_lost`` 等
    布尔键上报——判定层不做主机指纹比对，那是 I/O。
    """

    link_id: str
    numeric: dict[str, float] = field(default_factory=dict)
    metrics: dict[str, str] = field(default_factory=dict)
    messages: list[str] = field(default_factory=list)
    flags: frozenset[str] = frozenset()
    elapsed_ms: float = 0.0


@dataclass(frozen=True)
class FlinkCheck:
    """一条链路这一轮的结论（T3 落 ``flink_check`` 表、T6 渲染卡片）。

    **只有巡检轮次会构造它**；定时车道只写裸指标，见模块说明的车道 a。

    - ``verdict``：``'ok'`` / ``'fail'``，IIMS 契约，``fail`` 触发轮次异常通知；
    - ``severity``：``'ok'`` / ``'warning'`` / ``'critical'``，卡片三色；
      ``critical`` 且 ``verdict='ok'`` 时卡片显示「需关注」，不是「异常」；
    - ``warnings``：黄标；``alerts``：红色预警（发给 ``alert_engine`` 的 critical）；
      ``fail_reasons``：真正把本轮判成 ``fail`` 的命中项；
    - ``state``：给**下一轮**用的跨轮快照（纯 float 字典，可 JSON 序列化），不是展示数据。
    """

    verdict: str
    severity: str = "ok"
    metrics: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    fail_reasons: list[str] = field(default_factory=list)
    state: dict[str, float] = field(default_factory=dict)
    #: 与 ``alerts`` / ``warnings`` **逐位对应**的机器键（检查项 key）——告警引擎拿它做
    #: 抑制键（scope+对象+metric+level），文案做不了键（同义改写会绕开抑制窗口）。
    alert_keys: list[str] = field(default_factory=list)
    warning_keys: list[str] = field(default_factory=list)

    @property
    def is_fail(self) -> bool:
        return self.verdict == "fail"

    @property
    def needs_attention(self) -> bool:
        """红色预警：可用但在恶化，卡片显示「需关注」而非「异常」。"""
        return self.severity == "critical" and not self.is_fail


# ---------------------------------------------------------------------------
# 展示定级阈值（固定，唯一来源；告警侧的来源在 dao/alert_rules）
# ---------------------------------------------------------------------------

#: metric → {warning, critical}。``lower_is_worse=True`` 的档位（binlog 余量）反向比较。
#: ``warning_only`` 的规则只取 warning 档，critical 档留给同一现象的终态判据。
DEFAULT_FLINK_THRESHOLDS: dict[str, dict[str, float]] = {
    "flink_lag_seconds": {"warning": 60.0, "critical": 600.0},
    "flink_lag_slope": {"warning": 30.0, "critical": 90.0},
    "flink_binlog_days_left": {"warning": 1.0, "critical": 0.25},  # 24h / 6h
    "flink_restarts": {"warning": 3.0, "critical": 5.0},  # 仅会回血的重启策略
    "flink_checkpoint_failed": {"warning": 1.0, "critical": 3.0},  # 仅 tolerable > 0
    "flink_checkpoint_duration_ratio": {"warning": 0.8, "critical": 0.95},
    "flink_state_growth_24h": {"warning": 0.2, "critical": 0.5},
    "flink_backpressure": {"warning": 500.0, "critical": 900.0},
    "flink_gc_time_ms_per_sec": {"warning": 200.0, "critical": 500.0},
    "flink_shared_storage_used_pct": {"warning": 70.0, "critical": 80.0},
}

#: 关键指标：缺一个就说明这轮巡检不完整，至少 warn。全量阶段把 lag 换成快照进度。
MANDATORY_METRICS: tuple[str, ...] = (
    "job_running",
    "lag_seconds",
    "binlog_days_left",
    "checkpoint_failed_recent",
)

#: 会升级成 ``verdict='fail'`` 的命中项（§6.1 建议表，第 1 项待拍板）。
#: 都是「链路不可用 / 已丢数据」；其余红灯是红色预警，不进飞书群。
FAIL_HIT_KEYS: frozenset[str] = frozenset({
    "job_not_running",
    "cluster_unreachable",
    "zk_quorum_lost",
    "binlog_purged",
    "schema_drift",
    "schema_change_ignore",
    "consistency_diff",
    "log_bin_off",
})

#: 作业处于 RESTARTING 且重启次数刚增加时的宽限窗（秒）。
RESTART_GRACE_SECONDS = 30 * 60

#: 全量阶段「进度多久没推进算卡死」（秒）。
SNAPSHOT_STALL_SECONDS = 10 * 60

#: 现场配置缺省值：取不到时保守按这套判，并在 messages 说明（不静默当无风险）。
DEFAULT_RESTART_ATTEMPTS = 3.0
DEFAULT_TOLERABLE_FAILED_CHECKPOINTS = 0.0

_CHECKPOINT_LABEL = "Checkpoint 失败（0 容忍）"
_DESER_ACTION = (
    "检查源表结构变更与非兼容类型，修正 schema 后重跑受影响分区；错误期间的数据可能已丢"
)
_GENERIC_ACTION = "打开 Flink Web UI 查看最近一次异常栈，按值班手册 §9.3 决策树定位后再动手"


@dataclass(frozen=True)
class _Rule:
    key: str
    metric: str
    label: str
    action: str
    lower_is_worse: bool = False
    warning_only: bool = False


#: 阈值型检查项。key 与 ``FlinkRaw.numeric`` 一一对应。
_RULES: tuple[_Rule, ...] = (
    _Rule("lag_seconds", "flink_lag_seconds", "消费延迟",
          "定位反压算子：sink 侧查目标库写入失败（连接池 / 主键冲突）；"
          "中间算子需扩容时先打 savepoint 再改并行度"),
    _Rule("lag_slope_seconds_per_min", "flink_lag_slope", "延迟上升斜率",
          "延迟仍在持续拉大：先确认源端 binlog 是否在推进，再按反压决策树查 sink"),
    _Rule("binlog_days_left", "flink_binlog_days_left", "Binlog 剩余余量",
          "联系 DBA 调大 binlog_expire_logs_seconds 或清理磁盘；作业停摆前务必留足位点",
          lower_is_worse=True),
    _Rule("restarts_1h", "flink_restarts", "近 1 小时重启次数",
          "查 /jobs/{jid}/exceptions 根异常：OOM 调 TM 内存与 RocksDB block cache，"
          "checkpoint 超时查 state backend 与远端存储"),
    _Rule("checkpoint_failed_recent", "flink_checkpoint_failed", "近 10 次 checkpoint 失败数",
          "检查 checkpoint 超时与 state 大小；远端存储抖动时先恢复写入，再考虑调大 timeout"),
    _Rule("checkpoint_duration_ratio", "flink_checkpoint_duration_ratio", "Checkpoint 耗时/超时",
          "调大 execution.checkpointing.timeout 或减小 state；不要只调间隔掩盖问题",
          warning_only=True),
    _Rule("checkpoint_size_growth_24h", "flink_state_growth_24h", "State 大小 24h 增幅",
          "排查状态泄漏（去重窗口/未清理的 join state），必要时扩容 TM 本地盘",
          warning_only=True),
    _Rule("backpressure_ms_per_sec", "flink_backpressure", "反压时长占比",
          "按 busyTime 最高的算子定位瓶颈：sink 侧看目标库写入，源侧看并行度与单分区热点"),
    _Rule("gc_time_ms_per_sec", "flink_gc_time_ms_per_sec", "TM GC 耗时",
          "查 G1 Old GC 次数增量与 TM 堆/进程内存；RocksDB 原生内存超限会被内核 OOM killer 杀掉，"
          "先确认 TM id 是否变化再调内存参数"),
    _Rule("shared_storage_used_pct", "flink_shared_storage_used_pct", "共享存储水位",
          "清理 /mnt/pos-update/flink-shared 上的过期 checkpoint / savepoint；"
          "盘满会让 HA 切主后无法恢复"),
)


@dataclass(frozen=True)
class _Event:
    key: str
    label: str
    action: str
    level: str = "critical"


#: 事件型检查项：值 > 0 即命中，不走阈值表。是否 ``fail`` 由 FAIL_HIT_KEYS 决定。
_EVENTS: tuple[_Event, ...] = (
    _Event("binlog_purged", "Binlog 消费位点已被清除",
           "位点已丢，作业继续跑也不会补数据：停作业 → 确认最近可用位点 → 重跑全量；"
           "严禁用 startup-mode=latest-offset 启动（会静默丢掉整段增量）"),
    _Event("schema_drift", "源有列而目标缺失 / 类型不兼容",
           "核对最近一次 DDL 变更，补齐下游列或升级 CDC 连接器后重跑受影响的表"),
    _Event("schema_change_ignore", "schema.change.behavior=ignore（DDL 被丢弃）",
           "把 pipeline 的 schema.change.behavior 改回 lenient / evolve，并重跑 DDL 变更期间的表"),
    _Event("log_bin_off", "源库 log_bin=OFF（CDC 前置条件失效）",
           "联系 DBA 开启 binlog 并确认 binlog_format=ROW；开启前的增量数据无法补回"),
    _Event("cluster_unreachable", "Flink 集群全部不可达",
           "两台 JM（.132 / .133）逐个探 /overview，再查 ZK quorum 与 leader 选举日志；"
           "切主期间不要手工提交或 cancel 作业"),
    _Event("zk_quorum_lost", "ZK quorum 无 leader 或已丢多数派",
           "先恢复 ZK 多数派（逐台查 srvr / 进程 / 磁盘），再确认 Flink JM 重新选出 leader；"
           "quorum 未恢复前不要重启 Flink 作业"),
    _Event("sink_stalled", "源端有流量但目标端吞吐归零",
           "查 /jobs/{jid}/exceptions 里的 sink 异常栈（连接池耗尽 / 主键冲突 / 2PC 提交失败）；"
           "Connector 走 Stream Load 时 ErrorURL 事后查不到，不要依赖 SHOW LOAD"),
    _Event("tm_oom_signal", "TM 进程重启 / OOM 信号（TM id 变化或新增 heap dump）",
           "比对 /taskmanagers 的 TM id 集合与 -XX:HeapDumpPath 目录；"
           "内核 OOM killer 不留 heap dump，TM id 变化是唯一能同时覆盖两种死法的信号"),
    _Event("jm_unreachable_count", "单台 JM 不可达（HA 已失去冗余）",
           "立刻恢复另一台 JM 的冗余：再挂一台集群即不可用；查该机进程、端口与 ZK 临时节点"),
    _Event("zk_node_down", "单个 ZK 节点掉线",
           "修该节点并确认重新加入 quorum；3 台里已掉 1 台，再掉一台 Flink HA 就选不出 leader"),
    _Event("tm_below_baseline", "TM 数低于现场基线 2",
           "查 /overview 的 taskmanagers 与 /taskmanagers 列表，确认掉线的 TM 进程与主机"),
    _Event("slot_below_baseline", "slot 总数低于现场基线 12",
           "查两台 TM 的 slot 配置与进程存活；满载不是故障，低于基线才是"),
    _Event("shared_storage_unwritable", "共享存储不可写或探测超时（NFS 挂死）",
           "在两台 JM 上各查一次 df/stat -f 与写探针；NFS hard 挂载挂死时先恢复服务端"),
    _Event("shared_storage_mismatch", "两机共享存储不是同一份 / 非网络文件系统（假 HA）",
           "比对两机的 NFS 服务端地址、导出路径与挂载参数；切主后作业无法恢复是必然结果"),
    _Event("tasks_missing", "部分子任务未运行（RUNNING 状态下 running < total）",
           "查 failed 子任务的异常栈，确认是否需要从最近一次成功 checkpoint 恢复",
           level="warning"),
    _Event("old_gc_delta", "Old GC 次数本轮增量 ≥ 1",
           "结合 G1 Old Generation Count/Time 与 All.TimeMsPerSecond 看趋势；"
           "不要按瞬时堆使用率判（锯齿形，空载 standby JM 实测 66%）",
           level="warning"),
    _Event("schema_change_exception", "schema.change.behavior=exception（一次 DDL 即停作业）",
           "值班需知情：确认 DDL 变更窗口与恢复预案", level="warning"),
)

#: 只进报告、不进 warnings/alerts、不参与 verdict、不发通知（§4.2 #24 / #25）。
_NOTICES: tuple[tuple[str, str], ...] = (
    ("web_submit_enabled",
     "web.submit.enable=true 且 REST 无认证：能连 8081 的人即可上传 jar 执行任意代码；"
     "关闭 web.submit.enable 只隐藏 UI，REST 仍接受提交，需网络 ACL 或反向代理收口"),
    ("externalized_checkpoints_disabled",
     "checkpoint 未开启 externalization：作业一旦 FAILED，checkpoint 会被自动删除，"
     "只能从 savepoint 恢复或重新全量（与 fixed-delay 3 次预算叠加后风险最大）"),
)

#: 全量阶段不参与判级的延迟类 key（lag 在 snapshot 阶段天然巨大）。
_LAG_KEYS = frozenset({"lag_seconds", "lag_slope_seconds_per_min"})


#: 检查项 key → 中文名（告警邮件 / 卡片明细共用；从上面的规则与事件表**派生**，
#: 判定层之外不许再写一份同义标签）。verdict 内部的合成键在下面补齐。
ITEM_LABELS: dict[str, str] = {
    **{rule.key: rule.label for rule in _RULES},
    **{event.key: event.label for event in _EVENTS},
    # verdict() 内部的合成命中项（不在 _RULES / _EVENTS 里）
    "incomplete": "巡检完整性",
    "job_not_running": "作业状态",
    "job_restarting_grace": "作业重启（宽限窗内）",
    "restart_budget": "重启预算（fixed-delay 终身不回血）",
    "checkpoint_failed_zero_tolerance": _CHECKPOINT_LABEL,
    "checkpoint_failed_streak": "Checkpoint 连续失败",
    "consistency_diff_first": "一致性比对（待复核）",
    "num_records_in_errors": "记录处理错误",
    "num_records_in_errors_growing": "记录处理错误持续增加",
    "snapshot_stalled": "全量快照进度",
}


@dataclass(frozen=True)
class _Hit:
    key: str
    level: str  # 'warning' | 'critical'
    label: str
    text: str
    action: str = ""


def _level_of(value: float, metric: str, rule: _Rule) -> str | None:
    """按固定展示阈值分档；``None`` 表示没超阈值。"""
    th = DEFAULT_FLINK_THRESHOLDS[metric]
    critical, warning = float(th["critical"]), float(th["warning"])
    if rule.lower_is_worse:
        if value <= critical:
            return "critical"
        if value <= warning:
            return "warning"
        return None
    if value >= critical:
        return "critical" if not rule.warning_only else "warning"
    if value >= warning:
        return "warning"
    return None


def _get(raw: FlinkRaw, key: str) -> float | None:
    value = raw.numeric.get(key)
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt(value: float) -> str:
    return f"{value:g}"


def numeric_metrics(raw: FlinkRaw) -> dict[str, float]:
    """**定时采集车道的唯一出口**：给 T4 告警 / T5 时序用的裸值副本。

    车道 a 规定定时车道只记数据，所以这里返回的是纯指标字典——不含 verdict、
    severity、warnings、alerts 或任何判级结果；也不做阈值比较。返回副本，防止
    调用方改到采集器持有的字典。
    """
    return dict(raw.numeric)


def _now_ts(now: datetime | None) -> float:
    return (now or datetime.now().astimezone()).timestamp()


def _cross_round_state(
    raw: FlinkRaw, prior: FlinkCheck | None, ts: float, restarting_since: float | None,
) -> dict[str, float]:
    """构造给下一轮的快照。所有键都是 float，便于直接 JSON 落库。"""
    state: dict[str, float] = {"ts": ts}
    for key in ("lag_seconds", "restarts_total", "checkpoint_failed_recent",
                "snapshot_progress", "num_records_in_errors"):
        value = _get(raw, key)
        if value is not None:
            state[key] = value

    prior_state = prior.state if prior is not None else {}
    prev_failed = _get(raw, "checkpoint_failed_recent")
    streak = prior_state.get("checkpoint_failed_streak", 0.0)
    state["checkpoint_failed_streak"] = (
        streak + 1.0 if prev_failed is not None and prev_failed > 0 else 0.0
    )

    progress = _get(raw, "snapshot_progress")
    if progress is not None:
        prev_progress = prior_state.get("snapshot_progress")
        prev_ts = prior_state.get("ts", ts)
        if prev_progress is None or progress > prev_progress:
            state["snapshot_progress_since"] = ts
        else:
            state["snapshot_progress_since"] = prior_state.get(
                "snapshot_progress_since", prev_ts
            )

    if restarting_since is not None:
        state["restarting_since"] = restarting_since
    return state


def verdict(
    raw: FlinkRaw,
    *,
    prior: FlinkCheck | None = None,
    now: datetime | None = None,
    fail_keys: Iterable[str] | None = None,
) -> FlinkCheck:
    """把一轮原始指标判成 IIMS 二值结论 + 卡片三色。

    Args:
        raw: 采集器输出；缺 key = 该项没采到（**不是 0**）。
        prior: 上一轮的 :class:`FlinkCheck`，用于斜率 / 宽限窗 / 连续失败；没有就只判绝对值。
        now: 注入时钟，便于测试得到确定的宽限窗结果。
        fail_keys: 覆盖 :data:`FAIL_HIT_KEYS`（§12.3 第 1 项结论映射拍板用）。
            **不是阈值覆盖**：展示定级固定，不随项目配置漂移。

    Returns:
        :class:`FlinkCheck`。``verdict='fail'`` 时 ``actions`` 保证非空。
    """
    ts = _now_ts(now)
    prior_state = prior.state if prior is not None else {}
    keys = frozenset(fail_keys) if fail_keys is not None else FAIL_HIT_KEYS
    hits: list[_Hit] = []
    notes: list[str] = list(raw.messages)
    actions: list[str] = []

    def add(key: str, level: str, label: str, text: str, action: str = "") -> None:
        hits.append(_Hit(key, level, label, text, action))

    snapshot = "snapshot" in raw.flags
    restarting = "restarting" in raw.flags

    # ---- 0) 策略/配置类字段：取不到按现场缺省保守判，并说明 -----------------
    policy = _get(raw, "restart_policy_fixed_delay")
    fixed_delay = policy is None or policy > 0
    if policy is None:
        notes.append("重启策略未采集到，按现场 fixed-delay（次数终身不回血）保守判级")
    attempts = _get(raw, "restart_attempts")
    if attempts is None or attempts <= 0:
        attempts = DEFAULT_RESTART_ATTEMPTS
        notes.append(f"重启次数上限未采集到，按现场 attempts={attempts:g} 判级")
    tolerable = _get(raw, "checkpoint_tolerable_failed")
    if tolerable is None:
        tolerable = DEFAULT_TOLERABLE_FAILED_CHECKPOINTS
        notes.append("tolerable_failed_checkpoints 未采集到，按现场 0 容忍判级")
    zero_tolerance = tolerable <= 0

    # ---- 1) 关键指标完整性：缺 key 至少 warn，绝不静默当健康 -----------------
    mandatory = list(MANDATORY_METRICS)
    if snapshot:
        mandatory = [k for k in mandatory if k not in _LAG_KEYS] + ["snapshot_progress"]
    missing = [key for key in mandatory if _get(raw, key) is None]
    if missing:
        add("incomplete", "warning", "巡检完整性",
            f"关键指标未采集到：{'、'.join(missing)}；本轮结论不代表链路健康")
        notes.append("缺失项不得按 0 参与判定（取不到 ≠ 正常）")

    # ---- 2) 作业状态 + 重启宽限窗 -------------------------------------------
    restarting_since: float | None = None
    if restarting:
        restarting_since = prior_state.get("restarting_since")
        if restarting_since is None:
            restarting_since = ts  # 首次观测，无法知道已经重启了多久
    restarts_total = _get(raw, "restarts_total")
    budget_exhausted = fixed_delay and restarts_total is not None and restarts_total >= attempts
    grace_active = (
        restarting_since is not None
        and (ts - restarting_since) < RESTART_GRACE_SECONDS
        and not budget_exhausted  # fixed-delay 预算用尽后的 FAILED 不再有宽限
    )

    job_running = _get(raw, "job_running")
    if job_running is not None and job_running <= 0:
        if restarting and grace_active:
            add("job_restarting_grace", "warning", "作业状态",
                "作业处于 RESTARTING，处于 30 分钟重启宽限窗内（自愈中，暂不判红）")
        elif restarting:
            add("job_not_running", "critical", "作业状态", "作业持续重启已超过 30 分钟",
                "查 /jobs/{jid}/exceptions 根异常，修复后从最近一次成功 checkpoint 恢复")
        else:
            add("job_not_running", "critical", "作业状态", "作业状态非 RUNNING",
                "查 /jobs/{jid}/exceptions 根异常，确认原因后再决定恢复方式；"
                "不要直接 cancel（会丢位点）")

    # ---- 3) 重启预算（#3）：fixed-delay 终身不回血 ----------------------------
    if not fixed_delay:
        pass  # 会回血的策略：走下面 _RULES 的 restarts_1h 3/5
    elif restarts_total is None:
        notes.append("numRestarts 未采集到，重启预算无法判定（不按 0 记健康）")
        add("incomplete", "warning", "巡检完整性",
            "numRestarts 未采集到，重启预算无法判定")
    else:
        remaining = max(0.0, attempts - restarts_total)
        if restarts_total >= attempts - 1:
            add("restart_budget", "critical", "重启预算",
                f"fixed-delay 重启预算仅剩 {_fmt(remaining)}/{_fmt(attempts)} 次，"
                "再失败一次作业将直接 FAILED（次数终身不回血）",
                "立刻查 /jobs/{jid}/exceptions 消除根因；预算用尽后作业会 FAILED 且"
                "现场未开启 checkpoint externalization，只能从 savepoint 恢复或重跑全量")
        elif restarts_total >= 1:
            add("restart_budget", "warning", "重启预算",
                f"重启预算已用掉 {_fmt(restarts_total)} 次，fixed-delay 终身不回血，"
                f"剩 {_fmt(remaining)}/{_fmt(attempts)} 次")

    # ---- 4) 阈值型检查项 -----------------------------------------------------
    for rule in _RULES:
        if snapshot and rule.key in _LAG_KEYS:
            continue  # 全量阶段 lag 天然巨大，判了就是假红灯
        if rule.key == "lag_slope_seconds_per_min" and prior is None:
            continue  # 没有上一轮就不判变化率（宁可少报一次，不造假红灯）
        if rule.key == "restarts_1h" and fixed_delay:
            continue  # fixed-delay 下 1h 增量无意义，改看上面的预算
        if rule.key == "checkpoint_failed_recent" and zero_tolerance:
            continue  # 0 容忍下每次失败单独判红，见下一段
        value = _get(raw, rule.key)
        if value is None:
            continue
        level = _level_of(value, rule.metric, rule)
        if level is None:
            continue
        th = DEFAULT_FLINK_THRESHOLDS[rule.metric]
        add(rule.key, level, rule.label,
            f"{rule.label} {_fmt(value)}，{'低于' if rule.lower_is_worse else '超过'}"
            f"{level} 阈值 {_fmt(float(th['critical'] if level == 'critical' else th['warning']))}",
            rule.action if level == "critical" else "")

    # ---- 5) Checkpoint：0 容忍一次即红；有容忍度才看连续失败 -------------------
    failed = _get(raw, "checkpoint_failed_recent")
    if zero_tolerance and failed is not None and failed > 0:
        add("checkpoint_failed_zero_tolerance", "critical", _CHECKPOINT_LABEL,
            f"checkpoint 出现 {_fmt(failed)} 次 FAILED（tolerable=0）："
            "每一次都已触发 failover 并吃掉一次 fixed-delay 重启预算",
            "查 /jobs/{jid}/checkpoints 的失败原因（超时 / 远端存储 / state 过大），"
            "先恢复写入再考虑调大 timeout；不要只调间隔掩盖问题")
    elif not zero_tolerance:
        streak = prior_state.get("checkpoint_failed_streak", 0.0) + (1.0 if failed and failed > 0 else 0.0)
        if streak >= 3 and not any(h.key == "checkpoint_failed_recent" and h.level == "critical" for h in hits):
            add("checkpoint_failed_streak", "critical", "Checkpoint 连续失败",
                f"checkpoint 已连续 {int(streak)} 轮出现失败（容忍度 {_fmt(tolerable)}）",
                "检查 checkpoint 超时与 state 大小；远端存储抖动时先恢复写入，再考虑调大 timeout")

    # ---- 6) 一致性：首次差异等二次复核 ---------------------------------------
    diff_buckets = _get(raw, "consistency_diff_buckets")
    if diff_buckets is not None and diff_buckets > 0:
        buckets = int(diff_buckets)
        if "consistency_reconfirmed" in raw.flags:
            add("consistency_diff", "critical", "一致性比对",
                f"{buckets} 个分桶两次比对均不一致",
                "定位不一致的表与主键区间：停作业(savepoint) → 按主键区间补数 → 从 savepoint 恢复")
        else:
            add("consistency_diff_first", "warning", "一致性比对",
                f"{buckets} 个分桶首次比对不一致，等待 2 分钟后二次复核（写入延迟窗口可能造成误报）")

    # ---- 7) 事件型检查项 -----------------------------------------------------
    for event in _EVENTS:
        value = _get(raw, event.key)
        if value is not None and value > 0:
            add(event.key, event.level, event.label,
                f"{event.label}（{_fmt(value)}）" if value != 1 else event.label,
                event.action if event.level == "critical" else "")

    # 记录处理错误（#11）：> 0 黄；有增量且上一轮也已有错误 → 红
    errors = _get(raw, "num_records_in_errors")
    if errors is not None and errors > 0:
        delta = _get(raw, "num_records_in_errors_delta") or 0.0
        prev_errors = prior_state.get("num_records_in_errors", 0.0)
        if delta > 0 and prev_errors > 0:
            add("num_records_in_errors_growing", "critical", "记录处理错误",
                f"记录处理错误持续增加（累计 {_fmt(errors)}，本轮 +{_fmt(delta)}）",
                _DESER_ACTION)
        else:
            add("num_records_in_errors", "warning", "记录处理错误",
                f"记录处理错误累计 {_fmt(errors)}，本轮 +{_fmt(delta)}；持续增加表示数据正在丢")

    # 安全基线 / checkpoint 保留：只进报告，不进任何告警通道
    for key, text in _NOTICES:
        value = _get(raw, key)
        if value is not None and value > 0:
            notes.append(text + "（只提示，不参与结论、不发通知）")

    # ---- 8) 全量阶段：用进度判活，不用 lag -----------------------------------
    if snapshot:
        notes.append("全量快照阶段：延迟类判据不适用，改看快照进度是否推进")
        progress = _get(raw, "snapshot_progress")
        if progress is not None:
            since = prior_state.get("snapshot_progress_since")
            prev_progress = prior_state.get("snapshot_progress")
            if prev_progress is not None and progress <= prev_progress and since is not None:
                if ts - since >= SNAPSHOT_STALL_SECONDS:
                    add("snapshot_stalled", "critical", "全量快照进度",
                        f"快照进度 {int(progress * 100)}% 已 {int((ts - since) / 60)} 分钟未推进",
                        "检查 source 分片读取与源库长事务；确认 CDC 连接器版本与主键分块配置")
            elif prev_progress is None:
                notes.append("首次观测到快照进度，下一轮才能判定是否卡死")

    if "checkpoint_in_progress" in raw.flags:
        notes.append("本轮有 IN_PROGRESS 的 checkpoint，未计入失败分母")

    # ---- 9) 收敛：IIMS 二值 verdict + 卡片三色 -------------------------------
    criticals = [h for h in hits if h.level == "critical"]
    warnings = [h for h in hits if h.level == "warning"]
    fails = [h for h in criticals if h.key in keys]
    alerts = [h for h in criticals if h.key not in keys]
    final = "fail" if fails else "ok"
    severity = "critical" if criticals else ("warning" if warnings else "ok")

    for hit in criticals:
        if hit.action and hit.action not in actions:
            actions.append(hit.action)
    if final == "fail" and not actions:
        actions.append(_GENERIC_ACTION)

    # 红灯原因进 messages、黄标进 warnings、红色预警进 alerts，三处不重复渲染。
    notes.extend(h.text for h in criticals if h.text not in notes)

    state = _cross_round_state(raw, prior, ts, restarting_since if restarting else None)
    return FlinkCheck(
        verdict=final,
        severity=severity,
        metrics=dict(raw.metrics),
        warnings=[h.text for h in warnings],
        alerts=[h.text for h in alerts],
        messages=notes,
        actions=actions,
        fail_reasons=[h.text for h in fails],
        state=state,
        alert_keys=[h.key for h in alerts],
        warning_keys=[h.key for h in warnings],
    )
