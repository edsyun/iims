# tests/test_server_web_rocketmq.py
"""RocketMQ 集群管理页：列表 / 新建 / 编辑 / 凭据 / JSON API / 权限（照 flink 页面口径）。

安全口径（与 `routes_flink` 同款）：
- 凭据密文**绝不回显**（页面只显示「已设置 / 未设置」）；
- 写操作全部走 CSRF；
- ``VIEW_REPORTS`` 只读、``EDIT_PROJECT`` 写。
"""

from __future__ import annotations

import pytest

from iims_server import db, paths
from iims_server.dao import memberships as grants
from iims_server.dao import projects as projects_dao
from iims_server.dao import rocketmq_clusters as rocketmq_dao
from iims_server.dao.scope import all_scope


def _extract_csrf(html: str) -> str:
    """从 HTML 表单里提取 csrf_token 值（与 test_server_alert_rules_page 同款本地实现）。"""
    for line in html.splitlines():
        if 'name="csrf_token"' in line:
            return line.split('value="')[1].split('"')[0]
    raise AssertionError("页面里没有 csrf_token 隐藏域")


@pytest.fixture
def mq_slug(server_app):
    """建一个真实项目（走 projects_dao.create 单一写入点），返回 slug。"""
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="RocketMQ 演示项目")
    conn.close()
    return project.slug


@pytest.fixture
def admin_client(server_client, login, server_admin):
    """已登录超管的 TestClient（与其它 web 测试同款登录链）。"""
    _, password = server_admin
    response = login("root", password)
    assert response.status_code in (200, 303), "超管登录失败"
    return server_client


def _create_cluster(client, slug, name="rocketmq-helm"):
    page = client.get(f"/projects/{slug}/rocketmq/new")
    assert page.status_code == 200
    token = _extract_csrf(page.text)
    return client.post(
        f"/projects/{slug}/rocketmq/clusters/new",
        data={
            "name": name,
            "ks_api_url": "http://ks.example:30880",
            "dashboard_url": "http://ks.example:31028",
            "nodeport_endpoints": "10.178.8.113:31028,10.178.8.113:31871",
            "namespace": "rocketmq",
            "pv_paths_text": "dfr-08|/home/cdf-sa/rocketmq/local-pv-1|dir",
            "expected_broker_groups": "3",
            "core_topics": "order-topic, pay-topic",
            "core_consumer_groups": "order-group",
            "r20_business_impact": "",
            "enabled": "on",
            "csrf_token": token,
        },
        follow_redirects=False,
    )


def _first_cluster_id(client, slug):
    page = client.get(f"/projects/{slug}/rocketmq")
    marker = 'data-cluster-id="'
    start = page.text.index(marker) + len(marker)
    return page.text[start:page.text.index('"', start)]


def test_list_page_empty_renders(admin_client, mq_slug):
    page = admin_client.get(f"/projects/{mq_slug}/rocketmq")
    assert page.status_code == 200
    assert "尚未登记任何 RocketMQ 集群" in page.text


def test_create_cluster_and_list_shows_it(admin_client, mq_slug):
    response = _create_cluster(admin_client, mq_slug)
    assert response.status_code == 303
    page = admin_client.get(f"/projects/{mq_slug}/rocketmq")
    assert "rocketmq-helm" in page.text


def test_created_cluster_persists_pv_paths_and_flags(admin_client, mq_slug):
    _create_cluster(admin_client, mq_slug, name="字段集群")
    conn = db.connect(paths.db_file())
    cluster = rocketmq_dao.list_clusters(all_scope(), conn, mq_slug)[0]
    conn.close()
    assert cluster.ks_api_url == "http://ks.example:30880"
    assert cluster.pv_host_list() == ["dfr-08"]
    assert cluster.pv_path_rows()[0]["fs"] == "dir"
    assert cluster.core_topic_list() == ["order-topic", "pay-topic"]
    assert cluster.expected_broker_groups == 3
    assert cluster.r20_business_impact is False


def test_edit_page_renders_values_without_secrets(admin_client, mq_slug):
    _create_cluster(admin_client, mq_slug, name="编辑集群")
    cluster_id = _first_cluster_id(admin_client, mq_slug)
    edit = admin_client.get(f"/projects/{mq_slug}/rocketmq/{cluster_id}/edit")
    assert edit.status_code == 200
    assert "http://ks.example:30880" in edit.text
    assert "dfr-08|/home/cdf-sa/rocketmq/local-pv-1|dir" in edit.text


def test_credential_save_and_label(admin_client, mq_slug):
    _create_cluster(admin_client, mq_slug, name="凭据集群")
    cluster_id = _first_cluster_id(admin_client, mq_slug)
    listing = admin_client.get(f"/projects/{mq_slug}/rocketmq")
    assert "未设置" in listing.text

    edit = admin_client.get(f"/projects/{mq_slug}/rocketmq/{cluster_id}/edit")
    token = _extract_csrf(edit.text)
    response = admin_client.post(
        f"/projects/{mq_slug}/rocketmq/clusters/{cluster_id}/credential",
        data={
            "dashboard_user": "ops-dashboard",
            "ks_token": "ks-secret-token",
            "dashboard_password": "",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    listing = admin_client.get(f"/projects/{mq_slug}/rocketmq")
    assert "已设置" in listing.text
    assert "ks-secret-token" not in listing.text  # 密文/明文绝不回显

    edit_page = admin_client.get(f"/projects/{mq_slug}/rocketmq/{cluster_id}/edit")
    assert "ks-secret-token" not in edit_page.text

    conn = db.connect(paths.db_file())
    cred = rocketmq_dao.get_credential(all_scope(), conn, mq_slug, cluster_id)
    conn.close()
    assert cred.ks_token_enc and cred.ks_token_enc != "ks-secret-token"
    assert cred.dashboard_user == "ops-dashboard"


def test_credential_save_failure_renders_error_inline(admin_client, mq_slug, monkeypatch):
    """保存失败必须可见：原地重渲染编辑页并带 DAO 的可操作中文原因。

    此前失败走 303 重定向 ``?error=``，而编辑页从不读该参数——失败与成功在
    用户眼里一模一样（密钥不可读这种最需要指引的场景被静默吞掉）。
    """
    from iims_server.dao.projects import SecretKeyUnavailableError

    _create_cluster(admin_client, mq_slug, name="失败集群")
    cluster_id = _first_cluster_id(admin_client, mq_slug)
    token = _extract_csrf(
        admin_client.get(f"/projects/{mq_slug}/rocketmq/{cluster_id}/edit").text
    )

    def _boom(*args, **kwargs):
        raise SecretKeyUnavailableError(
            "密钥不可读，无法加密集群凭据（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"
        )

    monkeypatch.setattr(rocketmq_dao, "upsert_credential", _boom)
    response = admin_client.post(
        f"/projects/{mq_slug}/rocketmq/clusters/{cluster_id}/credential",
        data={
            "dashboard_user": "",
            "ks_token": "ks-secret-token",
            "dashboard_password": "",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "密钥不可读" in response.text
    assert "ks-secret-token" not in response.text  # 失败回显同样不落明文


def test_format_error_blocks_bad_endpoint_and_url(admin_client, mq_slug):
    """端点/URL 格式校验在表单层拦截（DAO 只拆分，路由层负责校验）。

    填错的 host:port / 缺 scheme 的 URL 不再等到巡检轮次才暴露成
    "整集群不可达"假红灯，当场回显中文错误。
    """
    page = admin_client.get(f"/projects/{mq_slug}/rocketmq/new")
    token = _extract_csrf(page.text)
    base = {
        "name": "坏输入集群", "dashboard_url": "", "namespace": "rocketmq",
        "csrf_token": token,
    }
    bad_endpoint = admin_client.post(
        f"/projects/{mq_slug}/rocketmq/clusters/new",
        data={**base, "ks_api_url": "http://ks.example:30880",
              "nodeport_endpoints": "10.178.8.113"},  # 缺端口
        follow_redirects=False,
    )
    assert bad_endpoint.status_code == 200
    assert "NodePort 端点必须是 host:port" in bad_endpoint.text

    bad_url = admin_client.post(
        f"/projects/{mq_slug}/rocketmq/clusters/new",
        data={**base, "ks_api_url": "ks.example:30880",  # 缺 scheme
              "nodeport_endpoints": ""},
        follow_redirects=False,
    )
    assert bad_url.status_code == 200
    assert "KubeSphere API 地址必须以 http://" in bad_url.text

    # 越界端口同样拦
    bad_port = admin_client.post(
        f"/projects/{mq_slug}/rocketmq/clusters/new",
        data={**base, "ks_api_url": "http://ks.example:30880",
              "nodeport_endpoints": "10.178.8.113:70000"},
        follow_redirects=False,
    )
    assert bad_port.status_code == 200
    assert "NodePort 端点必须是 host:port" in bad_port.text


def test_credential_label_counts_dashboard_only_as_set(admin_client, mq_slug):
    """只配 Dashboard 密码（token 留空）的集群不是「未设置」：任一密文非空即已设置。"""
    _create_cluster(admin_client, mq_slug, name="仅Dashboard集群")
    cluster_id = _first_cluster_id(admin_client, mq_slug)
    token = _extract_csrf(
        admin_client.get(f"/projects/{mq_slug}/rocketmq/{cluster_id}/edit").text
    )
    response = admin_client.post(
        f"/projects/{mq_slug}/rocketmq/clusters/{cluster_id}/credential",
        data={
            "dashboard_user": "ops",
            "ks_token": "",
            "dashboard_password": "dash-pass-1",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    listing = admin_client.get(f"/projects/{mq_slug}/rocketmq")
    assert "已设置" in listing.text
    assert "dash-pass-1" not in listing.text  # 明文绝不回显


def test_update_cluster_persists_via_http(admin_client, mq_slug):
    """HTTP 编辑保存必须可用：此前 update_cluster 缺必填键（broker_groups/pv_hosts
    表单不带、路由也没从现值带回）→ 每次保存都是 TypeError 500——无 update 测试，
    漏到审计流程走查才炸出来。"""
    _create_cluster(admin_client, mq_slug, name="待编辑集群")
    cluster_id = _first_cluster_id(admin_client, mq_slug)
    token = _extract_csrf(
        admin_client.get(f"/projects/{mq_slug}/rocketmq/{cluster_id}/edit").text
    )
    response = admin_client.post(
        f"/projects/{mq_slug}/rocketmq/clusters/{cluster_id}/update",
        data={
            "name": "已编辑集群",
            "ks_api_url": "http://ks.example:30880",
            "dashboard_url": "http://ks.example:31028",
            "nodeport_endpoints": "10.178.8.113:31028",
            "namespace": "rocketmq",
            "pv_paths_text": "dfr-08|/home/cdf-sa/rocketmq/local-pv-1|dir",
            "expected_broker_groups": "3",
            "core_topics": "order-topic",
            "core_consumer_groups": "order-group",
            "r20_business_impact": "on",
            "enabled": "on",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text

    page = admin_client.get(f"/projects/{mq_slug}/rocketmq")
    assert "已编辑集群" in page.text
    conn = db.connect(paths.db_file())
    cluster = rocketmq_dao.get_cluster(all_scope(), conn, mq_slug, cluster_id)
    conn.close()
    # 表单不编辑的字段（拓扑基线 / PV 宿主机）从现值原样保留
    assert cluster.broker_groups == "{}"
    assert cluster.pv_hosts == "[]"
    assert cluster.pv_path_rows()[0]["host"] == "dfr-08"
    assert cluster.r20_business_impact is True


def test_toggle_and_delete(admin_client, mq_slug):
    _create_cluster(admin_client, mq_slug, name="启停集群")
    cluster_id = _first_cluster_id(admin_client, mq_slug)
    token = _extract_csrf(admin_client.get(f"/projects/{mq_slug}/rocketmq").text)

    response = admin_client.post(
        f"/projects/{mq_slug}/rocketmq/clusters/{cluster_id}/toggle",
        data={"csrf_token": token}, follow_redirects=False,
    )
    assert response.status_code == 303
    page = admin_client.get(f"/projects/{mq_slug}/rocketmq")
    assert "停用" in page.text

    response = admin_client.post(
        f"/projects/{mq_slug}/rocketmq/clusters/{cluster_id}/delete",
        data={"csrf_token": token}, follow_redirects=False,
    )
    assert response.status_code == 303
    assert "启停集群" not in admin_client.get(f"/projects/{mq_slug}/rocketmq").text


def test_api_clusters_json(admin_client, mq_slug):
    _create_cluster(admin_client, mq_slug, name="API集群")
    data = admin_client.get(f"/projects/{mq_slug}/rocketmq/api/clusters").json()
    assert data["clusters"][0]["name"] == "API集群"
    assert data["clusters"][0]["enabled"] is True


def test_write_requires_csrf(admin_client, mq_slug):
    """缺 csrf_token 的写请求直接 400（check_csrf 硬校验）。"""
    response = admin_client.post(
        f"/projects/{mq_slug}/rocketmq/clusters/new",
        data={"name": "无token", "ks_api_url": "http://x", "csrf_token": ""},
        follow_redirects=False,
    )
    assert response.status_code == 400


def test_viewer_without_edit_cannot_create(server_client, login, server_user,
                                           server_admin, server_app, mq_slug):
    """无 EDIT_PROJECT 能力的用户：列表页只读、编辑入口 404（无存在性 oracle）。"""
    _, admin_password = server_admin
    assert login("root", admin_password).status_code in (200, 303)
    conn = db.connect(paths.db_file())
    # membership.user_id 外键指向 user.id（UUID），不是 username
    grants.grant(conn, user_id=server_user[0].id, project_id=mq_slug, role_code="viewer")
    conn.close()

    _, alice_password = server_user
    assert login("alice", alice_password).status_code in (200, 303)
    page = server_client.get(f"/projects/{mq_slug}/rocketmq")
    assert page.status_code == 200
    assert "新增集群" not in page.text  # 无编辑能力时按钮隐藏

    # `deps.require_project(EDIT_PROJECT)` 在"项目存在吗"之前拦掉无权限者，
    # 编辑入口与「局外人 / 不存在项目」逐字节一致地返回 404，不是 403
    # （隔离测试第 3 条：不给存在性 oracle）。
    page = server_client.get(f"/projects/{mq_slug}/rocketmq/new")
    assert page.status_code == 404
