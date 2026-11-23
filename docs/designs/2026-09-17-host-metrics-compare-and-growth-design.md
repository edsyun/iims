# 主机监控：度量对比与增长率（设计 + 实施计划）

> 日期：2026-09-17
> 范围：`docs/req/主机监控Web界面-实施规划.md` §14 第 3 项的前两半——**7d/30d 增长率**与**多主机对比**。
> **不做**趋势预测（见 §5「为什么砍掉预测」）。
> 前置：S5 主机监控 + 主机启停/凭据下沉已提交（`5c2677e`）。

---

## 1. 现状与既有口径

- 数据已就绪：`host_metrics(scope, ip, metric, value, text_value, collected_at)`，索引
  `idx_metrics_scope_ip_time`。读接口 `host_monitor.list_metrics(scope, conn, project_id, ip, days, now=None)`
  （`collected_at DESC, id DESC`）、`get_metrics_summary`、`latest_collected_at`。
- 详情页已经有趋势部分：`routes_monitoring.py` 的 `_TREND_METRICS = (cpu_usage, memory_usage, disk_usage)`、
  `_sparkline()`、`_trends()`，以及"**数据点不足（少于 2 次采集）画不出趋势**"的诚实降级。
- **既有口径（必须遵守）**：`docs/2026-09-11-database-metrics-monitoring-design.md:24` 明确
  「指标范围：仅可用性 + 基础容量，**不做性能趋势**、告警规则引擎」；趋势留存与基线对比列在该文档
  §459 的**后续工作**里。=> 本次只做**对已采数据的呈现**，不引入新的存储、新的采集、新的阈值。

## 2. 设计

### 2.1 增长率（挂在主机详情页）

在现有"趋势"卡片里，为**数值指标**加一列"较窗口起点"：

- 数据源：路由已经把窗口内的行**透视**成 `snapshots`（按 `collected_at` 分组），取
  **窗口内最早**与**最新**两次快照即可算——不额外查库。
- 口径：`增长 = 最新值 - 最早值`（**绝对差**），并给出百分比 `(最新-最早)/最早*100%`；
  **`最早` 为 0 或缺失时不显示百分比**（除零/无意义），只显示绝对差。
- **只在窗口内 ≥2 次采集时才显示**；否则显示「数据不足（窗口内只有 1 次采集）」——与现有
  「数据点不足画不出趋势」同一条诚实降级原则。
- 反向增长（数值下降）按负数显示，不取绝对值（磁盘使用率下降是好事，要看得出来）。
- 只对**数值**指标做（5 个文本指标没有"增长率"的概念）。

### 2.2 多主机对比（新页面 `/projects/{project_id}/monitoring/compare`）

- 权限 `require_project(VIEW_REPORTS)`；只读，无 POST，因此**不进**写路由清单。
- 数据：每台**启用**主机一行，列 = 关键数值指标：
  `disk_usage` / `inode_usage` / `cpu_usage` / `memory_usage` / `memory_capacity_gb` / `disk_capacity_tb`
  （标签一律取自 `COLLECTION_COMMANDS`，不手抄第二份清单）。
- 停用主机**不出现**（与"停用不纳入巡检范围"一致）；无指标的主机**仍出现**但显示「未采集」
  ——"这台机器从没采过"本身就是需要看见的信息。
- 排序：按 `disk_usage` 降序（最该看的排最前），无指标的排最后；提供按其它列排序的链接
  （`?sort=<metric>`，**闭集合**，未知值回落到默认，不反射）。
- 红黄牌复用**同一个阈值**来源（页面与采集命令同源）。
  **2026-09-19 更新**：阈值已收口到 `iims/core/host_thresholds.py` 并**按容量分档**
  （>1T 主机 85%、其余 80%，70% 起算黄牌；内存 80%、inode 固定 80），对比页改调
  `disk_warn_percent()`，`_compare_cell_kind` 签名多了"该行指标摘"参数；
  `HOST_DISK_WARN_PERCENT` 保留为同名别名。详见 `AGENTS.md` §4 与
  `docs/superpowers/specs/2026-09-19-weekly-inspection-report-design.md` §1。
- 列表页加一个「对比全部主机」入口链接。

### 2.3 不引入的东西（YAGNI）

不做新表/新列/新迁移；不做新阈值；不做新采集；不改报告口径；不再加折线图（对比用表格，
表格在"找出哪台最危险"这件事上比一堆小图更有效）。

## 3. 文件与接口

| 文件 | 变更 |
| --- | --- |
| `iims_server/web/routes_monitoring.py` | 新增 `_compare_page` 辅助与 GET `/compare` 路由；详情页上下文加 `growth`；`_growth()` 纯函数 |
| `iims_server/web/templates/host_compare.html` | **新建**：对比表（复用 `.table` / `.tag` / `.mono` / `.ok-text` / `.warn-text` / `.fail-text` / `.muted`） |
| `iims_server/web/templates/host_detail.html` | 趋势卡片加"较窗口起点"一列/一行 |
| `iims_server/web/templates/project_monitoring.html` | 加「对比全部主机」入口 |
| `tests/test_server_web_monitoring.py` | 增长率与对比页的用例 |
| `tests/test_server_projects_isolation.py` | `PAGES` / `_PAGE_TEMPLATES` 登记新页面（它渲染 `<form>` 吗？**不渲染** → 只进 `_PAGE_TEMPLATES`，不进 `PAGES`） |

`_growth(snapshots_asc, metric) -> dict | None`：纯函数，输入时间升序的快照列表，
输出 `{"first":…, "last":…, "delta":…, "percent":…|None}`，不足 2 点返回 `None`。
放在 `_sparkline` 旁边（同一类"把序列算成展示数据"的纯函数）。

## 4. 测试

- **纯函数**：`_growth` 的 5 种情况——<2 点返回 None；正增长；负增长；`first == 0` 时 `percent is None`
  但 `delta` 正确；窗口内非连续（中间采集失败导致缺值）时仍取首尾两个**有该指标**的点。
- **详情页**：只有 1 次采集 → 出现「数据不足」；2 次不同值 → 出现正确的绝对值与百分比；
  文本指标**不出现**增长率。
- **对比页**：200；只含启用主机；无指标主机显示「未采集」；`?sort=disk_usage` 与 `?sort=<未知>` 都不 500
  且默认排序正确；越权 → 404；未登录 → 303。
- **守卫**：新页面进 `_PAGE_TEMPLATES`（"响应体不含秘密"扫描要覆盖它）；
  `test_page_scan_list_covers_every_rendering_get_route` 不得因漏登记而红。
- **冒烟**：加 1 项——`GET /monitoring/compare` 200 且含表头。

## 5. 为什么砍掉"趋势预测"

线性回归预测下个月磁盘使用率**看起来**聪明，但在本项目的真实数据形态下是负价值：

1. 数据点是**每天一次**（且当前是**手动触发**），几天到几十个点的线性拟合会给出**假精度**；
2. 磁盘使用率的真实变化是阶跃的（日志轮转、扩容、清理、新上线），线性外推必然误导；
3. 真正可行动的问题（"什么时候要扩容"）用**已观测的增长率 + 现有阈值**就能回答，
   而且不需要假装知道未来的斜率；
4. `docs/2026-09-11-database-metrics-monitoring-design.md:24` 明确"不做性能趋势"，本项也不该
   单方面扩大口径。

=> 保留在 §14 的后续清单里（不勾掉），等真有稳定定时采集与更长历史后再评估。

## 6. 实施顺序

1. `_growth` 纯函数 + 单测（TDD）
2. 详情页趋势卡片展示增长率 + 用例
3. 对比页（路由 + 模板 + 入口）+ 用例
4. 守卫注册表（`_PAGE_TEMPLATES`）+ 冒烟 +1
5. 文档：`architecture.md` 路由表加 `/compare`；`AGENTS.md` 不动（无新约定）；
   规划 §14 第 3 项标注"前两半已完成、预测仍留后续"
