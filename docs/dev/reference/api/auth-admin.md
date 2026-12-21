# auth-admin — 登录/会话/MFA、邮箱核验与密码重置、系统 SMTP、用户与角色管理、治理与审批、大模型供应商设置、配置包导入导出、API 调用统计

> 代码参考文档 · 依据 `api/auth-admin` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
| :--- | :--- | :--- |
| `iims_server/web/routes_auth.py` | `/login`, `/login/step-up/*`, `/reauth`, `/logout` | 登录、MFA 绑定/重置、受限态改密、会话续期与登出 |
| `iims_server/web/routes_admin.py` | `/admin/users`, `/admin/grants`, `/admin/audit` | 用户全生命周期管理、项目授权/收回、审计日志查询 |
| `iims_server/web/routes_governance.py` | `/admin/duties`, `/admin/approvals`, `/admin/projects`, `/admin/identity` | 职责申请与审批、项目注册、身份策略配置 |
| `iims_server/web/routes_llm_settings.py` | `/settings/llm`, `/settings/llm/providers/*`, `/settings/llm/providers/*/models/*` | 大模型供应商与模型清单管理、连接测试 |
| `iims_server/web/routes_bundle.py` | `/projects/import`, `/projects/import/{token}` | 配置包上传、预览、按项目应用落库 |
| `iims_server/web/routes_email.py` | `/email/verify`, `/forgot-password`, `/reset-password` | 邮箱核验与自助密码重置（匿名闭环，令牌一次性消费） |
| `iims_server/web/routes_system_smtp.py` | `/settings/system-smtp`, `/settings/system-smtp/test` | 系统级 SMTP 配置与测试发送 |

## 鉴权与状态码

- **依赖解析期校验**：`routes_admin` 与 `routes_governance` 中所有路由均挂载 ``dependencies=[Depends(deps.require(rbac.Capability.XXX))]``。校验失败直接抛出 ``PermissionError``，由 ``app`` 层统一渲染 **404**，严格隐藏资源存在性（不暴露“存在但无权”）。
- **CSF 防护机制**：
    - 登录页（无会话状态）采用 **双提交 + 签名** 机制：Cookie 存放签名过的随机串，表单字段存放相同值，POST 时两者必须一致。
    - `/logout` 接口需先校验会话内 CSRF，再吊销会话，防止第三方站点强制登出。
- **状态码规范**：
    - `POST /admin/grants` 校验失败返回 **200** 并重渲染页面（仅 CSRF 错误返回 400），且不写入审计日志。
    - 非超管访问 `routes_llm_settings` 或 `routes_bundle` 相关路由，统一返回 **404**。
    - 登录成功/失败均触发审计记录。

## 典型流程

- **MFA 绑定与重置**：
    - 管理员通过 `issue_mfa_permit` 签发一次性绑定许可（明文仅在响应中出现一次）。
    - 用户通过 `/login/step-up/bind` 提交 `action=permit` 换取种子，或 `action=confirm` 提交验证码完成绑定。
    - MFA 重置需安全管理员发起申请，经独立系统管理员审批后执行（`reset_mfa`）。
- **配置包导入（四步无状态流程）**：
    1.  `GET /projects/import`：上传表单（文件 + 口令，`enctype=multipart/form-data`）。
    2.  `POST /projects/import`：读取过程中限制大小，写入上传件（权限 `0600`），当场执行 `preview()` 并生成不含秘密的展示件（权限 `0600`），随后 **303** 重定向。
    3.  `GET /projects/import/{token}`：仅渲染展示件，不解密、不碰数据库。
    4.  `POST /projects/import/{token}`：重新输入口令，选择每项目模式并二次确认后落库。
- **大模型配置**：
    - 供应商清单与模型清单为全局事实，项目级仅从清单中选择。
    - 配置语义由 `llm_settings.resolve_config` 统一装配，遵循“页面优先、环境变量兜底”原则。
    - 删除供应商或模型时，引用它的项目选择在同事务中清空并回落全局默认。

## 注意事项

- **模板转义与查询参数**：`/projects/import` 刻意不接受 `?error=` 等查询参数，查询串文本绝不进入页面渲染，防止 XSS。
- **参数名硬约束**：所有路由处理函数及依赖解析严格使用材料中定义的参数名（如 `project_id`、`user_id`、`token`），不可随意替换。
- **无存在性 Oracle**：非授权用户访问管理页面（如 `routes_llm_settings`、`routes_bundle`）时，系统不返回 403 或错误信息，而是直接渲染 404 页面，确保资源不可枚举。
- **审计与数据隐私**：`/admin/audit` 不记录密码与密文，允许全量查看；但 `POST /admin/grants` 校验失败时不写审计，需区分操作结果与系统错误。
- **会话安全**：会话 Cookie 必须设置 `HttpOnly`、`SameSite=Lax`，经 HTTPS 时强制 `Secure`。MFA 校验成功后按 MFA-03 换发新的完整会话，再鉴别（`/reauth`）仅续期当前会话 5 分钟窗口。
- **能力位限制**：`MANAGE_SETTINGS` 能力位自 v1.0 预留，目前仅限超管使用；`MANAGE_GRANTS` 与 `APPROVE_IDENTITY_REQUEST` 在 M2 中严格分离，安全管理员不可审批。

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
