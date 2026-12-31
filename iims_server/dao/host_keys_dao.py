"""项目内的 SSH 主机信任记录，按实际 IP 与端口分开保存。"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import re
import sqlite3

from .. import db
from .scope import Scope

_FINGERPRINT = re.compile(r"SHA256:([A-Za-z0-9+/]{43})=?")


def normalize_fingerprint(value: str) -> str:
    """接收可带末尾填充的 OpenSSH SHA256 指纹，返回不带填充的规范值。"""
    match = _FINGERPRINT.fullmatch(value.strip())
    if match is not None:
        encoded = match[1]
        try:
            digest = base64.b64decode(encoded + "=", validate=True)
        except binascii.Error:
            pass
        else:
            if base64.b64encode(digest).decode("ascii") == encoded + "=":
                return "SHA256:" + encoded
    raise ValueError("请输入有效的 OpenSSH SHA256 主机密钥指纹")


def _endpoint(ip: str, port: int) -> tuple[str, int]:
    try:
        address = str(ipaddress.ip_address(ip.strip()))
    except ValueError:
        raise ValueError("主机 IP 地址格式不正确") from None
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError("SSH 端口必须在 1 到 65535 之间，0 表示默认 22")
    return address, port or 22


def get(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str, port: int
) -> str | None:
    """读取目标指纹，未登记时返回空。"""
    state = get_state(scope, conn, project_id, ip, port)
    return state[0] if state is not None else None


def get_state(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str, port: int
) -> tuple[str, int] | None:
    """同一次查询读取指纹及修订号，供轮换表单生成快照。"""
    scope.require(project_id)
    key = (project_id, *_endpoint(ip, port))
    row = conn.execute(
        "SELECT fingerprint, revision FROM host_key_trust WHERE scope = ? AND ip = ? AND port = ?",
        key,
    ).fetchone()
    return (str(row[0]), int(row[1])) if row is not None else None


def replace(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    port: int,
    *,
    expected_revision: int,
    fingerprint: str,
) -> bool:
    """仅在修订号匹配时写入。修订号 0 仅用于首次登记，可与审计同事务。"""
    scope.require(project_id)
    key = (project_id, *_endpoint(ip, port))
    fingerprint = normalize_fingerprint(fingerprint)
    if type(expected_revision) is not int or not 0 <= expected_revision < 2**63:
        raise ValueError("SSH 主机指纹修订号无效，请刷新页面后重试")
    with db.composable_transaction(conn):
        if expected_revision == 0:
            result = conn.execute(
                "INSERT INTO host_key_trust (scope, ip, port, fingerprint) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(scope, ip, port) DO NOTHING",
                (*key, fingerprint),
            )
        else:
            result = conn.execute(
                "UPDATE host_key_trust SET fingerprint = ?, revision = revision + (fingerprint <> ?)"
                " WHERE scope = ? AND ip = ? AND port = ? AND revision = ?",
                (fingerprint, fingerprint, *key, expected_revision),
            )
        return result.rowcount == 1
