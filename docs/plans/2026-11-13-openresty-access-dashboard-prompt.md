# OpenResty 访问日志看板（用户访问统计 / 接口性能 / 并发监控）· 规划任务提示词

> 本文件即提示词正文，可整文件复制投喂。目标执行代理在仓库
> `/Users/zhangxc/workspace/pspprj/psp-iims`（develop 分支）上工作。

你是本仓库的规划执行代理。任务：**规划**一个基于 OpenResty 入口访问日志的监控看板，覆盖三类需求——
① 用户访问统计；② 系统接口性能监控；③ 系统访问并发监控。产出一份规划文档
（`docs/plans/<日期>-openresty-access-dashboard-planning.md`），含数据链路选型、指标字典、
表结构与保留策略、页面信息架构、分期与验收判据。**本轮只规划不实施**：不改代码、不改生产配置、
不连生产机器；页面与表结构方案以【建议】呈现，实施须另行分期与拍板。

---

## 0. 开工前基线核对（不完成不得进入第 1 批）

- 分支约定以执行时 `git branch --show-current` / `git rev-parse HEAD` 实测为准
  （本仓库日常在 `develop`；不照抄任何模板口径）。
- **必读依据文件**（规划稿的事实底座，逐条引用时给 `file:line` 或 F/V 编号）：
  1. `docs/plans/2026-11-13-openresty-iims-observability-planning.md`（1673 行）——
     日志格式与链路的上游规划：**§3.7 推荐基线 `edge_json`（D8 待拍板）**、§1 证据索引
     **F1–F58**、§2 取证清单、§5 监控三层与成本、§6 决策点（D0–D9）、§7.5 分期（P-1～P4）、§8 汇总表；
  2. `AGENTS.md`（646 行）——§2 九条硬边界、§4.4 阈值唯一来源、§7 分支与 pytest 约定、§8 文档分类；
  3. `docs/dev/server-ops.md`、`docs/designs/2026-11-08-logging-design.md`（凭据红线 :142-150）、
     `docs/dev/architecture.md`（模块清单：`routes_agent.py` / `agent_collect.py` / `collector/ssh_collector.py`）、
     `iims_server/timeseries.py` 模块 docstring（scope 全集权威）、`iims_server/retention.py`
     （`RETENTION_DAYS` / `_TABLES`）、`iims_server/dao/alert_rules.py`（`DEFAULT_THRESHOLDS`）。
- **差异对账**：以上文件以执行时实际内容为准；有更新就写明「旧值 → 新值 → 受影响的卡」，
  不改写历史结论的履历本身。

---

## 1. 需求原文与解读边界

用户原话（2026-11-13）：

> 未来通过监控 openresty 的访问日志，进行用户访问统计，系统接口性能监控，系统访问并发监控等。

三条解读边界（不得越界承诺）：
1. **「用户」= IP 级访客，不是登录用户**：`edge_json` 刻意不记 Cookie / 任何请求头（凭据红线，
   规划稿 §3.2），日志里没有用户身份。若将来需要登录用户维度，走应用侧 `audit_log`
   （且 D1 修复后 IP 才可信），作为可选扩展另立卡，不得混入本看板口径。
2. **「并发监控」分实时与事后两层**：日志是写日志时刻的**事后**记录，算不出「此刻的并发数」；
   实时并发只能来自 `stub_status`（规划稿 P2：回环 `127.0.0.1:8088`，F21 已核实空闲；
   OTel Collector 路径已被 F47 否决，不得 resurrect）。
3. **所有指标是「经入口流量」口径**（R9）：存在绕过入口的直连 `:8642` 通路
   （F52「直连 HTTP 必须」+ F58 仓库 compose `0.0.0.0:8642:8642` 全网卡发布坐实），
   看板每一类指标的口径脚注必须写明，不得当作全站数字。

---

## 2. 硬红线（违反即视为规划缺陷）

1. **R9 口径限定**：凡基于入口 `access.jsonl` 的 PV / UV / QPS / 5xx 率 / 耗时 / 并发，
   一律注明「仅经入口流量」；不得用入口日志推断全站。
2. **不自研时序 / 告警替代品**（AGENTS §4 不建议清单，`iims/core/db_models.py:189-193` 对接位）：
   本看板定位为**只读统计聚合页**（类比现有日志页 `routes_logs.py` 只读消费 Doris 的模式）；
   若需求升级为「阈值告警 / 趋势时序」，**另走 D3 拍板**（规划稿 §5.5 首期不做），不得在本看板偷偷接入。
   若确需时序点（如并发趋势），新 scope 必须进 `timeseries.py` docstring、
   追加型表必须登记 `retention._TABLES`、阈值只能进 `DEFAULT_THRESHOLDS`——三处缺一即红线违规。
3. **IP 与凭据脱敏**：看板展示层做聚合 / 打码（如 `10.191.*.*` 或 Top N 只出网段统计）；
   库表若存明细 IP，必须评估保留期并收紧权限；`$request` / `$request_uri` / `$args` /
   任何请求头 / 凭据类值绝不进日志、不进库、不进看板。
4. **单 worker 红线**：`workers=1` 写死（`routes_logs.py` 头部注释即为此），看板的采集 / 解析
   不得引入长阻塞任务；重解析走后台调度或复用既有巡检链路模式。
5. **测试不连真实网络 / 数据库**（AGENTS §2.2）：看板解析与聚合逻辑用离线夹具样本（固定
   `edge_json` 行）测试；SSH 采集通道用注入假连接模式（`check_db_instance(instance, _connect=…)` 同款思路）。
6. **现场取证只依赖用户粘贴的只读输出**，不得自行 SSH / curl 到 `10.178.8.x`。
7. **表为唯一权威、scope 第一位置参数无默认值**（AGENTS §2.9）；主备两台日志各自独立文件
   （规划稿 §7.2），按 `time_iso8601` 拼接两台时间线，不得只看 VIP 现属那台，
   不得把两台 `stub_status` 的 `requests` 相加当总 QPS。

---

## 3. 指标字典草案（规划的起点，可扩充但不得缩水口径）

### 3.1 用户访问统计

| 指标 | 数据源字段 | 口径 / 红线 |
| --- | --- | --- |
| PV（页面/接口请求数） | `time` 分桶 + `route`/`server` | 按 route=iims 与 route=other 分列 |
| UV / 独立 IP 数 | `remote_addr`（回退 `xff` 最右） | ⚠️ **可信度依赖 V8（链路有无 SNAT）**：若上游 SNAT，UV 严重低估为少数设备 IP——V8 未关闭前 UV 一律标「待口径确认」 |
| Top N 访客 | `remote_addr` 聚合 | 展示层打码；明细只进库不进页面 |
| 域名 / 路由分布 | `host` / `route`（map 从 `$uri` 推导，§3.7.3） | 不依赖可伪造的 Host 单独判定 |
| 状态码分布 | `status` | 4xx/5xx 分列；5xx 率注明「仅经入口」 |
| 流量 | `bytes_sent` / `request_length` | 配合 `100m` 上限排查大请求 |

### 3.2 系统接口性能监控

| 指标 | 数据源字段 | 口径 / 红线 |
| --- | --- | --- |
| P50/P95/P99 端到端耗时 | `request_time` | 按 `uri` / `route` 分组；慢接口 Top N |
| 上游耗时分解 | `upstream_response_time` / `upstream_connect_time` / `upstream_header_time` | **多值字符串**（官方文档已核对：重试时逗号/冒号分隔），消费端取**最后一个有效值**；`response − header` ≈ 后端吐 body 时间 |
| nginx 侧开销 | `request_time − upstream_response_time` | 消费端计算（后者是字符串） |
| 重试率 | `upstream_addr` 含逗号的行占比 | 含冒号 = 跨组内部重定向 |
| 上游失败 | `upstream_status` 含 502/503/504 | 无法选服务器时为 502 |
| 接口 4xx/5xx 率 | `status` | 与 L2 `iims_error.log` 的限流/摘除信号互相印证（A9：上线后重新采样再定正则） |

### 3.3 系统访问并发监控

| 指标 | 数据源 | 口径 / 红线 |
| --- | --- | --- |
| 实时并发（Active/Reading/Writing/Waiting） | `stub_status` 回环 `127.0.0.1:8088` | **整机全局指标，不能算 IIMS QPS**；主备两台分别展示并标注 `host`，不得相加（§7.2 VIP 漂移口径） |
| 分钟级 / 秒级 QPS 峰值 | `access.jsonl` 按 `time` 分桶 | 事后口径；峰值时段与限流触发（warn）对照 |
| keepalive 复用 | `connection_requests` 分布 | 复用率异常时查客户端行为 |
| VIP 漂移缺口 | 两台日志按时间拼接 | 漂移瞬间两台都没记录 ≠ 没流量（§7.2 免费 ARP 秒级黑洞） |

---

## 4. 数据链路选型（规划文档必须给对比表 + 决策卡）

| 链路 | 做法 | 估工 | 关键约束 |
| --- | --- | --- | --- |
| **A. Doris 管道** | 入口日志 → 采集管道 → Doris 新表 → IIMS 只读看板页（类比 `dfrhn_db.log_record` 模式） | L，管道属数据平台工作 | 规划稿 §5.4 路径 C 同款；采集通道归 **D9**（外部阻塞，F47 后项目组无可用通道）——D9 未立项前此链路不可实施，**或由项目组自建采集端（Vector Doris Sink / Filebeat 插件 / Stream Load 脚本，见下方细节段）绕开 D9 但需自运维**。**【2026-11-14 决策人口头选定本链路】**——口述 ≠ 定稿，规划文档第 2 批以对比表复确认 |
| B. IIMS SSH 直采 | IIMS 复用现有 SSH/agent 采集通道（`collector/ssh_collector.py`）定时增量拉取两台 `access.jsonl`（按 offset/大小水位）→ 解析 → 落 IIMS 库新表 → 看板页 | M~L | 单 worker 红线：解析调度走后台批次；两台增量水位各自记录（备机文件长期小/空是正常，§7.2）；带宽 34 MB/天（combined，F23）→ jsonl 约 60–100 MB/天（§3.7 估算，**V6 后精确化**）；日志在 `/data/openresty/logs/`（D8-A 前提） |
| C. stub_status SSH 定时拉取 | SSH 拉取 `127.0.0.1:8088/nginx_status` 文本 → 解析 5 个计数器 → 展示/落库 | S | 间隔决定准实时性；若落时序表必须走红线 2 的三处登记；**8088 当前未启用**，属规划稿 P2 |
| D. 混合 B+C | 统计用日志、并发用 stub_status | — | ~~提示词默认推荐方向~~ → **决策人已口头选定链路 A（2026-11-14）**；D 保留为「A 的并发缺口」补充形态——A 覆盖访问统计、接口性能与**事后**并发（日志分桶 QPS），**实时并发仍需 C 的 stub_status**，是否补 C 由 D12 拍板 |
| E. 共享磁盘只读导出 | 入口日志**留在本地盘**（写端语义不变），经 NAS/NFS **只读导出**给 `.123`，IIMS 读挂载点 | M（若已有 NAS）/ L（新建） | ⚠️ **单 worker 红线下必须子进程/独立线程 + 严格超时 + 失败降级**——NFS hard mount 断连时 `read` 不返回（D 状态），不隔离的读法会卡死全站（`routes_logs.py` 头部注释即为此教训）。两台仍按机器分目录拼接（§7.2，此复杂度不省）；**入口日志目录本身不迁 NFS**（写端进请求路径 + D8/logrotate 在 NFS 上的 `create`/`rename` 语义需全部重验）；F54/F55 坐实三台间现无共享存储 → 是否「新建设施」由 D15 拍板；combined 含查询串（R1），导出扩大敏感面，权限须收紧。**`rsync` 定时同步到 `.123` 本地副本是无 NAS 时的折中**（同步失败 = 数据延迟 ≠ 卡死服务） |

**链路 A 的 Doris 管道细节（2026-11-14 经 Doris 官方文档核对，四条管道均为官方维护方案）**：
- **Vector Doris Sink**（无 Kafka，最轻）：Vector 官方原生 `doris` sink，经 Stream Load 实时写入、
  unique label 保证 exactly-once（[Vector 官方文档](https://vector.dev/docs/reference/configuration/sinks/doris)、
  [Doris 集成文档](https://doris.apache.org/docs/3.x/ecosystem/observability/vector)）；
  部署在 `.111/.112` 本地（采集端是**项目组自己的进程**，与 F47「不可使用监控团队的 OTel Collector」不冲突）。
- **Filebeat Doris output 插件**（Doris 官方 beats 插件，同样走 Stream Load HTTP）：
  [官方文档](https://doris.apache.org/docs/3.x/ecosystem/observability/beats)。
- **Filebeat/Vector → Kafka → Doris Routine Load**（标准管道，可缓冲削峰、多消费方）：
  [日志存储分析实践页](https://doris.apache.org/docs/3.x/observability/log)——**需要数据平台承接 Kafka 与 Routine Load → 即 D9 立项的范围**。
- **定时 Stream Load 脚本**（最简）：按文件水位批量 `curl --location-timestamp` 推 jsonl 增量；
  小体量（约 12–17 万行/天，F23/§3.7 估算）完全够用，无新增组件，但断点续传/失败重试要脚本自管。
- **表设计要点（对齐 `dfrhn_db.log_record` 先例）**：Duplicate Key 模型 + 按天分区（`GEN_DAY` 风格）+
  动态分区自动过期（保留期随 D11 拍板）+ Doris 2.x 倒排索引（若需 uri/xff 模糊检索）；
  `edge_json` 的 JSON 行可被 Stream Load / Routine Load 原生消费（`format: json` + strip 头部行）。
- **管道形态拍板情况（2026-11-14，两次口头拍板待规划文档定稿复确认）**：
  **决策人已选定 ① Vector Doris Sink**——vector.dev 官方文档内（**beta 状态，需 Doris ≥ 1.0**；投递语义
  官方声明 at-least-once，unique label `{label_prefix}_{db}_{table}_{ts}_{uuid}` 使 Doris 拒绝重复
  Stream Load 请求，统计口径下等效防重）；Rust 单二进制资源占用低，适配「生产入口机装东西要克制」；
  升级只跟 vector 版本走。**Filebeat Doris 插件不为主选**——它是 Doris 社区外部插件而非
  Filebeat 内置 output，升级需与 Doris 版本配对/重编，维护链劣势；仅当团队已熟 ELK 生态才考虑。
  **④ Stream Load 脚本 = 回退路径**——体量仅约 12–17 万行/天，若 D12 接受分钟级批次，零新增组件
  是更克制的选择，代价是断点水位/失败重试脚本自管。**两方案共性警告（凭据面，已升级为 D14 强制项）**：Doris 账号口令
  将落在两台入口机 → 必须专用最小权限账号（仅日志表 INSERT）+ 凭据文件 0600 + Doris FE 8030
  防火墙仅对入口机 IP 放行（ufw active，F26，是现成管控面）。
- **前置与红线**：① 数据源前提仍是 **D8 拍板 + §3.7 上线**（combined 现状含查询串 R1，**不应在 D8 前就采进 Doris**——敏感字段入仓要评估保留与权限）；② 采集端是独立进程，**IIMS 单 worker 不做采集/推流**；③ R9 口径随数据入仓——Doris 表与看板同样注明「仅经入口流量」；④ 公司 Doris 集群的库表配额与资源需数据平台确认（`dfrhn_db.log_record` 同集群）。

**必须新增的决策卡（编号接续 D9 → D10 起，不得复用已关闭/作废编号）**：
- D10 数据链路选型：**【2026-11-14 决策人口头选定 A = Doris 管道；同日口头选定管道形态 ① Vector Doris Sink】**（两次口述均 ≠ 定稿，规划文档第 2 批以对比表复确认）。其余三形态降级——Filebeat 插件：排除为主选（社区外部插件维护链劣势，仅团队熟 ELK 时考虑）；Kafka+Routine Load：需 **D9/数据平台承接**，D9 有眉目前不依赖；Stream Load 脚本：D12 若接受分钟级批次可作**回退路径**（零组件但断点/重试自管）。Vector 实施前置：按部署时点 Vector 版本复核 doris sink（beta）状态与已知 issue；Doris 凭据面按 D14 强制项处置；
- D11 存储与保留（新表清单、`retention._TABLES` 登记、明细 IP 保留期与权限）；
- D12 刷新频率与准实时性（批次间隔 vs 页面轮询）——**A 的覆盖缺口在此闭环**：链路 A 只提供**事后**并发（日志按 `time` 分桶的 QPS），**实时并发需启用链路 C（stub_status 回环 8088，规划稿 P2）**；D12 须明确是否补 C 及其采集间隔，不得让看板页把事后 QPS 冒充实时并发；
- D13 IP 展示口径（打码规则 / Top N 形态 / 明细权限）；
- D14 采集端身份与凭据（SSH 账号只读、凭据绝不进日志与产物）——**【2026-11-14 随 Vector Doris Sink 拍板升级为强制项】**Doris 凭据将落在两台入口机（公网边缘机）：专用最小权限账号（仅日志表 INSERT）+ 凭据文件 0600 + Doris FE 8030 防火墙仅对入口机 IP 放行（ufw active，F26 是现成管控面）；
- D15 共享存储可行性与选型（链路 E 前置）：① 公司是否已有 NAS/共享存储可复用（**新取证项，现场无任何共享存储记录，F54/F55**）；② 运维/存储组是否愿承接只读导出与变更窗口；③ 导出方式（NFS 只读导出 vs `rsync` 本地副本）与 IIMS 侧隔离读取方案（子进程/独立线程 + 超时 + 降级）。
每张卡写【建议】方案 + 【待拍板】影响面；规划代理不得替决策人拍板。

---

## 5. 前置依赖卡（未关闭——规划可引用现状，实施前必须关闭）

| 卡 | 状态（以规划稿 §8 为准） | 对看板的影响 |
| --- | --- | --- |
| D8 | 待拍板 | **`edge_json access.jsonl` 是看板全部日志数据源的前提**；未拍板前字段只有 combined 级别，看板只能按 §3.7 方案先行设计 |
| V8（有无 SNAT） | 待 `ss` 抽样 | 决定 UV / IP 统计口径可信度；未关闭前 UV 标「待口径确认」 |
| V11 / R9 | 待容器内取证 | 直连面量化：对端分布直接决定「仅经入口」限定保留多久 |
| V6 剩余 | 待 `wc -l` | 精确化链路 B 的采集量与存储估算 |
| D9 | 外部阻塞 | 决定链路 A 是否可行 |
| P2 stub_status | 未启用 | 链路 C 前置；启用属 P2 变更窗口 |

---

## 6. 批次推进结构

1. **第 1 批｜对账与重建**：读 §0 依据文件，重建 F/V/D/R/P 现状；纠错本提示词与现状不符之处并留痕。
2. **第 2 批｜链路与决策卡**：按 §4 给四链路对比与推荐；产出 D10–D14 卡（【建议】+【待拍板】）；
   同步登记前置依赖（§5）。
3. **第 3 批｜看板信息架构与数据设计**：页面/卡片/指标字典（含口径脚注原文）；表结构 DDL 草案 +
   `retention._TABLES` 登记清单 + 采集调度设计（批次、水位、失败重试、单 worker 兼容）。
4. **第 4 批｜分期与验收**：P 分期（估工 S/M/L）、测试策略（离线夹具固定 `edge_json` 样本、
   不连真实）、上线前置清单（D8 已上线、V8/V11 结论、变更窗口）、逐卡验收判据。

每批结束输出该批完成项 / 阻塞项 / 下批入口；独立评审换判据源（用 §1 证据索引反查结论、
用另一条命令复算、用原 Spec 逐条打勾），执行者自述不算评审。

---

## 7. 记账与红线自检

- 卡号体系接续本线：F / V / A / D / R / P；新 F/V 卡只接收**真实新证据**，无新证据记「无新增」；
  不得把上一批证据重新编号充当新卡；不得为凑完成率造卡。
- 卡状态只允许：`整卡可关闭` / `部分通过（写明层级）` / `PENDING（缺输入）` / `BLOCKED（外部阻塞）` / `✅ 完成`。
- 验收标准不得为通过而改；历史结论与更正履历保留不改写。
- 收尾自检：
  - [ ] 每个看板指标都标了口径（经入口 / 整机全局 / 事后 / 实时）与数据源字段；
  - [ ] UV 口径处引用了 V8 现状，未默认「无 SNAT」；
  - [ ] 未出现把看板与阈值告警 / 时序 scope 混在一起的设计（或有则已声明属 D3 另行拍板）；
  - [ ] 新表全部给了 `retention._TABLES` 登记；新 scope（若有）给了 docstring 登记；
  - [ ] 无 `$request` / 请求头 / 凭据落盘设计；IP 展示层有打码方案；
  - [ ] 两台日志的拼接与 VIP 漂移口径符合 §7.2；
  - [ ] 未 resurrect OTel Collector / 路径 D（F47 已否决）；
  - [ ] 所有估工引用了实测数据（F23 / §3.7 估算 / V6 待精确化），未凭空拍数字。
