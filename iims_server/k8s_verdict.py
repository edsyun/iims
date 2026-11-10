# iims_server/k8s_verdict.py
"""K8s 巡检判定层（**零 I/O 纯函数**；设计稿 §4）。

**本版是 S1 契约骨架**（2026-11-10 后端设计 §12 S1 行）：数据类、阈值/fail 键常量、
唯一推导入口 `derive_status()`、K17 取数判据 `_serving_backends()` 已完整实现；
`verdict()` 的 26 项判定规则体**不在这一版填**——按 §4.4「抑制规则 → 实现位置 →
点名用例」表在 S1b 填充，测试工程师现在就可以对着本文件的签名与 §4.4 表写用例。

三条钉死的结构约束（都来自管理员裁决，改动前先读 §4.6 / D-12）：

1. **档位与 `verdict` 一律现算、不入库**（产品 v4.1 落库边界第④层）。
   表里只存 `hits_json`，任何读取方（报告 / Web 列表 / 告警复核 / 历史重建）
   重建结论的**唯一入口是本模块 `derive_status()`**——不许新增 verdict 列，
   不许在别处再写一份"命中键 → 三色"的推导。
2. **`verdict()` 不接受 thresholds 参数**（照 `flink_verdict.verdict()` 的既有决定）：
   展示定级必须固定，否则同一项目两个 viewer 看到的报告颜色会漂；
   主动告警侧允许按项目覆盖阈值，但**报告卡片颜色不跟着变**。
3. **范围外明细压根不进本模块的输出**（§4.5 最小披露）：`verdict()` 只接受
   `cfg.in_scope` 已展开好的输入，产出只含范围内标识——不是"读的时候记得过滤"。

车道口径与 Flink 一致：**定时车道只调 `numeric_metrics()` 写裸指标，绝不判级**；
只有巡检轮次构造 `K8sCheck`。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

from .k8s_models import (
    EndpointSliceInfo,
    EventInfo,
    NamespaceInfo,
    NodeInfo,
    PodInfo,
    PvcInfo,
    PvInfo,
    ServiceInfo,
    WorkloadInfo,
)

__all__ = [
    "DEFAULT_K8S_THRESHOLDS",
    "K8S_FAIL_KEYS",
    "ITEM_LABELS",
    "ADDRESS_TYPE_FAMILY",
    "K8sRaw",
    "K8sScopeConfig",
    "K8sCheck",
    "Hit",
    "derive_status",
    "fail_keys_fingerprint",
    "numeric_metrics",
    "verdict",
]


# ---------------------------------------------------------------------------
# 输入契约（§4.1）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class K8sRaw:
    """一轮 T1 清单快照 + T2 代理结果 + 缺数记录（采集层产出，判定层只读）。

    - ``endpoint_slices`` 的传入契约是**同一 Service 的全部分片**聚合后整体给入
      （抑制规则 10a：任一分片为空 ≠ 无后端，逐分片判必然误报）；
    - ``gaps`` 记录"取不到"（401/403/404/超时/分页不齐）→ 资源标识 → 中文原因。
      **200 空集合不进 gaps**——那是事实"0 个"（§3.4 / 抑制规则 8）；
    - ``prom`` 是 T2（apiserver 服务代理 → 集群内 Prometheus）结果：
      指标名 → {对象标识 → 值}。代理不可用时对应键**缺失**，不许填 0（A13③）；
    - ``flags`` 预留：S1b 规则体需要的事件窗口/探测形态标记在此登记。
    """

    cluster_id: str
    nodes: tuple[NodeInfo, ...] = ()
    pods: tuple[PodInfo, ...] = ()
    workloads: tuple[WorkloadInfo, ...] = ()
    services: tuple[ServiceInfo, ...] = ()
    endpoint_slices: tuple[EndpointSliceInfo, ...] = ()
    events: tuple[EventInfo, ...] = ()
    pvs: tuple[PvInfo, ...] = ()
    pvcs: tuple[PvcInfo, ...] = ()
    namespaces: tuple[NamespaceInfo, ...] = ()
    #: 其余清单组（storageclasses / ingressclasses / resourcequotas / limitranges /
    #: poddisruptionbudgets / horizontalpodautoscalers / jobs / cronjobs）：
    #: 组名 → 已解析对象元组。**空元组 = 现网真的 0 个**（正常态，不是缺数）。
    extras: dict[str, tuple] = field(default_factory=dict)
    prom: dict[str, dict[str, float]] = field(default_factory=dict)
    gaps: dict[str, str] = field(default_factory=dict)
    flags: frozenset[str] = frozenset()
    elapsed_ms: float = 0.0


@dataclass(frozen=True)
class K8sScopeConfig:
    """范围与人工事实配置（全部来自 `k8s_cluster` / `k8s_expect_empty` /
    `k8s_entry_service` 表，**不来自代码**；§4.1）。"""

    #: 命名空间白名单（已由工作空间展开）。判定层所有对象先过这道闸（抑制规则 5）。
    in_scope: frozenset[str]
    #: namespace → workspace（`kubesphere.io/workspace` 标签派生，§4.7；缺失记
    #: 「未标记工作空间」，不猜、不判红）。
    workspace_of: Mapping[str, str] = field(default_factory=dict)
    #: 「预期为 0」白名单，元素 = 三段式标识 `工作空间/命名空间/名称`（抑制规则 1）。
    expect_empty: frozenset[str] = frozenset()
    #: 对外入口清单（K17 成立的人工事实；不登记就只能把所有 NodePort 空后端一起冤枉判 F）。
    entry_services: frozenset[str] = frozenset()
    #: K3 基线：期望 master / worker 台数（配置事实，不是阈值；None = 未配置不判）。
    expected_master_count: int | None = None
    expected_worker_count: int | None = None
    #: Pending 时限**不在这里**（§4.2 注拍板"不可由配置覆盖"）：规则体直接读
    #: ``DEFAULT_K8S_THRESHOLDS["k8s_pending_seconds"]``，配置形态一旦开口子，
    #: 报告三色就会随项目漂。事件窗口是周期事实不是阈值，保留。
    event_window_seconds: float = 86400.0


# ---------------------------------------------------------------------------
# 展示定级阈值（固定，唯一来源；告警初值在 dao/alert_rules 派生登记，§4.2）
# ---------------------------------------------------------------------------

#: 首期 8 个数字（产品 §6 定稿）。键 = **告警指标名**，与时序裸指标名分属两个键空间。
#: 值域登记（alert_rules.METRIC_MAX_THRESHOLDS）：超配率/工作空间汇总 → 1000
#: （现测 202% / 217%），卷水位 → 100，重启窗口 → 10000，Pending → 86400。
#: "超过 100% 的百分比"与"用量百分比"是两种语义，值域分开登记，不许统一放开。
DEFAULT_K8S_THRESHOLDS: dict[str, dict[str, float]] = {
    # 承诺量/可分配量口径（K4）。主机磁盘的 80/85/70（host_thresholds）与此无关，
    # 不得出现第二份复刻（AGENTS.md §4 第 4 条第 5 档）。
    "k8s_node_limits_mem_pct": {"warning": 85.0, "critical": 100.0},
    "k8s_node_limits_cpu_pct": {"warning": 85.0, "critical": 100.0},
    # 容器组数量占比（K5）：分母 status.capacity.pods，实测 110（F6），不用 250 缺省。
    "k8s_node_pods_pct": {"warning": 90.0, "critical": 100.0},
    # 工作空间 limits 汇总（K6）：**只有红线、不设黄档**。alert_engine 接入本指标时
    # 不得查它的 warning 档——get_threshold 缺档会兜底 80.0，那不是任何人的决定。
    "k8s_workspace_limits_pct": {"critical": 100.0},
    # 重启 24h 窗口增量（K11）。warning=1 来自**本轮原生 lastState 增量**、
    # critical=5 来自 `increase([24h])`，两个来源必须在文案里分列（A13②）。
    "k8s_container_restarts_24h": {"warning": 1.0, "critical": 5.0},
    # Pending 时限（K13）：工程默认值，现网无校准数据——报告与指标标签必须带这句
    # （DevOps Q4 结论）。与 ImagePullBackOff（明确失败）分开判，不许混。
    "k8s_pending_seconds": {"warning": 300.0, "critical": 300.0},
    # PVC 实际用量水位（K23）：语言固定「实际用量 / 卷容量」，与超配率的
    # 「承诺量 / 可分配量」不混；70/85 是卷水位，**不是**主机磁盘档的复刻。
    "k8s_pvc_used_pct": {"warning": 70.0, "critical": 85.0},
}

#: 判 `fail`（轮次异常、飞书通知）的命中键——产品 Q2 拍板"先按这批上一周再调"。
#: 口径调整走配置（`k8s_cluster.fail_keys_json`）+ §4.8 变更记录，**不许改代码发版**。
#: K1 的两个键必须分开：凭据过期 ≠ 集群宕机（抑制规则 7），文案也不同。
#: 项数口径注意：产品说"fail 6 项"指检查项（K1 占两个键），键集合是 7。
K8S_FAIL_KEYS: frozenset[str] = frozenset({
    "cluster_unreachable",       # K1 不可达（`/api/v1/nodes?limit=1` 探针也不通）
    "credential_invalid",        # K1 凭据无效/权限不足（401/403）
    "node_not_ready",            # K2
    "workload_ready_zero",       # K8
    "daemonset_gap_ge2",         # K9
    "entry_service_no_backend",  # K17
    "pvc_lost",                  # K21
})

#: 检查项中文名（报告卡片/规则页展示）。S1 只登记 fail 键与完整性键，S1b 随规则体补齐。
#: 事件型命中（如 K18）的最高档已按产品 v4.2 收窄为 Y（D-13），不在本表 fail 段。
ITEM_LABELS: dict[str, str] = {
    "cluster_unreachable": "集群可达性",
    "credential_invalid": "巡检凭据",
    "node_not_ready": "节点就绪",
    "workload_ready_zero": "副本就绪数",
    "daemonset_gap_ge2": "DaemonSet 覆盖缺口",
    "entry_service_no_backend": "对外入口后端",
    "pvc_lost": "持久卷声明丢失",
    "incomplete": "巡检完整性",
}


# ---------------------------------------------------------------------------
# 结论现算（§4.6 第④层；唯一推导入口）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Hit:
    """一个命中项。`hits_json` 的落库形态就是它的 dict 序列化
    （`{key, level, label, text, action}`，§4.6 表第④行）。"""

    key: str
    level: str  # 'warning' | 'critical'
    label: str
    text: str
    action: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"key": self.key, "level": self.level, "label": self.label,
                "text": self.text, "action": self.action}


def _hit_field(hit: Any, key: str) -> str:
    """`Hit` 对象与 `hits_json` 读回的 dict 两种输入统一取字段（重建路径必用 dict 形态）。"""
    if isinstance(hit, Mapping):
        return str(hit.get(key, ""))
    return str(getattr(hit, key, "") or "")


def derive_status(
    hits: Iterable[Any],
    *,
    fail_keys: Iterable[str] | None = None,
) -> tuple[str, str]:
    """命中键集合 → ``(verdict, severity)``。**档位现算的唯一实现**（D-12）。

    与 `verdict()` 收敛段同规则（照 `flink_verdict` 的三色口径）：

    - ``verdict``：任一 ``critical`` 命中且键 ∈ fail 口径 → ``'fail'``，否则 ``'ok'``；
    - ``severity``：有 critical → ``'critical'``；有 warning → ``'warning'``；否则 ``'ok'``。

    Args:
        hits: `Hit` 或 hits_json 反序列化出的 dict，混着给也行。
        fail_keys: 覆盖 :data:`K8S_FAIL_KEYS`（项目配置 `fail_keys_json` 生效路径）。
            **口径变更的可见性护栏在读取方**：重建视图必须同时带上该轮采集时的
            `fail_keys_fingerprint`（§4.8 验收判据 1），不一致要出标注。
    """
    keys = frozenset(fail_keys) if fail_keys is not None else K8S_FAIL_KEYS
    critical = warning = False
    for hit in hits:
        level = _hit_field(hit, "level")
        if level == "critical":
            critical = True
        elif level == "warning":
            warning = True
    final = "fail" if critical and any(
        _hit_field(h, "level") == "critical" and _hit_field(h, "key") in keys
        for h in _once(hits)
    ) else "ok"
    return final, ("critical" if critical else ("warning" if warning else "ok"))


def _once(hits: Iterable[Any]) -> Sequence[Any]:
    """允许生成器输入：`any()` 短路会吃掉半截迭代，先固化再复用。"""
    return hits if isinstance(hits, Sequence) else list(hits)


def fail_keys_fingerprint(fail_keys: Iterable[str]) -> str:
    """fail 口径集合的稳定指纹（§4.8①：`sha256(sorted(keys))[:12]`）。

    采集那一刻写进 `k8s_check.fail_keys_fingerprint`，重建视图拿它和**当前**配置比，
    不一致就把"口径已变更（生效于 X）"标在历史轮次上——这是"结论现算会重述历史"
    的唯一可见性护栏，不是可选项。
    """
    joined = "\n".join(sorted(set(fail_keys)))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# K17 取数判据（抑制规则 10a / 10b；S1 完整实现，规则体 S1b 调用）
# ---------------------------------------------------------------------------

#: addressType 字面量 → 地址族 的**唯一映射表**（管理员 seq=127 裁决表驱动 +
#: seq=136 verbatim 重采定稿内容）。判定逻辑只许查这张表，**不散落字符串比较**，
#: **判族只看 `slice.addressType`，绝不引用 endpoint 级 `hostname` 字段**
#: （verbatim 实证：headless 服务靠 endpoint 级 `hostname` 表达、所属切片仍是
#: `IPv4`——endpoint.hostname ≠ addressType: Hostname，用它过滤是把两个概念混了）。
#: 族的三档语义：
#:   * ``"ip"``      → 计入后端数；
#:   * ``"hostname"``/``"fqdn"`` → 排除（**已评估**但不计数，与"未评估"不同档）；
#:   * 表外字面量     → 该切片**未评估**并记原因，绝不静默跳过。
#: 表内容的 verbatim 依据（31 切片全量重采，sha256 96a9faf1…d3a48）：
#:   * ``"IPv4"``：**31/31 实测值**；上游 `discovery/v1` 常量 `AddressTypeIP = "IPv4"`
#:     （v1beta1 时代才是 `IP`——所以 `IP` **不进表**，落到未评估分支是可审计的正确行为）；
#:   * ``"IPv6"``：按上游语义同族登记，**现网 0 例**；
#:   * ``"Hostname"``/``"FQDN"``：**现网 0 例，防御性条款**（由上游语义与未来升级
#:     支撑，不由现网样本证明——排除它们防的是"把非 IP 端点当后端计数"）。
ADDRESS_TYPE_FAMILY: dict[str, str] = {
    "IPv4": "ip",
    "IPv6": "ip",          # 现网 0 例，上游同族登记
    "Hostname": "hostname",  # 现网 0 例，防御性
    "FQDN": "fqdn",          # 现网 0 例，防御性
}

#: 排除族（在表里、但只评估不计数）。
_EXCLUDED_FAMILIES = frozenset({"hostname", "fqdn"})


def _address_type_family(value: str) -> tuple[str, str]:
    """addressType 原文 → ``(族|'unknown', 表键原文)``。**只查表，不比字符串**。"""
    token = (value or "").strip()
    family = ADDRESS_TYPE_FAMILY.get(token)
    return (family if family is not None else "unknown"), token


def _serving_backends(
    slices: Sequence[EndpointSliceInfo],
) -> tuple[int, list[str]]:
    """一个 Service 的**全部分片**里"仍在承接流量"的后端数 + 未评估切片清单。

    返回 ``(count, unevaluated)``：``unevaluated`` 是"addressType 不在映射表里"的
    切片标识（``命名空间/切片名: 原值``）。**调用方拿到非空 unevaluated 时该 Service
    判「未评估 + 原因」，绝不判悬空、也绝不静默忽略**——K17 是本期唯一新增 fail 项，
    静默过滤未知形态等于给它开一条造假 F / 漏真 F 的双向通道。

    三条钉死的语义（§4.4 第 10a/10b 行 + 管理员 seq=118/127/136 三轮裁决）：

    1. 只数 **IP 族**分片（按 :data:`ADDRESS_TYPE_FAMILY` 查表；verbatim 现网 31/31
       为 ``IPv4``），``Hostname``/``FQDN`` 族排除、不得当成有 IP 后端——该两支
       **现网 0 例、属防御性条款**（headless 在现网靠 endpoint 级 ``hostname`` 字段
       表达，切片本身仍是 IPv4；判族不许碰那个字段）；
    2. **读 `serving` 不读 `ready`**：滚动发布窗口内 terminating 但仍承接流量的后端
       不该被当成"没后端"（`serving=true` 正是为这个语义设计的）；
    3. **缺 `serving` 键回退数 `ready is True`**（F12：现网 12 个系统切片压根没有
       `serving` 键）。`None` = 键不存在，`False` = 明确不为真——两种输入不同处理，
       所以这里绝不写隐式默认。

    ``endpoints: null`` 与 ``[]`` 在解析层已归一为同一个空元组（F11），**判定层
    看不到 `None` 形态**；归一后 0 后端走同一条判据 → F，不许抛错、不许跳过、
    不许退化成"取不到"（"取不到"只属于 gaps 那一路）。

    分片任一为空 **≠** 无后端（10a 主句）：必须全部分片聚合完再判——本函数的入参
    契约就是"同一 Service 的全部分片"，调用方逐分片调用是错的。
    """
    count = 0
    unevaluated: list[str] = []
    for sl in slices:
        family, token = _address_type_family(sl.address_type)
        if family == "unknown":
            unevaluated.append(f"{sl.namespace}/{sl.name}: {token or '(空)'}")
            continue
        if family in _EXCLUDED_FAMILIES:
            continue                                   # Hostname / FQDN：显式排除，不是未评估
        for ep in sl.endpoints:
            if ep.serving is True or (ep.serving is None and ep.ready is True):
                count += 1
    return count, unevaluated


# ---------------------------------------------------------------------------
# 对外入口（规则体 S1b 填充；签名即契约，测试可直接依赖）
# ---------------------------------------------------------------------------


def numeric_metrics(raw: K8sRaw) -> dict[str, float]:
    """定时车道唯一出口：裸指标（含两口径超配率、容器组数量、覆盖度分母分子）。

    **绝不判级**（与 `flink_collect` 车道 a 同规）。聚合数字必须在这里齐全——
    落库边界第①层（§4.6）要求重建份不丢聚合数。
    """
    raise NotImplementedError("S1 契约骨架：实现随 S1b 规则体填充（设计稿 §4.4 表）")


def verdict(
    raw: K8sRaw,
    *,
    cfg: K8sScopeConfig,
    prior: K8sCheck | None = None,
    now: datetime | None = None,
    fail_keys: Iterable[str] | None = None,
) -> K8sCheck:
    """一轮快照 → `K8sCheck`（26 项判定 + 11 条抑制规则；§4.3 / §4.4 表）。

    - **零 I/O**：全部输入都在 `raw`/`cfg`/`prior` 里，假 HTTP 覆盖不到的抑制规则
      靠本函数纯单测（产品 A3 的前提）；
    - 返回的 `verdict`/`severity` 供编排当场用；**落库只落 `hits`**，
      读回时一律 `derive_status()` 现算（不许存档位）；
    - `pending_manual`：K19b「待人工确认项」独立区块（本期唯一无法机器闭环的环节，
      藏起来等于假装没有缺口）；
    - `verdict()` 不接受 thresholds 参数（展示定级固定，模块头注 2）；
      `fail_keys=None` 用 :data:`K8S_FAIL_KEYS` 代码缺省。
    """
    raise NotImplementedError("S1 契约骨架：判定规则体按 §4.4 表在 S1b 填充")


@dataclass(frozen=True)
class K8sCheck:
    """一个集群这一轮的结论（与 `FlinkCheck` 同形状 + `hits`/`pending_manual` 两字段）。

    `verdict`/`severity` 的语义与 Flink 完全一致（二值结论 + 卡片三色；
    critical 且 verdict='ok' 显示「需关注」不是「异常」）。
    """

    verdict: str
    severity: str = "ok"
    #: 命中项集合（`Hit.as_dict()` 形态）——**落库只落这个 + fingerprint**（§4.6 ④）。
    hits: list[dict[str, str]] = field(default_factory=list)
    metrics: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    fail_reasons: list[str] = field(default_factory=list)
    #: 待人工确认项（K19b）：报告与 Web 都要独立成区块，不许只塞处置建议小字。
    pending_manual: list[str] = field(default_factory=list)
    #: 给下一轮用的跨轮快照（纯 float，可 JSON 序列化），不是展示数据。
    state: dict[str, float] = field(default_factory=dict)
    alert_keys: list[str] = field(default_factory=list)
    warning_keys: list[str] = field(default_factory=list)

    @property
    def is_fail(self) -> bool:
        return self.verdict == "fail"

    @property
    def needs_attention(self) -> bool:
        """红色预警：可用但在恶化，卡片显示「需关注」而非「异常」。"""
        return self.severity == "critical" and not self.is_fail
