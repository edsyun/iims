# iims_server/web/routes_db_tools.py
"""数据库结构对比工具的路由（**只读**：不执行任何变更）。

路由表（spec §7.1）：

| 方法 | 路径 | 能力 |
| --- | --- | --- |
| GET | ``/projects/{project_id}/db-tools`` | ``VIEW_REPORTS``（表单 + 已保存脚本） |
| GET | ``/projects/{project_id}/db-tools/databases`` | ``VIEW_REPORTS``（库下拉的 JSON） |
| GET | ``/projects/{project_id}/db-tools/compare`` | ``VIEW_REPORTS``（只读对比） |
| POST | ``/projects/{project_id}/db-tools/scripts`` | ``EDIT_PROJECT`` + CSRF（落盘） |
| GET | ``/projects/{project_id}/db-tools/scripts/{filename}`` | ``VIEW_REPORTS``（下载） |

为什么对比用 GET：只读、可刷新、可分享（spec D9）；唯一的写动作是 POST + CSRF。
为什么落盘时**重新对比**而不是接收客户端回传的 SQL：否则"把任意 SQL 写进项目目录"
就成了用户可控输入（spec §7.1）。

**只读铁律（spec §9.1）**：本模块对**被对比的库**只调
``snapshot.list_databases`` / ``snapshot.read_snapshot`` / ``snapshot.read_create_table``
三条入口，它们只发 ``SELECT`` / ``SHOW``。这里**不存在** ``execute`` / ``commit`` /
连接对象，也没有任何 DDL/DML 执行路径；落盘（``artifacts.write_script``）只写本机
报告目录。Task 14 的保存/下载路由同样只"重新对比一次 + 写本机文件"。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse

from iims_server.core.db_models import DbInstance as CoreDbInstance

from .. import paths, rbac, secretstore
from ..dao import audit as audit_dao
from ..dao import instances as instances_dao
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from ..db_tools import artifacts, snapshot
from ..db_tools.diff import IgnoreOptions, diff_snapshots
from ..db_tools.sqlgen import MANUAL_LABELS, ScriptMeta, render_sql
from ..models import DbInstance, User, as_core_instance
from . import deps
from .rendering import render

router = APIRouter()

_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
_REQUIRE_EDIT = [Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))]

#: 连库失败的**原文**只进服务端日志：页面只给收敛过的中文原因（见 `_connect_failure_reason`）。
#: 沿用 `app.py` / `secretstore` 的既有取舍——不为一次兜底引入日志基建，"没人配置 logging
#: 时静默、配置了就出得来"，未配置时 WARNING 经 `logging.lastResort` 落 stderr。
_logger = logging.getLogger(__name__)

#: 「这个库在实例上看不到」的统一补救措辞。**一处定义、两处使用**：库名权威清单校验与
#: `_connect_failure_reason` 的 `LookupError` 分支。分开写两遍迟早会给出不同建议，而用户
#: 看到的差别只是"到底该刷新还是该重选"这种本该一致的废话。
_REPICK_DATABASE = "不存在或已改名，请刷新库列表后重选"


class _SecretKeyUnavailable(RuntimeError):
    """主密钥不可读；**消息本身就是面向用户的中文说明**，可以原样进页面。

    单独成类是为了让调用方能把它（"环境没配好"）与驱动异常（"连不上库"）分开处理：
    前者原样透出，后者必须经 `_connect_failure_reason` 收敛掉原文。
    """


def _connect_failure_reason(exc: BaseException, action: str) -> str:
    """连库/查库失败 → **中文、可操作、不含凭据**的一句话（spec §9.3 / §10）。

    为什么不能写成 ``f"...：{exc}"``：PyMySQL 的异常原文形如
    ``(2003, "Can't connect to MySQL server on '10.0.0.1'")``，认证失败形如
    ``(1045, "Access denied for user 'u'@'10.0.0.2' (using password: YES)")``——
    主机名、端口、用户名都在里面。对比页是给"能看报告"的人看的，把内网拓扑与账号名
    顺手送出去不是这个功能的必要代价。所以这里**只按关键词分类，原文一律丢弃**
    （原文已经进了服务端日志，见各调用点的 `_logger.warning`）。

    收敛风格照 `core.db_checkers._describe_error`（spec §9.3 指定的先例），但**不拼接
    `{exc}`**——那正是这条守卫要挡的东西。
    """
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    if "timeout" in name or "timed out" in text or "timeout" in text:
        return f"{action}失败：连接超时，请检查数据库地址、端口与网络是否可达"
    if "access denied" in text or "authentication" in text or "auth" in name:
        return f"{action}失败：账号认证未通过，请在「数据库巡检」页核对用户名与口令"
    if "refused" in name or "refused" in text:
        return f"{action}失败：连接被拒绝，请确认数据库已启动且端口正确"
    # `read_snapshot` 对"实例上看不到这个库"抛的是中文 ``LookupError``（消息含"看不到数据库"），
    # 于是驱动原文的 MySQL 1049（"Unknown database"）根本轮不到——两条必须落到同一条补救。
    # `type(exc) is LookupError` 刻意用精确类型而不是 `isinstance`：`KeyError` / `IndexError`
    # 也是 `LookupError` 的子类，把它们认成"库不存在"会把内部 bug 伪装成用户操作问题。
    if "看不到数据库" in text or "unknown database" in text or type(exc) is LookupError:
        return f"{action}失败：目标库{_REPICK_DATABASE}"
    if "unknown" in text and "column" in text:
        return f"{action}失败：目标实例版本过旧或结构不兼容，请确认 MySQL 版本"
    return f"{action}失败：无法访问数据库，请检查实例配置、账号权限与网络连通性"


def _redirect(request: Request, path: str) -> RedirectResponse:
    """写操作成功后的 303（POST → GET，避免刷新重复提交）。"""
    return RedirectResponse(deps.context_url(request, path), status_code=303)


def _not_found(request: Request):
    """统一 404 页（与 `routes_projects` 同款：越权/不存在字节一致）。"""
    response = render(request, "404.html")
    response.status_code = 404
    return response


def _flags(params) -> IgnoreOptions:
    """三个忽略开关：只看**是否等于 "1"**（未勾选时浏览器根本不发这个字段）。"""
    return IgnoreOptions(
        comments=params.get("ignore_comments", "") == "1",
        auto_increment=params.get("ignore_auto_increment", "") == "1",
        charset=params.get("ignore_charset", "") == "1",
    )


def _mysql_instances(scope: Scope, conn: sqlite3.Connection, slug: str) -> list[DbInstance]:
    """下拉里的候选实例：项目的全部实例里**只留 kind='mysql'** 且已启用的（spec §7.2）。"""
    return [item for item in instances_dao.list_for_project(scope, conn, slug)
            if item.kind == "mysql" and item.enabled]


def _mysql_row(scope: Scope, conn: sqlite3.Connection, slug: str,
               instance_id: str) -> DbInstance | None:
    """按 id 取实例行；**不存在 / 跨项目 / 不是 MySQL** 一律 ``None``（调用方转 404）。

    三种失败走同一个判据：跨项目的 id 与不存在的 id 对外字节一致（与 `routes_instances`
    同一口径，没有存在性 oracle）。空 id 也返回 None——"没选"由调用方自己给中文提示。
    """
    if not instance_id:
        return None
    row = instances_dao.get(scope, conn, slug, instance_id)
    if row is None or row.kind != "mysql":
        return None
    return row


def _core_instance(row: DbInstance, master_key: bytes, slug: str) -> CoreDbInstance:
    """解密口令并折成 core 模型（照 `executor._load_items` 的既定口径）。

    明文只活在这一行的生命周期里：不进日志、不进审计、不进模板。
    """
    return as_core_instance(
        row, secretstore.decrypt_secret(row.password_enc, master_key, record_id=row.id,
                                        project_id=slug)
    )


def _require_key() -> bytes:
    key = secretstore.load_master_key()
    if key is None:
        raise _SecretKeyUnavailable(
            "密钥不可读（IIMS_SECRET_KEY_PATH 指向的密钥文件缺失或损坏），请联系管理员"
        )
    return key


def _load_databases(rows: dict[str, DbInstance], slug: str) -> tuple[dict[str, list[str]], str]:
    """按实例 id 取可见库列表；失败时返回 ``({}, 中文原因)``——**不抛**。

    密钥不可读与网络不通对用户是同一种处境（这次看不到库列表），而且页面其余部分
    （已保存脚本、表单）照常能用；所以这里降级成原因文案，不把整页变成 500。
    失败原因一律经 `_connect_failure_reason` 收敛（原文只进服务端日志）。
    """
    try:
        key = _require_key()
    except _SecretKeyUnavailable as exc:
        _logger.warning("读取数据库列表失败（密钥不可读）：%s", exc)
        return {}, str(exc)
    databases: dict[str, list[str]] = {}
    for instance_id, row in rows.items():
        try:
            databases[instance_id] = list(snapshot.list_databases(_core_instance(row, key, slug)))
        except Exception as exc:               # noqa: BLE001 - 连库失败一律转中文原因
            _logger.warning("读取数据库列表失败（实例 %s）：%s", instance_id, exc)
            return {}, _connect_failure_reason(exc, "读取数据库列表")
    return databases, ""


def _instance_options(rows: list[DbInstance]) -> list[dict[str, str]]:
    """下拉用的**展示投影**：只留 id / name / system / kind。

    为什么不把 `DbInstance` 行整个交给模板：行里带着 `password_enc`，而
    `rendering.render` 的契约是"密码/密文/密钥永不进入上下文"（见该模块 docstring）；
    模板实际只读 id 与 name，多带一个密文字段就是给将来"顺手 {{ item.password_enc }}"
    留口子。投影在**进入上下文之前**完成，模板拿到的对象里根本没有那个字段。
    """
    return [{"id": item.id, "name": item.name, "system": item.system, "kind": item.kind}
            for item in rows]


def _page_context(request, project, scope, conn, *, values=None, error="", result=None):
    """对比页的上下文（表单 + 已保存脚本 [+ 结果]）。"""
    instances = _mysql_instances(scope, conn, project.slug)
    return {
        "active": "projects",
        "project": project,
        "instances": _instance_options(instances),
        "values": values or {},
        "error": error,
        "result": result,
        "scripts": artifacts.list_scripts(project.slug),
        "manual_labels": MANUAL_LABELS,
        "can_edit": rbac.can(
            getattr(request.state, "user", None), rbac.Capability.EDIT_PROJECT,
            project_id=project.slug, roles=getattr(request.state, "roles", None) or {},
        ),
    }


@router.get("/projects/{project_id}/db-tools", dependencies=_REQUIRE_VIEW)
def db_tools_page(
    request: Request,
    project_id: str,
    source_instance: str = Query(""),
    target_instance: str = Query(""),
    source_db: str = Query(""),
    target_db: str = Query(""),
    ignore_comments: str = Query(""),
    ignore_auto_increment: str = Query(""),
    ignore_charset: str = Query(""),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """对比页：表单 + 已保存脚本列表。带了实例参数就把库下拉填好（无 JS 也能用）。

    三个 ``ignore_*`` 与两个 ``*_db`` 也一并收进来：「刷新库列表」是同一个 GET 表单提交的，
    不接受它们就会在刷新时把用户已经选好的忽略项与库名重置掉（表单里明明带着这几个字段）。
    ``*_db`` 只是**回显**，权威与否由后面的对比路由按刚列出来的库清单判定。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    values = {
        "source_instance": source_instance, "target_instance": target_instance,
        "source_db": source_db, "target_db": target_db,
        "ignore_comments": ignore_comments, "ignore_auto_increment": ignore_auto_increment,
        "ignore_charset": ignore_charset,
    }
    rows: dict[str, DbInstance] = {}
    for instance_id in dict.fromkeys(item for item in (source_instance, target_instance) if item):
        row = _mysql_row(scope, conn, project.slug, instance_id)
        if row is None:
            return _not_found(request)
        rows[instance_id] = row
    databases, error = _load_databases(rows, project.slug)
    return render(request, "db_tools.html",
                  **_page_context(request, project, scope, conn, values=values, error=error),
                  databases=databases)


@router.get("/projects/{project_id}/db-tools/databases", dependencies=_REQUIRE_VIEW)
def db_tools_databases(
    request: Request,
    project_id: str,
    instance: str = Query(""),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """库下拉的 JSON 源（页面的 `onchange` 用它；没有 JS 时走页面自身的 GET 回退）。

    实例不存在/跨项目/非 MySQL ⇒ **404**（与其余路由一致，无存在性 oracle）；
    连库失败 ⇒ 200 + ``ok=False`` + 原因（"看不见库"是运行时处境，不是"实例不存在"）。

    404 用 ``PlainTextResponse`` 而**不是** `_not_found()` 的 HTML 404 页：这是 JSON 接口，
    该用调用方能解析的媒体类型回话（照 `routes_monitoring` 的
    ``/monitoring/api/assets/{ip}`` 先例）。附带好处是它因此**不会**被页面扫描护栏
    （``test_server_projects_isolation``）判成"会渲染页面的 GET 路由"——否则要么给扫描清单
    塞一个必须真连库才 200 的 URL，要么白白多一条豁免。

    **刻意不写审计**：它是页面的从属请求、一次对比会产生多次，而且什么都没改（spec §7.3）。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return PlainTextResponse("项目不存在或无权访问", status_code=404)
    row = _mysql_row(scope, conn, project.slug, instance)
    if row is None:
        return PlainTextResponse("数据库巡检不存在或不属于本项目", status_code=404)
    databases, error = _load_databases({instance: row}, project.slug)
    if error:
        return JSONResponse({"ok": False, "databases": [], "reason": error})
    return JSONResponse({"ok": True, "databases": databases.get(instance, []), "reason": ""})


def _run_compare(rows: dict[str, DbInstance], slug: str, *, source_instance, source_db,
                 target_instance, target_db, ignore) -> tuple:
    """抓两个快照 → 算差异 → 需要时补 `SHOW CREATE TABLE`。返回 ``(diff, source, create_sql)``。

    `rows` 由调用方（路由）已经查好并通过 404 校验，所以这里**只做编排**，不再碰
    `scope`/`conn`——"哪些实例不可见"只有一处判据。
    """
    key = _require_key()
    source_core = _core_instance(rows[source_instance], key, slug)
    # 同实例两个库：**只连一次**（spec §4.4）——用同一个 core 实例对象读两次即可，
    # `read_snapshot` 自己负责开关连接。
    if source_instance == target_instance:
        target_core = source_core
    else:
        target_core = _core_instance(rows[target_instance], key, slug)

    source = snapshot.read_snapshot(source_core, source_db)
    target = snapshot.read_snapshot(target_core, target_db)
    diff = diff_snapshots(source, target, ignore=ignore)

    create_sql: dict[str, str] = {}
    for name in diff.only_in_source:
        try:
            create_sql[name] = snapshot.read_create_table(source_core, source_db, name)
        except Exception:                      # noqa: BLE001 - 单表取不到只降级，不毁整轮
            continue
    return diff, source, create_sql


@router.get("/projects/{project_id}/db-tools/compare", dependencies=_REQUIRE_VIEW)
def db_tools_compare(
    request: Request,
    project_id: str,
    source_instance: str = Query(""),
    source_db: str = Query(""),
    target_instance: str = Query(""),
    target_db: str = Query(""),
    ignore_comments: str = Query(""),
    ignore_auto_increment: str = Query(""),
    ignore_charset: str = Query(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """执行对比并渲染（**只读**，无副作用）；写一条 `compare_db_schema` 审计。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    values = {
        "source_instance": source_instance, "source_db": source_db,
        "target_instance": target_instance, "target_db": target_db,
        "ignore_comments": ignore_comments, "ignore_auto_increment": ignore_auto_increment,
        "ignore_charset": ignore_charset,
    }
    ignore = _flags(values)

    def _fail(message: str, databases: dict[str, list[str]] | None = None):
        """错误页。``databases`` **能拿到就原样带回**——库列表刚刚取成功，
        没道理因为对比出错就把两个下拉清空（用户还得重新点一遍刷新）。"""
        return render(request, "db_tools.html",
                      **_page_context(request, project, scope, conn, values=values,
                                      error=message),
                      databases=databases or {})

    if not (source_instance and source_db and target_instance and target_db):
        return _fail("请先选好基准库与待改库")
    rows: dict[str, DbInstance] = {}
    for instance_id in dict.fromkeys((source_instance, target_instance)):
        row = _mysql_row(scope, conn, project.slug, instance_id)
        if row is None:
            return _not_found(request)
        rows[instance_id] = row

    databases, list_error = _load_databases(rows, project.slug)
    if list_error:
        return _fail(list_error, databases)
    # **用户可控库名的权威校验**：`source_db` / `target_db` 接下来会进 `read_snapshot`
    # （参数化，安全）与 `read_create_table`（``SHOW CREATE TABLE `{db}`.`{table}```，
    # 原始反引号插值）。只读保证就压在这一刀上：不在**刚才取到的**可见库清单里 ⇒ 直接
    # 判错、一次 `read_snapshot` 都不发（用例用计数器钉着）。库名来自请求，所以文案
    # 不回显它以外的任何东西。
    for instance_id, database in ((source_instance, source_db),
                                  (target_instance, target_db)):
        if database not in databases.get(instance_id, []):
            return _fail(f"数据库「{database}」{_REPICK_DATABASE}", databases)
    try:
        diff, source, create_sql = _run_compare(
            rows, project.slug,
            source_instance=source_instance, source_db=source_db,
            target_instance=target_instance, target_db=target_db, ignore=ignore,
        )
    except _SecretKeyUnavailable as exc:       # 环境没配好：消息本身就是中文说明
        return _fail(str(exc), databases)
    except Exception as exc:                   # noqa: BLE001 - 连库/查询失败 → 中文原因页
        _logger.warning("结构对比失败（项目 %s）：%s", project.slug, exc)
        return _fail(_connect_failure_reason(exc, "结构对比"), databases)

    meta = ScriptMeta(
        project_name=project.name,
        source_label=f"{rows[source_instance].name} / {source_db}",
        target_label=f"{rows[target_instance].name} / {target_db}",
        generated_at=_now(),
        ignore=ignore,
    )
    script = render_sql(diff, source, meta=meta, create_sql=create_sql)

    audit_dao.record(
        conn, action="compare_db_schema", user_id=user.id, object_type="project",
        object_id=project.slug, project_id=project.slug,
        detail={"source_instance": source_instance, "source_db": source_db,
                "target_instance": target_instance, "target_db": target_db,
                "ignore": {"comments": ignore.comments,
                           "auto_increment": ignore.auto_increment,
                           "charset": ignore.charset},
                "counts": diff.counts, "notes": len(diff.notes),
                "statements": script.count(";")},
        ip=deps.client_ip(request),
    )
    return render(request, "db_tools.html",
                  **_page_context(request, project, scope, conn, values=values,
                                  result={"diff": diff, "script": script, "meta": meta,
                                          "source_db": source_db, "target_db": target_db}),
                  databases=databases)


@router.post("/projects/{project_id}/db-tools/scripts", dependencies=_REQUIRE_EDIT)
def db_tools_save_script(
    request: Request,
    project_id: str,
    source_instance: str = Form(""),
    source_db: str = Form(""),
    target_instance: str = Form(""),
    target_db: str = Form(""),
    ignore_comments: str = Form(""),
    ignore_auto_increment: str = Form(""),
    ignore_charset: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """把变更脚本落盘到 `reports/<slug>/`（`EDIT_PROJECT` + CSRF）。

    **重新对比一次**而不是接收客户端回传的 SQL：否则"把任意 SQL 写进项目目录"就成了
    用户可控输入（spec §7.1）。成本可以忽略（每库 4 条批量查询）。

    落盘**只写本机** `reports/<slug>/`：对比走的仍是 `_run_compare` 那三条只读入口
    （`SELECT` / `SHOW`），不碰被对比的库（spec §9.1）。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    values = {
        "source_instance": source_instance, "source_db": source_db,
        "target_instance": target_instance, "target_db": target_db,
        "ignore_comments": ignore_comments, "ignore_auto_increment": ignore_auto_increment,
        "ignore_charset": ignore_charset,
    }
    ignore = _flags(values)

    # 先把选中的实例解析出来：失败页也要能把库下拉填回去（否则用户一报错就丢了上下文）。
    rows: dict[str, DbInstance] = {}
    for instance_id in dict.fromkeys(item for item in (source_instance, target_instance) if item):
        row = _mysql_row(scope, conn, project.slug, instance_id)
        if row is None:
            return _not_found(request)
        rows[instance_id] = row

    def _fail(message: str):
        databases, _ = _load_databases(rows, project.slug)
        return render(request, "db_tools.html",
                      **_page_context(request, project, scope, conn, values=values,
                                      error=message),
                      databases=databases)

    if not (source_instance and source_db and target_instance and target_db):
        return _fail("请先选好基准库与待改库")

    try:
        diff, source, create_sql = _run_compare(
            rows, project.slug,
            source_instance=source_instance, source_db=source_db,
            target_instance=target_instance, target_db=target_db, ignore=ignore,
        )
    except _SecretKeyUnavailable as exc:       # 环境没配好：消息本身就是中文说明
        return _fail(str(exc))
    except Exception as exc:                   # noqa: BLE001 - 连库/查询失败 → 中文原因页
        # ⚠️ 计划 Step 3 的原文是 `_fail(f"结构对比失败：{exc}")`——那会把 PyMySQL 异常原文
        # （主机名 / 账号名，认证失败时两者都在）直接印到页面上，与同文件 compare 路由的既定
        # 收敛口径（`_connect_failure_reason`，spec §9.3 / §10）冲突。这里走同一口径。
        _logger.warning("结构对比失败（项目 %s，落盘）：%s", project.slug, exc)
        return _fail(_connect_failure_reason(exc, "结构对比"))

    generated_at = _now()
    meta = ScriptMeta(
        project_name=project.name,
        source_label=f"{rows[source_instance].name} / {source_db}",
        target_label=f"{rows[target_instance].name} / {target_db}",
        generated_at=generated_at, ignore=ignore,
    )
    script = render_sql(diff, source, meta=meta, create_sql=create_sql)
    filename = artifacts.script_filename(project.name, source_db, target_db, generated_at)
    try:
        path = artifacts.write_script(project.slug, filename, script)
    except (OSError, ValueError) as exc:
        # OSError：磁盘满 / 权限 / 只读挂载；ValueError：`write_script` / `_checked_slug`
        # 对非法 slug 或含分隔符的文件名的拒绝。两者都是"落不了盘"，都要中文原因而不是
        # 英文 500（spec §10）。ValueError 的消息会带用户可控输入，所以只进日志、不上页面。
        _logger.warning("变更脚本落盘失败（项目 %s）：%s", project.slug, exc)
        return _fail("保存失败：写入报告目录时出错，请检查磁盘空间与目录权限")

    audit_dao.record(
        conn, action="save_db_schema_script", user_id=user.id, object_type="project",
        object_id=project.slug, project_id=project.slug,
        detail={"filename": path.name, "source_db": source_db, "target_db": target_db,
                "counts": diff.counts, "statements": script.count(";")},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"/projects/{project.slug}/db-tools")


@router.get("/projects/{project_id}/db-tools/scripts/{filename}", dependencies=_REQUIRE_VIEW)
def db_tools_download_script(
    request: Request,
    project_id: str,
    filename: str,
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    r"""下载已保存的变更脚本（`VIEW_REPORTS`）。

    `filename` 是用户可控字符串 ⇒ 一律走 `paths.contained_report_file()` 的包含性校验
    （越界、不存在、非普通文件都 404，不泄露路径细节）。**不提供 inline 预览**：
    脚本不是 HTML 报告，不给第二个渲染面（spec §8）。

    与**包含性校验并列的两道本地判据**（都走同一个 `_not_found` 收口，不回显输入）：

    1. 文件名含 ``/``、``\`` 或 NUL ⇒ 404。`contained_report_file` 是**报告根**作用域、
       不是 slug 作用域，单靠它挡不住 Windows 上的 ``..\B\`` 跨项目读；
    2. 后缀不是 ``.sql`` ⇒ 404（包含性校验只保证"在报告根之内"，报告根里还躺着历史 ``.html``）。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    # **分隔符先于一切解析挡掉**：`paths.contained_report_file` 只保证"落在报告根之内"，
    # 而报告根是**所有项目共用**的——它没有 slug 作用域。`\` 会被路由原样送到这里
    # （`%5C`），在 Windows 主机上 `reports/A/..\B\script.sql` 就是"另一个项目的脚本"。
    # NUL 也要显式挡：漏过去会在下游路径操作里冒成英文异常。判据与 `artifacts.write_script`
    # （本功能唯一的写入方）逐字一致——读侧与写侧不该有两套规则。
    if "/" in filename or "\\" in filename or "\x00" in filename:
        return _not_found(request)
    target = paths.contained_report_file(f"reports/{project.slug}/{filename}")
    if target is None or target.suffix != ".sql":
        return _not_found(request)

    audit_dao.record(
        conn, action="download_db_schema_script", user_id=user.id, object_type="project",
        object_id=project.slug, project_id=project.slug,
        detail={"filename": target.name}, ip=deps.client_ip(request),
    )
    ascii_name = target.name.encode("ascii", "ignore").decode("ascii") or "migration.sql"
    # 防御性清洗：`filename=` 这一段是**未加引号转义**的裸插值（`filename*` 走 quote() 是安全的），
    # CR/LF 会造成响应头拆分、引号会提前闭合字符串。文件名来自报告目录，正常绝不含这些字符，
    # 但清洗的代价是一行 replace，收益是"这条头永远拼不出第二个头"。
    ascii_name = ascii_name.replace('"', "").replace("\r", "").replace("\n", "")
    return FileResponse(
        target,
        media_type="application/sql; charset=utf-8",
        headers={"content-disposition": (
            f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(target.name)}"
        )},
    )


def _now() -> datetime:
    """本地时间带时区偏移（与全仓 `models.now_text()` 的口径一致）。"""
    return datetime.now().astimezone()
