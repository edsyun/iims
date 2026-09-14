# 易踩的坑（都真实发生过）

> 本文是 [`AGENTS.md`](../../AGENTS.md) 的子文档。新增坑时**顺手补到这里**，别只留在脑子里。

## 1. 代码与数据

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 直接跑 `pytest` / 改 `smoke_ui.py` 却不重定向数据目录 | 污染真实 `~/Documents/巡检报告` 与用户配置 | 重定向 `config.DATA_DIR` + `REPORTS_DIR` + `db_config.DATA_DIR`（+ `report.REPORTS_DIR`）；项目化后还要复位 `config.ACTIVE_PROJECT`（见 §6） |
| 按位置索引读 `SHOW xxx` 结果（`row[index]`） | 遇到字典行静默算错（历史缺陷：`_alive_counts`） | 用 `db_checkers._row_field` / `_row_number` 按列名取值 |
| 顶层 import `pymysql` / `redis` | 未装驱动时连 `import iims.core` 都失败 | 在 `_open_mysql` / `_open_redis` 函数内延迟导入 |
| 新增展示型指标时顺手加预警阈值 | 偏离设计文档 §7.2 的阈值集合 | 先确认；展示型指标不加阈值 |
| 把 Doris 与 MySQL 的慢 SQL 数字横比 | 口径不同（窗口 vs 累计、最慢 vs 平均） | 报告与界面都标注了来源，看的时候别忽略 |
| 拿不到指标时用 `0` 或假值冒充 | 读者把「不可得」当成真实值 | 不输出该 key；展示层用 `slow_sql_format`，**0 → 「-」** |
| 参照写 probe 输出的空白去断言 HTML 单元格 | 断言时对时错、难读易碎 | 用 `tests/test_report.py` 的 `_flat()` 折叠标签间空白（见 [testing.md](testing.md) §4） |

## 2. 设计稿（`docs/ui/`）

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 改了页面却不复制已有 `<head>` | 丢失 Tailwind/令牌基础设施，页面样式崩 | 整段复制同项目页面的 head，只改 `<title>` |
| 硬编码色值 / 用 Tailwind 命名色 | 脱离设计令牌，主题不一致 | 用 `rgb(var(--token))` 与既有组件类 |

## 3. 图标与打包

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 生成 `.icns` 时 iconset 目录名不以 `.iconset` 结尾 | `iconutil` 报 `Invalid Iconset`（与 PNG 格式无关） | 目录必须叫 `AppIcon.iconset` |
| 用 Pillow 写多尺寸 `.ico` 时拿最小帧当基础图 | `save(sizes=...)` 只产出 16×16 | 用最大尺寸（256）作基础图，让 Pillow 重采样 |
| 想让 Nuitka 构建到 `~/Library/Caches/Nuitka` 之外的沙箱 | 编译因缓存不可写而崩溃 | 设 `NUITKA_CACHE_DIR` 指向可写目录后重试 |

## 4. 项目搬迁 / 重命名（2026-09-13 真实发生）

项目从旧目录搬到 `pspprj/psp-iims` 并改名为 IIMS 时踩到的坑，换目录/改名时先看一眼：

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| venv 被整体搬走（venv 不可重定位） | `.venv/bin/pip` 等 40+ 个脚本 shebang 仍指向旧路径，直接 `bad interpreter`；editable 安装的 finder 仍映射旧包目录，**跑冒烟时静默加载的是旧代码** | 重新 `pip install -e .`，并改写 `.venv/bin/*` 中含旧路径的 shebang（或用 `python -m pip` 绕过） |
| `mv` 会保留 mtime，旧 `__pycache__/*.pyc` 因此仍「有效」 | 报错堆栈指向旧目录的**幽灵路径**，误导排查方向 | 搬迁后删掉全部 `__pycache__` 与 `.pytest_cache` |
| 只改文档不改断言字符串 | 测试与界面仍显示旧名称，文档与实现自相矛盾 | 改名时连用户可见文案与断言一起改（见 AGENTS.md §2 第 4 条） |

## 5. 仅在设计工作台启用后才会遇到

> 工作台当前**已停用**（见 [design-workbench.md](design-workbench.md)）；按该文重建后才会再次遇到：

- 手改 `runtime-orchestration-summary.json` → 校验报所有权错误，必须用脚本；
- `--tool-ledger-json` 里 `todoWriteCalls` 不为 0 → 派发校验失败（页面代理本就禁用 todoWrite，填 0）；
- 校验通过后又改文件 → 完成态失效，需重跑校验。

## 6. 项目化与登录（v0.3，都真实发生过）

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 新增路径函数时写模块级常量（如 `Path(DATA_DIR) / "x.json"`） | 切换项目后仍读写旧目录（表现为"切了但数据没变"），测试也无法重定向 | 调用时读现值：`config.active_root()` / `config.scoped_root(base)` / `config.reports_dir()`（AGENTS.md §2 第 5 条） |
| 把 `config.ACTIVE_PROJECT` 当普通局部量，用完不复位 | 项目作用域是进程级全局，用例/调用之间互相污染 | 测试用 `monkeypatch.setattr(config, "ACTIVE_PROJECT", ...)`；CLI `main()` 用 `try/finally` 复位 |
| 以为分享文案标题取自 HTML `<title>` | 改了报告标题，飞书/微信文案却不变（实际取自文件名 `path.stem`） | 项目名要经报告的「所属项目」行 + `share._parse_html` 提炼才进文案（`tests/test_share.py` 有回归断言） |
| 把登录校验塞进 `MainWindow` | `scripts/smoke_ui.py` 与 `tests/test_ui.py` 里直接构造窗口的用例全部失效 | 登录与选项目都在 `main.py` 装配；未认证时 `MainWindow` 根本不构造 |
| 用项目中文名直接做目录名 | 空格 / `/` / `..` 导致路径穿越、编码与改名断链 | 目录用稳定 slug（`p-0001[-suffix]`），显示名可改、slug 不变；`projects.is_safe_slug` 做校验 |
| 删项目时直接 `shutil.rmtree` 拼路径 | slug 异常会误删数据目录之外的东西 | 走 `projects.delete_project()`（内部 `_remove_tree_within` 校验路径必须位于 `projects/` 与报告根目录之内） |
| 迁移时用复制又不删源 | 同一份配置存在两处，后续改哪份都可能丢 | `initialize_projects()` 读旧文件→按系统写入各项目；旧文件原样保留不删（分发语义下不能再"移动"） |
| 把"按系统拆分"写死在 UI 或 models 里 | 粒度一变就要动多处，且模型层被迫知道"项目" | 只在 `initialize_projects()`/`group_by_system()` 决定分组；其余层不感知"项目" |
| 把「存储目录设置」放进可配置的数据目录里 | 鸡生蛋：要先读设置才知道设置在哪 | 设置固定放 `storage.SETTINGS_DIR`（平台默认应用目录）；`tests/conftest.py` 统一重定向到临时目录 |
| `storage.apply()` 只改了 config、没改 db_config / report | **半生效**：配置写新目录、报告还写旧目录，且极难发现 | 换目录只走 `storage.apply()`（它同步全部路径持有者）；将来新增路径常量必须一起加进去（AGENTS.md §2 第 6 条） |
| 把「默认位置」也实现成 `<root>/config` | 升级用户的数据被悄悄搬走、历史报告列表突然变空 | 「默认位置」= 历史布局（平台默认目录 + `~/Documents/巡检报告`），只有主动选自定才用 `<root>/config` |
| 改存储目录时顺手搬迁/清理旧数据 | 中途失败会留下半份数据，用户也没预期 | 只保存设置 + 提示"重启后生效"；文档明确"不自动搬移"（用户自行复制） |
| 报告"命名"与"解析"各写一处正则 | 改了名字就再也列不出历史报告（列表空、旧报告"消失"） | 只用 `report.report_filename()` 写、`report.report_date_of()` 读；解析同时兼容旧命名 `YYYY-MM-DD` |
| 把项目名直接拼进报告文件名 | 项目名含 `/` `:` 等字符时写盘失败或写到别的目录 | 先过 `report.safe_name_component()`（替换非法/控制字符、去结尾点、限长 60） |
| slug 判重只看注册表 | **删项目保留报告**后再新建 → 复用同一 slug，新项目凭空继承旧项目的报告 | `create_project()` 用 `_taken_slugs()`（注册表 ∪ 磁盘上的项目/报告目录）；显式传 slug 时也校验目录是否被占 |
| 项目**改名**后同日重跑 | 同一天留下新旧两份报告，「同日覆盖」不再成立；历史列表该显示哪份不确定 | 不删用户文件，改用确定性取舍：`MainWindow._pick_report_for_day()`（当前项目名 → 带项目名优先 → 最新 mtime）|
