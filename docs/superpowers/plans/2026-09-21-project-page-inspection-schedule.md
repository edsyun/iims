# 项目页「定时巡检」设置卡片 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在项目页 `/projects/{slug}` 上新增一张「定时巡检」卡片，能配置并查看那份"到点跑一键巡检（HTTP + 数据库 + 主机）"的调度配置——与主机监控页那张卡共用同一份配置、同一个写入端点。

**Architecture:** 纯"挪入口"，不动数据模型与调度器。卡片 markup 抽成一个 Jinja 宏供两页共用；视图上下文复用 `routes_monitoring.schedule_view`（把私有函数提升为公开并导出）；保存路由增加 `next_target` 闭集白名单决定回跳哪一页。**不新增路由、不新增字段、不改 DAO、不改 scheduler。**

**Tech Stack:** FastAPI + Jinja2 服务端渲染 + SQLite（`iims_server/web/`）；测试用 pytest + Starlette TestClient（全离线，不连真实目标）。

**设计文档:** `docs/superpowers/specs/2026-09-21-project-page-inspection-schedule-design.md`

**环境说明:** 本机**只有 `.venv311`**（`.venv` 不存在），服务端套件一律用 `.venv311/bin/python -m pytest`。跑测试时加 `--ignore=tests/test_ui.py` 可跳过桌面端用例。

---

## 文件结构

| 文件 | 动作 | 职责 |
| --- | --- | --- |
| `iims_server/web/templates/_schedule_macro.html` | 新建 | 「定时任务 / 定时巡检」卡片的**唯一** markup：外层 `<section class="card">` + 表单（开关 / 时刻 / 保存）+ 状态区（上次定时采集 / 上次定时巡检 / 下次预计）。说明段落由调用方用 `{% call %}` 传入（两页措辞不同，且含 `<b>`） |
| `iims_server/web/templates/project_monitoring.html` | 改 | 现有「定时任务」卡片整段换成宏调用（`next_target=monitoring`），文案与行为保持不变 |
| `iims_server/web/templates/project_detail.html` | 改 | 三张结果卡片之后插入同一宏的调用（`next_target=project`，标题「定时巡检」） |
| `iims_server/web/routes_monitoring.py` | 改 | `_schedule_view` → 公开 `schedule_view`（进 `__all__`）；`save_schedule` 增加 `next_target` 并按其决定 303 目标 |
| `iims_server/web/routes_projects.py` | 改 | 导入 `schedule_view`；`_detail_page` 补 `schedule` 上下文；`project_detail` GET 处理 `?schedule=ok|bad` |
| `iims_server/dao/audit.py` | 改 | `set_collect_schedule` 的中文标签改为「设置定时任务（巡检 + 采集）」 |
| `tests/test_server_web_projects.py` | 改 | 新增 6 条项目页用例（渲染 / 保存回跳 / 闭集 / 提示 / viewer / 坏时刻） |
| `docs/dev/server-ops.md`、`docs/dev/v1.0-acceptance-checklist.md`、`AGENTS.md` | 改 | 入口口径同步 |

**不动的文件**（明确写出来，避免顺手改）：`iims_server/migrations.py`（无新列）、`iims_server/dao/projects.py`、`iims_server/scheduler.py`、`iims_server/executor.py`、`iims_server/web/app.py`（无新路由）。

---

## Task 1: 抽出共用宏（监控页行为零变化）

先把 markup 抽出来并让**监控页**用上，用既有用例证明"渲染结果没变"。这样 Task 2 往项目页加同款卡片时，就不存在"两页各写一份"的机会。

**Files:**
- Create: `iims_server/web/templates/_schedule_macro.html`
- Modify: `iims_server/web/templates/project_monitoring.html:1`（加导入）与 `:36-77`（整段替换）
- Test: `tests/test_server_web_monitoring.py`（既有 6 条 schedule 用例，零修改）

- [ ] **Step 1: 先跑一遍基线，确认这 6 条现在是绿的**

Run:
```bash
.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q -k schedule
```
Expected: `6 passed, 118 deselected`

- [ ] **Step 2: 新建宏文件**

Create `iims_server/web/templates/_schedule_macro.html`:

```jinja
{# 定时任务的**唯一** markup：主机监控页与项目页共用。

   两页共用同一份配置（`schedule_enabled` / `schedule_time`），表单也 POST 到**同一个**
   写入端点；`next_target` 只决定保存后回跳哪一页——路由那边按**闭集白名单**判断，
   绝不把用户输入拼进 Location（否则就是开放重定向）。

   说明段落由调用方用 `{% call %}` 传入（两页措辞不同，且里面要有 <b>）：
   宏**不能**把 intro 当字符串参数收——那会被 autoescape 成字面量 <b>。

   ⚠️ 这是**顶层**表单：调用页里任何嵌套都会被 tests/test_server_web_nested_forms.py 抓到。
#}
{% macro schedule_card(title, action, next_target, schedule, can_edit, enable_label) %}
<section class="card">
  <h2>{{ title }}</h2>
  {# 写路由挂的是 EDIT_PROJECT：viewer 渲染出可提交表单只会换来一个 404。
     「上次/下次」是只读信息，放在权限分支**外面**始终显示。 #}
  {% if can_edit %}
  <form method="post" action="{{ action }}" class="form grid-form">
    <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
    <input type="hidden" name="next_target" value="{{ next_target }}">
    <label>
      <input type="checkbox" name="schedule_enabled" value="1" {% if schedule.enabled %}checked{% endif %}>
      {{ enable_label }}
    </label>
    <label>
      执行时刻
      <input type="time" name="schedule_time" value="{{ schedule.time }}" required>
    </label>
    <button type="submit">保存</button>
  </form>
  {% else %}
  <p class="muted">你在该项目里的角色没有编辑权限。</p>
  {% endif %}
  {{ caller() }}
  <p class="muted">
    上次定时采集：
    {% if schedule.last_run_at %}
      {{ schedule.last_run_relative }}（成功 {{ schedule.last_ok }} / 失败 {{ schedule.last_failed }}）
      {% if schedule.last_error %}<br>失败原因：{{ schedule.last_error }}{% endif %}
    {% else %}还没跑过{% endif %}
    <br>上次定时巡检：
    {% if schedule.inspect_last_run_at %}
      <span class="mono">{{ schedule.inspect_last_run_at }}</span>
      {% if schedule.inspect_last_error %}<br>跳过/失败原因：{{ schedule.inspect_last_error }}{% endif %}
    {% else %}还没跑过{% endif %}
    {% if schedule.next_run %}<br>下次预计：{{ schedule.next_run.strftime("%Y-%m-%d %H:%M") }}{% endif %}
  </p>
</section>
{% endmacro %}
```

- [ ] **Step 3: 监控页接上宏**

在 `iims_server/web/templates/project_monitoring.html` 第 1 行（`{% extends "base.html" %}`）**之后**加一行导入：

```jinja
{% from "_schedule_macro.html" import schedule_card %}
```

然后把**整个**「定时任务」卡片（今天的 `:36-77`，从第 36 行 `<section class="card">` 起、到第 77 行 `</section>` 止）替换成：

```jinja
{% call schedule_card('定时任务', '/projects/' ~ project.slug ~ '/monitoring/schedule', 'monitoring', schedule, can_edit, '启用每天定时任务') %}
  <p class="muted">
    每天到点各跑一次：<b>一键巡检</b>（HTTP + 数据库 + 主机，产出一份合并报告）与
    <b>主机采集</b>（14 个 OS 指标）。服务器在预定时刻没运行就<b>跳过那一次</b>（不补跑）。
    执行器正忙（有手工巡检在跑）时，那一轮**跳过**并把原因记在下面。
  </p>
{% endcall %}
```

（说明段落逐字照抄原文，**连 `**跳过**` 那两个星号也不动**——这是纯重构，不夹带文案修正。）

- [ ] **Step 4: 跑既有用例，确认渲染与写行为都没变**

Run:
```bash
.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q -k schedule
```
Expected: `6 passed, 118 deselected`（与 Step 1 完全一致）

再跑一次嵌套表单与表单数护栏：

```bash
.venv311/bin/python -m pytest tests/test_server_web_nested_forms.py -q
```
Expected: 全绿（`max_depth <= 1`、扫描页面数不变）

- [ ] **Step 5: Commit**

```bash
git add iims_server/web/templates/_schedule_macro.html \
        iims_server/web/templates/project_monitoring.html
git commit -m "refactor(web): 定时任务卡片抽成共用 Jinja 宏（监控页零行为变化）"
```

---

## Task 2: `schedule_view` 公开 + 项目页渲染出卡片

**Files:**
- Modify: `iims_server/web/routes_monitoring.py:77`（`__all__`）、`:558`（函数定义）、`:631`（调用点）
- Modify: `iims_server/web/routes_projects.py`（导入 + `_detail_page` 的 render 上下文）
- Modify: `iims_server/web/templates/project_detail.html`（导入宏 + 插入卡片）
- Test: `tests/test_server_web_projects.py`（新增 1 条）

- [ ] **Step 1: 写失败用例**

在 `tests/test_server_web_projects.py` 末尾追加（文件顶部已 import `db` / `paths` / `projects_dao` / `all_scope`，无需新增 import）：

```python
# ---------- 9. 项目页的「定时巡检」设置（与监控页同一份配置） ----------


SCHEDULE_URL = "/projects/%s/monitoring/schedule"


def _schedule_view(slug: str) -> dict:
    """直接读 DAO，绕开页面断言"配置真的落库了"。"""
    conn = db.connect(paths.db_file())
    try:
        return projects_dao.schedule_view(all_scope(), conn, slug)
    finally:
        conn.close()


def test_project_page_has_schedule_card(server_client, world):
    """项目页要能**配**也能**看**定时巡检：表单指向既有的写入端点，`next_target=project` 决定回跳。

    「一键巡检」是手动跑一次，这张卡是同一件事到点自动跑——用户口径"内容和一键巡检一样"。
    """
    _login_as(server_client, "alice", PASSWORD)      # alpha 的项目管理员（有 EDIT_PROJECT）
    page = _detail(server_client, world["alpha"])
    assert page.status_code == 200
    assert "定时巡检" in page.text
    assert 'action="/projects/%s/monitoring/schedule"' % world["alpha"] in page.text
    assert 'name="next_target" value="project"' in page.text
    # 只读状态区（在权限分支之外，viewer 也看得到）
    assert "上次定时巡检" in page.text
    assert "上次定时采集" in page.text
```

- [ ] **Step 2: 跑它，确认按预期失败**

Run:
```bash
.venv311/bin/python -m pytest tests/test_server_web_projects.py -q -k schedule_card
```
Expected: FAIL —— `assert 'action="/projects/…/monitoring/schedule"' in page.text`（项目页还没有这张卡）

- [ ] **Step 3: 把 `_schedule_view` 提升为公开的 `schedule_view`**

`iims_server/web/routes_monitoring.py`：

1. 第 77 行：`__all__ = ["router"]` → `__all__ = ["router", "schedule_view"]`
2. 第 558 行的函数定义改成公开并把 docstring 补一句用途：

```python
def schedule_view(scope: Scope, conn: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    """「定时任务」卡片的上下文：配置 + 上次结果 + 下次预计（**不含任何密文**）。

    主机监控页与项目页**共用**这一份计算（`routes_projects` 直接导入它）：
    两处显示的是同一份配置，各算一份迟早会出现"两页数字不一样"。
    """
    view = projects_dao.schedule_view(scope, conn, project_id)
    # 页面显示**相对时间**，不直接印 `now_text()` 的存储表示（`...T...+08:00`）：
    # 同页的"上次采集"就是这么渲染的（`last_collected`）。空串/坏值由 `_relative_time`
    # 统一回 `"—"`；原始值仍留在 `view["last_run_at"]`，测试与其它调用方照旧可用。
    view["last_run_relative"] = _relative_time(view["last_run_at"])
    view["next_run"] = (
        scheduler.next_run_at(view["time"], datetime.now().astimezone())
        if view["enabled"]
        else None
    )
    return view
```

3. 第 631 行的调用点：`schedule=_schedule_view(scope, conn, project.slug),` → `schedule=schedule_view(scope, conn, project.slug),`

- [ ] **Step 4: 项目页拿到 `schedule` 上下文**

`iims_server/web/routes_projects.py`：

1. 在 `from .rendering import render` **之后**加一行（跨路由模块导入的先例：本文件已从 `routes_bundle` 导入 `imported_summary`）：

```python
# 「定时任务」卡片的视图计算与监控页**共用一份**（`routes_monitoring` 拥有它，`__all__` 已导出）：
# 两页显示同一份配置，各算一份迟早会漂移。
from .routes_monitoring import schedule_view
```

2. `_detail_page` 的 `render(...)` 调用里，在 `**_run_cards_context(scope, conn, project.slug),` **之前**插入一行：

```python
        schedule=schedule_view(scope, conn, project.slug),
```

- [ ] **Step 5: 项目页插入卡片**

`iims_server/web/templates/project_detail.html`：

1. 第 2 行之后加导入：

```jinja
{% from "_schedule_macro.html" import schedule_card %}
```

2. 在 `{{ host_card(...) }}` 调用（第 37–38 行）**之后**、第 40 行的 `{# 数据库结构对比（只读）… #}` 注释**之前**插入：

```jinja
{# 定时巡检：与上面「一键巡检」是**同一件事**（HTTP + 数据库 + 主机，一份合并报告），
   只是到点自动跑。配置与监控页那张卡是同一份（`schedule_enabled` / `schedule_time`），
   POST 也打同一个写入端点；`next_target=project` 让保存后回到本页而不是跳到监控页。 #}
{% call schedule_card('定时巡检', '/projects/' ~ project.slug ~ '/monitoring/schedule', 'project', schedule, can_edit, '启用每天定时巡检') %}
  <p class="muted">
    每天到点自动跑一次<b>一键巡检</b>（HTTP + 数据库 + 主机，产出一份合并报告）；
    同一时刻也跑一次<b>主机采集</b>（14 个 OS 指标）。服务器在预定时刻没运行就
    <b>跳过那一次</b>（不补跑）；执行器正忙（有手工巡检在跑）时那一轮<b>跳过</b>并把原因记在下面。
  </p>
{% endcall %}
```

- [ ] **Step 6: 跑用例**

Run:
```bash
.venv311/bin/python -m pytest tests/test_server_web_projects.py -q -k schedule_card
```
Expected: `1 passed`

再确认没把别的页面弄坏（项目页新增了一个 form，嵌套扫描与隔离用例都要看）：

```bash
.venv311/bin/python -m pytest tests/test_server_web_projects.py tests/test_server_web_nested_forms.py tests/test_server_projects_isolation.py -q
```
Expected: 全绿

- [ ] **Step 7: Commit**

```bash
git add iims_server/web/routes_monitoring.py iims_server/web/routes_projects.py \
        iims_server/web/templates/project_detail.html tests/test_server_web_projects.py
git commit -m "feat(web): 项目页新增「定时巡检」卡片（复用监控页的调度配置与写入端点）"
```

---

## Task 3: `next_target` 回跳闭集 + 项目页结果提示

**Files:**
- Modify: `iims_server/web/routes_monitoring.py:1631-1680`（`save_schedule`）
- Modify: `iims_server/web/routes_projects.py:435-447`（`project_detail` GET）
- Test: `tests/test_server_web_projects.py`（新增 5 条）

- [ ] **Step 1: 写失败用例**

在 `tests/test_server_web_projects.py` 的 SCHEDULE 段（`test_project_page_has_schedule_card` 之后）追加：

```python
def _schedule_audits(slug: str) -> list[str]:
    conn = db.connect(paths.db_file())
    try:
        return [
            row["action"]
            for row in conn.execute(
                "SELECT action FROM audit_log WHERE project_id = ? ORDER BY id", (slug,)
            )
        ]
    finally:
        conn.close()


def test_project_page_schedule_post_saves_and_returns_to_project(server_client, world):
    """从项目页保存：配置真的落库、审计一条、303 回**项目页**（不是监控页）。"""
    _login_as(server_client, "alice", PASSWORD)
    slug = world["alpha"]
    response = server_client.post(
        SCHEDULE_URL % slug,
        data={
            "csrf_token": _csrf(server_client),
            "schedule_enabled": "1",
            "schedule_time": "06:30",
            "next_target": "project",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/projects/{slug}?schedule=ok"

    view = _schedule_view(slug)
    assert view["enabled"] is True
    assert view["time"] == "06:30"
    assert "set_collect_schedule" in _schedule_audits(slug)


@pytest.mark.parametrize(
    "next_target", ["https://evil.example/x", "monitoring", "PROJECT", ""]
)
def test_schedule_redirect_target_is_a_closed_set(server_client, world, next_target):
    """回跳目标**只认 `project` 字面量**：其余（含外部 URL）一律回落到监控页。

    开放重定向的判据是"响应里绝不出现输入"——所以断言 Location **精确等于**监控页地址，
    而不是"不含 evil"（后者会被 `/monitoring?next=https://evil…` 这种形态骗过）。
    """
    _login_as(server_client, "alice", PASSWORD)
    slug = world["alpha"]
    data = {"csrf_token": _csrf(server_client), "schedule_enabled": "1", "schedule_time": "06:30"}
    if next_target:
        data["next_target"] = next_target
    response = server_client.post(SCHEDULE_URL % slug, data=data, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == f"/projects/{slug}/monitoring?schedule=ok"


def test_project_page_shows_schedule_result_messages(server_client, world):
    """`?schedule=ok` / `?schedule=bad` 各自给一句中文（闭集，未知值不显示任何提示）。"""
    _login_as(server_client, "alice", PASSWORD)
    slug = world["alpha"]
    ok = _detail(server_client, slug, params={"schedule": "ok"})
    assert "定时巡检配置已保存" in ok.text

    bad = _detail(server_client, slug, params={"schedule": "bad"})
    assert "HH:MM" in bad.text

    nothing = _detail(server_client, slug, params={"schedule": "whatever"})
    assert "定时巡检配置已保存" not in nothing.text
    assert "HH:MM" not in nothing.text


def test_project_page_schedule_post_rejects_bad_time(server_client, world):
    """坏时刻：303 回项目页带 `?schedule=bad`，且**不落库、不写审计**（与监控页同口径）。"""
    _login_as(server_client, "alice", PASSWORD)
    slug = world["alpha"]
    response = server_client.post(
        SCHEDULE_URL % slug,
        data={
            "csrf_token": _csrf(server_client),
            "schedule_enabled": "1",
            "schedule_time": "25:99",
            "next_target": "project",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/projects/{slug}?schedule=bad"

    view = _schedule_view(slug)
    assert view["enabled"] is False, "坏时刻不准落库"
    assert view["time"] == "02:00", "坏时刻不准覆盖既有时刻"
    assert "set_collect_schedule" not in _schedule_audits(slug), "没发生的配置变更不该留审计"


def test_project_page_schedule_form_hidden_from_viewer(server_client, world):
    """viewer：项目页照常能看（状态区在权限分支之外），但**没有**可提交的表单。"""
    _login_as(server_client, "bob", PASSWORD)        # beta 的只读访客
    page = _detail(server_client, world["beta"])
    assert page.status_code == 200
    assert f"/projects/{world['beta']}/monitoring/schedule" not in page.text
    assert "上次定时巡检" in page.text
```

- [ ] **Step 2: 跑它们，确认按预期失败**

Run:
```bash
.venv311/bin/python -m pytest tests/test_server_web_projects.py -q -k "schedule"
```
Expected: `test_project_page_schedule_post_saves_and_returns_to_project` FAIL（`Location` 现在是 `/monitoring?schedule=ok`）；`test_project_page_shows_schedule_result_messages` FAIL（项目页还没有提示）；`test_project_page_schedule_post_rejects_bad_time` FAIL（现在坏时刻是 200 原地重渲染监控页）

- [ ] **Step 3: `save_schedule` 增加 `next_target` 与两条分流**

`iims_server/web/routes_monitoring.py` 的 `save_schedule`：

1. 形参加一个（放在 `schedule_time` 之后、`csrf_token` 之前）：

```python
    next_target: str = Form(""),
```

2. docstring 补一段：

```python
    ``next_target`` 决定**保存后回跳哪一页**（项目页的卡片传 `"project"`）：闭集白名单，
    只做等值判断——**绝不把用户传来的值拼进 `Location`**（那是开放重定向）。
    未知 / 缺省（老表单没有这个字段）一律回落到监控页，行为与今天一致。
```

3. 坏时刻分支（`if not projects_dao.SCHEDULE_TIME_RE.match(time_text):` 那一段）改成：

```python
    if not projects_dao.SCHEDULE_TIME_RE.match(time_text):
        # DAO 的 `set_schedule_config` 同样校验（纵深防御）：路由这层先挡，是为了给用户
        # 中文说明并**不落库**，而不是让越界的坏值落库成"开着但永不触发"。
        #
        # 从项目页提交时**不能**在这里原地渲染项目页：`routes_projects` 要导入本模块的
        # `schedule_view`，反向导入就成了模块级循环导入。所以回跳项目页并带 `?schedule=bad`，
        # 由项目页用自己的错误区显示（**不回显用户输入**）。
        if next_target == "project":
            return _redirect(f"/projects/{project_id}?schedule=bad")
        return _list_page(
            request, conn, scope, project,
            error=f"时刻格式必须是 HH:MM（24 小时制）：{time_text}",
        )
```

4. 末尾的 `return _redirect(f"/projects/{project_id}/monitoring?schedule=ok")` 改成：

```python
    if next_target == "project":
        return _redirect(f"/projects/{project_id}?schedule=ok")
    return _redirect(f"/projects/{project_id}/monitoring?schedule=ok")
```

- [ ] **Step 4: `project_detail` GET 处理 `?schedule=`**

`iims_server/web/routes_projects.py` 的 `project_detail` 整段替换成：

```python
@router.get("/projects/{project_id}", dependencies=_REQUIRE_VIEW)
def project_detail(
    request: Request,
    project_id: str,
    schedule: str = "",
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """详情页（``VIEW_REPORTS``）。越权/不存在都由依赖或下面这一行收敛成同一个 404 页。

    ``?schedule=`` 是**保存定时巡检后的回跳标记**（`save_schedule` 只写 `ok` / `bad`
    两个字面量）。它是闭集：未知值什么提示都不显示，也**不回显**查询串里的内容。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    message = error = ""
    if schedule == "ok":
        message = "定时巡检配置已保存（同一时刻也会跑主机采集）"
    elif schedule == "bad":
        error = "时刻格式必须是 HH:MM（24 小时制），请重新填写，配置未保存"
    return _detail_page(request, conn, scope, project, error=error, message=message)
```

- [ ] **Step 5: 跑用例**

Run:
```bash
.venv311/bin/python -m pytest tests/test_server_web_projects.py -q -k "schedule"
```
Expected: `9 passed` = 1 条渲染 + 1 条保存 + 4 条参数化闭集 + 1 条提示 + 1 条坏时刻 + 1 条 viewer（`-k schedule` 全部命中）

再跑监控页那 6 条，确认 `next_target` 缺省路径没变：

```bash
.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q -k schedule
```
Expected: `6 passed, 118 deselected`

- [ ] **Step 6: Commit**

```bash
git add iims_server/web/routes_monitoring.py iims_server/web/routes_projects.py \
        tests/test_server_web_projects.py
git commit -m "feat(web): 定时巡检保存后回跳项目页（next_target 闭集，坏时刻不落库）"
```

---

## Task 4: 审计标签与文档同步

**Files:**
- Modify: `iims_server/dao/audit.py:102`
- Modify: `docs/dev/server-ops.md:289-291`、`docs/dev/v1.0-acceptance-checklist.md:121` 与 `:132`、`AGENTS.md`（§4 巡检那段）
- Test: `tests/test_server_audit_labels.py`（既有守卫）

- [ ] **Step 1: 改审计标签**

`iims_server/dao/audit.py` 第 102 行：

```python
    "set_collect_schedule": "设置定时任务（巡检 + 采集）",
```

（现在两个页面的同一个写入点都指向"巡检 + 采集"这件事，标签只提"采集"会让人以为巡检不在其中。`action` 键名**不改**——它是历史审计行的稳定标识。）

- [ ] **Step 2: 跑审计标签守卫**

Run:
```bash
.venv311/bin/python -m pytest tests/test_server_audit_labels.py -q
```
Expected: 全绿

- [ ] **Step 3: `docs/dev/server-ops.md` §7.8.5**

把「怎么开」那一条改成：

```markdown
- **怎么开**：**两个入口、同一份配置**——项目页的「**定时巡检**」卡片，或项目 →「主机监控」页的
  「定时任务」卡片；勾启用 + 选时刻（`HH:MM`，服务器本地时区）即可。
  只有该项目管理员（`project_admin`）能改；改动记 `audit_log`（`set_collect_schedule`）。
```

- [ ] **Step 4: `docs/dev/v1.0-acceptance-checklist.md`**

第 121 行（第 6 步）改成：

```markdown
6. **定时任务**：在**项目页**的「定时巡检」卡片（或监控页的「定时任务」卡片，同一份配置）勾选启用 + 设定时刻（如 `07:30`）。**同一个时刻会跑两件事**：一键巡检（HTTP+数据库+主机，产出一份合并报告）与主机指标采集。
```

第 132 行（每日检查表里那行）的"怎么看"列改成：

```markdown
| **定时巡检跑了** | 项目页「定时巡检」卡片：**上次定时巡检** | 有今天的日期；若显示"跳过/失败原因"，记录下来（见 §2.4） |
```

- [ ] **Step 5: `AGENTS.md` §4**

在「**同一个时刻也跑一轮「一键巡检」**」那段之后（讲 last-run 各记各的、串台那句之后）补一句：

```markdown
  配置入口有**两个、同一份配置**：项目页的「**定时巡检**」卡片与主机监控页的「定时任务」卡片
  （同一个 `POST /projects/{id}/monitoring/schedule` 写入点，卡片 markup 抽在
  `web/templates/_schedule_macro.html` 里共用；项目页表单带 `next_target=project` 决定保存后回跳）。
```

- [ ] **Step 6: Commit**

```bash
git add iims_server/dao/audit.py docs/dev/server-ops.md \
        docs/dev/v1.0-acceptance-checklist.md AGENTS.md
git commit -m "docs(schedule): 定时任务的入口口径同步（项目页 + 监控页同一份配置）"
```

---

## Task 5: 全量回归（出口）

- [ ] **Step 1: 服务端全套**

Run:
```bash
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py
```
Expected: 全绿（今天基线是 **1738 passed** 量级；本次新增 9 条项目页用例，数量只增不减）。**任何失败都要处理，不许跳过。**

- [ ] **Step 2: 提交前自检（AGENTS.md §2 第 1 条：`core`/`iims_server` 不许 import Qt）**

Run:
```bash
grep -rnE "^\s*(import\s+([A-Za-z0-9_.]+,\s*)*(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+iims\s+import\s+(\(|(ui|main)\b))" \
  iims/core/ iims_server/ --include=*.py
```
Expected: 空输出

- [ ] **Step 3: 工作区干净**

Run:
```bash
git status --short
```
Expected: 只剩本来就有的未跟踪目录 `?? docs/exports/`

- [ ] **Step 4: 不 push**（等用户看过再决定是否 `git push origin develop`）

---

## 验收判据（做完这几条才算完成）

1. 项目页 `/projects/{slug}` 上能看到「定时巡检」卡片，含开关 + 时刻 + 保存，以及
   启用状态、上次定时巡检、上次定时采集、下次预计。
2. 在该卡片保存后**留在项目页**并看到「定时巡检配置已保存」；监控页那张卡保存后仍回监控页。
3. 两个入口改的是**同一份配置**（改一处，另一页刷新即见）。
4. 回跳目标不接受用户输入（`Location` 只能是两个字面量之一）。
5. viewer 在项目页看得到状态、看不到表单；越权 POST 仍是 404。
6. 全量服务端套件全绿。

---

## 回修 1（执行期发现，Task 5 全量回归抓出来的两条）

1. **宏里的 `csrf_token` 渲染成了空串**（`test_server_inspection.py::test_project_page_forms_carry_non_empty_csrf`
   红）。根因：`{% from "…" import … %}` 导入的宏**默认不带上下文**，宏体里写 `{{ csrf_token }}`
   解析成 Undefined ⇒ 空串；而且**漏传实参也不会报错**（同样是空串）。
   修法：`csrf_token` 作为**第 7 个必填实参**传入（与隔壁 `_run_status_macro.html` 同款），
   两个调用页各传一次；并在 `test_schedule_card_renders`（监控页）补一条"这个表单的 csrf 非空"断言
   ——项目页那条既有守卫只覆盖项目页。已用**变异验证**：把监控页调用点的实参删掉，新断言当场红。
2. **`test_server_report_merge.py::test_all_cards_reflect_the_same_one_click_run` 红**：它手工拼上下文
   直接渲染 `project_detail.html`，模板新增 `schedule` 变量后 `schedule.enabled` 触发 UndefinedError。
   修法：把 `schedule=routes_monitoring.schedule_view(all_scope(), conn, project.slug)` 加进那次 render，
   **用生产那份计算**而不是手搓 dict（手搓的会随视图形状变化而失效）。

## 回修 2（超出计划但必要：浏览器车道补一条真机用例）

计划只写了 HTTP 层（TestClient）用例。实际执行时在 `tests/browser/test_server_projects.py`
加了一条 `test_schedule_card_saves_and_returns_to_project`：真 Chromium 里勾选 + 填时刻 + 点保存，
断言落回 `/projects/{slug}?schedule=ok` 且状态回显正确。

理由是**手搓 POST 验不了表单本身**：隐藏域 `next_target`、复选框提交的 `value`、
`type="time"` 的取值格式这三样只有真浏览器构造的请求才代表用户实际提交的东西
（浏览器自动化车道存在的意义就是这个，见 `docs/dev/browser-testing.md`）。
时刻取"当前 + 1 小时"：调度器只在 `fire_at ∈ (now-10min, now]` 时触发，所以该用例
不可能在 session 内真的起一轮巡检。

跑法：`.venv311/bin/python -m pytest tests/browser/test_server_projects.py -q` → 7 passed。
