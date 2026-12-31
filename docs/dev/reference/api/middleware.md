# middleware — Flink CDC、RocketMQ、K8s 三类中间件巡检页面与接口

> 代码参考文档 · 依据 `api/middleware` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
|---|---|---|
| `iims_server/web/routes_flink.py` | 页面（GET + POST→303）：链路列表页、单链路详情页、新建/编辑表单；写操作（POST）：创建、更新、删除、启停、保存凭据；JSON API（GET）：链路列表查询 | Flink CDC 链路全生命周期管理，含配置、轮次结论、定时裸指标与历史轮次展示 |
| `iims_server/web/routes_rocketmq.py` | 页面（GET + POST→303）：集群列表页、新建/编辑表单；写操作（POST）：创建、更新、删除、启停、保存凭据；JSON API（GET）：集群列表查询 | RocketMQ 集群全生命周期管理，凭据类型为 KubeSphere token + Dashboard 账号 |
| `iims_server/web/routes_k8s.py` | 页面（GET + POST→303）：集群列表页、新建/编辑表单；写操作（POST）：创建、更新、删除、启停、保存凭据；JSON API（GET）：集群列表查询 | K8s 集群全生命周期管理，凭据类型为只读 SA token；更新操作含两份人工事实白名单整组替换 |

三个路由模块采用同构的三段路由分层：页面渲染（GET + POST→303 重定向）、写操作（POST，全部经 `check_csrf` 校验）、JSON API（GET，供趋势页与前端消费）。路由文件内部以注释分节，未拆分独立模块。

## 鉴权与状态码

**权限依赖**

所有页面与 JSON API 的读取操作受 `VIEW_REPORTS` 权限控制；涉及新建、编辑表单的页面（`/new`、`/edit`）及全部写操作受 `EDIT_PROJECT` 权限控制。三类中间件（Flink CDC、RocketMQ、K8s）共用同一张权限表，不存在按中间件类型独立授权的机制。

**CSRF 校验**

全部 POST 写操作（创建、更新、删除、启停、保存凭据）均经过 `check_csrf` 依赖校验。未通过 CSRF 校验的请求将被拒绝。

**状态码口径**

- **303 See Other**：页面表单提交成功后，POST 处理函数返回 303 重定向至列表页或详情页，防止刷新重复提交。
- **404**：当 `project_id`、`link_id`（Flink）或 `cluster_id`（RocketMQ / K8s）对应的资源不存在时返回 404。
- **JSON API**：GET 接口返回 JSON 格式的链路/集群列表数据，供趋势页与未来前端消费。

## 典型流程

**新建一条 Flink CDC 链路**

1. 用户访问 `GET /projects/{project_id}/flink/new`，需 `EDIT_PROJECT` 权限，渲染新建链路表单。
2. 用户填写链路配置后提交表单，触发 `POST /projects/{project_id}/flink/links/new`，经 `check_csrf` 校验后执行 `flink_create_link` 处理函数。
3. 创建成功后返回 303 重定向至链路列表页 `GET /projects/{project_id}/flink`。

**编辑并保存 RocketMQ 集群凭据**

1. 用户访问 `GET /projects/{project_id}/rocketmq/{cluster_id}/edit`，渲染编辑表单。
2. 提交凭据信息，触发 `POST /projects/{project_id}/rocketmq/clusters/{cluster_id}/credential`，经 `check_csrf` 校验后执行 `rocketmq_save_credential`，保存 KubeSphere token + Dashboard 账号。

**查询 K8s 集群列表 JSON 数据**

1. 前端或趋势页发起 `GET /projects/{project_id}/k8s/api/clusters`，需 `VIEW_REPORTS` 权限。
2. 返回 JSON 格式的集群列表，供前端消费。

**删除链路/集群**

删除操作仅移除链路或集群配置本身，历史巡检数据保留——Flink 的 `flink_check` / `flink_metrics`、RocketMQ 的 `rocketmq_check` / `rocketmq_metrics`、K8s 的 `k8s_check` / `k8s_metrics` 在删除后不级联清除。

## 注意事项

- **路径参数名逐字为 `project_id`**：所有路由的路径参数均为 `{project_id}`，不存在 `project_id` 的别名或缩写形式。
- **Flink 独有单链路详情页**：Flink CDC 模块提供 `GET /projects/{project_id}/flink/{link_id}` 详情页，展示配置、轮次结论、定时裸指标与历史轮次；RocketMQ 和 K8s 模块的路由清单中未出现对应的单集群详情页路由。
- **K8s 更新操作的白名单整组替换**：`k8s_update_cluster` 更新集群配置时涉及两份人工事实白名单的整组替换，非增量更新。
- **删除不级联清除历史数据**：三类中间件的删除操作均保留历史巡检记录（`*_check` / `*_metrics`），删除后这些数据仍可通过数据库查询获取，但不再出现在页面展示中。
- **凭据类型因中间件而异**：Flink CDC 保存的是反向代理 Basic Auth 凭据；RocketMQ 保存的是 KubeSphere token + Dashboard 账号；K8s 保存的是只读 SA token。
- **模板转义**：页面渲染基于 Jinja2 模板引擎，所有用户输入在模板中输出时须经 Jinja2 自动转义，防止 XSS 注入。
- **JSON API 仅覆盖列表查询**：三类中间件的 JSON API 均只提供列表查询接口（`api/links` 或 `api/clusters`），未提供单条记录的 JSON API 端点。

## 路由清单（机械抽取）

以下 28 条由 AST 扫描 `@router.*` 装饰器得到，路径 = 路由前缀 + 装饰器路径；鉴权列取装饰器/签名里出现的 `require_*` 依赖。

### `iims_server/web/routes_flink.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/flink` | `flink_list_page` | — | 链路列表页（``VIEW_REPORTS``）。 |
| GET | `/projects/{project_id}/flink/new` | `flink_new_page` | — | 新建链路表单（``EDIT_PROJECT``）。 |
| GET | `/projects/{project_id}/flink/{link_id}` | `flink_detail_page` | — | 单链路详情页（``VIEW_REPORTS``）：配置 + 轮次结论 + 定时裸指标 + 历史轮次。 |
| GET | `/projects/{project_id}/flink/{link_id}/edit` | `flink_edit_page` | — | 编辑链路表单（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/flink/links/new` | `flink_create_link` | — | 新建链路。 |
| POST | `/projects/{project_id}/flink/links/{link_id}/update` | `flink_update_link` | — | 更新链路配置。 |
| POST | `/projects/{project_id}/flink/links/{link_id}/delete` | `flink_delete_link` | — | 删除链路（历史 `flink_check` / `flink_metrics` 保留）。 |
| POST | `/projects/{project_id}/flink/links/{link_id}/toggle` | `flink_toggle_link` | — | 启用/停用链路。 |
| POST | `/projects/{project_id}/flink/links/{link_id}/credential` | `flink_save_credential` | — | 保存反向代理 Basic Auth 凭据。 |
| GET | `/projects/{project_id}/flink/api/links` | `flink_list_api` | — | 链路列表 JSON API（供趋势页与未来前端消费）。 |

### `iims_server/web/routes_k8s.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/k8s` | `k8s_list_page` | — | 集群列表页（``VIEW_REPORTS``）。 |
| GET | `/projects/{project_id}/k8s/new` | `k8s_new_page` | — | 新建集群表单（``EDIT_PROJECT``）。 |
| GET | `/projects/{project_id}/k8s/{cluster_id}/edit` | `k8s_edit_page` | — | 编辑集群表单（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/k8s/clusters/new` | `k8s_create_cluster` | — | 新建集群。 |
| POST | `/projects/{project_id}/k8s/clusters/{cluster_id}/update` | `k8s_update_cluster` | — | 更新集群配置（含两份人工事实白名单整组替换）。 |
| POST | `/projects/{project_id}/k8s/clusters/{cluster_id}/delete` | `k8s_delete_cluster` | — | 删除集群（历史 `k8s_check` / `k8s_metrics` 保留）。 |
| POST | `/projects/{project_id}/k8s/clusters/{cluster_id}/toggle` | `k8s_toggle_cluster` | — | 启用/停用集群。 |
| POST | `/projects/{project_id}/k8s/clusters/{cluster_id}/credential` | `k8s_save_credential` | — | 保存集群凭据（只读 SA token）。 |
| GET | `/projects/{project_id}/k8s/api/clusters` | `k8s_list_api` | — | 集群列表 JSON API（供前端消费）。 |

### `iims_server/web/routes_rocketmq.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/rocketmq` | `rocketmq_list_page` | — | 集群列表页（``VIEW_REPORTS``）。 |
| GET | `/projects/{project_id}/rocketmq/new` | `rocketmq_new_page` | — | 新建集群表单（``EDIT_PROJECT``）。 |
| GET | `/projects/{project_id}/rocketmq/{cluster_id}/edit` | `rocketmq_edit_page` | — | 编辑集群表单（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/rocketmq/clusters/new` | `rocketmq_create_cluster` | — | 新建集群。 |
| POST | `/projects/{project_id}/rocketmq/clusters/{cluster_id}/update` | `rocketmq_update_cluster` | — | 更新集群配置。 |
| POST | `/projects/{project_id}/rocketmq/clusters/{cluster_id}/delete` | `rocketmq_delete_cluster` | — | 删除集群（历史 `rocketmq_check` / `rocketmq_metrics` 保留）。 |
| POST | `/projects/{project_id}/rocketmq/clusters/{cluster_id}/toggle` | `rocketmq_toggle_cluster` | — | 启用/停用集群。 |
| POST | `/projects/{project_id}/rocketmq/clusters/{cluster_id}/credential` | `rocketmq_save_credential` | — | 保存集群凭据（KubeSphere token + Dashboard 账号）。 |
| GET | `/projects/{project_id}/rocketmq/api/clusters` | `rocketmq_list_api` | — | 集群列表 JSON API（供前端消费）。 |

