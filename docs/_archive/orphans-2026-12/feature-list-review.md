# feature-list.html 评审

> 评审对象：`docs/user-guide/feature-list.html`
> 评审方式：逐条对照源码（`iims_server/`、`iims_server/core/`）+ 2026-10-07 生产环境实机核对
> 第一轮：v3.0（2026-10-07 上午）→ 提出 12 条
> 第二轮：v3.1（2026-10-07 上午）→ 复核落实情况 + 再审修订引入的问题

---

## 一、第一轮 12 条的落实情况：全部已修

v3.1 的修订质量很高，12 条无一遗漏，且大部分改得比建议更完整：

| 编号 | 上轮问题 | 落实 |
| --- | --- | --- |
| A1 | 14 项 OS 指标整表是旧口径 | ✅ 整表替换，图文都对齐 `COLLECTION_COMMANDS` |
| A2 | 一键巡检路由 `/inspection*` 不存在 | ✅ 改为 `/inspect/http`、`/inspect/db`，并补了 6 条缺失路由 |
| B1 | 慢 SQL 漏明细页 / 默认窗口 | ✅ 新增明细页小节 + JSON 接口 + 默认 30 天 |
| B2 | 测试通知按钮的前置条件 | ✅ 加了「渲染前置条件」note |
| B3 | 元信息矛盾（v3.0 / 2026-10-01 / 自动生成） | ✅ 统一为 v3.1 + 最后核对日期 + 核对方式 |
| B4 | 能力矩阵缺枚举值列 | ✅ 新增「枚举值」列，`MANAGE_PROJECTS` 标注全局唯一 |
| B5 | 缺场景索引 | ✅ 新增「🧭 我要…去哪」aside |
| B6 | 健康评分引用不准 | ✅ 且引用改得更严谨（区分了权重定义与进度收尾注释） |
| C1 | 安全边界散落 6 章 | ✅ 新增「安全边界汇总」章，含 4 张表 |
| C2 | 缺打印样式 | ✅ 新增 `@media print`（分栏取消、去渐变、防分页断裂） |
| C3 | 表格语义 | ✅ 关键表加了 `<caption>` 与 `scope="col"` |
| C4 | 危险操作无统一标记 | ✅ 新增 `.danger-pill` + `.note.danger` |

复核也已确认这些修订本身是**准确**的：`sandbox` iframe 确为承重（`report_preview.html:18`，
明确禁加 `allow-scripts`/`allow-same-origin`）；`HOST_DISK_WARN_PERCENT` 确实存在，是
`DISK_WARN_PERCENT` 的同名别名（`ssh_collector.py:66`，值为 80，有用例钉住）。

---

## 二、第二轮发现的问题（v3.1 新引入或仍未解决）

### P1 ⛔ 第 11 章阈值表 Inode 行：数值和机制都错了 —— **这是修订时新引入的**

v3.0 的阈值表原本没有 Inode 行，v3.1 新增了：

> | Inode 使用率（根分区） | 70% | 与磁盘警戒档同档；**只看根分区** |

两处都不对：

- **数值**：`iims_server/core/host_thresholds.py:162` 是 `if inode is not None and inode >= DISK_WARN_PERCENT:`
  → **80%**，不是 70%。
- **机制**：该函数 docstring（`:120`）原话是「`inode_usage` **不参与分档**：inode 用量与磁盘容量不是一回事，
  仍用固定的 …」。也就是说 inode **刻意排除在 85/80 容量分档之外**，永远按固定 80% 判，
  并落入 `KIND_WATCH`（警戒档）。文档写「与磁盘警戒档同档」恰好把这条设计意图说反了。

建议改为：

| Inode 使用率（根分区） | ≥ 80% | 固定阈值，**不参与容量分档**（`host_thresholds.py:120,162`）；判为警戒档（黄标） |

顺带把上方「告警口径」段落里那句「「inode 偏高」与「磁盘警戒档（≥70%）」都只看根分区」也一并改，
它容易让人以为两者共用同一个数值——70% 是**磁盘**的警戒档，inode 用的是 80%。

### P2 第 11 章 `partition_usage` 数据来源描述不准

文档写「文本（`df -BG` **全分区**列表）」。实际命令（`ssh_collector.py:205`）：

```
df -BG | awk 'NR>1 && $1 ~ /^\/dev\// {printf "%s %s\n", $6, $5}'
```

**它过滤了**，只保留 `/dev/` 开头的块设备分区。tmpfs、overlay、容器运行时挂载都不在列表里。
这不是措辞小事：容器主机上 overlay 分区常常是用量主力，用户看到列表缺项会以为是 bug。

建议写「`df -BG` 的块设备分区（仅 `/dev/*`，已过滤 tmpfs / overlay 等非块设备）」。

### P3 第 13 项指标标签建议用页面原文

文档写「超阈值分区」，页面实际渲染的是 **`超 80% 分区`**（`label=f"超 {HOST_DISK_WARN_PERCENT}% 分区"`
，`HOST_DISK_WARN_PERCENT` = 80，有用例钉住）。文档给了这个页面的ergents 字段表就是为了让读者
拿去跟界面对照，标签最好照抄页面原文。

### P4 ⛔ 章节编号与目录冲突

目录 `<ol>` 有 **18** 项，其中「16 = 安全边界汇总、17 = 系统管理、18 = 路由总览」；
但正文标题写的是 **「15½. 安全边界汇总」「16. 系统管理」「17. 路由总览」**。

从第 16 章开始，目录序号与正文标题**差了 1**，读者按目录点进去会对不上号。
`15½` 是个临时的 hack，建议趁这次改掉：把该章正式编为 **16.**，其后顺延为 17 / 18。

### P5 第 2 章模块清单落后于代码（第一轮我也漏了这条）

模块表仍是旧清单，缺三个现存模块，且一处已过期：

| 现状 | 实际 |
| --- | --- |
| 缺 | `web/routes_inspection.py` —— 巡检启动 / 停止 / 历史报告 / 趋势 / 报告下载 |
| 缺 | `web/routes_slow_sql.py` —— 慢 SQL 汇总页 + 明细页 + 两个 JSON |
| 过期 | 仅列 `web/routes_monitoring.py`（标注「主机监控全功能」），实际已拆为 4 个文件：`routes_monitoring.py` + `routes_monitoring_forms.py` + `routes_monitoring_reports.py` + `routes_monitoring_views.py` |

第 17 章路由表补得很全，但第 2 章没跟着补——两份清单对同一个功能给出不同粒度，容易让人以为
routes_monitoring 还是单体。建议按当前文件拆分重写这一块。

### P6 第 17 章有一处未经核实的历史断言

> 「这是 v1.0 起修复的回归点：旧版本按 `kind` 只跑一个引擎，会让『点一键巡检根本不碰数据库实例』。」

这句我没有 git 历史佐证，也无法证实「旧版本确实如此」。用户手册里放未经核实的版本史叙述风险大于收益
（读者会拿它当事实，且无法证伪）。建议删掉后半句，只保留可验证的当前行为：

> `kind` 只决定报告的「主视图」，不影响引擎集合——两条 route 跑的都是三合一。

### P7 第 12 章：轮次详情的报告入口是条件渲染

文档写「每次巡检生成一个轮次。显示：……以及报告入口」，读起来像必有。实际是
`run_detail.html:42` 的 `{% if run.report_path %}` —— **被停止的轮次不落报告**（`executor.py:266-269`
「停止 = 用户主动放弃：**不落盘**」），此时两个按钮都不显示。

生产实例可见：轮次 #48 状态「异常（2 / 2）」但详情页没有报告链接。建议加一句
「被停止的轮次没有报告（设计上不落盘），此时不显示这两个入口」。

---

## 三、其余仍通过核对的部分（第二轮复验）

以下条款第二轮又逐条复查过，结论不变，无需再动：

- 健康评分权重 应用 5 / 数据库 10 / 主机 3（`core/report.py:1038`）
- Redis CPU = 累计秒数，非占用率（`core/db_checkers.py:889`）
- 默认超时 5 秒（`core/config.py:128,133`）；DB 默认端口 3306 / 6379 / 9030
- 4 角色 × 9 能力矩阵与 `rbac.py:66-78` 逐项吻合；`MANAGE_PROJECTS` 全局唯一
- 一键巡检三合一的 worker 行为（`executor.py:254-275`）；停走 loop 不落报告
- `partition_usage` / `cpu_loadavg` 之外 12 项指标的字段名与命令均与 `COLLECTION_COMMANDS` 一致
- 告警口径主体（内存 ≥80%、磁盘 85/80 分档、70% 警戒档、取不到容量按 80 从严）
- Agent 令牌 sha256 / Bearer 头 / 不进日志审计；`/api/agent/*` 唯一不验 CSRF
- 导入 / 新建 / 删除需 `MANAGE_PROJECTS`（仅超管）
- 会话 cookie 的 `Path` 跟随 context path（`AGENTS.md` §4 第 5 条）
- 备份须 `iims.db` + 密钥文件成对保存

---

## 附：上轮评审自身的勘误（已在第二轮修正）

诚实起见，记一下第一轮评审稿里我自己犯的错，避免有人拿旧稿对照时被带偏：

1. 首段曾混入一段无意义乱码（已删除）。
2. `agent-token` 路由出处原写 `routes_monitoring.py` 且无行号 —— 实际在
   **`routes_monitoring_forms.py:426`**（写权限 `_REQUIRE_EDIT`）。
3. 原把 `executor.py:448` 的注释当成「健康评分只在正常收尾算」的依据 —— 该注释讲的是
   **`progress.finish()`**（进度条收尾），不是评分。结论本身成立（停止路径确实不落报告），
   但依据错位，v3.1 采用了更准确的写法。
4. 「慢 SQL 默认 30 天」的硬证据应是 `slow_sql.html:113`（`if (range !== '30d') params.set(...)`），
   而非下拉框那一行。

---

## 第三轮（2026-10-07）：文档未改动，改由评审方直接落到 v3.2

第三轮开审时发现正文仍是 v3.1，第二轮 P1–P7 **一条未改**。既然已进入可写模式，本轮不再只出报告，
而是把已验证的结论直接改进了 `feature-list.html`（版本升到 **v3.2**）。以下是落改清单与本轮新发现。

### 已落改（第二轮 P1–P7 全覆盖）

| 项 | 改动 |
| --- | --- |
| P1 | 阈值表 Inode 行：`70% / 与磁盘警戒档同档` → `≥ 80% / 固定阈值、不参与容量分档、只到警戒档、无 70% 档`；指标表第 11 行同步改写 |
| P1 附带 | 第 11 章「告警口径」段原句「「inode 偏高」与「磁盘警戒档（≥70%）」都只看根分区」改写，把 inode 与磁盘两条线分开说 |
| P2 | `partition_usage` 口径补明：`df -BG` 经 `awk '$1 ~ /^\/dev\//'` 过滤，**只保留块设备分区**，tmpfs / overlay 不在内 |
| P3 | 第 14 项标签 `超阈值分区` → `超 80% 分区`（照抄 `ssh_collector.py:210` 的 `f"超 {HOST_DISK_WARN_PERCENT}% 分区"`） |
| P4 | 章节号 `15½ / 16 / 17` → `16 / 17 / 18`，与目录 18 项对齐 |
| P5 | 模块表补 `routes_inspection.py`、`routes_slow_sql.py`；`routes_monitoring.py` 拆为 4 个文件并各注职责 |
| P6 | 删除「v1.0 起修复的回归点…」版本史叙述，改为陈述性结论 |
| P7 | 第 12 章报告入口补 `run_detail.html:42` 的 `{% if run.report_path %}` 条件渲染说明 |

### 本轮新发现（v3.1 中此前未被指出）

**N1（事实错误，已改）指标表序号 12/13/14 与代码定义顺序不符。**
`COLLECTION_COMMANDS`（`ssh_collector.py:109-219`）的真实顺序是
`…11 inode_usage → 12 cpu_loadavg → 13 partition_usage → 14 over_80_partitions`，
文档却排成 `12 partition_usage → 13 over_80_partitions → 14 cpu_loadavg`。
由于该表在 caption 与引导句里都声称「与 `COLLECTION_COMMANDS` 一一对应」「按代码定义顺序」，
这个错位属于自证不符。已按代码顺序重排。

**N2（断言过强，已改）「也是页面 / 报告的展示顺序」不成立。**
`reporter/html_report.py:295-352` 的主机卡片实际渲染顺序是
`系统类型 → 内核版本 → CPU 核心数 → CPU 使用率 → 内存容量 → 内存使用率 → 磁盘容量 → 磁盘使用率 → Inode → CPU 平均负载 → 多分区使用率 → 部署应用`，
与采集定义顺序是两套。已删除该断言，并把报告的真实顺序写进正文备查。

**N3（自相矛盾，已改）第 1 章把 14 项概括为「…/ 进程 / 自启服务」。**
系统没有进程类指标——文档自己在第 11 章「常见误解澄清」里刚刚声明
`processes_total/running` 不存在。已改为「已运行服务 / 开机自启」。

### 补充确认（无误，无需改）

`DISK_WARN_PERCENT=80`、`DISK_WARN_PERCENT_LARGE=85`、`DISK_WATCH_PERCENT=70`、
`MEMORY_WARN_PERCENT=80`；`host_verdict` 中 inode 命中是 `KIND_WATCH` 且 label 为空
（`host_thresholds.py:162-163`），因此 inode 即使越过 80 也只是黄牌、不产生「告警」标签——
这一点页面侧 `routes_monitoring.py:112` 的注释也明确写了「inode 没有警戒档」。
`routes_monitoring_views.py` 确认无路由（纯视图装配），模块表据此描述。

---

## 第四轮：逐章源码核对后的内容修订（文档升 v3.3）

不再只挑错，而是把全文档剩余的关键断言逐条对源码核了一遍。**未发现新的硬错误**，
但补上了若干「说了半句、容易误用」的口径，全部落在 `feature-list.html`：

| 章节 | 修订内容 | 依据 |
| --- | --- | --- |
| 6 | 导出章节重写：补**口令必填**、**「包含凭据」复选框**决定带不带数据库口令与 webhook、**含停用的主机**、**浏览器下载不落盘**、文件名格式、批量导出按权限过滤并回带实际清单 | `routes_projects.py:719,808`、`bundle_export.py:14-38,182-184` |
| 18 | 路由总览补两条导出路由：`POST /projects/{id}/export/bundle`、`POST /projects/export/bundle`（后者不挂 `_REQUIRE_EDIT`，全无编辑能力走 404） | `routes_projects.py:719,808` |
| 4 | 补**账号锁定**（`login_lock_minutes`、登录页显示解锁时间）；首登改密补**拦回 `/me`** 的机制与「两个出口自身不能被拦」的理由 | `auth.py:93,199-210`、`deps.py:124-126`、`routes_admin.py:130` |
| 13 | 「不补跑」补结构成因：**每天一次 + 10 分钟宽限 + `fire_at` 只借今天的日期** | `scheduler.py:8,80,221,516-519` |
| 17 | 关于页补**密钥指纹仅超管可见**与「（密钥不可读）」兜底 | `routes_home.py:214-242` |
| 17 | 审计补：**多项目 / 批量动作的「对象」列为空**，明细在 `detail`；Agent 令牌明文与 sha256 都不入审计 | `dao/audit.py:22-28,107` |

### 本轮核对通过、无需改动的断言（共 9 条）

健康评分权重 `{"应用巡检":5,"数据库巡检":10,"主机巡检":3}`（`core/report.py:1038`）；
一键巡检三合一的注释依据（`executor.py:254`）；飞书 `ESCALATE_AFTER=3` 与「只推最新」
（`notify.py:40,132`）；登录锁定与停用是两条独立路径（`auth.py:189-200`）；
DB 默认端口 3306/6379/9030（`instance_form.html:72`）；默认超时 5 秒（`routes_targets.py:65`）；
周报窗口 = 上一个完整自然周、周一 00:00 起左闭右开（`weekly_report.py:8,72-82`）；
慢 SQL 范围「7 天 / 30 天 / 全部」且默认 30 天（`slow_sql.html:34-36,113`）；
Doris 慢 SQL 回看 7 天（`core/config.py:141`）。
