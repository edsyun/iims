# tests/test_server_audit_labels.py
"""审计动作标签的不变量：``ACTION_LABELS`` 与真实调用点**不许漂移**。

中文名与领域枚举放在一起（照 ``rbac.ROLE_LABELS`` 的先例），但"放在一起"不等于自动同步，
所以这里扫**全部** ``audit_dao.record(...)`` 调用点，两个方向都钉住：

1. 每个调用点的 ``action`` 必须是**字面量**且在 ``ACTION_LABELS`` 里；
2. ``ACTION_LABELS`` 里不能有孤儿（删掉一个审计动作后会留下过期标签）。

为什么用 ``ast`` 而不是正则：正则要么漏（调用跨多行、关键字参数顺序不同），要么误判
（注释、docstring、以及测试自己造的 ``action="first_action"`` 这类文本）。非字面量也
**不许静默跳过**——那正好会把这次要防的漂移藏在一个 f-string 后面。
"""

from __future__ import annotations

import ast
from pathlib import Path

from iims_server.dao import audit as audit_dao

#: 扫描范围：服务端全部源码。测试文件自己的调用点不算——那些是刻意造的未知动作。
_SERVER_ROOT = Path(__file__).resolve().parent.parent / "iims_server"


def _record_actions() -> list[tuple[str, str]]:
    """扫出所有 ``audit_dao.record(..., action=...)``；返回 ``[(来源, action), ...]``。"""
    found: list[tuple[str, str]] = []
    for path in sorted(_SERVER_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            # M2 起审批执行要求"状态 + 变更 + 审计"同事务，新增了
            # `audit_dao.record_in_tx`；两条入口的动作都必须登记标签。
            if not (
                isinstance(func, ast.Attribute)
                and func.attr in ("record", "record_in_tx")
                and isinstance(func.value, ast.Name)
                and func.value.id == "audit_dao"
            ):
                continue
            action = next((kw.value for kw in node.keywords if kw.arg == "action"), None)
            where = f"{path.relative_to(_SERVER_ROOT)}:{node.lineno}"
            assert action is not None, f"{where} 的 audit_dao.record* 没有 action="
            assert isinstance(action, ast.Constant) and isinstance(action.value, str), (
                f"{where} 的 action 必须是字面量字符串："
                "写成变量/f-string 会让标签检查漏掉它（这不是风格问题，是守卫的盲区）"
            )
            found.append((where, action.value))
    return found


def test_every_audit_action_has_a_label():
    """每个真实调用点的动作都要有中文标签，审计页才不会漏出英文码。"""
    found = _record_actions()
    # 扫不到任何调用点说明扫描方式失效（例如别名改了）——这时必须**响亮地失败**，
    # 否则下面两条断言会在空集合上"通过"，守卫形同虚设。
    assert found, "没扫到任何 audit_dao.record 调用点：调用别名被改了吗？"
    missing = sorted({action for _, action in found} - set(audit_dao.ACTION_LABELS))
    assert not missing, f"这些审计动作没有中文标签：{missing}（在 audit.ACTION_LABELS 里补一行）"


def test_action_labels_have_no_orphans():
    """反向：标签表里不能有没人用的键（审计动作被删后要一起清掉标签）。"""
    used = {action for _, action in _record_actions()}
    orphans = sorted(set(audit_dao.ACTION_LABELS) - used)
    assert not orphans, f"ACTION_LABELS 里有没人用的标签：{orphans}（审计动作被删了？）"


def test_action_label_falls_back_to_code():
    """未知码原样返回：将来新增审计调用不会把页面打崩（页面只做展示，不做白名单）。"""
    assert audit_dao.action_label("grant_project") == "授予项目角色"
    assert audit_dao.action_label("brand_new_action") == "brand_new_action"
