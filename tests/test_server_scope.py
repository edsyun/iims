# tests/test_server_scope.py
"""Scope：可见范围语义 + 「不受限 scope」的构造面必须被限制住。

两层守卫都配套"自检"用例（守卫本身必须可被证伪）：

1. ``internal_scope()`` 是后台专用哨兵 → 只许 executor / scheduler（S3/S4）引用；
2. ``Scope`` 的**不受限构造**（``project_ids=None`` / ``is_all=True`` / ``is_internal=True``）
   只许出现在本模块——否则路由层可以直接写 ``Scope(project_ids=None)`` 绕过哨兵。
   这道扫描只拦"诚实的手滑"，不是安全沙箱（真要用 ``dataclasses.replace`` 绕总能绕）；
   主防线仍是防线 1 的"scope 不可省"与代码评审。
"""

from __future__ import annotations

import re
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from iims_server.dao import scope as scope_module

SERVER_ROOT = Path(__file__).resolve().parents[1] / "iims_server"

#: INTERNAL 哨兵的允许引用面。
INTERNAL_ALLOWED = frozenset(
    {
        "iims_server/executor.py",
        "iims_server/scheduler.py",
        # 通知（S4 第三篇）：由执行器在轮次收尾后调用，按轮次自己的项目读配置/结果，
        # 没有"当前用户"可言 —— 与执行器/调度器同属后台路径。
        "iims_server/notify.py",
        "iims_server/dao/scope.py",
        # 主机上报通道鉴权依赖（Task 8）：引用 internal_scope() 作文档说明，实际使用 for_projects()。
        "iims_server/web/deps.py",
        # 告警检测引擎（v1.1 主动告警）：巡检后由 executor 调用，按项目检查主机指标是否超阈值，
        # 与执行器同属后台路径，无"当前用户"上下文。
        "iims_server/alert_engine.py",
        # 邮件通知（v1.1 主动告警）：由执行器/告警引擎调用发送邮件，与 notify.py 同属后台通知路径。
        "iims_server/email_notify.py",
        # 时序数据采集（v1.1 B3）：巡检 worker 内写入时序指标，后台路径，无"当前用户"上下文。
        "iims_server/timeseries.py",
        # 数据保留清理（v1.1 B4）：scheduler 每日触发的后台清理，无"当前用户"上下文。
        "iims_server/retention.py",
        # 项目级双通道通知公共层（2026-11-13 运维待办增量）：executor 挂钩路径调用，
        # 读项目 webhook/SMTP 配置，无"当前用户"上下文。
        "iims_server/project_notify.py",
        # 接口调用分析跑批（迁移 0032）：scheduler 每天 03:10 的 cron 调用，无"当前用户"
        # 上下文；手动补算走路由层的请求 scope（collect_and_store 收 scope 参数），
        # 只有 run_daily（调度入口）自取 internal_scope。
        "iims_server/api_call_stats.py",
        # 数据同步对账跑批（迁移 0033）：scheduler 60s tick 到点调用，无"当前用户"上下文；
        # 手动对账走路由层的请求 scope（check_pair / run_pair_manual 收 scope 参数），
        # 只有 run_due_sync_checks（调度入口）自取 internal_scope。
        "iims_server/sync_check.py",
        # AI 解读编排层（2026-11-19 规划稿 S1）：generate_run_summary 由 executor worker
        # 在轮次收尾调用（无"当前用户"上下文，后台路径）——自取 internal_scope 写缓存行；
        # S2 的 interpret_alert / interpret_todo 收路由层请求 scope，不碰哨兵。
        "iims_server/ai_advisor.py",
    }
)

#: 直接构造"不受限 Scope"的允许引用面：只有定义哨兵的模块本身。
SCOPE_CONSTRUCTION_ALLOWED = frozenset({"iims_server/dao/scope.py"})

#: INTERNAL 哨兵文本的识别规则——**只此一处**，自检用例与全仓扫描共用同一个已编译
#: 对象（就地复制一份会让"自检"变成自说自话：改了生产规则它照样通过）。
_INTERNAL_RE = re.compile(r"\binternal_scope\s*\(")

#: 不受限构造的识别：先找 ``Scope(`` 调用，再看参数里有没有"放开限制"的写法。
_SCOPE_CALL_RE = re.compile(r"\bScope\s*\(")
_UNRESTRICTED_ARG_RE = re.compile(
    r"\b(?:project_ids\s*=\s*None|is_all\s*=\s*True|is_internal\s*=\s*True)\b"
)


def test_for_projects_allows_only_listed():
    scope = scope_module.for_projects(["p-0001", "p-0002"])
    assert scope.allows("p-0001") is True
    assert scope.allows("p-0003") is False
    assert scope.is_unrestricted is False


def test_for_projects_with_empty_set_allows_nothing():
    """没有任何授权的用户：不是"看到全部"，而是"什么都看不到"。"""
    scope = scope_module.for_projects([])
    assert scope.allows("p-0001") is False


@pytest.mark.parametrize("bare", ["p-0001", b"p-0001"])
def test_for_projects_rejects_string_like_input(bare):
    """``frozenset("p-0001")`` 会静默拆成字符集，症状是"这个用户莫名什么都看不到"。

    失败方向是安全的（fail-closed），但静默的错误比响亮的 ``TypeError`` 昂贵得多。
    """
    with pytest.raises(TypeError) as err:
        scope_module.for_projects(bare)
    assert "for_projects" in str(err.value)


def test_all_scope_allows_everything():
    scope = scope_module.all_scope()
    assert scope.allows("anything") is True
    assert scope.is_unrestricted is True and scope.is_all is True


def test_internal_scope_allows_everything_but_is_flagged():
    scope = scope_module.internal_scope()
    assert scope.allows("anything") is True
    assert scope.is_internal is True and scope.is_all is False


def test_visible_ids_distinguishes_unrestricted_from_empty():
    """不受限是 ``None``，不是空集合——这两者含义相反，混了就是越权。"""
    assert scope_module.all_scope().visible_ids() is None
    assert scope_module.internal_scope().visible_ids() is None
    assert scope_module.for_projects([]).visible_ids() == frozenset()


def test_require_raises_permission_error():
    scope = scope_module.for_projects(["p-0001"])
    scope.require("p-0001")  # 不抛
    with pytest.raises(PermissionError):
        scope.require("p-9999")


def test_scope_is_frozen_and_hashable():
    scope = scope_module.for_projects(["p-0001"])
    with pytest.raises(FrozenInstanceError):
        scope.project_ids = frozenset()  # frozen dataclass
    assert {scope, scope_module.for_projects(["p-0001"])} == {scope}


def _relative(path: Path) -> str:
    return path.relative_to(SERVER_ROOT.parent).as_posix()


def _scan(root: Path, predicate) -> list[str]:
    """按仓库相对路径返回 root 下命中 predicate 的文件（排序后）。"""
    return [
        _relative(path)
        for path in sorted(root.rglob("*.py"))
        if predicate(path.read_text(encoding="utf-8"))
    ]


def _scope_call_args(source: str) -> list[str]:
    """取出源码里每个 ``Scope(...)`` 调用的参数文本（按括号配对切到配对的右括号）。

    不做词法分析：字符串/注释里的 ``Scope(`` 也会被当成调用（刻意如此——宁可误报，
    不要漏报）；但括号配对保证多行参数不会被截断。
    """
    args: list[str] = []
    for match in _SCOPE_CALL_RE.finditer(source):
        depth = 1
        index = match.end()
        while index < len(source) and depth:
            char = source[index]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            index += 1
        args.append(source[match.end() : index - 1])
    return args


def _constructs_unrestricted_scope(source: str) -> bool:
    """源码里是否直接构造了不受限 Scope（位置参数 ``None`` 也算）。"""
    for args in _scope_call_args(source):
        if _UNRESTRICTED_ARG_RE.search(args):
            return True
        if re.match(r"\s*None\s*(?:,|$)", args):
            return True
    return False


def test_scan_helper_detects_reference():
    """自检扫描规则本身有效：全仓扫描用的就是生产规则对象，不是就地复制的一份。"""
    assert _INTERNAL_RE.search("x = internal_scope()\n")
    assert not _INTERNAL_RE.search("x = internal_scope\n# INTERNAL 哨兵\n")


def test_internal_scope_only_referenced_by_allowed_files():
    """防线 2：INTERNAL 哨兵只许后台执行器/调度器（S3/S4）使用，路由层不许碰。

    scope.py 自己在 allowed 里（它定义了这个函数，``def internal_scope(`` 也会命中最左匹配）。
    """
    assert list(SERVER_ROOT.rglob("*.py")), "iims_server/ 没有 .py：这个扫描会变成空跑"
    offenders = [
        rel for rel in _scan(SERVER_ROOT, _INTERNAL_RE.search) if rel not in INTERNAL_ALLOWED
    ]
    assert offenders == []


@pytest.mark.parametrize(
    "source",
    [
        "scope = Scope(project_ids=None)",
        "scope = Scope(None)",
        "scope = scope_module.Scope(project_ids=None, is_all=True)",
        "scope = Scope(project_ids=frozenset(), is_all=True)",
        "scope = Scope(project_ids=ids, is_internal=True)",
        "scope = Scope(\n    project_ids=None,\n    is_internal=True,\n)",
    ],
)
def test_unrestricted_construction_scan_detects_bypass(source):
    """自检：这些写法都是绕过哨兵的路径，一个都不能漏。"""
    assert _constructs_unrestricted_scope(source), f"扫描规则漏掉了：{source!r}"


@pytest.mark.parametrize(
    "source",
    [
        "scope = all_scope()",
        "scope = internal_scope()",
        "scope = for_projects(['p-0001'])",
        "scope = for_projects([])",
        "scope = Scope(project_ids=frozenset({'p-0001'}))",
        "scope = Scope(frozenset(), is_all=False)",
        "def f(scope: Scope) -> None: ...",
        "assert isinstance(scope, Scope)",
    ],
)
def test_unrestricted_construction_scan_ignores_legitimate_code(source):
    """反向自检：工厂函数与"显式受限"的构造不能被误判。"""
    assert not _constructs_unrestricted_scope(source), f"扫描规则误报了：{source!r}"


def test_scope_construction_confined_to_scope_module():
    """防线 2 的补角：不受限 Scope 只能由 scope.py 的哨兵工厂产出。

    只查"不受限"这一类：``Scope(project_ids=frozenset({...}))`` 虽然也不该出现在路由层
    （应当走 ``for_projects()``），但它失败方向是安全的，且将来 CLI/迁移脚本可能合理使用；
    这道守卫只钉死真正会越权的那一类。
    """
    assert list(SERVER_ROOT.rglob("*.py")), "iims_server/ 没有 .py：这个扫描会变成空跑"
    offenders = [
        rel
        for rel in _scan(SERVER_ROOT, _constructs_unrestricted_scope)
        if rel not in SCOPE_CONSTRUCTION_ALLOWED
    ]
    assert offenders == []


def test_unrestricted_scope_requires_a_sentinel_flag():
    """运行期不变量：不受限的 Scope 必须带 provenance 标志（= 只能来自两个工厂）。

    为什么用运行期检查而不是只靠源码扫描：下面第二种写法（``dataclasses.replace``）以及
    ``Scope(**{"project_ids": None})``、``functools.partial(...)``、"变量恰好是 None"
    都躲得过扫描——评审实测过。提权路径必须在**运行时**就断掉。
    """
    import dataclasses

    with pytest.raises(ValueError):
        scope_module.Scope(project_ids=None)  # 裸的不受限：既不是超管也不是后台
    with pytest.raises(ValueError):
        # 真正的提权写法：把"只允许 p-0001"的普通 scope 改成不受限
        dataclasses.replace(scope_module.for_projects(["p-0001"]), project_ids=None)

    # 两个工厂（带标志）是合法路径；flags 与 project_ids 因此不会各说各话
    assert scope_module.all_scope().is_unrestricted is True
    assert scope_module.internal_scope().is_unrestricted is True
    # 受限构造仍然允许（失败方向是"什么都看不到"，不当安全边界用）
    assert scope_module.Scope(project_ids=frozenset({"p-0001"})).allows("p-0001") is True
