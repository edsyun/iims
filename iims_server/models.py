# iims_server/models.py
"""服务端数据模型（dataclass）：与表一一对应，不含任何 Web / Qt 概念。

时间统一用"本地时区、秒精度"的 ISO 文本（与 ``core/projects.py`` 的 ``created_at`` 同口径），
``now_text()`` / ``parse_text()`` 是**唯一**的转换入口——别处再写一套 strftime/fromisoformat，
迟早会出现两种口径。

**naive 的 ``datetime`` 一律按本地时间补齐时区**（``_as_local``）：存储出来的文本永远带偏移，
比较两边都先归一。否则 naive/aware 混用会让 ``is_locked()`` / ``is_expired()`` 抛
``TypeError``（登录与鉴权路径直接 500），而不是返回一个 bool。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

__all__ = [
    "BUILTIN_ROLES",
    "PROJECT_ROLES",
    "now_text",
    "parse_text",
    "User",
    "Membership",
    "SessionRow",
    "AuditEntry",
]

#: role 表的四行（对应规格 §5.1 能力矩阵的四列）
BUILTIN_ROLES = ("superadmin", "project_admin", "operator", "viewer")
#: 只允许出现在 membership 里的三个项目角色（超管是用户级标志，见计划 §0.1）
PROJECT_ROLES = ("project_admin", "operator", "viewer")


def _as_local(moment: datetime) -> datetime:
    """把时间统一成"带本地时区"的形式：``naive`` 按本地时间补上偏移。

    naive 的 ``datetime`` 若原样写库，ISO 文本就没有偏移；读取端再与
    ``datetime.now().astimezone()``（aware）比较会抛
    ``TypeError: can't compare offset-naive and offset-aware datetimes``——
    登录锁定/会话过期两条路径都会直接 500。写入（``now_text``）、解析（``parse_text``）
    与比较基准（``_now``）都经过这里，是**唯一**的补时区点。

    **已知取舍（两条，都在 S1 可接受范围内，但要知道）**：

    1. 这里补的是**宿主机**时区，不是 ``app_setting.timezone``（默认 ``Asia/Shanghai``）。
       宿主机时区与配置时区不一致时，库里存的偏移是宿主机的——比较结果（谁先谁后）仍然正确，
       但**展示**出来的时刻会与配置时区不同。S1 是单机部署、生产写入本来就带偏移，
       所以先这样；Task 16 的审计页也是**按存储值原样显示**（带偏移）——要不要按
       ``app_setting.timezone`` 统一显示，等 S2+ 真有跨时区展示需求时再定。
    2. 传入的 naive 值如果**本来是 UTC**（例如来自 ``datetime.utcnow()`` 或某个返回 naive
       时间戳的驱动），会被当成本地时间而平移一个偏移量，且**不报错**。目前没有任何
       UTC-naive 的生产者（所有写入都走 ``now_text``），保持"naive = 本地"这条约定。
    """
    return moment.astimezone() if moment.tzinfo is None else moment


def _now(moment: datetime | None) -> datetime:
    """比较基准：没给就用"当前本地时间"，给了就先归一（naive 按本地时间解释）。"""
    return _as_local(moment) if moment is not None else datetime.now().astimezone()


def now_text(now: datetime | None = None) -> str:
    """当前时刻的存储表示（本地时区、秒精度，且**一定带偏移**）；传入 ``now`` 便于测试得到确定值。"""
    return _now(now).isoformat(timespec="seconds")


def parse_text(text: str | None) -> datetime | None:
    """解析存储表示，返回**带时区**的 ``datetime``（历史遗留的无偏移值按本地时间补齐）。

    空值或坏值返回 ``None``（调用方按"没设过"处理）。
    """
    if not text:
        return None
    try:
        return _as_local(datetime.fromisoformat(text))
    except (TypeError, ValueError):
        return None


@dataclass
class User:
    """一个本地账号。``password`` 即 ``core.auth.make_password_record()`` 产出的记录。"""

    id: str
    username: str
    display_name: str
    #: ``repr=False``：dataclass 默认会把所有字段打进 repr，一条 ``logger.info(user)``
    #: 就把密码记录（PBKDF2 的 salt/hash）写进日志了。"密码/密文绝不进日志"是硬边界
    #: （AGENTS §2 第 7 条），所以在源头掐掉，不指望每个调用点都记得别打印整个对象。
    password: dict = field(repr=False)
    must_change_password: bool = False
    is_superadmin: bool = False
    enabled: bool = True
    failed_attempts: int = 0
    locked_until: str | None = None
    last_login_at: str | None = None
    created_at: str = ""

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "User":
        """从库行构造；``password_json`` 坏掉时**不抛异常**，退化为空记录。

        为什么在这里兜住：一行手改坏/迁移残留的 ``password_json`` 会让 ``json.loads`` 抛
        ``JSONDecodeError``（``ValueError`` 子类），而这只取决于库里的数据、不该决定接口返回 500——
        登录、``/admin/users`` 列表、任何 ``users.get`` 调用都会踩到。退化成 ``{}`` 后，
        ``core.auth.verify_password_record`` 会因为结构非法抛 ``ValueError``，
        于是**登录自动 fail-closed**（服务端要的语义），其余读取路径照常展示该用户。
        桌面端不受影响：它读的是自己的 ``auth.json``，不走这里。
        """
        try:
            password = json.loads(row["password_json"])
        except (TypeError, ValueError):
            password = {}
        return cls(
            id=row["id"],
            username=row["username"],
            display_name=row["display_name"] or "",
            password=password,
            must_change_password=bool(row["must_change_password"]),
            is_superadmin=bool(row["is_superadmin"]),
            enabled=bool(row["enabled"]),
            failed_attempts=int(row["failed_attempts"] or 0),
            locked_until=row["locked_until"],
            last_login_at=row["last_login_at"],
            created_at=row["created_at"] or "",
        )

    def is_locked(self, now: datetime | None = None) -> bool:
        """锁定是否仍然有效：``locked_until`` 一过就自动解锁（不需要定时任务）。"""
        until = parse_text(self.locked_until)
        if until is None:
            return False
        return until > _now(now)

    def can_login(self, now: datetime | None = None) -> bool:
        return self.enabled and not self.is_locked(now)


@dataclass(frozen=True)
class Membership:
    """一条项目授权（授权 = 一行）。"""

    user_id: str
    project_id: str
    role_code: str
    created_at: str = ""

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Membership":
        return cls(
            user_id=row["user_id"],
            project_id=row["project_id"],
            role_code=row["role_code"],
            created_at=row["created_at"] or "",
        )


@dataclass(frozen=True)
class SessionRow:
    """一条服务端会话（cookie 里只放签名过的会话 id，状态在库里）。"""

    id: str
    user_id: str
    #: ``repr=False``：CSRF token 是**凭据材料**，与 ``User.password`` 同一条硬边界
    #: （AGENTS §2 第 7 条）。``id`` 刻意保留可读：它只是数据库主键，真正的凭据是
    #: "签名后的 cookie"，没有主密钥伪造不出来。
    csrf_token: str = field(repr=False)
    expires_at: str
    ip: str = ""
    user_agent: str = ""
    revoked: bool = False
    created_at: str = ""

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "SessionRow":
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            csrf_token=row["csrf_token"],
            expires_at=row["expires_at"],
            ip=row["ip"] or "",
            user_agent=row["user_agent"] or "",
            revoked=bool(row["revoked"]),
            created_at=row["created_at"] or "",
        )

    def is_expired(self, now: datetime | None = None) -> bool:
        expires = parse_text(self.expires_at)
        if expires is None:
            return True  # 时间坏掉的会话按过期处理（fail-closed，与服务端基调一致）
        return expires <= _now(now)


@dataclass(frozen=True)
class AuditEntry:
    """一条审计记录。``detail`` 是自由 dict（写库时序列化为 JSON）。"""

    at: str
    action: str
    user_id: str = ""
    object_type: str = ""
    object_id: str = ""
    project_id: str = ""
    detail: dict = field(default_factory=dict)
    ip: str = ""

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "AuditEntry":
        """从库行构造；``detail_json`` 坏掉时**不抛异常**，退化为空 detail。

        与 ``User.from_row`` 兜住坏 ``password_json`` 是同一个决定。审计页是第一个真正解析
        ``detail_json`` 的页面，一行手改坏/半写的 JSON 不该让整页 500——脏数据只影响它自己
        那一行（页面照常显示该行，只是拿不到额外信息），其余照常。
        """
        try:
            detail = json.loads(row["detail_json"] or "{}")
        except (TypeError, ValueError):
            detail = {}
        if not isinstance(detail, dict):
            # JSON 合法但不是对象（例如被写成了 `[]`）：调用点都按 dict 用，
            # 这里统一收敛，别把 "list indices must be integers" 留到页面里
            detail = {}
        return cls(
            at=row["at"],
            action=row["action"],
            user_id=row["user_id"] or "",
            object_type=row["object_type"] or "",
            object_id=row["object_id"] or "",
            project_id=row["project_id"] or "",
            detail=detail,
            ip=row["ip"] or "",
        )
