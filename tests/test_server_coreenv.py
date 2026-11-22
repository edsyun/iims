# tests/test_server_coreenv.py
"""Task 2：`core` 路径全局一次性装配（服务端指向 ``IIMS_DATA_DIR``）。

这些用例钉住的是"进程装配期绑定一次"这件事本身：

- 六处路径持有者全部落在 ``IIMS_DATA_DIR`` 下——``db_config.DATA_DIR`` /
  ``report.REPORTS_DIR`` 是 import 期的**值拷贝**，最容易漏；
- 绑定后 ``projects.project_reports_dir()`` 不再指向 ``~/Documents/巡检报告``
  （不绑定时它真的会红，这就是必须绑定的原因）；
- ``config.ACTIVE_PROJECT`` 被**强制清空**为 ``None``（调用方设过的陈旧 slug 必须清掉，
  否则 ``scoped_root()`` 系列函数会静默串项目）；
- ``create_app`` 装配后就已绑定，重复绑定幂等；
- 端到端建一个项目，落盘只出现在数据目录下，假 HOME 下不出现「巡检报告」目录；
- 装配期调用**有守卫**：AST 扫 ``iims_server/**/*.py``，唯一的 ``bind_core_paths()``
  调用点必须是 ``web/app.py`` 的 ``create_app``（将来有人在路由/DAO 里调用会红）。

``iims_server.coreenv`` 本身不依赖 Qt / fastapi，但本模块的多数用例会构造应用，
所以整个模块按 docs/dev/testing.md §7 在缺 fastapi 的环境（桌面端 .venv）里整片 skip。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import iims_server

pytest.importorskip("fastapi")


def test_bind_core_paths_points_every_holder_under_data_dir(monkeypatch, tmp_path):
    """六个路径持有者全部落在 IIMS_DATA_DIR 下，且 ACTIVE_PROJECT 被强制清空。"""
    from iims_server.core import config, db_config, report
    from iims_server import paths
    from iims_server.coreenv import bind_core_paths

    # 先全部改成「桌面端」的值：断言若只是因为"本来就是对的"就会在这里被证伪
    desktop_data = tmp_path / "desktop-data"
    desktop_reports = tmp_path / "desktop-reports"
    monkeypatch.setattr(config, "DATA_DIR", desktop_data)
    monkeypatch.setattr(config, "REPORTS_DIR", desktop_reports)
    monkeypatch.setattr(config, "TARGETS_PATH", desktop_data / "targets.json")
    monkeypatch.setattr(config, "SHARE_PATH", desktop_data / "share.json")
    monkeypatch.setattr(db_config, "DATA_DIR", desktop_data)
    monkeypatch.setattr(report, "REPORTS_DIR", desktop_reports)
    # 「当前项目」设成哨兵：绑定必须把它清空。服务端没有"当前项目"，留着调用方设过的
    # slug 会让 config.scoped_root() / db_config._instances_path() 静默串项目。
    monkeypatch.setattr(config, "ACTIVE_PROJECT", "陈旧哨兵项目")

    bind_core_paths()

    data = paths.data_dir()
    assert config.DATA_DIR == data
    assert config.REPORTS_DIR == paths.reports_dir()
    assert config.TARGETS_PATH == data / "targets.json"
    assert config.SHARE_PATH == data / "share.json"
    assert db_config.DATA_DIR == data
    assert report.REPORTS_DIR == paths.reports_dir()
    assert config.ACTIVE_PROJECT is None, (
        "bind_core_paths() 必须清空调用方留下的项目作用域，"
        f"否则 scoped_root() 会在它之上再叠一层（当前={config.ACTIVE_PROJECT!r}）"
    )

    # 再次设脏再绑定：仍然清空（幂等，不依赖调用方先复位）
    monkeypatch.setattr(config, "ACTIVE_PROJECT", "又一个陈旧哨兵")
    bind_core_paths()
    assert config.ACTIVE_PROJECT is None


def test_bind_core_paths_never_touches_home_reports_dir(monkeypatch, tmp_path):
    """核心回归：绑定后 project_reports_dir() 必须在 IIMS_DATA_DIR/reports 下，
    绝不能是 ~/Documents/巡检报告（不绑定时它就是那个，所以这条真的会红）。"""
    from iims_server.core import config
    from iims_server.core import projects as core_projects
    from iims_server import paths
    from iims_server.coreenv import bind_core_paths

    desktop_default = Path.home() / "Documents" / "巡检报告"
    monkeypatch.setattr(config, "REPORTS_DIR", desktop_default)

    # 未绑定时确实指向家目录——这正是服务端必须在装配期绑定的原因
    assert core_projects.project_reports_dir("demo") == desktop_default / "demo"

    bind_core_paths()

    assert config.REPORTS_DIR == paths.reports_dir()
    assert paths.reports_dir().is_relative_to(paths.data_dir())
    assert core_projects.project_reports_dir("demo") == paths.reports_dir() / "demo"
    assert core_projects.project_reports_dir("demo") != desktop_default / "demo"


def test_create_app_binds_core_paths_and_is_idempotent(server_app, monkeypatch, tmp_path):
    """create_app 装配后已绑定；再调一次 bind_core_paths() 结果不变（幂等）。"""
    from iims_server.core import config, db_config, report
    from iims_server import paths
    from iims_server.coreenv import bind_core_paths

    data = paths.data_dir()
    assert config.DATA_DIR == data
    assert config.REPORTS_DIR == paths.reports_dir()
    assert config.TARGETS_PATH == data / "targets.json"
    assert config.SHARE_PATH == data / "share.json"
    assert db_config.DATA_DIR == data
    assert report.REPORTS_DIR == paths.reports_dir()

    # 中途被改脏后再连调两次：每次都拉回同一组值（幂等，且不依赖调用方先复位）
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "脏数据目录")
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "脏报告目录")
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path / "脏数据目录")
    monkeypatch.setattr(report, "REPORTS_DIR", tmp_path / "脏报告目录")
    bind_core_paths()
    bind_core_paths()
    assert config.DATA_DIR == data
    assert config.REPORTS_DIR == paths.reports_dir()
    assert config.TARGETS_PATH == data / "targets.json"
    assert config.SHARE_PATH == data / "share.json"
    assert db_config.DATA_DIR == data
    assert report.REPORTS_DIR == paths.reports_dir()

    # 装配期调用同样不依赖调用方先复位「当前项目」：陈旧 slug 一律清空
    monkeypatch.setattr(config, "ACTIVE_PROJECT", "陈旧哨兵项目")
    bind_core_paths()
    assert config.ACTIVE_PROJECT is None


def test_creating_a_project_writes_only_under_data_dir(monkeypatch, tmp_path):
    """端到端：建一个项目后，projects.json / projects/<slug>/ 都在数据目录下，
    且测试用的假 HOME 下不出现「巡检报告」目录。

    刻意**不用 server_app 夹具**、在用例内先布"桌面端诱饵路径"再构造应用：
    夹具在用例体之前就跑完了 create_app，而绑定一旦被改坏，建项目就会直接写到
    真实用户目录——测试本身绝不能有这个机会（AGENTS.md §2 第 3 条）。
    """
    from iims_server.core import config, db_config, report
    from iims_server.core import projects as core_projects
    from iims_server.core import secrets as core_secrets
    from iims_server import paths
    from iims_server.web.app import create_app

    decoy_data = tmp_path / "desktop-data"
    decoy_reports = tmp_path / "desktop-reports"
    monkeypatch.setattr(config, "DATA_DIR", decoy_data)
    monkeypatch.setattr(config, "REPORTS_DIR", decoy_reports)
    monkeypatch.setattr(config, "TARGETS_PATH", decoy_data / "targets.json")
    monkeypatch.setattr(config, "SHARE_PATH", decoy_data / "share.json")
    monkeypatch.setattr(db_config, "DATA_DIR", decoy_data)
    monkeypatch.setattr(report, "REPORTS_DIR", decoy_reports)
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))

    create_app(master_key=core_secrets.generate_key(), cookie_secure=False)
    project = core_projects.create_project("演示项目")

    data = paths.data_dir()
    assert (data / "projects.json").is_file()
    assert (data / "projects" / project.slug).is_dir()
    assert project.slug in (data / "projects.json").read_text(encoding="utf-8")
    assert core_projects.project_reports_dir(project.slug) == paths.reports_dir() / project.slug
    # `db_config.DATA_DIR` 是 import 期的值拷贝：端到端也要钉住它（此前只有直接值断言，
    # 把它改坏端到端仍绿——评审 Minor-2）。陈旧项目作用域也必须已被清空，
    # 否则 _instances_path() 会落到 <数据目录>/projects/<上一个项目的 slug>/ 下面。
    assert config.ACTIVE_PROJECT is None
    assert db_config.DATA_DIR == data
    assert db_config._instances_path().is_relative_to(data)
    # 绑定失效的证据：桌面端的诱饵目录与假 HOME 下都不该有东西落下来
    assert not decoy_data.exists(), "绑定未生效：仍写到了桌面端数据目录"
    assert not (fake_home / "Documents" / "巡检报告").exists()
    assert not any("巡检报告" in path.name for path in fake_home.rglob("*"))


# ---------- 装配期调用的守卫（"只能装配期调用"是约定，这里把它变成守卫） ----------
#
# `config.*` 是进程级全局，服务端单 worker 多用户：在请求（路由）或 DAO 里调用
# `bind_core_paths()` 会按当前请求/用户改进程全局，下一个请求看到上一个请求留下的
# 项目作用域 = 越权。docstring 里的约定拦不住将来的改动，AST 扫描可以。


class _BindCallVisitor(ast.NodeVisitor):
    """记录每个 ``bind_core_paths(...)`` 调用**最内层外围函数**的名字。"""

    _MODULE_LEVEL = "<module>"

    def __init__(self) -> None:
        self._function_stack: list[str] = []
        self.calls: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802 - ast API
        self._function_stack.append(node.name)
        self.generic_visit(node)
        self._function_stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802 - ast API
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        # 同时收 `bind_core_paths(...)` 与 `coreenv.bind_core_paths(...)` 两种形态：
        # 只认裸名会漏掉带模块前缀的那种写法。
        if name == "bind_core_paths":
            self.calls.append(self._function_stack[-1] if self._function_stack else self._MODULE_LEVEL)
        self.generic_visit(node)


def _bind_core_paths_callers(server_root: Path) -> dict[str, list[str]]:
    """扫 ``iims_server/**/*.py``：{相对路径: [外围函数名, ...]}。"""
    found: dict[str, list[str]] = {}
    for path in sorted(server_root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        visitor = _BindCallVisitor()
        visitor.visit(tree)
        if visitor.calls:
            found[path.relative_to(server_root).as_posix()] = visitor.calls
    return found


def test_bind_core_paths_only_called_from_create_app():
    """``bind_core_paths()`` 全仓只能有一个调用点：``web/app.py`` 的 ``create_app``。

    这是"只能装配期调用"的**守卫**（评审 Important-2）：约定写在 docstring 里拦不住
    将来有人在路由/DAO 里顺手调用它——那会在请求里改进程全局，多用户下串项目。
    """
    server_root = Path(iims_server.__file__).resolve().parent
    scanned = sorted(
        path.relative_to(server_root).as_posix() for path in server_root.rglob("*.py")
    )
    # 非空跑护栏：先证明扫描面本身有效。少了这条，一旦路径写错/扫不到文件，
    # 后面的相等断言虽然还会红，但报错会指向"调用点不对"而不是"扫描失效"。
    assert "web/app.py" in scanned, f"扫描面不含 web/app.py，扫描路径写错了？扫到 {len(scanned)} 个文件"
    assert len(scanned) > 1, f"扫描面只有 {scanned}，AST 守卫失效"

    callers = _bind_core_paths_callers(server_root)

    # 非空跑护栏：扫到空集合说明扫描器失效，必须响亮失败，而不是在空集上恒真。
    assert callers, "AST 守卫失效：一个 bind_core_paths(...) 调用都没扫到（应至少扫到 create_app）"
    assert callers == {"web/app.py": ["create_app"]}, (
        "bind_core_paths() 只允许在装配期（create_app）调用一次；"
        f"实际调用点：{callers}。在路由/DAO 里调用会在请求中改进程全局 = 串项目（越权）。"
    )

