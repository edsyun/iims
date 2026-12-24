# 项目二级导航 17 入口勾选状态对照表

> 配套设计稿：`2026-12-07-project-nav-module-toggle-design.md`（迁移 0047 / `enabled_modules_json`）。
> 本表的数据源是 `iims_server/dao/projects.py` 的 `PROJECT_NAV_GROUPS`，与导航宏 `_project_nav_macro.html` 的 `groups`、详情页表单字段一一对应。

## 列含义

| 列 | 说明 |
| --- | --- |
| 默认 | 新建项目时的勾选状态（17 项默认全启用；M0051 为存量项目追加部署管理，保留已关闭的入口） |
| 入口名称 | 项目详情页复选框旁显示的中文文案 |
| 路由 key | 存进 `enabled_modules_json` 的值，也是导航 tab 的 URL 路径段 |
| 表单字段名 | 详情页 `<input name="...">`，规则为 `module_` + key 中的 `-` 换成 `_`（如 `api-stats` → `module_api_stats`） |

## 巡检执行（6 项）

| 默认 | 入口名称 | 路由 key | 表单字段名 |
| --- | --- | --- | --- |
| 勾选 | 应用巡检 | `targets` | `module_targets` |
| 勾选 | 数据库巡检 | `instances` | `module_instances` |
| 勾选 | 主机巡检 | `monitoring` | `module_monitoring` |
| 勾选 | 数据同步 | `flink` | `module_flink` |
| 勾选 | 消息队列 | `rocketmq` | `module_rocketmq` |
| 勾选 | K8s 集群 | `k8s` | `module_k8s` |

## 监控看板（4 项）

| 默认 | 入口名称 | 路由 key | 表单字段名 |
| --- | --- | --- | --- |
| 勾选 | 日志监控 | `logs` | `module_logs` |
| 勾选 | 入口看板 | `ngx` | `module_ngx` |
| 勾选 | 接口调用分析 | `api-stats` | `module_api_stats` |
| 勾选 | 数据对账 | `sync-check` | `module_sync_check` |

## 资产容量（2 项）

| 默认 | 入口名称 | 路由 key | 表单字段名 |
| --- | --- | --- | --- |
| 勾选 | 表空间一览 | `table-stats` | `module_table_stats` |
| 勾选 | 资产台账 | `cmdb` | `module_cmdb` |

## 运营闭环（5 项）

| 默认 | 入口名称 | 路由 key | 表单字段名 |
| --- | --- | --- | --- |
| 勾选 | 部署管理 | `deploy` | `module_deploy` |
| 勾选 | 告警管理 | `alerts` | `module_alerts` |
| 勾选 | 运维待办 | `todos` | `module_todos` |
| 勾选 | 趋势分析 | `trend` | `module_trend` |
| 勾选 | 巡检历史 | `reports` | `module_reports` |

## 补充说明

1. **分组归属**：巡检执行 6 + 监控看板 4 + 资产容量 2 + 运营闭环 5 = 17 项，与 `dao/projects.py` 的 `PROJECT_NAV_GROUPS` 和导航宏 `groups` 同源。
2. **勾选 = 显示**：勾选的入口在该项目二级导航中渲染；取消勾选则隐藏，但直接敲 URL 仍可访问（不做访问控制）。
3. **空组处理**：某组全部入口取消勾选时，该组的组名行 + tab 行整块不显示。
4. **约束**：至少保留 1 个入口，17 个全关会被拒绝（中文报错「至少保留一个导航入口」）。
5. **数据来源**：上表「默认」列是**默认值**。某个具体项目的实际勾选状态存在 `project.enabled_modules_json` 列中；查询方式：`SELECT enabled_modules_json FROM project WHERE slug = '<项目 slug>';`。
