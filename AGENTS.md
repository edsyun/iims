# AGENTS.md

本文件面向在本仓库工作的 AI 编码代理（以及新加入的人）。它记录的是**当前代码里真实成立的约定**，
不是理想设计。改动代码时若与本文冲突，以代码为准，并顺手更新本文。

---

## 1. 这个仓库是什么

| 形态 | 位置 | 说明 |
| --- | --- | --- |
| **Python 桌面应用** `IIMS`（智能巡检管理系统） | `iims/`、`tests/`、`scripts/` | 每日 HTTPS + 数据库巡检，PySide6 界面，产出自包含 HTML 日报 |
| **静态设计稿**（独立 HTML） | `docs/ui/` | 3 个自包含视觉稿：巡检管理、数据库巡检、慢 SQL 监控 |

`docs/ui/` 下的 HTML 是**自包含**的（Tailwind CDN + Lucide + 内联 `theme-vars`），
用浏览器直接打开即可看，不依赖根目录任何 CSS。

> **设计工作台已停用**：`.design` 与 `runtime-*.json` / `validation-report.json` 已按用户要求删除，
> 因此设计项目**当前无法被 `validate-design-workspace.mjs` 校验**。要继续做设计稿，先按 §6 重建。

---

## 2. 硬性边界（违反即视为 bug）

### 2.1 `iims/core` 绝不 import Qt

`core` 是纯 Python 层，只允许**标准库 + `requests`/`certifi` + 延迟导入的数据库驱动**。

```bash
# 提交前自检：应为空输出
# （只匹配 import 语句；core/__init__.py 的 docstring 里提到「不允许 import PySide6」不算违规）
grep -rnE "^\s*(import|from)\s+(PySide6|PyQt)" iims/core/ --include=*.py
```

原因：`core` 要能在无图形环境的 Linux 服务器 / cron / CI 里跑（见 `iims/cli.py` 的模块 docstring）。

### 2.2 数据库驱动必须延迟导入

`pymysql` / `redis` 只在 `_open_mysql` / `_open_redis` **函数内部** import，失败时抛
`DbDriverMissingError` 并转成中文 `fail`。不要在 `db_checkers.py` 顶层 import 驱动，
否则未装驱动的环境连 `import iims.core` 都会挂。

### 2.3 测试绝不连真实数据库 / 不发真实网络请求

所有数据库交互通过 `check_db_instance(instance, _connect=lambda i: fake_conn)` 注入假连接，
或 monkeypatch `pymysql.connect` / `redis.Redis`。见 `tests/test_db_checkers.py` 的
`_FakeMysqlConn` / `_FakeRedis`。

**不要**用 SSH、真实实例、真实 webhook 做"验证"。

### 2.4 测试与冒烟脚本必须重定向数据目录

`config.DATA_DIR`、`config.REPORTS_DIR`、`db_config.DATA_DIR` 都会读写**真实用户目录**
（`~/Library/...`、`~/Documents/巡检报告`）。任何会落盘的测试都要先重定向三者：

```python
config.DATA_DIR = tmp / "data"
config.REPORTS_DIR = tmp / "reports"
report_module.REPORTS_DIR = tmp / "reports"   # report 模块导入期已绑定，需单独改
db_config.DATA_DIR = tmp / "data"             # db_config 按现值计算路径
```

`scripts/smoke_ui.py` 已经这么做，新增脚本请照做——否则会污染用户的真实配置。

<br />

### 2.5 实现规则

在完成功能的前提下，以精简并删除历史冗余代码为荣，以对堆砌重复实现为耻。

注释语言：请使用中文。

<br />

---

## 3. 分层与职责

```
iims/
  cli.py               命令行入口（不 import Qt）
  main.py              GUI 入口
  core/                纯 Python 巡检层
    models.py          Target / TargetCheck / InspectionReport + validate_target
    checkers.py        HTTP 探测、DNS、证书（顶层 try/except → 中文 fail）
    engine.py          HTTP 并发巡检（分批 10 + 批间休眠 1s）
    inspection_runner.py  HTTP / DB 共用的并发编排（分批、协作式停止、进度、顺序汇总）
    config.py          路径常量、阈值常量、targets.json / share.json 读写
    report.py          自包含 HTML 渲染与落盘（唯一报告格式）
    share.py           分享文案 + 飞书 webhook
    db_models.py       DbInstance / DbCheck / DbInspectionReport / SlowSqlEntry / validate_instance
    db_checkers.py     按 kind 分派：_check_mysql / _check_redis / _check_doris
    db_engine.py       DB 并发巡检（并发 4，不分批、不休眠）
    db_config.py       db_instances.json 读写（原子写 + 损坏备份）
    slow_sql_format.py 慢 SQL 展示格式化（报告与界面共用，0 → 「-」）
  ui/                  PySide6 层
    main_window.py     QTabWidget（HTTPS / 数据库）+ 链式巡检编排 + 历史报告 + 分享
    ui_models.py       TargetTableModel（按系统分组）
    grouped_table_model.py 按系统分组表格模型的公共基类（HTTP / DB 两个模型共用）
    db_models.py       DbInstanceTableModel + SlowSqlTableModel（慢 SQL Top10 面板）
    db_instance_dialog.py / target_dialog.py / share_dialog.py / report_preview.py
    worker.py          InspectionWorker / DbInspectionWorker / FeishuShareWorker
    theme.py           QSS 设计令牌（objectName="card"、variant=、role=）
    icons.py           内联 SVG 线性图标集 + 程序化应用标记（窗口图标）
```

**新增一种数据库（如 PostgreSQL）**：只需在 `db_checkers.check_db_instance` 加一个分支 +
`db_models.SUPPORTED_KINDS` / `KIND_LABELS` / `config.DB_DEFAULT_PORTS`，模型层、报告层、
界面层无需改动——这是刻意的设计（`DbCheck.metrics` 是通用 `dict[str, str]`）。

---

## 4. 数据与指标的不变量（改指标前必读）

1. **容量预警不改变 `verdict`**。`warnings` 只是黄标：`verdict='ok'` + 有 `warnings`
   仍是「正常」。只有连接失败 / FE 节点不存活才 `fail`。
2. **单向降级**：单个指标查询失败只写 `messages` 并跳过该指标，**不影响可用性结论**。
   用 `_guard(messages, "指标名", gather)` 包住每个指标。
3. **拿不到的指标不要输出该 key**，也不要用 `0` 或假值冒充。展示层统一用
   `iims/core/slow_sql_format.py`（`format_millis` / `format_rows` / `format_count` /
   `format_first_seen`），约定 **0 = 不可得 → 显示「-」**。
4. **阈值只在 `core/config.py` 定义，不做逐实例覆盖**（YAGNI，见设计文档 §7.2）：
   `DB_CONN_WARN_RATIO` / `DB_MEM_WARN_RATIO` / `DB_BE_ALIVE_WARN_RATIO`。
   新增展示型指标**不要**顺手引入新阈值——那属于设计变更，需先确认。
5. **面向用户的文案一律中文**，且要可操作（例如「未安装 PyMySQL 驱动，请先安装：pip install PyMySQL」）。
6. **口径差异必须写进报告**。已知的两处不一致，不要"抹平"：
   - MySQL 慢 SQL 是 `performance_schema` **自实例启动以来的累计快照**，按**平均耗时**降序；
     Doris 是 `audit_log` **近 7 天窗口**，按**最慢一次**降序，且不提供平均耗时与返回行数。
   - 资源指标一律是**数据库自带口径**（Doris 是 BE 数据盘余量与 BE 进程内存，**非整机**；
     Redis 的 CPU 是累计秒数**非占用率**）。主机级 CPU/内存/磁盘**需要 OS 侧采集，当前不做**。
7. **行结果可能是字典也可能是元组**。PyMySQL 的普通 cursor 返回元组、DictCursor 返回字典；
   按列名取值请用 `db_checkers._row_field` / `_row_number`，不要用 `row[index]`
   （历史缺陷：`_alive_counts` 曾因此静默算错字典行）。

---

## 5. 界面层约定

- 表格模型风格统一：**按系统分组**（`system_of`，名称格式「系统名-实例名」），
  分组行插在每个系统之前，分组行**只显示不可选中**（避免误触编辑/删除）。
- 行背景色语义：`ok` 绿 `#DFF0D8` / `fail` 红 `#F2DEDE` / 预警黄 `#FCF8E3` / 未巡检无色；
  分组行 `#E8EDF5`。
- **密码列绝不进入任何表格显示文本**（安全要求，`db_instances.json` 是本地明文存储）。
- 耗时的跨线程更新只经 Qt 信号（队列连接），**不得阻塞主线程**。
- 长耗时操作放 `worker.py` 的 QThread 子类；停止一律是**协作式**（`request_stop()` 置标志位，
  引擎在提交前/完成后检查）。
- 「一键巡检」是**链式**的：先 HTTP 后 DB，共用进度条与状态栏，整轮结束落**一份合并报告**。
  停止时同时向两个 worker 发请求；任一阶段 `stopped` 就**不落盘报告**。
- 整轮结束**不自动弹出预览窗口**：只写状态栏提示 + 刷新历史报告列表，
  预览必须由用户显式触发（`_preview_btn` / 双击 / 右键菜单）。别再顺手加回自动预览。

---

## 6. 设计稿（`docs/ui/`）与重建设计工作台

**现状**：`docs/ui/` 只有 3 个自包含 HTML，`.design` 与 `runtime-*.json` / `validation-report.json`
已被删除 → 设计项目**不可再被脚本校验**。只改 HTML 内容不需要工作台，用浏览器打开即可验证。

**改页面时的约定**（与工作台是否启用无关）：

- 新页的 `<head>` **直接从同项目已有页面整段复制**，只改 `<title>`——本仓库的 head 里已有
  Tailwind CDN、Lucide、`id="theme-vars"`、`@theme inline`、`semantic-token-fallback`，
  **不要手写**这些基础设施。
- **add-first**：改动默认产出派生页（如 `database.html` → `database-slow-sql.html`），
  源页保持不可变；派生页要保留源页的 shell / 头部 / 容器宽度 / 风格锚点。
- 禁止：硬编码色值（`#hex` / `rgb()`）、Tailwind 命名色（`bg-blue-500`）、外链或 base64 图片、
  `<link rel="stylesheet">` 引品牌 CSS。一律用 `rgb(var(--token))` 与既有组件类
  （`.card` / `.btn-*` / `.badge-*` / `.input` / `.table-header` / `.table-row` / `.icon-tile`）。
- 图标用 Lucide（`<i data-lucide="...">`），并在 `</body>` 前保留 `lucide.createIcons();`。

**若要恢复设计工作台校验**（需要时再做，不要擅自重建）：

1. 重建 `inspection-management.design`：结构见已删除文件的历史形态——
   `{"data":[{"id":"page-*","title":...,"type":"page","version":1,"createdAt":...,"canvasData":{"x":..,"y":..,"group":0},"devMetadata":{"htmlSrc":"docs/ui/*.html","interactions":[]}}],"config":{"autoLayout":true,"deviceType":"desktop","projectName":"智能巡检管理系统"}}`，
   每个 `docs/ui/*.html` 对应一个节点；`interactions` 先留 `[]`。
2. 重建 `runtime-orchestration-summary.json`（含 `project.resolvedLane`、`validationRunDiscipline`、
   `pages[]` 的 `componentPlan` 等字段）——没有它，`build-page-dispatch-manifest.mjs` 会拒绝执行。
3. 之后才可跑下面的脚本（`W` 为技能目录下的 `shared-runtime/deterministic-tooling`）：

```bash
W=/Users/zhangxc/.trae/builtin/ui/default/skills/solo-ui/shared-runtime/deterministic-tooling

# 页面完成后回填派发证据（todoWriteCalls 必须为 0：页面代理禁用 todoWrite）
node "$W/record-dispatch-completion.mjs" "$PWD" \
  --node-id='page-xxx' --html-src='docs/ui/xxx.html' --status=completed \
  --changed-files=docs/ui/xxx.html --trace-digest=<digest> \
  --tool-ledger-json='{"todoWriteCalls":0,"previewCalls":0,"validationScriptCalls":0,"helperScriptWrites":0}'

# 改了受控文件（如 .ui）后刷新基线，而不是事后手改 manifest
node "$W/build-page-dispatch-manifest.mjs" "$PWD" --mode=existing-edit

# 完整校验（必须带 --report-json；这是完成态证据）
node "$W/validate-design-workspace.mjs" "$PWD" --expected-pages=3 \
  --report-json="$PWD/validation-report.json"
```

校验失败时**不要**读校验器源码或全量 HTML 去猜，先读 `validation-report.json` 的
`repairActionTable[]` / `repairPlanHints[]`。生成中间态（HTML 未写完）**禁止**跑全量校验。
校验通过后**不要再改任何项目文件**，否则需重跑校验。

---

## 7. 常用命令

```bash
# 安装（可编辑）；新增 Python 子包时须同步 pyproject.toml 的 [tool.setuptools] packages，
# 否则根目录的 assets/ 会被 setuptools 自动发现当顶层包，install 直接失败
.venv/bin/pip install -e '.[test]'

# 单元测试（全部离线，不连真实数据库/网络）
.venv/bin/python -m pytest -q

# 界面离屏冒烟（真实 QThread 跨线程信号 + 假驱动，不入 pytest 集合）
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py

# 命令行巡检（无图形环境）
.venv/bin/python -m iims.cli --help

# 重新生成应用图标（写入 assets/：app.icns / app.ico / app.png / 母版 PNG）
# 只用 PySide6 + macOS iconutil；.ico 需 Pillow（可选）
.venv/bin/python assets/make_icon.py

# 打包（macOS / Linux / Windows，Nuitka）
scripts/build_app.sh
BUILD_TARGET=both scripts/build_app_linux.sh
scripts/build_app_windows.bat
```

本仓库**没有**配置 linter / formatter（`pyproject.toml` 里无 ruff / black 配置），
不要凭空发明 lint 命令。

---

## 8. 测试怎么写

- 一个模块对应一个 `tests/test_<模块>.py`；数据库相关用 `test_db_*.py`。
- 数据库用例统一模式：构造 handler → `_FakeMysqlConn(handler)` → `check_db_instance(..., _connect=...)`。
  参考 `tests/test_db_checkers.py` 的 `_slow_sql_handler` / `_doris_handler`（支持 `seen` 列表
  断言下推的 SQL 与参数）。
- 假 handler 遇到未预期的 SQL 要 `raise AssertionError(f"未预期的 SQL: {sql}")`，
  这样新增查询会**立刻暴露**而不是静默返回空。
- **改断言前先确认谁对**：本仓库出现过测试自身矛盾的案例（分组统计写成不可能的值、
  `EchoMode` 与 `int` 比较、`QSpinBox` 会被 clamp 到范围内）。遇到失败先判断是
  「实现错」还是「测试错」，不确定就问，**不要**为了绿灯改实现或放宽断言。
- `QSpinBox` 会 clamp 到 `range()` 内；要测越界端口需先临时放宽 `setRange`。
- PySide6 6.11 的枚举**不能**与 `int` 直接比较（`echoMode() == 2` 恒为 False），
  请与 `QLineEdit.EchoMode.Password` 比较。

---

## 9. 文档

- 设计文档：`docs/2026-09-11-database-metrics-monitoring-design.md`
  ——**实现与文档必须同步**：新增指标 / 改变口径 / 改变边界时，同时更新对应小节
  （§6 采集指标、§7 阈值、§10 界面、§12 测试策略）。
- 本文件（`AGENTS.md`）与代码同步维护：**改了影响约定的代码就顺手改本文**，
  否则下一个代理会按过时约定行事。

---

## 10. 易踩的坑（都真实发生过）

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 按位置索引读 `SHOW xxx` 结果 | 遇到字典行静默算错 | 用 `_row_field` 按列名取值 |
| 直接跑 `pytest`/改 `smoke_ui.py` 却不重定向目录 | 污染真实 `~/Documents/巡检报告` | 重定向 `config.DATA_DIR` + `REPORTS_DIR` + `db_config.DATA_DIR` |
| 顶层 import `pymysql` / `redis` | 未装驱动时 `import iims.core` 就失败 | 函数内延迟导入 |
| 新增展示指标时顺手加预警阈值 | 偏离设计文档 §7.2 的阈值集合 | 先确认；展示型指标不加阈值 |
| 把 Doris 与 MySQL 的慢 SQL 数字横比 | 口径不同（窗口 vs 累计、最慢 vs 平均） | 报告与界面都标注了来源，看的时候别忽略 |
| 改了 `docs/ui/` 却不复制已有 `<head>` | 丢失 Tailwind/令牌基础设施，页面样式崩 | 整段复制同项目页面的 head，只改 `<title>` |
| 生成 `.icns` 时 iconset 目录名不以 `.iconset` 结尾 | `iconutil` 报 `Invalid Iconset`（与 PNG 格式无关） | 目录必须叫 `AppIcon.iconset` |
| 用 Pillow 写多尺寸 `.ico` 时拿最小帧当基础图 | `save(sizes=...)` 只产出 16×16 | 用最大尺寸（256）作基础图，让 Pillow 重采样 |
| 想让 Nuitka 构建到 `~/Library/Caches/Nuitka` 之外的沙箱 | 编译因缓存不可写而崩溃 | 设 `NUITKA_CACHE_DIR` 指向可写目录后重试 |

> 以下三条是**已停用的设计工作台**时期的坑，仅在按 §6 重建工作台后才会再次遇到：
> 手改 `runtime-orchestration-summary.json`（校验报所有权错误 → 用脚本）、
> `--tool-ledger-json` 里 `todoWriteCalls` 不为 0（派发校验失败 → 页面代理本就禁用 todoWrite，填 0）、
> 校验通过后又改文件（完成态失效 → 通过后冻结改动）。

---

## 11. 版本控制（分支与提交约定）

**远程**：`origin` = `https://git.tcc-cloud.com/tccpsp/psp-iims.git`

**日常开发与提交一律在 `develop` 上**（2026-09-13 起；该分支同时是远程默认分支）：

| 分支 | 用途 |
| --- | --- |
| `develop` | **默认工作分支**，本地已跟踪 `origin/develop`；所有提交都落在这里 |
| `master` | 历史遗留，与 `develop` 同源；**不要**在其上开发或提交 |
| ~~`main`~~ | 已删除（远程与本地均不再使用），本地若还有残留分支应清理掉 |

```bash
git switch develop                 # 开工前先确认在 develop 上
git pull --rebase origin develop   # 先同步再改，避免无谓的合并提交
# …改动…
.venv/bin/python -m pytest -q      # 提交前至少跑一遍离线校验（见 §7）
git add -A && git commit -m "…"
git push                           # 已设 upstream，直接推到 origin/develop
```

- **不要**在 `master` 或游离 HEAD 上提交；`git status` 显示的当前分支不是 `develop` 就先切回去；
- `.gitignore` 已忽略 `dist/`、`build/`、`.venv/`、`__pycache__/`、`*.py[cod]`、`.pytest_cache/`、
  `.DS_Store`、`.idea/`——新增构建或缓存产物时同步补充规则，别把垃圾文件提交进仓库；
- `tests/fixtures/selfsigned.key` 是**一次性的自签测试私钥**（`CN=localhost`，供离线证书解析用例使用），
  允许入库；但**真实凭据、`db_instances.json` / `share.json` / `targets.json`（含明文密码）绝不能提交**。
