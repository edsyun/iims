# iims_server/rocketmq_verdict.py
"""RocketMQ 巡检的**判定层**：把一轮原始指标翻成三色结论与处置建议（P0 = A 面车道）。

刻意做成零 I/O 纯函数（只依赖标准库）：不连 K8s/Dashboard、不碰 SQLite、不读配置、
不打日志。四类误报抑制与「取不到 ≠ 正常」必须有自己的单测，靠伪造 HTTP 响应覆盖不了。

**车道 a（照 Flink 判定层同一条拍板，设计 §6.1）**：判级与通知只在**巡检轮次**发生；
定时采集车道只写裸指标（含 ``lane_a_ok`` 健康位），**不调用本模块、不产生 verdict /
warnings / alerts、不发通知**。本模块给定时车道的唯一出口是 :func:`numeric_metrics`。

**采集失败契约（设计 §6.1）**：编排层在 A 面失败时只写 ``lane_a_ok=0`` +
``lane_a_error``（错误分类 1-5），对应业务指标 key 一律不写——本层把 ``lane_a_ok==0``
判成 ``fail``（``lane_a_failed``），绝不静默当健康。

**阈值来源（照 Flink「展示不漂移」同一拍板）**：:data:`DEFAULT_ROCKETMQ_THRESHOLDS` 是
卡片三色展示定级的唯一来源，固定、不可按项目覆盖；主动告警的默认初值由
``dao/alert_rules`` 从本模块**派生登记**，那一侧允许项目级覆盖。因此 :func:`verdict`
没有 ``thresholds`` 参数。

**P0 判据范围**（设计 §9：R1–R5、R6a、R15b、R17–R20）：A 面 K8s 元数据 + NodePort
探测 + 主机根分区口径的 PV 底层分区。R6a **只做浅层**（3 个 NS Pod Ready + VIP 存在），
结论必须显式标注「未做协议级一致性」——``ns_shallow_only`` flags 由采集器置位，
本层把它翻译进 ``messages``，避免「3 个 Pod Ready」被读成「三 NS 路由一致」。

四条不可让步的口径（与 Flink 完全同构）：

1. **取不到 ≠ 正常**：关键指标缺 key 时至少 warn，并在 ``messages`` 写明原因；
   绝不把缺失当成 0、也绝不静默跳过。
2. **IIMS 的 ``verdict`` 只有 ``ok`` / ``fail`` 两值**：只有 :data:`FAIL_HIT_KEYS`
   里的命中项升级为 ``fail`` 并触发飞书轮次异常通知；其余红灯是「红色预警」。
3. **红灯必须带处置建议**：``verdict='fail'`` 时 ``actions`` 必非空，且是可执行动作。
4. **跨轮状态只走 ``MqCheck.state``**：重启增量、事件连续轮数都需要上一轮的观测；
   没有 ``prior`` 时只判绝对值，不判变化率（宁可少报一次，不造假红灯）。

**本集群无自动切主**（设计 J1：Controller 未部署、模板本身单点）：broker 组缺主
判 ``fail`` 的文案必须写明「需人工介入」，SLAVE 可读绝不算 HA 正常（误报抑制 6）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable

__all__ = [
    "MqRaw",
    "MqCheck",
    "DEFAULT_ROCKETMQ_THRESHOLDS",
    "MANDATORY_METRICS",
    "FAIL_HIT_KEYS",
    "WARNING_EVENT_STREAK_ROUNDS",
    "ITEM_LABELS",
    "verdict",
    "numeric_metrics",
]

# ---------------------------------------------------------------------------
# 数据契约
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MqRaw:
    """采集器一轮的原始输出（collector 产出）。

    ``numeric`` 的 key 是**规范英文名**（见 ``_RULES`` / ``_EVENTS``），值为 float；
    采集不到的指标**不许放进来**（缺 key 本身就是信息）。``metrics`` 是中文展示名 →
    已格式化短字符串，保序，供报告卡片直接铺排。``flags`` 目前认这一个：

    - ``ns_shallow_only``：R6a 只做了浅层（无协议级一致性校验），结论必须降格标注。

    布尔判据由**采集器**算好上报（``pod_not_ready`` / ``broker_group_same_node`` /
    ``no_liveness_probe`` 等），判定层不做 K8s 对象遍历——那是 I/O。
    """

    cluster_id: str
    numeric: dict[str, float] = field(default_factory=dict)
    metrics: dict[str, str] = field(default_factory=dict)
    messages: list[str] = field(default_factory=list)
    flags: frozenset[str] = frozenset()
    elapsed_ms: float = 0.0


@dataclass(frozen=True)
class MqCheck:
    """一个集群这一轮的结论（落 ``rocketmq_check`` 表、渲染卡片）。

    **只有巡检轮次会构造它**；定时车道只写裸指标，见模块说明的车道 a。
    字段契约与 ``FlinkCheck`` 逐字对应（设计 §6：不新增 ``confidence``）。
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

#: metric → {warning, critical}。``warning_only`` 的规则只取 warning 档。
#: R20 入口可达性**只有黄档**（设计 A3：Q9 未确认业务入口前不判红）——红档由
#: ``r20_business_impact`` 事件键承载，业务影响确认是人的判断，不设数值档。
#: 这张表同时是告警侧默认值的派生来源，所以**不能留 critical 档给告警绕过**：
#: 引擎读档走 `alert_rules.get_threshold_or_none`，缺档跳过，不许靠
#: `get_threshold` 的 80.0 兜底假装这档存在。
DEFAULT_ROCKETMQ_THRESHOLDS: dict[str, dict[str, float]] = {
    "rocketmq_pod_restarts_delta": {"warning": 1.0, "critical": 2.0},
    "rocketmq_warning_events_1h": {"warning": 1.0, "critical": 5.0},
    "rocketmq_pv_partition_used_pct": {"warning": 80.0, "critical": 90.0},
    "rocketmq_nodeport_unreachable": {"warning": 1.0},
    "rocketmq_broker_heap_ratio": {"warning": 0.8, "critical": 0.95},
}

#: 关键指标：缺一个就说明这轮巡检不完整，至少 warn（A 面部分资源读不到时自然命中）。
MANDATORY_METRICS: tuple[str, ...] = (
    "workload_replica_total",
    "workload_replica_ready",
    "ns_pod_ready_count",
    "nodeport_reachable_count",
)

#: 会升级成 ``verdict='fail'`` 的命中项（设计 §3/§4：链路不可用 / 拓扑残缺 / 采集失败）。
#: 其余红灯是红色预警（R20 默认黄、配置基线黄、软反亲和漂移黄）。
FAIL_HIT_KEYS: frozenset[str] = frozenset({
    "cluster_unreachable",
    "lane_a_failed",
    "replica_baseline_mismatch",
    "pod_not_ready",
    "pod_restart_growing",
    "warning_event_streak",
    "broker_group_incomplete",
    "broker_group_count_mismatch",
    "broker_role_invalid",
    "node_label_missing",
    "ns_pod_not_ready",
    "ns_vip_unreachable",
    "nodeport_business_down",
})

#: Warning 事件连续出现的轮数达到该值升级为红（设计 R3：同一对象持续 ≥3 轮）。
WARNING_EVENT_STREAK_ROUNDS = 3.0

#: 现场缺省值：取不到时保守按这套判，并在 messages 说明（不静默当无风险）。
DEFAULT_EXPECTED_BROKER_GROUPS = 3.0


@dataclass(frozen=True)
class _Rule:
    key: str
    metric: str
    label: str
    action: str
    lower_is_worse: bool = False
    warning_only: bool = False


#: 阈值型检查项。key 与 ``MqRaw.numeric`` 一一对应。
_RULES: tuple[_Rule, ...] = (
    _Rule("pod_restarts_delta", "rocketmq_pod_restarts_delta", "Pod 当日重启增量",
          "查该 Pod 的 events 与容器退出码：CNI 抖动先看网络插件日志；"
          "OOMKilled 调整 request/limit 后再观察（本集群全是 Burstable）"),
    _Rule("warning_events_1h", "rocketmq_warning_events_1h", "近 1h Warning 事件",
          "逐条核对 Unhealthy / BackOff 事件的対象与原因；连续多轮同一对象要升级处理"),
    _Rule("pv_partition_used_pct", "rocketmq_pv_partition_used_pct", "PV 底层分区水位",
          "确认 store 与 logs 的实际占用（logs 不受 48h 保留期约束，会持续吃盘）；"
          "目录型 PV 时该值属于宿主机整块盘，扩盘前先确认 MQ 与宿主的分盘口径",
          warning_only=True),
    _Rule("broker_heap_ratio", "rocketmq_broker_heap_ratio", "Broker 堆配置占比",
          "堆配置逼近内存 limit 时会被 OOM killer 收割：调大 limit 或调小 Xmx，"
          "并保持 Burstable 的 request 与堆一致",
          warning_only=True),
)


@dataclass(frozen=True)
class _Event:
    key: str
    label: str
    action: str
    level: str = "critical"


#: 事件型检查项：值 > 0 即命中，不走阈值表。是否 ``fail`` 由 FAIL_HIT_KEYS 决定。
_EVENTS: tuple[_Event, ...] = (
    _Event("cluster_unreachable", "KubeSphere API 不可达（K8s 面不可观测）",
           "按 §5.1 第 0 步核验只读凭据与网关放行；不通则切换 apiserver + SA token 备选；"
           "恢复前 K8s 面结论全部按不可观测处理，绝不出全绿"),
    _Event("lane_a_failed", "A 面采集车道失败（本轮无业务指标）",
           "按 lane_a_error 分类定位：1 连接失败 / 2 认证失败 / 3 超时 / 4 响应形状异常 /"
           " 5 权限不足；先恢复通道再谈业务结论"),
    _Event("replica_baseline_mismatch", "workload 副本未达基线（ready ≠ desired）",
           "查未就绪副本的 events 与探针；本集群无 livenessProbe、readiness 有约 60s 盲区，"
           "Pod 可能早已异常而 K8s 迟迟不判 NotReady"),
    _Event("pod_not_ready", "存在非 Ready 的 Pod",
           "逐个查 Pod 的 readiness 流水与容器状态；proxy 曾出现 8080 连续超时（readiness "
           "盲区约 160s），先确认是否还在发生"),
    _Event("pod_restart_growing", "Pod 重启连续多轮增长",
           "保留现场再重启：查上一次退出原因（OOMKilled / 探针失败 / 节点驱逐）"),
    _Event("warning_event_streak", "Warning 事件连续多轮未消除",
           "同一批事件连续 3 轮以上没有消除，按持续性故障处理（不再是抖动）"),
    _Event("broker_group_incomplete", "broker 组内缺 master 或缺 slave",
           "本集群无自动切主（Controller 未部署，模板本身也只有 n0 单点）：缺 master 的组"
           "「可读不可写」，需人工介入恢复；SLAVE 在线不等于 HA 正常"),
    _Event("broker_group_count_mismatch", "broker 分组数与预期形状不符",
           "按 Pod 名尾号重新核对 broker-g0/1/2 的分组与配对；拓扑每轮现算，"
           "先确认是否有 Pod 重建或扩缩容"),
    _Event("broker_role_invalid", "brokerRole 值非法（启动脚本会静默回落 ASYNC_MASTER）",
           "改用 Helm values 修正 brokerRole（只认 SLAVE / SYNC_MASTER / ASYNC_MASTER），"
           "写错的值会让「想做 SLAVE」的实例静默变主（双主风险）"),
    _Event("node_label_missing", "nodeSelector 依赖的节点 label 已丢失（会直接 Pending）",
           "给对应节点补回 dfr.io/role=middleware label；补回前该 workload 的重调度会 Pending"),
    _Event("ns_pod_not_ready", "NameServer Pod 未就绪",
           "3 副本 NS 是路由可用性底线；先看该 Pod 日志（注意 NS 日志落 emptyDir，"
           "Pod 重建即丢），再决定是否重建"),
    _Event("ns_vip_unreachable", "NS NodePort VIP（31871）不可达",
           "从 IIMS 服务端所在网段复测；不通先查防火墙与 kube-proxy，"
           "再查 NS endpoints 是否为空"),
    _Event("nodeport_business_down", "客户端 NodePort 入口不可达（业务入口口径）",
           "业务客户端正走该 NodePort：立刻区分防火墙 / kube-proxy / NetworkPolicy / "
           "Pod 本身，并通知业务方受影响面"),
    _Event("broker_group_same_node", "同组主从落在同一节点（软反亲和漂移）",
           "当前反亲和是 preferred weight=5 的软约束：同组主从可被挤到同一节点，"
           "节点一挂整组消失；申请把反亲和升为 required（Q12）",
           level="warning"),
    _Event("soft_antiaffinity_baseline", "软反亲和基线漂移（与登记基线不符）",
           "调度约束与基线不符：核对 workload 反亲和是否被改动过", level="warning"),
    _Event("no_liveness_probe", "workload 无 livenessProbe（基线项）",
           "基线如此：死锁/假死不会自愈，依赖巡检发现；整改走 Helm（IIMS 只报告不代改）",
           level="warning"),
    _Event("no_readiness_probe", "workload 无 readinessProbe（基线项）",
           "比「只探 TCP」更糟：没有就绪探针，容器一启动就算 Ready，故障实例会直接接流量；"
           "整改走 Helm（IIMS 只报告不代改）", level="warning"),
    _Event("readiness_tcp_only", "readiness 只探 TCP（基线项，约 60s 盲区）",
           "基线如此：端口通不代表服务健康；整改走 Helm（IIMS 只报告不代改）", level="warning"),
    _Event("no_quota", "namespace 未设资源配额（基线项）",
           "基线如此：配合 QoS Burstable，负载抬升会无界挤占节点；整改走运维流程",
           level="warning"),
    _Event("ns_log_emptydir", "NS 日志落 emptyDir（Pod 重建即丢，基线项）",
           "排查 NS 异常前先确认 Pod 是否重建过（日志已丢则只能靠事件推断）", level="warning"),
    _Event("acl_disabled", "ACL 未启用（基线项）",
           "基线如此：namespace 内无 Secret、broker 配置无 aclEnable；是否启用走整改评估",
           level="warning"),
    _Event("burstable_qos", "Burstable QoS（request 与 limit 差 4–8 倍，基线项）",
           "基线如此：节点内存紧张时先被驱逐；整改走 Helm 调 request", level="warning"),
    _Event("prestop_relative_path", "preStop 相对路径且 grace 偏短（基线项）",
           "滚动更新时 mqshutdown 可能被 SIGKILL 打断；整改走 Helm", level="warning"),
    _Event("dashboard_password_plaintext", "Dashboard 口令明文存 ConfigMap（基线项）",
           "改口令须走 Helm + checksum/config 触发 Pod 重建（subPath 不接收热更新）；"
           "IIMS 只报告不代改", level="warning"),
    _Event("dashboard_securitycontext_empty", "Dashboard securityContext 为空（基线项）",
           "以镜像默认用户运行；整改走 Helm 显式 runAsUser", level="warning"),
    _Event("image_label_drift", "workload label 版本与镜像 tag 不一致",
           "更像 chart 模板写死 label（现场 5.4.0 vs 镜像 5.5.02）：以镜像 tag 为权威，"
           "label 漂移只做报告项", level="warning"),
    _Event("pv_partition_hosts_missing", "PV 宿主机缺少 OS 指标（底层分区不可观测）",
           "先在主机监控里登记该宿主机并启用 agent 采集；没有分区水位前容量结论不完整",
           level="warning"),
    _Event("nodeport_unreachable", "NodePort 巡检通道不可达（默认只判黄）",
           "确认是巡检通道还是业务入口（Q9）：前者影响观测、后者影响客户端；"
           "未确认业务影响前不判红",
           level="warning"),
    _Event("dashboard_http_fail", "Dashboard（31028）HTTP 探测失败",
           "Dashboard 是 P1 的 B1 数据源；挂了报「业务面不可观测」，不折算成 MQ 故障",
           level="warning"),
)

#: 检查项 key → 中文名（告警邮件 / 卡片明细共用；从规则与事件表**派生**，
#: 判定层之外不许再写一份同义标签）。verdict 内部的合成键在下面补齐。
ITEM_LABELS: dict[str, str] = {
    **{rule.key: rule.label for rule in _RULES},
    **{event.key: event.label for event in _EVENTS},
    # verdict() 内部的合成命中项（不在 _RULES / _EVENTS 里）
    "incomplete": "巡检完整性",
    "r6a_shallow_only": "NS 一致性（仅浅层）",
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
    th = DEFAULT_ROCKETMQ_THRESHOLDS[metric]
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


def _get(raw: MqRaw, key: str) -> float | None:
    value = raw.numeric.get(key)
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt(value: float) -> str:
    return f"{value:g}"


def numeric_metrics(raw: MqRaw) -> dict[str, float]:
    """**定时采集车道的唯一出口**：给告警 / 时序用的裸值副本。

    车道 a 规定定时车道只记数据，所以这里返回的是纯指标字典——不含 verdict、
    severity、warnings、alerts 或任何判级结果；也不做阈值比较。``lane_*`` 健康位
    由编排层补进返回值，本函数不加工。返回副本，防止调用方改到采集器持有的字典。
    """
    return dict(raw.numeric)


def _now_ts(now: datetime | None) -> float:
    return (now or datetime.now().astimezone()).timestamp()


def _cross_round_state(raw: MqRaw, prior: MqCheck | None, ts: float) -> dict[str, float]:
    """构造给下一轮的快照。所有键都是 float，便于直接 JSON 落库。"""
    state: dict[str, float] = {"ts": ts}
    for key in (
        "pod_restarts_total_max", "pod_restarts_delta", "warning_events_1h",
    ):
        value = _get(raw, key)
        if value is not None:
            state[key] = value

    # Warning 事件连续轮数：本轮有事件则 +1，没有则清零（设计 R3：持续 ≥3 轮升级）。
    prior_state = prior.state if prior is not None else {}
    events = _get(raw, "warning_events_1h")
    streak = prior_state.get("warning_event_streak", 0.0)
    state["warning_event_streak"] = (
        streak + 1.0 if events is not None and events > 0 else 0.0
    )
    return state


def verdict(
    raw: MqRaw,
    *,
    prior: MqCheck | None = None,
    now: datetime | None = None,
    fail_keys: Iterable[str] | None = None,
) -> MqCheck:
    """把一轮原始指标判成 IIMS 二值结论 + 卡片三色。

    Args:
        raw: 采集器输出；缺 key = 该项没采到（**不是 0**）。
        prior: 上一轮的 :class:`MqCheck`，用于重启增量 / 事件连续轮数；没有就只判绝对值。
        now: 注入时钟，便于测试得到确定结果。
        fail_keys: 覆盖 :data:`FAIL_HIT_KEYS`。**不是阈值覆盖**：展示定级固定，
            不随项目配置漂移。

    Returns:
        :class:`MqCheck`。``verdict='fail'`` 时 ``actions`` 保证非空。
    """
    ts = _now_ts(now)
    prior_state = prior.state if prior is not None else {}
    keys = frozenset(fail_keys) if fail_keys is not None else FAIL_HIT_KEYS
    hits: list[_Hit] = []
    notes: list[str] = list(raw.messages)
    actions: list[str] = []

    def add(key: str, level: str, label: str, text: str, action: str = "") -> None:
        hits.append(_Hit(key, level, label, text, action))

    # ---- 0) 车道失败契约（设计 §6.1）：lane_a_ok==0 必出 fail，绝不静默 ----
    lane_ok = _get(raw, "lane_a_ok")
    if lane_ok is not None and lane_ok <= 0:
        error_code = _get(raw, "lane_a_error")
        code_text = {
            1.0: "连接失败", 2.0: "认证失败", 3.0: "超时",
            4.0: "响应形状异常", 5.0: "权限不足",
        }.get(error_code, "未知错误")
        add("lane_a_failed", "critical", "A 面采集车道",
            f"A 面采集失败（{code_text}），本轮无业务指标——K8s 面不可观测",
            "先恢复 A 面通道（凭据 / 网络 / 网关放行），恢复前不得把缺指标当成健康")

    # ---- 1) 关键指标完整性：缺 key 至少 warn，绝不静默当健康 -----------------
    missing = [key for key in MANDATORY_METRICS if _get(raw, key) is None]
    if missing and lane_ok != 0.0:
        add("incomplete", "warning", "巡检完整性",
            f"关键指标未采集到：{'、'.join(missing)}；本轮结论不代表集群健康")
        notes.append("缺失项不得按 0 参与判定（取不到 ≠ 正常）")

    # ---- 2) R1 副本基线 + R2 Pod 状态 ----------------------------------------
    replica_total = _get(raw, "workload_replica_total")
    replica_ready = _get(raw, "workload_replica_ready")
    if (
        replica_total is not None and replica_ready is not None
        and replica_ready < replica_total
    ):
        add("replica_baseline_mismatch", "critical", "副本基线",
            f"workload 副本未达基线（ready {_fmt(replica_ready)} / desired {_fmt(replica_total)}）",
            "查未就绪副本的 events 与探针；先恢复副本再核对拓扑")
    pod_not_ready = _get(raw, "pod_not_ready")
    if pod_not_ready is not None and pod_not_ready > 0:
        add("pod_not_ready", "critical", "Pod 状态",
            f"{_fmt(pod_not_ready)} 个 Pod 非 Ready",
            "逐个查 Pod 的 readiness 流水与容器状态，确认是否还在发生")

    # ---- 3) R2 重启增量（跨轮；无 prior 只判绝对值，不造假红灯） ---------------
    restarts_delta = _get(raw, "pod_restarts_delta")
    if restarts_delta is not None and restarts_delta > 0:
        prev_delta = prior_state.get("pod_restarts_delta", 0.0)
        if prior is not None and prev_delta > 0:
            add("pod_restart_growing", "critical", "Pod 重启",
                "Pod 重启连续两轮增长（上一轮 +"
                f"{_fmt(prev_delta)}，本轮 +{_fmt(restarts_delta)}）",
                "保留现场再重启：查上一次退出原因（OOMKilled / 探针失败 / 节点驱逐）")
        else:
            # 走 _RULES 的阈值黄档（单轮 +1 黄）
            pass

    # ---- 4) R3 Warning 事件：单轮黄、连续 3 轮红 ------------------------------
    events_1h = _get(raw, "warning_events_1h")
    streak = prior_state.get("warning_event_streak", 0.0)
    if (
        events_1h is not None and events_1h > 0
        and prior is not None and streak + 1.0 >= WARNING_EVENT_STREAK_ROUNDS
    ):
        add("warning_event_streak", "critical", "Warning 事件",
            f"Warning 事件已连续 {int(streak + 1.0)} 轮未消除（本轮 {_fmt(events_1h)} 条）",
            "同一批事件按持续性故障处理：逐条核对対象与根因，不再当抖动")
    elif events_1h is not None and events_1h > 0:
        # 连续性不足时落到第 10 段的阈值黄档；连续红档已在此判过，
        # 第 10 段对 warning_events_1h 跳过（见下方 _RULES 循环），避免双发
        pass

    # ---- 5) R4 拓扑（动态重算，不缓存；无自动切主写明人工介入） ----------------
    group_total = _get(raw, "broker_group_total")
    group_missing = _get(raw, "broker_group_incomplete_count")
    if group_missing is not None and group_missing > 0:
        add("broker_group_incomplete", "critical", "broker 分组配对",
            f"{_fmt(group_missing)} 个 broker 组缺 master 或缺 slave（观测 {_fmt(group_total or 0)} 组）",
            "本集群无自动切主（Controller 未部署）：缺 master 的组可读不可写，"
            "需人工介入恢复；SLAVE 在线不等于 HA 正常")
    expected_groups = _get(raw, "expected_broker_groups")
    if expected_groups is None or expected_groups <= 0:
        expected_groups = DEFAULT_EXPECTED_BROKER_GROUPS
        notes.append(
            f"预期分组数未登记，按现场 {_fmt(expected_groups)} 组（broker-g0/1/2）判级"
        )
    if group_total is not None and group_total != expected_groups:
        add("broker_group_count_mismatch", "critical", "broker 分组数",
            f"观测分组数 {_fmt(group_total)} 与预期 {_fmt(expected_groups)} 不符",
            "按 Pod 名尾号重新核对分组；先确认是否有 Pod 重建或扩缩容")
    same_node = _get(raw, "broker_group_same_node")
    if same_node is not None and same_node > 0:
        add("broker_group_same_node", "warning", "同组主从同节点",
            f"{_fmt(same_node)} 个组的 master 与 replica 落在同一节点（软反亲和漂移）")

    # ---- 6) R6a NS 浅层就绪：显式标注「未做协议级」 ---------------------------
    ns_not_ready = _get(raw, "ns_pod_not_ready")
    if ns_not_ready is not None and ns_not_ready > 0:
        add("ns_pod_not_ready", "critical", "NameServer 就绪",
            f"{_fmt(ns_not_ready)} 个 NS Pod 非 Ready",
            "3 副本 NS 是路由可用性底线；先看该 Pod 日志（NS 日志落 emptyDir，重建即丢）")
    ns_vip = _get(raw, "ns_vip_unreachable")
    if ns_vip is not None and ns_vip > 0:
        add("ns_vip_unreachable", "critical", "NS NodePort VIP",
            "NS NodePort（31871）不可达",
            "从 IIMS 服务端所在网段复测；先查防火墙与 kube-proxy，再查 NS endpoints")
    if "ns_shallow_only" in raw.flags:
        notes.append(
            "NS 一致性仅浅层校验（Pod Ready + VIP 存在），未做协议级路由比对"
            "——该结论保持「未覆盖」，不是「通过」（R6b 未启用）"
        )

    # ---- 7) R17 brokerRole 合法性 --------------------------------------------
    broker_role_invalid = _get(raw, "broker_role_invalid")
    if broker_role_invalid is not None and broker_role_invalid > 0:
        add("broker_role_invalid", "critical", "brokerRole 合法性",
            f"{_fmt(broker_role_invalid)} 个 workload 的 brokerRole 值非法",
            "启动脚本只认 SLAVE / SYNC_MASTER / ASYNC_MASTER，其余静默回落 ASYNC_MASTER"
            "（想配 SLAVE 的实例会静默变主）；走 Helm values 修正")

    # ---- 8) R20 NodePort 入口可达性：默认黄，业务口径才红（设计 A3） ----------
    nodeport_down = _get(raw, "nodeport_unreachable")
    business_impact = _get(raw, "r20_business_impact")
    if nodeport_down is not None and nodeport_down > 0:
        if business_impact is not None and business_impact > 0:
            add("nodeport_business_down", "critical", "客户端入口",
                f"{_fmt(nodeport_down)} 个 NodePort 入口不可达（已确认业务经此接入）",
                "区分防火墙 / kube-proxy / NetworkPolicy / Pod 本身，并通知业务方受影响面")
        else:
            notes.append(
                "NodePort 不可达按「巡检通道可用性」判黄——Q9 未确认业务客户端走 NodePort，"
                "不写「业务客户端同受影响」"
            )

    # ---- 9) R15b PV 底层分区：走阈值表与事件表（目录型口径，采集器已写 message） ----

    # ---- 10) 阈值型检查项 -----------------------------------------------------
    for rule in _RULES:
        if rule.key == "pod_restarts_delta":
            if prior is None:
                continue  # 没有上一轮就不判增量（宁可少报一次，不造假红灯）
            if restarts_delta and restarts_delta > 0 and prior_state.get(
                "pod_restarts_delta", 0.0
            ) > 0:
                continue  # 连续增长已按 critical 判过（第 3 段），不再发同现象的黄
        if rule.key == "warning_events_1h" and (
            events_1h is not None and events_1h > 0
            and prior is not None and streak + 1.0 >= WARNING_EVENT_STREAK_ROUNDS
        ):
            continue  # 与第 4 段红档同条件：红已判过，不再补同现象的黄
        value = _get(raw, rule.key)
        if value is None:
            continue
        level = _level_of(value, rule.metric, rule)
        if level is None:
            continue
        th = DEFAULT_ROCKETMQ_THRESHOLDS[rule.metric]
        add(rule.key, level, rule.label,
            f"{rule.label} {_fmt(value)}，{'低于' if rule.lower_is_worse else '超过'}"
            f" {level} 阈值 {_fmt(float(th['critical'] if level == 'critical' else th['warning']))}",
            rule.action if level == "critical" else "")

    # ---- 11) 事件型检查项 -----------------------------------------------------
    # 前面专门段落已带跨轮上下文 / 专属文案处理的 key 在这里跳过，避免双发：
    _HANDLED_ELSEWHERE = frozenset({
        "lane_a_failed",        # 第 0 段（车道失败契约）
        "pod_restart_growing",  # 第 3 段（连续增长的红档）
        "warning_event_streak", # 第 4 段（连续 3 轮的红档）
        "broker_group_same_node",  # 第 5 段（拓扑段落带分组上下文）
        "ns_pod_not_ready",     # 第 6 段
        "ns_vip_unreachable",   # 第 6 段
        "broker_role_invalid",  # 第 7 段
        "nodeport_business_down",  # 第 8 段（业务口径红档）
    })
    for event in _EVENTS:
        if event.key in _HANDLED_ELSEWHERE:
            continue
        value = _get(raw, event.key)
        if value is not None and value > 0:
            add(event.key, event.level, event.label,
                f"{event.label}（{_fmt(value)}）" if value != 1 else event.label,
                event.action if event.level == "critical" else "")

    # ---- 12) 收敛：IIMS 二值 verdict + 卡片三色 -------------------------------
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
        actions.append(
            "按报告分区逐项核对后处置；本集群无自动切主，涉及 broker 主故障需人工介入"
        )

    # 红灯原因进 messages、黄标进 warnings、红色预警进 alerts，三处不重复渲染。
    notes.extend(h.text for h in criticals if h.text not in notes)

    state = _cross_round_state(raw, prior, ts)
    return MqCheck(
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
