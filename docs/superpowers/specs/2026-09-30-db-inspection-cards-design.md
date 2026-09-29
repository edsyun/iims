# 数据库巡检结果改卡片展示 设计

- 日期：2026-09-30
- 主题：巡检日报的「数据库巡检」分区由 7 列明细表改为「汇总表 + 每实例一张卡片」
- 状态：设计已确认，待实施
- 关联：[数据库巡检设计](../../2026-09-11-database-metrics-monitoring-design.md) §6 指标口径 / §10 界面

---

## 1. 背景与目标

现在「数据库巡检」分区的明细是 7 列表格：`实例 | 类型 | 版本 | 结论 | 耗时(ms) | 关键指标 | 说明`。
其中「关键指标」把**一个实例的全部指标**用 ` · ` 拼在一个 cell 里
（`_db_metrics_text`），MySQL 一实例现在有 8–12 个指标（版本 / 连接数使用率 / 缓冲池占用 /
运行时长 / 数据容量 / 慢SQL / 慢查询计数 / 慢查询5分钟增量 / 主从三项），
实测该 cell 会占掉整行并挤压「说明」列——**读起来像一段没有结构的散文**。

**目标**：把每个实例渲染成一张卡片（卡头给结论，网格给指标），让"哪个实例、什么结论、
各指标多少"一眼可读；口径与数据一律不变。

**非目标**：
- 不改采集口径、阈值、`metrics` 的 key/值；
- 不动 HTTP 分区、主机分区、慢 SQL 分区、桌面端表格；
- 不引入脚本/外链资源（报告要能在沙箱 iframe 与微信/飞书里离线打开）。

## 2. 方案

### 2.1 分区结构（不变的部分）

```
<h2>数据库巡检</h2>
  汇总表（class="grid summary"）：系统 | 实例数 | 正常 | 异常 | 容量预警（多系统时补「合计」行）
  每个系统：
    <h3 class="sys-title">系统名<span class="sys-stats">共 N 实例 · 正常 … </span></h3>
    <div class="db-cards"> …每实例一张卡片… </div>
```

汇总表与系统小标题**原样保留**：跨系统横向对比只有它给得出来。

### 2.2 卡片（新）

```html
<section class="db-card db-ok|db-warn|db-fail">
  <div class="db-head">
    <span class="db-name">订单库</span>            <!-- app_of(实例名)：去系统前缀 -->
    <span class="db-kind">MySQL</span>             <!-- KIND_LABELS 中文名 -->
    <span class="db-elapsed">12ms</span>
    <span class="badge badge-ok|badge-warn|badge-fail">正常|容量预警|异常</span>
  </div>
  <table class="db-metrics"><tbody>
    <tr><th>连接数使用率</th><td>42/100（42%）</td><th>数据容量</th><td>3.2 GB</td></tr>
    <tr class="dm-wide"><th>慢SQL</th><td colspan="3">明细不可得（digest 表已满，已折叠 2616 条）</td></tr>
  </tbody></table>
  <ul class="db-notes"><li>…容量预警 / 异常说明…</li></ul>   <!-- 无内容时整块不渲染 -->
</section>
```

- **配色**：`db-ok` 绿、`db-warn` 黄（容量预警）、`db-fail` 红（未采集/异常）——
  判据仍走 `_db_row_class`（`fail` → fail；有 `warnings` → warn；否则 ok），**口径不变**。
- **徽标文案**：`正常` / `容量预警` / `异常`（表格时代的「容量预警」只在汇总表里，卡片里要写清）。
- **版本在哪儿**：优先留在指标网格里——三种库的采集侧都会写 `metrics["版本"]`（MySQL / Redis /
  Doris 各一处 `metrics["版本"] = str(version)`），而 `DbCheck.version` 是同一事实的镜像字段。
  只有**网格里没有该键**时（旧数据 / 自造数据）才在卡头补一个 `<span class="db-version">`：
  同一事实不显示两遍，但也绝不静默丢掉（服务端重建报告的既有守卫断言版本必须出现）。
- **说明区**：`_db_notes` 的既有口径（容量预警始终保留；异常时追加 `messages`）不变，
  只是把 `<br>` 拼接改成 `<ul>` 逐条——原来拼在一格里的多行文字同样难读。

### 2.3 指标铺排规则（**不硬编码指标清单**）

主机卡片能写死 `_HOST_CARD_ROWS` / `_HOST_CARD_WIDE`，是因为 14 个 OS 指标有唯一权威清单
（`collector.COLLECTION_COMMANDS`）。数据库**不行**：`DbCheck.metrics` 是各 kind 自由拼的
中文 key（`iims/core/db_checkers.py` 按类型分派），AGENTS.md §3 明确要求"新增一种库不改报告层"。
所以卡片**按 `check.metrics` 的插入顺序自动铺排**：

1. **宽指标独占一行**：标签字符数 > `_DB_CARD_WIDE_LABEL`（7）或值字符数 > `_DB_CARD_WIDE_VALUE`（24）
   → `<tr class="dm-wide"><th>标签</th><td colspan="3">值</td></tr>`；
2. 其余窄指标**贪心两两并排**（每行两组「标签 值」，正好对上 CSS 的 14% + 36% 两列组）；
3. 行尾不足两组就留空，不补占位单元格；
4. `metrics` 为空（连不上）→ 网格一行 `未采集到指标`，说明区照实列出 `messages`。

**守卫**：实例的**每一个** `metrics` key（中文标签）与值都必须出现在卡片里——一个不漏
（这条替代了主机那种"布局清单恰好覆盖列清单"的守卫，因为这里没有固定清单可对）。

### 2.4 CSS 复用

卡片骨架与主机卡片**同一套规则**，选择器并列，不复制：

| 规则 | 选择器 |
| --- | --- |
| 卡片容器 / 卡片 / 三态左边框 | `.host-cards, .db-cards` / `.host-card, .db-card` / `.host-card.host-ok, .db-card.db-ok` … |
| 卡头 / 名称 / 次要文字 | `.host-head, .db-head` / `.host-ip, .db-name` / `.host-env, .db-kind, .db-elapsed` |
| 指标网格 / 标签 / 值 / 宽行 / 占位 | `.host-metrics, .db-metrics` … `tr.hm-wide td, tr.dm-wide td` |
| 说明列表（新增，仅 DB 用） | `.db-notes` / `.db-notes li` |

窄屏 `@media (max-width: 720px)` 的「标签 + 值竖排」规则同样把 `.db-metrics` 加进去。
`.host-*` 类名与主机卡片 markup **一个字都不动**（`tests/test_server_report_merge.py` 钉着它们）。

## 3. 边界与不变量

1. **口径零改动**：卡片只换展示形状；`metrics` / `warnings` / `messages` / `verdict` 的产生与含义不变。
2. **不硬编码指标清单**：新增一种数据库或新增一个指标，卡片自动多一格，报告层不用改。
3. **所有动态文本一律转义**：实例名、类型、版本、指标名与值、说明都过 `escape`。
4. **无脚本、无外链**：全文只靠 `title`（原生属性）与 CSS，保证沙箱 iframe 预览与离线转发可用。
5. **行高有界**：长值整行 + `word-break: break-word`，不把单行撑到 900px（主机卡片那次踩过的坑）。
6. **拿不到就不编**：空 metrics 显示「未采集到指标」，绝不用 0 冒充（AGENTS.md §4 第 3 条）。

## 4. 影响文件

| 文件 | 变更 |
| --- | --- |
| `iims/core/report.py` | 修改：新增 `_db_card` / `_db_card_rows` / `_db_cell_wide` 等；明细表渲染改为卡片；删除只服务表格的 `_db_metrics_text`；CSS 增加并列选择器与 `.db-*` 规则 |
| `tests/test_report.py` | 修改：7 列表头/`<td>` 断言改为卡片断言；新增「指标一个不漏」「宽值整行」「未采集卡片」「三态徽标」用例 |
| `scripts/smoke_ui.py` | 若断言了数据库明细表结构则同步（现状只断言"报告含数据库巡检分区"，预计不改） |
| `docs/2026-09-11-database-metrics-monitoring-design.md` | 修改：§10 界面补卡片口径 |
| `AGENTS.md` | 修改：§4 补一句「数据库卡片不得硬编码指标清单」 |

## 5. 测试策略

全部离线（AGENTS.md §2 第 2 条），沿用 `tests/test_report.py` 的 `_db_check` / `_db_report` 假数据：

| 用例 | 断言 |
| --- | --- |
| 分区结构 | 汇总表 5 个表头 + 各系统计数 + 多系统合计行**仍在**；明细表头（`<th>实例</th>`…`<th>说明</th>`）**不再出现** |
| 指标一个不漏 | 每张卡片的 metrics 里每个 key 的中文标签与值都在 html 里；`<section class="db-card` 数量 = 实例数 |
| 宽值整行 | 长值指标落在 `<tr class="dm-wide">`、窄指标两两并排 |
| 三态 | ok → `db-ok` + `badge-ok` 正常；有 warnings → `db-warn` + `容量预警`；连不上 → `db-fail` + `异常` + `未采集到指标` + messages 逐条 |
| 版本回退 | `metrics` 有「版本」→ 网格里出 `<th>版本</th>`、卡头不出 `db-version`；没有 → 卡头出且全文只出现一次 |
| 空 metrics | 网格显示「未采集到指标」，不出现 0 |
| 转义 | 实例名/说明里的 `<script>`、`<img onerror>` 必须被转义 |
| 主机不回归 | `tests/test_server_report_merge.py` 全部保持绿 |

### 5.1 顺带修复（同一提交内）

`report.py::_slow_sql_unavailable_note` 原先对**任何**非「无」的 `metrics["慢SQL"]` 值都当成
"采不到"渲染，于是正常的「1 条（最慢 5.2s · 近 7 天）」会被写成「请检查 performance_schema
配置」——把正常结论说成采集故障（与上一版设计「只有 `明细不可得（…）` 才出说明」的契约不符）。
收紧为**只认「明细不可得」前缀**，并加假阳性回归用例
（`test_render_html_slow_sql_note_only_for_unavailable_values`）。

## 6. 验收

```bash
.venv311/bin/python -m pytest tests/test_report.py tests/test_server_report_merge.py -q
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py
QT_QPA_PLATFORM=offscreen .venv311/bin/python scripts/smoke_ui.py
.venv311/bin/python scripts/smoke_server.py
```

并**生成一份样例报告**人工过目（含 MySQL/Redis/Doris 三态 + 超长指标值），确认：
一屏内看得清结论；长值不溢出容器；窄屏（720px 以下）标签与值竖排可读。
