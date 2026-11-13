# iims_server/doris_pool.py
"""Doris 只读查询的连接池（日志分析 / 慢 SQL 实时审计共用）。

## 为什么需要它

实测（2026-11-13，本机 → 生产 Doris，PyMySQL 2.2.8）：

```
TCP 握手 4.2ms  |  完整建连 243ms（认证 + 会话初始化 238.8ms，占 98%）
建连 + 聚合查询 322ms  |  复用连接 + 聚合查询 65ms   → 池化省 79.9%
```

**瓶颈是建连，不是 SQL**。不加池的话，每次刷新页面都要付 243ms 的认证成本，
再叠加 `workers=1`（`cli.py:489` 写死）的线程池并发，很容易把整站拖住。

## 为什么不引第三方池

`DBUtils.PooledDB` / `SQLAlchemy` 都能省下这 ~200 行，代价是给一个数据源新增依赖，
破坏离线包瘦身（当前 28 wheel / 9.3 MB）与 `AGENTS.md §2.4`「以精简为荣」。
本模块只依赖标准库，且**不 import 任何数据库驱动**——驱动由调用方在 factory 里延迟导入。

## 三条硬约束（都来自实测，别改）

1. **一连接一时刻只归一个线程**。pymysql 连接非线程安全，而单 worker 下 FastAPI 的同步路由
   跑在约 40 线程的默认线程池里。用 `queue.Queue` 交接即可；**不要**用 `threading.local`
   （线程数 40 > 池大小 4，会建出 40 条连接，等于没池）。
2. **不依赖 `ping(reconnect=True)`**。pymysql 2.2.8 起该参数已 `DeprecationWarning`，
   且重连后 session 变量（如 `query_timeout`）会回默认值。本池的做法是「丢弃 + 重建」，
   重建走 factory，session 初始化由 factory 负责（见 `log_query.build_factory`）。
3. **探活要省着用**。`ping()` 实测 61ms，与一次真实查询同量级。只有闲置超过
   ``idle_ping_after``（默认 60s）才探，否则直接复用。

## 语义约定

- ``acquire()`` 是上下文管理器：正常退出归还，抛异常则按异常类型判断是否丢弃连接。
- ``run(fn)`` 封装「取连接 → 执行 → 归还」，并**对断连类异常自动重试一次**。
  本项目对 Doris 全是只读操作，重试安全；写操作不得使用本池。
- 拿不到连接**不排队硬等**：``acquire_timeout`` 到点抛 ``PoolBusyError``，
  让上层立刻回"当前查询繁忙"，而不是把请求挂在那里。
- ``close_all()`` 幂等；之后 ``acquire()`` 抛 ``PoolClosedError``。
  进程退出（uvicorn shutdown）时调用，避免在 Doris 侧留下半开会话。

## 凭据安全

池的 key 由调用方给（``get_pool(key, ...)``），**约定只含 host/port/user/database，绝不含密码**：
key 会进日志与 ``stats()``。密码只在 factory 闭包里，本模块从不接触。
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

__all__ = [
    "DorisPool",
    "PoolBusyError",
    "PoolClosedError",
    "get_pool",
    "acquire",
    "run",
    "invalidate",
    "close_all",
    "pool_stats",
    "is_disconnect",
    "POOL_SIZE",
    "ACQUIRE_TIMEOUT",
]

_logger = logging.getLogger(__name__)

#: 池大小。单 worker 场景下 4 足够：实测并发 4~12 时 Doris 侧无退化，
#: 而生产当前已有约 20 个会话，不宜再放大。
POOL_SIZE = max(1, int(os.environ.get("IIMS_DORIS_POOL_SIZE", "4")))

#: 取连接的最长等待。到点即"繁忙"，不把请求挂住。
ACQUIRE_TIMEOUT = float(os.environ.get("IIMS_DORIS_ACQUIRE_TIMEOUT", "2.0"))

#: 闲置多久才值得花 61ms 探活一次。
IDLE_PING_AFTER = float(os.environ.get("IIMS_DORIS_IDLE_PING_AFTER", "60"))

#: 连接寿命上限：主动轮换，规避中间网络设备回收长连接导致的"半死"状态。
MAX_LIFETIME = float(os.environ.get("IIMS_DORIS_MAX_LIFETIME", "1800"))

#: 视为"连接已不可用"的 errno。pymysql 的 2013/2006/2014/2015 是典型断链。
_DISCONNECT_CODES = frozenset({0, 2006, 2013, 2014, 2015})

#: 1105 是 Doris 的**通用**错误码，同一个码至少有两种完全相反的含义（实测 2026-11-13）：
#:
#: - ``Unknown thread id: 31905``——会话被 KILL，连接已废，必须丢弃；
#: - ``Query ... get result timeout, get result duration 985 ms``——查询超时，
#:   **连接仍然可用**（紧接着在同一连接上 ``SELECT 1`` 正常返回）。
#:
#: 一刀切判成断连的后果：每次查询超时都会丢掉一条好连接、再重试一次，
#: 把一次慢查询放大成两次——正是"超时不重试"这条设计要避免的事。所以按消息区分。
_AMBIGUOUS_CODE = 1105

#: 出现这些片段才说明 1105 是"连接没了"。
_DEAD_MARKERS = (
    "unknown thread id",
    "unknown thread",
    "session is closed",
    "connection reset",
    "broken pipe",
    "connection has been closed",
)

#: 只认这两类异常才算断连。SQL 语法错是 ``ProgrammingError``，不该触发重试。
_DISCONNECT_TYPES = frozenset({"OperationalError", "InterfaceError"})


class PoolBusyError(RuntimeError):
    """池已满且等待超时。上层应回"当前查询繁忙"，不是 500。"""


class PoolClosedError(RuntimeError):
    """池已关闭（进程退出中）。"""


def is_disconnect(exc: BaseException) -> bool:
    """异常是否表示"连接不可用"（可丢弃 + 重试）。

    按**类型名 + errno** 判断，不 import 驱动：`iims_server` 在没装 PyMySQL 的环境里
    也必须能导入本模块（假驱动测试就是这么跑的）。

    1105 需要看消息（见 ``_DEAD_MARKERS``）：Doris 用同一个码表示 KILL 和查询超时，
    后者连接是好的。
    """
    if type(exc).__name__ not in _DISCONNECT_TYPES:
        return False
    args = getattr(exc, "args", ())
    if not args:
        return True
    code = args[0]
    if not isinstance(code, int):
        return True
    if code == _AMBIGUOUS_CODE:
        text = " ".join(str(a) for a in args).lower()
        return any(marker in text for marker in _DEAD_MARKERS)
    return code in _DISCONNECT_CODES


#: 兼容旧调用点 / 测试用的私有别名（P1 时它还叫 `_is_disconnect`）。
_is_disconnect = is_disconnect


@dataclass
class _Slot:
    """连接 + 它的时间戳。元数据跟着连接走，避免用连接对象做 dict key。"""

    conn: Any
    created_at: float
    last_used: float
    pings: int = field(default=0)


class DorisPool:
    """固定大小、惰性建连、按需探活的只读连接池。

    Args:
        factory: 无参可调用，返回一个已建立且**已完成会话初始化**的连接
            （如 `SET query_timeout = 3`）。重建连接也走它，所以 session 变量不会丢。
        name: 日志里标识用（建议 ``"host:port/db"``），**不得含密码**。
        clock: 单调时钟，测试注入假时钟用。
    """

    def __init__(
        self,
        factory: Callable[[], Any],
        *,
        name: str = "",
        size: int = POOL_SIZE,
        acquire_timeout: float = ACQUIRE_TIMEOUT,
        idle_ping_after: float = IDLE_PING_AFTER,
        max_lifetime: float = MAX_LIFETIME,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if size < 1:
            raise ValueError("池大小至少为 1")
        self._factory = factory
        self._name = name or "doris"
        self._size = int(size)
        self._acquire_timeout = float(acquire_timeout)
        self._idle_ping_after = float(idle_ping_after)
        self._max_lifetime = float(max_lifetime)
        self._clock = clock

        self._idle: queue.Queue[_Slot] = queue.Queue(maxsize=self._size)
        self._lock = threading.Lock()
        self._closed = False

        #: 已占用名额（含借出中 + 空闲），上限 = size。建连失败要回滚，否则池会"假满"。
        self._created = 0
        self._creations = 0     # 真实建连次数（测试用"≤ size"证明池生效）
        self._reuses = 0
        self._busy = 0
        self._discarded = 0
        self._pings = 0

    # ---------- 借还 ----------

    @property
    def name(self) -> str:
        """数据源标识（``host:port/user/db``），不含密码。缓存 key 与日志都用它。"""
        return self._name

    @contextmanager
    def acquire(self) -> Iterator[Any]:
        """借一条连接；退出时归还，异常时按类型决定是否丢弃。"""
        slot = self._borrow()
        broken = False
        try:
            yield slot.conn
        except BaseException as exc:  # 含 KeyboardInterrupt：一律先标记再抛
            broken = is_disconnect(exc)
            raise
        finally:
            self._give_back(slot, broken=broken)

    def run(self, fn: Callable[[Any], Any]) -> Any:
        """取连接执行 ``fn(conn)``；断连类异常自动换新连接重试一次。

        只读语义：本池不支持事务，重试不会造成重复写入。

        ⚠️ 这里**刻意不用** ``with self.acquire()``：一旦在本方法内把异常吃掉，
        ``acquire`` 的 ``except`` 就看不到它，``broken`` 永远是 ``False``，坏连接会被
        当成好连接还回池子、下一次请求继续用它失败（实测过，症状是"每个请求都慢
        243ms 且随机报 2013"）。借还逻辑必须在本方法内直写。
        """
        for attempt in (1, 2):
            slot = self._borrow()
            broken = False
            try:
                return fn(slot.conn)
            except BaseException as exc:
                broken = is_disconnect(exc)
                if attempt == 1 and broken:
                    _logger.warning(
                        "doris_pool[%s] 连接失效，换新连接重试一次：%s: %s",
                        self._name, type(exc).__name__, exc,
                    )
                else:
                    raise
            finally:
                self._give_back(slot, broken=broken)
        raise AssertionError("unreachable")  # pragma: no cover

    # ---------- 内部 ----------

    def _borrow(self) -> _Slot:
        deadline = self._clock() + self._acquire_timeout
        while True:
            # 先判关闭：close_all 与 borrow 并发时，队列里可能还有残留连接，
            # 不能在"已关闭"之后还把它们借出去（借出后归还时才关，等于延迟泄漏）。
            with self._lock:
                if self._closed:
                    raise PoolClosedError(f"连接池已关闭（{self._name}）")
            slot = self._pop_idle()
            if slot is not None:
                if self._usable(slot):
                    with self._lock:
                        self._reuses += 1
                    return slot
                self._discard(slot)
                continue

            if self._reserve_slot():
                try:
                    conn = self._factory()
                except BaseException:
                    self._release_slot()   # 建连失败必须归还名额
                    raise
                now = self._clock()
                with self._lock:
                    self._creations += 1
                return _Slot(conn=conn, created_at=now, last_used=now)

            remain = deadline - self._clock()
            if remain <= 0:
                with self._lock:
                    self._busy += 1
                raise PoolBusyError(
                    f"数据源查询繁忙（{self._name}，池大小 {self._size}，等待超过 "
                    f"{self._acquire_timeout:.1f}s），请稍后重试"
                )
            slot = self._pop_idle(timeout=remain)
            if slot is None:
                with self._lock:
                    self._busy += 1
                raise PoolBusyError(
                    f"数据源查询繁忙（{self._name}，池大小 {self._size}），请稍后重试"
                )
            if self._usable(slot):
                with self._lock:
                    self._reuses += 1
                return slot
            self._discard(slot)

    def _pop_idle(self, timeout: float = 0.0) -> _Slot | None:
        try:
            if timeout and timeout > 0:
                return self._idle.get(timeout=timeout)
            return self._idle.get_nowait()
        except queue.Empty:
            return None

    def _usable(self, slot: _Slot) -> bool:
        """连接还能用吗：未关闭、未超寿命、闲置过久则探活一次。"""
        if getattr(slot.conn, "open", True) is False:
            return False
        now = self._clock()
        if now - slot.created_at > self._max_lifetime:
            return False
        if now - slot.last_used > self._idle_ping_after:
            try:
                slot.conn.ping(reconnect=False)
                slot.pings += 1
                with self._lock:
                    self._pings += 1
            except Exception as exc:
                _logger.info(
                    "doris_pool[%s] 探活失败，丢弃该连接：%s: %s",
                    self._name, type(exc).__name__, exc,
                )
                return False
        return True

    def _give_back(self, slot: _Slot, *, broken: bool) -> None:
        slot.last_used = self._clock()
        closed = False
        with self._lock:
            closed = self._closed
        if broken or closed or getattr(slot.conn, "open", True) is False:
            self._discard(slot)
            return
        try:
            self._idle.put_nowait(slot)
        except queue.Full:      # 理论上不会：名额守恒
            self._discard(slot)

    def _discard(self, slot: _Slot) -> None:
        try:
            slot.conn.close()
        except Exception:       # 关闭失败不影响名额回收
            pass
        with self._lock:
            self._discarded += 1
        self._release_slot()

    def _reserve_slot(self) -> bool:
        with self._lock:
            if self._closed:
                raise PoolClosedError(f"连接池已关闭（{self._name}）")
            if self._created >= self._size:
                return False
            self._created += 1
            return True

    def _release_slot(self) -> None:
        with self._lock:
            if self._created > 0:
                self._created -= 1

    # ---------- 运维 ----------

    def close_all(self) -> None:
        """关闭所有空闲连接并标记池关闭；借出中的连接在归还时关闭。幂等。"""
        with self._lock:
            self._closed = True
        while True:
            slot = self._pop_idle()
            if slot is None:
                break
            self._discard(slot)

    def stats(self) -> dict[str, int | str]:
        """给日志 / 测试 / 健康检查用。不含任何凭据。"""
        with self._lock:
            return {
                "name": self._name,
                "size": self._size,
                "created": self._created,
                "idle": self._idle.qsize(),
                "creations": self._creations,
                "reuses": self._reuses,
                "busy": self._busy,
                "discarded": self._discarded,
                "pings": self._pings,
                "closed": int(self._closed),
            }


# ---------- 模块级注册表（按数据源分池） ----------

_pools: dict[str, DorisPool] = {}
_registry_lock = threading.Lock()


def get_pool(key: str, factory: Callable[[], Any], **kwargs: Any) -> DorisPool:
    """取（或首次创建）某个数据源的池。

    ``key`` 约定为 ``"host:port/user/database"``，**不得含密码**——它会进日志。
    ``factory`` 只在首次创建时生效；后续调用传了也忽略（连接已复用）。
    凭据轮换需要重建时调用 ``invalidate(key)``。
    """
    with _registry_lock:
        pool = _pools.get(key)
        if pool is None:
            pool = DorisPool(factory, name=key, **kwargs)
            _pools[key] = pool
            _logger.info("doris_pool 已创建：%s（size=%s）", key, pool.stats()["size"])
        return pool


@contextmanager
def acquire(key: str, factory: Callable[[], Any], **kwargs: Any) -> Iterator[Any]:
    """便捷入口：``with acquire(key, factory) as conn: ...``"""
    with get_pool(key, factory, **kwargs).acquire() as conn:
        yield conn


def run(key: str, factory: Callable[[], Any], fn: Callable[[Any], Any], **kwargs: Any) -> Any:
    """便捷入口：取连接执行 ``fn(conn)``，断连自动重试一次。"""
    return get_pool(key, factory, **kwargs).run(fn)


def invalidate(key: str) -> None:
    """关闭并移除某个池（凭据变更、实例删除时调用）。"""
    with _registry_lock:
        pool = _pools.pop(key, None)
    if pool is not None:
        pool.close_all()


def close_all() -> None:
    """关闭全部池。进程退出（uvicorn shutdown 事件）时调用。"""
    with _registry_lock:
        pools = list(_pools.values())
        _pools.clear()
    for pool in pools:
        pool.close_all()


def pool_stats() -> list[dict[str, int | str]]:
    """全部池的快照，供健康检查 / 排障日志使用。"""
    with _registry_lock:
        pools = list(_pools.values())
    return [p.stats() for p in pools]
