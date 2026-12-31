# tests/test_server_web_nested_forms.py
"""渲染层 HTML 结构护栏：**任何页面的 ``<form>`` 都不许嵌套**。

**为什么必须单独有这条（而不是靠 HTTP 层用例）。** Task 12（`f9f8975`）的列表页把批量
``<form>`` 包住了整张 ``<table>``，而行内每行又各有一个删除 ``<form>``。**HTTP 层用例全绿**
（Task 12 的 45 条、含审计的 63 条、以及全量 1159 条都过）：TestClient 只看模板渲染出的
字符串，不做 HTML5 解析，而源文本里 ``<form`` / ``</form>`` 的**数量与配对都是正确的**
（1 个批量 + N 个行内），字符串层面看不出任何异常。

缺陷只存在于**浏览器解析后的 DOM**：HTML5 的 "form element pointer" 规则在遇到内层
``<form>`` 起始标签时**忽略**它（parse error），随后第一个 ``</form>`` 因作用域规则
（``<td>`` 挡住了 form 的 in-scope 判断）把指针置空。真 Chromium 实测症状：
``deleteButtons[0].form.action == /projects/<slug>/instances/batch``、``onsubmit == null``
⇒ 点第一行「删除」不弹确认框、POST 到 ``/instances/batch`` 且没有 ``op`` ⇒ 那一行删不掉
（其余行正常，所以只靠"删几行试试"也很容易漏掉）。

真浏览器不进 pytest（离屏 / CI 没有 Chromium），所以这里用**标准库**对**渲染出的 HTML**
做 ``<form`` / ``</form>`` 的顺序扫描，断言**嵌套深度 ≤ 1**。
**不引入 html5lib / beautifulsoup4 等任何新依赖。**

> **为什么用 ``html.parser`` 而不是正则**（实测教训）：最初用 ``re`` 数 ``<form`` / ``</form>``
> 也能算出深度，但同一套正则一旦用来检查"真标签里有没有 ``onerror=``"就会**假阳性**——
> 被 autoescape 的属性值里 ``&gt;`` 不是字面 ``>``，于是 ``[^>]*`` 会跨过它继续匹配到
> 转义文本里的 ``onerror=``。``html.parser`` 是标准库、会把标签/属性名正确切开，
> 两种情况都不会误判；它**不做 HTML5 错误恢复**（那是浏览器的事），正好只反映"模板写出的结构"。

**但它不能替代真浏览器**：它不做 HTML5 错误恢复、不建 DOM，只认"模板里写成了嵌套"这一种
形态（这正是本轮缺陷的成因）。真正的判据仍是 Chromium 实测——两者的结论一致：
改前（批量表单包住表格）红、改后绿，见计划 Task 12 的「评审修复（F1–F6）」。
Task 16 第 14 条把本模块的用例纳入 S2 出口套件。
"""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths, secretstore  # noqa: E402
from iims_server.dao import host_monitor as host_dao  # noqa: E402
from iims_server.dao import cmdb as cmdb_dao  # noqa: E402
from iims_server.dao import deploy_assets, deploy_runs, deploy_templates  # noqa: E402
from iims_server import deploy_workflow  # noqa: E402
from iims_server.deploy_ledger import BUILTIN_MODELS  # noqa: E402
from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.dao import instances as instances_dao  # noqa: E402
from iims_server.dao import inspection_runs as runs_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import targets as targets_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

#: 超管口令（``server_admin`` 夹具建的 ``root``）。本模块全部页面都用超管看，
#: 这样 ``can_edit`` 为真、行内删除表单与批量工具栏都会**真的渲染出来**。
ADMIN_PASSWORD = "RootSecret123"

#: 每个列表页固定造 3 行：行数固定，"表单数 = 行数 + 1" 的对齐断言才有确定的期望值。
ROWS_PER_LIST = 3

#: 被扫描的 GET 页面（S2 里所有会渲染 ``<form>`` 的页面都在这张表上）。
#: 新增页面若带 form，应补进这张表——``test_scanned_pages_are_not_empty`` 会兜住"扫了个空"。
PAGES = [
    ("me", "/me"),
    ("projects_list", "/projects"),
    ("project_detail", "/projects/{pid}"),
    ("targets_list", "/projects/{pid}/targets"),
    ("targets_new", "/projects/{pid}/targets/new"),
    ("targets_edit", "/projects/{pid}/targets/{tid}/edit"),
    ("instances_list", "/projects/{pid}/instances"),
    ("instances_new", "/projects/{pid}/instances/new"),
    ("instances_edit", "/projects/{pid}/instances/{iid}/edit"),
    ("bundle_import", "/projects/import"),
    ("admin_users", "/admin/users"),
    ("admin_grants", "/admin/grants"),
    # S5 主机监控：列表页（批量删除 + 行内删除）、详情页（行内删除）、两个表单页、采集页。
    ("monitoring_list", "/projects/{pid}/monitoring"),
    ("monitoring_host_new", "/projects/{pid}/monitoring/hosts/new"),
    ("monitoring_host_detail", "/projects/{pid}/monitoring/hosts/{hip}"),
    ("monitoring_host_edit", "/projects/{pid}/monitoring/hosts/{hip}/edit"),
    ("monitoring_host_key", "/projects/{pid}/monitoring/hosts/{hip}/ssh-host-key"),
    ("monitoring_collect", "/projects/{pid}/monitoring/collect"),
    # S3 巡检轮次详情页：宿主是「停止」表单（`running` 时才渲染），必须被嵌套扫描覆盖。
    ("run_detail", "/runs/{rid}"),
    # 运维待办列表页（迁移 0029）：每行一个认领/关闭表单——行内多表单正是本守卫的靶子。
    ("todos_page", "/projects/{pid}/todos"),
    # S5 收尾：巡检历史页（2026-11-21 起有一个纯 GET 的 ?day= 筛选表单，无写操作；
    # 登记它是为了"新页面必须过扫描"这条纪律）。
    ("project_reports", "/projects/{pid}/reports"),
    # v2.1 部署记录（D07）：列表页筛选表单 + 运行详情（终态回滚表单 / 轮询区）。
    ("deploy_runs", "/projects/{pid}/deploy/runs"),
    ("deploy_run_detail", "/projects/{pid}/deploy/runs/{drid}"),
]

#: 两个"批量表单 + 每行一个删除表单"的列表页：(标签, 路径, 行标记, 批量 action 后缀)。
BATCH_LIST_PAGES = [
    ("targets_list", "/projects/{pid}/targets", "data-target-id", "/targets/batch"),
    ("instances_list", "/projects/{pid}/instances", "data-instance-id", "/instances/batch"),
    ("monitoring_list", "/projects/{pid}/monitoring", "data-host-ip", "/monitoring/hosts/batch"),
]

#: ``<form …>`` 的 action 属性（HTMLParser 已经把属性拆好了，这里只取值）。
_ACTION_ATTR = "action"


class _FormStructureParser(HTMLParser):
    """只统计 ``<form>`` / ``</form>`` 的顺序与深度。

    ``convert_charrefs=True`` 与属性无关（属性值本来就会被 unescape）；这里只用
    ``handle_starttag`` / ``handle_endtag`` 收标签名，不碰文本，因此不受转义文本干扰。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.opens = 0
        self.closes = 0
        self.depth = 0
        self.max_depth = 0
        self.final_depth = 0
        self.actions: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag != "form":
            return
        self.opens += 1
        self.depth += 1
        self.max_depth = max(self.max_depth, self.depth)
        self.actions.append(dict(attrs).get(_ACTION_ATTR, ""))

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.closes += 1
            self.depth -= 1


class FormScan:
    """一次 HTML 扫描的结果：``max_depth`` 是源文本里最深的同时打开 form 层数。

    ``actions`` 是每个 ``<form>`` 起始标签的 action（按源顺序）。
    """

    def __init__(self, max_depth: int, opens: int, closes: int, actions: list, final_depth: int):
        self.max_depth = max_depth
        self.opens = opens
        self.closes = closes
        self.actions = actions
        self.final_depth = final_depth

    def __repr__(self) -> str:  # pragma: no cover - 只为失败信息好读
        return (
            f"FormScan(max_depth={self.max_depth}, opens={self.opens}, closes={self.closes},"
            f" final_depth={self.final_depth}, actions={self.actions})"
        )


def scan_form_nesting(page_html: str) -> FormScan:
    """按出现顺序扫描 ``<form`` / ``</form>``，返回最深嵌套层数与 action 清单。

    恰好一层（批量表单与行内删除表单互为兄弟）时 ``max_depth == 1``；外层包住内层时
    ``max_depth == 2``（本轮缺陷）。
    """
    parser = _FormStructureParser()
    parser.feed(page_html)
    parser.close()
    return FormScan(
        parser.max_depth, parser.opens, parser.closes, parser.actions, parser.depth
    )


def _login_as(client, username: str, password: str) -> None:
    token = extract_csrf(client.get("/login").text)
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


@pytest.fixture
def forms_world(server_app, server_admin):
    """一个项目 + 两种列表页各 3 行（超管 ``root`` 由 ``server_admin`` 建好）。

    只造"页面结构"需要的最小数据集：每行都有删除表单与 checkbox，批量工具栏才渲染得出来。
    """
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="结构项目")
    for index in range(ROWS_PER_LIST):
        targets_dao.create(
            all_scope(),
            conn,
            project.slug,
            name=f"门户系统-{index}",
            url=f"https://h{index}.example.com/",
            expected_status=None,
            timeout_seconds=5.0,
            skip_verify=True,
            enabled=True,
            note="",
        )
        instances_dao.create(
            all_scope(),
            conn,
            project.slug,
            name=f"缓存系统-{index}",
            kind="mysql",
            host="10.0.0.1",
            port=None,
            username="root",
            password="",
            database="",
            timeout_seconds=5.0,
            enabled=True,
            note="",
            master_key=secretstore.load_master_key(),
        )
    # 主机监控列表页（S5）：同样固定 3 行，才谈得上"表单数 = 行数 + 1"。
    for index in range(ROWS_PER_LIST):
        host_dao.upsert_asset(
            all_scope(),
            conn,
            project.slug,
            f"10.0.0.{index + 1}",
            "应用服务器",
            "腾讯云",
            "",
        )
    # v2.1 部署记录（D07）：部署模板、需求单与一条运行（页面按真实 id 打）。
    script = paths.deploy_root() / "scripts" / "deploy.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    artifact_file = paths.deploy_root() / "artifacts" / "app" / "1.0.0.jar"
    artifact_file.parent.mkdir(parents=True, exist_ok=True)
    artifact_file.write_text("fixture", encoding="utf-8")
    owner = users_dao.get_by_username(conn, "forms-owner") or users_dao.create(
        conn,
        username="forms-owner",
        password_record=core_auth.make_password_record("FormsOwner-Pa55w0rd"),
    )
    app_id = deploy_assets.save_entry(
        all_scope(), conn, project.slug, BUILTIN_MODELS["apps"],
        {"name": "结构应用", "kind": "application"}, user_id=owner.id, ip="127.0.0.1",
    )
    env_id = deploy_assets.save_entry(
        all_scope(), conn, project.slug, BUILTIN_MODELS["environments"],
        {"name": "结构环境", "kind": "test"}, user_id=owner.id, ip="127.0.0.1",
    )
    artifact_id = deploy_assets.save_entry(
        all_scope(), conn, project.slug, BUILTIN_MODELS["artifacts"],
        {"app_id": app_id, "version": "1.0.0", "kind": "jar",
         "reference": "./app/1.0.0.jar", "digest": ""},
        user_id=owner.id, ip="127.0.0.1",
    )
    asset = cmdb_dao.create_asset(
        all_scope(), conn, project.slug, asset_type="host", asset_key="10.0.0.9",
        environment="测试",
    )
    target_id = deploy_assets.save_entry(
        all_scope(), conn, project.slug, BUILTIN_MODELS["targets"],
        {"app_id": app_id, "environment_id": env_id, "asset_id": asset.id,
         "role": "web", "note": ""},
        user_id=owner.id, ip="127.0.0.1",
    )
    template_id = deploy_templates.save_template(
        all_scope(), conn, project.slug, app_id=app_id, name="结构部署模板",
        executor_kind="script",
        definition_json=json.dumps({"script": "deploy.sh", "args": ["deploy"]}, ensure_ascii=False),
        param_schema_json="[]", user_id=owner.id, ip="127.0.0.1",
    )
    order_id = deploy_workflow.create_order(
        all_scope(), conn, project.slug, title="结构部署需求单", reason="嵌套表单扫描",
        app_id=app_id, environment_id=env_id, template_id=template_id,
        artifact_id=artifact_id, target_ids=[target_id], params={}, health_check=False,
        user_id=owner.id, ip="127.0.0.1",
    )
    deploy_runs.create_in_tx(
        all_scope(), conn, project.slug,
        {"order_id": order_id, "app_id": app_id, "environment_id": env_id,
         "status": "succeeded", "executor_kind": "script", "requested_by": owner.id,
         "requested_ip": "127.0.0.1", "queued_at": "2026-12-24T00:00:00+08:00"},
    )
    conn.close()
    return {"slug": project.slug}


def _page_url(world: dict, template: str) -> str:
    conn = db.connect(paths.db_file())
    target_id = targets_dao.list_for_project(all_scope(), conn, world["slug"])[0].id
    instance_id = instances_dao.list_for_project(all_scope(), conn, world["slug"])[0].id
    host_ip = host_dao.list_assets(all_scope(), conn, world["slug"])[0].ip
    # S3 轮次详情页：按需造一行（`requested_at` 走 DAO 的时间戳），它是「停止」表单的宿主。
    run_row = conn.execute(
        "SELECT id FROM inspection_run WHERE project_slug=? ORDER BY id LIMIT 1",
        (world["slug"],),
    ).fetchone()
    if run_row is None:
        # `triggered_by` 有 FK：`forms_world` 自己造一个用户（超管 `root` 属于 `server_admin`
        # 夹具，模板用例里用不到它）。
        owner = users_dao.get_by_username(conn, "forms-owner") or users_dao.create(
            conn,
            username="forms-owner",
            password_record=core_auth.make_password_record("FormsOwner-Pa55w0rd"),
        )
        run_id = runs_dao.create(
            slug=world["slug"], kind="http", triggered_by=owner.username, conn=conn,
        )
    else:
        run_id = run_row["id"]
    deploy_run_id = conn.execute(
        "SELECT id FROM deploy_run WHERE scope = ? ORDER BY id LIMIT 1", (world["slug"],),
    ).fetchone()["id"]
    conn.close()
    return template.format(
        pid=world["slug"], tid=target_id, iid=instance_id, hip=host_ip, rid=run_id,
        drid=deploy_run_id,
    )


# ---------- 0. 扫描器自身的非空跑护栏 ----------


def test_scanner_detects_nesting_and_counts_actions():
    """扫描器本身钉住：扁平 → 深度 1；包住整张表（本轮缺陷形态）→ 深度 2。

    这条是"改坏验证"之外的**扫描器非空跑**：若有人把 ``scan_form_nesting`` 改成恒返回 1
    （或正则写坏扫不到 form），这条会立刻红，不必等到某个页面回归。
    """
    flat = (
        '<form id="batch-form" action="/batch"><input name="csrf_token"></form>'
        '<table><tr><td><input name="target_id" form="batch-form"></td>'
        '<td><form action="/d1" onsubmit="return confirm(\'x\');"><button>删除</button></form></td>'
        "</tr></table>"
    )
    scanned_flat = scan_form_nesting(flat)
    assert scanned_flat.max_depth == 1, scanned_flat
    assert scanned_flat.opens == scanned_flat.closes == 2
    assert scanned_flat.actions == ["/batch", "/d1"]

    # 本轮缺陷的**最小复现形态**：批量表单包住整张表（与评审留在 /tmp/probe_control.html 同形）
    nested = (
        '<form action="/batch"><table><tr>'
        '<td><form action="/d1"><button>删除</button></form></td>'
        '<td><form action="/d2"><button>删除</button></form></td>'
        "</tr></table></form>"
    )
    scanned_nested = scan_form_nesting(nested)
    assert scanned_nested.max_depth == 2, scanned_nested
    assert scanned_nested.actions == ["/batch", "/d1", "/d2"]


# ---------- 1. 任何页面都不许嵌套 form ----------


@pytest.mark.parametrize("label,template", PAGES, ids=[label for label, _ in PAGES])
def test_no_page_nests_forms(server_client, forms_world, label, template):
    """全部 S2 GET 页面：``<form>`` 最深嵌套必须是 **1**（彼此平级，没有 form 套 form）。

    失败信息带上完整的 ``FormScan``：能一眼看出是哪个页面、深到几层、几个 form、各自 action。
    """
    _login_as(server_client, "root", ADMIN_PASSWORD)
    url = _page_url(forms_world, template)
    response = server_client.get(url)
    assert response.status_code == 200, f"{label} 打不开：{response.status_code}"

    scanned = scan_form_nesting(response.text)
    assert scanned.max_depth <= 1, (
        f"{label}（{url}）出现嵌套 <form>（深度 {scanned.max_depth}）："
        f"HTML5 的 form element pointer 规则会把内层 form 偷给外层，"
        f"行内按钮的 form owner 会变成外层表单。{scanned}"
    )
    assert scanned.opens == scanned.closes, f"{label} 的 <form>/</form> 不配对：{scanned}"
    assert scanned.final_depth == 0, f"{label} 渲染结束时还有未闭合的 form：{scanned}"


def test_scanned_pages_are_not_empty(server_client, forms_world):
    """**非空跑护栏**：扫描必须真的扫到东西（页面数 + form 数），否则"扫到 0 条也全绿"。"""
    _login_as(server_client, "root", ADMIN_PASSWORD)
    total_forms = 0
    seen_pages = 0
    for label, template in PAGES:
        response = server_client.get(_page_url(forms_world, template))
        assert response.status_code == 200, label
        seen_pages += 1
        total_forms += scan_form_nesting(response.text).opens
    assert seen_pages == len(PAGES)
    # 当前实测：11 个页面共 **33** 个 form = 每页导航的 /logout 各 1（11）+ 正文 22
    # （/me 1、/projects 1、详情 3、两个列表各 4、四个表单页各 1、admin_users 4、admin_grants 1）。
    # 阈值只防"扫描失效"（扫到 0 条 / 扫到一两条也全绿），**不钉死**数量——
    # 钉死会让以后再合并/拆分模板时无辜变红。
    assert total_forms >= 2 * len(PAGES), f"扫到的 form 太少（{total_forms}），扫描可能失效"


# ---------- 2. 列表页：表单数与行数对齐（防"少渲染了表单也算过"） ----------


@pytest.mark.parametrize(
    "label,template,row_marker,batch_suffix",
    BATCH_LIST_PAGES,
    ids=[label for label, *_ in BATCH_LIST_PAGES],
)
def test_list_page_forms_match_rows_plus_batch(
    server_client, forms_world, label, template, row_marker, batch_suffix
):
    """列表页的**表单数**必须与渲染出的行数对齐：``行内删除表单 == 行数``、``批量表单 == 1``。

    为什么要有这条（嵌套深度那条已经能挡住本轮缺陷）：只断言"深度 ≤ 1"时，把行内删除表单
    整个删掉（或漏渲染某一行）也算过。这条把数量对齐钉住，并要求**真的渲染了 3 行**。
    """
    _login_as(server_client, "root", ADMIN_PASSWORD)
    url = _page_url(forms_world, template)
    response = server_client.get(url)
    assert response.status_code == 200, label

    rendered_rows = len(re.findall(rf'{row_marker}="', response.text))
    assert rendered_rows == ROWS_PER_LIST, (
        f"{label} 应渲染 {ROWS_PER_LIST} 行，实际 {rendered_rows} 行——"
        f"数量断言的期望值就是错的，先修夹具"
    )

    scanned = scan_form_nesting(response.text)
    batch_forms = [action for action in scanned.actions if action.endswith(batch_suffix)]
    delete_forms = [action for action in scanned.actions if action.endswith("/delete")]
    assert len(batch_forms) == 1, f"{label} 应恰好 1 个批量表单：{scanned}"
    assert len(delete_forms) == rendered_rows, (
        f"{label} 每行都该有一个行内删除表单（行数 {rendered_rows}，实际 {len(delete_forms)}）：{scanned}"
    )
    assert len(batch_forms) + len(delete_forms) == rendered_rows + 1, f"{label}：{scanned}"
