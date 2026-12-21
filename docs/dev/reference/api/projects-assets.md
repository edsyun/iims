# projects-assets — 首页与项目、应用巡检目标、数据库实例、主机与 agent、CMDB 资产台账

> 代码参考文档 · 依据 `api/projects-assets` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
| :--- | :--- | :--- |
| `iims_server/web/routes_home.py` | 首页（门户工作台）、个人设置（``/me``）、关于页（``/about``） | 门户式工作台（行动三卡、默认项目工作区、全局总览）、用户偏好与密码管理 |
| `iims_server/web/routes_projects.py` | `/projects`（列表+新建）、`/projects/{project_id}`（详情+改名+启停+webhook+删除） | 项目生命周期管理、权限控制（S2 Task 10 表） |
| `iims_server/web/routes_targets.py` | `/projects/{project_id}/targets`（列表+增改删+批量） | 应用巡检目标管理（Task 11 表） |
| `iims_server/web/routes_instances.py` | `/projects/{project_id}/instances`（列表+增改删+批量） | 数据库实例管理（Task 12 表） |
| `iims_server/web/routes_agent.py` | `/api/agent/*`（心跳、指标上报、安装脚本） | 主机 Agent 通信通道，逐台令牌鉴权 |
| `iims_server/web/routes_cmdb.py` | `/projects/{project_id}/cmdb`（列表+详情+编辑+同步+关系+API） | CMDB 资产台账管理，含同步补缺、关系维护及 JSON API |

## 鉴权与状态码

- **依赖函数**：所有页面接口均通过 `require_project(VIEW_REPORTS)` 或 `require_project(EDIT_PROJECT)` 进行权限校验；首页及 `/me` 相关接口仅要求登录，部分操作（如设置默认项目）无需特定能力。
- **CSRF 处理**：除 `routes_agent.py` 外，所有写操作（POST）均调用 `check_csrf`。`routes_agent.py` 是唯一不调用 `deps.check_csrf` 的路由，因其采用逐台令牌鉴权而非会话 Cookie，故不存在 CSRF 面，且绝不回退到 Cookie 会话。
- **状态码规范**：
    - 成功执行写操作后，页面跳转遵循 `303` 重定向（如 `create_instance`, `create_target`）。
    - 校验失败或参数错误时，接口返回 `200` 并原地重渲染表单/详情页（如 `create_instance`, `update_target`）。
    - 越权访问或资源不存在（如跨项目访问 `instance_id`）时，统一收敛为 `404` 页。
    - 删除操作若命中数不足或资源不存在，返回 `404` 且不执行任何数据库写操作。

## 典型流程

- **首页数据合并**：`index` 路由将 `portal`（上半屏：问候区、行动三卡、项目工作区）与 `overview`（下半屏：KPI、图表、项目台账）的上下文合并，项目台账行由 `overview` 传给 `portal` 复用，确保项目表仅查询一次。
- **Agent 通信**：Agent 通过 `/api/agent/heartbeat` 获取采数指令及命令清单；通过 `/api/agent/metrics` 上报指标，解析复用 SSH 口径，并与消费待采请求在同一事务中落库；通过 `/api/agent/install.sh` 获取内嵌对外地址与明文令牌的安装脚本。
- **CMDB 同步与关系**：`cmdb_sync` 从六类巡检配置一键同步补缺，策略为“只新增，绝不覆盖/删除”；关系维护通过 `cmdb_create_relation` 和 `cmdb_delete_relation` 实现，非法组合或删除失败时原地回显详情页（200）。
- **实例/目标测试**：`test_instance` 与 `test_target` 按当前表单内容执行真实连库或探测，但明确“不落库、不记审计”，用于验证配置有效性。
- **权限过滤**：项目列表按 `scope` 过滤（超管不受限，其余看授权项目）；详情及写操作严格依赖 `require_project` 对应的权限位（`VIEW_REPORTS` 或 `EDIT_PROJECT`）。

## 注意事项

- **Agent 接口无 CSRF**：`routes_agent.py` 不调用 `check_csrf`，请求不携带 Cookie 即可通过；严禁在此处回退到 Cookie 会话，否则将引入 CSRF 风险（由 `tests/test_server_web_agent.py::test_cookie_session_is_ignored_by_the_agent_api` 保证）。
- **参数名严格匹配**：批量操作命中数通过查询串 `?batch=<op>` 传递；CMDB 列表筛选走查询串，结果消息通过 `?created=N` 传递；所有路由处理函数名（如 `heartbeat`, `metrics`, `install_script`）需与定义一致。
- **数据一致性约束**：
    - `cmdb_sync` 仅新增资产，绝不覆盖或删除现有台账行。
    - 删除台账行（`cmdb_delete_asset`）时，关系随复合外键级联清理，但源资产不受影响。
    - 跨项目访问 `instance_id` 或 `target_id` 时，直接返回 `404`，不执行任何数据库操作。
- **安全与隐私**：
    - `create_api_token` 生成的明文 Token 仅在响应中渲染一次（设计 D-c）。
    - `change_password` 成功后必须吊销全部会话并重新签发一个给当前浏览器。
    - `export_project_bundle` 将配置导出为加密包，直接在浏览器下载，不落盘。
- **模板与渲染**：校验失败时（如 `update_instance`, `update_target`），服务端返回 `200` 并重新渲染包含错误信息的表单页面，需确保 Jinja2 模板正确转义用户输入。
- **全局配置影响**：`save_slow_sql_window` 为全局配置，对所有项目生效，需注意其作用范围超出当前 `project_id`。

## 路由清单（机械抽取）

以下 57 条由 AST 扫描 `@router.*` 装饰器得到，路径 = 路由前缀 + 装饰器路径；鉴权列取装饰器/签名里出现的 `require_*` 依赖。

### `iims_server/web/routes_agent.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| POST | `/api/agent/heartbeat` | `heartbeat` | — | 心跳：回「采吗 + 原因」，要采时连**命令清单**一起回（``COLLECTION_COMMANDS`` 派生）。 |
| POST | `/api/agent/metrics` | `metrics` | — | 受理一次上报：解析（复用 SSH 口径）→ 与消费待采请求**同事务**落库。 |
| GET | `/api/agent/install.sh` | `install_script` | — | 按主机渲染安装器（内嵌对外地址与**明文令牌**）。 |

### `iims_server/web/routes_cmdb.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/cmdb` | `cmdb_list_page` | — | 台账列表页（``VIEW_REPORTS``）。筛选走查询串，结果消息走 ``?created=N``。 |
| GET | `/projects/{project_id}/cmdb/assets/{asset_id}` | `cmdb_detail_page` | — | 资产详情页（``VIEW_REPORTS``）：元数据 + 出入关系 + 关系维护。 |
| GET | `/projects/{project_id}/cmdb/assets/{asset_id}/edit` | `cmdb_edit_page` | — | 编辑台账元数据表单（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/cmdb/sync` | `cmdb_sync` | — | 从六类巡检配置一键同步补缺（``EDIT_PROJECT``）。**只新增，绝不覆盖/删除**。 |
| POST | `/projects/{project_id}/cmdb/relations` | `cmdb_create_relation` | — | 新增一条有向关系；非法组合原地回显详情页（200，``routes_admin`` 口径）。 |
| POST | `/projects/{project_id}/cmdb/relations/delete` | `cmdb_delete_relation` | — | 删除一条关系（回跳方向按表单里带的 ``back`` 资产）。 |
| POST | `/projects/{project_id}/cmdb/assets/{asset_id}/update` | `cmdb_update_asset` | — | 保存台账元数据（五个字段全量写）；校验失败原地回显编辑表单。 |
| POST | `/projects/{project_id}/cmdb/assets/{asset_id}/delete` | `cmdb_delete_asset` | — | 删除台账行（悬空清理 / 取消纳管）；关系随复合外键级联清。源资产不受任何影响。 |
| GET | `/projects/{project_id}/cmdb/api/assets` | `cmdb_list_api` | — | 装配后的台账列表 JSON（含现算名称 / 悬空标记；筛选与列表页同一套查询串）。 |

### `iims_server/web/routes_home.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/` | `index` | — | 门户工作台：行动三卡 + 默认项目工作区（或平铺）+ 全局总览，全按 ``scope`` 过滤。 |
| POST | `/me/default-project` | `set_default_project` | — | 设置 / 清除首页默认项目——用户**自己的偏好**，登录即可、不需要任何能力。 |
| POST | `/api/system-messages/mark-read` | `system_messages_mark_read` | — | 批量标记系统消息已读（写入 read_at 时间戳）。 |
| POST | `/api/system-messages/archive` | `system_messages_archive` | — | 批量归档系统消息（设置 archived = 1）。 |
| GET | `/me` | `me_page` | — | 设置页（改密码的唯一入口，也是 ``must_change_password`` 的出口）。 |
| POST | `/me` | `change_password` | — | 改密码；成功后**吊销全部会话并重新签发一个**给当前浏览器。 |
| POST | `/me/email` | `request_email_bind` | — | 申请邮箱核验：建一枚 ``verify_email`` 令牌并把验证链接寄到新地址。 |
| POST | `/me/mfa/bind` | `me_start_bind` | — | 开始绑定验证器：先核销许可资格，再进绑定页（种子在绑定页生成）。 |
| POST | `/me/mfa/rebind` | `me_start_rebind` | — | 更换验证器：**当前密码 + 当前因子**再鉴别通过后，自助签发重绑许可。 |
| POST | `/me/mfa/recovery` | `me_regenerate_recovery` | — | 重发恢复码：当前密码 + 一个有效因子（TOTP 或恢复码）。 |
| POST | `/me/tokens` | `create_api_token` | — | 创建 API Token：明文**只在本响应渲染一次**（设计 D-c）。 |
| POST | `/me/tokens/{token_id}/revoke` | `revoke_api_token` | — | 吊销自己的 API Token（属主校验在 DAO；非属主 / 已吊销 → no-op 提示）。 |
| GET | `/site` | `product_site` | — | 产品站点页（**免登录**，匿名可看——页面是纯静态文案，无任何敏感数据）。 |
| GET | `/about` | `about` | — | 版本与运维信息。 |

### `iims_server/web/routes_instances.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/instances` | `instances_page` | — | 实例列表（``VIEW_REPORTS``）：按 ``system`` 分组、组内按 ``name``。 |
| GET | `/projects/{project_id}/instances/new` | `new_instance_page` | — | 新建表单（``EDIT_PROJECT``）。表单单独一页，不把编辑表单渲染在 ``VIEW_REPORTS`` 的 |
| POST | `/projects/{project_id}/instances` | `create_instance` | — | 新增（``EDIT_PROJECT``）：校验失败 **200** 重渲染 + 回填；成功 303 回列表。 |
| POST | `/projects/{project_id}/instances/test` | `test_instance` | — | 按**当前表单内容**做一次真实连库（``EDIT_PROJECT``）：不落库、不记审计。 |
| GET | `/projects/{project_id}/instances/{instance_id}/edit` | `edit_instance_page` | — | 编辑表单（``EDIT_PROJECT``）；跨项目的 ``instance_id`` → 同一个 404 页。 |
| POST | `/projects/{project_id}/instances/{instance_id}/edit` | `update_instance` | — | 保存（``EDIT_PROJECT``）：整行覆盖，``id`` / ``created_at`` 不变；口令三态见模块 |
| POST | `/projects/{project_id}/instances/{instance_id}/delete` | `delete_instance` | — | 删除一条（``EDIT_PROJECT``）；跨项目 / 不存在 → 404，且不碰任何行。 |
| POST | `/projects/{project_id}/instances/batch` | `batch_instances` | — | 批量启用 / 停用 / 删除（``EDIT_PROJECT``）；命中数用 ``?batch=<op>&hits=<n> |
| POST | `/projects/{project_id}/instances/slow-sql-window` | `save_slow_sql_window` | — | 保存慢 SQL 分析窗口（``EDIT_PROJECT``；**全局配置**，对所有项目生效）。 |

### `iims_server/web/routes_projects.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects` | `projects_page` | — | 登录即可看；**列表按 scope 过滤**（超管不受限，其余只看被授权项目）。 |
| POST | `/projects` | `create_project` | — | 新建项目（**只有超管**）：走 ``projects_dao.create`` 单一写入点（建目录 + 写 json  |
| GET | `/projects/{project_id}` | `project_detail` | — | 详情页（``VIEW_REPORTS``）。越权/不存在都由依赖或下面这一行收敛成同一个 404 页。 |
| POST | `/projects/{project_id}` | `update_project` | — | 改名 / 客户 / 备注 / 启停 / 导航入口启用（``EDIT_PROJECT``）。slug 与 project_ |
| POST | `/projects/{project_id}/webhook` | `set_project_webhook` | — | 设置 / 清空 webhook（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/webhook/test` | `test_webhook` | — | 给项目 webhook 发一条**测试通知**（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/wecom-webhook` | `set_project_wecom_webhook` | — | 设置或清空企业微信消息推送（群机器人）地址。 |
| POST | `/projects/{project_id}/wecom-webhook/test` | `test_wecom_webhook` | — | 向企业微信机器人发送固定测试消息。 |
| POST | `/projects/{project_id}/smtp` | `set_smtp_config_route` | — | 保存或清空 SMTP 邮件通知配置（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/llm` | `set_project_llm_route` | — | 保存项目级大模型选择（迁移 0038，``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/smtp/test` | `test_smtp` | — | 发送 SMTP 配置测试邮件（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/delete` | `delete_project` | — | 删除项目（**全局 MANAGE_PROJECTS**，只有超管）：json 条目 + 配置目录 + 表行。 |
| POST | `/projects/{project_id}/export/bundle` | `export_project_bundle` | — | 导出项目配置为加密配置包（浏览器下载，不落盘）。 |
| POST | `/projects/export/bundle` | `export_multiple_bundles` | — | 批量导出多个项目配置为加密配置包（浏览器下载，不落盘）。 |

### `iims_server/web/routes_targets.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/targets` | `targets_page` | — | 检查项列表（``VIEW_REPORTS``）：按 ``system`` 分组、组内按 ``name``。 |
| GET | `/projects/{project_id}/targets/new` | `new_target_page` | — | 新建表单（``EDIT_PROJECT``）。计划的路由表只列了 POST（新增），但页面要点要求 |
| POST | `/projects/{project_id}/targets` | `create_target` | — | 新增（``EDIT_PROJECT``）：校验失败 **200** 重渲染 + 回填；成功 303 回列表。 |
| POST | `/projects/{project_id}/targets/test` | `test_target` | — | 按**当前表单内容**做一次真实探测（``EDIT_PROJECT``）：不落库、不记审计。 |
| GET | `/projects/{project_id}/targets/{target_id}/edit` | `edit_target_page` | — | 编辑表单（``EDIT_PROJECT``）；跨项目的 ``target_id`` → 同一个 404 页。 |
| POST | `/projects/{project_id}/targets/{target_id}/edit` | `update_target` | — | 保存（``EDIT_PROJECT``）：整行覆盖，``id`` / ``created_at`` 不变。 |
| POST | `/projects/{project_id}/targets/{target_id}/delete` | `delete_target` | — | 删除一条（``EDIT_PROJECT``）；跨项目 / 不存在 → 404，且不碰任何行。 |
| POST | `/projects/{project_id}/targets/batch` | `batch_targets` | — | 批量启用 / 停用 / 删除（``EDIT_PROJECT``）；命中数用 ``?batch=<op>&hits=<n> |
