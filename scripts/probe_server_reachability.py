#!/usr/bin/env python3
"""S0 连通性探针：判断一台内网候选服务器能否作为巡检执行器。

背景：现有 CLI（``python -m iims.cli``）只跑 HTTP，**没有任何数据库代码路径**，
所以"用 CLI 跑一轮"验证不了数据库端口。本脚本把两类都覆盖：

1. HTTPS 目标：复用 ``core.checkers.check_target``（DNS → HTTP → 证书）；
2. 数据库实例：**只做 TCP 连通性**，不登录、不带凭据——S0 要回答的是
   "这台机器能不能到"，不是"口令对不对"。

只读：不主动写配置、不落盘报告；唯一的状态改动是临时切换项目，用完即还原。
默认遍历**所有**已登记项目：S0 出口标准是"46 个 HTTPS 全通"，而
``config.load_targets()`` 只读活动项目，只测一个项目会漏掉其余目标。
``--project`` 可只测一个项目，``--hosts`` 可临时补测任意 host:port。
"""

from __future__ import annotations

import argparse
import socket
import sys
from dataclasses import dataclass

from iims.core import config, db_config, projects
from iims.core.checkers import check_target

__all__ = [
    "ProbeRow",
    "tcp_probe",
    "probe_http",
    "probe_db",
    "summarize",
    "format_row",
    "main",
]


@dataclass
class ProbeRow:
    """一项探测结果。kind 取值 'http' | 'db' | 'tcp'；project 为空表示临时补测项。"""

    kind: str
    name: str
    endpoint: str
    reachable: bool
    detail: str
    project: str = ""


def tcp_probe(host: str, port: int, timeout: float = 5.0) -> tuple[bool, str]:
    """只做 TCP 连通性探测（不发送任何协议数据、不带凭据）。"""
    if not host:
        return False, "未配置主机"
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True, "TCP 可连接"
    except socket.timeout:
        return False, f"连接超时（{timeout:g}s）"
    except (OSError, ValueError) as exc:
        return False, f"连接失败：{exc}"


def probe_http(
    targets, *, project: str = "", on_row=None, _check=check_target, now=None
) -> list[ProbeRow]:
    """探测 HTTPS 目标；``_check`` 可注入以便离线测试，``on_row`` 用于即时打印进度。"""
    rows: list[ProbeRow] = []
    for target in targets:
        if not target.enabled:
            continue
        result = _check(target) if now is None else _check(target, now)
        if result.is_ok():
            detail = "正常（证书临期）" if result.warning else "正常"
        else:
            detail = "；".join(result.messages) or "不可用"
        row = ProbeRow("http", target.name, target.url, result.is_ok(), detail, project)
        rows.append(row)
        if on_row is not None:
            on_row(row)
    return rows


def probe_db(
    instances, *, project: str = "", on_row=None, _probe=tcp_probe, timeout: float = 5.0
) -> list[ProbeRow]:
    """探测数据库端口（仅 TCP）；``_probe`` 可注入以便离线测试，``on_row`` 用于即时打印进度。"""
    rows: list[ProbeRow] = []
    for instance in instances:
        if not instance.enabled:
            continue
        ok, detail = _probe(instance.host, instance.port, timeout)
        row = ProbeRow(
            "db", instance.name, f"{instance.host}:{instance.port}", ok, detail, project
        )
        rows.append(row)
        if on_row is not None:
            on_row(row)
    return rows


def summarize(rows: list[ProbeRow]) -> dict:
    """汇总：总数、可达数、不可达行。"""
    failed = [row for row in rows if not row.reachable]
    return {"total": len(rows), "ok": len(rows) - len(failed), "failed": failed}


def format_row(row: ProbeRow) -> str:
    """单行结果：``OK  [http] [项目] 名称  端点  详情``。

    单行而不是整表：整表要等所有行都探完才能算列宽，而探针必须**边跑边打印**
    （HTTP 失败目标共享的 check_target 会重试 3 次、每次间隔 5 秒，全程静默像卡死）。
    FAIL 前缀便于 grep，项目名前缀便于定位是哪个项目漏测。
    """
    project = f"[{row.project}] " if row.project else ""
    return (
        f"{'OK  ' if row.reachable else 'FAIL'} [{row.kind:4}] "
        f"{project}{row.name}  {row.endpoint}  {row.detail}"
    )


def _parse_hosts(text: str) -> list[tuple[str, int]]:
    """解析 ``host:port,host:port``；格式错误直接退出（宁可失败也不要静默漏测）。"""
    out: list[tuple[str, int]] = []
    for chunk in (text or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        host, _, port = chunk.rpartition(":")
        if not host or not port.isdigit():
            raise SystemExit(f"--hosts 格式应为 host:port，收到：{chunk}")
        out.append((host, int(port)))
    return out


def _select_projects(slug: str) -> list[str]:
    """确定要探测的项目：``--project`` 指定则只测它，否则测全部已登记项目。"""
    registered = [project.slug for project in projects.load_projects()]
    if not slug:
        return registered
    if slug not in registered:
        raise SystemExit(
            f"--project 指定的项目不存在：{slug}（已登记：{'、'.join(registered) or '无'}）"
        )
    return [slug]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="S0 连通性探针（只读，不落盘）")
    parser.add_argument("--timeout", type=float, default=5.0, help="TCP 连接超时秒数（默认 5）")
    parser.add_argument(
        "--hosts", default="", help="额外探测 host:port 列表，逗号分隔（如 10.0.0.5:3306）"
    )
    parser.add_argument(
        "--project", default="", help="只探测指定项目（默认探测全部已登记项目）"
    )
    parser.add_argument("--skip-http", action="store_true", help="跳过 HTTP 目标")
    parser.add_argument("--skip-db", action="store_true", help="跳过数据库端口")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    rows: list[ProbeRow] = []

    def _progress(row: ProbeRow) -> None:
        # 每探完一项立刻打印并 flush，否则几十秒到几分钟没有输出会被当成卡死
        print(format_row(row), flush=True)

    if not args.skip_http or not args.skip_db:
        slugs = _select_projects(args.project)
        if not slugs:
            print(
                "警告：没有已登记的项目（确认已导入项目配置，见 docs/dev/server-s0-probe.md）",
                file=sys.stderr,
            )
        previous = config.ACTIVE_PROJECT
        try:
            for slug in slugs:
                config.set_active_project(slug)
                print(f"—— 项目 {slug} ——", flush=True)
                if not args.skip_http:
                    targets = config.load_targets()
                    if not targets:
                        print(f"警告：项目 {slug} 没有 HTTP 目标", file=sys.stderr)
                    rows.extend(probe_http(targets, project=slug, on_row=_progress))
                if not args.skip_db:
                    rows.extend(
                        probe_db(
                            db_config.load_instances(),
                            project=slug,
                            on_row=_progress,
                            timeout=args.timeout,
                        )
                    )
        finally:
            # ACTIVE_PROJECT 是进程级全局：探完必须还原，别让本脚本污染调用方
            config.set_active_project(previous)

    for host, port in _parse_hosts(args.hosts):
        ok, detail = tcp_probe(host, port, args.timeout)
        row = ProbeRow("tcp", f"{host}:{port}", f"{host}:{port}", ok, detail)
        rows.append(row)
        _progress(row)

    stats = summarize(rows)
    print(f"\n合计 {stats['total']} 项：可达 {stats['ok']}，不可达 {len(stats['failed'])}")
    if stats["failed"]:
        print("不可达清单：")
        for row in stats["failed"]:
            print(f"  {format_row(row)}")
        return 1
    if not rows:
        print("S0 结论：没有探测到任何目标——这不是通过，请先导入项目配置。", file=sys.stderr)
        return 2
    print("S0 结论：全部可达 —— 这台机器可以作为巡检执行器。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
