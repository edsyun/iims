# 运维统一门户（Portal + SSO + 消息/待办 + AI 智能体）——调研规划稿（讨论稿）

- 日期：2026-11-20
- 状态：**规划稿 → 已拍板（2026-11-20，D1-D9 按推荐档）**——拍板记录与落地设计稿见 §5；
  P0 设计稿：[`docs/designs/2026-11-20-unified-ops-portal-p0-design.md`](../designs/2026-11-20-unified-ops-portal-p0-design.md)。
  IIMS 侧"现状"均已逐条对照代码核实（file:line 可查，核实日期 2026-11-20）；
  外部调研数据为 2026-11-20 实抓（star 数为检索快照值，见附录 B）。
- 种子与方向性输入（2026-11-20 会话拍板）：「sso + portal + agent / 消息 / 待办 / 统一入口」；
  **①新建独立门户系统**（不是 IIMS 自己长成门户，IIMS 是被集成方）；**②agent 指 AI 智能体**
  （延续 2026-11-18 LLM-AIOps 方向，不是主机侧 iims-agent）。
- 形态参照：[`2026-11-18-llm-aiops-planning.md`](2026-11-18-llm-aiops-planning.md)
  （事实底座 → 调研 → 方案探讨 → 不建议清单 → 三档路线 → 决策点）。

---

## 0. 定位与事实底座

### 0.1 先立靶子：门户是什么、不是什么

- **门户 = 身份（SSO）+ 入口（应用聚合）+ 消息（通知聚合）+ 待办（工作项聚合）+ AI 助手（会话入口）**。
  一次登录、一个页面看清"哪些系统在喊你处理什么"。
- **门户不是巡检系统**：不做判定、不做采集、不存任何巡检口径。阈值唯一来源（AGENTS.md §4 第 4 条）、
  结论一律现算（§4.2）等口径全部留在 IIMS——门户复制一份就是口径分叉，即 bug。
- **IIMS 的角色**：第一批被集成的应用——提供 OIDC 登录打通、消息/待办上报、AI 智能体的数据后端。
- **与 LLM-AIOps 规划稿的关系**：那稿立的是「IIMS 内的 AI 解读员」（近期档已落地）；本稿立的是
  「门户侧统一入口与智能体」——两者互补不重叠，红线共用（§3）。

### 0.2 IIMS 侧集成面（能对外提供什么，已核实）

| # | 事实 | 证据 |
| --- | --- | --- |
| F1 | 认证 = 本地密码（core 纯函数 `core_auth.make_password_record`，服务端 `auth.py:145` 复用）+ cookie 会话（`deps.py:46` `SESSION_COOKIE="iims_session"`，itsdangerous 签名 `auth.py:234`）+ CSRF 双 cookie。**全仓无任何 SSO 代码**（OIDC/OAuth/CAS/LDAP/SAML grep 零命中，2026-11-20 核实） | `web/deps.py:46`、`auth.py:145,234` |
| F2 | OpenAPI Token 双认证已落：`Authorization: Bearer` 头**在场即切换**凭据体系、无效**绝不回落 cookie**。但**可经 Token 访问的只有 3 条 GET 读路由**（告警列表 / 告警详情 / 指标趋势）；写路由（状态流转、批量更新）保持 cookie + CSRF——令牌**在结构上**发不出写请求，这是 2026-11-14 设计的刻意安全决策 | `web/deps.py:134`（`get_principal`）、`web/routes_alerts.py:117,150,241`（GET）、`:165,201`（写） |
| F3 | **待办没有 Token 面**：`/projects/{id}/todos` GET + 认领/关闭两条 POST 全是 cookie 会话路由——门户要拉待办必须扩 Token 面（读）或改用推送 | `web/routes_ops_todo.py:70,110,151` |
| F4 | 通知已有两条产出链（飞书 + SMTP 双通道，公共层 `send_project_notice` 独立失败互不阻断）；策略 = **只报忧** + `ESCALATE_AFTER=3` 连续失败升级 + 抑制窗口（轮次通知 3h / 自监控与待办 12h）；链接前缀 `IIMS_BASE_URL` 按调用时读。**都是"推给外部通道"，没有"存下来供聚合"的消息表**；webhook / SMTP 密文是项目级 AAD 绑 slug | `notify.py:47,52`、`project_notify.py:73`、`self_check.py:71` |
| F5 | 待办语义已闭环：`ops_todo` 表（迁移 0029/0030）——同对象至多一行未结（部分唯一索引 `idx_ops_todo_open`）、认领/关闭必填 `resolve_note`、12h 抑制**跨行继承**。**待办的"事实"在 IIMS**；门户做聚合视图还是复制语义，倾向前者（§2.4） | `migrations.py:917,942`、`dao/ops_todo.py` |
| F6 | IIMS 内 AI 已有出口与规范：`llm_gateway`（全仓唯一 LLM HTTP 出口、`IIMS_LLM_*` 按调用时读、`BASE_URL` 空 = 全站关、失败不重试）+ `llm_redact` 两档脱敏 + S1 报告摘要 + S2 解读（唯一端点 `POST /projects/{id}/ai/interpret`，24h 同键缓存）。**门户 agent 不应再建一条平行 LLM 链路**（D7） | `llm_gateway.py:49-53`、`web/routes_ai.py:61` |
| F7 | 报告 HTML 的 CSP 是 `frame-ancestors 'self'`——**门户 iframe 嵌报告被结构性挡住**；应用页面（非报告）是否设 frame 头未核实（附录 B） | `web/routes_inspection.py:384` |
| F8 | 部署现实：Docker + nginx（`docs/dev/server-ops.md`）、生产 VPN 内访问；通知里的报告链接已是"入口跳转"的雏形。门户部署在同内网 | `docs/dev/server-ops.md` |
| F9 | 服务端**单 worker + 进程内调度**是承重假设——门户侧拉数据只能走 HTTP 只读（不碰 SQLite），推送复用既有通知链路单向降级 | AGENTS.md §2.9 |
| F10 | 版本 1.1.6；二级导航 16 入口；主机 agent 通道 `/api/agent/*` 自有令牌体系、不认 cookie（SSO 改造不波及） | `iims/__init__.py:36`、AGENTS.md §4.3 |

### 0.3 结构性判断（方案探讨的立论）

1. **IIMS 把"数据与判定"做完了，缺的是"人的一站式入口"**：值班员现在要盯飞书群、邮箱、IIMS
   （告警 / 待办 / 各看板分散在 16 个入口）。门户的价值主张 = 一次登录 + 一个页面聚合所有
   "在喊你的东西"，而不是再造一个巡检界面。
2. **门户从第一天就是多系统的**：本期只有 IIMS 一个被集成方，但消息/待办模型必须带
   `source_system` 维度——否则第二个系统接入时模型返工。这是"独立门户系统"区别于
   "IIMS 加一个消息页"的根本理由。

---

## 1. 调研（2026-11-20 实抓）

### 1.1 SSO IdP（身份源）

| 产品 | star（检索值） | license | 栈/形态 | 协议 | 对本项目的意义 |
| --- | --- | --- | --- | --- | --- |
| [Keycloak](https://github.com/keycloak/keycloak) | ~27k | Apache-2.0 | Java/Quarkus，**重** | OIDC/OAuth2/SAML/LDAP/社交登录，最全 | 功能最全但资源大头：官方 sizing 1 万缓存会话 ≈ **1250MB RAM**、空载 ≈ 1000MB（keycloak.org 多集群 sizing 文档）——对内网单点场景是奢侈品 |
| [Casdoor](https://github.com/casdoor/casdoor) | ~14k | Apache-2.0 | **Go 单二进制，轻** | OIDC/OAuth2/SAML/CAS/LDAP | **轻量与中文生态双优**：中文 UI、微信/钉钉/飞书等国内登录一等公民；2026 起官方博客还主打「AI 智能体身份（MCP OAuth 授权）」——与本稿 D7 议题同向 |
| Authentik | —（未核实，附录 B） | 未核实 | Python/Django + JS | OIDC/SAML/LDAP | 社区自托管口碑好（UI 现代）；license 模式需核实后再进短名单 |
| ZITADEL | —（未核实） | 未核实 | Go | OIDC/SAML | 多租户与 API-first 强，对本场景（单组织内网）能力过剩 |
| Authelia | —（未核实） | — | Go，**极轻** | OIDC + forward-auth | 反向代理鉴权形态，无完整用户管理 UI——若只要"最小 SSO"的备选 |

**结论建议**：推荐 **Casdoor** 进短名单（轻 + 中文 + Apache-2.0 + 协议全）；要 SAML/企业级
特性才考虑 Keycloak；**若公司已有 IdP（CAS / AD / LDAP），直接接入它——D2 的关键前置是
先弄清公司现状**（附录 B 第 7 条，仓库里查不到）。

### 1.2 自托管门户/面板（为什么不能直接拿来当门户）

| 项目 | star（检索值） | 能做什么 | 缺什么 |
| --- | --- | --- | --- |
| [gethomepage/homepage](https://github.com/gethomepage/homepage) | ~25-26k | 链接聚合 + 状态点 + 服务 API 小组件；配置文件驱动 | **无消息中心 / 无待办语义 / 无自有权限体系** |
| Dashy | ~20k | 同上，更轻、主题深 | 同上 |
| Homarr | ~7-8k | 拖拽编排 + 内置简单认证 | 同上；内置 auth 与"OIDC 全家桶 SSO"不是一个量级 |

**结论**：面板类只解决"链接聚合"，解决不了消息中心（按系统分栏、已读未读、点进去处理）、
待办中心（工作项语义）与 AI 会话入口——**门户壳必须自建**；面板的卡片/状态点交互可作参考。
 Homarr/Homepage 的 license 未逐一核实（本稿不引入其代码，只作形态参考，见附录 B）。

### 1.3 消息聚合通道（消息中心的延伸，不是消息中心本身）

- [ntfy](https://github.com/binwiederhier/ntfy)（~34.7k）与 [Gotify](https://github.com/gotify/server)
  （~16k）：Go 单二进制统一推送端点 + 手机 App 收件箱；ntfy 主题订阅 + ACL 更细，Gotify
  更轻（空载 ~5MB）。来源：SelfHost Atlas 对比页与 vezpi 博客（附录 A）。
- 两者是**推送基础设施**，没有"Web 端按系统分栏 + 已读未读 + 跳转处理"的工作台语义。
- **对本项目的意义**：若消息要延伸到手机推送（值班不在电脑前），ntfy/Gotify 可作为门户之外
  的**第四通道**接入 IIMS 通知公共层（与飞书/SMTP 并列，单向降级同款）；Web 消息中心本身仍自建。

### 1.4 AI 智能体平台（交叉引用，不重复调研）

- Dify / FastGPT / MaxKB / RAGFlow 及 AI-SRE 六家（k8sgpt / holmesgpt / kagent / keep /
  itops / sysom-ai）已于 2026-11-18/19 实抓，结论见
  [`2026-11-18-llm-aiops-planning.md`](2026-11-18-llm-aiops-planning.md) §1-§2 与 D4，仍然适用。
- 本稿只补一个**结构性差异**：那稿的场景是「IIMS 内解读员」——输入是装配好的结构化事实，
  风险低；门户 agent 的场景是「对话式入口」——输入是用户自然语言，agent 需要**自主取数**
  （工具调用），多出一个执行面，风险高一档。控制手段：工具白名单（只读 API）+ 数据出口沿用
  IIMS 白名单查询先例（`log_query.py:112` 查询名白名单 / `:116` 只读校验）。

---

## 2. 方案探讨（给取舍与建议，不定论——拍板见 §5）

### 2.1 门户形态（D4）

| 方案 | 内容 | 取舍 |
| --- | --- | --- |
| **A. 自建轻量门户（推荐）** | Python FastAPI + 服务端渲染 + SQLite，与 IIMS 同构（团队熟、无新前端栈、Docker 单容器） | 消息/待办/AI 三件事本无现成开源形态，壳的成本（登录 + 卡片 + 列表页）不大；成本 M |
| B. 面板（Homepage/Homarr）做壳 + 自建消息/待办服务 | 省壳的成本 | 两套系统两套登录态反而复杂；面板的扩展模型装不下工作项语义。不推荐 |
| C. SPA（React/Vue）+ API | 为"门户长成平台"预留 | 本期用不上，成本翻倍。不推荐首版 |

### 2.2 SSO 拓扑与协议（D2/D3）

| 拓扑 | 内容 | 取舍 |
| --- | --- | --- |
| **A. 独立 IdP + 双 RP（推荐）** | Casdoor（或公司既有 IdP）独立部署；门户与 IIMS 都是它的 OIDC client（RP） | IdP 职责单一；以后其他系统接入零新增选型。IIMS 改造点：`routes_auth` 增加 OIDC 回调（RP），**本地密码登录保留为回退**（IdP 挂了不能锁死巡检值班） |
| B. 门户兼任 IdP | 门户自己发票据 | IdP 是安全敏感件，门户壳兼任等于把两个风险面焊死。不推荐 |
| C. 共享会话 | 门户与 IIMS 共享 cookie / session 表 | 侵入 IIMS 认证内核，耦合最重。不推荐 |

协议对比：**OIDC 推荐**（现代、JSON、Python 库成熟、Casdoor/Keycloak 一等支持）；**CAS**——
若公司已有 CAS 服务器则接入它（此时 D2/D3 合并为"接公司既有 IdP"）；**SAML** 对内网自建
场景过重；**LDAP 是目录协议不是 SSO**（可作 IdP 的用户源）。

IIMS 侧改造边界（供设计稿阶段细化）：
- 新增 OIDC RP 路由（授权码回调、logout）+ 用户映射（IdP 账号 → IIMS `user` 表，首次登录
  映射或预绑定需拍板细节）；
- **不动的**：`/api/agent/*` 自有令牌（F10）、OpenAPI Token 双认证（F2）、CSRF 机制、
  桌面端（v1.0 冻结，无 SSO）。

### 2.3 IIMS 接入深度三档（D5）

| 档 | 内容 | 成本 | 备注 |
| --- | --- | --- | --- |
| L1 链接聚合 | 门户放 IIMS 入口卡片；OIDC 打通后跳转即已登录 | S | 统一入口达成 |
| L2 数据聚合 | 门户消息中心收 IIMS 推送（轮次异常 / 主动告警 / 待办新行）+ 待办聚合视图 | M | "哪些系统在喊我"达成；**认领/关闭仍跳回 IIMS** |
| L3 反向操作 | 门户里直接认领/关闭待办、确认告警（经 IIMS API 写回） | M~L | **与 F2 的安全决策正面冲突**（Token 刻意只开读）——做 L3 必须重新拍板 Token 写面 + CSRF 替代方案，挂远期 |

推荐 **L1 → L2 渐进**，L3 挂远期并明说冲突（§3 第 5 条）。

### 2.4 消息/待办上报通道（D6）

| 方案 | 机制 | 取舍 |
| --- | --- | --- |
| **A. push（推荐）** | IIMS 通知公共层 `send_project_notice`（`project_notify.py:73`）之后挂**第三通道「门户 webhook」**：单向降级（失败不影响巡检/飞书/邮件）、复用抑制窗口与"只报忧"口径；待办新行走 `ops_todo_notify` 同款双通道扩展；门户侧一张 `portal_message` 表落消息（带 `source_system`） | 改动面小、与既有降级先例天然一致；实时性好。待办动作状态（认领/关闭）不上报或做简化同步——事实源在 IIMS |
| B. pull | 门户定时用 OpenAPI Token 拉 `/api/projects/{id}/alerts`（Token 现成）；待办无 Token 面（F3）需扩；门户自己记水位/去重 | 实时性差、去重逻辑自担；仅"门户要展示历史明细"时作补充 |

推荐：**消息走 push、告警可选 pull 补充（Token 现成）、待办首版 push**。

### 2.5 AI 智能体归属（D7）

| 方案 | 内容 | 取舍 |
| --- | --- | --- |
| **A. 门户做会话入口，IIMS 出"解读服务"（推荐）** | agent 的数据工具 = IIMS 只读 API 白名单（OpenAPI Token）+ 远期 MCP 只读暴露；LLM HTTP 出口复用 `llm_gateway` 形态先例（唯一出口 / env 按调用时读 / 脱敏两档 / 失败不重试），**部署在 IIMS 侧**——门户透传对话，脱敏纯函数不 fork | 脱敏与失败降级单源（复制即口径分叉，§3 第 6 条）；agent 取数面收敛在只读 API |
| B. 门户侧独立 agent 平台（Dify/FastGPT） | 平台自带工具调用与知识库 | 另一套用户/权限/脱敏体系，与 IIMS 红线对齐成本高；**若中期 S5 知识库选了独立部署平台（LLM-AIOps D4），可与之合流复用**——届时再评估 |
| C. 不做门户 agent | 门户只聚合展示 IIMS 内已有「AI 解读」结果（S2 缓存行） | 最保守零新风险，但"agent"落空；可作为一期降级方案 |

红线（沿用 LLM-AIOps §5 全部 10 条，另加）：agent **只读**、不自动执行修复、不写回任何判定
字段、API key 不进门户前端、agent 上下文过脱敏、**绝不直连 IIMS SQLite**。

### 2.6 部署拓扑

- nginx（已有）→ `portal` / `iims`（现有）/ `idp`（唯一新增运维件，Casdoor 单容器 + 自带 DB）
  三容器；门户 SQLite volume 与 IIMS 数据目录同款备份策略。
- 全部在内网 VPN 可达范围；门户不暴露公网（与 IIMS 同款边界）。

---

## 3. 不建议清单（红线，任何方案不得触碰）

| # | 提议 | 冲突 |
| --- | --- | --- |
| 1 | 门户实现任何巡检判定 / 阈值 / 口径 | §4 第 4 条阈值唯一来源；第二套口径即 bug |
| 2 | iframe 嵌 IIMS 报告 HTML | CSP `frame-ancestors 'self'` 结构性挡住（`routes_inspection.py:384`）；改这个头 = 放弃点击劫持防线 |
| 3 | 门户持有巡检凭据（webhook / SMTP / SSH 密文） | 凭据红线：项目级 AAD 绑 slug，解密只在 IIMS 内存用一次；门户不碰 |
| 4 | IdP 故障锁死 IIMS | 本地密码登录保留为回退；`/api/agent/*` 自有令牌不受影响；SSO 是增量不是替换 |
| 5 | 为门户把 OpenAPI Token 扩到写路由（顺手做 L3） | 2026-11-14 设计刻意只开读（令牌结构上发不出写请求）；L3 要做须重新拍板 + CSRF 替代方案 |
| 6 | 门户 fork IIMS 的脱敏 / 阈值 / 文案实现 | 单源原则：要复用就 import（或 IIMS 侧出服务），不能复制 |
| 7 | agent 直连 IIMS SQLite / 自然语言 → 任意 SQL | 白名单查询先例（`log_query.py:112`）；LLM-AIOps §5 第 4 条同款 |
| 8 | agent 自动执行修复 / 写回判定字段 | LLM-AIOps §5 第 1/2 条全盘沿用 |
| 9 | 桌面端加 SSO | v1.0 冻结（AGENTS.md §5） |
| 10 | 为门户在 IIMS 加"特供"旁路读库通道 | 数据出口只有两条：既有 HTTP API / 通知 push；第三条都不许有 |
| 11 | 门户替换飞书 / 邮件通道 | 门户是新增第三通道；值班习惯、群归档、离线可达性都不该被迁移掉（D8） |

---

## 4. 路线图三档建议

### 近期 P0（约 1-2 周，D1 拍板后启动）

| 条目 | 验收判据 |
| --- | --- |
| IdP 部署（Casdoor 或公司既有 IdP）+ 门户壳（登录 + 应用卡片 + IIMS 链接聚合，L1） | 门户登录一次 → 点 IIMS 不再输密码 |
| IIMS OIDC RP（`routes_auth` 扩展，本地登录回退保留） | IdP 停机 → IIMS 本地登录与 agent 通道照常可用 |

### 中期 P1（约 2-4 周）

| 条目 | 验收判据 |
| --- | --- |
| 消息中心：IIMS 第三通道 push（轮次异常 / 告警 / 待办新行，单向降级 + 复用抑制）+ 门户消息表（`source_system`）+ 已读语义 | 拔掉门户 → IIMS 巡检/飞书/邮件零影响；恢复后消息续传不丢抑制语义 |
| 待办聚合视图（push；认领/关闭跳回 IIMS——L3 不做） | 门户能看到未结待办与来源轮次链接 |
| （可选）ntfy/Gotify 第四通道 | 手机端能收推送，Web 消息中心不受影响 |
| AI agent 一期：门户会话入口 + IIMS 侧解读服务（只读工具白名单，复用 gateway 形态） | agent 只能调白名单只读 API；回答带出处；LLM 不可达时降级文案 |

### 远期 P2

| 条目 | 验收判据 |
| --- | --- |
| L3 反向操作（重新拍板 Token 写面） | 写操作有 CSRF 替代方案 + 审计全链路 |
| MCP 只读暴露（LLM-AIOps 远期条目同款） | GET-only，依赖 OpenAPI Token 体系 |
| 第二个被集成系统接入 | 验证消息/待办模型的 `source_system` 假设 |
| runbook / 知识库融合 | 与 LLM-AIOps D4 同拍板（若选独立平台，agent 平台合流） |

---

## 5. 决策点汇总

> **拍板记录（2026-11-20）**：D1-D9 全部按推荐档拍板；补充口径两条——**公司无既有 IdP**
> （附录 B 第 7 条关闭，D2 走自建 Casdoor）；**新仓库独立项目**（建议名 `psp-portal`）。
> 落地设计稿：[`docs/designs/2026-11-20-unified-ops-portal-p0-design.md`](../designs/2026-11-20-unified-ops-portal-p0-design.md)
> （含新增决策点 D10-D12：userinfo 校验方式 / 用户映射不自动建号 / 刻意不做 SLO）。

| # | 议题 | 推荐 | 备选 | 状态 |
| --- | --- | --- | --- | --- |
| D1 | 是否立项独立门户 | **立项**，按 P0→P1 渐进 | 先只做 SSO 不上门户壳（消息/待办延后） | ✅ 已拍板立项（2026-11-20） |
| D2 | IdP 选型 | **先弄清公司是否已有 IdP**（CAS/AD/LDAP）——有则直接接入；没有则 **Casdoor**（轻/中文/Apache-2.0） | Keycloak（要 SAML/企业特性才上）；Authentik（license 核实后再议） | ✅ 已拍板（公司无既有 IdP，自建 Casdoor） |
| D3 | SSO 协议 | **OIDC** | CAS（跟随公司既有 IdP）；LDAP 仅作用户源 | ✅ 已拍板（OIDC 授权码流） |
| D4 | 门户技术栈 | **FastAPI + SSR + SQLite**（与 IIMS 同构） | SPA；面板做壳 | ✅ 已拍板 |
| D5 | IIMS 接入深度 | **L1 → L2 渐进**；L3 挂远期重新拍板 | 一步到 L3（需扩 Token 写面，冲突 §3 第 5 条） | ✅ 已拍板（P0=L1） |
| D6 | 消息上报方向 | **push**（通知公共层第三通道，单向降级） | pull（告警可作补充，待办缺 Token 面） | ✅ 已拍板（push，P1 设计稿细化） |
| D7 | AI agent 归属 | **门户做入口 + IIMS 侧出解读服务**（脱敏单源） | 门户侧 agent 平台（Dify 等，与 LLM-AIOps D4 知识库合流后再评估）；一期降级方案 C（只聚合 S2 结果） | ✅ 已拍板（P1 设计稿细化） |
| D8 | 既有飞书/邮件通道去留 | **保留**（门户是新增第三通道，不替换） | 远期门户为主通道（值班习惯迁移成本高，不推荐近期动） | ✅ 已拍板（保留） |
| D9 | 工程组织 | **新仓库独立项目**（独立系统独立生命周期、独立发布节奏） | 同仓子目录（共享 CI/文档约定，但门户栈若不同构会拖累） | ✅ 已拍板（新仓库，建议名 `psp-portal`） |

---

## 附录 A 调研来源清单（抓取日期 2026-11-20）

| 来源 | URL |
| --- | --- |
| Best open-source IAM and SSO platforms: 10 compared（Casdoor 官方博客） | https://www.casdoor.com/blog/best-open-source-iam |
| Keycloak vs Authentik vs Zitadel on one VPS（SSD Nodes） | https://www.ssdnodes.com/learn/keycloak-vs-authentik-vs-zitadel |
| Keycloak CPU/内存 sizing（官方文档） | https://www.keycloak.org/high-availability/multi-cluster/concepts-memory-and-cpu-sizing |
| Homepage vs Homarr daily driver 2026（Reddit r/selfhosted） | https://www.reddit.com/r/selfhosted/comments/1quv82q/homepage_vs_homarr_whats_your_daily_driver_in_2026 |
| Gotify vs ntfy 架构对比（SelfHost Atlas） | https://selfhostatlas.com/compare/gotify-vs-ntfy |
| Notification system: Gotify vs ntfy（vezpi 博客） | https://blog.vezpi.com/en/post/notification-system-gotify-vs-ntfy |
| Casdoor 官网（中文生态与 AI 智能体身份能力口径） | https://casdoor.cn |
| AI 智能体平台调研（交叉引用） | [`2026-11-18-llm-aiops-planning.md`](2026-11-18-llm-aiops-planning.md) §1-§2 |

## 附录 B 未核实事项

1. **star 数为 2026-11-20 检索快照值**（Keycloak ~27k / Casdoor ~14k / Homepage ~25-26k /
   Dashy ~20k / Homarr ~7-8k / ntfy ~34.7k / Gotify ~16k），未逐仓实抓，随时间漂移。
2. **Authentik license 现状未核实**（历史为源码可用 license 模式）——若进 D2 短名单需先核。
3. ZITADEL / Authelia 的 license 与最新形态未核实（本稿未把它们放进推荐档）。
4. **Casdoor「AI 智能体身份 / MCP Gateway」能力为官方博客口径，未实测**。
5. Keycloak 内存数字为官方 multi-cluster sizing 文档口径（1 万缓存会话 ≈ 1250MB），实际视会话量浮动。
6. **IIMS 应用页面（非报告）是否设置 X-Frame-Options / frame 头未核实**——只核实了报告 HTML
   有 `frame-ancestors 'self'`（`routes_inspection.py:384`）；若将来要做门户内嵌 IIMS 应用页
   （非链接聚合），需设计稿阶段先核实再动。
7. **公司是否已有 IdP（CAS / OIDC 服务器 / AD / LDAP）——D2 的关键前置，无法从仓库得知，
   需要用户确认。**（已确认 2026-11-20：无既有 IdP，自建 Casdoor——见 §5 拍板记录。）
8. IIMS OIDC RP 改造的用户映射细节（首次登录自动建号 vs 预绑定）未展开——设计稿阶段细化。

## 执行履历（2026-11-20）

- **已做**：IIMS 侧集成面代码核查 10 项（认证与 cookie 会话 / OpenAPI Token 三条 GET 面 /
  待办无 Token 面 / 通知策略常量 / 通知公共层 / 待办 DDL 与唯一索引 / llm_gateway env /
  AI 端点 / 报告 CSP frame 头 / 版本号与导航入口数）；外部调研：SSO IdP 五个 + 面板三个 +
  推送通道两个（AI 平台交叉引用 LLM-AIOps 稿不重复抓）；方案六议题；不建议清单 11 条；
  决策点 D1-D9。
- **剩余**：~~D1-D9 拍板（用户）；D2 前置确认~~（均已完成 2026-11-20，见 §5 拍板记录）；
  P0 设计稿已产出：[`docs/designs/2026-11-20-unified-ops-portal-p0-design.md`](../designs/2026-11-20-unified-ops-portal-p0-design.md)。
  **下一步 = 按 P0 设计稿实施**（Casdoor 部件、新仓库 `psp-portal`、IIMS OIDC RP 三条线）。
