# prod 工作空间全面检查报告（上线前 / 排除压测项目 dfr-yc）

- **检查时间**：2026-11-10 12:20–12:35（GMT+8）
- **检查入口**：KubeSphere 控制台 `http://10.178.8.113:30880`，登录凭据取自仓库 `.env`，**不写入本文档**
- **检查对象**：`prod` 工作空间下 **4 个项目**：`nacos` / `redis` / `rocketmq` / `dfr`
- **范围排除**：`dfr-yc` 为压测环境，按本次要求**不做内部检查**，上线前将停用；本文只登记其仍在运行这一事实，并把「停用 + 数据隔离」列为上线前置条件
- **方式**：只读调用 KubeSphere / Kubernetes REST API（工作空间、命名空间、工作负载、Pod/事件、Service、ConfigMap/Secret、PVC/PV、NetworkPolicy、RBAC、配额、HPA/PDB、节点、容器日志）；**未对生产环境执行任何变更**；口令值一律不复述、不落盘
- **关联文档**：[11-09 全景报告](./prod-workspace-config-audit-2026-11-09.md) · [中间件专项](./prod-middleware-audit-2026-11-10.md) · [dfr / dfr-yc 专项](./prod-dfr-audit-2026-11-10.md) · [上线前阻断项清单](./prod-go-live-checklist-2026-11-10.md)

---

## 1. 结论摘要

**结论：4 个在检项目当前都能"跑起来"，但尚不具备启用（Go）条件。** 今晨 10:32–11:32 有人做过一轮集中整改，解决了 Redis 崩溃与 Nacos 明文口令两个老问题，但**同时引入了新的容量回归**，且架构性缺陷（单节点绑定、静态本地存储、无自动切主、资源超配、网络暴露、无告警闭环）基本未动。

| 级别 | 数量 | 内容 |
| --- | --- | --- |
| **P0 阻断** | 4 | Redis 数据节点内存上限被压到 192Mi 且探针持续超时；`dfr` 18 服务单节点硬绑定 + 2 个零探针服务；中间件节点内存 limits 仍 ≥100% 可分配量；`dfr-yc` 未停用且仍共用生产数据面（前置条件） |
| **P1 上线前必须** | 9 | Nacos hostPath 单点、RocketMQ 无 Controller 不能自动切主、探针不全、静态本地 PV、NodePort 暴露、明文口令、RBAC 全 admin、无配额、监控告警链路不可用 |
| **P2 规范建议** | 5 | 版本口径不一致、元数据缺失、悬空 NodePort、镜像拉取策略、软反亲和无强约束 |

**一句话判断**：整改方向是对的，但**修复动作没有配套验收**，属于"改完没验"。最典型的是 Redis：崩溃修好了、AOF 也恢复了，但数据节点内存上限从 `2Gi` 直接改成 `192Mi`， readiness 探针从 10:44 到 12:23 仍在超时。建议把「变更 → 复测 → 留档」这一步补上，再谈启用。

### 1.1 与 11-09 基线相比的变化（本轮新发现）

| 项目 | 11-09 23:45 基线 | 2026-11-10 12:20 现状 | 评价 |
| --- | --- | --- | --- |
| `nacos` | STS gen=9；`mysql.password` 明文在 ConfigMap；1 次容器重启 | gen=15；口令移入 Secret `nacos-auth/MYSQL_SERVICE_PASSWORD`；3 Pod 于 11:25–11:31 重建，重启 0 | 改进：口令入 Secret，重启计数已归零 |
| `redis` | 2/3 Ready，`redis-node-0` CrashLoopBackOff 累计 **1421** 次重启，AOF `Permission denied` | **3/3 Ready**，Pod 于 10:32–10:34 重建，重启 0，日志显示 AOF rewrite 成功；新增 PDB（`maxUnavailable=1`） | 已修复 |
| `redis` | `redis` 容器 requests `1Gi` / limits `2Gi` | 改为 requests `128Mi` / limits `192Mi`（与 sentinel 完全相同）；`nodeSelector: dfr.io/role=middleware` 被移除 | **新引入的容量回归** |
| `redis` | readiness 探针超时事件 775 次 | 仍有 2 组 `Unhealthy`：node-0 5 次（最后 12:23:45）、node-2 5 次（最后 11:43） | 未收敛 |
| `rocketmq` | broker limits `16Gi`、proxy/nameserver `6Gi` | broker `10Gi`、proxy/nameserver `2Gi`；4 个工作负载 gen 1→2，12 Pod 于 10:40–10:43 重建；`controllerStorePath` 改为 `/home/rocketmq/controller-data` | 超配缓解；变更未验收 |
| `rocketmq` | 2 次累计重启 | 3 次（单个 proxy Pod 在 10:42 以 exit 1 重启 3 次后恢复） | 需查启动报错 |
| `dfr` | 18 Deployment / 0 Pod | **完全未变** | 预期状态（生产未启用） |
| `dfr-yc` | 18 Deployment / 74 Pod / 39 次重启 | **完全未变，仍在运行** | 按约定不检查；上线前须停用 |

> 前几份报告记录的「Redis 单节点崩溃 5 天」「Nacos 明文口令」「中间件内存 limits 163%–184% 超配」已部分改观，本文按现状重新定级，不沿用旧结论。

---

## 2. 环境全景

### 2.1 平台与集群

| 项 | 值 |
| --- | --- |
| KubeSphere | API `/kapis/version` 返回 **v3.4.1**；控制台 HTML 内置元数据仍写 `v3.3.2`（口径不一致，见 P2-1） |
| Kubernetes | v1.25.16 |
| 集群 | 10 节点：`dfr-01/02` 控制面（`NoSchedule` 污点）、`dfr-03…10` 共 8 个 worker |
| 节点健康 | 10/10 `Ready=True`，`MemoryPressure` / `DiskPressure` / `PIDPressure` 均为 False |
| 标签分组 | `appType=A`（控制面）、`B`（dfr-03…07，57.3 Gi/台）、`C`（dfr-08…10，28.3 Gi/台，且 `dfr.io/role=middleware`） |
| worker 可分配 | 内存 **371.3 Gi**、CPU **60.8 核**（每台 7600m） |
| 工作空间 | 2 个（`prod`、`system-workspace`），平台用户 2 个 |
| `prod` | 描述「中免海南三亚线下生产环境」，manager=`admin`，创建于 2026-10-01，`networkIsolation` 未开启，工作空间配额接口返回 404（未配置） |

### 2.2 项目清单与现状快照

| 项目 | 创建 | 工作负载 | 期望/就绪副本 | 运行 Pod | 累计重启 | Service | NodePort 端口 | PVC | 配额/HPA/PDB/Ingress |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `nacos` | 10-01 | 1 StatefulSet | 3 / 3 | 3 | 0 | 2（1 NodePort） | 6 | 0（hostPath） | 0 / 0 / 0 / 0 |
| `redis` | 10-01 | 1 StatefulSet（2 容器/Pod） | 3 / 3 | 3 | 0 | 2 ClusterIP | 0 | 3×8 Gi | 0 / 0 / **1** / 0 |
| `rocketmq` | 10-01 | 2 Deployment + 3 StatefulSet | 12 / 12 | 12 | 3 | 4（3 NodePort） | 4 | 6×20 Gi | 0 / 0 / 0 / 0 |
| `dfr` | 10-09 | 18 Deployment | **0 / 0** | **0** | 0 | 2 NodePort | 2 | 0（hostPath） | 0 / 0 / 0 / 0 |
| ~~`dfr-yc`~~ | 10-13 | 18 Deployment | 74 / 74 | 74 | 39 | 2 NodePort | 2 | 0 | **本次不检查** |

在检 4 个项目共 **25 个工作负载对象 / 18 个运行 Pod / 9 个 PVC / 11 个 ConfigMap / 3 个 Secret / 10 个 Service（12 个 NodePort 端口）**。
全部项目均无 `ResourceQuota`、`LimitRange`、`HPA`、`Ingress`、项目网关；PDB 仅 `redis` 有 1 个。

### 2.3 资源口径（声明值，非实时用量）

| 维度 | 在检项目当前 | 说明 |
| --- | --- | --- |
| 内存 requests / limits | **24.2 Gi / 85.1 Gi** | 占 worker 可分配内存 6.5% / 22.9% |
| CPU requests / limits | **3.37 核 / 35.9 核** | CPU limits 全部来自 RocketMQ（35 核） |
| 中间件节点内存 limits | dfr-08 **100%**、dfr-09 93%、dfr-10 **107%** | 单节点可分配 28.3 Gi，limits 已达/超过上限 |
| 中间件节点 CPU limits | 35 核 / 22.8 核 = **154%** | 今晨降配后仍超配 |
| 压测项目（排除项） | 74 Pod、内存 limits **260.7 Gi** | 仍在运行，占用集群约 70% 内存上限 |

> 注：集群 metrics 接口本次返回 404（见 §4.7），因此以上均为**声明的 requests/limits**，不是实时用量；判断超配以 limits 与可分配量的比例为准。

---

## 3. 分项目检查

### 3.1 `nacos` — 3/3 可用，鉴权与口令已收敛，存储仍是单点

**现状**：`nacos` StatefulSet 3 副本，`MODE=cluster` + 外置 MySQL（ConfigMap 指向 `10.178.8.140:6450`），启动日志 `Nacos Console started successfully`；startup / liveness / readiness 三种探针齐全；资源 requests `500m/2Gi`、limits `4Gi`（无 CPU limit）；`nacos-hs` Headless + `nacos-cs` NodePort（6 端口：8848→38848、9848→31843、9849→32244、8080→**30080 控制台**、9080→32365、7848→32029）。

**做得好的**：口令已从 `nacos-cm` 移入 Secret `nacos-auth`；探针齐全；3 副本当前恰好分布在 dfr-08/09/10。

**问题**
1. **无 PVC，直接 hostPath** `/home/cdf-sa/nacos`（`DirectoryOrCreate`），以 subPath 挂 `data` / `logs` / `peer-finder`。Pod 与宿主机目录强绑定，节点故障或漂移即数据/日志不可用，也无法快照备份。
2. **无 podAntiAffinity、无 topologySpreadConstraints**，`nodeSelector` 只约束到 3 台 middleware 节点；当前"一台一个"是调度偶然结果，不是强约束，重建时可能同节点堆叠。
3. **外置 MySQL 单点**，未纳入集群资产台账，也未在 KubeSphere 中做任何高可用或备份配置。
4. **控制台与内部端口同时经 NodePort 对外**：30080（控制台）、9848/9849（gRPC）、7848（raft）、9080（MCP）全部可从节点 IP 访问，而工作空间未开网络隔离。
5. 今晨滚动重建期间出现 1 次 readiness `connection refused`（11:31，属启动瞬态，重启计数为 0），但说明**滚动发布没有 PDB / `minReadySeconds` 缓冲**。

**建议**：改用可迁移的存储（PVC + 动态卷或至少固定 hostPath + 节点亲和强约束），补 `required` 反亲和与 PDB，MySQL 做主备并纳入资产台账，NodePort 收敛为仅控制台（且加访问控制），内部端口改 ClusterIP。

### 3.2 `redis` — 故障已修复，但今晨变更引入了新的容量风险（本轮最需关注）

**现状**：`redis-node` StatefulSet 3 副本（每 Pod `redis` + `sentinel` 两容器），3/3 Ready、重启 0、AOF rewrite 已成功；3 个 PVC（`redis-data-redis-node-0/1/2`，各 8 Gi）全部 Bound 到静态本地 PV；Secret `redis` 存 `redis-password`；新增 PDB `redis-node`（`maxUnavailable=1`，`currentHealthy=3`）；唯一一条 NetworkPolicy 在 `redis`。三种探针齐全，securityContext 完整（非 root、只读根文件系统、drop ALL）。

**做得好的**：CrashLoopBackOff 与 `Permission denied` 已消除，AOF 恢复正常；口令在 Secret；新增 PDB 是正向改进。

**问题（P0）**
1. **数据节点内存被压到 192Mi**：今晨把 `redis` 容器从 requests `1Gi`/limits `2Gi` 改成 requests `128Mi`/limits `192Mi`，与 `sentinel` 完全一致。一个挂 8 Gi PVC、开启 `appendonly yes` 的 Redis 数据节点在 192Mi 上限下，随数据量增长极易 OOMKilled；`redis.conf` 也没有 `maxmemory` 约束。这看起来像是把 sentinel 的资源模板误套到了数据容器上。
2. **readiness 探针仍在超时**：`redis-node-0` 5 次（最后 **12:23:45**）、`redis-node-2` 5 次（最后 11:43），命令 `/health/ping_readiness_local.sh 1` timed out。故障已修但健康信号未收敛，需确认是否与新内存上限有关。
3. **`nodeSelector` 被移除**：原 `dfr.io/role=middleware` 约束没了，现在只靠 PV 的 nodeAffinity 把 Pod 钉在 dfr-08/09/10。一旦标签/卷策略变化，可能出现 `VolumeNodeAffinityConflict` 导致 Pending。
4. **Sentinel 静态配置与实际主从拓扑不一致**：`sentinel.conf` 写死 `monitor mymaster redis-node-0... 6379`，而日志显示 `redis-node-0` 当前是 replica（曾进行全量同步）。需实测 failover，不能只看 `Ready=True`。
5. **NetworkPolicy 形同虚设**：ingress 只列了 6379/26379 端口但**没有 `from`**（等于允许任意来源），egress 为 `{}`（全放行）。

**建议**：先恢复数据容器合理内存（至少回到原 `1Gi/2Gi` 量级并按实际数据量设 `maxmemory`），复测 readiness 直到无超时；补回 `nodeSelector` 或改 `required` 节点亲和；校正 Sentinel 静态配置并做一次主从切换演练；把 NetworkPolicy 改成显式 `from` 白名单。

### 3.3 `rocketmq` — 12/12 可用，降配有效，但仍是"不能自动切主"的拓扑

**现状**：`rocketmq-proxy`(2)、`rocketmq-dashboard`(1)、`rocketmq-nameserver`(3)、`rocketmq-broker-master`(3)、`rocketmq-broker-replica-id1`(3)，12/12 Ready；6 个 PVC（各 20 Gi）Bound 到静态本地 PV；今晨内存 limits 下调为 broker `10Gi`、proxy/nameserver `2Gi`、dashboard `2Gi`。

**做得好的**：3 组主从配对、Pod 优先反亲和（proxy/nameserver/broker 均有 `preferred` podAntiAffinity）；降配后中间件节点内存超配从 163%–184% 降到 93%–107%。

**问题**
1. **Controller 配置悬空**：`controller-base.conf` 里 `controllerDLegerPeers=n0-rocketmq-controller-0.rocketmq-controller.rocketmq.svc:9878`，但命名空间下**没有 controller StatefulSet，也没有 controller Service**（只有 3 个 StatefulSet / 4 个 Service）。即 DLedger 自动选主未真正部署，主 Broker 挂掉不能自动切换；今晨虽把 `controllerStorePath` 改为 `/home/rocketmq/controller-data`，但配套工作负载仍未出现。
2. **可靠性参数偏弱**：`flushDiskType=ASYNC_FLUSH`、`fileReservedTime=48`（消息仅留 48h）、`waitTimeMillsInSendQueue=1000`；未见 ACL 配置。
3. **探针不全**：5 个工作负载、5 个容器**只有 readinessProbe，无 liveness / startup**。进程假死不会被重启；滚动发布也缺 startup 保护。
4. **一个 proxy Pod 今晨异常重启 3 次**（`rocketmq-proxy-84878c56d-94dhv`，`lastState=terminated / Error / exitCode=1`，10:42），当前虽 Ready，但启动报错原因未查。
5. **无 Secret、无 securityContext**，Dashboard 账号口令放在 ConfigMap（见 §4.4）。
6. **静态本地 PV**：6 个 20 Gi PV 全部 `Retain` + `local` 路径 + 固定 nodeAffinity（dfr-08/09/10 各 2 个），节点故障即数据不可用。

**建议**：补齐 Controller 工作负载与 Service 并做主库故障演练；评估 `SYNC_FLUSH` 与保留时长；补 liveness/startup；查 proxy exit 1 根因；Dashboard 口令移入 Secret；为本地 PV 建立备份/恢复方案。

### 3.4 `dfr` — 生产骨架待启用，当前 0 副本属预期，但"启用即单点"

**现状**：18 个 Deployment 全部 `replicas=0`、0 Pod，条件（`Available=True` / `Progressing=True`）的 `lastUpdateTime` 仍停留在 10-16 ~ 10-23；2 个 NodePort Service（`adm-svc` 18000、`gateway-svc` 19000）在 0 副本下悬空；`dfr-config` 指向生产 MySQL `.128/.129/.130:6450`、Doris `.134/.135/.136:30030`、日志 `log-svc.dfrhn-prod`、`nacos_config_namespace=ns-dfrhn-prod`、Redis `redis.redis.svc.cluster.local:26379`；`dfr-secret` 存 4 个口令键（DB/DORIS/NACOS_CONFIG/REDIS）；JVM 使用容器感知参数（`MaxRAMPercentage=75`），配置质量优于压测项目。

**做得好的**：口令全部在 Secret；JVM 适配容器内存；18 个服务名与生产命名一致。

**问题**
1. **18 个服务里 17 个把 `nodeSelector` 硬绑定到单台主机名**：dfr-03（base/wss）、dfr-04（adm/job/member/stats）、dfr-05（bus/keeper/lowcode/oss/product）、dfr-06（log/marketing/pos/starfish）、dfr-07（cold/gateway），仅 `dfr-security` 未绑定。启用后每个服务都是单节点单点，节点故障即整服务不可用，且无法横向扩容。
2. **`dfr-log`、`dfr-oss` 完全没有探针**（其余 16 个有 liveness + readiness，均无 startupProbe）。
3. **无 HPA / PDB / ResourceQuota / LimitRange**，也没有 Ingress 或项目网关，入口全靠两个 NodePort。
4. **全部使用 hostPath**：`/mnt/pos-update/static/logs/dfr-prod/`（18 个服务共享）、`/mnt/pos-update/static/images/dfr-prod/`（adm/oss）。日志与图片落在宿主机目录，无 PVC，跨节点不共享、不可迁移。
5. **版本口径不一致**：ConfigMap `app_version=1.5.0`，而镜像绝大多数为 `1.5.1-sanya`，`dfr-lowcode` 为 `1.5.2-sanya`，`dfr-adm` 为 `1.5.0-sanya-offline`；`imagePullPolicy=Always` 使每次重启都依赖镜像仓库可达。
6. 18 个 Deployment 的 `Available=True` 状态条件停留在 10 月，控制台可能显示"可用"而实际 0 副本，容易误判。

**建议**：启用前把 hostname 硬绑定改为标签选择器 + `required` podAntiAffinity / topologySpread，至少关键服务 2 副本；补齐两个零探针服务；配 ResourceQuota + HPA + PDB；日志/图片改共享存储或对象存储；统一镜像版本并冻结发布单；清理或标注两个悬空 NodePort。

---

## 4. 跨项目专项检查

### 4.1 可用性 / 事件

| 项目 | 当前告警事件 | 判读 |
| --- | --- | --- |
| `nacos` | 1 条 `Warning/Unhealthy`（11:31 readiness `connection refused`） | 今晨重启瞬态，可观察 |
| `redis` | 2 条 `Warning/Unhealthy`，各 5 次，`node-0` 最后 12:23:45 | **仍未收敛，需处理** |
| `rocketmq` | 0 条（事件已过 TTL 或轮转）；但 1 个 Pod 有 3 次 exit 1 历史 | 需查启动报错 |
| `dfr` | 0 条 | 0 副本，无事件属正常 |

### 4.2 容量与启用推演

- 当前在检项目运行 Pod 的内存 limits 合计 **85.1 Gi**；三个 middleware 节点（可分配各 28.3 Gi）上 limits 分别为 28.4 / 26.4 / 30.4 Gi，即 **100% / 93% / 107%**，CPU limits 35 核对 22.8 核 = **154%**。降配虽有效，但仍无节点故障余量。
- 若把 `dfr` 的 18 个服务按 **每服务 1 副本**启用：新增 requests **33.2 Gi** / limits **70.9 Gi**、CPU requests 0.9 核 / limits 34 核；在检项目合计变为 requests **57.5 Gi** / limits **156.0 Gi**（占 worker 内存 42%）。
- **但压测项目 `dfr-yc` 仍在运行，其 74 个 Pod 的内存 limits 为 260.7 Gi**。两者叠加约 **416.7 Gi > 371.3 Gi 可分配量**（112%）。因此「先停用 `dfr-yc`」不是流程要求，而是容量上的硬前提。
- 4 个项目**全部没有 ResourceQuota / LimitRange**，任何项目都可无限扩容挤占中间件。

### 4.3 高可用与调度

- `nacos`：无 PVC / 无反亲和 / 无 PDB / 无拓扑分布约束。
- `rocketmq`：只有 `preferred`（软）反亲和，`topologySpreadConstraints=0`，无 PDB，无 Controller 自动切主。
- `redis`：有 PDB（本轮新增）与软反亲和，但 `nodeSelector` 被移除，主从拓扑与静态 Sentinel 配置未验证。
- `dfr`：17/18 服务单节点硬绑定、0 副本、无 PDB/HPA。
- 9 个业务 PVC 全部是 `local` 静态 PV + `Retain` + 固定 nodeAffinity；11 个 PV 中 2 个属于监控组件。**节点即存储边界**，无跨节点冗余。

### 4.4 网络暴露与安全

- 在检项目共 **12 个 NodePort 端口**：`nacos-cs` 6 个（含控制台 30080、raft 7848→32029）、`rocketmq-proxy` 2 个（30945/31337）、`rocketmq-nameserver` 1 个（31871）、`rocketmq-dashboard` 1 个（31028）、`dfr` 2 个（18000/19000）。加上被排除的 `dfr-yc` 还有 2 个（18001/19001）。
- `prod` 工作空间**未开网络隔离**；4 个项目中仅 `redis` 有 1 条 NetworkPolicy，且 ingress 无 `from`、egress 全放行。
- **明文凭据**：`rocketmq-dashboard-cm/users.properties` 以明文放在 ConfigMap（内容已脱敏，不复述）。
  `nacos` 的 MySQL 口令、`redis` 口令、`dfr` 的 4 个口令均已在 Secret 中（其中 Nacos 是本轮改进）。
- `nacos` / `rocketmq` 容器无 securityContext；`redis` / `dfr` 有。
- RBAC：4 个项目的成员**都只有 `admin` 一人且角色为 `admin`**，rolebinding 均为 `admin-admin`；无只读/运维分权，无审计账号。

### 4.5 存储与数据可靠性

| 项目 | 存储形态 | 风险 |
| --- | --- | --- |
| `nacos` | hostPath `/home/cdf-sa/nacos`（data/logs/peer-finder） | 无 PVC、无备份、节点绑定 |
| `redis` | 3×8 Gi PVC ← 静态 local PV（dfr-08/09/10） | AOF 刚恢复；从库持久化需复验 |
| `rocketmq` | 6×20 Gi PVC ← 静态 local PV（dfr-08/09/10 各 2） | 节点故障数据不可用；异步刷盘 |
| `dfr` | hostPath 日志目录 + 图片目录 | 18 服务共享宿主机目录，不可迁移 |

### 4.6 配额 / 弹性 / 发布保护

4 个项目 `ResourceQuota`、`LimitRange`、`HPA`、`Ingress`、`IngressClass`、项目网关全部为 0；PDB 仅 `redis` 1 个。工作空间级配额接口 404。**没有任何一层能阻止某个项目把集群资源吃满。**

### 4.7 监控与告警（本次未能充分验证）

- `/kapis/metrics.kubesphere.io/v1beta1/...` 与 `/apis/metrics.k8s.io/v1beta1/...` 均返回 **404**，本次拿不到实时 CPU/内存用量，故资源结论基于声明值。
- 通知配置 `/configs` 与 `/receivers` 均返回 **空列表**；项目级/全局告警规则接口返回空内容。
- 结合 11-09 基线中「Redis 崩溃 5 天、1421 次重启无人介入」，**故障发现与通知闭环仍需运维确认**。这是"能跑但没人看着"的关键缺口。

### 4.8 配置一致性

- ConfigMap `app_version=1.5.0` vs 镜像 `1.5.1-sanya` / `1.5.2-sanya` / `1.5.0-sanya-offline`（`dfr`）。
- KubeSphere 控制台 HTML 元数据 `v3.3.2` vs API `v3.4.1`。
- 项目无别名/描述，命名空间标签仅默认三项；WorkspaceTemplate `placement={}`，未做多集群规划。
- `dfr` 的 2 个悬空 NodePort、`dfr-yc` 的 2 个 NodePort，与生产端口仅差 1（18000/19000 vs 18001/19001），易误连。

---

## 5. 问题清单（按优先级）

> 「证据」列为本次只读采集所得；验收标准用于判定是否可启用。

### P0 — 阻断（未完成即 No-Go）

| # | 项目 | 问题 | 证据 | 验收标准 |
| --- | --- | --- | --- | --- |
| P0-1 | `redis` | 今晨把数据容器内存上限压到 `192Mi`，与 8 Gi PVC + AOF 场景明显不匹配；readiness 探针仍持续超时 | resources `128Mi/192Mi`；`Unhealthy` 事件最后 12:23:45 | 恢复与数据量匹配的 limits + `maxmemory`；连续 30 min 无 readiness 超时；压测下无 OOMKilled |
| P0-2 | `dfr` | 17/18 服务单节点 hostname 硬绑定，`dfr-log`/`dfr-oss` 零探针，无 HPA/PDB/配额；启用即单点 | 18 个 Deployment 的 `nodeSelector`、探针矩阵 | 改为标签选择器 + 强反亲和/拓扑分布；关键服务 ≥2 副本；全部服务有 liveness/readiness；配 PDB 与 ResourceQuota |
| P0-3 | 三个中间件 | 降配后 dfr-08/dfr-10 内存 limits 仍达可分配量 100%/107%，CPU limits 154%；无节点故障余量 | 28.4/30.4 Gi vs 28.3 Gi；35 核 vs 22.8 核 | limits/可分配量 ≤ 80%（或完成容量压测证明无风险）；配 ResourceQuota 限定各项目总量 |
| P0-4 | 前置条件（不属本次检查） | `dfr-yc` 压测项目仍在 `prod` 工作空间运行，74 Pod / 260.7 Gi limits，与生产共用数据面；若与 `dfr` 同时存在，内存 limits 达 416.7 Gi > 371.3 Gi | 命名空间清单 + Pod 统计；[历史数据隔离结论](./prod-go-live-checklist-2026-11-10.md) | `dfr-yc` 副本归零/命名空间清理、18001/19001 释放；生产库压测数据盘点与清理留档；压测迁出 `prod` |

### P1 — 上线前必须收敛

| # | 项目 | 问题 | 建议 |
| --- | --- | --- | --- |
| P1-1 | `nacos` | hostPath 无 PVC、无反亲和、外置 MySQL 单点 | 可迁移存储 + `required` 反亲和 + PDB；MySQL 主备并登记资产 |
| P1-2 | `rocketmq` | Controller 配置引用不存在的 `rocketmq-controller` 工作负载/Service，主挂不能自动切主；ASYNC_FLUSH + 48h 保留 + 无 ACL | 部署 Controller 并做故障切换演练；评估同步刷盘与保留期；启用 ACL、Topic 按环境隔离 |
| P1-3 | `rocketmq` / `dfr` | 探针不全：5 个 RocketMQ 容器仅 readiness；`dfr-log`/`dfr-oss` 无探针 | 补 liveness / startupProbe，设合理 `minReadySeconds` |
| P1-4 | `rocketmq` | 1 个 proxy Pod 今晨 exit 1 重启 3 次，原因未查 | 取容器上次退出日志，定位并留档 |
| P1-5 | 全部 | 9 个业务 PVC 为静态 local PV + `Retain` + 固定节点；无快照/备份验证 | 建立备份恢复演练；节点故障场景验证数据可恢复 |
| P1-6 | 全部 | 12 个 NodePort 对外（含控制台 30080 / Dashboard 31028），网络隔离未开，唯一 NetworkPolicy 无 `from` | 内部端口改 ClusterIP；控制台加访问控制；开启工作空间网络隔离并配白名单 |
| P1-7 | `rocketmq` | `users.properties` 明文账号口令在 ConfigMap | 移入 Secret，改用挂载文件方式 |
| P1-8 | 全部 | 4 项目成员均仅 `admin` 且为 admin 角色；无配额/LimitRange | 按最小权限分配只读/运维/管理员账号；补配额与默认 limits |
| P1-9 | 平台 | metrics 接口 404、通知渠道与接收器为空、未见告警规则；历史故障 5 天无人介入 | 恢复监控指标链路，配置告警规则 + 通知渠道，并做一次告警端到端演练 |

### P2 — 规范与一致性

| # | 问题 | 建议 |
| --- | --- | --- |
| P2-1 | 控制台元数据 `v3.3.2` 与 API `v3.4.1` 不一致 | 核实组件版本并统一文档口径 |
| P2-2 | `dfr` ConfigMap `app_version=1.5.0` 与镜像 `1.5.1/1.5.2-sanya` 不一致 | 统一版本号，冻结发布单 |
| P2-3 | `dfr` 两个 NodePort 在 0 副本下悬空，且与压测端口仅差 1 | 清理或明确标注，避免误连 |
| P2-4 | 全项目无别名/描述/标签规范，WorkspaceTemplate `placement={}` | 补元数据与标签规范，明确多集群规划 |
| P2-5 | `imagePullPolicy=Always` + 固定 tag；仅软反亲和、无 topologySpreadConstraints | 评估仓库不可用时的启动风险；关键中间件改强约束 |

---

## 6. 上线前整改与验收顺序

1. **先停压测**（P0-4）：`dfr-yc` 副本归零 / 移出 `prod` → 释放 260.7 Gi limits 与 18001/19001 → 生产库压测数据盘点、清理或隔离留档。此项未完成，后面的容量验收都不成立。
2. **修 Redis 回归**（P0-1）：恢复内存上限 → 复测 readiness → 校正 Sentinel 静态配置 → 做一次主从切换演练。
3. **重做容量基线**（P0-3）：在压测停用的前提下，重算三台 middleware 节点的 limits/可分配比，补 ResourceQuota。
4. **改造 `dfr` 调度与探针**（P0-2）：去 hostname 硬绑定、补探针/PDB/HPA，先在 1 副本规模做一次全链路启动验证，再决定生产副本数。
5. **收敛中间件架构缺陷**（P1-1~P1-5）：Nacos 存储与 MySQL HA、RocketMQ Controller 与切主演练、探针补全、本地 PV 备份演练。
6. **安全与可观测**（P1-6~P1-9）：端口收敛、网络隔离、口令入 Secret、RBAC 分权、监控告警端到端演练。
7. **变更留档**：今晨这一轮整改（Nacos 口令迁移、Redis 资源与 PDB、RocketMQ 降配）需补「变更单 + 复测记录」，避免再次出现"改完没验"。

> 当前仍无线上流量，重建 PV、改 Sentinel、切主从、补配额、做故障演练都**不需要停服窗口**，是整改成本最低的时段。

---

## 7. 检查方法与边界

- **只读**：全部为 GET 接口（登录除外），未创建/修改/删除任何集群资源，未触发重启、扩缩容或巡检任务。
- **凭据**：登录口令取自仓库 `.env`，未写入本文档；ConfigMap / Secret 只列键名，敏感值一律脱敏（`<REDACTED>`）。
- **排除项**：`dfr-yc` 按本次要求**不做内部检查**，仅在清单中登记其存在与运行状态，并作为上线前置条件列出；其历史数据隔离结论沿用 [上线前阻断项清单](./prod-go-live-checklist-2026-11-10.md)，本文未重新核验。
- **数据时效**：事件接口有 TTL，本报告只覆盖采集时可见的近期事件；历史累计重启数来自 Pod `containerStatuses.restartCount`，Pod 今晨重建后会归零，因此「重启 0」不代表"从未异常"。
- **未能验证**：实时资源用量（metrics 接口 404）、告警规则全量（接口返回空）、应用侧连通性与业务功能（只读检查不发起业务调用）。容量结论基于**声明的 requests/limits**，需以监控实测复核。
- **对比基线**：11-09 23:45 的采集快照用于识别变化，不代表中间每一次变更都有记录；今晨变更的精确时间由 Pod `creationTimestamp` 与工作负载 `generation` 推断（10:32–11:32 GMT+8）。
