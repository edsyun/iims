# 浏览器自动化测试（可选车道）设计

> **范围**：用真实 Chromium 跑通 IIMS Web 的关键用户旅程，作为**可选车道**补上"HTTP 层看不到的
> 渲染与交互缺陷"。**不做** CI 流水线（另开一篇）。
> **状态**：设计已评审修订（2026-09-18）。实施计划已归档至
> [`docs/_archive/v1.0/superpowers-plans/2026-09-18-browser-automation-testing-plan.md`](../../_archive/v1.0/superpowers-plans/2026-09-18-browser-automation-testing-plan.md)
> （计划里 §0 是 23 条逐条修正，本文是与之对齐后的设计）。

---

## 1. 现状（都是实测/读码确认过的）

| 事实 | 出处 |
| --- | --- |
| 服务端 HTTP 测试全部走 FastAPI **`TestClient`**（进程内 ASGI，**不监听端口**） | `tests/test_server_web_*.py` 全量 |
| 服务端冒烟 `scripts/smoke_server.py` 用**真 uvicorn 子进程 + 真 HTTP**，不入 pytest 集合 | `AGENTS.md` §6、`docs/dev/testing.md` §5 |
| 桌面端冒烟 `scripts/smoke_ui.py` 用 **Qt Offscreen**，不入 pytest 集合 | 同上 |
| 仓库既有明确立场：**真浏览器不进 pytest**（离屏/CI 没有 Chromium） | `tests/test_server_web_nested_forms.py` 模块说明 |
| Playwright **已经装好**：`.venv311` 里有 playwright 1.63 + pytest-playwright 0.9；`[browser]` extra 已落 `pyproject.toml` | `pyproject.toml`、`.venv311/lib/python3.11/site-packages/` |
| `pytest-base-url` 插件已在（供 `--base-url` / `base_url` 夹具） | 同上 |
| 生产 ASGI 入口是 **`iims_server.web.asgi:app`**；`cookie_secure` 由 `IIMS_COOKIE_SECURE` 决定，**默认 True**（https 姿态） | `iims_server/web/asgi.py` |
| 一键巡检的真实链路：**POST 表单 → 303 `/runs/{id}` → 页内 JS 每 3s 轮询 `/runs/{id}/status.json` → 状态变则 `location.reload()`** | `web/routes_inspection.py` + `templates/run_detail.html` |
| 报告入口只有两处：`/runs/{id}/report`（每轮、从 DB 重建）与 `/projects/{slug}/reports`（按日归档） | 同上 |
| 越权一律 **404**（统一口径，无存在性 oracle）；RBAC 走**依赖 + 异常处理器**，不是装饰器 | `web/deps.py`、`web/app.py` 的 `PermissionError` 处理器 |
| 现在**没有** `.trae/mcps/`、没有 Chrome DevTools MCP 配置、没有 `chrome_mcp_client.py` / `BrowserOps` | 全仓 glob 为空 |

---

## 2. 已拍板的决策

1. **只用 Playwright**（一套工具）。原设计想"Chrome DevTools MCP 做 Agent 交互 + Playwright 做回归"，
   但：MCP 那套从未在本仓库落地（无配置、无代码），而 Playwright 一样能驱动 Agent 的交互式操作
   （`page.click/fill/screenshot` 就是那组原子操作）。**维护两套工具是纯成本**。
2. **必须真 uvicorn 子进程**：`TestClient` 不监听端口，真实浏览器连不上。这是本车道的**地基**。
3. **opt-in**：`@pytest.mark.browser`；**默认 `pytest -q` 不跑它**（用 `-m "not browser"` 排除）；
   缺 Chromium 时 `skip` 而不是红。理由：仓库既有立场是"真浏览器不进 pytest"，而离线/CI 机器没有 Chromium。
4. **隔离靠 context，不靠重启浏览器**：`browser` 是 **session 级**（起一次贵），
   `context` / `page` 是 **function 级**（cookie/localStorage 全干净）。
5. **数据隔离要跨进程**：测试进程里的 `monkeypatch.setenv` **影响不到 uvicorn 子进程**，
   所以由夹具**显式传** `IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH`。
6. **绝不连真实目标**：只造空项目（没有检查项/实例/主机）⇒ 三个引擎都无事可做，只出一份空报告。
   要测"有数据"的场景就用**假引擎**注入。
7. **不改 `iims/core` / `iims_server` 的任何行为**：本车道只**观察**；发现缺陷另开修复任务。
8. **优先级**：P0 登录/会话 → P0 项目与三张卡片 → P1 一键巡检全链路 → P1 历史报告 → P2 主机监控页。

---

## 3. 目录结构与模块职责

```
tests/browser/
├── __init__.py                  # 标记为包
├── conftest.py                  # live_server / base_url / browser / page / logged_in_page / viewer_page
├── test_server_login.py         # P0 登录、登出、CSRF、统一错误文案、防用户名枚举
├── test_server_projects.py      # P0 建/改/删项目、三张巡检卡片、权限可见性
├── test_server_inspection.py    # P1 一键巡检全链路（提交 → 轮次 → 轮询 → 三合一报告）
├── test_server_reports.py       # P1 历史报告列表 / 下载 / 路径穿越
└── test_server_monitoring.py    # P2 主机监控页（**不触发真 SSH**）
docs/dev/browser-testing.md      # 车道说明：依赖、隔离、与冒烟的分工、排障
```

命名沿用仓库约定 `tests/test_server_*.py`（见 `docs/dev/testing.md` §1），**不要**再套 `scripts/` 一层
——浏览器测试不是"脚本"，`scripts/` 在仓库里是给**独立冒烟入口**用的。

**模块职责矩阵**

| 模块 | 调用方 | 职责 |
| --- | --- | --- |
| `conftest.py::live_server` | 所有浏览器用例 | 起真 uvicorn 子进程（临时数据目录 + 空闲端口 + 探活），会话结束收掉 |
| `conftest.py::page` | 用例 | function 级 context/page（隔离单位） |
| `conftest.py::logged_in_page` / `viewer_page` | 用例 | 走**真实登录表单**拿到两种角色的页面 |
| `test_server_*.py` | pytest / 人工 | 用例本身：只断言**页面渲染出来的事实** |

---

## 4. 夹具设计（本车道的地基）

### 4.1 夹具链与作用域

```
live_server (session)  ──►  base_url (session, 覆盖 pytest-playwright 的同名夹具)
        │
        └─► browser (session, Chromium)  ──►  page (function)  ──►  logged_in_page / viewer_page (function)
```

- `live_server`：`tmp_path_factory` 里建数据目录 → 子进程跑 `iims-server init`（写库/密钥/首个超管）
  → 起 `uvicorn iims_server.web.asgi:app --workers 1` → `wait_for_http("/healthz")` 探活 → yield base_url
  → finally `terminate()`（超时再 `kill()`）。
- `base_url`：**刻意覆盖** `pytest-playwright` 的同名夹具，于是用例里可以写 `page.goto("/login")`，
  不必到处拼绝对地址、也不需要 `--base-url` 命令行参数。

### 4.2 三条必须写进代码注释的约束

1. **跨进程 env**：`IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH` / `IIMS_ADMIN_PASSWORD` /
   **`IIMS_COOKIE_SECURE=0`**。
   最后一条最容易漏：`asgi.py` 的 `cookie_secure` **默认 True**（生产 https 姿态），而本车道走
   `http://127.0.0.1` ⇒ 会话 cookie 带 `Secure`、**浏览器不会回传** ⇒ **登录永远失败**，
   症状是"看起来登录成功但仍未登录"（`server-ops.md` §7.2 记过同一个坑）。
2. **不连真实目标**：用例只造空项目。要"有数据"就跑假引擎（与 `tests/test_server_report_merge.py`
   同款注入），**绝不**在浏览器车道里连真 HTTP / 数据库 / SSH。
3. **opt-in**：缺 Chromium → `pytest.skip`；默认套件不含本车道。

---

## 5. 测试清单（每条都对得上真实路由/选择器）

> 下面每条都注明**真实入口**。实施时若选择器对不上，以页面源码为准，**不要改断言迁就实现**。

### 5.1 P0 登录 / 会话（`test_server_login.py`）

| 用例 | 真实事实 |
| --- | --- |
| 登录页渲染 | 字段 `username` / `password` / `csrf_token`（隐藏域，**非空**） |
| 登录成功 | 跳 `next`（默认 `/`），首页含**「系统概览」**（**没有** `/dashboard`） |
| 密码错 | 文案**统一**「用户名或密码错误」，容器 `<div class="alert error">`（**没有** `.error-message`） |
| 用户不存在 | 与密码错**同一句文案**（防用户名枚举）—— 用页面钉住这条安全设计 |
| 缺 CSRF | 服务端 **400**（不是 403），且**没有**登录成功 |
| 登出 | **POST 表单**（不是 `<a href="/logout">`）；登出后访问 `/` 被送回 `/login` |

### 5.2 P0 项目与三张卡片（`test_server_projects.py`）

| 用例 | 真实事实 |
| --- | --- |
| 建项目 | `/projects` **列表页内嵌表单**（`name`/`customer`/`note`/`slug`，都是 `input`）；**没有** `/projects/new` |
| 项目详情 | `/projects/{slug}`（**按 slug**；中文项目名只能用于文本断言） |
| 改名 | 详情页表单 `POST /projects/{slug}` |
| 删除 | 详情页表单 `POST /projects/{slug}/delete` + **原生 `confirm`**（要 `page.on("dialog")`） |
| 卡片 | 三张卡片都提到「一键巡检」，但**表单只有一个**（`form[action="/projects/{slug}/inspect/http"]`）——数文案会数出 5 个 |
| 越权 | **404**（不是 403）；viewer 看不到巡检按钮、看到「没有立即巡检权限」 |

### 5.3 P1 一键巡检全链路（`test_server_inspection.py`）—— 最关键

| 步骤 | 真实事实 |
| --- | --- |
| 触发 | 「一键巡检」是 **POST 表单**，提交后 **303 → `/runs/{id}`** |
| 进度 | 详情页内联 JS **每 3s** 轮询 `/runs/{id}/status.json`，状态一变就 `location.reload()` |
| 完成判据 | 页面徽标不再是「运行中」（空项目秒级完成） |
| 报告 | `/runs/{id}/report`（**从 DB 重建**，文件名带 `_run<id>`），三块分区（HTTP / 数据库 / 主机）都在 |
| 卡片 | 项目页「上次巡检」指向**同一轮**（三张卡片共用一轮） |

### 5.4 P1 历史报告（`test_server_reports.py`）

| 用例 | 真实事实 |
| --- | --- |
| 列表 | `/projects/{slug}/reports`；只列**认得出日期**的报告（`..._run<id>.html` **不**在列表里） |
| 下载 | 列表里的「下载」→ `/projects/{slug}/reports/{filename}`，`expect_download()` 拿到 `.html` |
| 路径穿越 | `../` 之类必须 **404**（安全回归，UI 路径也钉一遍） |

### 5.5 P2 主机监控页（`test_server_monitoring.py`）

| 用例 | 真实事实 |
| --- | --- |
| 新增主机 | `/projects/{slug}/monitoring/hosts/new`（字段以模板为准） |
| 采集页可达 | `/projects/{slug}/monitoring/collect` **只看页面**，**绝不点提交**（点了会真 SSH） |

---

## 6. 错误处理、策略与边界

### 6.1 失败时留证据

- `live_server` 把 uvicorn 输出写进 `uvicorn.log`（**不**用 PIPE：没人读会写满缓冲区卡死服务）；
  用例失败时先看它。
- 需要时在用例里 `page.screenshot(path=...)`；排障三件套写进 `docs/dev/browser-testing.md`：
  截图 + `uvicorn.log` + 当轮的 `run_id`。

### 6.2 与既有冒烟/单测的分工

| 车道 | 覆盖 | 不覆盖 |
| --- | --- | --- |
| `pytest -q`（默认套件） | 逻辑、守卫、权限、报告渲染（**离线**） | 真实浏览器的渲染与交互 |
| `scripts/smoke_server.py` | HTTP 层：真 uvicorn + `requests`，接口与守卫 | 页面里 JS 驱动的行为（轮询、确认框、下载） |
| **本车道** | 真浏览器里"能点、能跳、能下"，含 **JS 轮询**与**原生 confirm** | 不做视觉回归、不做多浏览器矩阵、不进默认套件 |

**三者互补**：`TestClient` 看得见"响应对不对"，浏览器车道看得见"**点下去真的发生了吗**"。

### 6.3 与数据/目标隔离的边界

| 场景 | 处理 |
| --- | --- |
| 数据库 | 临时数据目录里的 SQLite（**子进程 env 显式传**），不连真实 MySQL/Redis/Doris |
| HTTP 检查项 | 用例只造空项目；要非空就用**假引擎** |
| SSH 采集 | **只到采集页为止**，绝不点提交（与 `smoke_server.py` 同款约定） |
| 飞书 webhook | 不配；要验证通道就用页面上的「发送测试通知」并在测试里换掉发送器 |
| 报告落盘 | 落在临时数据目录；浏览器下载由 Playwright 收在它自己的临时目录 |

### 6.4 CI（预留，另开一篇）

本设计**不建** CI 流水线。将来接入时的关键点只有三条：装 `[browser]` + `playwright install chromium`、
用 `-m browser` 单独一条 job、失败时上传 `uvicorn.log` 与截图。

---

## 7. 文档同步（实施时一起改）

- `AGENTS.md` §6：加浏览器车道命令，并**写明它不在默认套件里**。
- `docs/dev/browser-testing.md`（**新建**）：opt-in 姿势、为什么必须真 uvicorn、
  `IIMS_COOKIE_SECURE=0` 这个坑、与冒烟的分工、排障。
- `docs/dev/testing.md`：只加**一句话**指向上面那份（细节不复制，避免两处漂移）。
- **不**改 `AGENTS.md` §2 的守卫条目（第 2 条讲"不连真实目标"、第 9 条讲 scope-first，
  本车道与它们不是一回事；本车道自己的边界写在 `docs/dev/browser-testing.md`）。

---

## 8. 明确不做（YAGNI）

- **不做 CI 流水线**（另开一篇）。
- **不改 `iims/core` / `iims_server` 的任何行为**（只观察）。
- **不做 Chrome DevTools MCP 封装**（见 §11：从未落地，且与 Playwright 重复）。
- **不做 `BrowserOps` 业务封装**（Agent 直接用 Playwright 的原子操作；封装层没有第二个调用方）。
- **不做视觉/截图回归**、**不做多浏览器矩阵**（只 Chromium）。
- **不把本车道塞进默认 `pytest`**。
- **不覆盖权限矩阵**（那由 `tests/test_server_isolation.py` / `test_server_scope.py` 负责；
  本车道只在**页面**上验"按钮该不该出现"，且用真实 viewer 账号，不用 root 假装）。
- **不测真实 SSH 采集**、**不连真实数据库**。

---

## 9. 被否定的替代方案

| 方案 | 为什么否掉 |
| --- | --- |
| 用 `TestClient`（`server_app`）驱动浏览器 | `TestClient` 是进程内 ASGI，**不监听端口**，真实浏览器连不上。这是原设计的致命误解 |
| Chrome DevTools MCP + Playwright 两套工具 | 本仓库从未落地 MCP 侧（无配置、无代码），而 Playwright 已能覆盖同样的原子操作；两套工具 = 双份夹具与文档 |
| 每个用例起一个 Chromium | 20+ 用例会拖到分钟级；隔离靠 **context** 就够（cookie/localStorage 都干净） |
| `async_playwright` + `async def` 测试 | 需要 `pytest-asyncio`（本仓库没装也不该为它装）；sync API 与 `pytest-playwright` 内置夹具同模型 |
| 把浏览器测试放进默认 `pytest -q` | 会让没装 Chromium 的机器（离线/CI）红或挂；仓库既有立场就是"真浏览器不进 pytest" |
| 用 Selenium | 生态与自动等待都不如 Playwright；本仓库也不引第二套浏览器驱动 |
| 在 `iims_server` 里加浏览器相关代码 | 违反 AGENTS.md §2 第 1 条（服务端不碰图形/浏览器库），测试代码也不该进生产包 |

---

## 10. 实施顺序

细节与逐条代码见实施计划；顺序：

1. `pyproject.toml`：`[browser]` extra（**已落**）+ 登记 `browser` marker。
2. `tests/browser/conftest.py`：**地基**（`live_server` → `base_url` → `browser` → `page` → 两种角色页）。
3. P0 登录/会话 → 4. P0 项目与卡片 → 5. P1 一键巡检 → 6. P1 历史报告 + P2 主机监控页。
7. `docs/dev/browser-testing.md` + `AGENTS.md` §6 + `docs/dev/testing.md` 一句话。

**通过判据**：默认套件 `-m "not browser"` 全绿；`-m browser` 全绿；`smoke_server.py` 全绿（三者互不干扰）。

---

## 11. 本版对原设计的修订（**重要：请照本版行事**）

原设计（`397eb974` 之前那版）在**架构与事实**两层都有问题，逐条列出改了什么：

| # | 原设计 | 实际 | 本版 |
| --- | --- | --- | --- |
| 1 | "与现有 `server_app` 夹具（临时目录+库+密钥）集成" | `TestClient` 不监听端口，浏览器连不上 | 新增 `live_server`（真 uvicorn 子进程）作为地基（§4.1） |
| 2 | "两套工具混合：MCP 做 Agent 交互 + Playwright 做回归" | MCP 侧在本仓库**从未落地**（无配置/无代码），`chrome_mcp_client.py` 与 `BrowserOps` 都不存在 | 收窄为**只用 Playwright**（§2.1、§9）；Agent 交互用同一套原子操作 |
| 3 | 夹具用 `async_playwright` + `async def` | 需要 `pytest-asyncio`（未装）；与同步夹具混用不成立 | 全改 sync API（§2.4） |
| 4 | "每个用例启动独立浏览器实例" | 与"session 复用以提速"自相矛盾，且慢 | browser=session、context/page=function（§2.4） |
| 5 | `tests/browser/scripts/test_*.py` | 仓库命名约定是 `tests/test_server_*.py`；`scripts/` 无作用 | 改名（§3） |
| 6 | "Playwright **未安装**"、"新增 `[browser]` 依赖" | `[browser]` 已在 `pyproject.toml`，`.venv311` 已装 playwright 1.63 / pytest-playwright 0.9 | §1 现状改为"已装"；实施只需补 marker（§10） |
| 7 | "Chrome DevTools MCP **已连接**（`.trae/mcps/`）" | 本仓库**没有**该目录、没有 MCP 配置（那是当时那台机器的现状，不该写进仓库文档） | 删掉这条现状；相关封装整体不做（§8） |
| 8 | 测试用例用 `.error-message`、「密码错误」、`/dashboard`、`/projects/new`、`admin` 账号、403 越权、`/api/projects`、`data-action=...`、`/reports` | 全都不符：容器是 `.alert.error`、文案统一「用户名或密码错误」、首页是「系统概览」、建项目在列表页内嵌表单、账号是 `root`、越权 **404**、**没有** JSON API、没有 `data-action`、报告入口是 `/runs/{id}/report` 与 `/projects/{slug}/reports` | §5 逐条换成真实事实；用例清单重写 |
| 9 | "测试数据通过 API 创建（`POST /api/projects`）" | **没有**这种 JSON API（服务端是 SSR 表单） | 数据准备走**页面表单**或 `requests` 会话，与真实业务同路径（§5） |
| 10 | "不共享浏览器实例（两套工具各自启动）" | 只剩一套工具了 | 改为"共享 browser、隔离 context"（§2.4） |
| 11 | 未说明与默认 `pytest` 的关系 | 仓库明确"真浏览器不进 pytest" | 明确 opt-in + marker + 缺 Chromium skip（§2.3） |
| 12 | 未提 `IIMS_COOKIE_SECURE` | `asgi.py` 默认 `cookie_secure=True`，走 http 时 **Secure cookie 不回传 ⇒ 登录永远失败** | 夹具 env 必须带 `IIMS_COOKIE_SECURE=0`（§4.2） |
| 13 | 未提"测试进程 env 改不到子进程" | `monkeypatch.setenv` 只影响本进程 | 夹具**显式**把 `IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH` 传给子进程（§2.5） |
| 14 | 用 `rbac.require(role)` **装饰器**描述权限 | 实际是 FastAPI **依赖** + `PermissionError` → 404 处理器 | §1 更正 |
| 15 | 文档同步要改 `AGENTS.md` §2 第 2/9 条 | 位置不对（那两条讲别的） | 只改 §6，细节进 `docs/dev/browser-testing.md`（§7） |
| 16 | 用 `count() >= 0`、以及"用 root 期望 403"这类断言 | 前者恒真、后者恒假——等于没测 | 计划里已删/改写；§5 用"造数据 + 数具体值"与"真实 viewer 账号" |
