# 报告布局约定

`AGENTS.md §4` 列的是**数据与指标口径**（不可改的不变量）；
本文件列**报告 HTML 的渲染约定**（结构、样式、脚本、入口、审计）——两层各管各的，
别混。指标层面的口径在
[`docs/designs/2026-09-11-database-metrics-monitoring-design.md`](../../designs/2026-09-11-database-metrics-monitoring-design.md)；
本文件只讲**怎么把已经算好的结论摆出来**。

---

## 1. 报告顶部结构（V2，2026-09-30 重设计）

固定顺序：

```
报头 → 概览卡片 → 加权健康评分 → 趋势对比 → 元信息表
  → <hr class="section-divider">
  → 各系统汇总 → 各板块 <details> 详情区
```

任何"插一段新指标到顶部"的请求都是反模式——顶部只放汇总/趋势，不放原始指标。

### 概览卡片

- 模块：`core.report._overview_panel_state` / `_overview_card` / `_render_overview_cards`。
- 面板：应用 / 数据库 / 主机 / **K8s 集群**；**只出「有数据」的板块**（无实例/无主机不出卡），
  这样 `hosts=None` / `k8s_report=None` 时输出与旧版逐字一致——`tests/test_server_report.py::
  test_render_without_db_report_is_unchanged` 钉着。
- 主机分档**必须复用 `host_thresholds.host_verdict()`**，不许另写一份。
- 改卡片结构前**先看 `test_render_overview_cards_*` 用例**，那是事实快照。

### 加权健康评分

`core.report._HEALTH_WEIGHTS`：`100 - Σ(板块异常数×权重)`，应用 5 / 数据库 10 / 主机 3，
下限 0；分档 优秀 ≥ 95 / 良好 ≥ 80 / 一般 ≥ 60 / 较差 < 60。
**只扣异常（fail）**，预警不扣分——与 `AGENTS.md §4` 第 1 条同口径。

**K8s 集群权重显式写 0**（`"K8s 集群": 0`）而不是省略：`_HEALTH_WEIGHTS.get(name, 5)`
的缺省值是 5，漏写会让每个异常集群白扣 5 分。一期 K8s 只做两态展示 + 一条布尔告警，
健康分口径尚未与主机/数据库对齐，所以不参与评分（`docs/designs/2026-11-10-k8s-cluster-inspection-design.md` §3）。

### 趋势对比

- 接口：`render_html(..., trend_history=[...])`。
- 「本次」由 `core` 用 `_trend_current` 从 `_overview_panel_state` **现算**，调用方只喂历史——
  早先让执行器算 `current` 会与板块计数各写一份、必然漂移（顶部卡片与趋势区对同一轮给两个数字）。
- `None` / 空历史 → 整个分区不渲染（桌面端 / CLI 天然无此区）。
- **`*_total` 是承重字段**：清单里「新增/减少 N 个目标」比的是 `*_total`，**绝不是**
  `ok+fail+warn`——http/db 的 `warn` 是「ok 之上的黄色标记」（与 ok 重叠），
  求和会把 2 个实例算成 3 个，报告就会凭空写出「数据库巡检新增 1 个目标」（实测踩到）。
- 历史那一半由 DAO 数逐项真实结果（`inspection_runs.recent_completed_runs`）：
  http/db 按 `item_result.verdict` + `detail_json` 的预警标志（`warning` / `warnings`），
  主机按 `kind='hosts'` 快照逐台走 `host_verdict`；http/db 用**一条**分组查询取回（不许 N+1）。
  只有"这一轮一行 `item_result` 都没有"（老轮次 / 测试直写 SQL）才退回 `status` 粗粒度映射，
  并把该板块 `*_total` 记 1。
- 历史条目缺 `*_total`（老响应 / 手工拼的 dict）时**不写**「新增/减少 N 个目标」：
  拿不到"上次几个"就无从比较，把缺值当 0 是同一类凭空造出来的假话
  （手工拼 historical 的样例脚本就是这么被挡住的）。
- 两个 `trend_history` 过滤都是承重的（`executor._trend_history_for_run`）：
  - `exclude_run_id` 用于**重建**路径（该轮已终态、会被查出来，不排除就"自己跟自己比"→ 永远「无变化」）；
  - `before` 用于重建**旧**轮次（历史里可能混进更新的轮次，与「与最近一次巡检」的标题矛盾）。

---

## 2. 明细卡片（主机 / 数据库）

### 主机卡片

- 按主机类型分组 + **每台一张卡片**渲染（顶部仍复用 `grid` 汇总表 + `badge` 结论）。
- **不要再改回 17 列宽表**：实测 1670px 宽而正文只有 960px、`main{overflow:hidden}` 会把
  右半边（分区 / 未自启 / 应用）直接裁掉；多行清单还会把单行撑到 900px 以上。
- 卡片布局清单（`_HOST_CARD_ROWS` + `_HOST_CARD_WIDE`）**必须与 `_HOST_COLUMNS` 的 key 集合
  完全一致**——守卫用例 `tests/test_server_report_html.py::test_host_card_keys_match_columns`。
- 长清单（分区 / 应用 / 未自启）在渲染层折成「前 5 项 + 等 N 项」、全文进 `title`，
  行高因此有界。

### 数据库卡片

- 类 `.db-card` 与主机卡片**并列选择器**共用一段 CSS。
- 卡头：实例 / 类型 / 耗时 / 结论徽标。
- 网格按 `check.metrics` **自动铺排**（短指标两两并排、长值独占整行）——
  **不许硬编码指标清单**（`metrics` 是各 kind 自由拼的中文 key，写死清单会让新增指标
  从报告里静默消失；主机那份能写死是因为 `COLLECTION_COMMANDS` 是唯一权威清单）。
- 守卫：实例的每个 metric 都必须出现在报告里；
  `metrics["慢SQL"]` 只有以「明细不可得」开头时才允许渲染成"采不到"的说明
  （正常值「N 条」被当成故障就是假阳性）。

---

## 3. 详情区（`<details>`）

- 模块：`_wrap_details` + `_panel_summary_badge`。
- 有异常或预警的**自动 `open`**；全正常的**默认折叠**；summary 带 🔴/🟡/✅ + 条数。
- **一条例外：K8s 分区只在有 `fail` 时自动展开**（`_k8s_section`）。G5（事件/配额）
  一期只提示不判红，若"有黄标就弹开"，值班会因几条 Warning 事件习惯性忽略整个分区。
- **`<details>` 是 HTML5 原生标签，不需要 JS**（沙箱 iframe 预览不带 `allow-scripts`）；
  Qt 富文本忽略其语义、内容照常全显示——正合"预览要看全"。
- 打印时 `@media print` 强制展开。
- 板块 `<h2>` 标题**已由 summary 取代**，别再往详情区里补 `<h2>`。

### K8s 集群卡片

- 模块：`_k8s_section` / `_k8s_card` / `_k8s_group_rows` / `_k8s_findings_html`。
- 卡头：集群名 / `K8s <版本>` / 结论徽标（两态：异常 / 正常；G5 黄标时显示「需关注」）/
  KubeSphere 控制台链接（**配了才出现**）。
- 五组结论用 `<th>` + `<td>` 两列网格，**不新造 CSS 类**（报告样式是内联定稿的）；
  G5 那行注明「只提示、不计分」。
- findings 沿用「前 5 项 + 等 N 项、全文进 `title`」——K8s 的 findings 长度随集群状态变化，
  全量铺开会把日报撑成几十屏。

---

## 4. 入口与预览（Web 端）

四类报告都能在管理端直接看：

| 路由 | 权限 | 用途 |
| --- | --- | --- |
| `GET /runs/{id}/report/preview` | `VIEW_REPORTS` | 当前轮次报告 |
| `GET /projects/{id}/reports/{filename}/preview` | `VIEW_REPORTS` | 历史按日报告（认 `<项目名>_<日期>.html` 与 `<日期>.html`） |
| `GET /projects/{id}/monitoring/report/preview` | `VIEW_REPORTS` | 当前轮次（监控页入口） |
| `GET /projects/{id}/monitoring/weekly-report/preview` | `VIEW_REPORTS` | 周报 Excel 转表格预览 |

外壳 = 元信息 + 下载 / 返回 + **沙箱 iframe** 或 xlsx 转出的表格。

三条 HTML 内容路由加了 `?inline=1`（`Content-Disposition: inline` + CSP
`default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'` + `nosniff`），
**下载路径不变**。入口口径：

- **预览一律新窗口**（`target="_blank" rel="noopener"`；周报表单用 `formtarget`）；
- **下载留在当前窗口**——卡片上那个「查看报告」也必须指预览，别再指回下载路由。

历史报告列表：`GET /projects/{id}/reports` 列 `reports/<slug>/` 下**认得出日期**的报告
（`report_date_of()` 认 `<项目名>_<日期>.html` 与旧的 `<日期>.html`；每轮重建的
`..._run<id>.html` 不列——它挂在轮次详情页上）。
下载：`GET /projects/{id}/reports/{filename}` 按文件名下载，
**用户可控路径 ⇒ 一律走 `paths.contained_report_file()` 的包含性校验**。

审计：预览写 `preview_report` / `preview_weekly_report`，与下载分列；
**同一次浏览只留一条**（三条 HTML 预览页由 iframe 那次 `?inline=1` 请求记，周报预览页自己记）。

---

## 5. 沙箱与脚本策略

iframe `sandbox` **不带 `allow-scripts`** + inline 响应的 `default-src 'none'`：
**历史按日报告是磁盘上的任意 HTML**（桌面端拷入 / 手工丢入），这是刻意的安全边界。
依赖脚本或外链图片的旧报告在预览里会不完整，出口是"下载后本地打开"。

---

## 6. 报告预览（轮次详情）

详见 `web/routes_inspection.py`；改动预览布局前先把 `test_server_routes_inspection_preview.py`
跑一遍——它锁着 iframe 沙箱属性、CSP、`nosniff` 与审计写入次数。
