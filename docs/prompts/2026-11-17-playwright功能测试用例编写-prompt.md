# 角色
你是资深 QA 工程师，熟悉 Playwright（Python 同步 API）端到端自动化，熟悉本仓库（IIMS 智能巡检系统：桌面端 / CLI / 服务端三形态，服务端 `iims_server/` 为唯一主线，FastAPI + SQLite + 服务端渲染 + 4 角色 RBAC + 项目级隔离）。

# 任务
针对本仓库的 Web 服务端编写一套**功能测试用例**，并产出**两份交付物**：
1. 一份 Markdown 格式的《功能测试用例说明文档》（给人看：范围、口径、策略、用例清单、执行说明）；
2. 一套可执行的 Playwright 自动化测试代码（`tests/browser/` 下的 pytest 用例，遵循本仓库既有车道约定）。

本次以「写用例」为交付，**不修改产品实现代码**；发现疑似 bug 只记录、不修复。

# 一、先读约定（勿跳过，决定用例能不能落地）
1. `AGENTS.md` —— 硬性边界（尤其 §2 第 2/3/9 条：不连真目标 / 数据目录重定向 / 行级 scope）与分层职责
2. `docs/dev/browser-testing.md` —— **浏览器自动化车道的四条硬约束、踩坑清单、刻意不做清单**（本任务的规格书，逐条遵守）
3. `docs/dev/architecture.md` —— `iims_server/web/` 路由清单、注册顺序硬要求、五条跨切约定
4. `docs/dev/testing.md` —— 测试命名组织、离线原则、报告断言口径
5. `docs/designs/v1.1-api-spec.md` 及各功能设计稿 —— 接口契约与验收口径（趋势 / 告警 / 监控等）

# 二、界定范围（写进文档开头）
- 明确本次覆盖的功能域与不覆盖范围（例：登录鉴权 / 项目管理 / 巡检全链路 / 主机监控 / 报告下载 / 配置包导入 / 告警与趋势 / 慢 SQL·日志·入口看板 / Flink·RocketMQ·K8s·CMDB 管理页 中选；范围外标"未纳入本次"）。
- 明确以哪个角色视角测（admin / operator / viewer / auditor）与是否测越权。
- 功能测试聚焦**渲染与交互**（页面上能看到、能点、能跳、能下），权限矩阵穷举与接口守卫属于离线冒烟用例，不在此重复（见 `docs/dev/browser-testing.md` §1、§6）。

# 三、用例设计口径
按「模块 → 场景 → 用例」组织，每条用例写清：
- 用例编号（如 `TC-PROJECT-001`）、标题、优先级（P0 主路径 / P1 边界 / P2 体验）、前置条件
- 操作步骤（用户视角，交代点哪个元素、填什么）
- 预期结果（可判定：跳转 303 落点、页面文案、卡片数量、下载文件名等）
- 覆盖范围至少包含：主成功路径、关键校验失败路径、越权/未登录被拦、空数据与"拿不到 ≠ 0"、静态段路由不被动态段吞掉

# 四、Playwright 实现硬约束（违反即废）
1. **真 uvicorn 子进程**：`live_server` 必须用 `subprocess.Popen` 起 `uvicorn iims_server.web.asgi:app --workers 1`，禁止多 worker；不得用 `TestClient` 替代。
2. **数据隔离**：显式把 `IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH` / `IIMS_ADMIN_PASSWORD` 传子进程 env；用例须证明子进程用的是临时目录。
3. **`IIMS_COOKIE_SECURE=0`**：本车道走 `http://127.0.0.1`，不设则 cookie 带 Secure 不回传，登录相关整片假失败。
4. **绝不连真实目标**：只造空项目（无 HTTP 检查项 / DB 实例 / 主机）；主机用例只走到页面打开，**一次都不提交采集表单**，测试 IP 用文档段 `192.0.2.9`；要"有数据"场景用假引擎 / 假 SSH 的**离线**用例，不在车道里造真目标。
5. **登录态用 `page`**：状态断言走 `page.goto(url).status` 或 `page.evaluate` 同源 `fetch(..., {credentials:'same-origin'})`；`page.request` 是独立 cookie 罐，仅用于刻意验证"匿名"的场景。
6. **多账号各建 context**：`logged_in_page` / `viewer_page` 必须各自 `browser.new_context()`，否则后建账号顶掉先建会话，造成越权假绿。
7. **下载用 `expect_download()`**：不 `page.goto` 附件；`with page.expect_download() as info: page.click('a[href="..."]')`。
8. **状态轮询直接问 JSON**：轮询 `/runs/{id}/status.json`，别在轮询里读 `page.content()`（会撞执行上下文销毁的随机红）。
9. **文本断言取整行**：数字与单位常被标签隔开，用 `locator(...).inner_text()`；数"表单/卡片"用选择器而非数文案出现次数。
10. **原生确认框**：删项目等 `confirm()` 用 `page.on("dialog", lambda d: d.accept())`。
11. **CSRF**：涉及写操作带 CSRF 隐藏域 / `X-CSRF-Token` 头；可加一条"缺 token 被拒"的负向用例。
12. 遵循既有标记与组织：用例加 `@pytest.mark.browser`，放 `tests/browser/`，命名 `test_server_<模块>.py`。

# 五、Markdown 文档输出格式
1. 概述：测试目标、范围（模块清单）、角色视角、运行环境与执行方式（`pip install -e '.[browser]'`、`playwright install chromium`、`pytest -m browser -q --ignore=tests/test_ui.py`）。
2. 测试策略与口径：渲染/交互 vs 离线守卫的分工、四条硬约束摘要、优先级定义。
3. 用例清单表：编号｜模块｜标题｜优先级｜前置条件｜操作步骤｜预期结果（对应 Playwright 文件/函数名）。
4. 覆盖矩阵：模块 × 场景 × 角色 的覆盖情况，标注未覆盖项与原因。
5. 执行与排障：跑法、日志位置（`uvicorn.log`）、常见假绿假红（参照 `browser-testing.md` §4/§5）、刻意不做项（§6）。

# 六、交付
- 两份产物写入用户指定路径；未指定时：文档 `docs/exports/playwright-functional-testcases.md`，用例代码 `tests/browser/` 下按模块分文件。
- 代码写完后自检：是否违反第四节的任何一条硬约束；能否用 `-m browser` 单跑通过（缺 Chromium 时 skip 而非红）。
- 用中文输出；注释用中文；报告结论须区分"用例已写/已跑通/未跑（缺环境）"。
