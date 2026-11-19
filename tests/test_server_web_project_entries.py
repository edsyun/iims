# tests/test_server_web_project_entries.py
"""项目详情页「能力入口条」的可达性守卫。

症状（2026-11-11 用户报告）：MQ 与 K8s 巡检的页面和路由都在，但项目详情页里**没有入口**
——页面成了只有手敲 URL 才能到的孤岛。这类问题单靠"页面本身有测试"抓不到，所以要钉两件事：

1. **入口齐全**：`project_detail.html` 顶部那条 `page-context` 里，每一类巡检能力都有一个链接；
2. **入口可用**：条里出现的每个链接 GET 过去都必须是 200（不是 404 / 不是权限墙）——
   链到一个不存在的路由与"没有入口"对用户是同一个故障。

新增能力页时把路径加进 `_CAPABILITY_PATHS`，否则这条守卫会红——这正是它存在的意义。
"""

from __future__ import annotations

import re

import pytest

from iims_server import db, paths
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope

#: 项目详情页必须给出入口的能力子页面（相对项目路径的尾段）。
_CAPABILITY_PATHS = (
    "targets",      # 应用巡检
    "instances",    # 数据库巡检
    "table-stats",  # 表空间一览（2026-11-19，第 16 个入口：最近一轮巡检的表级明细）
    "logs",         # 日志监控（2026-11-13 新增，第 11 个入口）
    "ngx",          # 入口看板（2026-11-14 新增，第 12 个入口：OpenResty 访问日志统计）
    "api-stats",    # 接口调用分析（2026-11-17 迁移 0032，第 14 个入口：夜间跑批聚合排名）
    "sync-check",   # 数据对账（2026-11-18 迁移 0033，第 15 个入口：MySQL→TDSQL-C 同步链路对账）
    "monitoring",   # 主机巡检
    "flink",        # 数据同步（Flink CDC）
    "rocketmq",     # 消息队列（RocketMQ）
    "k8s",          # K8s 集群
    "cmdb",         # 资产台账（CMDB）
    "alerts",       # 告警管理
    "todos",        # 运维待办（2026-11-13 迁移 0029，第 13 个入口）
    "trend",        # 趋势分析
    "reports",      # 历史报告
)

# 2026-11-12 起入口条从项目详情页的 page-context 迁到常驻二级导航
# `_project_nav_macro.html`（每个项目子页面都渲染 <nav class="project-nav">，
# 权威入口数不变——2026-11-13 日志监控接入后为 11 个，运维待办并入后 12 个，
# 2026-11-14 入口看板接入后 13 个，2026-11-17 接口调用分析接入后 14 个，
# 2026-11-18 数据对账接入后 15 个，2026-11-19 表空间一览接入后 16 个）。
# 守卫语义不降级：仍钉「渲染产物里全部路径每个有 tab、tab 里每个 href 可达」，
# 只是块锚点换成 project-nav。
_NAV_BLOCK_RE = re.compile(
    r'<nav class="project-nav"[^>]*>(?P<body>.*?)</nav>', re.S
)
_HREF_RE = re.compile(r'href="(?P<href>[^"]+)"')


@pytest.fixture
def project_slug(server_app):
    """一个真实项目（走 ``projects_dao.create`` 单一写入点）。"""
    conn = db.connect(paths.db_file())
    try:
        return projects_dao.create(all_scope(), conn, name="入口守卫项目").slug
    finally:
        conn.close()


@pytest.fixture
def admin_client(server_client, login, server_admin):
    """已登录超管的 TestClient（与其它 web 测试同款登录链）。"""
    _, password = server_admin
    assert login("root", password).status_code in (200, 303), "超管登录失败"
    return server_client


def _entry_hrefs(html: str, prefix: str) -> list[str]:
    """取 `project-nav` 二级导航里的链接，并过滤成"本项目下的子页面"。"""
    match = _NAV_BLOCK_RE.search(html)
    assert match, "页面没有 project-nav 二级导航入口条"
    return [
        href[len(prefix):]
        for href in _HREF_RE.findall(match.group("body"))
        if href.startswith(prefix + "/")
    ]


def test_every_capability_has_an_entry_link(admin_client, project_slug):
    page = admin_client.get(f"/projects/{project_slug}")
    assert page.status_code == 200
    tails = _entry_hrefs(page.text, f"/projects/{project_slug}")
    for name in _CAPABILITY_PATHS:
        assert any(tail.rstrip("/") == f"/{name}" for tail in tails), (
            f"项目详情页缺少「{name}」入口链接（页面存在但用户走不到）"
        )


def test_every_entry_link_resolves(admin_client, project_slug):
    """入口条里每个链接都要真的能打开——链到 404 与没有入口是同一种故障。"""
    page = admin_client.get(f"/projects/{project_slug}")
    assert page.status_code == 200
    tails = _entry_hrefs(page.text, f"/projects/{project_slug}")
    assert tails, "入口条里一个项目子页面链接都没有"
    for tail in tails:
        response = admin_client.get(f"/projects/{project_slug}{tail}")
        assert response.status_code == 200, (
            f"入口链接 /projects/{project_slug}{tail} 打不开：{response.status_code}"
        )
