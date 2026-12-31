# deploy-cmdb — 系统部署管理：部署台账/模板/需求单/执行/运行记录/回滚/健康检查页面与 CMDB 部署扩展页签

> 代码参考文档 · 依据 `api/deploy-cmdb` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
|---|---|---|
| `iims_server/web/routes_deploy.py` | 部署台账首页 `GET …/deploy`、模板管理（`templates_page` / `template_edit` / `template_save` / `template_delete`）、需求单（`order_new` / `order_create` / `order_page` / `order_change` / `order_execute`）、运行记录（`runs_page` / `run_page` / `run_status_json`）、回滚（`run_rollback`）、健康检查（`run_health_check`） | 项目部署全生命周期：模板定义 → 需求单创建与审批 → 执行 → 运行记录查看 → 回滚与健康检查 |
| `iims_server/web/routes_deploy_cmdb.py` | CMDB 五类台账列表与编辑（apps / environments / artifacts / targets / resources，各含 `ledger_list` / `ledger_edit` / `ledger_save` / `ledger_delete`）、拓扑视图 `GET …/cmdb/topology` | 部署台账与派生拓扑：维护应用、环境、制品、目标、资源五类 CMDB 实体及其拓扑关系 |

---

## 鉴权与状态码

- **CSRF 保护**：所有 POST 写操作（模板保存/删除、需求单创建/审批/取消/执行、回滚、健康检查、CMDB 台账保存/删除）均受 CSRF 校验。
- **303 重定向**：POST 操作成功后以 303 重定向至对应的 GET 页面（如模板编辑页、需求单详情页、运行记录页），防止表单重复提交。
- **404 不存在**：当 `project_id`、`template_id`、`order_id`、`run_id` 或 CMDB 实体 ID 在数据库中不存在时返回 404。
- **健康检查**：`POST …/runs/{run_id}/health-check` 触发既有巡检一轮，路由标注 `RUN_DEPLOYMENT + CSRF`，即该操作同时要求 CSRF 令牌通过。

---

## 典型流程

1. **定义模板**：通过 `GET …/deploy/templates` 进入模板列表，点击新建或编辑进入 `template_edit` 页面，提交后由 `template_save` 处理（新建与更新共用同一处理函数，分别对应 `POST …/templates` 和 `POST …/templates/{template_id}/update`）。
2. **创建需求单**：通过 `GET …/deploy/orders/new` 打开新建表单，提交后 `order_create` 创建需求单；后续通过 `order_page` 查看详情。
3. **审批与执行**：审批人通过 `order_change` 执行 approve / reject / cancel 操作；审批通过后由 `order_execute` 触发部署执行。
4. **查看运行记录**：`runs_page` 展示运行记录列表，`run_page` 查看单次运行详情，`run_status_json` 提供 JSON 格式的实时状态数据。
5. **回滚**：在运行详情页触发 `run_rollback`，对该次运行执行回滚操作。
6. **健康检查**：在运行详情页触发 `run_health_check`，对目标执行一轮巡检。
7. **CMDB 台账维护**：通过 `routes_deploy_cmdb.py` 的五类实体（apps / environments / artifacts / targets / resources）各自的 `ledger_list` → `ledger_edit` → `ledger_save` / `ledger_delete` 完成台账 CRUD，最终通过 `topology` 页面查看派生拓扑。

---

## 注意事项

- **路径参数名逐字为 `project_id`**：所有路由均以 `/projects/{project_id}/…` 开头，`project_id` 是路径参数的唯一标识符，不可缩写或改名。
- **模板转义**：模板编辑页面（`template_edit`）渲染 Jinja2 模板时，模板内容中的特殊字符（如 `{{`、`{%`）需正确转义，避免 Jinja2 模板注入或渲染冲突。
- **无存在性 oracle**：`order_page`、`run_page` 等详情页面在 ID 不存在时统一返回 404，不泄露该 ID 是否曾经存在过的信息。
- **`ledger_list` 与 `ledger_edit` 复用**：五类 CMDB 实体（apps / environments / artifacts / targets / resources）共用同一组处理函数名（`ledger_list`、`ledger_edit`、`ledger_save`、`ledger_delete`），路由层面通过 URL 路径中的实体类型段区分，但后端处理逻辑由同一函数族承载。
- **`order_change` 多动作复用**：approve / reject / cancel 三个动作共用 `order_change` 处理函数，通过请求体中的动作字段区分具体操作。
- **`template_save` 新建与更新复用**：新建模板（`POST …/templates`）与更新模板（`POST …/templates/{template_id}/update`）共用 `template_save` 处理函数，通过 URL 中是否携带 `template_id` 区分新建与更新语义。

## 路由清单（机械抽取）

以下 44 条由 AST 扫描 `@router.*` 装饰器得到，路径 = 路由前缀 + 装饰器路径；鉴权列取装饰器/签名里出现的 `require_*` 依赖。

### `iims_server/web/routes_deploy.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/deploy` | `deploy_page` | — |  |
| GET | `/projects/{project_id}/deploy/templates` | `templates_page` | — |  |
| GET | `/projects/{project_id}/deploy/templates/{template_id}/edit` | `template_edit` | — |  |
| POST | `/projects/{project_id}/deploy/templates` | `template_save` | — |  |
| POST | `/projects/{project_id}/deploy/templates/{template_id}/update` | `template_save` | — |  |
| POST | `/projects/{project_id}/deploy/templates/{template_id}/delete` | `template_delete` | — |  |
| GET | `/projects/{project_id}/deploy/orders/new` | `order_new` | — |  |
| POST | `/projects/{project_id}/deploy/orders` | `order_create` | — |  |
| GET | `/projects/{project_id}/deploy/orders/{order_id}` | `order_page` | — |  |
| POST | `/projects/{project_id}/deploy/orders/{order_id}/approve` | `order_change` | — |  |
| POST | `/projects/{project_id}/deploy/orders/{order_id}/reject` | `order_change` | — |  |
| POST | `/projects/{project_id}/deploy/orders/{order_id}/cancel` | `order_change` | — |  |
| POST | `/projects/{project_id}/deploy/orders/{order_id}/execute` | `order_execute` | — |  |
| GET | `/projects/{project_id}/deploy/runs` | `runs_page` | — |  |
| GET | `/projects/{project_id}/deploy/runs/{run_id}` | `run_page` | — |  |
| GET | `/projects/{project_id}/deploy/runs/{run_id}/status.json` | `run_status_json` | — |  |
| POST | `/projects/{project_id}/deploy/runs/{run_id}/rollback` | `run_rollback` | — |  |
| POST | `/projects/{project_id}/deploy/runs/{run_id}/health-check` | `run_health_check` | — | 「健康检查 / 请求巡检」：触发既有巡检一轮（RUN_DEPLOYMENT + CSRF）。 |

### `iims_server/web/routes_deploy_cmdb.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/cmdb/apps` | `ledger_list` | — |  |
| GET | `/projects/{project_id}/cmdb/environments` | `ledger_list` | — |  |
| GET | `/projects/{project_id}/cmdb/artifacts` | `ledger_list` | — |  |
| GET | `/projects/{project_id}/cmdb/targets` | `ledger_list` | — |  |
| GET | `/projects/{project_id}/cmdb/resources` | `ledger_list` | — |  |
| GET | `/projects/{project_id}/cmdb/apps/{app_id}/edit` | `ledger_edit` | — |  |
| GET | `/projects/{project_id}/cmdb/environments/{env_id}/edit` | `ledger_edit` | — |  |
| GET | `/projects/{project_id}/cmdb/artifacts/{artifact_id}/edit` | `ledger_edit` | — |  |
| GET | `/projects/{project_id}/cmdb/targets/{target_id}/edit` | `ledger_edit` | — |  |
| GET | `/projects/{project_id}/cmdb/resources/{resource_id}/edit` | `ledger_edit` | — |  |
| POST | `/projects/{project_id}/cmdb/apps` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/environments` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/artifacts` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/targets` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/resources` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/apps/{app_id}/update` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/environments/{env_id}/update` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/artifacts/{artifact_id}/update` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/targets/{target_id}/update` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/resources/{resource_id}/update` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/apps/{app_id}/delete` | `ledger_delete` | — |  |
| POST | `/projects/{project_id}/cmdb/environments/{env_id}/delete` | `ledger_delete` | — |  |
| POST | `/projects/{project_id}/cmdb/artifacts/{artifact_id}/delete` | `ledger_delete` | — |  |
| POST | `/projects/{project_id}/cmdb/targets/{target_id}/delete` | `ledger_delete` | — |  |
| POST | `/projects/{project_id}/cmdb/resources/{resource_id}/delete` | `ledger_delete` | — |  |
| GET | `/projects/{project_id}/cmdb/topology` | `topology` | — |  |

