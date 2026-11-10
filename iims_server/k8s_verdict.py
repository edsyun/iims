# iims_server/k8s_verdict.py
"""K8s 集群巡检的**判定层**：把一轮 findings 翻成 IIMS 二值结论与五组结论。

刻意做成零 I/O 纯函数（只依赖标准库）：不连 kube-apiserver、不碰 SQLite、不读配置、
不打日志——与 `flink_verdict` 同一条分层边界。方向只能是
collector → verdict（`collector/k8s_collector.py` 产出 :class:`K8sRaw`，
`k8s_collect.py` 消费 :class:`K8sCheck`），本模块**不许** import collector / dao / web。

**一期口径（设计文档 §3 拍板，2026-11-10）**：

1. **只出 `ok` / `fail` 两态**：G1–G4 命中即 ``fail`` 且必须自带处置建议；
   G5（事件/配额）一律只做黄色提示（warnings），**不参与 fail 判定**——
   Warning 事件噪声最大，先观察一轮真实数据再定阈值（§7 风险红线）。
2. **健康评分一期不计入**：新增板块不进 `_HEALTH_WEIGHTS`（报告层职责，
   本模块不关心），verdict 只提供两态。
3. **findings 是唯一权威**：五组结论 ``groups`` 由 findings **派生**（每组内
   有 fail → 'fail'，否则有 warn → 'warn'，否则 'ok'），采集器不许自己另填一份
   groups（两处权威必然漂移）；``verdict()`` 里对 G5 强制降级为 warn，采集器
   就算误发 G5 fail 也不会把集群判红。
4. **定级不映射 KubeEye**：KubeEye 的 danger/warning/ignore 三级是二期的事
   （一期没有 KubeEye，现场 v3.4.1 不带），这里只有 findings 的 fail/warn 两级。

**"取不到 ≠ 正常"**：某组端点采集失败时，采集器必须为该组发一条 fail finding
（G1 可达性失败则每组都发 skip 语义的说明进 messages），绝不静默当健康。
"""

from __future__ import annotations

from dataclasses import dataclass, field

__all__ = [
    "K8sRaw",
    "K8sCheck",
    "GROUP_LABELS",
    "GROUP_IDS",
    "ALERT_METRIC",
    "BAD_WAIT_REASONS",
    "POD_WAIT_ACTION",
    "OOM_ACTION",
    "INCOMPLETE_ACTION",
    "verdict",
]

# ---------------------------------------------------------------------------
# 数据契约
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class K8sRaw:
    """采集器一轮的原始输出（collector 产出）。

    - ``version``：K8s 版本（``/version`` 的 ``gitVersion``；取不到为空串）；
    - ``metrics``：中文展示名 → 已格式化短字符串（报告卡片网格直接铺排，保序）；
    - ``findings``：本轮命中的问题明细，每条
      ``{"group": "G1".."G5", "key": 机器键, "severity": "fail"|"warn",
        "text": 中文描述, "action": 处置建议}``；
    - ``messages``：采集层说明（口径差异、降级原因），如实进报告。
    """

    cluster_id: str
    version: str = ""
    metrics: dict[str, str] = field(default_factory=dict)
    findings: list[dict] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0


@dataclass(frozen=True)
class K8sCheck:
    """一个集群这一轮的结论（落 ``k8s_check`` 表、渲染报告卡片）。

    - ``verdict``：``'ok'`` / ``'fail'``（一期两态，设计文档 §3）；
    - ``groups``：G1–G5 五组结论（``'ok' | 'fail' | 'warn' | 'skip'``），
      由 findings 派生——**不是**采集器的输入；
    - ``warnings``：G5 等黄色提示；``fail_reasons``：判 fail 的命中项；
    - ``alert_keys``：与告警引擎的抑制键对齐——一期只登记一条
      :data:`ALERT_METRIC`，判出 fail 即整条进抑制窗口 + 邮件（§5.1）。
    """

    verdict: str
    version: str = ""
    metrics: dict[str, str] = field(default_factory=dict)
    groups: dict[str, str] = field(default_factory=dict)
    findings: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    fail_reasons: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    alert_keys: list[str] = field(default_factory=list)

    @property
    def is_fail(self) -> bool:
        return self.verdict == "fail"


# ---------------------------------------------------------------------------
# 常量（唯一来源；采集器 / 报告 / 告警文案都从这里取，不许另写同义词）
# ---------------------------------------------------------------------------

#: 五组的机器键 → 中文名（报告卡片、告警邮件共用）。
GROUP_LABELS: dict[str, str] = {
    "G1": "集群可达",
    "G2": "节点",
    "G3": "工作负载",
    "G4": "存储与服务",
    "G5": "事件与配额",
}

GROUP_IDS: tuple[str, ...] = tuple(GROUP_LABELS)

#: 告警引擎唯一登记的 metric（设计文档 §5.1：不在 alert_rules 里按 G1–G4 复刻阈值）。
ALERT_METRIC = "k8s_cluster_fail"

#: Pod Waiting.Reason 里按「工作负载异常」处理的闭集（设计文档 §3 G3）。
BAD_WAIT_REASONS: tuple[str, ...] = (
    "CrashLoopBackOff",
    "ImagePullBackOff",
    "ErrImagePull",
    "CreateContainerConfigError",
)

#: 命中 BAD_WAIT_REASONS 时的统一处置建议（fail 必须可执行，设计文档 §3）。
POD_WAIT_ACTION = (
    "先看该 Pod 的镜像 tag 与就绪探针配置；CrashLoopBackOff 用 describe 看"
    "上次退出码，ImagePull 类查镜像仓库地址与凭据"
)
OOM_ACTION = (
    "该容器被内核按 OOM 杀掉：调大容器 memory limits 或排查内存泄漏；"
    "重启前先看 lastState.terminated.exitCode"
)
#: 判定不完整时的兜底处置（fail 必须带建议，与 flink_verdict 同款）。
INCOMPLETE_ACTION = (
    "按「测试连接」的失败文案修复连通性或权限后重跑巡检；本轮结论不代表集群健康"
)


def _is_dict(value: object) -> bool:
    return isinstance(value, dict)


def _clean_finding(raw_finding: object) -> dict | None:
    """宽松校验一条 finding；字段缺失或非法返回 ``None``（坏数据跳过，不崩判定）。"""
    if not _is_dict(raw_finding):
        return None
    group = str(raw_finding.get("group") or "")
    severity = str(raw_finding.get("severity") or "")
    text = str(raw_finding.get("text") or "").strip()
    if group not in GROUP_LABELS or severity not in ("fail", "warn") or not text:
        return None
    # G5 永远是 warn（设计文档 §3：仅展示、不参与 fail 判定）
    if group == "G5":
        severity = "warn"
    return {
        "group": group,
        "key": str(raw_finding.get("key") or group.lower()),
        "severity": severity,
        "text": text,
        "action": str(raw_finding.get("action") or "").strip(),
    }


def verdict(raw: K8sRaw) -> K8sCheck:
    """把一轮 findings 判成 IIMS 二值结论 + 五组结论。

    Returns:
        :class:`K8sCheck`。``verdict='fail'`` 时 ``actions`` 保证非空（fail 命中项
        必须自带处置建议；全部缺失时兜底一条通用建议，与 flink_verdict 同款）。
    """
    cleaned = [
        finding for finding in (_clean_finding(f) for f in raw.findings) if finding
    ]

    # ---- 五组结论：由 findings 派生（唯一权威，采集器不许自带） ----------------
    groups: dict[str, str] = {}
    for group_id in GROUP_IDS:
        group_findings = [f for f in cleaned if f["group"] == group_id]
        if any(f["severity"] == "fail" for f in group_findings):
            groups[group_id] = "fail"
        elif any(f["severity"] == "warn" for f in group_findings):
            groups[group_id] = "warn"
        else:
            groups[group_id] = "ok"

    fails = [f for f in cleaned if f["severity"] == "fail"]
    warns = [f for f in cleaned if f["severity"] == "warn"]
    final = "fail" if fails else "ok"

    actions: list[str] = []
    for finding in fails:
        if finding["action"] and finding["action"] not in actions:
            actions.append(finding["action"])
    if final == "fail" and not actions:
        actions.append(INCOMPLETE_ACTION)

    return K8sCheck(
        verdict=final,
        version=raw.version,
        metrics=dict(raw.metrics),
        groups=groups,
        findings=cleaned,
        warnings=[f["text"] for f in warns],
        fail_reasons=[f["text"] for f in fails],
        messages=list(raw.messages),
        actions=actions,
        # 一期只登记一条 metric（§5.1）：判出 fail 即整条进告警抑制窗口
        alert_keys=[ALERT_METRIC] if final == "fail" else [],
    )
