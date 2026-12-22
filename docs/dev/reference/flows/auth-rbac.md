# 鉴别与授权流程

> 代码参考文档 · 依据 `web` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 触发入口

- 用户访问 ``/login``（由 ``iims_server/web/routes_auth.py`` 的 ``login_form`` 路由处理）。
- 系统启动时 ``iims_server/web/app.py`` 的 ``lifespan`` 函数触发数据对账与定时采集调度器（均为尽力而为）。
- 主机通过 ``iims_server/web/routes_agent.py`` 的 ``heartbeat`` 或 ``metrics`` 路由上报数据。

## 时序步骤

1. 客户端向 ``/login`` 发起 GET 请求，由 ``iims_server/web/routes_auth.py`` 的 ``login_form`` 渲染登录页。
2. 客户端提交表单，由 ``iims_server/web/routes_auth.py`` 的 ``login_submit`` 处理。
3. 依赖解析阶段，``iims_server/web/deps.py`` 的 ``get_current_user`` 尝试解析会话 cookie；若失败则抛出 ``NotAuthenticated``。
4. 登录校验通过后，``iims_server/web/routes_auth.py`` 的 ``_set_session_cookie`` 写入会话 cookie，并由 ``_attach_session`` 建立 session 行、写审计。
5. 若触发 MFA，由 ``iims_server/web/routes_auth.py`` 的 ``_new_challenge`` 创建受限挑战，并通过 ``_set_stepup_cookie`` 写入 ``iims_stepup`` cookie。
6. 受限态下，由 ``iims_server/web/routes_auth.py`` 的 ``stepup_submit`` 校验第二因子，成功后调用 ``_grant_full_session`` 签发完整会话并 303 跳转。
7. 业务路由（如 ``routes_admin`` 或 ``routes_inspection``）通过 ``iims_server/web/deps.py`` 的 ``get_scope`` 获取行级可见范围，通过 ``require`` 或 ``require_project`` 进行能力校验。
8. 页面渲染阶段，``iims_server/web/rendering.py`` 的 ``render`` 函数自动注入 ``user``、``csrf_token`` 和 ``capabilities``。

## 关键判定

- **会话有效性**：由 ``iims_server/web/deps.py`` 的 ``get_current_user`` 判定，失败抛出 ``NotAuthenticated``。
- **受限态（StepUp）**：由 ``iims_server/web/deps.py`` 的 ``get_stepup`` 判定，解析 ``iims_stepup`` cookie；若挑战未消费、过期或用途不符，抛出 ``StepUpRequired``。
- **CSRF 校验**：由 ``iims_server/web/deps.py`` 的 ``check_csrf`` 执行，仅对会话内请求有效；``routes_agent`` 不调用此函数。
- **能力校验（RBAC）**：由 ``iims_server/web/deps.py`` 的 ``require`` 和 ``require_project`` 执行，校验发生在依赖解析期。
- **行级 Scope**：由 ``iims_server/web/deps.py`` 的 ``get_scope`` 提供，这是系统中构造 ``Scope`` 的唯一地方。
- **404 无存在性 Oracle**：如 ``routes_cmdb`` 的 ``_not_found`` 或 ``routes_projects`` 相关处理，越权或不存在时统一返回 404，不泄露资源是否存在。

## 失败与回退

- **会话解析失败**：``iims_server/web/deps.py`` 中的 ``NotAuthenticated`` 异常处理器统一 303 重定向到 ``/login``。
- **密码需修改**：``iims_server/web/deps.py`` 中的 ``PasswordChangeRequired`` 异常处理器统一 303 重定向到 ``/me``。
- **受限态校验失败**：``iims_server/web/deps.py`` 中的 ``StepUpRequired`` 异常处理器统一 303 重定向到 ``/login``。
- **高风险操作再鉴别**：``iims_server/web/deps.py`` 中的 ``ReauthRequired`` 异常处理器 303 重定向到 ``/reauth``。
- **CSRF 校验失败**：由 ``iims_server/web/deps.py`` 的 ``check_csrf`` 或 ``routes_auth`` 相关函数处理，返回 400。
- **Agent 上报超限**：``iims_server/web/routes_agent.py`` 的 ``_body`` 函数在请求体超过 1 MiB 时返回 413，不解析后续内容。
- **上传文件过大或损坏**：``iims_server/web/routes_bundle.py`` 中 ``_TooLarge`` 或 ``UploadBroken`` 异常处理，返回 404 或中文提示，不抛 500。
- **Doris 实例解密失败**：``iims_server/web/doris_target.py`` 的 ``core_instance`` 返回 ``(实例, 失败原因)``，不抛异常。
- **AI 诊断不可用**：``iims_server/web/routes_ai.py`` 的 ``_unavailable`` 返回结构化 JSON，页面折成中文文案，绝不 500。
- **审计记录写入**：如 ``routes_admin`` 的 ``grant_project`` 校验失败时，仅重渲染页面（200），不写审计。

## 相关文件

- ``iims_server/web/app.py``：FastAPI 应用装配，含 ``lifespan`` 和 ``create_app``。
- ``iims_server/web/deps.py``：FastAPI 依赖注入，含 ``get_current_user``、``get_scope``、``require`` 等。
- ``iims_server/web/routes_auth.py``：登录、MFA、会话管理路由。
- ``iims_server/web/routes_admin.py``：用户管理、项目授权、审计查询路由。
- ``iims_server/web/routes_inspection.py``：巡检轮次管理路由。
- ``iims_server/web/routes_agent.py``：主机上报通道路由。
- ``iims_server/web/routes_ai.py``：AI 解读与诊断路由。
- ``iims_server/web/routes_bundle.py``：配置包导入路由。
- ``iims_server/web/doris_target.py``：Doris 实例选择与解密。
- ``iims_server/auth.py``：服务端认证策略。
- ``iims_server/core/auth.py``：历史兼容的登录密码模块（服务端鉴权不依赖，2.0.0 起桌面端已移除）。
- ``iims_server/mfa.py``：MFA 策略层。
- ``iims_server/totp.py``：TOTP 算法封装。
- ``iims_server/rbac.py``：角色与能力定义。
- ``iims_server/global_roles.py``：职责分离服务层。
- ``iims_server/dao/users.py``：用户表 DAO。
- ``iims_server/dao/sessions.py``：会话表 DAO。
