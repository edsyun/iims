"""会话读写（含滑动过期、强制下线）与审计写入。"""

from __future__ import annotations

from datetime import datetime, timedelta

from iims_server.core import auth
from iims_server.dao import audit as audit_dao
from iims_server.dao import sessions as sessions_dao
from iims_server.dao import users as users_dao
from iims_server.models import now_text, parse_text


def _user(conn, name="alice"):
    return users_dao.create(
        conn, username=name, password_record=auth.make_password_record("Secret123456")
    )


def test_create_session_has_unique_id_and_csrf(server_conn):
    user = _user(server_conn)
    first = sessions_dao.create(server_conn, user_id=user.id, ttl_hours=12)
    second = sessions_dao.create(server_conn, user_id=user.id, ttl_hours=12)
    assert first.id != second.id
    assert first.csrf_token and first.csrf_token != second.csrf_token
    assert len(first.id) >= 32


def test_session_expiry_follows_ttl(server_conn):
    base = datetime(2026, 9, 14, 10, 0, 0)
    user = _user(server_conn)
    session = sessions_dao.create(
        server_conn, user_id=user.id, ttl_hours=12, now=base
    )
    assert session.expires_at == now_text(base + timedelta(hours=12))
    assert session.is_expired(base + timedelta(hours=11)) is False
    assert session.is_expired(base + timedelta(hours=13)) is True


def test_get_and_revoke(server_conn):
    user = _user(server_conn)
    session = sessions_dao.create(server_conn, user_id=user.id, ttl_hours=12)
    assert sessions_dao.get(server_conn, session.id).user_id == user.id
    sessions_dao.revoke(server_conn, session.id)
    assert sessions_dao.get(server_conn, session.id).revoked is True
    assert sessions_dao.get(server_conn, "no-such-session") is None


def test_extend_slides_expiry(server_conn):
    base = datetime(2026, 9, 14, 10, 0, 0)
    user = _user(server_conn)
    session = sessions_dao.create(server_conn, user_id=user.id, ttl_hours=12, now=base)
    sessions_dao.extend(
        server_conn, session.id, ttl_hours=12, now=base + timedelta(hours=6)
    )
    assert sessions_dao.get(server_conn, session.id).expires_at == now_text(
        base + timedelta(hours=18)
    )


def test_revoke_all_for_user_kills_every_session(server_conn):
    user = _user(server_conn)
    for _ in range(3):
        sessions_dao.create(server_conn, user_id=user.id, ttl_hours=12)
    assert sessions_dao.revoke_all_for_user(server_conn, user.id) == 3
    assert all(s.revoked for s in sessions_dao.list_for_user(server_conn, user.id))
    # 语义是「被 UPDATE 命中的会话数」，**含**本来就已吊销的行；重复调用不返回 0，
    # 但第二遍确实没有新杀掉任何会话（见实现里的说明）。
    assert sessions_dao.revoke_all_for_user(server_conn, user.id) == 3
    assert sessions_dao.revoke_all_for_user(server_conn, "no-such-user") == 0


def test_delete_expired_only_removes_old_ones(server_conn):
    base = datetime(2026, 9, 14, 10, 0, 0)
    user = _user(server_conn)
    sessions_dao.create(server_conn, user_id=user.id, ttl_hours=1, now=base)
    sessions_dao.create(server_conn, user_id=user.id, ttl_hours=48, now=base)
    assert sessions_dao.delete_expired(server_conn, now=base + timedelta(hours=2)) == 1
    assert len(sessions_dao.list_for_user(server_conn, user.id)) == 1


def test_create_truncates_ip_and_user_agent_and_returns_stored_values(server_conn):
    """超长 / 非 ASCII 的头部不能写挂；返回的对象必须与库里读出来的逐字段一致。

    返回一个"未截断"的 ``SessionRow`` 会让调用方以为库里存的是完整值（两边不一致）。
    """
    user = _user(server_conn)
    session = sessions_dao.create(
        server_conn,
        user_id=user.id,
        ttl_hours=12,
        ip="啊" * 400,
        user_agent="很长的浏览器标识" * 100,  # 800 个字符
    )
    assert len(session.ip) == 200
    assert len(session.user_agent) == 300
    stored = sessions_dao.get(server_conn, session.id)
    assert stored.ip == session.ip
    assert stored.user_agent == session.user_agent
    assert stored.created_at == session.created_at
    assert stored.expires_at == session.expires_at


def test_created_at_matches_injected_now(server_conn):
    base = datetime(2026, 9, 14, 10, 0, 0)
    user = _user(server_conn)
    session = sessions_dao.create(server_conn, user_id=user.id, ttl_hours=12, now=base)
    assert session.created_at == now_text(base)
    assert sessions_dao.get(server_conn, session.id).created_at == now_text(base)


def _insert_session(conn, session_id, user_id, *, expires_at, created_at):
    """直接插一行会话（绕过 DAO），用于构造跨偏移 / 历史遗留的时间戳。"""
    conn.execute(
        "INSERT INTO session(id, user_id, csrf_token, expires_at, created_at) VALUES (?,?,?,?,?)",
        (session_id, user_id, "csrf", expires_at, created_at),
    )


def test_delete_expired_string_compare_is_wrong_across_offsets(server_conn):
    """钉住"文本比较"这条口径的**已知边界**：只在偏移一致时成立，跨偏移会**提前删**。

    ``delete_expired`` 用的是 ``expires_at <= ?``——SQLite 里两边都是 TEXT，走的是
    **字典序**，不比偏移。下面 ``utc_row`` 的真实到期时刻是 2026-01-02T13:00+08:00，
    **晚于** ``now``（12:00+08:00），本来不该删；但它按 UTC 写出来是
    "2026-01-02T05:00:00+00:00"，与 ``now`` 的 "2026-01-02T12:00:00+08:00" 逐字符比到
    第 12 位时 ``'0' < '1'`` → 字符串更小 → 被 ``<=`` 判定成"已过期"**提前删掉**。

    窗口 = 两行偏移之差：宿主在东八区时，偏移写成 ``+00:00`` 的会话只要落在"真实到期前
    8 小时内"就会被误删（已用探针枚举验证）。反方向（本机偏移为负）才会漏删。
    单机 S1 里所有写入都走 ``now_text()``、偏移恒等于宿主机，所以现网不触发；
    但这是客观存在的口径依赖，改它（写入端统一存 UTC，或读取后按 ``parse_text``
    重排）要带迁移一起做，**别悄改比较语义**。本用例的意义是：谁改了这里，谁就看到说明。
    """
    user = _user(server_conn)
    _insert_session(
        server_conn, "offset_row", user.id,
        expires_at="2026-01-02T11:00:00+08:00", created_at="2026-01-02T11:00:00+08:00",
    )
    _insert_session(
        server_conn, "utc_row", user.id,
        expires_at="2026-01-02T05:00:00+00:00", created_at="2026-01-02T05:00:00+00:00",
    )
    now = datetime.fromisoformat("2026-01-02T12:00:00+08:00")
    cut = "2026-01-02T12:00:00+08:00"
    # 模型层（parse_text 归一后按时刻比较）判定：offset_row 已过期、utc_row 还没到期
    assert parse_text("2026-01-02T11:00:00+08:00") <= now
    assert parse_text("2026-01-02T05:00:00+00:00") > now
    # 库层用的是字符串比较：UTC 写法那行字符更小，被误判成"已过期"
    assert "2026-01-02T05:00:00+00:00" < cut
    # 结果：真正到期的 offset_row 被删（对），尚未到期的 utc_row 也被删（提前删，错）
    assert sessions_dao.delete_expired(server_conn, now=now) == 2
    assert server_conn.execute("SELECT COUNT(*) AS c FROM session").fetchone()["c"] == 0


def test_list_for_user_order_is_wrong_across_offsets(server_conn):
    """``ORDER BY created_at DESC`` 同样是 TEXT 序：偏移不一致时顺序不是时间序。

    "我的登录设备"最新在前，跨偏移时会把最新那条排到最后——是顺序错，不是崩。
    """
    user = _user(server_conn)
    _insert_session(
        server_conn, "newest_utc", user.id,
        expires_at="2030-01-01T00:00:00+00:00", created_at="2026-01-01T18:00:00+00:00",
    )
    _insert_session(
        server_conn, "older_local", user.id,
        expires_at="2030-01-01T00:00:00+08:00", created_at="2026-01-01T23:00:00+08:00",
    )
    # 真实先后：UTC 写法的 18:00Z = 次日 02:00+08:00，比 23:00+08:00 新
    assert parse_text("2026-01-01T18:00:00+00:00") > parse_text("2026-01-01T23:00:00+08:00")
    assert [s.id for s in sessions_dao.list_for_user(server_conn, user.id)] == [
        "older_local",
        "newest_utc",
    ]


def test_audit_record_and_list(server_conn):
    admin = _user(server_conn, "root")
    target = _user(server_conn, "bob")
    audit_dao.record(
        server_conn,
        action="grant_project",
        user_id=admin.id,  # 操作者
        object_type="membership",
        object_id=target.id,  # 被授权的人；项目在 project_id 列（见 audit 模块说明）
        project_id="p-0001",
        detail={"role_code": "viewer"},
        ip="10.0.0.9",
    )
    entries = audit_dao.list_recent(server_conn, limit=10)
    assert len(entries) == 1
    assert entries[0].action == "grant_project" and entries[0].detail == {"role_code": "viewer"}
    assert audit_dao.count(server_conn) == 1


def test_audit_detail_defaults_to_empty_dict(server_conn):
    audit_dao.record(server_conn, action="login", user_id="")
    assert audit_dao.list_recent(server_conn)[0].detail == {}


def test_audit_list_recent_is_newest_first(server_conn):
    base = datetime(2026, 9, 14, 10, 0, 0)
    for index in range(3):
        audit_dao.record(server_conn, action=f"a{index}", now=base + timedelta(minutes=index))
    assert [e.action for e in audit_dao.list_recent(server_conn)] == ["a2", "a1", "a0"]


# ---------- 评审补的语义用例 ----------


def test_audit_record_with_unserialisable_detail_raises_and_leaves_no_row(server_conn):
    """审计宁可写不进去（调用点当场报错），也不能把值悄悄转成字符串落库。

    靠"响亮的 TypeError + 事务回滚"保证；这条用例挡住将来有人顺手加 ``default=str``。
    """
    import pytest

    with pytest.raises(TypeError):
        audit_dao.record(server_conn, action="bad", detail={"at": datetime(2026, 9, 14)})
    assert audit_dao.count(server_conn) == 0


def test_delete_expired_keeps_revoked_but_unexpired_rows(server_conn):
    """吊销与过期是两条清理线，别把条件合并——否则"已登出"与"该删了"会被当成一回事。"""
    base = datetime(2026, 9, 14, 10, 0, 0)
    user = _user(server_conn)
    session = sessions_dao.create(server_conn, user_id=user.id, ttl_hours=48, now=base)
    sessions_dao.revoke(server_conn, session.id)

    assert sessions_dao.delete_expired(server_conn, now=base + timedelta(hours=1)) == 0
    kept = sessions_dao.get(server_conn, session.id)
    assert kept is not None and kept.revoked is True
