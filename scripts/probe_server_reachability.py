#!/usr/bin/env python3
"""S0 连通性探针：判断一台内网候选服务器能否作为巡检执行器。

背景：现有 CLI（``python -m iims.cli``）只跑 HTTP，**没有任何数据库代码路径**，
所以"用 CLI 跑一轮"验证不了数据库端口。本脚本把两类都覆盖：

1. HTTPS 目标：复用 ``core.checkers.check_target``（DNS → HTTP → 证书）；
2. 数据库实例：**只做 TCP 连通性**，不登录、不带凭据——S0 要回答的是
   "这台机器能不能到"，不是"口令对不对"。

只读（大原则）：不写报告、不改配置。唯一可能落盘的是 ``projects.load_projects()`` 对缺
``project_id`` 的老注册表做一次幂等补齐；唯一的状态改动是临时切换项目，用完即还原。
默认遍历**所有**已登记项目：S0 出口标准是"46 个 HTTPS 全通"，而
``config.load_targets()`` 只读活动项目，只测一个项目会漏掉其余目标。
一个项目都没登记时（旧版布局：数据目录根下直接放 ``targets.json``）改为探测根作用域，
而不是拒绝探测——配置就在眼前，拒测会给出错误结论。
``--project`` 可只测一个项目，``--hosts`` 可临时补测任意 host:port。
"""

from __future__ import annotations

import argparse
import socket
import sys
from dataclasses import dataclass
from pathlib import Path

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


def format_row(row: ProbeRow, *, detail: str | None = None) -> str:
    """单行结果：``OK  [http] [项目] 名称  端点  详情``。

    单行而不是整表：整表要等所有行都探完才能算列宽，而探针必须**边跑边打印**
    （HTTP 失败目标共享的 check_target 会重试 3 次、每次间隔 5 秒，全程静默像卡死）。
    FAIL 前缀便于 grep，项目名前缀便于定位是哪个项目漏测。

    ``detail`` 可覆盖行里的详情：汇总清单用 ``_compact_detail()`` 压过的版本。
    """
    project = f"[{row.project}] " if row.project else ""
    return (
        f"{'OK  ' if row.reachable else 'FAIL'} [{row.kind:4}] "
        f"{project}{row.name}  {row.endpoint}  {row.detail if detail is None else detail}"
    )


def _compact_detail(detail: str, limit: int = 160) -> str:
    """把重试噪声压成一行——汇总清单要能一眼看完。

    进度行仍打印完整详情（那是诊断的原始记录）；``check_target`` 会把每次重试都拼进
    messages（"第 1 次尝试失败：…，5 秒后重试...；…；接口异常（3 次尝试均失败）：…"），
    46 个失败目标照抄一遍就是几万字符，清单反而没人看。最后一段才是结论。
    """
    text = (detail or "").strip()
    if "；" in text:
        text = text.rsplit("；", 1)[-1].strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _parse_hosts(text: str) -> list[tuple[str, int]]:
    """解析 ``host:port,host:port``；格式错误直接退出（宁可失败也不要静默漏测）。"""
    out: list[tuple[str, int]] = []
    for chunk in (text or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        host, _, port = chunk.rpartition(":")
        if host.startswith("[") and host.endswith("]"):
            # IPv6 字面量写成 [::1]:3306；方括号只是分隔符，strip 掉才能交给 create_connection
            host = host[1:-1]
        if not host or not port.isdigit():
            raise SystemExit(f"--hosts 格式应为 host:port，收到：{chunk}")
        out.append((host, int(port)))
    return out


def _select_projects(slug: str) -> list[str]:
    """确定要探测的作用域：返回 slug 列表，**空串表示不切项目、探测当前/根作用域**。

    ``--project`` 指定则只测它（未登记直接报错，显式点名的目标不允许静默回退）；
    未指定且已有登记项目则测全部；一个都没登记时回退为 ``[""]``——旧版布局把
    ``targets.json`` 直接放在数据目录根下，此时配置可用，不能拒绝探测。
    """
    registered = [project.slug for project in projects.load_projects()]
    if slug:
        if slug not in registered:
            raise SystemExit(
                f"--project 指定的项目不存在：{slug}（已登记：{'、'.join(registered) or '无'}）"
            )
        return [slug]
    return registered or [""]


def _scope_header(label: str, *, http_total: int | None, db_total: int | None) -> str:
    """作用域表头：标签 + 本轮实际会探测的启用目标数。

    ``None`` 表示该腿被 ``--skip-*`` 跳过。项目缺 ``targets.json`` 时 core 会静默回退到
    46 个内置目标，把启用数写在表头上，操作者一眼能看出"这个项目在探内置清单"。
    """
    counted = [value for value in (http_total, db_total) if value is not None]
    if counted and sum(counted) == 0:
        detail = "没有启用中的目标"
    else:
        parts = []
        if http_total is not None:
            parts.append(f"HTTP {http_total}")
        if db_total is not None:
            parts.append(f"DB {db_total}")
        detail = "将探测 " + " / ".join(parts)
    return f"—— {label}（{detail}）——"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="S0 连通性探针（不写报告、不改配置；唯一可能落盘的是 projects.json 的幂等 project_id 补齐）"
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        help="TCP/DB 连接超时秒数（默认 5；仅影响 TCP/DB 端口；HTTP 目标用各自配置的超时）",
    )
    parser.add_argument(
        "--hosts", default="", help="额外探测 host:port 列表，逗号分隔（如 10.0.0.5:3306）"
    )
    parser.add_argument(
        "--project", default="", help="只探测指定项目（默认探测全部已登记项目；无登记项目则探根作用域）"
    )
    parser.add_argument(
        "--data-dir",
        default="",
        help="指定数据目录（默认用本机平台默认目录）。**候选机上强烈建议显式指定**："
        "探针启动行会打印实际读取的目录，但平台默认目录可能正好有一份陈旧配置，"
        "那会让你探到一批不相干的目标。",
    )
    parser.add_argument("--skip-http", action="store_true", help="跳过 HTTP 目标")
    parser.add_argument("--skip-db", action="store_true", help="跳过数据库端口")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    if args.data_dir:
        data_dir = Path(args.data_dir).expanduser()
        if not data_dir.is_dir():
            # 硬失败：目录不存在时 core 会回退到 46 个内置目标，那等于静默探错东西
            raise SystemExit(f"--data-dir 指向的目录不存在或不是目录：{data_dir}")
        # 探针读两处路径持有者（就是 AGENTS.md §2 第 3 条列出的那一对），必须一起改，
        # 否则会出现"按旧目录取数据库实例、按新目录取 HTTP 目标"的半生效状态。
        config.DATA_DIR = data_dir
        db_config.DATA_DIR = data_dir

    rows: list[ProbeRow] = []

    def _progress(row: ProbeRow) -> None:
        # 每探完一项立刻打印并 flush，否则几十秒到几分钟没有输出会被当成卡死
        print(format_row(row), flush=True)

    if not args.skip_http or not args.skip_db:
        slugs = _select_projects(args.project)
        print(
            f"S0 探针：读取数据目录 {config.DATA_DIR}；将探测 {len(slugs)} 个作用域"
            f"（{'、'.join(slug or '根作用域' for slug in slugs)}）。"
            "每个不可达 HTTP 目标约 10 秒（重试 3 次、间隔 5 秒），整轮可能数分钟。",
            flush=True,
        )
        previous = config.ACTIVE_PROJECT
        try:
            for slug in slugs:
                if slug:
                    config.set_active_project(slug)
                # 空 slug = 旧版布局：不切项目，保持 ACTIVE_PROJECT 原值探根作用域
                targets = [] if args.skip_http else config.load_targets()
                instances = [] if args.skip_db else db_config.load_instances()
                print(
                    _scope_header(
                        f"项目 {slug}" if slug else "旧版布局（根作用域）",
                        http_total=None if args.skip_http else sum(t.enabled for t in targets),
                        db_total=None if args.skip_db else sum(i.enabled for i in instances),
                    ),
                    flush=True,
                )
                if not args.skip_http:
                    rows.extend(probe_http(targets, project=slug, on_row=_progress))
                if not args.skip_db:
                    rows.extend(
                        probe_db(instances, project=slug, on_row=_progress, timeout=args.timeout)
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
            # 清单里压掉重试噪声：几万字符的清单等于没有清单（进度行仍有完整详情）
            print(f"  {format_row(row, detail=_compact_detail(row.detail))}")
        return 1
    if not rows:
        # 这是本轮运行的结论（不是警告），必须走 stdout，否则 `> log` 会把它丢掉
        if args.skip_http and args.skip_db:
            # 两条腿都被跳过时根本没读配置，别说"已检查…作用域"（那是假话）
            print(
                "S0 结论：没有可探测的目标（HTTP 与 DB 都被 --skip-* 跳过，也没给 --hosts）。"
                "这不是通过。"
            )
        else:
            print(
                "S0 结论：没有探测到任何目标——已检查已登记项目与根作用域"
                f"（{config.DATA_DIR}/targets.json）。这不是通过。"
            )
        return 2
    print("S0 结论：全部可达 —— 这台机器可以作为巡检执行器。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
