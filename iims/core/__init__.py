"""IIMS.core —— 巡检核心层。

本层不允许 import PySide6 或任何 Qt 符号；只允许使用标准库与 requests。
以下为对 UI 层公开的方便符号。
"""

from .models import InspectionReport, Target, TargetCheck, validate_target
from .config import (
    CERT_WARN_DAYS,
    DATA_DIR,
    DEFAULT_CONCURRENCY,
    DEFAULT_SHARE_CONFIG,
    DEFAULT_TIMEOUT_SECONDS,
    REPORTS_DIR,
    SHARE_PATH,
    TARGETS_PATH,
    default_targets,
    ensure_dirs,
    load_share_config,
    load_targets,
    save_share_config,
    save_targets,
)
from .checkers import (
    check_target,
    fetch_certificate,
    https_probe,
    parse_cert_not_after,
    resolve_dns,
)
from .engine import run_inspection
from .report import render_html, write_html_report
from .share import (
    ShareError,
    build_share_text,
    send_feishu_webhook,
    validate_feishu_webhook,
)

__all__ = [
    # 模型
    "Target",
    "TargetCheck",
    "InspectionReport",
    "validate_target",
    # 配置与持久化
    "DATA_DIR",
    "TARGETS_PATH",
    "SHARE_PATH",
    "REPORTS_DIR",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_CONCURRENCY",
    "CERT_WARN_DAYS",
    "DEFAULT_SHARE_CONFIG",
    "default_targets",
    "ensure_dirs",
    "load_targets",
    "save_targets",
    "load_share_config",
    "save_share_config",
    # 检查器
    "resolve_dns",
    "fetch_certificate",
    "parse_cert_not_after",
    "https_probe",
    "check_target",
    # 引擎与报告
    "run_inspection",
    "render_html",
    "write_html_report",
    # 分享
    "ShareError",
    "build_share_text",
    "send_feishu_webhook",
    "validate_feishu_webhook",
]
