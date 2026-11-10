# prod 工作空间业务项目专项检查：dfr / dfr-yc

- **检查时间**：2026-11-10 00:11–00:30（GMT+8），对应 K8s 时间 2026-11-09 16:11 UTC 前后
- **口径澄清**：KubeSphere 里 **`prod` 是工作空间**，`dfr` 与 `dfr-yc` 是它下面的两个**项目（命名空间）**。两者是同名 18 个服务、共用同一组生产数据库，分开看会漏掉关键问题，因此按「dfr 业务项目组」一起检查
- **检查对象**：`dfr`（18 Deployment / **0 Pod**）、`dfr-yc`（18 Deployment / **74 Pod**）、各自的 Service、ConfigMap、Secret、ReplicaSet 历史、Pod 状态与事件
- **方式**：只读调用 KubeSphere / Kubernetes REST API（含 `/apis/apps/v1/.../replicasets` 发布历史）；**未对生产环境做任何变更**；口令值一律不复述、不写入文档
- **关联文档**：[prod 工作空间全景报告](./prod-workspace-config-audit-2026-11-09.md)、[中间件专项报告](./prod-middleware-audit-2026-11-10.md)、[生产环境部署清单](./production-inventory.md)

---

## 1. 结论

| 项目 | 判定 | 核心问题 |
| --- | --- | --- |
| `dfr` | **已停机的「最像生产」配置，但没被清理** | 18 个服务全部 `replicas=0`、2 个 NodePort 悬空；反而拥有更合理的容器感知 JVM 参数 |
| `dfr-yc` | **正在跑，但配置质量更差、定位不明** | 持续 OOM（21 个容器 exit 137）、13 个服务 JVM 堆上限已顶满容器内存、带 `test`/`Beta`/`-pt` 标记却连生产库 |

**结论：不合理，且比前两份报告判断的更严重。** 上一份全景报告把「dfr 停机」和「两套共用生产库」列为 P0 并留待业务确认；本轮补上了两类硬证据：

1. **正在承载全部流量的 `dfr-yc` 在持续 OOM**——这不是潜在风险，是已发生且仍在发生的事故（11-02、11-04 两波集中重启）。
2. **11-04 的内存事件是集群级的**：中间件报告里 `nacos-1` exit 137（14:37:53 UTC）、Redis 开始 BackOff（14:37:57），与本次发现的业务侧 `dfr-yc` 6 个容器 exit 137（14:39–14:41）落在同一窗口。业务与中间件超配叠加，才是那天故障的全貌。

倾向性判断（见 §2）：**`dfr` 缩容到 0 大概率是有意的切流，不是误操作**；真正的问题是切流之后，新环境带着测试标记、不同的加密密钥和更差的资源配置，继续写同一组生产数据库，且旧环境从未清理。

> **2026-11-10 结论校准（业务方已确认）**：`dfr-yc` **是压测环境**，**项目生产尚未启用**。上文「正在承载全部流量」「已发生且仍在发生的事故」是基于「在跑即生产」的推定，现予更正：
>
> - `dfr` 的 18 个空 Deployment 是**预留的正式生产骨架**，`replicas=0` 属预期状态，不构成停机事故；§7 第 7 条「清理或标注」应改为「**保留并标注为生产待启用**」，只清理两个悬空 NodePort。
> - §3.1 的 21 个 `exit 137` 不是线上事故，但**仍列为最高优先级**：被测服务在压测过程中反复重启会使压测结论失真；且 11-04 同一时间窗 `nacos-1` 被 OOM 杀掉、Redis 开始 BackOff，证明**压测已冲击共用集群的中间件**。
> - §3.2 由「疑似风险」**确认为明确的环境隔离缺口**，且是本次确认后最严重的一条：压测自 10-13 起持续近一个月直写生产 MySQL / Doris / 日志，还共用同一套 Nacos / Redis / RocketMQ 与生产图片目录。**启用生产前必须做数据盘点与清库**，否则是带着压测数据上线。
> - `-pt` / `profiles=test` / `1.0.0-Beta` / `dfr-api-test` 在「压测环境」这一身份下**不再算配置错误**，但压测项目放在 `prod` 工作空间、与生产共用数据面，仍是根因级问题。
>
> 全部问题已按「上线前阻断 / 上线前建议 / 可延后」重排，见 [prod 上线前阻断项清单](./prod-go-live-checklist-2026-11-10.md)。

---

## 2. 两套是什么关系：时间线与复制证据

| 时间（UTC） | 证据 |
| --- | --- |
| 10-09 ~ 10-12 | `dfr` 18 个 Deployment 陆续创建（镜像 `cdf-tcc/dfr-*:1.5.1-sanya`，`dfr-lowcode` 为 `1.5.2-sanya`） |
| **10-13** | `dfr-yc` 创建（首批 ReplicaSet 10-13 09:02 起），镜像改为 `dfr/*:1.5.0-pt`、`adm:1.5.0-yc-offline` |
| **10-16** | `dfr` 的 18 个服务中 **17 个在这一天做了最后一次发布**（36 个新 ReplicaSet）；此后不再有新版本，18 个 Deployment 的 `Progressing` 条件也集中更新在这一天 |
| 10-22 | `dfr` 唯一例外：`dfr-starfish` 01:46 最后一次发布。**此后 `dfr` 再无任何新 ReplicaSet；159 个历史 RS 全部 `replicas=0`** |
| 10-23 | `dfr` 最后一批 `Available` 条件更新（cold / marketing / starfish）；同期 `dfr-yc` 继续发布 |
| **10-29 ~ 11-01** | **`dfr-yc` 当前生效的 18 个 ReplicaSet 集中在这几天创建**：多数服务 10-29 10:05–10:12，`gateway` 11-01 06:54（20 副本），`member`/`pos`/`marketing` 11-01 09:40–09:45（各 10 副本）。181 个历史 RS 中**仅这 18 个为非零副本** |
| 11-04 02:04 | `dfr-yc/dfr-adm` 最后一次更新（当晚 14:37 起发生集群级内存事件，见 §3.1） |

**「复制模板」的证据**：18 个服务名称一一对应；Service NodePort 只差 1（`18000/19000` vs `18001/19001`）；连 `app.kubernetes.io/instance` 标签分布都完全一致——两套都是 `dfr-api-prod` ×16、`dfr-adm` ×1、**`dfr-api-test` ×1**（prod 工作空间里出现了 test 标签）。

> 因此「dfr 是否误操作停机」的答案倾向于：**有意切流/双轨并行**。但请在 §8 确认：切流后 `dfr-yc` 是否已被认定为正式生产？如果是，`-pt` 镜像、`test` profile、`1.0.0-Beta` 版本号与不同加密密钥都说不通；如果不是，它就不该写在 prod 工作空间、更不该连生产库。
>
> **【2026-11-10 校准】** 上述疑问已闭环：`dfr-yc` 是**压测环境**，生产尚未启用。因此这套「复制模板」的正确解读是：**`dfr` = 待启用的正式生产骨架，`dfr-yc` = 从它复制出来的压测双轨**；10-16 之后 `dfr` 停止发布、10-29～11-01 `dfr-yc` 批量扩容，符合「压测准备期」的时间线，不是误操作也不是切流。真正 unresolved 的是：复制时**只改了端口和镜像，没改数据源、中间件、静态目录与加密密钥**——这正是下面 §3.2 的根因。

---

## 3. P0 — 立即处理

### 3.1 `dfr-yc` 正在持续 OOM（配置缺陷仍在，但定性校准为「压测有效性与共用集群冲击」）

> **【2026-11-10 校准】** `dfr-yc` 是压测环境、生产未启用，故本节 21 个 `exit 137` **不是线上服务事故**。但优先级不降，理由换成两条：① 被测服务在压测期间反复重启，吞吐、延迟、稳定性的压测结论不可信，**等于这一轮压测白跑**；② 11-04 14:37–14:41 UTC 业务侧 OOM 与 `nacos-1` exit 137、Redis BackOff 同窗，说明压测的内存压力已溢出到共用集群的中间件，`dfr-yc` 260.7 Gi 内存 limits 与中间件 146.6 Gi 挤在同一批节点。修 JVM 参数仍是当天第一件事，同时要给压测划独立资源池。

**配置层面**：`dfr-yc` 把 JVM 参数从容器感知改成了固定堆。

| | `dfr`（停机） | `dfr-yc`（在跑） |
| --- | --- | --- |
| `java_opts` | `-XX:+UseContainerSupport -XX:MaxRAMPercentage=75.0 -XX:InitialRAMPercentage=50.0 -XX:+UseG1GC ...` | `-Xms2048m -Xmx2048m -Xss512k -XX:MaxMetaspaceSize=512m` |
| `java_opts_max` | `MaxRAMPercentage=75.0`、`InitialRAMPercentage=75.0` | `-Xms2048m -Xmx4096m -Xss512k -XX:MaxMetaspaceSize=512m` |

按 `JAVA_OPTS` 实际引用的 CM key 逐个核对 17 个 Java 服务（`dfr-adm` 是 nginx，无 JAVA_OPTS）：**13 个服务的「堆上限 + Metaspace 上限」已 ≥ 容器 `limits.memory`**，还没算 `-Xss512k × 线程数`、直接内存、GC 与容器开销。

| 服务 | 参数来源 | 堆+Meta | limits | 余量 | 服务 | 参数来源 | 堆+Meta | limits | 余量 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `dfr-bus` | java_opts | 2560Mi | 2500Mi | **-60** | `dfr-marketing` | java_opts_max | 4608Mi | 4500Mi | **-108** |
| `dfr-cold` | java_opts | 2560Mi | 2Gi | **-512** | `dfr-member` | java_opts_max | 4608Mi | 4500Mi | **-108** |
| `dfr-gateway` | java_opts | 2560Mi | 2500Mi | **-60** | `dfr-pos` | java_opts_max | 4608Mi | 4500Mi | **-108** |
| `dfr-log` | java_opts | 2560Mi | 2500Mi | **-60** | `dfr-product` | java_opts | 2560Mi | 4500Mi | 1940 |
| `dfr-lowcode` | java_opts | 2560Mi | 2Gi | **-512** | `dfr-base` | java_opts | 2560Mi | 4Gi | 1536 |
| `dfr-oss` | java_opts | 2560Mi | 2500Mi | **-60** | `dfr-job` | java_opts | 2560Mi | 4Gi | 1536 |
| `dfr-security` | java_opts | 2560Mi | 2500Mi | **-60** | `dfr-keeper` | java_opts | 2560Mi | 4Gi | 1536 |
| `dfr-starfish` | java_opts | 2560Mi | 2500Mi | **-60** | | | | | |
| `dfr-stats` | java_opts | 2560Mi | 2Gi | **-512** | | | | | |
| `dfr-wss` | java_opts | 2560Mi | 2500Mi | **-60** | | | | | |

**运行层面**（74 个 Pod 中 24 个有重启、合计 39 次，终止原因 `Error exit=137` 占 21 个、`143` 占 2 个、`1` 占 1 个）：

- **11-02 11:15–11:24 UTC：15 个容器几乎同时 exit 137，全部是 `dfr-gateway` 的副本**（20 副本中的 15 个，分布在 dfr-03/04/05/06/07）。
- **11-04 14:39–14:41 UTC：又有 6 个 exit 137 + 2 个 143**，涉及 gateway、pos、member、wss、base，**集中在 dfr-03**；与 `nacos-1` exit 137（14:37:53）、Redis BackOff（14:37:57）相隔仅 1–3 分钟。
- 另有 `dfr-marketing` readiness `/status` 超时 11 次（11-02 起持续到 11-09），`dfr-bus` 10-29 有 1 次 exit 1。

`exit 137` 表示进程被 SIGKILL，生产环境最常见原因是 cgroup OOM；配置上「堆+Metaspace 无余量」与运行上「成批 OOMKilled」互为印证。

**更值得追的一条线索**：`dfr-yc` 当前生效的 `gateway` ReplicaSet 创建于 **11-01 06:54**，`member`/`pos`/`marketing` 创建于 **11-01 09:40–09:45**；而第一波 OOM 发生在 **11-02 11:15–11:24**，相隔不到 30 小时，且被杀的正是这批新版本的高副本服务。建议优先比对 10-29～11-01 这批发布与前一批的 JVM 参数、limits 和镜像差异。11-02 那种跨 5 个节点、20 副本中的 15 个同时被杀，更像**集群级内存压力叠加批量发布**，不宜只归因为单个 Pod 的堆设置。

**建议**：当天把 `dfr-yc` 的 `java_opts` / `java_opts_max` 改回 `MaxRAMPercentage` 口径（可直接复用 `dfr` 的写法），或同步上调对应服务的 `limits.memory` 并保证 ≥ 堆 + Metaspace + 至少 512Mi 余量；同时排查 11-02、11-04 两波事件的节点内存曲线与 OOM Killer 日志。

### 3.2 两套共用生产数据库，且数据口径不一致（风险上调）

`dfr-config` 16 个键中，**以下 4 项完全相同**：`db_addr`（MySQL `10.178.8.128:6450, .129, .130`）、`doris_addr`（`10.178.8.134:30030, .135, .136`）、`log_url`（`log-svc.dfrhn-prod...`）、`profiles=prod`。Nacos 配置隔离（`ns-dfrhn-prod` vs `ns-dfryc-prod`）**隔离不了数据面**。

本轮新增的三条证据让风险从「疑似」变成「明确」：

1. **`dfr-yc` 独有 `ENCRYPT_KEY`**：Secret 多这一个键，`dfr-cold`/`member`/`pos`/`starfish`/`stats` 5 个服务通过 env 引用；`dfr` 完全没有。若它用于字段级加解密，两套应用读写同一个生产库会出现**加解密口径不一致**（待 §8 确认用途）。
2. **`dfr-yc/dfr-oss` 挂载的是 `/mnt/pos-update/static/images/dfr-prod/`**——即已停机的 `dfr` 项目的图片目录；而 `dfr-yc/dfr-adm` 用的是 `dfr-yc-prod`。**静态资源目录混用**。
3. **`dfr-adm` 在两套里都硬编码 `profiles=test`、`version=1.0.0-Beta`**（不走 ConfigMap），叠加 `dfr-yc` 全量 `-pt` 镜像、`-yc-offline` 后台镜像、`dfr-api-test` 标签——prod 工作空间里跑着明确的非生产标识。

其余差异：`redis_addr` 口径不同（`redis.redis.svc` vs `redis-headless.redis.svc`）、`nacos_config_username` 不同（`dfrhn-prod` vs `nacos`）、JVM 参数不同（§3.1）、`dfr-log`/`dfr-product` 引用的 JAVA_OPTS key 在两套件中不一致（配置漂移）。

**建议**：先确认 `dfr-yc` 定位；若非生产，立即改指独立库/日志/静态目录或在网络层禁止访问生产库网段，并迁出 prod 工作空间；若已作为生产，则必须统一镜像仓库与版本口径、`ENCRYPT_KEY`、Nacos 账号与 Redis 地址，并清理 `test`/`Beta` 标记。

**【2026-11-10 校准】** 定位已确认是压测环境，上句左侧分支即为应执行方案，且**这是当前唯一真正的 P0**。补充三点在此前「疑似」阶段未展开的：

1. **数据污染已经发生，不是可能性**。`dfr-yc` 10-13 创建、74 个 Pod 在跑、181 个 ReplicaSet 迭代到 11-04，生产库里已有近一个月的压测写入。上线前必须做一次数据盘点（MySQL 业务表、Doris 表、日志索引），明确「哪些是压测数据、清库还是按租户/标记隔离」，并留存盘点结论。
2. **`ENCRYPT_KEY` 口径不一致会制造不可读脏数据**。压测独有的密钥写进同一张表后，待启用的 `dfr`（无此密钥）读到的是密文不一致的字段。要么上线前统一密钥口径，要么确保被隔离的数据根本不进生产库。
3. **共用范围比「数据库」更广**：同一 Nacos 实例/外置 MySQL、同一 Redis Sentinel、无 ACL 的 RocketMQ、生产图片目录。Nacos 命名空间只隔离了配置，不隔离存储；RocketMQ 若 Topic 同名，压测消息会被未来生产消费。建议按「数据源 + 中间件 + 对象/静态存储」三层逐一隔离，而不是只改 `db_addr`。

`-pt` / `test` / `Beta` / `dfr-api-test` 在压测身份下不再算错误，但**压测项目放在 `prod` 工作空间**这一条仍是根因：建议在 KubeSphere 建独立 `perf` 工作空间（或至少独立命名空间 + 网络隔离），从平台层杜绝复制模板时漏改数据源。

---

## 4. P1 — 高风险配置缺陷

| # | 问题 | 证据 | 建议 |
| --- | --- | --- | --- |
| 4.1 | **无 startupProbe，探针端点设计不合理** | 两套 **36/36 个 Deployment 都没有 startupProbe**；`dfr-log`、`dfr-oss` 三种探针**全无**；多数服务 readiness 与 liveness 都打同一个 `/status`（liveness 初始延迟 60–90s），无法区分「启动慢」与「已假死」；`dfr-product` 探针 `timeout=30s / period=30s / failureThreshold=5`，最长约 150s 才判定失败 | 补 startupProbe 替代超长 initialDelay；liveness 与 readiness 用不同端点/阈值；补 `dfr-log`、`dfr-oss` 探针；排查 `/status` 超时根因（与 OOM 相关） |
| 4.2 | **29 个 Deployment 绑死单节点 + hostPath 依赖** | `dfr` 17 个、`dfr-yc` 12 个用 `nodeSelector.kubernetes.io/hostname` 写死节点；`dfr-yc` 另 6 个按 `appType=B` 分组、`dfr/dfr-security` 无约束。两套的全部 18 类服务都把日志挂到宿主目录 `/mnt/pos-update/static/logs/{dfr-prod,dfr-yc-prod}/`，`dfr-adm`/`dfr-oss` 还挂图片目录 | 去掉 hostname 硬绑定，改反亲和 / topologySpreadConstraints；日志改集中采集或 PVC，去掉对特定节点目录的依赖 |
| 4.3 | **资源声明缺失 + 无配额** | `dfr-yc` 74 Pod 合计 requests **147.0 Gi** / limits **260.7 Gi**，但 CPU requests 仅 **3.00 核**、limits 22 核；`dfr-gateway`/`marketing`/`member`/`pos`/`product`/`security` 不写 CPU requests；`dfr-pos`、`dfr-lowcode` **完全不写 requests**，被 API Server 隐式补成与 limits 相同（`4500Mi`、`2Gi` / `2C`）。两个项目 ResourceQuota / LimitRange / HPA / PDB 全为 0 | 补齐全部容器的 CPU/内存 requests；为两项目设配额与 LimitRange；为 gateway 等高副本服务配 HPA 与 PDB |
| 4.4 | **对外网关的安全上下文是例外** | `dfr-gateway`（20 副本、NodePort 19001 对外）是唯一 `runAsNonRoot: false` + `readOnlyRootFilesystem: false` 的服务；其余 16 个 Java 服务均为 `runAsUser/Group=1000`、`runAsNonRoot=true`、只读根文件系统；`dfr-adm` 只有只读根文件系统 | 让 gateway 与其余服务对齐；如确需特权，写明原因并做补偿控制 |
| 4.5 | **副本数悬殊且无弹性** | `dfr-yc` 中 gateway 20、marketing/member/pos/product 各 10、security 2、其余 12 个服务各 1；全部为固定副本、无 HPA。业务 Pod 还混进了 32G 中间件节点（`dfr-lowcode` 绑 dfr-08） | 复核副本数依据（压测遗留？）；关键服务至少 2 副本 + PDB；把业务 Pod 从中间件节点移出 |
| 4.6 | **元数据与版本口径混乱** | 两套 `app_version` ConfigMap 都写 `1.5.0`，实际镜像 `1.5.1-sanya` / `1.5.2-sanya` / `1.5.0-pt`；镜像仓库路径 `cdf-tcc/dfr-*` vs `dfr/*`；两套都带 `dfr-api-test` 标签；项目无别名/描述 | 统一仓库路径、tag 与环境标签，清理 test 标记，补项目描述 |

---

## 5. P2 — 规范问题

1. **悬空的对外入口**：`dfr` 的 `adm-svc`/`gateway-svc`（NodePort 18000/19000）已无后端却仍存在；与 `dfr-yc` 的 18001/19001 仅差 1，极易误连。若 nginx 上游仍指向 18000/19000，流量会直接失败。
2. **无统一入口与隔离**：两个项目 Ingress / 项目网关 / NetworkPolicy / HPA / PDB 全为 0，全靠 4 个 NodePort；`prod` 工作空间未开网络隔离。
3. **权限与账号**：两个项目成员和 rolebinding 都是 `admin-admin`，所有工作负载用 `default` ServiceAccount，无分权与操作分账。
4. **日志与静态资源全靠 hostPath**：18 个服务共享同一宿主日志目录（无 PVC、无日志轮转配置），Pod 无法漂移；配合 §4.2 的硬绑定形成双重锁定。
5. **配置漂移**：`dfr-log`、`dfr-product` 在两套里引用不同的 JAVA_OPTS key；`dfr-yc` 的 `dfr-cold`/`member`/`pos`/`starfish`/`stats` 额外引用 `ENCRYPT_KEY`；`redis_addr`、`nacos_config_username` 口径不统一。

---

## 6. 配置中合理的部分（保留）

- **敏感信息管理规范**：`DB_PASSWORD`、`REDIS_PASSWORD`、`NACOS_CONFIG_PASSWORD`、`DORIS_PASSWORD`（及 `dfr-yc` 的 `ENCRYPT_KEY`）全部放 Secret，ConfigMap 只放地址、端口、命名空间等非敏感项——三个中间件项目里 Nacos / Dashboard 的明文口令问题在这里没有出现。
- 除 gateway 外，绝大多数容器配置了 `runAsUser/Group=1000`、`runAsNonRoot`、`readOnlyRootFilesystem`；`dfr-adm` 也开了只读根文件系统。
- 全部使用 `RollingUpdate 25%/25%`、`revisionHistoryLimit=10`、`terminationGracePeriodSeconds=30`；镜像均为私有仓库明确 tag、无 `latest`；Service selector 与 Pod 标签匹配正确。
- **`dfr` 的容器感知 JVM 参数（`-XX:MaxRAMPercentage=75.0` + `-XX:+ExitOnOutOfMemoryError`）本身是正确的容器化实践**——遗憾的是这套配置随项目一起停机了，在跑的 `dfr-yc` 反而改成了固定堆。
- `cold` / `marketing` / `product` / `security` / `starfish` 这 5 个服务 readiness 用 HTTP `/status`、liveness 用 TCP，能避免业务抖动时被误杀，是较合理的探针分工（其余服务两者都打 `/status`）。

---

## 7. 整改清单

**当天**
1. 修 `dfr-yc` 的 JVM 堆参数（改回 `MaxRAMPercentage` 或上调 limits，确保 ≥ 堆 + Metaspace + 512Mi 余量），优先处理 gateway、pos、member、marketing、cold、stats、lowcode。
2. 拉齐 11-02 11:15–11:24、11-04 14:37–14:41 两个时间窗的节点内存曲线与 OOM Killer 日志，确认是否存在集群级内存事件；把 11-04 与中间件故障合并复盘。
3. ~~确认 `dfr-yc` 的定位（生产 / 压测 / 验证）与 `ENCRYPT_KEY` 用途；在此之前评估是否需要限制其对生产库的写入。~~ **【11-10 已确认为压测环境，改为】** 盘点生产 MySQL / Doris / 日志中的压测数据并确定清库或隔离方案；查清 `ENCRYPT_KEY` 用途及其写入字段；把压测数据源、中间件、图片目录改指独立实例，生产库网段加访问白名单。
4. 检查外部 nginx / 负载均衡上游是否仍指向已停机的 18000 / 19000（生产未启用，此项降为「启用前核对」）。
5. **【11-10 新增】** 给压测划独立资源池（独立命名空间 / 节点标签 + 配额上限），避免其 260.7 Gi limits 再次冲垮同一节点上的中间件。

**一周内**
5. 为两个项目补 ResourceQuota + LimitRange；补齐所有容器的 CPU/内存 requests，消除 `dfr-pos`、`dfr-lowcode` 的隐式补齐。
6. 补 startupProbe、`dfr-log`/`dfr-oss` 三类探针；收敛 `dfr-product` 过长的探针阈值；排查 `/status` 超时。
7. ~~清理或标注 `dfr`：若确认已下线，删除 18 个空 Deployment 与 2 个悬空 Service…~~ **【11-10 已确认生产未启用，改为】** `dfr` 是待启用的正式生产骨架，**保留 18 个 Deployment**，补项目别名/描述与「生产待启用」注记；仅清理或暂时关闭 2 个悬空 NodePort；把 `dfr` 的容器感知 JVM 参数（`MaxRAMPercentage`）作为启用时的基线保留，不要用 `dfr-yc` 的固定堆覆盖。
8. 统一两套的镜像仓库路径、版本标签、`app_version`、环境标签；清理 `dfr-api-test` 与 `profiles=test` / `1.0.0-Beta`。

**一个月内**
9. 去掉 29 处 hostname 硬绑定，改反亲和 / topologySpreadConstraints；日志改集中采集或 PVC，业务 Pod 退出中间件节点。
10. 为 gateway 等关键服务对齐安全上下文、补 HPA 与 PDB；启用项目网关或 Ingress 收敛 4 个 NodePort（含 TLS）。
11. 开启工作空间网络隔离，按项目补 NetworkPolicy（含生产库访问白名单）；按角色配置项目成员与专用 ServiceAccount。
12. 建立业务侧 OOM / 探针超时 / 消费延迟告警，并把「双轨环境与生产库连通关系」纳入变更评审。

---

## 8. 待确认

> **【2026-11-10 闭环】** 第 1、3、5 条已确认：`dfr-yc` = 压测环境；高副本数 = 压测容量而非生产规划；`dfr` = 尚未启用的正式生产，不删。第 2、6 条因此从「是否」变成「**已造成影响，如何清理**」。

| # | 问题 | 状态 |
| --- | --- | --- |
| 1 | `dfr-yc` 已是正式生产，还是压测/验证环境？ | ✅ 压测环境；`-pt` / `-yc` / `test` / `Beta` 标记属预期 |
| 2 | `ENCRYPT_KEY` 的具体用途？两套加密口径不同却共用生产库，是否已有数据不一致？ | ⬆️ **升为必答**：需盘点压测写入的加密字段并确定清理或统一密钥 |
| 3 | gateway 20、marketing/member/pos/product 各 10 的副本数是生产容量规划还是压测遗留？ | ✅ 压测容量；启用生产时须按真实容量重设，勿直接沿用 |
| 4 | 11-02 / 11-04 两波 OOM 是否有对应的发布或压测动作？固定堆是哪次变更引入的？ | 待确认（影响压测结论有效性） |
| 5 | `dfr` 是否确认永久下线？外部入口指向哪一组端口？ | ✅ 不删，保留为待启用生产；启用前核对 nginx 上游 |
| 6 | `dfr-yc/dfr-oss` 写 `dfr-prod` 图片目录是否有意？ | ⬆️ **升为必答**：需隔离静态资源并盘点已写入文件 |
| 7 | `redis_addr`、`nacos_config_username`、`JAVA_OPTS` key 差异是有意还是复制遗漏？ | 待确认（复制模板时的配置漂移） |
| 8 | **【新增】** 生产 MySQL / Doris / 日志中的压测数据如何处置？清库、标记隔离还是重建？ | **待决策，上线前必须完成** |
| 9 | **【新增】** 压测是否在生产启用后继续运行？是否新建 `perf` 工作空间并从平台层隔离？ | **待决策，环境规划根因** |
| 10 | **【新增】** 正式启用计划时间？据此倒排整改窗口 | 待确认 |

---

## 附录：检查口径与数据来源

| 维度 | 数据来源 |
| --- | --- |
| 工作负载 | 两套共 36 个 Deployment 完整 spec（副本、镜像、env / envFrom、resources、三种探针、securityContext、nodeSelector、affinity、volumes、strategy）与 status（conditions 时间戳） |
| 发布历史 | Kubernetes `/apis/apps/v1/namespaces/{ns}/replicasets`（`dfr` 159 个、`dfr-yc` 181 个），用于还原切流时间线 |
| 配置与密钥 | `dfr-config` 16 个键逐键对比、`dfr-secret` **仅读取键名**；口令与密钥值不落盘、不复述、不写入本报告 |
| 网络 / 权限 | Service（type / ports / nodePort / selector）、Ingress、NetworkPolicy、ResourceQuota、LimitRange、ServiceAccount、RoleBinding、项目成员 |
| 运行状态 | 74 个 Pod 的 status（QoS、restartCount、lastState.terminated.exitCode / finishedAt、nodeName）、Events |
| JVM 核算 | `JAVA_OPTS` 的 ConfigMap key 引用关系 + `java_opts` / `java_opts_max` 中的 `-Xmx`、`-XX:MaxMetaspaceSize` 与容器 `limits.memory` 逐服务比对 |

> 本检查基于 2026-11-09 23:45 采集的配置快照 + 2026-11-10 00:11 后的只读复核。时间统一按 UTC 表述；`exit 137` 表示进程被 SIGKILL，通常（但不仅限于）cgroup OOM。全文为只读巡检结论，**不含任何登录凭据，也未对生产环境执行变更**。
