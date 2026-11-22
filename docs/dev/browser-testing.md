# 浏览器自动化车道（`tests/browser/`）

**定位**：用**真 Chromium** 打**真 uvicorn**，证明"页面上渲染出来的东西真的能点、能跳、能下"。
它是 **opt-in** 的：默认套件（`pytest -q`）**不含**它，缺 Chromium 时用例 `skip` 而不是红。

| 文件 | 钉住什么 |
| --- | --- |
| `tests/browser/conftest.py` | 夹具与**四条硬约束**（真 uvicorn、跨进程 env、`IIMS_COOKIE_SECURE=0`、绝不连真目标） |
| `test_server_lane.py` | 车道自身：真服务起来了、**子进程用的确实是临时数据目录**、匿名访问受保护页 **303 到 `/login`**、marker 已登记 |
| `test_server_login.py` | 登录成功落首页、错口令与不存在用户给**同一条**中文提示、缺 CSRF 被拒、登出清会话 |
| `test_server_projects.py` | 建 / 改 / 删项目、三张巡检卡片、越权一律 **404** |
| `test_server_inspection.py` | 一键巡检全链路：**303 → 轮询 `status.json` → 下载合并报告** |
| `test_server_reports.py` | 历史报告列表 + 下载 + 借下载口做路径穿越 |
| `test_server_monitoring.py` | 主机监控页（新增主机 → 详情 → 采集页），**绝不提交采集表单** |
| `test_server_shell.py` / `config` / `admin` / `alerts` / `observability` / `integrations` / `bundle` | 全站骨架与 16 入口导航 / 检查项与实例表单 / 用户授权审计 / 告警规则趋势 / 慢SQL·日志·入口·接口·对比看板 / Flink·RocketMQ·K8s·CMDB / 配置包导入——逐模块功能用例 |
| `test_server_llm_settings.py` / `test_server_run_progress.py` | 模型设置页（凭据不回显、MANAGE_SETTINGS 口径）/ 巡检实时明细进度（status.json 形状 + 终态明细渲染） |
| `_functional_helpers.py` | 功能用例共享辅助（唯一项目名、UI 建空项目），非用例模块 |

> 每个用例的编号 / 优先级 / 覆盖矩阵见
> [`playwright-functional-testcases.md`](playwright-functional-testcases.md)（用例表是文档，
> `tests/browser/test_server_*.py` 是可执行事实；两者不一致时以代码为准并顺手改文档）。

## 1. 与 `scripts/smoke_server.py` 的分工（互补，不互相替代）

| | `smoke_server.py` | 浏览器车道 |
| --- | --- | --- |
| 客户端 | `requests`（手写 URL 与表单体） | 真 Chromium（真解析 HTML、真点、真跳转） |
| 证明 | 真 uvicorn 起得来、接口通、**守卫与不变量**（越权、密文不回显） | 页面上**渲染出来的东西可用**：表单字段名对、CSRF 隐藏域非空、303 落点对、下载名对、JS 依赖的接口真被页面用 |
| 不证明 | DOM 是否正确、按钮在不在、跳转对不对 | 权限矩阵的穷举（那属于离线用例） |

一句话：**冒烟管"接口与守卫"，车道管"渲染与交互"。** 两者都要有——车道曾经就是靠它抓到
"`csrf_token` 在导入的 Jinja 宏里渲染成空串"这类**只在真实 DOM 里才看得见**的缺陷。

## 2. 跑法（opt-in）

```bash
.venv311/bin/pip install -e '.[browser]'
.venv311/bin/python -m playwright install chromium     # 一次性下载（~150MB）
.venv311/bin/python -m pytest -m browser -q --ignore=tests/test_ui.py
```

默认套件**不含**它（`pyproject.toml` 的 `markers` 段落里写了理由），所以正常跑全量时用
`-m "not browser"` 排除；`--ignore=tests/test_ui.py` 是因为 `.venv311` 里没有 PySide6。

## 3. 四条硬约束（改 `conftest.py` 之前必读）

1. **必须真 uvicorn 子进程**。FastAPI 的 `TestClient` 跑在测试**进程内**、走 ASGI 直调、
   **不监听任何端口** —— 真 Chromium 连不上。所以 `live_server` 用 `subprocess.Popen` 起
   `uvicorn iims_server.web.asgi:app --workers 1`。`--workers 1` 不是可选：进程内调度器
   **禁止多 worker**（AGENTS.md §2 第 9 条）。
2. **数据隔离要显式传子进程 env**。`tests/conftest.py` 的 autouse 夹具用 `monkeypatch.setenv`，
   只影响**本进程**；子进程必须收到 `IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH` /
   `IIMS_ADMIN_PASSWORD`（与 `scripts/smoke_server.py::_child_env` 同款）。
   护栏：`test_server_lane.py::test_live_server_uses_an_isolated_data_dir` 从页面上反证。
3. **`IIMS_COOKIE_SECURE=0` 不能省**。`iims_server/web/asgi.py` 的默认是 **True**（生产 https 姿态），
   而本车道走 `http://127.0.0.1` ⇒ 会话 cookie 带 `Secure`、**浏览器不会回传** ⇒
   症状是"看起来登录成功但仍是未登录"。**登录相关用例整片挂掉时先查这个。**
   （只对本地 http 调试，不是生产姿态；`docs/dev/server-ops.md` §7.2 记过同一个坑。）
4. **绝不连真实目标**。一键巡检会去连 HTTP 检查项 / 数据库实例 / 主机。本车道的用例
   **只造空项目**（三类对象都没有）⇒ 三个引擎都无事可做、秒级完成、**不发任何外部请求**
   （AGENTS.md §2 第 2 条）。主机的用例只走到"页面打开"，**一次都不提交采集表单**，
   而且用的 IP 是文档段 `192.0.2.9`（不可路由，误提交也一眼能认出来）。
   要测"有数据"的场景，用**假引擎 / 假 SSH** 的**离线**用例
   （`tests/test_server_report_merge.py`），别在车道里造真目标。

## 4. 写用例时的踩坑清单（都是实测踩到的）

- **`page.request` 是独立 cookie 罐**，**不复用**浏览器会话。用它验越权会**假绿**
  （匿名也 404），用它验"有权访问"会**假红**（匿名被跳登录页）。要状态码就用
  `page.goto(url).status`；要"页面自己的会话发请求"就用
  `page.evaluate("async url => (await fetch(url, {credentials:'same-origin'})).status", url)`。
  `test_server_inspection.py::test_run_status_guard_requires_login` 是**唯一**故意用
  `page.request` 的地方——那里要的正是"匿名"。
- **多账号的夹具必须各自 `browser.new_context()`**。`logged_in_page` 与 `viewer_page`
  若都依赖 function 级 `page` 夹具，它们拿到的是**同一个 page 对象**，后建的那个会用自己的
  账号**把先建的会话顶掉**：夹具里的断言在"被顶掉之前"全部通过，只有用例本体突然以超管身份
  跑（越权拿到 200、按钮全渲染），看起来像权限实现坏了。`viewer_page` 里那条
  `assert "系统概览" not in ...` 就是钉这个的护栏。
- **下载要点链接，不要 `page.goto`**。报告是 `Content-Disposition: attachment`，
  导航到附件时 Playwright 直接抛 `Page.goto: Download is starting`。正确姿势：
  `with page.expect_download() as info: page.click('a[href="/runs/N/report"]')`。
- **别在轮询里读 `page.content()`**。轮次终结时页面 JS 会 `location.reload()`，那期间读会撞上
  "执行上下文被销毁"，是**随机红**。直接轮询 `/runs/{id}/status.json`（页面 JS 用的就是它）。
- **别用裸 `requests` 问受保护接口**。它没有会话 cookie，问到的只是跳登录页，
  会以 `JSONDecodeError` 的形式炸掉。要问接口就 `page.evaluate` 走同源 `fetch`。
- **数字与单位常常被标签隔开**（`<span class="num">1</span> 台主机`），
  `assert "1 台主机" in content` 会假红；用 `locator(...).inner_text()` 取整行。
- **文案计数会数错**：详情页三张卡片都提到「一键巡检」，所以要数**表单**
  （`form[action="/projects/{slug}/inspect/http"]`）而不是数文本。
- **原生确认框**：删除项目用 `confirm()`，要 `page.on("dialog", lambda d: d.accept())`；
  页面上没有"确认弹层"这种东西。

## 5. 排障

- **失败时先看 uvicorn 日志**：`live_server` 把它写到临时工作目录的 `uvicorn.log`
  （起服务失败时夹具会把最后 2000 字符打进断言消息）。
- **看到"一直运行中"**：多半是用例不空（去连了真实目标）——那违反第 4 条硬约束。
- **登录相关用例整片挂**：先查 `IIMS_COOKIE_SECURE` 是不是 `0`（第 3 条硬约束）。
- **要证据**：在失败用例里临时加 `page.screenshot(path=...)`，或给
  `browser.new_context()` 加 `record_video_dir=`；车道**刻意不做**视觉回归，所以没有基线图。
- **`EPERM: mkdir '~/Library/Caches/ms-playwright/__dirlock'`**：Playwright 装浏览器时被文件
  沙箱挡住，放开对 Playwright 缓存的写权限后重装即可（与代码无关）。

## 6. 刻意不做（YAGNI，别顺手加）

- **不做视觉回归**（截图基线）：页面改动频繁，基线维护成本远高于收益。
- **不做多浏览器矩阵**（Firefox / WebKit）：服务端渲染 + 极少量原生 JS，Chromium 足够。
- **不进 CI**：本仓库没有 CI 配置，且 CI 里要下 Chromium 才跑得起来。
- **不用它验权限矩阵**：那是离线用例的事（`test_server_projects_isolation.py` 的能力矩阵），
  车道只验"同一份权限在**渲染结果**上也一致"（看得见 ⇒ 404 / 看不见 ⇒ 卡片按角色不同）。
