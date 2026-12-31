# auth-admin — 登录/会话/MFA、邮箱核验与密码重置、系统 SMTP、用户与角色管理、治理与审批、大模型供应商设置、配置包导入导出、API 调用统计

> 代码参考文档 · 依据 `api/auth-admin` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

# IIMS 接口参考文档

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
|---|---|---|
| `iims_server/web/routes_auth.py` | `/login`、`/login/step-up`、`/login/step-up/password`、`/login/step-up/bind`、`/reauth`、`/logout` | 登录/登出、MFA 绑定与验证码校验、受限态改密、再鉴别 |
| `iims_server/web/routes_email.py` | `/email/verify`、`/forgot-password`、`/reset-password` | 邮箱核验（D3）、自助密码重置（D4）的匿名令牌流程 |
| `iims_server/web/routes_system_smtp.py` | `/settings/system-smtp` | 系统级 SMTP 配置与测试发送 |
| `iims_server/web/routes_admin.py` | `/admin/users`、`/admin/grants`、`/admin/audit` | 用户管理、项目授权、审计查询 |
| `iims_server/web/routes_governance.py` | `/admin/duties`、`/admin/approvals`、`/admin/projects`、`/admin/identity` | 职责变更申请、审批、项目注册、身份策略 |
| `iims_server/web/routes_llm_settings.py` | `/settings/llm` | 大模型供应商与模型清单的页面管理 |
| `iims_server/web/routes_bundle.py` | `/projects/import` | 配置包上传 → 预览 → 落库（四步式导入流程） |

## 鉴权与状态码

### 能力校验机制

所有管理路由在**依赖解析期**完成能力校验，通过 `dependencies=[Depends(deps.require(rbac.Capability.XXX))]` 挂载。不满足能力要求时抛出 `PermissionError`，由 `app` 层统一渲染 **404**——不暴露"存在但无权"的语义。

### 能力位与角色映射

| 能力位 | 授予角色 | 管辖范围 |
|---|---|---|
| `MANAGE_USERS` | 系统管理员 | 用户管理（`routes_admin.py`） |
| `MANAGE_GRANTS` | 安全管理员 | 项目授权（`routes_admin.py`） |
| `VIEW_AUDIT` | 审计管理员 | 审计查询（`routes_admin.py`） |
| `MANAGE_SETTINGS` | 系统管理员 | 模型设置、系统 SMTP（`routes_llm_settings.py`、`routes_system_smtp.py`） |
| `APPROVE_IDENTITY_REQUEST` | 系统管理员 | 审批页批准/拒绝（`routes_governance.py`） |
| `MANAGE_PROJECTS` | 系统管理员 | 项目注册（`routes_governance.py`） |

能力位由 `rbac.GLOBAL_ROLE_CAPABILITIES` 矩阵控制，安全/审计管理员与项目角色均无法获得 `MANAGE_SETTINGS`。

### CSRF 防护

- **登录前**（无会话可绑定）：采用**双提交 + 签名**——cookie 里放签名过的随机串，表单里放同一个值，POST 时两者都要通过。
- **登出**：先校验会话内 CSRF，再吊销会话，防止被第三方站点强制登出。
- 授权校验失败返回 **200 重渲染**（400 只留给 CSRF 失败场景）。

### 会话 cookie 属性

`HttpOnly`（JS 不可读）+ `SameSite=Lax` + 经 HTTPS 时附加 `Secure`。

### 匿名可达路由

`/email/verify`、`/forgot-password`、`/reset-password` 三组路由**匿名可达**——邮件链接点开时用户多半不在浏览器会话里，凭据完全由链接里的令牌明文承担，库里只存 HMAC 哈希（`dao.tokens`）。

### 再鉴别（Re-authentication）

`/reauth` 要求验证密码 + 当前第二因子（未绑定的准备模式账号仅密码），成功后只给**当前会话**续 5 分钟窗口。

## 典型流程

### 登录与 MFA 绑定

1. `GET /login` → 渲染登录表单（CSRF 双提交 + 签名 cookie）。
2. `POST /login` → 校验凭据；成功/失败均写审计。
3. 若需 MFA：`GET /login/step-up` → 输入 6 位验证码或恢复码。
4. `POST /login/step-up` → 校验第二因子；成功后按 MFA-03 换发**新的完整会话**。
5. 首次绑定场景：`GET /login/step-up/bind` → 先凭许可生成种子，再确认验证码。
6. `POST /login/step-up/bind` → `action=permit` 用许可换取种子；`action=confirm` 提交验证码。

### 邮箱核验与密码重置

**邮箱核验（D3）**：
1. 系统发邮件 → 用户点击链接 → `GET /email/verify` 展示确认页（**刻意不查库**，非空 token 一律给确认页）。
2. `POST /email/verify` → 消费令牌并完成邮箱核验（原子消费 → 快照可用性校验 → 落库 → 审计）。

**密码重置（D4）**：
1. `GET /forgot-password` → 申请页（匿名可达；登录页「忘记密码？」链到这里）。
2. `POST /forgot-password` → 限流 → 格式 → 资格 → 冷却 → 门禁 → 发信（匿名闭环第一段）。
3. `GET /reset-password` → 展示设置新密码表单（**GET 查库但不消耗令牌**，链接可以重复打开）。
4. `POST /reset-password` → 消费令牌并完成密码重置（匿名闭环第二段）。

### 配置包导入（四步式流程）

HTTP 无状态，而预览要先解密、口令又不许落盘，因此拆为四步：

| 步 | 路由 | 动作 |
|---|---|---|
| 1 | `GET /projects/import` | 上传表单（`enctype=multipart/form-data`） |
| 2 | `POST /projects/import` | 读取过程中卡大小 → 写上传件（0600）→ 当场 `preview()` → 落一份**不含秘密**的展示件（0600）→ 303 到预览页 |
| 3 | `GET /projects/import/{token}` | 预览页：**只渲染展示件**（不解密、不碰库） |
| 4 | `POST /projects/import/{token}` | 落库：**重新输入的口令** + 每项目模式 + 二次确认 |

### 用户管理操作

- `POST /admin/users` 创建用户。
- `POST /admin/users/{user_id}/enable` / `disable` 启用/禁用。
- `POST /admin/users/{user_id}/reset-password` 管理员重置密码。
- `POST /admin/users/{user_id}/mfa/permit` 签发一次性绑定许可（明文**只在本次响应出现一次**）。
- `POST /admin/users/{user_id}/mfa/reset` 发起 MFA 重置**申请**（安全管理员发起、独立系统管理员审批后执行）。
- `POST /admin/users/{user_id}/delete` 删除用户。

### 治理与审批

- `GET /admin/duties` → 安全管理员查看职责一览 + 发起变更申请。
- `POST /admin/duties/request` → 发起职责/管理账号变更申请；真正的执行在系统管理员审批时。
- `GET /admin/approvals` → 审批记录页；安全管理员只读自己/全部申请的进度。
- `POST /admin/approvals/{approval_id}/approve` / `reject` → 系统管理员审批。
- `POST /admin/identity` → 修改组合鉴别参数：变弱 → 生成审批申请；变严 → 直接生效（仍写审计）。

### 大模型供应商设置

- `GET /settings/llm` → 模型设置页：左侧供应商清单 + 右侧所选供应商详情。
- `POST /settings/llm/providers` → 新建供应商（先建名字拿到行，详情在右侧表单里补）。
- `POST /settings/llm/providers/{provider_id}` → 保存供应商详情。API Key 三态（照 SMTP 密码口径）：勾「清除」= 置空。
- `POST /settings/llm/providers/{provider_id}/delete` → 删除供应商（模型级联；引用其模型的项目选择同事务清空、回落全局默认）。
- 模型 CRUD：`create_llm_model`、`update_llm_model`、`delete_llm_model`、`set_default_llm_model`（至多一个默认，部分唯一索引兜底）。
- `POST /settings/llm/test` → 对**已保存**的供应商 + 模型发一次极小请求。

### 系统 SMTP 配置

- `GET /settings/system-smtp` → SMTP 服务器 / 端口 / 认证 / 发件人 / 启用开关 + 测试发送。
- `POST /settings/system-smtp` → 保存配置（`MANAGE_SETTINGS` + 近期再鉴别；密码三分支不回显）。
- `POST /settings/system-smtp/test` → 发送系统 SMTP 测试邮件（对**已保存**的配置；失败也写审计）。

## 注意事项

1. **模板转义**：所有页面经 Jinja2 渲染，查询串文本绝不进页——`GET /projects/import` 刻意不接受 `?error=` 之类的查询参数，防止注入。
2. **参数名逐字 `project_id`**：路由路径参数使用 `{project_id}`，与 `routes_admin.py` 中 `{user_id}` 同口径，不可混用。
3. **无存在性 oracle**：能力校验失败统一渲染 404，不暴露"存在但无权"的语义；`GET /email/verify` 刻意不查库，非空 token 一律给确认页，避免通过响应差异探测邮箱是否已注册。
4. **MFA 许可明文只出现一次**：`POST /admin/users/{user_id}/mfa/permit` 签发的一次性绑定许可，明文**只在本次响应出现一次**，服务端只存哈希。
5. **令牌只存 HMAC 哈希**：邮箱核验与密码重置的令牌在库里只存 HMAC 哈希（`dao.tokens`），明文仅出现在邮件链接中。
6. **MFA 重置需审批分离**：安全管理员发起 MFA 重置**申请**，独立系统管理员审批后才执行，申请与审批不可同人。
7. **配置包导入口令不落盘**：上传件与展示件均以 0600 权限写入，预览页只渲染展示件（不含秘密），落库时需**重新输入口令**。
8. **API Key / SMTP 密码三分支不回显**：保存供应商或 SMTP 配置时，密码字段采用三态处理（勾「清除」= 置空），已保存的密码不回显。
9. **删除供应商/模型时级联清空**：删除供应商或模型条目时，引用其模型的项目选择同事务清空、回落全局默认。
10. **默认模型部分唯一索引兜底**：`set_default_llm_model` 至多一个默认模型，由部分唯一索引兜底。
11. **审计不记录密码与密文**：审计查询页（`GET /admin/audit`）默认近 7 天 + 条件筛选 + 分页，不记录密码与密文。
12. **项目注册不自动授权**：`POST /admin/projects` 新建项目注册时**不自动授予操作者项目角色、不自动打开项目数据页**。
13. **收回授权无命中也记审计**：`POST /admin/grants/{user_id}/revoke` 即使没有这一行也照样记审计，`removed` 字段说明是否真的命中。
14. **配置语义装配点**：`llm_settings.resolve_config` 是唯一装配点——页面优先、环境变量兜底；供应商清单 + 每供应商的模型清单是全局事实，项目级只从模型清单里选一个。
15. **`MANAGE_SETTINGS` 自 v1.0 预留**：该能力位自 v1.0 起预留，模型设置页与系统 SMTP 页是首批使用者；只有超管能过，非超管 404。

### 来源 IP 限流

`rate_limit.py` 以 `_LOGIN_IP_KIND = "login_ip"` 为键类型，在 15 分钟（`_LOGIN_IP_WINDOW = 900 s`）滑动窗口内对同一来源 IP 最多放行 30 次密码登录尝试（`_LOGIN_IP_LIMIT = 30`），窗口内来源键上限为 4096（`_LOGIN_IP_MAX_KEYS`）。登录请求通过 CSRF 校验后，`allow_login()` 在密码校验之前调用 `reserve_hit()` 占用一次配额，未放行的请求不记账；超限时 `login_submit` 直接返回 HTTP 429 并提示"登录请求过于频繁，请稍后重试"。该机制仅针对来源 IP 维度，与账号锁定（`AccountLocked`，按用户名累计失败次数触发）以及邮箱找回密码及重置提交配额是彼此独立的控制通道。

`deps.py` 中的 `client_ip()` 负责提取真实来源 IP：仅当 TCP 对端地址经 `trusted_proxy()` 匹配可信代理列表时才采信 `X-Forwarded-For`，且取最右侧非空条目以规避客户端伪造；非可信对端则退回 `request.client.host`。提取后的地址经 `normalized_ip()` 规范化——拒绝含 `%` 的链路本地地址，将 IPv4 映射的 IPv6 地址还原为 v4 形式——用作限流键。未设 `IIMS_TRUSTED_PROXY_IPS` 时默认只信任回环地址；缺少有效来源 IP 时使用固定的未知来源键。

## 路由清单（机械抽取）

以下 55 条由 AST 扫描 `@router.*` 装饰器得到，路径 = 路由前缀 + 装饰器路径；鉴权列取装饰器/签名里出现的 `require_*` 依赖。

### `iims_server/web/routes_admin.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/admin/users` | `users_page` | — |  |
| POST | `/admin/users` | `create_user` | — |  |
| POST | `/admin/users/{user_id}/enable` | `enable_user` | — |  |
| POST | `/admin/users/{user_id}/disable` | `disable_user` | — |  |
| POST | `/admin/users/{user_id}/reset-password` | `reset_password` | — |  |
| POST | `/admin/users/{user_id}/mfa/permit` | `issue_mfa_permit` | — | 签发一次性绑定许可（明文**只在本次响应出现一次**）。 |
| POST | `/admin/users/{user_id}/mfa/reset` | `reset_mfa` | — | 发起 MFA 重置**申请**（M2：安全管理员发起、独立系统管理员审批后执行）。 |
| POST | `/admin/users/{user_id}/delete` | `delete_user` | — |  |
| GET | `/admin/grants` | `grants_page` | — |  |
| POST | `/admin/grants` | `grant_project` | — | 授权 / 改授。校验失败 → 200 重渲染（400 只留给 CSRF），且不写任何审计。 |
| POST | `/admin/grants/{user_id}/revoke` | `revoke_project` | — | 收回授权；没有这一行也照样记审计（``removed`` 说明是否真的命中）。 |
| GET | `/admin/audit` | `audit_page` | — | 审计查询：默认近 7 天 + 条件筛选 + 分页。不记录密码与密文。 |

### `iims_server/web/routes_auth.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/login` | `login_form` | — |  |
| POST | `/login` | `login_submit` | — |  |
| GET | `/login/step-up` | `stepup_form` | — | 第二步：输入 6 位验证码或一个恢复码。 |
| POST | `/login/step-up` | `stepup_submit` | — | 校验第二因子；成功后按 MFA-03 换发**新的完整会话**。 |
| GET | `/login/step-up/password` | `stepup_password_form` | — | 受限态改密页（**专用路由**，不扩大 `must_change_password` 白名单）。 |
| POST | `/login/step-up/password` | `stepup_password_submit` | — | 受限态强制改密；完成后按 ``next_step`` 继续（签发会话 / 进入绑定）。 |
| GET | `/login/step-up/bind` | `bind_form` | — | 绑定页：先凭许可生成种子，再确认验证码。 |
| POST | `/login/step-up/bind` | `bind_submit` | — | ``action=permit`` 用许可换取种子；``action=confirm`` 提交验证码完成绑定。 |
| GET | `/reauth` | `reauth_form` | — | 再鉴别页：密码 + 当前第二因子（未绑定的准备模式账号仅密码）。 |
| POST | `/reauth` | `reauth_submit` | — | 验证密码 + 第二因子，成功后只给**当前会话**续 5 分钟窗口。 |
| POST | `/logout` | `logout` | — | 登出：**先校验会话内 CSRF**，再吊销会话（防止被第三方站点强制登出）。 |

### `iims_server/web/routes_bundle.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/import` | `import_form` | — | 上传表单（**只有超管**）。刻意不接受 ``?error=`` 之类的查询参数：查询串文本绝不进页面。 |
| POST | `/projects/import` | `upload_bundle` | — | 上传 + 当场预览：校验口令（在内存里）→ 写上传件与展示件 → 303 到预览页。 |
| GET | `/projects/import/{token}` | `import_preview` | — | 预览页：**只渲染展示件**（不解密、不碰库）。 |
| POST | `/projects/import/{token}` | `apply_import` | — | 落库：**重新输入的口令** + 每项目模式 + 二次确认。 |

### `iims_server/web/routes_email.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/email/verify` | `email_verify_form` | — | 展示确认页。**刻意不查库**（模块 docstring 第 1 条）：非空 token 一律给确认页， |
| POST | `/email/verify` | `email_verify_submit` | — | 消费令牌并完成邮箱核验（原子消费 → 快照可用性校验 → 落库 → 审计）。 |
| GET | `/forgot-password` | `forgot_password_form` | — | 申请页（匿名可达；登录页「忘记密码？」链到这里）。 |
| POST | `/forgot-password` | `forgot_password_submit` | — | 申请自助重置（匿名闭环第一段）：限流 → 格式 → 资格 → 冷却 → 门禁 → 发信。 |
| GET | `/reset-password` | `reset_password_form` | — | 展示设置新密码表单。**GET 查库但不消耗令牌**（任务拍板）：链接可以重复打开、 |
| POST | `/reset-password` | `reset_password_submit` | — | 消费令牌并完成密码重置（匿名闭环第二段）。 |

### `iims_server/web/routes_governance.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/admin/duties` | `duties_page` | — | 安全管理员：职责一览 + 发起变更申请（申请与审批分离）。 |
| POST | `/admin/duties/request` | `request_duty_change` | — | 发起职责/管理账号变更申请；真正的执行在系统管理员审批时。 |
| GET | `/admin/approvals` | `approvals_page` | — | 审批记录：系统管理员审批；安全管理员只读自己/全部申请的进度。 |
| POST | `/admin/approvals/{approval_id}/approve` | `approve_request` | — |  |
| POST | `/admin/approvals/{approval_id}/reject` | `reject_request` | — |  |
| GET | `/admin/projects` | `admin_projects_page` | — | 项目注册目录：只含标识/名称/启用状态（PRD v4 §5.1.2）。 |
| POST | `/admin/projects` | `admin_create_project` | — | 新建项目注册；**不自动授予操作者项目角色、不自动打开项目数据页**。 |
| POST | `/admin/projects/{project_id}/delete` | `admin_delete_project` | — | 删除项目注册（最小投影路径，不需要项目数据 Scope）。 |
| GET | `/admin/identity` | `identity_page` | — |  |
| POST | `/admin/identity` | `identity_submit` | — | 修改组合鉴别参数：变弱 → 生成审批申请；变严 → 直接生效（仍写审计）。 |

### `iims_server/web/routes_llm_settings.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/settings/llm` | `llm_settings_page` | — | 模型设置页：左侧供应商清单 + 右侧所选供应商详情（Base URL / API 格式 / |
| POST | `/settings/llm/providers` | `create_llm_provider` | — | 新建供应商（先建名字拿到行，详情在右侧表单里补）。 |
| POST | `/settings/llm/providers/{provider_id}` | `update_llm_provider` | — | 保存供应商详情。API Key 三态（照 SMTP 密码口径）：勾「清除」= 置空、 |
| POST | `/settings/llm/providers/{provider_id}/delete` | `delete_llm_provider` | — | 删除供应商（模型级联；引用其模型的项目选择同事务清空、回落全局默认）。 |
| POST | `/settings/llm/providers/{provider_id}/models` | `create_llm_model` | — | 在供应商下添加模型条目（照截图字段全集；输入类型的「文本」恒有，无需传）。 |
| POST | `/settings/llm/providers/{provider_id}/models/{model_row_id}` | `update_llm_model` | — | 更新模型条目（编辑态 = ``?edit_model=<id>`` 的同一张表单回提交）。 |
| POST | `/settings/llm/providers/{provider_id}/models/{model_row_id}/delete` | `delete_llm_model` | — | 删除模型条目（引用它的项目选择同事务清空、回落全局默认）。 |
| POST | `/settings/llm/providers/{provider_id}/models/{model_row_id}/default` | `set_default_llm_model` | — | 设为全局默认模型（未做项目选择的所有项目用它；至多一个，部分唯一索引兜底）。 |
| POST | `/settings/llm/test` | `test_llm_connection` | — | 对**已保存**的供应商 + 模型发一次极小请求（照 ``smtp-test`` 先例： |

### `iims_server/web/routes_system_smtp.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/settings/system-smtp` | `system_smtp_page` | — | 系统邮件通道设置页：SMTP 服务器 / 端口 / 认证 / 发件人 / 启用开关 + 测试发送。 |
| POST | `/settings/system-smtp` | `save_system_smtp` | — | 保存系统 SMTP 配置（``MANAGE_SETTINGS`` + 近期再鉴别；密码三分支不回显）。 |
| POST | `/settings/system-smtp/test` | `test_system_smtp` | — | 发送系统 SMTP 测试邮件（对**已保存**的配置；失败也写审计，见模块 docstring）。 |
