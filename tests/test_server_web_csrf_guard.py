# tests/test_server_web_csrf_guard.py
"""写路由 CSRF 全覆盖守卫（AGENTS.md §3「服务端三件容易踩错的事」第 3 条的机器化）。

全仓写路由默认必须调 ``check_csrf``；白名单只有两组，各有限定依据：

1. ``routes_agent.py``（``/api/agent/*``）：全仓**唯一**不调 ``check_csrf`` 的写路由
   ——它没有 cookie 会话（心跳令牌认证），**绝不**回退到 cookie。
2. ``routes_auth.py`` 的 ``login_submit``（``POST /login``）：预认证态**没有会话可骑**，
   改用手动双提交校验（``verify_csrf_token`` + ``csrf_matches``）。

第三种合法形态（不算白名单，但同样算"校验了 CSRF"）：``deps.check_stepup_csrf``。
组合鉴别（M1）的受限登录态**没有会话**，CSRF token 绑在 ``mfa_challenge`` 行上，
``check_csrf`` 读 ``request.state.session`` 会直接 AttributeError。它做的是同一件事
（常量时间比对 + 失败 400），只是凭据来源不同，所以计入合法形态而不是放进白名单——
放进白名单等于让那些路由可以完全不校验。

本测试用 ast 遍历 ``iims_server/web/routes_*.py`` 静态断言：新路由漏调 ``check_csrf``
即红——不靠人眼。扫描到零文件 / 零写 handler 要响亮失败（防 glob 扫了个空集合，
与 ``test_every_scoped_dao_function_puts_scope_first_without_default`` 同款防线）。
"""

from __future__ import annotations

import ast
import pathlib

import pytest

pytest.importorskip("fastapi")

ROUTES_DIR = pathlib.Path(__file__).resolve().parent.parent / "iims_server" / "web"

#: 白名单：文件名 → 允许无 check_csrf 的 handler 函数名集合（写依据，别只写名字）。
WHITELIST: dict[str, set[str]] = {
    # /api/agent/*：令牌认证、无 cookie 会话，绝不回退 cookie（AGENTS.md §3 第 3 条）
    "routes_agent.py": {"heartbeat", "metrics"},
    # POST /login：预认证态无会话可骑，手动 cookie+token 双提交（routes_auth 内联校验）
    "routes_auth.py": {"login_submit"},
}

#: CSRF 校验的三种合法形态：
#: - ``check_csrf``：会话内 CSRF（绝大多数写路由）
#: - ``verify_csrf_token``：``/login`` 的预认证双提交
#: - ``check_stepup_csrf``：受限登录态（无会话，token 绑在挑战行上）
CSRF_NAMES = {"check_csrf", "verify_csrf_token", "check_stepup_csrf"}

#: 非空护栏下界（低于实际规模即说明扫描坏了，与空集合失败同性质）
MIN_ROUTE_FILES = 15
MIN_WRITE_HANDLERS = 50


def _collect_write_handlers(tree: ast.Module) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, str]]:
    """收集 ``@router.post/put/delete`` 装饰的 handler 及其方法名。"""
    handlers: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, str]] = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr in ("post", "put", "delete")
            ):
                handlers.append((node, dec.func.attr))
    return handlers


def _uses_csrf(func) -> bool:
    """函数体内（不含装饰器）是否出现任一 CSRF 校验形态。"""
    for node in ast.walk(func):
        if isinstance(node, ast.Name) and node.id in CSRF_NAMES:
            return True
        if isinstance(node, ast.Attribute) and node.attr in CSRF_NAMES:
            return True
    return False


def test_every_write_route_checks_csrf():
    """凡 POST/PUT/DELETE handler，函数体内必须出现 check_csrf（白名单除外）。"""
    files = sorted(ROUTES_DIR.glob("routes_*.py"))
    assert len(files) >= MIN_ROUTE_FILES, (
        f"只扫到 {len(files)} 个路由文件（下界 {MIN_ROUTE_FILES}）——glob 扫了个空集合或结构变了"
    )

    violations: list[str] = []
    total = 0
    for path in files:
        tree = ast.parse(path.read_text())
        for func, method in _collect_write_handlers(tree):
            total += 1
            if func.name in WHITELIST.get(path.name, set()):
                continue
            if not _uses_csrf(func):
                violations.append(f"{path.name}:{func.lineno} {method.upper()} {func.name}()")

    assert total >= MIN_WRITE_HANDLERS, (
        f"只识别到 {total} 个写 handler（下界 {MIN_WRITE_HANDLERS}）——"
        "装饰器形态变了导致漏识别，先修扫描再放宽"
    )
    assert not violations, (
        "以下写路由函数体内没有 check_csrf（白名单见模块 docstring）：\n  "
        + "\n  ".join(violations)
    )


def test_whitelist_entries_still_exist():
    """白名单条目必须真实存在：handler 改名 / 删除后，白名单要跟着收窄，不许留死条目。"""
    known: dict[str, set[str]] = {}
    for path in sorted(ROUTES_DIR.glob("routes_*.py")):
        tree = ast.parse(path.read_text())
        for func, method in _collect_write_handlers(tree):
            known.setdefault(path.name, set()).add(func.name)
    for file_name, names in WHITELIST.items():
        assert file_name in known, f"白名单文件 {file_name} 不存在或没有写 handler"
        missing = names - known[file_name]
        assert not missing, f"白名单条目已失效（handler 改名或删除了），请同步收窄白名单：{missing}"
