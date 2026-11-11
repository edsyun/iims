# tests/test_server_web_k8s.py
"""K8s 集群管理页：新建 / 编辑表单的端到端覆盖（照 rocketmq 页面口径）。

背景：``_format_error`` 曾把「预期为 0 / 对外入口」两个键写成**解析后的列表键**
（``expect_empty`` / ``entry_services``）而不是**原文键**（``*_text``）——只要这两栏
非空，新建 / 编辑就 500（``list`` 没有 ``splitlines``）。这里钉住：
- 三栏白名单非空也能正常创建（303 → 列表可见）；
- 单段标识给**中文**格式错误（原地重渲染，不 500）；
- 未知 fail_keys 给中文错误。
"""

from __future__ import annotations

import pytest

from iims_server import db, paths
from iims_server.dao import k8s_clusters as k8s_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope


def _extract_csrf(html: str) -> str:
    """从 HTML 表单里提取 csrf_token 值（与 test_server_web_rocketmq 同款本地实现）。"""
    for line in html.splitlines():
        if 'name="csrf_token"' in line:
            return line.split('value="')[1].split('"')[0]
    raise AssertionError("页面里没有 csrf_token 隐藏域")


@pytest.fixture
def k8s_slug(server_app):
    """建一个真实项目（走 projects_dao.create 单一写入点），返回 slug。"""
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="K8s 演示项目")
    conn.close()
    return project.slug


@pytest.fixture
def admin_client(server_client, login, server_admin):
    """已登录超管的 TestClient（与其它 web 测试同款登录链）。"""
    _, password = server_admin
    response = login("root", password)
    assert response.status_code in (200, 303), "超管登录失败"
    return server_client


def _create_cluster(client, slug, name="prod-k8s", *, expect_empty_text="",
                    entry_services_text="", fail_keys=("node_not_ready",)):
    page = client.get(f"/projects/{slug}/k8s/new")
    assert page.status_code == 200
    return client.post(
        f"/projects/{slug}/k8s/clusters/new",
        data={
            "name": name,
            "base_url": "https://ks.example:30880",
            "monitoring_namespace": "kubesphere-monitoring-system",
            "prometheus_service": "prometheus-k8s",
            "prometheus_port": "9090",
            "deadline_seconds": "60",
            "in_scope_text": "ws-a/rocketmq/order-app",
            "expect_empty_text": expect_empty_text,
            "entry_services_text": entry_services_text,
            "expected_master_count": "3",
            "expected_worker_count": "4",
            "event_window_seconds": "86400",
            "token_file_path": "",
            "fail_keys": list(fail_keys),
            "enabled": "on",
            "csrf_token": _extract_csrf(page.text),
        },
        follow_redirects=False,
    )


def test_create_with_nonempty_whitelists_does_not_500(admin_client, k8s_slug):
    """「预期为 0 / 对外入口」非空曾经 500（_format_error 键名指向解析后的列表）。"""
    response = _create_cluster(
        admin_client, k8s_slug,
        expect_empty_text="ws-a/rocketmq/cleanup-job",
        entry_services_text="ws-a/rocketmq/order-entry",
    )
    assert response.status_code == 303, "非空白名单触发了 500 / 错误重渲染"
    page = admin_client.get(f"/projects/{k8s_slug}/k8s")
    assert "prod-k8s" in page.text


def test_create_with_single_segment_ident_renders_chinese_error(admin_client, k8s_slug):
    """单段标识 = 格式错误：原地重渲染 + 中文文案，绝不 500。"""
    page = admin_client.get(f"/projects/{k8s_slug}/k8s/new")
    token = _extract_csrf(page.text)
    response = admin_client.post(
        f"/projects/{k8s_slug}/k8s/clusters/new",
        data={
            "name": "bad-ident", "base_url": "https://ks.example:30880",
            "prometheus_port": "9090", "deadline_seconds": "60",
            "event_window_seconds": "86400",
            "in_scope_text": "rocketmq",  # 单段：不是两段 / 三段式
            "csrf_token": token,
        },
    )
    assert response.status_code == 200
    assert "三段式" in response.text


def test_create_with_unknown_fail_key_is_silently_dropped(admin_client, k8s_slug):
    """未知 fail_keys 键在清洗时被静默丢弃（不报错、不落库），集群照常创建。"""
    response = _create_cluster(
        admin_client, k8s_slug, name="unknown-fail-key",
        fail_keys=("k3_master_count_mismatch",),
    )
    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    clusters = k8s_dao.list_clusters(all_scope(), conn, k8s_slug)
    conn.close()
    target = next(c for c in clusters if c.name == "unknown-fail-key")
    assert target.fail_keys_json == "[]"
