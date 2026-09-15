# iims_server/coreenv.py
"""把 `core` 的路径全局一次性指向服务端目录。

**只允许在进程装配期调用**（``create_app`` / 测试夹具），**绝不允许在请求里调用**：
``config.*`` 是进程级全局，而服务端是单 worker 多用户（单 worker 是硬约束），
在请求里按当前用户/项目去改它 = 下一个请求看到的是上一个请求留下的项目作用域，
表现成"切了项目但数据串了"——这是越权，不只是数据错乱。

也**永不设置** ``config.ACTIVE_PROJECT``：服务端按 slug 显式取路径，不靠"当前项目"。

与 ``iims.core.storage.apply()`` 的区别：后者是桌面端"单一存储根 + 迁移数据 + 把
settings.json 换个位置"的入口，服务端不调用它，只照它同步的那几处路径赋值
（``storage.py:182-195``）。
"""

from __future__ import annotations

from iims.core import config, db_config

from . import paths

__all__ = ["bind_core_paths"]


def bind_core_paths() -> None:
    """幂等：把 core 的六个路径持有者指向 ``paths.data_dir()`` / ``paths.reports_dir()``。

    - ``config.DATA_DIR`` / ``config.REPORTS_DIR``：项目与报告的根。两者都是"按调用时
      读现值"的模块属性，所以赋值即全局生效；
    - ``config.TARGETS_PATH`` / ``config.SHARE_PATH``：兼容旧布局的别名常量
      （``storage.apply`` 也一起同步，避免留下指向旧位置的半个引用）；
    - ``db_config.DATA_DIR``：它是 ``from .config import DATA_DIR`` 的**值拷贝**
      （``db_config.py:19``），改 ``config.DATA_DIR`` 对它无效，必须单独赋值；
    - ``report.REPORTS_DIR``：同样是 import 期的值拷贝（``report.py:12``）。这里**函数内
      延迟导入** ``report``，让本模块保持轻量（它只为这一个赋值存在）。

    只赋值、不建目录（``storage.apply`` 会 ``mkdir``，但那是桌面端语义）：需要目录的函数
    自己创建。``config.ACTIVE_PROJECT`` 保持原值不动。
    """
    config.DATA_DIR = paths.data_dir()
    config.REPORTS_DIR = paths.reports_dir()
    config.TARGETS_PATH = config.DATA_DIR / "targets.json"
    config.SHARE_PATH = config.DATA_DIR / "share.json"
    db_config.DATA_DIR = config.DATA_DIR

    from iims.core import report

    report.REPORTS_DIR = config.REPORTS_DIR
