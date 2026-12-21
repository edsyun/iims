# 首页门户化改造——实现提示词（2026-11-21）

> **状态：已实现**（2026-11-21 合入）。实现后的真实形态（模块清单 / 口径 / 实现差异）
> 以设计稿为准：[`docs/designs/2026-11-21-home-portal-design.md`](../designs/2026-11-21-home-portal-design.md)。
> 与本提示词的偏差（§4 已记录）：`portal.build` 签名改为 `(scope, conn, user, *, project_rows)`
> （角色标签随 overview 台账行传入，项目表一个请求只查一次）；平铺项目卡不展示 slug 列
> （slug 仍在折叠区台账完整展示）。

---

## 背景与目标

首页（`/`）现状是「巡检总览工作台」：六张 KPI 卡 + 图表 + 项目台账，是**数据总览**而不是
**门户**——运维者进来之后「今天要处理什么」没有答案：待办散在各项目的 `/todos` 页、
告警散在 `/alerts` 页、系统异常只被动可见（或推飞书）、个人入口缩在侧栏底部一行。
同时项目一多，「先看哪个项目」也没有动线。

目标：把 `/` 改造成门户式工作台，四件事一次到位——

1. **行动三卡**（待办 / 告警 / 系统消息）跨可见项目聚合，置顶；
2. **个人入口**上移到问候区（个人设置 / 关于 / 登录时间）；
3. **默认项目**：用户可设一个默认项目，首页直接展示该项目工作区；未设则**平铺项目卡片**；
4. 现有全局总览**原样保留**，折叠进 `<details>`（CSS-only，零 JS）。

## 现状事实（实现期以此为准，无需重探）

1. **首页装配**：`iims_server/web/overview.py` 的 `build()`（只读，返回值即模板上下文：
   kpis / totals / mix / verdict / donut / host_rows / host_chart / report_days / watch /
   recent_runs / projects）；路由 `iims_server/web/routes_home.py::index`（已注入 user /
   roles / capabilities / scope / conn）；模板 `templates/index.html` + `base.html`。
   全部按 scope 过滤、图表服务端 inline SVG、零 JS（base.html 仅有的脚本是主题切换）。
2. **待办**：`dao/ops_todo.py`，表 `ops_todo`（列是 **project_id**；status ∈
   pending/acknowledged/resolved，同对象至多一行未结由部分唯一索引承重）。现有 DAO
   全部单项目（`list_todos` / `counts` / `claim` / `resolve` / `list_same_key`）；
   页面 `/projects/{slug}/todos`，读 `VIEW_REPORTS`、认领/关闭 `RUN_INSPECTION`。
3. **告警**：`dao/alert_records.py`，表 `alert_records`（列名是 **scope，不是 project_id**；
   status 列 v18 起必存在，DEFAULT 'pending'）。`list_by_filter` 已支持 status 精确过滤；
   页面 `/projects/{slug}/alerts`，权限与待办同款（读 VIEW_REPORTS / 写 RUN_INSPECTION）。
4. **消息（唯一真实来源）**：`self_check.py` 每 5 分钟 upsert `system_health`
   （key / value_text / value_at / notified_at），`value_text != ''` = 当前未恢复异常，
   恢复即清空。键形态两类（`collect_findings` 是唯一实现）：
   - 项目级（带 `:{slug}` 后缀）：`collect_fail:{slug}` / `inspect_fail:{slug}` /
     `weekly_fail:{slug}` / `api_daily_fail:{slug}` / `sync_check_fail:{slug}`；
   - 全局键：`retention_error` / `api_daily_error` / `sync_check_error` / `alert_email_error`。
   self_check 刻意**不走 Scope 体系**（系统级全表只读，AGENTS.md §4.4）——门户消息卡
   **必须**自行按键过滤，口径见红线 R3。
5. **用户**：`dao/users.py` + `models.User`；`user` 表没有任何偏好列。
   `app_setting` 是**全局** KV（管理端设置，未知键抛 KeyError），**不许**当 per-user
   偏好存储。`/me` 页已有改密 + API Token 自助管理；侧栏底部 whoami 已有
   个人设置 / 主题切换 / 退出。
6. **Scope**：受限 scope 可在任意处构造 `for_projects(...)`；`visible_ids()` 不受限时
   返回 **None**（不是空集合）。守卫测试
   `tests/test_server_memberships.py::test_every_scoped_dao_function_puts_scope_first_without_default`
   用 `pkgutil` 扫 `iims_server/dao/` 全部模块——**新增 DAO 函数 scope 必须第一位置参数
   且无默认值**，漏传即 TypeError。
7. **迁移**：`iims_server/migrations.py` 最新 **0035**；本改造新增 **0036**。
8. **侧栏 / 二级导航**：`base.html` 全局侧栏 6 项；项目页二级导航 4 组 16 入口
   （`_project_nav_macro.html`，2026-11-20 分组设计）与本改造无关，**别碰**。
9. **RBAC**：`rbac.py`——viewer 只有 VIEW_REPORTS；operator 及以上有 RUN_INSPECTION；
   admin 及以上有 EDIT_PROJECT；模板按 capability 条件渲染有 admin 导航先例
   （`base.html` 的 manage_users 分支）。
10. **CSS**：`web/static/app.css`——卡片 `section.card`（`.card-h/.card-b`）、KPI
    `.kpi.c1~c6`、标签 `.tag tag-green/tag-red/tag-orange/tag-gray`、网格 `.g2/.g21/.gauto`、
    空态 `.empty`、脚注 `.insight`、说明块 `.note-box`。CSS-only 折叠先例：`<details>`
    （慢 SQL 明细区 / 表空间明细区）。颜色一律 CSS 变量（深浅主题自动跟随），
    **不写死 hex**。

## 功能需求

### F1 数据层

1. **迁移 0036**（名字建议 `user_default_project`）：
   `ALTER TABLE user ADD COLUMN default_project TEXT NOT NULL DEFAULT ''`。
   - `models.User` 加字段 `default_project: str = ""`，`from_row` 读取；**成对改**：
     全仓搜 `User(` 构造点（含测试工厂）逐一补默认值，保证老代码不破。
   - `dao/users.py` 新增 `set_default_project(conn, user_id, slug: str) -> bool`
     （一层事务；**空串 = 清除**回平铺）。
2. **`dao/ops_todo.py` 新增三个跨项目/单项目读函数**：
   - `list_open(scope, conn, project_id, *, limit=5)`：单项目未结
     （`status != 'resolved'`），最新更新在前（ORDER BY updated_at DESC, id DESC，
     与 `list_todos` 同款）。
   - `list_open_across(scope, conn, *, limit=8)`：跨可见项目未结合并倒序截断。
     实现单 SQL：`visible_ids()` 受限时 `WHERE project_id IN (…)`；**不受限（超管）
     时不加 WHERE**——超管 scope 没有 id 列表可拼，别逐项目循环。每行补
     `project_slug`（平铺卡片要显示项目名）。
   - `counts_across(scope, conn) -> dict[str, dict[str, int]]`：
     `{project_slug: {pending: n, acknowledged: n}}`，单 SQL GROUP BY。
3. **`dao/alert_records.py` 新增（同构，列名是 scope）**：
   - `list_open_across(scope, conn, *, limit=8)`：`status = 'pending'`，每行补
     `project_slug`；
   - `counts_open_across(scope, conn) -> dict[str, dict[str, int]]`：按 level 分档
     `{critical: n, warning: n}`（只统计 pending）。
4. **`self_check.py` 新增 `list_active(conn) -> list[SelfCheckFinding]`**：
   读 `system_health WHERE value_text != ''`，按 value_at 倒序。**纯读**，
   不动既有 upsert / 清空 / 通知逻辑一字。

### F2 装配层 `web/portal.py`（新模块，只读）

`build(scope, conn, user, roles) -> dict`，风格与 `overview.build` 一致：
**模板不取数、不做数学**，本模块 docstring 声明返回键清单（与 overview 键不冲突）。

- `default_slug` 生效条件（**每次 GET 重新校验**，授权随时可能被撤）：
  `user.default_project` 非空 ∧ `scope.allows(slug)` ∧ 项目行存在 ∧ `enabled`。
  任一不满足 → None，**静默回退平铺**；仅当该列原本非空时给一行提示文案
  「默认项目已不可用，已切换到项目平铺视图」（`pref_fallback=True`），
  新用户（从未设置过）不给这行噪音。
- **聚焦模式**（default_slug 生效）——`focus` dict：
  项目名 / slug / 我的角色标签（复用 `rbac.ROLE_LABELS` 口径）/ 最近一轮结论与时间
  （`runs_dao.latest_completed`）/ 对象三计数（targets/instances/hosts，复用
  overview 同款 DAO）/ 该项目未结待办 Top5（`ops_todo.list_open`）/ 未处理告警 Top5
  （`alert_records.list_by_filter(status='pending')`）/ 最近 5 轮
  （`runs_dao.recent_completed_runs`）。
- **平铺模式**——`project_cards`：每卡 = 名称 / slug / 角色 / 结论徽标（三态）/
  对象三计数 / 未结待办数 / 未处理告警数（critical, warning）/ 上次巡检时间 / enabled。
  数据源：`overview.build` 的 `projects` 行 + `counts_across` / `counts_open_across`
  按 slug 合并（portal 不重复查项目表）。
- **行动三卡**（两种模式都渲染）：
  - `todo_box`：`list_open_across` Top8 + 未结总数（`counts_across` 求和）；
  - `alert_box`：`list_open_across` Top8 + critical/warning 分档计数；
  - `message_box`：`self_check.list_active` 按 R3 过滤后 Top8（每条带 `value_at`）。
- 全局总览上下文 = `overview.build(...)` 原样合并（**不改它的任何口径**）。

### F3 路由（`routes_home.py`）

- `GET /`：签名不变，渲染时合并两份上下文
  `**portal.build(...), **overview.build(...)`。
- **`POST /me/default-project`**：form 字段 `project`（slug，可空 = 清除）+ `csrf_token`。
  `deps.check_csrf` 先行；校验三关（slug 空 → 清除成功；不存在或不在我的 scope 或
  已停用 → 失败）；成功 303 回 `/`，失败 303 回 `/?pref_error=1`
  （展示标记口径与 `/me?changed=1` 同款——query 参数不带状态，刷新不构成误导）。
  - 权限：**登录即可**（改的是自己的偏好），不需要任何 capability；与 `/me` POST
    改密同一既有口径——全局用户路由不进项目作用域越权扫描，语义钉在测试里
    （照 `/me/tokens` 的写路由清单口径）。
  - **不写审计**：个人偏好、非状态变更、非安全动作（与 AI 解读缓存「纯缓存写入
    非状态变更不写审计」同款取舍）；docstring 写明这条理由。
- 聚焦模式快捷按钮「立即巡检」：复用**既有** `POST /projects/{slug}/inspect/http`
  端点（不新增业务写端点），仅 capabilities 含 `run_inspection` 才渲染；
  CSRF 由既有端点负责。

### F4 模板与样式（零 JS）

- `index.html` 重排为三段式；`base.html` 侧栏第一项 label「我的项目」→「工作台」
  （href 与 active 判定不动）。
- **问候区**：时段问候（服务器本地时间分早/午/晚三档，Python 侧算好传字符串，
  模板不判断）+ 显示名 + 登录时间（`user.last_login_at`，空显示「—」）+
  个人入口链接（个人设置 `/me` · 关于 `/about`）。**不放默认项目 form**
  （设置入口在卡片上，见下）。
- **行动三卡**：网格类 `.g3`（app.css 新增，参考 `.g2`，窄屏降 1 列）。
  每卡结构：标题 + 计数徽标 + Top N 列表（对象名 / 项目名 / 状态 tag / 时间）+
  「查看全部」链接（→ 对应项目页；消息卡无专项页，脚注写「由服务端自检维护，
  每 5 分钟刷新」）。空态给「暂无」文案，**卡片仍渲染**（门户要稳，不整块消失）。
- **聚焦模式**工作区：项目名 + 结论徽标 + 角色 + 〔进入项目页〕+
  〔立即巡检（有权限时）〕+ 〔清除默认（form POST，project=''）〕；
  迷你 KPI 行（应用 / 数据库 / 主机 / 未结待办 / 未处理告警 五个数字）；
  未结待办 Top5 ｜ 未处理告警 Top5 ｜ 最近 5 轮 三列。
- **平铺模式**项目卡栅格：每卡 = 名称（停用加灰 tag）+ 结论徽标 + 角色 +
  三计数 + 待办数 + 告警数（critical 红 / warning 橙）+ 上次巡检时间 +
  〔进入项目〕〔设为默认（form POST /me/default-project）〕。排序：异常项目在前，
  其余按名称（与 overview._watch 的「先看到坏了的」同一取向）。
- **全局总览折叠**：现有 index.html 全部区块（KPI / 需要关注 / 构成 / 环形 /
  水位 / 趋势 / 最近动态 / 项目台账 / 超管概览 / 结论口径 note-box）原样包进
  `<details class="fold">`——**聚焦模式默认收起（不加 open），平铺模式默认展开（open）**；
  summary 文案「全局总览（KPI · 图表 · 需要关注 · 项目台账）」。
  `<details>`/`.fold` 样式照慢 SQL 明细区先例补进 app.css。
- 图标沿用现有 Unicode / inline SVG 风格；**不引第三方库、不加 `<script>`**。

**布局定稿**：

```
┌ 问候区：早上好，{display_name} · 登录于 xx ｜ 个人设置 · 关于 ┐
├────────────────────────────────────────────────┤
│ 待办(N)         │ 告警(N)         │ 系统消息(N)    │  ← 行动三卡 .g3
│ 未结 Top8 + 入口 │ 未处理 Top8+入口 │ 未恢复 Top8    │
├────────────────────────────────────────────────┤
│ 聚焦模式：默认项目工作区                           │
│  项目名+结论徽标+角色 ｜立即巡检(有权限)｜清除默认    │
│  迷你KPI：应用/DB/主机/待办/告警                    │
│  未结待办Top5 ｜ 未处理告警Top5 ｜ 最近5轮          │
│ 平铺模式：项目卡栅格（每卡含〔设为默认〕）            │
├────────────────────────────────────────────────┤
│ <details class="fold"> 全局总览：现状全部区块原样保留 </details> │
└────────────────────────────────────────────────┘
```

## 口径与红线（违反即 bug）

- **R1 拿不到显示「—」，不用 0 冒充**（AGENTS.md §4）；结论徽标沿用三态
  （ok=正常绿 / fail=异常红 / none=未巡检灰），不发明第四态。
- **R2 新 DAO 全部 scope 第一位置参数、无默认值**（守卫测试用 pkgutil 扫 dao/）；
  `alert_records` 的项目列名是 **scope**，别写成 project_id。
- **R3 消息卡 scope 过滤唯一口径**：键含 `:{slug}` 后缀的五个键按
  `scope.allows(slug)` 过滤；四个全局键（retention_error / api_daily_error /
  sync_check_error / alert_email_error）**仅超管可见**。不许把全局键文本发给受限用户。
- **R4 默认项目 fail-closed**：失权 / 被删 / 停用 → 静默回退平铺，不 500、
  绝不显示无权项目的任何数据；设默认时校验（存在 ∧ scope 内 ∧ enabled），
  且**每次 GET 重新校验**。
- **R5 零 JS**：不加 `<script>`、不引库；折叠用 `<details>`；颜色一律 CSS 变量。
- **R6 门户本体只读 + 两处写动作**（设默认新端点 / 一键巡检既有端点）；
  待办认领关闭、告警状态流转**留在专项页**，门户只给链接——权限面与 CSRF 面零扩散。
- **R7 别碰** `overview.py` 既有口径、`_project_nav_macro.html`、`app_setting`。
- **R8 迁移 0036 只加列**；User 新字段带默认值，老构造点零破坏。
- **R9 阈值零新增**：告警分档徽标用 `alert_records.level` 已有值；结论/水位口径
  沿用 overview 现算与 `host_thresholds`，不在门户里另写一套颜色判断
  （水位图照抄现状 index.html 的 70/80 划线写法）。
- **R10 中文文案可操作**：每张卡脚注写口径来源（如「待办：巡检异常对象自动生成，
  认领与关闭请进项目待办页」）。

## 测试（全部离线；新文件 `tests/test_server_home_portal.py` + 既有回归）

1. 平铺：两项目各注入待办/告警 → 卡片计数正确；scope 外项目的待办/告警**绝不出现**。
2. 聚焦：设默认后渲染项目工作区；撤销 membership 后回退平铺且无 500；
   项目行删除回退；停用项目不可设为默认（POST 被拒）。
3. `POST /me/default-project`：无 CSRF 400；设 scope 外项目 → 303 失败标记；
   空串清除成功。
4. 消息卡：`self_check.set_state` 注入项目级键（scope 内 / 外各一）+ 全局键 →
   普通用户只见 scope 内项目级；超管见全局键。
5. viewer 无「立即巡检」按钮；operator 有。
6. 迁移：0036 后老库新列默认 `''`；`User.from_row` 对老行正常。
7. 守卫自动覆盖新 DAO（scope 第一参数）；既有首页 / overview 相关用例回归。

## 刻意不做（v1 明确不做，防蔓延）

- **站内信 / 收件箱 / 已读状态**：消息 = system_health 事件流（唯一真实来源），
  通知仍走飞书 + SMTP 双通道；造一张「无已读语义的消息表」就是一屏假数据。
- 门户内待办认领 / 关闭、告警状态流转（留在专项页）。
- 每用户通知偏好 / 订阅设置。
- 新 SVG 图表（图留在全局总览折叠区，现状口径不动）。
- 跨项目告警明细聚合页（点进各项目告警页）。
- 桌面端任何改动。
