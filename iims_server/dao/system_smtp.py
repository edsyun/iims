# iims_server/dao/system_smtp.py
"""系统级 SMTP 配置（迁移 0049）：密码重置 / 邮箱核验邮件的发送通道。

**为什么独立于项目级 SMTP**（project 表的 ``smtp_*`` 列，迁移 0017）：密码重置发生在
"还没登录"的时刻，走不通"先选项目再取配置"的路径；且项目配置随项目增删变化，
系统邮件通道必须是全局单例。

**单行约定**：表里至多一行 ``id='system'``（CHECK 约束钉住，本模块是唯一写入点，
永远 upsert 这一行）；行不存在 = 未配置（:func:`get` 返回 ``None``，
调用方按"未启用"处理，不要当成读取失败）。

**密码密文口径**：库里只存密文，AAD 是系统级构造 ``system:<purpose>``
（``core.secrets.system_aad`` + :data:`AAD_PURPOSE`，**一经上线不可修改**——
改字符串 = 已存密文全部解不开，secretstore 头号教训）；它与项目级
``record_aad(record_id, slug)``、用户级 ``user_aad(...)`` 在字节上不可能相撞。
明文只在调用方内存中出现一次，绝不进日志 / 审计 / 模板上下文。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from .. import db, secretstore
from ..models import SystemSmtp, now_text

__all__ = [
    "SMTP_ROW_ID",
    "AAD_PURPOSE",
    "get",
    "save",
    "encrypt_password",
    "decrypt_password",
]

#: 系统级 SMTP 配置的固定行 id（表的 CHECK 约束把"至多这一行"钉在库层）。
SMTP_ROW_ID = "system"

#: 系统级秘密的 AAD 用途（最终 AAD = ``"system:smtp"``）。**一经上线不可修改**：
#: 改字符串 = 已存密文全部解不开（与 ``llm_settings.GLOBAL_AAD_SCOPE`` 同一口径）。
AAD_PURPOSE = "smtp"


def get(conn: sqlite3.Connection) -> SystemSmtp | None:
    """读配置；行不存在 = 未配置，返回 ``None``。是否可用（enabled / 字段齐全）
    由调用方判定——本模块只管存取。"""
    row = conn.execute(
        "SELECT * FROM system_smtp WHERE id = ?", (SMTP_ROW_ID,)
    ).fetchone()
    return SystemSmtp.from_row(row) if row else None


def save(
    conn: sqlite3.Connection,
    *,
    host: str,
    port: int,
    user: str,
    password_enc: str,
    from_addr: str,
    use_tls: bool,
    enabled: bool,
    now: datetime | None = None,
) -> SystemSmtp:
    """整份保存（upsert 单行 ``id='system'``），返回保存后的行。

    ``password_enc`` 必须来自 :func:`encrypt_password`（AAD 绑 ``system:smtp``）——
    别处加密的密文这里存得进去、读不出来（AAD 对不上即 ``DecryptError``）。
    "表单密码留空 = 保持旧密码"的语义由调用方实现（读旧行把 ``password_enc``
    原样传回来即可），DAO 不猜 None 的含义。
    """
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO system_smtp"
            "(id, host, port, user, password_enc, from_addr, use_tls, enabled, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "host=excluded.host, port=excluded.port, user=excluded.user, "
            "password_enc=excluded.password_enc, from_addr=excluded.from_addr, "
            "use_tls=excluded.use_tls, enabled=excluded.enabled, "
            "updated_at=excluded.updated_at",
            (
                SMTP_ROW_ID,
                host,
                int(port),
                user,
                password_enc,
                from_addr,
                int(bool(use_tls)),
                int(bool(enabled)),
                now_text(now),
            ),
        )
    row = conn.execute(
        "SELECT * FROM system_smtp WHERE id = ?", (SMTP_ROW_ID,)
    ).fetchone()
    return SystemSmtp.from_row(row)


def encrypt_password(plaintext: str, master_key: bytes) -> str:
    """SMTP 密码 → 密文（AAD 绑 :data:`AAD_PURPOSE`）；空串按"没有这个秘密"返回 ``""``
    （secretstore 既有语义）。``master_key`` 传 ``secretstore.load_master_key()``。"""
    return secretstore.encrypt_system_secret(plaintext, master_key, purpose=AAD_PURPOSE)


def decrypt_password(password_enc: str, master_key: bytes) -> str:
    """解密 SMTP 密码；解不开一律抛 ``DecryptError``（调用方决定降级或报错）。
    空串返回 ``""``（"没有这个秘密"，不是错误）。"""
    return secretstore.decrypt_system_secret(password_enc, master_key, purpose=AAD_PURPOSE)
