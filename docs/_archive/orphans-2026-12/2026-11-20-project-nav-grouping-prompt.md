# 提示词：项目二级导航两行分组改造实施

> 使用方式：把下面整段提示词交给在本仓库工作的编码代理即可执行。设计依据（已拍板，
> 不许在实施时重开方案讨论）：`docs/designs/2026-11-20-project-nav-grouping-design.md`。

---

## 任务

把项目级二级导航（16 个平铺 tab）改造成**两行分组**形态：第一行 4 个组名链接
（当前组高亮），第二行只显示当前组的 tab。按设计稿 §3 的权威归属分组：

- **巡检执行**（6）：应用巡检 targets / 数据库巡检 instances / 主机巡检 monitoring /
  数据同步 flink / 消息队列 rocketmq / K8s 集群 k8s
- **监控看板**（4）：日志监控 logs / 入口看板 ngx / 接口调用分析 api-stats / 数据对账 sync-check
- **资产容量**（2）：表空间一览 table-stats / 资产台账 cmdb
- **运营闭环**（4）：告警管理 alerts / 运维待办 todos / 趋势分析 trend / 历史报告 reports

## 只许动两处

1. `iims_server/web/templates/_project_nav_macro.html`
   - 宏签名 `(slug, name, context_path, current_path)` **不许变**（40+ 调用模板零改动）；
   - `entries` 改为组结构；组行每个组名是链接（href = 该组第一个入口，见设计稿 §4.1）；
   - **四组 tab 行全部渲染进 HTML，非当前组行加 `hidden` 属性**——这是红线：
     `tests/test_server_web_project_entries.py` 从 `<nav class="project-nav">…</nav>` 块里
     抽 href 断言 16 个入口全在且全可达，"只渲染当前组"会让守卫红；改守卫 = 降级，禁止；
   - active 组推导：现有 `first`（路径首段）查入口→组映射；不在映射里（项目详情页、
     慢 SQL / db-tools / 轮次详情等无 active tab 的深层页）时默认展开第一组、组行无高亮；
   - tab 行保持既有渲染约定：非 active 项**不输出 class 属性**（连空格都不留）；
   - 宏头部注释同步改写：入口清单改成 4 组形态（含归属理由，引用设计稿 §3），
     计数说明保留"权威 16 入口"口径。
2. `iims_server/web/static/app.css`
   - `.project-nav` 从横向 flex 改纵向容器（组行 + 4 个 tab 行），保留 `--panel/--line/`
     `--shadow-1` 外观与 `overflow-x: auto` 兜底；
   - 原 `.project-nav a` tab 样式收窄为 `.nav-tabs a` 族，新增 `.nav-groups a` 族
     （组名样式，高亮复用 `--sb-active-*` 变量，**不新增颜色字面量**）；
   - `@media (max-width: 720px)` 既有规则保留。

## 禁止事项

- 不增删入口、不改任何路径与 tab 文案（`_CAPABILITY_PATHS` 一字不动）；
- 不引入任何 JS、不用 `<details>` / hover 下拉；
- 不改 `tests/test_server_web_project_entries.py`（它原样通过才算数）；
- 不新增阈值/颜色/图标等任何顺带装饰；
- `iims/core` 与 `iims_server` 不 import Qt（本任务不涉及，但别顺手加）。

## 验证（全部要在交付前跑绿）

```bash
# 1) 守卫（零改动原样通过：16 href 全在 + 全可达）
.venv311/bin/python -m pytest tests/test_server_web_project_entries.py -q
# 2) 页面相关离线套件
.venv311/bin/python -m pytest -q -k "web or monitoring or alert" --ignore=tests/test_ui.py
# 3) 全量离线
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py
```

再按 `docs/dev/browser-testing.md` 四条硬约束（真 uvicorn 子进程 / 显式传子进程 env /
`IIMS_COOKIE_SECURE=0` / 绝不连真实目标）起本地服务，用 Playwright 无头 Chromium 验收：

- 每个 tab 页：active tab 所在组展开、其余三组行 `hidden`；active tab 高亮与改造前一致；
- 项目详情页与深层页：默认展开「巡检执行」组、无 tab 高亮；
- 组名链接可点、落点为该组第一个入口；
- 1280 / 1440 / 1920 三档视口 `document.querySelector('nav.project-nav')` 的
  `scrollWidth == clientWidth`（无横向溢出）；
- 深浅主题各截一张导航区截图留档。

## 交付物

- 两处代码改动 + 宏注释更新；
- 如实报告测试结果（哪条绿哪条红）；浏览器验收证据（截图路径）与测量数值写进回复；
- **不要提交 git**（由人确认后再走 `develop` 分支提交流程，见 AGENTS.md §7）。
