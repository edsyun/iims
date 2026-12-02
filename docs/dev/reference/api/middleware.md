# middleware — Flink CDC、RocketMQ、K8s 三类中间件巡检页面与接口

> 代码参考文档 · 依据 `api/middleware` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
| :--- | :--- | :--- |
| `iims_server/web/routes_flink.py` | `/projects/{project_id}/flink` 系列路由 | Flink CDC 链路全生命周期管理（列表、详情、增删改、凭据、JSON API） |
| `iims_server/web/routes_rocketmq.py` | `/projects/{project_id}/rocketmq` 系列路由 | RocketMQ 集群全生命周期管理（列表、增删改、凭据、JSON API） |
| `iims_server/web/routes_k8s.py` | `/projects/{project_id}/k8s` 系列路由 | K8s 集群全生命周期管理（列表、增删改、凭据、JSON API） |

## 鉴权与状态码

- **CSRF 防护**：所有 POST 写操作（创建、更新、删除、启停、保存凭据）均强制调用 `check_csrf` 校验。
- **页面跳转**：GET 请求渲染页面，POST 请求处理成功后返回 `303` 状态码以触发重定向。
- **权限控制**：
    - 列表页与详情页读取依赖 `VIEW_REPORTS` 权限。
    - 新建与编辑表单依赖 `EDIT_PROJECT` 权限。
    - Flink、RocketMQ、K8s 三组路由共享同一张权限表。
- **异常处理**：未授权或资源不存在时返回 `404`；CSRF 校验失败按框架默认机制处理（材料未明确具体状态码，仅提及 `check_csrf` 存在）。

## 典型流程

1. **Flink CDC 链路管理**：
    - 用户通过 `flink_list_page` 查看链路列表。
    - 进入 `flink_detail_page` 查看配置、轮次结论、定时裸指标及历史轮次。
    - 通过 `flink_create_link` 或 `flink_update_link` 修改配置，保存反向代理 Basic Auth 凭据至 `flink_save_credential`。
    - 使用 `flink_toggle_link` 控制链路启停，删除操作由 `flink_delete_link` 执行（保留历史 `flink_check` / `flink_metrics`）。
    - 前端通过 `flink_list_api` 获取 JSON 数据用于趋势展示。

2. **RocketMQ 集群管理**：
    - 用户通过 `rocketmq_list_page` 查看集群列表。
    - 通过 `rocketmq_create_cluster` 或 `rocketmq_update_cluster` 管理集群配置。
    - 通过 `rocketmq_save_credential` 保存 KubeSphere token 及 Dashboard 账号。
    - 使用 `rocketmq_toggle_cluster` 控制启停，`rocketmq_delete_cluster` 执行删除（保留历史 `rocketmq_check` / `rocketmq_metrics`）。
    - 前端通过 `rocketmq_list_api` 获取列表 JSON。

3. **K8s 集群管理**：
    - 用户通过 `k8s_list_page` 查看集群列表。
    - 通过 `k8s_create_cluster` 或 `k8s_update_cluster` 管理集群，后者包含两份人工事实白名单的整组替换逻辑。
    - 通过 `k8s_save_credential` 保存只读 SA token。
    - 使用 `k8s_toggle_cluster` 控制启停，`k8s_delete_cluster` 执行删除（保留历史 `k8s_check` / `k8s_metrics`）。
    - 前端通过 `k8s_list_api` 获取列表 JSON。

## 注意事项

- **路由结构约束**：三个文件（`routes_flink.py`, `routes_rocketmq.py`, `routes_k8s.py`）均遵循 `docs/dev/split-routes-monitoring.md` 的职责分层，因规模较小，将页面（GET/POST→303）、写操作（POST, `check_csrf`）、JSON API（GET）合并在同一文件中，通过注释分节。
- **参数命名硬约束**：所有路由路径中的项目标识必须严格使用 `project_id`，不可替换为其他变量名。
- **数据保留策略**：执行删除操作（`flink_delete_link`, `rocketmq_delete_cluster`, `k8s_delete_cluster`）时，系统**不级联删除**历史巡检数据，必须保留对应的 `*_check` 和 `*_metrics` 记录。
- **凭据类型差异**：
    - Flink 保存的是反向代理 Basic Auth 凭据。
    - RocketMQ 保存的是 KubeSphere token 及 Dashboard 账号。
    - K8s 保存的是只读 SA token。
- **K8s 更新特殊性**：`k8s_update_cluster` 接口包含“两份人工事实白名单整组替换”逻辑，需确保前端提交数据的完整性。
- **权限复用**：三组中间件页面的权限校验逻辑完全一致，均复用同一张权限表，无需为特定中间件配置独立权限标识。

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

