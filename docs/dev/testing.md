# 测试与离屏冒烟

> 本文是 [`AGENTS.md`](../../AGENTS.md) 的子文档。总纲与硬性边界见 AGENTS.md §2，此处只讲**怎么写测试**。

## 1. 命名与组织

- 一个模块对应一个 `tests/test_<模块>.py`；数据库相关用 `test_db_*.py`（如 `test_db_checkers.py`）；
  界面层相关用例放 `tests/test_ui.py`。
- 全部用例**离线**：不连真实数据库、不发外部网络请求（硬性边界，见 AGENTS.md §2 第 2 条）。
- 会落盘的用例必须先重定向数据目录（`config.DATA_DIR` / `config.REPORTS_DIR` /
  `report_module.REPORTS_DIR` / `db_config.DATA_DIR`），否则会污染真实的 `~/Documents/巡检报告`。
  现成范例：`scripts/smoke_ui.py`、`tests/test_config.py`。
- 项目化（v0.3）后还要处理 `config.ACTIVE_PROJECT` 这个**进程级全局**：用
  `monkeypatch.setattr(config, "ACTIVE_PROJECT", "p-0001")`（自动复位），或在 `finally` 里
  `config.set_active_project(None)`，否则用例之间会串项目。范本：`tests/test_projects.py` 的
  `data_dirs` fixture、`tests/test_ui.py` 的 `project_dirs` fixture。
- `tests/conftest.py` 有一个 **autouse 夹具**，把 `storage.SETTINGS_DIR`（「数据存储目录设置」的固定
  位置，默认指向真实用户目录）重定向到临时目录。这样所有用例默认处于"未配置存储目录"状态，
  `cli.main()` / `main._ensure_storage_dir()` 不会读到或写到真实配置——**新用例不必自己处理**。
  用例若改了 `config.DATA_DIR` 等路径，同时要固定 `config.TARGETS_PATH` / `config.SHARE_PATH` /
  `db_config.DATA_DIR` / `report.REPORTS_DIR`，否则调过 `storage.apply()` 的用例会把新路径泄漏给
  后续用例（`project_dirs` fixture 已把这 6 个一起固定，可直接复用）。

## 1.1 离屏测试必须桩住"会真弹出的模态框"

`QT_QPA_PLATFORM=offscreen` 下，`QDialog.exec()` / `QMessageBox.information()` 这类模态调用
**会一直阻塞**——表现为整个 pytest 进程挂死（不是失败），排查成本很高（真实发生过：
`project_picker._import_bundle()` 里漏桩 `BundlePassphraseDialog`，一次跑挂 60 秒超时）。

改界面流程时，**把这条流程上所有模态入口都列一遍再写断言**：

| 入口 | 桩法 |
| --- | --- |
| `QMessageBox.information / warning / question / critical` | `monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: None)` |
| 模块内导入的对话框类（如 `picker_mod.BundleImportDialog`） | 替换成带 `exec()` / 取值方法的桩类（**桩在模块命名空间上**） |
| `QFileDialog.getOpenFileName / getSaveFileName` | 整个替换 `picker_mod.QFileDialog`，或用 `staticmethod` 覆盖 |
| 只填字段、不 `exec()` 的对话框 | 直接构造并调 `accept()` / `collect()`，不需要桩 |

范本：`tests/test_ui.py` 里的 `_stub_passphrase_dialog` / `_stub_import_dialog` / `_stub_file_dialog`。

## 2. 数据库用例的统一模式

```python
# 构造假 handler（按 SQL 返回数据）→ 注入假连接 → 调用被测入口
fake = _FakeMysqlConn(_slow_sql_handler())
check = check_db_instance(instance, _connect=lambda i: fake)
```

- 参考 `tests/test_db_checkers.py` 的 `_FakeMysqlConn` / `_FakeRedis`、`_slow_sql_handler` /
  `_doris_handler`（后者带 `seen` 列表，可断言实际下推的 SQL 与参数）。
- **假 handler 遇到未预期的 SQL 必须 `raise AssertionError(f"未预期的 SQL: {sql}")`**，
  这样新增查询会立刻暴露，而不是静默返回空、把测试变成假绿灯。
- 不连真实库也**不要**用 SSH、真实实例、真实 webhook 去"验证"。

## 3. 改断言前先确认谁对

本仓库出现过多次**测试自身写错**的案例：

| 现象 | 真相 |
| --- | --- |
| 分组统计断言写成不可能的值 | 测试错，不是实现错 |
| `dlg.echoMode() == 2` 恒为 False | PySide6 6.11 枚举不能与 `int` 比较，要用 `QLineEdit.EchoMode.Password` |
| 越界端口断言失败 | `QSpinBox` 会 clamp 到 `range()` 内，需先临时放宽 `setRange` |

遇到失败先判断是「实现错」还是「测试错」，**不确定就问**。不要为了绿灯去改实现或放宽断言。

## 4. 报告类断言：用 `_flat()` 折叠标签间空白

HTML 渲染器只在「每行首个 `<td>`」前换行、后续 `<td>` 相邻，**原始空白不可靠**：
照着 probe 输出写断言会写出既难读又易碎、还容易写错的用例。

`tests/test_report.py` 的约定是先用 `_flat()` 把 `>` 与 `<` 之间的空白压掉（不动单元格内文本），
再按「单元格序列」比对：

```python
html = _flat(render_html(_http_ok_report(), db_report=_db_report(_db_checks())))
assert "<td>订单库</td><td>MySQL</td><td>8.0.36</td>" in html
```

**删除渲染器/格式时**：先逐条比对被删用例与其对应用例，把**缺失的断言并入**保留的用例后再删，
否则会静默丢失覆盖。2026-09-13 去掉 Markdown 报告时就是这么做的
（原 `test_render_markdown_*` 的计数、明细字段、各系统汇总数字、口径说明等断言并入
`test_render_html_*`）。

## 5. 离屏冒烟（不入 pytest 集合）

`scripts/smoke_ui.py` 覆盖 `MainWindow` 完整流程：真实 `QThread` 跨线程信号 + 假驱动，
跑完即删临时目录，**不进 pytest 集合**。

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py
```

覆盖点：窗口构造 / 表格建模 / 历史列表（仅 HTML，忽略 `.md`）/ 对话框校验 /
mock 整轮巡检落盘与状态栏 / **不自动弹预览** / 预览入口 / 分享（微信剪贴板 + 飞书 mock）/
页签结构 / 链式巡检与合并报告 / 慢 SQL TopN 与面板 / 停止联动 /
**项目化（选项目 → 报告落 `<reports>/<slug>/` → 报告带项目名 → 历史按项目）** /
**登录门槛（设密 / 校验 / 删除 `auth.json` 即重置）** /
**数据存储目录（配置 → `<root>/config`、报告 → `<root>/reports`，并按系统初始化 3 个项目）** /
**项目配置包（加密导出 → 干净目录导入 → 重复导入走合并）**。

前 11 步刻意走**旧布局**（`MainWindow()` 不传项目、报告落在报告根目录），第 12 步起走项目目录、
第 14 步起换存储根目录、第 15 步再换一次目录验证配置包搬运——四条路径都要保持可用。

调消息框请 monkeypatch `QMessageBox.*`（离屏下模态会阻塞），参考该脚本的 `fake_info` / `fake_warn`。
登录/选项目的模态装配在 `iims/main.py`，冒烟**不经过**它，所以无需 mock 登录态
（这也是把认证放在 `main.py` 而不是 `MainWindow` 的收益）。

## 6. 命令

```bash
.venv/bin/python -m pytest -q                                          # 单元测试
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py         # 界面离屏冒烟
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py             # 服务端（3.11，无 Qt；见 §7）
.venv311/bin/python scripts/smoke_server.py                            # 服务端冒烟（真 uvicorn + 真 HTTP，不入 pytest）
.venv311/bin/python -m pytest -m browser -q --ignore=tests/test_ui.py  # 浏览器车道（opt-in；见 §8）
```

本仓库**没有**配置 linter / formatter（`pyproject.toml` 里无 ruff / black 配置），
不要凭空发明 lint 命令。

## 7. 服务端测试（v1.0 S1 起）

服务端（`iims_server/`：FastAPI + SQLite，分层见 [architecture.md](architecture.md)）的用例与桌面端放在**同一套**
`tests/` 里，靠 `pytest.importorskip` 分环境跳过，而不是拆成两个测试目录。

- **两个 venv**：`.venv`（3.14，桌面端，含 PySide6）与 `.venv311`（3.11，服务端目标解释器）。
  服务端用例一律在 `.venv311` 里跑（命令见 §6）。
- **依赖 server extra 的用例必须 `pytest.importorskip`**：`test_server_web_*.py` 与
  `test_server_isolation.py` 顶部 `pytest.importorskip("fastapi")`；其中走 `TestClient`
  的再加 `("httpx")`（`test_server_web_deps.py` 只用最小桩对象、不 import httpx）。
  `test_server_auth.py` / `test_server_cli.py` 顶部 `pytest.importorskip("itsdangerous")`
  （`test_server_users.py` 里个别依赖 `itsdangerous` 的用例在用例内单独 skip）。
  否则桌面端 `.venv` 跑 `pytest -q` 时这些用例会整片**失败**（`ModuleNotFoundError`），
  而不是**跳过**——桌面端基线就再也回不到全绿。
- **夹具**（都在 `tests/conftest.py`）：`server_conn`（已迁移到最新 schema 的**文件**库连接，
  不是 `:memory:`）、`server_app`（临时目录 + 库 + 密钥 + 应用，返回 `(app, master_key)`）、
  `server_client`（连上 `server_app` 的 `TestClient`）、`server_user` / `server_admin`
  （建好的普通用户 / 超管，返回 `(user, password)`）、`login`（登录助手，从 `/login` 表单
  隐藏域取 CSRF 做双提交）、`server_project`（走 `projects_dao.create()` 建一个真项目，
  返回 core 的 `Project`——它同时带 `slug` 与 uuid 形式的 `project_id`，正好用来钉
  "表里存的是 slug 不是 uuid"）。`extract_csrf(html)` 是同文件里的**辅助函数**（不是夹具），
  也是抠 token 的唯一实现——从 cookie 取会把"登录页隐藏域渲染成空值"这类 bug 藏起来。
- **S2 各模块自己定义的夹具**（别跨模块借用，形状不同）：`test_server_web_projects.py` /
  `test_server_web_targets.py` / `test_server_web_instances.py` / `test_server_audit_secrets.py`
  **各有一份 `world`**（页面级素材：项目 + 条目 + 口令）；`test_server_web_nested_forms.py` 的
  `forms_world`（渲染层 `<form>` 扫描用）；`test_server_projects_isolation.py` 的
  `two_project_world`（两个项目管理员 alice/bob 各带条目）与 `secret_world`
  （一个带**真口令实例 + 真 webhook** 的项目，供密文探针用）。
  - **周报用例**：`tests/test_server_weekly_report.py` 覆盖取数（峰值并列取最早）、窗口归一到周一、
    装配口径（未采集=未知）、xlsx **读回校验**（单元格值 + 克隆行样式 == 样板行样式）与下载口。
    改模板必须跑 `scripts/make_weekly_template.py` 后再跑它。
- **阈值类用例**：`tests/test_core_host_thresholds.py` 是分档口径的**唯一边界用例集**
  （>1T / 恰好 1.0TB / 缺容量回落、70/80/85 三档、`bad>watch>ok`、`detail` 相位顺序、
  `df` 行解析的"挂载点不是使用率"回归）。**改阈值先改它**。
- **导入等价性：拿 `core` 当预言机**（`tests/test_server_bundle_import.py`）。`core` 的路径是
  **调用时全局**，所以切走再还原必须显式：用 `_core_paths(data, reports)` 上下文一次性切
  **七项**（`config.DATA_DIR` / `REPORTS_DIR` / `TARGETS_PATH` / `SHARE_PATH` / `ACTIVE_PROJECT`
  + `db_config.DATA_DIR` + `report.REPORTS_DIR`）→ `_seed_core()` 造文件口径 → 跑
  `core_bundle.import_bundle()` → 用 `_server_state()` 与 `_oracle_state()` 把"表口径"与"文件口径"
  折成**同一形状**逐字段比（口令解密回明文再比，因为两侧 nonce 必然不同）。
  护栏：预言机跑完服务端库/目录一行都没变（否则就是"core 写进了服务端目录"）。
  路由版见 `test_server_projects_isolation.py::test_import_equivalence_summary_via_http`：
  同一个包先喂 core、再喂 HTTP 上传 + apply，两侧 `state` 必须一字不差；切换前后逐项断言四处
  路径确实指对——"显式切换/还原"因此不是口头承诺。
- **S2 出口套件的入口**（都在 `.venv311` 里跑）：
  - `tests/test_server_projects_isolation.py`：S2 出口标准（项目隔离、越权 **404** 与匿名 **303**
    两半边、密文不回显、导入等价、迁移降级保护、能力矩阵，外加写路由清单/页面清单/项目路由命名
    三条源码扫描护栏）；
  - `tests/test_server_audit_secrets.py`：审计 `detail_json` 全表全列既无明文**也无密文**
    （探针非空是承重的）；
  - `tests/test_server_web_nested_forms.py`：渲染层扫描 `<form>` 不嵌套（HTTP 层用例**看不到**这个缺陷）；
  - `tests/test_server_bundle_import.py`：导入三种模式与 core 预言机逐字段等价。
- **路径隔离是自动的**：autouse 夹具把 `IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH` 指到 tmp_path，
  用例不可能误写 `/var/lib/iims` 或 `/etc/iims`（对应 AGENTS.md §2 第 3 条）。
- **真实起服的验证在冒烟里**：`scripts/smoke_server.py`（真 uvicorn + 真 HTTP）不入 pytest 集合。
- **冒烟与 pytest 的分工边界（评审实证，别搞反）**：冒烟证明的是"真 uvicorn + 真 HTTP 起得来、
  走得通"，**不覆盖权限**。复核办法：把 `rbac.require` 的**函数体首行**插一句 `return`
  （路由上的 `dependencies=` 保持不动），再跑全量
  `.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py` → S1 时点实测 **12 failed / 837 passed**
  （`test_server_isolation.py` 4 + `test_server_web_admin_grants.py` 3 + `test_server_rbac.py` 3
  + `test_server_web_admin_users.py` 2；全量基线后来涨到 1279，绝对数字以当次为准）；
  同一改坏下 `scripts/smoke_server.py` 仍**全绿 / 退出码 0**（Task 18 复核时 **37 项**——
  冒烟扩展不改变"它不覆盖权限"这个结论）。权限一律由 `tests/test_server_isolation.py`、
  `test_server_web_admin_users.py` / `test_server_web_admin_grants.py` 等用例顶；
  **不要**声称冒烟覆盖了权限。

## 8. 浏览器自动化车道（`tests/browser/`，opt-in）

默认套件**不含**它（`-m "not browser"` 排除；缺 Chromium 时用例 `skip` 而不是红）。它是
"真 Chromium 打真 uvicorn"那一层：证明**渲染出来的东西真能点、能跳、能下**——与
`scripts/smoke_server.py`（`requests` 直打接口、管"接口与守卫"）**互补，不互相替代**。
跑法、四条硬约束（真 uvicorn 子进程 / 跨进程 env / `IIMS_COOKIE_SECURE=0` / **绝不连真实目标**）
与写用例时的踩坑清单（`page.request` 的独立 cookie 罐、多账号夹具必须各自 context、
下载要点链接而不是 `goto` …）**全在 [`browser-testing.md`](browser-testing.md)**，这里不复制。
