# 侧栏一级导航分组（组 = 全局职责）设计

- 日期：2026-12-04
- 状态：**已实施（未提交）**（2026-12-04；离线 `-m "not browser"` **3956 passed / 1 skipped**，
  唯一失败 `test_lite_path_passes_bounds_to_scan` 是既有的 WorkBuddy shim `mkdir(exist_ok=True)`
  噪声，见 `pitfalls.md` 第 14 条；浏览器车道 `tests/browser/test_server_shell.py` 7 例实跑通过）
- 影响面：`iims_server/web/nav.py`（新增）、`iims_server/web/templates/base.html`、
  `iims_server/web/templates/_nav_icon.html`（新增）、`iims_server/web/rendering.py`、
  `iims_server/web/static/app.css`、`iims_server/web/templates/admin_duties.html`（页面标题）
- 关联守卫：`tests/test_server_web_nav.py`（新增）、`tests/browser/test_server_shell.py`（TC-SHELL-002）

## 1. 背景与诊断

侧栏一级导航自 M2（2026-12-01）起是 11 个入口平铺在同一个 `<nav>` 里，分组信息只存在于
人的脑子里。实测与代码对照后，问题有四类（都不是配色问题）：

1. **语义层级混杂**：业务入口（工作台 / 项目管理）、项目级授权（项目授权）、全局身份治理
   （用户管理 / 审批记录 / 职责分配 / 身份策略）、系统配置（项目注册 / 模型设置）、合规
   （操作审计）、说明（关于 IIMS）压在同一层。
2. **同职责入口被拆散**：按 `rbac.GLOBAL_ROLE_CAPABILITIES` 对照，系统管理员的 5 项被拆到
   位置 3/6/7/9，安全管理员的 3 项被拆到 4/5/8，审计管理员只有 1 项孤悬末尾。
3. **命名不平行**：「项目管理 / 项目注册 / 项目授权」同前缀三种含义；「安全管理」实际是
   **职责分配**（`/admin/duties`），名字像总称，反而与「身份策略」「项目授权」边界不清。
4. **低价值项占据主位**：「关于 IIMS」与高频入口同级，而「个人设置 / 退出 / 主题」早已下沉
   到 `sidebar-foot`——底部才是低价值区的既定先例。

> 顺带排除一个疑似缺陷：旧模板里「项目授权」与「安全管理」共用一个 `{% endif %}`，看似条件
> 错位；但 `/admin/duties` 的守卫确实是 `_REQUIRE_MANAGE_GRANTS`（`routes_governance.py`），
> 两者同属安全管理员，**共用是正确的**。

## 2. 目标与非目标

**目标**

1. 组 = 全局职责：组标题直接取职责中文名，界面与能力矩阵同源，不再出现"插在 X 之后"式落位；
2. 按能力渐进披露：普通用户视觉与分组前**逐像素一致**（单组不渲染标题）；
3. 纯服务端渲染、零 JS（与项目二级导航的既定约束一致）；
4. 入口一个不少：11 项 → 10 项，唯一差异是「关于 IIMS」移出主导航、进内容页页脚。

**非目标**

- 不改任何路径、不改任何能力定义（`rbac.py` 一个字不动）；
- 不改项目二级导航（`_project_nav_macro.html` 不动）；
- 不做视觉回归基线（`docs/dev/browser-testing.md` §6 刻意不做）。

## 3. 权威归属表

| 组（= 职责） | 入口（顺序即组内顺序） | 能力门槛 |
| --- | --- | --- |
| **巡检业务**（`duty=None`） | 工作台 `/`、项目管理 `/projects` | 无（所有登录用户） |
| **系统管理员**（`system_admin`） | 用户管理、审批记录、项目注册、模型设置 | `manage_users` / `approve_identity_request` / `manage_projects` / `manage_settings` |
| **安全管理员**（`security_admin`） | 项目授权、职责分配、身份策略 | `manage_grants` / `manage_grants` / `manage_identity_policy` |
| **审计管理员**（`audit_admin`） | 操作审计 | `view_audit` |
| 内容页页脚 | 关于 IIMS（与「产品介绍」并列） | 无 |

顺序依据：组间按 `rbac.GLOBAL_ROLES`（系统 → 安全 → 审计）；组内按动作动线
（管人 → 审批 → 建项目 → 配置）。

## 4. 三条渲染规则（`nav.visible_sections`）

1. **可见性只看能力**，不看 `global_role` 字段。强制模式（`strict=True`）下旧超管标志失效后
   自动收缩，与 PRD v4 §5.3 同向；因此模板不需要知道"我是哪个职责"，`rendering.py` 也不必
   注入 `global_role`。
2. **空组整块不渲染**（含标题）。某职责若在导航里没有入口，该组不存在，而不是留空标题。
3. **只有一个可见组时把标题置空**。普通用户的侧栏因此与分组前一致；分组是给管理员的渐进
   披露，不是所有人的视觉噪音。

## 5. 实现落点

- `iims_server/web/nav.py`：`NavItem` / `NavSection` 数据类 + `NAV_SECTIONS` 常量 +
  `visible_sections()`。纯数据与纯函数，只依赖 `rbac`，可直接单测。
- `iims_server/web/rendering.py`：`render()` 里 `context.setdefault("nav_sections", ...)`。
  放在公共装配点的理由与 `capabilities` 相同——漏传会让侧栏悄悄少一组，且只在某个页面出现。
- `base.html`：`<nav>` 改为 `{% for sec in nav_sections %}` 双层循环，模板里**不再有任何
  能力判断**；图标由 `_nav_icon.html` 宏按 `item.active` 选（一个键同时管高亮与图标，
  避免"高亮对了图标错了"）。
- `app.css`：`.nav-sec` 为小字灰阶标签（无图标、无边框，明确不是按钮）；≤900px 图标栏与
  手动收缩态隐藏标题，改用 `a + .nav-sec + a` 的分隔线保留分组感；≤720px 横条改用左侧
  竖分隔线。
- `admin_duties.html`：页面标题与 `<h1>` 由「安全管理」改为「职责分配」，与导航标签一致。

## 6. 守卫与用例

`tests/test_server_web_nav.py` 覆盖四类**模板结构挡不住**的漂移：

| 用例 | 挡什么 |
| --- | --- |
| `test_no_duty_user_sees_single_untitled_section` | 单组必须无标题（否则普通用户视觉回退） |
| `test_all_capabilities_render_four_sections_in_duty_order` | 组顺序与组内顺序 |
| `test_single_duty_sees_business_plus_own_section`（参数化 3 职责） | 职责隔离：别人的入口一个不出现 |
| `test_capability_missing_hides_whole_section` | 空组不渲染 |
| `test_hrefs_match_the_authoritative_list` | 入口漏项 / 插错位置 |
| `test_every_global_role_owns_a_non_empty_section` | 职责有组但组里没入口 |
| `test_nav_icons_have_a_branch_for_every_entry` | 新入口没有图标分支（空 `<svg>` 不报错） |
| `test_nav_hrefs_are_registered_routes` | 路由改名后导航 404 |
| `test_base_template_renders_sections_and_moves_about_out_of_nav` | 模板层组标题数量、关于页位置 |

浏览器车道同步改 `TC-SHELL-002`：超管 4 组 10 项、组标题数组、viewer 2 项且零组标题、
关于页在内容页页脚可达。

## 7. 风险与回滚

1. **组标题被误读为"切换身份"**：`.nav-sec` 带 `title="这些入口由「X」职责持有"`，
   视觉上保持小字灰阶、无图标无边框。
2. **垂直占用增加**：4 个组标题约 +88px；720px 高的笔记本需实测（必要时把 `.nav` 的
   `gap` 由 2px 收到 1px）。
3. **回滚成本极低**：分组完全由 `NAV_SECTIONS` 决定。要退回平铺，把 `visible_sections()`
   改成返回单一无标题组即可，模板与 CSS 不动。

## 8. 后续（未做）

- `approve_audit_policy` / `manage_audit_policy` / `export_audit` / `view_audit_health`
  目前没有独立入口（M3 的审计接收端与健康页未做）。它们**不**在导航里，所以审计管理员组
  只有「操作审计」一项；M3 落地时按"先归组、再落位"补进该组，`NAV_SECTIONS` 与
  `_EXPECTED_ADMIN_HREFS` 同步改。
