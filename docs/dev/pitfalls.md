# 易踩的坑（都真实发生过）

> 本文是 [`AGENTS.md`](../../AGENTS.md) 的子文档。新增坑时**顺手补到这里**，别只留在脑子里。

## 1. 代码与数据

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 直接跑 `pytest` / 改 `smoke_ui.py` 却不重定向数据目录 | 污染真实 `~/Documents/巡检报告` 与用户配置 | 重定向 `config.DATA_DIR` + `REPORTS_DIR` + `db_config.DATA_DIR`（+ `report.REPORTS_DIR`）；项目化后还要复位 `config.ACTIVE_PROJECT`（见 §6） |
| 按位置索引读 `SHOW xxx` 结果（`row[index]`） | 遇到字典行静默算错（历史缺陷：`_alive_counts`） | 用 `db_checkers.cell` / `db_checkers.row_field` 按列名取值（`_row_number` 是 core 内部名） |
| 顶层 import `pymysql` / `redis` | 未装驱动时连 `import iims.core` 都失败 | 在 `open_mysql_connection` / `_open_redis` 函数内延迟导入 |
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
| 只改文档不改断言字符串 | 测试与界面仍显示旧名称，文档与实现自相矛盾 | 改名时连用户可见文案与断言一起改（见 AGENTS.md §8「实现与文档必须同步」） |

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
| `storage.apply()` 只改了 config、没改 db_config / report | **半生效**：配置写新目录、报告还写旧目录，且极难发现 | 换目录只走 `storage.apply()`（它同步全部路径持有者）；将来新增路径常量必须一起加进去（AGENTS.md §2 第 8 条） |
| 把「默认位置」也实现成 `<root>/config` | 升级用户的数据被悄悄搬走、历史报告列表突然变空 | 「默认位置」= 历史布局（平台默认目录 + `~/Documents/巡检报告`），只有主动选自定才用 `<root>/config` |
| 改存储目录时顺手搬迁/清理旧数据 | 中途失败会留下半份数据，用户也没预期 | 只保存设置 + 提示"重启后生效"；文档明确"不自动搬移"（用户自行复制） |
| 报告"命名"与"解析"各写一处正则 | 改了名字就再也列不出历史报告（列表空、旧报告"消失"） | 只用 `report.report_filename()` 写、`report.report_date_of()` 读；解析同时兼容旧命名 `YYYY-MM-DD` |
| 把项目名直接拼进报告文件名 | 项目名含 `/` `:` 等字符时写盘失败或写到别的目录 | 先过 `report.safe_name_component()`（替换非法/控制字符、去结尾点、限长 60） |
| slug 判重只看注册表 | **删项目保留报告**后再新建 → 复用同一 slug，新项目凭空继承旧项目的报告 | `create_project()` 用 `_taken_slugs()`（注册表 ∪ 磁盘上的项目/报告目录）；显式传 slug 时也校验目录是否被占 |
| 项目**改名**后同日重跑 | 同一天留下新旧两份报告，「同日覆盖」不再成立；历史列表该显示哪份不确定 | 不删用户文件，改用确定性取舍：`MainWindow._pick_report_for_day()`（当前项目名 → 带项目名优先 → 最新 mtime）|
| 给配置包开一条"明文导出" | 一旦用户忘了勾加密，密码就随文件裸奔 | 导出**只有加密一种形态**（`export_bundle` 不接受"不加密"）；明文只在**读取**端兼容 |
| 信封头不参与 AAD 认证 | 改 `format_version` / `contains_secrets` 就能骗过导入端（AAD 不绑头时实测可改） | `_aad()` 把除 `payload` 外的头整体纳入 GCM 的 AAD |
| KDF 参数直接信任文件里的值 | 恶意包写 `n=2**20, r=16` → 申请几 GB 内存（或跑几分钟） | `_kdf_params()` 校验范围 + 2 的幂 + `128*n*r ≤ 256MB` |
| 导入时复用包里的 slug | 会继承那一台机器上遗留的报告目录（v0.3 同款缺陷） | 一律走 `projects.create_project()`；包里的 slug 只写进 `source_slug` 供参考 |
| 导入直接覆盖、无备份 | 用户配置被替换后无法找回 | 覆盖/合并前 `_backup_projects()` 复制注册表与受影响项目到 `<DATA_DIR>/backups/<时间戳>/` |
| 导入过程中先写 `projects.json` | 中途失败会留下"注册表指向不存在的目录" | 先生成项目文件、**最后一步**才 `save_projects`；失败清理本次新建目录并还原注册表 |
| 在离屏测试里漏桩一个模态对话框 | 整个 pytest 进程**挂死**（不是失败），排查成本高 | 桩住 `BundlePassphraseDialog` / `BundleImportDialog` / `QMessageBox.*`（见 testing.md） |
| "导入即替代初始化"时把**被覆盖的那个默认项目**也删了 | 它就是本次导入的写入目标 → 导入结果当场被删掉 | 让位名单要减去 `report.overwritten + report.merged` 的 slug（`ProjectPickerDialog._retire_defaults`）|
| 让位时连报告目录一起删 | 用户已归档进该目录的历史报告直接丢失 | `retire_default_projects()` 只删配置目录与注册表；**非空报告目录保留**（空目录顺手删）|
| 旧报告归档在"让位"之前就问、并归档进默认项目 | 该默认项目随后被移除 → 报告变成孤儿（历史列表里永远看不到） | 归档提示**只在选完项目后问一次**，归档到最终要用的项目（`main.py` 单一调用点）|
| 版本号在多个地方各写一份 | 改了代码忘了改脚本 → 装出来的包自称旧版本（真实发生过：`__version__` 与三个构建脚本都停在 0.1.0） | 唯一来源是 `iims/__init__.py`；pyproject 用 dynamic、构建脚本走 `stamp_build.py` |
| 用字符串比较版本号 | `"0.4.0.10" < "0.4.0.9"` 判成"更旧" | 一律用 `iims.version_tuple()` 按数字逐段比 |
| 往配置包**信封头**加字段 | 头参与 AAD，旧版本读者会解密失败，还报成"口令错误或文件已损坏"（误导） | 新增的元信息放**加密 payload**（如 `app_version`）；确需改头就同时升 `format_version` |
| 把 4 段版本号喂给 `--macos-app-version` | `CFBundleShortVersionString` 不符合 Apple 规范（只允许 1–3 段） | macOS 元数据写三段；应用内用 `version_string()` 显示完整版本 |
| share.py 用页脚时间覆盖「巡检结束时间」 | 页脚写的是**开始时间**，分享文案显示成「10:00:00 ~ 10:00」（v0.5 修掉） | 页脚时间只作**开始**时间的兜底，且绝不覆盖元信息表里的精确值 |
| 打包漏掉 `cryptography` | 打包版一导出/导入就报 `ModuleNotFoundError`（或 AES 不可用） | 三个构建脚本都带 `--include-package=cryptography`（它含 `_rust.abi3.so` 扩展） |

## 7. 服务端与网络请求（v1.0 S1 / S2，都真实发生过）

> 本表前两条与 §7.1 的三条**真实发生过**；本表第三条是评审建议的**预防性加固**（S1 的实际参数下未触发），特意标注区分。

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 用 `requests` 访问本机服务却不关代理 | `requests` 会读 `HTTP_PROXY`，**连 `127.0.0.1` 都可能不走回环**（实测 `should_bypass_proxies('http://127.0.0.1:8000/…') is False`）：本仓库真发生过探针打到生产端点的事故（成因是 `XDG_DATA_HOME` 在 macOS 上不生效、读到了平台默认目录里的旧配置——与本条同属"环境变量静默没生效"，但**不是**代理劫持）；服务端冒烟这一条则**真的**会让管理员口令经代理出行 | 显式关代理：Session 设 `trust_env = False`，裸调用带 `proxies={"http": None, "https": None}`（**两者都要**，缺一就会在 CI / 公司网络里假失败 + 凭据出行） |
| 用 `Headers.get` 读 `X-Forwarded-For` | starlette 的 `Headers.get` **只返回第一个**同名字段（实测两条里返回前者），攻击者多发一条同名头就能改写审计里的来源 IP | 用 `request.headers.getlist(...)` 取全部，再按应用规则（取**最右**）聚合 |
| 用 `PIPE` 接 uvicorn 子进程输出却不读（**预防性，S1 实际参数下未触发**） | 管道缓冲区写满后子进程**卡死**（表现成冒烟超时，实际是日志写不出去）。S1 的实测参数（`--log-level warning` + `terminate()` 后才读）下输出远小于 64KB，几乎不会触发 | 输出落临时文件（`scripts/smoke_server.py` 的 `stdout=log_file`） |

### 7.1 S2 项目 / 检查项真实踩到的三条

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 把 `deps.require(...)` 挂到**项目级**路由上 | 它只支持**全局能力**：`project_id=None` 时 `rbac.can()` 对项目能力直接 False，**项目管理员也一起被 404**（这就是 S2 必须拆出 `deps.require_project` 的原因） | 项目级能力一律用 `deps.require_project(...)`（从 `request.path_params["project_id"]` 取 id）；`deps.require` 只用于全局能力（`/admin/*`、`/projects` 的建/删、配置包导入） |
| `secretstore` 的 AAD 里 `project_id` 混用 slug 与 uuid | AAD 对不上 → 解密抛 `DecryptError`，文案是"密钥不匹配、密文被篡改…"，**看着像密钥坏了**（排查方向被带偏） | `record_aad(record_id, project_id)` 的 `project_id` 全链路统一为 **slug**（`project.slug`）；webhook 的 `record_id` 固定 `"feishu_webhook"`，实例用行 id |
| 列表页把行内 `<form>` 套进外层批量 `<form>` | HTML5 的 form element pointer 让内层 form 起始标签被忽略，**第一行删除按钮的 form owner 被偷给批量表单**：点删除实际 POST 到 `…/batch` 且没有 `op`（删不掉、还不报错）。**HTTP 层用例全绿也发现不了**（Task 12 真浏览器实测） | 批量表单与行内表单**绝不嵌套**（批量按钮用 `form="…"` 关联、或把批量表单挪到表格外）；出口套件保留渲染层扫描 `tests/test_server_web_nested_forms.py` |

### 7.2 S5 主机监控真实踩到的九条

> 这批的共同点：**当时没有任何用例打到过它们**。1293 条测试全绿的同时，6 条路由 500、
> 两个写函数 100% 抛异常、磁盘容量恒为 0。教训是"新模块的写函数与路由要先有用例，
> 别把测试排到收尾"。

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 写 `SELECT id FROM host_assets` | 该表**没有 `id` 列**（主键是 `(scope, ip)`）⇒ `upsert_asset` / `insert_metrics` **每次调用都抛** `OperationalError: no such column: id`；而采集端点把 DAO 异常包进 `try/except: failed += 1`，症状只是"采集数永远是 0"，没人报错 | 按 `(scope, ip)` 取现有行；写入用一条 `INSERT … ON CONFLICT(scope, ip) DO UPDATE`（不查不分支） |
| 以为删主机会连带删指标 | `host_metrics` **只**对 `project(slug)` 建了外键，**没有**指向 `host_assets(scope, ip)` 的外键 ⇒ 删主机后它的历史指标成为**永久孤儿**（列表看不见、报告不出现，却一直占库） | `delete_asset` 在**同一个事务**里先删指标再删资产，并返回删除条数（审计文案用它） |
| 为了"批量导入要原子"而在外层开事务、里面循环调 `upsert_asset` | `db.transaction` **不可嵌套**（`BEGIN IMMEDIATE`）⇒ `OperationalError: cannot start a transaction within a transaction`；异常穿出时会把外层一起回滚 | "解析 + 校验"独立成纯函数（`host_csv.py`），"落库"由**一个** DAO 函数一层事务完成（`import_assets`） |
| 服务端主机时间戳用 `datetime.utcnow().strftime("…Z")` | 全仓其它时间戳走 `models.now_text()`（**本地时区 + 偏移**），两套口径混存；而 `collected_at >= cutoff` 是**字符串比较**，排序与窗口筛选会静默出错 | 一律 `models.now_text()`；读取走 `models.parse_text()`（它本来就能兜无偏移的历史值） |
| 把"命令输出为空"一律当采集失败 | `over_80_partitions` 在**健康主机**上本来就该输出空 ⇒ 每台正常机器都挂着一条"采集失败: 无输出"；`systemctl` 写到 stderr 的告警也会让「已部署应用」常年 fail | 成败看**退出码**（`exit_code != 0` 才算失败，stderr 只记 debug）；每个指标用 `allow_empty` 声明"空是合法结果" |
| 在远端 awk 里做单位换算 | `df -h` 的 `$2` 是 `500G`（数值化 = 500），除以 1024 得 0 ⇒ **磁盘容量恒为 0**；`free` 默认单位是 **KiB**，除以 1024 得到 MiB 却叫 `_gb`（16 GiB 机器报 **16384**） | 远端命令只吐**原始字节**（`df -B1` / `free -b`），换算放 Python（`MetricSpec.scale`）——这样"单位对不对"**能在 pytest 里断言** |
| 在 Jinja 里写 `row.values` | 解析到 dict 自带的 `.values()` **方法**而不是键 ⇒ `'builtin_function_or_method object' has no attribute 'items'`（500） | 上下文字典的键避开 `items` / `values` / `keys`（本项目用 `texts` / `numbers`） |
| 把 `async def` 用作带 `get_conn` 依赖的处理函数 | `db.connect` 没关 `check_same_thread`：依赖在工作线程建连接、`async def` 在事件循环线程用它 ⇒ `sqlite3.ProgrammingError: SQLite objects created in a thread can only be used in that same thread` | 服务端处理函数一律 **sync `def`**；读上传文件用 `file.file.read()`，**不要** `await file.read()` |
| 测试里用 `data=[("k","v"), ("k","v2")]` 提交表单 | httpx 把它当 **raw content**（`content=`）而不是表单字段 ⇒ 服务端收不到任何字段、CSRF 比对拿空串 ⇒ 用例**假红**成 400（实测踩到） | 多值字段用 `data={"k": ["v", "v2"]}`；单个字段也用 dict |
| 以为"给 `ALTER TABLE` 加 `NOT NULL DEFAULT 0` 的新列"没关系 | 升级瞬间**所有**既有行变成 0：主机监控里就是"线上所有主机集体被停用"，静默停掉巡检 | 表达"默认开启"的新列一律 `DEFAULT 1`；能用常量默认值就别做数据回填 |
| 复用同一个 AAD `record_id` 给"同一类但不同行"的密文 | 逐行绑定的意义消失：A 行的密文搬到 B 行**仍然解得开**，症状是"某台机器用了别人的密码"→ 认证失败，排查方向完全被带偏 | AAD 的 `record_id` 必须带**行身份**：`db_instance` 用行 id，`host_credential_override` 用 ip（私钥路径再用 `"{ip}#key"` 区分字段）；并配"跨行搬运必失败"的用例 |
| "取现有行"读在 `db.transaction` **之外**，写又在事务里 | 三态语义（留空=不改）基于过期数据：并发下首写撞 PK 报 500、并发删除后 `from_row(None)` 报 500，最严重的是**静默复活**——线程 1 清空密码、线程 2 基于过期的"保留"把旧密文写回去（实测用假 `db.transaction` 复现过） | 读现有行必须在 `BEGIN IMMEDIATE` **之后**（`db.transaction` 之内）；密钥/文件读取刻意留在事务外（不占写锁）。守卫用例：`tests/test_server_host_monitor_dao.py` 的并发探针 |
| 给多 op 的批量表单设一个**具破坏性的默认值**（如 `op: str = Form("delete")`） | 漏送 `op` 的请求会静默删数据；单 op 时代无害，扩成三个 op 后就成了陷阱 | 默认值给**空串**（落进闭集合报错，失败方向安全），破坏性动作必须显式传参 |
| 只在"合并后"的探测列表上做"非空跑"断言 | 空跑护栏失效：`_secret_ciphertexts` 把新增表的密文并进总表后，总表被别的表撑着仍然非空 ⇒ 新增表的密文扫描**静默覆盖 0 行**（S5 实测踩到：覆盖表的两列原本永远返回空） | 每张新表的探测单独成列 + **各自**断言非空（`库里没有主机级覆盖密文：…是空跑`），别让"总表非空"掩盖单个探针的空跑 |

> S5 还留了一条**有意的取舍**：SSH 用 `paramiko.AutoAddPolicy`（TOFU，首次连接自动信任对方
> host key）。内网运维工具没有分发 known_hosts 的现实途径，换 `RejectPolicy` 会让"新加一台
> 机器"永远连不上；代价是首次连接不防中间人。改这条之前先想清楚这两面。

### 7.3 S3 巡检执行器真实踩到的两条（2026-09-18）

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| `{% from "x.html" import macro %}` 导入的宏里直接读**调用方上下文的变量**（`{{ csrf_token }}`） | **没有 `with context` 的导入宏看不到调用方上下文**，该变量是 `Undefined` ⇒ 静默渲染成**空串**。实测：项目页两张巡检卡片渲染出 `<input name="csrf_token" value="">`，一点按钮就是 `{"detail":"表单已过期，请刷新页面重试"}`；同一页面上"直接写在模板里"的表单却完全正常（所以肉眼看页面看不出差别） | 宏要用的东西**一律当参数显式传进去**（`inspect_card(..., csrf_token)`）；确实需要整个上下文才写 `{% from … import … with context %}`。守卫：`tests/test_server_inspection.py::test_project_page_forms_carry_non_empty_csrf` + `test_inspect_form_token_from_the_page_actually_works`（用**页面里那个表单自己的 token**提交，而不是从 `/me` 另取一个）+ 冒烟的同名检查 |
| 以为"注入了假引擎"就能覆盖执行器的接线 | `_run_core` 漏传 `on_progress` ⇒ `progress_total` 永远是 0、页面进度条是死的。**1690 条测试全绿**，因为所有用例都 monkeypatch 掉了 `_run_core`，真引擎的接线（`should_stop` / `on_progress` / 参数名）没有一条用例走到 | 单元测试必注入假引擎（AGENTS.md §2 第 2 条），所以**接线本身**要由别的层兜住：端到端冒烟（`scripts/smoke_server.py` 跑到"轮次跑完 + total 非零"）或用"真引擎 + 空项目"的用例。看到"注入点全绿"先问一句：**真实现在这条路径上跑过吗？** |
| 把 `DbInspectionReport` 当成 HTTP 报告传给 `write_html_report(result)` | 两个报告是**两个 dataclass**：渲染时读 `check.target.name` ⇒ `AttributeError: 'DbCheck' object has no attribute 'target'`，报告根本没写出来，worker 兜底把行标成 `fail` ⇒ **数据库巡检"一律异常"**（用户实测报的正是这个）。假引擎返回的空 `InspectionReport` 渲染得出来，所以注入假引擎的用例全绿 | 照桌面端的形状写：`write_html_report(http_report, db_report, …)`；DB 轮次传一个**空 HTTP 报告**占位（`render_html` 一进来就算 `report.total()`，传 `None` 会 `'NoneType' object has no attribute 'total'`），数据库分区由 `db_report` 的有无决定。守卫：`tests/test_server_inspection.py::test_write_report_renders_db_checks_section`（用**真** `DbInspectionReport` 走真渲染） |
| 两种轮次的报告用同一个文件名（只有项目名 + 日期） | DB 与 HTTP 同一天跑时**互相覆盖**：先 DB 后 HTTP，`/runs/<db_run>/report` 打开的是 HTTP 那份（或反之），卡片上的「查看报告」与轮次对不上 | 文件名带类型标记且放在**日期之前**（`<项目名>_db_<日期>.html`）——`report_date_of()` 只认"最后一个 `_` 之后是日期"的命名，放日期之后历史报告列表就认不出这份了。注意**显式拼名字**，别拿 `report_filename()` 的结果按 `len(date)` 去切：那个日期段带着 `.html`，切出来是 `演示项目_2026-db_2026-09-18.html` |

### 7.4 S3+ 每轮结果落库（2026-09-18）

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 先把 `inspection_run.status` 落终态、再去写这一轮的逐项结果 | 出现"终态已可见、结果还没到"的窗口：轮询到 `ok` 之后立刻 `GET /runs/<id>/report`，重建拿不到行 ⇒ 回落到被同一天后一轮覆盖过的磁盘文件（用例当场红） | 逐项结果与终态**同一条事务**提交（`store_run_results(..., finish_status=..., report_path=...)` 里一起写） |
| 终态 SQL 写成 `finished_at=COALESCE(?, 现在)` | "引擎没记完成时刻"被兜成"现在"：重建出的报告页脚有结束时间、落盘那份是 `-`，"逐字一致"用例红；更糟的是停止/兜底路径会**悄悄改写**正常路径记下的时刻 | `finished_at` 是**三态**：传 ISO 文本 = 用引擎记的；传 `NULL` = 如实保持 NULL；**别动它** = 走另一条不给 `finished_at` 赋值的 SQL（`_FINISH_KEEP_SQL`）。兜底失败路径另有 `_FINISH_FAILED_SQL`（它没有报告、也没引擎时刻，如实取当前时间） |
| 下载头里直接塞中文文件名：`filename="项目名_日期_run1.html"` | HTTP 头是 **latin-1** ⇒ `UnicodeEncodeError: 'latin-1' codec can't encode characters`（500） | 按 RFC 5987 给两个形态：ASCII 兜底 `filename="..."` + `filename*=UTF-8''<quote(name)>` |
| 测试替身（假 `Target`）少了真实现有的方法（`to_dict()`） | 执行器把逐项结果落库时 `AttributeError`，被 worker 兜底成整轮 `fail` —— 症状是"功能好好的，测试全红" | 替身要与**真实现被调用到的方法**对齐；新增"读对象属性/方法"的持久化路径时，同步补所有替身（`tests/test_server_inspection.py::_FakeTarget`、`tests/test_server_report_merge.py::_Target`） |

### 7.5 S4 通知与排序（2026-09-18）

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| `latest_completed` 只按 `started_at DESC` 排序 | 该列只到**秒**：同一秒内跑两轮（或测试里连着造几轮）时 `LIMIT 1` 会**任意**返回一条。实测三轮失败里返回了第 1 轮 ⇒ "最新一轮"判断与连续失败计数全错，通知会推**已经过时的那一条** | 排序一律带 `id DESC` 破并列（自增 id 才是真正的先后；`audit.list_recent` 早就是这个口径）。凡是"取最新一条"的查询都该问一句：并列时凭什么定序？ |
| 定时任务里把"执行器忙不忙"写在**每个项目之前** | 巡检是全局并发 1，**本轮自己起的第一轮**会立刻把锁占住 ⇒ 同一 tick 里后面的到期项目全被判"忙"跳过。每个项目每天只有这一次机会，多项目场景下当天只有第一个跑 | "忙不忙"**每 tick 只算一次**（`busy_at_tick`）；tick 内逐个起，由执行器的非阻塞锁串行化 |
| 用**桩** starter 测"同一 tick 跑多个项目" | 锁根本没被占，用例**假绿**（修不修都过）。这是"注入假实现 ⇒ 真接线无人覆盖"的又一例 | 让用例**模拟真锁**：有状态的 `is_busy`（起第一轮后变忙），或直接用真 `start_run` |
| 新增的后台模块引用 `internal_scope()` | `test_server_scope.py` 的源码扫描会**响亮失败**（不是 bug，是设计：后台路径要显式登记） | 把新文件加进 `INTERNAL_ALLOWED` 并写清理由（本项目 `notify.py` 就是这么加的） |
| 通知类代码在"发送失败"时把异常抛出去 | 巡检结论早已落库，一条通知发不出去却让调用方（worker）出错，等于"通知把巡检带崩" | 通知**只报告不抛**：`NotifyOutcome(sent, reason, streak)` 如实带回原因；执行器在**终态提交之后**调用它 |

### 7.6 测试自身的时序陷阱（2026-09-19 真实发生）

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| **一边跑全量套件一边 `git commit`** | `tests/test_server_package.py::test_module_entry_point_prints_version` 把**进程内缓存**的 `git rev-list --count HEAD` 与**子进程现算**的值对比；提交改了提交数 ⇒ 套件里那一条**假红**（重跑即绿）。症状极易被当成"刚改的代码把版本号搞坏了" | 跑全量期间不要提交；或看到这条红先看它报的是不是 `buildid` 计数差异，重跑确认。**它不覆盖任何业务逻辑**，别去"修"业务代码 |
| 用 `pytest.importorskip("X")` 放在**模块级**，而 X 是后续任务才装的依赖 | 该文件里**所有**用例被整片跳过 —— 命令输出 `N skipped` 却看着像"全绿"，等于这一段时间的验证全是空的（本次周报计划的 B3–B6 差点踩到） | 依赖真的是本文件**全都**需要时才放模块级；只部分用例需要（如只有渲染用例要 `openpyxl`）就放进**用例内**，别让数据层用例跟着被跳过 |

### 7.7 数据库结构对比工具（2026-09-20 真实踩到）

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 照着 dump 文件头**相信**它导了什么 | `docs/exports/ddl/` 那批 dump 的文件头宣称"包含视图、存储过程、触发器"，实测 737 个对象**全是 `CREATE TABLE`**；另有 38 处 `CREATE DATABASE ... COLLATE` 缺字符集前缀，是**无效 SQL** | **取不到/不支持的对象类型必须如实写出来**，否则"没导出来"看起来就是"本来没有"。本工具的对应做法：生成列与函数索引降级时进 `Snapshot.notes` → 脚本头部与页面都照实显示 |
| 把"与计划逐字节相同"当成正确 | `sqlgen.py` 三次提交都是计划的逐字复制，却连续被评审挑出**会生成错误 SQL**：默认值按文本判类型（`varchar` 的 `'007'` 写成裸 `007`、`(uuid())` 被加引号成常量）、生成列 `MODIFY` 不带 `AS` 子句（MySQL 直接拒）、语句顺序让 `DROP INDEX` 撞 **ERROR 1553** | 生成物是**要 DBA 手工执行**的 SQL，评审要问"这条语句在真库上会发生什么"，而不是"是否与计划一致"（详见计划《回修 14》） |
| 反断言写成 `not in 全文` | 计划头部逐字写着 `-- 本脚本不含 DROP TABLE / …`（spec §6.1 要求声明），于是 `assert "DROP TABLE" not in sql` **恒假**——挡住的是声明本身，不是"生成了危险语句" | 反断言只扫**会被执行的部分**（`statements_only()` 丢掉注释行）；正向断言仍扫全文，头部照样被守 |
| `pytest.raises(LookupError)` 守"显式抛出的 `LookupError`" | `IndexError`/`KeyError` **都是它的子类**：删掉 `raise LookupError(...)` 后裸 `rows[0]` 抛的 `IndexError` 照样被接住 ⇒ **变异存活**，守卫等于没有 | 断言异常类型**必须带 `match=`**（本仓库已第四次栽在"守卫用例本身没验证过"上，见计划《回修 8/15》） |
| 给"改造既有函数"的片段只给新形状 | 计划《回修 8》的片段漏掉 `_table_option_changes` 的旧返回值 ⇒ 照抄会丢表选项的 ignored | 改造既有函数的片段必须**连同它已有的返回值一起给全** |
| 用户可控的库名进了反引号拼接的 SQL | `read_create_table` 用 f-string 拼 `` SHOW CREATE TABLE `{db}`.`{table}` ``，而路由把查询串里的库名直接传进来（没先跟"刚列出来的可见库清单"比对）。PyMySQL 默认不开多语句，故未构成注入，但**只读铁律就压在这条缝上** | 用户给的库名先与**权威清单**（`list_databases` 的结果）比对，不在清单里一律拒绝并给中文提示（计划 Task 13 评审 Important） |

### 7.8 主机上报（agent）通道（2026-09-25）

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| `base64` 默认**每 76 列折行**（`hostname` / 指标 stdout 都可能超） | 协议是"一行一条记录"，折行会把一条记录劈成多行：字段数不对 → 解析报 `RESULT 行必须是 5 个字段`，或指标名对不上被静默丢掉 | 主机侧**一律 `base64 … \| tr -d '\n'`**（`iims-agent.sh` 里三处都做了）；服务端 `b64_decode` 不负责还原折行 |
| 把令牌 `export IIMS_TOKEN=…` | 被采集的命令（`top` / `systemctl` / 任意脚本）都能在自己的环境里读到它；一旦命令输出里带上 `env`，令牌会跟着**上报正文回传并落进 `host_metrics`** | 用 `IIMS_TOKEN=$(sed -n 's/^IIMS_TOKEN=//p' "$CONF")` 读成**非导出**的普通 shell 变量；令牌只经 `curl -K <0600 配置文件>` 传递（**不进 argv**，`ps` 看不到） |
| 以为"刷新结果页再看一眼"安装命令 | `generate` 是**当场 200 渲染**、明文只存这一次的响应里；刷新会**重新提交表单 = 再生成一个令牌并作废旧令牌**，于是刚在主机上装好的 agent 立刻开始 401 | 令牌忘了就点「重新生成」，**照着新命令重装/改配置**；页面上那句话写明了这一点 |
| 把 `finish_report` 的"消费待采请求"和"写指标"拆成两个事务 | `host_metrics` **没有唯一索引**兜底：进程在中间挂掉时主机重试会把同一轮指标**再灌一遍**（图表同一时刻两条数据），且没有任何约束会拦 | 幂等靠 `request_id` **一次性消费**：`finish_report` 里那条条件 `UPDATE … WHERE request_id = ? AND 未过期` 是**承重的**（`rowcount == 0` 即抛 `ReportConflict` 并整事务回滚）；别为了"顺手多个统计"把它拆开 |
