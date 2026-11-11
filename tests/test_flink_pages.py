# tests/test_flink_pages.py
"""Flink CDC 链路页面：项目页导航 / 列表页详情入口 / 单链路详情页 / 指标趋势页。

全部离线（AGENTS.md §2 第 2 条）：TestClient 打本地 FastAPI + 临时 SQLite，
不连真实 Flink 集群、不发真实网络请求。数据全部由 DAO 直接写进临时库。

**两条车道分开验**：`flink_check` 的判级/处置与 `flink_metrics` 的裸数值都出现在
详情页，但页面不许把裸值自己判级；趋势页的数据源是 `metric_timeseries`。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths  # noqa: E402
from iims_server.dao import flink_links as flink_dao  # noqa: E402
from iims_server.dao import metric_timeseries as ts_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from iims_server.flink_verdict import FlinkCheck  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

#: `server_admin` 夹具创建的超管（root 有全部项目能力）。
ADMIN = "root"
ADMIN_PASSWORD = "RootSecret123"


def _conn():
    """按调用时的环境变量现值开连接（路径不许模块级固化，AGENTS.md §2 第 5 条）。"""
    return db.connect(paths.db_file())


def _login(client) -> None:
    token = extract_csrf(client.get("/login").text)
    response = client.post(
        "/login",
        data={
            "username": ADMIN, "password": ADMIN_PASSWORD,
            "csrf_token": token, "next": "/",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _project(name="Flink 演示项目"):
    conn = _conn()
    try:
        return projects_dao.create(all_scope(), conn, name=name)
    finally:
        conn.close()


def _link(slug, name="订单库→Doris"):
    conn = _conn()
    try:
        return flink_dao.create_link(
            all_scope(), conn, slug, name=name,
            rest_urls="http://10.178.8.132:8081",
            cluster="生产集群", job_name="orders-to-doris",
            zk_endpoints="10.178.8.125:2181",
            shared_storage="/mnt/pos-update/flink-shared",
        )
    finally:
        conn.close()


def _write_check(slug, link_id, *, run_id=1, verdict="fail") -> None:
    conn = _conn()
    try:
        flink_dao.insert_check(
            all_scope(), conn, slug, link_id, run_id=run_id,
            check=FlinkCheck(
                verdict=verdict, severity="critical",
                metrics={"消费延迟": "128 s", "Binlog 剩余余量": "1.2 天"},
                warnings=["延迟接近警戒线"],
                alerts=["共享存储水位偏高"],
                messages=["本轮采集完整"],
                actions=["检查 sink 写入失败"],
                fail_reasons=["作业已停止"] if verdict == "fail" else [],
            ),
        )
    finally:
        conn.close()


def _write_snapshot(slug, link_id) -> None:
    conn = _conn()
    try:
        flink_dao.insert_flink_metrics(
            all_scope(), conn, slug, link_id,
            {"lag_seconds": 12.5, "job_running": 1.0},
        )
    finally:
        conn.close()


def _write_series(slug, link_id) -> None:
    """两个采集点，折线图才有线段可画。"""
    conn = _conn()
    try:
        for days_ago in (2, 1):
            ts_dao.create_records(
                all_scope(), conn, slug,
                [
                    {"scope": "flink_link", "scope_id": link_id,
                     "metric_name": "lag_seconds", "metric_value": 10.0 + days_ago},
                    {"scope": "flink_link", "scope_id": link_id,
                     "metric_name": "checkpoint_failed_recent", "metric_value": float(days_ago)},
                ],
                collected_at=datetime.now().astimezone() - timedelta(days=days_ago),
            )
    finally:
        conn.close()


@pytest.fixture
def env(server_client, server_admin):
    """已登录超管 + 一个项目 + 一条链路，返回 (client, project, link)。"""
    _login(server_client)
    project = _project()
    return server_client, project, _link(project.slug)


# ---- 入口可达性 ---------------------------------------------------------------


def test_project_detail_has_flink_nav(env):
    """项目页二级导航必须有「数据同步」，否则用户只能手拼 URL。"""
    client, project, _ = env
    page = client.get(f"/projects/{project.slug}")
    assert page.status_code == 200
    assert f'/projects/{project.slug}/flink">数据同步' in page.text


def test_flink_list_links_to_detail(env):
    client, project, link = env
    page = client.get(f"/projects/{project.slug}/flink")
    assert page.status_code == 200
    assert f'/projects/{project.slug}/flink/{link.id}">详情' in page.text


def test_static_new_route_is_not_swallowed_by_detail(env):
    """`/flink/new` 必须命中新建表单，不能被详情路由当成 link_id（注册顺序护栏）。"""
    client, project, _ = env
    page = client.get(f"/projects/{project.slug}/flink/new")
    assert page.status_code == 200
    assert f"/projects/{project.slug}/flink/links/new" in page.text


def test_new_form_uses_grid_form_layout(env):
    """新增表单走全仓统一的 grid-form 布局（标签在上、整行字段），不再用无样式的 form-table。"""
    client, project, _ = env
    page = client.get(f"/projects/{project.slug}/flink/new")
    assert page.status_code == 200
    text = page.text
    assert 'class="form grid-form"' in text
    assert "form-table" not in text
    # 三段式分卡（基本信息/源库与目标/状态）合并为一张卡后字段仍齐全
    for name in ("name", "rest_urls", "cluster", "job_name", "zk_endpoints",
                 "source_kind", "target_kind", "schema_change_behavior",
                 "db_instance_id", "shared_storage", "enabled"):
        assert f'name="{name}"' in text


# ---- 单链路详情页 ------------------------------------------------------------


def test_detail_renders_check_and_metric_snapshot(env):
    client, project, link = env
    _write_check(project.slug, link.id)
    _write_snapshot(project.slug, link.id)

    page = client.get(f"/projects/{project.slug}/flink/{link.id}")
    assert page.status_code == 200
    text = page.text
    # 轮次结论（带判级 / 命中项 / 处置建议）
    assert "异常" in text
    assert "消费延迟" in text
    assert "作业已停止" in text
    assert "检查 sink 写入失败" in text
    assert "/runs/1" in text
    assert "历史巡检轮次" in text
    # 定时车道裸指标（中文标签来自唯一一份映射）
    assert "最近一次定时采集" in text
    assert "消费延迟（秒）" in text
    assert "12.5" in text
    # 配置与趋势入口
    assert "生产集群" in text
    assert "scope=flink_link" in text
    assert "查看指标趋势" in text


def test_detail_without_any_data_uses_empty_states(env):
    client, project, link = env
    page = client.get(f"/projects/{project.slug}/flink/{link.id}")
    assert page.status_code == 200
    assert "还没有巡检轮次结论" in page.text
    assert "暂无定时采集数据" in page.text
    assert "暂无历史轮次" in page.text


def test_detail_404_for_missing_and_foreign_link(env):
    """跨项目 / 不存在的链路一律 404，不泄露存在性。"""
    client, project, _ = env
    assert client.get(f"/projects/{project.slug}/flink/nope").status_code == 404

    other = _project("另一个项目")
    foreign = _link(other.slug, name="别的链路")
    assert client.get(f"/projects/{project.slug}/flink/{foreign.id}").status_code == 404


# ---- 趋势页扩展（scope=flink_link） ------------------------------------------


def test_trend_page_renders_flink_charts(env):
    client, project, link = env
    _write_series(project.slug, link.id)

    page = client.get(
        f"/projects/{project.slug}/trend?scope=flink_link&scope_id={link.id}"
    )
    assert page.status_code == 200
    text = page.text
    assert "Flink CDC 链路" in text
    assert "消费延迟（秒）" in text
    assert "<svg" in text
    # 主机百分比阈值带不许套到链路指标上
    assert "阈值带" not in text
    assert f'/projects/{project.slug}/flink">数据同步' in text


def test_trend_flink_unknown_metric_falls_back_to_defaults(env):
    """手改 URL 乱填指标：回默认三项，不能 500。"""
    client, project, link = env
    page = client.get(
        f"/projects/{project.slug}/trend"
        f"?scope=flink_link&scope_id={link.id}&metrics=not_a_metric"
    )
    assert page.status_code == 200
    assert "累计重启次数" in page.text
    assert "近 10 次 checkpoint 失败数" in page.text


def test_trend_flink_without_series_shows_empty_state(env):
    client, project, link = env
    page = client.get(
        f"/projects/{project.slug}/trend?scope=flink_link&scope_id={link.id}"
    )
    assert page.status_code == 200
    assert "所选时间窗口内没有采集到时序数据" in page.text


def test_credential_save_failure_renders_error_inline(env, monkeypatch):
    """保存凭据失败必须可见：原地重渲染编辑页并带 DAO 的可操作中文原因。

    此前失败走 303 重定向 ``?error=``，而编辑页从不读该参数——失败与成功在
    用户眼里一模一样（与 routes_rocketmq 同款缺陷，一起修的）。
    """
    from iims_server.dao.projects import SecretKeyUnavailableError

    client, project, link = env
    token = extract_csrf(
        client.get(f"/projects/{project.slug}/flink/{link.id}/edit").text
    )

    def _boom(*args, **kwargs):
        raise SecretKeyUnavailableError(
            "密钥不可读，无法加密链路凭据（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"
        )

    monkeypatch.setattr(flink_dao, "upsert_credential", _boom)
    response = client.post(
        f"/projects/{project.slug}/flink/links/{link.id}/credential",
        data={
            "auth_user": "",
            "auth_password": "flink-secret-pass",
            "clear_password": "",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "密钥不可读" in response.text
    assert "flink-secret-pass" not in response.text  # 失败回显同样不落明文


def test_format_error_blocks_bad_rest_url_and_zk_endpoint(env):
    """REST 地址 / ZK 端点的格式校验在表单层拦截（DAO 只拆分，路由层负责校验）。

    与 `routes_rocketmq._format_error` 同款：填错的地址不再等到巡检轮次才
    暴露成"链路不可达"假红灯，当场回显中文错误。
    """
    client, project, _ = env
    token = extract_csrf(client.get(f"/projects/{project.slug}/flink/new").text)
    base = {
        "csrf_token": token, "name": "坏输入链路",
        "cluster": "", "job_name": "", "shared_storage": "", "enabled": "on",
    }
    bad_url = client.post(
        f"/projects/{project.slug}/flink/links/new",
        data={**base, "rest_urls": "10.0.0.8:8081", "zk_endpoints": ""},
        follow_redirects=False,
    )
    assert bad_url.status_code == 200
    assert "REST 地址必须以 http://" in bad_url.text

    bad_zk = client.post(
        f"/projects/{project.slug}/flink/links/new",
        data={**base, "rest_urls": "http://10.0.0.8:8081",
              "zk_endpoints": "10.0.0.9"},  # 缺端口
        follow_redirects=False,
    )
    assert bad_zk.status_code == 200
    assert "ZK 端点必须是 host:port" in bad_zk.text
