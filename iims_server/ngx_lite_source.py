# iims_server/ngx_lite_source.py
"""入口看板 lite 数据源：共享日志目录的发现 / 扫描 / TTL 缓存（I/O 层）。

分层见 docs/designs/2026-11-15-ngx-lite-dashboard-design.md §2/§3/§4/§5：
行解析 / 单趟聚合 / finalize 的纯函数在 `iims_server.core.ngx_lite`；本模块只做 I/O——
按环境变量 `IIMS_NGX_LITE_DIR` 指向的共享目录（**每台入口机一个子目录**，
edge_json 无 node 字段，节点维度 = 子目录名，目录枚举而非用户输入）圈文件、
吐行、把 finalize 行集缓存住。

## 关键取舍（设计稿已定，别在这里翻案）

- **扫描式、零状态**：不做 offset/checkpoint/轮转追踪——那是重新实现一遍 Vector；
  同一批文件扫两遍结果一致（幂等），每次载入重扫的代价由 TTL 缓存兜住。
- **缓存对象 = finalize 后的行集**（与 `log_query.fetch` 的 rows 同构）：
  collect 每次从行集走 `log_view.build_ngx_*`，与 Doris 路径共用同一段装配代码。
- **TTL 复用 `log_query.LOG_CACHE_TTL`**（env `IIMS_LOG_CACHE_TTL`），
  不新增第二个 env；纯 TTL 失效（日志追加型，过期重扫天然正确）。
- **失败不缓存**（与 `log_query.fetch` 同纪律）：目录不可读 / 文件损坏 / 超时
  都抛 `LiteSourceError` 子类，恢复后下一次扫描立即可见。
- **扫描隔离（NFS hang 兜底）**：hard mount 断连时 `read` 永不返回，且无法安全
  打断阻塞中的 read——扫描跑在常驻 **daemon** 线程里，调用方 `get(timeout=…)`；
  超时后滞留的扫描线程不拖死请求、也不拖死进程退出（规划稿 §五.5「隔离读取 +
  严格超时 + 失败降级」）。
- **只读纪律**：代码只 `open(…, "r")` / `gzip.open`，绝不写共享目录。
"""

from __future__ import annotations

import gzip
import os
import queue
import threading
import time
import zlib
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import IO, Any

from iims_server.core import ngx_lite

from . import log_query

__all__ = [
    "ENV_LITE_DIR",
    "SCAN_TIMEOUT_SECONDS",
    "LiteScan",
    "LiteSourceError",
    "LiteUnavailable",
    "LiteScanTimeout",
    "LiteScanFailed",
    "base_dir",
    "available",
    "node_dirs",
    "select_files",
    "scan_day",
    "reset_cache",
]

#: 共享目录根的部署唯一入口（env，同 `IIMS_BASE_URL` 先例，不建表）。
#: 空/未设 = lite 数据源不存在，页面照旧只有 Doris。
ENV_LITE_DIR = "IIMS_NGX_LITE_DIR"

#: 单次扫描的墙钟上限（秒）。12–17 万行/天单趟 < 10s，60s 已是异常信号
#: （典型 = NFS hard mount 断连，read 永不返回）。
SCAN_TIMEOUT_SECONDS = 60.0

#: 日志主文件与轮转件命名（logrotate daily+compress 无 delaycompress → 轮转即 .gz）。
MAIN_FILENAME = "access.jsonl"
ROTATED_GLOB = "access.jsonl.*"


class LiteSourceError(RuntimeError):
    """lite 数据源失败（目录未配置 / 不可读 / 文件损坏 / 超时）。文案中文可操作。"""


class LiteUnavailable(LiteSourceError):
    """目录未配置或不可读——检查 env 与挂载。"""


class LiteScanTimeout(LiteSourceError):
    """扫描超墙钟上限——典型是挂载断连（read 永不返回）。"""


class LiteScanFailed(LiteSourceError):
    """文件级损坏（gzip / 解码 / 权限）。行级坏行不算这个——只计 parsed_errors。"""


@dataclass(frozen=True)
class LiteScan:
    """一次扫描的产物：finalize 行集（与 `log_query.fetch` 的 rows 同构）+ 诊断计数。"""

    rows: dict[str, list[dict[str, Any]]]
    parsed_errors: int
    files_scanned: int
    elapsed_ms: int
    cached: bool


# ---------------------------------------------------------------- 目录与文件选择


def base_dir() -> Path | None:
    """`IIMS_NGX_LITE_DIR` 指向的共享目录根；空/未设返回 None（lite 数据源不存在）。"""
    text = os.environ.get(ENV_LITE_DIR, "").strip()
    return Path(text) if text else None


def available() -> bool:
    """lite 数据源是否可用（env 已配置且目录存在）。路由层用它决定默认源与 chip。"""
    root = base_dir()
    return root is not None and root.is_dir()


def node_dirs(root: Path) -> list[Path]:
    """共享目录下的节点子目录（每台入口机一个；子目录名 = 节点维度）。

    目录枚举而非用户输入，无路径注入面；目录不可读 → LiteUnavailable。
    """
    try:
        return sorted(path for path in root.iterdir() if path.is_dir())
    except OSError as exc:
        raise LiteUnavailable(f"共享日志目录不可读：{root}，请检查挂载（{exc}）") from exc


def _open_text(path: Path) -> IO[str]:
    """按魔数选 gzip / 普通文本打开（轮转件即 .gz，主文件明文）；只读。

    `errors="replace"`：字节级解码损坏降级成坏行计数，不炸整个文件。
    """
    with path.open("rb") as head:
        magic = head.read(2)
    if magic == b"\x1f\x8b":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("r", encoding="utf-8", errors="replace")


def _probe_start_day(path: Path) -> str | None:
    """读首个非空行取文件起始日（`time` 前 10 位）；探测失败返回 None（保守纳入扫描）。"""
    try:
        with _open_text(path) as handle:
            for line in handle:
                if line.strip():
                    row = ngx_lite.parse_line(line)
                    return row["day"] if row else None
    except (OSError, ValueError, EOFError, zlib.error):
        return None
    return None


def select_files(node_dir: Path, day: date) -> list[Path]:
    """目标日应纳入扫描的文件：主文件 + 轮转件，按首行起始日 + mtime 终止日圈定。

    轮转件 mtime = 轮转时刻（≥ 数据终止日），拿它当上界是保守正确的；
    典型只命中主文件 + `.1.gz` 两个文件，不扫 14 天全量（设计稿 §4.2）。
    探测失败（NFS 抖动 / stat 失败）保守跳过该文件——扫描幂等，下次重扫补上。
    """
    candidates: list[Path] = []
    main = node_dir / MAIN_FILENAME
    if main.is_file():
        candidates.append(main)
    try:
        candidates.extend(
            sorted(path for path in node_dir.glob(ROTATED_GLOB) if path.is_file())
        )
    except OSError:
        pass
    picked: list[Path] = []
    for path in candidates:
        try:
            start_day_text = _probe_start_day(path)
            if start_day_text is not None and date.fromisoformat(start_day_text) > day:
                continue  # 文件里最早的数据都晚于目标日
            mtime_day = datetime.fromtimestamp(path.stat().st_mtime).date()
            if day > mtime_day:
                continue  # 文件最后写入早于目标日：不可能含目标日数据
        except (OSError, ValueError):
            continue
        picked.append(path)
    return picked


# ---------------------------------------------------------------- 扫描


def _scan_file(
    path: Path,
    agg: ngx_lite.DayAgg,
    day_iso: str,
    bounds_iso: tuple[str, str] | None = None,
) -> int:
    """扫一个文件喂聚合器，返回坏行计数。文件级损坏抛 OSError 系（调用方折成失败态）。

    首个非空行决定模式：`time` 是第一字段 → **前缀快速通道**（非目标日的行不做
    JSON 解析）；断言失败（格式漂移）→ 该文件退化为逐行全解析——前缀优化失效时
    正确性不受影响（设计稿 §4.2）。前缀通道里不以 `{"time":"` 开头的行不解析也不
    计坏行（无法区分"另一天的正常行"与"坏行"，解析它们就失去了快速通道的意义）。

    `bounds_iso`（可选）= 日内时间段过滤（2026-11-20，与 Doris `time >= ? AND time < ?`
    同语义）：完整 ISO 时间戳文本对（"YYYY-MM-DDTHH:MM:SS"），行原串可直接做字典序
    比较——edge_json 的 `+08:00` 后缀只影响同前缀行（更长串更大），首秒含、上界秒不含，
    与 datetime 比较逐秒一致。前缀快速通道不受影响：日级前缀先筛，时间段过滤在解析后。
    """
    parsed_errors = 0
    prefix = '{"time":"' + day_iso + "T"
    with _open_text(path) as handle:
        first_line: str | None = None
        for line in handle:
            if line.strip():
                first_line = line
                break
        prefix_mode = first_line is not None and first_line.startswith('{"time":"')
        if first_line is not None:
            row = ngx_lite.parse_line(first_line)
            if row is None:
                parsed_errors += 1
            elif row["day"] == day_iso and _in_bounds(row["time"], bounds_iso):
                agg.feed(row)
        if prefix_mode:
            for line in handle:
                if not line.startswith(prefix):
                    continue
                row = ngx_lite.parse_line(line)
                if row is None:
                    parsed_errors += 1
                elif _in_bounds(row["time"], bounds_iso):
                    agg.feed(row)
        else:
            for line in handle:
                row = ngx_lite.parse_line(line)
                if row is None:
                    if line.strip():
                        parsed_errors += 1
                    continue
                if row["day"] == day_iso and _in_bounds(row["time"], bounds_iso):
                    agg.feed(row)
    return parsed_errors


def _in_bounds(time_text: str, bounds_iso: tuple[str, str] | None) -> bool:
    """行时间是否落在日内时间段里（左闭右开；bounds 未给 = 不过滤）。

    ISO 串字典序 = 时间序（同日同格式行），与 Doris 侧 datetime 比较逐秒一致：
    首秒（`>=`）含、上界秒（`<`）不含；"12:31:00+08:00" > "12:31:00" 恰好实现上界排除。
    """
    return bounds_iso is None or bounds_iso[0] <= time_text < bounds_iso[1]


def _scan_uncached(
    day: date, bounds_iso: tuple[str, str] | None
) -> tuple[dict[str, list[dict[str, Any]]], int, int]:
    """一趟扫完所有节点的目标日文件（在常驻 daemon 线程里跑）。"""
    root = base_dir()
    if root is None:
        raise LiteUnavailable("共享日志目录未配置（环境变量 IIMS_NGX_LITE_DIR 为空）")
    nodes = node_dirs(root)
    if not nodes:
        raise LiteUnavailable(
            f"共享日志目录下没有节点子目录：{root}，请按「每台入口机一个子目录」检查"
        )
    day_iso = day.isoformat()
    agg = ngx_lite.DayAgg()
    parsed_errors = 0
    files_scanned = 0
    for node in nodes:
        for path in select_files(node, day):
            files_scanned += 1
            try:
                parsed_errors += _scan_file(path, agg, day_iso, bounds_iso)
            except LiteSourceError:
                raise
            except FileNotFoundError:
                files_scanned -= 1  # 扫描中途被轮走（logrotate 竞态）：跳过该文件
            except (OSError, ValueError, EOFError, zlib.error) as exc:
                raise LiteScanFailed(
                    f"日志文件不可读：{path}（{exc}），请检查共享目录挂载与文件完整性"
                ) from exc
    return ngx_lite.finalize(agg), parsed_errors, files_scanned


# 常驻 daemon 扫描线程（单 worker）：任务经队列串行，NFS hang 只滞留它自己。
_scan_queue: queue.Queue = queue.Queue()
_scan_thread: threading.Thread | None = None
_scan_thread_lock = threading.Lock()


def _ensure_scan_thread() -> None:
    global _scan_thread
    with _scan_thread_lock:
        if _scan_thread is not None and _scan_thread.is_alive():
            return
        _scan_thread = threading.Thread(
            target=_scan_worker_loop, name="ngx-lite-scan", daemon=True
        )
        _scan_thread.start()


def _scan_worker_loop() -> None:
    while True:
        day, bounds_iso, done = _scan_queue.get()
        try:
            done.put(_scan_uncached(day, bounds_iso))
        except BaseException as exc:  # noqa: BLE001 —— 结果通道必须收到，否则调用方只能等超时
            done.put(exc)


def _submit_scan(
    day: date, bounds_iso: tuple[str, str] | None, timeout: float
) -> tuple[dict[str, list[dict[str, Any]]], int, int]:
    done: queue.Queue = queue.Queue(maxsize=1)
    _ensure_scan_thread()
    _scan_queue.put((day, bounds_iso, done))
    try:
        result = done.get(timeout=timeout)
    except queue.Empty as exc:
        raise LiteScanTimeout(
            f"共享日志目录读取超时（>{timeout:g}s），请检查挂载是否断连：{base_dir()}"
        ) from exc
    if isinstance(result, BaseException):
        raise result
    return result


# ---------------------------------------------------------------- TTL 缓存


#: (day, bounds) → (写入时刻, 行集载荷)。day 被 `parse_gen_day` 的 30 天夹紧封顶、
#: bounds 是用户日内筛选（有限组合），key 空间有界。
_cache: dict[tuple[str, str, str], tuple[float, tuple[dict[str, list[dict[str, Any]]], int, int]]] = {}


def reset_cache() -> None:
    """清空 TTL 缓存（测试用；生产走纯 TTL 失效）。"""
    _cache.clear()


def _make_scan(
    payload: tuple[dict[str, list[dict[str, Any]]], int, int], *, elapsed_ms: int, cached: bool
) -> LiteScan:
    rows, parsed_errors, files_scanned = payload
    # 行集外层列表浅拷贝：缓存里的行集视为只读，防调用方误改（行 dict 不拷，装配层只读）。
    return LiteScan(
        rows={key: list(value) for key, value in rows.items()},
        parsed_errors=parsed_errors,
        files_scanned=files_scanned,
        elapsed_ms=elapsed_ms,
        cached=cached,
    )


def _bounds_to_iso(bounds: tuple[str, str] | None) -> tuple[str, str] | None:
    """`day_time_bounds` 的 "YYYY-MM-DD HH:MM:SS" 对 → ISO（空格换 T），供行原串比较。"""
    if bounds is None:
        return None
    return bounds[0].replace(" ", "T", 1), bounds[1].replace(" ", "T", 1)


def scan_day(
    day: date,
    *,
    bounds: tuple[str, str] | None = None,
    now: float | None = None,
) -> LiteScan:
    """扫描共享目录里目标日的全部节点日志，返回 finalize 行集（带 TTL 缓存）。

    - `bounds`（可选）= 日内时间段（`log_view.day_time_bounds` 的 "YYYY-MM-DD HH:MM:SS"
      对，含全天默认边界）；None = 不过滤（旧行为）。过滤语义与 Doris SQL 逐秒一致，
      见 `_in_bounds`；
    - TTL 复用 `log_query.LOG_CACHE_TTL`（env `IIMS_LOG_CACHE_TTL`），不新增第二个 env；
      缓存 key 含 bounds——不同筛选不串缓存，同一天的全天默认边界天然共享一条；
    - 命中缓存的请求 `elapsed_ms=0`、`cached=True`（没发生扫描，不冒充扫描耗时）；
    - 失败一律抛 `LiteSourceError` 子类（路由层折成 failed 态文案），**失败不缓存**；
    - 行级坏行不失败——计入 `parsed_errors`，由 collect 折进 warnings。
    """
    day_iso = day.isoformat()
    key = (day_iso, bounds[0], bounds[1]) if bounds else (day_iso, "", "")
    now_ts = time.time() if now is None else float(now)
    ttl = max(0.0, float(log_query.LOG_CACHE_TTL))
    cached_entry = _cache.get(key)
    if cached_entry is not None and now_ts - cached_entry[0] < ttl:
        return _make_scan(cached_entry[1], elapsed_ms=0, cached=True)

    started = time.perf_counter()
    payload = _submit_scan(day, _bounds_to_iso(bounds), SCAN_TIMEOUT_SECONDS)
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    _cache[key] = (now_ts, payload)
    return _make_scan(payload, elapsed_ms=elapsed_ms, cached=False)
