# iims_server/collector/zk_collector.py
"""ZooKeeper quorum 采集（方案 §4.3 / §5.5）——Flink HA 的命脉，必须自己判。

**P0 口径**：只用默认放行的 ``srvr``（现场 zoo.cfg 未配 ``4lw.commands.whitelist``，
``mntr`` / ``ruok`` 默认被禁 ⇒ Z3–Z8 开箱采不到，不假装能采；将来白名单变更走运维流程，
同一模块再补 mntr 解析）。判据：

- **Z1**：``leader`` 数 ≠ 1 或连得上的节点 < 2（多数派丢失）→ ``zk_quorum_lost = 1``
  （FAIL_HIT_KEYS 里的 ``fail`` 项）；
- **Z2**：单节点连不上 → ``zk_node_down = 掉线台数``（红色预警，不是 fail——剩下的还能撑）。

**采集路径按可用性降级**（§5.5，前一条取不到就退下一条）：

1. AdminServer（HTTP JSON，默认 8080）：``GET /commands/srvr``——现场 classpath 有 jetty
   且 zoo.cfg 未禁 admin server，静态层面默认开，只剩防火墙未知；
2. 4lw（TCP 文本，2181）：连上发 ``srvr\\n``——默认白名单只放行它。

「拿不到 ≠ 正常」同样成立：三台全都取不到模式时**不判 quorum 健康**——
按方案 §5.5「多数派与 leader 判定在服务端算」，取不到角色的节点不参与
leader 计数，因此 3 台全盲会落在 ``leader != 1`` ⇒ ``zk_quorum_lost``，
messages 写明「模式不可得」。
"""

from __future__ import annotations

import socket
from dataclasses import dataclass, field

import requests

__all__ = ["ZkQuorumResult", "check_quorum", "parse_srvr_mode", "DEFAULT_ZK_TIMEOUT"]

#: 单节点超时（方案 §5.5：3 台并发查、单节点超时 3 s；本实现锁内顺序查，超时同值）。
DEFAULT_ZK_TIMEOUT = 3.0

#: AdminServer 的默认端口与命令路径（官方 Monitor 指南；可用 admin.serverPort 改）。
ADMIN_PORT = 8080
_ADMIN_SRVR_PATH = "/commands/srvr"

#: 4lw 客户端口（zk 的 clientPort，现场 2181）。
_CLIENT_PORT = 2181


@dataclass(frozen=True)
class ZkNodeResult:
    """一台 ZK 的探测结果（``mode`` 取不到时为 ``None``——「拿不到 ≠ 正常」）。"""

    endpoint: str
    reachable: bool
    mode: str | None = None      # 'leader' | 'follower' | 'standalone' | None
    path: str = ""               # 走通的采集路径（admin | 4lw），messages 用
    reason: str = ""             # 不可达时的中文原因
    metrics: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class ZkQuorumResult:
    """一次 quorum 探测的汇总裁定（判定在服务端算，不信单台自报）。"""

    nodes: list[ZkNodeResult]
    #: 供 FlinkRaw 合并的数值键：zk_quorum_lost（0/1）、zk_node_down（掉线台数）。
    numeric: dict[str, float]
    #: 卡片展示行（如「1 leader + 2 follower」）与 messages。
    summary: str
    messages: list[str]


def parse_srvr_mode(text: str | None) -> str | None:
    """``srvr`` 输出 → 节点角色（大小写兼容；取不到返回 ``None``）。

    AdminServer 返回 JSON（``{"mode": "leader", …}``）在调用方解析；本函数只处理
    4lw 的文本形态（``…\\r\\nMode: leader\\r\\n…``）。
    """
    if not text:
        return None
    for line in str(text).splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("mode:"):
            mode = stripped.split(":", 1)[1].strip().lower()
            return mode or None
    return None


def _probe_admin(endpoint: str, timeout: float) -> ZkNodeResult:
    """路径 1：AdminServer 的 ``/commands/srvr``（HTTP JSON）。"""
    host, _, port_text = endpoint.rpartition(":")
    port = int(port_text) if port_text.isdigit() else _CLIENT_PORT
    url = f"http://{host or endpoint}:{ADMIN_PORT}{_ADMIN_SRVR_PATH}"
    try:
        response = requests.get(url, timeout=timeout)
    except requests.RequestException as exc:
        return ZkNodeResult(
            endpoint, reachable=False,
            reason=f"AdminServer 不可达：{exc.__class__.__name__}",
        )
    if response.status_code >= 400:
        return ZkNodeResult(
            endpoint, reachable=False,
            reason=f"AdminServer 返回 HTTP {response.status_code}",
        )
    try:
        payload = response.json()
    except ValueError:
        return ZkNodeResult(endpoint, reachable=False, reason="AdminServer 返回非 JSON")
    mode = str(payload.get("mode") or "").strip().lower() or None
    return ZkNodeResult(endpoint, reachable=True, mode=mode, path="admin")


def _probe_4lw(endpoint: str, timeout: float) -> ZkNodeResult:
    """路径 2：往 clientPort 发 ``srvr``（默认白名单放行的那一条）。"""
    host, _, port_text = endpoint.rpartition(":")
    port = int(port_text) if port_text.isdigit() else _CLIENT_PORT
    try:
        with socket.create_connection((host or endpoint, port), timeout=timeout) as sock:
            sock.sendall(b"srvr\n")
            sock.settimeout(timeout)
            chunks: list[bytes] = []
            while True:
                piece = sock.recv(4096)
                if not piece:
                    break
                chunks.append(piece)
                if len(chunks) > 64:  # 防御：响应异常巨大时不再读
                    break
    except OSError as exc:
        return ZkNodeResult(
            endpoint, reachable=False, reason=f"2181 连接失败：{exc.__class__.__name__}",
        )
    text = b"".join(chunks).decode("utf-8", errors="replace")
    mode = parse_srvr_mode(text)
    if mode is None:
        return ZkNodeResult(
            endpoint, reachable=False,
            reason="2181 有响应但解析不出 Mode（可能 srvr 不在 4lw 白名单）",
        )
    return ZkNodeResult(endpoint, reachable=True, mode=mode, path="4lw")


def _probe_node(endpoint: str, timeout: float) -> ZkNodeResult:
    """单节点：AdminServer 首选，取不到角色退 4lw（§5.5 的降级顺序）。"""
    admin = _probe_admin(endpoint, timeout)
    if admin.reachable and admin.mode is not None:
        return admin
    four = _probe_4lw(endpoint, timeout)
    if four.reachable:
        return four
    # 两条路都取不到角色：reachable 取"端口层是否有响应"的更强信号（AdminServer 通了
    # 但没给出 mode，说明 ZK 进程多半活着），文案里如实说明。
    if admin.reachable:
        return ZkNodeResult(
            endpoint, reachable=True, mode=None, reason="AdminServer 有响应但未给出 Mode",
        )
    return ZkNodeResult(
        endpoint, reachable=False,
        reason=f"{admin.reason}；{four.reason}",
    )


def check_quorum(
    endpoints: list[str],
    *,
    timeout: float = DEFAULT_ZK_TIMEOUT,
    _probe=None,
) -> ZkQuorumResult:
    """探一组 ZK 端点并裁定 quorum 健康（Z1/Z2；判定在**这里**算，不逐台自报）。

    Args:
        endpoints: ``["10.178.8.125:2181", …]``（空列表 = 调用方不该调，返回空结果）。
        timeout: 单节点超时（秒）。
        _probe: 单节点探测实现（测试注入假探针，绝不连真 ZK——AGENTS.md §2 第 2 条）。

    Returns:
        `ZkQuorumResult`：``numeric`` 直接并入 ``FlinkRaw.numeric``；
        ``nodes[].metrics`` 供 ``zk_metrics`` 落库（P0 只有 reachable/leader 两个布尔）。
    """
    probe = _probe or _probe_node
    nodes = [probe(endpoint, timeout) for endpoint in endpoints]
    reachable = [node for node in nodes if node.reachable]
    leaders = [node for node in reachable if node.mode == "leader"]

    numeric: dict[str, float] = {"zk_quorum_lost": 0.0, "zk_node_down": 0.0}
    messages: list[str] = []

    down = len(nodes) - len(reachable)
    if down > 0:
        numeric["zk_node_down"] = float(down)
        for node in nodes:
            if not node.reachable:
                messages.append(f"ZK 节点 {node.endpoint} 不可达（{node.reason}）")

    # Z1：leader 数 ≠ 1（0 = 选不出主；>1 = 脑裂）。连得上的台数 < 多数派也判丢。
    # 3 台全盲时 reachable=0、leader=0 → 同样命中——「拿不到 ≠ 正常」。
    total = len(endpoints)
    majority = total // 2 + 1 if total else 1
    if total and (len(leaders) != 1 or len(reachable) < majority):
        numeric["zk_quorum_lost"] = 1.0
        messages.append(
            f"ZK quorum 异常：leader 数 {len(leaders)}（应为 1），"
            f"可连通 {len(reachable)}/{total}（多数派需 {majority}）"
        )
        if all(node.mode is None for node in reachable):
            messages.append(
                "所有可达节点都取不到角色（srvr 路径全盲）：本次结论按 quorum 异常保守判，"
                "请人工用 echo srvr | nc <host> 2181 核实"
            )

    if nodes:
        followers = len(reachable) - len(leaders)
        summary = f"{len(leaders)} leader + {followers} follower（{len(reachable)}/{total} 可达）"
    else:
        summary = ""
    return ZkQuorumResult(nodes=nodes, numeric=numeric, summary=summary, messages=messages)
