"""数据库指标快照（JSONL）：跨轮差分所需的「上一轮基线」读写。

纯函数模块：不依赖 Qt、不依赖任何数据库驱动，所有函数都收**显式 path**，
便于测试注入临时文件（AGENTS.md §2 第 3 条：会落盘的测试必须先重定向数据目录）。

用途：`Slow_queries` 是自实例启动以来的累计计数器（Prometheus 里的 counter），
单轮快照只能看到总数、看不出「近 5 分钟涨了多少」，必须跨轮差分。本模块负责把每轮
取值按行追加落盘，并在下一轮读出窗口内最近的一条作基线。

调用约定：**先 read_baseline、再 append_snapshot**（由 db_checkers 保证）——
顺序反了会让本轮自己成为自己的基线，增量恒为 0。
"""

from __future__ import annotations

import json
from pathlib import Path

__all__ = ["read_baseline", "append_snapshot"]


def read_baseline(
    path: Path | str,
    instance_name: str,
    *,
    now_ts: float,
    lookback_seconds: float,
    tail_lines: int,
) -> int | None:
    """读窗口内同实例最近一次的 slow_queries 基线；找不到返回 None。

    从文件末尾向前扫最多 ``tail_lines`` 行（追加是时序的，越靠后越新），取第一条
    「同实例 + ``ts >= now_ts - lookback_seconds``」的记录并立即返回。单行损坏、
    字段非法或实例不匹配的行一律跳过；文件不存在/不可读、没有任何合法基线时返回
    ``None``，**不抛异常**（调用方据此跳过「增量」这一项，不影响 verdict）。
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    lines = text.splitlines()
    if tail_lines > 0:
        lines = lines[-tail_lines:]
    cutoff = now_ts - lookback_seconds
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if str(record.get("instance") or "") != instance_name:
            continue
        ts = record.get("ts")
        value = record.get("slow_queries")
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            continue
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        if ts < cutoff:
            # 追加是时序的：本条已早于窗口，更靠前的只会更早，无需继续扫
            return None
        return int(value)
    return None


def append_snapshot(
    path: Path | str,
    instance_name: str,
    slow_queries: int,
    *,
    now_ts: float,
) -> None:
    """把本轮的 slow_queries 追加为一行 JSONL（UTF-8，一行一条）。

    追加而非改写：POSIX 的 O_APPEND 保证整行原子写，多写者交错也不会撕裂行。
    目录不存在时自动创建；任何 OSError 原样抛出，由调用方决定是否降级
    （db_checkers 会转成中文 messages，不影响 verdict）。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": float(now_ts),
        "instance": str(instance_name),
        "slow_queries": int(slow_queries),
    }
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
