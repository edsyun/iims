"""配置与持久化：路径常量、通用 JSON 存取助手、目标与分享配置读写。

所有路径基于当前用户目录展开，并按操作系统选择约定的配置位置
（Windows 用 %APPDATA%，macOS 用 Application Support，其余类 Unix 用 XDG）。
本模块的通用助手（原子写 + 损坏备份 + 静默回退）也被 db_config 复用。
core 层不依赖 Qt。

项目化（v0.3）：通过 set_active_project(slug) 把"路径的根"从 DATA_DIR 收窄为
DATA_DIR/projects/<slug>，于是切换项目只需改这一个全局变量；
未设置项目时全部路径退回旧布局，保证 CLI 与旧数据继续可用。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from .models import Target, validate_target

__all__ = [
    "DATA_DIR",
    "TARGETS_PATH",
    "SHARE_PATH",
    "REPORTS_DIR",
    "PROJECTS_DIRNAME",
    "ACTIVE_PROJECT",
    "set_active_project",
    "scoped_root",
    "active_root",
    "reports_dir",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_CONCURRENCY",
    "CERT_WARN_DAYS",
    "DB_DEFAULT_TIMEOUT_SECONDS",
    "DB_DEFAULT_CONCURRENCY",
    "DB_CONN_WARN_RATIO",
    "DB_MEM_WARN_RATIO",
    "DB_BE_ALIVE_WARN_RATIO",
    "db_metrics_history_path",
    "DB_METRICS_LOOKBACK_SECONDS",
    "DB_METRICS_HISTORY_TAIL_LINES",
    "DB_SLOW_SQL_DEFAULT_SECONDS",
    "DB_LONG_TRX_WARN_SECONDS",
    "SYNC_CHECK_LAG_GRACE_SECONDS",
    "SYNC_CHECK_WATERMARK_LAG_WARN_SECONDS",
    "SYNC_CHECK_QUERY_TIMEOUT_SECONDS",
    "DB_SLOW_SQL_TOP_N",
    "DB_SLOW_SQL_WINDOW_DEFAULT",
    "DB_DORIS_SLOW_SQL_TOP_N",
    "DB_TABLE_STATS_TOP_N",
    "SLOW_SQL_SCAN_SENT_RATIO",
    "SLOW_SQL_PERSIST_ROUNDS",
    "SLOW_SQL_ATTRIBUTION_TOP_N",
    "SLOW_SQL_DIAG_QUERY_TIMEOUT_SECONDS",
    "SLOW_SQL_DIAG_COLLECT_TIMEOUT_SECONDS",
    "DB_LOG_ERROR_ENABLED",
    "DB_LOG_ERROR_LOOKBACK_DAYS",
    "DB_LOG_ERROR_REASON_TOP_N",
    "DB_LOG_ERROR_TENANT_ID",
    "DB_DEFAULT_PORTS",
    "DEFAULT_SHARE_CONFIG",
    "default_targets",
    "ensure_dirs",
    "load_targets",
    "load_targets_from",
    "load_targets_with_status",
    "save_targets",
    "load_share_config",
    "save_share_config",
]

def _default_data_dir() -> Path:
    """按平台返回配置目录。

    - Windows：%APPDATA%\\IIMS（未设置时回退 ~\\AppData\\Roaming）
    - macOS：~/Library/Application Support/IIMS
    - 其他类 Unix：$XDG_DATA_HOME/IIMS（未设置时回退 ~/.local/share）
    """
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        root = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return root / "IIMS"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "IIMS"
    xdg_data_home = os.environ.get("XDG_DATA_HOME")
    root = Path(xdg_data_home) if xdg_data_home else Path.home() / ".local" / "share"
    return root / "IIMS"


DATA_DIR = _default_data_dir()
TARGETS_PATH = DATA_DIR / "targets.json"
SHARE_PATH = DATA_DIR / "share.json"
REPORTS_DIR = Path.home() / "Documents" / "巡检报告"

#: 项目子目录名：每个项目在 DATA_DIR/projects/<slug>/ 下拥有独立的
#: targets.json / db_instances.json / share.json，实现"一个项目一套配置"。
PROJECTS_DIRNAME = "projects"

#: 当前活动项目的 slug；None 表示未选择项目，退回旧布局（单项目/CLI 兼容）。
#: 这是**进程级作用域**：下方路径函数都在调用时读取它的现值，故切换项目立即生效。
#: 注意：测试/冒烟结束必须 set_active_project(None) 复位，否则用例互相污染。
ACTIVE_PROJECT: str | None = None


def set_active_project(slug: str | None) -> None:
    """设置当前项目作用域；传 None / 空串退回旧布局（无项目）。"""
    global ACTIVE_PROJECT
    ACTIVE_PROJECT = slug or None


def scoped_root(base: Path) -> Path:
    """把基目录按当前项目收窄为 base/projects/<slug>；未设项目时原样返回。

    供本模块与 db_config 共用：两边各自持有基目录常量（便于测试 monkeypatch），
    项目维度则统一从本模块 ACTIVE_PROJECT 的现值取。
    """
    if not ACTIVE_PROJECT:
        return base
    return base / PROJECTS_DIRNAME / ACTIVE_PROJECT


def active_root() -> Path:
    """当前项目的配置根目录；未设项目时退回 DATA_DIR。"""
    return scoped_root(DATA_DIR)


def reports_dir() -> Path:
    """当前项目的报告目录；未设项目时退回 REPORTS_DIR。

    REPORTS_DIR 始终是"用户可见的报告根目录"，本函数只是按项目派生一层子目录。
    """
    root = Path(REPORTS_DIR)
    if not ACTIVE_PROJECT:
        return root
    return root / ACTIVE_PROJECT


DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_CONCURRENCY = 8
CERT_WARN_DAYS = 7

# —— 数据库巡检阈值与默认值（统一为常量，不做逐实例覆盖） ——
DB_DEFAULT_TIMEOUT_SECONDS = 5.0
DB_DEFAULT_CONCURRENCY = 4          # 数据库连接相对昂贵，并发低于 HTTP 的 8
DB_CONN_WARN_RATIO = 0.8            # MySQL 连接数使用率预警阈值
DB_MEM_WARN_RATIO = 0.8             # Redis 内存使用率预警阈值
DB_BE_ALIVE_WARN_RATIO = 0.8        # Doris BE 可用率预警阈值
DB_SLOW_SQL_DEFAULT_SECONDS = 1.0   # 读不到实例 long_query_time 时的慢 SQL 兜底阈值
DB_SLOW_SQL_TOP_N = 10              # 单实例最多采集的慢 SQL 明细条数（按平均耗时降序）

# 慢 SQL 分析窗口的默认值（2026-11-22，AGENTS.md §4 第 4 条挂号）：窗口枚举唯一来源
# 是 `core.slow_audit_view.RANGES`（today / 7d / 30d，与实时审计页共用一套措辞）；
# 服务端把 app_setting 的 `slow_sql_window` 现读后传给采集层，桌面 / CLI 不传参时
# 落到这里（近 7 天）。MySQL 语义 = 「近 N 天内仍在执行的慢 SQL」（LAST_SEEN 过滤，
# 存留行计数仍为实例启动以来累计）；Doris = audit_log 自然日窗口。刻意不提供
# 「全部（累计）」选项——历史太久的慢 SQL 不作为巡检对象（2026-11-22 需求拍板）。
DB_SLOW_SQL_WINDOW_DEFAULT = "7d"
DB_LONG_TRX_WARN_SECONDS = 300      # MySQL 长事务预警阈值（事务持续秒数，黄标不改 verdict）
# Doris 无 long_query_time，慢 SQL 复用上面的兜底阈值；审计日志按天分区，窗口见
# DB_SLOW_SQL_WINDOW_DEFAULT（2026-11-22 起两引擎共用一套窗口枚举，LOOKBACK_DAYS 已删）
DB_DORIS_SLOW_SQL_TOP_N = 10          # Doris 单实例最多采集的慢 SQL 明细条数
# 表记录数与存储空间统计（2026-11-19，随巡检一并采集）：表级明细 TopN 条数。
# 这是**展示条数不是阈值**——不进 alert_rules、不接告警引擎、不写 warnings
# （AGENTS.md §4 第 4 条展示型指标原则）；统计范围与 _collect_capacity 完全同
# WHERE 分支（实例所配 database），记录数为存储引擎估算值。
DB_TABLE_STATS_TOP_N = 20             # 单实例最多采集展示的表数量（按总占用降序）
# Doris 慢 SQL 按天突增提示（AGENTS.md §4.4 已挂号）：只写展示指标与 messages，
# 不改 verdict、不写 warnings（容量预警口径专用）。两个数字都只在检测函数里引用。
DB_DORIS_SLOW_SQL_SPIKE_RATIO = 3.0      # 最近一日次数 / 之前各日均值 的触发倍数
DB_DORIS_SLOW_SQL_SPIKE_MIN_COUNT = 5    # 触发突增提示的最小单日次数（滤掉小样本噪声）
# 慢 SQL 跨轮突增提示（AGENTS.md §4.4 已挂号，2026-11-10）：按「本轮 vs 上一轮同 digest
# 次数」判定，数据源 slow_sql_history，判定实现在 core/slow_sql_view.py（纯函数）。
# 与上面 Doris 的按天口径语义不同（按天分区 vs 轮次间对比），不通用、不横比。
DB_SLOW_SQL_SPIKE_RATIO = 3.0            # 本轮次数 / 上轮次数 的触发倍数（起步值，待评审）
DB_SLOW_SQL_SPIKE_MIN_DELTA = 5          # 触发突增提示的最小绝对增量（条，滤掉小样本噪声）
# 慢 SQL 深度分析专题（2026-11-19，AGENTS.md §4 第 4 条挂号）：归因判据的唯一来源。
# 均为展示型判据——不改 verdict、不写 warnings、不进 alert_rules；只供归因与报告使用。
SLOW_SQL_SCAN_SENT_RATIO = 100           # 「高扫描返回比」标签阈值：扫描行 / 返回行 ≥ 该值
SLOW_SQL_PERSIST_ROUNDS = 3              # 「持续」标签阈值：同 digest 在 ≥N 轮归档中出现
SLOW_SQL_ATTRIBUTION_TOP_N = 20          # 归因分布/优化建议在报告中展示的模板条数（展示条数非阈值）

# 慢 SQL 告警诊断只读代查超时（2026-11-22，AGENTS.md §4 第 4 条挂号）：告警详情页
# 「AI 深度诊断」点按时系统代查证据（EXPLAIN / SHOW / information_schema，全部只读）
# 的超时预算唯一来源。诊断连的是业务实例，逐查询限短超时 + 整体限预算，任何一条
# 超时只把该证据项标「不可得」，不影响其它条目（单向降级）。
SLOW_SQL_DIAG_QUERY_TIMEOUT_SECONDS = 10    # 单条只读查询超时（秒；连接/读/写统一用）
SLOW_SQL_DIAG_COLLECT_TIMEOUT_SECONDS = 30  # 证据采集总预算（秒；超预算的条目标「不可得」）

# 数据同步对账（MySQL → TDSQL-C，迁移 0033；2026-11-18）。AGENTS.md §4 第 4 条挂号：
# 对账阈值唯一来源，别处不许复刻；首版不进 alert_rules、不接告警引擎（对账是每日一次
# 性结论，发现差异直接走只报忧通知，与告警引擎的连续指标检测模式不同构）。
SYNC_CHECK_LAG_GRACE_SECONDS = 300           # 对账窗口两端各内缩的缓冲（秒）：尾部 5 分钟残余并入下一轮窗口
SYNC_CHECK_WATERMARK_LAG_WARN_SECONDS = 600  # 源/目标水位差 warning 档（秒）；负值（目标超前 = 口径异常）同样 warning
SYNC_CHECK_QUERY_TIMEOUT_SECONDS = 300.0     # 对账查询超时（秒）：COUNT/校验和可能扫大表，远超巡检默认 5s

# 日志错误快照（log_error_snapshot，随巡检轮次落库；2026-11-13）。采集口径必须与
# 日志监控页的实时通道**逐字一致**（同一条 SQL 文本、同一个租户默认值），否则
# 页面上"快照说 3 个、实时说 652 个"会被当成 bug 报上来——而且用户没错。
DB_LOG_ERROR_ENABLED = (
    os.environ.get("IIMS_LOG_ERROR_ENABLED", "1").strip().lower()
    not in ("0", "false", "no", "off")
)  # 关闭时不查库不写指标
DB_LOG_ERROR_LOOKBACK_DAYS = 1        # 只采当天（GEN_DAY = 当天），跨多天显式加大
DB_LOG_ERROR_REASON_TOP_N = 20        # 原因模板条数（归一化后按次数降序）
# 租户默认值单源：日志页 `routes_logs.DEFAULT_TENANT_ID` 也引用这里，别处不要再写 1。
DB_LOG_ERROR_TENANT_ID = max(1, int(os.environ.get("IIMS_LOG_TENANT_ID", "1")))

DB_DEFAULT_PORTS: dict[str, int] = {"mysql": 3306, "redis": 6379, "doris": 9030}


def db_metrics_history_path() -> Path:
    """当前项目的指标快照文件（JSONL）；未设项目时退回 DATA_DIR。

    必须是**函数**而非模块常量：`ACTIVE_PROJECT` 是运行期可变全局，模块级常量在导入时
    就求值了，做不到"切项目即换文件"。同理按 `DATA_DIR` 的现值现算，便于测试 monkeypatch
    重定向（与 `_targets_path()` 同一套路）。
    """
    return active_root() / "db_metrics_history.jsonl"


# 「慢查询5分钟增量」的回看窗口；读基线时从文件末尾向前扫描的行数上限
# （200 行 ≈ 16 小时容量，见设计 §6.2）
DB_METRICS_LOOKBACK_SECONDS = 300
DB_METRICS_HISTORY_TAIL_LINES = 200

#: 分享配置默认值：feishu_webhook 为空表示尚未配置飞书机器人
DEFAULT_SHARE_CONFIG: dict[str, str] = {"feishu_webhook": ""}

# 内置默认巡检清单：(系统-应用名称, url, 客户)
_DEFAULT_TARGETS_SPEC: tuple[tuple[str, str, str], ...] = (
    ("海南日销品26版系统-管理端应用", "https://posapi.cdf-hn.com/adm/#/login", "中免海南"),
    ("海南日销品26版系统-会员服务", "https://posapi.cdf-hn.com/member/status", "中免海南"),
    ("海南日销品26版系统-网关服务", "https://posapi.cdf-hn.com/status", "中免海南"),
    ("海南日销品26版系统-文件存储", "https://posapi.cdf-hn.com/oss/status", "中免海南"),
    ("海南日销品26版系统-安全服务", "https://posapi.cdf-hn.com/security/status", "中免海南"),
    ("海南日销品26版系统-平台服务", "https://posapi.cdf-hn.com/pms/status", "中免海南"),
    ("海南日销品26版系统-收银服务", "https://posapi.cdf-hn.com/pos/status", "中免海南"),
    ("海南日销品26版系统-营销服务", "https://posapi.cdf-hn.com/marketing/status", "中免海南"),
    ("新零售平台26版系统-管理端应用", "https://possvc.cdf-hn.com/adm/#/login", "中免海南"),
    ("新零售平台26版系统-会员服务", "https://possvc.cdf-hn.com/member/status", "中免海南"),
    ("新零售平台26版系统-网关服务", "https://possvc.cdf-hn.com/status", "中免海南"),
    ("新零售平台26版系统-文件存储", "https://possvc.cdf-hn.com/oss/status", "中免海南"),
    ("新零售平台26版系统-安全服务", "https://possvc.cdf-hn.com/security/status", "中免海南"),
    ("新零售平台26版系统-平台服务", "https://possvc.cdf-hn.com/pms/status", "中免海南"),
    ("新零售平台26版系统-收银服务", "https://possvc.cdf-hn.com/pos/status", "中免海南"),
    ("新零售平台26版系统-营销服务", "https://possvc.cdf-hn.com/marketing/status", "中免海南"),
    ("新零售平台26版系统-价签同步服务", "https://possvc.cdf-hn.com/starfish/status", "中免海南"),
    ("新零售平台26版系统-数据同步", "https://possvc.cdf-hn.com/keeper/status", "中免海南"),
    ("新零售平台26版系统-冷库查询", "https://possvc.cdf-hn.com/cole/status", "中免海南"),
    ("新零售平台26版系统-日志服务", "https://possvc.cdf-hn.com/log/status", "中免海南"),
    ("新零售平台26版系统-产品服务", "https://possvc.cdf-hn.com/product/status", "中免海南"),
    ("新零售平台26版系统-外部系统接口", "https://possvc.cdf-hn.com/bus/status", "中免海南"),
    ("新零售平台26版系统-统计服务", "https://possvc.cdf-hn.com/stats/status", "中免海南"),
    ("新零售平台26版系统-基础服务", "https://possvc.cdf-hn.com/base/status", "中免海南"),
    ("新零售平台26版系统-长链接服务", "https://possvc.cdf-hn.com/wss/status", "中免海南"),
    ("新零售平台26版系统-报表服务", "https://possvc.cdf-hn.com/lowcode/status", "中免海南"),
    ("新零售平台26版系统-任务服务", "https://possvc.cdf-hn.com/job/status", "中免海南"),
    ("新零售平台26版系统市内店-管理端应用", "https://posstore.cdf-hn.com/adm/#/login", "中免海南"),
    ("新零售平台26版系统市内店-会员服务", "https://posstore.cdf-hn.com/member/status", "中免海南"),
    ("新零售平台26版系统市内店-网关服务", "https://posstore.cdf-hn.com/status", "中免海南"),
    ("新零售平台26版系统市内店-文件存储", "https://posstore.cdf-hn.com/oss/status", "中免海南"),
    ("新零售平台26版系统市内店-安全服务", "https://posstore.cdf-hn.com/security/status", "中免海南"),
    ("新零售平台26版系统市内店-平台服务", "https://posstore.cdf-hn.com/pms/status", "中免海南"),
    ("新零售平台26版系统市内店-收银服务", "https://posstore.cdf-hn.com/pos/status", "中免海南"),
    ("新零售平台26版系统市内店-营销服务", "https://posstore.cdf-hn.com/marketing/status", "中免海南"),
    ("新零售平台26版系统市内店-价签同步服务", "https://posstore.cdf-hn.com/starfish/status", "中免海南"),
    ("新零售平台26版系统市内店-数据同步", "https://posstore.cdf-hn.com/keeper/status", "中免海南"),
    ("新零售平台26版系统市内店-冷库查询", "https://posstore.cdf-hn.com/cole/status", "中免海南"),
    ("新零售平台26版系统市内店-日志服务", "https://posstore.cdf-hn.com/log/status", "中免海南"),
    ("新零售平台26版系统市内店-产品服务", "https://posstore.cdf-hn.com/product/status", "中免海南"),
    ("新零售平台26版系统市内店-外部系统接口", "https://posstore.cdf-hn.com/bus/status", "中免海南"),
    ("新零售平台26版系统市内店-统计服务", "https://posstore.cdf-hn.com/stats/status", "中免海南"),
    ("新零售平台26版系统市内店-基础服务", "https://posstore.cdf-hn.com/base/status", "中免海南"),
    ("新零售平台26版系统市内店-长链接服务", "https://posstore.cdf-hn.com/wss/status", "中免海南"),
    ("新零售平台26版系统市内店-报表服务", "https://posstore.cdf-hn.com/lowcode/status", "中免海南"),
    ("新零售平台26版系统市内店-任务服务", "https://posstore.cdf-hn.com/job/status", "中免海南"),
)


def default_targets() -> list[Target]:
    """返回一份全新的内置默认巡检清单。

    每次调用都构造新的 Target 对象，避免调用方改动污染默认值。
    """
    return [Target(name=name, url=url, note=note) for name, url, note in _DEFAULT_TARGETS_SPEC]


def ensure_dirs() -> None:
    """确保当前作用域的配置目录存在（未设项目时为 DATA_DIR）。"""
    active_root().mkdir(parents=True, exist_ok=True)


# ============ 通用 JSON 持久化助手（targets / share / db_instances 共用） ============
# 下列函数均显式接收 path，因此各调用方可以各自按 DATA_DIR 的“现值”计算路径，
# 让测试可独立 monkeypatch 重定向，而不会互相影响。


def backup_corrupt_file(path: Path) -> None:
    """把损坏的 JSON 文件改名为 <原文件名>.corrupt-<时间戳>.json（仅改名）。

    改名失败（如权限不足）时保留原文件，不抛异常——调用方随后仍会回退为默认值。
    """
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.corrupt-{timestamp}.json")
    try:
        path.rename(backup)
    except OSError:
        # 改名失败时保留原文件，不做额外处理
        pass


def _read_json_array(path: Path) -> list:
    """读取文件并解析为 JSON 数组（严格模式）。

    文件不存在 / 不可读抛 OSError；内容不是合法 JSON 或顶层不是数组抛 ValueError。
    本函数不做任何“静默回退”，把问题原样暴露给调用方。
    """
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"文件不是合法 JSON：{exc}") from exc
    if not isinstance(data, list):
        raise ValueError("文件顶层必须是 JSON 数组")
    return data


def _parse_items(data: list, parse_item) -> list:
    """用 parse_item 逐个解析元素，丢弃解析失败（返回 None）的项。"""
    items = []
    for item in data:
        parsed = parse_item(item)
        if parsed is not None:
            items.append(parsed)
    return items


def read_json_list_with_status(path: Path, parse_item, *, default_factory) -> tuple[list, bool]:
    """读取 JSON 数组文件，返回 (items, recovered_from_corruption)。

    - 文件不存在：返回 (default_factory(), False)，且不写盘（读取无副作用）。
    - 整文件损坏（不可读 / 非法 JSON / 顶层不是数组）：改名备份后返回 ([], True)。
    - 否则：返回解析结果与 False。

    parse_item 负责单个元素的校验，元素非法时返回 None（是否跳过由调用方决定）。
    """
    if not path.exists():
        return default_factory(), False
    try:
        data = _read_json_array(path)
    except (OSError, ValueError):
        # UnicodeDecodeError 与 JSONDecodeError 都是 ValueError 子类，一并视为整体损坏
        backup_corrupt_file(path)
        return [], True
    return _parse_items(data, parse_item), False


def write_json_atomic(path: Path, payload) -> None:
    """把 payload 以 UTF-8、缩进 2 原子写入 path。

    先写同目录下的临时文件并 fsync，再用 os.replace 原子替换，避免中途失败损坏原配置；
    任一步失败都会清理临时文件并重新抛出，保证原文件不变。
    """
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    handle = tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    )
    try:
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, path)
    except BaseException:
        # 任一步失败都清理临时文件，保持原配置不变
        try:
            os.unlink(handle.name)
        except OSError:
            pass
        raise


def _targets_path() -> Path:
    # 按 DATA_DIR 与 ACTIVE_PROJECT 的“现值”计算目标文件路径（而非模块导入期的常量），
    # 使测试可通过 monkeypatch 修改 DATA_DIR 重定向读写位置，切换项目也能立即生效。
    return active_root() / "targets.json"


def _parse_target(item) -> Target | None:
    """把单个 JSON 元素解析为合法 Target；非字典或字段非法时返回 None。"""
    if not isinstance(item, dict):
        return None
    try:
        target = Target.from_dict(item)
    except (TypeError, ValueError):
        return None
    errors = validate_target(
        target.name, target.url, target.expected_status, target.timeout_seconds
    )
    if errors:
        # 字段完全非法（如 URL 协议不支持、超时非法等），跳过该项
        return None
    return target


def load_targets_with_status() -> tuple[list[Target], bool]:
    """读取目标列表，返回 (targets, recovered_from_corruption)。

    recovered_from_corruption 为 True 表示本次发生过“整文件损坏恢复”
    （JSON 无法解析 / 顶层不是 list / 读取失败，原文件被改名备份并返回空列表）。
    文件不存在（回退内置默认清单）或仅个别项非法不算恢复。
    """
    return read_json_list_with_status(
        _targets_path(), _parse_target, default_factory=default_targets
    )


def load_targets_from(path: Path | str) -> list[Target]:
    """从显式指定的文件读取目标列表（供命令行等按路径指定的场景使用）。

    与 load_targets_with_status 的差别：不做“损坏即备份并静默回退”，
    而是把问题暴露给调用方——文件不存在/不可读抛 OSError，
    内容不是合法 JSON 或顶层不是数组抛 ValueError。
    """
    return _parse_items(_read_json_array(Path(path)), _parse_target)


def load_targets() -> list[Target]:
    """读取目标列表（保持既有语义，详见 load_targets_with_status）。"""
    return load_targets_with_status()[0]


def save_targets(targets: list[Target]) -> None:
    """把目标列表写入 targets.json（原子写、UTF-8、缩进 2）。"""
    ensure_dirs()
    write_json_atomic(_targets_path(), [t.to_dict() for t in targets])


def _share_path() -> Path:
    # 与 _targets_path 同理：按 DATA_DIR 与 ACTIVE_PROJECT 的现值计算，便于测试重定向与项目切换。
    return active_root() / "share.json"


def load_share_config() -> dict[str, str]:
    """读取分享配置，返回含 feishu_webhook 的字典。

    文件缺失、损坏或字段非法时回退为 DEFAULT_SHARE_CONFIG，不抛异常。
    """
    result = dict(DEFAULT_SHARE_CONFIG)
    path = _share_path()
    if not path.exists():
        return result
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return result
    if not isinstance(data, dict):
        return result
    webhook = data.get("feishu_webhook")
    if isinstance(webhook, str):
        result["feishu_webhook"] = webhook.strip()
    return result


def save_share_config(share: dict[str, str]) -> None:
    """把分享配置写入 share.json（原子写、UTF-8、缩进 2）。"""
    ensure_dirs()
    payload = {"feishu_webhook": str(share.get("feishu_webhook", "")).strip()}
    write_json_atomic(_share_path(), payload)
