# 运维统一门户（Portal + SSO + 消息/待办 + AI 智能体）——调研规划提示词（2026-11-20）

> **状态：已执行（2026-11-20）**——产出
> [`docs/plans/2026-11-20-unified-ops-portal-planning.md`](../../plans/2026-11-20-unified-ops-portal-planning.md)
> （含决策点 D1–D9，**待拍板**；D2 前置 = 确认公司是否已有 IdP）。执行履历见该稿文末。
> **用途**：整文件投喂给调研代理（会话或夜间无人值守均可）。执行环境 = 本仓库工作树（develop），
> 可读仓库代码与文档、可联网做产品/GitHub 调研。本提示词不含任何凭据；产出物中也不得出现。

---

## 0. 执行约束

1. **本任务是纯调研 + 规划**：不改任何业务代码，不动 `iims/`、`iims_server/`、`tests/`；
   允许写入的只有产出规划稿、本提示词的状态头、以及 `AGENTS.md` 子文档表的一行登记。
2. **不 commit、不 push**：文件写进工作树即止，是否提交由用户决定。
3. **联网只用于调研**（WebSearch / WebFetch / GitHub 页面）；**绝不**向真实巡检目标、
   MySQL / Redis / Doris / TDSQL-C 实例、SSH 主机、SMTP、飞书 webhook 或任何大模型 API
   发起真实请求。**绝不**向任何 IdP / 门户 demo 发起真实登录。
4. **凭据红线**：本提示词与产出物中绝不出现真实凭据、内网 IP、域名、账号、令牌；
   引用仓库事实时只引用文件路径与行号，不复制样本值。
5. **证据不足如实标注「未核实」**；星数等时变数据以执行时实际抓取为准并注明抓取日期。
6. 全程中文，面向用户的表述要可操作。

## 1. 种子与方向性输入（用户 2026-11-20 会话确认）

- 种子关键词：「**sso + portal + agent / 消息 / 待办 / 统一入口**」。
- 已拍板的方向（规划稿以此为准，不再发散）：
  1. **新建独立门户系统**——不是 IIMS 自己长成门户；IIMS 是被集成方（消息/待办统一上报、
     登录打通、AI 数据后端）；
  2. **agent 指 AI 智能体**（延续 `docs/plans/2026-11-18-llm-aiops-planning.md` 的方向，
     不是主机侧 iims-agent）。
- 门户的构成要素：**SSO（身份）+ 统一入口（应用聚合）+ 消息中心（通知聚合）+
  待办中心（工作项聚合）+ AI 智能体（会话入口）**。

## 2. 任务

产出一份**调研规划稿（待拍板）**，形态参照
`docs/plans/2026-11-18-llm-aiops-planning.md`（事实底座 → 调研 → 方案探讨 →
不建议清单 → 三档路线 → 决策点）：

1. **事实底座**：核实 IIMS 侧集成面现状（认证体系 / OpenAPI Token 的 Bearer 面 /
   通知通道与策略 / 运维待办语义 / llm_gateway 与 AI 解读现状 / 报告 CSP frame 头 /
   部署与单 worker 假设），全部带 file:line。
2. **外部调研**：自托管 SSO IdP（Keycloak / Casdoor / Authentik / ZITADEL / Authelia，
   star / license / 资源占用 / 中文生态）；自托管门户面板（Homepage / Dashy / Homarr，
   论证"为什么不能直接拿来当门户"）；消息聚合通道（ntfy / Gotify）；AI 智能体平台
   **交叉引用 LLM-AIOps 稿不重复抓**。
3. **方案探讨**：门户形态 / SSO 拓扑与协议（OIDC vs CAS vs SAML vs LDAP）/
   IIMS 接入深度三档（链接聚合 → 数据聚合 → 反向操作）/ 消息待办上报方向
   （push 复用通知公共层 vs pull 用 OpenAPI Token）/ AI agent 归属（门户入口 +
   IIMS 侧解读服务 vs 独立平台）/ 部署拓扑。
4. **不建议清单**：门户不做判定口径、不 iframe 嵌报告沙箱、门户不持巡检凭据、
   IdP 故障不锁死 IIMS（本地登录回退）、不为门户扩 Token 写面、不 fork 脱敏/阈值实现、
   agent 只读、桌面端冻结等。
5. **决策点 D1–D9**：立项 / IdP 选型 / 协议 / 技术栈 / 接入深度 / 上报方向 /
   agent 归属 / 既有通道去留 / 工程组织——全部待拍板，各给推荐与备选。

## 3. 已核实的 IIMS 侧事实（执行前已验证，可直接引用；行号为 2026-11-20 工作树）

| 事实 | 证据 |
| --- | --- |
| 本地密码 + cookie 会话（`iims_session`），全仓无 SSO 代码 | `web/deps.py:46`、`auth.py:145,234` |
| OpenAPI Token 双认证；Bearer 在场即切换、不回落 cookie；**仅 3 条 GET 读路由** | `web/deps.py:134`、`web/routes_alerts.py:117,150,241`（写 `:165,201`） |
| 待办无 Token 面（页面路由全 cookie） | `web/routes_ops_todo.py:70,110,151` |
| 通知只报忧 + 升级 + 抑制；公共层双通道；无供聚合的消息表 | `notify.py:47,52`、`project_notify.py:73` |
| 待办闭环 DDL（同对象至多一行未结） | `migrations.py:917,942` |
| llm_gateway env 与唯一出口；AI 解读唯一端点 | `llm_gateway.py:49-53`、`web/routes_ai.py:61` |
| 报告 CSP `frame-ancestors 'self'` | `web/routes_inspection.py:384` |
| 版本与单 worker 假设 | `iims/__init__.py:36`、AGENTS.md §2.9 |

重跑本提示词时**先重验上述行号**（工作树会漂移），再引用。
