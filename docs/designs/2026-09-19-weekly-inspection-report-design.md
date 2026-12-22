# 周巡检报告（Excel 导出）+ 主机阈值全站统一分档 —— 设计

> 日期：2026-09-19
> 范围：把 `原 docs/req/（2026-11-23 已撤销）零售终端平台巡检报告模板.xlsx` 落成**可导出的周巡检报告**，并把主机阈值从"单一 80%"改成**按容量分档的唯一口径**。
> 需求来源：`原 docs/req/（2026-11-23 已撤销）零售终端平台巡检报告模板.xlsx`（**已入库**，4 个工作表，是权威输入）。
> 设计期间另有一份填好的样例（`零售终端平台周巡检报告@20260918.xlsx`，报告日期 2026-09-18 周五）用于确认"模板里的每列该填什么、怎么措辞"——**它从未入库、且已在 2026-09-19 00:56 前后从工作区消失**，所以本 spec **不引用它**；从它读到的样例值已经落进 §3.4 的取数口径与文案模板里（`bad→高 / watch→中 / ok→低`、磁盘分档阈值那两行、建议文案）。若日后要复核，请向需求方索取。
> 前置：S1–S5 已落地（`host_metrics` 时序表、监控页、对比页、巡检执行器、历史报告页）。

---

## 0. 决策记录（逐条拍板，实施时不再回头讨论）

| # | 问题 | 结论 |
| --- | --- | --- |
| 1 | 「巡检详情」的内存/磁盘使用率是什么口径 | **本周峰值**（取窗口内峰值；**峰值出现的时刻不渲染**：用户给的模板没有该列，加列会偏离模板；要加须先改模板与 `make_weekly_template.py`） |
| 2 | 分档阈值放哪里 | **全站统一分档**：唯一来源落到 `iims/core/host_thresholds.py`，页面徽标/对比页红黄牌/HTML 报告/周报全读它 |
| 3 | 「关键服务未设开机自启」 | **新增第 14 个采集指标**：运行中但 `is-enabled` 明确为 `disabled` 的服务 |
| 4 | 「本周」窗口 | **上一个完整自然周**（周一 00:00 → 下周一 00:00，左闭右开） |
| 5 | 「本周处置跟踪」sheet | **自动生成事项行**（由风险行按主机展开），开始/完成日期、负责人、状态**留空**给人填 |
| 6 | 导出入口与权限 | **监控页按钮 + 可选周**（`?week=`），权限 `VIEW_REPORTS`，**按需生成、不落盘归档** |
| 7 | 实现方案 | **A：`openpyxl` 加载模板填充** + 阈值收口（方案 B 手写 xlsx / 方案 C 采集层也分档改名均已否决，见 §7） |

**两条硬约束决定了上面的形状**：

1. **`iims/core` 不许 import `iims_server`**（AGENTS.md §2 第 1 条），而 `core/report.py` 必须用分档结论 ⇒ 阈值唯一来源**只能**放 `iims/core/`，由 `iims_server` 单向引用。今天 `HOST_DISK_WARN_PERCENT` 在 `collector/ssh_collector.py`，方向是反的。
2. **模板把「>80%分区」与「磁盘阈值」分成两列** ⇒ `over_80_partitions` 保持**固定 80% 线的原始事实**语义不变，分档只发生在**结论层**。

---

## 1. 阈值口径收口

### 1.1 新模块 `iims/core/host_thresholds.py`

```python
MEMORY_WARN_PERCENT = 80          # 内存告警线（全站新增：此前没有任何内存阈值）
DISK_WATCH_PERCENT = 70           # 「警戒档」下限：与告警线之间 = watch
DISK_WARN_PERCENT = 80            # 磁盘告警线（常规主机）
DISK_LARGE_CAPACITY_TB = 1.0      # 大容量分界，判据是**根分区容量**（disk_capacity_tb）
DISK_WARN_PERCENT_LARGE = 85      # 大容量主机的磁盘告警线

def disk_warn_percent(capacity_tb: float | None) -> int: ...
def parse_partition_lines(text: str) -> tuple[list[tuple[str, float]], int]: ...
def host_verdict(summary: Mapping[str, Any] | None) -> HostVerdict: ...
```

`HostVerdict` 是 frozen dataclass：`kind ∈ {"ok","watch","bad","unknown"}`、`label`（中文短标签）、`detail`（命中的具体项，多项用「；」连接；无命中为空串），外加两个**结构化**命中类别元组 `bad: tuple[str, ...]` 与 `watch: tuple[str, ...]`（取值 `"memory"` / `"disk"` / `"inode"`）。

> 为什么要那两个元组：周报的「本周建议」要按"命中了内存还是磁盘"分派文案。只给 `label` + `detail`
> 的话，调用方就得**在 detail 里找字符串**才知道命中了什么，那等于把阈值规则抄了第二遍
> ——正是本设计要消灭的东西。给结构化类别后，调用方只做 `if "disk" in verdict.bad`。

**`disk_warn_percent`**：`capacity_tb > 1.0` → `85`；否则 → `80`；**容量缺失/非数值 → `80`**（宁多报不漏报），调用方在 detail 里注明「容量未知，按 80% 判」。

**`parse_partition_lines`**：`over_80_partitions` / `partition_usage` 存的是 `df -h` 的**整行**，形如
`/dev/mapper/ubuntu--vg-root 197G 152G 36G 81% /`。解析规则：
- 分区名 = `parts[0]`；
- 使用率 = **从左往右第一个以 `%` 结尾的字段**（去掉 `%` 转 float）——**不是** `parts[-1]`、也不假定固定列号；
- 列数不足 / 找不到 `%` 字段 → 该行算**畸形**，计入返回的畸形容数，**不猜值**。

> 为什么用"第一个 `%` 结尾的字段"：`df -h` 的挂载点可能含空格，取 `parts[-1]` 或 `parts[-2]` 都会错。现有 `reporter/html_report.py::_generate_partition_alerts` 正好用的 `parts[-1]`（**挂载点**当使用率显示），是本设计要修掉的真 bug。

**`host_verdict(summary)` 规则（按序判定，`bad > watch > ok`）**：

| 序 | 条件 | kind | label |
| --- | --- | --- | --- |
| 1 | `summary` 为空 / 一个指标都没有 | `unknown` | 未采集 |
| 2 | `memory_usage` ≥ `MEMORY_WARN_PERCENT` | `bad` | 内存告警 |
| 3 | `disk_usage`（根分区）≥ `disk_warn_percent(disk_capacity_tb)` | `bad` | 磁盘告警 |
| 4 | 任一分区使用率（`parse_partition_lines(over_80_partitions)`）≥ 该机分档阈值 | `bad` | 磁盘告警 |
| 5 | `memory_usage` 或 `disk_usage` ∈ `[DISK_WATCH_PERCENT, 告警线)` | `watch` | 容量警戒 |
| 6 | `inode_usage` ≥ `DISK_WARN_PERCENT`（inode 与容量无关，**固定 80**） | `watch` | inode 偏高 |
| 7 | 以上都不命中 | `ok` | 正常 |

- `detail` **列出全部命中项**（不丢信息），拼接顺序固定为「内存 → 磁盘(根分区) → 分区(按分区名) → inode」，保证同一份数据渲染两次逐字节一致（`test_rebuild_is_byte_identical_to_the_written_file` 依赖确定性）。
- `disk_usage` 与 `inode_usage` **只覆盖根分区**，口径必须照实写（AGENTS.md §4 第 6 条）；全分区由 `over_80_partitions` 表达。

### 1.2 收口到它的 7 处（"全站统一"的落点）

| 文件 | 现在 | 改成 |
| --- | --- | --- |
| `iims/core/report.py::_host_row_class` | 读 `host["over_threshold"]` | `host_verdict(host.get("summary"))`：`unknown → fail`（红）、`bad/watch → warn`（黄）、`ok → ok` |
| `iims_server/executor.py::collect_hosts_for_report` | 算出 `over_threshold` 并**落库** | **不再产出该字段**（派生状态不落库）；`ok`/`warn` 台数由 verdict 统计；`_over_threshold_partitions` 删除（解析逻辑搬去 `core.host_thresholds`） |
| `iims_server/web/routes_projects.py` | `"warn" if host.get("over_threshold")` | 用 verdict |
| `iims_server/web/routes_monitoring.py::_host_status` | 只看磁盘（`over_80_partitions` + `disk_usage` + `inode`），**无内存** | 用 verdict（**新增内存判定**），label/detail 直接取 verdict |
| `...::_compare_cell_kind` | 固定 80 的 `bad`/`warn` | 分档：`disk_usage` 按该机容量取线、`memory_usage` 用 80、`inode_usage` 用 80；**新增 70 警戒档黄牌** |
| `iims_server/reporter/html_report.py::_usage_class` | 写死 90/80 两档 | 收进阈值模块（内存/磁盘用各自口径与分档） |
| `...::_generate_partition_alerts` | `parts[-1]` 当使用率；标题写死"&gt;80%" | 用 `parse_partition_lines`（**修 bug**）；标题按分档口径措辞 |

**`executor` 侧为什么"不落库"**：主机快照今天把 `hosts`（含 `over_threshold`）整段 `json.dumps` 进 `item_result.detail`（`store_run_results`）。verdict 是**纯函数**且渲染时随时可算，落库会引入"派生状态与原始数据不一致"的可能，并且会让"落盘那份"与"从 DB 重建的那份"有分叉风险。旧快照里多出来的 `over_threshold` 键**无害**（不再被读）。

**`collector/ssh_collector.py::HOST_DISK_WARN_PERCENT`**：改为
`HOST_DISK_WARN_PERCENT = host_thresholds.DISK_WARN_PERCENT` 的**别名**（采集命令里的 `>80` 与既有 import / 测试不动），定义处从此唯一在 `core`。AGENTS.md §4 里"只在一处"的措辞改成指向 `iims/core/host_thresholds.py`。

### 1.3 行为变更（必须写进变更说明与文档）

1. **>1T 主机在 80~84% 不再告警**（页面徽标、对比页红黄牌、HTML 报告的行配色都会变）。
2. **内存 80% 成为可见告警、70~80% 成为黄色警戒档**（此前全站没有内存阈值）。
3. **对比页/列表页的黄色会比现在多**（警戒档 70 起）。
4. `host_detail.html` 的 `threshold=` 参数是**死参数**（模板没用它），随收口一并删除；`host_compare.html` / `project_monitoring.html` 的"阈值 {{ threshold }}%"文案改成静态的分档说明（>1T→85%、其余→80%、70% 起警戒）。

---

## 2. 第 14 个采集指标：未设开机自启

`iims_server/collector/ssh_collector.py` 的 `COLLECTION_COMMANDS` 追加（插在 `deployed_apps` 之后，采集顺序 = 展示顺序）：

```
name="autostart_missing"  label="未设开机自启"  is_numeric=False  allow_empty=True
command:
  systemctl list-units --type=service --state=running --no-legend \
    | awk '{print $1}' \
    | while read -r u; do [ "$(systemctl is-enabled "$u" 2>/dev/null)" = disabled ] && echo "$u"; done; true
```

**末尾那个 `; true` 是承重的，不许省**：采集层"成败看**退出码**，不看 stderr"（本模块 docstring 第 3 条）。`while read … done` 的退出码是**循环体最后一次执行**的状态 —— 最后一台服务恰好不是 `disabled` 时整条命令返回非 0，于是**健康主机会被判成采集失败**（还是随机复现的那种）。`; true` 让"没有未自启服务"这条正常路径稳定返回 0；有输出时照样把服务名交给采集层。

**口径（必须写进模块 docstring 与监控页文案）**：只统计**当前运行中且 `systemctl is-enabled` 明确输出 `disabled`** 的服务。`static` / `indirect` / `generated` / `alias` **不算** —— 它们没有 `[Install]` 段，`systemctl enable` 本身不适用，算进去会造出成片假告警。

- 命令用 POSIX sh（管道 + `while read`），**不用临时文件、不用进程替换**（`exec_command` 的执行环境不保证 bash）。
- `allow_empty=True`：健康主机输出为空是**结果**不是错误（与 `over_80_partitions` 同一条口径）。
- **总指标数自动变 14**：`iims_server/host_collect.py::TOTAL_METRICS = len(COLLECTION_COMMANDS)` 是派生的，不用改。
- **`iims/core/report.py::_HOST_COLUMNS` 是手写清单**（`core` 不能 import `iims_server`）⇒ 必须手工加一列 `("autostart_missing", "未设开机自启")`，并**补一条漂移守卫测试**：两份清单的 `name` 集合必须相等（目前全仓没有这条守卫，正是会漂移的时刻）。
- 顺手把散文里的「13 个指标」改成「14 个」：`ssh_collector` docstring、`host_collect` docstring、`routes_monitoring` docstring、`project_monitoring.html`、`_run_status_macro.html`、`routes_projects` docstring、`AGENTS.md` §4；`tests/test_server_host_collect.py` 与 `tests/test_server_inspection.py` 里写死的 `13` 改成从 `TOTAL_METRICS` 派生。

---

## 3. 周报数据装配（新模块 `iims_server/weekly_report.py`）

### 3.1 窗口

```python
@dataclass(frozen=True)
class WeeklyWindow:
    monday: date        # 该周周一（本地时区）
    start: str          # now_text 口径，含偏移；左闭
    end: str            # 下周一 00:00；右开
    label: str          # "2026-09-07 ~ 2026-09-13"（报告头照抄这个）

def resolve_week(raw: str | None, *, now: datetime | None = None) -> WeeklyWindow
```

- 缺省 / 解析失败 / 越界 → **上一个完整自然周**（相对 `now`；`now` 只为测试确定性），**不 422**（与 `?sort=`、`?days=` 同一条"收口而不是 422"的原则）。
- `?week=YYYY-MM-DD` 取该日期**所在周**，归一化到周一。
- 报告头永远写 `label` 这个**具体区间**，不写含糊的"本周"。
- 窗口比较沿用既有字符串比较口径（`collected_at` 一律 `models.now_text()`：本地时区、秒精度、**一定带偏移**），与 `host_monitor.list_metrics` 完全一致。

### 3.2 新增 DAO（`iims_server/dao/host_monitor.py`）

两个都**`scope` 是第一个位置参数、没有默认值**（过 §2 第 9 条的 DAO 守卫），窗口**左闭右开**：

```python
def weekly_peaks(scope, conn, project_id, metric, start, end) -> dict[str, MetricPeak]
def weekly_latest(scope, conn, project_id, metrics, start, end) -> dict[str, dict[str, MetricInfo]]
```

`weekly_peaks` 用窗口函数取每台主机的峰值（**并列取最早出现的时刻**，保证确定性）：

```sql
SELECT ip, value, collected_at FROM (
  SELECT ip, value, collected_at,
         ROW_NUMBER() OVER (PARTITION BY ip
                            ORDER BY value DESC, collected_at ASC, id ASC) AS rn
    FROM host_metrics
   WHERE scope = ? AND metric = ? AND collected_at >= ? AND collected_at < ?
) WHERE rn = 1
```

`weekly_latest` 同理（`PARTITION BY ip, metric ORDER BY collected_at DESC, id DESC`，与 `list_metrics` 的破并列口径一致）。

### 3.3 取数口径（逐条定死）

| 指标 | 口径 |
| --- | --- |
| `memory_usage` / `disk_usage` | 取窗口内**峰值**（**峰值出现的时刻不渲染**：用户给的模板没有该列，加列会偏离模板；要加须先改模板与 `make_weekly_template.py`） |
| `system_type` / `deployed_apps` / `autostart_missing` / `over_80_partitions` | 窗口内**最新一次**（文本/清单类没有"峰值"概念） |
| `cpu_cores` / `memory_capacity_gb` / `disk_capacity_tb` | 窗口内**最新一次**（容量周内基本不变） |

**数据边界**：只统计**已启用**主机（与"停用不纳入巡检范围"一致）；窗口内**没采到**指标的主机**仍然出行**，值显示「未采集」——"这台机器这周没数据"本身就是要看见的信息（与对比页同一原则）。

### 3.4 `build_weekly_report(scope, conn, project, *, window) -> WeeklyReport`

```python
@dataclass(frozen=True)
class WeeklyReport:
    window: WeeklyWindow
    assets: dict        # {"total":n, "by_type":{...}, "by_environment":{...}}
    hosts: list[dict]   # 详情表一行一条，列序与模板一致
    anomalies: list[dict]  # 摘要「二、本周巡检异常汇总」的 5 行
    conclusion: str     # 摘要「三、本周总体结论」段落
    risks: list[dict]   # 风险预判与建议
    followups: list[dict]  # 本周处置跟踪（只有事项，其余留空）
```

**「报告摘要」**：资产总览 = 已启用主机总数 + 按 `host_assets.type` 计数 + 按 `environment` 分布（**行数动态**，模板里的"示例站点机房/腾讯云"只是样例值）；异常汇总 5 行由主机行聚合（异常数 = 命中台数、严重主机示例最多 3 台 + 「等」、风险等级 高/中/—、处置建议固定文案）；总体结论 = 由数据拼的模板段落（内存/磁盘/自启三句 + 本周工作重心），**窗口内没数据就写「本周未采集到指标」**。

**「巡检详情」**：列序与模板逐列一致：序号 / IP / 环境 / 系统 / 部署应用 / CPU(核) / RAM(GB) / DISK(GB) / 内存使用率 / 磁盘使用率 / >80%分区 / 磁盘阈值 / 风险等级 / 本周建议。
- 风险等级：`bad → 高`、`watch → 中`、`ok → 低`、**未采集 → 「未知」**；
- 未采集行的建议：**「本周未采集到指标，请检查采集凭据/主机可达性」**；
- 本周建议由 verdict + 自启清单规则化拼出（多条件用「;」连接），例：
  - 磁盘 bad → `磁盘告警(阈值 {t}%):清理旧日志/镜像/binlog,评估根分区扩容`
  - 内存 bad → `内存告警(≥80%):排查内存泄漏,评估扩容`
  - watch → `{内存|磁盘}警戒({v}%):本周完成清理/优化,下周观察`
  - 自启非空 → `关键服务未设开机自启:{服务列表},需 3 个工作日内整改`
  - ok → `资源使用正常,保持当前巡检频次`
- **刻意偏离模板**：样例把未采集主机的风险等级写成「低」并配"资源使用正常"，那是敷衍；本设计按诚实口径写成「未知」+ 未采集建议，并在 `docs/dev/` 里注明这处偏离。

**「风险预判与建议」**：只放**由数据推出来的**风险行（磁盘≥分档线、70~线警戒、自启未整改、窗口内未采集主机）；模板里「阈值口径变更说明」那种人工背景行**不自动生成**（不编造）。

**「本周处置跟踪」**：由风险行按主机展开成「处置事项」行（IP / IP 组 + 事项文案），开始日期 / 完成日期 / 负责人 / 状态**留空**。

---

## 4. xlsx 生成与下载

### 4.1 渲染模块 `iims_server/reporter/xlsx_weekly.py`

```python
TEMPLATE_PATH = Path(__file__).parent / "templates" / "weekly_report_template.xlsx"

def render_weekly_workbook(report: WeeklyReport) -> bytes
```

`load_workbook(TEMPLATE_PATH)` → 填 4 个工作表 → `save(BytesIO())` → `.getvalue()`。

**刻意只做渲染、不碰 DB**：保持 `reporter/` 现有边界（`html_report.generate_monitoring_report(project_id, host_summaries)` 也是纯渲染，装配在 `iims_server/weekly_report.py`）。

**模板资源**：入库的是**清理过的派生版**，不是需求原件 —— `iims_server/reporter/templates/weekly_report_template.xlsx` 由 `原 docs/req/（2026-11-23 已撤销）零售终端平台巡检报告模板.xlsx` 复制后**一次性清理**而成：保留 4 个工作表的表头、字体/列宽/合并等全部样式，以及每个动态表的**恰好一行空样式样板行**，删掉样例的 61 行主机数据与示例文案。为什么必须清理：渲染器的动态行机制就是"克隆样板行"，留着样例数据会让"哪些是模板、哪些是渲染结果"分不清，也容易把样例值漏进真实报告。派生关系写进 `xlsx_weekly.py` 的模块 docstring（xlsx 里写不了注释）。`docs/` 不进 wheel，所以必须复制。

```toml
[tool.setuptools.package-data]
"iims_server.reporter" = ["templates/*.xlsx"]
```

（`iims_server.reporter` 已在 `packages` 里，只缺 package-data。）

**动态行数 —— 本设计最容易做错的地方**：
- 模板每个动态表只有**一行样式样板行**；实际主机数/风险数/事项数不同 ⇒ 先克隆出 N 行，再把值写进去；实际行数为 0 时删掉样板行。
- `openpyxl.insert_rows()` **不复制样式**。做法：插行后把样板行的 `cell._style`（`copy()`）、行高刷到新行的每个单元格，并**重建该表的合并单元格**（模板 sheet1 有 18 处 `mergeCell`，数据区行数变化后 `F13:H13` 这类合并必须跟着走）。
- 单测必须**读回校验**：`load_workbook(BytesIO(渲染结果))` 断言单元格值与「克隆行样式 == 样板行样式」（字体/边框/对齐）。

### 4.2 路由与入口

- `GET /projects/{project_id}/monitoring/weekly-report`，权限 `_REQUIRE_VIEW`（= `VIEW_REPORTS`），`?week=` 可选。
- 响应：`Response(content=..., media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")`，`Content-Disposition` 用 **ASCII 兜底 + RFC 5987 UTF-8 真名**（复用 `routes_inspection` 里那套；中文名直接塞 `filename="..."` 会 `UnicodeEncodeError`）。文件名 `周巡检报告_<项目名>_<周一日期>.xlsx`，项目名过 `core.report.safe_name_component()`。
- 入口：`project_monitoring.html` 加一个 **GET 表单**：「导出周报（Excel）」按钮 + 可选 `<input type="date" name="week">`（留空 = 默认上一个完整自然周）。
- **下载审计**：与既有报告下载一致，记一条 `download_weekly_report`（`object_type="project"`、`detail` 只记周区间与台数，**不记 IP 明细**）；`action=` 一律**字面量**（`test_server_audit_labels` 的 AST 守卫会拦非字面量）。

---

## 5. 错误处理与诚实降级

| 情况 | 行为 |
| --- | --- |
| 窗口内零数据 | 周报照常生成，各表如实写「本周未采集到指标」；**不报错、不下空文件、不假装正常** |
| 项目零台已启用主机 | 详情表在表头下插**一行灰字说明**（「本项目没有已启用的主机」），不留一片空白让人猜 |
| `?week=` 非法/越界 | 回落默认周，不 422；报告头写**实际**区间 |
| 容量缺失 | 按更严的 80% 判（宁多报不漏报），该行阈值/建议注明「容量未知，按 80% 判」 |
| 单个 `df` 行畸形 | 跳过该行，不影响其它行/其它主机（单向降级），摘要注明「N 个分区行无法解析」 |
| 峰值并列 | 取**最早**出现时刻（确定性：同一份数据导出两次逐字节一致） |
| 模板缺失（打包漏 package-data） | **明确的中文错误 + 日志**，绝不 200 一个坏文件 |
| 本机未装 `openpyxl`（依赖漏装） | 中文错误提示 `未安装 openpyxl，请先安装：pip install "iims-server[server]"`，与查询驱动缺失同一条口径 |

---

## 6. 测试策略

**新增**
- `tests/test_core_host_thresholds.py`：分档边界（整 1.0TB / 999GB / 缺容量 / 非数值）、70/80/85 三档边界、`bad > watch > ok` 优先级、多项 `detail` 拼接顺序、`parse_partition_lines` —— 其中**专门一条钉「挂载点不是使用率」**（`parts[-1]` bug 的回归）。
- `tests/test_server_weekly_report.py`：窗口归一到周一（跨月/跨年）、默认取上一个完整自然周、`?week=` 非法回落、峰值取数（含**并列取最早**）、窗口内无数据 → 未采集、**未采集风险等级 = 未知**、摘要计数、风险行/处置行生成、0 主机说明行、模板缺失 → 中文错误、**xlsx 读回校验**（单元格值 + 新行样式 == 样板行）。
- **漂移守卫**：`iims/core/report.py::_HOST_COLUMNS` 的 `name` 集合 == `COLLECTION_COMMANDS` 的 `name` 集合（放在 `tests/test_server_report_merge.py`，那里已覆盖主机分区渲染）。

**更新既有**
- `tests/test_server_web_monitoring.py`：阈值文案、对比页分档黄牌、列表页内存告警、单机详情删掉死参数后的渲染。
- `tests/test_server_report_merge.py`：主机行 class 与 `ok/warn` 台数改为 verdict 口径；`over_threshold` 不再出现在快照里。
- `tests/test_server_ssh_collector.py`：14 个指标、新命令的解析、`HOST_DISK_WARN_PERCENT` 别名。
- `tests/test_server_host_collect.py` / `tests/test_server_inspection.py`：写死的 `13` 改为从 `TOTAL_METRICS` 派生。
- `tests/test_server_projects_isolation.py`：监控页新增的 `<form>` 要过页面清单与"不嵌套 form"扫描（它是 GET 表单，`PAGES`/`_PAGE_TEMPLATES` 按既有规则登记）。

**冒烟**：`scripts/smoke_server.py` 加一项「导出周报」——真 HTTP 断言 `200` + xlsx 的 MIME + 响应体以 `PK` 开头（zip 魔数）+ 附件名含 `.xlsx`。

**浏览器车道不扩**（`docs/designs/2026-09-18-browser-automation-testing-design.md` §8 明确不扩范围）；监控页新增的 GET 表单只需过既有扫描。

---

## 7. 明确不做（YAGNI）

- 周报**落盘归档**与历史周报列表（按需生成，不写 `reports/<slug>/`）。
- **CLI / cron** 出周报（`iims-server weekly-report`）。
- 从上周报告**继承**未完成项（处置跟踪闭环）。
- 采集命令**按容量分档改造**与 `over_80_partitions` **改名**（保持"80% 原始事实"语义；方案 C 已否决）。
- Excel 里放**趋势图**、**多项目合并**周报、邮件/飞书**推送**周报。
- 改 `report_date_of` / 历史报告页（xlsx 不进 `reports/`）。
- 改桌面端与 CLI 巡检（v1.0 冻结）。

---

## 8. 影响面清单

**新增**
`iims/core/host_thresholds.py` · `iims_server/weekly_report.py` · `iims_server/reporter/xlsx_weekly.py` · `iims_server/reporter/templates/weekly_report_template.xlsx` · `tests/test_core_host_thresholds.py` · `tests/test_server_weekly_report.py`

**修改**
`iims/core/report.py`（`_HOST_COLUMNS` + 一列、`_host_row_class`）· `iims_server/collector/ssh_collector.py`（第 14 指标、别名、散文 13→14）· `iims_server/host_collect.py`（散文）· `iims_server/executor.py`（`collect_hosts_for_report` 去 `over_threshold`、删 `_over_threshold_partitions`）· `iims_server/dao/host_monitor.py`（`weekly_peaks` / `weekly_latest`）· `iims_server/web/routes_monitoring.py`（`_host_status`、`_compare_cell_kind`、删除死参数、新路由）· `iims_server/web/routes_projects.py`（host 行 class、散文）· `iims_server/reporter/html_report.py`（`_usage_class`、`_generate_partition_alerts`）· `iims_server/web/templates/project_monitoring.html`（导出按钮 + 分档文案）· `host_compare.html`（分档文案）· `_run_status_macro.html`（13→14）· `pyproject.toml`（`openpyxl` 进 `[server]`、reporter 的 package-data）· `scripts/smoke_server.py`（一项）· 上述既有测试

**文档同步**
`AGENTS.md` §3（新模块）/§4（14 个指标、阈值唯一来源改指 `iims/core/host_thresholds.py`）· `docs/dev/testing.md`（新测试文件）· 本 spec · `原 docs/req/（2026-11-23 已撤销）` 里的模板与样例（需求原件，**不动**）。§6 的常用命令**不改**：本设计不新增 CLI 子命令（周报不做 CLI，见 §7）。

---

## 9. 实施顺序

1. `iims/core/host_thresholds.py` + `tests/test_core_host_thresholds.py`（纯函数，先钉边界与那个 bug 的回归）。
2. 收口 7 处消费点 + 更新既有测试（此时**全站已经是分档口径**，周报还没开始）。
3. 第 14 个采集指标 + 漂移守卫 + 散文 13→14 + 既有测试派生化。
4. DAO 两个窗口查询 + `iims_server/weekly_report.py` 装配 + `tests/test_server_weekly_report.py`（先只测装配，不碰 xlsx）。
5. `reporter/xlsx_weekly.py` + 模板资源 + package-data + 样式复制的读回单测。
6. 路由 + 监控页入口 + 审计 + 冒烟一项。
7. 文档同步（AGENTS.md / testing.md）。

**可以分两批判提交与验证**（本 spec 只此一份，但两个半边各自可独立验收）：

- **前半 1–3（阈值统一 + 第 14 个指标）**：验收 = 全量服务端套件绿 + 页面/HTML 报告/对比页显示分档口径 + 14 个指标采得到；此时**周报还不存在**，但"全站统一分档"这件事本身已经完整、可独立发布。
- **后半 4–7（周报导出）**：验收 = `tests/test_server_weekly_report.py` 绿 + 冒烟多一项 + 手工下载一份 xlsx 能打开且样式与模板一致。

这么分是因为前半是**行为变更**（改既有页面口径），后半是**纯新增**（一个新下载口）；万一前半要回滚，后半不该被一起拖下水。
