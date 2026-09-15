"""pytest 全局夹具：隔离会碰到真实用户目录的进程级全局。

目前有两处需要全局隔离：

1. `storage.SETTINGS_DIR`（「数据存储目录设置」的固定位置）。它默认指向平台默认应用
   目录（真实用户目录）；开发机上若恰好存在该文件，CLI / 启动流程的用例就会读到真实
   配置并改写真实路径。这里统一重定向到临时目录，使所有用例默认处于「未配置存储目录」状态。
2. 服务端路径环境变量（`IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH`，见 `iims_server/paths.py`）。
   它们默认指向 /var/lib/iims 与 /etc/iims；若不清掉，任何用例都可能意外写到这两个
   真实系统目录。服务端的路径函数按「调用时的现值」读环境变量，所以这里 setenv 就够，
   不需要去 patch 模块内部符号。
"""

import pytest

import iims.core.storage as storage


@pytest.fixture(autouse=True)
def _isolate_settings_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "SETTINGS_DIR", tmp_path / "settings")


@pytest.fixture(autouse=True)
def _isolate_server_paths(monkeypatch, tmp_path):
    """服务端路径同样按"现值"读环境变量：默认重定向到临时目录，
    这样任何用例都不可能意外写到 /var/lib/iims 或 /etc/iims。"""
    monkeypatch.setenv("IIMS_DATA_DIR", str(tmp_path / "server-data"))
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(tmp_path / "server-data" / "secret.key"))


@pytest.fixture
def server_conn(tmp_path):
    """已迁移到最新版本的服务端数据库连接（每个用例一个独立的库）。

    注意用**文件**而不是 ``:memory:``：内存库每个连接都是独立的一份，
    迁移与断言会落在不同的库上。
    """
    from iims_server import db

    conn = db.connect(tmp_path / "iims.db")
    db.migrate(conn)
    yield conn
    conn.close()
