# iims_server/web/app.py
"""FastAPI 应用装配。

**单 worker**（规格 D1）：S4 的调度器是进程内状态，多 worker 会重复触发；SQLite 单写者
也配单进程。本模块只管装配与横切关注点（会话解析、异常 → 303/404、静态文件、健康检查），
业务路由在 routes_*.py。
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from iims_server.core import secrets as core_secrets

from .. import auth as server_auth
from .. import db, deploy_executor, paths, scheduler
from ..coreenv import bind_core_paths
from ..dao import projects as projects_dao
from ..dao import users as users_dao
from . import deps
from .rendering import render
from .routes_admin import router as admin_router
from .routes_ai import router as ai_router
from .routes_governance import router as governance_router
from .routes_alert_pages import router as alert_pages_router
from .routes_alerts import router as alerts_router
from .routes_auth import router as auth_router
from .routes_bundle import router as bundle_router
from .routes_db_tools import router as db_tools_router
from .routes_deploy import router as deploy_router
from .routes_email import router as email_router
from .routes_home import router as home_router
from .routes_inspection import router as inspection_router
from .routes_instances import router as instances_router
from .routes_monitoring import router as monitoring_pages_router
from .routes_monitoring_forms import router as monitoring_forms_router
from .routes_monitoring_reports import router as monitoring_reports_router
from .routes_ops_todo import router as ops_todo_router
from .routes_projects import router as projects_router
from .routes_targets import router as targets_router
from .routes_agent import router as agent_router
from .routes_slow_sql import router as slow_sql_router
from .routes_logs import router as logs_router
from .routes_ngx import router as ngx_router
from .routes_flink import router as flink_router
from .routes_rocketmq import router as rocketmq_router
from .routes_k8s import router as k8s_router
from .routes_llm_settings import router as llm_settings_router
from .routes_system_smtp import router as system_smtp_router
from .routes_cmdb import router as cmdb_router
from .routes_deploy_cmdb import router as cmdb_deploy_router
from .routes_api_stats import router as api_stats_router
from .routes_sync_check import router as sync_check_router
from .routes_table_stats import router as table_stats_router

__all__ = ["create_app", "STATIC_DIR"]

STATIC_DIR = Path(__file__).parent / "static"

#: 启动对账失败时的留痕通道。`iims_server/` 的既有破例先例是 `secretstore`
#: （为一条兜底分支引入标准库 logging 而不是自建日志基建），这里沿用同一取舍：
#: "没人配置 logging 时静默、配置了就出得来"，且 ERROR 级在未配置时也会经
#: `logging.lastResort` 落到 stderr，满足"一行中文说明"。
_logger = logging.getLogger(__name__)


class _StaticNoCacheMiddleware:
    """给 ``{context_path}/static/*`` 的响应补 ``Cache-Control: no-cache, must-revalidate``。

    **只作用于静态挂载点**，业务页面一个都不碰——那些是登录后的动态内容，让它们
    no-cache 会让每次导航都重新拉全量 HTML（登录态页面本来也不该被缓存，见下方）。

    刻意用纯 ASGI 的 ``BaseHTTPMiddleware`` 之外的写法太重，这里直接用
    ``starlette.middleware.base`` 的裸 ASGI 形式：对**不碰静态的请求完全不介入**
    （只读一个前缀字符串比较），不引入额外响应体拷贝。
    """

    def __init__(self, app, static_prefix: str) -> None:
        self.app = app
        self.static_prefix = static_prefix

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or not scope.get("path", "").startswith(self.static_prefix):
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message) -> None:
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                headers.append((b"cache-control", b"no-cache, must-revalidate"))
            await send(message)

        await self.app(scope, receive, send_wrapper)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动期：数据对账 + 启动定时采集调度器。**两件事都是尽力而为**。

    **绝不在这里跑迁移**（迁移只由 ``iims-server migrate`` 显式执行）——所以 schema
    版本不符时**直接跳过**（对账与调度器都不做）。

    **防御性是硬要求**（S2 计划 §0.2 第 11 条）：库文件缺失、schema 不可用、对账或
    调度器自身出错，一律吞掉并照常启动，诊断交给 ``/readyz``。
    """
    # 先记下"进来时调度器就已经在跑吗"。`scheduler` 是**进程级单例**（`_scheduler`），
    # 而测试里会大量创建嵌套/重叠的 app：若每个 app 退出都无条件 stop()，一个从没起过
    # 调度器的 app 会把**外层**正在跑的调度器和它的 scheduler.lock 一起收掉。
    # 因此只有"本 app 进来时它还没跑"的才由本 app 负责停。
    already_running = scheduler.is_running()
    try:
        conn = db.connect(paths.db_file())
        try:
            if db.schema_version(conn) == db.SCHEMA_VERSION:
                # 对账与调度器**各自**吞异常、各自记日志：设计 §4.5/§6 只把调度器门控在
                # "库能打开 + schema 匹配"上，**不含对账成功**——对账失败不该连带停掉定时采集，
                # 否则一个数据的对齐问题会让定时采集静默失效（且 /readyz 仍报 200，极难发现）。
                try:
                    projects_dao.reconcile(conn)
                except Exception as exc:  # noqa: BLE001 —— 启动期绝不因为对账失败而拒绝服务
                    _logger.exception("启动对账已跳过（不影响启动）：%s", exc)
                # S3：启动期把上次进程死掉留下的 running 轮次改写成 fail（心跳窗口 15 分钟）。
                # 必须在 schema 门控**之内**（schema 不符时表可能还不存在），且**在调度器之前**
                # ——先把脏状态清掉，再让后台动起来。与前两件一样尽力而为：失败只记日志。
                try:
                    from ..dao import inspection_runs as runs_dao

                    for stuck in runs_dao.list_stuck(conn=conn):
                        runs_dao.mark_orphan_fail(stuck["id"], conn=conn)
                except Exception as exc:  # noqa: BLE001 —— 启动期绝不因为清理失败而拒绝服务
                    _logger.exception("巡检轮次孤儿清理已跳过（不影响启动）：%s", exc)
                # 部署运行（v2.1）：进程重启后把遗留的 queued/running 置为 interrupted，
                # 不自动重试。独立 try/except，失败只记日志、不影响启动与调度器。
                try:
                    deploy_executor.reconcile_interrupted()
                except Exception as exc:  # noqa: BLE001 —— 启动期绝不因为核对失败而拒绝服务
                    _logger.exception("部署运行启动核对已跳过（不影响启动）：%s", exc)
                # 无论对账成没成都要起调度器；与对账同一个 schema 门控的理由是：
                # schema 不符时连库都读不动，调度器起来只会每轮报错。
                try:
                    scheduler.start(master_key=app.state.master_key)
                except Exception as exc:  # noqa: BLE001 —— 启动期绝不因为调度器失败而拒绝服务
                    _logger.exception("定时采集调度器启动已跳过（不影响启动）：%s", exc)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 —— 启动期绝不因为对账失败而拒绝服务
        _logger.exception("启动对账已跳过（不影响启动）：%s", exc)
    try:
        yield
    finally:
        # 放进 finally：即使协程被扔进异常（不是正常退出）也要把调度器收干净。
        # 只在"本 app 起的"时候停，理由见函数开头 already_running 的说明。
        if not already_running:
            scheduler.stop()
        # Doris 连接池：进程退出前收干净，不在生产 FE 上留"我们自己忘了关"的会话。
        # 与调度器不同，池是**进程级**的单例注册表且没有"谁起的"概念——关掉只是让下次
        # 请求重新建连（代价 243ms），所以这里无条件关，不需要 already_running 那套判断。
        try:
            from .. import log_query

            log_query.shutdown()
        except Exception as exc:  # noqa: BLE001 —— 退出路径绝不因为收尾失败而抛
            _logger.warning("关闭 Doris 连接池时出错（不影响退出）：%s", exc)


def create_app(
    *,
    master_key: bytes,
    cookie_secure: bool = True,
    context_path: str = "",
) -> FastAPI:
    """构造应用。

    ``cookie_secure``：经 nginx https 暴露时必须为 True（默认）；测试与本地 http 调试传 False，
    否则浏览器/httpx 不会回传 Secure cookie，表现成"登录成功但仍未登录"。

    ``context_path``：部署时的 context path（如 ``"/iims"``）。为空时保持现有行为（根路径
    ``/``）；非空时所有路由前缀、静态文件挂载点、cookie path 都自动加上这个前缀。
    """
    # 规范化：去掉尾部斜杠，确保首尾都有 /
    if context_path:
        context_path = ("/" + context_path.strip("/")).rstrip("/")
    app = FastAPI(
        title="IIMS 服务器版",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.master_key = master_key
    app.state.cookie_secure = cookie_secure
    app.state.context_path = context_path
    # 路由前缀就是 context_path 本身（上面已规范化成"以 / 开头、不带尾斜杠"；
    # 空串 = 不加前缀，即过去的根路径行为）。FastAPI 的 prefix 恰好也是这个要求。
    prefix = context_path
    # 用户读取留一个可替换点：测试要注入假用户时不必碰 SQL
    app.state.get_user = users_dao.get
    # 进程装配期一次把 core 的路径全局钉到服务端数据目录：core 的默认值是桌面端的
    # （config.REPORTS_DIR 默认 ~/Documents/巡检报告，config.DATA_DIR 默认平台应用目录），
    # 不绑就会往运维的家目录写。**只在这里调一次**——请求里改全局在单 worker 多用户下会串项目。
    # 放在 app.state 赋值之后、`_dummy_record()` 预热之前：装配期所有"改进程全局"的动作集中
    # 一处，且早于任何会真正干活的 core 调用（预热是 CPU 开销，与路径无关）。
    bind_core_paths()
    # 预热"陪跑用的假密码记录"：它自己要先跑一次 PBKDF2 才能构造出来，不预热的话进程内
    # **第一次**未知用户登录约 2 倍慢（37.5ms vs 18.4ms），是用户名枚举的时序缺口。
    server_auth._dummy_record()

    # 静态文件挂载点跟着前缀走：根路径 = `/static`，`/iims` 部署 = `/iims/static`。
    static_mount = (context_path or "") + "/static"
    app.mount(static_mount, StaticFiles(directory=str(STATIC_DIR)), name="static")
    # 静态资源一律 `no-cache`（**不是** `no-store`）：仍然走条件请求——浏览器每次都带
    # `If-None-Match`，内容没变回 304（省带宽），变了就回 200 拿新文件。
    #
    # **为什么必须显式加**：`StaticFiles` 默认只发 `ETag` / `Last-Modified`，
    # **不发 `Cache-Control`**。没有它时浏览器用启发式缓存（典型 heuristic：按
    # `Last-Modified` 距今的时长打 10% 折算 freshness），于是"刚发版、服务端文件是新的、
    # 浏览器那份是旧的"会持续命中——症状是**新模板配旧样式**：`.kpi` 卡片裸奔成一列
    # 纯文本（2026-10-06 实际踩到：当天上午刚把 `.kpi` 组件层搬进 app.css）。
    # `must-revalidate` 是给"即使新鲜期没到也要先问一次"的，这里正是这个诉求。
    app.add_middleware(_StaticNoCacheMiddleware, static_prefix=static_mount + "/")

    # 全局安全响应头（2026-12-31 安全审查 M-2）
    # 目的：防止 MIME 嗅探、点击劫持、Referer 泄露、跨站脚本注入
    async def _security_headers_middleware(request, call_next):
        # 代理协议在这里恢复。保留原始对端给 deps.client_ip，避免重复解析转发来源。
        forwarded_proto = request.headers.get("x-forwarded-proto", "").strip().lower()
        if (
            forwarded_proto in {"http", "https"}
            and request.client
            and deps.trusted_proxy(request.client.host)
        ):
            request.scope["scheme"] = forwarded_proto
        response = await call_next(request)
        # 基础安全头（所有响应）
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"

        # Referrer-Policy：如果路由已设置则保留，否则使用默认值
        # 路由设置（如 /forgot-password）使用 no-referrer（URL/页面里有令牌明文）
        # 其他页面使用标准 strict-origin-when-cross-origin
        if "Referrer-Policy" not in response.headers:
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

        # CSP：只作用于非报告预览页面（报告预览已有自己的严格 CSP）
        # 下载响应（content-disposition: attachment）也不加 CSP
        path = request.url.path
        is_download = "attachment" in response.headers.get("content-disposition", "")
        is_preview = path.startswith(context_path + "/runs/") and "inline=1" in str(request.query_params)
        is_monitoring_preview = "monitoring/report" in path and "inline=1" in str(request.query_params)

        if is_preview or is_monitoring_preview:
            # 报告预览页面：严格 CSP（default-src 'none'）
            response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'self'"
        elif not is_download:
            # 其他页面：标准 CSP
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; "
                "frame-ancestors 'self'; "
                "base-uri 'self'; "
                "form-action 'self'"
            )

        # HSTS：仅在 HTTPS 场景启用（cookie_secure=True 表示经过 nginx https）
        if cookie_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        return response

    app.middleware("http")(_security_headers_middleware)

    # 所有业务路由通过 prefix 加上 context_path（空字符串时等价于无前缀）。
    # ⚠️ **注册顺序 = 匹配优先级**（Starlette 按注册顺序线性匹配第一条命中的路由）。
    # `routes_projects` 里有 `/projects/{project_id}` 这个**通配**路径，会吞掉任何
    # `/projects/<静态名>`。所以 `routes_bundle` 的 `/projects/import`（上传/预览/落库）
    # **必须**在下面的 `projects_router` 之前 include，否则会被当成 slug=`import` 的项目
    # 详情页（超管也 404）。这条不是"注释约定"：Task 13 的 HTTP 用例（超管 GET
    # /projects/import 必须 200 且渲染导入表单）就是它的护栏；Task 16 还会用
    # `original_router` 下标再钉一遍。
    app.include_router(home_router, prefix=prefix)
    app.include_router(auth_router, prefix=prefix)
    # 邮箱核验确认页（迁移 0049 D3）：`/email/verify` 匿名可达（邮件链接消费端没有
    # 会话），独立前缀与任何通配不冲突；紧挨 auth_router 保持"认证相关页聚在一起"。
    app.include_router(email_router, prefix=prefix)
    app.include_router(admin_router, prefix=prefix)
    # 职责分离（M2）：`/admin/duties`、`/admin/approvals`、`/admin/projects`、
    # `/admin/identity`。与 admin_router 同前缀、无重叠路径；紧挨它只为"全局管理页聚在一起"。
    app.include_router(governance_router, prefix=prefix)
    # 系统设置-模型设置（迁移 0038）：`/settings/llm` 是全局页（MANAGE_SETTINGS 守卫），
    # 与 `/projects/{project_id}` 通配不冲突，注册顺序无关紧要；紧挨 admin_router
    # 只为保持"全局管理页聚在一起"的阅读顺序。
    app.include_router(llm_settings_router, prefix=prefix)
    # 系统设置-邮件通道（迁移 0049）：`/settings/system-smtp` 是全局页
    # （MANAGE_SETTINGS 守卫，只授予 system_admin），与 `/projects/{project_id}`
    # 通配不冲突，注册顺序无关紧要；紧挨 llm_settings_router 只为保持
    # "系统设置页聚在一起"的阅读顺序。
    app.include_router(system_smtp_router, prefix=prefix)
    app.include_router(bundle_router, prefix=prefix)
    app.include_router(projects_router, prefix=prefix)
    # 检查项页面（`/projects/{project_id}/targets...`）：比 `/projects/{project_id}` 多一段，
    # 与它不冲突；放在 projects_router 之后只是保持"先项目后子资源"的阅读顺序。
    app.include_router(targets_router, prefix=prefix)
    # 数据库巡检页面（`/projects/{project_id}/instances...`）：同上，多一段、不冲突。
    app.include_router(instances_router, prefix=prefix)
    # 主机巡检（`/projects/{project_id}/monitoring*`）：HTML 页面 + 项目作用域的只读 JSON API
    # （`.../monitoring/api/...`），比 `/projects/{project_id}` 多一段，不冲突。
    # **注册顺序 = 匹配优先级**：按 pages → forms → reports 顺序 include。
    # 静态段路由（如 `/hosts/new`）必须在动态段 `/hosts/{ip}` 之前，而所有静态段
    # 都在 pages/forms 模块里、动态段都在 reports 模块里，所以这个顺序就保证
    # Starlette 线性首命中正确（见各模块 docstring）。
    app.include_router(monitoring_pages_router, prefix=prefix)
    app.include_router(monitoring_forms_router, prefix=prefix)
    app.include_router(monitoring_reports_router, prefix=prefix)
    # Flink CDC 链路管理（`/projects/{project_id}/flink...`）：比 `/projects/{project_id}`
    # 多一段，不冲突。插在 monitoring 三段之后、alerts 之前。
    app.include_router(flink_router, prefix=prefix)
    # RocketMQ 集群管理（`/projects/{project_id}/rocketmq...`，2026-11-09 设计 §6）：
    # 比 `/projects/{project_id}` 多一段，不冲突。插在 flink 之后、alerts 之前。
    app.include_router(rocketmq_router, prefix=prefix)
    # K8s 集群管理（`/projects/{project_id}/k8s...`，0024 迁移 / k8s_verdict 表契约）：
    # 比 `/projects/{project_id}` 多一段，不冲突。插在 rocketmq 之后、alerts 之前。
    app.include_router(k8s_router, prefix=prefix)
    # CMDB 资产台账（`/projects/{project_id}/cmdb...`，0025 迁移 / 设计 §4）：
    # 比 `/projects/{project_id}` 多一段，不冲突。插在 k8s 之后、alerts 之前；
    # 模块内静态段（/cmdb/sync、/cmdb/relations*）先于动态段（/cmdb/assets/{asset_id}*）。
    app.include_router(cmdb_router, prefix=prefix)
    app.include_router(cmdb_deploy_router, prefix=prefix)
    # 部署管理是项目子路由，在全局导入和项目入口之后注册。
    app.include_router(deploy_router, prefix=prefix)
    # 巡检轮次（S3）：`/projects/{project_id}/inspect/*` 与 `/runs/*`。前者比
    # `/projects/{project_id}` 多一段、不冲突；后者是完全独立的前缀。放在最后只为保持
    # "先页面后轮次"的阅读顺序。
    app.include_router(inspection_router, prefix=prefix)
    # 数据库结构对比工具（只读）：`/projects/{project_id}/db-tools…` 比
    # `/projects/{project_id}` 多一段、不与任何通配冲突，注册顺序无关紧要。
    app.include_router(db_tools_router, prefix=prefix)
    # 主机上报通道（`/api/agent/*`）：令牌鉴权的机器接口，与所有页面/会话路由互不干扰，
    # 所以注册顺序无关紧要（放在最后只为保持"先页面后机器接口"的阅读顺序）。
    app.include_router(agent_router, prefix=prefix)
    # 慢 SQL 监控（S+）：`/projects/{project_id}/slow-sql...` 比
    # `/projects/{project_id}` 多一段，不与任何通配冲突。
    app.include_router(slow_sql_router, prefix=prefix)
    # 日志监控（2026-11-13）：`/projects/{project_id}/logs` 与 `.../logs/live`。
    # 同样比 `/projects/{project_id}` 多一段、不与通配冲突；内部 `logs/live` 是静态段、
    # 目前也没有 `{log_id}` 动态段，所以模块内顺序无坑（将来加单条详情页要把静态段写前面）。
    app.include_router(logs_router, prefix=prefix)
    # 入口看板（2026-11-14）：`/projects/{project_id}/ngx` 与 `.../ngx/live`。
    # 同为项目级 Doris 只读页（OpenResty 访问日志 → demo_db.log_ngx_access），
    # 比 `/projects/{project_id}` 多一段、不与通配冲突；`ngx/live` 静态段同上。
    app.include_router(ngx_router, prefix=prefix)
    # 告警状态管理 + 趋势数据 API（v1.1 B8/B9）：`/api/projects/{project_id}/...`
    # 以 `/api` 开头，与 `/projects/{project_id}` 通配不冲突。
    app.include_router(alerts_router, prefix=prefix)
    # 告警管理 + 指标趋势页面（v1.1 F1）：`/projects/{project_id}/alerts` 与
    # `/projects/{project_id}/trend` 都比 `/projects/{project_id}` 多一段，不冲突。
    app.include_router(alert_pages_router, prefix=prefix)
    # 运维待办页面（迁移 0029）：`/projects/{project_id}/todos` 与行内 claim/resolve
    # POST，同样多一段不冲突。
    app.include_router(ops_todo_router, prefix=prefix)
    # 接口调用分析（迁移 0032）：`/projects/{project_id}/api-stats` 与 `.../api-stats/recompute`。
    # 只读夜间跑批写入的 SQLite 聚合表（首屏零 Doris），多一段不冲突。
    app.include_router(api_stats_router, prefix=prefix)
    # 数据同步对账（迁移 0033）：`/projects/{project_id}/sync-check` 与链路/探测/对账/
    # 调度四个写端点。只读夜间跑批写入的 SQLite 结果表（首屏零源/目标库），多一段不冲突。
    app.include_router(sync_check_router, prefix=prefix)
    # 数据库表空间一览（只读，2026-11-19 设计 §10）：`/projects/{project_id}/table-stats`
    # 比 `/projects/{project_id}` 多一段、不冲突，注册顺序无关紧要。
    app.include_router(table_stats_router, prefix=prefix)
    # AI 解读（2026-11-19 规划稿 S2）：`/projects/{project_id}/ai/interpret` 唯一端点，
    # 比 `/projects/{project_id}` 多一段、不与通配冲突；读缓存 + 调 gateway，VIEW_REPORTS。
    app.include_router(ai_router, prefix=prefix)

    # ---------- 异常 → 响应（集中一处，避免每个路由都写一遍） ----------

    def _redirect_to(request: Request, path: str) -> RedirectResponse:
        """按 context_path 拼接目标路径（**必须**是绝对路径，见 ``deps.context_url``）。"""
        return RedirectResponse(deps.context_url(request, path), status_code=303)

    @app.exception_handler(deps.NotAuthenticated)
    async def _not_authenticated(request: Request, exc: deps.NotAuthenticated):
        return _redirect_to(request, "/login")

    @app.exception_handler(deps.PasswordChangeRequired)
    async def _password_change_required(request: Request, exc: deps.PasswordChangeRequired):
        return _redirect_to(request, "/me")

    @app.exception_handler(deps.StepUpRequired)
    async def _step_up_required(request: Request, exc: deps.StepUpRequired):
        """受限态失效 → 回登录页，并**清掉** ``iims_stepup`` cookie。

        不清的话浏览器会一直带着一个已失效的挑战 cookie，下次登录时
        ``_stepup_redirect`` 又会覆盖它——但用户看到的是"刚输完密码就被弹回登录页"，
        且日志里没有线索。清掉之后行为是确定的：重新走一遍登录。
        """
        response = _redirect_to(request, "/login")
        response.delete_cookie(
            deps.STEPUP_COOKIE, path=request.app.state.context_path or "/"
        )
        return response

    @app.exception_handler(deps.ReauthRequired)
    async def _reauth_required(request: Request, exc: deps.ReauthRequired):
        """高风险操作需要 5 分钟内再鉴别 → 303 到 /reauth（M2 设计 §7）。

        ``next`` 只接受本站绝对路径（``/`` 开头且不以 ``//`` 开头）；不合法的值不拼进去，
        直接回 ``/``——避免把外部 URL 塞进重定向。
        """
        next_path = exc.next_path or "/"
        if not next_path.startswith("/") or next_path.startswith("//"):
            next_path = "/"
        return _redirect_to(request, "/reauth?next=" + quote(next_path, safe="/?=&"))

    @app.exception_handler(PermissionError)
    async def _permission_error(request: Request, exc: PermissionError):
        # 统一 404：不告诉调用方"这东西存在但你没权限"（规格 §5.2）。
        # 注意必须返回 Response 对象并设 status_code——异常处理器**不能**返回 (response, code) 元组。
        response = render(request, "404.html")
        response.status_code = 404
        return response

    # ---------- 健康检查 ----------

    @app.get("/healthz", response_class=PlainTextResponse)
    def healthz() -> str:
        """存活探针：进程能应答就算活着（不碰数据库）。"""
        return "ok"

    @app.get("/readyz")
    def readyz(conn=Depends(deps.get_conn)):
        """就绪探针：数据库 schema 版本 + 密钥可用 + 报告目录可写。

        刻意**不在这里跑迁移**：迁移只由 CLI 显式执行（规格 §9.5），请求路径里偷偷迁移会让
        "降级保护"形同虚设。
        """
        problems: list[str] = []
        try:
            version = db.schema_version(conn)
            if version != db.SCHEMA_VERSION:
                problems.append(
                    f"数据库 schema 版本为 {version}，应为 {db.SCHEMA_VERSION}"
                    "（请先跑 iims-server migrate）"
                )
        except Exception as exc:  # noqa: BLE001 - 就绪探针要把原因说出来
            problems.append(f"数据库不可用：{exc}")
        try:
            core_secrets.load_key(paths.secret_key_file())
        except core_secrets.SecretError as exc:
            problems.append(f"密钥不可用：{exc}")
        try:
            reports = paths.reports_dir()
            reports.mkdir(parents=True, exist_ok=True)
            # 用**唯一**临时名：固定文件名在并发探测时会互相删对方刚建的文件，
            # 于是"目录其实可写"却报 503（单 worker 也不排除运维脚本与探针同时打进来）。
            import tempfile

            fd, name = tempfile.mkstemp(dir=str(reports), prefix=".writable-")
            os.close(fd)
            try:
                Path(name).write_text("ok", encoding="utf-8")
            finally:
                Path(name).unlink(missing_ok=True)
        except OSError as exc:
            problems.append(f"报告目录不可写：{exc}")
        if problems:
            return PlainTextResponse("未就绪：" + "；".join(problems), status_code=503)
        return PlainTextResponse("ok")

    return app
