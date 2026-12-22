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
from datetime import datetime, timedelta
from typing import Any, Mapping

from iims_server.core import db_models as core_db_models
from iims_server.core import models as core_models
from iims_server.core.config import DB_DEFAULT_PORTS

__all__ = [
    "BUILTIN_ROLES",
    "PROJECT_ROLES",
    "now_text",
    "parse_text",
    "as_core_instance",
    "as_core_target",
    "User",
    "UserDirectoryEntry",
    "UserEmailToken",
    "Membership",
    "SessionRow",
    "AuditEntry",
    "SystemSmtp",
    "Project",
    "HttpTarget",
    "DbInstance",
    "NewTarget",
    "NewInstance",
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


@dataclass(frozen=True)
class UserDirectoryEntry:
    """账号选择 / 用户名解析的**最小投影**（M2，PRD v4 §5.1.2）。

    只含稳定 ID、用户名、显示名、启用状态与旧超管标志——**不含密码摘要、因子材料、
    会话/令牌或项目数据**。安全管理员与审批页只需要这些字段；不要为了省事把完整
    ``User`` 对象传进职责/授权页面上下文。
    """

    id: str
    username: str
    display_name: str = ""
    enabled: bool = True
    is_superadmin: bool = False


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
    #: 首页默认项目偏好（slug，空串 = 平铺视图）。只是"上次的选择"不是权威引用：
    #: 项目被删/失权/停用时首页每次 GET 重新校验并回退平铺（迁移 0036）。
    default_project: str = ""
    #: 账号级 **第二因子** 失败计数与锁定（迁移 0040）。与 ``failed_attempts`` /
    #: ``locked_until`` **刻意分开**：密码步成功会清密码计数，若两者共用一列，掌握密码的
    #: 一方每次提交正确密码就能把 TOTP 失败计数清零，第二因子等于可无限爆破
    #: （PRD MFA-05 的实现约束）。
    mfa_failed_attempts: int = 0
    mfa_locked_until: str | None = None
    #: 凭据版本：任何因子变更（绑定/更换/重置/重发恢复码）即 +1。绑定许可核销时比对它，
    #: 版本变了说明期间发生过因子变更，旧许可作废。
    credential_version: int = 1
    #: 绑定邮箱（迁移 0049）：规范化（去首尾空格 + 小写）后存储，规范化由
    #: ``dao.users.set_email`` 负责；``None`` = 未绑定（历史用户两列均为空）。
    #: 唯一性由库层 ``idx_user_email``（lower(email) 表达式唯一索引）兜底。
    email: str | None = None
    #: 邮箱核验时刻（迁移 0049）：空 = 未核验。核验状态属于"对这个地址的控制权
    #: 已验证"，换地址必须清空（``set_email`` 的语义，模型只如实承载）。
    email_verified_at: str | None = None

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
            # 0036 前的旧快照 dict 可能没有这一列：防御式读取（与 alert_records 的
            # status 列同款口径），缺列即默认空串 = 平铺视图。
            default_project=(
                row["default_project"] if "default_project" in row.keys() else ""
            )
            or "",
            # 0040 前的旧行同样可能缺列（例如历史备份恢复后先于迁移被读到）。
            mfa_failed_attempts=(
                int(row["mfa_failed_attempts"] or 0)
                if "mfa_failed_attempts" in row.keys()
                else 0
            ),
            mfa_locked_until=(
                row["mfa_locked_until"] if "mfa_locked_until" in row.keys() else None
            ),
            credential_version=(
                int(row["credential_version"] or 1)
                if "credential_version" in row.keys()
                else 1
            ),
            # 0049 前的旧行同样可能缺列（历史备份恢复后先于迁移被读到）：
            # 缺列/空串都收敛成 None = 未绑定（NULL 是"未绑定"的存储形态）。
            email=(row["email"] if "email" in row.keys() else None) or None,
            email_verified_at=(
                row["email_verified_at"] if "email_verified_at" in row.keys() else None
            )
            or None,
        )

    def is_locked(self, now: datetime | None = None) -> bool:
        """锁定是否仍然有效：密码锁定 **或** 第二因子锁定任一未到期即锁定。

        两把锁分开存（见字段说明），但"是否锁定"必须合成一个答案——否则
        ``authenticate`` 判完密码锁就去验密码，第二因子锁定形同虚设。
        ``locked_until`` 一过就自动解锁（不需要定时任务）。
        """
        moment = _now(now)
        for value in (self.locked_until, self.mfa_locked_until):
            until = parse_text(value)
            if until is not None and until > moment:
                return True
        return False

    def lock_deadline(self) -> str | None:
        """当前生效的锁定截止时刻（两者取更晚的那个）；未锁定返回 ``None``。

        登录页文案要显示"请于 X 之后重试"——两把锁并存时显示较早的那个会让用户
        按提示重试却仍然失败，所以取更晚的。
        """
        candidates = [v for v in (self.locked_until, self.mfa_locked_until) if v]
        if not candidates:
            return None
        latest = max(candidates, key=lambda text: parse_text(text) or _now(None))
        return latest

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
    #: 最近一次**强鉴别**的时刻（M2，迁移 0041）。高风险操作要求它在 5 分钟内；
    #: 历史会话为空串 = 从未再鉴别（失败方向安全：下一次高风险操作要求重新验证）。
    reauth_at: str = ""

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
            reauth_at=(
                row["reauth_at"] if "reauth_at" in row.keys() else ""
            )
            or "",
        )

    def is_recent_reauth(
        self, now: datetime | None = None, *, window_seconds: int = 300
    ) -> bool:
        """是否在再鉴别窗口内；坏值/空值一律 ``False``（fail-closed）。"""
        moment = parse_text(self.reauth_at)
        if moment is None:
            return False
        return (now or datetime.now().astimezone()) - moment <= timedelta(
            seconds=window_seconds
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


# ---------- 邮件令牌与系统级 SMTP（迁移 0049，密码重置 / 邮箱核验邮件） ----------


@dataclass(frozen=True)
class UserEmailToken:
    """一条邮件令牌（``user_email_token`` 表一行，迁移 0049）。

    令牌**明文只在邮件里出现一次**，库里只存 ``token_hash``——
    ``dao.tokens.token_digest`` 产出的 HMAC-SHA256（密钥 = 服务端主密钥）。
    "同一 user+purpose 签发新令牌时作废旧令牌"是 ``dao.tokens.create`` 的
    应用层约定（单事务），模型只如实承载 ``consumed_at``。
    """

    id: str
    user_id: str
    #: 签发时的地址（规范化后）。之后用户改了邮箱**不回写**：这条链接当初发给了谁
    #: 是事实，消费端如何对待"快照 ≠ 当前邮箱"是调用方的策略。
    email_snapshot: str
    purpose: str
    #: ``repr=False``：令牌哈希是**凭据材料**，与 ``User.password`` /
    #: ``SessionRow.csrf_token`` 同一条硬边界（AGENTS §2 第 7 条）——哈希进 repr
    #: 等于把"可离线重放的凭据"搬进日志。明文本就不入库，哈希是库里的全部秘密。
    token_hash: str = field(repr=False)
    created_at: str
    expires_at: str
    consumed_at: str | None = None
    ip: str | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "UserEmailToken":
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            email_snapshot=row["email_snapshot"],
            purpose=row["purpose"],
            token_hash=row["token_hash"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
            consumed_at=row["consumed_at"],
            ip=row["ip"],
        )

    @property
    def is_consumed(self) -> bool:
        return bool(self.consumed_at)

    def is_expired(self, now: datetime | None = None) -> bool:
        """是否已过期；时间坏掉按过期处理（fail-closed，与 ``SessionRow.is_expired`` 同款）。"""
        expires = parse_text(self.expires_at)
        if expires is None:
            return True
        return expires <= _now(now)


@dataclass(frozen=True)
class SystemSmtp:
    """系统级 SMTP 发信配置（``system_smtp`` 表唯一一行 ``id='system'``，迁移 0049）。

    用于密码重置 / 邮箱核验邮件的发送通道。**刻意独立于项目级 SMTP**（迁移 0017 的
    ``project.smtp_*`` 列）：密码重置发生在"还没登录"的时刻，走不通"先选项目再取
    配置"的路径，且通道不能随项目增删变化。行不存在 = 未配置（DAO ``get`` 返回
    ``None``），本模型只表示已存在的行。
    """

    host: str = ""
    port: int = 465
    user: str = ""
    #: ``repr=False``：密文与密码同一条硬边界（见 ``Project.feishu_webhook_enc``）。
    #: 密文 AAD 绑 ``system:smtp``（系统级构造，不复用项目 slug AAD）。
    #: ⚠️ ``asdict()``/``astuple()`` 会带出密文——别把对象整体序列化进日志或页面。
    password_enc: str = field(default="", repr=False)
    from_addr: str = ""
    use_tls: bool = True
    enabled: bool = False
    updated_at: str = ""

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "SystemSmtp":
        return cls(
            host=row["host"] or "",
            port=int(row["port"] or 465),
            user=row["user"] or "",
            password_enc=row["password_enc"] or "",
            from_addr=row["from_addr"] or "",
            use_tls=bool(row["use_tls"]) if row["use_tls"] is not None else True,
            enabled=bool(row["enabled"]),
            updated_at=row["updated_at"] or "",
        )


# ---------- S2：项目与检查项（读模型 + 写入 DTO + 到 core 模型的映射） ----------
#
# ⚠️ `project_id` 有两种含义，是最容易静默出错的地方（Task 1 评审的 Important 发现）：
# `Project.project_id` 是 core 的项目身份（uuid4 hex，配置包导入靠它识别"同一个项目"），
# 而 `HttpTarget.project_id` / `DbInstance.project_id` 存的是 **slug**（FK → `project(slug)`）。
# 写成 `JOIN ... ON t.project_id = p.project_id` 会**静默拿到空集**，把 uuid 写进检查项表
# 则被外键直接拒掉。


#: 项目二级导航 16 个入口的**默认启用清单**（迁移 0047，2026-12-07 扩为全部 16 入口）。
#: 公开常量（单源）：dao/projects.py 的 `PROJECT_NAV_MODULES` 是闭集权威（校验用），
#: 本常量是 from_row 回落 / 宏 fail-open 兜底的默认值来源——两处刻意指向同一份内容，
#: 加新入口时与 PROJECT_NAV_GROUPS 一起扩。
DEFAULT_NAV_MODULES = (
    "targets", "instances", "monitoring", "flink", "rocketmq", "k8s",
    "logs", "ngx", "api-stats", "sync-check",
    "table-stats", "cmdb",
    "alerts", "todos", "trend", "reports",
)


def _parse_enabled_modules(raw: Any) -> list[str]:
    """解析 enabled_modules_json；坏数据回落默认全 16 项（与 AuditEntry 容忍坏 detail_json 同款）。"""
    try:
        result = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return list(DEFAULT_NAV_MODULES)
    if not isinstance(result, list):
        return list(DEFAULT_NAV_MODULES)
    return [str(m) for m in result]


#: 项目级**消息推送场景**（迁移 0048，2026-12-08）。三个场景各自可关：
#: - ``run_failure`` —— 巡检轮次异常（`notify.run_completed`）
#: - ``ops_todo``    —— 运维待办（`ops_todo_notify.notify_new_todos`）
#: - ``sync_check``  —— 数据对账异常（`sync_check._notify_differences`）
#: 顺序 = 页面渲染顺序，也是闭集权威；与 `notify_policy` 的判定共用同一份 key。
NOTIFY_SCENES = ("run_failure", "ops_todo", "sync_check")

#: 场景的中文名（页面复选框文案 / 审计与日志可读化共用一份）。
NOTIFY_SCENE_LABELS = {
    "run_failure": "巡检异常",
    "ops_todo": "运维待办",
    "sync_check": "数据对账",
}

#: 默认全部开启（与迁移 0048 的 DEFAULT 值一致）。
DEFAULT_NOTIFY_SCENES = NOTIFY_SCENES


def _parse_notify_scenes(raw: Any) -> list[str]:
    """解析 notify_scenes_json；坏数据回落**全开**。

    与 `_parse_enabled_modules` 的容错口径一致，但**闭集校验在 DAO**：这里只做
    "能解析成字符串列表就照收"，越界的 key 由 `notify_policy.scene_enabled` 忽略
    （不在闭集里的 key 永远不会被查询，等价于"不存在"）。
    空列表是**合法值**（三个场景全关），不能被误当成坏数据回落全开——所以只判
    ``raw`` 是否为空串 / None，解析失败才回落。
    """
    if raw is None or raw == "":
        return list(DEFAULT_NOTIFY_SCENES)
    try:
        result = json.loads(raw)
    except (TypeError, ValueError):
        return list(DEFAULT_NOTIFY_SCENES)
    if not isinstance(result, list):
        return list(DEFAULT_NOTIFY_SCENES)
    return [str(m) for m in result]


@dataclass(frozen=True)
class Project:
    """一个项目（`project` 表一行）。

    ``slug`` 是对外的稳定标识（报告目录 / ``membership.project_id`` / 审计都用它，改名不换
    slug）；``project_id`` 是 core 的项目身份（uuid4 hex）。
    """

    slug: str
    project_id: str
    name: str
    customer: str = ""
    note: str = ""
    enabled: bool = True
    #: ``repr=False``：飞书 webhook 的**密文**与密码同一条硬边界（密码/密文绝不进日志、
    #: 不进页面、不进审计 detail）——密文进 repr 就是"密文进日志"，所以在源头掐掉，
    #: 不指望每个调用点都记得别打印整个对象。``""`` 表示"没有 webhook"。
    #: ⚠️ ``asdict()``/``astuple()`` 会带出密文/明文——别把对象整体序列化进日志或页面。
    feishu_webhook_enc: str = field(default="", repr=False)
    #: 企业微信消息推送 webhook 密文；明文只在发送适配器调用期间存在。
    wecom_webhook_enc: str = field(default="", repr=False)
    # SMTP 邮件通知配置（v17 新增）
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password_enc: str = field(default="", repr=False)
    smtp_from: str = ""
    smtp_use_tls: bool = True
    smtp_recipients: str = ""  # 逗号分隔的收件人列表
    #: 项目级大模型选择（迁移 0038）：``llm_model.id`` 行 id，空串 = 跟随全局默认。
    #: 刻意无外键（与 user.default_project 同款）——模型被删时选择静默失效、
    #: `llm_settings.resolve_config` 每次现校验并回落，列里留着旧值可随时改回来。
    llm_model_id: str = ""
    created_at: str = ""
    updated_at: str = ""
    #: 项目二级导航启用的入口列表（迁移 0047，2026-12-07 扩为全部 16 入口）。
    #: 默认全 16 项；from_row 解析失败回落默认（与 AuditEntry 容忍坏 detail_json 同款）。
    enabled_modules: list[str] = field(default_factory=lambda: list(DEFAULT_NAV_MODULES))
    #: 项目级消息推送场景开关（迁移 0048）：`NOTIFY_SCENES` 的子集，默认全开。
    #: 只控制**是否推送**，不影响巡检执行与数据落库（报告、待办、告警照常生成）。
    notify_scenes: list[str] = field(default_factory=lambda: list(DEFAULT_NOTIFY_SCENES))

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Project":
        # sqlite3.Row 不支持 get 方法，需要用 try/except 或 keys() 检查
        def _get(key: str, default: Any = "") -> Any:
            try:
                return row[key]
            except (KeyError, IndexError):
                return default

        return cls(
            slug=row["slug"],
            project_id=row["project_id"],
            name=row["name"],
            customer=row["customer"] or "",
            note=row["note"] or "",
            enabled=bool(row["enabled"]),
            feishu_webhook_enc=row["feishu_webhook_enc"] or "",
            wecom_webhook_enc=_get("wecom_webhook_enc") or "",
            smtp_host=_get("smtp_host") or "",
            smtp_port=int(_get("smtp_port") or 465),
            smtp_user=_get("smtp_user") or "",
            smtp_password_enc=_get("smtp_password_enc") or "",
            smtp_from=_get("smtp_from") or "",
            smtp_use_tls=bool(_get("smtp_use_tls", 1)),
            smtp_recipients=_get("smtp_recipients") or "",
            llm_model_id=_get("llm_model_id") or "",
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
            enabled_modules=_parse_enabled_modules(_get("enabled_modules_json")),
            notify_scenes=_parse_notify_scenes(_get("notify_scenes_json")),
        )


@dataclass(frozen=True)
class HttpTarget:
    """一条 应用巡检（`http_target` 表一行）。

    ⚠️ ``project_id`` 存的是 **slug**（FK → ``project(slug)``），**不是**
    ``Project.project_id``（uuid4）——见文件内 S2 段落开头的说明。
    """

    id: str
    project_id: str  # slug，不是 Project.project_id（见类 docstring）
    name: str
    system: str = ""
    url: str = ""
    #: ``None`` = 期望任意 2xx（``core/checkers.py:288-290``）。**不要**把 NULL 收敛成 0，
    #: 那会把"任意 2xx 即正常"反转成"必须返回 0"（``or 0`` 就是这个 bug）。
    expected_status: int | None = None
    timeout_seconds: float = 5.0
    skip_verify: bool = True  # 与 core.models.Target 的默认一致（内网/自签名场景）
    enabled: bool = True
    note: str = ""
    created_at: str = ""
    updated_at: str = ""

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "HttpTarget":
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            name=row["name"],
            system=row["system"] or "",
            url=row["url"] or "",
            # 显式判 NULL（不是 `int(row[...] or 0)`）：见 expected_status 字段说明
            expected_status=(
                None if row["expected_status"] is None else int(row["expected_status"])
            ),
            timeout_seconds=float(row["timeout_seconds"]),
            skip_verify=bool(row["skip_verify"]),
            enabled=bool(row["enabled"]),
            note=row["note"] or "",
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
        )


@dataclass(frozen=True)
class DbInstance:
    """一个数据库巡检（`db_instance` 表一行）；密码在库里**只存密文**。

    ⚠️ ``project_id`` 与 ``HttpTarget.project_id`` 同义：存的是 **slug**（FK →
    ``project(slug)``），**不是** ``Project.project_id``（uuid4）——见文件内 S2 段落开头的说明。
    """

    id: str
    project_id: str  # slug，不是 Project.project_id（见类 docstring）
    name: str
    system: str = ""
    #: 默认值**引用 core**（``SUPPORTED_KINDS[0]``），不写死 "mysql"：与 Task 1 决定表
    #: "默认值一律以 core 模型为准"一致，避免 core 改了支持列表这里悄悄漂移。
    kind: str = core_db_models.SUPPORTED_KINDS[0]
    host: str = ""
    #: 同上：引用 ``config.DB_DEFAULT_PORTS``（Task 1 决定表），不是 3306 的字面副本。
    port: int = DB_DEFAULT_PORTS["mysql"]
    username: str = ""
    #: ``repr=False``：密文与密码同一条硬边界（见 ``Project.feishu_webhook_enc``）；
    #: ``""`` 表示"没有密码"。明文永不落到这个字段上。
    #: ⚠️ ``asdict()``/``astuple()`` 会带出密文/明文——别把对象整体序列化进日志或页面。
    password_enc: str = field(default="", repr=False)
    #: Redis 把它当 db index **字符串**解析（``core/db_checkers.py:120-121``），别当整数。
    database: str = ""
    timeout_seconds: float = 5.0
    enabled: bool = True
    note: str = ""
    created_at: str = ""
    updated_at: str = ""

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "DbInstance":
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            name=row["name"],
            system=row["system"] or "",
            kind=row["kind"],
            host=row["host"] or "",
            port=int(row["port"]),
            username=row["username"] or "",
            password_enc=row["password_enc"] or "",
            database=row["database"] or "",
            timeout_seconds=float(row["timeout_seconds"]),
            enabled=bool(row["enabled"]),
            note=row["note"] or "",
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
        )


# ---------- 到 core 模型的映射（纯函数、无 DB） ----------
#
# S3 执行器与 Task 8 的"导入等价性"测试共用这一份口径：服务端读的是表、桌面端读的是
# 磁盘文件，只有折算成**同一个 core dataclass** 才能证明两边行为一致。签名别改。


def as_core_target(row: HttpTarget) -> core_models.Target:
    """把服务端读模型折算成 `core` 的 ``Target``。

    ``id`` / ``project_id`` / ``system`` / 时间戳是服务端专有的簿记字段，core 的磁盘模型没有：
    ``system`` 是服务端按 ``core.models.system_of(name)`` 回填的**展示分组**，不参与巡检判定。
    """
    return core_models.Target(
        name=row.name,
        url=row.url,
        expected_status=row.expected_status,
        timeout_seconds=row.timeout_seconds,
        enabled=row.enabled,
        note=row.note,
        skip_verify=row.skip_verify,
    )


def as_core_instance(row: DbInstance, plaintext_password: str) -> core_db_models.DbInstance:
    """把服务端读模型 + **已解密的明文口令**折算成 `core` 的数据库巡检。

    口令由调用方（Task 4 的 ``secretstore``）解密后传进来，本函数**不做**任何加解密——
    它是纯映射，保证 S3 执行器与桌面端拿到的是同一个 core 模型（``database`` 原样传：
    Redis 的 db index 是字符串）。
    """
    return core_db_models.DbInstance(
        name=row.name,
        kind=row.kind,
        host=row.host,
        port=row.port,
        username=row.username,
        password=plaintext_password,
        database=row.database,
        timeout_seconds=row.timeout_seconds,
        enabled=row.enabled,
        note=row.note,
    )


# ---------- 写入用的输入 DTO ----------
#
# Task 6/7 的 replace_all / merge_by_name 与 Task 8 的导入适配器都用这一份定义，
# 避免各写一份 dict 约定。字段与 core 磁盘模型对齐：没有 system（由 DAO 按
# `system_of(name)` 派生）、没有 id / 时间戳（由 DAO 生成）。


@dataclass(frozen=True)
class NewTarget:
    """一条待写入的 应用巡检——不含 id / 时间戳 / system：那三样由 DAO 生成或派生。"""

    name: str
    url: str
    expected_status: int | None = None
    timeout_seconds: float = 5.0
    skip_verify: bool = True  # 与 core.models.Target 的默认一致
    enabled: bool = True
    note: str = ""


@dataclass(frozen=True)
class NewInstance:
    """一条待写入的数据库巡检；``password`` 是**明文**，只在内存里、落库前立即加密。"""

    name: str
    kind: str
    host: str
    port: int
    username: str = ""
    #: ``repr=False``：这是**明文**口令，泄露后果比密文更直接；与 ``User.password`` /
    #: ``SessionRow.csrf_token`` 同一条硬边界。字段照读，只是不进 repr。
    #: ⚠️ ``asdict()``/``astuple()`` 会带出密文/明文——别把对象整体序列化进日志或页面。
    password: str = field(default="", repr=False)
    database: str = ""
    timeout_seconds: float = 5.0
    enabled: bool = True
    note: str = ""
