# 首页门户化设计（2026-11-21）

> 实现提示词：[`docs/_archive/2026-12-21-process/prompts/2026-11-21-home-portal-prompt.md`](../_archive/2026-12-21-process/prompts/2026-11-21-home-portal-prompt.md)
> （含全部现状事实与红线，本文只记录定稿形态与实现差异）。

## 1. 目标与形态

首页 `/` 从「巡检总览工作台」升级为**门户式工作台**，自上而下三段：

1. **问候区 / 个人入口**：时段问候 + 显示名 + 登录时间 + 个人设置 / 关于链接；
2. **行动三卡**（跨可见项目聚合）：待办 / 告警 / 系统消息，各带计数徽标与 Top 8 列表
   （明细列表定高滚动，见 §6）；
3. **默认项目工作区（聚焦模式）或项目卡平铺（平铺模式）**；
4. **全局总览**（原 KPI / 图表 / 需要关注 / 项目台账 / 超管概览）包进
   `<details class="fold">`：**聚焦模式默认收起、平铺模式默认展开**，内容一字不改。

零 JS：折叠用 `<details>`（CSS-only，先例是慢 SQL 明细区）；颜色全走主题变量。

## 2. 模块与数据流

| 模块 | 职责 |
| --- | --- |
| `iims_server/web/portal.py`（新） | 上半屏**只读装配**：`build(scope, conn, user, *, project_rows)`，返回 greeting / default_slug / pref_fallback / focus / project_cards / todo_box / alert_box / message_box；`project_rows` 复用 `overview.build` 已查好的项目台账（项目表一个请求只查一次） |
| `iims_server/web/routes_home.py` | `GET /` 合并两份上下文（`**overview_ctx, **portal.build(...)`）；新增 `POST /me/default-project`（设/清除默认项目的**唯一写入点**） |
| `iims_server/dao/ops_todo.py` | 新增 `list_open`（单项目未结）/ `list_open_across` / `counts_across`（跨项目聚合，超管不加 WHERE） |
| `iims_server/dao/alert_records.py` | 新增 `list_open_across` / `counts_open_across`（列名是 **scope**） |
| `iims_server/self_check.py` | 新增 `list_active(conn)`：读 `system_health WHERE value_text != ''`（纯读，不动 upsert/清空/通知） |
| 迁移 0036 `user_default_project` | `ALTER TABLE user ADD COLUMN default_project TEXT NOT NULL DEFAULT ''`；`models.User` 加同名字段（from_row 防御式读取，旧快照缺列即空串） |
| 模板 / 样式 | `index.html` 三段式重排（原区块整体移入 fold）；`base.html` 侧栏第一项「我的项目」→「工作台」；`app.css` 追加 `.portal-*` 与 `details.fold` |

## 3. 关键口径（红线）

- **消息卡 scope 过滤（R3）**：`system_health` 不走 Scope 体系（self_check 既有先例），
  门户消费时自行过滤——键含 `:{slug}` 后缀的五类项目级键
  （collect_fail / inspect_fail / weekly_fail / api_daily_fail / sync_check_fail）
  按 `scope.allows(slug)` 判可见，并各映射到「去看」链接（monitoring / api-stats / sync-check）；
  四个全局键（retention_error / api_daily_error / sync_check_error / alert_email_error）
  仅超管可见；**未知键形态按全局键对待**（fail-closed，宁可少显示不越权）。
  `message_box.total` 是**过滤后**用户可见的条数，不是表里全量。
- **默认项目 fail-closed（R4）**：设默认时校验「存在 ∧ 在我 scope ∧ 启用」，
  且**每次 GET 重新校验**——项目被删 / 失权 / 停用 → `pref_fallback=True`
  静默回退平铺（仅曾设过默认才给提示文案），不 500、不写回列值。
- **门户本体只读（R6）**：唯一新写路由 `POST /me/default-project`（登录即可、
  check_csrf、**不写审计**——个人偏好非状态变更，与 AI 解读缓存同款取舍）；
  聚焦区「立即巡检」复用既有 `POST /projects/{slug}/inspect/http`（仅
  `run_inspection` 能力才渲染）；待办认领关闭 / 告警状态流转留在专项页。
- **聚合口径在 DAO**：跨项目查询全部 `scope` 第一位置参数无默认值（守卫测试
  `test_every_scoped_dao_function_puts_scope_first_without_default` 自动覆盖）；
  受限 scope 用 `IN (…)`，超管（`visible_ids() is None`）不加 WHERE，空集合回空。
- **阈值零新增（R9）**：告警徽标用 `alert_records.level`；指标中文名与告警列表页
  同源（`alert_rules.METRIC_LABELS`，缺档显示原始 key）；值/阈值照 alerts.html 的
  `value / threshold` 直排；结论三态（正常/异常/未巡检）沿用 overview 口径。
- 展示条数 `PORTAL_ITEM_LIMIT=8` / `PORTAL_FOCUS_LIMIT=5` 是展示条数非阈值
  （§4 第 4 条原则，不进任何阈值来源）。

## 4. 与提示词的实现差异

1. `portal.build` 签名从 `(scope, conn, user, roles)` 改为
   `(scope, conn, user, *, project_rows)`：角色标签已随 overview 台账行传入
   （`role_label`），portal 不再需要 roles；顺带省掉重复查项目表。
2. 平铺项目卡**不展示 slug 列**（名称 + 结论徽标已可辨识；slug 仍完整出现在
   折叠区台账，行级隔离测试断言不受影响）。
3. 待办/告警 DAO 新增了单项目 `list_open` / 复用 `list_by_filter(status=…)`，
   与提示词 F2 一致；`ops_todo.counts_across` 只返回未结两档
   （pending/acknowledged），不含 resolved。

## 5. 测试

`tests/test_server_home_portal.py`（15 条，全离线）：三卡聚合与行级隔离、
R3 消息过滤（含未知键形态 fail-closed）、聚焦/回退（失权 / 被删 / 停用）、
`POST /me/default-project` 契约（CSRF 400 / 越权 303 / 空串清除）、
viewer vs operator 的巡检按钮、迁移 0036 列默认值与 `User.from_row` 防御读取。
既有 `test_server_web_home_overview` / `test_server_web_skeleton` /
`test_server_isolation` 全部原样通过（KPI / 图表 / 授权表契约未动）。

## 6. 同日二次收紧（2026-11-21 下午，生产实测驱动）

生产环境（1600×900）实测首版形态：三卡区高 **673px = 首屏 75%**，默认项目工作区
整体被挤到折叠线下；待办 0 条时卡体 2/3 是空白（grid 等高拉伸）。两处调整：

1. **行动三卡只加默认高度上限**（`app.css`）：卡片结构原样保留
   （`g3.portal-cards` 三卡 + 卡头红点徽标），只给 `.portal-cards .card-b .portal-items`
   加 `max-height: 240px; overflow-y: auto`——明细列表定高滚动，底部汇总行始终可见，
   卡片从 657px 收到 ~370px，默认项目工作区回到首屏附近。
   中途实现过「三条 `.portal-fold` 折叠条」形态（与全局总览 fold 同构、零 JS），
   本地部署评审后拍板**回退卡片原样、只留高度上限**：卡片形态一眼全览、不藏明细。
   max-height 刻意只作用在 `.portal-cards` 下的列表——聚焦工作区同名的
   `.portal-items` 不受影响。
2. **侧栏手动收缩**（`base.html` + `app.css`）：`.brand` 外包一层 `.brand-row`，
   右侧加 `.sb-toggle` 按钮；状态挂 `<html data-sb="collapsed">`，由
   localStorage `iims-sidebar` 持久化（与主题切换 `iims-theme` 同款先例），
   `<head>` 防 FOUC 脚本一并恢复两态。紧凑态声明与 ≤900px 自动降级**镜像两份**
   （CSS 无混入，改一处必查另一处），包 `@media (min-width: 721px)`——
   属性选择器特异性高于媒体查询同名规则，不挡会让 ≤720px 的横条布局失效。
   收缩按钮是 `<button>` 不是 `<a>`，不改变 nav 块 href 结构（二级导航守卫不受影响）。
