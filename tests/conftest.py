"""pytest 全局夹具：隔离会碰到真实用户目录的进程级全局。

目前只有一处需要全局隔离：`storage.SETTINGS_DIR`（「数据存储目录设置」的固定位置）。
它默认指向平台默认应用目录（真实用户目录）；开发机上若恰好存在该文件，
CLI / 启动流程的用例就会读到真实配置并改写真实路径。这里统一重定向到临时目录，
使所有用例默认处于「未配置存储目录」状态。
"""

import pytest

import iims.core.storage as storage


@pytest.fixture(autouse=True)
def _isolate_settings_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "SETTINGS_DIR", tmp_path / "settings")
