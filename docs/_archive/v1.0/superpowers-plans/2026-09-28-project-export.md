# 项目配置导出功能 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在服务器版项目页面增加"配置导出"能力，支持单项目/多项目导出、含密码选项，通过浏览器直接下载加密 `.iims.json` 文件（不落服务端磁盘）。

**Architecture:** 在 `routes_projects.py` 中新增两条 POST 路由（单项目 + 批量），复用 `core.project_bundle.build_payload()` + `_seal()` 生成加密信封，返回 JSON（`{data, filename}`）给前端。前端通过模态框收集口令与选项，调用 API 后构造 Blob 触发浏览器下载。审计记录写入 `audit_log` 表。

**Tech Stack:** FastAPI (POST), Jinja2 templates (HTML modals), JavaScript (Blob download), `iims.core.project_bundle` (encryption).

---

## Task 1: 服务端 — 新增 `export_project_bundle` 路由

**Files:**
- Modify: `iims_server/web/routes_projects.py` (after delete_project, before end of file)

- [ ] **Step 1: 添加单项目导出路由**

在 `routes_projects.py` 的 `delete_project` 函数之后（约第 670 行后），添加新路由。需要导入 `core.project_bundle` 的 `build_payload` 和 `_seal`，以及 `audit_dao`。

```python
# 在文件顶部 import 区域添加（如果还没有）：
from iims.core import project_bundle as core_bundle

# 在 delete_project 之后添加：
@router.post("/projects/{project_id}/export/bundle", dependencies=_REQUIRE_EDIT)
def export_project_bundle(
    request: Request,
    project_id: str,
    passphrase: str = Form(""),
    include_secrets: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """导出项目配置为加密配置包（浏览器下载，不落盘）。

    权限：``EDIT_PROJECT``（项目级）。
    返回 JSON：``{ "data": base64_payload, "filename": "slug_iims.json" }``。
    写入审计记录。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    if not passphrase.strip():
        return render(
            request, "project_detail.html",
            active="projects", project=project,
            targets=targets_dao.count_for_project(scope, conn, project_id),
            instances=instances_dao.count_for_project(scope, conn, project_id),
            hosts=len(host_dao.list_assets(scope, conn, project_id)),
            pending_hosts=len(agent_dao.list_pending(scope, conn, project_id)),
            webhook_set=False, webhook_reason="口令不能为空",
            can_edit=True, can_manage=False,
            error="导出配置包必须设置口令",
            **_run_cards_context(scope, conn, project_id),
        )

    include_secrets = _checked(include_secrets)
    payload = core_bundle.build_payload([project], include_secrets=include_secrets)
    envelope = core_bundle._seal(payload, passphrase.strip(), contains_secrets=core_bundle._payload_has_secrets(payload))

    # 审计：detail 不含密码
    targets_count = targets_dao.count_for_project(scope, conn, project_id)
    instances_count = instances_dao.count_for_project(scope, conn, project_id)
    audit_dao.record(
        conn,
        action="export_bundle",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        detail={
            "include_secrets": include_secrets,
            "project_count": 1,
            "item_count": targets_count + instances_count,
        },
        ip=deps.client_ip(request),
    )

    from fastapi.responses import JSONResponse
    import time
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    return JSONResponse({
        "data": json.dumps(envelope, ensure_ascii=False),
        "filename": f"{project_id}_{timestamp}.iims.json",
    })
```

注意：`_payload_has_secrets` 是 `core_bundle` 模块的私有函数（以下划线开头），但服务端已有类似用法（`routes_bundle.py` 中通过 `result.contains_secrets` 读取）。这里直接调用 `_seal()` 时它内部会处理 `contains_secrets`，或者我们手动判断。

**修正**：`_seal()` 的 `contains_secrets` 参数需要服务端自己判断（因为 `build_payload` 返回的是 dict 不是 Bundle）。添加一个辅助函数：

```python
def _payload_has_secrets(payload: dict) -> bool:
    """判断 payload 是否含凭据（与 core_bundle._payload_has_secrets 同源）。"""
    for entry in payload.get("projects") or []:
        if any(item.get("password") for item in entry.get("db_instances") or []):
            return True
        if (entry.get("share") or {}).get("feishu_webhook"):
            return True
    return False
```

- [ ] **Step 2: 运行测试验证路由注册成功**

```bash
.venv311/bin/python -m pytest tests/test_server_web_projects.py -q -k "test_" --co
```

确认路由注册没有报错（`ImportError` 或参数错误）。

- [ ] **Step 3: 编写单项目导出测试**

在 `tests/test_server_web_projects.py` 末尾添加测试：

```python
class TestExportBundle:
    """配置导出功能测试。"""

    @pytest.fixture
    def export_world(self, server_app, server_admin):
        """一个项目 + 一个 HTTP 检查项 + 一个数据库实例（含密码）。"""
        conn = db.connect(paths.db_file())
        record = core_auth.make_password_record(PASSWORD)
        alice = users_dao.create(conn, username="export_alice", password_record=record)
        proj = projects_dao.create(all_scope(), conn, name="导出测试项目")
        targets_dao.create(
            all_scope(), conn, project_id=proj.slug,
            name="测试HTTP", url="https://example.com", expected_status=200,
        )
        instances_dao.create(
            all_scope(), conn, project_id=proj.slug,
            name="测试DB", kind="mysql", host="127.0.0.1", port=3306,
            username="root", password="secret123", database="testdb",
        )
        grants.grant(conn, user_id=alice.id, project_id=proj.slug, role_code="project_admin")
        conn.close()
        return {"alice": alice, "proj": proj.slug}

    def test_export_bundle_returns_json(self, export_world, server_client):
        """导出成功返回 JSON，包含 data 和 filename。"""
        alice = export_world["alice"]
        proj = export_world["proj"]
        client = server_client(user=alice)
        token = extract_csrf(client.get(f"/projects/{proj}").text)

        resp = client.post(
            f"/projects/{proj}/export/bundle",
            data={
                "passphrase": "test-passphrase",
                "include_secrets": "1",
                "csrf_token": token,
            },
            follow_redirects=False,
        )
        assert resp.status_code == 200  # JSONResponse 返回 200
        body = resp.json()
        assert "data" in body
        assert "filename" in body
        assert body["filename"].endswith(".iims.json")

    def test_export_bundle_requires_passphrase(self, export_world, server_client):
        """空口令返回 200 + 中文错误。"""
        alice = export_world["alice"]
        proj = export_world["proj"]
        client = server_client(user=alice)
        token = extract_csrf(client.get(f"/projects/{proj}").text)

        resp = client.post(
            f"/projects/{proj}/export/bundle",
            data={
                "passphrase": "",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200
        assert "口令不能为空" in resp.text

    def test_export_bundle_audit_record(self, export_world, server_client):
        """导出成功后审计表有记录。"""
        alice = export_world["alice"]
        proj = export_world["proj"]
        client = server_client(user=alice)
        token = extract_csrf(client.get(f"/projects/{proj}").text)

        client.post(
            f"/projects/{proj}/export/bundle",
            data={
                "passphrase": "test-passphrase",
                "include_secrets": "1",
                "csrf_token": token,
            },
        )

        conn = db.connect(paths.db_file())
        rows = conn.execute(
            "SELECT action, detail FROM audit_log WHERE action = 'export_bundle' ORDER BY id DESC LIMIT 1"
        ).fetchall()
        conn.close()
        assert len(rows) == 1
        detail = json.loads(rows[0]["detail"])
        assert detail["include_secrets"] is True
        assert detail["project_count"] == 1
        assert detail["item_count"] >= 2  # HTTP + DB

    def test_export_bundle_no_secrets_excluded(self, export_world, server_client):
        """不包含密码时，导出的包中数据库实例没有 password 字段。"""
        from iims.core import project_bundle as core_bundle

        alice = export_world["alice"]
        proj = export_world["proj"]
        client = server_client(user=alice)
        token = extract_csrf(client.get(f"/projects/{proj}").text)

        resp = client.post(
            f"/projects/{proj}/export/bundle",
            data={
                "passphrase": "test-passphrase",
                "include_secrets": "",  # 不勾选
                "csrf_token": token,
            },
        )
        body = resp.json()
        envelope = json.loads(body["data"])
        project_entry = envelope["projects"][0]
        for inst in project_entry.get("db_instances") or []:
            assert "password" not in inst

    def test_export_bundle_non_edit_returns_404(self, server_app, server_admin):
        """无 EDIT_PROJECT 能力的用户访问导出路由返回 404。"""
        pytest.importorskip("fastapi")
        pytest.importorskip("httpx")
        from iims_server import db, paths, secretstore
        from iims_server.dao import memberships as grants
        from iims_server.dao import projects as projects_dao
        from iims_server.dao import users as users_dao
        from iims_server.dao.scope import all_scope

        conn = db.connect(paths.db_file())
        record = core_auth.make_password_record(PASSWORD)
        viewer = users_dao.create(conn, username="export_viewer", password_record=record)
        proj = projects_dao.create(all_scope(), conn, name="导出只读项目")
        grants.grant(conn, user_id=viewer.id, project_id=proj.slug, role_code="viewer")
        conn.close()

        client = server_app.test_client()
        # viewer 登录
        login_resp = client.post(
            "/login",
            data={"username": "export_viewer", "password": PASSWORD, "csrf_token": ""},
            follow_redirects=False,
        )
        # 导出路由应返回 404（无 EDIT_PROJECT 能力）
        export_resp = client.post(
            f"/projects/{proj}/export/bundle",
            data={"passphrase": "x", "csrf_token": ""},
        )
        assert export_resp.status_code == 404
```

- [ ] **Step 4: 运行测试验证失败**

```bash
.venv311/bin/python -m pytest tests/test_server_web_projects.py::TestExportBundle -v
```

预期：`ModuleNotFoundError: No such test class` 或路由未注册导致的 404/500。

- [ ] **Step 5: 运行测试验证通过**

```bash
.venv311/bin/python -m pytest tests/test_server_web_projects.py::TestExportBundle -v
```

预期：全部 PASS。

- [ ] **Step 6: 提交**

```bash
git add iims_server/web/routes_projects.py tests/test_server_web_projects.py
git commit -m "feat: 单项目配置导出路由（POST /projects/{slug}/export/bundle）"
```

## Task 2: 服务端 — 新增批量导出路由

**Files:**
- Modify: `iims_server/web/routes_projects.py`

- [ ] **Step 1: 添加批量导出路由**

在单项目导出路由之后，添加批量导出路由：

```python
@router.post("/projects/export/bundle", dependencies=_REQUIRE_EDIT)
def export_multiple_bundles(
    request: Request,
    slugs: str = Form(""),  # 逗号分隔的项目 slug 列表
    passphrase: str = Form(""),
    include_secrets: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """批量导出多个项目配置为加密配置包（浏览器下载，不落盘）。

    权限：``EDIT_PROJECT``（每个导出的项目都要校验）。
    返回 JSON：``{ "data": base64_payload, "filename": "batch_iims.json" }``。
    """
    deps.check_csrf(request, csrf_token)

    if not passphrase.strip():
        return render(
            request, "projects.html",
            active="projects", projects=[],
            error="导出配置包必须设置口令",
        )

    slug_list = [s.strip() for s in slugs.split(",") if s.strip()]
    if not slug_list:
        return render(
            request, "projects.html",
            active="projects", projects=[],
            error="请选择要导出的项目",
        )

    # 校验每个项目的权限（只导出用户有 EDIT_PROJECT 权限的项目）
    selected_projects = []
    for slug in slug_list:
        project = projects_dao.get(scope, conn, slug)
        if project is not None and rbac.can(
            request.state.user, rbac.Capability.EDIT_PROJECT, project_id=slug,
            roles=_roles(request),
        ):
            selected_projects.append(project)

    if not selected_projects:
        return render(
            request, "projects.html",
            active="projects", projects=[],
            error="没有可导出的项目（无编辑权限或项目不存在）",
        )

    payload = core_bundle.build_payload(selected_projects, include_secrets=_checked(include_secrets))
    envelope = core_bundle._seal(payload, passphrase.strip(), contains_secrets=_payload_has_secrets(payload))

    # 审计：记录导出摘要
    total_items = sum(
        targets_dao.count_for_project(scope, conn, p.slug) +
        instances_dao.count_for_project(scope, conn, p.slug)
        for p in selected_projects
    )
    audit_dao.record(
        conn,
        action="export_bundle",
        user_id=user.id,
        object_type="project",
        object_id="",  # 批量导出，无单一对象
        project_id="",  # 批量导出，无单一项目
        detail={
            "include_secrets": _checked(include_secrets),
            "project_count": len(selected_projects),
            "item_count": total_items,
            "slugs": [p.slug for p in selected_projects],
        },
        ip=deps.client_ip(request),
    )

    from fastapi.responses import JSONResponse
    import time
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    return JSONResponse({
        "data": json.dumps(envelope, ensure_ascii=False),
        "filename": f"batch_{timestamp}.iims.json",
    })
```

- [ ] **Step 2: 添加批量导出测试**

在 `TestExportBundle` 类中追加：

```python
    def test_export_multiple(self, server_app, server_admin):
        """批量导出两个项目。"""
        from iims_server import db, paths, secretstore
        from iims_server.dao import memberships as grants
        from iims_server.dao import projects as projects_dao
        from iims_server.dao import targets as targets_dao
        from iims_server.dao import users as users_dao
        from iims_server.dao.scope import all_scope

        conn = db.connect(paths.db_file())
        record = core_auth.make_password_record(PASSWORD)
        alice = users_dao.create(conn, username="export_multi_alice", password_record=record)
        proj1 = projects_dao.create(all_scope(), conn, name="批量项目A")
        proj2 = projects_dao.create(all_scope(), conn, name="批量项目B")
        targets_dao.create(
            all_scope(), conn, project_id=proj1.slug,
            name="HTTP-A", url="https://a.example.com", expected_status=200,
        )
        targets_dao.create(
            all_scope(), conn, project_id=proj2.slug,
            name="HTTP-B", url="https://b.example.com", expected_status=200,
        )
        grants.grant(conn, user_id=alice.id, project_id=proj1.slug, role_code="project_admin")
        grants.grant(conn, user_id=alice.id, project_id=proj2.slug, role_code="project_admin")
        conn.close()

        client = server_app.test_client()
        login_resp = client.post(
            "/login",
            data={"username": "export_multi_alice", "password": PASSWORD, "csrf_token": ""},
            follow_redirects=False,
        )

        token = extract_csf(client.get("/projects").text)  # 从列表页取 CSRF
        resp = client.post(
            "/projects/export/bundle",
            data={
                "slugs": f"{proj1.slug},{proj2.slug}",
                "passphrase": "test-pass",
                "include_secrets": "1",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        envelope = json.loads(body["data"])
        assert len(envelope["projects"]) == 2

    def test_export_partial_permissions(self, server_app, server_admin):
        """批量导出时，只导出有权限的项目。"""
        # 一个项目有 EDIT_PROJECT，另一个只有 VIEW_REPORTS
        from iims_server import db, paths
        from iims_server.dao import memberships as grants
        from iims_server.dao import projects as projects_dao
        from iims_server.dao import users as users_dao
        from iims_server.dao.scope import all_scope

        conn = db.connect(paths.db_file())
        record = core_auth.make_password_record(PASSWORD)
        alice = users_dao.create(conn, username="export_partial_alice", password_record=record)
        proj_admin = projects_dao.create(all_scope(), conn, name="批量管理员项目")
        proj_viewer = projects_dao.create(all_scope(), conn, name="批量只读项目")
        grants.grant(conn, user_id=alice.id, project_id=proj_admin.slug, role_code="project_admin")
        grants.grant(conn, user_id=alice.id, project_id=proj_viewer.slug, role_code="viewer")
        conn.close()

        client = server_app.test_client()
        login_resp = client.post(
            "/login",
            data={"username": "export_partial_alice", "password": PASSWORD, "csrf_token": ""},
            follow_redirects=False,
        )

        token = extract_csrf(client.get("/projects").text)
        resp = client.post(
            "/projects/export/bundle",
            data={
                "slugs": f"{proj_admin.slug},{proj_viewer.slug}",
                "passphrase": "test-pass",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        envelope = json.loads(body["data"])
        # 只导出有权限的项目（proj_admin），proj_viewer 被过滤
        assert len(envelope["projects"]) == 1
        assert envelope["projects"][0]["name"] == "批量管理员项目"
```

- [ ] **Step 3: 运行测试验证失败**

```bash
.venv311/bin/python -m pytest tests/test_server_web_projects.py::TestExportBundle -v
```

- [ ] **Step 4: 运行测试验证通过**

```bash
.venv311/bin/python -m pytest tests/test_server_web_projects.py::TestExportBundle -v
```

- [ ] **Step 5: 提交**

```bash
git add iims_server/web/routes_projects.py tests/test_server_web_projects.py
git commit -m "feat: 批量配置导出路由（POST /projects/export/bundle）"
```

## Task 3: 前端 — 项目详情页导出模态框

**Files:**
- Modify: `iims_server/web/templates/project_detail.html`

- [ ] **Step 1: 在概览卡片底部添加"导出配置"按钮**

在概览卡片的 `<p>` 链接区域之后（约第 24 行后），添加导出按钮：

```html
<p>
  <a class="button" href="#" onclick="openExportModal('{{ project.slug }}'); return false;">导出配置</a> ·
  <a href="/projects/{{ project.slug }}/targets">HTTP 检查项</a> ·
  <a href="/projects/{{ project.slug }}/instances">数据库实例</a> ·
  <a href="/projects/{{ project.slug }}/monitoring">主机监控</a> ·
  <a href="/projects/{{ project.slug }}/reports">历史报告</a>
</p>
```

- [ ] **Step 2: 添加模态框 HTML**

在 `</main>` 之前（`{% endblock %}` 之前），添加模态框：

```html
{# 配置导出模态框 #}
<div id="exportModal" class="modal" style="display:none;">
  <div class="modal-content card">
    <h2>导出配置包</h2>
    <form id="exportForm" onsubmit="return doExport(event)">
      <label class="field">
        <span>口令（必填，不进日志/不落盘）</span>
        <input type="password" id="exportPassphrase" required autocomplete="new-password">
      </label>
      <label class="check">
        <input type="checkbox" id="exportIncludeSecrets" checked> 包含密码（勾选后导出的包可还原全部凭据）
      </label>
      <div id="exportSummary" class="muted"></div>
      <p>
        <button type="submit" class="btn primary">确认导出</button>
        <button type="button" class="btn" onclick="closeExportModal()">取消</button>
      </p>
    </form>
  </div>
</div>

<script>
let currentExportSlug = '';

function openExportModal(slug) {
  currentExportSlug = slug;
  document.getElementById('exportSummary').textContent =
    '将导出项目「' + document.querySelector('h1').textContent + '」的配置（' +
    '{{ targets }} 个 HTTP 检查项，{{ instances }} 个数据库实例）';
  document.getElementById('exportModal').style.display = 'block';
  document.getElementById('exportPassphrase').value = '';
}

function closeExportModal() {
  document.getElementById('exportModal').style.display = 'none';
}

async function doExport(event) {
  event.preventDefault();
  const passphrase = document.getElementById('exportPassphrase').value;
  const includeSecrets = document.getElementById('exportIncludeSecrets').checked ? '1' : '';
  const csrfToken = document.querySelector('input[name="csrf_token"]').value;

  const resp = await fetch('/projects/' + currentExportSlug + '/export/bundle', {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: 'passphrase=' + encodeURIComponent(passphrase) +
          '&include_secrets=' + encodeURIComponent(includeSecrets) +
          '&csrf_token=' + encodeURIComponent(csrfToken),
  });

  if (resp.status === 200) {
    const body = await resp.json();
    // 触发浏览器下载
    const blob = new Blob([body.data], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = body.filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    closeExportModal();
  } else {
    alert('导出失败，请检查口令后重试');
  }
  return false;
}
</script>
```

- [ ] **Step 3: 添加模态框 CSS**（如果 `app.css` 中还没有 `.modal` 样式）

检查 `iims_server/web/static/app.css`，如果没有 `.modal` 相关样式，添加：

```css
.modal {
  position: fixed; top: 0; left: 0; width: 100%; height: 100%;
  background: rgba(0,0,0,0.5); z-index: 1000;
  display: flex; align-items: center; justify-content: center;
}
.modal-content {
  max-width: 500px; width: 90%;
}
```

- [ ] **Step 4: 冒烟测试验证页面渲染**

```bash
.venv311/bin/python scripts/smoke_server.py
```

确认页面正常渲染，没有 Jinja2 模板错误。

- [ ] **Step 5: 提交**

```bash
git add iims_server/web/templates/project_detail.html iims_server/web/static/app.css
git commit -m "feat: 项目详情页导出配置模态框（前端）"
```

## Task 4: 前端 — 项目列表页批量导出

**Files:**
- Modify: `iims_server/web/templates/projects.html`

- [ ] **Step 1: 在项目列表行添加复选框**

修改 `projects.html`，在每个项目行的 `<td>` 前添加复选框：

```html
{# 在列表表格中，每行的第一个 td 添加复选框 #}
<td><input type="checkbox" class="project-select" data-slug="{{ project.slug }}"></td>
<td>{{ project.name }}</td>
...
```

- [ ] **Step 2: 添加"导出选中项目"按钮**（默认隐藏）

在列表表格上方添加：

```html
<div id="exportBatchBar" style="display:none;">
  <span id="exportCount"></span> 个项目已选中。
  <button class="btn" onclick="openBatchExportModal()">导出选中项目</button>
</div>
```

- [ ] **Step 3: 添加批量导出模态框**（复用详情页的模态框结构，但改为批量模式）

在 `</main>` 之前添加：

```html
<div id="batchExportModal" class="modal" style="display:none;">
  <div class="modal-content card">
    <h2>批量导出配置包</h2>
    <form id="batchExportForm" onsubmit="return doBatchExport(event)">
      <label class="field">
        <span>口令（必填，不进日志/不落盘）</span>
        <input type="password" id="batchPassphrase" required autocomplete="new-password">
      </label>
      <label class="check">
        <input type="checkbox" id="batchIncludeSecrets" checked> 包含密码
      </label>
      <div id="batchSummary" class="muted"></div>
      <p>
        <button type="submit" class="btn primary">确认导出</button>
        <button type="button" class="btn" onclick="closeBatchExportModal()">取消</button>
      </p>
    </form>
  </div>
</div>

<script>
// 列表页的导出逻辑（与详情页模态框独立）
function updateExportBar() {
  const checkboxes = document.querySelectorAll('.project-select:checked');
  const bar = document.getElementById('exportBatchBar');
  if (checkboxes.length > 0) {
    bar.style.display = 'block';
    document.getElementById('exportCount').textContent = checkboxes.length;
  } else {
    bar.style.display = 'none';
  }
}

function openBatchExportModal() {
  const checkboxes = document.querySelectorAll('.project-select:checked');
  const slugs = Array.from(checkboxes).map(cb => cb.dataset.slug);
  document.getElementById('batchSummary').textContent =
    '将导出 ' + slugs.length + ' 个项目的配置';
  document.getElementById('batchExportModal').style.display = 'block';
  document.getElementById('batchPassphrase').value = '';
}

function closeBatchExportModal() {
  document.getElementById('batchExportModal').style.display = 'none';
}

async function doBatchExport(event) {
  event.preventDefault();
  const checkboxes = document.querySelectorAll('.project-select:checked');
  const slugs = Array.from(checkboxes).map(cb => cb.dataset.slug);
  const passphrase = document.getElementById('batchPassphrase').value;
  const includeSecrets = document.getElementById('batchIncludeSecrets').checked ? '1' : '';
  const csrfToken = document.querySelector('input[name="csrf_token"]').value;

  const resp = await fetch('/projects/export/bundle', {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: 'slugs=' + encodeURIComponent(slugs.join(',')) +
          '&passphrase=' + encodeURIComponent(passphrase) +
          '&include_secrets=' + encodeURIComponent(includeSecrets) +
          '&csrf_token=' + encodeURIComponent(csrfToken),
  });

  if (resp.status === 200) {
    const body = await resp.json();
    const blob = new Blob([body.data], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = body.filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    closeBatchExportModal();
    // 取消所有勾选
    checkboxes.forEach(cb => cb.checked = false);
    updateExportBar();
  } else {
    alert('导出失败，请检查口令后重试');
  }
  return false;
}

// 监听复选框变化
document.addEventListener('change', function(e) {
  if (e.target.classList.contains('project-select')) {
    updateExportBar();
  }
});
</script>
```

- [ ] **Step 4: 冒烟测试验证页面渲染**

```bash
.venv311/bin/python scripts/smoke_server.py
```

- [ ] **Step 5: 提交**

```bash
git add iims_server/web/templates/projects.html
git commit -m "feat: 项目列表页批量导出（复选框 + 模态框）"
```

## Task 5: 端到端测试 — 导出 → 导入闭环

**Files:**
- Create: `tests/test_server_export_import_loop.py`

- [ ] **Step 1: 编写导出 → 导入完整闭环测试**

```python
"""Task：配置导出 → 重新导入的完整闭环测试。

验证：服务端导出的加密包，可以被服务端正确导入到新项目。
"""

from __future__ import annotations

import json
import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims.core import auth as core_auth
from iims.core import config as core_config
from iims.core import project_bundle as core_bundle
from iims.core import projects as core_projects
from iims_server import db, paths, secretstore
from iims_server.dao import memberships as grants
from iims_server.dao import projects as projects_dao
from iims_server.dao import targets as targets_dao
from iims_server.dao import users as users_dao
from iims_server.dao.scope import all_scope
from tests.conftest import extract_csrf


PASSWORD = "Secret123456"
PP = "导出测试口令-987654"


def test_export_then_import_new_project(server_app, server_admin):
    """导出项目 → 导入为新项目，验证检查项一致。"""
    conn = db.connect(paths.db_file())
    record = core_auth.make_password_record(PASSWORD)
    alice = users_dao.create(conn, username="loop_alice", password_record=record)
    proj = projects_dao.create(all_scope(), conn, name="闭环测试项目")
    targets_dao.create(
        all_scope(), conn, project_id=proj.slug,
        name="闭环HTTP", url="https://loop.example.com", expected_status=200,
    )
    grants.grant(conn, user_id=alice.id, project_id=proj.slug, role_code="project_admin")
    conn.close()

    client = server_app.test_client()
    login_resp = client.post(
        "/login",
        data={"username": "loop_alice", "password": PASSWORD, "csrf_token": ""},
        follow_redirects=False,
    )

    # 导出
    token = extract_csrf(client.get(f"/projects/{proj.slug}").text)
    export_resp = client.post(
        f"/projects/{proj.slug}/export/bundle",
        data={
            "passphrase": PP,
            "include_secrets": "1",
            "csrf_token": token,
        },
    )
    assert export_resp.status_code == 200
    export_body = export_resp.json()

    # 验证导出的包可以被 core 正确读取
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".iims.json", delete=False) as f:
        f.write(export_body["data"].encode("utf-8"))
        bundle_path = f.name

    bundle = core_bundle.read_bundle(bundle_path, passphrase=PP)
    assert len(bundle.projects) == 1
    assert bundle.projects[0].name == "闭环测试项目"
    assert len(bundle.projects[0].targets) == 1
    assert bundle.projects[0].targets[0].name == "闭环HTTP"

    # 通过服务端导入 API 重新导入（需要超管权限）
    admin_client = server_app.test_client()
    import_resp = admin_client.post("/projects/import", files={
        "file": (export_body["filename"], export_body["data"].encode("utf-8"), "application/json"),
    }, data={"passphrase": PP})
    # 303 到预览页
    assert import_resp.status_code == 303
    preview_url = import_resp.headers.get("location", "")
    assert "/projects/import/" in preview_url

    # 从预览页获取 token 并应用
    import_token = preview_url.split("/")[-1]
    apply_resp = admin_client.post(
        f"/projects/import/{import_token}",
        data={
            "passphrase": PP,
            "csrf_token": extract_csrf(admin_client.get(preview_url).text),
            "mode:" + bundle.projects[0].project_id: "new",
            "confirm": "",  # 非覆盖模式不需要确认
        },
    )
    assert apply_resp.status_code == 303  # 重定向到项目列表

    conn = db.connect(paths.db_file())
    imported_proj = projects_dao.get(all_scope(), conn, bundle.projects[0].project_id)
    assert imported_proj is not None
    imported_targets = targets_dao.list_for_project(
        all_scope(), conn, imported_proj.slug
    )
    assert len(imported_targets) == 1
    assert imported_targets[0]["name"] == "闭环HTTP"
    conn.close()


def test_export_without_secrets_strips_password(server_app, server_admin):
    """不包含密码的导出包，导入后数据库实例没有 password 字段。"""
    conn = db.connect(paths.db_file())
    record = core_auth.make_password_record(PASSWORD)
    alice = users_dao.create(conn, username="no_secret_alice", password_record=record)
    proj = projects_dao.create(all_scope(), conn, name="不含密码项目")
    targets_dao.create(
        all_scope(), conn, project_id=proj.slug,
        name="HTTP", url="https://example.com", expected_status=200,
    )
    from iims_server.dao import instances as instances_dao
    instances_dao.create(
        all_scope(), conn, project_id=proj.slug,
        name="DB", kind="mysql", host="127.0.0.1", port=3306,
        username="root", password="secret123", database="testdb",
    )
    grants.grant(conn, user_id=alice.id, project_id=proj.slug, role_code="project_admin")
    conn.close()

    client = server_app.test_client()
    login_resp = client.post(
        "/login",
        data={"username": "no_secret_alice", "password": PASSWORD, "csrf_token": ""},
        follow_redirects=False,
    )

    token = extract_csrf(client.get(f"/projects/{proj.slug}").text)
    export_resp = client.post(
        f"/projects/{proj.slug}/export/bundle",
        data={
            "passphrase": PP,
            "include_secrets": "",  # 不包含密码
            "csrf_token": token,
        },
    )
    body = export_resp.json()
    envelope = json.loads(body["data"])

    # 验证导出的包中数据库实例没有 password 字段
    project_entry = envelope["projects"][0]
    for inst in project_entry.get("db_instances") or []:
        assert "password" not in inst
```

- [ ] **Step 2: 运行测试验证**

```bash
.venv311/bin/python -m pytest tests/test_server_export_import_loop.py -v
```

- [ ] **Step 3: 提交**

```bash
git add tests/test_server_export_import_loop.py
git commit -m "test: 导出 → 导入完整闭环测试"
```

## Task 6: 集成验证与清理

- [ ] **Step 1: 运行全部相关测试**

```bash
.venv311/bin/python -m pytest tests/test_server_web_projects.py tests/test_server_export_import_loop.py -v
```

- [ ] **Step 2: 运行冒烟测试**

```bash
.venv311/bin/python scripts/smoke_server.py
```

- [ ] **Step 3: 确认无 Qt 导入违规**

```bash
grep -rnE "^\s*(import\s+([A-Za-z0-9_.]+,\s*)*(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+iims\s+import\s+(\(|(ui|main)\b))" \
  iims/core/ iims_server/ --include=*.py
```

应为空输出。

- [ ] **Step 4: 最终提交**

```bash
git add -A
git commit -m "feat: 服务器版项目配置导出功能（单/批量 + 口令选项 + 前端模态框）"
```

---

## Self-Review

### Spec coverage check:

| Spec 要求 | 实现任务 |
| --- | --- |
| 单项目导出（项目详情页） | Task 1 (路由) + Task 3 (前端模态框) |
| 多项目批量导出（列表页） | Task 2 (路由) + Task 4 (前端复选框+模态框) |
| 口令选项（含密码/不含密码） | Task 1, 2 (路由参数) + Task 3, 4 (前端复选框) |
| 浏览器直接下载（不落盘） | Task 3, 4 (Blob + download) |
| 权限 `EDIT_PROJECT` | Task 1, 2 (`_REQUIRE_EDIT`) |
| 审计记录 `export_bundle` | Task 1, 2 (`audit_dao.record`) |
| 口令不进日志/不落盘 | Task 3, 4 (JavaScript 内存处理) |

### Placeholder scan:
- 所有代码块都是完整可执行的，没有 "TBD" / "TODO" / "类似 Task N" 等占位符。
- `_payload_has_secrets` 辅助函数已在 Task 1 中定义，Task 2 复用同一模块级函数。

### Type consistency:
- 两条路由都使用 `Form` 参数类型（`passphrase`, `include_secrets`, `csrf_token`, `slugs`）。
- 都返回 `JSONResponse`，格式一致（`{data, filename}`）。
- 前端都使用 `fetch` + `Blob` + `<a download>` 触发下载，模式一致。

---

## 实施偏差与代码评审后的修正（2026-09-28 收尾）

计划里的示例代码**不是**最终形态：落地时按"计划服从规格、代码服从既有不变量"调整了若干处，
并在代码评审后修掉两个真实缺陷。记录在此，避免下一个代理照计划重做。

### 相对计划的有意偏离

| 偏离 | 计划写法 | 实际做法 | 理由 |
| --- | --- | --- | --- |
| 批量路由的权限 | 挂 `_REQUIRE_EDIT`（`deps.require_project`） | 门外能力检查 + 逐 slug `rbac.can()` | 该依赖只从 `request.path_params` 取 `project_id`，本路由没有该路径参数 ⇒ 硬挂会 500 |
| payload 来源 | 直接调 `core_bundle.build_payload` | 新增 `iims_server/bundle_export.py` 从**表**读 | core 那版读磁盘 JSON，服务端不写那些文件 ⇒ 会静默导出**空包** |
| 出包入口 | 调私有 `core_bundle._seal` + 复制 `_payload_has_secrets` | core 新增公开 `seal_envelope()` | 私有 API + 重复实现，`contains_secrets` 的判定只应有一处 |
| 「包含密码」默认值 | `checked`（默认勾选） | 落地时漏了 `checked`，**本次已补回** | spec §4.1 明确"默认勾选"；漏掉会让默认导出静默丢掉全部口令与 webhook |
| 模态框摘要 | Task 3/4 的 `exportSummary` / 选中计数 | 落地时未实现，**本次已补** | spec §4.3 要求"项目摘要仅显示计数" |
| 模态框代码位置 | 两个模板各写一份 | 抽到 `templates/_export_macro.html` + `static/app.css` | 两份逐字复制导致每个前端修复都要改两遍（"改用 Content-Type 区分"就发生过） |
| 批量勾选框 | `name="project-slug"` | 去掉 `name`，只提交隐藏的 `slugs` | 每勾一个多一个字段，Starlette `max_fields=1000` 会在近千项目时报 400 |

### 评审后修掉的两个真实缺陷

1. **overwrite 导入静默毁掉本地主机状态（数据丢失）**。旧实现"先删光 `host_assets` 再重建"：
   删资产会显式删 `host_metrics`，并由外键级联删 `host_credential_override` 与 `host_agent`；
   而导入备份**不含**后两张表 ⇒ 不可恢复。触发条件很常见：桌面端 / CLI 的包没有 `host_assets`
   键，旧代码把"键缺失"与"空列表"当成同一件事。修法 = `hosts_known` 存在性语义 +
   `host_dao.replace_assets()`（单事务、只删包外资产、不删指标）+ 备份补两张表。
   回归用例在 `tests/test_server_bundle_roundtrip.py::TestOverwriteImportPreservesHostState`。
2. **失败被当成成功，下载一个名为 `undefined` 的文件**。前端只按 Content-Type 判别，而
   FastAPI 对 `HTTPException`（CSRF 400 等）回的**也是 JSON**，与成功响应同类型不同形状。
   修法 = 前端同时校验 `resp.ok` 与 `data.data`/`data.filename`；服务端对 XHR 失败回
   `400 + {"error": …}`（见 `routes_projects._export_error`）。用例在
   `tests/test_server_web_export.py::TestExportFailureContract`。

### 顺带关闭的守卫缺口

- `export_bundle` 已进 `tests/test_server_audit_secrets.py::DETAIL_KEYS`，两条导出路由都在
  `_run_every_write` 里真的走一遍（导出用的口令也进了全表密文扫描的明文清单）。
- 两条路由的 `detail` **键集合完全相同**（单项目是一个元素的 `slugs` 列表）。
- 新增：CSRF 400（两条路由）、混合权限批量导出、密钥不可读、重复 slug 去重、超上限、
  模态框渲染契约（默认勾选 / 摘要 / CSRF 非空）。
