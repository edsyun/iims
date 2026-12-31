# projects-assets — 首页与项目、应用巡检目标、数据库实例、主机与 agent、CMDB 资产台账

> 代码参考文档 · 依据 `api/projects-assets` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

# 接口参考文档

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
|---|---|---|
| `iims_server/web/routes_home.py` | `/`（门户工作台）、`/me`（设置/改密码/偏好）、`/about`（版本与运维信息）、`/site`（产品站点页，免登录） | 首页上半屏问候区 + 行动三卡（待办·告警·系统消息）+ 默认项目工作区取数在 `iims_server.web.portal`；下半屏全局总览（KPI/图表/项目台账）取数在 `iims_server.web.overview`，两份上下文在 `index` 合并，项目表一个请求只查一次 |
| `iims_server/web/routes_projects.py` | `/projects`（列表 + 新建）、`/projects/{project_id}`（详情 + 改名 + 启停 + webhook + 删除）、`/projects/{project_id}/export/bundle`（导出配置包） | 项目全生命周期管理；列表按 `scope` 过滤，超管不受限；新建项目只有超管；删除项目需全局 `MANAGE_PROJECTS` |
| `iims_server/web/routes_targets.py` | `/projects/{project_id}/targets`（列表 + 增改删 + 批量 + 测试探测） | 应用巡检目标管理；按 `system` 分组、组内按 `name` 排序 |
| `iims_server/web/routes_instances.py` | `/projects/{project_id}/instances`（列表 + 增改删 + 批量 + 测试连库 + 慢 SQL 窗口） | 数据库实例管理；`test_instance` 按当前表单内容做一次真实连库，不落库、不记审计；`slow-sql-window` 是全局配置，对所有项目生效 |
| `iims_server/web/routes_agent.py` | `/api/agent/heartbeat`（心跳）、`/api/agent/metrics`（上报）、`/api/agent/install.sh`（安装器渲染） | 主机上报通道的 HTTP 入口；鉴权是逐台令牌，不是会话 cookie |
| `iims_server/web/routes_cmdb.py` | `/projects/{project_id}/cmdb`（台账列表 + 详情 + 编辑 + 同步 + 关系 + JSON API） | CMDB 资产台账；三段路由——页面（GET + POST→303）、写操作（POST，全部 `check_csrf`）、JSON API（GET，装配后的台账列表含现算名称/悬空标记） |

## 鉴权与状态码

### 能力依赖

各路由模块通过 `require_project(能力)` 依赖实现权限收敛，涉及的能力常量：

| 能力 | 适用动作 |
|---|---|
| `VIEW_REPORTS` | 看列表、看详情 |
| `EDIT_PROJECT` | 改名、改 customer/note、启停、webhook、新增/编辑/删除/批量目标与实例 |
| `MANAGE_PROJECTS` | 删除项目（仅超管） |

新建项目（`POST /projects`）只有超管可操作，不经过 `require_project` 而是走独立的超管校验。

### Agent 路由的鉴权例外

`/api/agent/*` 三条路由使用**逐台令牌**鉴权，不调用 `deps.check_csrf`——这是"每条写路由都要 `check_csrf`"的唯一例外。请求不携带 cookie 也能通过，因此不存在 CSRF 面。这些路由**绝不**回退到 cookie 会话（测试用例 `test_cookie_session_is_ignored_by_the_agent_api` 钉着此约束）。

### 状态码口径

| 场景 | 状态码 | 说明 |
|---|---|---|
| 表单校验失败 | **200** 重渲染 + 回填 | 目标/实例的 `create_*` 和 `update_*` 校验失败时原地回显表单，不跳转 |
| 写操作成功 | **303** 重定向 | 成功后 303 跳转到列表页或详情页 |
| 跨项目或不存在 | **404** | 越权/不存在都由依赖收敛成同一个 404 页，不泄露资源是否存在 |
| 台账关系新增非法组合 | **200** 原地回显详情页 | 与 `routes_admin` 口径一致 |

### 不存在性 oracle 防护

项目详情、目标编辑、实例编辑等路由中，越权与不存在统一返回同一个 404 页，不区分"无权限"与"不存在"，避免存在性 oracle 泄露。

## 典型流程

### 1. 新建巡检目标

1. 用户访问 `GET /projects/{project_id}/targets/new`，需 `EDIT_PROJECT` 能力。
2. 填写表单后提交 `POST /projects/{project_id}/targets`（`create_target`）。
3. 校验失败 → **200** 重渲染表单并回填已填字段。
4. 校验通过 → **303** 重定向到目标列表页。
5. 可在提交前调用 `POST /projects/{project_id}/targets/test`（`test_target`）按当前表单内容做一次真实探测，不落库、不记审计。

### 2. 数据库实例批量操作

1. 在实例列表页勾选多条记录。
2. 提交 `POST /projects/{project_id}/instances/batch`（`batch_instances`），需 `EDIT_PROJECT` 能力。
3. 支持启用/停用/删除三种操作，命中数通过 `?batch=<op>` 查询串传递。

### 3. CMDB 资产同步

1. 调用 `POST /projects/{project_id}/cmdb/sync`（`cmdb_sync`），需 `EDIT_PROJECT` 能力，全部写操作经过 `check_csrf`。
2. 从六类巡检配置一键同步补缺，**只新增，绝不覆盖/删除**已有台账行。
3. 同步结果消息通过 `?created=N` 查询串回显。

### 4. Agent 心跳与上报

1. Agent 调用 `POST /api/agent/heartbeat`，服务端回「采吗 + 原因」，要采时连命令清单一起回。
2. Agent 采集后调用 `POST /api/agent/metrics`，服务端解析（复用 SSH 口径）并与消费待采请求**同事务**落库。
3. 安装器通过 `GET /api/agent/install.sh` 按主机渲染，内嵌对外地址与明文令牌。

### 5. 改密码

1. 用户访问 `GET /me`（`me_page`），这是改密码的唯一入口，也是 `must_change_password` 的出口。
2. 提交 `POST /me`（`change_password`），成功后**吊销全部会话并重新签发一个**给当前浏览器。

## 注意事项

- **模板转义**：所有页面通过 Jinja2 渲染，变量输出默认经过 HTML 转义；表单回填字段值时同样依赖模板引擎的自动转义，不存在 `|safe` 绕过。
- **参数名逐字 `project_id`**：所有路由路径参数统一使用 `project_id`，不存在 `pid`、`proj_id` 等别名。
- **无存在性 oracle**：越权与不存在统一收敛成同一个 404 页，不区分"无权限"与"不存在"，防止通过状态码差异探测资源是否存在。
- **`scope` 过滤**：项目列表按 `scope` 过滤——超管不受限，其余用户只看被授权项目；首页门户工作台的全局总览同样按 `scope` 过滤。
- **`slow-sql-window` 是全局配置**：保存慢 SQL 分析窗口对所有项目生效，不是项目级隔离。
- **CMDB 同步只新增不覆盖**：`cmdb_sync` 从六类巡检配置一键同步补缺，只新增，绝不覆盖/删除已有台账行。
- **Agent 路由绝不回退 cookie 会话**：一旦回退，第三方站点就能借浏览器里的登录态打这些接口，CSRF 面立刻回来。
- **API Token 明文只渲染一次**：创建 API Token 后明文只在本响应渲染一次（设计 D-c），后续无法再次获取。
- **改密码后吊销全部会话**：成功后吊销全部会话并重新签发一个给当前浏览器，其余设备的会话立即失效。
- **实例/目标的编辑是整行覆盖**：`update_instance` 和 `update_target` 保存时整行覆盖，`id` / `created_at` 不可修改。
- **删除操作不碰任何行**：跨项目或不存在 → 404，且不碰任何行——删除操作在路径不合法时不产生副作用。
- **关系删除回跳方向**：`cmdb_delete_relation` 回跳方向按表单里带的 `back` 资产决定。
- **导出不落盘**：`export_project_bundle` 和 `export_multiple_bundles` 导出项目配置为加密配置包，通过浏览器下载，不落盘。

### 飞书 Webhook 保存与发送校验

飞书 Webhook 地址的保存遵循"留空不修改"原则：表单提交时若 `webhook` 字段为空且未勾选清空，则不写库、不插审计，直接重定向回项目页；勾选清空（`clear_webhook`）时忽略输入框内容，将 token 置空；否则对输入值执行 `strip()` 后调用 `validate_feishu_webhook` 校验。校验规则依次为：非空、必须 HTTPS 协议、不含空白、控制字符或用户信息、域名在白名单内、有效端口为 443、路径必须以飞书机器人回调前缀开头且不能仅为前缀（需包含机器人令牌）。任一规则不通过即以 200 原地渲染错误页面，错误提示中不包含用户提交的地址明文。校验通过后由 `projects_dao.set_webhook_enc` 加密写入，审计日志仅记录 `state` 为 `set` 或 `cleared`，绝不记录地址明文。

发送前，`test_webhook` 路由先通过通知层解密取得当前 webhook 地址，再次执行 `validate_feishu_webhook` 校验；未配置或校验失败均以 200 渲染中文原因，不返回 303 或 500。底层 `_post_feishu` 在发起 HTTP 请求时设置 `allow_redirects=False`，禁止自动重定向，防止 webhook 地址被 30x 跳转到非预期端点。发送失败时仅向页面展示固定文案，日志只记录项目标识及异常类型，不暴露 webhook URL 或响应体内容。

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
