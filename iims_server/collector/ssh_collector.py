"""iims_server/collector/ssh_collector.py — SSH 远程采集 OS 指标。

通过 paramiko 远程执行 shell 命令，采集主机级运维指标（系统、内核、CPU/内存/磁盘
容量与使用率、多分区检测等 16 个指标）。**全部每天动态采集**。

设计上刻意收敛成三件事，改这块前先读：

1. **`COLLECTION_COMMANDS` 是 16 个指标的唯一定义处**（名字 / 中文标签 / 命令 /
   是否数值 / 换算系数 / 是否允许空）。前端与报告都从它派生，**不要**在模板里再手抄一份
   指标清单——两份清单必然漂移（规划 §0 的 F13）。
2. **单位换算发生在 Python 里**（``MetricSpec.scale``），远端命令只负责吐出**原始数值**。
   把换算塞进 awk 的后果是"不可测"：``df -h`` 的 ``500G`` 被当成 500 再除以 1024 ⇒
   磁盘容量**恒为 0**；``free`` 的 KiB 除以 1024 得到的是 MiB，16 GiB 机器报 **16384**。
   两个 bug 都在 1293 条测试全绿的情况下潜伏了很久（规划 §0 的 M3/M4）。
3. **成败看退出码，不看 stderr**。``systemctl`` 会把告警写到 stderr，用
   ``if stderr: 失败`` 会让「已部署应用」在正常机器上常年 fail（规划 §0 的 M5）；
   而 ``over_80_partitions`` 在健康主机上**本来就该输出空**，那是结果不是错误。

上面第 2、3 条的口径**只有一份实现**：公开函数 :func:`parse_metric_output`。SSH 直连与
主机主动上报（``iims_server/agent_collect.py``）**共用**它——命令的输出形状本来就是同一套，
谁都不许另写一份 float / 空输出判定，否则同一台机器换条通道结论就会变。

采集失败的主机标记为 ``fail``，不影响其他主机；批量采集并发执行，并受**总时间预算**约束
（同步 HTTP 请求里跑，必须"快失败"，见规划 §6.4）。

**绝不把明文凭据写进日志**：本模块的 log 只打 ip 与指标数。
"""

from __future__ import annotations

import base64
import hashlib
import logging
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

import paramiko

from iims_server.core.host_thresholds import DISK_WARN_PERCENT as _DISK_WARN_PERCENT

__all__ = [
    "HOST_DISK_WARN_PERCENT",
    "MAX_TEXT_CHARS",
    "TRUNCATED_MARKER",
    "COLLECT_CONNECT_TIMEOUT",
    "COLLECT_COMMAND_TIMEOUT",
    "COLLECT_BUDGET_SECONDS",
    "COLLECT_MAX_WORKERS",
    "MetricSpec",
    "COLLECTION_COMMANDS",
    "HostInfo",
    "CollectCredentials",
    "MetricResult",
    "parse_metric_output",
    "collect_host_metrics",
    "collect_all_hosts",
]

logger = logging.getLogger(__name__)

#: 磁盘/分区"偏高"的**采集线**（百分比）。定义已收口到 ``iims_server.core.host_thresholds``
#: ——**全站唯一来源**：``core/report.py`` 也要用它，而 ``iims_server/core`` 不许 import
#: ``iims_server``（AGENTS.md §2 第 1 条），所以定义只能在 core 那边。这里保留同名别名，
#: 采集命令（``over_80_partitions``）与既有的 ``from ... import HOST_DISK_WARN_PERCENT``
#: 一个字都不用改。"同一个数字只有一处"这条（规划 §0 的 F12）依然成立。
HOST_DISK_WARN_PERCENT = _DISK_WARN_PERCENT

#: 文本指标的截断上限（``systemctl`` 在大机器上能吐几十 KB，天天存库不合适）。
MAX_TEXT_CHARS = 4000
#: 截断标记。让"被截断"在数据里可见，而不是看起来像"这台机器就这么点服务"。
TRUNCATED_MARKER = "\n…（已截断）"

#: SSH 连接超时（秒）。**快失败**是同步采集能成立的前提：连不上的主机必须在几秒内
#: 出结果，否则 60 台主机最坏要跑几十分钟。
COLLECT_CONNECT_TIMEOUT = 5
#: 单条远程命令超时（秒）。
COLLECT_COMMAND_TIMEOUT = 10
#: 一整轮批量采集的总时间预算（秒）。用尽后**不再派发**新主机，未采集的以明确原因上报。
COLLECT_BUDGET_SECONDS = 120
#: 批量采集的并发连接数。
COLLECT_MAX_WORKERS = 20


@dataclass(frozen=True)
class MetricSpec:
    """一个 OS 指标的定义（远端命令 + 落地形态 + 单位换算）。

    Attributes:
        name: 指标键（落进 ``host_metrics.metric``，也是前端/报告的主键）。
        label: 中文标签（**前端与报告都从这里取**，不要各写一份）。
        command: 远端 shell 命令；输出会被 ``str.strip()``。
        is_numeric: True → 解析成 ``value``（float）；False → 原样存 ``text_value``。
        scale: 数值指标的换算系数（远端命令吐**原始单位**，这里换到指标单位）。
        allow_empty: 输出为空是否算正常（``over_80_partitions`` 在健康主机上就是空）。
    """

    name: str
    label: str
    command: str
    is_numeric: bool
    scale: float = 1.0
    allow_empty: bool = False


#: 16 个 OS 指标（顺序即采集顺序，也是页面/报告的展示顺序）。
#:
#: 容量类指标刻意让远端吐**字节**（``free -b`` / ``df -B1``），换算交给 Python——
#: 这样"单位对不对"能在 pytest 里断言（见 tests/test_server_ssh_collector.py）。
COLLECTION_COMMANDS: tuple[MetricSpec, ...] = (
    MetricSpec(
        name="system_type",
        label="操作系统",
        command="cat /etc/os-release | grep PRETTY_NAME | cut -d'\"' -f2",
        is_numeric=False,
    ),
    MetricSpec(
        name="kernel_version",
        label="内核版本",
        command="uname -r",
        is_numeric=False,
    ),
    MetricSpec(
        name="cpu_cores",
        label="CPU 核数",
        command="nproc",
        is_numeric=True,
    ),
    MetricSpec(
        name="memory_capacity_gb",
        label="内存容量(GB)",
        command="free -b | awk 'NR==2{print $2}'",
        is_numeric=True,
        scale=1 / 1024**3,
    ),
    MetricSpec(
        name="disk_capacity_tb",
        label="磁盘容量(TB，根分区)",
        command="df -B1 / | awk 'NR==2{print $2}'",
        is_numeric=True,
        scale=1 / 1024**4,
    ),
    MetricSpec(
        name="deployed_apps",
        label="已部署应用",
        command=(
            "systemctl list-units --type=service --state=running"
            " --no-pager --no-legend | awk '{print $1}'"
        ),
        is_numeric=False,
        allow_empty=True,
    ),
    MetricSpec(
        name="autostart_missing",
        label="未设开机自启",
        # 运行中、但 `is-enabled` **明确**输出 disabled 的服务。
        # ⚠️ 末尾的 `; true` 承重：`while read … done` 的退出码是循环体最后一次执行的状态，
        # 最后一台服务恰好不是 disabled 时整条命令返回非 0，而采集层"成败看退出码"
        # ⇒ 健康主机会被判成采集失败（随机复现）。见 tests 里的
        # `test_autostart_command_is_posix_and_always_exits_zero`。
        # 口径：static / indirect / generated / alias **不算**——它们没有 [Install] 段，
        # `systemctl enable` 本身不适用，算进去会造出成片假告警。
        command=(
            "systemctl list-units --type=service --state=running --no-legend"
            " | awk '{print $1}'"
            " | while read -r u; do"
            " [ \"$(systemctl is-enabled \"$u\" 2>/dev/null)\" = disabled ] && echo \"$u\";"
            " done; true"
        ),
        is_numeric=False,
        allow_empty=True,
    ),
    MetricSpec(
        name="cpu_usage",
        label="CPU 使用率(%)",
        command="top -bn1 | awk '/Cpu(s)/{print 100-$8}'",
        is_numeric=True,
    ),
    MetricSpec(
        name="memory_usage",
        label="内存使用率(%)",
        command="free | awk 'NR==2{printf \"%.0f\", $3/$2*100}'",
        is_numeric=True,
    ),
    MetricSpec(
        name="disk_usage",
        label="磁盘使用率(根分区,%)",
        command="df -h / | awk 'NR==2{print $5}' | tr -d '%'",
        is_numeric=True,
    ),
    MetricSpec(
        name="inode_usage",
        label="Inode 使用率(根分区,%)",
        command="df -i / | awk 'NR==2{print $5}' | tr -d '%'",
        is_numeric=True,
    ),
    MetricSpec(
        name="cpu_loadavg",
        label="CPU 平均负载(1 分钟)",
        command="awk '{print $1}' /proc/loadavg",
        is_numeric=True,
    ),
    MetricSpec(
        name="cpu_loadavg_5",
        label="CPU 平均负载(5 分钟)",
        command="awk '{print $2}' /proc/loadavg",
        is_numeric=True,
    ),
    MetricSpec(
        name="cpu_loadavg_15",
        label="CPU 平均负载(15 分钟)",
        command="awk '{print $3}' /proc/loadavg",
        is_numeric=True,
    ),
    MetricSpec(
        name="partition_usage",
        label="各分区使用率",
        command="df -BG | awk 'NR>1 && $1 ~ /^\\/dev\\// {printf \"%s %s\\n\", $6, $5}'",
        is_numeric=False,
    ),
    MetricSpec(
        name="over_80_partitions",
        label=f"超 {HOST_DISK_WARN_PERCENT}% 分区",
        # 阈值由常量插进来：awk 程序里的花括号必须写成 {{ }}。
        command=(
            "df -h | awk 'NR>1 && $1 ~ /^\\/dev\\//"
            f" && $5+0>{HOST_DISK_WARN_PERCENT} {{print}}'"
        ),
        is_numeric=False,
        allow_empty=True,
    ),
)


@dataclass
class HostInfo:
    """主机静态信息（来自 ``host_assets`` 表；不再从 hosts.json 读）。

    ``ssh_port`` 是该主机的 SSH 端口（v7 起）；``0`` 表示"按 22 默认"，便于
    ``from dataclasses import replace`` 不传时显式继承。**不**带默认 ``= 22``：那样会让
    ``replace(host, ip=...)`` 把 ``ssh_port`` 也带上，传空 dataclass 就丢端口语义。
    """

    ip: str
    type: str
    environment: str
    notes: str = ""
    ssh_port: int = 0


@dataclass(frozen=True)
class CollectCredentials:
    """一次采集要用的 SSH 凭据（**明文**，只在本次调用内存在）。

    两个秘密字段最多只有一个非 ``None``：配了私钥路径就用密钥登录（``password`` 置 ``None``），
    否则用密码。刻意不做"两个都传"——paramiko 会把 ``password`` 当成私钥的口令，
    症状是"密钥和密码都对却认证失败"。

    **刻意不放进 `HostInfo`**：那是个带默认 ``repr`` 的 dataclass，把口令塞进去意味着某天
    有人 ``logger.info(host)`` 就把明文打进日志。凭据单独走映射。

    两个秘密字段本身也带 ``repr=False``：不写的话 ``logger.info(creds)`` 同样会把明文口令
    打进日志——"只放进专用数据类"还不够，``repr`` 是第二条漏出去的路径。
    （同样的手法见 `iims_server/models.py` 的 `NewInstance.password`。）

    ``ssh_port`` 不是秘密，与 ``HostInfo`` 同样约定 ``0`` = 默认 22。
    """

    username: str
    password: str | None = field(repr=False)
    key_path: str | None = field(repr=False)
    ssh_port: int = 0


@dataclass
class MetricResult:
    """单个指标的采集结果（``error`` 非空即失败；成功时 value/text_value 二选一）。"""

    ip: str
    metric: str
    value: float | None = None
    text_value: str | None = None
    error: str | None = None


def _open_ssh_client() -> paramiko.SSHClient:
    """新建 SSH 客户端。由调用入口声明信任策略，默认拒绝未知密钥。"""
    return paramiko.SSHClient()


def _calculate_host_key_fingerprint(host_key: bytes) -> str:
    """按 OpenSSH 格式计算不带填充的 SHA256 主机指纹。"""
    digest = hashlib.sha256(host_key).digest()
    encoded = base64.b64encode(digest).decode("ascii").rstrip("=")
    return f"SHA256:{encoded}"


class SecurityError(paramiko.SSHException):
    """SSH 主机身份未通过持久化校验。"""


class _HostKeyPolicy(paramiko.MissingHostKeyPolicy):
    def __init__(self, ip: str, port: int, verify: Callable[[str, int, str], None]) -> None:
        self._ip = ip
        self._port = port
        self._verify = verify

    def missing_host_key(
        self, client: paramiko.SSHClient, hostname: str, key: paramiko.PKey
    ) -> None:
        # 工厂不加载本机 known_hosts，每次握手都经策略回调，且早于用户认证。
        self._verify(self._ip, self._port, _calculate_host_key_fingerprint(key.asbytes()))


def _execute_command(
    client: paramiko.SSHClient,
    command: str,
    timeout: int = COLLECT_COMMAND_TIMEOUT,
) -> tuple[str, str, int | None]:
    """执行远程命令，返回 ``(stdout, stderr, exit_code)``。

    ``exit_code is None`` 表示**根本没跑起来**（通道异常/超时），此时 ``stderr`` 是异常文本。
    调用方据此把"传输层失败"与"命令自己返回非 0"区分开。

    ``recv_exit_status()`` 必须在 ``read()`` **之前**调用：否则命令的输出缓冲区写满时
    双方互等（paramiko 的经典死锁）。
    """
    try:
        _stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
        exit_code = stdout.channel.recv_exit_status()
        out = stdout.read().decode("utf-8", errors="replace").strip()
        err = stderr.read().decode("utf-8", errors="replace").strip()
        return out, err, exit_code
    except Exception as exc:  # noqa: BLE001 —— 通道异常一律降级成"这条指标失败"
        return "", str(exc), None


def _truncate(text: str) -> str:
    """文本指标超长时截断并留标记（见 :data:`MAX_TEXT_CHARS`）。"""
    if len(text) <= MAX_TEXT_CHARS:
        return text
    return text[:MAX_TEXT_CHARS] + TRUNCATED_MARKER


def parse_metric_output(
    ip: str, spec: MetricSpec, stdout: str, stderr: str, exit_code: int | None
) -> MetricResult:
    """把一条命令的执行结果翻成 :class:`MetricResult`（成败判定集中在这里）。

    **两条采集通道共用这一个函数**（SSH 直连与主机上报）——命令的输出形状是同一套，
    所以"退出码为准 / stderr 只是告警 / 空输出是否算失败 / 单位换算"只允许有一份实现。
    上报通道（`iims_server/agent_collect.py`）直接 import 它。
    """
    if exit_code is None:
        return MetricResult(ip=ip, metric=spec.name, error=f"采集失败: {stderr or '执行异常'}")
    if exit_code != 0:
        return MetricResult(
            ip=ip, metric=spec.name, error=f"采集失败: {stderr or f'退出码 {exit_code}'}"
        )
    # 退出码 0 时 stderr 只是告警（systemctl 常见），**不算失败**——只留痕。
    if stderr:
        logger.debug("主机 %s 的 %s 有 stderr 告警：%s", ip, spec.name, stderr[:200])
    if not stdout and not spec.allow_empty:
        return MetricResult(ip=ip, metric=spec.name, error="采集失败: 无输出")

    if not spec.is_numeric:
        return MetricResult(ip=ip, metric=spec.name, text_value=_truncate(stdout))

    try:
        raw = float(stdout)
    except ValueError:
        return MetricResult(ip=ip, metric=spec.name, error=f"无法解析数值: {stdout}")
    return MetricResult(ip=ip, metric=spec.name, value=raw * spec.scale)


def _failed_results(ip: str, reason: str) -> list[MetricResult]:
    """全部指标标记为失败（连接失败 / 主机级异常 / 超出时间预算都走这里）。"""
    return [MetricResult(ip=ip, metric=spec.name, error=reason) for spec in COLLECTION_COMMANDS]


def collect_host_metrics(
    host: HostInfo,
    username: str = "root",
    password: str | None = None,
    key_filename: str | None = None,
    port: int = 0,
    connect_timeout: int = COLLECT_CONNECT_TIMEOUT,
    command_timeout: int = COLLECT_COMMAND_TIMEOUT,
    *,
    verify_host_key: Callable[[str, int, str], None] | None = None,
) -> list[MetricResult]:
    """采集单个主机的全部 16 个 OS 指标（连一次，跑完 16 条命令）。

    Args:
        host: 主机静态信息。
        username: SSH 登录用户名。
        password: SSH 密码（与 ``key_filename`` 二选一）。
        key_filename: SSH 私钥文件路径（与 ``password`` 二选一）。
        port: SSH 端口；``0`` = 默认 22。**显式**传 ``host.ssh_port``
            或从凭据里取，与历史的"不传 → 默认"行为对齐。
        connect_timeout: 连接超时（秒）。
        command_timeout: 单条命令超时（秒）。
        verify_host_key: 服务端提供的指纹校验回调。未提供时使用默认拒绝策略。

    Returns:
        **恰好 16 条**结果（顺序同 ``COLLECTION_COMMANDS``）；连接失败时全部带 ``error``。
    """
    results: list[MetricResult] = []
    client = _open_ssh_client()

    try:
        port = port or 22
        if verify_host_key is not None:
            client.set_missing_host_key_policy(_HostKeyPolicy(host.ip, port, verify_host_key))
        client.connect(
            hostname=host.ip,
            username=username,
            password=password,
            key_filename=key_filename,
            port=port,
            timeout=connect_timeout,
            banner_timeout=connect_timeout,
        )

        for spec in COLLECTION_COMMANDS:
            stdout, stderr, exit_code = _execute_command(client, spec.command, command_timeout)
            results.append(parse_metric_output(host.ip, spec, stdout, stderr, exit_code))

    except (socket.timeout, socket.gaierror, OSError) as exc:
        results = _failed_results(host.ip, f"连接失败: {exc}")
    except Exception as exc:  # noqa: BLE001 —— 单机异常不影响其它主机
        # **只打 ip 与异常**：password / key_filename 绝不进日志。
        logger.error("主机 %s 采集异常: %s", host.ip, exc)
        results = _failed_results(host.ip, f"采集异常: {exc}")
    finally:
        client.close()

    return results


def collect_all_hosts(
    hosts: list[HostInfo],
    credentials_by_ip: Mapping[str, CollectCredentials],
    *,
    connect_timeout: int = COLLECT_CONNECT_TIMEOUT,
    command_timeout: int = COLLECT_COMMAND_TIMEOUT,
    budget_seconds: float = COLLECT_BUDGET_SECONDS,
    max_workers: int = COLLECT_MAX_WORKERS,
    verify_host_key: Callable[[str, int, str], None] | None = None,
) -> dict[str, list[MetricResult]]:
    """批量并发采集；**每台主机都会出现在返回值里**。

    三条硬约定（都由 ``tests/test_server_ssh_collector.py`` 钉住）：

    1. 每台主机用**它自己**的凭据（``credentials_by_ip``）——同一个项目下不同机器可能用
       不同账号，甚至一部分用密码、一部分用私钥；
    2. 某台主机的采集**抛异常**时，它仍然带着全部 error 结果进结果表——旧实现只
       ``logger.error`` 就把它丢了，于是"采集了 60 台、只回来 58 台"没人知道；
    3. ``budget_seconds`` 用尽后**不再派发**新主机，未采集的以"超出本轮时间预算"上报。
       同步 HTTP 请求里跑采集必须有这个上限，否则 60 台不可达的主机会把请求挂到超时。

    Args:
        hosts: 主机列表。
        credentials_by_ip: ``{ip: CollectCredentials}``。**缺某台主机** → 那台以明确原因失败，
            不影响其它主机（失败隔离与"某台连不上"同一条原则）。
        connect_timeout / command_timeout: 见 :func:`collect_host_metrics`。
        budget_seconds: 本轮总时间预算（秒）；``<= 0`` 表示不派发任何主机。
        max_workers: 并发连接数。
        verify_host_key: 在各工作线程用户认证前验证连接目标。

    Returns:
        ``{ip: [MetricResult, ...]}``，键集合恒等于 ``{h.ip for h in hosts}``。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    results: dict[str, list[MetricResult]] = {}
    if not hosts:
        return results

    started = time.monotonic()

    def _collect_one(host: HostInfo) -> tuple[str, list[MetricResult]]:
        credentials = credentials_by_ip.get(host.ip)
        if credentials is None:
            return host.ip, _failed_results(
                host.ip, "未找到该主机的 SSH 凭据（主机级覆盖与项目级默认都没有）"
                "：请在主机巡检页配置本机覆盖或项目默认凭据"
            )
        return host.ip, collect_host_metrics(
            host,
            username=credentials.username,
            password=credentials.password,
            key_filename=credentials.key_path,
            # 主机级端口优先；项目级默认与主机级都未设时（``port == 0``）用 22
            port=credentials.ssh_port or host.ssh_port,
            connect_timeout=connect_timeout,
            command_timeout=command_timeout,
            verify_host_key=verify_host_key,
        )

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        pending: dict[Any, str] = {}
        for host in hosts:
            if time.monotonic() - started >= budget_seconds:
                results[host.ip] = _failed_results(
                    host.ip, "未采集: 超出本轮时间预算，请分批重试"
                )
                continue
            pending[executor.submit(_collect_one, host)] = host.ip

        for future in as_completed(pending):
            ip = pending[future]
            try:
                _, metrics = future.result()
            except Exception as exc:  # noqa: BLE001 —— 抛异常的主机也必须上报
                logger.error("主机 %s 采集异常: %s", ip, exc)
                results[ip] = _failed_results(ip, f"采集异常: {exc}")
                continue
            results[ip] = metrics
            logger.info("主机 %s 采集完成，%d 个指标", ip, len(metrics))

    return results
