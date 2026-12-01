# RBAC 菜单权限增强 PRD 评审报告

评审日期：2026-12-01。代码基线：`develop` / `c29f349a`。评审对象：[原始 PRD](/Users/zhangxc/workspace/pspprj/psp-iims/deliverables/product-strategy/prd-rbac-menu-permission-2026-12-01.md)。

**结论：建议退回修订，当前版本不宜直接进入 M1 实施。** “复用现有能力、暂不增加权限表、路由继续鉴权”的方向可以保留，但核心依据“viewer 只能访问 7/16 入口”与现有代码、实际请求均不符。当前 16 条导航入口 GET 全部要求 `VIEW_REPORTS`；四类角色均能读取已授权项目的全部 16 页。按真实 GET 权限过滤不会隐藏其中任何一项，按执行或编辑权限隐藏则会移除合法的只读入口。

本次识别 **2 项 P1、3 项 P2**。优先级表示对方案实施和功能正确性的影响，不代表发现了同等级的安全漏洞。混合项目角色导致按钮错显已复现，但本次探针的越权 GET/POST 均被拒绝，没有证明可利用的写入越权。

## 1. 评审发现

### F1 · P1：重新定义页面入口与操作权限，撤销 7/11/16 验收矩阵

- **文档位置**：[§5 第 70–79 行](/Users/zhangxc/workspace/pspprj/psp-iims/deliverables/product-strategy/prd-rbac-menu-permission-2026-12-01.md:70)、[P0-1 第 94 行](/Users/zhangxc/workspace/pspprj/psp-iims/deliverables/product-strategy/prd-rbac-menu-permission-2026-12-01.md:94)。
- **事实与证据**：16 条入口 GET 全部使用 `_REQUIRE_VIEW`，这些依赖均绑定 `VIEW_REPORTS`。例如 [targets 第 60 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_targets.py:60)与[第 339 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_targets.py:339)，以及 [K8s 第 54 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_k8s.py:54)与[第 129 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_k8s.py:129)。[导航宏第 18 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/templates/_project_nav_macro.html:18)也明确记录“16 个入口全部 VIEW_REPORTS（viewer 不断链）”。`_CAPABILITY_PATHS` 本身只是路径清单，不是路径到鉴权能力的映射表。
- **影响**：照真实路由门槛实现，M1 的“隐藏 9 项”验收不可能通过；照预估的执行/配置分类隐藏，会让 viewer 无法经导航查看本来允许读取的巡检对象与结果。保持路由不变时，被隐藏入口的直接 GET 仍会 200，不能同时承诺“隐藏项直接 GET 均 404”。
- **建议**：先拆分“模块可读”“操作可执行”“导航偏好”三个概念。保留当前 RBAC 时，viewer/operator 的模块入口应保持 16/16，操作按钮分别按 `RUN_INSPECTION`、`EDIT_PROJECT`、`CONFIGURE_SCHEDULE`、`SHARE_REPORTS` 判断。若产品明确要限制某角色读取特定模块，应重新设计模块读取能力、角色矩阵及路由策略；这超出“rbac.py 与路由零改动”的范围。若只是按角色精简导航，应明确它是展示策略，并承认直达 URL 仍可合法读取。
- **验证**：四角色 × 16 条本项目入口 GET，64 次请求全部 200；三种普通项目角色 × 16 条未授权项目入口 GET，48 次请求全部 404。详见第 2、4 节。

### F2 · P1：项目导航不能复用跨项目能力并集，且应覆盖现有操作控件错配

- **文档位置**：[P0-2 第 95 行](/Users/zhangxc/workspace/pspprj/psp-iims/deliverables/product-strategy/prd-rbac-menu-permission-2026-12-01.md:95)、[§7 第 117 行](/Users/zhangxc/workspace/pspprj/psp-iims/deliverables/product-strategy/prd-rbac-menu-permission-2026-12-01.md:117)。
- **事实与证据**：[rbac.capabilities_for 第 136–150 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/rbac.py:136)遍历全部项目角色，合并能力。该集合经 [deps 第 123 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/deps.py:123)进入请求缓存，由 [rendering 第 87 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/rendering.py:87)注入模板。它适合一级全局入口判断，不能表达“在当前项目是否有能力”。[rbac.can](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/rbac.py:96)才接收并按 `project_id` 判断。
- **已复现的项目问题**：同一用户在 A 是 project_admin、在 B 是 viewer 时，B 的 K8s 页显示“新增集群”，点击返回 404。原因是 [routes_k8s._can_edit 第 72–75 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_k8s.py:72)直接读取并集。类似模式还出现在 Flink、RocketMQ、CMDB、接口调用分析、数据对账，以及告警/待办的操作控件中；本次仅对 K8s 完成动态复现，其余为源码确认的同类用法。
- **影响**：若按文档直接复用该集合，拥有 A 的高权限会让 B 的导航或按钮错显，文档要消除的“可见但不可用”继续存在。只改二级导航也不会修复已复现的页面按钮问题。当前路由依赖仍逐项目校验，探针未成功新建集群。
- **建议**：项目展示判断统一按 `rbac.can(user, capability, project_id=当前项目slug, roles=roles)` 计算；需要集合时另提供明确的 `project_capabilities`，保留原全局集合语义。不要把请求缓存改成含义不明、随渲染位置变化的集合。将上述操作控件的项目化判断纳入范围。
- **必补验收**：A admin/B viewer、A operator/B viewer、角色降级与撤销后的新请求；分别验证导航、按钮、新建/编辑表单、提交操作，确认失败请求不落库。仅有“用户只授权 A”的场景无法发现这个问题，因为该场景会先被 scope 拦住。

### F3 · P2：只在 deps 注入变量，现有导航宏仍然读不到

- **文档位置**：[P0-2 第 95 行](/Users/zhangxc/workspace/pspprj/psp-iims/deliverables/product-strategy/prd-rbac-menu-permission-2026-12-01.md:95)、[流程第 108 行](/Users/zhangxc/workspace/pspprj/psp-iims/deliverables/product-strategy/prd-rbac-menu-permission-2026-12-01.md:108)。
- **事实与证据**：`require_project` 在 [deps 第 360–361 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/deps.py:360)执行能力与 scope 校验，不承担模板注入；公共上下文已由 `rendering.render` 注入。导航宏使用不带 `with context` 的 import，例如 [project_k8s.html 第 2 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/templates/project_k8s.html:2)，宏签名只有四个参数，见[第 33 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/templates/_project_nav_macro.html:33)。当前共有 36 个业务模板调用该宏。
- **影响**：仅把能力放进父模板上下文，然后在宏内读取，会得到未定义变量；采用默认空集合时甚至会把超管入口一起隐藏。现有 href 可达性测试不会证明菜单实际可见。
- **建议**：若修订后仍需导航过滤，明确通过宏参数显式传入当前项目能力，并覆盖全部调用方、无权限空集合和深层页；调整估时及改动清单。内存模板探针已证明：父模板传入 capabilities 后，按原 import 方式调用的宏仍输出 `capabilities is defined == False`。

### F4 · P2：链接加 hidden 的方案遗漏了显式 display 样式

- **文档位置**：[P0-1 第 94 行](/Users/zhangxc/workspace/pspprj/psp-iims/deliverables/product-strategy/prd-rbac-menu-permission-2026-12-01.md:94)、[风险缓解第 148 行](/Users/zhangxc/workspace/pspprj/psp-iims/deliverables/product-strategy/prd-rbac-menu-permission-2026-12-01.md:148)。
- **事实与证据**：[app.css 第 580–581 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/static/app.css:580)与[第 600–601 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/static/app.css:600)对组链接、tab 链接显式设置 `display:inline-flex`；现有 `[hidden]` 兜底仅匹配 `.nav-tabs` 容器（[第 594–599 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/static/app.css:594)），不匹配其中的 `<a hidden>`。
- **影响**：仅叠加链接的 hidden 属性不足以保证隐藏，显式 display 会使方案存在“HTML 断言通过、页面仍显示”的缺口。
- **建议**：把导航链接 `[hidden]` 的明确 `display:none` 规则纳入 CSS 改动；验收应覆盖实际可见性及键盘焦点，区分“非当前组隐藏”与“无权限隐藏”。本条为静态样式检查结果，本次没有启动浏览器车道验证计算样式。

### F5 · P2：缺少组标题链接和空组的权限行为

- **文档位置**：[§7 第 110–113 行](/Users/zhangxc/workspace/pspprj/psp-iims/deliverables/product-strategy/prd-rbac-menu-permission-2026-12-01.md:110)。
- **事实与证据**：除了 16 个 tab，导航还有 4 个组标题链接，[宏第 80–84 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/templates/_project_nav_macro.html:80)固定把组标题 href 指向本组第一项。默认展开逻辑则始终回退到第一组，见[第 88 行](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/templates/_project_nav_macro.html:88)。
- **影响**：如果后续确实有按能力隐藏的入口，只处理 tab 会让组标题继续指向已隐藏或无权页面；第一组被全部隐藏时，项目详情页可能默认展开空白行。即使路由仍能读取，也违背导航精简目标。
- **建议**：明确“组标题指向第一个有权入口、全无权组隐藏、默认展开首个可见组、无入口时显示什么”。若保留原 href 的要求适用于全部导航链接，需同时说明组标题 href 可否重定向到其他子项，并补充对应守卫，避免把 DOM 存在误当成用户可达。

## 2. 校准后的入口读取矩阵

以下 16 条路径前缀均为 `/projects/{project_id}/`，路径参数值是项目 **slug**。全部挂 `_REQUIRE_VIEW = Depends(require_project(VIEW_REPORTS))`；配置页、新建页、手动执行和状态变更等其他路由分别检查更强能力，不能用于推导此表入口的 GET 门槛。

| 入口 | GET 路由源码 |
| --- | --- |
| targets | [routes_targets.py:339](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_targets.py:339) |
| instances | [routes_instances.py:445](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_instances.py:445) |
| monitoring | [routes_monitoring.py:57](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_monitoring.py:57) |
| flink | [routes_flink.py:147](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_flink.py:147) |
| rocketmq | [routes_rocketmq.py:140](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_rocketmq.py:140) |
| k8s | [routes_k8s.py:129](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_k8s.py:129) |
| logs | [routes_logs.py:414](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_logs.py:414) |
| ngx | [routes_ngx.py:321](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_ngx.py:321) |
| api-stats | [routes_api_stats.py:85](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_api_stats.py:85) |
| sync-check | [routes_sync_check.py:130](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_sync_check.py:130) |
| table-stats | [routes_table_stats.py:146](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_table_stats.py:146) |
| cmdb | [routes_cmdb.py:98](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_cmdb.py:98) |
| alerts | [routes_alert_pages.py:188](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_alert_pages.py:188) |
| todos | [routes_ops_todo.py:70](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_ops_todo.py:70) |
| trend | [routes_alert_pages.py:647](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_alert_pages.py:647) |
| reports | [routes_inspection.py:165](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_inspection.py:165) |

| 角色 | 读取已授权项目 16 个入口 | 读取另一个现存但未授权项目 | 执行/编辑 |
| --- | --- | --- | --- |
| viewer | 16/16 均 200 | 16/16 均 404 | 无执行、编辑能力 |
| operator | 16/16 均 200 | 16/16 均 404 | 有执行，无编辑 |
| project_admin | 16/16 均 200 | 16/16 均 404 | 五项项目能力齐全 |
| superadmin | 16/16 均 200 | 16/16 均 200 | 全部能力，仍需对象实际存在 |

请求使用空项目测试夹具，证明入口访问门槛；不代表对每种生产数据形态、所有写路由或所有模块完成了全面安全审计。

## 3. 建议如何修订 PRD

1. 把 M1 改为“项目操作控件与当前项目权限一致”：保留合法只读入口，修复跨项目能力并集导致的按钮错显。继续复用固定角色与代码能力，暂不新增表。
2. 把“模块读取限制”和“导航偏好”分别列为独立待决策项。仅在明确业务需求后设计，不以错误的 7/16 基线启动。
3. 删除“隐藏不一致就破坏 fail-closed”的安全定性。隐藏只是展示；路由、对象归属与 DAO Scope 校验才承担安全边界。本次验证的 K8s 错显也未绕过这些边界。
4. 将验收分成入口 GET、动作权限、项目隔离、实际可见性四组，并补上同用户多项目不同角色这一关键场景。继续保留原有可达性守卫，但它们使用超管，不能替代普通角色与混合角色覆盖。
5. 将 `3847 passed` 改为“当前提交的离线全量套件通过，并记录 passed/skipped/failed”。3847 是导航设计稿中 2026-11-20 的历史验收结果，本次未跑全量，不能拿历史数字代表当前证据。
6. 第 86 行“变更文件数/回归用例数 = 0/0”与代码内维护能力映射的方案不相容，应重定为“新增冗余权限数据源 = 0”，实施工时和回归量按实际记录。埋点也需明确成功导航的分母与无权响应归因，404 本身无法区分项目不存在、资源不存在和权限不足。

## 4. 验证结果与限制

本次未修改业务源码、原始 PRD 或既有测试。新增本报告，以及独立规划目录中的评审记录和可重复运行的探针。

| 验证组 | 命令 / 范围 | 结果 |
| --- | --- | --- |
| 权限专项 | `.venv311/bin/python -m pytest -q tests/test_server_rbac.py tests/test_server_scope.py tests/test_server_project_capability.py tests/test_server_web_project_entries.py tests/test_server_memberships.py` | **71 passed** |
| 补充回归 | `.venv311/bin/python -m pytest -q tests/test_server_api_token.py tests/test_server_isolation.py tests/test_server_projects_isolation.py tests/test_server_web_targets.py::test_viewer_cannot_post_but_can_view tests/test_server_web_instances.py::test_viewer_readonly` | **160 passed，1 failed** |
| 评审探针 | `.venv311/bin/python -m pytest -q -s -p tests.conftest .planning/rbac-menu-review-2026-12-01/probe_rbac_menu.py` | **8 passed** |

补充回归唯一失败为 [test_bundle_router_is_included_before_projects_router](/Users/zhangxc/workspace/pspprj/psp-iims/tests/test_server_projects_isolation.py:1757)，断言在顶层 `app.routes` 中找不到 `routes_bundle` endpoint。已单独重跑复现。当前本地依赖为 FastAPI **0.141.1** / Starlette **1.6.0** / httpx **0.28.1**，探针确认顶层 route 类型含 `_IncludedRouter`；[app.py](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/app.py:233)仍先注册 bundle 再注册 projects，且超管 `GET /projects/import` 实际返回 200。这些证据表明本地存在既有测试对路由包装形态的兼容问题，不应把本次回归报告为全绿；本评审没有修改该测试。

探针使用仓库现成隔离夹具，SQLite 与密钥均在临时目录；关闭调度器，并禁止 requests 发起真实网络请求。K8s 混合角色探针使用有效会话 CSRF 提交新建，收到 404，随后查询确认未创建集群。没有连接真实业务数据库、SSH、K8s、模型服务或 webhook。

未运行全量套件与浏览器车道；F4 的最终样式和焦点行为仍需在实施后进行浏览器验证。本报告不包含对全部项目功能的完整渗透测试或依赖漏洞审计。
