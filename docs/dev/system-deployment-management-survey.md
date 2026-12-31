# 系统部署管理系统竞品调研

- 调研日期：2026-12-22
- 最近修订：2026-12-22，按 [`system-deployment-management-survey-review.md`](system-deployment-management-survey-review.md) 修订。
- 文档定位：选型与架构借鉴调研，不是实施设计规格；后续立项时应另立设计稿。
- 检索来源：GitHub 主题与仓库搜索，关键字覆盖 `cmdb`、`ops-platform`、`deployment-platform`、`itsm`、
  `automation-platform`；商业产品只保留线索，未逐项做功能验证。
- 数据口径：GitHub Star、最近代码推送（`pushed_at`）、归档状态和许可证为 2026-12-22 的 API 快照；
  后续会变化。本文不使用 GitHub 的 `updated_at` 判断活跃度，因为它可能只反映仓库元数据变更。

## 1. 需求拆解

目标系统要覆盖的场景不是单点部署工具，而是：

1. **部署需求与规划**：应用需要上到哪个环境、依赖哪些资源、由谁审批、什么时间窗口执行。
2. **资产与环境登记**：云服务、线下机房、VM、物理机、容器、K8s 集群、网络、数据库、中间件、账号与负责人。
3. **部署安装执行**：初始化装机、应用发布、配置变更、依赖安装、数据库迁移、证书更新、回滚。
4. **执行与变更留痕**：谁在什么时间改了什么环境、使用哪个产物版本、参数是什么、结果与日志如何关联。
5. **日志运维**：部署日志、系统日志、应用日志、审计日志的采集、查询、告警与排障入口。
6. **巡检与监控**：健康检查、容量检查、证书检查、备份检查、版本漂移、异常告警与周期巡检报告。
7. **权限与安全**：项目隔离、最小授权、凭据密文、审批后临时授权、操作审计。

目标架构更接近：

```text
ITSM / 变更流程
        ↓
CMDB / 资产与应用拓扑
        ↓
部署编排 / 自动化执行
        ↓
日志 / 监控 / 巡检
        ↓
报表 / 审计 / 知识沉淀
```

## 2. 总体结论

- **没有发现一个开源项目能完整覆盖“需求 → CMDB → 部署 → 日志 → 巡检 → 审计”全链路**。
- Spug 已经能覆盖“主机 → 批量执行 → 应用发布 → 定时任务 → 监控告警”的中等闭环，但需求规划、跨云资源
  规划、审批审计和部署级审计仍不完整。
- Walle 的“发布单 + 环境 + 回滚”产品形态值得借鉴，但其主仓库最近代码推送早，不宜按活跃项目选型。
- Rundeck 在 Runbook 自助运维、权限和审计方面可借鉴，但其定位偏作业编排，不是完整 CMDB / ITSM。
- 一体化程度最高的参考方向是 **企业级 ITOM / 自动化运维平台 / 云管平台**，典型代表是腾讯蓝鲸、CODO、NeatLogic。
- 若自研，建议把系统定位为 **部署运维控制面**，底层执行尽量复用 Ansible、Terraform/OpenTofu、Helm、
  kubectl、CI/CD 等成熟工具。
- IIMS 已有巡检、时序、告警、CMDB 台账、HTML / Excel 报告、权限与审计基础；后续不应重复建设这些能力，
  应重点补部署需求单、部署编排、产物/环境登记和部署日志闭环。

## 3. 需求环节与候选项目覆盖矩阵

标记口径：

- **●**：有现成能力，可直接使用或轻度适配。
- **◐**：有部分能力，需要扩展或集成。
- **○**：无该能力或不是产品重点。

| 项目 | 需求/规划 | 资产/CMDB | 部署执行 | 日志运维 | 监控巡检 | 审批审计 | 备注 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| [腾讯蓝鲸](https://github.com/TencentBlueKing/blueking-paas) | ● | ● | ● | ● | ● | ● | 模块化企业级体系，部署与维护成本高 |
| [CODO](https://github.com/opendevops-cn/opendevops) | ◐ | ● | ● | ◐ | ◐ | ◐ | 中小型一体化平台参考，需验证维护与许可 |
| [NeatLogic](https://github.com/neatlogic/neatlogic-itom-all) | ● | ● | ● | ◐ | ◐ | ● | 功能描述与目标重合，但社区小 |
| [Spug](https://github.com/openspug/spug) | ○ | ◐ | ● | ◐ | ● | ◐ | 中小团队部署运维一体化，缺需求/审批前段 |
| [Walle](https://github.com/meolu/walle-web) | ◐ | ○ | ● | ◐ | ○ | ◐ | 发布单、环境、回滚形态可借鉴；项目不活跃 |
| [Rundeck](https://github.com/rundeck/rundeck) | ◐ | ◐ | ● | ◐ | ◐ | ● | Runbook、权限、审计模型强 |
| [GLPI](https://github.com/glpi-project/glpi) | ● | ● | ◐ | ○ | ◐ | ● | ITSM / 资产强，部署编排弱 |
| [iTop](https://github.com/Combodo/iTop) | ● | ● | ○ | ○ | ○ | ● | CMDB / ITSM 强，需要外部执行器 |
| [Ansible + AWX](https://github.com/ansible/awx) | ○ | ◐ | ● | ◐ | ◐ | ◐ | 执行层强，需要外接 CMDB 与流程 |
| [Argo CD / Flux](https://github.com/argoproj/argo-cd) | ◐ | ◐ | ● | ◐ | ◐ | ◐ | K8s GitOps 强，业务工单与 CMDB弱 |
| [HertzBeat / Nightingale](https://github.com/apache/hertzbeat) | ○ | ◐ | ○ | ◐ | ● | ◐ | 监控巡检层强，不解决部署流程 |
| [NetBox / Ralph](https://github.com/netbox-community/netbox) | ○ | ● | ○ | ○ | ◐ | ◐ | Source of Truth / 资产台账强 |
| [IIMS 当前基线](agent-notes/capabilities.md) | ◐ | ● | ○ | ◐ | ● | ● | 巡检、告警、报告、权限强；部署执行缺 |

## 4. IIMS 能力基线

本节依据当前仓库事实，重点避免“自研控制面”时重复建设 IIMS 已有能力。实现级入口见
[`docs/dev/agent-notes/capabilities.md`](agent-notes/capabilities.md)。

| 目标能力 | IIMS 当前状态 | 后续策略 |
| --- | --- | --- |
| 巡检执行与报告 | 已有 S3 巡检执行器、定时调度、按日报告、Excel 周报、K8s / 证书 / 数据库 / 主机 / 中间件巡检能力 | **复用**；部署系统只引用巡检结果，不重建巡检引擎 |
| 指标时序与主动告警 | 已有 `metric_timeseries`、告警引擎、规则设置、抑制、分级保留 | **复用**；部署后的健康观测可继续写入现有时序和告警链路 |
| CMDB / 资产台账 | 已有 CMDB 资产管理：纯引用层，弱引用 HTTP、数据库、主机、Flink、RocketMQ、K8s 六类源表，支持业务元数据与列表级关系 | **复用并增量扩展**；新增部署产物、应用版本、部署环境、云账号、执行目标时，必须避免制造第二权威 |
| 通知链路 | 已有飞书、邮件、企业微信、站内系统消息 | **复用**；部署失败、审批待办、回滚提示应接入既有通知策略 |
| 权限与审计 | 已有项目角色、全局职责、MFA、审批框架、审计日志 | **复用**；部署审批可基于现有审批和审计模型扩展，不另起权限体系 |
| 主机采集 | 已有 SSH 与 Agent 两条采集通道 | **复用**；部署 Agent 不应替代采集 Agent，可扩展任务通道但保持命令边界 |
| 部署需求与规划 | 无完整部署需求单、窗口、依赖、产物版本与环境规划模型 | **新增** |
| 部署安装执行 | 无统一装机、应用发布、配置变更、迁移、回滚执行器 | **新增或集成** Ansible / AWX / Semaphore / Helm / kubectl |
| 部署日志与产物留痕 | 有巡检与审计日志，但无部署执行日志、产物 digest、目标漂移和回滚记录闭环 | **新增** |
| 云资源规划 | 无通用云资源规划 / 云账号纳管能力 | **新增或集成** Terraform / OpenTofu / 云厂商 API |
| 通用日志中心 | 有指标、慢 SQL、巡检结果，但不是系统 / 应用日志中心 | **集成** Loki / ELK / OpenSearch，不重复建设日志存储 |

结论：IIMS 适合作为 **巡检、观测、资产元数据、权限审计底座**；部署管理系统应在其上补 **部署控制面**，
而不是从零再造巡检、告警和权限。

## 5. 一体化 / Runbook 平台

| 项目 | Star / 最近代码推送 / 归档 / 许可证 | 可借鉴点 | 主要限制 |
| --- | --- | --- | --- |
| [TencentBlueKing/blueking-paas](https://github.com/TencentBlueKing/blueking-paas) | 约 284 / 2026-12-22 / 否 / MIT 与第三方声明 | 蓝鲸 PaaS 入口，配套 CMDB、SOPS、JOB、ITSM、容器平台等；企业级模块边界最值得研究 | 体系重，部署、运维和二次开发成本高 |
| [opendevops-cn/opendevops](https://github.com/opendevops-cn/opendevops) | 约 4.1k / 2026-04-12 / 否 / GPL-3.0 与 996License 并存 | CODO 模块化微服务思路清晰，包含 CMDB、任务调度、通知、网关、K8s 管理、Agent 管控 | 主仓库最近代码推送是快照前约八个月；GitHub `updated_at` 仍是 2026-12-22，但这不代表代码活跃；另有约 53 个 open issue，需评估维护响应和商用授权 |
| [neatlogic/neatlogic-itom-all](https://github.com/neatlogic/neatlogic-itom-all) | 87 / 2026-12-12 / 否 / AGPL-3.0 | 项目描述包含 ITSM、CMDB、持续集成、知识库、自动化、报表、巡检，与目标需求重合度高 | 社区规模小，成熟度需实测 |
| [openspug/spug](https://github.com/openspug/spug) | 11.1k / 2026-11-07 / 否 / AGPL-3.0 | 无 Agent SSH 直连、主机管理、批量执行、应用发布、定时任务、配置中心、监控告警；中小团队一体化参考 | 缺需求规划、复杂审批、跨云 CMDB 和完整审计；AGPL 商用边界需评估 |
| [meolu/walle-web](https://github.com/meolu/walle-web) | 12.0k / 2022-01-06 / 否 / Apache-2.0 | 国产发布系统代表，“发布单 + 环境 + 回滚”的产品形态值得借鉴 | 主仓库最近代码推送过早，且 open issue 数量多，不宜按活跃项目直接选型 |
| [rundeck/rundeck](https://github.com/rundeck/rundeck) | 6.4k / 2026-12-21 / 否 / Apache-2.0 | Runbook 自助运维、细粒度权限、作业审计和执行策略值得借鉴 | 不是完整 CMDB / ITSM，部署发布仍需与 CI/CD、Ansible 等集成 |
| [glpi-project/glpi](https://github.com/glpi-project/glpi) | 6.8k / 2026-12-22 / 否 / GPL-3.0 | 资产台账、设备生命周期、服务台、变更、许可证管理成熟 | 更偏 ITSM / 资产管理，不是应用部署流水线平台 |
| [Combodo/iTop](https://github.com/Combodo/iTop) | 1.2k / 2026-12-21 / 否 / AGPL-3.0 | 配置项、服务关系、变更流程设计值得借鉴 | 自动化部署能力弱，需要集成外部执行器 |
| [theforeman/foreman](https://github.com/theforeman/foreman) | 3.0k / 2026-12-21 / 否 / GPL-3.0 | 裸机 / VM 装机、主机纳管、配置管理能力强 | 偏基础设施生命周期，应用发布和业务工单能力弱 |
| [uyuni-project/uyuni](https://github.com/uyuni-project/uyuni) | 616 / 2026-12-22 / 否 / GPL-2.0 | 主机纳管、补丁、配置一致性强 | 不适合直接作为部署需求管理系统 |
| [alibaba/SREWorks](https://github.com/alibaba/SREWorks) | 2.0k / 2025-12-13 / 否 / Apache-2.0 | 云原生运维应用化、AIOps 平台架构有参考价值 | 活跃度和生态不如蓝鲸、主流 DevOps 工具 |

> 分类说明：GLPI / iTop 既出现在本节，也出现在 CMDB 节，原因是本节关注“ITSM + 资产 + 流程”的组合能力，
> CMDB 节只关注资产模型。二者定位不同，不合并。

## 6. CMDB / 资产与环境台账

| 项目 | Star / 最近代码推送 / 归档 / 许可证 | 可借鉴点 |
| --- | --- | --- |
| [TencentBlueKing/bk-cmdb](https://github.com/TencentBlueKing/bk-cmdb) | 约 5.8k / 2026-12-10 / 否 / MIT 与第三方声明 | 面向资产和应用的企业级 CMDB，适合研究业务拓扑、主机、应用、模块关系 |
| [veops/cmdb](https://github.com/veops/cmdb) | 2.3k / 2026-12-17 / 否 / AGPL-3.0 | 轻量 CMDB / IT 资源配置管理，最近仍活跃 |
| [allegro/ralph](https://github.com/allegro/ralph) | 2.5k / 2026-12-16 / 否 / Apache-2.0 | 数据中心硬件与后办公资产 / CMDB 管理 |
| [netbox-community/netbox](https://github.com/netbox-community/netbox) | 22.2k / 2026-12-22 / 否 / Apache-2.0 | 网络与基础设施 Source of Truth，适合机房、网络、IPAM、DCIM 场景 |
| [WeBankPartners/we-cmdb](https://github.com/WeBankPartners/we-cmdb) | 893 / 2026-11-27 / 否 / Apache-2.0 | 微众银行开源 CMDB，可研究模型抽象 |

CMDB 设计上不应只做服务器表，至少要考虑：

```text
Application / Service
├─ Environment：prod / staging / test / disaster-recovery
├─ Target：VM、物理机、容器、K8s workload、云资源
├─ Dependency：数据库、缓存、队列、对象存储、域名、证书
├─ Owner / Role：业务负责人、运维负责人、审批人
├─ Version / Artifact：镜像 digest、包版本、Chart 版本、commit
└─ Deployment Record：变更单、执行人、时间、参数、日志、结果
```

IIMS 当前 CMDB 是纯引用层：`cmdb_asset` 只存业务元数据与关系，弱引用 HTTP、数据库、主机、Flink、
RocketMQ、K8s 六类源表；源表仍是唯一权威。后续若扩展部署系统，建议沿用该原则，把部署记录、
产物版本和执行目标作为新增事实表，而不是把所有字段塞进 CMDB。

## 7. 自动化部署 / 配置管理 / 执行引擎

| 项目 | Star / 最近代码推送 / 归档 / 许可证 | 可借鉴点 |
| --- | --- | --- |
| [ansible/ansible](https://github.com/ansible/ansible) | 71.9k / 2026-12-21 / 否 / GPL-3.0 | 云主机、线下 VM、物理机混合环境最通用的自动化配置与部署工具之一 |
| [ansible/awx](https://github.com/ansible/awx) | 15.7k / 2026-12-21 / 否 / Apache-2.0 | Ansible 的 Web UI / REST API / 任务引擎，适合研究执行器抽象和任务调度 |
| [semaphoreui/semaphore](https://github.com/semaphoreui/semaphore) | 14.6k / 2026-12-21 / 否 / MIT | Ansible、Terraform/OpenTofu、PowerShell 等工具的轻量现代 UI |
| [saltstack/salt](https://github.com/saltstack/salt) | 15.8k / 2026-12-21 / 否 / Apache-2.0 | 大规模基础设施配置管理、状态收敛 |
| [opentofu/opentofu](https://github.com/opentofu/opentofu) | 31.3k / 2026-12-21 / 否 / MPL-2.0 | 声明式管理云资源，适合公有云 / 私有云资源规划与变更 |
| [crossplane/crossplane](https://github.com/crossplane/crossplane) | 12.3k / 2026-12-22 / 否 / Apache-2.0 | Kubernetes 风格的云资源控制面，适合云原生基础设施抽象 |
| [hashicorp/packer](https://github.com/hashicorp/packer) | 15.9k / 2026-12-08 / 否 / BSL | 镜像构建和黄金镜像流水线可借鉴；注意 Business Source License 使用边界 |

执行层建议：

- 不要重新实现 SSH 批量执行、云 API 调用、模板渲染、依赖安装。
- 将 CMDB 动态导出为 Ansible Inventory、Terraform 变量、Helm values 或作业参数。
- 每次部署应绑定：变更单 ID、产物版本、目标资源 ID、执行人、开始/结束时间、退出码、关键日志和回滚记录。

## 8. 应用发布 / PaaS / 自托管部署平台

| 项目 | Star / 最近代码推送 / 归档 / 许可证 | 可借鉴点 |
| --- | --- | --- |
| [dromara/Jpom](https://github.com/dromara/Jpom) | 2.0k / 2026-12-22 / 否 / MulanPSL-2.0 | 低侵入在线构建、自动部署、日常运维、项目监控，中文场景友好 |
| [lijiahangmax/orion-ops](https://github.com/lijiahangmax/orion-ops) | 521 / 2025-08-01 / 否 / Apache-2.0 | 机器管理、监控报警、Web 终端、日志、定时任务、应用构建发布、流水线 |
| [huangchengsir/pipewright](https://github.com/huangchengsir/pipewright) | 185 / 2026-12-21 / 否 / MIT | 单 Go 二进制的轻量 CI/CD、部署、运维一体化平台，SSH 免 Agent 部署 |
| [coollabsio/coolify](https://github.com/coollabsio/coolify) | 68.6k / 2026-12-22 / 否 / Apache-2.0 | 开源自托管 PaaS，应用发布、数据库、服务编排体验完整 |
| [dokku/dokku](https://github.com/dokku/dokku) | 32.3k / 2026-12-22 / 否 / MIT | Docker 驱动的轻量 PaaS |
| [oblien/openship](https://github.com/oblien/openship) | 15.6k / 2026-12-22 / 否 / Apache-2.0 | 自托管部署平台，构建、发布、路由体验可参考 |

这类项目更偏“从代码 / 镜像到目标环境”的发布体验，通常缺少完整 CMDB、ITSM 审批、跨云资产规划和巡检体系。

## 9. Kubernetes / 云原生持续部署

| 项目 | Star / 最近代码推送 / 归档 / 许可证 | 可借鉴点 |
| --- | --- | --- |
| [argoproj/argo-cd](https://github.com/argoproj/argo-cd) | 24.9k / 2026-12-22 / 否 / Apache-2.0 | Kubernetes 声明式 GitOps 持续部署；期望状态、实际状态、漂移管理和回滚模型是重点参考 |
| [fluxcd/flux2](https://github.com/fluxcd/flux2) | 8.8k / 2026-12-21 / 否 / Apache-2.0 | GitOps 持续交付方案 |
| [rancher/rancher](https://github.com/rancher/rancher) | 26.5k / 2026-12-22 / 否 / Apache-2.0 | 多集群 Kubernetes 管理 |
| [portainer/portainer](https://github.com/portainer/portainer) | 39.1k / 2026-12-18 / 否 / Zlib | Docker / Kubernetes 可视化管理 |

K8s 场景的部署登记建议以 Git commit、镜像 digest、Chart / Manifest 版本、目标集群、namespace、实际同步状态和回滚点为核心字段。

## 10. 监控 / 巡检 / 日志

| 项目 | Star / 最近代码推送 / 归档 / 许可证 | 可借鉴点 |
| --- | --- | --- |
| [apache/hertzbeat](https://github.com/apache/hertzbeat) | 7.5k / 2026-12-22 / 否 / Apache-2.0 | 实时监控告警、多协议监控、自定义监控，中文生态友好 |
| [ccfos/nightingale](https://github.com/ccfos/nightingale) | 13.6k / 2026-12-21 / 否 / Apache-2.0 | 夜莺监控，自托管指标、日志、数据库告警，内置 AI Agent 与 MCP Server |
| [prometheus/prometheus](https://github.com/prometheus/prometheus) | 68.5k / 2026-12-22 / 否 / Apache-2.0 | 指标采集与告警的事实标准 |
| [grafana/grafana](https://github.com/grafana/grafana) | 78.7k / 2026-12-22 / 否 / AGPL-3.0 | 指标、日志、链路的统一可视化 |
| [SigNoz/signoz](https://github.com/SigNoz/signoz) | 32.9k / 2026-12-22 / 否 / MIT + 企业版目录 | OpenTelemetry 原生可观测性平台，日志、指标、Trace 一体；需区分社区与企业目录许可 |
| [louislam/uptime-kuma](https://github.com/louislam/uptime-kuma) | 95.8k / 2026-12-22 / 否 / MIT | 轻量站点 / 接口可用性监控 |
| [grafana/loki](https://github.com/grafana/loki) | 29.7k / 2026-12-22 / 否 / AGPL-3.0 | 与 Prometheus 标签模型接近的轻量日志系统 |
| [elastic/logstash](https://github.com/elastic/logstash) | 15.0k / 2026-12-22 / 否 / Elastic License / Apache-2.0 组合 | 日志采集、解析与转发；商用需核对 Elastic 许可 |
| [opensearch-project/OpenSearch](https://github.com/opensearch-project/OpenSearch) | 14.2k / 2026-12-21 / 否 / Apache-2.0 | 分布式搜索 / 日志分析，可作为 ELK 替代 |

“巡检”建议拆成两类：

1. **实时监控**：服务可用性、资源容量、证书、备份、版本漂移、应用健康。
2. **周期巡检报告**：定时拉取 CMDB、版本、证书、备份、磁盘、日志关键字、应用健康，生成 HTML / Excel / 工单。

IIMS 已经具备第二类的核心引擎：巡检执行、HTML / Excel 报告、时序存储、主动告警和多通道通知。部署系统的
巡检结果应回流 IIMS，不应另建一套巡检报告体系。

## 11. 商业产品方向

> 本节只作为竞品线索，内容以厂商公开产品页为准；功能口径属厂商自述，未在本调研中逐项实测。

| 方向 | 代表产品 / 官方入口 | 参考点 |
| --- | --- | --- |
| ITSM / ITOM / CMP | [ServiceNow ITSM](https://www.servicenow.com/products/it-service-management.html) | 需求单、变更单、CMDB、自动发现、部署集成、运维流程 |
| 企业 ITSM / ITOM | [BMC Helix ITSM](https://www.bmc.com/it-solutions/bmc-helix-itsm.html) | 企业级 CMDB、变更、发现、自动化 |
| 自动化与主机生命周期 | [Red Hat Ansible Automation Platform](https://www.redhat.com/en/technologies/management/ansible)、[Red Hat Satellite](https://www.redhat.com/en/technologies/management/satellite) | 自动化执行、主机纳管、配置一致性 |
| 私有云 / 基础设施 | [VMware Aria Automation](https://www.vmware.com/products/aria-automation)、[VMware Aria Operations](https://www.vmware.com/products/aria-operations) | vSphere、私有云、容器和基础设施生命周期 |
| ITSM / 监控组合 | [ServiceDesk Plus](https://www.manageengine.com/products/service-desk/)、[OpManager](https://www.manageengine.com/network-monitoring/)、[Applications Manager](https://www.manageengine.com/products/applications_manager/) | ITSM、网络监控、应用运维组合 |
| 国内运维平台 | [腾讯蓝鲸](https://bk.tencent.com/)、[优维 EasyOps](https://www.easyops.cn/) | CMDB、作业平台、自动化运维、流程编排 |

## 12. 选型建议

### 12.1 路线适用条件

| 路线 | 适用条件 | 优点 | 代价 |
| --- | --- | --- | --- |
| 直接采用 / 深度借鉴蓝鲸 | 中大型组织；需要企业级 CMDB、作业编排、ITSM、多团队权限；有专人运维平台；国产化或国内生态要求高 | 模块完整，架构成熟，国内资料多 | 部署复杂、学习成本高、定制边界需确认 |
| 研究 CODO / Spug / Walle 轻量路线 | 中小团队；希望快速覆盖主机纳管、发布、任务和基础监控；可接受自建审批与 CMDB 补齐 | 上手快，中文场景友好 | 需要自己补需求审批、跨云资产和审计闭环；部分项目活跃度需持续评估 |
| 自研控制面 + 成熟执行器 | 已有 IIMS / CMDB / 权限审计底座；部署流程需强绑定业务资产、审批、巡检和报告；后续要接入多云与线下机房 | 能贴合现有资产模型，避免重复建巡检与权限；可逐步演进 | 需要维护执行器适配层、日志结构和状态机 |
| K8s 原生路线 | 应用主要部署在 Kubernetes；团队接受 GitOps；配置即代码成熟度高 | 发布状态、回滚、漂移检测清晰 | 对非 K8s 资产、传统 VM 和业务审批覆盖弱 |
| 商业平台 | 预算充足；需要厂商 SLA、合规证明、企业集成和售后 | 功能完整、实施支持强 | 成本高，私有化和定制灵活性需谈判 |

### 12.2 完整参考架构

如果选择完整平台参考，优先研究 **腾讯蓝鲸**：

- [BK-CMDB](https://github.com/TencentBlueKing/bk-cmdb)：资产与应用拓扑。
- [BK-SOPS](https://github.com/TencentBlueKing/bk-sops)：流程编排。
- [BK-JOB](https://github.com/TencentBlueKing/bk-job)：脚本与作业执行。
- [BK-ITSM](https://github.com/TencentBlueKing/bk-itsm)：需求、审批、变更。
- [BK-Monitor](https://github.com/TencentBlueKing/bk-monitor)：指标、日志、告警。
- [BlueKing PaaS](https://github.com/TencentBlueKing/blueking-paas)：应用托管和交付入口。

### 12.3 轻量一体化参考

如果希望轻量一些，优先研究 **CODO**，重点看：

- CMDB 模块。
- 任务编排 / flow。
- 通知中心。
- API 网关。
- Agent 管控。
- K8s 管理。

同时验证其 issue 响应质量、最近代码提交节奏和许可证授权口径。CODO 根目录同时存在 GPL-3.0 与
Anti-996 License 文件，二者条款并非简单等价，商用前必须向作者确认授权关系。

### 12.4 可组合开源方案

```text
自研部署运维控制面
├─ ITSM / 变更审批：复用 IIMS 审批/审计，或借鉴 GLPI、iTop、蓝鲸 ITSM
├─ CMDB：复用 IIMS 纯引用层，或借鉴 BK-CMDB、veops/cmdb、NetBox、Ralph
├─ 基础设施资源：Terraform / OpenTofu / Packer
├─ 主机执行：Ansible + AWX / Semaphore
├─ K8s 发布：Helm + Argo CD / Flux
├─ 日志：Loki / ELK / OpenSearch
├─ 监控告警：Prometheus / Nightingale / HertzBeat
├─ 周期巡检：复用 IIMS 定时巡检、报告、告警和通知
└─ 审计与报表：复用 IIMS 审计，补充部署事件与执行日志
```

### 12.5 最小闭环

第一版不建议追求全量能力，可先做：

1. 应用 / 服务 / 环境 / 目标资源台账。
2. 部署需求单与审批状态。
3. 部署模板、产物版本、参数、目标清单。
4. 执行器适配：脚本、Ansible、Helm / kubectl。
5. 执行日志、退出码、回滚点。
6. 部署后健康检查与巡检结果登记。
7. 变更记录与审计报表。

## 13. 验证清单与后续动作

1. 明确首期边界：先管理应用部署，还是先管理基础设施装机。
2. 盘点目标环境：公有云、私有云、线下机房 VM、物理机、K8s、数据库、中间件。
3. 盘点现有工具：IIMS、CI/CD、Git、工单、监控、日志、堡垒机、备份系统。
4. 确定 CMDB 核心模型和唯一权威字段。
5. 选定执行器：Ansible / AWX / Semaphore / Argo CD / 自研任务编排的组合。
6. 做最小部署验证和能力矩阵实测，建议至少覆盖：
   - 蓝鲸：CMDB、SOPS、JOB、ITSM 串联。
   - CODO：CMDB、任务编排、通知、网关、K8s 管理。
   - NeatLogic：ITSM、CMDB、自动化、巡检、报表。
   - Spug：主机纳管、批量执行、应用发布、定时任务。
   - Walle：发布单、环境隔离、回滚模型；只做形态参考，重点确认项目活跃风险。
   - Rundeck：Runbook、权限、审计模型。
7. 对短名单输出 PoC 结论：部署成本、权限模型、凭据管理、日志留痕、回滚、审计、与 IIMS 集成难度。

## 14. 修订响应记录

| Review 项 | 处理结果 |
| --- | --- |
| P0-1 CODO 活跃度 | 已删除“最近更新不如头部项目活跃”的宽泛描述，改为同时记录 `updated_at`、`pushed_at`、open issue 数，并说明 `updated_at` 不等于代码活跃度 |
| P0-2 遗漏项目 | 已补 Spug、Walle、Rundeck，并修订总体结论 |
| P0-3 IIMS 脱节 | 新增“§4 IIMS 能力基线”，逐项标注复用 / 增量 / 新增 / 集成 |
| P1-4 需求映射 | 新增“§3 需求环节与候选项目覆盖矩阵” |
| P1-5 数据口径 | 所有开源项目表统一展示 Star、最近代码推送、归档状态、许可证 |
| P1-6 CODO 许可证 | 改为 GPL-3.0 与 996License 并存，明确商用前需确认授权口径 |
| P1-7 商业来源 | 章节改名为“商业产品方向”，补充官方入口，并标注厂商自述未实测 |
| P2-8 条目重复 | 在 §5 增加分类说明：一体化能力与纯 CMDB 模型分别评估 |
| P2-9 选择条件 | 新增路线适用条件表 |
| P2-10 验证清单 | 补 Spug、Walle、Rundeck |
| P2-11 链接 | 补 Loki、Logstash、OpenSearch、BK-CMDB、BK-SOPS、BK-JOB、BK-ITSM、BK-Monitor 等直链 |
