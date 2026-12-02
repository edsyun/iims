# 任务：新增「全类型日志分析看板」，分析内容重新设计后实现

> 状态：**待评审的设计提示词**（2026-11-13 起草，尚未实现）。本文件不是已落地功能的说明。
>
> 面向在本仓库工作的 AI 编码代理。前提：已读 `AGENTS.md`、`docs/dev/architecture.md`、
> `docs/prompts/log-monitor-into-iims-prompt.md`（前序规格：数据口径与实测基线仍有效）。
> 本提示词只写本次特有约束；与代码冲突时以代码为准，并顺手更新文档。
>
> 出处：由「日志分析增加一个全类型日志看板、分析内容重新设计规划」的需求润色而来。
> **先交设计稿、确认后再写码**是本文件的硬步骤，不是建议。

---

## 0. 目标与边界

现有「日志监控」页 `/projects/{project_id}/logs` 只覆盖 ERROR/WARN：
`iims/core/log_view.py` 的 `LEVELS = ("ERROR", "WARN")`，`reasons / apis / hourly / detail / search`
五条 SQL 都带 `LOG_LEVEL = %(level)s`，5 个 KPI 全是错误口径，注释明写「INFO 一天 80 万条，看它没有意义」。

本次新增覆盖全部 `LOG_LEVEL` 的看板，回答「系统整体在打什么日志、量级与结构怎么变、
业务链路跑得怎么样」，而不是「错在哪」。

- 禁止把现有页的 KPI/图表换个 level 参数复制一遍：错误数、错误率、错误原因 Top、
  失败 API Top、错误明细表这五样都**不许**在新页原样出现。
- 现有 `/logs` 行为一个字都不改，它是错误下钻的终点；新页是整体入口，两页互相可达。
- 「全类型」指级别全覆盖 + 业务主题切片，不是把 79 万条 INFO 明细搬到页面上。

## 1. 强制：先交设计稿，确认后再写码

第一步只产出设计稿（写进 `docs/` 或在对话内给出），包含五项，等我确认才进入实现：

1. 全量日志能回答、现有页回答不了的 5–8 个问题，按运维价值排序；
2. 每个问题的维度定义、去重键、口径、SQL 形态（聚合/采样/明细）、
   扫描成本（分区数、预计行数、是否需要新索引）、P0/P1/P2 分级与取舍理由；
3. 页面信息架构：首屏默认展示什么、哪些按需载入、下钻路径、每块数据的空/失败态文案；
4. 与现有页的数值一致性方案：两页「当天总数 / ERROR / WARN」必须同值同源，
   共用同一条 SQL 或同一个纯函数，禁止各算一遍；
5. 挂载方式决策与理由 + 待确认问题清单。

方案未定时不许先堆代码、不许先加迁移表。

## 2. 候选分析方向（设计稿必须做取舍，不是全做）

- **级别构成**：全级别 `COUNT` 与占比，未知/新增级别单列不静默丢弃，
  显式验算「Σ 各级别 = 总数」；现有 `LOG_SUMMARY_SQL` 已返回
  `total / error_cnt / warn_cnt`，可作为锚点。
- **日志量健康度**：按日/小时的**总量**趋势、环比与突增突降。语义要写清楚：
  暴跌可能是采集中断或服务停摆，暴涨可能是异常风暴或刷日志——「量少了」不等于「变好了」。
  与近 7 天基线比给倍数，标注基线窗口。
- **应用画像**：按 `SOURCE` × 级别 × 时段分布，区分「话最多的服务」与「错最多的服务」是否同一个；
  `APP_ID` 恒为 810572，**不能**当应用维度。
- **日志模板画像**：正文归一化模板 Top N（复用 `LOG_REASONS_TOP_SQL` 的归一化思路但改为级别可选），
  新增模板 / 消失模板 / 模板频次突变——这是发版与故障的早期信号。
- **业务主题切片（重点）**：以精确短语圈定业务子集（如「电子价签增量推送」），
  在子集内按去重键（`REQUEST_ID` / traceId / 业务单号）归并「一次推送」，
  终态分为「一次成功 / 重试成功 / 失败 / 状态不明」四类，互斥且验算「总数 = 四类之和」；
  **禁止按日志行数计数**；给出重试次数分布与失败三级归因
  （异常类名 → 服务+接口 → 归一化消息模板），可按门店 / 时段下钻。
- **链路视角（P1）**：按 `REQUEST_ID` 串跨服务日志，看级别序列与首错位置；
  先论证字段可用性，做不了就写进局限，不要硬凑。
- **日志质量**：某天 0 条要区分「确实没日志」与「采集中断」；
  统计 `SOURCE / REQUEST_ID / EXCEPTION_INFO` 的空值率，作为结论可信度附注。
- **业务噪音**：被记成 ERROR 的正常空结果（如「未查到…」）单列打标签，不并入故障数，
  沿用 `log_view.is_business_noise`，不要另建一套白名单。

## 3. 必须复用的既有资产（不许重写）

| 资产 | 用途 |
| --- | --- |
| `iims/core/log_view.py` | 日期解析/夹紧、`error_rate`、`build_hourly`、`build_detail`、`next_cursor`、`recent_hint`、`mask_sensitive`、`is_business_noise`，以及两条共享 SQL；口径单源 |
| `iims_server/log_query.py` | 7 条 `LOG_QUERIES` 白名单、导入期 `guard()`（单条/只读/必须带 `GEN_DAY`）、`fetch()` → `QueryOutcome(state, rows, reason)`、TTL 30s 缓存、异常不上抛 |
| `iims_server/doris_pool.py` | 自建连接池，`run()` 已内建断连重试一次，调用方别再包 try/except |
| `iims_server/web/routes_logs.py` | 六态（`no_instance / not_loaded / busy / failed / empty / ok`）、首屏不查库（`live=1` 才查）、`DETAIL_LIMIT=50` / `TOP_N=10` / `BRIEF_CHARS=400`、`VIEW_REPORTS` |
| `iims_server/web/doris_target.py` | 实例选择与凭据解密共享层，别在两个路由里复制 |
| `iims_server/dao/log_snapshot.py` + `migrations.py` | 快照通道；当前最高是 `Migration(28, "system_health")`，新增只能追加到末尾，`SCHEMA_VERSION = MIGRATIONS[-1].version` 不许硬编码 |
| `rendering.render` / `_project_nav_macro.html` / `static/app.css` / `templates/logs.html` | 渲染、权威 11 入口导航、`.log-*` 样式、纯 CSS 图表与深色主题写法 |
| `tests/test_server_routes_logs.py` 等 4 个日志测试文件 | 六态 / 首屏不查库 / 权限 / 脱敏 / 游标的既有写法 |

## 4. 硬约束（违反即 bug）

- 单 worker 写死：首屏**不发任何 Doris 查询**；一次实时请求最多 5 条查询、串行；
  P95 < 1.2s、硬超时 1.5s，超时直接降级文案，不重试不排队。
- 当天约 79 万条（INFO 789,252 / ERROR 652 / WARN 45）：**禁止拉全量明细**。
  聚合优先；明细必须被级别/时间窗/关键词收窄，带 `LIMIT`，keyset `(GEN_TIME, ID)` 翻页，
  禁止 `OFFSET`、禁止 `SELECT *`、大文本出库前 `LEFT(col, 500)`。
- 所有 `log_record` 查询必须带 `GEN_DAY` 与参数化 `TENANT_ID`（默认值取
  `config.DB_LOG_ERROR_TENANT_ID`，不许另写一份）；中文精确短语用 `MATCH_PHRASE`，
  `MATCH_ANY` 是词元级任一命中、实测约 40% 误召回，若用了必须在页面文案说明。
- 正则必须 raw 字符串 + 双反斜杠（Doris 会先做一次 MySQL 反转义，单份会静默改写数据）。
- 六态语义照搬：0（确实没有）与「取不到」（连不上/超时/无权限）分开，
  `failed` / `busy` 显示「—」不是 0；空态给「近 7 天有 N 条，切到 X 日」。
- 只读、白名单 SQL + 占位符，页面不接受任何用户提交的 SQL；凭据不进日志/URL/模板/缓存 key；
  正文与异常展示前脱敏（替换顺序不可换，`Bearer` 必须早于键值替换）。
- `render()` 不收 `status` 参数，404 要 `response.status_code = 404`；不引 CDN、不引第二份样式表，
  深色主题必须可读；查询失败只进 `messages` 不进 `warnings`。
- 测试绝不连真库（注入假连接/monkeypatch）；会落盘的先重定向数据目录；
  新 DAO 的 `scope` 必须是第一个位置参数且无默认值。

## 5. 页面与路由（设计稿里给推荐，别擅自拍板）

用户原话是「增加一个页面」，倾向独立新页：
`/projects/{project_id}/log-overview` + `/log-overview/live`（JSON，只读 GET）。
但两页同源，也可参考 `slow_sql` 的「历史采集 / 实时审计」做法，在现有 `/logs` 加页签而不新增 tab。
两条路都要论证：导航已有 11 个 tab、首屏不能变重、两套 state 不能混。

- 静态段必须早于任何 `/{id}` 路由（`architecture.md` §路由顺序第 5/6 条已有同类事故）；
- `include_router` 追加到 `app.py` 列表末尾（`routes_projects` 的 `/projects/{project_id}` 是通配）；
- 全部挂 `require_project(VIEW_REPORTS)`，页面路由带 `check_csrf`、无状态 JSON 不带；
- 模板拼站内 URL 一律用 `context_path`。
- 新增渲染页必须**同时**登记：`_project_nav_macro.html` 的 `entries`（若新增 tab）、
  `tests/test_server_web_project_entries.py::_CAPABILITY_PATHS`、
  `tests/test_server_projects_isolation.py::_PAGE_TEMPLATES` 及末尾
  `len(pages) == len(_PAGE_TEMPLATES) == 54` 的计数断言（54 改成实际值，别照抄），
  以及 `docs/dev/architecture.md` 的模块清单与路由顺序。少登记一张表，全量回归就会红。

## 6. 交付与验收

- 先交设计稿；确认后按「纯函数层 → 白名单查询 → 路由/模板/样式 → 测试 → 文档」推进。
  纯函数层放 `iims/core`（标准库、不 import 驱动/Qt），快照与实时两通道共用，口径只算一次。
- 单测覆盖：级别构成加总恒等、未知级别、0 vs None、趋势补零、模板归一化、
  业务四分类互斥验算与去重、脱敏顺序；每个新纯函数都要有用例。
- 路由用例：首屏不查库（把 `collect` 与 `fetch` 都 monkeypatch 成抛异常仍 200）、六态文案、
  未登录 303 / 无权限 403 / 未知项目真 404、游标非法回退首屏、
  **新页与现有页的 total/error/warn 数值一致**、明细不超 200 行。
- 性能验收：一次请求 ≤5 条查询、走连接池且 20 次查询建连 ≤4 次、缓存 key 含 `project_slug`、
  硬超时降级 200 不 500；全量回归无新增失败。
- 结论页要写「数据可信度与局限」：哪些维度是采样/估算、哪些字段缺失导致无法判定。

---

## 附：润色说明（给评审者阅读，不是给执行代理的指令）

1. 把「再做一个全部的」明确成**级别全覆盖 + 业务主题切片**，并划清与现有页的职责边界；
2. 把「分析内容需要重新设计规划」变成强制前置阶段——先交含成本估算与取舍的设计稿，确认后才写码；
3. 给出 7 个候选分析方向，其中电子价签推送的四分类衔接日志分析口径，
   并明确禁止复制现有 5 个错误类组件；
4. 补全仓库真实约束（最高迁移已是 28、`_PAGE_TEMPLATES` 计数 54、
   `GEN_DAY` / `SOURCE` / `MATCH_PHRASE`、单 worker ≤5 查询）；
5. 把「0 vs 取不到」、脱敏顺序、`render()` 不收 `status` 这些踩过的坑写成验收项。

可选用法：只取 §1 + §2 作为「设计稿生成提示词」，用于先让代理出方案、不写代码。
