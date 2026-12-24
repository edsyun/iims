# 运维统一门户 P0（Casdoor + 门户壳 + IIMS OIDC 接入）——设计（规格）

- 日期：2026-11-20
- 状态：**设计稿（已拍板待实施）**——上游规划稿
  `docs/_archive/2026-12-21-process/plans/2026-11-20-unified-ops-portal-planning.md`（`../_archive/2026-12-21-process/plans/2026-11-20-unified-ops-portal-planning.md`）
  的 D1-D9 已于 2026-11-20 按推荐档拍板（含两个补充口径：公司无既有 IdP 需自建；新仓库独立项目）。
- 依据文件（行号出自 2026-11-20 工作树，实施前重验）：认证 `iims_server/web/routes_auth.py`、
  会话 `iims_server/dao/sessions.py`、双认证 `iims_server/web/deps.py:134`、
  审计键契约 `tests/test_server_audit_secrets.py:82`（`DETAIL_KEYS`）、
  env 先例 `iims_server/llm_gateway.py:49-53`、transport 注入先例 `llm_gateway._TRANSPORT`。

---

## 1. 决策记录（拍板落地表）

| # | 议题 | 拍板结果（2026-11-20） |
| --- | --- | --- |
| D1 | 立项独立门户 | ✅ 立项，P0 → P1 渐进 |
| D2 | IdP 选型 | ✅ **公司无既有 IdP，自建 Casdoor**（轻/中文/Apache-2.0/OIDC 全） |
| D3 | SSO 协议 | ✅ **OIDC**（授权码流程） |
| D4 | 门户技术栈 | ✅ FastAPI + Jinja2 SSR + SQLite（与 IIMS 同构） |
| D5 | IIMS 接入深度 | ✅ P0=L1 链接聚合（OIDC 打通）；P1=L2 数据聚合；L3 远期重新拍板 |
| D6 | 消息上报方向 | ✅ push（IIMS 通知公共层第三通道）——P1 设计稿细化 |
| D7 | AI agent 归属 | ✅ 门户做会话入口 + IIMS 侧出解读服务（脱敏单源）——P1 设计稿细化 |
| D8 | 既有飞书/邮件通道 | ✅ 保留，门户是新增通道不替换 |
| D9 | 工程组织 | ✅ **新仓库独立项目**（建议名 `psp-portal`，namespace 同 `tccpsp/`；命名可再调） |
| D10 | token 身份校验方式 | ✅ **userinfo 端点取身份，不做本地 id_token RS256 验证**（理由见 §5.2，含升级条件） |
| D11 | 用户映射 | ✅ **精确匹配、绝不自动建号**（IIMS 用户含角色/membership/锁定语义，自动建号产生无角色孤儿并绕过 admin 审批） |
| D12 | 单点登出 | ✅ **P0 刻意不做 SLO**——单点登录有、单点登出无，各系统各自登出（§7） |

---

## 2. 范围

- **P0（本设计稿，全量）**：Casdoor 部署 + 门户壳（登录 / 应用卡片 / 管理页）+
  IIMS OIDC RP 接入（本地登录回退保留）。对应规划稿路线图 P0。
- **P1（概要见 §13，落地前另出设计稿）**：消息中心（IIMS push 第三通道）+ 待办聚合视图 +
  ntfy/Gotify 可选第四通道 + AI agent 一期。

## 3. 总体架构与部署拓扑

```
浏览器 ── nginx ─┬─ portal（新仓库 psp-portal：FastAPI + SSR + SQLite）
                 ├─ iims（现有服务端，新增 OIDC RP；默认关闭时行为零变化）
                 └─ idp（Casdoor 单容器，all-in-one + volume 持久化）
OIDC 授权码流：RP（portal / iims）──HTTP（内网直连）──→ Casdoor
```

- **推荐子域三站**（`portal.<内网域>` / `idp.<内网域>` / 现有 IIMS 站点不变）；退而其次
  路径前缀（`/portal/`、`/idp/`）——IIMS 已有 `context_path` 机制（`deps.context_url` /
  `app.state.context_path`），门户同构支持；Casdoor 以 `rootURL` 配置前缀。
- 全部在 VPN 内网可达范围，门户与 IdP **不暴露公网**（与 IIMS 同款边界）。
- 新增运维件只有一个：Casdoor 容器。`docker-compose.yml` 放新仓库，**不动 IIMS 现有 compose**。

## 4. Casdoor 部件

| 项 | 规格 |
| --- | --- |
| 镜像形态 | `casdoor/casdoor-all-in-one` 起步（自带 SQLite，volume 持久化 `/casdoor` 数据目录）；用户量上来后再拆独立 DB（届时只动 compose，协议层无感） |
| 组织与用户 | 建 org（如 `tccpsp`）；**关闭自助注册**，账号由管理员手工建（内网统一身份源语义）；密码策略沿用 Casdoor 默认 + admin 修改 |
| 应用注册 | 两个 application：①`ops-portal`（redirect_uri = 门户回调地址）②`iims`（redirect_uri = `IIMS /auth/oidc/callback` 全地址）；各发 `client_id` / `client_secret`，写入各自环境变量 |
| 端点 | 标准 OIDC discovery：`<issuer>/.well-known/openid-configuration`（实现按 discovery 取三端点，见 §5.2） |
| 密钥管理 | `client_secret` 走环境变量（照 `IIMS_LLM_API_KEY` / `IIMS_SELF_NOTIFY_WEBHOOK` 先例，按调用时读）；**绝不进日志、绝不进 argv、绝不进配置包**；全局凭据存储 v1.3 统一收编 |
| 备份 | Casdoor volume 与门户 SQLite 进同款备份策略（实施期同步 `docs/dev/server-ops.md` 备份章节） |

## 5. IIMS 侧 OIDC RP 改造

### 5.1 环境变量（全按调用时读，照 `llm_gateway.py:49-53` 先例；缺省 = 全部关闭）

| env | 语义 |
| --- | --- |
| `IIMS_OIDC_ENABLED` | 默认 `0`。`0` 时：登录页**不渲染** SSO 按钮、`/auth/oidc/*` 不可用（303 回 `/login`）——**行为与现在一致** |
| `IIMS_OIDC_ISSUER` | Casdoor issuer（如 `https://idp.xxx`），discovery 入口 |
| `IIMS_OIDC_CLIENT_ID` / `IIMS_OIDC_CLIENT_SECRET` | Casdoor `iims` 应用的凭据；secret 绝不进日志 |
| `IIMS_OIDC_SCOPES` | 默认 `openid profile`（`email` 可选追加） |
| `IIMS_OIDC_CA_BUNDLE` | 可选，IdP 自签 CA 时指定（**不提供 skip-verify 开关**——token 交换流里有 client_secret，绝不允许关验证） |
| `IIMS_OIDC_PROVIDER_LABEL` | 登录页按钮文案，默认「企业统一登录」 |

### 5.2 新模块 `iims_server/oidc_rp.py`（纯 HTTP，零新依赖）

- **技术边界符合性**（AGENTS.md §2.1）：只用 `requests`（已在允许清单）+ 标准库 +
  `itsdangerous`（已是会话签名依赖）。**不引 PyJWT/authlib**——这是 D10 的根由。
- **身份校验 = userinfo 端点**：授权码换 token 后调 IdP 的 `/userinfo`（内网可信直连 +
  TLS）拿 `sub` / `preferred_username`。**不做本地 id_token RS256 验证**——RS256 需要
  JWKS + RSA 数学，要么引新依赖要么手写。**升级条件写死**：将来 IdP 与 RP 之间出现不可信
  网络段（跨信任域部署）时，必须升级为本地 JWKS 验证，届时走 §2.1 边界变更流程引依赖。
- discovery 结果进程内缓存（TTL 1h），失败重拉一次，拿不到 = 中文降级文案「SSO 配置不可得：
  …」（照「拿不到不冒充」口径）。
- **`_TRANSPORT` 注入点**（照 `llm_gateway` 先例）：HTTP 收发集中在一个可 monkeypatch 的
  函数/对象上，离线测试全走假 IdP。
- **state 防护 = 签名 + double-submit**：state = `itsdangerous URLSafeTimedSerializer`
  （`master_key` 派生，照 `auth.py:254` `_csrf_serializer` 先例）签名的随机串，max_age
  10 分钟；发起时同步写一条**HttpOnly 短时 cookie**，callback 比对 query state 与 cookie
  一致 + 验签，两者任一失败 → 回登录页错误文案。无服务器端 state 存储。
- 日志红线：`client_secret` / authorization code / token / userinfo 响应全文**绝不进日志**
  （2026-11-08 logging 设计红线的外发同款）；运行日志命名空间 `iims_server.oidc`。

### 5.3 路由（`routes_auth.py` 追加两段；注册顺序不影响既有路由）

| 路由 | 行为 |
| --- | --- |
| `GET /auth/oidc/login?next=…` | 未启用 → 303 `/login`。启用：`_safe_next` 白名单化 target → 生成 state → 302 IdP authorization 端点（`response_type=code`、`scope`、`state`、`redirect_uri`） |
| `GET /auth/oidc/callback?code&state` | 未启用 → 303 `/login`。启用：state 双提交校验 → code 换 token（带 client_secret）→ userinfo → 用户映射（§5.4）→ 建会话（§5.5）→ 303 target。**任何失败**：303 回 `/login?next=…`（**不带** `sso=1`，防死循环），登录页 flash 中文错误 |

自动发起口径：`GET /login?sso=1`（且 OIDC 启用）→ 直接 302 进 OIDC 流——这是门户卡片
「零点击直进」的通道；**登录页默认仍渲染本地表单**（IdP 挂掉时用户有路可走，不自动跳）。

### 5.4 用户映射（`auth.py` 新增 `authenticate_oidc`，与 `authenticate` 平行）

1. userinfo 的 `preferred_username` 过 `normalize_username` → `_lookup_user`
   （`auth.py:163`，行坏返回 None 同语义）；
2. `user is None` → 登录页文案「SSO 账号 … 在本系统无对应账号，请联系管理员先创建同名账号」；
   audit `login_failed` detail `{"reason": "oidc_user_not_found"}`（键已在
   `DETAIL_KEYS["login_failed"]` 白名单内）；
3. `not user.enabled` → `AccountDisabled` 同文案；`is_locked` → `AccountLocked` 同文案
   （锁定是管理事实，OIDC 路径同样尊重）；
4. 成功 → `users_dao.register_success`（清密码失败计数）→ 返回用户。
   **无密码尝试，故不调 `register_failure`**；账号锁定阈值语义不受 OIDC 影响。

**绝不自动建号**（D11）：IIMS 用户绑定角色 / membership / `must_change_password`，
自动建号产生无角色孤儿并绕过 admin 审批。预建账号由管理员在 `/admin/users` 完成
（密码字段留待首次本地登录改密；`must_change_password` 流程对 OIDC 登录照旧生效）。

### 5.5 会话建立（与 `login_submit` `routes_auth.py:204-220` 完全同路径）

`settings_dao.get_int(conn,"session_hours")` → `sessions_dao.create` → audit
`action="login"`、detail `{"via":"oidc"}`（**需同步登记 `DETAIL_KEYS["login"] = {"via"}`**，
契约见 `dao/audit.py:13`「新增/改键要同时改那张表」）→ `must_change_password` 者去
`/me` → `_set_session_cookie(sign_session_id(...))` → 删 CSRF cookie →
`_clear_legacy_cookies`。双认证体系（`deps.get_principal`）、OpenAPI Token、`/api/agent/*`
自有令牌**零改动**。

### 5.6 登录页改动（`templates/login.html`）

- `IIMS_OIDC_ENABLED=1` 时表单上方渲染 SSO 按钮（文案 `IIMS_OIDC_PROVIDER_LABEL`），
  `href = /auth/oidc/login?next=<当前 next>`；
- 本地密码表单照旧；`0` 时登录页 HTML **逐字节与现在一致**（有回归测试钉住，§9）。

## 6. 门户应用（新仓库 `psp-portal`）

| 项 | 规格 |
| --- | --- |
| 栈 | Python 3.11 + FastAPI + Jinja2 SSR + SQLite；依赖 `fastapi / uvicorn / jinja2 / requests / itsdangerous`（与 IIMS 同构，无前端构建链） |
| OIDC RP | 与 IIMS §5 **同构实现**（userinfo 方案、state double-submit、`_TRANSPORT` 注入）——两仓各自实现但规格同源，差异点写注释互指 |
| 会话 | 自有 `portal_session` 表（id / csrf_token / expires_at，同 `dao/sessions.py` 结构）；**不共享 IIMS cookie、不共享 IdP 会话语义**（IdP 会话生存期由 Casdoor 管） |
| 数据模型（P0） | `portal_app`（应用卡片：name / url / icon / sort / enabled / description）+ `portal_user`（idp_username 映射 + role：`admin`/`viewer` + enabled）+ `portal_session`。**`portal_message` 等 P1 表刻意不建**（P1 设计稿出） |
| 登录 | 未登录访问 → 直接进 OIDC 流（新系统无历史包袱，不像 IIMS 需保守）；**本地回退**：`portal init-admin` CLI（照 IIMS `iims-server init-admin` 先例）种 admin 账号 + `/login?local=1` 本地表单，IdP 挂掉时管理员仍可进 |
| 页面 | `/`（应用卡片墙，viewer 即可见）+ `/admin/apps`（卡片 CRUD，admin）+ `/me`（账号信息 + 登出）。样式与 IIMS 服务端渲染同风格（复用视觉规范，不引 UI 框架） |
| 权限 | P0 只有 admin/viewer 两态；**不复制 IIMS 的 4 角色 RBAC**（门户没有项目作用域语义，等有第二种资源再演进） |
| 审计 | 照 IIMS `audit_log` 先例建轻量 `portal_audit`（login / login_failed / app_changed），detail 键白名单契约同款测试 |

## 7. 单点登出：刻意不做（D12）

P0 各系统各自登出：IIMS `POST /logout` 只吊 IIMS 会话，门户登出只吊门户会话，
IdP 会话保留（浏览器里点了「登出」再点另一个系统，因 IdP 会话仍在会直接免登进——
**这是已接受的取舍**：front/back-channel SLO 需要 iframe/CSP 与端点协调，收益配不上
P0 复杂度；P1+ 若安全评审提出再做）。文档与页面文案如实写「登出仅作用于本系统」。

## 8. 验收标准（AC）

1. **默认关闭零变化**：`IIMS_OIDC_ENABLED` 缺省 → 登录页 HTML 与现在逐字节一致、
   `/auth/oidc/*` 303 回 `/login`、全部既有测试绿。
2. **零点击直进**：门户登录一次 → 点 IIMS 卡片（链接 `/auth/oidc/login?next=/&sso=1`）→
   IdP 已有会话时全程无密码输入直达 IIMS 首页。
3. **IdP 停机不锁死**：停 Casdoor 容器 → IIMS 本地登录 / agent 通道 / OpenAPI Token /
   巡检与通知全部照常；门户出「身份服务不可得」文案；带 `sso=1` 的自动跳转不死循环
   （失败回本地登录页一次即止）。
4. **凭据红线**：`client_secret` / code / token 不出现在任何日志文件（测试扫日志断言）。
5. **映射红线**：IdP 账号无同名 IIMS 用户 → 中文错误 + `login_failed` 审计，**绝不建号**；
   停用账号 → `AccountDisabled` 文案。
6. **会话同源**：OIDC 建的会话与本地登录会话在 `session` 表里同构（同一套 TTL / 续期 /
   吊销语义），`/me` 的「活跃会话」列表能看到 OIDC 会话。
7. **门户红线**：门户不持任何巡检凭据；门户拉不到 IIMS 任何数据（P0 无数据通道，L2 才有）。

## 9. 测试策略（全部离线，绝不连真 IdP）

| 用例组 | 内容 |
| --- | --- |
| `oidc_rp` 单元 | fake `_TRANSPORT`（假 discovery / token / userinfo）：全流成功；state 不匹配 / 过期 / 缺 cookie；code 换 token 4xx；userinfo 用户缺字段；discovery 失败降级文案；secret 未配置降级 |
| 路由 | `ENABLED=0`：登录页无按钮（HTML 断言）+ `/auth/oidc/login` 303；`ENABLED=1`：`/login?sso=1` 自动跳、callback 建会话后受保护页 200、`must_change_password` 去 `/me` |
| 映射 | 无同名用户 / disabled / locked 三条拒绝路径 + `register_success` 被调；审计键契约（`DETAIL_KEYS["login"]` 新增 `via` 同步登记，守卫测试红→绿） |
| 回归 | OIDC 全关时现有套件零改动全绿；日志扫描断言无 secret |
| 门户仓 | 同构离线用例 + `init-admin` CLI 测试；真 Casdoor 容器的浏览器用例标 `browser` opt-in（照 `docs/dev/browser-testing.md` 车道），默认套件不含 |

## 10. 风险与应对

| 风险 | 应对 |
| --- | --- |
| Casdoor all-in-one 重建丢数据 | 数据目录 volume + 备份策略（§4）；拆独立 DB 的路径留好 |
| IdP 成为可用性单点 | 本地登录回退（§5.6）+ agent 通道 / Token 体系不受影响（§5.5）+ 门户 admin 本地账号（§6）——三处均已消解 |
| state/时钟漂移 | max_age 10 分钟 + 主机 NTP（运维项，prod-deploy 登记） |
| IdP 自签证书 | `IIMS_OIDC_CA_BUNDLE` 指定 CA；**不提供 skip-verify**（§5.1） |
| 两仓 OIDC 实现漂移 | 规格同源（§6）；互指注释；P1 若漂移明显，评估抽公共参考实现文档 |

## 11. 刻意不做（P0）

1. 不做单点登出 SLO（§7）；
2. 不做 IIMS 待办 / 告警 / 消息任何数据聚合（L2 是 P1）；
3. 不做自动建号 / JIT provisioning（D11）；
4. 不做门户侧 RBAC / 项目作用域（§6 权限两态）；
5. 不做 IdP 高可用集群（单容器 + 备份起步，降级路径已闭环）；
6. 不动桌面端（v1.0 冻结，无 SSO）、不动 `/api/agent/*`（自有令牌）。

## 12. 文档同步（实施期交付物的一部分）

- `docs/dev/architecture.md` 路由注册与模块清单补 `oidc_rp.py`；
- `AGENTS.md` §2 边界（如新增 env 清单）与能力表补行；
- `docs/dev/prod-deploy.md` / `docs/dev/server-ops.md` 补三件套部署、备份与 NTP 运维项；
- 新仓库 `psp-portal` 的 AGENTS.md（自己的约定）随仓初始化。

## 13. P1 概要（另出设计稿的输入，本稿不展开）

1. **消息中心**：`project_notify.send_project_notice` 之后挂第三通道「门户 webhook」
   （单向降级、复用抑制窗口与只报忧口径）+ `ops_todo_notify` 同款扩展；门户侧
   `portal_message`（`source_system` 维度从第一天就在）+ 已读语义。
2. **待办聚合视图**：push（同上）；认领/关闭仍跳回 IIMS（L3 不做）。
3. **ntfy/Gotify 可选第四通道**。
4. **AI agent 一期**：门户会话入口 + IIMS 侧解读服务（工具 = OpenAPI Token 只读白名单，
   复用 `llm_gateway` 形态；脱敏单源不 fork）。
