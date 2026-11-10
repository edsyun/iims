# prod 工作空间上线前阻断项清单（Go / No-Go）

- **编制时间**：2026-11-10（GMT+8）
- **触发**：业务方确认 **`dfr-yc` 是压测环境，项目生产尚未启用**
- **适用范围**：KubeSphere `prod` 工作空间下 5 个项目（`nacos` / `redis` / `rocketmq` / `dfr` / `dfr-yc`），KubeSphere v3.3.2 / K8s v1.25.16，10 节点 / 8 worker，worker 可分配 371.3 Gi / 60.8 核
- **依据**：[全景报告](./prod-workspace-config-audit-2026-11-09.md)（11-09）、[中间件专项](./prod-middleware-audit-2026-11-10.md)、[dfr / dfr-yc 专项](./prod-dfr-audit-2026-11-10.md)；三份报告均已按本次确认做了结论校准
- **方式**：全部结论来自只读接口巡检，**未对生产环境执行任何变更**；文档不含任何凭据与口令值

---

## 1. 一句话结论

**当前不具备启用条件，但这是整改成本最低的窗口。** 由于尚无线上流量，重建 PV、切换主从、改数据源、补配额、做故障演练都无需申请停服窗口。真正拦住上线的不是「服务挂了」，而是 **压测与未来生产共用了数据面和中间件**——且压测已写入近一个月数据。建议把全部整改集中在启用前的这一段窗口内完成，而不是等启用后再补。

| 维度 | 现状 | 启用前目标 |
| --- | --- | --- |
| 环境边界 | 压测项目 `dfr-yc` 在 `prod` 工作空间内，与生产共用 MySQL / Doris / 日志 / Nacos / Redis / RocketMQ / 图片目录 | 压测独立工作空间 + 独立数据源，生产库网段对压测不可达 |
| 数据 | 生产库中已有压测写入，且 `ENCRYPT_KEY` 口径不一致 | 盘点、清理或隔离，正式生产侧抽样读取通过 |
| 中间件 | Redis 2/3 可用且从库 AOF 失效；Nacos hostPath 单点；RocketMQ 不能自动切主 | 3/3 可用、持久化可验证、有故障演练记录 |
| 稳定性 | `dfr-yc` 21 个 `exit 137`；中间件节点 limits 超配 163%–184% | 无 OOM、节点 limits ≤ 可分配量、有告警闭环 |
| 安全 | 2 处明文口令、14 个 NodePort、网络隔离未开、全量 admin | 口令入 Secret、内部端口不对外、白名单生效 |

---

## 2. 定性变化对照（本次确认带来的修订）

| 原判断 | 校准后 | 优先级变化 |
| --- | --- | --- |
| `dfr` 18 个服务 `replicas=0` →「生产完全不可用」 | **撤销**：这是**尚未启用**的正式生产骨架，属预期状态 | P0 → 保留为待启用基线，仅清理 2 个悬空 NodePort |
| `dfr-yc` 21 个 `exit 137` →「线上持续事故」 | **改判**：压测环境自身不稳定，导致**压测结论失真**，且挤压共用集群中间件 | 仍为最高，但理由改为「压测有效性 + 共用集群冲击」 |
| 「疑似压测环境写生产库」 | **确认**：自 10-13 起持续近一个月直写生产 MySQL `.128–130` / Doris `.134–136` / 日志服务 | 待确认 → **最高优先级阻断项** |
| `-pt` / `profiles=test` / `1.0.0-Beta` / `dfr-api-test` →「prod 里出现非生产标识」 | 在压测身份下**不再算配置错误**；根因是压测项目放错了工作空间 | 转为环境规划项 |
| Redis 崩溃、资源超配、明文口令等 | 由「生产缺陷」统一改称「**上线前阻断项**」 | 优先级不变，但可无窗口约束地修复 |

---

## 3. Go / No-Go 阻断项

> **验收标准**是判定依据，不是建议。标 **★** 的是一票否决项：任一项未完成即 No-Go。

### A. 环境隔离（根因，最高优先级）

| # | 事项 | 证据 | 验收标准 |
| --- | --- | --- | --- |
| **A1 ★** | 压测迁出 `prod` 工作空间 | `dfr-yc` 与 `dfr` 是 18 个同名服务的复制双轨，Service 端口仅差 1（18000/19000 vs 18001/19001），`app.kubernetes.io/instance` 标签分布完全一致 | 新建 `perf` 工作空间（或至少独立命名空间 + 网络隔离）；`prod` 下不再有任何压测工作负载 |
| **A2 ★** | 压测数据源逐项改指独立实例 | 两套 `db_addr`/`doris_addr`/`log_url` 完全相同；`redis_addr` 只是同集群的不同 Service 名；Nacos 同实例不同命名空间、共用同一外置 MySQL；RocketMQ 无 ACL 且 Topic 未见隔离；`dfr-yc/dfr-oss` 写生产图片目录 `/mnt/pos-update/static/images/dfr-prod/` | 按「**数据源 + 中间件 + 静态/对象存储**」三层核对：全量扫描 `dfr-yc` 的 env / ConfigMap / Secret 引用，对 `.128/.129/.130/.134/.135/.136`、`dfrhn-prod`、`dfr-prod/` **零命中**；RocketMQ Topic 加环境前缀并配 ACL |
| **A3 ★** | 生产库网段访问白名单 | `prod` 工作空间未开 `networkIsolation`；5 个项目中仅 `redis` 有 1 条 NetworkPolicy，且 ingress 无 `from`、egress 为 `{}` | 开启工作空间网络隔离，为压测项目配 egress 显式拒绝 `10.178.8.128–136`；**从压测 Pod 实测**无法连通生产 MySQL / Doris 端口 |
| **A4 ★** | 压测划独立资源池 | `dfr-yc` 74 Pod、内存 limits **260.7 Gi**（约占 worker 可分配量 70%）；11-04 14:37–14:41 UTC 业务侧 6 个 `exit 137` 与 `nacos-1` exit 137（14:37:53）、Redis BackOff（14:37:57）同窗 | 压测 Pod 不与中间件共置 dfr-08/09/10；配 ResourceQuota 限定压测总 limits；压测峰值期间中间件无 OOM |

### B. 数据清理（上线前必须回答并留档）

| # | 事项 | 证据 | 验收标准 |
| --- | --- | --- | --- |
| **B1 ★** | 生产库压测数据盘点 | `dfr-yc` 10-13 创建、181 个 ReplicaSet 迭代到 11-04、74 Pod 在跑；`db_addr`/`doris_addr`/`log_url` 指向生产 | 出具书面清单，覆盖 MySQL 业务表、Doris 表、日志索引、Redis 缓存、RocketMQ Topic、Nacos 配置、静态图片目录，标明各类数据的处置方式 |
| **B2 ★** | 清理 / 隔离执行与复核 | 同上 | 清理前有备份且可回滚；抽样查询无压测特征数据；复核结论签字留档 |
| **B3 ★** | `ENCRYPT_KEY` 口径 | `dfr-yc` 的 Secret 独有此键，`dfr-cold`/`member`/`pos`/`starfish`/`stats` 5 个服务引用，`dfr` 完全没有 | 查清用途；确保压测写入的加密字段不进生产库，或统一两侧密钥；**正式生产侧抽样读取加密字段成功** |

### C. 中间件可用性

| # | 事项 | 证据 | 验收标准 |
| --- | --- | --- | --- |
| **C1 ★** | 修复 Redis 本地 PV 属主 | `redis-node-0` CrashLoopBackOff（重启 **1421** 次、BackOff **36862** 次，11-04 起）；`node-1` 虽运行但 AOF 重写持续 `Permission denied`、增量 **15158%** | dfr-08/09/10 **三处** `/home/cdf-sa/redis/local-pv` 统一 `1001:1001` 且 `fsGroup` 生效；3/3 Ready，`node-1` 执行 `BGREWRITEAOF` 成功、日志无权限报错、AOF 文件回落 |
| **C2 ★** | Sentinel 配置与实际拓扑一致 | 实际主库 10-23 14:05 UTC 已切到 `redis-node-2`，静态 `sentinel.conf` 仍写 `node-0`；运行态存 `emptyDir`，Pod 重启即回退；三个 Sentinel 曾进入 `+tilt` | 静态 monitor 指向当前主库、运行态落持久卷；重启 Sentinel 后拓扑不回退；**受控 failover 演练通过** |
| **C3 ★** | 主库探针超时根因 | `redis-node-2` 累计 **775** 次 readiness 超时 | 连续 24h 无 readiness 超时 |
| C4 | 中间件内存超配收敛 | 三个项目 limits **146.6 Gi**，落在 dfr-08/09/10（各 28.3 Gi 可分配），占比 163% / 177% / 184%；主因是 6 个 Broker 各 16Gi limits 而实际堆只有 2G | Broker limits 调整到与 2G 堆相称；每台节点 limits ≤ 可分配量（建议 ≤ 80%）；业务 Pod 移出中间件节点 |
| C5 | Nacos 消除单点 | 3 副本共用同一 `hostPath`（subPath 全为 `data`/`logs`/`peer-finder`）、**无任何反亲和**，仅靠调度巧合分散 | 强制反亲和 / topologySpread 生效；hostPath 换 PVC；驱逐任一节点后仍 2/3 可用 |
| C6 | Nacos 外置 MySQL 归属 | `10.178.8.140:6450` 是单点，且**未登记**在《生产环境部署清单》（清单止于 `.139`） | 登记进资产台账，明确 HA 与备份方案 |
| C7 | RocketMQ 主库故障可恢复 | `ASYNC_MASTER + ASYNC_FLUSH`，**未部署 Controller**（`controller-base.conf` 为无效残留），主挂后从库只能读、不能自动提升，存在丢消息窗口 | 启用 Controller 自动选主（或形成书面人工预案）+ 主 Broker 故障演练；记录切换耗时与消息丢失情况 |
| C8 | 消息保留期与容量 | `fileReservedTime=48` 配 20Gi 本地盘，积压超两天即丢消息 | 业务书面确认，或调整保留期/容量并附测算 |
| C9 | RocketMQ 鉴权与探针 | 启动脚本检查 `/etc/rocketmq/acl/plain_acl.yml`，但 Broker volumes 根本没挂载 acl 目录；5 个工作负载只有 readiness、无 liveness | 挂载 `plain_acl.yml` 开启 ACL 并按 Topic 授权；未授权客户端实测被拒；5 个工作负载三种探针齐全 |

### D. 业务侧稳定性

| # | 事项 | 证据 | 验收标准 |
| --- | --- | --- | --- |
| **D1 ★** | 修正 JVM 堆与 limits 冲突 | `dfr-yc` 用固定 `-Xmx2048m`/`-Xmx4096m` + `MaxMetaspaceSize=512m`，**13/17 个 Java 服务「堆+Meta」≥ `limits.memory`**（如 gateway 2560Mi 对 2500Mi）；74 Pod 中 24 个重启、21 个 `exit 137` | 17 个服务全部满足 `limits ≥ 堆 + Metaspace + 512Mi`；建议直接复用 `dfr` 的 `MaxRAMPercentage` 口径；连续压测 24h 无 `exit 137` |
| D2 | `dfr` 启用基线与容量 | `dfr` 的 `-XX:MaxRAMPercentage=75.0` 是正确做法；`dfr-yc` 的 gateway 20、marketing/member/pos/product 各 10 是**压测容量** | 保留 `dfr` 的容器感知 JVM 参数不被覆盖；按真实容量重设副本数并出容量规划；勿直接沿用压测副本 |
| D3 | 配额与默认限制 | 5 个项目 `ResourceQuota` / `LimitRange` 全为 0；`dfr-pos`、`dfr-lowcode` 不写 requests 被隐式补成 limits | 5 项目全覆盖；误扩副本能被配额拒绝（实测一次） |
| D4 | 探针补齐 | 36/36 Deployment 无 `startupProbe`；`dfr-log`/`dfr-oss` 三种探针全无；`dfr-product` 最长约 150s 才判失败；`dfr-marketing` `/status` 超时 11 次 | 全部补 startupProbe；liveness 与 readiness 端点/阈值分离；滚动更新期间无误杀 |
| D5 | 解除单节点绑定 | 29 个 Deployment 用 `nodeSelector.kubernetes.io/hostname` 绑死节点，日志挂宿主 `hostPath` | 改反亲和 / topologySpread；日志改集中采集或 PVC；驱逐任一 worker 后服务仍可用 |
| D6 | 告警闭环 | Redis 连续崩溃 5 天、36862 次 BackOff 无人介入；`dfr-yc` 两波 OOM 未触发处置 | 覆盖 CrashLoopBackOff / OOMKilled / AOF 失败 / 主从不一致 / 消息堆积 / 磁盘水位 / 探针超时；注入测试告警能到达值班人并闭环 |

### E. 安全与暴露面

| # | 事项 | 证据 | 验收标准 |
| --- | --- | --- | --- |
| **E1 ★** | 明文口令治理 | `nacos-cm.mysql.password`、RocketMQ Dashboard `users.properties` 明文存 ConfigMap；Dashboard 用默认弱口令；Nacos 连接串 `useSSL=false` + `allowPublicKeyRetrieval=true` | 全量 ConfigMap 扫描无口令；迁 Secret 并轮换；删除默认账号；启用 TLS 或限定内网可信链路 |
| E2 | 收敛对外端口 | 全工作空间 **14 个 NodePort**（nacos 6、rocketmq 4、dfr 2、dfr-yc 2）；Nacos raft `9849` / 旧 raft `7848` / 控制台 `30080` / MCP `9080`、Dashboard `31028` 全对外 | 内部 RPC 端口改 ClusterIP；管理控制台走网关 + TLS + 来源白名单；集群外扫描仅剩必要业务入口 |
| E3 | RBAC 与 ServiceAccount | 5 个项目成员**全是 admin**；所有工作负载用 `default` SA | 按角色配成员、专用 SA；无全量 admin 绑定 |
| E4 | gateway 安全上下文 | `dfr-gateway`（20 副本、对外 19001）是唯一 `runAsNonRoot:false` + `readOnlyRootFilesystem:false`，其余 16 个 Java 服务均已加固 | 对齐为 `runAsNonRoot=true` + 只读根文件系统，或有书面豁免与补偿控制 |
| E5 | 悬空入口 | `dfr` 的 18000/19000 两个 NodePort 无后端，与 18001/19001 仅差 1，易误连 | 关闭或移除；启用前留一次外部 nginx / 负载均衡上游核对记录 |

---

## 4. 上线前建议完成（不单独阻断，但建议同窗口做掉）

现在没有线上流量，**下面这些在有流量后都要排期停服，趁现在做最划算**：

1. 关键服务补 HPA 与 PDB；启用项目网关 / Ingress 统一入口（含 TLS、灰度、限流）。
2. 评估动态 StorageClass / 分布式存储替代 9 块本地 PV；为 Nacos / Redis / RocketMQ 建立备份与恢复演练。
3. 拆分 Sentinel 与数据节点的故障域；把 11-04 的集群级内存事件做一次完整复盘（拉节点内存曲线与 OOM Killer 日志）。
4. 统一镜像仓库路径、tag、`app_version`、环境标签，补项目别名与描述；压测侧的 `test` / `Beta` 标记保留但须明确标注归属。
5. 为 `dfr` 的两个悬空 NodePort 与 `dfr-yc` 的入口建立一份「端口—环境—上游」对照表，避免启用时接错。

## 5. 可延后（上线后再迭代）

HPA 参数精调、多集群容灾、成本与节点规格优化、细粒度 Topic 权限模型、日志平台深度治理。

---

## 6. 建议执行顺序

由于无线上流量，**第 1 阶段各条可完全并行，不必串行等窗口**。

| 阶段 | 内容 | 出口条件 |
| --- | --- | --- |
| **第 1 阶段（本周）** | A1–A4 环境隔离、B1 数据盘点、C1–C4 止血与超配、D1 JVM 参数、E1 口令轮换 | 压测已不触碰生产库；Redis 3/3；节点不再超配 |
| **第 2 阶段（次周）** | B2/B3 清理复核、C5–C9 架构项、D2–D6、E2–E5 | 全部 ★ 项验收通过；完成至少一次 Redis failover + 一次 Broker 故障演练 |
| **第 3 阶段（启用前一周）** | 变更冻结 → 全量回归 → 在**隔离后的独立环境**重跑一轮完整压测 → Go/No-Go 评审 | 压测结论可信（无 OOM 干扰）、签字单全 Yes |

> 特别提醒：**第 3 阶段的压测必须在隔离完成后重跑**。此前 `dfr-yc` 在压测期间反复 `exit 137`，且共用生产库与中间件，已有的压测数据不宜作为上线容量依据。

---

## 7. 待业务 / 运维决策

| # | 决策项 | 影响 |
| --- | --- | --- |
| 1 | 生产启用计划日期 | 倒排全部整改窗口 |
| 2 | 生产库中压测数据的处置方式：清库 / 标记隔离 / 整库重建 | 决定 B2 方案与是否需要停机 |
| 3 | 压测是否在生产启用后继续运行？是否新建 `perf` 工作空间？ | 决定 A1 的目标形态 |
| 4 | `ENCRYPT_KEY` 用途及压测写入字段范围 | 决定 B3 |
| 5 | Nacos 外置 MySQL `.140` 的归属、HA 与备份 | 决定 C6 |
| 6 | RocketMQ 异步复制 + 48h 保留期是否经业务确认，哪些 Topic 不允许丢消息 | 决定 C7 / C8 |
| 7 | 32G 中间件节点是否扩容或迁至 64G | 决定 C4 的目标值 |

---

## 8. 启用当天 Go / No-Go 签字单

| 检查项 | 判定 | 一票否决 |
| --- | --- | --- |
| A1–A4 环境隔离全部验收通过，压测对生产库实测不可达 | ☐ Yes ☐ No | ★ |
| B1–B3 数据盘点留档、清理复核通过、加密字段生产侧可读 | ☐ Yes ☐ No | ★ |
| C1–C3 Redis 3/3、AOF 可重写、Sentinel 拓扑持久且演练通过 | ☐ Yes ☐ No | ★ |
| C4–C9 中间件其余阻断项完成或有书面豁免 | ☐ Yes ☐ No | — |
| D1 JVM 参数修正且连续 24h 无 `exit 137` | ☐ Yes ☐ No | ★ |
| D2–D6 配额 / 探针 / 调度 / 告警闭环 | ☐ Yes ☐ No | — |
| E1 明文口令清零、默认账号删除 | ☐ Yes ☐ No | ★ |
| E2–E5 端口收敛、RBAC、安全上下文、上游核对 | ☐ Yes ☐ No | — |
| 隔离后的独立环境已完成一轮完整压测，结论作为容量依据 | ☐ Yes ☐ No | ★ |
| 回滚预案与备份可恢复演练记录齐备 | ☐ Yes ☐ No | ★ |

**任一 ★ 项为 No，即判定 No-Go。**

---

## 附录：文档关系

| 文档 | 作用 | 本次校准 |
| --- | --- | --- |
| [prod 工作空间全景报告](./prod-workspace-config-audit-2026-11-09.md) | 5 个项目全景、P0/P1/P2 问题清单与证据 | §1 加校准块；§3.2 / §3.3 / §7 / §8 标注 |
| [中间件专项](./prod-middleware-audit-2026-11-10.md) | Nacos / Redis / RocketMQ 深度配置、日志、PVC→PV 链路 | §1 加校准块；§6 / §7 补充共用与容量判断 |
| [dfr / dfr-yc 专项](./prod-dfr-audit-2026-11-10.md) | 双轨时间线、JVM 核算、OOM 证据、共用库证据 | §1 / §2 / §3.1 / §3.2 / §7 / §8 标注 |
| **本文档** | 按「上线前阻断 / 建议 / 延后」重排 + 验收标准 + Go/No-Go 签字单 | 首版 |

> 三份原始报告保留巡检时的原始判断，校准内容以「【2026-11-10 校准】」块追加，便于追溯。全部文档均为只读巡检结论，**不含任何登录凭据，未对生产环境执行变更**。
