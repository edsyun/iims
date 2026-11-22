"""授权 DAO + 防线 1 的元用例：项目作用域函数的 scope 必须第一位且无默认值。"""

from __future__ import annotations

import inspect

import pytest

from iims_server.core import auth
from iims_server.dao import memberships as grants
from iims_server.dao import users as users_dao


@pytest.fixture
def two_users(server_conn):
    def _make(name):
        return users_dao.create(
            server_conn, username=name, password_record=auth.make_password_record("Secret123456")
        )

    return _make("alice"), _make("bob")


def test_grant_then_list_for_user(server_conn, two_users):
    alice, _ = two_users
    grants.grant(server_conn, user_id=alice.id, project_id="p-0001", role_code="operator")
    grants.grant(server_conn, user_id=alice.id, project_id="p-0002", role_code="viewer")
    assert grants.visible_project_ids(server_conn, alice.id) == frozenset({"p-0001", "p-0002"})
    assert grants.roles_of(server_conn, alice.id) == {
        "p-0001": "operator",
        "p-0002": "viewer",
    }


def test_grant_is_upsert(server_conn, two_users):
    """同一用户同一项目再授一次 = 改授，不是插两行（PRIMARY KEY 兜底）。"""
    alice, _ = two_users
    grants.grant(server_conn, user_id=alice.id, project_id="p-0001", role_code="viewer")
    grants.grant(server_conn, user_id=alice.id, project_id="p-0001", role_code="project_admin")
    assert grants.role_of(server_conn, alice.id, "p-0001") == "project_admin"
    assert len(grants.list_for_user(server_conn, alice.id)) == 1


def test_grant_rejects_superadmin_and_unknown_roles(server_conn, two_users):
    alice, _ = two_users
    with pytest.raises(ValueError):
        grants.grant(server_conn, user_id=alice.id, project_id="p-0001", role_code="superadmin")
    with pytest.raises(ValueError):
        grants.grant(server_conn, user_id=alice.id, project_id="p-0001", role_code="boss")
    with pytest.raises(ValueError):
        grants.grant(server_conn, user_id=alice.id, project_id="", role_code="viewer")


def test_revoke_reports_hit(server_conn, two_users):
    alice, _ = two_users
    grants.grant(server_conn, user_id=alice.id, project_id="p-0001", role_code="viewer")
    assert grants.revoke(server_conn, alice.id, "p-0001") is True
    assert grants.revoke(server_conn, alice.id, "p-0001") is False
    assert grants.visible_project_ids(server_conn, alice.id) == frozenset()


def test_list_for_project_requires_scope_and_filters(server_conn, two_users):
    alice, bob = two_users
    grants.grant(server_conn, user_id=alice.id, project_id="p-0001", role_code="viewer")
    grants.grant(server_conn, user_id=bob.id, project_id="p-0002", role_code="viewer")

    from iims_server.dao.scope import all_scope, for_projects

    assert len(grants.list_for_project(all_scope(), server_conn, "p-0001")) == 1
    # scope 里没有 p-0002 → 直接拒绝（不是返回空列表）
    with pytest.raises(PermissionError):
        grants.list_for_project(for_projects(["p-0001"]), server_conn, "p-0002")


def test_roles_are_per_user_not_global(server_conn, two_users):
    alice, bob = two_users
    grants.grant(server_conn, user_id=alice.id, project_id="p-0001", role_code="project_admin")
    assert grants.role_of(server_conn, bob.id, "p-0001") is None
    assert grants.visible_project_ids(server_conn, bob.id) == frozenset()
    assert grants.list_for_user(server_conn, bob.id) == []
    assert grants.roles_of(server_conn, bob.id) == {}


def test_list_all_returns_every_grant(server_conn, two_users):
    alice, bob = two_users
    grants.grant(server_conn, user_id=alice.id, project_id="p-0001", role_code="viewer")
    grants.grant(server_conn, user_id=bob.id, project_id="p-0002", role_code="operator")
    assert {(m.user_id, m.project_id) for m in grants.list_all(server_conn)} == {
        (alice.id, "p-0001"),
        (bob.id, "p-0002"),
    }


# ---------- 防线 1 的元用例：签名本身被钉死 ----------


def test_scope_is_first_parameter_without_default():
    signature = inspect.signature(grants.list_for_project)
    first = next(iter(signature.parameters.values()))
    assert first.name == "scope"
    assert first.default is inspect.Parameter.empty


def test_every_scoped_dao_function_puts_scope_first_without_default():
    """遍历 ``iims_server/dao/`` 下**每个** DAO 模块：只要接了 scope，就必须第一位且无默认值。

    泛化自 S1 的"只遍历 ``memberships``"版本（S1 遗留待办 ②）：只守一个模块时，新写的
    DAO（Task 6 的 ``targets``、Task 7 的 ``instances``）全都在防线之外。``scope.py``
    跳过——它定义 ``Scope`` 本身，不是 DAO。

    **非空跑护栏**：下面两条断言保证"真的扫到了东西"。少了它们，模块枚举写错（例如
    ``iter_modules`` 拿到空列表、或所有函数都被 ``continue`` 掉）会表现成"全绿"。
    """
    import importlib
    import pkgutil

    from iims_server import dao as dao_pkg

    scanned: list[str] = []
    scoped: list[str] = []
    for info in sorted(pkgutil.iter_modules(dao_pkg.__path__), key=lambda i: i.name):
        if info.name == "scope":  # 定义 Scope，不是 DAO（它没有按项目取数的函数）
            continue
        module = importlib.import_module(f"{dao_pkg.__name__}.{info.name}")
        scanned.append(info.name)
        for name, func in vars(module).items():
            if not inspect.isfunction(func):
                continue
            # 只检查**定义在本模块**的函数：``from x import y`` 进来的函数由它自己的模块守，
            # 在这里重复检查只会把报错名字指到导入点上。
            if getattr(func, "__module__", "") != module.__name__:
                continue
            params = list(inspect.signature(func).parameters.values())
            if any(param.name == "scope" for param in params):
                scoped.append(f"{info.name}.{name}")
                assert params[0].name == "scope", f"{info.name}.{name} 的 scope 不在第一位"
                assert (
                    params[0].default is inspect.Parameter.empty
                ), f"{info.name}.{name} 给 scope 加了默认值"

    # 非空跑护栏：模块数与带 scope 的函数数都不能是"扫了个空集合"
    # Task 7 起必含集合含 `instances`，下限 4（Task 6 时点是 3：instances.py 还不存在，
    # 写进去是假红；本任务新增该模块后必须同步扩，否则它静默不在防线内——评审 F5.5）。
    assert len(scanned) >= 4, f"扫到的 DAO 模块太少（{len(scanned)} 个）：{scanned}"
    assert {"memberships", "projects", "targets", "instances"} <= set(
        scanned
    ), f"预期的 DAO 模块没被扫到（memberships/projects/targets/instances）：{scanned}"
    assert scoped, f"一个带 scope 的 DAO 函数都没扫到（模块：{scanned}）"


def test_scope_is_typed_and_now_is_optional_datetime():
    """类型注解也要在：``scope: Scope`` 与 ``now: datetime | None``。

    注解在运行期不参与把关，但它是**文档**：``grant(now=None)`` 是仓库里唯一一个
    计划稿没给 ``now`` 注解的地方，漏了就会退化成"什么都能传"。

    模块级 ``from __future__ import annotations`` 会把注解留成字符串，所以要用
    ``typing.get_type_hints`` 求值后再比——直接读 ``__annotations__`` 只会拿到 ``'Scope'``。
    """
    from datetime import datetime
    from typing import get_type_hints

    from iims_server.dao.scope import Scope

    grants_hints = get_type_hints(grants.grant)
    assert grants_hints["now"] == datetime | None
    assert get_type_hints(grants.list_for_project)["scope"] is Scope


def test_grant_upsert_preserves_original_created_at(server_conn, two_users):
    """改授只换角色，**不动 created_at**：那是"这条授权什么时候给的"，有审计意义。

    挡住将来有人往 upsert 里加 `created_at = excluded.created_at`（那会悄悄改掉授权时间）。
    """
    from datetime import datetime

    alice, _ = two_users
    first = datetime(2026, 9, 14, 10, 0, 0)
    grants.grant(server_conn, user_id=alice.id, project_id="p-0001", role_code="viewer", now=first)
    stamped = grants.list_for_user(server_conn, alice.id)[0].created_at

    later = datetime(2026, 9, 15, 10, 0, 0)
    grants.grant(server_conn, user_id=alice.id, project_id="p-0001", role_code="operator", now=later)
    assert grants.role_of(server_conn, alice.id, "p-0001") == "operator"
    assert grants.list_for_user(server_conn, alice.id)[0].created_at == stamped


def test_list_for_project_positive_path_with_limited_scope(server_conn, two_users):
    """成功路径此前只用 all_scope() 验过：受限 scope 命中时也必须真的返回数据。"""
    from iims_server.dao.scope import for_projects

    alice, bob = two_users
    grants.grant(server_conn, user_id=alice.id, project_id="p-0001", role_code="viewer")
    grants.grant(server_conn, user_id=bob.id, project_id="p-0001", role_code="operator")
    rows = grants.list_for_project(for_projects(["p-0001"]), server_conn, "p-0001")
    assert {(m.user_id, m.role_code) for m in rows} == {
        (alice.id, "viewer"),
        (bob.id, "operator"),
    }
