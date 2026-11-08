# tests/test_server_logging_setup.py
"""`logging_setup` 的行为测试：幂等、级别、文件轮转、以及"未配置 = 静默"的姿态钉子。

夹具自己快照/复位两棵命名空间 logger（handlers / level / propagate）——conftest 刻意
**不**配置任何 handler（保持测试静默姿态），所以这里也不能依赖全局状态。
"""

from __future__ import annotations

import logging
import logging.handlers
import re

import pytest

from iims_server import logging_setup
from iims_server.cli import _serve_log_level


@pytest.fixture()
def clean_namespaces():
    """用例前后把两棵命名空间 logger 复位成"干净未配置"状态（handler 全摘并关闭）。"""
    roots = [logging.getLogger(name) for name in logging_setup.LOG_ROOTS]
    saved = [(ns.handlers[:], ns.level, ns.propagate) for ns in roots]

    def _reset() -> None:
        for ns in roots:
            for handler in ns.handlers[:]:
                ns.removeHandler(handler)
                handler.close()

    _reset()
    for ns in roots:
        ns.setLevel(logging.NOTSET)
        ns.propagate = True
    logging_setup._installed.clear()
    yield
    _reset()
    for ns, (handlers, level, propagate) in zip(roots, saved):
        ns.handlers[:] = handlers
        ns.setLevel(level)
        ns.propagate = propagate


def _ns(name: str) -> logging.Logger:
    return logging.getLogger(name)


# ---------- 姿态钉子：未配置 = 静默（接插件姿态，见 web/app.py 顶部注释） ----------


def test_unconfigured_info_is_silent(clean_namespaces):
    """没调 configure 时：命名空间无 handler、INFO 被滤掉（有效级别继承 root 的 WARNING）。"""
    for name in logging_setup.LOG_ROOTS:
        ns = _ns(name)
        assert ns.handlers == []
        assert ns.propagate is True
        assert ns.isEnabledFor(logging.INFO) is False


# ---------- configure 基本行为 ----------


def test_configure_makes_info_visible(clean_namespaces):
    logging_setup.configure(level="info")
    ns = _ns("iims_server")
    assert ns.isEnabledFor(logging.INFO) is True
    assert ns.propagate is False
    # 两个命名空间共用同一份 handler 实例（同一条记录只经过一棵树，不会双写）
    roots = [_ns(name) for name in logging_setup.LOG_ROOTS]
    assert roots[0].handlers == roots[1].handlers
    assert len(roots[0].handlers) == 1
    assert isinstance(roots[0].handlers[0], logging.StreamHandler)


def test_configure_output_format(clean_namespaces, capsys):
    """出站格式：时间戳 级别 [logger 名] 中文消息。"""
    logging_setup.configure(level="info")
    logging.getLogger("iims_server.executor").info("巡检轮次 #%d 开始", 7)
    stderr = capsys.readouterr().err
    assert re.search(
        r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} INFO \[iims_server\.executor\] 巡检轮次 #7 开始$",
        stderr.strip(),
    )


def test_configure_debug_level_passes_debug(clean_namespaces):
    logging_setup.configure(level="debug")
    assert _ns("iims_server").isEnabledFor(logging.DEBUG) is True
    assert _ns("iims").isEnabledFor(logging.DEBUG) is True


# ---------- 幂等 ----------


def test_configure_is_idempotent(clean_namespaces):
    logging_setup.configure(level="info")
    logging_setup.configure(level="info")
    assert len(_ns("iims_server").handlers) == 1


def test_reconfigure_without_file_drops_file_handler(clean_namespaces, tmp_path):
    """先带文件配置、再不带文件重配：文件 handler 被摘掉且关闭（不漏句柄）。"""
    file_path = tmp_path / "logs" / "iims.log"
    logging_setup.configure(level="info", file_path=file_path)
    file_handlers = [
        h for h in _ns("iims_server").handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
    ]
    assert len(file_handlers) == 1
    logging_setup.configure(level="info")
    remaining = [
        h for h in _ns("iims_server").handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
    ]
    assert remaining == []


# ---------- 文件输出 ----------


def test_file_output_and_rotation_params(clean_namespaces, tmp_path):
    file_path = tmp_path / "logs" / "iims.log"
    logging_setup.configure(level="info", file_path=file_path)
    handler = next(
        h for h in _ns("iims_server").handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
    )
    assert handler.maxBytes == 10 * 1024 * 1024
    assert handler.backupCount == 5
    _ns("iims_server.collector.ssh_collector").info("主机 %s 采集完成", "10.0.0.1")
    handler.flush()
    text = file_path.read_text(encoding="utf-8")
    assert re.search(
        r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} INFO "
        r"\[iims_server\.collector\.ssh_collector\] 主机 10\.0\.0\.1 采集完成$",
        text.strip(),
    )


# ---------- 级别解析 ----------


def test_resolve_level_aliases_and_fallback():
    assert logging_setup.resolve_level("info") == logging.INFO
    assert logging_setup.resolve_level("DEBUG") == logging.DEBUG
    # uvicorn 独有的 trace：stdlib 没有，映射到 DEBUG
    assert logging_setup.resolve_level("trace") == logging.DEBUG
    assert logging_setup.resolve_level(" 非法 ") == logging.INFO


# ---------- CLI 级别取值（--log-level > IIMS_LOG_LEVEL > info） ----------


class _Args:
    log_level = None


def test_serve_log_level_precedence(monkeypatch):
    assert _serve_log_level(_Args()) == "info"
    monkeypatch.setenv("IIMS_LOG_LEVEL", "debug")
    assert _serve_log_level(_Args()) == "debug"
    cli_args = _Args()
    cli_args.log_level = "warning"
    assert _serve_log_level(cli_args) == "warning"


def test_serve_log_level_invalid_env_falls_back(monkeypatch, capsys):
    monkeypatch.setenv("IIMS_LOG_LEVEL", "verbose")
    assert _serve_log_level(_Args()) == "info"
    assert "verbose" in capsys.readouterr().err
