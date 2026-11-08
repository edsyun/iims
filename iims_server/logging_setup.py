# iims_server/logging_setup.py
"""运行日志的统一配置（唯一装配点）。

`iims_server` 与 `iims.core` 的各模块只在模块级 ``logging.getLogger(__name__)``、
**不自带 handler**——本模块是唯一在进程装配期给这两个命名空间挂 handler 的地方，
调用点只有 ``cli.py`` 的 ``_cmd_serve``（生产入口）。

**命名空间，不是 root**：handler 只挂在 `iims_server` 与 `iims` 两棵 logger 树的根上。
两个顶层包名**不同树**（``iims_server.*`` 不是 ``iims`` 的子节点），所以要挂两处；
且都设 ``propagate=False``——root 上挂 INFO 会把 urllib3 / requests 等三方噪音一起放出来，
还会跟 pytest 的日志夹具打架。一份 handler 实例挂两个命名空间，同一条记录只会经过
其中一棵树，不会双写。

**未配置 = 静默**（既有接插件姿态，见 ``web/app.py`` 顶部注释）：没人调用 :func:`configure`
时 INFO 全部丢弃、WARNING 及以上经 ``logging.lastResort`` 落 stderr。测试里不调用本模块。

**安全红线**：密码、密钥、令牌、cookie、Authorization、webhook / SMTP 密码**绝不进日志**；
密钥只允许打指纹（``core_secrets.key_fingerprint``）。新增日志调用时按这条评审。

设计：docs/designs/2026-11-08-logging-design.md
"""

from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

__all__ = [
    "LOG_LEVEL_ENV",
    "LOG_FILE_ENV",
    "LOG_ROOTS",
    "configure",
    "resolve_level",
]

#: 应用日志级别环境变量（``serve`` 的 ``--log-level`` 压过它）
LOG_LEVEL_ENV = "IIMS_LOG_LEVEL"
#: 日志文件路径环境变量（未设置 = 只走 stderr；容器部署走 json-file，不设它）
LOG_FILE_ENV = "IIMS_LOG_FILE"

#: handler 挂载的两棵 logger 树根。名字**不要**合并成一个：两个顶层包名不同树。
LOG_ROOTS = ("iims_server", "iims")

#: uvicorn 认识的小写级别名（``--log-level`` 的 choices 与它一一对应）
_UVICORN_LEVELS = ("critical", "error", "warning", "info", "debug", "trace")

_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

#: 轮转参数：单文件 10MB × 5 个。诊断流量下足够一年，超过就说明有该是 ERROR 的事在刷 INFO。
_MAX_BYTES = 10 * 1024 * 1024
_BACKUP_COUNT = 5

#: 本模块上次挂上的 handler（幂等的依据：重复 ``configure()`` 先摘旧的再挂新的，
#: 但**绝不**碰别人挂的 handler——测试可能往命名空间上挂了自己的捕获 handler）。
_installed: list[logging.Handler] = []


def resolve_level(raw: str) -> int:
    """把 CLI / 环境变量里的级别字符串翻译成 stdlib 级别值。

    大小写不敏感；uvicorn 独有的 ``trace`` 映射到 ``DEBUG``（stdlib 没有这个级别，
    但 CLI ``--log-level`` 的 choices 与 uvicorn 保持一致，所以这里必须认得它）；
    非法值回退 ``INFO`` 并打一行中文 WARNING——此刻命名空间多半还没 handler，
    WARNING 会经 ``lastResort`` 落 stderr，必然可见。
    """
    name = raw.strip().upper()
    if name == "TRACE":
        return logging.DEBUG
    level = logging.getLevelName(name)
    if not isinstance(level, int):
        logging.getLogger(__name__).warning("日志级别无法识别：%r，回退 INFO", raw)
        return logging.INFO
    return level


def normalize_level(raw: str) -> str:
    """把级别字符串规范成 uvicorn 可接受的小写名（非法值回退 ``info`` 并警告）。"""
    name = raw.strip().lower()
    if name not in _UVICORN_LEVELS:
        print(f"日志级别无法识别：{raw!r}，回退 info", file=sys.stderr)
        return "info"
    return name


def configure(*, level: str = "INFO", file_path: Path | str | None = None) -> None:
    """给 :data:`LOG_ROOTS` 两个命名空间挂 handler 并设级别。**幂等**。

    Args:
        level: 级别名（CLI / 环境变量的原始字符串即可，``resolve_level`` 负责翻译）。
        file_path: 日志文件完整路径；``None`` = 只走 stderr。父目录不存在会自动创建；
            文件 handler 是延迟打开的（第一条日志才碰磁盘）。
    """
    resolved = resolve_level(level)
    formatter = logging.Formatter(_FORMAT, datefmt=_DATEFMT)
    handlers: list[logging.Handler] = []
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    handlers.append(stream_handler)
    if file_path:
        path = Path(file_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            path, maxBytes=_MAX_BYTES, backupCount=_BACKUP_COUNT, encoding="utf-8", delay=True
        )
        file_handler.setFormatter(formatter)
        handlers.append(file_handler)
    # 先把上次挂的摘下来再关（close 会收掉文件 handler 的句柄；重复装配不漏 fd）。
    # 只摘自己挂的：别人（测试）往命名空间挂的 handler 不动。
    for name in LOG_ROOTS:
        namespace = logging.getLogger(name)
        for old in _installed:
            namespace.removeHandler(old)
    for old in _installed:
        old.close()
    for name in LOG_ROOTS:
        namespace = logging.getLogger(name)
        for handler in handlers:
            namespace.addHandler(handler)
        namespace.setLevel(resolved)
        # 记录不经本命名空间继续冒泡到 root：上面挂了 handler 就由这里出站，
        # 剩下的冒泡只会造成"别人将来往 root 挂 handler 时同一条记录输出两遍"。
        namespace.propagate = False
    _installed[:] = handlers
