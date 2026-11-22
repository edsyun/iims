"""iims_server/web/routes_monitoring.py — 主机巡检：页面 + JSON API。

**路径全部落在项目作用域下**（``/projects/{project_id}/monitoring…``）。这不是风格偏好：
``deps.require_project`` **只从** ``request.path_params["project_id"]`` 取项目 id
（见 ``deps.py`` 里那段"结构性消失"的说明），而它对这个键的处理是"没有就抛
``RuntimeError``"⇒ 路径里没有这个占位符的路由**每一个请求都是 500**。本模块最初写成
裸的 ``/api/monitoring/*``，于是 6 条路由全部 500 且无人发现（规划 §0 的 F2）；
``tests/test_server_web_monitoring.py::test_every_monitoring_route_is_project_scoped``
与 ``test_no_monitoring_route_returns_5xx`` 是这条的长期护栏。

**注册顺序 = 匹配优先级**（Starlette 线性首命中，同 ``app.py`` 的说明）：本模块里
``/hosts/new``、``/hosts/import``、``/hosts/batch`` 这些**静态段**必须写在
``/hosts/{ip}`` **之前**，否则 ``new`` / ``import`` / ``batch`` 会被 ``{ip}`` 吞掉
（症状是"新增主机页 404"）。文件里的顺序**就是**注册顺序，别重排。

**权限**：

| 动作 | 能力 |
| --- | --- |
| 查看资产/指标/报告 | ``require_project(VIEW_REPORTS)`` |
| 增删改主机、配凭据、触发采集 | ``require_project(EDIT_PROJECT)`` |

**秘密边界**（三条同时成立才算守住）：

1. SSH 密码与私钥路径只以密文落库（``secretstore``）；
2. 页面只渲染"已设置 / 未设置 / 密钥不可读"三态文案，**明文与密文都不进模板上下文**；
3. 采集时解出的明文只作为实参传给采集器（``host_collect``），不写日志、不进 URL。

**指标清单**从 ``collector.COLLECTION_COMMANDS`` 派生，**模板里不再手抄一份**
（规划 §0 的 F13：两份清单必然漂移）。
"""

from __future__ import annotations

import itertools
import logging
import sqlite3
from datetime import datetime
from typing import Any, Mapping
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

from iims_server.core import host_overview
from iims_server.core.host_thresholds import (
    DISK_WARN_PERCENT,
    DISK_WATCH_PERCENT,
    KIND_BAD,
    KIND_OK,
    KIND_UNKNOWN,
    KIND_WATCH,
    MEMORY_WARN_PERCENT,
    disk_warn_percent,
    host_verdict,
)
from iims_server.core.report import safe_name_component

from iims_server import scheduler

from .. import agent_collect, host_collect, host_csv, rbac, secretstore
from ..collector.ssh_collector import (
    COLLECTION_COMMANDS,
    MetricSpec,
)
from ..dao import audit as audit_dao
from ..dao import host_agent as agent_dao
from ..dao import host_monitor as host_dao
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from ..models import User, now_text, parse_text
from . import deps
from .rendering import render
#: `?inline=1` 时覆盖 `Content-Disposition` 并加 CSP/nosniff 的**唯一**实现（在
#: `routes_inspection` 里）——监控报告不另写一份 CSP，否则两处的安全策略迟早漂移。
#: 读审计同理复用 `audit_report_read`（`action` 是常量字符串，见该函数的 docstring）。
from .routes_inspection import audit_report_read, inline_report_headers
#: 服务端**对外地址**的口径只有一份（`routes_agent._server_base_url`：优先部署级
#: `IIMS_BASE_URL`，否则本次请求的 scheme+host）。这里再写一份的话，安装命令里的地址
#: 与安装脚本内嵌的地址会在 nginx 反代场景下各说各话。
from .routes_agent import _server_base_url

#: `schedule_view` 是**跨模块共用**的（项目页的「定时巡检」卡片直接用同一份计算），
#: 所以它进 `__all__`——与 `routes_bundle.imported_summary` 同款处理。
__all__ = ["router", "schedule_view"]

router = APIRouter()

#: 模块日志器（本模块原先没有日志点；命名与 ``routes_bundle`` 的同款 ``_logger`` 一致，
#: 沿用标准库 logging 的既有取舍：没人配置时静默，配置了就出得来）。
_logger = logging.getLogger(__name__)

#: 读取门槛（项目级：能力 + scope 双校验）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
#: 写门槛。
_REQUIRE_EDIT = [Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))]

#: 主机类型的下拉候选（自由文本也能存，这只是"常用值"）。
HOST_TYPES = ("应用服务器", "数据库服务器", "中间件服务器", "其他")
#: 环境的下拉候选。
HOST_ENVIRONMENTS = ("腾讯云", "阿里云", "自建机房", "其他")

#: 历史表每页快照数。
HISTORY_PAGE_SIZE = 50
#: ``days`` 的允许范围（与 JSON API 的 ``Query(ge=1, le=365)`` 一致）。
_MIN_DAYS, _MAX_DAYS = 1, 365

#: 批量操作的闭集合。主机**没有单独的"单行切换"路由**：批量按钮勾一行即可（设计 §1）。
#: 值就是回列表页时 ``?batch=`` 那个查询参数对应的中文文案（"已启用 N 台"）。
_BATCH_ACTIONS = {"enable": "已启用", "disable": "已停用", "delete": "已删除"}

#: 主机级凭据表单的闭集合动作（同一个 POST 的两个 submit 按钮）：
#: ``save`` = 走三态保存覆盖；``clear`` = 删掉整行覆盖（回退项目默认）。
#: "部分清空某个字段"与"整体回退"是两件事——混成一个动作会让"这台机器到底还用不用
#: 项目默认"变得不可推断，所以刻意分成两个按钮、一个闭集合。未知值一律报错，不猜。
_CREDENTIAL_ACTIONS = {"save", "clear"}

#: 采集方式的闭集（值是落库值；中文标签给模板）。非法值一律**拒绝保存**并原地重渲染——
#: 猜成 ssh 会让用户以为"切到上报了"却什么都没发生（与 `_BATCH_ACTIONS` 同样的口径）。
COLLECTION_METHODS = {"ssh": "SSH（服务端主动采集）", "agent": "上报（主机侧 agent）"}

#: 令牌卡片的动作闭集（一个 POST 的两个 submit 按钮）。未知值一律报错，不猜。
_AGENT_TOKEN_ACTIONS = {"generate", "revoke"}


def _validated_collection_method(value: str, current: str) -> str:
    """表单来的采集方式 → 落库值；空串 = 不改（与 `upsert_asset(collection_method=None)` 对齐）。"""
    value = (value or "").strip()
    if not value:
        return current
    if value not in COLLECTION_METHODS:
        raise ValueError("采集方式不合法（只支持 SSH / 上报）")
    return value


#: 容量类指标的展示小数位（数据层存的是精确浮点，展示才收口）。
_CAPACITY_DECIMALS = {"disk_capacity_tb": 2, "memory_capacity_gb": 1}

#: 画折线图的数值指标（顺序即页面顺序）。
_TREND_METRICS = ("cpu_usage", "memory_usage", "disk_usage")

#: 多主机对比页的列（**闭集合**，顺序即页面顺序）：只放"一眼能比出谁更危险"的关键数值指标。
_COMPARE_METRICS = (
    "disk_usage",
    "inode_usage",
    "cpu_usage",
    "memory_usage",
    "memory_capacity_gb",
    "disk_capacity_tb",
)
#: 对比页默认排序列：磁盘使用率降序（最该看的排最前）。
_DEFAULT_COMPARE_SORT = "disk_usage"
#: 对比页列标签（派生自 ``COLLECTION_COMMANDS``，不手抄第二份中文清单）。
_COMPARE_LABELS = {spec.name: spec.label for spec in COLLECTION_COMMANDS}


# ---------- 公共小件（与 routes_instances 同形）----------


def _redirect(request: Request, path: str) -> RedirectResponse:
    """写操作成功后的 303（POST → GET，避免刷新重复提交）。"""
    return RedirectResponse(deps.context_url(request, path), status_code=303)


def _not_found(request: Request):
    """渲染与 ``app`` 的 ``PermissionError`` 处理器**完全相同**的 404 页。

    越权与"这一行不存在"必须是同一张页：差别本身就是一个存在性 oracle。
    刻意不用 ``HTTPException(404)``——那会返回框架 JSON，字节不同。
    """
    response = render(request, "404.html")
    response.status_code = 404
    return response


def _can_edit(request: Request, project_id: str) -> bool:
    """**渲染门槛**：当前用户对该项目是否有 ``EDIT_PROJECT``（权限仍由路由依赖每请求重校验）。"""
    return rbac.can(
        request.state.user,
        rbac.Capability.EDIT_PROJECT,
        project_id=project_id,
        roles=getattr(request.state, "roles", None) or {},
    )


def _monitoring_of(project_id: str) -> str:
    return f"/projects/{project_id}/monitoring"


def _parse_int(raw: str, default: int, *, low: int, high: int) -> int:
    """把查询串里的整数**收口**：非法值退回默认、超出范围夹到边界。

    为什么不用 ``Query(ge=..., le=...)``：那会返回框架的 **422 JSON**，而这是一个
    面向浏览器的页面——用户手改 ``?days=abc`` 时应该看到页面，不是一坨 JSON。
    """
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _relative_time(text: str | None) -> str:
    """"2 小时前"这类相对时间（时间戳是 ``models.now_text()`` 的本地时区 + 偏移）。"""
    moment = parse_text(text)
    if moment is None:
        return "—"
    try:
        now = datetime.now(moment.tzinfo) if moment.tzinfo else datetime.now()
    except (ValueError, OSError):  # 极端时区数据
        return "—"
    seconds = (now - moment).total_seconds()
    if seconds < 0:
        return "刚刚"
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400:
        return f"{int(seconds // 3600)} 小时前"
    return f"{int(seconds // 86400)} 天前"


# ---------- 三态：凭据 ----------


def _record_view(
    record,
    project_id: str,
    password_record_id: str,
    key_record_id: str,
    *,
    default_username: str,
) -> dict[str, Any]:
    """把**一条**凭据记录（密文）折成三态视图。

    项目级默认与主机级覆盖共用这一份：两处各写一遍必然漂移，而这段里最微妙的是**判断顺序**。

    ⚠️ **先判能不能读，再判原因**：反过来的话，一个恰好等于原因文案的真口令会被显示成
    "未设置"（`project_detail.html` 的 webhook 部分有同款注释）。返回值里**只有文案与布尔**，
    明文与密文都不出现。
    """
    base = {
        "configured": False,
        "readable": True,
        "has_password": False,
        "has_key_path": False,
        "username": default_username,
        "port": 0,
        "updated_at": "",
        "label": "未设置",
        "reason": "",
    }
    if record is None:
        return base

    key = secretstore.load_master_key()
    password_ok, password_reason = secretstore.decrypt_or_reason(
        record.password_enc,
        key,
        record_id=password_record_id,
        project_id=project_id,
    )
    key_ok, key_reason = secretstore.decrypt_or_reason(
        record.key_path_enc,
        key,
        record_id=key_record_id,
        project_id=project_id,
    )

    has_password = bool(record.password_enc)
    has_key_path = bool(record.key_path_enc)

    # ⚠️ **可用**的判据必须与采集端 `host_collect.load_credentials` **一字不差**：
    # 只要**至少一个存在**的字段能解开，采集就能成功（私钥优先，否则密码）。
    # 因此不能因为另一个字段坏掉就把整条判成"不可读"——那会让页面打红字、采集却照跑，
    # 同一个问题两个答案（「本机覆盖」已经栽过一次，见 `_credential_view` 的注释）。
    # 坏掉的字段**仍要说出原因**（``reason``），否则"有东西坏了"就成了静默故障。
    usable = password_ok or key_ok
    broken = [
        f"密码：{password_reason}" if has_password and not password_ok else "",
        f"私钥路径：{key_reason}" if has_key_path and not key_ok else "",
    ]
    broken = [item for item in broken if item]
    # 没有秘密时"读得出/读不出"无从谈起：保持 True，与旧行为一致（模板用 configured 分流）。
    readable = usable or not (has_password or has_key_path)

    if not (has_password or has_key_path):
        label = "未设置"
    elif usable:
        label = "已设置"
    else:
        # 全坏：label 直接给原因（坏字段的原因由 ``broken`` 给出，别退化成空密码字段的"未设置"）。
        label = broken[0] if broken else key_reason

    return {
        "configured": has_password or has_key_path,
        "readable": readable,
        "has_password": has_password,
        "has_key_path": has_key_path,
        "username": record.username,
        # 端口：v8 起**两级都有**该列（`from_row` 对旧库 / 旧夹具防御式取 0，模板 ``port or 22``
        # 落到 22）。所以项目级默认与主机级覆盖现在都从行里拿真实端口。
        "port": record.port,
        "updated_at": record.updated_at,
        "label": label,
        "reason": "；".join(broken),
    }


def _credential_view(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *, ip: str = ""
) -> dict[str, Any]:
    """凭据的三态 + **生效来源**视图。

    ``ip`` 为空时只看项目级默认（列表页 / 采集页的凭据卡，行为与既有版本一致）；
    给了 ``ip`` 就按两级回退解析，并额外给出 ``source``（override / project / none）
    与主机级覆盖自己的三态（``override_label`` / ``override_readable``）。

    「生效」的判据一律取自 `host_dao.resolve_credential`（覆盖**非空**才算覆盖），
    因此详情页的「生效来源」与列表页的「本机凭据」标记是同一个答案，不会各说各话。
    """
    project_view = _record_view(
        host_dao.get_credential(scope, conn, project_id),
        project_id,
        host_dao.HOST_CREDENTIAL_RECORD_ID,
        host_dao.HOST_KEY_RECORD_ID,
        default_username=host_dao.DEFAULT_CREDENTIAL_USERNAME,
    )
    if not ip:
        # 两个分支的**键集必须完全一致**：列表页将来若渲染 ``credential.override_label``，
        # 缺键在 Jinja 里只静默渲染成空串（不报错），"键悄悄消失"就成了查不出来的漏值。
        project_view["source"] = "project" if project_view["configured"] else "none"
        project_view["override_configured"] = False
        project_view["override_label"] = ""
        project_view["override_readable"] = True
        project_view["override_reason"] = ""
        # 项目级端口（v8 起）由 ``_record_view`` 从行里取（未设 / 旧库 → 0，模板 ``port or 22``
        # 落到 22）；这里**不改写**它——列表页与采集页也要显示项目级凭据卡的真实端口。
        return project_view

    override_record = host_dao.get_credential_override(scope, conn, project_id, ip)
    override_view = _record_view(
        override_record,
        project_id,
        host_dao.override_password_record_id(ip),
        host_dao.override_key_record_id(ip),
        default_username=host_dao.DEFAULT_CREDENTIAL_USERNAME,
    )
    resolved = host_dao.resolve_credential(scope, conn, project_id, ip)
    effective = override_view if resolved.source == "override" else project_view
    return {
        # 页面上"当前生效的凭据"用 resolved 的口径（覆盖非空才算覆盖）
        "configured": resolved.credential is not None,
        "readable": effective["readable"],
        "label": effective["label"],
        # 生效凭据里"存在但解不开"的字段原因：readable 仍为 True（采集能跑），但页面要让人
        # 知道有东西坏了——这是 Fix 8 的落点，别再退回"任一字段坏 = 整条不可读"。
        "reason": effective["reason"],
        "has_password": effective["has_password"],
        "has_key_path": effective["has_key_path"],
        "username": effective["username"],
        "port": effective["port"],
        "updated_at": effective["updated_at"],
        "source": resolved.source,
        # 「本机覆盖」只有一个定义：**覆盖里至少有一个非空密文**（= `resolve_credential` 判定的来源）。
        # 不要用"覆盖行是否存在"——那一行可能两个字段都被清空，于是详情页说"已覆盖"、列表页却不打
        # 「本机凭据」标记，同一个问题两个答案（`list_override_ips` 的 docstring 已点名这个坑）。
        "override_configured": resolved.source == "override",
        "override_label": override_view["label"],
        "override_readable": override_view["readable"],
        "override_reason": override_view["reason"],
        # 主机级覆盖里"实际填的端口"——即便凭据全空（配置字段都清空），``port`` 仍然有意义。
        # 模板用 ``override.port or 22`` 渲染。
        "override_port": override_view["port"],
    }


# ---------- 状态与指标展示 ----------


#: `host_verdict` 的 kind → 本模块（模板/CSS/`alerting` 计数）用的词表。
#: `watch` 落到 `warn`：模板只认 bad/warn/ok/unknown，为分档再加一种 CSS 类不值得。
_VERDICT_STATUS = {
    KIND_BAD: "bad",
    KIND_WATCH: "warn",
    KIND_UNKNOWN: "unknown",
    KIND_OK: "ok",
}


def _host_status(summary: dict[str, Any]) -> dict[str, str]:
    """一台主机的健康状态（列表页的徽标）。

    判据来自 ``host_thresholds.host_verdict``——**全站唯一来源**（内存 80% / 磁盘按容量
    分档：>1T 用 85%、其余 80% / 70% 起警戒档）。这里只做一次词表映射，不再自带第二套阈值：
    此前这个函数只看磁盘，于是一台内存 95% 的机器在列表页是绿的。
    """
    verdict = host_verdict(summary)
    return {
        "kind": _VERDICT_STATUS[verdict.kind],
        "label": verdict.label,
        "detail": verdict.detail,
    }


def _display_value(spec: MetricSpec, value: Any) -> str:
    """一个指标的展示文本。**拿不到就显示「-」**，绝不用 0 或假值冒充（AGENTS.md §4 第 3 条）。"""
    if value is None or value == "":
        return "—"
    if spec.is_numeric:
        if not isinstance(value, (int, float)):
            return "—"
        decimals = _CAPACITY_DECIMALS.get(spec.name)
        return f"{value:.{decimals}f}" if decimals is not None else f"{value:g}"
    return str(value)


def _signed_delta(spec: MetricSpec, value: float) -> str:
    """带正负号的增量展示，**小数位与 `_display_value` 一致**。

    符号要显式（磁盘使用率降下来是好事，得看得出是负的），所以不能用 `_display_value`——
    它不补号，而且 `-0` 这种值必须写成 `+-` 而不是被 `%g` 悄悄吞掉符号。
    """
    decimals = _CAPACITY_DECIMALS.get(spec.name)
    body = f"{abs(value):.{decimals}f}" if decimals is not None else f"{abs(value):g}"
    return f"{'+' if value >= 0 else '-'}{body}"


def _metric_rows(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """当前指标卡的 14 行（顺序与中文标签都来自采集清单）。"""
    rows: list[dict[str, Any]] = []
    for spec in COLLECTION_COMMANDS:
        present = spec.name in summary
        value = summary.get(spec.name) if present else None
        text = _display_value(spec, value)
        rows.append(
            {
                "name": spec.name,
                "label": spec.label,
                "display": text,
                "missing": text == "—",
                "multiline": bool(not spec.is_numeric and present and text.count("\n") >= 1),
            }
        )
    return rows


def _snapshots(scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str, days: int):
    """把"一行一个指标"的时序数据**透视**成"一行一次采集"。

    ``list_metrics`` 返回的是 ``(metric, value, collected_at)`` 的平表（N 天 × 14 行）；
    表格与折线图都要按采集时刻分组。最新在前（列表用），另给一份时间升序（画图用）。
    """
    by_time: dict[str, dict[str, Any]] = {}
    for metric in host_dao.list_metrics(scope, conn, project_id, ip, days):
        value = metric.value if metric.value is not None else metric.text_value
        by_time.setdefault(metric.collected_at, {})[metric.metric] = value
    newest_first = sorted(by_time.items(), key=lambda item: item[0], reverse=True)
    return newest_first


def _sparkline(snapshots_asc: list[tuple[str, dict[str, Any]]], metric: str) -> dict[str, Any] | None:
    """把一个指标的时间序列算成内联 SVG 折线的坐标（**不引第三方图表库**）。

    缺值的点**直接跳过**（不补 0）——否则"采集失败"在图上看起来像"使用率 0%"。
    少于 2 个点画不出趋势，返回 ``None`` 让模板显示"数据不足"。
    """
    # 与 `_growth` 共用同一份"N 个数值点"的口径（`_numeric_points`）；两处各写一遍必然漂移。
    points = _numeric_points(snapshots_asc, metric)
    if len(points) < 2:
        return None

    width, height, pad = 600.0, 120.0, 8.0
    low, high = min(points), max(points)
    span = (high - low) or 1.0
    step = (width - 2 * pad) / (len(points) - 1)
    coords = [
        (pad + index * step, height - pad - (value - low) / span * (height - 2 * pad))
        for index, value in enumerate(points)
    ]
    return {
        "points": " ".join(f"{x:.1f},{y:.1f}" for x, y in coords),
        "last": f"{points[-1]:g}",
        "min": f"{low:g}",
        "max": f"{high:g}",
        "count": len(points),
    }


def _trends(snapshots: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """三张折线图的数据（时间升序喂给 :func:`_sparkline`）。"""
    ascending = list(reversed(snapshots))
    labels = {spec.name: spec.label for spec in COLLECTION_COMMANDS}
    trends: list[dict[str, Any]] = []
    for metric in _TREND_METRICS:
        trends.append(
            {"metric": metric, "label": labels.get(metric, metric), "chart": _sparkline(ascending, metric)}
        )
    return trends


def _numeric_points(snapshots_asc: list[tuple[str, dict[str, Any]]], metric: str) -> list[float]:
    """一个指标在窗口内的**数值**点（时间升序）。

    缺值的点**直接跳过**（不补 0）——否则"采集失败"会被算成"使用率 0%"，
    增长率随即变成一个凭空的巨大数字。:func:`_growth` 与 :func:`_growth_rows` 共用这一份口径，
    两处各写一遍必然漂移。
    """
    return [
        float(snapshot[metric])
        for _at, snapshot in snapshots_asc
        if isinstance(snapshot.get(metric), (int, float))
    ]


def _growth(snapshots_asc: list[tuple[str, dict[str, Any]]], metric: str) -> dict[str, Any] | None:
    """把一个指标的首尾两个点算成"较窗口起点"的增长率（**纯函数**）。

    口径（设计文档 §2.1）：``增长 = 最新值 - 最早值``（绝对差），百分比
    ``(最新-最早)/最早*100``；**起点为 0 时百分比无意义（除零）⇒ ``None``**，只给绝对差。
    数值下降按**负数**显示，不取绝对值（磁盘使用率降下来是好事，要看得出来）。

    少于 2 个**有该指标**的点返回 ``None``（不返回 0——0 会被读成"没变化"）；
    中间某次采集失败（缺该指标）时取首尾两个有值的点，不把缺值当 0 参与计算。
    """
    points = _numeric_points(snapshots_asc, metric)
    if len(points) < 2:
        return None

    first, last = points[0], points[-1]
    return {
        "first": first,
        "last": last,
        "delta": last - first,
        "percent": None if first == 0 else (last - first) / first * 100.0,
    }


def _growth_rows(snapshots: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """趋势卡片里「较窗口起点」表的行（只含**数值**指标，时间升序）。

    窗口内 <2 次采集 ⇒ 空表，模板显示一句「数据不足」——与折线图同一条诚实降级原则。
    窗口里有 ≥2 次采集、但某个指标只有 1 个点时，那一行标注 ``available=False``，
    绝不能拿 0 冒充起点。窗口内从没采到过的指标连行都不占（那是"未采集"，不是"数据不足"）。
    """
    if len(snapshots) < 2:
        return []
    ascending = list(reversed(snapshots))
    rows: list[dict[str, Any]] = []
    for spec in COLLECTION_COMMANDS:
        if not spec.is_numeric:
            continue
        if not _numeric_points(ascending, spec.name):
            continue
        growth = _growth(ascending, spec.name)
        if growth is None:
            rows.append(
                {"label": spec.label, "available": False, "first": "—", "last": "—",
                 "delta": "", "percent": ""}
            )
            continue
        percent = growth["percent"]
        rows.append(
            {
                "label": spec.label,
                "available": True,
                # 展示口径复用 `_display_value`（容量类指标的小数位也一并收口）。
                "first": _display_value(spec, growth["first"]),
                "last": _display_value(spec, growth["last"]),
                # 增量与 first/last 用**同一套小数位**：否则容量类指标会出现
                # "1.00 → 1.50" 而增量写 "+0.5"（同一行两种精度，读起来像两个口径）。
                "delta": _signed_delta(spec, growth["delta"]),
                # 百分比为 None（起点 0）时模板会给一句"算不出百分比"，不显示假的 0%。
                "percent": None if percent is None else f"{percent:+.1f}%",
            }
        )
    return rows


# ---------- 列表页 ----------


def schedule_view(scope: Scope, conn: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    """「定时任务」卡片的上下文：配置 + 上次结果 + 下次预计（**不含任何密文**）。

    主机巡检页与项目页**共用**这一份计算（`routes_projects` 直接导入它）：
    两处显示的是同一份配置，各算一份迟早会出现"两页数字不一样"。
    """
    view = projects_dao.schedule_view(scope, conn, project_id)
    # 页面显示**相对时间**，不直接印 `now_text()` 的存储表示（`...T...+08:00`）：
    # 同页的"上次采集"就是这么渲染的（`last_collected`）。空串/坏值由 `_relative_time`
    # 统一回 `"—"`；原始值仍留在 `view["last_run_at"]`，测试与其它调用方照旧可用。
    view["last_run_relative"] = _relative_time(view["last_run_at"])
    view["next_run"] = (
        scheduler.next_run_at(
            view["time"], datetime.now().astimezone(), frequency=view["frequency"]
        )
        if view["enabled"]
        else None
    )
    return view


def _agent_row_view(state) -> dict[str, Any]:
    """列表页一行上的「上报状态」视图；``None`` = 这台主机还没生成过令牌。

    ``configured`` 的判据是**哈希非空**，不是"行是否存在"——一行可能被吊销成空哈希
    （`clear_token` 只清哈希，保留行以便历史与 `last_report_at` 可查）。
    """
    if state is None or not state.token_hash:
        return {
            "configured": False, "pending": False, "last_report": "", "stale": False,
        }
    return {
        "configured": True,
        "pending": state.pending,
        "last_report": state.last_report_at,
        "stale": agent_collect.is_stale(state),
    }


def _agent_view(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> dict[str, Any]:
    """令牌卡片的三态视图（**绝不含明文令牌**：它只存在于"刚生成"的那一次响应里）。

    与 :func:`_agent_row_view` 的 ``configured`` 判据必须一致（**哈希非空**，不是"行是否存在"）：
    两个视图各判一次，判据一漂移就会出现"列表说已生成、详情说没生成"。
    """
    state = agent_dao.get_agent(scope, conn, project_id, ip)
    if state is None or not state.token_hash:
        return {
            "configured": False, "created_at": "", "used_at": "", "version": "",
            "last_heartbeat": "", "last_report": "", "last_error": "", "pending": False,
            "stale": False,
        }
    return {
        "configured": True,
        "created_at": state.token_created_at,
        "used_at": state.token_used_at,
        "version": state.agent_version,
        "last_heartbeat": state.last_heartbeat_at,
        "last_report": state.last_report_at,
        "last_error": state.last_error,
        "pending": state.pending,
        "stale": agent_collect.is_stale(state),
    }


def _list_page(
    request: Request,
    conn: sqlite3.Connection,
    scope: Scope,
    project,
    *,
    error: str = "",
    message: str = "",
    raw: dict[str, Any] | None = None,
    errors: list[str] | None = None,
):
    """列表页：首次渲染、导入/批量后的回跳、以及"渲染时的错误"共用同一上下文。"""
    assets = host_dao.list_assets(scope, conn, project.slug)          # 含停用
    # 一次查询拿到全部"有本机覆盖"的 IP（**不要**逐行再查一次：N+1 且顺序无关）
    override_ips = host_dao.list_override_ips(scope, conn, project.slug)
    # 上报状态同理**一次查询**建映射（`list_agents` 只回有 `host_agent` 行的主机）。
    agents = {state.ip: state for state in agent_dao.list_agents(scope, conn, project.slug)}

    rows: list[dict[str, Any]] = []
    summaries: dict[str, dict[str, Any]] = {}
    for asset in assets:
        summary = host_dao.get_metrics_summary(scope, conn, project.slug, asset.ip)
        # 一览表（8 列）与状态共用同一份 summary：同一台主机不查第二遍
        summaries[asset.ip] = summary
        # 停用主机的健康状态没有意义：不评估、不计入告警（避免陈旧数据反复报警）
        status = (
            _host_status(summary)
            if asset.enabled
            else {"kind": "disabled", "label": "已停用", "detail": ""}
        )
        rows.append(
            {
                "ip": asset.ip,
                "type": asset.type,
                "environment": asset.environment,
                "notes": asset.notes,
                "updated_at": asset.updated_at,
                "enabled": asset.enabled,
                "has_override": asset.ip in override_ips,
                "status": status,
                "collection_method": asset.collection_method,
                # 键集必须恒定（缺键在 Jinja 里只静默渲染成空串）：没生成过令牌的主机
                # 也走同一个形状，只是 `configured=False`。
                "agent": _agent_row_view(agents.get(asset.ip)),
            }
        )
    # 分组键取**存下来的** environment（不重算），输入先排好序才能用 groupby
    rows.sort(key=lambda row: (row["environment"], row["ip"]))
    groups = [
        {"environment": environment, "rows": list(items)}
        for environment, items in itertools.groupby(rows, key=lambda row: row["environment"])
    ]

    # —— 主机资源监控一览表（8 列宽表）：仅**已启用**主机，类型 → IP 排序。
    # 行装配与巡检报告区块共用 `iims_server.core.host_overview`（文本/上色/缺值口径唯一）；
    # 模板零阈值零格式化，`rows=[]` 时模板渲染空态说明行（表头保留）。
    overview_rows = host_overview.sort_rows(
        [
            host_overview.overview_row(
                ip=asset.ip,
                type_=asset.type,
                environment=asset.environment,
                summary=summaries[asset.ip],
                notes=asset.notes or "",
            )
            for asset in assets
            if asset.enabled
        ]
    )
    latest_dt = parse_text(host_dao.latest_collected_at(scope, conn, project.slug))
    host_overview_ctx = {
        "collected_at_text": f"{latest_dt:%Y-%m-%d %H:%M}" if latest_dt else None,
        "enabled_count": len(overview_rows),
        "rows": overview_rows,
    }

    return render(
        request,
        "project_monitoring.html",
        active="projects",
        project=project,
        groups=groups,
        host_overview=host_overview_ctx,
        total=len(rows),
        alerting=sum(
            1 for row in rows if row["enabled"] and row["status"]["kind"] == "bad"
        ),
        last_collected=_relative_time(
            host_dao.latest_collected_at(scope, conn, project.slug)
        ),
        credential=_credential_view(scope, conn, project.slug),
        schedule=schedule_view(scope, conn, project.slug),
        weekly=projects_dao.weekly_report_view(scope, conn, project.slug),
        host_types=HOST_TYPES,
        host_environments=HOST_ENVIRONMENTS,
        can_edit=_can_edit(request, project.slug),
        error=error,
        message=message,
        # 导入失败时把用户粘的内容原样回填（**必须过 autoescape**：它是自由文本）
        raw_text=(raw or {}).get("text", ""),
        row_errors=errors or [],
    )

