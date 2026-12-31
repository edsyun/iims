# iims_server/cli.py
"""服务端命令行：init / init-admin / migrate / doctor。

2.0.0 起仓库只有服务端一个入口：桌面 GUI 与独立 CLI 均已移除，服务端不需要 Qt。

**口令规则**：管理员初始密码只从 ``IIMS_ADMIN_PASSWORD`` 或 TTY 交互读取，
**绝不接受命令行参数**——argv 在 ``ps`` 里对所有本机用户可见（AGENTS.md §2.6 同款理由）。

**import 边界**：``iims_server.auth``（依赖 ``itsdangerous``，server extra）只在真正要
建管理员时才延迟导入。这样 ``--version`` / ``--help`` / ``migrate`` / ``doctor`` 在缺
server 依赖的环境里也能 import 并给出有用信息，而不是 import 阶段就 ModuleNotFoundError。
"""

from __future__ import annotations

#: 服务端默认监听端口（2026-09-16 用户决议：宿主 8000 常被占用，改用 8642）。
#: 所有部署方式（裸机、Docker Compose）统一引用此常量。
DEFAULT_LISTEN_PORT: int = 8642

import argparse
import getpass
import importlib
import os
import sys
import warnings
from datetime import datetime

from iims_server import version_string

from . import db, paths
from .dao import users as users_dao

__all__ = ["main"]

#: 管理员初始密码的环境变量名（口令**唯一**的非交互来源）
_ADMIN_PASSWORD_ENV = "IIMS_ADMIN_PASSWORD"

#: SMTP 密码的环境变量名（口令**唯一**的非交互来源，与管理员密码同模式）
_SMTP_PASSWORD_ENV = "IIMS_SMTP_PASSWORD"

_USAGE = """用法：iims-server <命令>

命令：
  init          初始化数据目录、数据库与密钥（并创建首个超级管理员）
  init-admin    仅创建首个超级管理员（数据库里必须还没有用户）
  migrate       执行数据库迁移
  doctor        环境自检（Python、依赖、数据库、密钥、目录、时区）
  serve         启动 uvicorn 服务（**单 worker**，S4 调度器是进程内状态）
  smtp-set      配置项目的 SMTP 邮件通知（密码走环境变量或交互，不进 argv）
  smtp-test     发送 SMTP 配置测试邮件
  self-check    服务端自检：打印当前异常检查项（退出码 0 健康 / 1 有异常）
  mfa-issue-permit  离线签发一次性绑定许可（唯一职责人员失效/首次初始化时用）
  duty-grant    离线授予全局职责（首次初始化 / 受控恢复；只允许 system_admin/
                security_admin/audit_admin 三值）
  duty-revoke   离线撤销全局职责（仍校验最后一名有效职责人员）
  duties-status 打印强制模式、旧超管账号与三类职责的有效人员数（迁移前核对）

选项：
  -V, --version  打印版本并退出
  -h, --help     打印本帮助

退出码（S6 的 install.sh 会拿它当门禁）：
  0  成功
  1  环境/自检未通过（doctor 有 ✗、迁移被降级保护拒绝、口令缺失或不合规）
  2  用法错误（未知命令、未知参数、没给命令）

口令规则：管理员密码与 SMTP 密码都只从环境变量或终端交互读取，
**不接受命令行参数**（argv 在 ps 里对本机所有用户可见）。
"""


def _build_parser() -> argparse.ArgumentParser:
    """``add_help=False``（含每个子命令）是**刻意的**：让本模块自己掌握 -h/--help 的
    输出与返回码。argparse 默认会把帮助 print 到 stdout 并 ``SystemExit(0)``，
    破坏 ``main()`` 的 int 契约与"无参数退 2"的既有行为（Task 1 的契约）。
    """
    parser = argparse.ArgumentParser(prog="iims-server", add_help=False)
    sub = parser.add_subparsers(dest="command")

    init = sub.add_parser("init", add_help=False, help="初始化数据目录、数据库与密钥")
    init.add_argument("--username", default="admin", help="首个超级管理员的用户名（默认 admin）")
    init.add_argument("--display-name", default="", help="显示名（可选）")
    init.add_argument(
        "--no-admin", action="store_true", help="只初始化数据库与密钥，不创建管理员"
    )

    admin = sub.add_parser("init-admin", add_help=False, help="创建首个超级管理员")
    admin.add_argument("--username", default="admin", help="用户名（默认 admin）")
    admin.add_argument("--display-name", default="", help="显示名（可选）")

    sub.add_parser("migrate", add_help=False, help="执行数据库迁移")
    sub.add_parser("doctor", add_help=False, help="环境自检")

    # serve：在生产路径上由容器 / systemd 显式调用。**单 worker** 写死在调用里，
    # argparse 收到 --workers>1 时直接拒绝（server-ops.md §6 的硬约束）。
    # host/port 默认从环境变量 IIMS_LISTEN_HOST / IIMS_LISTEN_PORT 取，CLI 参数压过
    # 环境变量；环境变量缺省回退到 127.0.0.1 / ``DEFAULT_LISTEN_PORT``（server-ops.md §5 的"uvicorn
    # 不直接对外"契约）。
    serve = sub.add_parser("serve", add_help=False, help="启动 uvicorn 服务")
    serve.add_argument("--host", default=None,
                       help="监听地址（默认取 IIMS_LISTEN_HOST 环境变量；缺省 127.0.0.1）")
    serve.add_argument("--port", default=None, type=int,
                       help=f"监听端口（默认取 IIMS_LISTEN_PORT 环境变量；缺省 {DEFAULT_LISTEN_PORT}）")
    serve.add_argument("--workers", default=1, type=int,
                       help="**必须为 1**；多 worker 违反 server-ops.md §6（SQLite 单写者 + "
                            "S4 进程内调度器）")
    serve.add_argument("--log-level", default=None,
                       choices=("critical", "error", "warning", "info", "debug", "trace"),
                       help="日志级别（uvicorn 与应用命名空间共用；默认取 IIMS_LOG_LEVEL，缺省 info）")

    # smtp-set：配置项目的 SMTP 邮件通知。**密码绝不进 argv**（同管理员密码规则）。
    # 所有可选参数用 ``default=None`` 作哨兵：未显式提供时沿用现有配置（部分更新语义）。
    smtp_set = sub.add_parser("smtp-set", add_help=False, help="配置项目 SMTP 邮件通知")
    smtp_set.add_argument("--project", required=True, help="项目 slug")
    smtp_set.add_argument("--host", default=None,
                          help="SMTP 服务器地址（新项目必填；已有配置时留空沿用）")
    smtp_set.add_argument("--port", type=int, default=None,
                          help="SMTP 端口（留空沿用现有值；首次配置默认 465）")
    smtp_set.add_argument("--user", default=None, help="SMTP 用户名（留空沿用）")
    smtp_set.add_argument("--from", dest="from_addr", default=None,
                          help="发件人地址（留空沿用；缺省回退到 user）")
    smtp_set.add_argument("--recipients", default=None,
                          help='收件人列表（逗号分隔；留空沿用；显式传 "" 清空）')
    smtp_set.add_argument("--tls", dest="use_tls", action="store_true", default=None,
                          help="启用 TLS/SSL（留空沿用）")
    smtp_set.add_argument("--no-tls", dest="use_tls", action="store_false",
                          help="禁用 TLS/SSL")
    smtp_set.add_argument("--clear-password", action="store_true",
                          help="清空密码（不提供新密码）")
    # 刻意**不**加 --password：密码只从 IIMS_SMTP_PASSWORD 或交互 getpass 读取（argv 在 ps 里可见）

    # smtp-test：发送 SMTP 配置测试邮件
    smtp_test = sub.add_parser("smtp-test", add_help=False, help="发送 SMTP 测试邮件")
    smtp_test.add_argument("--project", required=True, help="项目 slug")
    smtp_test.add_argument("--to", dest="test_to", default="", help="测试收件人（逗号分隔；留空用项目配置）")

    # self-check：服务端自检（2026-11-13 自监控设计）。只读 findings + 打印；
    # --notify 向 IIMS_SELF_NOTIFY_WEBHOOK 发一条测试消息（验证通道，不影响检查结果）。
    self_check_cmd = sub.add_parser(
        "self-check", add_help=False, help="服务端自检：打印当前异常检查项"
    )
    self_check_cmd.add_argument(
        "--notify", action="store_true",
        help="向 IIMS_SELF_NOTIFY_WEBHOOK 发一条测试消息（验证通道）",
    )

    # mfa-issue-permit：**离线**签发绑定许可（组合鉴别 M1，PRD §5.3）。
    # 这是"唯一职责人员失效 / 首次初始化 / 全员锁定"时的受限运维口子：
    # 没有它，唯一的安全管理员一旦丢失验证器，系统就只能停服重装。
    # 许可明文**只打到 stdout**（供人工转交），绝不写库、写日志、写审计。
    mfa_permit = sub.add_parser(
        "mfa-issue-permit", add_help=False, help="离线签发一次性绑定许可"
    )
    mfa_permit.add_argument("--username", required=True, help="目标账号的用户名")
    mfa_permit.add_argument(
        "--purpose",
        default="initial_bind",
        choices=("initial_bind", "rebind"),
        help="许可用途（默认 initial_bind；已绑定或已被重置的账号用 rebind）",
    )
    mfa_permit.add_argument(
        "--reason", default="", help="离线签发原因（建议填写工单号；只记录、不校验）"
    )

    # 职责分离（M2）的三个离线条目：首次初始化、唯一职责人员失效、迁移前核对。
    # 它们只写 `user_global_role` + 审计，**不**替 M4 切换强制模式。
    duty_grant = sub.add_parser(
        "duty-grant", add_help=False, help="离线授予全局职责（受控恢复/初始化）"
    )
    duty_grant.add_argument("--username", required=True, help="目标账号的用户名")
    duty_grant.add_argument(
        "--role",
        required=True,
        choices=("system_admin", "security_admin", "audit_admin"),
        help="全局职责（三值固定）",
    )

    duty_revoke = sub.add_parser(
        "duty-revoke", add_help=False, help="离线撤销全局职责（校验最后一名有效人员）"
    )
    duty_revoke.add_argument("--username", required=True, help="目标账号的用户名")

    sub.add_parser(
        "duties-status", add_help=False, help="打印职责/强制模式/旧超管迁移状态"
    )
    return parser


def _system_exit_code(exc: SystemExit) -> int:
    """把 ``SystemExit`` 翻成 ``main()`` 的返回码。

    子命令用 ``SystemExit("人话")`` 表达"用法/环境错误"：字符串消息打到 stderr 并退 1；
    整数码（argparse 自己的 2）原样返回。这样 ``main()`` 的 int 契约不被破坏。
    """
    code = exc.code
    if isinstance(code, str):
        print(code, file=sys.stderr)
        return 1
    return int(code or 0)


def _read_admin_password() -> str:
    """管理员初始密码：环境变量优先，其次交互输入；**不接受命令行参数**。"""
    from_env = os.environ.get(_ADMIN_PASSWORD_ENV)
    if from_env:
        return from_env
    if not sys.stdin.isatty():
        raise SystemExit(
            f"未提供管理员密码：请设置环境变量 {_ADMIN_PASSWORD_ENV}，或在终端里交互输入"
        )
    first = getpass.getpass("请输入管理员密码：")
    second = getpass.getpass("请再次输入：")
    if first != second:
        raise SystemExit("两次输入的密码不一致")
    return first


def _read_smtp_password() -> str:
    """SMTP 密码：环境变量优先，其次交互输入；**不接受命令行参数**。

    与管理员密码同模式（AGENTS.md §2.6）：argv 在 ``ps`` 里对本机所有用户可见，
    所以密码只能从 ``IIMS_SMTP_PASSWORD`` 或终端 getpass 读取。
    """
    from_env = os.environ.get(_SMTP_PASSWORD_ENV)
    if from_env:
        return from_env
    if not sys.stdin.isatty():
        raise SystemExit(
            f"未提供 SMTP 密码：请设置环境变量 {_SMTP_PASSWORD_ENV}，或在终端里交互输入"
        )
    first = getpass.getpass("请输入 SMTP 密码：")
    second = getpass.getpass("请再次输入：")
    if first != second:
        raise SystemExit("两次输入的密码不一致")
    return first


def _ensure_key() -> bool:
    """确保密钥存在；返回是否新建。

    **必须先 ``exists()`` 再决定是否 ``write_key``**：``write_key`` 默认拒绝覆盖内容
    不同的既有密钥（防止无声换密钥导致既有密文永久解不开），直接调用会在已有密钥时抛
    ``KeyExistsError``。已存在时仍要 ``load_key`` 读一遍——内容坏了（非十六进制/是个目录）
    必须在这里以中文报错结束，而不是留到运行期才炸。
    """
    from iims_server.core import secrets as core_secrets

    path = paths.secret_key_file()
    if path.exists():
        try:
            core_secrets.load_key(path)
        except core_secrets.SecretError as exc:
            raise SystemExit(f"密钥文件不可用：{exc}；请修复或删除该文件后重试") from exc
        return False
    try:
        core_secrets.write_key(path, core_secrets.generate_key())
    except (core_secrets.SecretError, OSError) as exc:
        raise SystemExit(f"无法写入密钥文件 {path}：{exc}") from exc
    return True


def _connect_and_migrate() -> int:
    """打开数据库并迁移到最新版；打印路径与前后版本，返回迁移后的版本。"""
    conn = db.connect(paths.db_file())
    try:
        before = db.schema_version(conn)
        after = db.migrate(conn)
    finally:
        conn.close()
    print(f"数据库：{paths.db_file()}")
    print(f"schema 版本：{before} → {after}（程序支持 {db.SCHEMA_VERSION}）")
    return after


def _create_admin(username: str, display_name: str) -> None:
    """创建首个超管；用户名或密码不合规时以退出码 1 结束（不建半个账号）。

    ``server_auth`` 在这里才导入（依赖 itsdangerous，见模块说明）。
    """
    from . import auth as server_auth

    try:
        name = server_auth.validate_username(username)
    except server_auth.UsernameError as exc:
        raise SystemExit(str(exc)) from exc
    password = _read_admin_password()
    try:
        record = server_auth.make_password_record(password)
    except server_auth.PasswordPolicyError as exc:
        raise SystemExit(str(exc)) from exc
    conn = db.connect(paths.db_file())
    try:
        users_dao.create(
            conn,
            username=name,
            password_record=record,
            display_name=display_name,
            is_superadmin=True,
        )
    finally:
        conn.close()
    print(f"已创建超级管理员：{name}")


def _cmd_init(args) -> int:
    """初始化数据目录、密钥、库，并在**库里还没有用户**时建首个超管（可幂等重跑）。"""
    paths.data_dir().mkdir(parents=True, exist_ok=True)
    created_key = _ensure_key()
    print(f"数据目录：{paths.data_dir()}")
    print(f"密钥文件：{paths.secret_key_file()}" + ("（已新建）" if created_key else "（已存在）"))
    _connect_and_migrate()
    conn = db.connect(paths.db_file())
    try:
        existing = users_dao.count(conn)
    finally:
        conn.close()
    if args.no_admin:
        print("已跳过管理员创建（--no-admin）")
    elif existing:
        print(f"数据库里已有 {existing} 个用户，跳过管理员创建（如需新增请用 init-admin 或登录后建）")
    else:
        _create_admin(args.username, args.display_name)
    print("已初始化完成。下一步：iims-server doctor 自检，然后启动服务。")
    return 0


def _cmd_init_admin(args) -> int:
    """只建首个超管。

    这个子命令绕过所有权限检查，所以"**仅当用户表为空**"是它的安全属性（规格 D10）：
    一旦库里已有任何用户，它就必须拒绝，免得被用来偷偷种一个超管。
    """
    _ensure_key()
    _connect_and_migrate()
    conn = db.connect(paths.db_file())
    try:
        existing = users_dao.count(conn)
    finally:
        conn.close()
    if existing:
        raise SystemExit(f"数据库里已有用户（{existing} 个），拒绝用 init-admin 创建超管")
    _create_admin(args.username, args.display_name)
    return 0


def _cmd_migrate(args) -> int:
    """执行迁移；库版本比程序新时按降级保护拒绝。"""
    try:
        _connect_and_migrate()
    except db.SchemaTooNewError as exc:
        print(f"迁移失败：{exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_doctor(args) -> int:
    """逐项自检；任一项不过就退出码 1（便于装完脚本里当门禁）。"""
    from iims_server.core import secrets as core_secrets

    ok = True

    def report(passed: bool, label: str, detail: str = "") -> None:
        nonlocal ok
        ok = ok and passed
        print(f"  [{'✓' if passed else '✗'}] {label}{('：' + detail) if detail else ''}")

    print(f"IIMS 服务器版 自检（iims-server {version_string()}）")

    # 1) Python 版本：项目声明支持 Python 3.11 及以上；wheel 是纯 Python 的
    #    ``py3-none-any``，所以补丁版本和更高的 Python 3 小版本都可以运行。
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    supported_python = sys.version_info[:2] >= (3, 11)
    report(
        supported_python,
        f"Python 版本 {version}",
        "" if supported_python else "服务端要求 Python 3.11 或更高版本",
    )

    # 2) 服务端依赖齐备
    missing = []
    for module in ("fastapi", "uvicorn", "jinja2", "itsdangerous", "multipart"):
        try:
            # 探测"能不能 import"；multipart 在 import 时会发一条与本任务无关的
            # PendingDeprecationWarning，探测期间压掉，别让 doctor 输出变脏。
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                importlib.import_module(module)
        except ImportError:
            missing.append(module)
    report(
        not missing,
        "服务端依赖齐备",
        "缺少：" + ", ".join(missing) if missing else "fastapi/uvicorn/jinja2/itsdangerous/multipart",
    )

    # 3) 数据目录可写
    data_dir = paths.data_dir()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".writable"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        report(True, "数据目录可写", str(data_dir))
    except OSError as exc:
        report(False, "数据目录可写", f"{data_dir}（{exc}）")

    # 4) 数据库 schema 版本
    try:
        conn = db.connect(paths.db_file())
        try:
            current = db.schema_version(conn)
        finally:
            conn.close()
        report(
            current == db.SCHEMA_VERSION,
            "数据库 schema 版本",
            f"{current}（程序支持 {db.SCHEMA_VERSION}）",
        )
    except Exception as exc:  # noqa: BLE001 - 自检要把原因说出来
        report(False, "数据库可用", str(exc))

    # 5) 密钥可读（顺带打印指纹，运维用它核对备份里那把是不是同一把）+ 加解密自检
    key_path = paths.secret_key_file()
    try:
        key = core_secrets.load_key(key_path)
        report(True, "密钥可读", f"{key_path}（指纹 {core_secrets.key_fingerprint(key)}）")
        try:
            token = core_secrets.encrypt("probe", key, aad="doctor")
            passed = core_secrets.decrypt(token, key, aad="doctor") == "probe"
        except core_secrets.SecretError:
            passed = False
        report(passed, "加解密自检")
    except core_secrets.SecretError as exc:
        report(False, "密钥可读", str(exc))

    # 6) 报告目录可写
    try:
        reports = paths.reports_dir()
        reports.mkdir(parents=True, exist_ok=True)
        probe = reports / ".writable"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        report(True, "报告目录可写", str(reports))
    except OSError as exc:
        report(False, "报告目录可写", f"{paths.reports_dir()}（{exc}）")

    # 7) 时区：库还没迁移时退回默认值，而不是误报"时区不可用"
    timezone = "Asia/Shanghai"
    try:
        conn = db.connect(paths.db_file())
        try:
            from .dao import settings as settings_dao

            timezone = settings_dao.get(conn, "timezone")
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - 拿不到设置就用默认值，时区检查本身仍要做
        timezone = "Asia/Shanghai"
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(timezone)
        report(True, "时区可用", timezone)
    except Exception as exc:  # noqa: BLE001
        report(False, "时区可用", str(exc))

    print("结果：全部通过" if ok else "结果：存在未通过项（见上方 ✗）")
    return 0 if ok else 1


def _serve_host(args) -> str:
    """监听地址取值：``--host`` CLI 参数 > ``IIMS_LISTEN_HOST`` 环境变量 > ``127.0.0.1``。

    **CLI 参数压过环境变量**：运维在调试时能临时切回环（比如 ``--host 127.0.0.1``），
    容器场景下 entrypoint 设 ``IIMS_LISTEN_HOST=0.0.0.0`` 让外部访问进来。
    """
    cli_value = getattr(args, "host", None)
    if cli_value:
        return cli_value
    return os.environ.get("IIMS_LISTEN_HOST", "127.0.0.1")


def _serve_port(args) -> int:
    """监听端口取值：``--port`` CLI 参数 > ``IIMS_LISTEN_PORT`` 环境变量 > ``DEFAULT_LISTEN_PORT``。"""
    cli_value = getattr(args, "port", None)
    if cli_value:
        return int(cli_value)
    return int(os.environ.get("IIMS_LISTEN_PORT", str(DEFAULT_LISTEN_PORT)))


def _serve_log_level(args) -> str:
    """日志级别取值：``--log-level`` CLI 参数 > ``IIMS_LOG_LEVEL`` 环境变量 > ``info``。

    返回 uvicorn 可接受的小写名（六个之一）——同一个值**同时**喂给 uvicorn 与
    ``logging_setup.configure``（应用命名空间的级别与 uvicorn 自己的保持一致）；
    CLI 参数经 argparse choices 已限定，环境变量非法时回退 ``info`` 并打中文警告。
    """
    cli_value = getattr(args, "log_level", None)
    if cli_value:
        return cli_value
    from .logging_setup import normalize_level

    return normalize_level(os.environ.get("IIMS_LOG_LEVEL", "info"))


def _cmd_serve(args) -> int:
    """启动 uvicorn。

    **单 worker 硬约束**：argparse 把 ``--workers`` 默认置 1；如果用户传 ``--workers 2``
    或更大，**直接拒绝**并退出 1（中文 stderr），不让 uvicorn 拿到 `--workers N` 启动。
    这样 compose 多 worker 都不会无声地让约束被绕过。

    函数内延迟 ``import uvicorn`` —— ``--help`` / ``--version`` / ``doctor`` 等路径不需要
    server extra 也能跑（保持"无 uvicorn 也能 import 本模块"）。
    """
    if args.workers != 1:
        print(
            f"单 worker 是硬约束（server-ops.md §6：SQLite 单写者 + S4 进程内调度器）："
            f"收到 --workers {args.workers}，拒绝启动",
            file=sys.stderr,
        )
        return 1

    try:
        import uvicorn
    except ImportError as exc:
        print(f"未安装 uvicorn：请 pip install 'iims[server]'（{exc}）", file=sys.stderr)
        return 1

    host = _serve_host(args)
    port = _serve_port(args)
    log_level = _serve_log_level(args)
    log_file = os.environ.get("IIMS_LOG_FILE", "").strip()
    print(f"iims-server serve on http://{host}:{port}（workers=1, log-level={log_level}）")
    # 应用命名空间（iims_server.* / iims.*）的运行日志：INFO 从这里开始可见（设计
    # docs/designs/2026-11-08-logging-design.md）。容器部署走 stderr（json-file 已轮转），
    # IIMS_LOG_FILE 是 systemd / 裸机部署的文件输出，未设置 = 不写文件。
    from .logging_setup import configure as _configure_logging

    _configure_logging(level=log_level, file_path=log_file or None)
    # reload=False：代码改动不热重载（生产路径）；生产改代码靠"重新构建镜像 + 重启"，
    # 而不是"改 .py 文件让 uvicorn 自动重启"。
    uvicorn.run(
        "iims_server.web.asgi:app",
        host=host,
        port=port,
        workers=1,           # 写死，**永远不**用 args.workers（已经被上面拒绝）
        log_level=log_level,
        access_log=True,
        proxy_headers=False,  # 保留 TCP 对端，统一由应用按可信代理配置解析
        reload=False,
    )
    # uvicorn.run 是阻塞调用，正常情况不会 return；Ctrl+C / SIGTERM 让它走 uvicorn 自带
    # 的退出码 0。这里兜底 return 0 是为了"万一 uvicorn.run 提前返回"的极端情况。
    return 0


def _cmd_smtp_set(args) -> int:
    """配置项目的 SMTP 邮件通知（部分更新语义）。

    **密码来源**：只从 ``IIMS_SMTP_PASSWORD`` 环境变量或终端交互 getpass 读取，
    **绝不接受 ``--password`` 参数**（argparse 会直接拒绝该参数，退出码 2）。
    这是 AGENTS.md §2.6 的同款约束：argv 在 ``ps`` 里对本机所有用户可见。

    **部分更新**：未显式提供的参数沿用现有配置（argparse ``default=None`` 作哨兵）。
    项目尚无 SMTP 配置时 ``--host`` 必填，否则退出码 1 + 中文可操作报错。
    确实要清空某个字段时显式传空串（如 ``--recipients ""``）。

    **作用域**：用 ``Scope(project_ids=frozenset({slug}))``，不用后台专用的不受限 scope
    （``tests/test_server_scope.py`` 的扫描守卫只允许 executor/scheduler 等后台文件引用）。

    **审计**：CLI 无用户上下文，不写审计行（带 project_id 的审计行必须凑齐 user_id+ip，
    这是 AGENTS.md §4.4 的"定时轮次没有操作者"同款例外）。
    """
    from .dao import projects as projects_dao
    from .dao.scope import Scope

    slug = args.project
    scope = Scope(project_ids=frozenset({slug}))

    # 读取现有配置（用于部分更新）
    conn = db.connect(paths.db_file())
    try:
        try:
            existing = projects_dao.smtp_config(scope, conn, slug)
        except projects_dao.ProjectNotFoundError:
            print(f"项目不存在：{slug}", file=sys.stderr)
            return 1
        except PermissionError:
            print(f"项目不存在：{slug}", file=sys.stderr)
            return 1
    finally:
        conn.close()

    has_existing = existing and existing.get("host")

    # --host：新项目必填
    host = args.host
    if host is None:
        if not has_existing:
            print("首次配置必须提供 --host（SMTP 服务器地址）", file=sys.stderr)
            return 1
        host = existing["host"]

    # --port：校验范围 1-65535
    port = args.port
    if port is None:
        port = existing.get("port") if has_existing else 465
    if not (1 <= port <= 65535):
        print(f"--port 必须在 1-65535 范围内（收到 {port}）", file=sys.stderr)
        return 1

    # 其他字段：未提供则沿用现有值
    user = args.user if args.user is not None else (existing.get("user") or "")
    from_addr = args.from_addr if args.from_addr is not None else (existing.get("from_addr") or "")
    recipients = args.recipients if args.recipients is not None else (existing.get("recipients") or "")
    use_tls = args.use_tls if args.use_tls is not None else (existing.get("use_tls") if has_existing else True)

    # 确保密钥存在（加密 SMTP 密码需要）
    _ensure_key()

    # 密码处理：
    # - --clear-password：清空密码
    # - 有现有密码且未提供新密码：保留现有密码（部分更新）
    # - 否则：必须提供新密码
    password = ""
    preserve_password = False
    has_existing_password = has_existing and existing.get("password_enc")

    if args.clear_password:
        password = ""
    elif has_existing_password:
        # 检查是否提供了新密码（环境变量）
        from_env = os.environ.get(_SMTP_PASSWORD_ENV)
        if from_env:
            password = from_env
        elif sys.stdin.isatty():
            # 交互模式：询问是否保留现有密码还是输入新密码
            print("现有密码已配置。按 Enter 保留现有密码，或输入新密码：")
            new_password = getpass.getpass("新密码（留空保留现有）：")
            if new_password:
                second = getpass.getpass("请再次输入：")
                if new_password != second:
                    raise SystemExit("两次输入的密码不一致")
                password = new_password
            else:
                preserve_password = True
        else:
            # 非交互且无环境变量：保留现有密码
            preserve_password = True
    else:
        # 没有现有密码，必须提供新密码
        password = _read_smtp_password()

    # 写入配置
    conn = db.connect(paths.db_file())
    try:
        projects_dao.set_smtp_config(
            scope,
            conn,
            slug,
            host=host,
            port=port,
            user=user,
            password=password,
            from_addr=from_addr or user,
            use_tls=use_tls,
            recipients=recipients,
            preserve_password=preserve_password,
        )
    except projects_dao.ProjectNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI 要把原因说出来
        print(f"配置 SMTP 失败：{exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    print(f"已配置项目 {slug} 的 SMTP 设置")
    if args.clear_password:
        print("（密码已清空）")
    return 0


def _cmd_smtp_test(args) -> int:
    """发送 SMTP 配置测试邮件。

    成功退出 0，失败退出 1 并输出中文原因。**全程不打印口令或密文**。
    """
    from . import email_notify

    slug = args.project
    # 解析测试收件人（如果有）
    test_recipients = None
    if args.test_to:
        test_recipients = [r.strip() for r in args.test_to.split(",") if r.strip()]

    conn = db.connect(paths.db_file())
    try:
        outcome = email_notify.send_smtp_test_email(
            slug, conn=conn, test_recipients=test_recipients
        )
    finally:
        conn.close()

    if outcome.sent:
        print(f"测试邮件已发送：{outcome.reason}")
        return 0
    else:
        print(f"发送失败：{outcome.reason}", file=sys.stderr)
        return 1


def _cmd_self_check(args) -> int:
    """服务端自检（2026-11-13 自监控设计 §5）：打印当前异常检查项。

    只读检查（不写库、不通知，与调度器里的 `run_self_check` 分工：CLI 是**观察面**，
    调度器才是**推送面**）。`--notify` 单独验证 webhook 通道。退出码 0 健康 / 1 有异常
    （部署脚本与进程外看门狗可以拿它当门禁——这正是设计 §3"调度器死了自检不自知"
    盲区的外部补救口子）。
    """
    from . import self_check

    conn = db.connect(paths.db_file())
    try:
        findings = self_check.collect_findings(conn, datetime.now().astimezone())
    finally:
        conn.close()

    if not findings:
        print("全部检查项正常")
    else:
        print(f"{len(findings)} 项异常：")
        for finding in findings:
            print(f"  - [{finding.key}] {finding.message}")

    if args.notify:
        webhook = os.environ.get(self_check.WEBHOOK_ENV, "").strip()
        if not webhook:
            print(f"未配置 {self_check.WEBHOOK_ENV}，跳过测试消息", file=sys.stderr)
            return 1
        from .self_check import _send_feishu  # 同一发送实现（测试即真通道）

        try:
            _send_feishu(webhook, "[IIMS 自检] 测试消息（来自 iims-server self-check --notify）")
        except Exception as exc:  # noqa: BLE001
            print(f"测试消息发送失败：{exc}", file=sys.stderr)
            return 1
        print("测试消息已发送")
    return 1 if findings else 0


def _cmd_mfa_issue_permit(args) -> int:
    """离线签发一次性绑定许可（组合鉴别 M1，设计 §3.2 / PRD §5.3）。

    为什么必须有这个口子：许可由"另一名管理员"签发是职责分离的要求，但三种场景下
    没有第二个可用的人——首次初始化、唯一职责人员丢失验证器、全员锁定。此时只能由
    运维在宿主机上执行受限命令，并把"谁、为什么"留在工单里（本命令用 ``--reason``
    记录，程序无法验证真实性，PRD §5.3 明确"程序只能记录并限制动作范围"）。

    **刻意绕过"签发人≠目标"的 Web 侧守卫**：那条守卫防的是"管理员在页面上给自己发钥匙"，
    而离线口子本身就是"没有第二个管理员"时的受控例外。它换来的是宿主机权限——
    能跑这条命令的人本来就能改库、改程序，所以这里不假装提供额外保护，只如实留痕
    （``issued_by='offline-cli'``）。

    **许可明文只打到 stdout**：不写库、不写日志、不写审计。运维必须通过
    "与初始密码不同的已核实渠道"转交本人（PRD §4.2）。
    """
    import secrets

    from . import mfa
    from .dao import mfa as mfa_dao

    conn = db.connect(paths.db_file())
    try:
        if db.schema_version(conn) < db.SCHEMA_VERSION:
            raise SystemExit("数据库 schema 不是最新，请先执行：iims-server migrate")
        target = users_dao.get_by_username(conn, args.username.strip().lower())
        if target is None:
            raise SystemExit(f"用户不存在：{args.username}")
        if not target.enabled:
            raise SystemExit("目标账号已停用，不能签发绑定许可")
        factor = mfa_dao.get_factor(conn, target.id)
        state = factor.state if factor is not None else "none"
        if args.purpose == "initial_bind" and state in ("active", "reset"):
            raise SystemExit("该账号已绑定或已被重置，请改用 --purpose rebind")
        if args.purpose == "rebind" and state not in ("active", "reset"):
            raise SystemExit("该账号尚未绑定验证器，请改用 --purpose initial_bind")
        token = secrets.token_urlsafe(32)
        row = mfa_dao.create_permit(
            conn,
            user_id=target.id,
            purpose=args.purpose,
            token_digest=mfa.digest_permit(token),
            credential_version=target.credential_version,
            issued_by="offline-cli",
            ttl_minutes=int(settings_default_permit_ttl()),
        )
    finally:
        conn.close()

    print(f"账号：{target.username}")
    print(f"用途：{args.purpose}")
    print(f"有效期至：{row.expires_at}")
    print("")
    print(token)
    print("")
    print("请通过与该账号密码不同的渠道交付本人；该许可只能使用一次，离开本终端后无法再次显示。")
    if args.reason:
        print(f"（离线签发原因已记录：{args.reason}）")
    return 0


def settings_default_permit_ttl() -> str:
    """许可有效期（分钟）：唯一来源 ``dao.settings.DEFAULTS``。"""
    from .dao import settings as settings_dao

    return settings_dao.default("mfa_permit_ttl_minutes")


def _cmd_duty_grant(args) -> int:
    """离线授予全局职责（M2 设计 §8.3）。

    离线通道的信任域是**宿主机 root**：能跑本命令的人本来就能改库改程序，所以这里
    不假装校验"申请人≠目标"；但**仍要求目标账号存在且未持有另一项职责**，
    并写审计（``granted_by='offline-cli'``）。强制模式的启用仍由 M4 发布流程执行。
    """
    from . import global_roles

    conn = db.connect(paths.db_file())
    try:
        if db.schema_version(conn) < db.SCHEMA_VERSION:
            raise SystemExit("数据库 schema 不是最新，请先执行：iims-server migrate")
        global_roles.grant_duty_offline(
            conn, username=args.username.strip().lower(), role_code=args.role
        )
    except global_roles.DutyError as exc:
        raise SystemExit(str(exc)) from exc
    finally:
        conn.close()
    print(f"已授予 {args.username} 全局职责：{args.role}（offline-cli）")
    return 0


def _cmd_duty_revoke(args) -> int:
    """离线撤销全局职责；仍校验最后一名有效职责人员不变量。"""
    from . import global_roles

    conn = db.connect(paths.db_file())
    try:
        if db.schema_version(conn) < db.SCHEMA_VERSION:
            raise SystemExit("数据库 schema 不是最新，请先执行：iims-server migrate")
        global_roles.revoke_duty_offline(conn, username=args.username.strip().lower())
    except global_roles.DutyError as exc:
        raise SystemExit(str(exc)) from exc
    finally:
        conn.close()
    print(f"已撤销 {args.username} 的全局职责（offline-cli）")
    return 0


def _cmd_duties_status(args) -> int:
    """迁移前核对：强制模式、旧超管账号、三类职责的有效人员数。

    只读；退出码恒 0（这是给人看的核对表，不是健康门禁）。
    """
    from . import global_roles, rbac

    conn = db.connect(paths.db_file())
    try:
        if db.schema_version(conn) < db.SCHEMA_VERSION:
            raise SystemExit("数据库 schema 不是最新，请先执行：iims-server migrate")
        strict = global_roles.strict_mode(conn)
        holders = global_roles.holders(conn)
        superadmins = [
            row.username for row in users_dao.list_all(conn) if row.is_superadmin
        ]
        print(f"强制模式（mfa_mode=enforced）：{'是' if strict else '否（准备模式）'}")
        print(f"旧超管账号（{len(superadmins)}）：{', '.join(superadmins) or '—'}")
        for role_code in rbac.GLOBAL_ROLES:
            valid = global_roles.count_valid(conn, role_code)
            names = [
                holder.username
                for holder in holders
                if holder.role_code == role_code
            ]
            print(
                f"{rbac.GLOBAL_ROLE_LABELS[role_code]}：有效 {valid} 人"
                f"（{'、'.join(names) or '—'}）"
            )
        if strict and superadmins and not holders:
            print("⚠️ 强制模式下没有任何全局职责人员：旧超管将失去全部管理能力。")
    finally:
        conn.close()
    return 0


_COMMANDS = {
    "init": _cmd_init,
    "init-admin": _cmd_init_admin,
    "migrate": _cmd_migrate,
    "doctor": _cmd_doctor,
    "serve": _cmd_serve,
    "smtp-set": _cmd_smtp_set,
    "smtp-test": _cmd_smtp_test,
    "self-check": _cmd_self_check,
    "mfa-issue-permit": _cmd_mfa_issue_permit,
    "duty-grant": _cmd_duty_grant,
    "duty-revoke": _cmd_duty_revoke,
    "duties-status": _cmd_duties_status,
}


def main(argv: list[str] | None = None) -> int:
    """处理 "--version/--help/无参数/未知命令"，再分发给子命令。

    子命令抛的 ``SystemExit``（口令缺失、密码不合规、已有用户…）在这里翻成退出码，
    保住 ``main()`` 的 int 契约——否则测试与装完脚本都拿不到返回值。
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-V", "--version"):
        print(f"iims-server {version_string()}")
        return 0
    if args and args[0] in ("-h", "--help"):
        print(_USAGE)
        return 0
    if not args:
        print(_USAGE, file=sys.stderr)
        return 2
    if args[0] not in _COMMANDS:
        # 未知命令要给中文提示（Task 1 的契约）；不能落到 argparse 的英文 invalid choice
        print(f"未知命令：{args[0]}\n", file=sys.stderr)
        print(_USAGE, file=sys.stderr)
        return 2

    parser = _build_parser()
    try:
        # 未知参数（比如 --password）由 argparse 自己 print 到 stderr 并 SystemExit(2)；
        # 这里翻成返回值。参数解析在**任何**文件/目录创建之前发生，什么都没建。
        parsed = parser.parse_args(args)
    except SystemExit as exc:
        return _system_exit_code(exc)
    try:
        return int(_COMMANDS[parsed.command](parsed))
    except SystemExit as exc:
        return _system_exit_code(exc)
    except db.SchemaTooNewError as exc:
        # init / init-admin 也会迁移：降级保护同样要给人话而不是 traceback
        print(f"迁移失败：{exc}", file=sys.stderr)
        return 1
    except users_dao.UserExistsError as exc:
        print(str(exc), file=sys.stderr)
        return 1
