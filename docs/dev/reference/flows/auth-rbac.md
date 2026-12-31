# 鉴别与授权流程

> 代码参考文档 · 依据 `web` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 触发入口

用户访问受保护路径时，`iims_server/web/app.py` 的 `create_app` 装配的 FastAPI 应用拦截请求，由 `iims_server/web/deps.py` 的依赖链驱动完整认证流程。入口分三类：

1. **浏览器会话**：用户访问 `/login` 触发 `routes_auth.py` 的 `login_form` 路由渲染登录页，POST 提交触发 `login_submit` 路由。
2. **JSON API**：请求携带 OpenAPI Token，由 `deps.py` 的 `get_principal` 函数解析 principal 身份。
3. **主机上报通道**：`/api/agent/*` 路径由 `routes_agent.py` 处理，鉴权方式是逐台令牌，不走会话 cookie。

---

## 时序步骤

1. **请求到达，解析会话 cookie**
   `deps.py` → `get_current_user`：从请求 cookie 中读取 `iims_session`，解析签名过的会话 id，查库（`dao/sessions.py`）获取当前用户。失败抛 `NotAuthenticated`，异常处理器统一 303 到 `/login`。

2. **登录页 CSRF 双提交校验**
   `routes_auth.py` → `_login_csrf_token`：登录前没有会话可绑定，因此采用**双提交 + 签名**模式——cookie 里放签名过的随机串，表单里放同一个值，POST 时两者都要通过。`_set_csrf_cookie` 负责写 cookie。

3. **来源限流、密码校验与失败计数**
   `routes_auth.py` → `login_submit`：先占用来源额度，获准后调用 `iims_server/auth.py` 的密码策略层。底层使用 `iims_server/core/auth.py` 的 PBKDF2-HMAC-SHA256 纯函数做哈希比对。密码记录损坏时 **fail-closed**（拒绝登录），与桌面端的 fail-open 刻意不同。

4. **MFA 第二因子验证**
   若用户已绑定 MFA，`routes_auth.py` → `stepup_form` 路由渲染第二步表单，`stepup_submit` 路由校验第二因子。`iims_server/mfa.py` 作为策略层判定"什么时候允许什么"，`iims_server/totp.py` 封装 TOTP 算法（6 位、30 秒周期、允许前后各一个时间步，参数写死，不提供按项目/按用户放宽的入口）。验证成功后按 MFA-03 换发**新的完整会话**（`_grant_full_session`）。

5. **受限登录态（StepUp）建立**
   `routes_auth.py` → `_new_challenge`：建一个受限挑战，CSRF token 由挑战持有（受限态还没有会话）。`_set_stepup_cookie` 写 `iims_stepup` cookie，属性与会话 cookie 同名但**不同名**。`iims_server/mfa.py` 的约束：挑战只能换到 `iims_stepup` cookie，永远不能换到 `iims_session`——签发完整会话是路由层在"因子验证成功"之后单独做的事。

6. **会话 cookie 签发**
   `routes_auth.py` → `_attach_session`：在给定响应上挂完整会话（建 session 行 + 写 cookie + 记审计）。`_set_session_cookie` 设置 cookie 属性：`HttpOnly`（JS 读不到）+ `SameSite=Lax` + 经 HTTPS 时 `Secure`（由 `asgi.py` 的 `_cookie_secure_from_env` 读 `IIMS_COOKIE_SECURE` 环境变量决定）。

7. **能力校验（RBAC）**
   `deps.py` → `get_roles`：取当前用户的 `{project_id: role_code}`。`iims_server/rbac.py` 写死四个内置角色的能力，不做权限编辑器。准备模式（`strict=False`）下旧超管仍全通；强制模式（`strict=True`，由 `mfa_mode=enforced` 派生）下旧标志不再产生任何能力。

8. **行级 Scope 构造**
   `deps.py` → `get_scope`：**唯一**构造 `Scope` 的地方（规格 §5.2 防线 2），路由层不许自己拼 `project_id` 列表。`get_principal_scope` 与 `get_scope` 同源：`rbac.scope_for_user`。

9. **项目级能力依赖**
   `deps.py` → `require_project`：`project_id` **只从路径参数取**（`request.path_params`）。`require_principal_project` 是 OpenAPI Token 版的对应实现。

10. **CSRF 比对（写操作）**
    `deps.py` → `check_csrf`：会话内 CSRF 比对，不通过 → **400**。全仓唯一的比对点。`routes_agent.py` 是唯一例外——请求不携带 cookie，不存在 CSRF 面，因此**不调用 `check_csrf`**。

11. **受限态 CSRF 比对**
    `deps.py` → `check_stepup_csrf`：受限态表单的 CSRF 比对，不通过 → 400（与 `check_csrf` 同口径）。

12. **审计写入**
    认证阶段的登录成功或失败写入审计（`routes_auth.py`）。来源超限请求在认证前返回。`routes_admin.py` 的 `_redirect` 函数在写操作成功后 303 跳转（POST → GET，避免刷新重复提交）。

---

## 关键判定

### 受限登录态

`deps.py` 的 `get_stepup` 函数解析 `iims_stepup` cookie → 受限态上下文（`StepUpContext` 类：一个**未消费、未过期**的挑战 + 它所属的用户）。任一环节不过抛 `StepUpRequired`，异常处理器统一 303 到 `/login`。`routes_auth.py` 的 `_stepup_fail` 在受限态表单校验失败时原地重渲染（200），CSRF 不过才 400（与登录页同口径）。

### 失败计数

`iims_server/auth.py` 的密码策略层负责登录锁定逻辑。密码记录损坏时 **fail-closed**（拒绝登录），这是与服务端 `iims_server/core/auth.py`（桌面端，已冻结）的刻意差异——桌面端 `auth.json` 损坏时 fail-open（不锁人），因为它的定位是"使用门槛"而非加密边界。

### 登录来源额度守卫

CSRF 校验通过后、密码认证前，`rate_limit.allow_login` 以来源 IP 为维度原子占用一次配额。`_LOGIN_IP_WINDOW` 为 15 分钟，`_LOGIN_IP_LIMIT` 为 30 次，`_LOGIN_IP_MAX_KEYS` 为 4096。`reserve_hit` 在事务内先调用 `count_hits` 统计当前窗口内该 IP 的命中次数：若已达 30 次上限则返回 `False`；若该 IP 为窗口内新键，则额外检查活跃键总数是否已达 4096 上限，超限同样拒绝。占用成功才写入 `rate_limit_hit` 表，未放行的请求不记账。

额度被拒时，路由返回 HTTP 429 并渲染"登录请求过于频繁，请稍后重试"，不进入密码校验环节。每次 `allow_login` 调用前，`prune_older_than` 先清除窗口外的过期记录，只清理过期登录记录。窗口内的计数随 SQLite 数据库跨重启保留。

通过来源额度守卫后，流程才进入 `authenticate_password` 进行密码认证。密码认证失败抛出 `InvalidCredentials`、`AccountLocked`、`AccountDisabled` 异常，路由捕获后记录审计日志并渲染错误页面，但不会回退已占用的配额。密码认证通过后，再按 `mfa.login_requirement` 的返回值决定后续走向：`REQUIRE_SESSION` 直接签发会话，`REQUIRE_LOGIN` 跳转 `/login/step-up` 进行第二因子挑战，未绑定且需首登改密的账号则跳转 `/login/step-up/password` 先改密再绑定。

### 会话与 CSRF

- 会话 cookie：`HttpOnly` + `SameSite=Lax` + 条件性 `Secure`。
- 登录前 CSRF：双提交 + 签名（cookie 签名随机串 vs 表单字段）。
- 会话内 CSRF：`deps.py` → `check_csrf`，全仓唯一比对点。
- 受限态 CSRF：`deps.py` → `check_stepup_csrf`，同口径。
- Agent 通道：不调用 `check_csrf`，绝不回退到 cookie 会话。

### require_project 的能力口径

`deps.py` → `require_project`：`project_id` **只从路径参数取**（`request.path_params`），不接受查询串或请求体。`deps.py` → `get_capabilities` 给模板决定"显示哪些入口"用，但**不是**权限校验——页面隐藏只是体验，每个路由都重新校验，隐藏绝不作为安全措施（`iims_server/rbac.py` 铁律 1）。

### 404 无存在性 oracle

多个路由模块的 `_not_found` 函数（`routes_cmdb.py`、`routes_flink.py`、`routes_api_stats.py`、`routes_db_tools.py`、`routes_governance.py`）统一返回 404 页，**越权/不存在字节一致**，不泄露资源是否存在。`routes_admin.py` 的 `_target_or_404` 同理。`routes_email.py` 的 `_forgot_result_page` 默认渲染统一文案（`_UNIFIED_REQUEST_MESSAGE`），防枚举承重墙。

### 职责分离

`iims_server/global_roles.py` 的三条硬约束：申请人 / 审批人 / 目标用户**两两不同**。`routes_governance.py` 的 `identity_submit` 路由：修改组合鉴别参数时，变弱 → 生成审批申请；变严 → 直接生效（仍写审计）。

---

## 失败与回退

| 失败场景 | 降级行为 | 来源 |
|---|---|---|
| 会话 cookie 缺失/无效 | `NotAuthenticated` 异常 → 303 到 `/login` | `deps.py` |
| 受限态 cookie 缺失/过期/用途不符 | `StepUpRequired` 异常 → 303 到 `/login` | `deps.py` |
| 高风险操作要求近期再鉴别 | `ReauthRequired` 异常 → 303 到 `/reauth` | `deps.py` |
| 密码变更未完成 | `PasswordChangeRequired` 异常 → 303 到 `/me` | `deps.py` |
| CSRF 比对不通过 | 返回 **400** | `deps.py` → `check_csrf` |
| 受限态 CSRF 不通过 | 返回 **400** | `deps.py` → `check_stepup_csrf` |
| 密码记录损坏 | **fail-closed**，拒绝登录 | `iims_server/auth.py` |
| 登录页 CSRF 校验失败 | 原地重渲染登录页（200） | `routes_auth.py` |
| 受限态表单校验失败 | 原地重渲染（200），CSRF 不过才 400 | `routes_auth.py` → `_stepup_fail` |
| 写操作成功 | 303 跳转（POST → GET，避免刷新重复提交） | `routes_admin.py` → `_redirect` |
| 授权/改授校验失败 | 200 重渲染（400 只留给 CSRF），且不写任何审计 | `routes_admin.py` → `grant_project` |
| 收回授权 | 没有这一行也照样记审计（`removed` 说明是否真的命中） | `routes_admin.py` → `revoke_project` |
| 项目不存在或越权 | 统一 404 页，不泄露存在性 | `routes_cmdb.py` / `routes_flink.py` 等 |
| 上传件缺失/过期/不属于当前用户 | 抛 `UploadGone`，与"不存在"同形（404） | `routes_bundle.py` |
| 展示件损坏 | 抛 `UploadBroken`，给中文提示让用户重传，而不是 500 | `routes_bundle.py` |
| 请求体超过 1 MiB | 返回 413，**不解析** | `routes_agent.py` → `_body` |
| 令牌在预检与事务内消费之间被并发消费 | 抛 `_TokenRaceError` | `routes_email.py` |
| 重置提交失败 | `_rate_touch` 给失败尝试记账（只记不判） | `routes_email.py` |
| 限流满格 | `_rate_blocked` 直接给失败页，不再处理提交 | `routes_email.py` |
| 主密钥不可读 | `_SecretKeyUnavailable`，消息本身就是面向用户的中文说明 | `routes_db_tools.py` |
| 连库/查库失败 | `_connect_failure_reason` 返回中文、可操作、不含凭据的一句话 | `routes_db_tools.py` |
| 批量更新告警状态，空 id 列表 | 按契约返回 `updated_count=0`（不算错误） | `routes_alerts.py` |
| AI 解读异常 | 异常折成 JSON，**绝不满 500** | `routes_ai.py` → `ai_interpret` |
| 诊断不可得 | `_unavailable` 返回结构化返回，页面折成中文文案，绝不 500 | `routes_ai.py` |
| 上传件清理 | `_unlink_quietly`：删文件，删不掉也不抛（清理是尽力而为，不该把请求打挂） | `routes_bundle.py` |
| 历史 cookie path 残留 | `_clear_legacy_cookies` 把历史 path 上的会话/CSRF cookie 删掉 | `routes_auth.py` |
| 重定向目标安全 | `_safe_next` 只接受站内路径，白名单式拒绝，不依赖框架是否给 Location 转义 | `routes_auth.py` |

---

## 相关文件

| 文件 | 行数 | 职责 |
|---|---|---|
| `iims_server/web/app.py` | 427 | FastAPI 应用装配：会话解析、异常 → 303/404、静态文件、健康检查 |
| `iims_server/web/asgi.py` | 65 | 生产 ASGI 入口：`_cookie_secure_from_env` 读 `IIMS_COOKIE_SECURE`，`_context_path_from_env` 读 `IIMS_CONTEXT_PATH` |
| `iims_server/web/deps.py` | 724 | 依赖链核心：`get_current_user`、`get_stepup`、`get_scope`、`get_roles`、`check_csrf`、`require_project`、`get_principal` 等 |
| `iims_server/web/routes_auth.py` | 1009 | 登录/登出：CSRF 双提交、密码校验、MFA 验证、会话签发、`_safe_next` 白名单 |
| `iims_server/web/routes_admin.py` | 728 | 用户管理/项目授权/审计查询：三组路由三个能力，`_redirect` 303 跳转 |
| `iims_server/web/routes_agent.py` | 188 | 主机上报通道：逐台令牌鉴权，不调用 `check_csrf`，请求体 1 MiB 闸门 |
| `iims_server/web/routes_email.py` | 878 | 匿名邮件令牌页面：限流滑动窗口、令牌原子消费、防枚举统一文案 |
| `iims_server/web/routes_governance.py` | 512 | 职责分离管理：申请/审批/项目注册/身份策略 |
| `iims_server/web/rendering.py` | 118 | 模板装配：自动注入 `user`/`csrf_token`/`capabilities`，密码/密文/密钥永不进入上下文 |
| `iims_server/web/nav.py` | 147 | 侧栏导航声明表：`visible_sections` 按能力裁出本次请求该渲染的组 |
| `iims_server/auth.py` | — | 服务端认证策略层：密码策略、登录锁定、fail-closed |
| `iims_server/core/auth.py` | — | PBKDF2-HMAC-SHA256 纯函数（历史兼容保留，服务端鉴权不依赖它） |
| `iims_server/mfa.py` | — | 组合鉴别策略层：登录判定、绑定、验证、恢复码、许可、重置 |
| `iims_server/totp.py` | — | TOTP 封装：全仓唯一验证码算法入口，参数写死 |
| `iims_server/rbac.py` | — | 角色与能力：四个内置角色写死在代码，准备模式/强制模式两套口径 |
| `iims_server/global_roles.py` | — | 职责分离服务层：申请/审批/执行，申请人/审批人/目标用户两两不同 |
| `iims_server/dao/users.py` | — | 用户表读写：不接 scope，用户不是项目作用域的 |
| `iims_server/dao/sessions.py` | — | 会话 DAO：状态在库里，cookie 里只放签名过的会话 id |
