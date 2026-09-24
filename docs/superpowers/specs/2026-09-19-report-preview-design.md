# 巡检报告在管理端预览 —— 设计

> 日期：2026-09-19
> 范围：让四类报告在**服务端 UI 里直接看**，不必先下载再打开。
> 前置：四类报告的**下载**出口都已存在且已验证（轮次报告 `/runs/{id}/report`、历史按日报告
> `/projects/{id}/reports/{filename}`、主机监控报告 `/projects/{id}/monitoring/report`、
> 周巡检报告 `/projects/{id}/monitoring/weekly-report`）。本设计**不改**它们的下载语义。

---

## 0. 决策记录（逐条拍板）

| # | 问题 | 结论 |
| --- | --- | --- |
| 1 | 哪些报告要能预览 | **四类全要**：三类 HTML（轮次 / 历史按日 / 主机监控）+ **周报 xlsx**（服务端转 HTML 预览） |
| 2 | 预览的形态 | **应用内预览页**：带 IIMS 导航 + 报告元信息 + 「下载」按钮；HTML 用 iframe 内嵌，xlsx 转成表格直接放页面里 |
| 3 | xlsx 转 HTML 的忠实度 | **结构忠实**（合并单元格用 `rowspan/colspan` 还原、列宽按比例、表头加粗、空行不渲染）+ 页顶写明**近似预览** |
| 4 | 预览与审计 | **预览单独写审计**（新 action `preview_report` / `preview_weekly_report`），与下载区分开 |
| 5 | 实现方案 | **A：三个内容路由加 `?inline=1`**，预览页只做外壳 —— 可见性检查与路径包含性校验**只有一份** |

**两条实测事实决定了形状**（都自己验过）：

1. **我们自己生成的报告不含 `<script>` / `<img>` / 外链 / 内联事件属性**（只有 `<style>` 块与 `style=` 属性）
   ⇒ 可以用很紧的 CSP，`sandbox` 也不影响渲染效果。
2. **历史按日报告是磁盘上的任意 HTML** —— `list_archived_reports` 的文档明说"桌面端拷过来的就是这种"，
   也允许手工拷入 ⇒ **它里面可能有脚本**。预览等于把它放进我们的页面，这是本需求**唯一真正的风险点**，
   安全口径见 §6。

---

## 1. 内容服务：三个内容路由加 `inline` 参数

三个 HTML 内容路由各加一个查询参数 `inline: bool = Query(False)`：

| 路由 | 文件 |
| --- | --- |
| `GET /runs/{run_id}/report` | `iims_server/web/routes_inspection.py` |
| `GET /projects/{project_id}/reports/{filename}` | `iims_server/web/routes_inspection.py` |
| `GET /projects/{project_id}/monitoring/report` | `iims_server/web/routes_monitoring.py` |

| | `inline=False`（**现状，逐字不变**） | `inline=True`（预览用） |
| --- | --- | --- |
| `Content-Disposition` | `attachment; filename="<ascii 兜底>"; filename*=UTF-8''<quote(name)>` | `inline; filename="<ascii 兜底>"; filename*=UTF-8''<quote(name)>`（真名照给，便于"另存为"） |
| `Content-Security-Policy` | 不加（保持现状：下载后本地打开不该被我们的策略影响） | `default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'`（**刻意不给 `img-src`**：我们生成的报告里本来就没有图片，与 §6 的取舍一致——将来真要放图/外链，必须来这里显式放开，那正是我们要的摩擦） |
| `X-Content-Type-Options` | 不加 | `nosniff` |
| 审计 action | `download_report`（现状） | **`preview_report`** |

- **`inline=False` 的代码路径与响应头必须逐字保持现状** —— 既有下载用例（含"文件名带 `_run<id>`"、
  "重建的报告与落盘那份逐字节一致"、"路径穿越 404"）就是这条不变式的证据，**一条都不许改**。
- `inline=True` 时**审计 detail 形状与下载完全一致**（轮次报告 `{"kind": ..., "rebuilt": ...}`、
  归档报告 `{"kind": "archived", "rebuilt": False}`）——只换 `action`，不新增字段，避免两处口径漂移。
- `Content-Security-Policy` 里的 `frame-ancestors 'self'` 是**承重**的：既允许我们自己的预览页内嵌它，
  又阻止别的站点把它嵌进 iframe（点击劫持）。`style-src 'unsafe-inline'` 是必需的（报告全用内联样式）；
  **不给 `script-src`**，于是 `default-src 'none'` 覆盖它 ⇒ 归档报告里的脚本**即使被直接打开也不会执行**。

---

## 2. 四个预览页

都用同一个模板 `iims_server/web/templates/report_preview.html`（继承 `base.html`），
权限 `VIEW_REPORTS`（与下载一致），都是 **GET、无 `<form>`**：

| 预览页 | 元信息 | 正文 |
| --- | --- | --- |
| `GET /runs/{run_id}/report/preview` | 轮次号 / 项目 / 主视图 / 开始与完成时间 / 结论 | `<iframe sandbox src="/runs/{run_id}/report?inline=1">` |
| `GET /projects/{project_id}/reports/{filename}/preview` | 日期 / 文件名 / 大小 | iframe → `/projects/{p}/reports/{filename}?inline=1` |
| `GET /projects/{project_id}/monitoring/report/preview` | 主机台数 / 生成时间 | iframe → `/projects/{p}/monitoring/report?inline=1` |
| `GET /projects/{project_id}/monitoring/weekly-report/preview?week=` | 周区间 / 纳入台数 | **§3 转换出的表格**（不用 iframe）；「下载 Excel」→ `/projects/{p}/monitoring/weekly-report?week=...` |

- 模板由参数驱动：`iframe_url` **或** `sheets` 二选一，外加 `download_url` / `meta`（键值列表）/
  `note`（页顶那一句能力说明，见下）。
- 元信息里的「结论」= 轮次状态的**中文**（正常 / 异常 / 已停止 / 已跳过），不另算一遍。
- **iframe 必须带 `sandbox` 且不带 `allow-scripts` / `allow-same-origin`**（理由见 §6）。
- 历史报告预览页的**路径包含性校验复用 `_contained_report_file()`** —— 绝不另写一份（那是安全逻辑，
  复制一份等于下次只修一处）。
- **审计归属（防重复计数，必须照做）**：三条 HTML 预览页**自身不写任何审计** —— 报告字节是 iframe 那次
  `?inline=1` 请求发的，那里已经记了 `preview_report`；预览页只是个外壳。**只有**周报预览页自己写
  `preview_weekly_report`（表格是它渲染的，没有第二次请求）。
- 页顶能力说明：HTML 三条写 **「预览对脚本做了安全限制；要看原始效果请下载后本地打开」**；
  周报那条写 **「近似预览：不还原颜色、数字格式与换行；正式填报请下载 xlsx」**。

---

## 3. xlsx → HTML 转换契约

新模块 `iims_server/reporter/xlsx_preview.py`（**纯函数、不碰 DB**，与 `xlsx_weekly.render_weekly_workbook`
同一个包的边界）：

```python
def workbook_to_sheets(content: bytes) -> list[dict]:
    """把周报 xlsx 的字节转成可直接交给 Jinja 的表格结构。

    返回 ``[{"name": 工作表名, "columns": [宽度百分比, ...], "rows": [[cell, ...], ...]}]``；
    ``cell`` 是 ``{"text": str, "colspan": int, "rowspan": int, "header": bool, "align": str}``，
    被合并区覆盖的非左上格用 ``{"skip": True}`` 表示（模板里**不输出**该 ``<td>``）。
    """
```

规则（逐条定死）：

1. **合并区忠实还原**：`ws.merged_cells.ranges` → 左上格得 `colspan/rowspan`，其余格 `skip=True`。
   于是「报告摘要」的 `A1:H1`（大标题）、`C5:H5`（备注跨列）、`F9:H9`（处置建议跨列）都正确跨列，
   不会散成一格一格。
2. **表头判定数据驱动**：一整行里**非空格的字体全为 `bold`** ⇒ 该行 `header=True`
   （渲染成 `<th>`（沿用既有 `.table th` 的加粗与灰色字；**不加底色**——不为一个页面往 app.css 加规则））。
   **不写死行号** —— 模板一改行号就漂。
3. **列宽按模板比例**：读 `ws.column_dimensions[letter].width`，按该表总宽归一化成 `width: N%`；
   拿不到就给均分。
4. **空行不渲染**（整行无内容）；**不裁空列**（裁了会与表头错位）。
5. 数字与文本都**直接取 `cell.value` 的字符串形态**（我们的渲染器本来就把 `80%`、`1`、`0.5` 写成文本/数值），
   **不猜格式、不加千分位、不还原颜色**。
6. 空单元格输出空 `<td>`（不写占位符）。
7. 页顶固定一句：**「近似预览：不还原颜色、数字格式与换行；正式填报请下载 xlsx」**。
8. 防御性上限：单表超过 **500 行**时页顶提示"已渲染全部 N 行，建议下载后查看"
   （当前最大 61 台 × 14 列，正常触发不了；写它是为了将来数据量涨了不至于把页面卡死）。

---

## 4. 入口

| 位置 | 改动 |
| --- | --- |
| `templates/run_detail.html` | 「预览本轮报告」（主按钮）+ 现有「下载本轮报告（HTML）」（次按钮） |
| `templates/project_reports.html` | 每行操作列 `预览` / `下载` 并列；页面说明里"到那一轮的详情页**下载**"→「**预览或下载**」 |
| `templates/project_monitoring.html` | 「预览报告」+ 现有「下载报告」并列 |
| 周报表单（同页） | 一个 GET 表单**两个提交按钮**：`<button formaction=".../weekly-report/preview">预览</button>` 与 `<button formaction=".../weekly-report">下载 Excel</button>` —— `formaction` 覆盖 form 的 action 且**保留 `week` 字段**，不需要 JS |

**必须做的三处登记（缺一个就有守卫红）**：

1. `tests/test_server_projects_isolation.py` 的 `_PAGE_TEMPLATES` **加 4 条**（第 4 条的"响应体不含密文"
   扫描按这张表遍历，漏登记 = 给新页面留一个密文泄漏盲区），并把它里面写死的
   `assert len(pages) == len(_PAGE_TEMPLATES) == 26` 改成 **30**。
2. 同文件的 `_PAGES_EXCEPTIONS` **加 4 条**（键 = `_canonical_route(路径)`，值 = 中文理由）：
   预览页是**纯只读外壳**（只有 `<a>` 与 `<iframe>`，**没有任何 `<form>`**），所以不进 `PAGES`；
   理由照该 dict 既有四条的风格写（"它没有任何 `<form>` 可嵌…由 X 用例覆盖"）。
3. `iims_server/dao/audit.py` 的 `ACTION_LABELS` **加两行**：`"preview_report": "预览报告"`、
   `"preview_weekly_report": "预览周报"` —— `tests/test_server_audit_labels.py` 会**双向**扫
   （每个动作要有标签、且没有孤儿标签）。

---

## 5. 错误处理与降级

| 情况 | 行为 |
| --- | --- |
| 该轮次没有报告（已停止 / 执行失败） | 预览页与下载路由**同口径**：404 + 中文原因「该轮次没有报告（已停止或执行失败）」；预览页不另造一套错误语义 |
| 归档文件不存在 / 路径越界 / 非普通文件 | **404**（复用 `_contained_report_file` 的判定，不另写） |
| xlsx 模板缺失 / `openpyxl` 读不回 | 与下载一致：**500 + 中文原因**（不是空白预览页）；日志里有完整原因 |
| 归档文件其实不是 HTML（二进制/其它） | 照常以 `text/html` + `nosniff` 发出，浏览器自行处理 —— **不猜内容类型**（与下载路径行为一致） |
| 报告很大（61 台 ≈ 几百 KB） | iframe 直接渲染，**不做分页/懒加载**（YAGNI） |
| 周报某一周无数据 | 照常出表格（§3 的"无数据"在报告内容里已如实写明），预览页不特殊处理 |

---

## 6. 安全口径（本需求的核心）

| 风险 | 处置 | 为什么这样够 |
| --- | --- | --- |
| 归档报告里的**脚本**在我们的域里执行（能带会话同源发请求） | iframe 一律 `<iframe sandbox src="...">`，**不给** `allow-scripts`、**不给** `allow-same-origin` | 脚本根本不执行；即使被直接打开（不走 iframe），`inline` 响应的 CSP `default-src 'none'` 也会拦住脚本 |
| 别的站点把我们的报告**嵌进 iframe**（点击劫持） | `inline` 响应带 `frame-ancestors 'self'` | 只允许我们自己的预览页内嵌 |
| 内容类型嗅探把非 HTML 当脚本/HTML 执行 | `X-Content-Type-Options: nosniff` | 按声明类型处理 |
| 归档报告路径越界读任意文件 | 复用 `_contained_report_file()`（**单一实现**） | 越界/不存在/非普通文件一律 404，不泄露路径细节 |
| 越权看报告 | 四个预览页与三个 `?inline=1` 都走既有 `VIEW_REPORTS` 依赖 | 与下载同一门槛，不新增权限面 |

**代价（必须接受并写在预览页上）**：依赖脚本或外链图片的**旧归档报告**在预览里会不完整 ——
这是我们主动选择的安全边界，不是 bug；出口是"下载后本地打开"。

---

## 7. 测试策略

新增 `tests/test_server_report_preview.py`：

- **四个预览页 200** + 外壳正确：轮次号 / 日期 / 周区间等元信息在位；「下载」链接指向**正确的**
  下载路由（周报那条要**带上同一个 `week`**）。
- **安全回归守卫（承重）**：预览页里的 iframe 必须带 `sandbox`，且整段 HTML **不含 `allow-scripts`**
  —— 这条是本次唯一"改错了会静默降级安全"的地方，写成显式断言。
- **`inline` 的两种形态**：`?inline=1` → `Content-Disposition: inline` + CSP 含 `default-src 'none'`
  + `nosniff`；**不带参数时逐字仍是 `attachment`**（把"下载路径没被改动"钉死）。
- **审计不重不漏**：`?inline=1` 只写 `preview_report`、不带参数只写 `download_report`、
  **两条不会同时出现**；xlsx 预览页写 `preview_weekly_report`、其下载仍写 `download_weekly_report`。
- **权限**：普通用户（无项目角色）→ 四个预览页与三个 `?inline=1` **全部 404**。
- **路径穿越**：`/projects/{p}/reports/..%2F..%2Fsecret.key/preview` → 404。
- **xlsx 转换单测**（`workbook_to_sheets`）：
  - 输入用**真跑一遍 `render_weekly_workbook` 的产物**（不自造 xlsx，否则测的是"我以为的形状"）；
  - 断言 `报告摘要!A1` 那一格 `colspan == 8`（`A1:H1`）、`C5` 起 `colspan == 6`（`C5:H5`）；
  - 断言空行未被渲染、表头行的 `header` 为真、列宽百分比之和约为 100。
- **既有用例全绿**：`tests/test_server_inspection.py` / `tests/test_server_report_merge.py` 里
  所有下载断言保持不变（这是 `inline=False` 路径未被改动的证据）。
- **登记类守卫**：`ACTION_LABELS` 的两条新标签、`_PAGE_TEMPLATES` 的 4 条新登记
  （由既有守卫自动覆盖，不需要新写）。
- **浏览器车道不扩**（`docs/superpowers/specs/2026-09-18-browser-automation-testing-design.md` §8
  明确"不扩范围"）；但实施完成后**手工**在真服务上点一次四个预览入口。

---

## 8. 明确不做（YAGNI）

- 报告内**搜索 / 目录 / 导出 PDF**；预览页的**对外分享链接**（不新增分享语义）。
- **改动报告 HTML 本身**（不加我们的导航/目录——预览页外壳已经承担导航）。
- **删掉下载入口**（预览不替代下载：周报要填 Excel，轮次报告要归档）。
- 历史报告的**删除 / 清理**；**缩略图**预览；预览页的**收藏/最近查看**。
- 改**桌面端**（v1.0 冻结，它已有 `ReportPreviewDialog`）。

---

## 9. 影响面清单与实施顺序

**新增**
`iims_server/reporter/xlsx_preview.py` · `iims_server/web/templates/report_preview.html` ·
`tests/test_server_report_preview.py`

**修改**
`iims_server/web/routes_inspection.py`（2 个内容路由加 `inline` + 2 个预览页）·
`iims_server/web/routes_monitoring.py`（1 个内容路由加 `inline` + 2 个预览页）·
`iims_server/dao/audit.py`（2 条标签）· `templates/run_detail.html` · `templates/project_reports.html` ·
`templates/project_monitoring.html` · `tests/test_server_projects_isolation.py`（`_PAGE_TEMPLATES` 26→30
+ `_PAGES_EXCEPTIONS` 4 条）· `AGENTS.md` §3/§4（报告预览口径）

**实施顺序**
1. `xlsx_preview.py` + 它的单测（纯函数，先钉结构契约）。
2. 三个内容路由加 `inline` + 审计切换 + 预览页路由与模板（先跑通轮次报告那一条链路）。
3. 历史报告 / 主机监控 / 周报三条预览页。
4. 四个入口 + 三处登记（`_PAGE_TEMPLATES` / `_PAGES_EXCEPTIONS` / `ACTION_LABELS`）。
5. 文档同步（`AGENTS.md`）+ 整轮验证（默认套件 / 冒烟 / 浏览器车道全绿）。
