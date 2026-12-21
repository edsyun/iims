# 大模型能力接入与运维知识库——调研规划提示词（2026-11-18）

> **状态：已执行（2026-11-19）**——产出
> [`docs/plans/2026-11-18-llm-aiops-planning.md`](../plans/2026-11-18-llm-aiops-planning.md)
> （含决策点 D1–D9，**待拍板**）；执行履历见该稿文末。执行期间修正本文件三处列名笔误
> （`resolved_note` → DDL 实测 `resolve_note`）。
> **用途**：整文件投喂给夜间无人值守调研代理。执行环境 = 本仓库工作树（develop），
> 可读仓库代码与文档、可联网做产品/GitHub 调研。本提示词不含任何凭据；产出物中也不得出现。

---

## 0. 夜间无人值守执行约束（无人在场，下列约束优先于日常习惯）

1. **本任务是纯调研 + 规划**：不改任何业务代码，不动 `iims/`、`iims_server/`、`tests/`、
   `AGENTS.md` 及其它任何文档；唯一允许写入的两个文件是产出规划稿与本提示词的状态头。
2. **不 commit、不 push**：文件写进工作树即止，是否提交由用户决定。
3. **联网只用于调研**（WebSearch / WebFetch / GitHub 页面）；**绝不**向真实巡检目标、
   MySQL / Redis / Doris / TDSQL-C 实例、SSH 主机、SMTP、飞书 webhook 或任何大模型 API
   发起真实请求——本任务**不申请 API key、不实际调用任何大模型**，只做纸面调研。
4. **凭据红线**：本提示词与产出物中绝不出现真实凭据、内网 IP、域名、账号、令牌；
   引用仓库事实时只引用文件路径与行号，不复制样本值。
5. **证据不足如实标注「未核实」**，绝不猜写、不用模板凑数；星数 / 最近提交 / 定价等
   时变数据以**执行时实际抓取**为准并注明抓取日期。
6. 若某节前提不成立（如外网不可达、GitHub 拒绝访问），写明受阻原因与剩余工作，
   **不得虚构完成率**；穷尽可执行工作后写「当前可执行工作已经穷尽」并收尾停止，
   不循环等待外部条件。
7. 全程中文，面向用户的表述要可操作。

## 1. 任务：背景与目标

IIMS（智能巡检系统）v1.2 已具备完整巡检数据底座：HTTPS / MySQL / Redis / Doris / 主机 /
Flink / RocketMQ / K8s 巡检、指标时序、主动告警、运维待办、慢 SQL、日志与接口调用分析、
数据同步对账。用户希望探讨三件事：

a) **接入大模型减轻故障排查负担**——日常巡检结果的自动分析、故障修复建议；
b) **构建运维知识库**——历史故障处置沉淀 + RAG 检索问答；
c) **调研同类产品**——商业 AI SRE 产品与 GitHub 开源项目，作为规划依据。

产出形态参照 `docs/plans/2026-11-13-v1.2-roadmap-planning.md`（事实底座 → 调研 →
场景匹配 → 架构探讨 → 不建议清单 → 三档路线 → 决策点）。**本次不实现任何功能**；
规划稿经拍板后才进入设计稿阶段。

## 2. 已核实的事实（调研与评估依据，无需重探；行号出自 AGENTS.md 与 v1.2 规划稿）

### 2.1 数据底座（LLM 的输入原料，全在 SQLite / 磁盘，无需额外埋点）

| 数据 | 位置 | 对 LLM 的价值 |
| --- | --- | --- |
| 巡检轮次与逐项结果 | `inspection_run` + `item_result`（180 天；fail/warning + `messages` 中文文案） | 结果解读与建议的核心输入 |
| 指标时序 | `metric_timeseries`（90 天，五 scope；见 `docs/designs/v1.1-api-spec.md`） | 趋势语境（"突增 / 持续恶化"判断） |
| 主动告警 | `alert_records`（180 天；状态流转 + 12h 抑制） | 告警解读、根因初判 |
| 运维待办 | `ops_todo`（认领 / 关闭 / `resolve_note` 处置说明，迁移 0029/0030 DDL 实测列名） | **知识库天然语料**（§4 S5） |
| 慢 SQL | `slow_sql_history`（90 天；MySQL 累计快照 / Doris 7 天窗口两种口径，不许混同） | 优化建议 |
| 主机指标 | `host_metrics`（90 天；`cpu_usage` 是开机均值等口径差异见 AGENTS.md §4.2） | 避免口径误读 |
| 日志错误快照 | `log_error_snapshot` | 错误解读 |
| 接口调用统计 | `log_api_daily`（90 天；空路径组、双失败信号等口径见设计稿） | 异常服务识别 |
| 数据同步对账 | `sync_check_run` / `sync_check_table_result` | 差异解释 |
| Flink / RocketMQ / K8s / 证书 | 各自 check / metrics 表 + `cert_days_left` | 分区解读 |
| 按日 HTML 报告 / Excel 周报 | 磁盘自包含文件（`report_filename()` 体系） | 摘要与问答的对象 |

**结构性洞察（产出稿 §3 的立论基础，可进一步论证）**：IIMS 已把「判定」层做完且口径收敛
（verdict / 告警引擎 / 待办自动闭环 / 阈值唯一来源），缺的是「解释与处置」层——
这正是 LLM 的能力区间；IIMS 形态应是「AI 解读员」而非商业产品那种「自主调查 SRE」，
风险低一个数量级。另一条 IIMS 独有的知识萃取管道：**fail → ok 配对 + 期间的
`ops_todo.resolve_note`** =「这个问题当时实际怎么处理的」，是别人没有的结构化语料。

### 2.2 结构性红线（任何方案不得触碰；产出稿 §5 不建议清单的直接来源）

- **凭据绝不外发**：`secretstore` 密文 AAD 绑 slug；logging 设计红线「凭据绝不进日志」
  → 外发语义同样成立：巡检数据出网给 LLM 前必须**结构性脱敏**（字段白名单），
  不能靠 prompt 约束。
- **系统全程只读、绝不代改库**；K8s GET-only；AGENTS.md §4「不建议清单」明确拒绝
  **故障自动修复** → LLM 输出只能是**建议文案**，任何"自动执行修复"形态直接否掉。
- **结论一律现算**（主机摘无 `over_threshold`、K8s 档位不入库）→ **LLM 不许参与
  verdict / 阈值判定**（§4 第 4 条阈值唯一来源），LLM 只做解读层，且 AI 生成内容
  必须带「AI 生成」标识、不得混入 verdict 口径。
- 服务端**单 worker + 进程内调度**；报告**口径差异不许抹平**（MySQL vs Doris 慢 SQL 等）。
- `iims/core` / `iims_server` 绝不 import Qt；新增追加型表必须登记 `retention._TABLES` 两处。

### 2.3 配置与部署现实（架构方案的约束条件）

- 生产环境连 VPN 才能访问巡检目标；服务端可 Docker 部署（`docs/dev/server-ops.md`）。
  **内网隔离是硬约束候选**：公网 LLM API 未必可用，方案必须给出内网可用形态
  （vLLM / Ollama + 开源模型，如 Qwen / DeepSeek 系列）。
- **全局凭据存储 v1.3 才单独设计**（自监控 D1 已拍板环境变量先行：`IIMS_SELF_NOTIFY_WEBHOOK`）
  → LLM API key 的存放是同一个决策点，不得发明第三种凭据形态。
- 环境变量先例：`IIMS_BASE_URL` / `IIMS_SELF_NOTIFY_WEBHOOK` / `IIMS_NGX_LITE_DIR`。
- 迁移最新 0033；二级导航当前 15 入口（新增需三处同步 + 守卫测试
  `test_server_web_project_entries.py`）。
- 通知双通道先例：`project_notify.send_project_notice`（飞书 + SMTP 独立失败互不阻断，
  `outcome.sent` 才算已通知）；「发送失败绝不影响巡检」是通用口径。
- Doris 只读聚合先例：`log_query.py` 白名单聚合（ngx 看板 / 接口调用分析）——
  自然语言问数只能沿此形态（**自然语言 → 预置聚合口径**，绝不做自然语言 → 任意 SQL 直连库）。

### 2.4 调研线索种子（2026-11-18 初查结果，仅作起点；星数/活跃度/功能执行时必须复核）

| 类别 | 项目 / 产品 | 一句话定位 | 入口 |
| --- | --- | --- | --- |
| 开源 AI SRE | k8sgpt | CNCF；K8s 诊断（规则 analyzer + LLM 解释），方法论可借鉴 | https://github.com/k8sgpt-ai/k8sgpt |
| 开源 AI SRE | holmesgpt | agentic RCA + runbook 融合；第三方基准（19 类故障 38 次运行 31 次命中根因）优于 k8sgpt——**建议细看** | https://github.com/robusta-dev/holmesgpt |
| 开源 AI SRE | kagent | CNCF；K8s 上的 Agent 框架 | https://github.com/kagent-dev/kagent |
| 开源 AIOps | keep | 开源告警管理平台，LLM 告警富化 / 抑制——与 IIMS 告警链路最同构 | https://github.com/keephq/keep |
| 开源 AIOps | itops-agent-platform | 国内多 Agent 运维平台（告警→诊断→决策→执行→验证闭环） | https://github.com/qinshihu/itops-agent-platform |
| 开源 AIOps | FreeAiOps | 大模型驱动智能运维（问答 / 日志分析 / 异常检测） | https://github.com/lihaiya/FreeAiOps |
| 开源 AIOps | 阿里云 SysOM MCP / OS Copilot | 系统诊断 MCP 与 OS 智能助手（搜「SysOM MCP aliyun」核实入口） | https://github.com/topics/aiops |
| 知识库 | MaxKB | 部署最轻的知识库问答，运维知识库常见首选 | https://github.com/1Panel-dev/MaxKB |
| 知识库 | RAGFlow | 深度文档理解（表格 / 扫描件 / 条款） | https://github.com/infiniflow/ragflow |
| 知识库 | Dify | 通用 AI 应用平台（工作流 + Agent 编排） | https://github.com/langgenius/dify |
| 知识库 | FastGPT | RAG + 复杂工作流编排 | https://github.com/labring/FastGPT |
| 商业 | Datadog Bits AI / Bits Investigation | AI SRE：自主调查告警、给根因与修复建议 | https://www.datadoghq.com/product/ai/bits-investigation |
| 商业 | PagerDuty AIOps | 告警降噪 + 事件智能 | https://www.pagerduty.com |
| 商业 | Grafana Sift | Grafana Cloud 内自动排障调查 | https://grafana.com/docs/grafana-cloud/ |
| 商业 | Rootly / incident.io | 事件管理 + AI 摘要 | （执行时核实） |
| 选型参考 | 开源 RAG 平台横评文章 | MaxKB / RAGFlow / Dify / FastGPT 对比 | https://cloud.tencent.com/developer/article/2441799 |
| 聚合入口 | GitHub topic: aiops | 开源 AIOps 项目聚合（补充扫描用） | https://github.com/topics/aiops |

**重要形态判断（调研时持续校验）**：IIMS 是**周期性巡检 + 结论快照**系统，不是流式监控平台；
K8s 专用 agent 项目只能借鉴方法论（runbook 融合、结构化取证、抑制语义），不能直接套用。

## 3. 调研任务（产出稿 §1–§2）

1. **商业产品（P1）**：上表 5 个 + 执行时发现的同类。逐个回答：
   能力形态（摘要 / 根因分析 / 修复建议 / 问答 / 自主调查）、数据前提（需要什么遥测）、
   定价模型、哪些**形态**值得 IIMS 借鉴（不考虑直接采购——内网与成本现实）。
2. **开源项目（P2）**：上表 7 个 + `topics/aiops` 补充扫描。逐个回答：
   license、活跃度（star / 最近提交，注明抓取日期）、架构形态（单次解释 vs agentic 调查 vs
   RAG 问答）、与 IIMS 的融合点（能否借 API / 借 prompt 设计 / 借 runbook 组织方式）、
   是否适合直接部署在 IIMS 旁（内网可用性）。
3. **知识库平台（P3）**：MaxKB / RAGFlow / Dify / FastGPT 四者对比——
   重点是**独立部署（Docker 放 IIMS 旁）vs IIMS 内嵌轻量 RAG（SQLite FTS5 / sqlite-vec）**
   的取舍依据，结合 IIMS 单 worker、SQLite、Docker 部署、中文语料的现实。
4. 每个调研结论标注来源 URL + 抓取日期；来源不可访问就标注「未核实」，不许编。

## 4. IIMS 场景探讨清单（产出稿 §3，逐场景评估）

每个场景必须给出：**数据是否已在手（对照 §2.1，缺什么就写缺什么）/ 用户价值 / 实现成本档
（S ≈ 1-2 天，M ≈ 3-5 天，L ≈ 1-2 周）/ 红线冲突 / 建议档位（近期做 / 中期 / 远期 / 不做）**。

| # | 场景 | 核心输入 | 关键评估点 |
| --- | --- | --- | --- |
| S1 | 巡检报告 AI 摘要 | 当轮 `item_result` + 时序对比 | 管理层摘要（飞书 / 邮件随通知附带？报告顶部新区块？）；每项目每天 1 次 token 可控；AI 标识与口径不抹平 |
| S2 | 告警 / 待办根因初判与处置建议 | `alert_records` / `ops_todo` + `item_result.messages` + 时序 + **历史同键轮次** | 通知附带建议 vs 页面点按生成；抑制语义不破坏；建议绝不自动执行 |
| S3 | 慢 SQL 优化建议 | `slow_sql_history`（两种口径分开处理） | digest 文本脱敏（参数值）；建议形态（索引 / 改写）只是提示不是操作 |
| S4 | 日志错误快照解读 | `log_error_snapshot` + `log_api_daily` | 与 ngx / api_stats 页脚注口径联动；错误聚类解读 |
| S5 | **运维知识库 + RAG 问答** | `ops_todo.resolve_note` + fail→ok 配对历史 + 团队文档导入 | 语料管道设计（沉淀时机：待办关闭时？周度批处理？）；独立部署 vs 内嵌；Web 问答入口形态（二级导航第 16 入口？） |
| S6 | 自然语言问数 | 只读 SQLite / 时序 | **只允许**自然语言 → 预置聚合口径（`log_query.py` 白名单先例）；绝不做自然语言 → 任意 SQL；返回带来源轮次 |
| S7 | 单份报告问答 | 磁盘 HTML 报告解析 | 「这份报告哪里要注意」；报告已有沙箱 / CSP 边界，问答入口不破坏安全边界 |

**红线场景（直接写进产出稿 §5 不建议清单）**：故障自动执行修复（AGENTS.md §4 不建议清单
明文冲突）；LLM 参与 verdict / 阈值判定（§4 第 4 条）；巡检数据原样外发（含凭据字段、
连接串、令牌哈希的结构性外泄面）；为 LLM 引入第二套阈值或第二套判定实现。

## 5. 架构探讨要求（产出稿 §4，给方案取舍不给定论）

1. **LLM 接入层抽象**：provider 统一抽象（OpenAI 兼容接口为主形态）+ 内网部署（vLLM /
   Ollama）与公网 API 两种 provider；模型清单可配置；**API key 存放**与全局凭据存储
   决策对齐（环境变量先行 vs admin 配置页——引用自监控 D1 先例，给出建议与理由）。
2. **内网 vs 公网**：按 §2.3 内网隔离现实，两套形态都要可落地；开源模型选型给候选与显存档位。
3. **脱敏边界**：给出「可出网字段白名单」草案与拍板项（内网 IP / 主机名 / 实例名算不算敏感
   是用户决策点，不是代理决策点）；结构性脱敏实现位置（数据装配层，非 prompt 层）。
4. **知识库形态**：独立部署（MaxKB 等，IIMS 只做语料推送 + 链接）vs IIMS 内嵌轻量 RAG
   （SQLite FTS5 / sqlite-vec，零外部依赖）——两方案的运维成本、检索质量、语料同步链路
   对比；结合「单 worker、SQLite、离线内网」现实给推荐。
5. **失败降级**：LLM 不可用 / 超时 / 配额耗尽 → 摘要与建议区块显示「AI 解读不可得：原因」
   （照 §4 第 3 条「拿不到的指标不要输出假值冒充」同款口径）；生成失败不重试、不影响
   巡检 / 报告 / 告警主链路（单向降级同款）；token 用量与缓存策略。
6. **数据通道**：LLM 调用点挂在哪里（巡检 worker 收尾 / 通知发送前 / 页面点按时），
   与单 worker、全局并发 1、采集锁的相互作用。

## 6. 产出稿章节结构（参照 `2026-11-13-v1.2-roadmap-planning.md` 形态）

- §0 事实底座（对照代码核实，file:line；§2 事实可直接引用，允许补充新发现）
- §1 商业产品调研（表格 + 逐产品要点）
- §2 GitHub 开源项目调研（表格：star / 最近提交 / license / 形态 / 可借鉴点）
- §3 IIMS 场景匹配评估（S1–S7 逐场景：数据 / 价值 / 成本 / 红线 / 建议档位）
- §4 架构方案探讨（§5 的六个议题）
- §5 不建议清单（红线冲突项，含 §4 列出的四个红线场景）
- §6 路线图三档建议（近期 / 中期 / 远期，每条带验收判据；与 v1.2/v1.3 既有条目的排队关系）
- §7 决策点汇总 D1–Dn（**待拍板**，代理不得替用户拍板；每条给推荐选项与理由）
- 附录 A 调研来源清单（URL + 抓取日期）
- 附录 B 未核实事项清单

篇幅不设上限，以证据密度优先；预估 600–1200 行。

## 7. 验收标准

1. `docs/plans/2026-11-18-llm-aiops-planning.md` 落盘，§0–§7 + 两附录齐全。
2. S1–S7 每个场景有明确建议档位与理由；决策点 D1–Dn 完整、不擅自拍板。
3. 调研表格每行有来源 URL 与抓取日期；时变数据注明「执行时数值」；无编造数据。
4. 不含凭据 / 内网 IP / 账号样本值；未改动 §0 约束之外的任何文件。
5. 红线场景全部出现在 §5 不建议清单。
6. 产出稿文末附「执行履历」：做了什么 / 受阻什么 / 剩余什么；若工作穷尽，写明
   「当前可执行工作已经穷尽」。
7. 本提示词状态头改为「已执行（YYYY-MM-DD）」并回填产出路径；不 commit 不 push。
