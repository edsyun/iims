# tests/test_server_coreenv.py
"""Task 2：`core` 路径全局一次性装配（服务端指向 ``IIMS_DATA_DIR``）。

这些用例钉住的是"进程装配期绑定一次"这件事本身：

- 六处路径持有者全部落在 ``IIMS_DATA_DIR`` 下——``db_config.DATA_DIR`` /
  ``report.REPORTS_DIR`` 是 import 期的**值拷贝**，最容易漏；
- 绑定后 ``projects.project_reports_dir()`` 不再指向 ``~/Documents/巡检报告``
  （不绑定时它真的会红，这就是必须绑定的原因）；
- ``create_app`` 装配后就已绑定，重复绑定幂等；
- 端到端建一个项目，落盘只出现在数据目录下，假 HOME 下不出现「巡检报告」目录。

``iims_server.coreenv`` 本身不依赖 Qt / fastapi，但本模块的用例 3/4 会构造应用，
所以整个模块按 docs/dev/testing.md §7 在缺 fastapi 的环境（桌面端 .venv）里整片 skip。
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastapi")


def test_bind_core_paths_points_every_holder_under_data_dir(monkeypatch, tmp_path):
    """六个路径持有者全部落在 IIMS_DATA_DIR 下，且 ACTIVE_PROJECT 保持 None。"""
    from iims.core import config, db_config, report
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
    # 「当前项目」设成哨兵：绑定只碰路径，绝不能顺手把项目作用域改掉（否则就是串项目）
    monkeypatch.setattr(config, "ACTIVE_PROJECT", "哨兵项目")

    bind_core_paths()

    data = paths.data_dir()
    assert config.DATA_DIR == data
    assert config.REPORTS_DIR == paths.reports_dir()
    assert config.TARGETS_PATH == data / "targets.json"
    assert config.SHARE_PATH == data / "share.json"
    assert db_config.DATA_DIR == data
    assert report.REPORTS_DIR == paths.reports_dir()
    assert config.ACTIVE_PROJECT == "哨兵项目"

    # 未设项目时也必须保持 None（服务端不靠"当前项目"取路径）
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    bind_core_paths()
    assert config.ACTIVE_PROJECT is None


def test_bind_core_paths_never_touches_home_reports_dir(monkeypatch, tmp_path):
    """核心回归：绑定后 project_reports_dir() 必须在 IIMS_DATA_DIR/reports 下，
    绝不能是 ~/Documents/巡检报告（不绑定时它就是那个，所以这条真的会红）。"""
    from iims.core import config
    from iims.core import projects as core_projects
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
    from iims.core import config, db_config, report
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


def test_creating_a_project_writes_only_under_data_dir(monkeypatch, tmp_path):
    """端到端：建一个项目后，projects.json / projects/<slug>/ 都在数据目录下，
    且测试用的假 HOME 下不出现「巡检报告」目录。

    刻意**不用 server_app 夹具**、在用例内先布"桌面端诱饵路径"再构造应用：
    夹具在用例体之前就跑完了 create_app，而绑定一旦被改坏，建项目就会直接写到
    真实用户目录——测试本身绝不能有这个机会（AGENTS.md §2 第 3 条）。
    """
    from iims.core import config, db_config, report
    from iims.core import projects as core_projects
    from iims.core import secrets as core_secrets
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
    # 绑定失效的证据：桌面端的诱饵目录与假 HOME 下都不该有东西落下来
    assert not decoy_data.exists(), "绑定未生效：仍写到了桌面端数据目录"
    assert not (fake_home / "Documents" / "巡检报告").exists()
    assert not any("巡检报告" in path.name for path in fake_home.rglob("*"))
