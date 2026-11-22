# iims_server/coreenv.py
"""把 `core` 的路径全局一次性指向服务端目录。

**只允许在进程装配期调用**（``create_app`` / 测试夹具），**绝不允许在请求里调用**：
``config.*`` 是进程级全局，而服务端是单 worker 多用户（单 worker 是硬约束），
在请求里按当前用户/项目去改它 = 下一个请求看到的是上一个请求留下的项目作用域，
表现成"切了项目但数据串了"——这是越权，不只是数据错乱。

装配期还会**强制清空** ``config.ACTIVE_PROJECT`` 为 ``None``（**不依赖调用方先复位**）：
服务端没有"当前项目"这个概念，所有路径都按显式 slug 取；留着调用方先前设的陈旧 slug，
``config.scoped_root()`` / ``config._targets_path()`` / ``config.load_share_config()`` /
``db_config._instances_path()`` 都会在它之上再叠加一层项目目录，S5/S6 复用这些函数时
就会**静默串项目**。

与 ``iims_server.core.storage.apply()`` 的区别：后者是桌面端"单一存储根 + 迁移数据 + 把
settings.json 换个位置"的入口，服务端不调用它，只照它同步的那几处路径赋值
（``storage.py:182-195``）。
"""

from __future__ import annotations

from iims_server.core import config, db_config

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
    - ``report.REPORTS_DIR``：同样是 import 期的值拷贝（``report.py:12``）；
    - ``config.ACTIVE_PROJECT``：**强制清空为 ``None``**。服务端没有"当前项目"，
      路径一律按显式 slug 取（见模块 docstring）；`scoped_root()` 系列函数都会叠加
      这个全局，所以必须主动清掉调用方可能留下的陈旧 slug，而不是"不动它"。

    只赋值、不建目录（``storage.apply`` 会 ``mkdir``，但那是桌面端语义）：需要目录的函数
    自己创建。
    """
    config.DATA_DIR = paths.data_dir()
    config.REPORTS_DIR = paths.reports_dir()
    config.TARGETS_PATH = config.DATA_DIR / "targets.json"
    config.SHARE_PATH = config.DATA_DIR / "share.json"
    db_config.DATA_DIR = config.DATA_DIR
    # 失败安全方向：服务端没有"当前项目"，宁可清空也不要留一个来路不明的 slug。
    config.ACTIVE_PROJECT = None

    # 函数内延迟导入 `report`：**不是**为了减重（`iims_server.core/__init__.py` 本就 eager import
    # 了 `report`，只 import `config` 也会让 `iims_server.core.report` 进 `sys.modules`），而是让
    # "本模块依赖了 report.REPORTS_DIR 这个全局"在调用点显式可见——这里只碰它的路径属性，
    # 放顶层会让人误以为本模块还依赖 `report` 的其它部分。
    from iims_server.core import report

    report.REPORTS_DIR = config.REPORTS_DIR
