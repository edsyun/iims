# prod 工作空间中间件专项检查：Nacos / Redis / RocketMQ

- **检查时间**：2026-11-10 00:00–00:20（GMT+8），对应 K8s 事件时间 2026-11-09 16:00 UTC 前后
- **检查对象**：KubeSphere `prod` 工作空间下的 `nacos`、`redis`、`rocketmq` 三个项目（共 18 个 Pod / 21 个容器）
- **环境**：KubeSphere v3.3.2 / Kubernetes v1.25.16；中间件集中在 dfr-08 / 09 / 10 三台 8C32G worker
- **方式**：只读调用 KubeSphere / Kubernetes REST API（工作负载、Pod、Service、ConfigMap、PVC/PV、NetworkPolicy、事件、容器日志）；**未对生产环境做任何变更**，登录凭据取自仓库 `.env` 且不进入文档，口令值一律不复述
- **关联文档**：[prod 工作空间全景检查报告](./prod-workspace-config-audit-2026-11-09.md)、[生产环境部署清单](./production-inventory.md)
- **立项背景**：《生产环境部署清单》§2 明确「nacos / RocketMQ / Redis 深度巡检另行立项」，本文即该专项的首次落地
- **对上一份报告的更正**：全景报告 §3.1 把 Redis 判定为「`redis-node-0` 单节点崩溃，根因为 dfr-08 本地 PV 目录权限」。本轮深挖发现**权限问题至少波及 2 个节点**（`redis-node-1` 的 AOF 重写也在持续报 `Permission denied`），且**主库早在 10-23 就已切换到 `redis-node-2`**，静态 Sentinel 配置与实际拓扑已不一致 17 天。风险等级应上调。

---

## 1. 结论

| 项目 | 当前运行状态 | 判定 | 最要紧的问题 |
| --- | --- | --- | --- |
| **Nacos** | 3/3 Ready，集群模式 + 外置 MySQL，鉴权已开 | **不合理（但可运行）** | 用 hostPath 且无反亲和；raft / 内部 RPC 端口经 NodePort 对外；外置 MySQL 单点且未在资产台账登记 |
| **Redis** | 2/3 Ready，`node-0` 崩溃 5 天，主库 `node-2` 探针不稳 | **不合理，且处于降级 + 数据可靠性受损状态** | 本地 PV 权限问题为多节点共性，从库 AOF 持久化已失效；配置与实际主从不一致；故障 5 天无告警介入 |
| **RocketMQ** | 12/12 Ready，3 组主从配对正确 | **拓扑合理，但生产级参数不达标** | 异步主从 + 无 Controller（主挂不能自动切换）；消息仅保留 48h；未启用 ACL；内存 limits 严重超配 |

**一句话结论**：三个项目都不是"配错了跑不起来"，而是"能跑，但经不起节点故障和数据故障"。三者**均不建议判定为生产就绪**；其中 **Redis 需要当天处理**，Nacos 与 RocketMQ 属于一周内必须收敛的架构性缺陷。

三个项目合计：内存 requests **26.9 Gi** / limits **146.6 Gi**；CPU requests **3.37 核** / limits **35.9 核**。这 18 个 Pod 全部落在 dfr-08/09/10，三台节点可分配内存合计约 **85 Gi**（每台 28.3 Gi）、可分配 CPU 约 **22.8 核**（每台 7.6 核）——即内存 limits 已达可分配量的 **173%**、CPU limits 达 **158%**。

> **2026-11-10 结论校准（业务方已确认）**：`dfr-yc` 是压测环境、项目生产尚未启用。因此本文所有问题不改判、不降优先级，但**性质由「生产运行缺陷」改为「上线前阻断项」**，并新增两条判断：
>
> 1. **这三个中间件当前是压测与未来生产共用的同一套实例**。Nacos 仅按命名空间隔离配置（`ns-dfrhn-prod` / `ns-dfryc-prod`），底层仍是同一集群、同一个外置 MySQL；Redis 两个项目都指向同一 Sentinel 地址；RocketMQ 无 ACL、Topic 未见隔离。压测的配置变更、缓存、消息都会落到未来的生产实例上。
> 2. **11-04 的集群级内存事件很可能是压测诱发的**：`dfr-yc` 74 个 Pod、260.7 Gi 内存 limits 与三个中间件 146.6 Gi 挤在同一批节点上，当天 14:37–14:41 UTC 业务与中间件接连 exit 137。这条把 §6「排查 dfr-08 的 OOM」的重点从「偶发故障」改为「**压测容量规划必须限制在独立资源池**」。
>
> 积极的一面：现在没有线上流量，重建 PV、改 Sentinel 配置、做 failover 演练、补配额与探针都无需申请停服窗口，是修复成本最低的时点。Go / No-Go 判定见 [prod 上线前阻断项清单](./prod-go-live-checklist-2026-11-10.md)。

---

## 2. Nacos

### 2.1 现状快照

| 项 | 值 |
| --- | --- |
| 工作负载 | `nacos` StatefulSet，3 副本，`Parallel` + RollingUpdate |
| 镜像 / 模式 | `nacos-server:v3.2.3`，`MODE=cluster`，外置 MySQL（日志确认 `Nacos started successfully in cluster mode with external storage`） |
| 存储 | **无 PVC**；`hostPath /home/cdf-sa/nacos`（`DirectoryOrCreate`），subPath `data` / `logs` / `peer-finder` |
| 探针 | startup（180s 延迟）、readiness、liveness **三种齐全**，走 `/v3/console/health/*` |
| 资源 | requests `500m / 2Gi`，limits `4Gi`（**无 CPU limit**）；JVM 堆固定 `-Xms1g -Xmx1g` |
| 鉴权 | **已开启**（启动参数 `-Dnacos.core.auth.enabled=true`），token / identity 来自 Secret `nacos-auth` |
| 服务 | `nacos-hs`（Headless）+ `nacos-cs`（**NodePort，6 个端口**）：8848→38848、9848→31843、9849→32244、7848→32029、8080→**30080（控制台）**、9080→32365（MCP） |
| 调度 | `nodeSelector: dfr.io/role=middleware`；**无 affinity、无 topologySpreadConstraints**；当前恰好分布在 dfr-10 / 08 / 09 |
| 可用性信号 | readiness 超时 33 次（nacos-1 22 / nacos-2 11，持续到 11-09）；`nacos-1` 于 11-04 14:37:53 UTC 以 exit 137 被 SIGKILL 后重启 1 次 |

### 2.2 配置合理的部分

- 集群模式 + 外置 MySQL + Headless Service + peer-finder 自动发现，成员列表正确（`nacos-0/1/2.nacos-hs...`）；3 副本分散在 3 台节点。
- 三种健康探针齐全，且区分了 liveness / readiness 端点；启动参数含 `HeapDumpOnOutOfMemoryError`。
- **鉴权显式开启**，敏感值放 Secret 而非 ConfigMap；这一点比 RocketMQ 做得好。
- 镜像使用私有仓库明确版本，滚动更新与 `revisionHistoryLimit=10` 参数合理。

### 2.3 问题

| # | 级别 | 问题与证据 | 建议 |
| --- | --- | --- | --- |
| N1 | **P1** | **hostPath 替代 PVC，且三副本的 subPath 完全相同**。三个 Pod 分别把 `/home/nacos/data`、`/logs`、`/plugins/peer-finder` 映射到宿主同一路径的子目录；当前靠调度巧合分散到 3 台节点，**但没有任何反亲和或拓扑分布约束**，一次重调度就可能把 2 个 Pod 放到同一节点共写同一目录（raft 元数据、日志、插件互相覆盖）。同时 Pod 漂移到其他节点时本地数据不跟随 | 增加 `podAntiAffinity`（required）或 `topologySpreadConstraints`；改用 PVC / 分布式存储；至少为每个副本使用带 Pod 名的独立 subPath |
| N2 | **P1** | **内部 RPC 端口对外暴露**：`nacos-cs` 把 raft RPC `9849`、旧 raft `7848`、客户端 gRPC `9848` 全部以 NodePort 监听所有节点。这些是集群内部一致性与选举端口，暴露到集群外属于不必要的攻击面；控制台 `30080`、MCP `9080` 同样直接对外 | 除业务确需的 8848 外全部改 ClusterIP；控制台 / MCP 收敛到项目网关并加 TLS 与来源白名单 |
| N3 | **P1** | **外置 MySQL 是单点且未在台账登记**：`nacos-cm` 指向 `10.178.8.140:6450`，而《生产环境部署清单》主机只登记到 `.139`（MySQL 集群为 128–130）。该实例是否有 HA、备份、监控均无从确认；Nacos 集群 3 副本的可用性实际被这个单实例卡住 | 确认 `.140` 归属并补登台账；评估接入 128–130 的 MySQL 集群或为其补 HA + 备份 |
| N4 | **P2** | **数据库口令明文存 ConfigMap**：`nacos-cm.mysql.password`；连接串 `useSSL=false` + `allowPublicKeyRetrieval=true`，口令与配置数据明文传输 | 迁到 Secret 并轮换；启用 TLS 或至少限制为内网可信链路 |
| N5 | **P2** | **无 CPU limit、无安全上下文**：三个 Pod 只写 `limits.memory=4Gi`；容器未设置 `securityContext`，却挂载宿主 `hostPath` | 补 CPU requests/limits；设置 `runAsNonRoot`、`readOnlyRootFilesystem`（可参考 redis 的安全上下文） |
| N6 | **P2** | 33 次 readiness 超时（10s 超时都被打满）说明节点存在持续性负载压力；`nacos-1` 的 exit 137 是典型 OOM Killer 特征，与 §3.2 的 Redis 故障同一时刻 | 结合 §5 的资源超配一起治理；排查 11-04 14:37 UTC 前后 dfr-08 的内存事件 |

> 项目层面同样缺失：ResourceQuota / LimitRange / PDB / HPA / Ingress / NetworkPolicy 全为 0，成员仅 `admin`，工作负载使用 `default` ServiceAccount。

---

## 3. Redis

### 3.1 现状快照

| 项 | 值 |
| --- | --- |
| 工作负载 | `redis-node` StatefulSet，3 副本；**每个 Pod 内同时跑 `redis` + `sentinel` 两个容器** |
| 镜像 | `bitnami/redis:8.2.1-debian-12-r0` / `redis-sentinel:8.2.1-debian-12-r0`（Pod 标签却写 `version=8.10.1` / chart `redis-28.0.12`，元数据与实际镜像版本不一致） |
| 存储 | 3×8Gi PVC（`redis-sc`），分别绑定 dfr-08 / 09 / 10 的**静态 local PV**，宿主路径均为 `/home/cdf-sa/redis/local-pv`，`Retain` + `no-provisioner` |
| 持久化 | `appendonly yes`（AOF 开）、`save ""`（RDB 关）；`FLUSHDB` / `FLUSHALL` 已禁用 |
| 认证 / 安全 | `ALLOW_EMPTY_PASSWORD=no`，口令以文件形式挂载 Secret `redis`；TLS 关闭；`runAsUser/GID=1001`、`readOnlyRootFilesystem`、`drop ALL` capabilities、`seccompProfile=RuntimeDefault` |
| 探针 | 三种探针齐全（startup / readiness / liveness）+ `preStop` 脚本；专用 ServiceAccount `redis`（`automountServiceAccountToken=false`） |
| Sentinel | `quorum=2`、`down-after 60s`、`failover-timeout 180s`；静态 `sentinel monitor mymaster redis-node-0... 6379 2`；运行状态写在 **emptyDir** `sentinel-data` |
| 服务 | 仅 ClusterIP（`redis-headless` + `redis`），**无 NodePort**（三者中暴露面最小） |
| 网络 | 唯一一条 NetworkPolicy，但 ingress **无 `from` 限制**、egress `{}` 全放行 |

**做得好的部分**：认证、最小权限安全上下文、只读根文件系统、探针与优雅退出、AOF 持久化、危险命令禁用、专用 ServiceAccount、不对外暴露——Redis 的容器级配置是三个中间件里最规范的。

### 3.2 故障时间线（本次核心发现，时间均为 UTC）

| 时间 | 事件 |
| --- | --- |
| 10-23 14:05 | Sentinel 部署当天即 `+switch-master`，**主库从 `redis-node-0` 切到 `redis-node-2`**；`node-1`、`node-0` 成为 replica |
| 10-23 / 10-26 / 11-04 | 三个 Sentinel 各自出现 `+tilt`（自我保护、暂停 failover），伴随 `waitpid() ... can't find in our scripts execution queue` |
| 11-04 14:37:25 | Sentinel `+sdown slave redis-node-0` |
| 11-04 **14:37:53** | 同节点的 `nacos-1` 以 **exit 137** 被 SIGKILL（典型 OOM Killer） |
| 11-04 **14:37:57** | `redis-node-0` 开始 `BackOff`，与 Nacos 被杀**仅相隔 4 秒** |
| 11-04 → 11-09 | `redis-node-0` 累计重启 **1421 次**、`BackOff` 事件 **36862 次**；容器日志 `*** FATAL CONFIG FILE ERROR *** 'dir /data' Permission denied` |
| 11-09 16:04 | **`redis-node-1`（当前从库）日志最后 300 行中有 150 行是 `Can't open or create append-only dir appendonlydir: Permission denied`**，约每 0.1 秒一次，并伴随 `Starting automatic rewriting of AOF on 15158% growth` |
| 持续 | 当前主库 `redis-node-2` readiness 超时累计 **775 次**；AOF 重写日志显示正常（最近记录 10-29） |

**判读**：11-04 14:37 同一秒内 dfr-08 上 Nacos 被 OOM Killer 杀掉、Redis 开始崩溃，指向一次节点级内存压力事件；该节点内存 limits 超配至 **163%**（§5），可解释 OOM。此后 Redis 因本地 PV 目录权限与 UID 1001 不匹配再无法启动。

### 3.3 问题

| # | 级别 | 问题与证据 | 建议 |
| --- | --- | --- | --- |
| R1 | **P0** | **本地 PV 权限是共性问题，不是单点**：`node-0` 因 `dir /data Permission denied` 起不来；`node-1` 能启动但 AOF 重写持续失败、增量已达 15158%。当前只有一个可用的从库且其持久化实际失效，主库再出问题将无可用副本、也无可用 AOF | 立即核查 dfr-08/09/10 三个 `/home/cdf-sa/redis/local-pv` 的属主与权限，统一改为 `1001:1001` 并确认 `fsGroup` 生效；**三个节点都检查**，修复后重建 Pod 并验证 `BGREWRITEAOF` 成功、AOF 文件回落 |
| R2 | **P0** | **配置与实际拓扑长期不一致**：静态 `sentinel.conf` 仍把 `node-0` 写为 master，实际主库是 `node-2`（`node-0` 最新的启动日志明确 `Current master: redis-node-2`）。Sentinel 的运行态又保存在 `emptyDir`，Pod 重启即丢失、回退到静态配置，故障切换历史无法持久化 | 把 Sentinel 状态放到持久卷；更新静态 monitor 指向当前主库；固定主库归属后做一次受控 failover 演练 |
| R3 | **P1** | **主库健康不稳但无 failover**：`node-2` 有 775 次 readiness 超时，而 `down-after-milliseconds=60000`、`quorum=2`、三个 Sentinel 都曾进入 `+tilt`；一旦再叠加一个 Pod 异常，可能既无法切换也失去 quorum | 排查 `node-2` 超时根因（磁盘 / 节点负载 / AOF fork）；缩短故障判定时间并治理 tilt 诱因；补 Sentinel 与 AOF 状态的监控告警 |
| R4 | **P1** | **故障持续 5 天无人介入**：1421 次重启、36862 次 BackOff 期间没有恢复动作，说明缺少针对 CrashLoopBackOff / AOF 失败 / Sentinel 切换的有效告警 | 增加容器重启、AOF rewrite 失败、主从不一致、PV 属主漂移的告警规则，并明确值班响应人 |
| R5 | **P1** | **Sentinel 与数据节点同 Pod**：单 Pod 故障会同时损失 1 个数据节点和 1 个 Sentinel；3 副本 quorum=2 只容忍 1 个 Pod 故障 | 生产建议 Sentinel 独立部署（或独立 StatefulSet），避免故障域耦合 |
| R6 | **P2** | NetworkPolicy 形同虚设（ingress 无 `from`、egress 全放行）；TLS 关闭；Pod 版本标签与实际镜像不符 | 补 `from` 白名单（仅允许业务命名空间访问 6379/26379）；内网可接受 TLS 关闭但需书面确认；统一版本标签 |
| R7 | **P2** | 8Gi 本地 PV + AOF 无限增长（已 15158% growth）存在写满风险；业务侧两个项目连接口径不一致（`redis.redis.svc:26379` vs `redis-headless...:26379`） | 检查三块 PV 的磁盘水位；配置 AOF 重写与容量告警；统一客户端 Sentinel 地址口径 |

---

## 4. RocketMQ

### 4.1 现状快照

| 组件 | 副本 | 资源 requests / limits（单容器） | 存储 |
| --- | --- | --- | --- |
| NameServer | 3（StatefulSet） | `100m / 1Gi` → `2C / 6Gi` | `emptyDir`（日志） |
| Broker master | 3（StatefulSet） | `200m / 2Gi` → `4C / 16Gi` | 3×20Gi PVC |
| Broker replica | 3（StatefulSet） | `50m / 2Gi` → `4C / 16Gi` | 3×20Gi PVC |
| Proxy | 2（Deployment） | `100m / 1Gi` → `2C / 6Gi` | 无 |
| Dashboard | 1（Deployment） | `20m / 512Mi` → `1C / 2Gi` | `dataPath=/tmp`（重启丢） |

镜像统一 `apache/rocketmq:5.5.02`（Dashboard `2.1.0`）；NameServer 用 `NAMESRV_ADDR` 静态列出 3 个 FQDN；`proxy.json` 仅指定集群名。

### 4.2 配置合理的部分（值得保留）

- **主从配对是正确设计的**：启动脚本按 Pod 序号生成 `brokerName = broker-g{0,1,2}`，日志确认 `master-0` 与 `replica-id1-0` 同为 `broker-g0`（`ASYNC_MASTER / brokerId=0` 与 `SLAVE / brokerId=1`），g1、g2 同理。
- **每组主从错开节点**：g0 = dfr-09 / dfr-08，g1 = dfr-08 / dfr-10，g2 = dfr-10 / dfr-09；6 块 20Gi 本地 PV 分别落在 3 台节点的两个不同路径，单节点故障最多影响每组的一个成员。
- NameServer 3 副本、Proxy 2 副本，均配软反亲和；所有组件有 `preStop` 优雅停机脚本；镜像版本明确、无 `latest`。

### 4.3 问题

| # | 级别 | 问题与证据 | 建议 |
| --- | --- | --- | --- |
| M1 | **P1** | **主库故障不能自动切换**：`brokerRole=ASYNC_MASTER` + `SLAVE` 是传统主从；`controller-base.conf` 虽存在，但**未部署 Controller StatefulSet**，`enableControllerMode` / `enableControllerInNamesrv` 均未设置，`controllerDLegerPeers` 只写了一个不存在的 `n0-...`。主库宕机后从库只能读、无法自动提升，需人工介入 | 升级到 RocketMQ 5.x Controller/DLedger 自动选主，或明确写入人工切换 Runbook 并接受 RTO |
| M2 | **P1** | **存在丢消息窗口**：`flushDiskType=ASYNC_FLUSH`（异步刷盘）+ `ASYNC_MASTER`（异步复制），主节点掉电或 OOM 时未刷盘且未同步的消息会丢 | 按业务容忍度评估 `SYNC_FLUSH` / `SYNC_MASTER`；至少对交易、订单类 Topic 采用同步复制 |
| M3 | **P1** | **消息保留期过短且容量偏紧**：`fileReservedTime=48`（仅 48 小时）、`deleteWhen=04`，单 Broker 只有 20Gi 本地盘。消费端积压或停机超过 2 天即会丢消息；生产一般按 72–168h 配置 | 结合峰值吞吐量重算保留期与磁盘容量，扩容 PV 或缩短积压告警阈值；补磁盘水位与消费延迟告警 |
| M4 | **P1** | **内存 limits 严重超配**：6 个 Broker 各 `limits 16Gi` 但 `requests 2Gi`，加上 NameServer/Proxy/Dashboard，项目合计 requests 17.5Gi / **limits 128Gi**；三台 32G 节点 limits 分别达 46.2 / 50.2 / **52.2 Gi**（163% / 177% / **184%**）。Broker JVM 堆实际只有 `-Xmx2048M` | 把 Broker limits 收敛到 6–8Gi 并补合理 requests；或迁到 64G 节点；同时给 NameServer / Proxy / Dashboard 补 CPU/内存 requests |
| M5 | **P1** | **未启用 ACL**：启动脚本 `init_acl_conf()` 会检查 `/etc/rocketmq/acl/plain_acl.yml`，但 Broker 的 volumes 里根本没有挂载 acl 目录；NameServer / Proxy 也无任何鉴权配置。任何能连到 `31871` / `30945` / `31337` 的客户端都可收发消息 | 挂载 `plain_acl.yml` 开启 ACL；收敛 NodePort；按 Topic 分配账号权限 |
| M6 | **P1** | **5 个工作负载全部只有 readiness（TCP 探活），无 liveness / startup**：进程假死、端口监听但业务不响应时不会自愈。已有 `broker-master-2` readiness 超时 20 次、Proxy 超时 17 次，1 个 Proxy 副本重启过 2 次 | 补 liveness（业务级探测而非仅 TCP）；排查超时与节点内存压力的关系；Proxy 补 HPA |
| M7 | **P2** | **控制台弱口令 + 明文 + 对外**：`loginRequired=true` 但 `users.properties` 以明文放在 ConfigMap，含默认账号与弱口令，且通过 NodePort `31028` 对所有节点开放 | 口令迁 Secret 并轮换、删除默认账号；Dashboard 改 ClusterIP + 网关鉴权；控制台操作留审计 |
| M8 | **P2** | 运维可观测性不足：NameServer / Proxy / Dashboard 日志走 `emptyDir`（Pod 重启即丢），Dashboard 数据目录 `/tmp`；容器未设 `securityContext`；`controller-base.conf` 属无效残留配置 | 接集中日志或加持久卷；补安全上下文；清理未使用的 controller 配置 |

---

## 5. 三者共性问题

| 维度 | 现状 | 影响 |
| --- | --- | --- |
| 资源治理 | 三个项目 **ResourceQuota / LimitRange / HPA / PDB / Ingress / 项目网关全部为 0**；仅软性反亲和，Nacos 连反亲和都没有；`topologySpreadConstraints=0` | 误扩副本可直接吃满集群；节点维护与故障无保护 |
| 节点容量 | 三台 32G 中间件节点（含 1 个 `dfr-yc` 业务 Pod）limits 46.2 / 50.2 / 52.2 Gi，对应可分配内存 28.3 Gi 的 163% / 177% / 184%；CPU limits 合计约 35 核对可分配 22.8 核 | 11-04 的 OOM 事件与 Redis 崩溃高度相关，是当前最现实的系统性风险 |
| 存储 | Redis 3 + RocketMQ 6 共 **9 块静态 local PV**，`no-provisioner` StorageClass、`Retain`、绑死节点；Nacos 改用 hostPath 但同样无卷抽象 | 节点故障后 Pod 无法漂移，需人工恢复数据；无动态供给 |
| 暴露面 | **10 个 NodePort**（Nacos 6、RocketMQ 4；Redis 0）；控制台、Raft RPC、NameServer、Proxy 均直接监听所有节点，无 TLS / 统一鉴权 | 攻击面与管理面暴露过大 |
| 凭据与权限 | Nacos 数据库口令、Dashboard 账号口令明文进 ConfigMap；项目成员与 rolebinding 全是 `admin-admin`；除 Redis 外全部使用 `default` SA | 缺最小权限与操作分账 |
| 网络隔离 | 工作空间未开 `networkIsolation`；三个项目中只有 Redis 有 1 条 NetworkPolicy，且无 `from`、egress 全放行，其余 2 个为 0 | 任意命名空间可访问中间件端口 |
| 监控告警 | Redis 崩溃 5 天、1421 次重启、AOF 持续失败均未被处理；多个组件 readiness 超时持续到检查时点 | 有采集但缺少有效告警与响应闭环 |

---

## 6. 整改清单

**当天（先止血）**
1. 核查并修复 dfr-08/09/10 三处本地 PV 目录属主（UID/GID 1001），重建 `redis-node-0`，验证 AOF 重写恢复、`node-1` 不再报 `Permission denied`；确认当前主库 `node-2` 的 775 次探针超时根因。
2. 排查 11-04 14:37 UTC dfr-08 的内存 / OOM 事件；临时下调 Broker 内存 limits 或迁移 Pod，避免再次触发。
3. 更新 Sentinel 静态配置与持久卷，使配置与实际主库一致；补一条 CrashLoopBackOff / AOF 失败告警。
   - **【11-10 补充】** 生产未启用，以上修复**无需停服窗口**，建议本周内一次性做完并顺势完成一次受控 failover 演练；同时盘点 Nacos 配置、Redis 缓存、RocketMQ Topic 中已有的压测数据，作为上线前清库依据。

**一周内（收敛高风险）**
4. 三个项目补 ResourceQuota + LimitRange；把 RocketMQ Broker limits 从 16Gi 调整到与 2G 堆相称的水平，并补齐所有容器的 CPU/内存 requests。
5. 为 Nacos 增加强制反亲和或拓扑分布约束；评估把 hostPath 换成 PVC，并把 9849 / 7848 / 9848 / 9080 等内部端口改回 ClusterIP。
6. 收敛 10 个 NodePort 到项目网关（含 TLS 与来源白名单）；把 Nacos 数据库口令、Dashboard 账号口令迁入 Secret 并轮换，删除默认账号。
7. RocketMQ 补 liveness/startup 探针与 ACL；确认 `fileReservedTime=48` 与 20Gi 是否满足业务，必要时调整保留期与容量。

**一个月内（架构性）**
8. RocketMQ 评估启用 Controller 自动选主 + 同步复制/同步刷盘，并做一次主库故障演练。
9. 拆分 Sentinel 与数据节点的故障域，做一次受控 failover 演练；把 Sentinel 运行态落到持久卷。
10. 开启工作空间网络隔离，按项目补带 `from` 白名单的 NetworkPolicy；为中间件配置专用 ServiceAccount 与分权成员。
11. 评估动态 StorageClass / 分布式存储替代 9 块本地 PV；为三类中间件建立备份与恢复演练。
12. 补齐中间件的关键指标与告警（AOF 状态、主从一致性、消息堆积、磁盘水位、消费延迟、JVM/OOM），并纳入值班响应流程。

---

## 7. 待业务 / 运维确认

| # | 问题 |
| --- | --- |
| 1 | dfr-08/09/10 上 `/home/cdf-sa/redis/local-pv` 的属主为何变成非 1001？是否有人工操作、备份脚本或目录重建？三个节点是否都需要修？ |
| 2 | 当前主库是 `redis-node-2` 已 17 天，静态 Sentinel 配置仍指向 `node-0`——是否有过计划内切换？`+tilt` 的诱因（时钟 / 负载）是否查过？ |
| 3 | Redis 关闭 TLS、从库 AOF 长期失效，业务对数据丢失的容忍度是多少？ |
| 4 | RocketMQ 的 `ASYNC_MASTER + ASYNC_FLUSH + 48h 保留`是否经过业务确认？哪些 Topic 不允许丢消息？ |
| 5 | Nacos 外置 MySQL `10.178.8.140` 的归属、HA 与备份情况？为何未登记在《生产环境部署清单》（清单止于 `.139`）？ |
| 6 | 10 个 NodePort 是长期设计还是部署期临时调试？能否收敛为 ClusterIP + 网关？ |
| 7 | 中间件主机 32G 是否接受当前 163%–184% 的 limits 超配？是否需要把中间件迁到 64G 节点或扩容？ |
| 8 | **【2026-11-10 新增，压测身份确认后】** 这三个中间件是否计划由压测与未来生产**共用**？若是，压测写入的 Nacos 配置、Redis 缓存、RocketMQ Topic 是否需要在启用生产前清理或隔离？压测流量是否允许落到 `ns-dfrhn-prod` 之外的同一 Nacos 实例？ |
| 9 | **【2026-11-10 新增】** 压测环境的容量上限（Pod 数 / 内存 limits / 带宽）是否有约束？11-04 14:37–14:41 UTC 集群级内存事件是否与压测峰值重合？ |

---

## 附录：检查口径与数据来源

| 维度 | 数据来源 |
| --- | --- |
| 工作负载 | StatefulSet / Deployment 完整 spec（副本、镜像、env、resources、probes、securityContext、affinity、nodeSelector、volumeMounts、volumes、volumeClaimTemplates、lifecycle） |
| 网络与存储 | Service（type / ports / nodePort / selector）、ConfigMap、**PVC → PV → nodeAffinity 链路**、StorageClass、NetworkPolicy、ServiceAccount、RoleBinding |
| 运行状态 | Pod status（phase / QoS / restartCount / containerState / lastState）、Events（reason / count / first / last / message）、容器日志（仅用于确证主从切换、AOF 报错、鉴权参数、Broker 角色） |
| 配置内容 | 启动脚本与配置文件全文（`mq-server-start.sh`、`broker-base.conf`、`proxy.json`、`redis.conf`、`sentinel.conf`、探针脚本） |
| 敏感信息 | Secret **仅读取键名**；ConfigMap 中的口令值一律脱敏、不复述、不写入本报告 |

> 本检查基于 2026-11-09 23:45 采集的配置快照 + 2026-11-10 00:00 前后的只读日志复核。事件 `count` 为 Kubernetes 聚合值，会随时间变化；日志时间统一按 UTC 表述。全文为只读巡检结论，**不含任何登录凭据，也未对生产环境执行变更**。
