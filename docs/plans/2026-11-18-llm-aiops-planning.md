# IIMS 大模型能力接入与运维知识库——调研规划稿（讨论稿）

- 日期：2026-11-19（调研窗口 2026-11-18 ~ 11-19）
- 驱动提示词：[`docs/prompts/2026-11-18-llm-aiops-planning-prompt.md`](../prompts/2026-11-18-llm-aiops-planning-prompt.md)
- 状态：**规划稿 → 已立项并部分落地**——调研数据为 2026-11-18/19 实抓；D1 于 2026-11-19
  拍板立项，近期档三件套已实现（[`docs/designs/2026-11-19-llm-aiops-gateway-design.md`](../designs/2026-11-19-llm-aiops-gateway-design.md)）；
  D4/D7/D9 待拍板。决策点状态见 §7。
- 形态参照：[`docs/plans/2026-11-13-v1.2-roadmap-planning.md`](2026-11-13-v1.2-roadmap-planning.md)
  （事实底座 → 调研 → 场景匹配 → 架构探讨 → 不建议清单 → 三档路线 → 决策点）。

---

## 0. 事实底座（本规划的依据）

### 0.1 数据底座：LLM 的输入原料全部在手，零新埋点

| 数据 | 位置与保留（已核实） | 对 LLM 的价值 |
| --- | --- | --- |
| 巡检轮次与逐项结果 | `inspection_run` + `item_result`（180 天；fail/warning + `messages` 中文文案） | 结果解读与处置建议的核心输入 |
| 指标时序 | `metric_timeseries`（90 天）；scope 全集 = host / db_instance / flink_link / rocketmq_cluster / k8s_cluster / http_target 六个，**权威注释即 `timeseries.py:8-27` 的 docstring**（0018 迁移 SQL 行内注释不回改） | 趋势语境（"突增 / 持续恶化"判断） |
| 主动告警 | `alert_records`（180 天）；引擎六路输入：`check_host_alerts`（`alert_engine.py:97`）/ rocketmq `:256` / k8s `:366` / flink `:436` / db `:557` / http 证书 `:599`，统一走 `_threshold_triggers` `:523` 与 `process_alerts_for_run` `:654` | 告警解读、根因初判 |
| 运维待办 | `ops_todo`（迁移 0029/0030；DDL 实测 `migrations.py:917-939`：source_kind 五类、status 三态、认领/关闭/`resolve_note` 处置说明、`first_run_id`/`last_run_id`、`first_seen_at`/`last_seen_at`） | **知识库天然语料**（§4 S5） |
| 慢 SQL | `slow_sql_history`（90 天，`retention.py:56`）；MySQL 累计快照 / Doris 近 7 天窗口**两种口径不混同**（AGENTS.md §4.1） | 优化建议 |
| 主机指标 | `host_metrics`（90 天）；`cpu_usage` 是开机均值等口径差异见 AGENTS.md §4.2 | 避免口径误读 |
| 日志错误快照 | `log_error_snapshot`（90 天，`retention.py:66`） | 错误解读 |
| 接口调用统计 | `log_api_daily`（90 天）；空路径组、err/failure 双失败信号等口径见 `2026-11-17-api-call-stats-design.md` | 异常服务识别 |
| 数据同步对账 | `sync_check_run` / `sync_check_table_result`（90 天，迁移 0033 `migrations.py:1002,1011,1175`） | 差异解释 |
| Flink / RocketMQ / K8s / 证书 | 各自 check / metrics 表 + `cert_days_left` | 分区解读 |
| 按日 HTML 报告 / Excel 周报 | 磁盘自包含（`core/report.py:68` `report_filename`）；周报渲染 `reporter/xlsx_weekly.py:92` | 摘要与问答的对象 |
| Doris 只读聚合通道 | `log_query.py` **白名单 SQL + 只读执行 + TTL 缓存**（`:2` 模块声明）：ngx.summary/hourly/routes/top_uris/status/peak（`:457-487`）+ api.call_stats / api.failure_stats（`:495,501`）；查询名不在白名单即异常 `:112`、SQL 只读校验 `:116`、**导入即校验** `:638` | S6 问数的唯一合法形态先例 |

### 0.2 判定层已收敛——LLM 只能做"解读层"，这是本规划的立论前提

- 结论一律**现算**：主机摘已无 `over_threshold` 派生落库（AGENTS.md §4.2）；K8s 档位与 verdict
  不入库、`derive_status()` 是历史重建唯一入口（AGENTS.md 能力表）。阈值每类只有一个来源
  （AGENTS.md §4 第 4 条）。
- 执行器链路已定型：`executor.py:292` `_run_core`（双引擎）→ `:304` `collect_hosts_for_report`
  → `:412` `collect_and_store_timeseries`（**写失败 try/except 单向降级不拖垮巡检**）→ `:432`
  `store_run_results` → `:445` `ops_todo.sync_from_run`。**LLM 挂载点必须沿用同款单向降级。**
- AGENTS.md §4「不建议清单」**明文拒绝「K8s/DB 写操作、故障自动修复」**；K8s 全链 GET-only。
  → LLM 输出只能是**建议文案**，任何"自动执行修复"形态在仓库层面已经否死。

### 0.3 通知与降级先例（LLM 链路要挂进去的既有框架）

- 轮次通知：**只报忧** + `ESCALATE_AFTER=3` 连续失败升级（`notify.py:47`）+ 抑制窗口
  抑制窗口 `SUPPRESS_WINDOW_HOURS = 3`（`notify.py:52`；自监控 per-key 抑制为 12h，见 AGENTS.md §4.4）；
  链路级基础地址 `IIMS_BASE_URL` 按调用时读（`notify.py:57`）。
- 双通道公共层：`project_notify.send_project_notice`（`project_notify.py:73`；飞书 + SMTP
  独立失败互不阻断）；SMTP 侧函数族 `email_notify.py`：`load_smtp_config :78` /
  `send_alert_email :143` / `send_threshold_alert_email :635` / `send_plain_notice :696` /
  `send_weekly_report_email :715`（附件先例）。
- 服务端自监控：通道 = 环境变量 `IIMS_SELF_NOTIFY_WEBHOOK`（`self_check.py:71`；D1 拍板记录
  `self_check.py:10`——**全局凭据存储 v1.3 才单独设计**）。AI API key 的存放是同一个决策点（D2）。
- 「发送失败绝不影响巡检」是通用口径；「拿不到的指标不要输出假值冒充」（AGENTS.md §4 第 3 条）
  → AI 区块的失败态必须是「AI 解读不可得：原因」，不许静默空白或编造。

### 0.4 配置与部署现实

- 生产环境**连 VPN 才能访问巡检目标**；服务端 Docker 部署（`docs/dev/server-ops.md`）；
  **公网 LLM API 未必可达，内网形态必须一等公民**。
- 服务端**单 worker + 进程内调度**（AGENTS.md §2.9，`scheduler.lock` 挡多副本）——
  LLM 调用的挂载点不得破坏该假设（§4.6）。
- 技术边界：`iims/core` / `iims_server` 只允许标准库 + `requests`/`certifi` + 函数内延迟导入的
  数据库驱动（AGENTS.md §2.1）→ **LLM 接入不引 SDK，直接 OpenAI 兼容 HTTP**。
- 环境变量先例：`IIMS_BASE_URL` / `IIMS_SELF_NOTIFY_WEBHOOK` / `IIMS_NGX_LITE_DIR`。
- 迁移最新 **0033**；二级导航当前 15 入口（`web/templates/_project_nav_macro.html:57` 数据对账、
  `:64` 运维待办；新增入口需三处同步 + 守卫测试）。
- 报告装配是**纯函数 + HTML 片段列表拼装**（`core/report.py`：`_host_overview_block :752`、
  `_host_section :815` 等）→ AI 摘要区块可以是新的可选 `_ai_summary_block`，风格同现有分区。

### 0.5 两个结构性判断（§3 场景评估的立论）

1. **IIMS 已把"判定"层做完且口径收敛，缺的是"解释与处置"层**——正是 LLM 的能力区间。
   IIMS 形态应是「AI 解读员」（输入结构化事实，输出人话解读与建议），而非商业产品那种
   「自主调查 SRE」（自主调工具取证）。前者风险低一个数量级：判定零改动、无工具执行面、
   失败即降级。
2. **IIMS 有一条别人没有的知识萃取管道**：`ops_todo` 的 fail→ok 轮次配对 + 期间的
   `resolve_note`（关闭必填，DDL `migrations.py:932`）=「这个问题当时实际怎么处理的」。
   商业产品靠遥测+Slack 历史拼这个上下文（Rootly），IIMS 的等价物是结构化的、现成的。

---

## 1. 商业产品调研（2026-11-18/19 实抓）

| 产品 | 能力形态 | 数据前提 | 定价模型 | 对 IIMS 的启示 |
| --- | --- | --- | --- | --- |
| Datadog Bits AI / **Bits Investigation** | 自主调查告警、给根因与修复步骤 | Datadog 全家桶遥测 + Event Management + Workflow Automation | AI Credits 共享池（约 $500/500 credits/月，按调查次数） | 「调查」是可计价服务；IIMS 数据自产自销，无按次付费的第三方依赖——**成本结构天然占优** |
| PagerDuty AIOps | 事件降噪（ML）+ 智能编排 | 事件流接入 | classic AIOps 约 $699/月起，AI 能力另计 | 降噪/抑制是被单独付费的价值点；IIMS 抑制语义已自建（`notify.py:47,52`） |
| Grafana **Sift** | 事件详情页内自动排障调查卡 | Grafana Cloud 数据源 | 随云订阅 | 「调查卡嵌在详情页」形态 → IIMS 告警详情/待办详情的「AI 解读」按钮（S2） |
| Rootly **AI SRE** | LLM 分析 code diffs / Slack 历史 / 遥测做 RCA + 复盘；**MCP server（2025-03 起）**把事件数据暴露给外部 AI 助手；AI Timelines 实时摘要钉在 Slack | 事件 + 协作平台历史 | 席位制 | ①通知里钉一段实时摘要（S1/S2 通知附带形态）；②**MCP server 是"打开平台"的远期形态**（IIMS 已有 OpenAPI Token 体系承接） |
| incident.io | AI 命名 / 摘要 / 下一步建议 / 复盘草稿 + Scribe | 事件管理数据 | Team 约 $15/人/月 | 「复盘草稿」→ IIMS 周报 / 月度复盘可 AI 化（远期） |

**共性归纳**：商业产品全部建立在自家数据平台之上（Bits 之于 Datadog）；能力分层一致——
摘要（高频低成本）→ 调查（工具调用 RCA）→ 建议（runbook 融合）→ 问答 → 对外 MCP；
定价全部按用量或席位。**IIMS 的等价数据平台就是巡检库本身**，且已带判定与抑制语义——
我们做的是把"解释层"补上，不需要采购任何平台。

---

## 2. GitHub 开源项目调研（star 数为 2026-11-19 实抓）

| 项目 | star | license | 语言/形态 | LLM provider | 可借鉴点 | 直接部署适配度 |
| --- | --- | --- | --- | --- | --- | --- |
| [k8sgpt](https://github.com/k8sgpt-ai/k8sgpt)（CNCF） | 8.3k | Apache-2.0 | Go；CLI + operator + serve(gRPC/MCP) | openai/localai/**ollama/litellm**/customrest 等，OpenAI 兼容自托管全通 | ①**analyzer→explain 两段式**：规则先做结构化取证，LLM 只做解释——与 IIMS「判定已收敛、LLM 做解读」天然同构；②`--anonymize` 脱敏开关（对象名/标签遮蔽，但 events/日志文本遮不住——**脱敏不是全或无**）；③官方建议生产用本地模型 | 低（K8s 专用），方法论高 |
| [holmesgpt](https://github.com/robusta-dev/holmesgpt)（CNCF Sandbox） | 3.9k | Apache-2.0 | Python；CLI/server/operator/Helm | OpenAI/Anthropic/Azure/Bedrock/Gemini（自托管 README 未明示，见附录 B） | ①**agentic loop + 40+ 只读 toolsets + runbook 融合**——第三方基准 19 类故障 38 次运行 31 次命中根因、中位 45 秒（第三方声称，未复现）；②**read-only + RBAC 为默认，remediation 经 MCP opt-in**——"自动修复默认关"与 IIMS 红线同款；③查询结果大小控制（server-side 过滤 / per-tool 内存上限 / 落盘流）——长输出喂 LLM 的工程经验 | 低（K8s/云观测专用），方法论高 |
| [kagent](https://github.com/kagent-dev/kagent)（CNCF） | 4.4k | Apache-2.0 | Go+Python；K8s CRD 声明式 agent + ModelConfig + MCP；Ollama 支持 | OpenAI/Anthropic/Vertex/**Ollama**/自定义网关 | 模型配置声明化、供应商注册表 | 低（强 K8s 平台 + PostgreSQL 依赖） |
| [keep](https://github.com/keephq/keep) | 12.5k | 页面未渲染（见附录 B） | Python + Node UI；docker-compose 多变体、**air-gapped capable** | OpenAI/Anthropic/DeepSeek/Gemini/**Ollama/LlamaCPP** | ①**与 IIMS 告警链路最同构**（告警聚合/去重/富化/抑制）；②**告警富化（enrichment）**：触发时自动补历史同键、趋势上下文——S2 的上下文装配器同款概念；③YAML 声明式 workflow | 中（可独立部署旁挂，但体系庞大） |
| [itops-agent-platform](https://github.com/qinshihu/itops-agent-platform) | 965 | MPL-2.0（2026-05-27 后；此前 MIT） | TS/Node + React + **SQLite**（与 IIMS 同款）；单人开发、转型期、镜像未验证——**营销话术存疑** | 豆包/千问/DeepSeek/GLM-4/Kimi/文心 + **Ollama/LM Studio/vLLM**；统一模型池 + 回退链 + 按 provider 熔断 | ①**HITL 审批节点**（自动修复必过企微/钉钉人工审批——IIMS 直接砍掉自动执行，其审批节点对应"建议→人工采纳"）；②统一模型池 + 回退链 + 熔断——llm_gateway 设计参考；③国产模型 provider 清单最全 | 中低（可跑，但工程成熟度待察） |
| [FreeAiOps](https://github.com/lihaiya/FreeAiOps) | 51 | **自相矛盾**（侧栏 MIT / README Apache-2.0） | Go；活动稀疏、部署文档未完成 | 未说明具体供应商 | 参考价值低——仅证明国内需求存在 | 低 |
| [aliyun/sysom-ai](https://github.com/aliyun/sysom-ai) | —（阿里云出品） | — | MCP 工具集：20+ 系统诊断工具、200+ 指标，供 Qwen Code 等 AI 助手调用 | 经 MCP 宿主 | **把巡检聚合查询封装成 MCP 工具**对外开放（远期，与 Rootly MCP 同款） | 方法论 |

**知识库平台（S5 选型依据，2026-11-19 实抓）**：

| 平台 | star | license | 栈 | 对 IIMS 的意义 |
| --- | --- | --- | --- | --- |
| [MaxKB](https://github.com/1Panel-dev/MaxKB) | 23.2k | **GPL-3.0** | Django + Vue + LangChain + **PostgreSQL/pgvector**；Docker 一行起、有国内离线安装包；模型无关（DeepSeek/Qwen/**Ollama**） | 部署最轻的知识库问答，运维知识库社区首选；进程隔离部署不构成 GPL 分发问题，**改造打包进 IIMS 发行版则传染**（D4 需知悉） |
| [RAGFlow](https://github.com/infiniflow/ragflow) | 94.4k | Apache-2.0 | Go 核心（v1.0.0，2026-11-06）+ **DeepDoc 深度文档理解**（OSS CPU 推理）+ 模板分块；Docker Compose 需 ES/Infinity + MySQL + MinIO + NATS + KVRocks，推荐 4C16G | 文档解析最强但**依赖栈最重**——对 IIMS"单 worker、SQLite、内网"现实过重 |
| [Dify](https://github.com/langgenius/dify) | 161.4k | Dify OSS License（Apache 2.0 加条款） | Python + Next.js；工作流画布 + Agent + RAG；任意 OpenAI 兼容模型；Docker Compose 2C4G 起 | 通用 AI 应用平台，**不是知识库专用**——对单点需求过泛 |
| [FastGPT](https://github.com/labring/FastGPT) | 30.1k | FastGPT OSS License（**允许商用后端、禁 SaaS 转售**） | TS/Next.js；RAG 混合检索 + 重排；TXT/MD/HTML/PDF/Docx/PPTX/CSV/XLSX + URL + API 知识库；AI Proxy 聚合；中文第一 | 中文语料与检索工程均衡，license 内部部署无碍；Docker 一行起 |

**开源启示汇总（四条）**：
1. 行业收敛于「**结构化取证 → LLM 解释**」两段式（k8sgpt 的 analyzer→explain）——IIMS 判定层
   已收敛，恰好站在两段式的第一段已完成的位置；
2. 自动修复在头部项目里一律 **opt-in 或干脆没有**（holmesgpt 经 MCP opt-in）——"只建议不执行"
   是主流安全选择，不是 IIMS 的保守；
3. **自托管 provider（Ollama/vLLM/localai）在 k8sgpt / keep / kagent / itops 四家全是一等公民**
   ——内网部署是行业标准路径，不是我们的特殊约束；
4. **runbook 融合是 holmesgpt 领先 k8sgpt 的关键**（第三方基准）——IIMS 做 S2/S5 时应优先把
   团队预案文档喂进上下文，而不是裸问模型。

---

## 3. IIMS 场景匹配评估（S1–S7）

> 成本档：S ≈ 1-2 天，M ≈ 3-5 天，L ≈ 1-2 周（沿用 v1.2 规划稿口径）。
> 「红线冲突」列凡出现即指向 §5。

### S1 巡检报告 AI 摘要 —— **近期做**

| 维度 | 评估 |
| --- | --- |
| 数据在手？ | 全部在手：当轮 `item_result`（`executor.py:432` 已落库）+ 六 scope 时序对比 + 历史轮次。零新埋点 |
| 用户价值 | ★★★——日报/周报目前是"数据 + 结论"，没有"人话总述"；管理层与值班都需要一段可读摘要 |
| 成本 | S~M（gateway 落地 + 脱敏 + 报告区块 + 生成时机） |
| 红线冲突 | 无（脱敏后）；AI 区块带「AI 生成」标识、不改 verdict 口径、失败显示「AI 解读不可得：原因」 |
| 实现要点 | `core/report.py` 新增可选 `_ai_summary_block`（片段列表拼装风格同 `:752/:815`）；生成与缓存落库时机见 §4.6 三选项（D5 拍板）；飞书/邮件通知正文附短版摘要可选（复用 `send_plain_notice :696`，**必须**走 notify 抑制框架，不另起链路） |
| 建议 | **gateway 的第一个消费者**——用它验证整条链路（配置→脱敏→调用→降级→缓存）最划算 |

### S2 告警 / 待办根因初判与处置建议 —— **近期~中期做**

| 维度 | 评估 |
| --- | --- |
| 数据在手？ | 全部在手：`alert_records` / `ops_todo`（**历史同键轮次 + `resolve_note`**）+ `item_result.messages` + 时序近 7 天 |
| 用户价值 | ★★★——值班排障最痛的一段；keep 的 enrichment 概念直接对应 |
| 成本 | M（上下文装配器 + 详情页按钮 + 结果缓存；runbook 融合中期加） |
| 红线冲突 | 建议绝不自动执行（§5 第 1 条）；建议区块独立展示，**不写回** verdict/告警/待办任何字段 |
| 实现要点 | 页面点按「AI 解读」（告警详情 / 待办详情），**不做通知自动附带**（成本 + 刷屏风险，D6）；上下文装配白名单：同键历史 N 次 fail 与恢复时刻、当前值与阈值、近 7 天趋势、同项目同时段其它告警（关联性）；装配为结构化 JSON 喂 LLM；同键 24h 缓存复用 |
| 建议 | 近期做最小版（点按 + 现有数据），中期接 runbook |

### S3 慢 SQL 优化建议 —— **中期**

- 数据在手：`slow_sql_history`（digest 文本、次数、耗时、示例语句）。
- 价值 ★★☆；成本 S~M。
- 红线：**两种口径不混同**（MySQL 累计快照 / Doris 7 天窗口，AGENTS.md §4.1）——AI 文案必须
  带口径标注；SQL 原文可能含业务表名/参数值，公网形态需脱敏（D3）。
- 建议只是提示（索引/改写方向），绝不是操作；与「系统全程只读、绝不代改库」一致。

### S4 日志错误快照解读 —— **中期（可与 S3 同批）**

- 数据在手：`log_error_snapshot`（90 天）+ `log_api_daily`。
- 价值 ★★☆；成本 S。
- 红线：堆栈可能含路径/主机名/IP——同 D3 脱敏档位；解读不得替代 err/failure 双信号口径
  （`2026-11-17-api-call-stats-design.md` 已钉死的口径）。

### S5 运维知识库 + RAG 问答 —— **中期启动，语料沉淀近期零成本开始**

- 语料（四路，全部在手或零成本新增）：
  1. `ops_todo.resolve_note`（人工处置说明，关闭必填——**已在积累**，DDL `migrations.py:932`）；
  2. **fail→ok 配对轮次 + 期间指标**（独家管道，§0.5 第 2 条）；
  3. 团队预案/手册文档导入（与 S2 的 runbook 融合是同一条路）；
  4. 告警处置记录（`alert_records` 的 acknowledged/resolved 流转）。
- 价值 ★★★（长期复利、新人上手、故障复发时按历史处置推荐）；成本 M~L。
- 红线：语料落库与外发都过脱敏；**RAG 答案必须带出处**（哪次待办 / 哪份文档）——无出处的
  生成内容不给展示（防幻觉的可操作护栏）。
- 形态取舍见 §4.4（D4 拍板）；入口形态：二级导航第 16 入口或告警/待办详情页内嵌问答。
- **近期唯一动作**：待办关闭表单的处置说明加一句引导文案（"处置说明将沉淀进知识库，请写清
  操作步骤"）——文案级改动，让管道从今天开始积累高质量语料。

### S6 自然语言问数 —— **远期**

- 数据在手：SQLite 只读 + `log_query.py` 白名单机制先例（`:112` 查询名异常 / `:116` 只读校验 /
  `:638` 导入即校验）。
- 价值 ★★☆；成本 M~L。
- **红线（硬）**：绝不做「自然语言 → 任意 SQL」。唯一合法形态 = **意图分类 → 预置聚合口径**：
  LLM 只输出白名单查询名 + 参数（日期/上限），SQL 文本永远来自白名单，返回带来源轮次与
  「近似口径」脚注（照 ngx-lite 页脚注先例）。
- 档位：远期——S1/S2 验证 gateway 价值后再评估投入。

### S7 单份报告问答 —— **远期**

- 数据在手：磁盘 HTML 报告；更优是轮次重建 payload（`executor._*_report_payload_from_run` 先例，
  K8s/RocketMQ 分区重建已验证该路径）。
- 价值 ★★☆（"这份报告哪里要注意"）；成本 M。
- 红线：问答走 JSON API + 独立页面，**绝不进报告 iframe 沙箱**（`CSP default-src 'none'` +
  无 allow-scripts 是刻意的安全边界，AGENTS.md 报告节）。
- 档位：远期（与 S6 同评估）。

---

## 4. 架构方案探讨（给取舍与建议，不定论——拍板见 §7）

### 4.1 LLM 接入层

- 新模块建议名 `iims_server/llm_gateway.py`：唯一 HTTP 出口、OpenAI 兼容 `/chat/completions`、
  provider 注册表（公网 API / 内网 vLLM / Ollama 三形态同协议）、超时、**失败不重试**、
  结构化错误归类（中文：未配置 / 不可达 / 超时 / 配额耗尽 / 返回格式错误）。
- 环境变量（照 `self_check.py:71` / `notify.py:57` 先例，**按调用时读**）：
  `IIMS_LLM_BASE_URL` / `IIMS_LLM_API_KEY` / `IIMS_LLM_MODEL` / `IIMS_LLM_ENABLED`；
  **缺省 disabled**——不配置 = 全站 AI 功能静默关闭（区块显示「AI 解读不可得：未配置」，
  不白屏不报错）。
- vLLM 与 Ollama 都暴露 OpenAI 兼容端点 → **一个 HTTP 客户端通吃内外网**；provider 切换 =
  改环境变量，零代码。不引任何 SDK（§0.4 技术边界，`requests` 即可）。
- itops 先例可吸收：统一模型池 + 回退链 + 按 provider 熔断——首版可只做单 provider，回退链
  列入 D8 议题。

### 4.2 内网 vs 公网

| | 公网 API（DeepSeek/Qwen API 等） | 内网自托管（vLLM / Ollama） |
| --- | --- | --- |
| 质量 | 高 | 看模型（摘要/解读级任务 7B~32B 已够） |
| 数据出网 | 是（脱敏档位 D3 承重） | **否** |
| 可达性 | VPN 内网可能不可达 | 恒可达 |
| 成本 | 按 token 持续付费 | 一次性 GPU / 复用现有算力 |
| 运维 | 零 | 多一个模型服务（Docker 单容器可接受） |

建议：**架构上两形态一等公民（k8sgpt/keep/kagent/itops 四家先例），部署上内网优先**——
数据敏感性 + VPN 现实双因素。候选模型（中文好、社区活跃）：Qwen2.5/Qwen3 系列、
DeepSeek-V3/R1 蒸馏版、GLM-4 系列；显存档位为经验值未实测（附录 B）：7B~14B 量化单卡
24GB 可跑摘要/解读级任务，72B 级需多卡——**真机 PoC 是 D7 的前置**。

### 4.3 脱敏边界（结构性，非 prompt 约束）

- 实现位置：`iims/core/llm_redact.py`（建议名）**纯函数**——输入装配好的上下文 dict，
  输出脱敏后 dict，单测钉住；调用方（gateway）只接受脱敏后产物。
- 装配白名单制：只装配白名单字段（指标名/数值/verdict/messages 文案/时间戳/对象代称）；
  **结构性绝不装配**：连接串、密码字段、令牌哈希、SSH 凭据、SMTP 密码、webhook URL——
  与「凭据绝不进日志」同一实现哲学：字段不存在，而不是靠遮盖。
- **D3 拍板项**：内网 IP / 主机名 / 实例名在公网 provider 下是否代称化。推荐保守档：
  公网形态只喂指标与判定（不喂 messages 全文、对象一律代称化，映射表留本地）；
  内网形态不代称（不出网无此问题）。k8sgpt 的 `--anonymize` 承认 events/日志文本遮不住
  ——印证"文案全文"是脱敏最难的部分，保守档直接绕开。

### 4.4 知识库形态（D4）

| | 方案 A：独立部署（MaxKB / FastGPT） | 方案 B：IIMS 内嵌轻量（SQLite FTS5 / sqlite-vec） |
| --- | --- | --- |
| 检索质量 | 向量 + 重排，质量高 | FTS5 中文按字切分（unicode61），关键词级可用、语义级弱；语义检索需 embedding 模型（新依赖） |
| 运维面 | 多一套系统（MaxKB 一容器起；RAGFlow 栈太重不推荐） | 零外部依赖，随现有备份走 |
| 语料同步 | 需开发推送管道（API/SDK 均有） | 直接写库，同事务 |
| 问答 UI | 现成 | 需自写页面 |
| license | MaxKB **GPL-3.0**（进程隔离部署无碍，打包进发行版传染）；FastGPT 允许商用后端 | 无 |
| 单 worker 兼容 | 独立进程，无冲突 | SQLite 写入需避开采集/巡检高峰（单写者现实） |

建议：**两阶段**。近期不建检索，只做语料管道（S5 近期动作）；中期按 D4 拍板——
团队接受多运维一套 → **MaxKB（最轻）或 FastGPT（license 干净、中文好）**独立部署，
IIMS 做语料推送 + 详情页链接；要求零依赖 → FTS5 内嵌起步（关键词检索已覆盖"查历史处置"
主场景）。RAGFlow / Dify 对本场景过重，不推荐。

### 4.5 失败降级（硬约束）

- 「AI 解读不可得：原因」口径（未配置 / 不可达 / 超时 / 配额耗尽 / 返回格式错误，中文可操作）。
- 单向降级：所有 LLM 调用 try/except 包住，**绝不影响巡检 / 报告 / 告警 / 待办主链路**
  （同款先例：`executor.py:412` 时序写入失败不拖垮巡检）。
- 失败不重试、不排队；原因进运行日志（`logging_setup` 命名空间），**API key 绝不进日志**
  （2026-11-08 logging 设计红线的外发同款）。

### 4.6 数据通道（挂载点与单 worker 的相互作用）

| 挂载方案 | 机制 | 取舍 |
| --- | --- | --- |
| a) 报告惰性生成 | 首次打开报告时生成 + 缓存落库，二次直读 | 实现最简；首次打开慢 10-60s（前端提示"生成中"） |
| b) worker 收尾异步线程 | 照 `:412` 时序位置但需评估 SQLite 跨线程（执行器先例：worker 自己开连接，AGENTS.md §3 第 1 条） | 在锁外不拖轮次，但线程约束要设计稿阶段核实 |
| c) 调度独立 cron job | 照 `weekly-report-tick` 先例（0032 `api-call-stats-tick` 同款），逐项目生成当日摘要 | **完全避开巡检链路，最稳**；错过不补跑（第五份调度同款口径） |

推荐：**S1 用 c 或 a 起步**（D5 拍板）；S2/S7 走页面点按同步调用（FastAPI sync 路由线程池，
不占 worker 锁、不碰采集锁）+ 24h 同键缓存；S5 问答同 S2。

---

## 5. 不建议清单（红线冲突，任何方案不得触碰）

| # | 提议 | 冲突红线 |
| --- | --- | --- |
| 1 | 故障自动执行修复 | AGENTS.md §4 不建议清单明文；holmesgpt 亦仅 opt-in——"只建议不执行"是行业主流安全选择 |
| 2 | LLM 参与 verdict / 阈值判定 | §4 第 4 条阈值唯一来源；AI 文案**不得写回** verdict/warnings/告警/待办的任何结构化判定字段 |
| 3 | 巡检数据原样外发（含凭据字段、连接串、令牌哈希的装配面） | 凭据红线；结构性白名单脱敏（§4.3），非 prompt 约束 |
| 4 | 自然语言 → 任意 SQL 直连库 | 只允许白名单查询名（`log_query.py:112` 机制）；LLM 只选名与参数 |
| 5 | 为 AI 摘要另建一套聚合/判定 | 复用 `report.py` / `alert_engine` / 时序既有装配；口径分叉即 bug |
| 6 | AI 内容混入结构化结论（新"AI 结论"列、AI 改判色） | AI 区块是展示层 + 标识；「结论一律现算」延伸 |
| 7 | 桌面端加 AI 功能 | v1.0 冻结 |
| 8 | 凭据进 LLM 上下文或"让 AI 登上去看看" | 凭据红线；AI 永远只见脱敏产物 |
| 9 | 为 AI 引入多 worker / 多副本 | §2.9 单 worker + 进程内调度是承重假设 |
| 10 | AI 摘要通知绕过 notify 抑制框架另起链路 | 「只报忧」+ 抑制是防刷屏承重口径；AI 通知若做必须复用 |

---

## 6. 路线图三档建议（与 v1.2/v1.3 既有条目排队：AI 档不与 v1.2 收尾三项抢资源）

### 近期 v1.2.x~v1.3（约 1-2 周）

| 条目 | 验收判据 |
| --- | --- |
| LLM gateway + 环境变量 + provider 抽象 + 脱敏纯函数 + 降级口径 | 不配置 env 时全站无 AI 痕迹（不白屏不报错）；单测钉脱敏白名单 |
| S1 报告 AI 摘要 | 配置内网 Ollama/vLLM 后报告出带标识摘要；拔掉模型服务 → 区块显示不可得原因、巡检/告警/待办零影响 |
| S2 告警/待办「AI 解读」按钮 | 点按 10-60s 出建议（进度提示），同键 24h 缓存；建议区块独立、不写回任何判定字段 |
| S5 语料引导文案 | 待办关闭表单出现沉淀引导（文案级） |

### 中期 v1.3~v1.4

| 条目 | 验收判据 |
| --- | --- |
| S3 慢 SQL 建议 + S4 日志解读 | 两口径标注不混同；脱敏档位与 S1 一致 |
| S5 知识库一期（D4 拍板后） | 语料管道（待办关闭沉淀 + fail→ok 物化）+ 检索问答；**答案必带出处** |
| runbook 导入（与 S2 融合） | 预案文档进上下文；命中预案的建议标注"依据：xx 预案" |

### 远期 v1.4/v2.0

| 条目 | 验收判据 |
| --- | --- |
| S6 问数 | 意图分类只选白名单查询名；返回带来源与近似口径脚注 |
| S7 报告问答 | JSON API + 独立页；沙箱边界零改动 |
| MCP server 只读暴露（Rootly / sysom-ai 先例） | 依赖 OpenAPI Token 体系；GET-only |

---

## 7. 决策点汇总（拍板状态已回填；落地细节见设计稿 §1）

> **拍板记录（2026-11-19）**：D1 立项已拍板；D2/D3/D5/D6/D8 按推荐档随实现落地
> （**D5 修正为 worker 同步生成**——探查确认报告写盘与重建视图共用 `render_html`，
> 只有 worker 时机能把摘要烘进自包含报告文件，理由见设计稿 §1）；D4/D7/D9 留中期/真机 PoC 前。
> 近期档三件套（gateway + S1 + S2）已实现：[`docs/designs/2026-11-19-llm-aiops-gateway-design.md`](../designs/2026-11-19-llm-aiops-gateway-design.md)。

| # | 议题 | 推荐 | 备选 | 状态 |
| --- | --- | --- | --- | --- |
| D1 | 是否立项 AI 能力（gateway 是一切前提） | **立项**，近期档三件套（gateway + S1 + S2 最小版） | 先只做 gateway + S1 观察价值 | ✅ 已拍板立项（2026-11-19），已实现 |
| D2 | LLM API key 存放 | **环境变量先行**（`IIMS_LLM_*`，照自监控 D1 先例；全局凭据存储 v1.3 统一收编） | admin 全局配置页（提前做 v1.3 凭据存储） | ✅ 已落地（设计稿 §1/§3） |
| D3 | 公网 provider 脱敏档位 | **保守档**：公网只喂指标与判定、对象代称化，不喂 messages 全文 | 中间档：messages 过正则兜底后喂 | ✅ 已落地（`public` 默认档，设计稿 §3） |
| D4 | 知识库形态 | **两阶段**：近期语料管道；中期 MaxKB / FastGPT 独立部署（二选一再拍）或 FTS5 内嵌 | 一步到位独立部署 | ⏸ 待拍板（中期） |
| D5 | S1 摘要生成时机 | **调度独立 cron job**（最稳，第五份调度同款口径）或报告惰性生成 | worker 收尾异步线程（需核实跨线程约束） | ✅ 已落地，**修正为 worker 同步生成**（烘焙进报告文件，理由见设计稿 §1） |
| D6 | S2 建议是否进通知 | **不进**（页面点按先行）；成熟后评估随 `send_project_notice` 附带且走抑制 | 直接进通知（有刷屏与成本风险） | ✅ 已落地（不进通知 + 24h 缓存） |
| D7 | 内网模型选型与算力 | 真机 PoC 后定（候选 Qwen / DeepSeek 蒸馏 / GLM-4；先 7B~14B 量化） | 直接采买公网 API 过渡 | ⏸ 待拍板（gateway 与 provider 无关，不阻塞） |
| D8 | AI 功能开关粒度 | **全局 env 开关先行**；项目级后续按需 | 项目级一步到位 | ✅ 已落地（全局 env） |
| D9 | 成本护栏（仅公网形态需要） | 月度 token 预算 + 超限自动降级为「不可得：配额耗尽」 | 不设护栏（内网形态无此项） | ⏸ 待拍板（公网部署前） |

---

## 附录 A 调研来源清单

| 来源 | URL | 抓取日期 |
| --- | --- | --- |
| k8sgpt 仓库页 | https://github.com/k8sgpt-ai/k8sgpt | 2026-11-19 |
| holmesgpt 仓库页 | https://github.com/robusta-dev/holmesgpt | 2026-11-19 |
| kagent 仓库页 | https://github.com/kagent-dev/kagent | 2026-11-19 |
| keep 仓库页 | https://github.com/keephq/keep | 2026-11-19 |
| itops-agent-platform 仓库页 | https://github.com/qinshihu/itops-agent-platform | 2026-11-19 |
| FreeAiOps 仓库页 | https://github.com/lihaiya/FreeAiOps | 2026-11-19 |
| aliyun/sysom-ai（含 MCP README 与阿里云文档） | https://github.com/aliyun/sysom-ai | 2026-11-19 |
| MaxKB 仓库页 | https://github.com/1Panel-dev/MaxKB | 2026-11-19 |
| RAGFlow 仓库页 | https://github.com/infiniflow/ragflow | 2026-11-19 |
| Dify 仓库页 | https://github.com/langgenius/dify | 2026-11-19 |
| FastGPT 仓库页 | https://github.com/labring/FastGPT | 2026-11-19 |
| Datadog Bits Investigation 产品页 | https://www.datadoghq.com/product/ai/bits-investigation | 2026-11-18（初查） |
| Grafana Cloud（Sift） | https://grafana.com/docs/grafana-cloud/ | 2026-11-18（初查） |
| AI SRE 开源工具横评（sherlocks.ai） | https://www.sherlocks.ai/open-source-ai-sre | 2026-11-18（初查） |
| Rootly vs incident.io 功能对比 | https://rootly.com/sre/rootly-vs-incident-io-feature-comparison-2025-differences | 2026-11-19 |
| 开源 RAG 平台横评（腾讯云社区） | https://cloud.tencent.com/developer/article/2441799 | 2026-11-18（初查） |
| GitHub topic: aiops | https://github.com/topics/aiops | 2026-11-18（初查） |

## 附录 B 未核实事项

1. **holmesgpt 自托管 provider 支持**：仓库页只列 OpenAI/Anthropic/Azure/Bedrock/Gemini，
   未明示 OpenAI 兼容自托管（社区常经 LiteLLM 转接——**未核实**）；若 D7 选内网，此项需实测。
2. **keep 的 license**：仓库页未渲染 license 名（LICENSE 文件未查）。
3. **holmesgpt 第三方基准数字**（19 类故障 38 次运行 31 次命中、中位 45 秒）：sherlocks.ai
   文章声称，**未复现**，只作方法论参考不作采购依据。
4. **FreeAiOps license 自相矛盾**（侧栏 MIT / README Apache-2.0）；"运营商生产环境使用"为
   作者自述，无法核实。
5. **itops-agent-platform**：转型期镜像未验证（README 自述）；单人开发，工程成熟度存疑。
6. k8sgpt / keep / holmesgpt / kagent 的**最近提交日期**页面未渲染，本稿只引用了实抓 star 数；
   活跃度结论（"活跃"）基于 CNCF 项目身份与提交规模推断。
7. **开源模型显存档位**（7B~14B 量化单卡 24GB 跑摘要级任务）为经验值，**未实测**——D7 真机
   PoC 的前置。
8. 商业产品定价（Datadog AI Credits ~$500/500、PagerDuty AIOps ~$699/月、incident.io
   ~$15/人/月）为 2026-11-18/19 检索值，随官网当期浮动。
9. `metric_timeseries` 六 scope 以 `timeseries.py:8-27` docstring 为准（0018 迁移 SQL 行内
   注释仍写两 scope，不回改——仓库既定口径），引用时勿对账到旧注释。

## 执行履历（2026-11-19）

- **已做**：代码事实核查 11 项（timeseries scope docstring / ops_todo DDL / retention 白名单 /
  log_query 白名单与校验点 / notify 常量 / email_notify 函数族 / executor 链路顺序 /
  alert_engine 六路 / self_check 环境变量 / 迁移 0033 / 导航条目）；调研对象 16 个中 13 个
  实抓（4 个并发限流后重试成功；FreeAiOps 系低活跃项目如实降级）；S1–S7 逐场景评估；
  架构六议题；不建议清单 10 条；决策点 D1–D9；提示词两处列名笔误修正
  （`resolved_note` → DDL 实测 `resolve_note`）。
- **受阻**：WebFetch 并发限流导致部分抓取重试（不影响结论完整性）；GitHub 页面不渲染
  最近提交日期与部分 license（已列入附录 B）。
- **剩余**：D1–D9 拍板（用户）；拍板后设计稿（`docs/designs/`）；内网模型真机 PoC（D7 前置）。
  **除拍板与 PoC 外，当前可执行工作已经穷尽。**
