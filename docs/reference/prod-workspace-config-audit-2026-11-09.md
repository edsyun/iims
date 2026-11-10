# prod 工作空间项目配置检查报告

- **检查时间**：2026-11-09 23:45–23:55（GMT+8）
- **检查对象**：KubeSphere `http://10.178.8.113:30880` 中已发布的 **prod 工作空间**及其下全部项目
- **环境**：KubeSphere v3.3.2 / Kubernetes v1.25.16；集群 10 节点（2 控制面 + 8 worker），worker 合计可分配 **371.3 Gi 内存 / 60.8 核 CPU**
- **工作空间描述**：「中免海南三亚线下生产环境」，管理员 `admin`，创建于 2026-10-01
- **方式**：只读调用 KubeSphere / Kubernetes REST API（工作空间、命名空间、工作负载、Pod、Service、PVC/PV、配额、成员、事件、节点），**未对生产环境做任何变更**；登录凭据取自仓库 `.env`，**不写入本文档**
- **关联资料**：[生产环境部署清单](../reference/production-inventory.md)（节点角色与资产口径）

---

## 1. 结论摘要

**结论：配置「不完全合理」，不建议直接判定为生产就绪。** 结构划分（工作空间 → 5 个项目 → 中间件与业务分离）是清晰的，但存在 **3 项需立即处理的严重问题**、**6 项高风险配置缺陷**和 **6 项规范/安全问题**。

| 级别 | 数量 | 关键内容 |
| --- | --- | --- |
| P0 立即处理 | 3 | Redis 单节点持续崩溃；`dfr` 生产应用全部缩容为 0；两套应用共用生产数据库（**第 2、3 条已于 11-10 校准，见 §1 校准块**） |
| P1 高风险 | 6 | 全项目零配额、内存 limits 超配 110%、requests/limits 失衡、硬编码节点绑定、探针缺失、无 HPA/PDB/网关 |
| P2 规范/安全 | 6 | 明文口令进 ConfigMap、NodePort 暴露过大、网络隔离未做、RBAC 全 admin、元数据/标签混乱、静态本地 PV 单点 |

当前 prod 工作空间共 **5 个项目 / 92 个运行 Pod**；最近一次统计累计容器重启 **1463 次**，其中 1421 次来自同一个 Redis Pod。

> **2026-11-10 结论校准（业务方已确认）**：`dfr-yc` 是**压测环境**，且**项目生产尚未启用**。据此，本报告的问题定性作如下调整（原始判断保留，便于追溯）：
>
> | 原定性 | 校准后 |
> | --- | --- |
> | §3.2 `dfr` 18 个服务全部为 0 →「生产当前完全不可用」 | **撤销**。这是未启用的预期状态，不是事故；仅保留「悬空 NodePort 需标注/清理」与「启用前须与压测隔离」两条 |
> | §3.3 两套共用生产库 →「若 `dfr-yc` 是压测环境则…」 | **确认为明确的隔离缺口**。压测自 10-13 起已持续近一个月直写生产 MySQL / Doris / 日志，风险等级由「待确认」上调为最高 |
> | §3.1 Redis 崩溃、§4 资源超配、§5/P1/P2 各项 | 由「生产运行缺陷」统一改称「**上线前阻断项**」；当前无线上流量，可自由重启、重建 PV、做故障演练，是修复成本最低的窗口 |
>
> 重排后的 Go / No-Go 判定见 [prod 上线前阻断项清单](./prod-go-live-checklist-2026-11-10.md)。

---

## 2. 项目全景

| 项目 | 创建日期 | 内容 | 工作负载 | 运行 Pod | 对外暴露（NodePort） | 配额 | 成员 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `nacos` | 2026-10-01 | Nacos 3 副本 | 1 StatefulSet | 3 | `nacos-cs` 6 个端口（含控制台 30080） | 无 | 仅 admin |
| `rocketmq` | 2026-10-01 | NameServer/Broker/Proxy/Dashboard | 2 Deploy + 3 StatefulSet | 12 | 3 个 Service / 4 个端口（含 Dashboard 31028） | 无 | 仅 admin |
| `redis` | 2026-10-01 | Redis + Sentinel 3 副本 | 1 StatefulSet | 3（1 个数据节点不可用） | 仅 ClusterIP | 无 | 仅 admin |
| `dfr` | 2026-10-09 | DFR 业务 18 个服务（`-sanya` 镜像） | 18 Deployment | **0** | 2 个 Service（18000 / 19000） | 无 | 仅 admin |
| `dfr-yc` | 2026-10-13 | DFR 业务 18 个服务（`-pt` / `-yc` 镜像） | 18 Deployment | **74** | 2 个 Service（18001 / 19001） | 无 | 仅 admin |

> 5 个项目均无别名/描述，`resourcequotas`、`limitranges`、HPA、PDB、Ingress、项目网关全部为 0。

---

## 3. P0 — 立即处理

### 3.1 Redis `redis-node-0` 持续 CrashLoopBackOff（生产中间件降级）

- **证据**：`redis/redis-node-0` 的 `redis` 容器 `state=CrashLoopBackOff`、`restartCount=1421`、`lastState.terminated.exitCode=1`；`BackOff` 事件累计 **36862 次**，首次 2026-11-04 14:37 UTC、末次 2026-11-09 15:46 UTC（仍在持续）。
- **根因（日志已定位）**：
  ```
  *** FATAL CONFIG FILE ERROR (Redis 8.2.1) ***
  Reading the configuration file, at line 1
  >>> 'dir /data'
  Permission denied
  ```
  即 dfr-08 上本地 PV 目录 `/home/cdf-sa/redis/local-pv` 的属主/权限与容器内 `runAsUser=1001` 不匹配。
- **影响**：3 节点 Redis+Sentinel 只剩 2 个数据节点；`redis-node-2` 另有 775 次 readiness 超时；`dfr` 与 `dfr-yc` 的 `redis_addr` 都指向该集群（前者 `redis.redis.svc:26379`，后者 `redis-headless.redis.svc:26379`）。
- **建议**：修正该目录为 `1001:1001`（或确认 `fsGroup=1001` / `fsGroupChangePolicy=Always` 生效），再重建 Pod；同时排查为何 PV 权限被改（是否有人手工操作或重建过目录）。

### 3.2 `dfr` 项目 18 个 Deployment 副本全部为 0

- **证据**：`dfr` 下 18 个 Deployment `replicas=0`、`readyReplicas` 为空、Pod 数 0；`adm-svc`(18000)、`gateway-svc`(19000) 两个 NodePort 无后端。Deployment 的 `Available` 条件最近更新在 2026-10-23 前后，即**已停机约 2~3 周**。
- **身份线索**：`dfr` 的镜像为 `cdf-tcc/dfr-*:1.5.1-sanya`，标签 `app.kubernetes.io/instance=dfr-api-prod`，配置 `nacos_config_namespace=ns-dfrhn-prod`、`profiles=prod`；与工作空间描述「中免海南三亚线下生产环境」吻合度最高。
- **影响**：若 `dfr` 才是对外生产，则**生产当前完全不可用**，所有流量实际落在 `dfr-yc`；若已切流/下线，则 18 个空 Deployment + 2 个悬空 Service 属于应清理的残留，且容易误操作。
- **建议**：先由业务确认状态（见 §6），再决定恢复副本或删除/归档并标注「已下线」。
- **【2026-11-10 校准】** 业务方确认 `dfr-yc` 为压测环境、**生产尚未启用**：`replicas=0` 是预期的未上线状态，上述「生产不可用」推定**不成立**。此条从 P0 降为「上线前准备项」——`dfr` 应作为正式生产骨架**保留并标注**，只需处理两个悬空 NodePort，并在启用前完成与压测环境的数据源隔离（见 §3.3）。

### 3.3 两套应用共用同一组生产数据库 / Doris / 日志地址

- **证据**：`dfr` 与 `dfr-yc` 的 `dfr-config` 中以下三项**完全相同**，且 `profiles` 均为 `prod`：
  - `db_addr = 10.178.8.128:6450, 10.178.8.129:6450, 10.178.8.130:6450`（MySQL 集群，见部署清单 db1-3）
  - `doris_addr = 10.178.8.134:30030, 10.178.8.135:30030, 10.178.8.136:30030`（Doris FE）
  - `log_url = http://log-svc.dfrhn-prod.svc.cluster.local:8080/log/send`
- **差异**：`dfr-yc` 镜像为 `dfr/*:1.5.0-pt`（`adm` 为 `:1.5.0-yc-offline`），副本数明显偏高（gateway 20、member/marketing/product/pos 各 10），Nacos 命名空间为 `ns-dfryc-prod`、用户名 `nacos`（`dfr` 为 `dfrhn-prod`）。这些特征**疑似压测/非主线环境**。
- **风险**：若 `dfr-yc` 是压测或验证环境，其流量会**直接写入生产 MySQL / Doris / 日志**，Nacos 配置隔离并不能隔离数据面。
- **建议**：确认 `dfr-yc` 定位；如非生产，应迁出 prod 工作空间并改指独立的库/日志，或在网络策略层禁止其访问生产库网段。
- **【2026-11-10 校准 — 本条升为全报告最高优先级】** 业务方已确认 `dfr-yc` 是压测环境、生产未启用，上述「若…则…」条件**成立**。具体含义：
  1. 压测自 10-13 创建、10-29～11-01 批量扩容后已持续近一个月，**生产 MySQL `10.178.8.128–130`、Doris `.134–136`、日志服务里已存在压测数据**；`dfr-yc` 独有的 `ENCRYPT_KEY`（5 个服务引用）若用于字段加密，这些数据在正式生产侧可能不可读。
  2. 隔离缺口不止数据面：两套共用同一 Nacos 实例与外置 MySQL、同一 Redis Sentinel、同一 RocketMQ（无 ACL / Topic 未见隔离）；`dfr-yc/dfr-oss` 还写生产图片目录 `/mnt/pos-update/static/images/dfr-prod/`。
  3. **上线前必须做三件事**：盘点并清理/隔离压测数据、把压测数据源改指独立实例、在生产库网段加 NetworkPolicy 白名单禁止压测项目访问。`dfr` 一旦启用就会与压测同时写库，届时再改成本和风险都高得多。

---

## 4. P1 — 高风险配置缺陷

### 4.1 全项目零资源配额与默认限制

5 个项目的 `ResourceQuota` / `LimitRange` 均为空，工作空间也未设配额。后果：任何一次误扩副本或填错 limits 都可以直接吃满整个集群，且新容器不写 resources 时没有任何兜底值。**建议**：按项目设 `requests.cpu / requests.memory / limits.cpu / limits.memory / pods / requests.storage` 配额，并配 LimitRange 给默认 request/limit；`dfr-yc`（74 Pod）优先。

### 4.2 内存 limits 全集群超配，中间件节点最严重

| 范围 | requests 合计 | limits 合计 | 占 worker 可分配内存 |
| --- | --- | --- | --- |
| prod 工作空间在跑 Pod | 173.9 Gi | **407.3 Gi** | **110%** |
| `dfr-yc` | 147.0 Gi | 260.7 Gi | 70% |
| `rocketmq` | 17.5 Gi | 128.0 Gi | 34% |

按节点看（limits / 可分配内存）：

| 节点 | 用途 | Pod 数 | mem requests | mem limits | 超配比 |
| --- | --- | --- | --- | --- | --- |
| dfr-03 ~ dfr-07 | 64G 业务节点 | 13–16 | 27–31 Gi（47–54%） | 47–56 Gi（83–97%） | 接近满载 |
| dfr-08 | 32G 中间件 | 6 | 10.1 Gi | 46.2 Gi | **163%** |
| dfr-09 | 32G 中间件 | 6 | 9.1 Gi | 50.2 Gi | **177%** |
| dfr-10 | 32G 中间件 | 7 | 9.6 Gi | 52.2 Gi | **184%** |

主要来源是 6 个 Broker 容器各 `limits.memory=16Gi`，而 `requests.memory` 仅 `2Gi`：调度按 2Gi 放行，实际峰值按 16Gi 抢占，3 台 32G 节点必然内存承压并触发 OOM/驱逐。**建议**：把 Broker limits 收敛到与实际用量相符（如 6–8Gi），或把 Broker 迁到 64G 节点；同时复核 `dfr-yc` 5 台业务节点 83–97% 的 limits 占用。

### 4.3 requests / limits 比例失衡，调度依据失真

- `rocketmq-broker-master`：`requests 200m / 2Gi` vs `limits 4C / 16Gi`（CPU 20 倍、内存 8 倍）；`broker-replica-id1` 为 `50m/2Gi` vs `4C/16Gi`。
- `nacos`：只设 `limits.memory=4Gi`，**无 CPU limit**；`dfr-yc` 的 gateway / member / marketing / product / security 等多个容器**只写内存 requests/limits，不写 CPU**。
- `dfr-yc` 的 `dfr-lowcode`、`dfr-pos` 在 Deployment 里完全不写 requests，由 API Server 默认补成与 limits 相同（如 pos 变成 `4500Mi` requests），属于「隐式行为」，容易造成容量统计与预期不符。
- 结果：92 个 Pod 的 QoS **全部为 Burstable**，没有 Guaranteed，也没有显式 BestEffort。

### 4.4 调度约束绑死单节点，无高可用保护

- `dfr` 与 `dfr-yc` 合计 **30+ 个 Deployment 用 `nodeSelector.kubernetes.io/hostname` 写死具体节点**（如 `dfr-07`、`dfr-06`、`dfr-04`），节点故障即服务不可恢复，且扩容副本也全挤在同一台。
- 全部 5 个项目：**`topologySpreadConstraints=0`、PodDisruptionBudget=0、HPA=0**；只有 RocketMQ / Redis 设置了 **软性** `podAntiAffinity`（preferred，weight 1–5），Nacos 和所有 DFR 应用都没有。
- `dfr-yc` 的 74 个 Pod 分布：dfr-04/05 各 16、dfr-03/06 各 14、dfr-07 13、dfr-08 1（业务 Pod 混进了 32G 的中间件节点）。

### 4.5 健康探针不完整 + 持续告警

| 位置 | 问题 |
| --- | --- |
| RocketMQ 全部 5 个工作负载 | 只有 readiness，**无 livenessProbe**（进程假死不会自愈） |
| `dfr` / `dfr-yc` 的 `dfr-log`、`dfr-oss` | 三种探针**全无** |
| 事件（近 10 天持续） | nacos-1/2 readiness 超时 22/11 次；broker-master-2 `10911` 连接超时 20 次；rocketmq-proxy `8080` 超时 17 次；`dfr-marketing` `/status` 超时 11 次 |
| 重启 | `dfr-yc` 24 个 Pod 有重启、合计 39 次（gateway 20 个副本几乎都重启过 1–2 次） |

### 4.6 无弹性与统一入口

5 个项目 **HPA=0、Ingress=0、IngressClass=0、项目网关均未启用**，全部靠固定副本 + **8 个 NodePort Service / 14 个 NodePort**（nacos 6、rocketmq 4、dfr 2、dfr-yc 2）。生产流量无法通过网关做灰度、TLS、限流，扩缩容和节点维护全靠人工。

---

## 5. P2 — 规范与安全问题

1. **明文口令进 ConfigMap**：`nacos/nacos-cm` 含 `mysql.password`（16 位明文）、`rocketmq/rocketmq-dashboard-cm` 的 `users.properties` 含控制台账号口令（30 字节）。对照 `dfr` / `dfr-yc` 已把 `DB_PASSWORD / REDIS_PASSWORD / NACOS_CONFIG_PASSWORD` 放进 Secret，说明做法不统一。**建议迁到 Secret 并轮换**。
2. **NodePort 暴露面过大**：Nacos 控制台 `30080`、RocketMQ Dashboard `31028`、NameServer `31871`、Proxy `30945/31337` 等管理/中间件端口直接监听所有节点，无 TLS、无统一鉴权；建议改 ClusterIP，只保留网关入口。
3. **网络隔离基本未启用**：prod 工作空间 `spec` 只有 `manager=admin`，未开 `networkIsolation`；仅 `redis` 有 1 条 NetworkPolicy，且 ingress **没有 `from` 限制**、egress 为 `{}`（全放行），等同只做端口白名单；其余 4 个项目 0 条策略。
4. **RBAC 全是 admin**：5 个项目成员/rolebinding 都是 `admin-admin`，除 `redis` 外所有工作负载使用 `default` ServiceAccount。没有按角色分配 viewer/operator，缺乏最小权限与操作分账。
5. **元数据与标签混乱**：项目均无别名/描述；`dfr` 与 `dfr-yc` 承载同名 18 个服务，但镜像仓库路径不同（`cdf-tcc/dfr-*` vs `dfr/*`）、版本标签不同（`1.5.1-sanya` / `1.5.2-sanya` vs `1.5.0-pt`）；两套里 `dfr-oss` 都标 `app.kubernetes.io/instance=dfr-api-test`、`dfr-adm` 标 `dfr-adm`，**prod 工作空间里出现 test 标签**；`app_version` 都写 `1.5.0` 与实际镜像不符。
6. **静态本地 PV 造成单点**：11 个 PV 中 9 个是 `local` 静态卷，`nodeAffinity` 绑死 dfr-08/09/10、`reclaimPolicy=Retain`；Redis/RocketMQ 的 9 个 PVC 全部 Bound 到这 3 台，节点故障后 Pod 无法漂移、需人工恢复数据。仅有 `local` 一个通用 StorageClass，无动态供给。

**配置口径不一致（一并记录）**：`dfr.redis_addr` 用 `redis.redis.svc:26379`，`dfr-yc` 用 `redis-headless.redis.svc:26379`；`nacos_config_username` 分别为 `dfrhn-prod` 与 `nacos`；`dfr-yc` 的 `dfr-secret` 比 `dfr` 多一个 `ENCRYPT_KEY`。

---

## 6. 配置中合理的部分（保留，不必改）

- 集群 10 节点全部 `Ready`；2 台控制面带 `NoSchedule` 污点，不承载业务；8 台 worker 按 `appType=A/B/C` 分组，中间件通过 `dfr.io/role=middleware` 落在 dfr-08/09/10（32G），与《生产环境部署清单》规划一致。
- Nacos / RocketMQ / Redis 均为 3 副本，RocketMQ 与 Redis 配置了软反亲和；RocketMQ 6×20Gi、Redis 3×8Gi PVC 全部 Bound。
- 镜像全部使用私有仓库 `docker.tcc-cloud.com` 的**明确版本标签**，无 `latest`；DFR 应用容器普遍配置 `runAsNonRoot / runAsUser=1000 / readOnlyRootFilesystem`，Redis 还 `drop ALL` capabilities + `seccompProfile=RuntimeDefault`。
- 所有 Deployment 使用 `RollingUpdate 25% / 25%`、`revisionHistoryLimit=10`、`terminationGracePeriodSeconds=30`，滚动发布参数合理。
- 命名空间标签（`kubesphere.io/workspace=prod`）与 `ownerReferences` 规范，5 个项目归属正确，没有项目错挂到 `system-workspace`。

---

## 7. 整改建议（按优先级）

**当天**
1. 修 dfr-08 上 Redis 本地 PV 目录权限（UID/GID 1001），恢复 `redis-node-0`，确认 Sentinel 主节点健康。
2. ~~确认 `dfr` 全部缩容为 0 是否有意，以及 `dfr-yc` 是否应访问生产 MySQL/Doris；必要时切流或隔离。~~ **【11-10 已确认，改为以下动作】** 立即盘点生产 MySQL / Doris / 日志中的压测数据，把 `dfr-yc` 的数据源、中间件、静态目录改指独立实例，并在生产库网段加 NetworkPolicy 白名单；`dfr` 保留为待启用生产骨架并加注记。

**一周内**
3. 为 5 个项目配置 ResourceQuota + LimitRange（先 `dfr-yc`、`rocketmq`）。
4. 下调 RocketMQ Broker 内存 limits 并复核 32G 中间件节点容量；给所有容器补齐 CPU/内存 requests。
5. 补齐 liveness/readiness（RocketMQ 5 个、`dfr-log`/`dfr-oss` 4 个）；排查 Nacos/Proxy/Marketing 的 readiness 超时根因。
6. 把 `nacos-cm.mysql.password`、`rocketmq-dashboard-cm.users.properties` 迁入 Secret 并轮换口令。

**一个月内**
7. 去掉 `kubernetes.io/hostname` 硬绑定，改用反亲和 / topologySpreadConstraints；为关键服务补 PDB 与 HPA。
8. 启用项目网关或 Ingress，逐步把 8 个 NodePort Service 收敛为 ClusterIP + 统一入口（含 TLS/鉴权）。
9. 开启工作空间网络隔离，按项目补 NetworkPolicy（含 `from` 白名单）。
10. 按角色配置项目成员与专用 ServiceAccount，避免全量 admin / default SA。
11. 补项目别名与描述，统一镜像仓库路径、版本标签、`app.kubernetes.io/instance` 环境标签与 `app_version`；清理 test 标签。
12. 评估引入动态 StorageClass / 分布式存储，降低本地 PV 单点风险。

---

## 8. 待业务确认

> **【2026-11-10 闭环】** 第 1–3 条已由业务方确认：`dfr-yc` 是压测环境、`dfr` 是尚未启用的正式生产、`replicas=0` 属预期状态。第 3 条的答案不是「允许」，而是「**此前未做隔离，需整改**」。第 4 条因此升格为待决策项。

| # | 问题 | 状态 |
| --- | --- | --- |
| 1 | `dfr` 18 个服务全部 `replicas=0` 是有意停机/切流，还是误操作？若已下线，是否清理？ | ✅ 已确认：生产未启用，保留作骨架 |
| 2 | `dfr-yc` 的定位是什么（压测 / 灰度 / 另一门店生产）？镜像后缀 `-pt`、`-yc` 的含义？ | ✅ 已确认：压测环境；`-pt` / `-yc` 后缀待补命名说明 |
| 3 | 为何两套应用共用生产 MySQL / Doris / 日志地址？压测流量是否允许写生产库？ | ✅ 已确认为隔离缺口，转整改项（见 §3.3 校准） |
| 4 | prod 工作空间是否应只承载生产项目？非生产项目是否需要独立工作空间或集群？ | ⬆️ **待决策，升为最高**：建议新建 `perf` 工作空间 |
| 5 | RocketMQ Broker `limits.memory=16Gi` 的依据？32G 节点是否接受当前超配？ | 待确认（上线前阻断） |
| 6 | Redis / RocketMQ 本地 PV 的单点风险是否接受，是否有备份与恢复演练？ | 待确认（上线前阻断） |
| 7 | **【新增】** 生产库中已有的压测数据如何处置：清库、按标记隔离，还是整库重建？ | **待确认，上线前必须回答** |
| 8 | **【新增】** `dfr-yc` 独有的 `ENCRYPT_KEY` 用途？压测写入的加密字段是否会影响生产读取？ | **待确认，上线前必须回答** |
| 9 | **【新增】** 正式启用的计划时间？压测是否在生产启用后继续运行、如何错峰与限容？ | 待确认，决定整改排期 |

---

## 附录：检查口径与数据来源

| 维度 | 数据来源 |
| --- | --- |
| 工作空间 / 项目 | `tenant.kubesphere.io/v1alpha1`、`v1alpha2` workspaces、`resources.kubesphere.io/v1alpha3/namespaces` |
| 配额 / 默认限制 | Kubernetes `api/v1/namespaces/{ns}/resourcequotas`、`/limitranges` |
| 成员 / 权限 | `iam.kubesphere.io/v1alpha2/namespaces/{ns}/members`、`rolebindings`、`serviceaccounts` |
| 工作负载 / Pod | `deployments` / `statefulsets` / `pods`（含 spec.resources、probes、affinity、nodeSelector、containerStatuses） |
| 网络 / 存储 | `services` / `ingresses` / `networkpolicies` / `persistentvolumeclaims` / `persistentvolumes` / `storageclasses` / `nodes` |
| 运行状态 | `events`、Pod 日志（仅用于定位 Redis 崩溃原因）、PodDisruptionBudget / IngressClass / gateway 接口 |
| 配置内容 | ConfigMap / Secret **仅读取键名与非敏感键值**，口令值不落盘、不写入报告 |

> 本报告为**只读检查快照**，反映 2026-11-09 23:45–23:55 的状态；事件计数为 Kubernetes 事件聚合值，会随时间变化。报告不含任何登录凭据。
