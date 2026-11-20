# 易踩的坑（都真实发生过）

> 本文是 [`AGENTS.md`](../../AGENTS.md) 的子文档。新增坑时**顺手补到这里**，别只留在脑子里。

## 1. 代码与数据

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 只按**字典行**写 `SHOW xxx` 解析（`row_field` / 按名直取），测试也全用字典行 | 真实 PyMySQL 默认 cursor 返回**元组行**，生产环境整组指标静默缺失（历史缺陷：Doris 资源指标与 `_alive_counts` 的布尔扫描兜底取错列） | 用 `db_checkers._column_value`（`cursor.description` 列名定位 + `cell()` 回退）；测试补**元组行 + 假 description** 的用例钉生产路径 |
| 顶层 import `pymysql` / `redis` | 未装驱动时连 `import iims.core` 都失败 | 在 `_open_mysql` / `_open_redis` 函数内延迟导入 |
| 直接跑 `pytest` / 改 `smoke_ui.py` 却不重定向数据目录 | 污染真实 `~/Documents/巡检报告` 与用户配置 | 重定向 `config.DATA_DIR` + `REPORTS_DIR` + `db_config.DATA_DIR`（+ `report.REPORTS_DIR`） |
| 新增展示型指标时顺手加预警阈值 | 偏离设计文档 §7.2 的阈值集合 | 先确认；展示型指标不加阈值 |
| 把 Doris 与 MySQL 的慢 SQL 数字横比 | 口径不同（窗口 vs 累计、最慢 vs 平均） | 报告与界面都标注了来源，看的时候别忽略 |
| 拿不到指标时用 `0` 或假值冒充 | 读者把「不可得」当成真实值 | 不输出该 key；展示层用 `slow_sql_format`，**0 → 「-」** |
| 参照写 probe 输出的空白去断言 HTML 单元格 | 断言时对时错、难读易碎 | 用 `tests/test_report.py` 的 `_flat()` 折叠标签间空白（见 [testing.md](testing.md) §4） |
| 为「缩短安装命令」把 agent 令牌从 `-H` 头改走环境变量（`IIMS_AGENT_TOKEN=x curl …`） | `VAR=x cmd` 只给**执行 curl 那台机器**的进程设变量，**不会随 HTTP 请求发到服务端**；服务端读自己的环境变量与客户端带没带令牌无关 ⇒ 安装命令稳定 401（真实踩过，白改两轮） | 令牌**只走** `Authorization: Bearer` 头（进 URL 会写进 nginx access log）。嫌命令长就在**显示层**折行：`<pre>` 里给行尾 `\` 续行的两行形态，复制按钮的 `data-copy` 仍拿单行原文（见 `routes_monitoring_forms.manage_agent_token`） |
| 把多个元素直接塞进 `.alert` | `.alert` 是**横向** flex（左侧一颗 `::before` 圆点），多个子元素会**并排**——主机上报那段 `<p>说明</p>` + `.command-block` 就是这么被挤成窄列的，长命令看着像"撑破卡片" | 正文整体包一层 `.alert-body`（`flex:1 1 auto; min-width:0`）让它们纵向堆叠；布局改完用浏览器量 `scrollWidth > clientWidth` 验证，别只看截图 |
| 审计写 `audit_dao.record(..., scope=project_id)` | `record()` 的参数名是 **`project_id`**，`scope=` 会直接 `TypeError` ⇒ 该写路由 500（`routes_flink.py` 五处 POST 曾长期带着这个错，因为审计标签守卫只做 AST 静态扫描、跑不到运行期） | 审计统一写 `project_id=project_id`；新增写路由务必在 TestClient 里真点一次，别只靠源码守卫 |
| 「近 N 天」滚动窗口的测试用**硬编码日期**播种（`gen_day="20261113"`、`day="2026-11-13"`） | 写的那几天全绿，窗口下沿滑过播种日那天起永远红：聚合序列为空、`series[0]` 直接 IndexError（`test_server_dao_log_snapshot.py` 2026-11-19、11-20 连续两天真实发生，各红一批） | 相对 `date.today()` 播种（昨天 / 前天，见同文件已修用例）；同型测试（时序、趋势、保留清理）新增时先看播种日期是不是写死的 |
| 模板里拼链接：`{% set keep = base + qs + 'live=1' %}`——`qs` 以参数值结尾时**少了 `&`** | 拼出 `tenant=1live=1`，FastAPI 整型解析 422；「下一页」「载入实时数据」从上线起就点不开（2026-11-13 上线、11-20 用户点下一页才暴露——大家一直用「查询」表单按钮，链接型入口无人踩过） | 追加参数统一先算 `{% set glue = ('&' if base_query else '') %}`；或学 `routes_slow_sql` 在**路由侧** `urlencode({**filters, 'live': '1'})` 一次拼完。测试要点开渲染出的 href（`html.unescape` 还原 `&amp;` 后真 GET 一次），只 grep 页面文本抓不到这种错 |
| SQL 里的字面量 `%`（如 `DATE_FORMAT(time, '%H')`）没写成 `%%` | pymysql 带参执行对整句做一次 `%` 格式化，单 `%` 抛 `ValueError: unsupported format character`；`log_query.fetch` 把一切异常折成「数据暂不可用」⇒ **故障被降级成一条页面 warning，静默运行**（ngx.hourly / ngx.peak 的小时曲线 / 峰值分钟 2026-11-14 上线起就空着，11-20 加时间筛选时才实锤） | 字面量 `%` 一律 `%%`（`api.call_stats` 的 LIKE 同规）；`tests/test_server_log_query.py::test_all_whitelisted_queries_survive_mogrify` 把每条白名单 SQL 按占位符填哑值模拟 mogrify，漏转义直接红 |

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

## 6. 容器备份与部署（2026-11-06 v1.1.3 本地构建时真实发生）

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| `VACUUM INTO` 直接写宿主机备份目录路径（`docker compose exec` 里跑） | 容器里不存在该路径 → 快照失败，备份目录里只有 `reports/` 与 `secret.key`，**没有 `iims.db`**；回报时却写成"含 iims.db"，形成静默半备份 | 两步法：容器内快照到 `/tmp` → `docker compose cp` 拷回宿主机 → `ls -l` 确认非 0 字节（见 [prod-deploy.md](prod-deploy.md) §5.2） |
| `scripts/smoke_docker.py` 硬编码 `BASE_URL = http://127.0.0.1:8642`（不认 context path） | `.env` 设了 `IIMS_CONTEXT_PATH=iims` 时 19 项断言全 404，看起来像服务坏了 | 让脚本从环境/`.env` 读 context path 拼前缀；健康探针仍走根路径（`/healthz`、`/readyz` 不跟前缀） |
| 冒烟脚本用写死的 `root/RootSecret123` 登录已有历史账号的容器 | 认证失败被误读成回归 | 凭据从环境变量传入，脚本对"库里已有其它管理员"给出明确跳过/提示 |
| 在协作群/工单里贴真实管理员口令 | 凭据进入聊天记录与日志，等于长期泄露 | 只在本地 `.env`/密钥文件里传递；一旦贴出立即轮换该口令 |


## 7. 服务端运行日志（2026-11-08 日志体系落地时定下的红线）

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 在日志调用里内插密码 / 密钥 / 令牌 / cookie / webhook、SMTP 密码 | 凭据进 `docker compose logs`、轮转文件与终端记录，等于长期泄露 | **绝不**打这些值；密钥只打指纹（`core_secrets.key_fingerprint`）。评审新增日志调用按 `logging_setup.py` 模块 docstring 的红线清单对 |
| 往 root logger 挂 handler / 调 `logging.basicConfig` | urllib3、requests 等三方 INFO 噪音全放出来，还会跟 pytest 日志夹具打架 | 只经 `logging_setup.configure()` 挂 `iims_server` / `iims` 两个命名空间（各 `propagate=False`）；测试里不配置 |
| 在 `create_app()` 里顺手配置日志 | 测试大量创建 app，跟着配置产生噪音，破坏"未配置 = 静默"的接插件姿态 | 配置点只有 `cli.py` 的 `_cmd_serve`（生产唯一入口）；`asgi.py` 直跑保持静默 |
| 日志里打"正常轮次不推送"这类稳态消息 | 每个项目每天（小时级巡检则每天 N 条）刷屏，把值得看的淹没 | INFO 只打发出 / 被抑制 / 失败；稳态静默（`notify.py` 的口径） |
| 以为 `iims_server.*` 是 `iims` 的子命名空间 | 只给 `iims` 挂 handler 后服务端日志仍然静默（两个顶层包名**不同树**） | `LOG_ROOTS = ("iims_server", "iims")` 两处都要挂（同一份 handler 实例，不会双写） |

## 8. 巡检落库的 JSON 序列化边界（2026-11-20 真实发生）

| 坑 | 后果 | 正确做法 |
| --- | --- | --- |
| 把带 `datetime` 的对象直接 `asdict()` 进 `item_result.detail_json`（`SlowSqlEntry.first_seen` / `last_seen`，真实驱动 FIRST_SEEN 列返回 datetime） | `json.dumps` 抛 `TypeError` → `store_run_results` 整个事务失败 → item_result 一行不落、轮次标 fail、报告不生成；表空间 / 慢 SQL / 日报全空态（本地实例 11-04 起每轮必炸） | 落库边界统一转 ISO 文本（`executor._slow_query_detail`）；读侧 `_as_datetime` 本就按「datetime 或 ISO 文本」双形态归一。**给落库形状新增字段时先问一句：json.dumps 认不认** |
| 测试替身的 `SlowSqlEntry` 不传 `first_seen`（默认 None） | 测试全绿、生产每轮必炸——None 恰好绕开了 datetime 分支 | 回归用例要覆盖**真实驱动的返回形状**（datetime），不是只覆盖 dataclass 默认值（`test_slow_sql_datetime_first_seen_survives_store`） |
| 只看巡检总览的「应用/数据库/主机 0/1」判断轮次正常 | 那是"一行结果都没有"时的**粗粒度回退**，显示 0/1 与真实逐项结果无关 | 诊断先查 `logs/iims-server.log` 的 executor Traceback 与 `item_result` 行数，别信面板兜底数字 |
