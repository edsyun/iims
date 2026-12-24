# deploy-cmdb — 系统部署管理：部署台账/模板/需求单/执行/运行记录/回滚/健康检查页面与 CMDB 部署扩展页签

> 代码参考文档 · 依据 `api/deploy-cmdb` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-24）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
|------|-------------|------|
| `iims_server/web/routes_deploy.py` | 部署台账、模板管理、需求单、执行、运行记录、回滚、健康检查 | 项目部署管理全流程页面，涵盖模板的创建/编辑/删除、需求单的创建/审批/驳回/取消/执行、运行记录的查看与状态轮询、回滚操作及健康检查触发 |
| `iims_server/web/routes_deploy_cmdb.py` | CMDB 部署扩展页签（应用/环境/制品/目标四类台账及拓扑） | 项目 CMDB 的四类部署台账与派生拓扑，提供台账的列表查看、编辑、保存、更新、删除及拓扑图展示 |

---

## 鉴权与状态码

### 鉴权依赖

- 所有路由均挂载在 `/projects/{project_id}/…` 路径下，`project_id` 为路径参数，用于定位项目上下文。
- 涉及写操作的 POST 路由（模板保存/更新/删除、需求单创建/审批/驳回/取消/执行、台账保存/更新/删除、回滚、健康检查）均要求 CSRF 令牌校验；健康检查路由明确标注 `RUN_DEPLOYMENT + CSRF` 权限。
- 模板编辑页 `template_edit`（GET）与台账编辑页 `ledger_edit`（GET）分别通过路径参数 `template_id`、`app_id`/`env_id`/`artifact_id`/`target_id` 定位资源。

### 状态码口径

| 状态码 | 触发场景 |
|--------|---------|
| **303 See Other** | 所有 POST 操作成功后执行 303 重定向，跳转至对应的 GET 页面（如模板保存后跳转模板列表、需求单操作后跳转需求单详情页、台账保存后跳转台账列表） |
| **404 Not Found** | 路径参数中指定的 `project_id`、`template_id`、`order_id`、`run_id`、`app_id`、`env_id`、`artifact_id`、`target_id` 不存在时返回 404 |

---

## 典型流程

### 1. 模板 → 需求单 → 执行 → 运行记录

```
模板管理 (templates)
  ├─ GET  /templates              → templates_page   模板列表
  ├─ GET  /templates/{id}/edit   → template_edit    新建/编辑模板
  ├─ POST /templates              → template_save    创建模板
  ├─ POST /templates/{id}/update → template_save    更新模板
  └─ POST /templates/{id}/delete → template_delete  删除模板

需求单 (orders)
  ├─ GET  /orders/new            → order_new       新建需求单
  ├─ POST /orders                → order_create    提交需求单
  ├─ GET  /orders/{id}           → order_page      需求单详情
  ├─ POST /orders/{id}/approve   → order_change    审批通过
  ├─ POST /orders/{id}/reject    → order_change    审批驳回
  ├─ POST /orders/{id}/cancel    → order_change    取消需求单
  └─ POST /orders/{id}/execute   → order_execute   执行部署

运行记录 (runs)
  ├─ GET  /runs                  → runs_page       运行记录列表
  ├─ GET  /runs/{id}             → run_page        运行记录详情
  ├─ GET  /runs/{id}/status.json→ run_status_json  运行状态轮询（JSON）
  ├─ POST /runs/{id}/rollback    → run_rollback    回滚
  └─ POST /runs/{id}/health-check→ run_health_check 健康检查
```

**典型操作序列：**

1. 管理员在模板页创建部署模板（`template_save`），定义部署步骤与参数。
2. 运维人员在需求单页（`order_new` → `order_create`）选择模板，填写部署参数，提交需求单。
3. 审批人通过 `order_change` 审批通过（approve）或驳回（reject）。
4. 审批通过后，通过 `order_execute` 触发执行，系统生成运行记录（run）。
5. 运维人员通过 `runs_page` / `run_page` 查看执行进度，前端轮询 `status.json` 获取实时状态。
6. 若执行失败，可通过 `run_rollback` 回滚至上一版本。
7. 可随时通过 `run_health_check` 触发一轮巡检，验证部署后服务健康状态。

### 2. CMDB 台账管理

```
CMDB 台账 (cmdb)
  ├─ GET  /cmdb/apps              → ledger_list    应用台账列表
  ├─ GET  /cmdb/environments     → ledger_list    环境台账列表
  ├─ GET  /cmdb/artifacts        → ledger_list    制品台账列表
  ├─ GET  /cmdb/targets          → ledger_list    目标台账列表
  ├─ GET  /cmdb/{type}/{id}/edit→ ledger_edit    编辑台账
  ├─ POST /cmdb/{type}           → ledger_save    创建台账
  ├─ POST /cmdb/{type}/{id}/update → ledger_save  更新台账
  ├─ POST /cmdb/{type}/{id}/delete  → ledger_delete 删除台账
  └─ GET  /projects/{x}/cmdb/topology         → topology       派生拓扑图
```

CMDB 四类台账（应用 apps、环境 environments、制品 artifacts、目标 targets）共享同一套 `ledger_list` / `ledger_edit` / `ledger_save` / `ledger_delete` 处理函数，通过路径中的资源类型段区分。

---

## 注意事项

1. **路径参数命名硬约束**：所有路由的路径参数名必须逐字使用 `project_id`、`template_id`、`order_id`、`run_id`、`app_id`、`env_id`、`artifact_id`、`target_id`，前端模板与后端路由注册均依赖这些精确名称，不可自行缩写或改名。

2. **模板编辑页双重入口**：`template_edit`（GET）同时服务于新建和编辑两种场景——新建时路径为 `/templates`（无 `template_id`），编辑时路径为 `/templates/{template_id}/edit`；`template_save`（POST）同理，新建提交到 `/templates`，更新提交到 `/templates/{template_id}/update`，但共用同一个处理函数 `template_save`。

3. **需求单状态流转不可逆**：`order_change` 处理函数承载 approve / reject / cancel 三种操作，均通过 POST 提交并经 303 重定向回需求单详情页；已执行（execute）的需求单不可再次审批或取消。

4. **运行状态轮询机制**：`run_status_json`（GET `/runs/{run_id}/status.json`）返回 JSON 格式的运行状态，供前端轮询使用；该接口不经过 303 重定向，直接返回 JSON 响应体。

5. **健康检查触发而非查询**：`run_health_check`（POST）的语义是"触发既有巡检一轮"，而非查询健康状态；执行后需通过 `run_page` 或 `status.json` 获取巡检结果。

6. **CMDB 台账无独立存在性校验接口**：台账的编辑页 `ledger_edit`（GET）在 `app_id` / `env_id` / `artifact_id` / `target_id` 不存在时直接返回 404，不存在单独的"是否存在"查询接口，即不存在存在性 oracle——调用方无法在不触发 404 的情况下探测某条台账是否存在。

7. **拓扑页只读**：`topology`（GET `/projects/{project_id}/cmdb/topology`）仅展示派生拓扑，不提供写操作；拓扑数据由四类台账的关联关系自动派生。

## 路由清单（机械抽取）

以下 39 条由 AST 扫描 `@router.*` 装饰器得到，路径 = 路由前缀 + 装饰器路径；鉴权列取装饰器/签名里出现的 `require_*` 依赖。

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
| GET | `/projects/{project_id}/cmdb/apps/{app_id}/edit` | `ledger_edit` | — |  |
| GET | `/projects/{project_id}/cmdb/environments/{env_id}/edit` | `ledger_edit` | — |  |
| GET | `/projects/{project_id}/cmdb/artifacts/{artifact_id}/edit` | `ledger_edit` | — |  |
| GET | `/projects/{project_id}/cmdb/targets/{target_id}/edit` | `ledger_edit` | — |  |
| POST | `/projects/{project_id}/cmdb/apps` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/environments` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/artifacts` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/targets` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/apps/{app_id}/update` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/environments/{env_id}/update` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/artifacts/{artifact_id}/update` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/targets/{target_id}/update` | `ledger_save` | — |  |
| POST | `/projects/{project_id}/cmdb/apps/{app_id}/delete` | `ledger_delete` | — |  |
| POST | `/projects/{project_id}/cmdb/environments/{env_id}/delete` | `ledger_delete` | — |  |
| POST | `/projects/{project_id}/cmdb/artifacts/{artifact_id}/delete` | `ledger_delete` | — |  |
| POST | `/projects/{project_id}/cmdb/targets/{target_id}/delete` | `ledger_delete` | — |  |
| GET | `/projects/{project_id}/cmdb/topology` | `topology` | — |  |
