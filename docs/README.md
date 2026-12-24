# docs 目录导航

按「怎么用 → 怎么改 → 为什么 → 历史」组织（过程稿已于 2026-12-21 归档入 `_archive/`）。
约定（能不能这么改）看 [`AGENTS.md`](../AGENTS.md)；本文件只管**去哪儿找**。

## 目录

| 目录 | 内容 |
|---|---|
| [`../README.md`](../README.md) | 快速开始与功能总览（所有人第一入口） |
| [`user-guide/`](user-guide/) | 用户手册（唯一权威 `user-manual.md`；截图/样式在 `assets/`） |
| [`dev/`](dev/) | 开发者文档：架构、测试、踩坑、运维与部署（入口 [`architecture.md`](dev/architecture.md)） |
| [`dev/reference/`](dev/reference/README.md) | **代码参考**（生成物，不手写）：8 包 / 225 路由 / 60 表 / 4 主链路；数字以 `extract.py` 产出为准 |
| [`dev/agent-notes/`](dev/agent-notes/) | 代理约定明细：能力清单、指标不变量、常用命令（按需读） |
| [`designs/`](designs/) | 设计决策库（索引见下） |
| [`assets/`](assets/) | 非 Markdown 资产：建库 SQL、授权 SQL、公开排除清单 yml |

## 按任务找文档

| 我要… | 去哪 |
|---|---|
| 装起来、跑第一次巡检 | 根 [`README.md`](../README.md) → [`user-guide/`](user-guide/) |
| 改代码前搞清现状 | [`dev/reference/`](dev/reference/README.md) → [`dev/architecture.md`](dev/architecture.md) |
| 查项目导航 16 入口勾选状态 / key | [`dev/project-nav-modules-reference.md`](dev/project-nav-modules-reference.md) |
| 写测试 / 跑浏览器用例 | [`dev/testing.md`](dev/testing.md) / [`dev/playwright-functional-testcases.md`](dev/playwright-functional-testcases.md) |
| 查线上部署与升级 | [`dev/prod-deploy.md`](dev/prod-deploy.md) / [`dev/prod-release-update.md`](dev/prod-release-update.md) |
| 调研部署管理竞品 / v2.1 规划（待实施） | [`调研`](dev/system-deployment-management-survey.md) / [`规划`](designs/2026-12-23-v2.1-deployment-management-design.md) |

## 设计文档索引

| 文档 | 主题 |
|---|---|
| [`2026-09-11-database-metrics-monitoring-design`](designs/2026-09-11-database-metrics-monitoring-design.md) | 指标口径、阈值、边界 |
| [`v1.1-api-spec`](designs/v1.1-api-spec.md) | 趋势/告警 REST 契约、分级保留、通知口径 |
| [`2026-11-08-logging-design`](designs/2026-11-08-logging-design.md) | 服务端运行日志（配置点只在 `_cmd_serve`；凭据绝不进日志） |
| [`2026-11-12-k8s-cluster-inspection-design`](designs/2026-11-12-k8s-cluster-inspection-design.md) | K8s 巡检：两车道 / GET-only / 结论现算 |
| [`2026-11-12-cmdb-asset-management-design`](designs/2026-11-12-cmdb-asset-management-design.md) | CMDB 资产台账（0025） |
| [`2026-11-13-cert-expiry-alerting-design`](designs/2026-11-13-cert-expiry-alerting-design.md) | 证书剩余天数告警（30/7 阈值） |
| [`2026-11-19-llm-aiops-gateway-design`](designs/2026-11-19-llm-aiops-gateway-design.md) | 大模型 AI 解读（gateway / 两档脱敏 / 0034 缓存） |
| [`2026-11-22-llm-provider-settings-design`](designs/2026-11-22-llm-provider-settings-design.md) | 大模型供应商界面配置（0038，四级装配） |
| [`2026-11-20-project-nav-grouping-design`](designs/2026-11-20-project-nav-grouping-design.md) | 项目二级导航分组（4 组 16 入口） |
| [`2026-12-04-sidebar-nav-grouping-design`](designs/2026-12-04-sidebar-nav-grouping-design.md) | 侧栏一级导航分组（`web/nav.py` 唯一声明表） |
| [`2026-12-01-mfa-identity-design`](designs/2026-12-01-mfa-identity-design.md) | 组合鉴别 M1（0040） |
| [`2026-12-01-rbac-separation-design`](designs/2026-12-01-rbac-separation-design.md) | 职责分离 M2（0041：审批框架 / 再鉴别） |
| [`2026-12-08-slow-sql-three-dimension-alert-design`](designs/2026-12-08-slow-sql-three-dimension-alert-design.md) | 慢 SQL 四维告警（速率分母 = 上次巡检间隔） |
| [`2026-12-07-feishu-inspection-notify-design`](designs/2026-12-07-feishu-inspection-notify-design.md) | 飞书巡检异常通知 |
| [`2026-12-08-feishu-card-design`](designs/2026-12-08-feishu-card-design.md) | 飞书消息卡片化 |
| [`2026-12-08-notify-scene-toggle-design`](designs/2026-12-08-notify-scene-toggle-design.md) | 项目级推送场景开关（0048） |
| [`2026-12-23-v2.1-deployment-management-design`](designs/2026-12-23-v2.1-deployment-management-design.md) | v2.1 部署管理 + CMDB 扩展（待评审未实施） |

