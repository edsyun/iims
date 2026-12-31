# tests/test_server_web_monitoring.py
"""主机监控 Web 界面与 JSON API：``/projects/{project_id}/monitoring…``。

**本文件的第一价值是回归"6 条监控路由全部 500"这条真缺陷**（见规划 §0 的 F2）：
那些路由的路径里**没有** ``{project_id}`` 占位符，而 ``deps.require_project`` **只从**
``request.path_params`` 取这个键（``deps.py`` 里那段"结构性消失"的说明），于是每一请求都在
依赖解析期抛 ``RuntimeError`` → 500。1293 条测试全绿也没人发现——**没有任何用例打到过它们**。

所以这里放两类"结构性"护栏，而不是只测几个 happy path：

1. :func:`test_every_monitoring_route_is_project_scoped`：源码/路由表扫描——本模块每条路由的
   路径都必须以 ``/projects/{project_id}`` 开头（写错名字或漏掉占位符就红）；
2. :func:`test_no_monitoring_route_returns_5xx`：把每条 GET 路由都真请求一遍，断言 **< 500**
   （旧实现下这条会在 6 条上一起红）。

**权限**：查看 = ``require_project(VIEW_REPORTS)``；写 = ``require_project(EDIT_PROJECT)``。
"""

from __future__ import annotations

import json
import re
import sqlite3

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import agent_collect, db, host_collect, paths, secretstore  # noqa: E402
from iims_server.collector.ssh_collector import (  # noqa: E402
    COLLECTION_COMMANDS,
    HOST_DISK_WARN_PERCENT,
)
from iims_server.dao import audit as audit_dao  # noqa: E402
from iims_server.dao import host_agent as agent_dao  # noqa: E402
from iims_server.dao import host_keys_dao  # noqa: E402
from iims_server.dao import host_monitor as host_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from iims_server.web import routes_monitoring_views  # noqa: E402
from iims_server.web import routes_monitoring_forms  # noqa: E402
from iims_server.web import routes_monitoring_reports  # noqa: E402
from iims_server.web.routes_monitoring import router as monitoring_pages_router  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

_IP = "203.0.113.4"

#: 路径占位符（``{project_id}`` / ``{ip}``）。
_PARAM_RE = re.compile(r"\{([^}/]+)\}")


def _csrf(client, slug: str) -> str:
    """从列表页取一个可提交的 CSRF token（凭据表单的隐藏域）。

    刻意**不从 cookie 取**：登录页那次事故就是"隐藏域渲染成空值，而读 cookie 的助手
    把它藏了起来"。这里要求隐藏域里真的有值。
    """
    page = client.get(f"/projects/{slug}/monitoring")
    token = extract_csrf(page.text)
    assert token, "监控列表页没有可提交的 csrf_token（隐藏域为空？）"
    return token


@pytest.fixture
def world(server_app, server_admin):
    """一个项目 + 两台主机（含一条指标），用超管 ``root`` 操作。"""
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="演示项目")
    host_dao.upsert_asset(
        all_scope(), conn, project.slug, _IP, "应用服务器", "腾讯云", "备注"
    )
    host_dao.upsert_asset(
        all_scope(), conn, project.slug, "203.0.113.8", "数据库服务器", "腾讯云", ""
    )
    host_dao.insert_metrics(
        all_scope(), conn, project.slug, _IP,
        [("cpu_usage", 23.5, None), ("system_type", None, "CentOS 7.9")],
    )
    conn.close()
    return {"slug": project.slug}


def _login(client, login):
    login("root", "RootSecret123")


_HOST_KEY = "SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
_NEXT_HOST_KEY = "SHA256:BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBA"


@pytest.fixture
def host_key_form(server_client, world, login):
    _login(server_client, login)
    url = f"/projects/{world['slug']}/monitoring/hosts/{_IP}/ssh-host-key"
    page = server_client.get(url)
    assert page.status_code == 200
    assert "尚未固定" in page.text
    return url, {
        "csrf_token": extract_csrf(page.text), "port_snapshot": "22",
        "revision_snapshot": "0", "fingerprint": _HOST_KEY,
    }


def test_host_key_rotation_rejects_stale_form_and_audits(server_client, world, host_key_form):
    url, form = host_key_form
    assert server_client.post(url, data=form, follow_redirects=False).status_code == 303
    assert _HOST_KEY in server_client.get(url).text

    next_form = {**form, "fingerprint": _NEXT_HOST_KEY}
    assert server_client.post(url, data=next_form).status_code == 409
    next_form["revision_snapshot"] = "1"
    stale_port = {**next_form, "port_snapshot": "2222"}
    assert server_client.post(url, data=stale_port).status_code == 409
    assert server_client.post(url, data=next_form, follow_redirects=False).status_code == 303
    assert _NEXT_HOST_KEY in server_client.get(url).text

    with db.connect(paths.db_file()) as conn:
        assert host_keys_dao.get(all_scope(), conn, world["slug"], _IP, 22) == _NEXT_HOST_KEY
        rows = conn.execute(
            "SELECT project_id, object_id, detail_json FROM audit_log "
            "WHERE action = 'set_ssh_host_key' ORDER BY id"
        ).fetchall()
    assert [(row["project_id"], row["object_id"]) for row in rows] == [(world["slug"], _IP)] * 2
    assert [json.loads(row["detail_json"]) for row in rows] == [
        {"port": 22, "state": "set"}, {"port": 22, "state": "rotated"},
    ]

    assert server_client.post(
        url, data={**form, "revision_snapshot": "2"}, follow_redirects=False,
    ).status_code == 303
    assert _HOST_KEY in server_client.get(url).text
    assert server_client.post(url, data=next_form).status_code == 409


def test_host_key_rotation_requires_csrf_and_recent_reauth(server_client, host_key_form):
    url, form = host_key_form
    assert server_client.post(url, data={**form, "csrf_token": ""}).status_code == 400
    with db.connect(paths.db_file()) as conn:
        conn.execute("UPDATE session SET reauth_at = '2000-01-01T00:00:00+08:00'")
    response = server_client.post(url, data=form, headers={"referer": f"http://testserver{url}"},
                                  follow_redirects=False)
    assert response.status_code == 303
    assert "/reauth" in response.headers["location"]
    assert "尚未固定" in server_client.get(url).text


def test_host_key_rotation_rolls_back_on_audit_failure(
    server_client, world, host_key_form, monkeypatch,
):
    url, form = host_key_form

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("审计不可用")

    monkeypatch.setattr(audit_dao, "record_in_tx", unavailable)
    with pytest.raises(sqlite3.OperationalError, match="审计不可用"):
        server_client.post(url, data=form)
    with db.connect(paths.db_file()) as conn:
        assert host_keys_dao.get(all_scope(), conn, world["slug"], _IP, 22) is None


# ---------- 路由结构护栏（回归 F2） ----------

def test_every_monitoring_route_is_project_scoped():
    """每条监控路由的路径都必须以 ``/projects/{project_id}`` 开头。

    这是 F2 的**根因**护栏：``deps.require_project`` 只读 ``request.path_params["project_id"]``，
    路径里没有这个占位符（或名字写错）时依赖会在解析期抛 ``RuntimeError`` → 500，
    而那是一个"部署期缺陷"，不是单个页面用例能兜住的（每个路由都要单独记得测才行）。
    """
    all_routes = list(monitoring_pages_router.routes)
    all_routes += list(routes_monitoring_forms.router.routes)
    all_routes += list(routes_monitoring_reports.router.routes)
    paths_seen = {
        route.path
        for route in all_routes
        if getattr(route, "path", None)
    }
    assert paths_seen, "routes_monitoring.router 是空的：扫描失效"
    offenders = sorted(p for p in paths_seen if not p.startswith("/projects/{project_id}"))
    assert not offenders, (
        "这些监控路由没有落在项目作用域下（require_project 拿不到 project_id ⇒ 500）："
        f"{offenders}"
    )


def test_no_monitoring_route_returns_5xx(server_client, server_admin, world, login):
    """把每条 GET 路由真请求一遍：**一律不许 5xx**。

    404 是允许的（例如不存在的 ip），500 不是——旧实现下这里会在 6 条上一起红。
    参数按名字填成真实值；填不出来的（未来新增的未知参数）用 ``x`` 兜底，仍然要求非 5xx。
    """
    _login(server_client, login)
    slug = world["slug"]

    all_routes = list(monitoring_pages_router.routes)
    all_routes += list(routes_monitoring_forms.router.routes)
    all_routes += list(routes_monitoring_reports.router.routes)

    substitutions = {"project_id": slug, "ip": _IP}
    checked = 0
    for route in all_routes:
        methods = set(getattr(route, "methods", ()) or ())
        path = getattr(route, "path", "") or ""
        if "GET" not in methods:
            continue
        url = path
        for name in set(_PARAM_RE.findall(path)):
            url = url.replace("{" + name + "}", substitutions.get(name, "x"))
        response = server_client.get(url, follow_redirects=False)
        assert response.status_code < 500, (
            f"{path} 返回 {response.status_code}（监控路由不许 5xx）"
        )
        checked += 1

    # 非空跑护栏：4 条 API + 报告 = 5（后续加页面时这个数字要跟着涨）
    assert checked >= 5, f"只请求了 {checked} 条监控 GET 路由：扫描失效"


# ---------- 资产 API ----------

def test_api_assets_lists_project_hosts(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring/api/assets")

    assert response.status_code == 200
    payload = response.json()
    assert [a["ip"] for a in payload["assets"]] == ["203.0.113.4", "203.0.113.8"]
    assert payload["assets"][0]["type"] == "应用服务器"
    assert payload["assets"][0]["environment"] == "腾讯云"
    # 键集**逐键钉死**：机器接口少了 ``enabled`` 就分不出停用主机，而停用 = 不采集、不进报告
    # （AGENTS.md §4.6）——"字段在不在"必须由测试说，不能只靠人读代码。
    assert set(payload["assets"][0]) == {
        "ip", "type", "environment", "notes", "enabled", "updated_at"
    }
    assert payload["assets"][0]["enabled"] is True


def test_api_assets_report_disabled_hosts(server_client, server_admin, world, login):
    """``enabled`` 不是摆设：停用一台后必须给出 ``False``（否则 API 与列表页两个答案）。"""
    conn = db.connect(paths.db_file())
    host_dao.set_enabled_many(all_scope(), conn, world["slug"], [_IP], enabled=False)
    conn.close()
    _login(server_client, login)

    listing = server_client.get(
        f"/projects/{world['slug']}/monitoring/api/assets"
    ).json()
    by_ip = {a["ip"]: a for a in listing["assets"]}
    assert by_ip[_IP]["enabled"] is False
    assert by_ip["203.0.113.8"]["enabled"] is True

    single = server_client.get(
        f"/projects/{world['slug']}/monitoring/api/assets/{_IP}"
    ).json()["asset"]
    assert set(single) == {
        "ip", "type", "environment", "notes", "enabled", "updated_at"
    }
    assert single["enabled"] is False


def test_api_asset_detail_returns_one_host(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/api/assets/{_IP}"
    )

    assert response.status_code == 200
    assert response.json()["asset"]["ip"] == _IP
    assert response.json()["asset"]["enabled"] is True


def test_api_asset_detail_404_for_unknown_ip(server_client, server_admin, world, login):
    """404 必须来自**处理器**（"主机不存在"），而不是"路由不存在"——两者都是 404。"""
    _login(server_client, login)

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/api/assets/10.0.0.99"
    )

    assert response.status_code == 404
    assert "主机不存在" in response.text


# ---------- 指标 API ----------

def test_api_metrics_returns_rows(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/api/metrics", params={"ip": _IP, "days": 7}
    )

    assert response.status_code == 200
    metrics = {m["metric"]: m for m in response.json()["metrics"]}
    assert metrics["cpu_usage"]["value"] == 23.5
    assert metrics["system_type"]["text_value"] == "CentOS 7.9"


def test_api_metrics_summary_returns_latest(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/api/metrics/summary", params={"ip": _IP}
    )

    assert response.status_code == 200
    assert response.json()["summary"] == {"cpu_usage": 23.5, "system_type": "CentOS 7.9"}


def test_api_metrics_summary_404_when_host_has_no_metrics(
    server_client, server_admin, world, login
):
    """同上：404 来自处理器（"无指标数据"）而不是缺失路由。"""
    _login(server_client, login)

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/api/metrics/summary",
        params={"ip": "203.0.113.8"},
    )

    assert response.status_code == 404
    assert "无指标数据" in response.text


# ---------- 报告 ----------

def test_report_is_self_contained_html(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring/report")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    body = response.text
    assert body.lstrip().startswith("<!DOCTYPE html>")
    # 自包含：不许引用外部资源（报告要能直接发给别人）
    assert "<script" not in body.lower()
    assert "http://" not in body and "https://" not in body
    assert _IP in body


def test_report_sets_attachment_filename(server_client, server_admin, world, login):
    """下载要靠 ``Content-Disposition`` 给中文文件名（UTF-8 用 RFC 5987 的 ``filename*``）。"""
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring/report")

    disposition = response.headers.get("content-disposition", "")
    assert "attachment" in disposition
    assert "filename*=UTF-8''" in disposition or "filename=" in disposition


# ---------- 权限 ----------

def test_api_requires_login(server_client, world):
    """未登录 → 303 到 /login（异常处理器统一处理）。"""
    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/api/assets", follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_page_requires_login(server_client, world):
    response = server_client.get(
        f"/projects/{world['slug']}/monitoring", follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


# ==================== 主机资产列表页 ====================


def test_list_page_shows_every_host(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring")

    assert response.status_code == 200
    assert _IP in response.text
    assert "203.0.113.8" in response.text
    assert "应用服务器" in response.text
    assert "数据库服务器" in response.text


def test_list_page_groups_by_environment(server_client, server_admin, world, login):
    """按 ``environment`` 分组（与 instances 页"按系统分组"同款，分组行不可被批量选中）。"""
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring")

    assert 'data-group-row="1"' in response.text
    assert "腾讯云" in response.text


def test_list_page_shows_credential_state(server_client, server_admin, world, login):
    """凭据状态是三态文案，**绝不回显**（明文与密文都不在响应体里）。"""
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring")

    assert response.status_code == 200
    assert "未设置" in response.text
    assert "SSH 凭据" in response.text


def test_list_page_marks_hosts_without_metrics(server_client, server_admin, world, login):
    """没有任何指标的主机显示"未采集"，而不是假装正常。"""
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring")

    assert "未采集" in response.text


def test_list_page_flags_disk_alert(server_client, server_admin, world, login):
    """``over_80_partitions`` 有输出 ⇒ 该主机打红牌（阈值 80 只来自采集层的常量）。"""
    from iims_server.collector.ssh_collector import HOST_DISK_WARN_PERCENT

    conn = db.connect(paths.db_file())
    host_dao.insert_metrics(
        all_scope(),
        conn,
        world["slug"],
        _IP,
        [
            ("disk_usage", float(HOST_DISK_WARN_PERCENT) + 5, None),
            ("over_80_partitions", "/dev/vdb 92% /data", None),
        ],
    )
    conn.close()
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring")

    assert "磁盘" in response.text
    assert "92%" in response.text or "/data" in response.text


# ==================== 新增 / 编辑 / 删除 ====================


def _create_host(client, slug, csrf, ip="10.0.0.1", type_="应用服务器", env="腾讯云", notes=""):
    return client.post(
        f"/projects/{slug}/monitoring/hosts",
        data={
            "ip": ip,
            "type": type_,
            "environment": env,
            "notes": notes,
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )


def test_new_host_form_renders(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/new")

    assert response.status_code == 200
    assert "IP" in response.text
    assert "应用服务器" in response.text


def test_create_host_redirects_and_persists(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = _create_host(server_client, world["slug"], csrf, ip="10.0.0.7", notes="新加的")

    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    asset = host_dao.get_asset(all_scope(), conn, world["slug"], "10.0.0.7")
    conn.close()
    assert asset is not None and asset.notes == "新加的"


def test_create_host_with_bad_ip_rerenders_with_error(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = _create_host(server_client, world["slug"], csrf, ip="10.0.0.999")

    assert response.status_code == 200
    assert "IPv4" in response.text
    # 回填用户输入，别把表单清空
    assert "10.0.0.999" in response.text


def test_create_host_rejects_duplicate_ip(server_client, server_admin, world, login):
    """新建表单遇到已存在的 IP：明确报错，**不静默覆盖**（覆盖要用编辑页）。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = _create_host(server_client, world["slug"], csrf, ip=_IP, notes="想覆盖")

    assert response.status_code == 200
    assert "已存在" in response.text
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, world["slug"], _IP).notes == "备注"
    conn.close()


def test_create_host_rejects_blank_type(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = _create_host(server_client, world["slug"], csrf, ip="10.0.0.7", type_="")

    assert response.status_code == 200
    assert "类型" in response.text


def test_create_host_requires_csrf(server_client, server_admin, world, login):
    _login(server_client, login)

    response = _create_host(server_client, world["slug"], csrf="wrong", ip="10.0.0.7")

    assert response.status_code == 400


def test_edit_form_shows_current_values_and_locks_ip(
    server_client, server_admin, world, login
):
    """编辑页：IP 是主键的一部分，**只读**（改了等于换一台机器）。"""
    _login(server_client, login)

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/hosts/{_IP}/edit"
    )

    assert response.status_code == 200
    assert "备注" in response.text
    assert "readonly" in response.text


def test_edit_form_404_for_unknown_host(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/hosts/10.0.0.99/edit"
    )

    assert response.status_code == 404


def test_update_host_redirects_and_persists(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/hosts/{_IP}/edit",
        data={
            "type": "数据库服务器",
            "environment": "阿里云",
            "notes": "改过了",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    asset = host_dao.get_asset(all_scope(), conn, world["slug"], _IP)
    conn.close()
    assert (asset.type, asset.environment, asset.notes) == ("数据库服务器", "阿里云", "改过了")


def test_update_host_ignores_a_submitted_ip_change(server_client, server_admin, world, login):
    """手工提交 ``ip=`` 不许改名（IP 只读是渲染层的事，服务端也要挡住）。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    server_client.post(
        f"/projects/{world['slug']}/monitoring/hosts/{_IP}/edit",
        data={"ip": "10.0.0.77", "type": "应用服务器", "environment": "腾讯云", "notes": "",
              "csrf_token": csrf},
        follow_redirects=False,
    )

    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, world["slug"], _IP) is not None
    assert host_dao.get_asset(all_scope(), conn, world["slug"], "10.0.0.77") is None
    conn.close()


def test_delete_host_removes_it_and_its_metrics(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/hosts/{_IP}/delete",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )

    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, world["slug"], _IP) is None
    assert host_dao.list_metrics(all_scope(), conn, world["slug"], _IP) == []
    conn.close()


def test_delete_host_requires_csrf(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/hosts/{_IP}/delete",
        data={"csrf_token": "wrong"},
        follow_redirects=False,
    )

    assert response.status_code == 400


# ==================== 批量启停 / 批量删除 ====================


def test_batch_delete_removes_selected_hosts(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/hosts/batch",
        # 显式带 `op`：`batch_hosts` 的默认值是**空串**（漏送 → 落进闭集合报错），
        # 因为三个 op 里唯一具破坏性的就是 delete，不该让它当默认动作。
        data={"csrf_token": csrf, "op": "delete", "ip": [_IP, "203.0.113.8"]},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "hits=2" in response.headers["location"]
    conn = db.connect(paths.db_file())
    assert host_dao.list_assets(all_scope(), conn, world["slug"]) == []
    conn.close()


def test_batch_delete_with_nothing_selected_is_not_an_error(
    server_client, server_admin, world, login
):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/hosts/batch",
        data={"csrf_token": csrf, "op": "delete"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "hits=0" in response.headers["location"]


def test_batch_rejects_unknown_op(server_client, server_admin, world, login):
    """``op`` 是闭集合：未知值 200 中文报错，不猜、也不反射回去。

    ⚠️ 未知值**不含** ``enable`` / ``disable``——它们在本任务里被收进了闭集合
    （原来只测 ``enable`` 是因为那时它恰好是"未支持"的样例，现在换一个真的未知值）。
    """
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/hosts/batch",
        data={"csrf_token": csrf, "op": "oops", "ip": _IP},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert "批量" in response.text


# ==================== 启用 / 停用 ====================


def test_batch_disable_then_enable_hosts(server_client, server_admin, world, login):
    """批量停用 / 启用：``hits`` 是**匹配到**的行数，303 回列表页。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    disabled = server_client.post(
        f"/projects/{world['slug']}/monitoring/hosts/batch",
        data={"csrf_token": csrf, "op": "disable", "ip": [_IP]},
        follow_redirects=False,
    )

    assert disabled.status_code == 303
    assert "hits=1" in disabled.headers["location"]
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, world["slug"], _IP).enabled is False
    conn.close()

    enabled = server_client.post(
        f"/projects/{world['slug']}/monitoring/hosts/batch",
        data={"csrf_token": csrf, "op": "enable", "ip": [_IP]},
        follow_redirects=False,
    )
    assert enabled.status_code == 303
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, world["slug"], _IP).enabled is True
    conn.close()


def test_batch_disable_with_nothing_selected_is_not_an_error(
    server_client, server_admin, world, login
):
    """一台都没勾 ⇒ ``hits=0`` 的正常回跳（与批量删除同口径，不弹错误）。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/hosts/batch",
        data={"csrf_token": csrf, "op": "disable"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "hits=0" in response.headers["location"]


def test_list_page_marks_disabled_hosts(server_client, server_admin, world, login):
    """停用主机照常占一行（否则没法改回启用），状态列显示灰色的「已停用」。"""
    conn = db.connect(paths.db_file())
    host_dao.set_enabled_many(all_scope(), conn, world["slug"], [_IP], enabled=False)
    conn.close()
    _login(server_client, login)

    page = server_client.get(f"/projects/{world['slug']}/monitoring")

    assert page.status_code == 200
    assert "已停用" in page.text
    assert _IP in page.text          # 停用的主机仍然列出来（否则没法改回启用）


def test_disabled_hosts_do_not_count_towards_disk_alerts(
    server_client, server_admin, world, login
):
    """停用主机即使有越线指标，也不计入「磁盘告警」——避免陈旧数据反复报警。"""
    from iims_server.collector.ssh_collector import HOST_DISK_WARN_PERCENT

    conn = db.connect(paths.db_file())
    host_dao.insert_metrics(
        all_scope(), conn, world["slug"], _IP,
        [("disk_usage", float(HOST_DISK_WARN_PERCENT) + 10, None)],
    )
    conn.close()
    _login(server_client, login)

    # 先确认启用时**是**计入的
    assert 'data-alerting="1"' in server_client.get(
        f"/projects/{world['slug']}/monitoring"
    ).text

    # 停用后不再计入
    conn = db.connect(paths.db_file())
    host_dao.set_enabled_many(all_scope(), conn, world["slug"], [_IP], enabled=False)
    conn.close()
    assert 'data-alerting="0"' in server_client.get(
        f"/projects/{world['slug']}/monitoring"
    ).text


def test_report_excludes_disabled_hosts(server_client, server_admin, world, login):
    """停用主机不纳入巡检范围 ⇒ 也不出现在报告里（口径那一行在实现里另加）。"""
    conn = db.connect(paths.db_file())
    host_dao.set_enabled_many(all_scope(), conn, world["slug"], [_IP], enabled=False)
    conn.close()
    _login(server_client, login)

    body = server_client.get(f"/projects/{world['slug']}/monitoring/report").text

    assert _IP not in body
    assert "203.0.113.8" in body


def test_report_empty_state_distinguishes_all_disabled_from_no_hosts(
    server_client, server_admin, world, login
):
    """两种"没有可报主机"要分开说：一台没录 vs 全被停用（下一步操作完全不同）。"""
    _login(server_client, login)

    # 录了两台、全停用 → 不是"暂无主机数据"（否则用户会以为数据丢了）
    conn = db.connect(paths.db_file())
    host_dao.set_enabled_many(
        all_scope(), conn, world["slug"], [_IP, "203.0.113.8"], enabled=False
    )
    conn.close()
    all_disabled = server_client.get(f"/projects/{world['slug']}/monitoring/report").text
    assert "全部主机已停用（未纳入报告）" in all_disabled
    assert "暂无主机数据" not in all_disabled

    # 一个**空项目**（一台主机都没录）→ 才是"暂无主机数据"
    conn = db.connect(paths.db_file())
    empty = projects_dao.create(all_scope(), conn, name="空项目")
    conn.close()
    no_hosts = server_client.get(f"/projects/{empty.slug}/monitoring/report").text
    assert "暂无主机数据" in no_hosts
    assert "全部主机已停用（未纳入报告）" not in no_hosts


def test_collect_page_lists_only_enabled_hosts(server_client, server_admin, world, login):
    """采集页只列启用主机，并把"少了几台"说出来（别让人自己去数）。"""
    conn = db.connect(paths.db_file())
    host_dao.set_enabled_many(all_scope(), conn, world["slug"], [_IP], enabled=False)
    conn.close()
    _login(server_client, login)

    page = server_client.get(f"/projects/{world['slug']}/monitoring/collect")

    assert page.status_code == 200
    assert _IP not in page.text
    assert "1 台已停用" in page.text


def test_host_detail_marks_a_disabled_host(server_client, server_admin, world, login):
    """详情页必须自己说「已停用」，并且**不给**采集入口（收藏的 URL 不经过列表页）。

    断言刻意只钉那一条采集 href，而不是"整页没有『立即采集』"或"整页没有已停用"：
    详情页以后可能新增其它入口，宽泛断言会在无关改动上误红。
    """
    conn = db.connect(paths.db_file())
    host_dao.set_enabled_many(all_scope(), conn, world["slug"], [_IP], enabled=False)
    conn.close()
    _login(server_client, login)

    page = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")

    assert page.status_code == 200
    assert "已停用" in page.text
    assert f"/projects/{world['slug']}/monitoring/collect" not in page.text, (
        "停用主机的详情页不许提供「立即采集」（采集页会把它滤掉，点了只会落空）"
    )
    # 反向对照：启用主机照常有采集入口（否则"移除链接"可能只是把所有人一起改坏）
    enabled = server_client.get(
        f"/projects/{world['slug']}/monitoring/hosts/{'203.0.113.8'}"
    )
    assert f"/projects/{world['slug']}/monitoring/collect" in enabled.text


# ==================== CSV 导入 ====================


def _import_csv(client, slug, csrf, text):
    return client.post(
        f"/projects/{slug}/monitoring/hosts/import",
        data={"csrf_token": csrf},
        files={"file": ("hosts.csv", text.encode("utf-8"), "text/csv")},
        follow_redirects=False,
    )


def test_csv_import_creates_hosts(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = _import_csv(
        server_client, world["slug"], csrf, "10.0.0.1,应用服务器,腾讯云,主站\n10.0.0.2,数据库服务器,,\n"
    )

    assert response.status_code == 303
    assert "added=2" in response.headers["location"]
    conn = db.connect(paths.db_file())
    assert len(host_dao.list_assets(all_scope(), conn, world["slug"])) == 4
    conn.close()


def test_csv_import_updates_existing_hosts(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = _import_csv(server_client, world["slug"], csrf, f"{_IP},数据库服务器,自建机房,改过的\n")

    assert response.status_code == 303
    assert "updated=1" in response.headers["location"]
    conn = db.connect(paths.db_file())
    asset = host_dao.get_asset(all_scope(), conn, world["slug"], _IP)
    conn.close()
    assert (asset.type, asset.notes) == ("数据库服务器", "改过的")


def test_csv_import_reports_every_error_and_writes_nothing(
    server_client, server_admin, world, login
):
    """校验不过 ⇒ **一行都不落库**，并把所有错误一次性显示出来。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = _import_csv(server_client, world["slug"], csrf, "bad-ip,应用,,\n10.0.0.3,,,\n")

    assert response.status_code == 200
    assert "第 1 行" in response.text
    assert "第 2 行" in response.text
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, world["slug"], "10.0.0.3") is None
    conn.close()


def test_csv_import_rejects_empty_file(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = _import_csv(server_client, world["slug"], csrf, "")

    assert response.status_code == 200
    assert "没有可导入" in response.text or "空" in response.text


# ==================== SSH 凭据 ====================


def test_saving_credentials_redirects_and_shows_set(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={"username": "root", "password": "SmokeP@ss123", "key_path": "", "csrf_token": csrf},
        follow_redirects=False,
    )

    assert response.status_code == 303
    page = server_client.get(f"/projects/{world['slug']}/monitoring")
    assert "已设置" in page.text
    # 明文绝不回显
    assert "SmokeP@ss123" not in page.text


def test_credentials_are_not_echoed_in_the_persistence_layer(
    server_client, server_admin, world, login
):
    """库里只有密文（``v1.`` 前缀），明文不落库。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])
    server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={"username": "root", "password": "SmokeP@ss123", "csrf_token": csrf},
        follow_redirects=False,
    )

    conn = db.connect(paths.db_file())
    row = conn.execute(
        "SELECT * FROM host_credential WHERE scope = ?", (world["slug"],)
    ).fetchone()
    conn.close()
    assert row["password_enc"].startswith("v1.")
    assert "SmokeP@ss123" not in row["password_enc"]


def test_clearing_credentials_redirects_and_shows_unset(
    server_client, server_admin, world, login
):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])
    server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={"username": "root", "password": "SmokeP@ss123", "csrf_token": csrf},
        follow_redirects=False,
    )

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={"username": "root", "password": "", "clear_password": "1", "csrf_token": csrf},
        follow_redirects=False,
    )

    assert response.status_code == 303
    page = server_client.get(f"/projects/{world['slug']}/monitoring")
    assert "未设置" in page.text


def test_credential_failure_asks_for_username(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={"username": "", "password": "x", "csrf_token": csrf},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert "用户名" in response.text


def test_credential_requires_csrf(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={"username": "root", "password": "x", "csrf_token": "bad"},
        follow_redirects=False,
    )

    assert response.status_code == 400


def test_project_credential_form_renders_the_port_field(
    server_client, server_admin, world, login
):
    """v8 起项目级凭据卡必须有端口输入框——这正是用户"界面端口还是没有"的落点。

    旧版（v7）只给主机级覆盖加了端口，项目级表单里连字段都没有，模板便无从渲染端口。
    """
    _login(server_client, login)
    page = server_client.get(f"/projects/{world['slug']}/monitoring")
    assert page.status_code == 200
    assert 'name="port"' in page.text, "项目级凭据表单缺少端口输入框"
    # 未设 → 渲染 22（``credential.port or 22``）
    assert 'value="22"' in page.text


def test_saving_a_project_credential_with_custom_port_persists_and_renders(
    server_client, server_admin, world, login
):
    """项目级**显式设**端口 → 落库整数、列表页显示该端口、审计 ``port_changed=True``。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={
            "username": "root",
            "password": "ProjectP@ss123",
            "key_path": "",
            "port": "2222",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    conn = db.connect(paths.db_file())
    row = conn.execute(
        "SELECT port FROM host_credential WHERE scope = ?", (world["slug"],)
    ).fetchone()
    conn.close()
    assert row["port"] == 2222

    page = server_client.get(f"/projects/{world['slug']}/monitoring")
    assert "已设置" in page.text
    assert 'value="2222"' in page.text  # form input value
    # 明文绝不回显
    assert "ProjectP@ss123" not in page.text

    detail = _last_project_credential_audit(world["slug"])
    assert detail["port_changed"] is True
    assert "ProjectP@ss123" not in json.dumps(detail, ensure_ascii=False)


def test_blank_project_port_form_field_preserves_existing_value(
    server_client, server_admin, world, login
):
    """项目级端口**留空** → 现有端口不变（端口永远有值，没有"清空"语义）。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    assert server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={
            "username": "root",
            "password": "ProjectP@ss123",
            "port": "2222",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    ).status_code == 303

    # 再提交一次，端口字段**留空**（不传）→ 应保留 2222
    csrf = _csrf(server_client, world["slug"])
    assert server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={"username": "root", "password": "", "csrf_token": csrf},
        follow_redirects=False,
    ).status_code == 303

    conn = db.connect(paths.db_file())
    row = conn.execute(
        "SELECT port FROM host_credential WHERE scope = ?", (world["slug"],)
    ).fetchone()
    conn.close()
    assert row["port"] == 2222, "表单空 = 端口保留 2222"


def test_project_port_out_of_range_is_rejected_with_chinese_error(
    server_client, server_admin, world, login
):
    """项目级端口越界（<1 或 >65535）→ 200 重渲染 + 中文错误，库不动。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    assert server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={
            "username": "root",
            "password": "ProjectP@ss123",
            "port": "22",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    ).status_code == 303

    csrf = _csrf(server_client, world["slug"])
    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={"username": "root", "password": "", "port": "0", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert response.status_code == 200, "校验失败应 200 重渲染，不能 303"
    assert "1-65535" in response.text

    conn = db.connect(paths.db_file())
    row = conn.execute(
        "SELECT port FROM host_credential WHERE scope = ?", (world["slug"],)
    ).fetchone()
    conn.close()
    assert row["port"] == 22, "越界值不能落库"


# ==================== 采集页 ====================


def test_collect_page_lists_hosts_with_credential_state(
    server_client, server_admin, world, login
):
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring/collect")

    assert response.status_code == 200
    assert _IP in response.text
    assert "未设置" in response.text


def test_collect_without_credentials_prompts_instead_of_connecting(
    server_client, server_admin, world, login, monkeypatch
):
    """没配凭据 → 200 重渲染 + 提示；**一个请求都不发**。"""
    called: list = []
    monkeypatch.setattr(
        host_collect, "collect_all_hosts", lambda *a, **k: called.append(a) or {}
    )
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/collect",
        data={"csrf_token": csrf, "ip": [_IP]},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert "凭据" in response.text
    assert called == []


def test_collect_shows_per_host_results(server_client, server_admin, world, login, monkeypatch):
    """配好凭据 + 注入假采集器：页面显示每台的成败（不连真网）。"""
    from iims_server.collector.ssh_collector import COLLECTION_COMMANDS, MetricResult

    def _fake(hosts, credentials_by_ip, **kwargs):
        return {
            host.ip: [
                MetricResult(ip=host.ip, metric=spec.name, value=1.0)
                for spec in COLLECTION_COMMANDS
            ]
            for host in hosts
        }

    monkeypatch.setattr(host_collect, "collect_all_hosts", _fake)
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])
    server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={"username": "root", "password": "SmokeP@ss123", "csrf_token": csrf},
        follow_redirects=False,
    )

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/collect",
        data={"csrf_token": csrf, "ip": [_IP]},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert str(len(COLLECTION_COMMANDS)) in response.text
    # ``world`` 里本来就有 2 条旧指标（cpu_usage / system_type），所以断言的是
    # "全部指标名**全部**有了最新值"，而不是"表里恰好 len(COLLECTION_COMMANDS) 行"。
    conn = db.connect(paths.db_file())
    summary = host_dao.get_metrics_summary(all_scope(), conn, world["slug"], _IP)
    conn.close()
    assert set(summary) == {spec.name for spec in COLLECTION_COMMANDS}


def test_collect_route_holds_lock_while_collecting(
    server_client, server_admin, world, login, monkeypatch
):
    """「立即采集」POST 必须在**采集期间**持有 ``COLLECTION_LOCK``，且事后释放。

    这是路由层唯一的持锁保证，``tests/test_server_scheduler.py`` 只碰锁对象本身、
    碰不到路由——把 ``with host_collect.COLLECTION_LOCK:`` 删掉那里一条用例都不会红。
    所以这里用**既有**的假采集器机制（``monkeypatch.setattr(host_collect,
    "collect_all_hosts", ...)``，同 :func:`test_collect_shows_per_host_results`），
    让假采集器在"本该被锁保护的那一刻"去抢锁：抢得到就是路由没加锁。
    """
    lock = host_collect.COLLECTION_LOCK

    def _fake_collect_all(*args, **kwargs):
        # 路由必须在采集期间持有共享锁：抢得到就说明它没加锁。
        # 抢到了也要立刻还回去，否则断言失败时会把锁漏在自己手里、污染同进程后续用例。
        grabbed = lock.acquire(blocking=False)
        if grabbed:
            lock.release()
        assert not grabbed, (
            "manual collect route ran the collector without holding COLLECTION_LOCK"
        )
        return {}

    monkeypatch.setattr(host_collect, "collect_all_hosts", _fake_collect_all)
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])
    server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={"username": "root", "password": "SmokeP@ss123", "csrf_token": csrf},
        follow_redirects=False,
    )

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/collect",
        data={"csrf_token": csrf, "ip": [_IP]},
        follow_redirects=False,
    )

    assert response.status_code == 200
    # 采集结束（请求已返回）必须释放：只 acquire 不 release 的路由在这里红。
    assert not lock.locked(), "manual collect route leaked COLLECTION_LOCK"


def test_collect_reports_connection_failure(server_client, server_admin, world, login, monkeypatch):
    from iims_server.collector.ssh_collector import COLLECTION_COMMANDS, MetricResult

    def _failing(hosts, credentials_by_ip, **kwargs):
        return {
            host.ip: [
                MetricResult(ip=host.ip, metric=spec.name, error="连接失败: timed out")
                for spec in COLLECTION_COMMANDS
            ]
            for host in hosts
        }

    monkeypatch.setattr(host_collect, "collect_all_hosts", _failing)
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])
    server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={"username": "root", "password": "SmokeP@ss123", "csrf_token": csrf},
        follow_redirects=False,
    )

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/collect",
        data={"csrf_token": csrf, "ip": [_IP]},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert "连接失败" in response.text


def test_collect_requires_csrf(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/collect",
        data={"csrf_token": "bad", "ip": [_IP]},
        follow_redirects=False,
    )

    assert response.status_code == 400


# ==================== 主机详情页 ====================


def test_detail_page_shows_metrics(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")

    assert response.status_code == 200
    assert "CentOS 7.9" in response.text
    assert "23.5" in response.text
    assert "应用服务器" in response.text


def test_detail_page_404_for_unknown_host(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/10.0.0.99")

    assert response.status_code == 404


def test_detail_page_host_without_metrics_says_so(server_client, server_admin, world, login):
    _login(server_client, login)

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/hosts/203.0.113.8"
    )

    assert response.status_code == 200
    assert "未采集" in response.text or "暂无指标" in response.text


def test_detail_page_tolerates_bad_query_params(server_client, server_admin, world, login):
    """``?days=abc&page=-5`` 这类手工输入不许 500（FastAPI 的 422 也不是我们要的）。"""
    _login(server_client, login)

    for params in ({"days": "abc"}, {"days": "0"}, {"days": "99999"}, {"page": "-5"}, {"page": "x"}):
        response = server_client.get(
            f"/projects/{world['slug']}/monitoring/hosts/{_IP}", params=params
        )
        assert response.status_code == 200, f"{params} → {response.status_code}"


def test_detail_page_renders_a_trend_svg(server_client, server_admin, world, login):
    """趋势线来自**多次**采集：至少 2 个数据点才画线（1 个点画不出趋势，页面会说明）。"""
    from datetime import datetime, timedelta

    conn = db.connect(paths.db_file())
    host_dao.insert_metrics(
        all_scope(), conn, world["slug"], _IP, [("cpu_usage", 41.0, None)],
        # 相对当前时刻（详情页窗口 = 最近 7 天）：写死日期的用例会随日期推进掉出窗口，
        # 于是"2 个点画线"会在某一天变成"1 个点数据不足"而突然变红。
        now=datetime.now() - timedelta(hours=2),
    )
    conn.close()
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")

    assert "<svg" in response.text
    assert "polyline" in response.text


def test_detail_page_says_so_when_there_is_not_enough_data(
    server_client, server_admin, world, login
):
    """只有 1 次采集时明说"数据点不足"，而不是画一条空线充数。"""
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")

    assert response.status_code == 200
    assert "数据点不足" in response.text


# ==================== 静态资源 ====================


def test_host_form_page_has_no_inline_js_interpolation(server_client, server_admin, world, login):
    """删除按钮的确认文案里**不许**插值主机字段（存储型 XSS，M9）。"""
    _login(server_client, login)

    for url in (
        f"/projects/{world['slug']}/monitoring",
        f"/projects/{world['slug']}/monitoring/hosts/{_IP}",
        f"/projects/{world['slug']}/monitoring/collect",
    ):
        body = server_client.get(url).text
        for line in body.splitlines():
            if 'on' in line and "{{" in line:
                assert not re.search(r'\son[a-z]+\s*=\s*"[^"]*\{\{', line), line


def test_list_page_marks_hosts_that_have_a_host_level_override(
    server_app, server_client, server_admin, world, login
):
    """有**非空**主机级覆盖的主机在列表页 IP 旁带「本机凭据」标记。

    这条之前没有任何用例覆盖（`grep 本机凭据 tests/` 是空的）：把 `has_override` 从行上下文里
    删掉、或把判断取反，全量测试都不会红。断言用**出现次数**而不是"存在"，这样"给两台都打标记"
    也会被抓到。
    """
    master_key = server_app[1]
    conn = db.connect(paths.db_file())
    host_dao.upsert_credential_override(
        all_scope(),
        conn,
        world["slug"],
        _IP,
        master_key=master_key,
        username="ops",
        password="HostP@ss",
        key_path=None,
    )
    conn.close()
    _login(server_client, login)

    page = server_client.get(f"/projects/{world['slug']}/monitoring")

    assert page.status_code == 200
    assert page.text.count("本机凭据") == 1, "只有那一台有覆盖主机该带标记"

    # 覆盖被清掉之后标记要消失（`list_override_ips` 只认"两个密文列至少一个非空"）
    conn = db.connect(paths.db_file())
    host_dao.delete_credential_override(all_scope(), conn, world["slug"], _IP)
    conn.close()

    after = server_client.get(f"/projects/{world['slug']}/monitoring")

    assert "本机凭据" not in after.text


def test_batch_without_op_is_rejected_and_deletes_nothing(
    server_client, server_admin, world, login
):
    """漏送 `op` 必须**报错**，而不是"默认删除所选主机"。

    三个 op 里只有 `delete` 是不可逆的；把表单默认值设成它就等于"少一个字段就删数据"。
    这条钉住失败方向：空 op → 200 中文报错 + 零副作用。
    """
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        f"/projects/{world['slug']}/monitoring/hosts/batch",
        data={"csrf_token": csrf, "ip": [_IP]},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert "批量" in response.text
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, world["slug"], _IP) is not None, (
        "漏送 op 时不该删掉任何主机"
    )
    conn.close()


# ==================== 主机详情页：SSH 凭据覆盖卡片 ====================


def _host_credential_url(slug: str, ip: str) -> str:
    return f"/projects/{slug}/monitoring/hosts/{ip}/credential"


def _set_project_credential(client, slug: str, csrf: str, password: str = "ProjectP@ss"):
    """先把项目级默认配上——好让"回退项目默认"这条有真实靶子。"""
    return client.post(
        f"/projects/{slug}/monitoring/credential",
        data={"username": "root", "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )


def _last_host_override_audit(slug: str) -> dict:
    """最近一条主机级凭据覆盖审计的 ``detail``（只放结构事实，绝不放秘密）。"""
    conn = db.connect(paths.db_file())
    row = conn.execute(
        "SELECT detail_json FROM audit_log WHERE action = ? AND project_id = ?"
        " ORDER BY id DESC LIMIT 1",
        ("set_host_credential_override", slug),
    ).fetchone()
    conn.close()
    assert row is not None, "没有 set_host_credential_override 审计记录"
    return json.loads(row["detail_json"])


def _last_project_credential_audit(slug: str) -> dict:
    """最近一条项目级凭据审计的 ``detail``（v8 起含 ``port_changed``）。"""
    conn = db.connect(paths.db_file())
    row = conn.execute(
        "SELECT detail_json FROM audit_log WHERE action = ? AND project_id = ?"
        " ORDER BY id DESC LIMIT 1",
        ("set_host_credential", slug),
    ).fetchone()
    conn.close()
    assert row is not None, "没有 set_host_credential 审计记录"
    return json.loads(row["detail_json"])


def test_host_detail_shows_the_effective_credential_source(
    server_client, server_admin, world, login
):
    """生效来源三分支：未设置 → 项目默认（配置了项目级默认时）。

    这条钉住 `_credential_view(ip=...)` 的**只读**分支：详情页要与列表页共用同一份
    "三态 + 来源"口径，而不是各写一套（两套必然漂移）。
    """
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])
    detail = f"/projects/{world['slug']}/monitoring/hosts/{_IP}"

    fresh = server_client.get(detail)
    assert fresh.status_code == 200
    assert "未设置" in fresh.text

    assert _set_project_credential(server_client, world["slug"], csrf).status_code == 303

    configured = server_client.get(detail)
    assert "项目默认" in configured.text
    assert "覆盖（本机）" not in configured.text
    # 明文绝不回显（凭据卡只放文案与布尔）
    assert "ProjectP@ss" not in configured.text


def test_saving_a_host_override_redirects_and_takes_effect(
    server_client, server_admin, world, login
):
    """`action=save` → 303 回详情页；生效来源变成「覆盖（本机）」且不回显明文。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={
            "action": "save",
            "username": "ops",
            "password": "HostP@ss123",
            "key_path": "",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/projects/{world['slug']}/monitoring/hosts/{_IP}"

    page = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")
    assert page.status_code == 200
    assert "覆盖（本机）" in page.text
    assert "ops" in page.text
    assert "HostP@ss123" not in page.text

    # 落库的是密文：明文既不进页面，也不进库
    conn = db.connect(paths.db_file())
    row = conn.execute(
        "SELECT * FROM host_credential_override WHERE scope = ? AND ip = ?",
        (world["slug"], _IP),
    ).fetchone()
    conn.close()
    assert row is not None
    assert row["password_enc"].startswith("v1.")
    assert "HostP@ss123" not in row["password_enc"]

    # 审计只记结构事实：ip + 用户名 + 三个"是否变化"的布尔，**绝不放**密码/密文/路径
    detail = _last_host_override_audit(world["slug"])
    assert detail == {
        "ip": _IP,
        "username": "ops",
        "password_changed": True,
        "key_path_changed": False,
        # 表单没填端口 → ``port_value is None`` → "没改"
        "port_changed": False,
    }
    assert "HostP@ss123" not in json.dumps(detail, ensure_ascii=False)


def test_saving_a_host_override_with_custom_port_persists_and_renders(
    server_client, server_admin, world, login
):
    """覆盖里**显式设**端口 → 详情页显示该端口，采集器拿到的 ``ssh_port`` 也是它。

    三态语义里端口**永远有值**，不存在"清空"——表单空字符串 / 缺省才走"保留现有值"。
    """
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={
            "action": "save",
            "username": "ops",
            "password": "HostP@ss123",
            "key_path": "",
            "port": "2222",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    # 落库：端口是**整数**列，原样存
    conn = db.connect(paths.db_file())
    row = conn.execute(
        "SELECT port FROM host_credential_override WHERE scope = ? AND ip = ?",
        (world["slug"], _IP),
    ).fetchone()
    conn.close()
    assert row["port"] == 2222

    # 详情页：覆盖来源 + 端口渲染
    page = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")
    assert page.status_code == 200
    assert "覆盖（本机）" in page.text
    assert ">2222<" in page.text  # form input value

    # 审计：port_changed=True
    detail = _last_host_override_audit(world["slug"])
    assert detail["port_changed"] is True


def test_blank_port_form_field_preserves_existing_value(
    server_client, server_admin, world, login
):
    """表单里**留空**端口 → 现有端口不变（区别于密码的"留空=不变"语义）。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    # 先把端口设到 2222
    assert server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={
            "action": "save",
            "username": "ops",
            "password": "HostP@ss123",
            "key_path": "",
            "port": "2222",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    ).status_code == 303

    # 再提交一次，端口字段**留空**（不传）→ 应当保留 2222
    csrf = _csrf(server_client, world["slug"])
    assert server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={
            "action": "save",
            "username": "ops",
            "password": "",  # 留空 = 不改密码（既有的"留空=不变"语义保留）
            "key_path": "",
            # 不传 ``port``：表单空 → 现有端口保留
            "csrf_token": csrf,
        },
        follow_redirects=False,
    ).status_code == 303

    conn = db.connect(paths.db_file())
    row = conn.execute(
        "SELECT port FROM host_credential_override WHERE scope = ? AND ip = ?",
        (world["slug"], _IP),
    ).fetchone()
    conn.close()
    assert row["port"] == 2222, "表单空 = 端口保留 2222"


def test_override_form_defaults_its_port_to_the_project_level_port(
    server_client, server_admin, world, login
):
    """项目级端口非 22、本机**未**覆盖时，本机覆盖表单的端口默认值要回显**项目级端口**。

    否则在项目级端口为 2222 的项目里新建覆盖：浏览器总会带上表单里的端口值，若这里硬编码 22，
    保存后会把这台主机悄悄拽回 22（v8 让项目级端口可非 22 之后才暴露的交互缺陷）。
    """
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    # 项目级默认：端口 2222
    assert server_client.post(
        f"/projects/{world['slug']}/monitoring/credential",
        data={
            "username": "root",
            "password": "ProjectP@ss",
            "port": "2222",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    ).status_code == 303

    page = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")
    assert page.status_code == 200
    assert 'value="2222"' in page.text, "本机覆盖表单的端口默认值要回显项目级端口，不能硬编码 22"


def test_port_out_of_range_is_rejected_with_chinese_error(
    server_client, server_admin, world, login
):
    """端口越界（<1 或 >65535）→ 200 重渲染 + 中文错误，库不动。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    # 先建一个有效覆盖，端口 = 22，作为"基准"
    assert server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={
            "action": "save",
            "username": "ops",
            "password": "HostP@ss123",
            "key_path": "",
            "port": "22",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    ).status_code == 303

    # 试图把端口设成 0 → 200 重渲染 + 错误文案
    csrf = _csrf(server_client, world["slug"])
    response = server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={
            "action": "save",
            "username": "ops",
            "password": "",
            "key_path": "",
            "port": "0",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert response.status_code == 200, "校验失败应 200 重渲染，不能 303"
    assert "1-65535" in response.text

    # 端口没被越界值污染
    conn = db.connect(paths.db_file())
    row = conn.execute(
        "SELECT port FROM host_credential_override WHERE scope = ? AND ip = ?",
        (world["slug"], _IP),
    ).fetchone()
    conn.close()
    assert row["port"] == 22, "越界值不能落库"


def test_clearing_a_host_override_falls_back_to_the_project_default(
    server_client, server_admin, world, login
):
    """`action=clear` 删掉整行覆盖 → 生效来源回到「项目默认」，且忽略同表单其它字段。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])
    assert _set_project_credential(server_client, world["slug"], csrf).status_code == 303
    assert server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={"action": "save", "username": "ops", "password": "HostP@ss123", "csrf_token": csrf},
        follow_redirects=False,
    ).status_code == 303

    response = server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={
            "action": "clear",
            # 刻意把其它字段都填上：`clear` 必须忽略它们（否则会变成一次"保存"）
            "username": "should-be-ignored",
            "password": "IgnoredP@ss",
            "key_path": "/tmp/ignored",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    assert host_dao.get_credential_override(all_scope(), conn, world["slug"], _IP) is None, (
        "clear 之后覆盖整行必须消失（= 回退项目默认）"
    )
    conn.close()

    page = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")
    assert "覆盖（本机）" not in page.text
    assert "项目默认" in page.text
    assert "IgnoredP@ss" not in page.text
    assert "should-be-ignored" not in page.text

    # clear 也记审计：留下被删行的用户名与两个"被删的那一行本来有没有这个字段"的布尔，绝不放秘密
    detail = _last_host_override_audit(world["slug"])
    assert detail["ip"] == _IP
    assert detail["username"] == "ops"
    # ⚠️ clear 分支刻意用 ``*_present``（不是 ``*_changed``）：本次请求删的是整行，没有"改"哪个字段
    assert detail["password_present"] is True
    assert detail["key_path_present"] is False
    assert detail["cleared"] is True
    logged = json.dumps(detail, ensure_ascii=False)
    assert "HostP@ss123" not in logged
    assert "IgnoredP@ss" not in logged
    assert "/tmp/ignored" not in logged


def test_host_override_rejects_an_unknown_action(server_client, server_admin, world, login):
    """`action` 是闭集合：未知值 → 200 中文报错，**不猜**（不落任何覆盖）、也不反射回页面。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={
            "action": "drop",
            "username": "ops",
            "password": "HostP@ss123",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert "未知的凭据操作" in response.text
    assert "drop" not in response.text, "未知动作值不许反射回页面"

    conn = db.connect(paths.db_file())
    assert host_dao.get_credential_override(all_scope(), conn, world["slug"], _IP) is None, (
        "未知 action 不许被当成 save 落库"
    )
    conn.close()


def test_host_override_save_requires_a_username(server_client, server_admin, world, login):
    """`save` 必须给用户名：空用户名 → 200 中文报错 + 零副作用（不会写出一条没用户名的覆盖）。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={"action": "save", "username": "  ", "password": "HostP@ss123", "csrf_token": csrf},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert "用户名" in response.text
    conn = db.connect(paths.db_file())
    assert host_dao.get_credential_override(all_scope(), conn, world["slug"], _IP) is None
    conn.close()


def test_host_override_requires_csrf(server_client, server_admin, world, login):
    """没有有效 CSRF token → 400（与项目级凭据表单同一条门槛）。"""
    _login(server_client, login)

    response = server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={"action": "save", "username": "ops", "password": "x", "csrf_token": "bad"},
        follow_redirects=False,
    )

    assert response.status_code == 400


def test_host_override_404_for_an_unknown_host(server_client, server_admin, world, login):
    """给不存在（或不属于本项目）的主机配覆盖 → 404，且不是 500。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        _host_credential_url(world["slug"], "10.0.0.99"),
        data={"action": "save", "username": "ops", "password": "x", "csrf_token": csrf},
        follow_redirects=False,
    )

    assert response.status_code == 404


def test_host_override_degrades_when_the_key_is_unreadable(
    server_app, server_client, server_admin, world, login, monkeypatch
):
    """覆盖存在但密钥读不出来 → 详情页**降级成原因文案**，既不是 500，也不假装"未设置"。

    这条钉住 `_record_view` 的**判断顺序**：先判"能不能读"，再判原因。反过来写的话，
    一个恰好等于原因文案的真口令会被显示成"未设置"（规格 §7.3）。
    """
    master_key = server_app[1]
    conn = db.connect(paths.db_file())
    host_dao.upsert_credential_override(
        all_scope(), conn, world["slug"], _IP,
        master_key=master_key, username="ops", password="HostP@ss", key_path=None,
    )
    conn.close()
    monkeypatch.setattr(secretstore, "load_master_key", lambda: None)
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")

    assert response.status_code == 200
    assert "覆盖（本机）" in response.text
    assert "密钥不可读" in response.text
    assert "未设置" not in response.text, "有覆盖但不能读 ≠ 未设置"


def test_partially_broken_credential_is_still_usable(
    server_app, server_client, server_admin, world, login
):
    """密码能读、私钥路径坏掉 → 凭据**可用**（采集能跑），但坏字段的原因仍要露出来。

    采集端 ``load_credentials`` 的判据是"**至少一个存在**的字段能解开"（私钥优先，否则密码）；
    显示端若按"任一字段坏 = 整条不可读"，就会出现"页面红字说不可读、采集却成功"的两个答案
    ——这正是本功能已经修过一次的「本机覆盖」那类缺陷。
    """
    master_key = server_app[1]
    slug = world["slug"]
    conn = db.connect(paths.db_file())
    # 先写一条**真的**项目级凭据（密码 + key_path），再只把 key_path 的 AAD 换成别的 record_id：
    # 密钥没坏、密文格式也对，只有"对不上"（DecryptError），正是要覆盖的那种坏法。
    host_dao.upsert_credential(
        all_scope(), conn, slug,
        username="ops", password="HostP@ss", key_path="/home/ops/.ssh/id_ed25519",
        master_key=master_key,
    )
    conn.execute(
        "UPDATE host_credential SET key_path_enc = ?",
        (
            secretstore.encrypt_secret(
                "/home/ops/.ssh/id_ed25519",
                master_key,
                record_id="not-the-key-record",
                project_id=slug,
            ),
        ),
    )
    conn.close()
    _login(server_client, login)

    # 列表页（项目级凭据卡）与详情页（生效凭据）是同一个 `_record_view` 的两个出口，都要查。
    listing = server_client.get(f"/projects/{slug}/monitoring")
    assert listing.status_code == 200
    assert "已设置" in listing.text, "密码能读 ⇒ 凭据可用，列表页不许打成不可读"
    assert "密文无法解密" in listing.text, "坏掉的字段必须把原因说出来，不能静默"

    detail = server_client.get(f"/projects/{slug}/monitoring/hosts/{_IP}")
    assert detail.status_code == 200
    assert "已设置" in detail.text
    assert "私钥路径" in detail.text and "密文无法解密" in detail.text

    # 反向对照：密码也坏掉时才是真"不可读"（否则上面两条无法区分"可用"与"永远绿"）。
    conn = db.connect(paths.db_file())
    conn.execute(
        "UPDATE host_credential SET password_enc = ?",
        (
            secretstore.encrypt_secret(
                "HostP@ss", master_key,
                record_id="not-the-password-record", project_id=slug,
            ),
        ),
    )
    conn.close()
    broken = server_client.get(f"/projects/{slug}/monitoring")
    assert "已设置" not in broken.text
    assert "密文无法解密" in broken.text


def test_a_both_cleared_override_is_not_reported_as_an_override(
    server_client, server_admin, world, login
):
    """两个密文列都被清空的覆盖行 = **没配覆盖**：详情页说「未覆盖」、列表页不打「本机凭据」。

    「本机覆盖」只有一个定义：**至少一个非空密文**（`resolve_credential` 与 `list_override_ips`
    共用这一条）。若改成"覆盖行是否存在"，同一台机器会得到两个答案——详情页印
    「本机覆盖：未设置」（行还在）而列表页没有标记。这条把两个页面钉在同一个口径上。
    """
    conn = db.connect(paths.db_file())
    # 行存在、但两个秘密字段都是空串（`""` 在 `secretstore` 里就是"没有这个秘密"）
    host_dao.upsert_credential_override(
        all_scope(), conn, world["slug"], _IP, username="ops", password="", key_path=""
    )
    conn.close()
    _login(server_client, login)

    listing = server_client.get(f"/projects/{world['slug']}/monitoring")
    assert listing.status_code == 200
    assert "本机凭据" not in listing.text, "两个密文列都空的覆盖行不算覆盖（与列表页口径一致）"

    detail = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")
    assert detail.status_code == 200
    # v8 起项目级端口可非 22，回退文案里的端口是**生效端口**（这里没配项目级默认 → 22），
    # 且以 ``mono`` 片段渲染，所以断言整段渲染结果而不是无标记的纯文本。
    assert '未覆盖（使用项目默认，端口 <span class="mono">22</span>）' in detail.text
    assert "本机覆盖：未设置" not in detail.text, "行存在但两个字段都空，不许说成'已覆盖但未设置'"


def test_host_override_save_refuses_to_write_when_the_key_is_unreadable(
    server_app, server_client, server_admin, world, login, monkeypatch
):
    """密钥不可读时的 `save` 必须**一个字节都不写**，只给中文报错 + 200。

    这是本路由风险最高的一支：回归要么变成 500，要么更糟——把"加密失败"伪装成"用户没设置"
    （写出空密文 = 凭据悄悄丢了）。既有用例只走了 GET 的**读**路径，写路径此前没有靶子。
    """
    master_key = server_app[1]
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])
    monkeypatch.setattr(secretstore, "load_master_key", lambda: None)

    # 阶段一：本来没有覆盖行 → 拒绝写入，不能凭空插一行空密文
    refused = server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={"action": "save", "username": "ops", "password": "HostP@ss123", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert refused.status_code == 200
    assert "密钥不可读" in refused.text
    conn = db.connect(paths.db_file())
    assert host_dao.get_credential_override(all_scope(), conn, world["slug"], _IP) is None, (
        "密钥不可读时 save 不许落库（更不许写空串冒充'没设置'）"
    )
    conn.close()

    # 阶段二：先落一行真覆盖（显式给 master_key，绕开被 monkeypatch 的读密钥）→
    # 拒绝写入后这一行必须**逐字节不变**（尤其 username / updated_at：拒绝不等于半写）
    conn = db.connect(paths.db_file())
    host_dao.upsert_credential_override(
        all_scope(), conn, world["slug"], _IP,
        master_key=master_key, username="ops", password="HostP@ss", key_path=None,
    )
    before = conn.execute(
        "SELECT username, password_enc, updated_at FROM host_credential_override"
        " WHERE scope = ? AND ip = ?",
        (world["slug"], _IP),
    ).fetchone()
    conn.close()

    again = server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={"action": "save", "username": "mallory", "password": "OtherP@ss", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert again.status_code == 200
    assert "密钥不可读" in again.text

    conn = db.connect(paths.db_file())
    after = conn.execute(
        "SELECT username, password_enc, updated_at FROM host_credential_override"
        " WHERE scope = ? AND ip = ?",
        (world["slug"], _IP),
    ).fetchone()
    conn.close()
    assert tuple(after) == tuple(before), "拒绝写入时旧覆盖必须逐字节不变（含 updated_at）"


def test_host_override_csrf_is_checked_before_the_host_404(
    server_client, server_admin, world, login
):
    """坏 CSRF + 不存在的主机 → **400**（不是 404）：CSRF 必须先于存在性检查。

    顺序反过来就是一个存在性 oracle——未通过 CSRF 的调用者能靠 400/404 的差别探出哪些主机存在。
    """
    _login(server_client, login)

    response = server_client.post(
        _host_credential_url(world["slug"], "10.0.0.99"),
        data={"action": "save", "username": "ops", "password": "x", "csrf_token": "bad"},
        follow_redirects=False,
    )

    assert response.status_code == 400, "坏 CSRF 必须 400，不能因为主机不存在就 404"


def test_clearing_without_an_override_is_idempotent(server_client, server_admin, world, login):
    """没有覆盖行时 `action=clear` 照样 303（幂等）：删除"不存在的东西"不是错误。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={"action": "clear", "csrf_token": csrf},
        follow_redirects=False,
    )

    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    assert host_dao.get_credential_override(all_scope(), conn, world["slug"], _IP) is None
    conn.close()


def test_host_override_saves_a_key_path_only(server_client, server_admin, world, login):
    """只给私钥路径（不给密码）：303，落库行 `key_path_enc` 非空、`password_enc` 为空。"""
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        _host_credential_url(world["slug"], _IP),
        data={
            "action": "save",
            "username": "ops",
            "key_path": "/home/ops/.ssh/id_ed25519",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    row = conn.execute(
        "SELECT password_enc, key_path_enc FROM host_credential_override"
        " WHERE scope = ? AND ip = ?",
        (world["slug"], _IP),
    ).fetchone()
    conn.close()
    assert row is not None
    assert row["key_path_enc"] != "", "只给私钥路径也要落库"
    assert row["password_enc"] == "", "没给的字段要保持空（不是明文/空密文混写）"

    # 单靠私钥路径也算"有覆盖"：来源要从项目默认翻成覆盖（本机）
    page = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")
    assert "覆盖（本机）" in page.text


def test_host_override_404_for_an_unknown_project(server_client, server_admin, world, login):
    """项目不存在 → 404（不是 500，也不是"以为写进了别的项目"）。"""
    _login(server_client, login)
    # CSRF token 与会话绑定、与项目无关，所以可以拿现存项目的 token 去打不存在的项目
    csrf = _csrf(server_client, world["slug"])

    response = server_client.post(
        _host_credential_url("no-such-project", _IP),
        data={"action": "save", "username": "ops", "password": "x", "csrf_token": csrf},
        follow_redirects=False,
    )

    assert response.status_code == 404


# ==================== 较窗口起点的增长率（纯函数）====================

#: 增长率用例用的三个采集时刻（时间**升序**喂给 ``_growth``，与 ``_sparkline`` 同口径）。
_T1 = "2026-09-17T01:00:00+08:00"
_T2 = "2026-09-17T02:00:00+08:00"
_T3 = "2026-09-17T03:00:00+08:00"


def test_growth_needs_at_least_two_points():
    """0 个点 / 1 个点都算不出增长 ⇒ ``None``（不返回 0，那会被误读成"没变化"）。"""
    assert routes_monitoring_views._growth([], "cpu_usage") is None
    assert routes_monitoring_views._growth([(_T1, {"cpu_usage": 10.0})], "cpu_usage") is None


def test_growth_is_latest_minus_earliest_with_percent():
    growth = routes_monitoring_views._growth(
        [(_T1, {"cpu_usage": 20.0}), (_T2, {"cpu_usage": 30.0})], "cpu_usage"
    )

    assert growth == {"first": 20.0, "last": 30.0, "delta": 10.0, "percent": 50.0}


def test_growth_keeps_negative_direction():
    """下降必须是负数：磁盘使用率降下来是好事，取绝对值就看不出来了。"""
    growth = routes_monitoring_views._growth(
        [(_T1, {"cpu_usage": 50.0}), (_T2, {"cpu_usage": 40.0})], "cpu_usage"
    )

    assert growth["delta"] == -10.0
    assert growth["percent"] == -20.0


def test_growth_percent_is_none_when_the_first_point_is_zero():
    """起点为 0 ⇒ 百分比无意义（除零）⇒ ``None``，但绝对差照给。"""
    growth = routes_monitoring_views._growth(
        [(_T1, {"disk_usage": 0.0}), (_T2, {"disk_usage": 5.0})], "disk_usage"
    )

    assert growth["delta"] == 5.0
    assert growth["percent"] is None


def test_growth_skips_snapshots_missing_the_metric():
    """中间那次采集失败（缺该指标）时取首尾两个**有该指标**的点，不把缺值当 0。"""
    growth = routes_monitoring_views._growth(
        [
            (_T1, {"cpu_usage": 10.0}),
            (_T2, {"system_type": "CentOS 7.9"}),
            (_T3, {"cpu_usage": 30.0}),
        ],
        "cpu_usage",
    )

    assert growth == {"first": 10.0, "last": 30.0, "delta": 20.0, "percent": 200.0}


def test_growth_ignores_text_metrics():
    """文本指标没有"增长率"的概念：全是字符串 ⇒ 一个数值点都没有 ⇒ ``None``。"""
    assert routes_monitoring_views._growth(
        [(_T1, {"system_type": "CentOS 7.9"}), (_T2, {"system_type": "Ubuntu 22.04"})],
        "system_type",
    ) is None


# ---------- 增长率上页面（详情页趋势卡片） ----------

#: 详情页增长率的靶机：``world`` 里那台**没有指标**的主机，避免与夹具按真实当前时刻
#: 插进去的快照抢"最早/最新"（测试要确定性，不能依赖运行时刻）。
_NO_METRIC_IP = "203.0.113.8"

#: 从详情页里抠出「较窗口起点」那张表（``data-growth-table`` 是**结构标记**，不是文案）。
_GROWTH_TABLE_RE = re.compile(r'data-growth-table="1"(.*?)</table>', re.S)


def _growth_table(html: str) -> str:
    match = _GROWTH_TABLE_RE.search(html)
    assert match, "详情页没有渲染「较窗口起点」表（data-growth-table 标记缺失）"
    return match.group(1)


def test_detail_page_says_growth_is_insufficient_with_one_collection(
    server_client, server_admin, world, login
):
    """窗口内只有 1 次采集 ⇒ 说「数据不足」，**不许**把 0 当成"没变化"显示。"""
    from datetime import datetime, timedelta

    conn = db.connect(paths.db_file())
    host_dao.insert_metrics(
        all_scope(), conn, world["slug"], _NO_METRIC_IP,
        [("cpu_usage", 20.0, None)], now=datetime.now() - timedelta(hours=2),
    )
    conn.close()
    _login(server_client, login)

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/hosts/{_NO_METRIC_IP}"
    )

    assert response.status_code == 200
    assert "数据不足" in response.text
    assert 'data-growth-table="1"' not in response.text, "1 次采集不该渲染出增长率表"


def test_detail_page_shows_growth_delta_and_percent(server_client, server_admin, world, login):
    """2 次不同值 ⇒ 表里出现正确的绝对差与百分比（首点 20 → 末点 30）。"""
    from datetime import datetime, timedelta

    conn = db.connect(paths.db_file())
    base = datetime.now()
    for value, moment in ((20.0, base - timedelta(hours=2)),
                          (30.0, base - timedelta(hours=1))):
        host_dao.insert_metrics(
            all_scope(), conn, world["slug"], _NO_METRIC_IP,
            [("cpu_usage", value, None)], now=moment,
        )
    conn.close()
    _login(server_client, login)

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/hosts/{_NO_METRIC_IP}"
    )

    table = _growth_table(response.text)
    assert "+10" in table, table
    assert "+50.0%" in table, table


def test_detail_page_growth_percent_is_blank_when_the_start_is_zero(
    server_client, server_admin, world, login
):
    """起点 0 ⇒ 只给绝对差，并明说算不出百分比（绝不显示假的 0%）。"""
    from datetime import datetime, timedelta

    conn = db.connect(paths.db_file())
    base = datetime.now()
    for value, moment in ((0.0, base - timedelta(hours=2)),
                          (5.0, base - timedelta(hours=1))):
        host_dao.insert_metrics(
            all_scope(), conn, world["slug"], _NO_METRIC_IP,
            [("disk_usage", value, None)], now=moment,
        )
    conn.close()
    _login(server_client, login)

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/hosts/{_NO_METRIC_IP}"
    )

    table = _growth_table(response.text)
    assert "+5" in table, table
    assert "算不出百分比" in table, table
    assert "+0.0%" not in table and "0.0%" not in table, table


def test_detail_page_growth_table_has_only_numeric_metrics(
    server_client, server_admin, world, login
):
    """文本指标不进增长率表：它没有"增长率"这个概念。"""
    from datetime import datetime, timedelta

    conn = db.connect(paths.db_file())
    base = datetime.now()
    for cpu, system, moment in (
        (20.0, "CentOS 7.9", base - timedelta(hours=2)),
        (30.0, "Ubuntu 22.04", base - timedelta(hours=1)),
    ):
        host_dao.insert_metrics(
            all_scope(), conn, world["slug"], _NO_METRIC_IP,
            [("cpu_usage", cpu, None), ("system_type", None, system)], now=moment,
        )
    conn.close()
    _login(server_client, login)

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/hosts/{_NO_METRIC_IP}"
    )

    table = _growth_table(response.text)
    assert "CPU 使用率" in table, table
    # 文本指标的标签（`COLLECTION_COMMANDS` 里的「操作系统」）一个字都不该进这张表。
    assert "操作系统" not in table, table
    assert "CentOS 7.9" not in table and "Ubuntu 22.04" not in table, table


# ==================== 多主机对比页 ====================

#: 对比表的列（**闭集合**；标签一律取自 ``COLLECTION_COMMANDS``，测试也照这份派生，
#: 不在这里手抄第二份中文清单）。
_COMPARE_METRICS = (
    "disk_usage", "inode_usage", "cpu_usage",
    "memory_usage", "memory_capacity_gb", "disk_capacity_tb",
)
_COMPARE_LABELS = {spec.name: spec.label for spec in COLLECTION_COMMANDS}


def _compare_order(html: str) -> list[str]:
    """页面里数据行的 IP 顺序（``data-host-ip`` 是结构标记，不是文案）。"""
    return re.findall(r'data-host-ip="([^"]+)"', html)


def _seed_two_hosts_with_metrics(slug: str) -> None:
    """给 ``world`` 的两台主机插一组**互补**的指标，让"按哪一列排"可判别。

    ``_IP``：磁盘 10% / inode 90%（红黄牌可判）；另一台：磁盘 90% / inode 5%。
    时间固定（同一次采集），避免依赖运行时刻。
    """
    from datetime import datetime

    conn = db.connect(paths.db_file())
    moment = datetime(2026, 9, 17, 10, 0, 0)
    host_dao.insert_metrics(
        all_scope(), conn, slug, _IP,
        [("disk_usage", 10.0, None), ("inode_usage", 90.0, None)], now=moment,
    )
    host_dao.insert_metrics(
        all_scope(), conn, slug, _NO_METRIC_IP,
        [("disk_usage", 90.0, None), ("inode_usage", 5.0, None)], now=moment,
    )
    conn.close()


def test_compare_page_renders_all_metric_columns(
    server_client, server_admin, world, login
):
    """200 + 表头含 6 个关键数值指标的标签（标签派生自 ``COLLECTION_COMMANDS``）。"""
    _login(server_client, login)

    response = server_client.get(f"/projects/{world['slug']}/monitoring/compare")

    assert response.status_code == 200
    for metric in _COMPARE_METRICS:
        assert _COMPARE_LABELS[metric] in response.text, metric
    # ⚠️ 这条不是凑数：隔离套件把本页登记进了 `_PAGES_EXCEPTIONS`，理由写的是
    # "该模板没有 <form>，结构上不可能嵌套"——那句理由必须被**钉住**，否则哪天有人给对比页
    # 加个筛选表单，它会静默从嵌套表单扫描里漏掉（异常表不会自己失效）。
    #
    # 用仓库自己的扫描器断言"本页只贡献 0 个表单"：渲染出来唯一的 form 是 base.html 的登出表单。
    # 两个坑都实测踩过：断言 `"<form" not in 响应体` **恒假**（base 顶栏必有登出表单）；
    # 断言 `"<form" not in 模板源码` 会**假红**（模板第 8 行那句 Jinja 注释里就写着这个词）。
    from tests.test_server_web_nested_forms import scan_form_nesting

    scanned = scan_form_nesting(response.text)
    assert scanned.actions == ["/logout"], (
        f"对比页该是纯只读页（只应有 base.html 的登出表单），实际表单：{scanned.actions}"
    )


def test_compare_page_sorts_by_disk_usage_descending_by_default(
    server_client, server_admin, world, login
):
    _seed_two_hosts_with_metrics(world["slug"])
    _login(server_client, login)

    page = server_client.get(f"/projects/{world['slug']}/monitoring/compare")

    assert page.status_code == 200
    # 磁盘 90% 的那台排最前（"最该看的排最前"）
    assert _compare_order(page.text) == [_NO_METRIC_IP, _IP]


def test_compare_page_honours_a_known_sort_column(server_client, server_admin, world, login):
    _seed_two_hosts_with_metrics(world["slug"])
    _login(server_client, login)

    page = server_client.get(
        f"/projects/{world['slug']}/monitoring/compare", params={"sort": "inode_usage"}
    )

    assert page.status_code == 200
    assert _compare_order(page.text) == [_IP, _NO_METRIC_IP]


def test_compare_page_falls_back_on_an_unknown_sort_without_echoing_it(
    server_client, server_admin, world, login
):
    """未知 ``?sort=`` 回落默认且**不反射**：不 500、不把攻击者的字符串抄回页面。"""
    _seed_two_hosts_with_metrics(world["slug"])
    _login(server_client, login)

    page = server_client.get(
        f"/projects/{world['slug']}/monitoring/compare", params={"sort": "<script>oops"}
    )

    assert page.status_code == 200
    assert _compare_order(page.text) == [_NO_METRIC_IP, _IP], "未知 sort 必须回落到默认列"
    assert "oops" not in page.text, "未知 sort 值被反射进页面了"


def test_compare_page_shows_hosts_without_metrics_last(
    server_client, server_admin, world, login
):
    """"这台机器从没采过"本身就是需要看见的信息：仍出现、显示「未采集」、排最后。"""
    from datetime import datetime

    conn = db.connect(paths.db_file())
    host_dao.insert_metrics(
        all_scope(), conn, world["slug"], _IP,
        [("disk_usage", 10.0, None)], now=datetime(2026, 9, 17, 10, 0, 0),
    )
    conn.close()
    _login(server_client, login)

    page = server_client.get(f"/projects/{world['slug']}/monitoring/compare")

    assert _compare_order(page.text) == [_IP, _NO_METRIC_IP]
    assert "未采集" in page.text


def _compare_row(html: str, ip: str) -> str:
    """抠出某一台主机的那一行（断言"谁的哪一格红/黄"时不能只看整页有没有这个词）。"""
    match = re.search(rf'<tr data-host-ip="{re.escape(ip)}".*?</tr>', html, re.S)
    assert match, f"对比表里没有 {ip} 这一行"
    return match.group(0)


def test_compare_page_flags_over_the_shared_threshold(
    server_client, server_admin, world, login
):
    """红/黄牌复用 ``HOST_DISK_WARN_PERCENT``（**恰好等于阈值**也算超）：磁盘红、inode 黄。"""
    from datetime import datetime

    conn = db.connect(paths.db_file())
    moment = datetime(2026, 9, 17, 10, 0, 0)
    host_dao.insert_metrics(
        all_scope(), conn, world["slug"], _IP,
        [("disk_usage", float(HOST_DISK_WARN_PERCENT), None), ("inode_usage", 10.0, None)],
        now=moment,
    )
    host_dao.insert_metrics(
        all_scope(), conn, world["slug"], _NO_METRIC_IP,
        [("disk_usage", 10.0, None), ("inode_usage", float(HOST_DISK_WARN_PERCENT), None)],
        now=moment,
    )
    conn.close()
    _login(server_client, login)

    page = server_client.get(f"/projects/{world['slug']}/monitoring/compare")

    assert "fail-text" in _compare_row(page.text, _IP), "磁盘到阈值必须打红牌"
    assert "warn-text" in _compare_row(page.text, _NO_METRIC_IP), "inode 到阈值必须打黄牌"


def test_compare_page_excludes_disabled_hosts(server_client, server_admin, world, login):
    """停用 = 不纳入巡检范围：对比页里也不该出现（与采集/报告同口径）。"""
    _seed_two_hosts_with_metrics(world["slug"])
    conn = db.connect(paths.db_file())
    host_dao.set_enabled_many(all_scope(), conn, world["slug"], [_NO_METRIC_IP], enabled=False)
    conn.close()
    _login(server_client, login)

    page = server_client.get(f"/projects/{world['slug']}/monitoring/compare")

    assert page.status_code == 200
    assert _compare_order(page.text) == [_IP]
    assert _NO_METRIC_IP not in page.text


def test_compare_page_404_for_an_outsider(server_client, server_user, world):
    """没有该项目查看权限的用户 → 404（与"项目不存在"同一张页，无存在性 oracle）。"""
    user, password = server_user
    token = extract_csrf(server_client.get("/login").text)
    logged_in = server_client.post(
        "/login",
        data={"username": user.username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert logged_in.status_code == 303, logged_in.text

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/compare", follow_redirects=False
    )

    assert response.status_code == 404
    # 必须是**应用**渲染的 404 页（与"项目不存在"同字节），不是框架的 JSON 404
    # ——后者只能说明路由没注册，证明不了权限判断真的生效。
    assert response.headers["content-type"].startswith("text/html")
    assert response.text.lstrip().startswith("<!DOCTYPE html>")


def test_compare_page_requires_login(server_client, world):
    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/compare", follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_list_page_links_to_the_compare_page(server_client, server_admin, world, login):
    """列表页必须有入口链接，否则这个页面等于藏起来了。"""
    _login(server_client, login)

    page = server_client.get(f"/projects/{world['slug']}/monitoring")

    assert f'href="/projects/{world["slug"]}/monitoring/compare"' in page.text


def test_compare_page_tolerates_sorting_by_a_column_no_host_has(
    server_client, server_admin, world, login
):
    """`?sort=` 指向一个**谁都没有**的指标：不能 500，按"都缺值"稳定回落到 IP 顺序。

    真实场景：某个项目从来只采了 CPU/内存，没人采过分区明细，运维手改了 URL。
    """
    _login(server_client, login)

    response = server_client.get(
        f"/projects/{world['slug']}/monitoring/compare", params={"sort": "partition_usage"}
    )

    assert response.status_code == 200
    ips = [ip for ip in re.findall(r'data-host-ip="([^"]+)"', response.text)]
    assert ips == sorted(ips), f"都缺值时该按 IP 稳定排序，实际 {ips}"


def test_disabled_host_still_shows_its_own_metrics_on_its_detail_page(
    server_client, server_admin, world, login
):
    """停用只影响"采集 / 报告 / 告警统计 / 对比"，**不影响"查历史"**。

    这条钉住设计里那句"历史数据保留，列表/详情仍可查"——很容易被"停用就哪都不显示"顺手改掉。
    """
    conn = db.connect(paths.db_file())
    host_dao.set_enabled_many(all_scope(), conn, world["slug"], [_IP], enabled=False)
    conn.close()
    _login(server_client, login)

    detail = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")
    compare = server_client.get(f"/projects/{world['slug']}/monitoring/compare")

    assert detail.status_code == 200
    assert "23.5" in detail.text, "停用主机的历史指标在详情页必须仍然可见"
    assert "已停用" in detail.text
    assert _IP not in compare.text, "停用主机不该出现在对比页"


def test_schedule_card_renders(server_client, server_admin, world, login):
    _login(server_client, login)
    page = server_client.get(f"/projects/{world['slug']}/monitoring")
    assert page.status_code == 200
    assert "定时采集" in page.text
    assert 'action="/projects/%s/monitoring/schedule"' % world["slug"] in page.text

    # 卡片是 `{% from %}` 导入的宏渲染的：宏**看不到调用方上下文**，`csrf_token` 必须由调用点
    # 当实参传进来。漏传不会报错（Jinja 渲染成 Undefined ⇒ 空串），只会让提交拿到 400——
    # 所以这里用**页面里那个表单自己的** token 断言非空（同款守卫见
    # `test_server_inspection.py::test_project_page_forms_carry_non_empty_csrf`）。
    from tests.test_server_inspection import _forms_with_action

    token = dict(_forms_with_action(page.text)).get(
        f"/projects/{world['slug']}/monitoring/schedule"
    )
    assert token, "定时任务卡片的 csrf_token 渲染成了空串（提交必然 400）"


def test_schedule_post_saves_and_audits(server_client, server_admin, world, login):
    _login(server_client, login)
    slug = world["slug"]
    token = _csrf(server_client, slug)
    response = server_client.post(
        f"/projects/{slug}/monitoring/schedule",
        data={"csrf_token": token, "schedule_enabled": "1", "schedule_time": "03:15"},
        follow_redirects=False,
    )
    assert response.status_code == 303

    conn = db.connect(paths.db_file())
    try:
        view = projects_dao.schedule_view(all_scope(), conn, slug)
        actions = [
            row["action"]
            for row in conn.execute(
                "SELECT action FROM audit_log WHERE project_id = ? ORDER BY at", (slug,)
            )
        ]
    finally:
        conn.close()
    assert view["enabled"] is True and view["time"] == "03:15"
    assert "set_collect_schedule" in actions


def test_schedule_post_rejects_bad_time(server_client, server_admin, world, login):
    _login(server_client, login)
    slug = world["slug"]
    token = _csrf(server_client, slug)
    response = server_client.post(
        f"/projects/{slug}/monitoring/schedule",
        data={"csrf_token": token, "schedule_enabled": "1", "schedule_time": "25:99"},
    )
    assert response.status_code == 200
    assert "HH:MM" in response.text

    conn = db.connect(paths.db_file())
    try:
        # 断言**整条视图**，不只 enabled：只查开关无法区分"什么都没写"与
        # "写了时刻却没写开关"（后者正是坏值落库的前兆）。
        assert projects_dao.schedule_view(all_scope(), conn, slug) == {
            "enabled": False,
            "time": "02:00",
            "frequency": "daily",
            "last_run_at": "",
            "last_ok": 0,
            "last_failed": 0,
            "last_error": "",
                "inspect_last_run_at": "",
                "inspect_last_error": "",
        }
        # 坏值被挡在路由层 ⇒ **审计行也不该出现**（否则等于记了一次没发生的配置变更）
        audits = conn.execute(
            "SELECT action FROM audit_log WHERE project_id = ? AND action = 'set_collect_schedule'",
            (slug,),
        ).fetchall()
    finally:
        conn.close()
    assert audits == [], "坏时刻被拒后不该留下 set_collect_schedule 审计行"


def test_schedule_form_is_top_level(server_client, server_admin, world, login):
    """新卡片必须是**顶层**表单（表格里的行内删除表单已经各自是顶层表单了）。

    `scan_form_nesting` 返回的是 `FormScan`（`max_depth` / `actions` …），
    **不是**字符串列表——所以要取 `.actions`，并顺带钉住 `max_depth == 1`。
    """
    from tests.test_server_web_nested_forms import scan_form_nesting

    _login(server_client, login)
    page = server_client.get(f"/projects/{world['slug']}/monitoring")
    scan = scan_form_nesting(page.text)
    assert scan.max_depth == 1
    assert f"/projects/{world['slug']}/monitoring/schedule" in scan.actions


def test_schedule_post_without_the_checkbox_disables_and_keeps_the_time(
    server_client, server_admin, world, login
):
    """取消勾选（浏览器**不提交** `schedule_enabled`）必须存成停用，且**保留**已配置的时刻。

    启用路径已有用例，停用路径没有：一旦把"没提交"当成"不修改"，用户取消勾选后开关
    仍然是开的（页面第二天照跑），而这是**关闭定时采集的唯一入口**。
    """
    _login(server_client, login)
    slug = world["slug"]
    token = _csrf(server_client, slug)
    url = f"/projects/{slug}/monitoring/schedule"

    enabled = server_client.post(
        url,
        data={"csrf_token": token, "schedule_enabled": "1", "schedule_time": "03:15"},
        follow_redirects=False,
    )
    assert enabled.status_code == 303

    # 未勾选的复选框在浏览器里根本不会被提交：模拟这种"少了 schedule_enabled"的 POST
    disabled = server_client.post(
        url,
        data={"csrf_token": token, "schedule_time": "03:15"},
        follow_redirects=False,
    )
    assert disabled.status_code == 303

    conn = db.connect(paths.db_file())
    try:
        view = projects_dao.schedule_view(all_scope(), conn, slug)
    finally:
        conn.close()
    assert view["enabled"] is False
    assert view["time"] == "03:15", "停用不该把已配置的时刻一起清掉"


def test_schedule_card_escapes_the_collector_error(server_client, server_admin, world, login):
    """`last_error` 可能含远端主机 banner（不可信输入）⇒ Jinja autoescape 必须挡住。

    真被 `|safe` 打破口就是一个存储型 XSS。这里从 DAO 直接写一条带标签的错误（等价于
    采集器把 banner 拼进了失败原因），再断言页面里**只有转义形态**。
    """
    from datetime import datetime

    slug = world["slug"]
    payload = "<script>alert(1)</script>"
    conn = db.connect(paths.db_file())
    try:
        projects_dao.set_schedule_state(
            all_scope(),
            conn,
            slug,
            ok=0,
            failed=1,
            error=payload,
            now=datetime(2026, 9, 18, 2, 0, 0),
        )
    finally:
        conn.close()
    _login(server_client, login)

    body = server_client.get(f"/projects/{slug}/monitoring").text

    assert payload not in body, "错误原文（含标签）不许原样进页面"
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body, "必须看到转义后的形态"


# ==================== 列表页徽标：口径改由 host_verdict 提供 ====================


def test_host_status_flags_memory_over_the_line():
    """内存 80% 现在也报"内存告警"（此前这张表里没有内存这一项）。"""
    from iims_server.web.routes_monitoring_views import _host_status

    status = _host_status({"memory_usage": 85.0, "disk_capacity_tb": 0.5, "disk_usage": 10.0})
    assert status["kind"] == "bad"
    assert status["label"] == "内存告警"
    assert "内存 85%" in status["detail"]


def test_host_status_respects_the_capacity_tier():
    """>1T 主机 82% 不再是"磁盘告警"，而是黄色"容量警戒"。"""
    from iims_server.web.routes_monitoring_views import _host_status

    large = _host_status({"disk_capacity_tb": 2.0, "disk_usage": 82.0})
    small = _host_status({"disk_capacity_tb": 0.5, "disk_usage": 82.0})
    assert (large["kind"], large["label"]) == ("warn", "容量警戒")
    assert (small["kind"], small["label"]) == ("bad", "磁盘告警")


def test_host_status_keeps_returning_the_template_vocabulary():
    """返回值必须仍是 ``bad/warn/ok/unknown``——模板与 ``alerting`` 计数都按这套词写的。"""
    from iims_server.web.routes_monitoring_views import _host_status

    assert _host_status({})["kind"] == "unknown"
    assert _host_status({"disk_capacity_tb": 0.5, "disk_usage": 1.0})["kind"] == "ok"


# ==================== 对比页单元格：口径改由 host_thresholds 提供 ====================


def test_compare_cell_kind_is_tiered_by_capacity():
    """磁盘牌按该机容量取线；内存用 80；两者都新增 70% 警戒档黄牌。"""
    from iims_server.web.routes_monitoring import _compare_cell_kind  # pages module

    assert _compare_cell_kind("disk_usage", 82.0, {"disk_capacity_tb": 0.5}) == "bad"
    assert _compare_cell_kind("disk_usage", 82.0, {"disk_capacity_tb": 2.0}) == "warn"
    assert _compare_cell_kind("disk_usage", 70.0, {"disk_capacity_tb": 2.0}) == "warn"
    assert _compare_cell_kind("memory_usage", 85.0, {}) == "bad"
    assert _compare_cell_kind("memory_usage", 71.0, {}) == "warn"
    assert _compare_cell_kind("inode_usage", 80.0, {}) == "warn"
    # inode **没有警戒档**（固定 80 一条线，与 host_verdict / 列表页 _host_status 同口径），
    # 这条边界必须钉住：否则 75% 的 inode 在列表页是绿、在对比页是黄。
    assert _compare_cell_kind("inode_usage", 79.9, {}) == ""
    assert _compare_cell_kind("cpu_usage", 99.0, {}) == ""


# ==================== 报告侧：异常分区告警与使用率上色收口到统一阈值 ====================


def test_monitoring_report_shows_the_partition_percent_not_the_mount_point():
    """**回归**：报告里"异常分区告警"曾把 `df` 行的挂载点当使用率显示（`parts[-1]`）。"""
    from iims_server.reporter.html_report import generate_monitoring_report

    html = generate_monitoring_report(
        "演示项目",
        [
            {
                "asset": {"ip": _IP, "type": "应用服务器", "environment": "腾讯云", "notes": ""},
                "summary": {
                    "disk_usage": 81.0,
                    "disk_capacity_tb": 0.5,
                    "over_80_partitions": "/dev/mapper/ubuntu--vg-root 197G 152G 36G 81% /",
                },
            }
        ],
    )
    assert "81%" in html
    # 精确断言：直接把 usage 片段取出来比对。旧 bug（把挂载点当使用率）会得到 ['/%']，
    # 而 `assert ">/>" not in html` 打不中它（旧实现输出的是 `<span class="usage">/%</span>`）。
    usage_spans = re.findall(r'<span class="usage">([^<]*)</span>', html)
    assert usage_spans == ["81%"], f"分区使用率片段不对（旧 bug 会得到 ['/%']）：{usage_spans}"


def test_monitoring_report_does_not_alert_on_a_partition_below_the_tiered_line():
    """>1T 主机的 82% 非根分区**不该**出现在"异常分区告警"里（与 host_verdict 同口径）。

    回归：曾把固定 >80 的原始清单原样列为异常，于是同一台机器页面说正常、报告说异常。
    """
    import re

    from iims_server.reporter.html_report import generate_monitoring_report

    html = generate_monitoring_report(
        "演示项目",
        [
            {
                "asset": {"ip": _IP, "type": "应用服务器", "environment": "腾讯云", "notes": ""},
                "summary": {
                    "disk_capacity_tb": 2.0,
                    "disk_usage": 10.0,
                    "over_80_partitions": "/dev/vdb 40G 36G 2G 82% /data",
                },
            }
        ],
    )
    assert re.findall(r'<span class="usage">([^<]*)</span>', html) == []
    assert "异常分区告警" not in html, "不该为警戒档的分区出告警段"


def test_monitoring_report_keeps_only_the_note_when_no_partition_alert_remains():
    """一条告警都没有、但有读不懂的行 ⇒ 只留说明，不挂"异常分区告警"标题（空列表配告警标题是误导）。"""
    from iims_server.reporter.html_report import generate_monitoring_report

    html = generate_monitoring_report(
        "演示项目",
        [
            {
                "asset": {"ip": _IP, "type": "应用服务器", "environment": "腾讯云", "notes": ""},
                "summary": {
                    "disk_capacity_tb": 2.0,
                    "disk_usage": 10.0,
                    "over_80_partitions": "/dev/vdb 不是一条能解析的 df 行",
                },
            }
        ],
    )
    assert "异常分区告警" not in html
    assert "个分区行无法解析" in html


def test_monitoring_report_usage_class_is_tiered():
    """统一规则：**单指标颜色 = `host_verdict` 对该指标的定级**（bad→红、watch→琥珀、ok→青）。

    于是到线是 ``bad`` 级的内存/磁盘 → 红（``fail``）；inode 到线只是 ``watch`` 级
    （`host_verdict` 从不因它把整机判 bad）→ 琥珀（``warn``）；内存/磁盘的 [70, 告警线) → ``warn``。
    """
    from iims_server.reporter.html_report import _usage_class

    assert _usage_class("memory_usage", 85.0, {}) == "fail"       # 到内存告警线（80）
    assert _usage_class("memory_usage", 75.0, {}) == "warn"       # 警戒档
    assert _usage_class("disk_usage", 82.0, {"disk_capacity_tb": 0.5}) == "fail"   # <1T 到线
    assert _usage_class("disk_usage", 82.0, {"disk_capacity_tb": 2.0}) == "warn"   # >1T 未到 85
    assert _usage_class("disk_usage", 92.0, {"disk_capacity_tb": 2.0}) == "fail"
    assert _usage_class("inode_usage", 85.0, {}) == "warn"        # inode 到线是**警戒级**（与 host_verdict 一致）
    assert _usage_class("inode_usage", 70.0, {}) == "ok"          # inode 没有 70% 警戒档
    assert _usage_class("cpu_usage", 99.0, {}) == "ok"            # CPU 不是容量指标


# ---------- Task 11：采集方式（SSH / 上报）----------


def test_list_page_shows_collection_method(server_client, server_admin, world, login):
    """列表页要同时看得到「上报」与「SSH」两种标记（两种方式并存是常态）。"""
    _login(server_client, login)
    conn = db.connect(paths.db_file())
    agent_collect.generate_token(all_scope(), conn, world["slug"], _IP)
    conn.close()
    page = server_client.get(f"/projects/{world['slug']}/monitoring")
    assert page.status_code == 200
    assert "上报" in page.text and "SSH" in page.text


def test_host_form_can_switch_collection_method(server_client, server_admin, world, login):
    """编辑页能改采集方式，且真的落库。"""
    _login(server_client, login)
    slug = world["slug"]
    edit = server_client.get(f"/projects/{slug}/monitoring/hosts/{_IP}/edit")
    assert 'name="collection_method"' in edit.text

    response = server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/edit",
        data={
            "type": "应用服务器", "environment": "腾讯云", "notes": "",
            "collection_method": "agent", "csrf_token": _csrf(server_client, slug),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, slug, _IP).collection_method == "agent"
    conn.close()


def test_host_form_rejects_an_unknown_collection_method(server_client, server_admin, world, login):
    """非法采集方式一律**拒绝保存**（不猜成 ssh，也不把未知文本反射回页面）。"""
    _login(server_client, login)
    slug = world["slug"]
    response = server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/edit",
        data={
            "type": "应用服务器", "environment": "腾讯云", "notes": "",
            "collection_method": "telepathy", "csrf_token": _csrf(server_client, slug),
        },
    )
    assert response.status_code == 200  # 校验失败原地重渲染
    assert "采集方式" in response.text
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, slug, _IP).collection_method == "ssh"
    conn.close()


# ---------- Task 12：详情页令牌卡片（生成 / 一次性显示 / 吊销）----------


def test_generate_token_shows_the_command_once_and_stores_only_the_hash(
    server_client, server_admin, world, login
):
    """生成令牌：**当场**显示安装命令（明文只此一次），库里只留 sha256。"""
    _login(server_client, login)
    slug = world["slug"]
    response = server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/agent-token",
        data={"action": "generate", "csrf_token": _csrf(server_client, slug)},
    )
    assert response.status_code == 200
    assert "/api/agent/install.sh" in response.text
    conn = db.connect(paths.db_file())
    state = agent_dao.get_agent(all_scope(), conn, slug, _IP)
    conn.close()
    assert state.token_hash and len(state.token_hash) == 64
    assert state.token_hash not in response.text  # 页面显示的是明文，不是哈希

    # 再 GET 一次详情页：**明文不可再见**（只显示"已生成"）
    again = server_client.get(f"/projects/{slug}/monitoring/hosts/{_IP}")
    assert "/api/agent/install.sh" not in again.text
    assert "已生成" in again.text
    # 生成令牌同时把采集方式切到 agent（避免"装了 agent 却还在走 SSH"）
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, slug, _IP).collection_method == "agent"
    conn.close()


def test_revoke_token_invalidates_and_returns_to_ssh(server_client, server_admin, world, login):
    """吊销令牌：哈希清空 + 采集方式切回 ssh（同一事务）。"""
    _login(server_client, login)
    slug = world["slug"]
    server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/agent-token",
        data={"action": "generate", "csrf_token": _csrf(server_client, slug)},
    )
    response = server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/agent-token",
        data={"action": "revoke", "csrf_token": _csrf(server_client, slug)},
    )
    assert response.status_code == 200
    conn = db.connect(paths.db_file())
    assert agent_dao.get_agent(all_scope(), conn, slug, _IP).token_hash == ""
    assert host_dao.get_asset(all_scope(), conn, slug, _IP).collection_method == "ssh"
    conn.close()


def test_agent_token_actions_are_audited_without_the_secret(
    server_client, server_admin, world, login
):
    """审计只记"生成过令牌"这个事实：明文一个字都不许进审计。"""
    _login(server_client, login)
    slug = world["slug"]
    server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/agent-token",
        data={"action": "generate", "csrf_token": _csrf(server_client, slug)},
    )
    conn = db.connect(paths.db_file())
    row = conn.execute(
        "SELECT action, detail_json FROM audit_log"
        " WHERE action = 'generate_host_agent_token'"
    ).fetchone()
    conn.close()
    assert row is not None
    assert "iims_agent_" not in (row["detail_json"] or "")  # 审计里绝不放令牌明文


def test_agent_token_card_offers_copy_button_only_on_first_render(
    server_client, server_admin, world, login
):
    """生成令牌的当场响应里**有**复制按钮（明文只此一次），下一次 GET 详情页**没有**
    ——结构事实与明文同寿命（免得按钮成了"再点一次拿回明文"的口子）。

    命令本身仍以原貌出现在 `<pre>` 里供手动框选；按钮只省一次框选。
    页面显示的形态**折成两行**（长串不撑破卡片），复制按钮拿的是**单行**原文。
    """
    import html as _html
    import re

    _login(server_client, login)
    slug = world["slug"]
    response = server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/agent-token",
        data={"action": "generate", "csrf_token": _csrf(server_client, slug)},
    )
    assert response.status_code == 200
    # 复制按钮存在
    assert "copy-btn" in response.text
    assert "data-copy=" in response.text
    # data-copy 属性里是**单行**完整命令（给 JS 用的源数据；多行粘到单行输入框里会出岔子）
    m = re.search(r'data-copy="([^"]+)"', response.text)
    assert m, "复制按钮缺少 data-copy 属性"
    copied = _html.unescape(m.group(1))
    assert "\n" not in copied, copied
    assert "/api/agent/install.sh" in copied
    assert "Authorization: Bearer iims_agent_" in copied
    assert "| sudo sh" in copied
    # 命令本身在 <pre> 里仍以原貌出现一次（不是只在 data-copy 里），用户能框选
    assert "<pre class=\"mono\">" in response.text
    # 页面显示的是**同一条命令的折行形态**：行尾 `\` 续行 + 次行缩进，单独能粘、一起也能粘
    base = copied.split("curl -fsSL ")[1].split("/api/agent/install.sh")[0]
    token = copied.split("Bearer ")[1].split("'")[0]
    assert token.startswith("iims_agent_")
    display = (
        f"curl -fsSL {base}/api/agent/install.sh \\\n"
        f"  -H 'Authorization: Bearer {token}' | sudo sh"
    )
    assert display in _html.unescape(response.text), "页面应显示折成两行的安装命令"

    # GET 详情页：明文已不可见，复制按钮与 data-copy 也跟着没
    again = server_client.get(f"/projects/{slug}/monitoring/hosts/{_IP}")
    assert "copy-btn" not in again.text
    assert "data-copy=" not in again.text
    # 但"已生成"的状态标签还在
    assert "已生成" in again.text


def test_generate_token_command_uses_https_and_omits_default_port(
    server_client, server_admin, world, login, monkeypatch
):
    """反代场景：nginx 用 https 接浏览器、http 转 uvicorn（最常见部署）。

    老实现读 ``request.base_url``,uvicorn 永远当自己是 http,且 ``Host`` 头带
    ``:443`` 时 ASGI scope 的 ``server`` 就是 ``(host, 443)``,于是 starlette
    渲染出 ``http://host:443/``——既错 scheme 又带默认端口(主机侧 curl 会
    按 staging 风格走,既不加密又指向非标准端口)。

    修法:scheme 走 ``X-Forwarded-Proto``、显式端口在等于默认端口(80/443)
    时被剥掉。**不依赖 ``IIMS_BASE_URL`` 环境变量**(很多现场只配线上,不开
    发的同事压根碰不到)。
    """
    import html as _html
    import re as _re

    monkeypatch.delenv("IIMS_BASE_URL", raising=False)

    _login(server_client, login)
    slug = world["slug"]
    # 模拟 nginx 用 $host:$server_port 转发(显式端口 443)+ 显式告诉 uvicorn 真实协议是 https
    response = server_client.post(
        f"/projects/{slug}/monitoring/hosts/{_IP}/agent-token",
        headers={
            "Host": "iims.example.com:443",
            "X-Forwarded-Proto": "https",
        },
        data={"action": "generate", "csrf_token": _csrf(server_client, slug)},
    )
    assert response.status_code == 200
    m = _re.search(r'data-copy="(curl[^"]+)"', response.text)
    assert m, "复制按钮里应包含完整命令"
    command = _html.unescape(m.group(1))
    # scheme 必须是 https(由 X-Forwarded-Proto 决定,不是 ASGI scope 的 http)
    assert command.startswith("curl -fsSL https://iims.example.com/"), command
    # 443 是 https 默认端口,不应显式拼出
    assert ":443/" not in command, command
    # 其它字段仍正确；令牌**只走 Authorization 请求头**（不进 URL、不靠环境变量）
    assert "/api/agent/install.sh" in command
    assert "Authorization: Bearer iims_agent_" in command
    assert command.endswith("| sudo sh")
    # 复制的是**单行**原文（折行只发生在页面显示层）
    assert "\n" not in command

    # 下面两条直接调 _server_base_url() 单元,不再发 HTTP(不必为「副断言」再造主机)
    from starlette.applications import Starlette
    from starlette.requests import Request

    from iims_server.web.routes_agent import _server_base_url

    def _req(headers: dict[str, str], scheme: str = "http", server=("host", 443)):
        a = Starlette()
        a.state.context_path = ""
        scope = {
            "type": "http", "method": "GET", "scheme": scheme, "server": server,
            "path": "/", "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": ("127.0.0.1", 1), "app": a,
        }
        return Request(scope)

    # 没显式端口(`Host: localhost`):也没必要拼 443
    base_dev = _server_base_url(_req({"Host": "localhost", "X-Forwarded-Proto": "https"}))
    assert base_dev == "https://localhost", base_dev

    # 自定义端口(8443)仍要带——它不是 https 默认端口
    base_custom = _server_base_url(
        _req({"Host": "iims.example.com:8443", "X-Forwarded-Proto": "https"})
    )
    assert base_custom == "https://iims.example.com:8443", base_custom

    # HTTP + 80 默认端口,显式带 80 也要被剥掉
    base_http80 = _server_base_url(
        _req({"Host": "iims.example.com:80", "X-Forwarded-Proto": "http"})
    )
    assert base_http80 == "http://iims.example.com", base_http80


# ---------- Task 13：采集页「待上报」与项目页摘要 ----------


def test_collect_page_shows_pending_hosts_and_auto_refreshes(
    server_client, server_admin, world, login
):
    """有待上报的主机 ⇒ 列出来 + 自动刷新；清空后**不再**刷新（免得白跳）。"""
    _login(server_client, login)
    slug = world["slug"]
    conn = db.connect(paths.db_file())
    agent_collect.generate_token(all_scope(), conn, slug, _IP)
    agent_collect.issue_requests(all_scope(), conn, slug, [_IP], kind="manual")
    conn.close()

    page = server_client.get(f"/projects/{slug}/monitoring/collect")
    assert page.status_code == 200
    assert "待上报" in page.text
    assert 'http-equiv="refresh"' in page.text  # 有待上报 ⇒ 自动刷新

    # 没有待上报时不刷新（否则每次打开页面都自己跳一下）
    conn = db.connect(paths.db_file())
    agent_dao.finish_report(
        all_scope(), conn, slug, _IP,
        request_id=agent_dao.get_agent(all_scope(), conn, slug, _IP).request_id,
        metrics=[("cpu_cores", 1.0, None)], error="",
    )
    conn.close()
    page = server_client.get(f"/projects/{slug}/monitoring/collect")
    assert 'http-equiv="refresh"' not in page.text


def test_project_page_counts_pending_agent_hosts(server_client, server_admin, world, login):
    """项目页摘要要说清"有几台已下发、在等主机回话"，免得被看成没采。"""
    _login(server_client, login)
    slug = world["slug"]
    conn = db.connect(paths.db_file())
    agent_collect.generate_token(all_scope(), conn, slug, _IP)
    agent_collect.issue_requests(all_scope(), conn, slug, [_IP], kind="manual")
    conn.close()
    page = server_client.get(f"/projects/{slug}")
    assert page.status_code == 200
    assert "待上报 1 台" in page.text


def test_switching_a_host_back_to_ssh_makes_collect_go_through_ssh(
    server_client, server_admin, world, login, monkeypatch
):
    """出口判据 4：吊销令牌后「立即采集」回到**同步 SSH** 路径，不再显示「待上报」。

    假采集器注入在 `host_collect` 上（`collect_hosts` 在调用时才取它），
    所以这条用例绝不真连任何主机（AGENTS.md §2 第 2 条）。
    """
    from iims_server.core import secrets as core_secrets
    from iims_server.collector.ssh_collector import MetricResult

    _login(server_client, login)
    slug = world["slug"]

    # 1) 先切到上报模式并下发一次：采集页显示「待上报」
    conn = db.connect(paths.db_file())
    agent_collect.generate_token(all_scope(), conn, slug, _IP)
    conn.close()
    pending_page = server_client.post(
        f"/projects/{slug}/monitoring/collect",
        data={"csrf_token": _csrf(server_client, slug), "ip": [_IP]},
    )
    assert "待上报" in pending_page.text

    # 2) 吊销令牌（同一事务把采集方式切回 ssh）+ 配上 SSH 凭据（否则采集会在凭据那一步失败）
    # 密钥**复用 `server_app` 已经建好的那一份**：另写一把会撞 `KeyExistsError`
    # （覆盖既有密钥会让人已加密的密文永久解不开，所以 core 刻意拒绝静默覆盖）。
    key = core_secrets.load_key(paths.secret_key_file())
    conn = db.connect(paths.db_file())
    agent_collect.revoke_token(all_scope(), conn, slug, _IP)
    host_dao.upsert_credential(
        all_scope(), conn, slug,
        username="root", password="Secret123", key_path=None, master_key=key,
    )
    conn.close()

    called: list[list[str]] = []

    def fake_collect_all(hosts, credentials_by_ip, **kwargs):
        called.append([host.ip for host in hosts])
        return {host.ip: [MetricResult(ip=host.ip, metric="cpu_usage", value=7.0)] for host in hosts}

    monkeypatch.setattr(host_collect, "collect_all_hosts", fake_collect_all)

    # 3) 再点一次采集：必须走 SSH 拨（假采集器被调用），页面上**不再**有「待上报」
    response = server_client.post(
        f"/projects/{slug}/monitoring/collect",
        data={"csrf_token": _csrf(server_client, slug), "ip": [_IP]},
    )
    assert response.status_code == 200
    assert called == [[_IP]], "切回 ssh 后应当走同步采集"
    assert "待上报" not in response.text
