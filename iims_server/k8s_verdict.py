# iims_server/k8s_verdict.py
"""K8s 巡检判定层（**零 I/O 纯函数**；设计稿 §4）。

P0 判据项的**唯一登记表是 `K_ITEM_PHASE`**（K 码 → 批次归属：`S1b 已实现` /
`S2 装配`——标 S2 是"归属"不是"未做"，验收落点在 S2 报告/Web 装配出口）。
"P0 共几项"这类计数话一律引用这张表与需求快照
`tests/fixtures/k8s-inspection-p0-items.json`（字面项数只住快照一处），
模块文档、测试头、报告都不许各写数字
（数字有两处写法就必然漂移）。本文件的签名与常量就是全部对外契约：
`derive_status()` 是唯一推导入口，`verdict()` 是规则体总入口，阈值字面量只住
本模块（守卫 `tests/test_k8s_threshold_single_source.py` 全仓扫表形态）。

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
    IngressInfo,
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
    "K_ITEM_PHASE",
    "PHASE_S1B",
    "PHASE_S2",
    "ADDRESS_TYPE_FAMILY",
    "K8sRaw",
    "K8sScopeConfig",
    "K8sCheck",
    "Hit",
    "derive_status",
    "fail_keys_fingerprint",
    "numeric_metrics",
    "split_entry_ident",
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
    "cluster_unreachable",       # K1 不可达（nodes `limit=1` 存活探针也不通，路径见采集层常量表）
    "credential_invalid",        # K1 凭据无效/权限不足（401/403）
    "node_not_ready",            # K2
    "workload_ready_zero",       # K8
    "daemonset_gap_ge2",         # K9
    "entry_service_no_backend",  # K17
    "pvc_lost",                  # K21
})

#: 检查项中文名（报告卡片 / 告警邮件 / 规则页展示的唯一标签来源）。
#: S1b 规则体补齐；事件型最高档已按产品 v4.2 收窄为 Y（D-13），不在 fail 段。
#: K17 的摘流态（entry_service_draining）与未评估态（entry_service_unevaluated）
#: 是两个不同事实，档位与文案都不同，绝不复用同一个 key。
ITEM_LABELS: dict[str, str] = {
    "cluster_unreachable": "集群可达性",
    "credential_invalid": "巡检凭据",
    "node_not_ready": "节点就绪",
    "workload_ready_zero": "副本就绪数",
    "daemonset_gap_ge2": "DaemonSet 覆盖缺口",
    "entry_service_no_backend": "对外入口后端",
    "pvc_lost": "持久卷声明丢失",
    "incomplete": "巡检完整性",
    # —— S1b 规则体新增项（非 fail，走 R/Y）——
    "node_not_ready_risk": "节点压力",                 # K2：磁盘/内存/PID 压力
    "node_unschedulable": "节点人为封盘",              # K2：cordoned
    "controlplane_scale": "控制面规模",                # K3：与基线偏差
    "nodes_list_empty": "节点清单为空（未评估）",       # K3 D6：R + 未评估标注，不升 F
    "limits_overcommit": "节点承诺超配",               # K4
    "pod_count_capacity": "节点容器组容量",            # K5
    "workspace_overcommit": "工作空间承诺汇总",        # K6
    "workload_scaled_to_zero": "副本缩容到 0",         # K8 白名单外
    "workload_ready_partial": "副本未全部就绪",        # K8 0<ready<desired
    "daemonset_gap": "DaemonSet 单点缺口",             # K9 缺口 1
    "pod_abnormal_wait": "容器异常等待",               # K10
    "container_restarts": "容器重启",                  # K11
    "replica_concentration": "副本分布集中",           # K12
    "pending_overdue": "调度 Pending 超时",            # K13
    "probe_missing": "健康探针缺失",                   # K14
    "rollout_stalled": "滚动更新卡住",                 # K15
    "entry_service_draining": "对外入口摘流中",        # K17 态②：全 terminating
    "entry_service_unevaluated": "服务后端地址族未识别", # K17/K18/10a：addressType 表外
    "service_no_backend": "服务无就绪后端",            # K18
    "service_no_backend_selector": "服务选择器空转",   # K18 selector 非空且后端为 0
    "nodeport_confusable": "易误连 NodePort",          # K19
    "warning_events": "Warning 事件增量",              # K20
    "pvc_pending": "PVC 未绑定",                       # K21
    "pvc_usage": "存储卷用量水位",                     # K23
    "pv_residual": "PV 残留待回收",                    # K24
}


# ---------------------------------------------------------------------------
# P0 项 → 批次归属 唯一登记表（产品 §8.2 计数落点；docstring/测试头/报告一律引用本表）
# ---------------------------------------------------------------------------

PHASE_S1B = "S1b 已实现"
#: **标 S2 是"归属"不是"未做"**（v4.9 拍板）：L4 三项 + K7 的验收落点本来就在
#: S2 的报告/Web 装配出口——判定层对 L4 三项**只统计、只出汇总提示、不出判级键**
#: （D1：L4 只进报告不判级；ITEM_LABELS 不含这三键是正确形态，不是缺口）。
#: 装配出口断言**已入测试套件**（2026-11-13，`tests/test_report_k8s.py`）：报告出口与
#: 轮次报告重建（Web 预览）出口各一组，红绿灯用绿灯基线差分钉住，不等待判定层键。
PHASE_S2 = "S2 装配"

#: P0 项逐行登记（分层与 §5 表一致；**行数与键集的比对交给需求快照**，本表不写项数）。
#: K7 的"展示版本与实际版本错配"验收落点在报告装配（版本探针载荷 → 报告行），
#: 按归属登记，同样不是缺口。
K_ITEM_PHASE: dict[str, str] = {
    # L0（7）
    "K1": PHASE_S1B, "K2": PHASE_S1B, "K3": PHASE_S1B, "K4": PHASE_S1B,
    "K5": PHASE_S1B, "K6": PHASE_S1B,
    "K7": PHASE_S2,
    # L1（7）
    "K8": PHASE_S1B, "K9": PHASE_S1B, "K10": PHASE_S1B, "K11": PHASE_S1B,
    "K12": PHASE_S1B, "K13": PHASE_S1B, "K14": PHASE_S1B,
    # L2 入口面（5）
    "K17": PHASE_S1B, "K18": PHASE_S1B, "K19": PHASE_S1B, "K19b": PHASE_S1B,
    "K19c": PHASE_S1B,
    # L3 事件与存储（4）
    "K20": PHASE_S1B, "K21": PHASE_S1B, "K22": PHASE_S1B, "K23": PHASE_S1B,
    # L4 治理汇总（3，§11-N10/N11：统计与汇总提示在本层，判级键**刻意不出**）
    "K25": PHASE_S2, "K27": PHASE_S2, "K28": PHASE_S2,
}

# ---------------------------------------------------------------------------
# 两套**不得互换**的文案常量（D12；K17 态①「从未起来」vs 态②「正在摘流」）
# 值班据文案即可判读处置方向，用例断言两者可区分——所以是模块级常量，不是行内串。
# ---------------------------------------------------------------------------

#: K17 态①：无端点，或有端点但存在非 terminating 者（含缺 terminating 键，v4.7 定档）。
_K17_STATE1_TEXT = "对外入口没有可接流量的后端且不在摘流；请核对 selector / 副本是否为 0 / 是否白名单漏配"
_K17_STATE1_ACTION = "核对该 Service 的 selector 是否匹配到副本、后端工作负载 readyReplicas 是否为 0；若为计划内停用请登记进「预期为 0」白名单"
#: K17 态②：全部 serving=false 且全部 terminating=true（正在被摘流）。
_K17_STATE2_TEXT = "对外入口全部后端正在被摘流（滚动更新 / 节点排水窗口），暂无可接流量后端"
_K17_STATE2_ACTION = "滚动 / 排水窗口内属预期，先观察下一轮是否恢复 serving；无需干预"
#: K17 态②跨轮持续（第 3 轮起）只把文案换成卡住版，档位仍 R 不升 F（stuck 出口在 K9/K11）。
_K17_STATE2_STUCK_TEXT = "端点卡在 terminating 跨轮未消，入口实际已长时间无流量，请核对 Terminating 卡住的 Pod / finalizer / 节点状态"
#: 缺 serving 键回退计数的统一说明（10b②，v4.7 扩为"两键缺省同源"）。
_K17_FALLBACK_NOTE = "该切片无 serving/terminating 语义，已按 ready 计数并定为非 terminating"

#: 待人工确认项（K19b）固定文案——本期唯一无法机器闭环的环节，独立成区块不许塞小字。
_K19B_MANUAL_CHECK = "核对集群外上游（dfr-nginx1/2 与 keepalived VIP）是否仍指向该 NodePort"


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


def _ts(now: datetime | None) -> float:
    return (now or datetime.now()).timestamp()


def _in_scope(cfg: K8sScopeConfig, namespace: str) -> bool:
    """命名空间是否在本范围。空 `in_scope` = 全集群范围（平台级车道）。"""
    return not cfg.in_scope or namespace in cfg.in_scope


def _ident(cfg: K8sScopeConfig, namespace: str, name: str) -> str:
    """抑制规则 5：对象标识一律 `工作空间/命名空间/名称` 三段式（范围内才用）。"""
    return f"{cfg.workspace_of.get(namespace, '未标记')}/{namespace}/{name}"


def _live_scheduled(pods) -> list:
    """K4/K5 分子集合：已调度（`node_name` 非空）且 phase ∈ {Running, Pending}。

    `Succeeded`/`Failed`（含 Evicted）不贡献 limits（不再占用可分配量）；
    未调度的 Pending 不归任何节点（`node_name` 为空天然被这里挡掉）。
    """
    return [p for p in pods if p.node_name and p.phase in ("Running", "Pending")]


def _slices_by_service(raw: K8sRaw) -> dict[tuple[str, str], list[EndpointSliceInfo]]:
    """按 `(命名空间, 服务名)` 聚合**全部分片**（10a 的输入契约，判定层只吃聚合结果）。"""
    out: dict[tuple[str, str], list[EndpointSliceInfo]] = {}
    for sl in raw.endpoint_slices:
        out.setdefault((sl.namespace, sl.service_name), []).append(sl)
    return out


def _term_all_true(slices: Sequence[EndpointSliceInfo]) -> bool:
    """态② 判据：有端点且**全部端点 `terminating is True`**（显式真，缺键不算）。

    v4.7 裁定：缺 `terminating` 键按非 terminating 计 → 只要有一个端点不是显式 True
    就不进态②（态② 是豁免分支，豁免须由显式 `terminating=true` 支撑）。
    空端点（`null`/`[]`）不算态②——那是态①。
    """
    eps = [ep for sl in slices for ep in sl.endpoints]
    return bool(eps) and all(ep.terminating is True for ep in eps)


def _semantics_fallback(slices: Sequence[EndpointSliceInfo]) -> bool:
    """本轮该服务的计数/定档是否发生了"两键缺省同源"回退（v4.7 第 2 条）。

    缺 `serving` → 随 `ready` 计数；缺 `terminating` → 按非 terminating 定档。
    发生过就必须往 `messages` 记一句统一回退原因（`_K17_FALLBACK_NOTE`）——
    回退是口径不是隐瞒，12/78 的现网数据支撑要能被读者看见。
    """
    return any(ep.serving is None or ep.terminating is None
               for sl in slices for ep in sl.endpoints)


def numeric_metrics(raw: K8sRaw) -> dict[str, float]:
    """定时车道唯一出口：裸指标（**节点全量口径 = 判级口径**），绝不判级。

    时序只存这条口径（§4.6 + 产品 §7.2）：本范围口径只在巡检轮次卡片出现，
    不进趋势——否则同一节点两条曲线，读者分不清哪条算数。
    分母 `capacity.pods`/`allocatable` 缺失时用实测缺省并在返回里**不产出该 key**
    （缺分母 = 该项不输出，不是 0）。
    """
    out: dict[str, float] = {}
    live = _live_scheduled(raw.pods)
    out["k8s:nodes:total"] = float(len(raw.nodes))
    out["k8s:nodes:not_ready"] = float(sum(1 for n in raw.nodes if n.ready != "True"))
    out["k8s:pods:total"] = float(len(raw.pods))
    out["k8s:pods:unscheduled_pending"] = float(
        sum(1 for p in raw.pods if p.phase == "Pending" and not p.node_name))
    for n in raw.nodes:
        on_node = [p for p in live if p.node_name == n.name]
        if n.allocatable_memory:
            lim = sum(p.limits_memory for p in on_node if p.limits_memory)
            out[f"k8s:{n.name}:limits_mem_pct"] = round(lim / n.allocatable_memory * 100, 1)
        if n.allocatable_cpu:
            lim = sum(p.limits_cpu for p in on_node if p.limits_cpu)
            out[f"k8s:{n.name}:limits_cpu_pct"] = round(lim / n.allocatable_cpu * 100, 1)
        cap = n.capacity_pods
        if cap:
            out[f"k8s:{n.name}:pods_pct"] = round(len(on_node) / cap * 100, 1)
    return out


def verdict(
    raw: K8sRaw,
    *,
    cfg: K8sScopeConfig,
    prior: K8sCheck | None = None,
    now: datetime | None = None,
    fail_keys: Iterable[str] | None = None,
) -> K8sCheck:
    """一轮清单快照 → `K8sCheck`（判据项清单见 `K_ITEM_PHASE`；抑制规则 §4.4 表）。

    零 I/O：输入全在 `raw`/`cfg`/`prior`。产出只含 `cfg.in_scope` 内的对象标识（§4.5），
    范围外一律折叠成聚合数。**落库只取 `hits`**，读回时 `derive_status()` 现算。

    fail 语义收窄（D12）：K17 只有态①（无端点 / 有端点但非全 terminating）当轮判 F；
    摘流态② 走状态类两轮链，最多 R，卡住持续只换文案不升档。
    """
    ts = _ts(now)
    prior_state = dict(prior.state) if prior is not None else {}
    keys = frozenset(fail_keys) if fail_keys is not None else K8S_FAIL_KEYS
    hits: list[Hit] = []
    # K8sRaw 没有 messages 字段（不同于 FlinkRaw）：编排层原因一律走 `gaps` 结构化通道，
    # 这里把每条 gap 渲染成中文 messages——"取不到"必须被读者看见（§4 第 1 条）。
    notes: list[str] = [f"{res} 本轮不可得：{reason}" for res, reason in sorted(raw.gaps.items())]
    actions: list[str] = []
    metrics: dict[str, str] = {}
    pending_manual: list[str] = []
    state: dict[str, float] = {}

    def add(key: str, level: str, text: str, action: str = "") -> None:
        hits.append(Hit(key, level, ITEM_LABELS.get(key, key), text, action))

    def stateful(key: str) -> int:
        """状态类命中（K17 摘流态）连续轮数：本轮成立返回 1/2/3…（3 封顶=卡住）。"""
        streak = int(prior_state.get(f"streak:{key}", 0)) + 1
        state[f"streak:{key}"] = float(min(streak, 3))
        return streak

    def gap_of(resource: str) -> str | None:
        """某判级资源是否"取不到"（403/404/超时）。空集合**不算**缺数（§3.4）。"""
        return raw.gaps.get(resource)

    # ---- 0) K1：不可达 / 凭据失效——整轮只判一次，早退（抑制规则 7）--------------
    if "cluster_unreachable" in raw.flags:
        add("cluster_unreachable", "critical", "集群/控制台不可达", "核对 console NodePort 端点与网络路径")
        return _finalize(raw, cfg, hits, notes, metrics, actions, pending_manual, state, ts, keys)
    if "credential_invalid" in raw.flags:
        add("credential_invalid", "critical", "凭据无效或权限不足，请检查配置", "核对只读 SA token 是否过期/被撤")
        return _finalize(raw, cfg, hits, notes, metrics, actions, pending_manual, state, ts, keys)

    # ---- 1) 判级资源完整性：缺关键项 → incomplete warning，绝不静默当健康 --------
    core = ("nodes", "pods", "services")
    missing = [r for r in core if gap_of(r)]
    if gap_of("endpointslices") and cfg.entry_services:
        missing.append("endpointslices")
    if missing:
        add("incomplete", "warning",
            f"关键清单未取到：{'、'.join(missing)}；本轮结论不代表集群健康")
        notes.append("缺失项不得按 0 参与判定（取不到 ≠ 正常，§4 第 1 条）")

    live = _live_scheduled(raw.pods)
    slices_by_svc = _slices_by_service(raw)
    svc_index = {(s.namespace, s.name): s for s in raw.services}

    _nodes(cfg, raw, hits, notes, metrics, state, add)
    _capacity(cfg, raw, live, hits, notes, metrics, add)
    _workloads(cfg, raw, hits, notes, metrics, state, prior_state, add)
    _pods(cfg, raw, live, hits, notes, metrics, state, prior_state, ts, add)
    _entry_services(cfg, raw, slices_by_svc, svc_index, hits, notes, metrics,
                    state, prior_state, ts, pending_manual, add)
    _services(cfg, raw, slices_by_svc, hits, notes, add)
    _events(cfg, raw, hits, notes, metrics, ts, add)
    _storage(cfg, raw, hits, notes, metrics, add)
    _governance(cfg, raw, live, notes, metrics)

    return _finalize(raw, cfg, hits, notes, metrics, actions, pending_manual,
                     state, ts, keys)


# ---- 规则体分节（每节一个纯函数，对应 §4.4 表的实现位置；全部可独立单测）------


def _nodes(cfg, raw, hits, notes, metrics, state, add) -> None:
    """K2 节点就绪 + K3 控制面规模。"""
    if not raw.nodes and not raw.gaps.get("nodes"):
        # K3 D6：节点清单为空 → R + 未评估标注，不升 fail（K1 已握有整轮不可达的 F 语义）
        add("nodes_list_empty", "critical", "节点清单为空，本项未评估",
            "核对 nodes API 是否放行与 RBAC 是否覆盖")
        return
    not_ready = [n.name for n in raw.nodes if n.ready != "True"]
    if not_ready:
        add("node_not_ready", "critical",
            f"节点未就绪：{'、'.join(not_ready)}", "查 kubelet / 网络 / NotReady 事件")
    press = [n.name for n in raw.nodes
             if "True" in (n.memory_pressure, n.disk_pressure, n.pid_pressure)]
    if press:
        add("node_not_ready_risk", "critical",
            f"节点资源压力（内存/磁盘/PID）：{'、'.join(press)}", "结合主机巡检定位压力源")
    cordoned = [n.name for n in raw.nodes if n.unschedulable]
    if cordoned:
        add("node_unschedulable", "critical",
            f"节点被人为封盘（cordoned，非故障）：{'、'.join(cordoned)}",
            "确认是否计划内维护，结束及时 uncordon")
    masters = sum(1 for n in raw.nodes if n.master)
    workers = len(raw.nodes) - masters
    if cfg.expected_master_count is not None and masters < cfg.expected_master_count:
        add("controlplane_scale", "critical",
            f"master 数 {masters} 低于基线 {cfg.expected_master_count}", "核对控制面副本健康")
    metrics["nodes"] = f"{masters} master / {workers} worker"


def _capacity(cfg, raw, live, hits, notes, metrics, add) -> None:
    """K4 超配率（两口径并列）+ K5 容器组数量 + K6 工作空间汇总。"""
    for n in raw.nodes:
        on_node = [p for p in live if p.node_name == n.name]
        on_scope = [p for p in on_node if _in_scope(cfg, p.namespace)]
        if n.allocatable_memory:
            _overcommit_dim(cfg, n, on_node, on_scope, "memory",
                            "k8s_node_limits_mem_pct", hits, notes, metrics, add)
        if n.allocatable_cpu:
            _overcommit_dim(cfg, n, on_node, on_scope, "cpu",
                            "k8s_node_limits_cpu_pct", hits, notes, metrics, add)
        cap = n.capacity_pods
        if cap:
            pct = len(on_node) / cap * 100
            metrics[f"pods:{n.name}"] = f"{len(on_node)}/{cap}"
            if pct >= 100:
                add("pod_count_capacity", "critical",
                    f"节点 {n.name} 容器组数 {len(on_node)}/{cap}（{pct:.0f}%）已达上限，新 Pod 必然 FailedScheduling",
                    "扩容节点或释放该节点负载")
            elif pct >= 90:
                add("pod_count_capacity", "warning",
                    f"节点 {n.name} 容器组数 {len(on_node)}/{cap}（{pct:.0f}%）接近上限",
                    "关注容量增长")
        elif n.name:
            notes.append(f"节点 {n.name} 未取到 capacity.pods，该项分母缺失不判级")
    _workspace_summary(cfg, raw, live, hits, metrics, add)


def _workspace_summary(cfg, raw, live, hits, metrics, add) -> None:
    """K6 集群层承诺汇总：`Σlimits / Σallocatable` 现算，只有红线（无黄档）。

    两口径各出一个数、**各自标名**（产品 §7.1：不标注口径会被值班当成"数字对不上"）：
    整集群合计 + 本范围（工作空间白名单）合计。**不复刻 KS 控制台 110% 那个展示口径**
    （§13 与产品 Q3：那个数字在标准 K8s API 下没有 ResourceQuota 对象，只作展示并列）。
    """
    alloc_m = sum(n.allocatable_memory or 0 for n in raw.nodes)
    alloc_c = sum(n.allocatable_cpu or 0 for n in raw.nodes)
    if not alloc_m or not alloc_c:
        return
    cluster_m = sum(p.limits_memory or 0 for p in live)
    scope_m = sum(p.limits_memory or 0 for p in live if _in_scope(cfg, p.namespace))
    cluster_pct = cluster_m / alloc_m * 100
    scope_pct = scope_m / alloc_m * 100
    metrics["cluster_limits_mem_pct"] = f"{cluster_pct:.0f}%"
    metrics["scope_limits_mem_pct"] = f"{scope_pct:.0f}%"
    if cluster_pct >= 100 or scope_pct >= 100:
        add("workspace_overcommit", "critical",
            f"承诺量汇总超可分配：整集群 {cluster_pct:.0f}%、本范围 {scope_pct:.0f}%"
            "（Σlimits/Σallocatable 现算，不含 KS 控制台展示口径）",
            "扩容节点池或下调 limits 承诺，避免峰值驱逐")


def _overcommit_dim(cfg, n, on_node, on_scope, dim, metric, hits, notes, metrics, add) -> None:
    alloc = n.allocatable_memory if dim == "memory" else n.allocatable_cpu
    key = "limits_memory" if dim == "memory" else "limits_cpu"
    req_key = "requests_memory" if dim == "memory" else "requests_cpu"
    full = sum(getattr(p, key) or 0 for p in on_node)
    scope = sum(getattr(p, key) or 0 for p in on_scope)
    req = sum(getattr(p, req_key) or 0 for p in on_node)
    pct = full / alloc * 100
    unit = "内存" if dim == "memory" else "CPU"
    metrics[f"overcommit:{n.name}:{dim}"] = f"{pct:.0f}%"
    if pct >= 100:
        contribs = _top_contributors(cfg, on_scope, key, 3)
        extra = ""
        if len(on_node) > len(on_scope):
            other = sum(getattr(p, key) or 0 for p in on_node if not _in_scope(cfg, p.namespace))
            extra = f"；另有范围外负载贡献（详见容量口径，明细需平台级权限）"
        text = (f"节点 {n.name} {unit} limits 超配 {pct:.0f}%（承诺量/可分配量）；"
                f"requests 占比 {req / alloc * 100:.0f}%（调度按 requests 放行、峰值按 limits 抢占）")
        if pct >= 150:
            text += "；该节点任何一次内存尖峰都可能触发 OOM 驱逐"
        add("limits_overcommit", "critical", f"{text}。本范围前 3 贡献者：{contribs}{extra}",
            "先加反亲和/拓扑分布再扩容，勿在故障窗口手工重调度")
    elif pct >= 85:
        add("limits_overcommit", "warning",
            f"节点 {n.name} {unit} limits 超配 {pct:.0f}%（承诺量/可分配量）接近上限",
            "关注后续扩容对超配的影响")


def _top_contributors(cfg, on_scope, key, limit) -> str:
    """抑制规则 5 + §7.4：本范围内取 limits 贡献前 N 个工作负载三段式标识。"""
    agg: dict[tuple[str, str], float] = {}
    for p in on_scope:
        owner = (p.namespace, p.owner_name or p.name)
        agg[owner] = agg.get(owner, 0.0) + (getattr(p, key) or 0)
    top = sorted(agg.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return "、".join(f"{ns}/{name}" for (ns, name), _ in top) or "（无）"


def _workloads(cfg, raw, hits, notes, metrics, state, prior_state, add) -> None:
    """K8 副本就绪 + K9 DaemonSet 缺口 + K15 滚动卡住。"""
    zero_whitelisted = 0
    for w in raw.workloads:
        if w.kind == "DaemonSet":
            _daemonset(cfg, w, state, prior_state, add)
            continue
        ident = _ident(cfg, w.namespace, w.name)
        desired = w.desired or 0
        ready = w.ready or 0
        if desired == 0:
            if ident in cfg.expect_empty:
                zero_whitelisted += 1
            else:
                add("workload_scaled_to_zero", "critical",
                    f"{ident} 副本为 0，请确认是下线还是误操作",
                    "计划内停用请登记进「预期为 0」白名单")
            continue
        if ready == 0:
            add("workload_ready_zero", "critical",
                f"{ident} 期望 {desired} 副本但就绪 0", "查该工作负载 Pending/CrashLoop Pod")
        elif ready < desired:
            streak = _two_round(state, prior_state, f"partial:{ident}")
            level = "critical" if streak >= 2 else "warning"
            suffix = "" if streak >= 2 else "（首轮，待下一轮确认）"
            add("workload_ready_partial", level,
                f"{ident} 就绪 {ready}/{desired}{suffix}", "查未就绪副本的 Pending 原因")
        if w.progress_deadline_exceeded:
            add("rollout_stalled", "critical", f"{ident} 滚动更新超过 progressDeadline 未完成",
                "查新副本的就读/回滚事件，必要时回退本次发布")
    if zero_whitelisted:
        metrics["scaled_to_zero_whitelisted"] = str(zero_whitelisted)


def _daemonset(cfg, w, state, prior_state, add) -> None:
    ident = _ident(cfg, w.namespace, w.name)
    desired = w.desired or 0
    ready = w.ready or 0
    gap = desired - ready
    if gap >= 2:
        add("daemonset_gap_ge2", "critical",
            f"{ident} DaemonSet 缺口 {gap}（就绪 {ready}/{desired}）", "定位未就绪节点的 kubelet/调度")
    elif gap == 1:
        # 抑制规则 3：缺口 1 属状态类（单节点滚动/自愈窗），连续两轮成立才升 R
        streak = _two_round(state, prior_state, f"ds1:{ident}")
        level = "critical" if streak >= 2 else "warning"
        suffix = "" if streak >= 2 else "（首轮，待下一轮确认）"
        add("daemonset_gap", level,
            f"{ident} DaemonSet 单节点未就绪（就绪 {ready}/{desired}）{suffix}",
            "查该节点 NotReady 原因")


def _two_round(state, prior_state, tag) -> int:
    """抑制规则 3（状态类自愈窗）：连续两轮成立才升 R。返回本轮累计轮数。"""
    streak = int(prior_state.get(f"streak:{tag}", 0)) + 1
    state[f"streak:{tag}"] = float(min(streak, 3))
    return streak


_ABNORMAL_WAIT = frozenset({"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull",
                            "CreateContainerConfigError", "RunContainerImagePullErr"})
_OOM_CODES = frozenset({137})


def _pods(cfg, raw, live, hits, notes, metrics, state, prior_state, ts, add) -> None:
    """K10 异常等待 + K11 重启窗口 + K12 副本集中 + K13 Pending + K14 探针。"""
    evicted: list[str] = []
    for p in raw.pods:
        if p.phase == "Succeeded":
            continue                                   # 抑制规则 4：Job 一次性成功不判异常
        if not _in_scope(cfg, p.namespace):
            continue
        ident = _ident(cfg, p.namespace, p.name)
        hit_wait = sorted(set(p.waiting_reasons) & _ABNORMAL_WAIT)
        if hit_wait:
            add("pod_abnormal_wait", "critical",
                f"{ident} 容器异常等待：{'、'.join(hit_wait)}",
                "查该容器 lastState 与所在节点内存超配（联动 K4）")
        if "OOMKilled" in p.terminated_reasons or any(c in _OOM_CODES for c in p.terminated_exit_codes):
            add("container_restarts", "critical",
                f"{ident} 曾因 OOMKilled/exit 137 被杀（指向所在节点内存超配）",
                "结合 K4 超配率与主机巡检内存定位")
        if "Evicted" in p.terminated_reasons or "Evicted" in p.waiting_reasons:
            evicted.append(ident)
    # ---- K11 原生"本轮增量"档（只用于"这一轮是否刚发生"；窗口档见 _restart_window）----
    # §4 第 4 条：没有上一轮基线时只判绝对值不判变化；抑制规则 9：本轮<上轮=新基线，
    # 只重置，绝不报负增长、绝不因归零判"已恢复"。
    for p in live:
        if not _in_scope(cfg, p.namespace):
            continue
        cur = sum(p.restarts)
        ident = _ident(cfg, p.namespace, p.name)
        key = f"rb:{ident}"
        prev = prior_state.get(key)
        state[key] = float(cur)
        if prev is None:
            continue                                   # 首轮无基线：不判增量
        if cur < prev:
            notes.append(f"{ident} 累计重启由 {int(prev)} 归零至 {int(cur)}（容器被重建），"
                         "按新基线重置——不报负增长、不判定已恢复（抑制规则 9）")
            continue
        if cur > prev:
            add("container_restarts", "warning",
                f"{ident} 本轮重启 {int(cur - prev)} 次（原生口径；24h 窗口口径另行并列）",
                "结合 lastState 原因与 K4 节点压力定位")
    _restart_window(raw, cfg, add)
    _distribution(cfg, live, add)
    _pending_deadline(cfg, raw, ts, add)
    _probes(cfg, raw, add)
    if evicted:
        notes.append(f"Evicted 残留 Pod 不计异常：{'、'.join(evicted[:5])}")


def _restart_window(raw, cfg, add) -> None:
    """K11：24h 窗口增量只认 prom（increase），代理不可用则整档不输出（不冒充）。"""
    window = raw.prom.get("k8s_container_restarts_24h")
    if not window:
        if raw.gaps.get("prometheus"):
            add("container_restarts", "warning",
                "重启窗口增量本轮不可得（Prometheus 代理不可用），已用原生 status 兜底",
                "核对 services/proxy 权限与监控命名空间")
        return
    for ident, val in window.items():
        if not _in_scope(cfg, ident.split("/")[0] if "/" in ident else ""):
            continue
        if val >= 5:
            add("container_restarts", "critical", f"{ident} 24h 重启 {int(val)} 次",
                "查容器 lastState 原因与所在节点压力")
        elif val >= 1:
            add("container_restarts", "warning", f"{ident} 24h 重启 {int(val)} 次", "关注重启趋势")


def _distribution(cfg, live, add) -> None:
    """K12：同工作负载副本是否全挤一台 + 反亲和/拓扑分布。"""
    groups: dict[tuple, list] = {}
    for p in live:
        if not _in_scope(cfg, p.namespace) or not p.owner_name:
            continue
        groups.setdefault((p.namespace, p.owner_kind, p.owner_name), []).append(p)
    for (ns, kind, name), members in groups.items():
        if len(members) < 2:
            continue
        ident = _ident(cfg, ns, name)
        nodes = {m.node_name for m in members if m.node_name}
        has_guard = any(m.has_pod_anti_affinity or m.has_topology_spread for m in members)
        pinned = any(m.pinned_node_labels for m in members)
        if pinned:
            add("replica_concentration", "warning",
                f"{ident} 以 hostname 写死节点，漂移能力受限", "改用拓扑分布替代硬绑")
        elif len(nodes) == 1:
            add("replica_concentration", "critical",
                f"{ident} 全部 {len(members)} 副本集中在 {next(iter(nodes))}，节点故障即服务全停",
                "先加 topologySpreadConstraints 再扩容，勿在故障窗口手工重调度")
        elif not has_guard:
            add("replica_concentration", "warning",
                f"{ident} 副本已分散但无反亲和/拓扑分布约束", "补 podAntiAffinity 或拓扑分布固化分散")


def _pending_deadline(cfg, raw, ts, add) -> None:
    """K13：已调度但 Pending 超过工程默认时限。"""
    limit = DEFAULT_K8S_THRESHOLDS["k8s_pending_seconds"]["warning"]
    for p in raw.pods:
        if p.phase != "Pending" or not _in_scope(cfg, p.namespace):
            continue
        if p.created_at is None:
            continue
        if ts - p.created_at >= limit:
            ident = _ident(cfg, p.namespace, p.name)
            add("pending_overdue", "critical",
                f"{ident} Pending 已 {int(ts - p.created_at)}s（时限 {int(limit)}s，工程默认值，"
                "现网无校准数据）", "查 FailedScheduling 事件里的资源/选择器/卷原因")


def _probes(cfg, raw, add) -> None:
    """K14：liveness 缺失（进程假死不自愈）。

    探针位在 pod spec 上，`WorkloadInfo` 不带；按 owner 聚合**每负载判一次**
    （RocketMQ 5 个工作负载 → 5 条，不是逐 Pod 刷屏；抑制规则 8 同源思想）。
    """
    seen: set[tuple[str, str]] = set()
    for p in raw.pods:
        if p.phase == "Succeeded" or not _in_scope(cfg, p.namespace) or not p.total_containers:
            continue
        owner = (p.namespace, p.owner_name or p.name)
        if owner in seen:
            continue
        seen.add(owner)
        if not p.has_liveness_probe:
            ident = _ident(cfg, p.namespace, p.owner_name or p.name)
            if not (p.has_readiness_probe or p.has_startup_probe):
                add("probe_missing", "warning", f"{ident} 三种探针全无", "至少补 readiness 与 liveness")
            else:
                add("probe_missing", "warning", f"{ident} 缺 liveness，进程假死不会自愈",
                    "补 liveness 探针")


def _entry_services(cfg, raw, slices_by_svc, svc_index, hits, notes, metrics,
                    state, prior_state, ts, pending_manual, add) -> None:
    """K17 对外入口（D12 两态）+ K19 易误连 + K19b 待人工确认。"""
    if gap := raw.gaps.get("endpointslices"):
        notes.append(f"入口后端不可评估（endpointslices 未放行：{gap}），"
                     "绝不回退成“0 后端判 F”（A15）")
        return
    entry_ports: set[int] = set()
    for entry_id in cfg.entry_services:
        ns, name, _ws = split_entry_ident(entry_id)
        svc = svc_index.get((ns, name))
        if svc is None:
            add("entry_service_unevaluated", "warning",
                f"登记的对外入口 {entry_id} 在本范围清单中不存在", "核对入口清单登记与命名空间白名单")
            continue
        if svc.headless:
            continue                                   # 抑制规则 6：Headless 排除
        entry_ports.update(svc.node_ports)
        slices = slices_by_svc.get((ns, name), [])
        count, unevaluated = _serving_backends(slices)
        if unevaluated:
            add("entry_service_unevaluated", "warning",
                f"{entry_id} 存在地址族未识别的分片（{len(unevaluated)} 片），本项未评估",
                "核对 addressType 映射表是否需要登记新字面量")
            continue
        if _semantics_fallback(slices):
            notes.append(f"{entry_id}：{_K17_FALLBACK_NOTE}")   # v4.7 两键缺省同源，回退要可见
        if count > 0:
            continue
        if any(sl.endpoints for sl in slices) and _term_all_true(slices):
            # 态②：全 serving=false 且全 terminating=true → 正在被摘流，走状态类两轮链，最多 R
            streak = _two_round(state, prior_state, f"drain:{entry_id}")
            if streak >= 3:
                add("entry_service_draining", "critical", _K17_STATE2_STUCK_TEXT,
                    "查 Terminating 卡住的 Pod / finalizer / 节点状态")
            elif streak == 2:
                add("entry_service_draining", "critical", _K17_STATE2_TEXT, _K17_STATE2_ACTION)
            else:
                add("entry_service_draining", "warning", _K17_STATE2_TEXT + "（首轮，待下一轮确认）",
                    _K17_STATE2_ACTION)
        else:
            # 态①：无端点，或有端点但非全 terminating（含缺 terminating 键）→ 当轮 F
            add("entry_service_no_backend", "critical", _K17_STATE1_TEXT, _K17_STATE1_ACTION)
        if entry_id not in cfg.expect_empty:
            pending_manual.append(_K19B_MANUAL_CHECK)
    # K19：与在跑入口端口仅差 1 的悬空 NodePort
    _confusable_nodeports(cfg, raw, slices_by_svc, svc_index, entry_ports, add)


def _confusable_nodeports(cfg, raw, slices_by_svc, svc_index, entry_ports, add) -> None:
    if not entry_ports:
        return
    for svc in raw.services:
        if svc.headless or not _in_scope(cfg, svc.namespace):
            continue
        ident = _ident(cfg, svc.namespace, svc.name)
        if ident in cfg.entry_services:
            continue
        risky = [p for p in svc.node_ports if any(abs(p - e) == 1 for e in entry_ports)]
        if not risky:
            continue
        count, unevaluated = _serving_backends(slices_by_svc.get((svc.namespace, svc.name), []))
        if count == 0 and not unevaluated:
            add("nodeport_confusable", "critical",
                f"{ident} 悬空 NodePort {risky} 与在跑入口仅差 1，极易误连",
                "核对集群外 nginx/keepalived 上游是否仍指向本端口")


def split_entry_ident(entry_id: str) -> tuple[str, str, str]:
    """三段式 `工作空间/命名空间/名称` → (命名空间, 名称, 工作空间)。

    标识格式的**唯一解析处**：判定层与采集层（endpointslices 的 labelSelector
    取数清单）都调它，别处再 split("/") 就是第二份口径。工作空间段仅展示。
    """
    parts = entry_id.split("/")
    if len(parts) >= 3:
        return parts[-2], parts[-1], parts[0]
    if len(parts) == 2:
        return parts[0], parts[1], ""
    return "", parts[0], ""


def _services(cfg, raw, slices_by_svc, hits, notes, add) -> None:
    """K18 非入口 Service 空转（首期只 Y）+ K19c Ingress 指向空后端。"""
    for svc in raw.services:
        if svc.headless or svc.selector_empty or not _in_scope(cfg, svc.namespace):
            continue                                   # selector 空=人工 Endpoints；Headless 语义正常
        ident = _ident(cfg, svc.namespace, svc.name)
        if ident in cfg.entry_services:
            continue                                   # 入口侧已由 K17 处理，不双写（抑制规则 6）
        count, unevaluated = _serving_backends(slices_by_svc.get((svc.namespace, svc.name), []))
        if unevaluated:
            add("entry_service_unevaluated", "warning",
                f"{ident} 存在地址族未识别分片，本项未评估", "核对 addressType 映射表")
            continue
        if _semantics_fallback(slices_by_svc.get((svc.namespace, svc.name), [])):
            notes.append(f"{ident}：{_K17_FALLBACK_NOTE}")   # 10b②：回退计数要写进 messages
        if count == 0 and svc.node_ports == () and svc.type_ in ("", "ClusterIP"):
            add("service_no_backend_selector", "warning",
                f"{ident} 声明了选择器却无可接流量后端；请人工核对本范围内是否有工作负载引用该地址",
                "确认是残留还是后端未起")
    _ingress_backends(cfg, raw, slices_by_svc, notes, add)


def _ingress_backends(cfg, raw, slices_by_svc, notes, add) -> None:
    ingresses = raw.extras.get("ingresses", ())
    if not ingresses and not raw.gaps.get("ingresses"):
        # 产品 §8.2 禁令：Ingress 0 条不出红灯、不把空集合当"通过"；
        # "入口走 NodePort"是**现网观察不是永久因果**——只有范围内确有 NodePort
        # Service 时才允许这么指认，否则用中性措辞（"未发现 Ingress 异常"同型反面）。
        nodeport_in_scope = any(
            svc.node_ports and _in_scope(cfg, svc.namespace) for svc in raw.services)
        if nodeport_in_scope:
            notes.append("Ingress 0 条：范围内存在 NodePort Service，入口按 NodePort 看待"
                         "——本项仅统计不判级（空集合 ≠ 故障）")
        else:
            notes.append("Ingress 0 条：本项仅统计不判级（空集合 ≠ 故障，入口形态不指认）")
    for ing in ingresses:
        if not isinstance(ing, IngressInfo) or not _in_scope(cfg, ing.namespace):
            continue
        for backend in ing.backend_services:
            count, unevaluated = _serving_backends(slices_by_svc.get((ing.namespace, backend), []))
            if count == 0 and not unevaluated:
                add("service_no_backend", "critical",
                    f"Ingress {_ident(cfg, ing.namespace, ing.name)} 后端 Service {backend} 无就绪端点",
                    "配了入口却没后端，按 K17 同口径核对该 Service")


def _events(cfg, raw, hits, notes, metrics, ts, add) -> None:
    """K20 窗口内 Warning 事件（抑制规则 2：判级只认"最近时间落在窗口内"，绝对 count 只展示）。"""
    window = cfg.event_window_seconds
    in_scope_hits: dict[tuple[str, str], int] = {}     # (三段式对象, reason) → 累计 count（仅展示）
    out_of_scope = 0
    for ev in raw.events:
        if ev.type_ != "Warning":
            continue
        if ev.last_ts is None or ts - ev.last_ts > window:
            continue                                   # 窗口外 = 老事件，绝不按累计值判级
        metrics[f"event_count_abs:{ev.reason}"] = str(ev.count)
        if not _in_scope(cfg, ev.namespace):
            out_of_scope += 1                          # 范围外只进聚合计数（§7.4，原文不落）
            continue
        in_scope_hits[(_ident(cfg, ev.namespace, ev.object_name), ev.reason)] = ev.count
    if out_of_scope:
        notes.append(f"另有 {out_of_scope} 条 Warning 事件发生在范围外（明细需平台级权限）")
    high = ("BackOff", "OOMKilling", "FailedMount", "FailedAttachVolume")
    for (ident, reason), cnt in sorted(in_scope_hits.items()):
        if reason == "FailedScheduling":
            continue                                   # 走 K13，不重复报（判据唯一出口）
        if reason in high:
            add("warning_events", "critical",
                f"{ident} 窗口内发生 {reason}（历史累计 {cnt} 次为展示值，不参与判级）",
                "OOM/挂载类联动 K4/K21 定位；BackOff 查容器 lastState")
        elif reason == "Unhealthy":
            add("warning_events", "warning",
                f"{ident} 窗口内探针超时 Unhealthy（历史累计 {cnt} 次为展示值）",
                "核对探针阈值与容器启动时长")


def _storage(cfg, raw, hits, notes, metrics, add) -> None:
    """K21 PVC 绑定 + K22 local PV 单点提示 + K23 用量水位 + K24 PV 残留。"""
    bound = [v for v in raw.pvcs if v.phase == "Bound"]
    for v in raw.pvcs:
        if not _in_scope(cfg, v.namespace):
            continue
        ident = _ident(cfg, v.namespace, v.name)
        if v.phase == "Lost":
            add("pvc_lost", "critical", f"{ident} PVC 已 Lost，数据可达性中断",
                "核对底层 PV / 存储后端，尽快恢复数据卷")
        elif v.phase == "Pending":
            add("pvc_pending", "critical", f"{ident} PVC 处于 Pending 未绑定",
                "查 StorageClass 供给与节点拓扑（local 卷依赖特定节点）")
    _pvc_usage(cfg, raw, bound, metrics, notes, add)
    local = [pv for pv in raw.pvs if pv.node_names]
    if local:
        nodes = sorted({n for pv in local for n in pv.node_names})
        metrics["local_pv"] = f"{len(local)} 个 local PV 绑定节点：{'、'.join(nodes)}"
        notes.append(f"local PV 绑死具体节点（{len(local)} 个），节点故障该卷无法漂移（架构现状，不判红）")
    residual = [pv.name for pv in raw.pvs if pv.phase in ("Released", "Failed")]
    if residual:
        add("pv_residual", "warning",
            f"PV 残留待回收：{'、'.join(residual)}", "核对 reclaimPolicy 与是否需手动清理")


def _pvc_usage(cfg, raw, bound, metrics, notes, add) -> None:
    used = raw.prom.get("k8s_pvc_used_bytes", {})
    cap = raw.prom.get("k8s_pvc_capacity_bytes", {})
    paired = set(used) & set(cap)
    metrics["pvc_coverage"] = f"{len(paired)}/{len(bound)} 有用量（未挂载的卷 kubelet 不导出，属正常）"
    if used or cap:
        unmounted_normal = len([v for v in bound if _pvc_key(cfg, v) not in paired])
        if unmounted_normal > 0:
            notes.append(f"{unmounted_normal} 个 Bound PVC 无 stats 序列（未挂载，不记缺数）")
    mounted = {name for p in raw.pods for name in p.mounted_pvc_names}
    for v in bound:
        if not _in_scope(cfg, v.namespace):
            continue
        key = _pvc_key(cfg, v)
        if key not in paired:
            if key.split("/")[-1] in mounted:
                notes.append(f"{_ident(cfg, v.namespace, v.name)} 已挂载但本轮无用量序列（记缺数不判红）")
            continue
        pct = used[key] / cap[key] * 100 if cap[key] else 0.0
        ident = _ident(cfg, v.namespace, v.name)
        if pct >= 85:
            add("pvc_usage", "critical",
                f"{ident} 实际用量/卷容量 {pct:.0f}%（申请容量 {_gi(v.claim_capacity)}）——"
                "满盘将是数据可靠性事件（AOF/commitLog 写失败），非性能事件",
                "扩容卷或清理；核对写入速率与保留策略")
        elif pct >= 70:
            add("pvc_usage", "warning", f"{ident} 实际用量/卷容量 {pct:.0f}% 起警戒", "关注增长趋势")


def _pvc_key(cfg, v) -> str:
    ns = v.namespace
    return f"{ns}/{v.name}"


def _gi(nbytes: float | None) -> str:
    return f"{nbytes / 1024**3:.1f} Gi" if nbytes else "未知"


# ---------------------------------------------------------------------------
# L4 治理汇总三项（K25 / K27 / K28；§11-N10/N11 装配——统计与汇总提示在此，
# 判级键与红绿灯归属 S2 报告/Web 装配出口）
# ---------------------------------------------------------------------------

#: 每项最多列名数——"汇总一条提示，不逐项目刷屏"的机械保证（超出只报计数）。
_GOVERN_LIST_CAP = 5

#: 哨兵：清单组既不在 extras 也不在 gaps = **本批未采集**（手工构造的旧输入），
#: 静默不判。真实采集层恒满足"给键或记 gap"二选一（§11-N10 装配时定的契约），
#: 第三种形态不是"0 个"也不是"取不到"，不许出任何结论或噪音。
_NOT_COLLECTED = object()


def _governance(cfg, raw, live, notes, metrics) -> None:
    """L4 三项**只统计、只出汇总提示**：一条 messages + 两行 metrics，判级键刻意不出。

    （v4.9 归属口径：红绿灯落 S2 报告/Web 装配出口，用例断言装配输出、
    不等判定层键；守卫见 `tests/test_report_k8s.py` 的 L4 绿灯基线差分。
    "没有消费者的取数"是双向约束——既不提前取数，也不删项。）
    """
    workspaces = {cfg.workspace_of[ns] for ns in cfg.in_scope if cfg.workspace_of.get(ns)}
    unlabeled = [ns for ns in cfg.in_scope if not cfg.workspace_of.get(ns)]
    if unlabeled:
        notes.append(f"{len(unlabeled)} 个范围内命名空间未标记工作空间"
                     "（不进项目汇总分母，不猜归属）")

    def group_items(key: str) -> list | None | object:
        """可读清单 → 对象列表（空 = 事实 0 个）；gap → None（不判并记原因）；
        键与 gap 都缺 → `_NOT_COLLECTED`（本批未采集，静默不判）。"""
        if raw.gaps.get(key):
            return None
        if key not in raw.extras:
            return _NOT_COLLECTED
        return list(raw.extras[key])

    def workspaces_with(*item_lists: list) -> set[str]:
        have: set[str] = set()
        for items in item_lists:
            for it in items:
                ws = cfg.workspace_of.get(it.namespace, "")
                if ws and it.namespace in cfg.in_scope:
                    have.add(ws)
        return have

    # —— K27：每项目容器组数量 + QoS 分布（口径标注：范围/运行态，产品稿 K27 行的
    # 口径断言按行内容定位——裸行号会随改版漂移，D20③）——
    pods_by_ws: dict[str, int] = {}
    qos: dict[str, int] = {}
    for p in live:
        if not _in_scope(cfg, p.namespace):
            continue
        ws = cfg.workspace_of.get(p.namespace, "未标记工作空间")
        pods_by_ws[ws] = pods_by_ws.get(ws, 0) + 1
        qos[p.qos_class or "Unknown"] = qos.get(p.qos_class or "Unknown", 0) + 1
    metrics["pods_by_workspace"] = "每项目容器组数量（范围/运行态）：" + (
        "、".join(f"{ws} {n}" for ws, n in sorted(pods_by_ws.items(), key=lambda x: -x[1]))
        or "范围内 0 个") + f"；合计 {sum(pods_by_ws.values())}"
    metrics["qos_distribution"] = "QoS 分布（范围/运行态）：" + (
        "、".join(f"{k} {n}" for k, n in sorted(qos.items(), key=lambda x: -x[1])) or "无")

    # —— K25：ResourceQuota / LimitRange 缺失（5 项目全 0 也只出**一条汇总提示**，
    #    不判级、不出键——红绿灯归属 S2 装配出口，这里只把事实摆进 messages）——
    rq, lr = group_items("resourcequotas"), group_items("limitranges")
    if _NOT_COLLECTED in (rq, lr):
        pass                                        # 本批未采集：静默不判
    elif rq is None or lr is None:
        notes.append("K25 本轮不可得（quota 清单取不到）：未配置 ≠ 没配，不统计")
    elif workspaces:
        missing = sorted(workspaces - workspaces_with(rq, lr))
        if missing:
            listed = "、".join(missing[:_GOVERN_LIST_CAP]) + \
                   ("…" if len(missing) > _GOVERN_LIST_CAP else "")
            notes.append(f"{len(missing)}/{len(workspaces)} 个项目未配置 "
                         f"ResourceQuota / LimitRange：{listed}（汇总一条提示，不逐项目刷屏）")

    # —— K28：HPA / PDB / Ingress 三者全无（项目网关项按 §0 第 7 条首期不做）——
    hpa, pdb, ing = (group_items("horizontalpodautoscalers"),
                     group_items("poddisruptionbudgets"), group_items("ingresses"))
    if _NOT_COLLECTED in (hpa, pdb, ing):
        pass
    elif hpa is None or pdb is None or ing is None:
        notes.append("K28 本轮不可得（HPA/PDB/Ingress 清单有缺）：缺数 ≠ 0，不统计")
    elif workspaces:
        missing = sorted(workspaces - workspaces_with(hpa, pdb, ing))
        if missing:
            listed = "、".join(missing[:_GOVERN_LIST_CAP]) + \
                   ("…" if len(missing) > _GOVERN_LIST_CAP else "")
            notes.append(f"{len(missing)}/{len(workspaces)} 个项目 HPA / PDB / Ingress "
                         f"全未配置：{listed}（汇总一条提示，不逐项目刷屏）")

    # —— K26 预登记数据 + K19c 的入口控制器现况行：只计数、写成本轮所见 ——
    jobs, cjs = group_items("jobs"), group_items("cronjobs")
    if isinstance(jobs, list) and isinstance(cjs, list):
        metrics["jobs_overview"] = (
            f"Jobs {len(jobs)} / CronJobs {len(cjs)}（范围计数，K26 预登记不判级）")
    cls = group_items("ingressclasses")
    if isinstance(cls, list):
        metrics["ingressclass_overview"] = (
            f"IngressClass {len(cls)} 个（本轮所见，非永久结论；"
            f"0 个与 Ingress 0 条互证入口当前走 NodePort）")


def _finalize(raw, cfg, hits, notes, metrics, actions, pending_manual, state, ts, keys) -> K8sCheck:
    """收敛（与 flink_verdict 同口径）：二值 verdict + 三色 severity。"""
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
        actions.append("结合异常对象卡的处置建议逐项处理")
    for hit in criticals:
        if hit.text not in notes:
            notes.append(hit.text)
    metrics["elapsed_ms"] = f"{raw.elapsed_ms:.0f}"
    return K8sCheck(
        verdict=final,
        severity=severity,
        hits=[h.as_dict() for h in hits],
        metrics=metrics,
        warnings=[h.text for h in warnings],
        alerts=[h.text for h in alerts],
        messages=notes,
        actions=actions,
        fail_reasons=[h.text for h in fails],
        pending_manual=list(dict.fromkeys(pending_manual)),
        state=state,
        alert_keys=[h.key for h in alerts],
        warning_keys=[h.key for h in warnings],
    )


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
