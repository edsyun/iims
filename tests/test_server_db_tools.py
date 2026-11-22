# tests/test_server_db_tools.py
"""路由级用例：权限 / CSRF / 审计 / 路径穿越（全部离线，假连接注入）。

假连接通过 monkeypatch `iims_server.db_tools.snapshot.read_snapshot` 等函数注入——
路由只依赖那几个名字，所以这是"最外层的接缝"，比伪造 pymysql 连接更稳。
"""

from __future__ import annotations

import pytest

from iims_server.db_tools.models import Column, Snapshot, Table

pytestmark = pytest.mark.usefixtures("server_app")

#: `prepared` 夹具里实例口令的 **canary**。
#:
#: 初版用单字符 ``"p"``，于是 ``assert "p" != row["detail_json"]`` **恒真**——任何 JSON
#: 文本都含字母 p（"password"、"project_id" 到处是）。这里换成长且独特的假口令，
#: "口令不出现"才是一条有鉴别力的断言（与 `leaky` 夹具同一动机）。
_PREPARED_PASSWORD = "FAKE-db-tools-Pa55w0rd-9c1f7a3e5b2d4068"


def _snapshot(database="db1", *, comment="") -> Snapshot:
    return Snapshot(
        database=database, default_charset="utf8mb4", default_collation="utf8mb4_general_ci",
        tables=(Table(name="t_order", engine="InnoDB", collation="utf8mb4_general_ci",
                      comment=comment, auto_increment=None, partitioned=False,
                      columns=(Column(name="ID", column_type="bigint", nullable=False,
                                      default=None, extra="", comment="", charset=None,
                                      collation=None),),
                      indexes=(), fks=()),),
        notes=(),
    )


@pytest.fixture
def prepared(server_app, monkeypatch):
    """一个项目 + 两个 MySQL 实例 + 打桩的快照/库列表。返回 (client, slug, [实例 id, ...])。"""
    from fastapi.testclient import TestClient

    from iims_server.core import auth as core_auth
    from iims_server import db, paths
    from iims_server.dao import instances as instances_dao
    from iims_server.dao import memberships as memberships_dao
    from iims_server.dao import projects as projects_dao
    from iims_server.dao import users as users_dao
    from iims_server.dao.scope import all_scope
    from iims_server.db_tools import snapshot as snapshot_module

    app, master_key = server_app
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="演示项目")
    admin = users_dao.create(conn, username="root",
                             password_record=core_auth.make_password_record("RootSecret123"),
                             is_superadmin=True)
    memberships_dao.grant(conn, user_id=admin.id, project_id=project.slug,
                          role_code="project_admin")
    for name in ("生产库", "测试库"):
        instances_dao.create(
            all_scope(), conn, project.slug, name=name, kind="mysql", host="10.0.0.1",
            port=3306, username="u", password=_PREPARED_PASSWORD, database="",
            timeout_seconds=5.0, enabled=True, note="", master_key=master_key,
        )
    # 实例 id 要在关连接**之前**取出来（`conn.close()` 之后再查会抛 ProgrammingError）
    instance_ids = [item.id for item in
                    instances_dao.list_for_project(all_scope(), conn, project.slug)]
    conn.close()

    monkeypatch.setattr(snapshot_module, "list_databases", lambda *a, **k: ["db1", "db2"])
    monkeypatch.setattr(snapshot_module, "read_snapshot",
                        lambda instance, database, **k: _snapshot(database, comment=database))
    monkeypatch.setattr(snapshot_module, "read_create_table",
                        lambda *a, **k: "CREATE TABLE `t` (`ID` bigint);")

    client = TestClient(app)
    page = client.get("/login")
    from tests.conftest import extract_csrf
    token = extract_csrf(page.text)
    client.post("/login", data={"username": "root", "password": "RootSecret123",
                                "csrf_token": token, "next": "/"}, follow_redirects=False)

    return client, project.slug, instance_ids


def test_page_renders_and_project_detail_links_to_it(prepared):
    """入口存在：项目详情页有卡片链接，页面本身能开。"""
    client, slug, _ = prepared
    detail = client.get(f"/projects/{slug}")
    assert detail.status_code == 200
    assert f'href="/projects/{slug}/db-tools"' in detail.text

    response = client.get(f"/projects/{slug}/db-tools")
    assert response.status_code == 200
    assert "结构对比" in response.text


def test_compare_without_selection_prompts_in_chinese(prepared):
    """没选库不是错误：200 + 中文提示（不是 500，也不是 404）。"""
    client, slug, _ = prepared
    response = client.get(f"/projects/{slug}/db-tools/compare")
    assert response.status_code == 200
    assert "请先选好基准库与待改库" in response.text


def test_databases_endpoint_returns_names(prepared):
    client, slug, ids = prepared
    response = client.get(f"/projects/{slug}/db-tools/databases",
                          params={"instance": ids[0]})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "databases": ["db1", "db2"], "reason": ""}


def test_compare_renders_direction_and_ignored_section(prepared):
    client, slug, ids = prepared
    response = client.get(f"/projects/{slug}/db-tools/compare",
                          params={"source_instance": ids[0], "source_db": "db1",
                                  "target_instance": ids[1], "target_db": "db2"})
    assert response.status_code == 200
    assert "把" in response.text and "改成" in response.text
    assert "需人工处理" in response.text
    assert "保存到报告目录" in response.text


def test_compare_writes_audit_without_secrets(prepared, server_app):
    """对比写一条审计；`detail` 里绝不放口令/密文（AGENTS 的审计口径）。"""
    from iims_server import db, paths

    client, slug, ids = prepared
    response = client.get(f"/projects/{slug}/db-tools/compare",
                          params={"source_instance": ids[0], "source_db": "db1",
                                  "target_instance": ids[1], "target_db": "db2"})
    assert response.status_code == 200
    conn = db.connect(paths.db_file())
    row = conn.execute("SELECT project_id, detail_json FROM audit_log"
                       " WHERE action = 'compare_db_schema'").fetchone()
    ciphertext = conn.execute("SELECT password_enc FROM db_instance WHERE id = ?",
                              (ids[0],)).fetchone()["password_enc"]
    conn.close()
    assert row is not None
    # ⚠️ 计划原文是 `assert slug in row["detail_json"]`，但那与 spec §7.3 的 detail 键表冲突：
    # 那张表里**没有** slug（项目标识是 `audit_log.project_id` 这一列）。按实现（与 spec）钉在
    # 列上，detail 继续只放实例 id / 库名 / 开关 / 计数——少一个"值顺手混进 detail"的口子。
    assert row["project_id"] == slug
    # 口令 canary：**页面与审计明细两处都不许出现**。这里刻意用长且独特的假口令——初版的
    # `assert "p" != row["detail_json"]` 因为口令就是单字符 `"p"` 而恒真，等于没有断言
    # （评审 Important：判别性为零）。
    assert _PREPARED_PASSWORD not in response.text
    assert _PREPARED_PASSWORD not in row["detail_json"]
    assert "password" not in row["detail_json"]
    assert ciphertext not in row["detail_json"]  # 密文同样不进审计


def test_unknown_instance_is_not_found(prepared):
    client, slug, _ = prepared
    response = client.get(f"/projects/{slug}/db-tools/compare",
                          params={"source_instance": "nope", "source_db": "db1",
                                  "target_instance": "nope2", "target_db": "db2"})
    assert response.status_code == 404


# ---------- 库名必须对**权威清单**校验（Fix 1） ----------
#
# `source_db` / `target_db` 是用户可控字符串，后面会进 `snapshot.read_create_table` 的
# ``SHOW CREATE TABLE `{database}`.`{table}` `` **原始反引号插值**。只读保证就压在
# "库名必须出现在刚取到的可见库清单里"这一刀上。


def test_compare_rejects_db_absent_from_the_fetched_list(prepared, monkeypatch):
    """库名不在**刚取到的**可见库清单里 ⇒ 中文"重选库"错误页，且一次 `read_snapshot` 都不发。

    非空跑护栏是一条**调用计数器**：没有 Fix 1 时校验不存在、`read_snapshot` 会被调用，
    `calls == []` 立刻红（这正是改坏验证要证明的）。
    """
    from iims_server.db_tools import snapshot as snapshot_module

    client, slug, ids = prepared
    calls: list[tuple] = []
    monkeypatch.setattr(snapshot_module, "read_snapshot",
                        lambda *a, **k: calls.append(a) or _snapshot("db1"))

    response = client.get(f"/projects/{slug}/db-tools/compare",
                          params={"source_instance": ids[0], "source_db": "db1",
                                  "target_instance": ids[1], "target_db": "ghost_db"})

    assert response.status_code == 200
    assert "不存在" in response.text and "已改名" in response.text
    assert "请刷新库列表" in response.text and "重选" in response.text
    assert calls == [], "库名不在清单里却仍然发了 read_snapshot"
    # Fix 3e：库列表刚刚取成功，出错页必须保留两个下拉（否则用户还要再点一次刷新）。
    assert '<option value="db2"' in response.text


def test_lookup_error_from_snapshot_yields_repick_remedy(prepared, monkeypatch):
    """`read_snapshot` 抛中文 ``LookupError``（清单里还在、快照时已看不到）⇒ **重选库**补救。

    这条钉的是 `_connect_failure_reason` 新增的 `LookupError` /"看不到数据库"分支：
    它必须给出"刷新库列表后重选"，而不是落进最后那条通用网络文案
    （"无法访问数据库，请检查实例配置、账号权限与网络连通性"）。
    """
    from iims_server.db_tools import snapshot as snapshot_module

    client, slug, ids = prepared

    def _vanished(instance, database, **kwargs):
        raise LookupError(f"实例上看不到数据库：{database}")

    monkeypatch.setattr(snapshot_module, "read_snapshot", _vanished)

    response = client.get(f"/projects/{slug}/db-tools/compare",
                          params={"source_instance": ids[0], "source_db": "db1",
                                  "target_instance": ids[1], "target_db": "db2"})

    assert response.status_code == 200
    assert "结构对比失败" in response.text
    assert "请刷新库列表" in response.text and "重选" in response.text
    assert "无法访问数据库" not in response.text


def test_refresh_preserves_ignore_checkboxes(prepared):
    """「刷新库列表」是同一个 GET 表单 ⇒ 查询串里的三个开关要回显成勾选状态（Fix 3d）。"""
    client, slug, ids = prepared
    response = client.get(f"/projects/{slug}/db-tools",
                          params={"source_instance": ids[0], "target_instance": ids[1],
                                  "ignore_comments": "1", "ignore_charset": "1"})
    assert response.status_code == 200
    assert 'name="ignore_comments" value="1" checked' in response.text
    assert 'name="ignore_charset" value="1" checked' in response.text
    assert 'name="ignore_auto_increment" value="1" checked' not in response.text


# ---------- 错误文本收敛（spec §9.3 / §10）：中文、可操作、**不含凭据** ----------
#
# 计划没写这两条，但它们是本任务的硬要求：驱动异常原文形如
# `(2003, "Can't connect to MySQL server on '10.0.0.1'")`（认证失败还带用户名），
# 直接 `f"...：{exc}"` 就等于把内网拓扑与账号名印在页面上。下面用一个"凭据可检测"
# 的夹具把这条性质钉死。

#: 注入用的"驱动形状"原文：主机、账号、口令都在里面。真实 PyMySQL 的 2003 只带主机，
#: 1045 带用户名；这里三者都塞进**异常原文**，才能证明页面不是"恰好"没回显其中某个。
_LEAKY_HOST = "10.9.8.7"
_LEAKY_USER = "leaky_admin"
_LEAKY_PASSWORD = "SuperSecretPw123"
_DRIVER_ERROR = (
    f"(2003, \"Can't connect to MySQL server on '{_LEAKY_HOST}' "
    f"(user '{_LEAKY_USER}', password '{_LEAKY_PASSWORD}')\")"
)


@pytest.fixture
def leaky(server_app, monkeypatch):
    """一个项目 + 一个**凭据可检测**的 MySQL 实例 + 一调用就抛驱动原文的快照函数。

    为什么独立于 `prepared`：那里的用户名是 `u`、口令是 `p`——单字符断言"页面里没有"
    毫无鉴别力（任何文本都含 `u`/`p`）。这里换成不常见的 canary 才能真正钉住收敛。
    """
    from fastapi.testclient import TestClient

    from iims_server.core import auth as core_auth
    from iims_server import db, paths
    from iims_server.dao import instances as instances_dao
    from iims_server.dao import memberships as memberships_dao
    from iims_server.dao import projects as projects_dao
    from iims_server.dao import users as users_dao
    from iims_server.dao.scope import all_scope
    from iims_server.db_tools import snapshot as snapshot_module
    from tests.conftest import extract_csrf

    app, master_key = server_app
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="凭据项目")
    admin = users_dao.create(conn, username="root",
                             password_record=core_auth.make_password_record("RootSecret123"),
                             is_superadmin=True)
    memberships_dao.grant(conn, user_id=admin.id, project_id=project.slug,
                          role_code="project_admin")
    row = instances_dao.create(
        all_scope(), conn, project.slug, name="生产库", kind="mysql", host=_LEAKY_HOST,
        port=3306, username=_LEAKY_USER, password=_LEAKY_PASSWORD, database="",
        timeout_seconds=5.0, enabled=True, note="", master_key=master_key,
    )
    instance_id = row.id
    conn.close()

    def _boom(*args, **kwargs):
        raise RuntimeError(_DRIVER_ERROR)

    monkeypatch.setattr(snapshot_module, "list_databases", _boom)
    monkeypatch.setattr(snapshot_module, "read_snapshot", _boom)

    client = TestClient(app)
    token = extract_csrf(client.get("/login").text)
    client.post("/login", data={"username": "root", "password": "RootSecret123",
                                "csrf_token": token, "next": "/"}, follow_redirects=False)
    return client, project.slug, instance_id


def _assert_no_credentials(text: str) -> None:
    """响应里既不出现主机、用户名、口令，也不出现驱动原文（spec §9.3 / §10）。"""
    for leaked in (_LEAKY_HOST, _LEAKY_USER, _LEAKY_PASSWORD, "Can't connect", "(2003"):
        assert leaked not in text, f"失败原因里漏出了 {leaked!r}"


def test_databases_endpoint_translates_driver_error_without_leaking(leaky):
    """库下拉的 JSON：连库失败 ⇒ 200 + ok=False + 中文原因，且不含任何凭据/驱动原文。"""
    client, slug, instance_id = leaky
    response = client.get(f"/projects/{slug}/db-tools/databases",
                          params={"instance": instance_id})
    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False
    assert payload["databases"] == []
    assert "失败" in payload["reason"]
    _assert_no_credentials(response.text)


def test_compare_page_translates_list_error_without_leaking(leaky):
    """对比页：**列库**失败 ⇒ 200（不是 500）+ 中文原因页，页面里没有任何凭据/驱动原文。"""
    client, slug, instance_id = leaky
    response = client.get(f"/projects/{slug}/db-tools/compare",
                          params={"source_instance": instance_id, "source_db": "db1",
                                  "target_instance": instance_id, "target_db": "db2"})
    assert response.status_code == 200
    assert "失败" in response.text
    _assert_no_credentials(response.text)


def test_compare_page_translates_snapshot_error_without_leaking(leaky, monkeypatch):
    """对比页：**读快照**失败 ⇒ 200（不是 500）+ 中文原因页，同样不许漏凭据。

    与上一条的区别：这里让 `list_databases` 正常返回，失败只发生在 `read_snapshot` 上，
    所以走的是 `_run_compare` 那条 catch，而不是 `_load_databases` 那条。
    """
    from iims_server.db_tools import snapshot as snapshot_module

    monkeypatch.setattr(snapshot_module, "list_databases", lambda *a, **k: ["db1", "db2"])
    client, slug, instance_id = leaky
    response = client.get(f"/projects/{slug}/db-tools/compare",
                          params={"source_instance": instance_id, "source_db": "db1",
                                  "target_instance": instance_id, "target_db": "db2"})
    assert response.status_code == 200
    assert "结构对比失败" in response.text
    _assert_no_credentials(response.text)


# ---------- Task 14：落盘（POST）与脚本下载（GET） ----------


def _csrf(client, slug):
    from tests.conftest import extract_csrf
    return extract_csrf(client.get(f"/projects/{slug}/db-tools").text)


def test_save_script_writes_file_and_audit(prepared, server_app):
    """落盘：POST + CSRF + EDIT_PROJECT；文件出现在 reports/<slug>/ 且写一条审计。"""
    from iims_server import db, paths

    client, slug, ids = prepared
    response = client.post(
        f"/projects/{slug}/db-tools/scripts",
        data={"source_instance": ids[0], "source_db": "db1",
              "target_instance": ids[1], "target_db": "db2",
              "csrf_token": _csrf(client, slug)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    written = list((paths.reports_dir() / slug).glob("*.sql"))
    assert len(written) == 1
    assert written[0].read_text(encoding="utf-8").startswith("-- IIMS 数据库结构变更脚本")

    conn = db.connect(paths.db_file())
    row = conn.execute("SELECT detail_json FROM audit_log"
                       " WHERE action = 'save_db_schema_script'").fetchone()
    conn.close()
    assert row is not None and written[0].name in row["detail_json"]


def test_save_script_requires_csrf(prepared):
    client, slug, ids = prepared
    response = client.post(
        f"/projects/{slug}/db-tools/scripts",
        data={"source_instance": ids[0], "source_db": "db1",
              "target_instance": ids[1], "target_db": "db2", "csrf_token": "wrong"},
        follow_redirects=False,
    )
    assert response.status_code == 400


def test_save_script_reports_disk_failure_in_chinese(prepared, monkeypatch):
    """落盘失败（磁盘满 / 权限）⇒ 中文原因页而不是 500（spec §10）。

    计划没写这条，但 `artifacts.write_script` 的 OSError 若直接冒出去就是一个英文 500；
    "不留半个文件"由 `write_script` 的 temp+replace 保证，本用例只管**文案**。
    """
    from iims_server.db_tools import artifacts

    client, slug, ids = prepared

    def _boom(*args, **kwargs):
        raise OSError("No space left on device")

    monkeypatch.setattr(artifacts, "write_script", _boom)
    response = client.post(
        f"/projects/{slug}/db-tools/scripts",
        data={"source_instance": ids[0], "source_db": "db1",
              "target_instance": ids[1], "target_db": "db2",
              "csrf_token": _csrf(client, slug)},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "保存失败" in response.text
    assert "No space left" not in response.text


def test_download_saved_script(prepared, server_app):
    """下载：媒体类型 `application/sql`、附件、审计 `download_db_schema_script`。"""
    from iims_server import db, paths
    from iims_server.db_tools import artifacts

    client, slug, ids = prepared
    artifacts.write_script(slug, "演示项目_变更脚本_a_to_b_2026-09-20_153005.sql", "select 1;\n")

    response = client.get(
        f"/projects/{slug}/db-tools/scripts/演示项目_变更脚本_a_to_b_2026-09-20_153005.sql")
    assert response.status_code == 200
    assert response.text == "select 1;\n"
    assert response.headers["content-type"].startswith("application/sql")
    assert "attachment" in response.headers["content-disposition"]
    assert "filename*=UTF-8''" in response.headers["content-disposition"]

    conn = db.connect(paths.db_file())
    row = conn.execute("SELECT detail_json FROM audit_log"
                       " WHERE action = 'download_db_schema_script'").fetchone()
    conn.close()
    assert row is not None


def test_download_rejects_path_escape(prepared):
    """路径穿越必须 404（复用 `paths.contained_report_file`，不另写校验）。

    ⚠️ 本条的 ``..%2F..%2Fetc%2Fpasswd`` **到不了处理器**：``/`` 会截断路径参数，路由根本
    不匹配（那是路由层 404）。它是"URL 形状"这一层的回归，**不能**用来证明下面的分隔符守卫。
    真正到处理器的那条在 :func:`test_download_rejects_separator_names`。
    """
    client, slug, _ = prepared
    for name in ("..%2F..%2Fetc%2Fpasswd", "nope.sql"):
        assert client.get(f"/projects/{slug}/db-tools/scripts/{name}").status_code == 404


def test_download_rejects_separator_names(prepared):
    """**反向证明**的名字：`\\` 与 NUL 必须 404，且不泄露任何文件内容。

    为什么 `\\` 才是承重的用例：``%5C`` 不是 ``/``，路由会把原样的 ``\\`` 交给处理器；
    而 `contained_report_file` 是**报告根**作用域（不是 slug 作用域），在 Windows 主机上
    ``reports/A/..\\B\\script.sql`` 会解析成**另一个项目**的脚本。POSIX 上 ``\\`` 只是普通
    字符，所以下面真的在本项目目录里写了一个带 ``\\`` 的文件——守卫若被删掉，路由会把它
    当合法脚本发出来（``leaked`` 会现身），这条立刻红。

    NUL 那半条在 POSIX 上由 `contained_report_file` 也会挡（返回 None），但它必须**是 404
    而不是 500**；显式守卫让这条性质不依赖下游实现。
    """
    from iims_server import paths

    client, slug, _ = prepared
    directory = paths.reports_dir() / slug
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "a\\b.sql").write_text("select 'leaked';\n", encoding="utf-8")

    for name in ("a%5Cb.sql", "..%5Cb%5Cscript.sql", "a%00.sql"):
        response = client.get(f"/projects/{slug}/db-tools/scripts/{name}")
        assert response.status_code == 404, name
        assert "leaked" not in response.text, name


def test_download_strips_quotes_and_newlines_from_content_disposition(prepared):
    """`Content-Disposition` 里的裸 ``filename=`` 不许带引号 / CR / LF（Fix 3b，防御纵深）。

    文件名来自报告目录，正常不含这些字符，所以这里**手工造一个**：清洗若不存在，
    ``filename="ab.sql"`` 这段断言就匹配不上（更糟的是 ``\\n`` 会拆出第二个响应头）。
    """
    from iims_server import paths

    client, slug, _ = prepared
    directory = paths.reports_dir() / slug
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'a"\nb.sql').write_text("select 2;\n", encoding="utf-8")

    response = client.get(f"/projects/{slug}/db-tools/scripts/a%22%0Ab.sql")

    assert response.status_code == 200
    disposition = response.headers["content-disposition"]
    assert 'filename="ab.sql"' in disposition
    assert "\n" not in disposition and "\r" not in disposition


def test_download_rejects_existing_non_sql_file(prepared):
    """**已存在**的非 `.sql` 文件同样 404：包含性校验只保证"在报告根内"，
    扩展名白名单是本路由的职责（计划 Step 3 的 `target.suffix != ".sql"`）。
    """
    from iims_server import paths

    client, slug, _ = prepared
    directory = paths.reports_dir() / slug
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "notes.html").write_text("<p>secret</p>", encoding="utf-8")
    assert client.get(f"/projects/{slug}/db-tools/scripts/notes.html").status_code == 404


def test_viewer_cannot_save_but_can_compare(server_app, prepared):
    """只读访客：能看能比，**不能**落盘（落盘是项目级写入）。

    用**另一个 TestClient** 登录 bob，而不是在同一个 client 上切账号：`/logout` 是 POST
    （`client.get("/logout")` 会 405），而同一 client 复用 cookie 会让"到底是谁"变得含糊。
    """
    from fastapi.testclient import TestClient

    from iims_server.core import auth as core_auth
    from iims_server import db, paths
    from iims_server.dao import memberships as memberships_dao
    from iims_server.dao import users as users_dao
    from tests.conftest import extract_csrf

    _, slug, ids = prepared
    conn = db.connect(paths.db_file())
    viewer = users_dao.create(conn, username="bob",
                              password_record=core_auth.make_password_record("Viewer123456"))
    memberships_dao.grant(conn, user_id=viewer.id, project_id=slug, role_code="viewer")
    conn.close()

    with TestClient(server_app[0]) as viewer_client:
        token = extract_csrf(viewer_client.get("/login").text)
        viewer_client.post("/login", data={"username": "bob", "password": "Viewer123456",
                                           "csrf_token": token, "next": "/"},
                           follow_redirects=False)

        assert viewer_client.get(
            f"/projects/{slug}/db-tools/compare",
            params={"source_instance": ids[0], "source_db": "db1",
                    "target_instance": ids[1], "target_db": "db2"}).status_code == 200

        save_token = extract_csrf(viewer_client.get(f"/projects/{slug}/db-tools").text)
        response = viewer_client.post(
            f"/projects/{slug}/db-tools/scripts",
            data={"source_instance": ids[0], "source_db": "db1",
                  "target_instance": ids[1], "target_db": "db2", "csrf_token": save_token},
        )
        assert response.status_code == 404


def test_role_without_view_reports_is_denied_on_all_read_routes(server_app, prepared, monkeypatch):
    """**反向权限**：有项目 scope、但没有 `VIEW_REPORTS` 的角色打三条读路由 ⇒ 404。

    为什么要在**判定层**动手脚而不是换一个内置角色：`project_admin` / `operator` / `viewer`
    **都有** `VIEW_REPORTS`，而 `get_scope()` 又是由同一份 roles 派生的 ⇒ 真实请求里
    "scope 含项目" 与 "能力成立" 永远同真，构造不出"看得到项目却没资格看报告"的用户
    （`test_server_project_capability.py` 的 docstring 把这条同源性说得很清楚）。
    这里直接把 ``viewer`` 的能力临时挖空：scope 仍在（项目可见），能力为假——这正是
    ``_REQUIRE_VIEW`` 必须拦下的组合。**改坏验证**：把 `_REQUIRE_VIEW` 从页面路由摘掉，
    页面会 200（`projects_dao.get` 拿得到项目），本用例立刻红。
    """
    from fastapi.testclient import TestClient

    from iims_server.core import auth as core_auth
    from iims_server import db, paths, rbac
    from iims_server.dao import memberships as memberships_dao
    from iims_server.dao import users as users_dao
    from tests.conftest import extract_csrf

    _, slug, ids = prepared
    conn = db.connect(paths.db_file())
    limited = users_dao.create(conn, username="carol",
                               password_record=core_auth.make_password_record("Limited123456"))
    memberships_dao.grant(conn, user_id=limited.id, project_id=slug, role_code="viewer")
    conn.close()

    monkeypatch.setitem(rbac.ROLE_CAPABILITIES, "viewer", frozenset())

    with TestClient(server_app[0]) as limited_client:
        token = extract_csrf(limited_client.get("/login").text)
        limited_client.post("/login",
                            data={"username": "carol", "password": "Limited123456",
                                  "csrf_token": token, "next": "/"},
                            follow_redirects=False)

        page = limited_client.get(f"/projects/{slug}/db-tools")
        assert page.status_code == 404
        # 应用渲染的 404 页（路由确实存在），不是框架默认 JSON 404——后者证明不了权限生效。
        assert page.headers["content-type"].startswith("text/html")

        assert limited_client.get(
            f"/projects/{slug}/db-tools/databases",
            params={"instance": ids[0]}).status_code == 404
        assert limited_client.get(
            f"/projects/{slug}/db-tools/compare",
            params={"source_instance": ids[0], "source_db": "db1",
                    "target_instance": ids[1], "target_db": "db2"}).status_code == 404


def test_save_script_translates_driver_error_without_leaking(leaky):
    """落盘：**重新对比**时连库失败 ⇒ 200 + 中文原因页，且不漏凭据/驱动原文。

    ⚠️ **计划 Step 3 的偏差（已修）**：计划原文是 ``_fail(f"结构对比失败：{exc}")``，
    而 `exc` 是 PyMySQL 异常原文（形如
    ``(1045, "Access denied for user 'leaky_admin'@'10.9.8.7'")``）——直接拼进页面
    等于把内网拓扑与账号名送出去，与同文件 compare 路由的既有收敛口径
    （`_connect_failure_reason`，spec §9.3 / §10）和本仓库既有的
    `test_compare_page_translates_snapshot_error_without_leaking` 直接冲突。
    这里按 compare 的同一口径收敛，并用本用例把落盘路径也钉住。
    """
    client, slug, instance_id = leaky
    response = client.post(
        f"/projects/{slug}/db-tools/scripts",
        data={"source_instance": instance_id, "source_db": "db1",
              "target_instance": instance_id, "target_db": "db2",
              "csrf_token": _csrf(client, slug)},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "结构对比失败" in response.text
    _assert_no_credentials(response.text)
