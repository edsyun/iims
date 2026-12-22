# tests/test_auth_timing.py
"""登录路径的计时护栏（Issue #6 A3）。

auth 模块说明里登记过的两条时间侧信道约定，这里用测试钉住：

1. **等时护栏**：「用户不存在」与「密码错误」两条路径文案刻意完全一致，
   必须各烧**恰好一次**同代价的 PBKDF2；停用/锁定账号路径按「已知取舍」
   **先于** PBKDF2 返回（错误文案本身就区分这两种状态，计时不多泄露）。
   假校验计数器钉结构，调低迭代数后的真实耗时做粗粒度容差断言——
   谁往任何一条路径上加/挪派生代价，测试都会响，逼着作者同步改模块说明。
2. **陪跑缓存失效**：``_dummy_record`` 固化首建时的 PBKDF2 迭代数；密码策略
   设置变更（``dao/settings.set`` 的 ``password_`` 前缀键）必须作废缓存，
   否则强度档位调整后陪跑代价与真实校验失衡。非密码键不得误伤。

全程离线：PBKDF2 迭代数 monkeypatch 成小值，耗时由路径结构而非 26 万次迭代决定。
"""

from __future__ import annotations

import time

import pytest

# iims_server.auth 依赖 itsdangerous（server extra）：没有 server extra 的环境整模块跳过。
pytest.importorskip("itsdangerous")

from iims_server import auth as server_auth  # noqa: E402
from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.dao import settings as settings_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402

#: 调低后的 PBKDF2 迭代数：单次派生毫秒级，让耗时断言只反映路径结构（不 flaky）。
_CHEAP_ITERATIONS = 2000

#: 容差：合法路径间的真实差异在个位数毫秒；任何一条路径多出一次**生产档位**的
#: 派生（≥100ms）都会越界。粗粒度是刻意的——结构性差异由计数断言负责。
_TOLERANCE_SECONDS = 0.1


@pytest.fixture(autouse=True)
def _cheap_pbkdf2_and_clean_decoy(monkeypatch):
    """迭代数调到小值；陪跑缓存的起点与终点都收干净，避免跨用例串味。"""
    monkeypatch.setattr(core_auth, "ITERATIONS", _CHEAP_ITERATIONS)
    server_auth.reset_decoy_record_cache()
    yield
    # 别把按小迭代数建的假记录留给后面的用例（正确性不受影响，只是保持洁净）。
    server_auth.reset_decoy_record_cache()


def _make_user(conn, username="alice", password="Secret123456", **kwargs):
    return users_dao.create(
        conn,
        username=username,
        password_record=server_auth.make_password_record(password, min_length=10),
        **kwargs,
    )


class _CountingVerify:
    """给 core 的密码校验包一层计数器：路径的派生代价结构变得可观测。"""

    def __init__(self):
        self.calls = 0
        # 替换发生**之前**抓真身：不然 __call__ 里按模块属性再取就会取到自己，无限递归。
        self._real = core_auth.verify_password_record

    def __call__(self, password, record):
        self.calls += 1
        return self._real(password, record)


# ---------- 等时护栏（authenticate_password 的四条路径） ----------


def test_unknown_user_and_wrong_password_burn_exactly_one_derivation(
    server_conn, monkeypatch
):
    """文案一致的两条路径必须同代价：各恰好一次派生，耗时差在容差内。"""
    _make_user(server_conn)
    counting = _CountingVerify()
    monkeypatch.setattr(core_auth, "verify_password_record", counting)

    t0 = time.perf_counter()
    with pytest.raises(server_auth.InvalidCredentials):
        server_auth.authenticate_password(server_conn, "nobody", "whatever123")
    t_unknown = time.perf_counter() - t0
    assert counting.calls == 1  # 用户不存在：陪跑恰好一次

    t0 = time.perf_counter()
    with pytest.raises(server_auth.InvalidCredentials):
        server_auth.authenticate_password(server_conn, "alice", "whatever123")
    t_wrong = time.perf_counter() - t0
    assert counting.calls == 2  # 密码错误：真实校验恰好一次

    assert abs(t_unknown - t_wrong) <= _TOLERANCE_SECONDS


def test_disabled_and_locked_paths_return_before_pbkdf2(server_conn, monkeypatch):
    """停用/锁定路径先于 PBKDF2 返回：零派生，耗时与陪跑路径差在容差内。

    这是 auth 模块「已知取舍（时间侧信道）」的护栏：这两条路径的文案本来就
    不同，提前返回不多泄露；谁给它们加了派生或别的重活，这里的计数与耗时
    断言就会响。
    """
    user = _make_user(server_conn)
    counting = _CountingVerify()
    monkeypatch.setattr(core_auth, "verify_password_record", counting)

    t0 = time.perf_counter()
    with pytest.raises(server_auth.InvalidCredentials):
        server_auth.authenticate_password(server_conn, "nobody", "whatever123")
    t_unknown = time.perf_counter() - t0
    counting.calls = 0  # 只测停用/锁定路径的增量

    # 停用：早于派生直接拒绝
    users_dao.set_enabled(server_conn, user.id, False)
    t0 = time.perf_counter()
    with pytest.raises(server_auth.AccountDisabled):
        server_auth.authenticate_password(server_conn, "alice", "Secret123456")
    t_disabled = time.perf_counter() - t0
    assert counting.calls == 0

    # 锁定：密码连续失败达阈值（直接记失败次数，不再烧派生）
    users_dao.set_enabled(server_conn, user.id, True)
    for _ in range(settings_dao.get_int(server_conn, "login_max_failures")):
        users_dao.register_failure(
            server_conn,
            user.id,
            threshold=settings_dao.get_int(server_conn, "login_max_failures"),
            lock_minutes=settings_dao.get_int(server_conn, "login_lock_minutes"),
        )
    counting.calls = 0
    t0 = time.perf_counter()
    with pytest.raises(server_auth.AccountLocked):
        server_auth.authenticate_password(server_conn, "alice", "Secret123456")
    t_locked = time.perf_counter() - t0
    assert counting.calls == 0

    assert abs(t_disabled - t_unknown) <= _TOLERANCE_SECONDS
    assert abs(t_locked - t_unknown) <= _TOLERANCE_SECONDS


# ---------- 陪跑缓存失效（密码策略设置变更入口） ----------


def test_dummy_record_rebuilt_after_password_policy_change(server_conn, monkeypatch):
    """改密码策略设置后，假记录按当时的 ITERATIONS 现值重建（陪跑代价跟住真实校验）。"""
    monkeypatch.setattr(core_auth, "ITERATIONS", 1111)
    assert server_auth._dummy_record()["iterations"] == 1111

    monkeypatch.setattr(core_auth, "ITERATIONS", 2222)  # 模拟强度档位上调
    settings_dao.set(server_conn, "password_min_length", "12")  # 密码策略变更入口
    assert server_auth._dummy_record()["iterations"] == 2222


def test_non_password_setting_keeps_decoy_cache(server_conn, monkeypatch):
    """非密码键的设置变更不得误伤陪跑缓存（失效范围收窄在 password_ 前缀）。"""
    monkeypatch.setattr(core_auth, "ITERATIONS", 1111)
    assert server_auth._dummy_record()["iterations"] == 1111

    monkeypatch.setattr(core_auth, "ITERATIONS", 2222)
    settings_dao.set(server_conn, "timezone", "UTC")
    assert server_auth._dummy_record()["iterations"] == 1111  # 没重建
