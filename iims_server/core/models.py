"""数据模型层：巡检目标、单项结果与整体报告的数据结构（dataclass）。

不依赖任何 Qt 符号，仅使用标准库。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlparse

__all__ = [
    "Target",
    "TargetCheck",
    "InspectionReport",
    "HostAsset",
    "validate_target",
    "validate_host_asset",
    "system_of",
    "app_of",
    "ANY_HTTP_STATUS",
]

# 目标名称约定「系统名-应用名」时的分隔符与兜底分组名
_SEPARATOR = "-"
_UNGROUPED = "未分组"

#: ``expected_status`` 的第三种取值：只要对端返回了 HTTP 状态码（2xx/3xx/4xx/5xx）就算
#: 链路通，判定的是「网络可达」而不是「服务可用」。0 不是合法 HTTP 状态码，不会与
#: 100~599 的精确匹配混淆；``None`` 仍然表示「期望任意 2xx」。
#: 放在 ``expected_status`` 里而不是新增一列，是为了不改表结构、不改配置包格式，
#: 生产升级时无需数据库迁移。
ANY_HTTP_STATUS = 0

#: agent 上报令牌哈希的合法形态（sha256 hex，64 位小写）；包里的非法值一律清洗成空串。
_TOKEN_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def _sanitize_token_hash(value) -> str:
    """包里的令牌哈希只认 64 位小写 hex，其余（缺键/None/被改坏）一律当"没有令牌"。

    刻意**不报错**：overwrite 导入时主机条目非法会被跳过，而"跳过"等于"不在包内"，
    主机本身会被整组替换删掉——为一条改坏的哈希丢一台主机，方向反了。
    """
    text = str(value or "").strip().lower()
    return text if _TOKEN_HASH_RE.match(text) else ""


def system_of(name: str) -> str:
    """从「系统名-应用名」中提取系统名；无法识别时归入“未分组”。

    名称以第一个 '-' 之前的部分作为系统名；无分隔符或系统名为空时归入“未分组”。
    首页列表分组与巡检报告分组共用此规则，保证两处展示一致。
    """
    head, sep, _tail = (name or "").partition(_SEPARATOR)
    head = head.strip()
    return head if sep and head else _UNGROUPED


def app_of(name: str) -> str:
    """从「系统名-应用名」中提取应用名；无分隔符时返回原名称。

    报告已按系统分组，系统名由分组标题体现，故应用列只显示应用名以避免重复；
    仅当名称中不含分隔符或分隔符后为空时，才回退为完整名称。
    """
    _head, sep, tail = (name or "").partition(_SEPARATOR)
    tail = tail.strip()
    return tail if sep and tail else (name or "")


@dataclass
class Target:
    """一个待巡检的 HTTPS 目标。"""

    name: str
    url: str
    expected_status: int | None = None
    timeout_seconds: float = 5.0
    enabled: bool = True
    note: str = ""
    skip_verify: bool = True  # True：跳过证书链校验（内网/自签名证书场景）

    def to_dict(self) -> dict:
        """序列化为可写入 JSON 的字典。"""
        return {
            "name": self.name,
            "url": self.url,
            "expected_status": self.expected_status,
            "timeout_seconds": self.timeout_seconds,
            "enabled": self.enabled,
            "note": self.note,
            "skip_verify": self.skip_verify,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Target":
        """从字典还原；缺失字段使用默认值容错。"""
        return cls(
            name=str(data.get("name") or ""),
            url=str(data.get("url") or ""),
            expected_status=data.get("expected_status"),
            timeout_seconds=float(data.get("timeout_seconds") or 5.0),
            enabled=bool(data.get("enabled", True)),
            note=str(data.get("note") or ""),
            skip_verify=bool(data.get("skip_verify", True)),
        )


def validate_target(name: str, url: str, expected_status: int | None, timeout_seconds) -> list[str]:
    """校验目标字段，返回错误信息列表（空列表表示通过）。

    规则：name 非空；url 必须可解析且 scheme 为 http/https、带主机名；
    expected_status 允许 None（任意 2xx）、ANY_HTTP_STATUS（任意响应即链路通）
    或 100~599 的整数（精确匹配）；timeout_seconds 必须 > 0。
    """
    errors: list[str] = []
    if not name or not str(name).strip():
        errors.append("名称不能为空")
    raw_url = str(url or "")
    parsed = None
    try:
        parsed = urlparse(raw_url)
    except ValueError:  # pragma: no cover - 极少触发，防御即可
        parsed = None
    if not raw_url or parsed is None or parsed.scheme.lower() not in ("https", "http"):
        errors.append("URL 必须以 http:// 或 https:// 开头")
    elif not parsed.netloc:
        errors.append("URL 缺少主机名")
    if expected_status is not None:
        # bool 要先挡掉：False == ANY_HTTP_STATUS(0)，不挡会被误当成链路模式。
        if isinstance(expected_status, bool) or not isinstance(expected_status, int):
            errors.append("期望状态码必须是 100~599 的整数")
        elif expected_status != ANY_HTTP_STATUS and not (100 <= expected_status <= 599):
            errors.append("期望状态码必须是 100~599 的整数")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or timeout_seconds <= 0
    ):
        errors.append("超时时间必须大于 0 秒")
    return errors


@dataclass
class TargetCheck:
    """单项目标的一次巡检结果。"""

    target: Target
    verdict: str  # 取值 'ok' | 'fail'
    warning: bool = False  # 证书剩余有效期 <= 预警阈值（不改变 ok 判定）
    http_status: int | None = None
    elapsed_ms: float | None = None
    dns_ok: bool = False
    dns_ips: list[str] = field(default_factory=list)
    cert_not_after: str | None = None  # 本地时间，格式 YYYY-MM-DD HH:MM（由 UTC 转换）
    cert_days_left: float | None = None
    cert_expired: bool = False
    messages: list[str] = field(default_factory=list)  # 可读中文提示/原因

    def is_ok(self) -> bool:
        """verdict == 'ok' 即视为正常。"""
        return self.verdict == "ok"


@dataclass
class InspectionReport:
    """一次巡检的整体结果。"""

    started_at: datetime
    finished_at: datetime | None = None
    checks: list[TargetCheck] = field(default_factory=list)
    stopped: bool = False

    def ok_count(self) -> int:
        return sum(1 for c in self.checks if c.is_ok())

    def fail_count(self) -> int:
        return sum(1 for c in self.checks if not c.is_ok())

    def warn_count(self) -> int:
        """证书预警数：verdict 为 ok 且 warning 为 True 的项。"""
        return sum(1 for c in self.checks if c.warning and c.is_ok())

    def total(self) -> int:
        return len(self.checks)


@dataclass
class HostAsset:
    """一台待纳入主机巡检的服务器（仅元数据，**不含凭据密文**）。

    用于配置包导出/导入：核心层不依赖服务端 SQLite 结构，仅承载可序列化字段。
    凭据（密码 / 私钥路径）由服务端适配器在导入时重新加密入库。

    ``agent_token_hash`` 是主机 agent 上报令牌的 **sha256 hex**（64 位小写）——
    服务端只存哈希不存明文，所以包里迁移的也只是哈希；导入端还原哈希后，持有原明文的
    agent 在新服务器上直接通过鉴权，无需重装。两个令牌字段**非空才写**进 ``to_dict()``
    （与实例 ``password`` 键省略约定一致），键缺失/为空在导入端都表示"不动本地令牌"。
    """

    ip: str
    type: str = "linux"
    environment: str = "production"
    enabled: bool = True
    notes: str = ""
    collection_method: str = "ssh"
    agent_token_hash: str = ""
    agent_token_created_at: str = ""

    def to_dict(self) -> dict:
        data = {
            "ip": self.ip,
            "type": self.type,
            "environment": self.environment,
            "enabled": bool(self.enabled),
            "notes": self.notes,
            "collection_method": self.collection_method,
        }
        if self.agent_token_hash:
            data["agent_token_hash"] = self.agent_token_hash
            data["agent_token_created_at"] = self.agent_token_created_at
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "HostAsset":
        return cls(
            ip=str(data.get("ip") or "").strip(),
            type=str(data.get("type") or "linux").strip() or "linux",
            environment=str(data.get("environment") or "production").strip() or "production",
            enabled=bool(data.get("enabled", True)),
            notes=str(data.get("notes") or ""),
            collection_method=str(data.get("collection_method") or "ssh").strip() or "ssh",
            agent_token_hash=_sanitize_token_hash(data.get("agent_token_hash")),
            agent_token_created_at=str(data.get("agent_token_created_at") or "").strip(),
        )


def validate_host_asset(asset: HostAsset) -> list[str]:
    """校验主机资产字段，返回错误信息列表（空列表表示通过）。

    规则：ip 是合法的 IPv4；type/environment/collection_method 非空。
    """
    import ipaddress

    errors: list[str] = []
    if not asset.ip:
        errors.append("IP 地址不能为空")
    else:
        try:
            ipaddress.IPv4Address(asset.ip)
        except (ipaddress.AddressValueError, ValueError):
            errors.append("IP 地址必须是合法的 IPv4")
    if not asset.type:
        errors.append("类型不能为空")
    if not asset.environment:
        errors.append("环境不能为空")
    if asset.collection_method not in ("ssh", "agent"):
        errors.append("采集方式必须是 ssh 或 agent")
    return errors
