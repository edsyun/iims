# tests/test_server_notify_scenes.py
"""项目级消息推送开关（迁移 0048，2026-12-08）。

需求：巡检异常 / 运维待办 / 数据对账三个场景各自可关，关掉后**不推送**，
但**不影响生成**（报告、待办行照常落库）。

覆盖五层：
1. 模型解析（`models._parse_notify_scenes`）：默认全开、坏数据放行、空列表是合法值；
2. DAO（`projects.create` / `update_metadata`）：闭集校验、允许全关、None 不改；
3. 判定层（`notify_policy.scene_enabled`）：fail-open（查不到项目 / 坏 JSON 都放行）；
4. 三条链路：开关关闭时 `notify.run_completed` / `ops_todo_notify` / `sync_check`
   都不发消息；
5. 页面与路由：详情页渲染三个复选框，提交后落库。

全部离线：不发任何真实 webhook / SMTP 请求。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, models, notify_policy, ops_todo_notify, paths, sync_check  # noqa: E402
from iims_server.core.models import InspectionReport, Target, TargetCheck  # noqa: E402
from iims_server.dao import inspection_runs as runs_dao  # noqa: E402
from iims_server.dao import ops_todo as todos_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402


def _set_scenes(conn, slug: str, scenes: list[str]) -> None:
    """直接改库（隔离路由层，专测判定与链路）。"""
    conn.execute(
        "UPDATE project SET notify_scenes_json=? WHERE slug=?", (json.dumps(scenes), slug)
    )
    conn.commit()


@pytest.fixture
def chain_world(server_conn):
    """链路层夹具：项目 + 触发者。

    `inspection_run.triggered_by` 外键指向 `user(username)`，造轮次前必须有这个用户，
    否则 INSERT 直接撞 `FOREIGN KEY constraint failed`（与 test_server_notify 同款）。
    """
    from iims_server.core import auth as core_auth

    project = projects_dao.create(all_scope(), server_conn, name="推送链路项目")
    user = users_dao.create(
        server_conn, username="scene-tester",
        password_record=core_auth.make_password_record("Secret123456"),
        is_superadmin=True,
    )
    return server_conn, project, user


def _read_scenes(conn, slug: str) -> list[str]:
    row = conn.execute(
        "SELECT notify_scenes_json FROM project WHERE slug=?", (slug,)
    ).fetchone()
    return json.loads(row["notify_scenes_json"])


# ---------- 1. 模型解析 -------------------------------------------------------------


class TestParseNotifyScenes:
    def test_missing_or_empty_falls_back_to_all_on(self):
        """列缺失 / 空串 ⇒ 全开（升级前的行为不变）。"""
        assert models._parse_notify_scenes(None) == list(models.NOTIFY_SCENES)
        assert models._parse_notify_scenes("") == list(models.NOTIFY_SCENES)

    def test_broken_json_falls_back_to_all_on(self):
        """坏 JSON 一律放行——不能让一个坏字段把告警永久静默。"""
        assert models._parse_notify_scenes("{not json") == list(models.NOTIFY_SCENES)
        assert models._parse_notify_scenes('"run_failure"') == list(models.NOTIFY_SCENES)

    def test_empty_list_is_valid_value(self):
        """空列表 = 三个场景全关，是**合法**配置，不能被当成坏数据回落全开。"""
        assert models._parse_notify_scenes("[]") == []

    def test_subset_is_preserved(self):
        assert models._parse_notify_scenes('["ops_todo"]') == ["ops_todo"]


# ---------- 2. DAO ----------------------------------------------------------------


class TestDaoNotifyScenes:
    def test_create_defaults_to_all_on(self, server_project):
        assert server_project.notify_scenes == list(models.NOTIFY_SCENES)

    def test_update_to_empty_list_disables_all(self, server_conn, server_project):
        """全关是合法值；`if notify_scenes` 判空会把它误当成"不改"，这里钉住。"""
        updated = projects_dao.update_metadata(
            all_scope(), server_conn, server_project.slug, notify_scenes=[]
        )
        assert updated.notify_scenes == []
        assert _read_scenes(server_conn, server_project.slug) == []

    def test_update_none_keeps_existing(self, server_conn, server_project):
        projects_dao.update_metadata(
            all_scope(), server_conn, server_project.slug, notify_scenes=["sync_check"]
        )
        renamed = projects_dao.update_metadata(
            all_scope(), server_conn, server_project.slug, name="改个名"
        )
        assert renamed.notify_scenes == ["sync_check"]

    def test_unknown_scene_is_rejected(self, server_conn, server_project):
        with pytest.raises(ValueError, match="未知的推送场景"):
            projects_dao.update_metadata(
                all_scope(), server_conn, server_project.slug, notify_scenes=["bogus"]
            )

    def test_update_does_not_touch_enabled_modules(self, server_conn, server_project):
        """两个可选块各自独立：只改推送场景不应动导航入口。"""
        before = list(server_project.enabled_modules)
        projects_dao.update_metadata(
            all_scope(), server_conn, server_project.slug, notify_scenes=["ops_todo"]
        )
        row = server_conn.execute(
            "SELECT enabled_modules_json FROM project WHERE slug=?", (server_project.slug,)
        ).fetchone()
        assert json.loads(row["enabled_modules_json"]) == before


# ---------- 3. 判定层 --------------------------------------------------------------


class TestSceneEnabled:
    def test_default_allows_everything(self, server_conn, server_project):
        for scene in models.NOTIFY_SCENES:
            assert notify_policy.scene_enabled(server_project.slug, scene, conn=server_conn)

    def test_closed_scene_is_denied(self, server_conn, server_project):
        _set_scenes(server_conn, server_project.slug, ["ops_todo"])
        assert not notify_policy.scene_enabled(
            server_project.slug, "run_failure", conn=server_conn
        )
        assert notify_policy.scene_enabled(
            server_project.slug, "ops_todo", conn=server_conn
        )

    def test_unknown_project_fails_open(self, server_conn):
        """项目还没落库（导入中间态）⇒ 放行，与"没有配置 = 全开"一致。"""
        assert notify_policy.scene_enabled("no-such-slug", "run_failure", conn=server_conn)

    def test_broken_json_fails_open(self, server_conn, server_project):
        server_conn.execute(
            "UPDATE project SET notify_scenes_json=? WHERE slug=?",
            ("{broken", server_project.slug),
        )
        server_conn.commit()
        assert notify_policy.scene_enabled(
            server_project.slug, "run_failure", conn=server_conn
        )

    def test_unknown_scene_key_fails_open(self, server_conn, server_project):
        """拼错 key 是编程错误：记 warning 但放行，不静默吞消息。"""
        assert notify_policy.scene_enabled(
            server_project.slug, "not_a_scene", conn=server_conn
        )


# ---------- 4. 三条链路 ------------------------------------------------------------


def _fail_report(name: str = "门户", reason: str = "超时") -> InspectionReport:
    now = datetime.now(timezone.utc)
    return InspectionReport(
        started_at=now, finished_at=now,
        checks=[TargetCheck(
            target=Target(name=name, url=f"https://{name}.example.com"),
            verdict="fail", messages=[reason],
        )],
    )


class TestOpsTodoChain:
    def test_closed_switch_skips_sending_but_keeps_rows(self, chain_world):
        """关掉「运维待办」⇒ 不发消息，但待办行已经在库里（生成与推送解耦）。"""
        conn, project, _ = chain_world
        run_id = runs_dao.create(project.slug, "http", "scene-tester", conn=conn)
        _, created = todos_dao.sync_from_run(
            all_scope(), conn, project.slug, run_id, http_checks=_fail_report(),
        )
        assert created, "前置：应当生成待办行"
        _set_scenes(conn, project.slug, [])

        sent: list[str] = []
        cards: list[dict] = []
        result = ops_todo_notify.notify_new_todos(
            conn, project.slug, "演示项目", created, run_id=run_id,
            base_url="https://iims.example",
            send_feishu=lambda url, text: sent.append(text),
            send_feishu_card=lambda url, card: cards.append(card),
        )
        assert result["sent"] is False
        assert sent == [] and cards == []
        assert "运维待办" in result["reason"]
        rows, total = todos_dao.list_todos(all_scope(), conn, project.slug)
        # notified_at 列默认是空串而非 NULL，两种都算"未通知"
        assert total == 1 and not rows[0]["notified_at"]


class TestRunFailureChain:
    def test_closed_switch_skips_notification(self, chain_world, monkeypatch):
        """关掉「巡检异常」⇒ `run_completed` 直接返回，连 webhook 都不读。"""
        from iims_server import notify

        conn, project, _ = chain_world
        run_id = runs_dao.create(project.slug, "http", "scene-tester", conn=conn)
        conn.execute(
            "UPDATE inspection_run SET status='fail', finished_at=?, report_path=NULL WHERE id=?",
            ("2026-12-08T10:00:00+08:00", run_id),
        )
        conn.commit()
        _set_scenes(conn, project.slug, [])

        touched: list[str] = []
        monkeypatch.setattr(
            notify, "_webhook_for",
            lambda slug, conn: (touched.append(slug) or ("https://open.feishu.cn/hook/x", "")),
        )
        outcome = notify.run_completed(run_id, conn=conn)
        assert outcome.sent is False
        assert "关闭" in outcome.reason
        assert touched == [], "开关关闭时不应读取 webhook（更不该发送）"


class TestSyncCheckChain:
    def test_closed_switch_skips_notification(self, server_conn, server_project):
        """关掉「数据对账」⇒ 不调用发送器，结论仍由调用方落库。"""
        _set_scenes(server_conn, server_project.slug, ["run_failure"])
        calls: list[dict] = []
        sync_check._notify_differences(
            server_conn,
            server_project.slug,
            "演示项目",
            [{"pair": "a→b", "status": "fail", "table_fail": 1,
              "table_warn": 0, "table_total": 10}],
            day=20261208,
            now=None,
            notify=lambda *a, **kw: calls.append(kw),
        )
        assert calls == []


# ---------- 5. 页面与路由 ----------------------------------------------------------


@pytest.fixture
def scene_world(server_app, server_admin):
    """一个项目 + 超管登录（页面/路由层用；与 test_project_nav_module_toggle 同款）。"""
    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.create(all_scope(), conn, name="推送开关测试项目")
    finally:
        conn.close()
    return {
        "slug": project.slug,
        "admin_user": server_admin[0],
        "admin_password": server_admin[1],
    }


def _login_as(client, username: str, password: str) -> None:
    token = extract_csrf(client.get("/login").text)
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


class TestPageAndRoute:
    def test_page_renders_three_checkboxes(self, server_client, scene_world):
        _login_as(server_client, scene_world["admin_user"].username,
                  scene_world["admin_password"])
        page = server_client.get(f"/projects/{scene_world['slug']}")
        assert page.status_code == 200
        html = page.text
        for scene in models.NOTIFY_SCENES:
            field = f'name="notify_{scene}"'
            assert field in html, f"详情页缺少推送场景复选框：{field}"
        assert 'name="notify_present"' in html, "缺少哨兵字段（全关与老客户端无法区分）"

    def test_submit_all_off_persists(self, server_client, scene_world):
        _login_as(server_client, scene_world["admin_user"].username,
                  scene_world["admin_password"])
        slug = scene_world["slug"]
        token = extract_csrf(server_client.get(f"/projects/{slug}").text)

        # 三个场景都不勾（只带哨兵）⇒ 全关
        response = server_client.post(
            f"/projects/{slug}",
            data={
                "csrf_token": token,
                "name": "推送开关测试项目",
                "customer": "",
                "note": "",
                "enabled": "1",
                "notify_present": "1",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        conn = db.connect(paths.db_file())
        try:
            assert _read_scenes(conn, slug) == []
        finally:
            conn.close()
        # 页面回显：三个复选框都不带 checked
        page = server_client.get(f"/projects/{slug}")
        for scene in models.NOTIFY_SCENES:
            assert f'name="notify_{scene}" value="1" checked' not in page.text, (
                f"{scene} 应已取消勾选"
            )

    def test_old_client_without_sentinel_keeps_scenes(self, server_client, scene_world):
        """不带哨兵的老式 POST（只改名）不得改动推送配置。"""
        _login_as(server_client, scene_world["admin_user"].username,
                  scene_world["admin_password"])
        slug = scene_world["slug"]
        token = extract_csrf(server_client.get(f"/projects/{slug}").text)
        response = server_client.post(
            f"/projects/{slug}",
            data={
                "csrf_token": token,
                "name": "只改名",
                "customer": "",
                "note": "",
                "enabled": "1",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        conn = db.connect(paths.db_file())
        try:
            assert _read_scenes(conn, slug) == list(models.NOTIFY_SCENES)
        finally:
            conn.close()
