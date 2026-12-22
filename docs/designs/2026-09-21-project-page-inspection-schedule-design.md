# 项目页增加「定时巡检」设置卡片（设计）

> 日期：2026-09-21
> 范围：用户口径——「增加整体项目的定时巡检功能的设置，内容和一键巡检一样」。
> 澄清结论：**到点跑什么已经实现**（`scheduler.runs_due` → `executor.start_run`，一轮跑齐
> HTTP + 数据库 + 主机，产出一份合并报告）；缺的只是**入口**——这份配置目前埋在
> 「主机监控」页里，项目页看不到、也改不了。
> 前置：S4 第二篇（定时一键巡检）已落地，`schedule_enabled` / `schedule_time` /
> `inspect_last_run_at` / `inspect_last_error` 已在 v6 / v11 迁移里就位。

---

## 1. 目标与非目标

### 目标

1. **项目页能配**：`/projects/{slug}` 上新增一张「定时巡检」卡片，勾启用 + 选时刻即可保存。
2. **项目页能看**：该卡片同时显示启用状态、上次定时巡检（含跳过/失败原因）、
   上次定时采集（成功/失败台数）与下次预计时刻。
3. **写入点仍然只有一个**：不新增调度字段、不改 DAO、不改 scheduler；两个入口共用
   `projects_dao.set_schedule_config` 与 `POST /projects/{slug}/monitoring/schedule`。

### 非目标（明确不做）

| 不做 | 理由 |
| --- | --- |
| 巡检独立时刻（`schedule_inspect_time`） | 用户已明确选"只挪入口"；两个时刻会让"到点"这件事出现两份配置，v11 迁移刻意把 last-run 分列而出于同样理由**共用一份时刻** |
| 新增 `POST /projects/{slug}/inspect/schedule` | 会立刻长出第二份校验 + 第二份审计，迟早与既有那份漂移；且要同时登记权限矩阵与隔离测试的两处路由清单 |
| 把监控页那张卡删掉 | 用户在监控页也要能改（同一份配置、两处入口由同一个宏渲染） |
| 前端自动刷新「下次预计」 | 页面是服务端渲染，刷新即可看到；加 JS 是另一个话题（YAGNI） |

---

## 2. 卡片位置与内容

**位置**：`project_detail.html` 里**三张结果卡片之后**（`host_card` 之后）、
「数据库结构对比」之前。理由是顶部保持"一键巡检按钮 + 三张结论卡"的每日查看区不被表单挤开，
而它仍在页面上半部分（`docs/_archive/v1.0/acceptance/v1.0-acceptance-checklist.md` 要求"项目页上一眼看到
上次定时巡检"）。

- **标题**「定时巡检」。
- **说明**（中文、可操作）：每天到点自动跑一次**一键巡检**（HTTP + 数据库 + 主机，
  产出一份合并报告）；**同一时刻也跑一次主机采集**（14 个 OS 指标）；服务器在预定时刻没运行
  就**跳过那一次**（不补跑）；执行器正忙（有手工巡检在跑）时那一轮**跳过**并把原因写在下面。
- **表单**：`启用` 复选框 + `执行时刻`（`type="time"`，`required`）+ 保存按钮；
  隐藏 `csrf_token` 与 `next_target=project`；POST 到既有 `/projects/{slug}/monitoring/schedule`。
- **状态**（在权限分支**之外**，始终显示）：启用/停用、上次定时巡检、上次定时采集
  （成功 N / 失败 M + 原因）、下次预计时刻。
- **无编辑权限**：只显示一行「你在该项目里的角色没有编辑权限。」——与页内其它卡片同款。

---

## 3. 两页共用一份 markup

新建 `iims_server/web/templates/_schedule_macro.html`，导出宏 `schedule_card(...)`：

| 参数 | 说明 |
| --- | --- |
| `title` | 卡片标题（监控页「定时任务」、项目页「定时巡检」） |
| `intro` | 说明段落（两页措辞不同：监控页侧重"两件事都跑"，项目页侧重"内容 = 一键巡检"） |
| `action` | 表单 POST 的 URL（两页都是 `/projects/{slug}/monitoring/schedule`） |
| `next_target` | 隐藏字段 `next_target` 的值（`monitoring` / `project`） |
| `schedule` | `schedule_view()` 的返回值 + `last_run_relative` + `next_run` |
| `can_edit` | 是否渲染表单（体验层；权限仍由路由依赖重校验） |

监控页把现有「定时任务」卡片整段换成 `{{ schedule_card(...) }}`（文案与 `next_target=monitoring`
与今天逐字一致，避免"顺手改文案"混进这次改动）；项目页用同一宏（`next_target=project`）。
**一处 markup 两页同步**——否则改了一张忘了另一张，正是这次要防的那类漂移。

状态区的"上次定时巡检 / 上次定时采集 / 下次预计"三行两页完全一致，所以它们也进宏。

---

## 4. 视图上下文：复用既有计算，不复制

`routes_monitoring._schedule_view` 提升为公开的 `schedule_view` 并加进 `__all__`，
`routes_projects` 直接导入复用——先例是 `routes_projects` 已经从 `routes_bundle` 导入
`imported_summary`（`__all__` 里同样列了它）。

返回的字典（今天已有的形状，一字不改）：
`enabled` / `time` / `last_run_at` / `last_run_relative` / `last_ok` / `last_failed` /
`last_error` / `inspect_last_run_at` / `inspect_last_error` / `next_run`。

`_detail_page` 新增 `schedule=schedule_view(scope, conn, project.slug)` 一个上下文键。

---

## 5. 保存后回跳：`next_target` 闭集白名单

`save_schedule` 增加表单字段 `next_target: str = Form("")`
（**不叫 `next`**：那会遮蔽内置函数，也让 FastAPI 需要 `alias=` 才能对上字段名）：

| `next_target` 的值 | 结果 |
| --- | --- |
| `"project"` | `303 → /projects/{slug}?schedule=ok` |
| 其它 / 缺省（老表单没有这个字段） | `303 → /projects/{slug}/monitoring?schedule=ok`（**既有行为不变**） |

**绝不把用户传来的值拼进 `Location`**：只做等值判断，不做拼接（开放重定向）。
闭集只有两个值，未知值一律走监控页分支。

`project_detail` GET 新增查询参数 `schedule: str = ""`：

- `"ok"` → `message`「定时巡检配置已保存（同一时刻也会跑主机采集）」；
- `"bad"` → `error`「时刻格式必须是 HH:MM（24 小时制），请重新填写」。

### 坏时刻的两条路（刻意不统一）

| 从哪提交 | 坏时刻的结果 |
| --- | --- |
| 监控页 | **保持现状**：`200` 原地重渲染监控页 + 中文 `error`（既有用例 `test_schedule_post_rejects_bad_time` 钉着这个行为） |
| 项目页 | `303 → /projects/{slug}?schedule=bad`，项目页用自己的错误区显示中文提示 |

为什么不直接渲染项目页：`routes_projects` 要导入 `routes_monitoring.schedule_view`，
反向再导入就成了**模块级循环导入**。用 `next_target` 分流既避开环，也不必让监控路由知道项目页怎么渲染。

---

## 6. 审计

仍然只记一条 `set_collect_schedule`（同一份配置、唯一写入点）。
中文标签从「设置定时采集」改为**「设置定时任务（巡检 + 采集）」**——现在两处入口都指向
同一份配置，标签只提"采集"会让人以为巡检不在其中。`detail` 仍是 `{enabled, time}`，
不放任何凭据。

---

## 7. 测试（全部离线，不连真目标、不发真实网络请求）

新增用例（放在 `tests/test_server_web_monitoring.py` 的 schedule 段与
`tests/test_server_web_projects.py` 详情页段）：

1. **项目页渲染出卡片**：含 `action="/projects/<slug>/monitoring/schedule"`、
   `name="next_target" value="project"`、字样「定时巡检」与状态行。
2. **从项目页保存**：POST（带 `next_target=project`）→ `303` 且 `Location` **精确等于**
   `/projects/<slug>?schedule=ok`；`projects_dao.schedule_view` 显示新值；
   审计恰好一条 `set_collect_schedule`。
3. **回跳闭集**：`next_target=https://evil.example/`、`next_target=whatever`、不带 `next_target`
   → 都 `303` 到 `/monitoring?schedule=ok`（**输入不被反射**）。
4. **项目页提示**：`?schedule=ok` 与 `?schedule=bad` 分别渲染对应中文文案。
5. **只读角色**：viewer 在项目页**看不到**该表单（页面里没有那个 action），
   但状态文字照常显示。
6. **坏时刻不落库**：从项目页提交 `25:99` → `303` 回 `?schedule=bad`，
   `schedule_view` 与审计行都**没变**（与监控页那条坏值用例同口径）。
7. **嵌套表单护栏**：`project_detail` 已在 `tests/test_server_web_nested_forms.py::PAGES`
   清单里，`test_no_page_nests_forms` 自动覆盖新表单（深度必须仍为 1）；
   断言宏改造后监控页那条既有用例（`test_schedule_form_is_top_level`）仍绿。

---

## 8. 文档同步

- `docs/dev/server-ops.md` §7.8.5「怎么开」：补上"项目页的「定时巡检」卡片（同一份配置、
  两个入口）"；
- `docs/_archive/v1.0/acceptance/v1.0-acceptance-checklist.md`：第 6 步与「定时巡检跑了」那行明确指到项目页卡片；
- `AGENTS.md` §4 主机/巡检那段：入口口径补一句"配置在项目页「定时巡检」卡片与监控页
  「定时任务」卡片（同一份配置）"。

---

## 9. 边界与不变量（改这块时的红线）

1. **时刻只有一份配置**（`schedule_enabled` / `schedule_time`），巡检与主机采集**各记各的
   last-run**（`inspect_last_*` vs `schedule_last_*`）——v11 迁移刻意这么分列，别合并。
2. **不补跑**：`due_projects` 的 10 分钟窗口左开右闭、`fire_at` 只借今天的日期。
3. **执行器全局并发 1**：正忙就跳过并记原因，不排队。
4. **写入点唯一**：`projects_dao.set_schedule_config`；路由层只做校验与审计。
5. **`Location` 不接受用户输入拼接**。
