"""命令行入口：在无图形界面环境下执行巡检并生成报告。

设计要点：
- 只依赖标准库与 iims.core，绝不 import PySide6：可在未安装 Qt、
  没有图形界面的 Linux 服务器（或 cron / CI）中直接运行；
- 复用 core.engine 巡检、core.report 落盘、core.share 分享，产出与桌面端一致；
- 退出码约定：0 全部正常；1 存在异常项；2 参数 / 配置 / 写入 / 分享失败，
  便于脚本与调度系统判断结果。

用法示例：
    iims                             # 按已配置清单巡检，输出 HTML 报告
    iims --project p-0001            # 巡检指定项目（默认用上次打开的项目）
    iims --storage-dir /data/iims    # 指定数据存储目录（配置与报告）
    iims -o /tmp/r                   # 输出到指定目录
    iims --targets ./targets.json --quiet
    iims --list-targets              # 仅查看本次将巡检的目标
    iims --share-feishu              # 生成后分享摘要到已配置的飞书群

注意：命令行**不校验登录密码**——密码只是桌面端的使用门槛，不能保护本机文件，
也不应阻塞 cron / CI。命令行也**不会写入**存储目录设置（只读地用桌面端保存的设置）。
详见 README。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from iims import version_string
from iims.core import config, engine, project_bundle, projects, report, share, storage
from iims.core.models import InspectionReport, Target

__all__ = ["main", "build_parser"]

#: 退出码：全部正常
EXIT_OK = 0
#: 退出码：存在异常项
EXIT_UNHEALTHY = 1
#: 退出码：参数 / 配置 / 写入 / 分享失败
EXIT_ERROR = 2

def build_parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="iims",
        description="智能巡检管理系统：命令行生成 HTML 报告（无需图形界面）。",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"iims {version_string()}",
    )
    parser.add_argument(
        "--list-targets",
        action="store_true",
        help="仅打印本次将巡检的目标后退出",
    )
    parser.add_argument(
        "-t",
        "--targets",
        metavar="FILE",
        help="目标清单 JSON 文件（默认读取已配置清单或内置默认项）",
    )
    parser.add_argument(
        "--project",
        metavar="SLUG",
        help="项目标识（默认使用上次打开的项目；无项目时按旧布局读取）",
    )
    parser.add_argument(
        "--storage-dir",
        metavar="DIR",
        help="数据存储目录（配置放 DIR/config、报告放 DIR/reports；默认用桌面端保存的设置）",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        metavar="DIR",
        help="报告输出目录（默认当前项目的报告目录，无项目时为 ~/Documents/巡检报告）",
    )
    parser.add_argument(
        "-c",
        "--concurrency",
        type=int,
        default=config.DEFAULT_CONCURRENCY,
        metavar="N",
        help=f"并发数（默认 {config.DEFAULT_CONCURRENCY}）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        metavar="SECONDS",
        help="覆盖每个目标的超时秒数",
    )
    parser.add_argument(
        "--share-feishu",
        action="store_true",
        help="生成后将报告摘要分享到飞书群",
    )
    parser.add_argument(
        "--webhook",
        metavar="URL",
        help="本次分享使用的飞书 Webhook（覆盖配置文件）",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="精简输出：仅打印报告文件路径",
    )

    bundle_group = parser.add_argument_group("项目配置包（导出/导入）")
    bundle_group.add_argument(
        "--export-projects",
        metavar="FILE",
        help="把项目导出为加密配置包（需配合 --project SLUG 或 --all）",
    )
    bundle_group.add_argument(
        "--import-projects",
        metavar="FILE",
        help="从配置包导入项目（默认新建；可用 --mode 指定覆盖/合并）",
    )
    bundle_group.add_argument(
        "--all",
        action="store_true",
        help="导出全部项目（与 --export-projects 搭配）",
    )
    bundle_group.add_argument(
        "--no-secrets",
        action="store_true",
        help="导出时不包含数据库密码与飞书 webhook",
    )
    bundle_group.add_argument(
        "--mode",
        choices=list(project_bundle.IMPORT_MODES),
        default="new",
        help="导入冲突处理：new（默认，总是新建）/ overwrite（整组替换）/ merge（按名称增量）",
    )
    return parser


class _PassphraseUnavailable(Exception):
    """拿不到配置包口令（非交互环境或两次输入不一致）。"""


def _read_passphrase(*, confirm: bool) -> str:
    """获取配置包口令：环境变量优先，其次 TTY 下交互输入。

    **刻意不接受命令行参数**：argv 在 `ps` 里对所有本机用户可见。
    """
    from_env = os.environ.get("IIMS_BUNDLE_PASSPHRASE")
    if from_env:
        return from_env
    if not sys.stdin.isatty():
        raise _PassphraseUnavailable(
            "未提供配置包口令：请设置环境变量 IIMS_BUNDLE_PASSPHRASE，"
            "或在终端里交互输入"
        )
    import getpass

    first = getpass.getpass("配置包口令：")
    if not first:
        raise _PassphraseUnavailable("口令不能为空")
    if confirm:
        again = getpass.getpass("再次输入口令：")
        if first != again:
            raise _PassphraseUnavailable("两次输入的口令不一致")
    return first


def _run_export(args, out, err) -> int:
    """导出配置包（`--export-projects`）。"""
    if args.all:
        selected = projects.load_projects()
    elif args.project:
        project = projects.get_project(args.project)
        if project is None:
            print(f"错误：项目不存在：{args.project}", file=err)
            return EXIT_ERROR
        selected = [project]
    else:
        print("错误：请用 --project SLUG 指定项目，或用 --all 导出全部项目", file=err)
        return EXIT_ERROR
    if not selected:
        print("错误：没有可导出的项目", file=err)
        return EXIT_ERROR

    try:
        passphrase = _read_passphrase(confirm=True)
    except _PassphraseUnavailable as exc:
        print(f"错误：{exc}", file=err)
        return EXIT_ERROR

    try:
        path = project_bundle.export_bundle(
            selected, args.export_projects,
            passphrase=passphrase, include_secrets=not args.no_secrets,
        )
    except (project_bundle.BundleError, OSError) as exc:
        print(f"错误：导出失败：{exc}", file=err)
        return EXIT_ERROR

    scope = "全部项目" if args.all else f"项目 {selected[0].name}"
    secrets = "不含凭据" if args.no_secrets else "含凭据（已加密）"
    print(f"已导出{scope}（{sum(1 for _ in selected)} 个，{secrets}）→ {path}", file=out)
    return EXIT_OK


def _run_import(args, out, err) -> int:
    """导入配置包（`--import-projects`）。"""
    path = args.import_projects
    try:
        header = project_bundle.peek_header(path)
    except (project_bundle.BundleError, OSError) as exc:
        print(f"错误：{exc}", file=err)
        return EXIT_ERROR

    passphrase = None
    if header.get("encrypted"):
        try:
            passphrase = _read_passphrase(confirm=False)
        except _PassphraseUnavailable as exc:
            print(f"错误：{exc}", file=err)
            return EXIT_ERROR

    try:
        bundle = project_bundle.read_bundle(path, passphrase=passphrase)
    except (project_bundle.BundleError, OSError) as exc:
        print(f"错误：{exc}", file=err)
        return EXIT_ERROR

    if not bundle.projects:
        print("错误：配置包里没有可导入的项目", file=err)
        return EXIT_ERROR

    plans = project_bundle.classify(bundle)
    modes = {plan.key: args.mode for plan in plans}     # 无冲突的项目会自动退回新建
    try:
        report = project_bundle.import_bundle(bundle, modes=modes)
    except (project_bundle.BundleError, OSError) as exc:
        print(f"错误：导入失败：{exc}", file=err)
        return EXIT_ERROR

    for project in report.created:
        print(f"  新建：{project.name}（{project.slug}）", file=out)
    for project in report.overwritten:
        print(f"  覆盖：{project.name}（{project.slug}）", file=out)
    for project in report.merged:
        print(f"  合并：{project.name}（{project.slug}）", file=out)
    print(report.summary(), file=out)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    """命令行入口，返回进程退出码。"""
    parser = build_parser()
    args = parser.parse_args(argv)

    # 数据存储目录：--storage-dir 显式给出时优先，否则用桌面端保存的设置；
    # 都没有则保持旧布局（配置在平台默认目录、报告在 ~/Documents/巡检报告）。
    if args.storage_dir:
        layout = storage.custom_layout(args.storage_dir)
        errors = storage.validate(layout)
        if errors:
            print("错误：数据存储目录不可用：" + "；".join(errors), file=sys.stderr)
            return EXIT_ERROR
        storage.apply(layout)
    else:
        saved = storage.load()
        if saved is not None:
            storage.apply(saved)

    # 配置包导出/导入是"管理动作"，不需要（也不应改动）当前项目作用域
    if args.export_projects:
        return _run_export(args, sys.stdout, sys.stderr)
    if args.import_projects:
        return _run_import(args, sys.stdout, sys.stderr)

    try:
        # 项目作用域是进程级全局：解析后设置，结束时复位（便于同进程内多次调用/测试）
        config.set_active_project(projects.resolve_active_slug(args.project))
    except projects.UnknownProjectError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        known = ", ".join(p.slug for p in projects.load_projects())
        print(f"可用项目：{known or '（无）'}", file=sys.stderr)
        return EXIT_ERROR
    try:
        if args.list_targets:
            return _list_targets(args)
        return _run_inspect(args)
    finally:
        config.set_active_project(None)


def _resolve_targets(targets_file: str | None) -> list[Target]:
    """按 --targets 指定文件或已配置清单读取目标列表。"""
    if targets_file:
        return config.load_targets_from(targets_file)
    return config.load_targets()


def _run_inspect(args, out=None, err=None) -> int:
    """执行一轮巡检并落盘报告。"""
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err

    if args.concurrency < 1:
        print("错误：--concurrency 必须大于等于 1", file=err)
        return EXIT_ERROR
    if args.timeout is not None and args.timeout <= 0:
        print("错误：--timeout 必须大于 0 秒", file=err)
        return EXIT_ERROR

    try:
        targets = _resolve_targets(args.targets)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"错误：读取目标清单失败：{exc}", file=err)
        return EXIT_ERROR

    if args.timeout is not None:
        for target in targets:
            target.timeout_seconds = args.timeout

    enabled = [t for t in targets if t.enabled]
    if not enabled:
        print("错误：没有已启用的巡检目标", file=err)
        return EXIT_ERROR

    if not args.quiet:
        print(f"开始巡检：{len(enabled)} 个目标，并发 {args.concurrency}", file=err)

    def on_progress(done: int, total: int, check) -> None:
        # 进度写 stderr，保持 stdout 只承载结果，便于脚本解析
        if not args.quiet:
            print(f"  [{done}/{total}] {check.target.name}", file=err)

    result = engine.run_inspection(
        targets, concurrency=args.concurrency, on_progress=on_progress
    )

    output_dir = Path(args.output_dir) if args.output_dir else config.reports_dir()
    project = projects.get_project(config.ACTIVE_PROJECT)
    written: list[Path] = []
    try:
        written.append(
            report.write_html_report(
                result,
                reports_dir=output_dir,
                project_name=project.name if project else "",
            )
        )
    except OSError as exc:
        print(f"错误：报告写入失败：{exc}", file=err)
        return EXIT_ERROR

    _print_result(result, written, quiet=args.quiet, out=out)

    if args.share_feishu:
        code = _share_to_feishu(written, args, out=out, err=err)
        if code != EXIT_OK:
            return code

    return EXIT_UNHEALTHY if result.fail_count() else EXIT_OK


def _print_result(
    result: InspectionReport, written: list[Path], *, quiet: bool, out
) -> None:
    """打印巡检结果与报告路径。"""
    if quiet:
        for path in written:
            print(path, file=out)
        return

    print("巡检完成", file=out)
    print(f"  目标数：{result.total()}", file=out)
    print(f"  正常：{result.ok_count()}", file=out)
    print(f"  异常：{result.fail_count()}", file=out)
    print(f"  证书预警：{result.warn_count()}", file=out)
    for path in written:
        print(f"  报告：{path}", file=out)
    if result.fail_count():
        print("异常明细：", file=out)
        for check in result.checks:
            if check.is_ok():
                continue
            detail = "；".join(check.messages) or "无详细信息"
            print(f"  - {check.target.name}（{check.target.url}）：{detail}", file=out)


def _share_to_feishu(written: list[Path], args, *, out, err) -> int:
    """把报告摘要分享到飞书群，返回退出码。"""
    source = next((p for p in written if p.suffix.lower() == ".html"), None)
    if source is None:
        print("错误：没有可用于分享的报告文件", file=err)
        return EXIT_ERROR

    webhook = (args.webhook or config.load_share_config().get("feishu_webhook", "")).strip()
    if not webhook:
        print(
            "错误：未配置飞书机器人 Webhook（可用 --webhook 指定，"
            "或在桌面端「分享设置」中配置）",
            file=err,
        )
        return EXIT_ERROR

    try:
        text = share.build_share_text(source)
        share.send_feishu_webhook(webhook, text)
    except share.ShareError as exc:
        print(f"错误：飞书分享失败：{exc}", file=err)
        return EXIT_ERROR

    if not args.quiet:
        print("已分享到飞书群", file=out)
    return EXIT_OK


def _list_targets(args, out=None, err=None) -> int:
    """打印本次生效的目标清单（每行：状态 <TAB> 名称 <TAB> URL）。"""
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    try:
        targets = _resolve_targets(args.targets)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"错误：读取目标清单失败：{exc}", file=err)
        return EXIT_ERROR
    for target in targets:
        state = "启用" if target.enabled else "停用"
        print(f"{state}\t{target.name}\t{target.url}", file=out)
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - 模块直接执行入口
    raise SystemExit(main())
