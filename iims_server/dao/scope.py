# iims_server/dao/scope.py
"""行级可见范围（Scope）：越权最容易发生的地方，所以在这里一次性定死。

规格 §5.2 的三条防线：

1. DAO 的"按项目取数"签名把 ``scope`` 放在**第一个位置参数且没有默认值**
   → 漏传即 ``TypeError``，而不是静默返回全部数据；
2. ``scope`` 只有两个来源，路由层**不许**自己拼 project_id 列表：
   用户请求（按 membership 解析，超管 → ``all_scope()``）与后台执行器（``internal_scope()``）；
3. 每个按项目取数的 DAO 都配"scope 不含该项目 → 拿不到数据"的用例。

防线 2 分两层落地，**别把 lint 当边界**：

- **运行期（真正的保护）**：``Scope.__post_init__`` 要求"不受限"必须带 provenance 标志，
  因此不受限 scope 只能由 ``all_scope()`` / ``internal_scope()`` 造出来——``dataclasses.replace``、
  ``Scope(**{...})``、"变量恰好是 None"这些写法都拦得住；
- **源码扫描（辅助 lint，拦诚实的手滑）**：``internal_scope()`` 只许 executor / scheduler 引用；
  不受限 ``Scope`` 只许在本模块构造。扫描**挡不住**上面那几种间接写法，所以它只是提醒，
  不是安全边界（见 ``tests/test_server_scope.py`` 的自检与说明）。
- **刻意允许**：受限 scope 可以在别处直接构造（``Scope(project_ids=frozenset({...}))``）——
  它失败方向是"什么都看不到"，且将来 CLI/迁移脚本可能需要；拦它只增加摩擦、不增加安全。

``project_ids is None`` 表示"不受限"：超管的 ALL 与后台的 INTERNAL 都是不受限，
但两者语义不同（前者是人的权限，后者是系统自身），所以要能区分开——
``is_internal`` 的**构造**引用面由 ``__post_init__`` 与扫描用例共同限制。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

__all__ = ["Scope", "all_scope", "internal_scope", "for_projects"]


@dataclass(frozen=True)
class Scope:
    """一次查询的可见项目范围。

    ``project_ids is None`` = 不受限；否则**只**允许集合内的项目。
    空集合是合法的、且含义是"什么都看不到"——这是刻意的：新用户没有授权时
    必须看到空列表，而不是意外看到全部。

    **不受限的 Scope 只能由 ``all_scope()`` / ``internal_scope()`` 构造**，这一点由
    ``__post_init__`` 在**运行期**强制（源码扫描只是辅助 lint，见 ``tests/test_server_scope.py``）。
    """

    project_ids: frozenset[str] | None
    is_all: bool = False
    is_internal: bool = False

    def __post_init__(self) -> None:
        # 运行期不变量，比源码扫描可靠：扫描拦不住 dataclasses.replace(scope, project_ids=None)、
        # Scope(**{"project_ids": None})、functools.partial(...) 以及"变量恰好是 None"这几种写法。
        # 更关键的是它把``不受限``与"有 provenance 标志"绑死，避免 is_all/is_internal 与
        # project_ids 各说各话。
        if self.project_ids is None and not (self.is_all or self.is_internal):
            raise ValueError(
                "不受限的 Scope（project_ids=None）必须由 all_scope() 或 internal_scope() 构造；"
                "普通用户请用 for_projects()（空集合表示什么都看不到）"
            )

    def allows(self, project_id: str) -> bool:
        if self.project_ids is None:
            return True
        return project_id in self.project_ids

    def require(self, project_id: str) -> None:
        """不允许时抛 ``PermissionError``；路由层统一转 404（不暴露"存在但无权"）。"""
        if not self.allows(project_id):
            raise PermissionError(f"无权访问项目：{project_id}")

    @property
    def is_unrestricted(self) -> bool:
        return self.project_ids is None

    def visible_ids(self) -> frozenset[str] | None:
        """显式可见的 id 集合；不受限时为 ``None``（**不是**空集合，别搞混）。"""
        return self.project_ids


def all_scope() -> Scope:
    """超管：不受限。"""
    return Scope(project_ids=None, is_all=True)


def internal_scope() -> Scope:
    """后台执行器/调度器：不受限，但**只允许** executor / scheduler 引用。"""
    return Scope(project_ids=None, is_internal=True)


def for_projects(project_ids: Iterable[str]) -> Scope:
    """普通用户：只允许列出的项目（空列表 = 什么都看不到）。

    ``project_ids`` 必须是 id 的**集合**而不是单个字符串：``frozenset("p-0001")``
    会静默拆成 ``{'p','-','0','1'}``，症状是"这个用户莫名什么都看不到"。失败方向虽然
    安全（fail-closed），但静默的错误比响亮的 ``TypeError`` 昂贵得多，所以这里显式拒绝。
    """
    if isinstance(project_ids, (str, bytes)):
        raise TypeError(
            f"for_projects() 需要项目 id 的可迭代集合，不能直接传字符串：{project_ids!r} "
            "会被拆成单个字符；请传 ['p-0001'] 这样的列表"
        )
    return Scope(project_ids=frozenset(project_ids))
