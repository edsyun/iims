"""pytest 全局夹具：隔离会碰到真实用户目录的进程级全局。

目前有三处需要全局隔离：

1. `storage.SETTINGS_DIR`（「数据存储目录设置」的固定位置）。它默认指向平台默认应用
   目录（真实用户目录）；开发机上若恰好存在该文件，CLI / 启动流程的用例就会读到真实
   配置并改写真实路径。这里统一重定向到临时目录，使所有用例默认处于「未配置存储目录」状态。
2. 服务端路径环境变量（`IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH`，见 `iims_server/paths.py`）。
   它们默认指向 /var/lib/iims 与 /etc/iims；若不清掉，任何用例都可能意外写到这两个
   真实系统目录。服务端的路径函数按「调用时的现值」读环境变量，所以这里 setenv 就够，
   不需要去 patch 模块内部符号。
3. `core` 的六处路径全局 + `ACTIVE_PROJECT`（Task 2 起由
   `iims_server.coreenv.bind_core_paths()` 在 `create_app` 装配期写入）。它们是**直接赋值**，
   `monkeypatch` 记不到；不复位就会让后面的用例读写上一个用例已被删除的临时目录。
   这里在用例**前后各重绑一次**（按当时的 `IIMS_DATA_DIR` 现值现算，不写回陈旧的快照）。
"""

import shutil
import sqlite3
from pathlib import Path

import pytest

import iims_server.core.storage as storage


@pytest.fixture(scope="session")
def _migrated_db_template(tmp_path_factory):
    """已迁移到最新 schema 的空库模板（session 级，只跑一次全量迁移）。

    每个用例的 ``server_conn`` / ``server_app`` 从它复制一份独立库，避免约 2095 个
    用例各跑一遍 48 条迁移（单次 ~19ms，合计 ~40s）。模板与逐条 ``db.migrate``
    的等价性由 ``tests/test_db_migrate_fastpath.py`` 守卫，不另维护第二份 schema。
    """
    from iims_server import db
    from iims_server.migrations import SCHEMA_VERSION

    template = tmp_path_factory.mktemp("db-template") / "iims.db"
    conn = db.connect(template)
    try:
        assert db.migrate(conn) == SCHEMA_VERSION
        # WAL 模式下显式 checkpoint，保证内容全落在主库文件里（复制时不带 -wal）。
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return template


def _seed_db_from_template(db_file: Path, template: Path) -> None:
    """把 ``db_file`` 补齐为最新 schema（已是最新时保留不动）。

    等价于原来的 ``db.connect(db_file); db.migrate(conn)``，但不重复执行 48 条迁移：

    - 同一用例里 ``server_app`` 与 ``server_conn`` 可能指向**同一个** ``paths.db_file()``
      （取决于 fixture 求值顺序）；若库已是最新 schema，说明先求值的夹具已写入 root 用户
      等数据，必须保留，不能覆盖。
    - 若库还不存在、或只是被别的连接创建出的空文件（schema 版本 0），则用模板覆盖补齐。
    """
    from iims_server import db
    from iims_server.migrations import SCHEMA_VERSION

    if db_file.exists():
        try:
            # 只读打开，避免检查本身又创建 WAL 文件或空库。
            conn = sqlite3.connect(db_file.resolve().as_uri() + "?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                if db.schema_version(conn) == SCHEMA_VERSION:
                    return
            finally:
                conn.close()
        except sqlite3.Error:
            pass  # 空库 / 损坏 / 半初始化：交给模板覆盖
    db_file.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(template, db_file)


@pytest.fixture(autouse=True)
def _isolate_settings_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "SETTINGS_DIR", tmp_path / "settings")


@pytest.fixture(autouse=True)
def _restore_core_path_globals(_isolate_server_paths):
    """把 core 的路径全局按**当前环境变量的现值**复位（用例前后各一次）。

    为什么需要它：`create_app` 会调 `bind_core_paths()` **直接赋值**进程级全局，
    `monkeypatch` 记不到这种赋值；不复位的话，用完 `server_app` 的用例结束后六处全局
    仍指向那个用例**已被删除**的临时目录，泄漏给后续用例。

    为什么是"重新绑定"而不是"setup 快照 / teardown 写回"：快照若本身就已经是上一条
    用例泄漏进来的值，写回等于没修。这里前后两次都调 `bind_core_paths()`（幂等），值
    永远由**当前** `IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH` 现算：

    - setup：显式依赖 `_isolate_server_paths`，等环境变量指向本用例的临时目录后再绑定。
      少了这一步、只做 teardown 重绑是**不够**的——实测 teardown 时环境变量还是本用例
      自己的值，重绑只会把全局指回本用例即将被删除的临时目录，下一条用例读到它仍是泄漏。
    - teardown：把用例体里直接改脏的值拉回环境现值，并顺带把 `config.ACTIVE_PROJECT`
      清成 `None`（服务端没有"当前项目"，见 `iims_server/coreenv.py` 模块说明）。

    复位的就是 `bind_core_paths()` 写的那七处（六处路径 + `ACTIVE_PROJECT`）；新增路径
    持有者时改 `coreenv.py` 即可（AGENTS.md §2 第 8 条），本夹具不必跟着列清单。

    本条**没有**专门的回归用例：证据是 Task 2 的临时探针（禁用即红 / 启用即绿），
    已记入 Task 2 偏差记录（`docs/_archive/v1.0/plans/2026-09-16-v1.0-s2-implementation-plan.md`）。
    刻意不为它发明顺序依赖的用例——那只会把夹具的实现细节锁死。
    """
    from iims_server.coreenv import bind_core_paths

    bind_core_paths()
    yield
    bind_core_paths()


@pytest.fixture(autouse=True)
def _isolate_server_paths(monkeypatch, tmp_path):
    """服务端路径同样按"现值"读环境变量：默认重定向到临时目录，
    这样任何用例都不可能意外写到 /var/lib/iims 或 /etc/iims。"""
    monkeypatch.setenv("IIMS_DATA_DIR", str(tmp_path / "server-data"))
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(tmp_path / "server-data" / "secret.key"))


@pytest.fixture
def server_conn(tmp_path, _migrated_db_template):
    """已迁移到最新版本的服务端数据库连接（每个用例一个独立的库）。

    路径**刻意取 ``paths.db_file()``**（= 本用例临时 ``IIMS_DATA_DIR`` 下的 ``iims.db``），
    而不是另开一个 ``tmp_path/iims.db``：后台执行器（S3 `iims_server/executor.py`）按
    "调用时的现值"自行开连接，它只会去 ``paths.db_file()``。两者若不是同一个文件，
    执行器就会对着**另一个空库**跑（症状是 `no such table: inspection_run`），
    而库级断言又永远看不到它的写入。

    注意用**文件**而不是 ``:memory:``：内存库每个连接都是独立的一份，
    迁移与断言会落在不同的库上。
    """
    from iims_server import db, paths

    _seed_db_from_template(paths.db_file(), _migrated_db_template)
    conn = db.connect(paths.db_file())
    yield conn
    conn.close()


@pytest.fixture
def server_project(server_conn):
    """建一个真实项目（走 ``projects_dao.create`` 单一写入点），供依赖 ``project(slug)`` 外键的 DAO 用例使用。

    返回 core 的 ``Project``：它同时带 ``slug``（= ``http_target.project_id`` 的取值）与
    ``project_id``（uuid4 hex，**不是**前者）——Task 6/7 的"project_id 存 slug 不是 uuid"
    守卫正好用这两个值。

    刻意**不** import fastapi：DAO 用例属于 §C 第 7 条说的"只测纯逻辑"的模块，
    在桌面端 ``.venv`` 里应当真跑而不是跳过。
    """
    from iims_server.dao import projects as projects_dao
    from iims_server.dao.scope import all_scope

    return projects_dao.create(all_scope(), server_conn, name="演示项目")


# ---------- Web（FastAPI）共享夹具：Task 11 起，后续 4 个 Web 测试模块都用它 ----------
#
# 这些夹具都依赖 ``server_app``，而它在 ``pytest.importorskip("fastapi")`` 处跳过——
# 桌面端的 .venv 没有 fastapi，所以整个 Web 用例模块是被 **skip** 而不是失败（AGENTS.md §2）。


def extract_csrf(html: str) -> str:
    """从页面 HTML 的隐藏域里抠出 csrf_token（= 真实浏览器提交表单时带上的值）。

    **唯一**一份实现（Task 12 与 Task 14 的测试模块都 import 它）：从 cookie 取 token
    会让"登录页隐藏域渲染成空值"这类 bug 在测试里隐身——cookie 里始终有值，
    而真实浏览器提交的恰恰是表单里的那个（可能为空的）值。
    """
    marker = 'name="csrf_token" value="'
    start = html.index(marker) + len(marker)
    return html[start : html.index('"', start)]


def inline_event_handlers(page_html: str) -> list[tuple[str, str, str]]:
    """收出页面里**真标签**上的内联事件处理器：``[(标签名, 属性名, 属性值), …]``。

    **唯一**一份实现（Task 11/12 的列表页转义用例都 import 它）。用标准库 ``html.parser``
    而不是正则：被 autoescape 的属性值里 ``&gt;`` 不是字面 ``>``，正则 ``[^>]*`` 会跨过它
    继续匹配到转义文本里的 ``onerror=`` ⇒ **假阳性**（实测踩到过）。HTMLParser 把标签与属性名
    正确切开，只认真属性。

    用途：断言"模板自己的固定 confirm 处理器之外，没有别的事件处理器"——``aria-label``
    这类**属性位置**一旦被 ``|safe`` 打破口，注入的 ``onerror=`` 就会在这里现身。
    """
    from html.parser import HTMLParser

    found: list[tuple[str, str, str]] = []

    class _Collector(HTMLParser):
        def handle_starttag(self, tag, attrs):
            for name, value in attrs:
                if name.startswith("on"):
                    found.append((tag, name, value or ""))

    parser = _Collector(convert_charrefs=True)
    parser.feed(page_html)
    parser.close()
    return found


@pytest.fixture
def server_app(tmp_path, monkeypatch, _migrated_db_template):
    """一套完整的服务端运行环境：临时目录 + 已迁移的库 + 密钥 + FastAPI 应用。

    返回 ``(app, master_key)``。``cookie_secure=False``：TestClient 走 http，
    Secure cookie 不会被回传，会表现成"登录成功但仍未登录"。
    """
    pytest.importorskip("fastapi")
    monkeypatch.setenv("IIMS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(tmp_path / "etc" / "secret.key"))

    from iims_server.core import secrets as core_secrets
    from iims_server import db, paths
    from iims_server.web.app import create_app

    master_key = core_secrets.generate_key()
    core_secrets.write_key(paths.secret_key_file(), master_key)
    _seed_db_from_template(paths.db_file(), _migrated_db_template)
    conn = db.connect(paths.db_file())
    conn.close()
    return create_app(master_key=master_key, cookie_secure=False), master_key


@pytest.fixture
def server_client(server_app):
    """已连上 server_app 的 TestClient（用 with 进入，确保生命周期一致）。"""
    test_client_module = pytest.importorskip("fastapi.testclient")
    with test_client_module.TestClient(server_app[0]) as client:
        yield client


@pytest.fixture
def login(server_client):
    """登录助手（含登录页 CSRF 双提交）。返回 Response，便于断言跳转与报错。

    token 必须从 ``GET /login`` 的 **HTML** 里取（``extract_csrf``），不能从 cookie 取：
    Task 12 的初稿 bug 就是登录页隐藏域渲染成了空值，而"读 cookie"的助手把它藏了起来
    （cookie 里始终有值，真实浏览器提交的却是表单里的空串 → 必然 400）。
    """

    def _login(username: str, password: str, *, next_url: str = "/"):
        page = server_client.get("/login")
        token = extract_csrf(page.text)
        assert token, "登录页没有可提交的 csrf_token（隐藏域为空？）"
        return server_client.post(
            "/login",
            data={
                "username": username,
                "password": password,
                "csrf_token": token,
                "next": next_url,
            },
            follow_redirects=False,
        )

    return _login


@pytest.fixture
def server_user(server_app):
    """在 server_app 的库里建一个**普通用户**（无任何项目授权），返回 ``(user, password)``。"""
    from iims_server.core import auth as core_auth
    from iims_server import db, paths
    from iims_server.dao import users as users_dao

    conn = db.connect(paths.db_file())
    user = users_dao.create(
        conn, username="alice", password_record=core_auth.make_password_record("Secret123456")
    )
    conn.close()
    return user, "Secret123456"


@pytest.fixture
def server_admin(server_app):
    """在 server_app 的库里建一个超级管理员，返回 ``(user, password)``。"""
    from iims_server.core import auth as core_auth
    from iims_server import db, paths
    from iims_server.dao import users as users_dao

    conn = db.connect(paths.db_file())
    user = users_dao.create(
        conn,
        username="root",
        password_record=core_auth.make_password_record("RootSecret123"),
        is_superadmin=True,
    )
    conn.close()
    return user, "RootSecret123"
