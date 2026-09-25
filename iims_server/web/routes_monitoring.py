"""iims_server/web/routes_monitoring.py — 主机监控：页面 + JSON API。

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

from iims.core.host_thresholds import (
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
from iims.core.report import safe_name_component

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


def _redirect(path: str) -> RedirectResponse:
    """写操作成功后的 303（POST → GET，避免刷新重复提交）。"""
    return RedirectResponse(path, status_code=303)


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

    主机监控页与项目页**共用**这一份计算（`routes_projects` 直接导入它）：
    两处显示的是同一份配置，各算一份迟早会出现"两页数字不一样"。
    """
    view = projects_dao.schedule_view(scope, conn, project_id)
    # 页面显示**相对时间**，不直接印 `now_text()` 的存储表示（`...T...+08:00`）：
    # 同页的"上次采集"就是这么渲染的（`last_collected`）。空串/坏值由 `_relative_time`
    # 统一回 `"—"`；原始值仍留在 `view["last_run_at"]`，测试与其它调用方照旧可用。
    view["last_run_relative"] = _relative_time(view["last_run_at"])
    view["next_run"] = (
        scheduler.next_run_at(view["time"], datetime.now().astimezone())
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
    for asset in assets:
        summary = host_dao.get_metrics_summary(scope, conn, project.slug, asset.ip)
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

    return render(
        request,
        "project_monitoring.html",
        active="projects",
        project=project,
        groups=groups,
        total=len(rows),
        alerting=sum(
            1 for row in rows if row["enabled"] and row["status"]["kind"] == "bad"
        ),
        last_collected=_relative_time(
            host_dao.latest_collected_at(scope, conn, project.slug)
        ),
        credential=_credential_view(scope, conn, project.slug),
        schedule=schedule_view(scope, conn, project.slug),
        host_types=HOST_TYPES,
        host_environments=HOST_ENVIRONMENTS,
        can_edit=_can_edit(request, project.slug),
        error=error,
        message=message,
        # 导入失败时把用户粘的内容原样回填（**必须过 autoescape**：它是自由文本）
        raw_text=(raw or {}).get("text", ""),
        row_errors=errors or [],
    )


@router.get("/projects/{project_id}/monitoring", dependencies=_REQUIRE_VIEW)
def monitoring_page(
    request: Request,
    project_id: str,
    batch: str = "",
    hits: str = "",
    imported: str = "",
    added: str = "",
    updated: str = "",
    schedule: str = "",
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """主机资产列表 + 健康概览 + SSH 凭据配置（``VIEW_REPORTS``）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    message = ""
    if batch and batch in _BATCH_ACTIONS:
        message = f"{_BATCH_ACTIONS[batch]} {hits or '0'} 台主机"
    elif imported == "ok":
        message = f"导入完成：新增 {added or '0'} 台，更新 {updated or '0'} 台"
    elif schedule == "ok":
        message = "定时采集配置已保存"

    return _list_page(request, conn, scope, project, message=message)


# ---------- 多主机对比 ----------


def _compare_sort(raw: str) -> str:
    """把 ``?sort=`` 收口到闭集合：未知值回落到默认列，**且不反射回页面**。

    与 :func:`_parse_int` 是同一条原则（收口而不是 422）：这是给浏览器看的页面，
    手改 ``?sort=...`` 应当照常渲染，而不是拿到框架的 422 JSON；未知值也不许被抄回页面
    （那是一个反射面）。
    """
    return raw if raw in _COMPARE_METRICS else _DEFAULT_COMPARE_SORT


def _compare_cell_kind(
    metric: str, value: Any, row_summary: Mapping[str, Any] | None = None
) -> str:
    """对比表单元格的红/黄牌，判据来自 ``host_thresholds``（**全站唯一来源**）。

    - ``disk_usage``：按**该机容量分档**的告警线（>1T→85，其余 80），到线红牌；
    - ``memory_usage``：80 到线红牌（本次新增）；
    - ``inode_usage``：固定 80 黄牌（inode 与容量不是一回事）——inode 只覆盖根分区；
    - ``disk_usage`` / ``memory_usage`` 落在 ``[70, 告警线)`` 之间 → 黄牌（警戒档）；
      ``inode_usage`` **没有警戒档**，与 ``host_verdict``（inode 只有 ≥80 这一条线）保持同口径。
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return ""

    line = DISK_WARN_PERCENT
    if metric == "disk_usage":
        line = disk_warn_percent((row_summary or {}).get("disk_capacity_tb"))
    elif metric == "memory_usage":
        line = MEMORY_WARN_PERCENT
    elif metric != "inode_usage":
        return ""

    if value >= line:
        return "warn" if metric == "inode_usage" else "bad"
    # 警戒档只覆盖磁盘与内存：``host_verdict`` 里 inode 不参与分档（固定 80 一条线），
    # 列表页 ``_host_status`` 因此不会把 75% 的 inode 变黄——对比页必须与它同口径，
    # 否则同一台机器在两个页面上一个绿一个黄。
    if metric == "inode_usage":
        return ""
    return "warn" if value >= DISK_WATCH_PERCENT else ""


def _compare_sort_value(row: dict[str, Any], metric: str) -> tuple[bool, float]:
    """对比表的排序键：**有该指标**的行排前面（``True > False``），缺值当 0 但整体靠后。"""
    value = row["raw_values"].get(metric)
    if isinstance(value, (int, float)):
        return True, float(value)
    return False, 0.0


def _compare_rows(
    scope: Scope, conn: sqlite3.Connection, project_id: str, sort: str
) -> list[dict[str, Any]]:
    """每台**启用**主机一行（停用 = 不纳入巡检范围，与采集/报告同口径）。

    无指标的主机**仍然出现**（显示「未采集」）——"这台机器从没采过"本身就是要看见的信息。
    排序：按 ``sort`` 列降序，缺该指标的行排最后；同值按 IP 升序（先排 IP 再稳定排序）。
    """
    specs = {spec.name: spec for spec in COLLECTION_COMMANDS}
    rows: list[dict[str, Any]] = []
    for asset in host_dao.list_assets(scope, conn, project_id, only_enabled=True):
        summary = host_dao.get_metrics_summary(scope, conn, project_id, asset.ip)
        rows.append(
            {
                "ip": asset.ip,
                "type": asset.type,
                "environment": asset.environment,
                "has_metrics": bool(summary),
                # ⚠️ 键名不叫 ``values``：Jinja 里 ``row.values`` 会解析到 dict 自带的
                # ``.values()`` 方法（同 detail 页快照行的说明）。它只用于排序，不进模板。
                "raw_values": {name: summary.get(name) for name in _COMPARE_METRICS},
                "cells": [
                    {
                        "display": _display_value(specs[name], summary.get(name)),
                        "kind": _compare_cell_kind(name, summary.get(name), summary),
                    }
                    for name in _COMPARE_METRICS
                ],
            }
        )
    rows.sort(key=lambda row: row["ip"])
    # 稳定排序：reverse=True 不会打乱同值行的相对顺序，所以同值时保持上面的 IP 升序。
    rows.sort(key=lambda row: _compare_sort_value(row, sort), reverse=True)
    return rows


def _compare_page(request: Request, conn: sqlite3.Connection, scope: Scope, project, sort: str):
    """对比页上下文（只读：**不渲染任何 ``<form>``**，所以只进 ``_PAGE_TEMPLATES`` 那类扫描）。"""
    return render(
        request,
        "host_compare.html",
        active="projects",
        project=project,
        columns=[
            {"name": name, "label": _COMPARE_LABELS[name], "active": name == sort}
            for name in _COMPARE_METRICS
        ],
        rows=_compare_rows(scope, conn, project.slug, sort),
        sort=sort,
        sort_label=_COMPARE_LABELS[sort],
    )


@router.get("/projects/{project_id}/monitoring/compare", dependencies=_REQUIRE_VIEW)
def compare_page(
    request: Request,
    project_id: str,
    sort: str = "",
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """多主机关键指标对比（``VIEW_REPORTS``）。

    ``?sort=`` 是闭集合，未知值回落默认（:func:`_compare_sort`）——不 422、不反射。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    return _compare_page(request, conn, scope, project, _compare_sort(sort))


# ---------- 新增 / 编辑 / 删除 ----------
# ⚠️ 下面三条 **静态段** 路由必须在 `/hosts/{ip}` 之前注册（见模块 docstring）。


def _validated_host_fields(
    ip: str, host_type: str, environment: str, notes: str
) -> tuple[dict[str, str] | None, str]:
    """表单 → 领域字段。返回 ``(fields, error)``；``error`` 非空时 ``fields is None``。

    IP 用标准库 ``ipaddress`` 校验（**不手写正则**），与 CSV 导入共用同一条判定口径
    （``host_csv`` 里也是 ``IPv4Address``）。
    """
    from ipaddress import IPv4Address

    ip = (ip or "").strip()
    host_type = (host_type or "").strip()
    environment = (environment or "").strip()
    notes = (notes or "").strip()

    if not ip:
        return None, "IP 地址不能为空"
    try:
        IPv4Address(ip)
    except ValueError:
        return None, "IP 地址格式不合法（只支持 IPv4，例如 10.196.104.4）"
    if not host_type:
        return None, "主机类型不能为空"
    if len(host_type) > 64:
        return None, "主机类型过长（最多 64 个字符）"
    if len(environment) > 64:
        return None, "环境过长（最多 64 个字符）"
    if len(notes) > 500:
        return None, "备注过长（最多 500 个字符）"

    return {"ip": ip, "type": host_type, "environment": environment, "notes": notes}, ""


def _form_page(
    request: Request,
    project,
    *,
    mode: str,
    record=None,
    raw: dict[str, str] | None = None,
    error: str = "",
):
    """新建 / 编辑共用 ``host_form.html``。

    编辑模式把 IP 渲染成只读（IP 是 ``host_assets`` 主键的一部分，改了等于换一台机器）。
    """
    values = {
        "ip": (raw or {}).get("ip", record.ip if record is not None else ""),
        "type": (raw or {}).get("type", record.type if record is not None else HOST_TYPES[0]),
        "environment": (raw or {}).get(
            "environment", record.environment if record is not None else HOST_ENVIRONMENTS[0]
        ),
        "notes": (raw or {}).get("notes", record.notes if record is not None else ""),
        # 新建时默认 ssh（`upsert_asset` 的 DDL 默认也是 ssh）：两种口径必须是同一个答案。
        "collection_method": (raw or {}).get(
            "collection_method", record.collection_method if record is not None else "ssh"
        ),
    }
    return render(
        request,
        "host_form.html",
        active="projects",
        project=project,
        mode=mode,
        values=values,
        host_types=HOST_TYPES,
        host_environments=HOST_ENVIRONMENTS,
        collection_methods=COLLECTION_METHODS,
        error=error,
    )


@router.get("/projects/{project_id}/monitoring/hosts/new", dependencies=_REQUIRE_EDIT)
def new_host_page(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新增主机表单（``EDIT_PROJECT``）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    return _form_page(request, project, mode="create")


@router.post("/projects/{project_id}/monitoring/hosts", dependencies=_REQUIRE_EDIT)
def create_host(
    request: Request,
    project_id: str,
    ip: str = Form(""),
    type: str = Form(""),  # noqa: A002 —— 表单字段名就叫 type
    environment: str = Form(""),
    notes: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新增主机：校验失败 200 重渲染 + 回填；成功 303 到该主机详情页。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    fields, error = _validated_host_fields(ip, type, environment, notes)
    raw = {"ip": ip, "type": type, "environment": environment, "notes": notes}
    if error:
        return _form_page(request, project, mode="create", raw=raw, error=error)

    assert fields is not None
    # 新建**不覆盖**已存在的 IP：静默覆盖会让人以为"只是加了一台"，实际改掉了别人的元数据。
    if host_dao.get_asset(scope, conn, project_id, fields["ip"]) is not None:
        return _form_page(
            request,
            project,
            mode="create",
            raw=raw,
            error=f"该 IP 已存在：{fields['ip']}（如需修改请用行内「编辑」）",
        )

    host_dao.upsert_asset(
        scope, conn, project_id, fields["ip"], fields["type"], fields["environment"], fields["notes"]
    )
    audit_dao.record(
        conn,
        action="create_host",
        user_id=user.id,
        object_type="host",
        object_id=fields["ip"],
        project_id=project_id,
        detail={"ip": fields["ip"], "type": fields["type"], "environment": fields["environment"]},
        ip=deps.client_ip(request),
    )
    return _redirect(f"{_monitoring_of(project_id)}/hosts/{quote(fields['ip'])}")


@router.post("/projects/{project_id}/monitoring/hosts/batch", dependencies=_REQUIRE_EDIT)
def batch_hosts(
    request: Request,
    project_id: str,
    # ⚠️ 默认值是**空串**而不是 `"delete"`：三个 op 里有两个是可逆的启停，把默认值设成唯一的
    # 破坏性操作，意味着"漏送 op"的请求会静默删数据。空串会落进下面的闭集合报错——失败方向
    # 才是安全的。页面上的按钮永远显式带 op。
    op: str = Form(""),
    ip: list[str] = Form([]),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """批量启用 / 停用 / 删除主机（删除会连带它们的历史指标）。

    ``op`` 是**闭集合** ``{enable, disable, delete}``；未知值 200 中文报错，
    不猜、也不把未知文本反射回页面。

    ``hits`` 的语义**因 op 而异**，页面文案也照着这点写：删除是"真的删掉了几行"，
    启停是 ``set_enabled_many`` 返回的**匹配行数**（对同一状态再点一次也照样计数），
    所以 flash 说"已停用 N 台"这个**结束状态**，而不是"改变了 N 台"。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    if op not in _BATCH_ACTIONS:
        return _list_page(
            request, conn, scope, project,
            error="主机批量操作只支持「启用所选 / 停用所选 / 删除所选」",
        )

    targets = [value for value in ip if value]
    if op == "delete":
        hits = 0
        for value in targets:
            removed, _metrics = host_dao.delete_asset(scope, conn, project_id, value)
            hits += 1 if removed else 0
    else:
        hits = host_dao.set_enabled_many(
            scope, conn, project_id, targets, enabled=(op == "enable")
        )

    audit_dao.record(
        conn,
        action="batch_hosts",
        user_id=user.id,
        object_type="host",
        object_id="",
        project_id=project_id,
        detail={"op": op, "hits": hits},
        ip=deps.client_ip(request),
    )
    return _redirect(f"{_monitoring_of(project_id)}?batch={op}&hits={hits}")


@router.post(
    "/projects/{project_id}/monitoring/hosts/import", dependencies=_REQUIRE_EDIT
)
def import_hosts(
    request: Request,
    project_id: str,
    file: UploadFile = File(...),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """CSV 导入（``EDIT_PROJECT``）。

    "解析 + 逐行校验"在 ``host_csv`` 里做，"落库"由 ``import_assets`` 在**单事务**里做——
    ``db.transaction`` 不可嵌套，所以这两件事必须分开（见 ``iims_server/host_csv.py`` 的说明）。

    校验不过 ⇒ **一行都不落库**，并把**全部**错误一次性显示出来。

    ⚠️ 这个处理函数刻意是 **sync def**（用 ``file.file.read()`` 而不是 ``await file.read()``）：
    ``db.connect`` 没有关 ``check_same_thread``，而 ``async def`` 会在事件循环线程里跑、
    ``deps.get_conn`` 却在工作线程里建连接 ⇒ ``sqlite3.ProgrammingError: SQLite objects
    created in a thread can only be used in that same thread``。本模块其它处理函数都是 sync，
    统一走"同一线程"这条路。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    payload = file.file.read()
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _list_page(
            request,
            conn,
            scope,
            project,
            error="文件不是 UTF-8 编码（Excel 请另存为「CSV UTF-8」）",
            raw={"text": ""},
        )

    rows, errors = host_csv.parse_hosts_csv(text)
    if errors:
        return _list_page(
            request, conn, scope, project, error="导入未执行：请先修正下面的问题", errors=errors,
            raw={"text": text},
        )
    if not rows:
        return _list_page(
            request,
            conn,
            scope,
            project,
            error="文件里没有可导入的主机（空文件或只有注释行）",
            raw={"text": text},
        )

    added, updated = host_dao.import_assets(scope, conn, project_id, rows)
    audit_dao.record(
        conn,
        action="import_hosts",
        user_id=user.id,
        object_type="host",
        object_id="",
        project_id=project_id,
        detail={"added": added, "updated": updated, "rows": len(rows)},
        ip=deps.client_ip(request),
    )
    return _redirect(
        f"{_monitoring_of(project_id)}?imported=ok&added={added}&updated={updated}"
    )


@router.get("/projects/{project_id}/monitoring/hosts/{ip}/edit", dependencies=_REQUIRE_EDIT)
def edit_host_page(
    request: Request,
    project_id: str,
    ip: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """编辑主机表单（``EDIT_PROJECT``）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    record = host_dao.get_asset(scope, conn, project_id, ip)
    if record is None:
        return _not_found(request)
    return _form_page(request, project, mode="edit", record=record)


@router.post("/projects/{project_id}/monitoring/hosts/{ip}/edit", dependencies=_REQUIRE_EDIT)
def update_host(
    request: Request,
    project_id: str,
    ip: str,
    type: str = Form(""),  # noqa: A002
    environment: str = Form(""),
    notes: str = Form(""),
    collection_method: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """更新主机：IP 取**路径**，表单里的 ``ip=`` 一律忽略（IP 只读不只在渲染层）。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    record = host_dao.get_asset(scope, conn, project_id, ip)
    if record is None:
        return _not_found(request)

    fields, error = _validated_host_fields(record.ip, type, environment, notes)
    method = record.collection_method
    if not error:
        try:
            method = _validated_collection_method(collection_method, record.collection_method)
        except ValueError as exc:
            error = str(exc)
    if error:
        return _form_page(
            request,
            project,
            mode="edit",
            record=record,
            raw={
                "ip": record.ip, "type": type, "environment": environment, "notes": notes,
                "collection_method": collection_method or record.collection_method,
            },
            error=error,
        )
    assert fields is not None

    host_dao.upsert_asset(
        scope, conn, project_id, record.ip, fields["type"], fields["environment"], fields["notes"],
        collection_method=method,
    )
    audit_dao.record(
        conn,
        action="update_host",
        user_id=user.id,
        object_type="host",
        object_id=record.ip,
        project_id=project_id,
        detail={
            "ip": record.ip,
            "type": fields["type"],
            "environment": fields["environment"],
            "collection_method": method,
        },
        ip=deps.client_ip(request),
    )
    return _redirect(f"{_monitoring_of(project_id)}/hosts/{quote(record.ip)}")


@router.post(
    "/projects/{project_id}/monitoring/hosts/{ip}/credential", dependencies=_REQUIRE_EDIT
)
def save_host_credential(
    request: Request,
    project_id: str,
    ip: str,
    action: str = Form("save"),
    username: str = Form(""),
    password: str = Form(""),
    key_path: str = Form(""),
    port: str = Form(""),
    clear_password: str = Form(""),
    clear_key_path: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存 / 清除**主机级** SSH 凭据覆盖（``EDIT_PROJECT``）。

    两个动作合成一条路由（``action`` 闭集合）：

    - ``save``：走 `upsert_credential_override` 的三态（留空 = 不改 / 勾选 = 清空该字段 / 有值 = 写入）；
    - ``clear``：删除整行覆盖 → **回退项目级默认**（忽略同表单里的其它字段）。

    **回退**（整行消失）与**清空某一个字段**是两件事，混在一个动作里会让"我到底还用不用项目
    默认"变得不可推断，所以刻意分成两个 submit 按钮。未知 ``action`` 一律 200 重渲染报错，
    既不猜成 ``save``（那会写库），也不把用户传的值反射回页面。

    端口字段 ``port`` 不走三态（端口**永远有值**，不可能"清空"）：表单空串 / 缺省 → ``None``
    （保留现有值，DAO 不动）；合法整数 1-65535 → 写新值。范围校验在路由层做——不让"端口
    是字符串"或"负数"穿过路由，DAO 拿到 ``int`` 就直接落库。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    asset = host_dao.get_asset(scope, conn, project_id, ip)
    if asset is None:
        return _not_found(request)
    if action not in _CREDENTIAL_ACTIONS:
        return _host_detail_response(
            request, conn, scope, project, asset,
            error="未知的凭据操作（只支持保存 / 清除本机覆盖）",
        )

    if action == "clear":
        # 先读一眼要删的行：审计要留下"删掉的是哪个用户名、哪两个字段真被清了"——删完这些
        # 结构事实就没了。只读结构（DAO 只回密文），**绝不解密**。
        existing = host_dao.get_credential_override(scope, conn, project_id, ip)
        host_dao.delete_credential_override(scope, conn, project_id, ip)
        audit_dao.record(
            conn, action="set_host_credential_override", user_id=user.id,
            object_type="host_credential", object_id=ip, project_id=project_id,
            # 只记结构事实：用户名 + 两个"被删的那一行**本来有没有**这个字段"的布尔 +
            # 删前端口值 + cleared 标记。**绝不放**密码、密文、私钥路径。
            # ⚠️ 这里刻意不叫 ``*_changed``：本次请求**没有**改任何字段，它删的是整行；
            # ``*_changed=True`` 会让审计读成"这次改了密码"，而 ``cleared`` 才是事实。
            detail={
                "ip": ip,
                "username": existing.username if existing is not None else "",
                "password_present": bool(existing is not None and existing.password_enc),
                "key_path_present": bool(existing is not None and existing.key_path_enc),
                "port_before": existing.port if existing is not None else 0,
                "cleared": True,
            },
            ip=deps.client_ip(request),
        )
        return _redirect(f"{_monitoring_of(project_id)}/hosts/{quote(ip)}")

    username = (username or "").strip()
    if not username:
        return _host_detail_response(
            request, conn, scope, project, asset, error="SSH 登录用户名不能为空"
        )

    # 端口：表单空串 / 缺省 → ``None``（保留现有值），其它必须解析为 1-65535 的整数。
    # 与 `instances._parse_port` 保持同一拒绝口径（拒 NaN / inf 等"能 int() 但不可用"的值）。
    port_raw = (port or "").strip()
    port_value: int | None
    if port_raw == "":
        port_value = None
    else:
        try:
            parsed = int(port_raw)
        except ValueError:
            return _host_detail_response(
                request, conn, scope, project, asset,
                error="SSH 端口必须是 1-65535 的整数",
            )
        if parsed < 1 or parsed > 65535:
            return _host_detail_response(
                request, conn, scope, project, asset,
                error="SSH 端口必须是 1-65535 的整数",
            )
        port_value = parsed

    password_arg: str | None = password or None
    key_arg: str | None = key_path or None
    if clear_password == "1":
        password_arg = ""
    if clear_key_path == "1":
        key_arg = ""

    # "要写非空秘密却没有密钥" ⇒ 明确报错、**不写**；绝不退化成写空串
    # （那会把"加密失败"伪装成"没设置"，凭据悄悄丢了）
    needs_key = bool(password_arg) or bool(key_arg)
    master_key = secretstore.load_master_key() if needs_key else None
    if needs_key and master_key is None:
        return _host_detail_response(
            request, conn, scope, project, asset,
            error="密钥不可读，无法保存该主机的 SSH 凭据"
                  "（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）",
        )

    try:
        host_dao.upsert_credential_override(
            scope, conn, project_id, ip,
            username=username, password=password_arg, key_path=key_arg,
            port=port_value,
            master_key=master_key,
        )
    except projects_dao.SecretKeyUnavailableError:
        # 竞态兜底：上面查过的密钥在两次调用之间被换掉/删掉时，DAO 会抛这个异常。
        # 不捕获的话就是 500，而这里能给出一句可操作的中文提示。
        return _host_detail_response(
            request, conn, scope, project, asset,
            error="密钥不可读，无法保存该主机的 SSH 凭据"
                  "（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）",
        )

    audit_dao.record(
        conn, action="set_host_credential_override", user_id=user.id,
        object_type="host_credential", object_id=ip, project_id=project_id,
        # 只记结构事实：用户名 + 两个"是否变化"的布尔 + 端口"是否变化"的布尔。
        # **绝不放密码/密文/路径**
        detail={
            "ip": ip,
            "username": username,
            "password_changed": password_arg is not None,
            "key_path_changed": key_arg is not None,
            "port_changed": port_value is not None,
        },
        ip=deps.client_ip(request),
    )
    return _redirect(f"{_monitoring_of(project_id)}/hosts/{quote(ip)}")


@router.post(
    "/projects/{project_id}/monitoring/hosts/{ip}/agent-token", dependencies=_REQUIRE_EDIT
)
def manage_agent_token(
    request: Request,
    project_id: str,
    ip: str,
    action: str = Form("generate"),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """生成 / 吊销本机的上报令牌（``EDIT_PROJECT``）。

    ``generate``：**当场 200 渲染**详情页并把一行安装命令显示出来（**不 303**——重定向会丢明文；
    令牌在服务端只留 sha256，没有任何"再取出来"的路径）。刷新结果页会**重新提交**并生成**新**
    令牌、作废旧令牌，按钮文案已提示这一点。

    ``revoke``：清哈希并把采集方式切回 ssh（同一事务，见 DAO）。

    审计只记结构事实与动作：**绝不记令牌明文**。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    asset = host_dao.get_asset(scope, conn, project_id, ip)
    if asset is None:
        return _not_found(request)
    if action not in _AGENT_TOKEN_ACTIONS:
        return _host_detail_response(
            request, conn, scope, project, asset, error="未知的令牌操作（只支持生成 / 吊销）"
        )

    if action == "revoke":
        removed = agent_collect.revoke_token(scope, conn, project_id, ip)
        audit_dao.record(
            conn,
            action="revoke_host_agent_token",
            user_id=user.id,
            object_type="host_agent",
            object_id=ip,
            project_id=project_id,
            detail={"ip": ip, "removed": removed},
            ip=deps.client_ip(request),
        )
        return _redirect(f"{_monitoring_of(project_id)}/hosts/{quote(ip)}")

    issued = agent_collect.generate_token(scope, conn, project_id, ip)
    audit_dao.record(
        conn,
        action="generate_host_agent_token",
        user_id=user.id,
        object_type="host_agent",
        object_id=ip,
        project_id=project_id,
        # 只记"这台机器生成过令牌"这个事实；明文与哈希都不放
        detail={"ip": ip},
        ip=deps.client_ip(request),
    )
    base = _server_base_url(request)
    command = (
        f"curl -fsSL {base}/api/agent/install.sh"
        f" -H 'Authorization: Bearer {issued.token}' | sudo sh"
    )
    return _host_detail_response(request, conn, scope, project, asset, agent_command=command)


@router.post(
    "/projects/{project_id}/monitoring/hosts/{ip}/delete", dependencies=_REQUIRE_EDIT
)
def delete_host(
    request: Request,
    project_id: str,
    ip: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """删除主机**及其全部历史指标**（两者之间没有外键，见 ``host_monitor.delete_asset``）。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    removed, metrics_removed = host_dao.delete_asset(scope, conn, project_id, ip)
    if not removed:
        return _not_found(request)

    audit_dao.record(
        conn,
        action="delete_host",
        user_id=user.id,
        object_type="host",
        object_id=ip,
        project_id=project_id,
        detail={"ip": ip, "metrics_removed": metrics_removed},
        ip=deps.client_ip(request),
    )
    return _redirect(f"{_monitoring_of(project_id)}?batch=delete&hits=1")


# ---------- SSH 凭据 ----------


@router.post("/projects/{project_id}/monitoring/credential", dependencies=_REQUIRE_EDIT)
def save_credential(
    request: Request,
    project_id: str,
    username: str = Form(""),
    password: str = Form(""),
    key_path: str = Form(""),
    port: str = Form(""),
    clear_password: str = Form(""),
    clear_key_path: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存 / 部分清空项目级 SSH 凭据（``EDIT_PROJECT``）。

    三态语义与 ``project.webhook`` 完全一致（``upsert_credential`` 实现）：

    - 输入框留空 + 没勾"清除" ⇒ ``None`` = **不修改**；
    - 勾了"清除" ⇒ ``""`` = 显式清空；
    - 填了值 ⇒ 加密落库。

    端口字段 ``port`` 参考**主机级**覆盖的同名处理（v8 起项目级也能改端口）：表单空串 /
    缺省 → ``None``（保留现有值，DAO 不动）；合法整数 1-65535 → 写新值。范围校验在路由层做。

    **明文绝不回显**：保存成功后 303 回列表页，页面只显示三态文案。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    username = (username or "").strip()
    if not username:
        return _list_page(request, conn, scope, project, error="SSH 登录用户名不能为空")

    # 端口：空串 / 缺省 → ``None``（保留现有值），其它必须解析为 1-65535 的整数。
    # 与 `save_host_credential` / `instances._parse_port` 保持同一拒绝口径。
    port_raw = (port or "").strip()
    port_value: int | None
    if port_raw == "":
        port_value = None
    else:
        try:
            parsed = int(port_raw)
        except ValueError:
            return _list_page(
                request, conn, scope, project, error="SSH 端口必须是 1-65535 的整数"
            )
        if parsed < 1 or parsed > 65535:
            return _list_page(
                request, conn, scope, project, error="SSH 端口必须是 1-65535 的整数"
            )
        port_value = parsed

    password = password or ""
    key_path = key_path or ""
    password_arg: str | None = password if password else None
    key_path_arg: str | None = key_path if key_path else None
    if clear_password == "1":
        password_arg = ""
    if clear_key_path == "1":
        key_path_arg = ""

    # "要写非空秘密却没有密钥" ⇒ 明确报错；**绝不**退化成写空串（那会把"加密失败"伪装成"没设置"）
    needs_key = bool(password_arg) or bool(key_path_arg)
    master_key = secretstore.load_master_key() if needs_key else None
    if needs_key and master_key is None:
        return _list_page(
            request,
            conn,
            scope,
            project,
            error="密钥不可读，无法保存 SSH 凭据（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）",
        )

    try:
        host_dao.upsert_credential(
            scope,
            conn,
            project_id,
            username=username,
            password=password_arg,
            key_path=key_path_arg,
            port=port_value,
            master_key=master_key,
        )
    except projects_dao.SecretKeyUnavailableError:
        return _list_page(
            request,
            conn,
            scope,
            project,
            error="密钥不可读，无法保存 SSH 凭据（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）",
        )

    audit_dao.record(
        conn,
        action="set_host_credential",
        user_id=user.id,
        object_type="host_credential",
        object_id="",
        project_id=project_id,
        # 只记结构事实：用户名 + 三个"是否变化"的布尔。**绝不放密码/密文/路径**
        detail={
            "username": username,
            "password_changed": password_arg is not None,
            "key_path_changed": key_path_arg is not None,
            "port_changed": port_value is not None,
        },
        ip=deps.client_ip(request),
    )
    return _redirect(_monitoring_of(project_id))


# ---------- 采集 ----------


def _collect_page(
    request: Request,
    conn: sqlite3.Connection,
    scope: Scope,
    project,
    *,
    error: str = "",
    message: str = "",
    outcomes: list | None = None,
    selected: list[str] | None = None,
):
    """采集页上下文（首次渲染与"提交后重渲染"共用）。"""
    assets = host_dao.list_assets(scope, conn, project.slug, only_enabled=True)
    # 停用台数只为页面上那句"已跳过"提示：让"少了几台"是**说出来的**，而不是让人去数
    skipped = len(host_dao.list_assets(scope, conn, project.slug)) - len(assets)
    # 上报模式里"已下发、等主机回话"的主机：它们这一轮**不会有 SSH 结果**，
    # 不说出来就会被看成"点了采集却什么都没发生"。
    pending = [
        {
            "ip": state.ip,
            "kind": "手动" if state.request_kind == "manual" else "定时",
            "requested_at": state.request_at,
            "expires_at": state.request_expires_at,
        }
        for state in agent_dao.list_pending(scope, conn, project.slug)
    ]
    rows = []
    for asset in assets:
        summary = host_dao.get_metrics_summary(scope, conn, project.slug, asset.ip)
        rows.append(
            {
                "ip": asset.ip,
                "type": asset.type,
                "environment": asset.environment,
                "status": _host_status(summary),
                "has_metrics": bool(summary),
            }
        )
    return render(
        request,
        "host_collect.html",
        active="projects",
        project=project,
        rows=rows,
        total=len(rows),
        skipped=skipped,
        pending=pending,
        credential=_credential_view(scope, conn, project.slug),
        outcomes=outcomes or [],
        selected=selected or [],
        can_edit=_can_edit(request, project.slug),
        error=error,
        message=message,
    )


@router.post("/projects/{project_id}/monitoring/collect-all", dependencies=_REQUIRE_EDIT)
def collect_all_hosts_now(
    request: Request,
    project_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """项目页「主机巡检」按钮：**一键**采集该项目全部**已启用**主机（``EDIT_PROJECT``）。

    与既有 `/monitoring/collect` 的分工：那条是"勾选若干台 + 同步显示每台成败"的页面；
    本路由是"全量一键"，采完 **303 回采集页**看逐台明细（与项目页 HTTP/DB 巡检按钮
    "提交后看结果"的体验一致，也符合"提交-重定向-渲染"的既有形状）。

    **不做**后台线程/进度轮询：主机采集本身是同步且有总时间预算的（``ssh_collector`` 的常量），
    多一层轮次状态只会多一份需要维护的失败态。

    凭据不可用（``CredentialUnavailable``）→ 303 带 ``?error=<中文原因>`` 回采集页，
    而不是 500、也不是静默成功（AGENTS.md §4 第 5 条：面向用户的文案要可操作）。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    ips = [asset.ip for asset in host_dao.list_assets(scope, conn, project_id, only_enabled=True)]
    if not ips:
        return RedirectResponse(
            f"/projects/{project_id}/monitoring/collect?error="
            f"{quote('该项目没有已启用的主机：请先在主机监控页添加并启用主机')}",
            status_code=303,
        )

    try:
        # 与手动采集/定时采集共用同一把锁（`host_metrics` 没有唯一索引兜底）。
        # 这里**阻塞获取**：用户点了按钮就该等结果（上报模式的主机是异步的，
        # 由 dispatch 分流后写进 pending，页面上显示「待上报」）。
        with host_collect.COLLECTION_LOCK:
            result = host_collect.dispatch_collection(
                scope, conn, project_id, ips, kind="manual"
            )
    except host_collect.CredentialUnavailable as exc:
        return RedirectResponse(
            f"/projects/{project_id}/monitoring/collect?error={quote(str(exc))}",
            status_code=303,
        )

    outcomes = result.outcomes
    ok_hosts = sum(1 for outcome in outcomes if outcome.ok)
    saved = sum(outcome.metrics_saved for outcome in outcomes)
    audit_dao.record(
        conn,
        action="collect_host_metrics",
        user_id=user.id,
        object_type="batch_hosts",
        object_id="",
        project_id=project_id,
        # 只记计数：**不记**凭据、不记指标原文（与页面上的「立即采集」同口径）。
        # `hosts` 是"本轮涉及的台数"（同步 + 待上报），pending 单独一个键。
        detail={
            "hosts": len(outcomes) + len(result.pending),
            "ok_hosts": ok_hosts,
            "metrics_saved": saved,
            "pending": len(result.pending),
        },
        ip=deps.client_ip(request),
    )
    return RedirectResponse(
        f"/projects/{project_id}/monitoring/collect?error=&ok={ok_hosts}"
        f"&short={len(outcomes) - ok_hosts}&pending={len(result.pending)}",
        status_code=303,
    )


@router.get("/projects/{project_id}/monitoring/collect", dependencies=_REQUIRE_EDIT)
def collect_page(
    request: Request,
    project_id: str,
    error: str = "",
    ok: str = "",
    short: str = "",
    pending: str = "",
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """手动触发采集的页面（``EDIT_PROJECT``）。

    ``error`` 由「主机巡检」一键采集的 303 回跳带回来（凭据缺失/不可用等中文原因）；
    ``ok`` / ``short`` 是一键采集的计数（显示"采集完成：成功 N 台 · 未能采全 M 台"）；
    ``pending`` 是**上报模式**下发成功的台数（它们要等下一次心跳，不在这次的结果里）。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    message = ""
    if pending.isdigit() and int(pending) > 0:
        message = (
            f"已向 {int(pending)} 台上报模式的主机下发采集请求："
            "它们会在下一次心跳（最迟 1 分钟）后上报，本页会自动刷新。"
        )
    elif ok or short:
        message = f"采集完成：成功 {ok or '0'} 台 · 未能采全 {short or '0'} 台"
    return _collect_page(request, conn, scope, project, error=error, message=message)


@router.post("/projects/{project_id}/monitoring/collect", dependencies=_REQUIRE_EDIT)
def run_collect(
    request: Request,
    project_id: str,
    ip: list[str] = Form([]),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """同步采集所选主机，**当场**在页面上显示每台的成败（``EDIT_PROJECT``）。

    刻意**不**做"提交后 303 看结果"：采集结果是一条条的具体事实（哪台失败、为什么），
    用查询串传不回来。这也与"校验失败 200 原地重渲染"的既有口径一致。

    采集本身是同步 + 有总时间预算的（``host_collect`` / ``ssh_collector`` 的常量），
    所以不需要 SSE、不需要后台任务队列、也不需要 ``/collect/status`` 轮询端点。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    selected = [value for value in ip if value and value.strip()]
    if not selected:
        return _collect_page(
            request, conn, scope, project, error="请至少选择一台主机", selected=[]
        )

    try:
        # 与定时采集共用一把锁：两路同时写 `host_metrics` 会灌重复行（该表没有唯一索引）。
        # 手动路径**阻塞获取**——用户点了「立即采集」就该等到结果（上报模式的主机是异步的，
        # 由 dispatch 分流后写进 pending，页面上显示「待上报」）。
        with host_collect.COLLECTION_LOCK:
            result = host_collect.dispatch_collection(
                scope, conn, project_id, selected, kind="manual"
            )
    except host_collect.CredentialUnavailable as exc:
        # 200 重渲染（不是 303）：没有跳转目标语义，用户要就地看到"该去配凭据"
        return _collect_page(
            request, conn, scope, project, error=str(exc), selected=selected
        )

    outcomes = result.outcomes
    saved = sum(outcome.metrics_saved for outcome in outcomes)
    ok_hosts = sum(1 for outcome in outcomes if outcome.ok)
    audit_dao.record(
        conn,
        action="collect_host_metrics",
        user_id=user.id,
        object_type="host",
        object_id="",
        project_id=project_id,
        # 只记计数与状态：**不记**凭据、不记指标原文。
        # `hosts` 是本轮涉及的台数（同步 + 待上报），pending 单独一个键。
        detail={
            "hosts": len(outcomes) + len(result.pending),
            "ok_hosts": ok_hosts,
            "metrics_saved": saved,
            "pending": len(result.pending),
        },
        ip=deps.client_ip(request),
    )
    return _collect_page(request, conn, scope, project, outcomes=outcomes, selected=selected)


@router.post("/projects/{project_id}/monitoring/schedule", dependencies=_REQUIRE_EDIT)
def save_schedule(
    request: Request,
    project_id: str,
    schedule_enabled: str = Form(""),
    schedule_time: str = Form(""),
    next_target: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存"定时采集"的开关与时刻（``EDIT_PROJECT``，与 role 表里 project_admin
    的"项目内的…调度…配置"一致）。

    时刻在这里**先校验一次**（DAO 还会再挡一次）：非法值要给用户一行中文说明，
    而不是把坏值写进库——坏值落库的表现是"开关开着但永远不跑"。

    ``next_target`` 决定**保存后回跳哪一页**（项目页的「定时巡检」卡片传 ``"project"``）：
    闭集白名单，只做等值判断——**绝不把用户传来的值拼进 ``Location``**（那是开放重定向）。
    未知 / 缺省（老表单没有这个字段）一律回落到监控页，行为与加这个字段之前一致。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    # 归一化后再判：浏览器只会提交 value（"1"）或什么都不提交，所以 "0"/"false" 只可能
    # 来自**手工构造的 POST**；这里连大小写与首尾空白一起收口，与 DAO 的严格性一致
    # （坏值绝不能落成"开关开着但永远不跑"）。
    enabled = (schedule_enabled or "").strip().lower() not in ("", "0", "false")
    time_text = (schedule_time or "").strip() or "02:00"
    if not projects_dao.SCHEDULE_TIME_RE.match(time_text):
        # DAO 的 `set_schedule_config` 同样校验（纵深防御）：路由这层先挡，是为了给用户
        # 中文说明并**不落库**，而不是让越界的坏值落库成"开着但永不触发"。
        #
        # 从项目页提交时**不能**在这里原地渲染项目页：`routes_projects` 要导入本模块的
        # `schedule_view`，反向再导入就成了模块级循环导入。所以回跳项目页并带 `?schedule=bad`，
        # 由项目页用自己的错误区显示（**不回显用户输入**）。
        if next_target == "project":
            return _redirect(f"/projects/{project_id}?schedule=bad")
        return _list_page(
            request, conn, scope, project,
            error=f"时刻格式必须是 HH:MM（24 小时制）：{time_text}",
        )

    projects_dao.set_schedule_config(
        scope, conn, project_id, enabled=enabled, time=time_text
    )
    audit_dao.record(
        conn,
        action="set_collect_schedule",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        # 只记结构事实，绝不放任何凭据
        detail={"enabled": enabled, "time": time_text},
        ip=deps.client_ip(request),
    )
    if next_target == "project":
        return _redirect(f"/projects/{project_id}?schedule=ok")
    return _redirect(f"/projects/{project_id}/monitoring?schedule=ok")


# ---------- 详情页 ----------


def _host_detail_response(
    request: Request,
    conn: sqlite3.Connection,
    scope: Scope,
    project,
    asset,
    *,
    error: str = "",
    days: int = 7,
    page: int = 1,
    agent_command: str = "",
):
    """详情页上下文的**唯一**构造点：GET 与"凭据表单校验失败 200 重渲染"共用。

    ⚠️ 这是普通函数、**不是路由**：``@router.get`` 必须留在下面 `host_detail_page` 上。
    复制一份装饰器会产出两条同路径的 GET 路由，后注册的那条永远不命中，路由清单守卫会红。

    ``agent_command`` 由**调用方**算好传进来（只有"刚生成令牌"那一次才有值）：
    在这里拼会让它变成"每次渲染都有的东西"，而明文令牌除了那一刻**无处可取**。
    """
    snapshots = _snapshots(scope, conn, project.slug, asset.ip, days)
    pages = max(1, -(-len(snapshots) // HISTORY_PAGE_SIZE))
    current = min(page, pages)
    start = (current - 1) * HISTORY_PAGE_SIZE

    summary = host_dao.get_metrics_summary(scope, conn, project.slug, asset.ip)

    return render(
        request,
        "host_detail.html",
        active="projects",
        project=project,
        agent=_agent_view(scope, conn, project.slug, asset.ip),
        agent_command=agent_command,
        asset={
            "ip": asset.ip,
            "type": asset.type,
            "environment": asset.environment,
            "notes": asset.notes,
            # 详情页要能说出「已停用」：收藏的/直接粘贴的 URL 不会经过列表页，
            # 页面自己必须讲真话（否则会显示「立即采集」，点进去那台机器又不在采集范围内）。
            "enabled": asset.enabled,
            "updated_at": asset.updated_at,
        },
        has_metrics=bool(summary),
        metric_rows=_metric_rows(summary),
        trends=_trends(snapshots),
        # 「较窗口起点」与折线图用**同一份**窗口快照：不额外查库（设计 §2.1）。
        growth_rows=_growth_rows(snapshots),
        days=days,
        page=current,
        pages=pages,
        total_snapshots=len(snapshots),
        snapshots=[
            {
                "at": at,
                "relative": _relative_time(at),
                # ⚠️ 键名不能叫 ``values``：Jinja 里 ``row.values`` 会解析到 dict 自带的
                # ``.values()`` 方法（而不是键），渲染时炸成
                # ``'builtin_function_or_method object' has no attribute 'items'``。
                "texts": {
                    spec.name: _display_value(spec, snapshot.get(spec.name))
                    for spec in COLLECTION_COMMANDS
                    if not spec.is_numeric
                },
                "numbers": [
                    _display_value(spec, snapshot.get(spec.name))
                    for spec in COLLECTION_COMMANDS
                    if spec.is_numeric
                ],
            }
            for at, snapshot in snapshots[start : start + HISTORY_PAGE_SIZE]
        ],
        numeric_columns=[
            {"name": spec.name, "label": spec.label}
            for spec in COLLECTION_COMMANDS
            if spec.is_numeric
        ],
        last_collected=_relative_time(
            host_dao.latest_collected_at(scope, conn, project.slug)
        ),
        can_edit=_can_edit(request, project.slug),
        credential=_credential_view(scope, conn, project.slug, ip=asset.ip),
        error=error,
    )


@router.get("/projects/{project_id}/monitoring/hosts/{ip}", dependencies=_REQUIRE_VIEW)
def host_detail_page(
    request: Request,
    project_id: str,
    ip: str,
    days: str = Query("7"),
    page: str = Query("1"),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """单机详情：当前 14 个指标 + 3 张趋势图 + 历史快照表（``VIEW_REPORTS``）。

    ``days`` / ``page`` 用 :func:`_parse_int` 收口：手工输入 ``?days=abc&page=-5`` 时
    应当照常渲染页面，而不是返回框架的 422 JSON。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    asset = host_dao.get_asset(scope, conn, project_id, ip)
    if asset is None:
        return _not_found(request)

    window = _parse_int(days, 7, low=_MIN_DAYS, high=_MAX_DAYS)
    # 先用 1 页算出总页数，再把页码夹进 [1, pages]（`_host_detail_response` 内部会再夹一次）
    return _host_detail_response(
        request, conn, scope, project, asset,
        days=window, page=_parse_int(page, 1, low=1, high=_MAX_DAYS),
    )


# ==================== JSON API ====================
# 这些端点是"页面之外"的机器接口（当前的页面全部服务端渲染，不 fetch）。
# 路径同样必须在项目作用域下——否则 require_project 拿不到 project_id（模块 docstring）。


@router.get("/projects/{project_id}/monitoring/api/assets", dependencies=_REQUIRE_VIEW)
def list_assets_api(
    request: Request,
    project_id: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict[str, Any]:
    """项目的主机资产列表。

    Returns:
        ``{"assets": [{ip, type, environment, notes, enabled, updated_at}]}``
    """
    assets = host_dao.list_assets(scope, conn, project_id)
    return {
        "assets": [
            {
                "ip": a.ip,
                "type": a.type,
                "environment": a.environment,
                "notes": a.notes,
                # 机器接口必须能分辨"停用"：停用 = 不采集、不进报告（AGENTS.md §4.6）。
                # 缺了这个字段，调用方只能把停用主机当成启用主机，两边对同一份数据的结论就不同了。
                "enabled": a.enabled,
                "updated_at": a.updated_at,
            }
            for a in assets
        ]
    }


@router.get(
    "/projects/{project_id}/monitoring/api/assets/{ip}",
    dependencies=_REQUIRE_VIEW,
    response_model=None,
)
def get_asset_api(
    request: Request,
    project_id: str,
    ip: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict[str, Any] | PlainTextResponse:
    """单个主机资产；不存在 → 404。

    Returns:
        ``{"asset": {ip, type, environment, notes, enabled, updated_at}}``
    """
    asset = host_dao.get_asset(scope, conn, project_id, ip)
    if asset is None:
        return PlainTextResponse("主机不存在", status_code=404)
    return {
        "asset": {
            "ip": asset.ip,
            "type": asset.type,
            "environment": asset.environment,
            "notes": asset.notes,
            # 与列表接口同口径：``enabled`` 必须出现在单个资产的载荷里。
            "enabled": asset.enabled,
            "updated_at": asset.updated_at,
        }
    }


@router.get("/projects/{project_id}/monitoring/api/metrics", dependencies=_REQUIRE_VIEW)
def list_metrics_api(
    request: Request,
    project_id: str,
    ip: str = Query(..., description="主机 IP 地址"),
    days: int = Query(7, ge=1, le=365, description="查询天数（默认 7 天，最大 365 天）"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict[str, Any]:
    """主机的历史指标（最新在前）。

    Returns:
        ``{"metrics": [{metric, value, text_value, collected_at}]}``
    """
    metrics = host_dao.list_metrics(scope, conn, project_id, ip, days)
    return {
        "metrics": [
            {
                "metric": m.metric,
                "value": m.value,
                "text_value": m.text_value,
                "collected_at": m.collected_at,
            }
            for m in metrics
        ]
    }


@router.get(
    "/projects/{project_id}/monitoring/api/metrics/summary",
    dependencies=_REQUIRE_VIEW,
    response_model=None,
)
def get_metrics_summary_api(
    request: Request,
    project_id: str,
    ip: str = Query(..., description="主机 IP 地址"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict[str, Any] | PlainTextResponse:
    """主机**最新**指标摘要；该主机一条指标都没有 → 404。"""
    summary = host_dao.get_metrics_summary(scope, conn, project_id, ip)
    if not summary:
        return PlainTextResponse("主机无指标数据", status_code=404)
    return {"summary": summary}


# ==================== 报告导出（自包含 HTML）====================


def _report_filename(project_name: str, now: datetime | None = None) -> str:
    """报告下载用的文件名；项目名必须过 ``safe_name_component``（AGENTS.md §5 的硬约定）。

    项目名是自由文本（项目管理员可改），直接拼进文件名会带上 ``/``、``..`` 之类；
    别处另写一套清洗一定会与 ``core/report.py`` 漂移。
    """
    stamp = (now or datetime.now()).strftime("%Y%m%d")
    component = safe_name_component(project_name)
    prefix = f"{component}-" if component else ""
    return f"主机监控-{prefix}{stamp}.html"


@router.get(
    "/projects/{project_id}/monitoring/report",
    dependencies=_REQUIRE_VIEW,
    response_class=HTMLResponse,
)
def export_report(
    request: Request,
    project_id: str,
    inline: bool = Query(False),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> HTMLResponse:
    """导出项目的主机巡检报告（自包含 HTML，可直接分享）。

    只含**启用**主机（停用 = 不纳入巡检范围，报告里另有一行口径说明）。
    一台可报的主机都没有时返回一段中文提示页（**不是** 404：项目存在、只是没有可报的对象）。
    提示页还要区分两种"没有"：「暂无主机数据」是**一台都没录**，「全部主机已停用（未纳入报告）」
    是**录了但都被停用**——后者的下一步操作（去列表页启用）与前者的（去录入）完全不同，
    合成一句话会让人以为数据丢了。

    ``?inline=1`` = 管理端预览（disposition 换 ``inline`` + CSP/nosniff），内容与下载**逐字相同**。
    报告是**现生成**的（不是"从 DB 重建"），所以审计 ``detail`` 只记 ``kind``，不写 ``rebuilt``。

    ⚠️ 「暂无主机数据」那条提示页与"正常生成报告"**共用同一个出口**：先拿到 ``response``，
    再无差别地加 disposition / inline 头与记审计。别在空主机分支里提前 ``return`` ——
    那样 `?inline=1` 在那条路径上既没有 inline/CSP/nosniff，也不写审计，与字面口径不符。
    """
    from ..reporter.html_report import generate_monitoring_report

    # 与同文件其它预览路由一致地收口：项目不存在 → 统一 404（`_REQUIRE_VIEW` 实际上已经保证
    # 它存在，这里是为了让下面 `project.slug` / `project.name` 的使用不依赖那个隐含前提）。
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    assets = host_dao.list_assets(scope, conn, project_id, only_enabled=True)
    if not assets:
        # 看着像多余的第二次查询，其实是唯一能把两种空态分开的判据（``only_enabled`` 已经把
        # 停用行滤掉了，从空列表本身反推不出"到底是没录还是全停用"）。
        has_any = bool(host_dao.list_assets(scope, conn, project_id))
        heading = "全部主机已停用（未纳入报告）" if has_any else "暂无主机数据"
        response = HTMLResponse(
            "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<title>主机监控报告</title></head><body>"
            f"<h1>{heading}</h1>"
            f"<p><a href=\"{_monitoring_of(project_id)}\">返回主机监控</a></p>"
            "</body></html>"
        )
    else:
        host_summaries: list[dict[str, Any]] = [
            {
                "asset": {
                    "ip": asset.ip,
                    "type": asset.type,
                    "environment": asset.environment,
                    "notes": asset.notes,
                },
                "summary": host_dao.get_metrics_summary(scope, conn, project_id, asset.ip),
            }
            for asset in assets
        ]
        response = HTMLResponse(content=generate_monitoring_report(project_id, host_summaries))

    # 文件名两条路径同源（`_report_filename`），提示页也带同一个 disposition —— 它确实把
    # "报告"页发出去了，只是内容是提示文案。
    filename = _report_filename(project.name)
    # RFC 5987：中文文件名只能用 filename*（裸 filename= 会被浏览器按 latin-1 糟蹋）
    response.headers["Content-Disposition"] = (
        "attachment; filename=\"monitoring-report.html\"; "
        f"filename*=UTF-8''{quote(filename)}"
    )
    # 监控报告原先**没有**审计（只导出 HTML）；补上读审计，这样"预览/下载监控报告"也可追溯。
    # 提示页同样记：`detail` 与正常分支同形（`object_type="project"`、`object_id=project.slug`）。
    audit_report_read(
        conn,
        inline=inline,
        user=user,
        object_type="project",
        object_id=project.slug,
        project_id=project.slug,
        detail={"kind": "monitoring"},
        ip=deps.client_ip(request),
    )
    if inline:
        response.headers.update(inline_report_headers(filename))
    return response


@router.get(
    "/projects/{project_id}/monitoring/report/preview", dependencies=_REQUIRE_VIEW
)
def preview_monitoring_report(
    request: Request,
    project_id: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
):
    """主机监控报告的**管理端预览页**（外壳 + 沙箱 iframe）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    hosts = host_dao.list_assets(scope, conn, project_id, only_enabled=True)
    return render(
        request,
        "report_preview.html",
        active="projects",
        title=f"报告预览 · 主机监控 · {project.name}",
        meta=[
            ("项目", project.name),
            ("已启用主机", f"{len(hosts)} 台"),
            # 报告是**现生成**的（每次请求都重跑一遍），所以"生成时间"就是这一刻。
            # ⚠️ 用**绝对时间**而不是 `_relative_time`：后者对"此刻"恒等于「刚刚」，等于没信息；
            # 格式与报告自己页脚的时间口径一致（`%Y-%m-%d %H:%M`）。
            ("生成时间", f"{datetime.now().astimezone():%Y-%m-%d %H:%M}"),
        ],
        iframe_url=f"/projects/{project.slug}/monitoring/report?inline=1",
        download_url=f"/projects/{project.slug}/monitoring/report",
        back_url=f"/projects/{project.slug}/monitoring",
        note="预览对脚本做了安全限制；要看原始效果请下载后本地打开。",
    )


#: xlsx 的 MIME（`openpyxl` 产出的就是一个 zip 容器）。
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

#: 周报**生成不可用**时的响应文案（模板缺失 / 依赖没装）。刻意**不含路径**：
#: 异常文本里有服务端绝对路径，而任何 `VIEW_REPORTS` 用户都能看到响应体 —— 完整原因只进日志。
#: 下载口与预览页**共用这一份**，避免两处文案各自漂移。
_WEEKLY_UNAVAILABLE_MESSAGE = "周报模板缺失，请联系管理员（详见服务端日志）"


@router.get(
    "/projects/{project_id}/monitoring/weekly-report",
    dependencies=_REQUIRE_VIEW,
)
def export_weekly_report(
    request: Request,
    project_id: str,
    week: str = Query(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
):
    """导出**周巡检报告**（Excel）。

    - 默认周期 = **上一个完整自然周**；``?week=YYYY-MM-DD`` 取该日期所在的那一周。
    - 权限与其它报告一致（``VIEW_REPORTS``）；下载**写审计**（只记周区间与台数，不记 IP 明细）。
    - **按需生成、不落盘归档**（YAGNI）：要留档就把文件存到自己那儿。
    - 0 台已启用主机**也返回一份 xlsx**（详情表里有一行说明），不是错误页——与
      `/monitoring/report` 那个 HTML 提示页的取舍不同：周报是"给出去填的表"，空表也是表。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    from ..reporter.xlsx_weekly import WeeklyReportUnavailable, render_weekly_workbook
    from ..weekly_report import build_weekly_report, resolve_week

    window = resolve_week(week or None)
    report = build_weekly_report(scope, conn, project, window=window)
    try:
        content = render_weekly_workbook(report)
    except WeeklyReportUnavailable as exc:
        # 模板缺失 / 依赖漏装：**完整原因只进日志**（异常文本里有服务端绝对路径），
        # 响应体给不含路径的中文——任何 VIEW_REPORTS 用户都看得到它。
        _logger.exception("周巡检报告生成失败：%s", exc)
        return PlainTextResponse(_WEEKLY_UNAVAILABLE_MESSAGE, status_code=500)

    audit_dao.record(
        conn,
        action="download_weekly_report",
        user_id=user.id,
        object_type="project",
        object_id=project.slug,
        project_id=project.slug,
        detail={"week": window.label, "hosts": len(report.hosts)},
        ip=deps.client_ip(request),
    )

    filename = (
        f"周巡检报告_{safe_name_component(project.name)}_{window.monday.isoformat()}.xlsx"
    )
    response = Response(content=content, media_type=XLSX_MIME)
    # RFC 5987：中文文件名只能用 filename*（裸 filename= 会被按 latin-1 糟蹋）。
    response.headers["Content-Disposition"] = (
        "attachment; filename=\"weekly-report.xlsx\"; "
        f"filename*=UTF-8''{quote(filename)}"
    )
    return response


@router.get(
    "/projects/{project_id}/monitoring/weekly-report/preview", dependencies=_REQUIRE_VIEW
)
def preview_weekly_report(
    request: Request,
    project_id: str,
    week: str = Query(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
):
    """周报的**管理端预览页**：服务端把 xlsx 转成表格（浏览器不能原生渲染 xlsx）。

    这是四个预览页里**唯一自己写审计**的一个（`preview_weekly_report`）：表格是它渲染的，
    没有第二次请求；另外三个 HTML 预览页只是外壳，字节由 iframe 那次 `?inline=1` 发出去、
    由那边记 `preview_report`——**同一次浏览只留一条审计**。
    """
    from ..reporter.xlsx_preview import workbook_to_sheets
    from ..reporter.xlsx_weekly import WeeklyReportUnavailable, render_weekly_workbook
    from ..weekly_report import build_weekly_report, resolve_week

    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    window = resolve_week(week or None)
    report = build_weekly_report(scope, conn, project, window=window)
    try:
        sheets = workbook_to_sheets(render_weekly_workbook(report))
    except WeeklyReportUnavailable as exc:
        # 与下载口同款脱敏：异常文本含服务端绝对路径，**只进日志**。
        _logger.exception("周报预览生成失败：%s", exc)
        return PlainTextResponse(_WEEKLY_UNAVAILABLE_MESSAGE, status_code=500)

    audit_dao.record(
        conn,
        action="preview_weekly_report",
        user_id=user.id,
        object_type="project",
        object_id=project.slug,
        project_id=project.slug,
        detail={"week": window.label, "hosts": len(report.hosts)},
        ip=deps.client_ip(request),
    )
    download = f"/projects/{project.slug}/monitoring/weekly-report"
    if week:
        download = f"{download}?week={quote(week)}"
    return render(
        request,
        "report_preview.html",
        active="projects",
        title=f"报告预览 · 周巡检报告 · {project.name}",
        meta=[("项目", project.name), ("报告周期", window.label), ("纳入主机", f"{len(report.hosts)} 台")],
        sheets=sheets,
        download_url=download,
        back_url=f"/projects/{project.slug}/monitoring",
        note="近似预览：不还原颜色、数字格式与换行；正式填报请下载 xlsx。",
    )
