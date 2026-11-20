# RocketMQ 运维巡检 —— 现场事实与功能规划（评审稿 v0.3）

- 日期：2026-11-09（v0.3 修订于 2026-11-10）
- 状态：**评审稿 v0.3，待评审，未排期实现**（§9 的工期为评审通过后的估算，不代表已排期）
- 现场来源：
  1. KubeSphere 控制台 `http://10.178.8.113:30880/prod/clusters/default/projects/rocketmq/overview`
     及同源 `ks-apiserver` 只读 API（登录态由 `.env` 提供，**凭据不入库、不进本文**）；
     核对时间 22:19–22:30、22:34–22:41
  2. **用户提供的 6 份完整部署 YAML**（ConfigMap `rocketmq-server-config`、Deployment ×2、
     StatefulSet ×3），22:36 收到并逐条比对，与 API 读取结果一致
  3. **2026-11-10 用户确认生产约束：SSH 凭据不可得**——dfr-08/09/10 无法申请 SSH
     用户名/口令，主机侧一切取数只能走 iims-agent 通道（§5 车道 B2/B3 据此重构为 B2′/B3′）
- 关联文档：[Flink CDC 巡检方案](2026-11-08-flink-cdc-monitoring-design.md)、
  [Flink CDC 实施计划](2026-11-08-flink-cdc-implementation-plan.md)、
  [生产环境部署清单](../reference/other/production-inventory.md)、[仓库约定](../../AGENTS.md)
- 立项背景：资产表 §2 明确「nacos / RocketMQ / Redis 深度巡检另行立项」，
  Flink CDC 是上一条数据链路，RocketMQ 是下一条
- **修订记录**
  - **2026-11-10（v0.3）：SSH 凭据不可得 → 取数车道重构，同批并入评审修正。**
    ① **B2 改 B2′「agent 通道 PV 指标采集」**：宿主机 `stat`/`df`/`du` 改由 iims-agent 心跳指令段
    下发（R15b 复用现有主机 OS 指标，R15a 需新增 rocketmq 指令段，三条实现红线见 §6.2；
    P0 前先人工取证拿基线，§5.1 第 4 步）；② **B3 改 B3′「apiserver pod/exec + 只读 mqadmin
    白名单」**：用 A 面同一套凭据走 pod/exec WebSocket（k8s 1.25 支持 `v4.channel.k8s.io`），
    §5.1 新增第 8 步前置验证；③ §6 主机行从「SSH OS 指标」改「agent 方式」
    （`host_assets.collection_method='agent'`）；④ R20 协议级探测挪 P1 与 R8 同批
    （P0 只做四端口 TCP + 31028 HTTP，31871 的 remoting 编码器 P0 不交付）；
    ⑤ `broker_groups` 配置不再存预期 Pod 名与节点（J8 拓扑每轮现算，只存预期形状）；
    ⑥ J2 的 Dashboard「视图不完整」机理改写（ClusterIP 后是 3 个 NS endpoint，真风险是
    长连接钉单 Pod + 可能命中路由缺失的 NS）；⑦ B1 白名单升级为 **(method, path) 二元组**；
    ⑧ R14 改「消费位点 vs broker 最小位点（underlayValue）」口径；
    ⑨ 阈值改 Flink 同构「字面量一处、import 引用」并登记 per-metric 上限与时序白名单；
    ⑩ §6 新增「执行器/调度器集成」行；⑪ 报告兼容断言真实落点为 `tests/test_report_flink.py`；
    ⑫ §10 取消 SSH 只读账号、新增第 13 条（agent 安装状态与 `IIMS_AGENT_CMD_TIMEOUT` 调大）。
  - 22:41：用户确认「IIMS 服务端与 K8s 节点**同一网段、但在集群外**」→ B 面从
    「SSH + `kubectl exec` 唯一通道」改为「NodePort 直连为主、SSH 补缺」。
  - 22:36 后：根据用户提供的 YAML **修正 3 处上一版说法**（软反亲和、Dashboard 用户数据、
    三 NameServer 逐个探的可行性），并补充 broker 分组规则、broker 无 Service、
    store/logs 共享 PV 等 8 项新事实。修正明细见 §2 开头。
  - 23:20：**按评审意见 A+B 类修订，升为评审稿 v0.2**。A1 PV「独立文件系统」假设降级为待实测、
    R15 拆两路判据；A2 A 面认证列为 P0 第 1 号验证项 + apiserver 备选；A3 R20 默认判黄、
    红档按 Q9 配置化；A4 补齐「采集失败」在定时车道 → 轮次判定的裸指标契约；B1 单源标注映射到
    现有 verdict 契约（不新增 confidence）；B2 R6 拆 R6a/R6b 两个独立 verdict；B3 §6 代码落点
    改为真实路径与真实签名；B4 B1 强制 GET + 显式路径白名单；B5 安全整改移出 P0 关键路径；
    B6 §5.1 补 30945/31337 协议探测前置验证。

---

## 1. 已核实的现场事实（不是推断）

| 项 | 现场值 | 证据 |
| --- | --- | --- |
| 平台 | KubeSphere **3.4.1** / Kubernetes **v1.25.16** | `/kapis/version` |
| 位置 | 企业空间 `prod` / 集群 `default` / 项目（namespace）`rocketmq` | 概览页、namespace labels |
| 部署方式 | **Helm chart `rocketmq-12.6.0`**（`managed-by=Helm`），**无 RocketMQ Operator CRD**（`404`） | workload labels、`/apis/rocketmq.apache.org/v1alpha1` |
| 镜像 | `docker.tcc-cloud.com/apache/rocketmq:**5.5.02**`；dashboard `:2.1.0` | containers[].image |
| 版本漂移 | 全部 5 个 workload label 一律 `version=**5.4.0**` ≠ 镜像 **5.5.02** → 更可能是 **chart 模板写死 label**，不是升级残留；**以镜像 tag 为权威** | 6 份 YAML labels |
| 工作负载 | 3 StatefulSet + 2 Deployment = **12 Pod**：nameserver ×3、broker-master ×3、broker-replica-id1 ×3、proxy ×2、dashboard ×1 | `/apis/apps/v1` |
| 副本状态 | 全部 `ready = desired`，创建于 2026-10-01，**已连续运行 39 天** | workload status |
| **Broker 分组规则** | `mq-server-start.sh` 用 `MY_POD_NAME##*-` 生成 `brokerName=broker-g{0,1,2}` → **同尾号的 master 与 replica 同名成组**：`broker-g0`=master-0+replica-0、`g1`=master-1+replica-1、`g2`=master-2+replica-2；组内 `brokerId=0/ASYNC_MASTER`、`1/SLAVE` | ConfigMap 启动脚本 + env |
| 集群角色 | `brokerClusterName=rocketmq-helm`；`enableControllerMode` / `enableControllerInNamesrv` **均未设置** → 启动脚本固定走 `init_broker_role`、NS 固定走普通 `NamesrvStartup` | ConfigMap + 全部 workload env |
| HA 能力 | **Controller 未部署**（`controller-base.conf` 只是 chart 模板，无对应 workload）。且模板里 `controllerDLegerGroup=group1`、`controllerDLegerPeers=**仅 n0**` → **即使日后启用 Controller 也是单点，不构成高可用** | ConfigMap + workload 清单 |
| 启动脚本风险 | `init_broker_role` 只在 role 精确等于 `SLAVE`/`SYNC_MASTER` 时沿用，其余一律回落 `ASYNC_MASTER`；`brokerRole` 值写错会**静默变主**（双主风险） | `mq-server-start.sh` |
| 容器端口 | broker 10909(vip)/10911(main)/10912(ha)；nameserver 9876；proxy 8080(remoting)/8081(gRPC)；dashboard 8082 | container ports |
| Service 精确映射 | `rocketmq-dashboard` 8082 → **NodePort 31028**；`rocketmq-nameserver` 9876 → **NodePort 31871**（ClusterIP `10.233.27.123`）+ headless `ClusterIP: None`；`rocketmq-proxy` 8080 → **30945**、8081(gRPC) → **31337**；**无 Ingress、无 externalIPs** | `/api/v1/.../services` |
| **Broker 无 Service** | 两个 broker StatefulSet 的 `serviceName: ''`，Service 列表里**没有任何 broker Service** → broker 只能通过 Pod IP 直连 | YAML + Service 列表 |
| 存储 | 6 × **20Gi 静态本地 PV**（`sc=rocketmq-sc`，RWO，`Retain`，均 Bound）：`rocketmq-pv-dfr-08-1/-2`、`dfr-09-1/-2`、`dfr-10-1/-2` | `/api/v1/persistentvolumes` |
| **PV 宿主机路径（v0.2 修正）** | `spec.local.path=/home/cdf-sa/rocketmq/local-pv-{1,2}`，`nodeAffinity` 绑死 `dfr-08/09/10`。**只证明是「宿主机目录路径」，不证明是独立挂载的文件系统**：目录型 local PV 常与根分区共用一个 FS，此时 `df -h <path>` 返回的是整块 300G 分区使用率，而 20Gi 只是 PVC 的调度声明、**运行时没有容量隔离** → **是否独立 FS 必须 §5.1 第 4 步实测判定** | PV `spec.local` |
| **PV 内部目录** | `/home/rocketmq/store` 与 `/home/rocketmq/logs` 是同一块 PVC 的两个 `subPath`（`rocketmq-broker/store`、`rocketmq-broker/logs`）→ **消息与日志共享 20Gi**；`fileReservedTime=48` 只清 commitLog，**日志不受保留期约束，会持续吃盘** | broker `volumeMounts` |
| 节点分布 | 实测 `broker-g0`：master@dfr-09 / replica@dfr-08；`g1`：master@dfr-08 / replica@dfr-10；`g2`：master@dfr-10 / replica@dfr-09 —— **3 组主从均跨节点**；NS 三节点各一；proxy 只在 dfr-09/10；dashboard 在 dfr-10 | Pod `spec.nodeName` |
| **调度约束** | `podAntiAffinity` 全是 **`preferredDuringSchedulingIgnoredDuringExecution` weight=5（软反亲和）**，不是 required；`nodeSelector: dfr.io/role=middleware`。→ 上面的跨节点分布只是**此刻恰好合规**，不是调度保证；node label 丢失会直接 Pending | 全部 workload YAML |
| **网络分层** | 节点网段 `10.178.8.x`；**Pod CIDR `10.233.x.x`**（broker Pod IP 实测 `10.233.89/110/115.*`）；`broker-base.conf` **无 `brokerIP1`** → broker 向 NS 注册 Pod IP | Pod `status.podIP` + ConfigMap |
| **NS 地址口径不一致** | broker/proxy 的 `NAMESRV_ADDR` 是 **3 个 headless DNS**（`rocketmq-nameserver-0/1/2...svc:9876`）；Dashboard 的 `-Drocketmq.namesrv.addr` 只有 **1 个 ClusterIP**（`rocketmq-nameserver.rocketmq.svc:9876`）；集群外客户端只能走 NodePort 31871 这 **1 个 VIP** | 各 workload env |
| Broker 配置 | `fileReservedTime=48`（小时）、`deleteWhen=04`、`flushDiskType=ASYNC_FLUSH`、`waitTimeMillsInSendQueue=1000`；无 `aclEnable` | `broker-base.conf` |
| `proxy.json` | 仅 `{"rocketMQClusterName":"rocketmq-helm"}` —— 无 `namesrvAddr` / 端口覆盖，proxy 靠 `NAMESRV_ADDR` 发现 NS，用默认 8080/8081 | ConfigMap |
| JVM 堆 / QoS | broker `-Xms/-Xmx 2048M`（limit 16Gi、request 2Gi）、NS/proxy 600M（limit 6Gi、request 1Gi）、dashboard `MaxHeapSize=256M`（limit 2Gi、request 512Mi）→ 全是 **Burstable**，内存 request 与 limit 差 4–8 倍 | env、resources |
| 探针 | **全部无 livenessProbe**；readiness：broker/NS/proxy 均 `tcpSocket`（initialDelay 10s、period 10s、timeout 3s、**failureThreshold 6 → 约 60s 才判 NotReady**），dashboard 为 `httpGet /` | containers |
| 优雅退出 | 各组件 `preStop: sleep 5; ./mqshutdown <role>`；broker grace 30s、proxy/NS 15s、dashboard 5s → `./mqshutdown` 相对路径 + 先睡 5s，滚动更新时可能被 SIGKILL 打断 | lifecycle |
| **NS 日志落 emptyDir** | NS 的 `/home/rocketmq/logs` 挂 `emptyDir` → **Pod 重建即丢日志**；broker 日志在 PV 上可留存 | NS `volumes` |
| 当前异常 | 一条 Warning `Unhealthy`：proxy Pod `rprnj` readiness 连续失败 16 次（`dial tcp :8080 i/o timeout`，最后 2026-11-09 13:24 UTC ≈ 北京 21:24）；另一个 proxy Pod 累计 **restarts=2**，其余 10 个 Pod 均 0 | events、containerStatuses |
| ACL | namespace 内 **Secret 数为 0**；`init_acl_conf` 仅在 `/etc/rocketmq/acl/plain_acl.yml` 存在时生效，而所有 workload 都**没挂 acl volume** → ACL 未启用 | secrets、YAML |
| **Dashboard 用户口令** | `loginRequired=true`；`users.properties` 由 ConfigMap `rocketmq-dashboard-cm` 以 **`subPath` 挂到 `/tmp/rocketmq-console/data/users.properties`**，口令**明文存 ConfigMap**；`dataPath=/tmp/rocketmq-console/data`；dashboard `securityContext: {}`（其余组件 `runAsUser=3000`） | dashboard YAML |
| 配额 | 项目配额、默认容器配额**均未设置** | 概览页、namespace spec |
| 资源水位 | `metrics.k8s.io` 与 KubeSphere monitoring API 均 **404**；概览页 CPU Top5 有数（broker-master 0.36 core、replica 0.30 core、proxy 17m、NS 12m、dashboard 5m），说明另有数据源但接口未开放 | API 探测、概览页 |
| **网络约束** | 从**办公网**对 31028/31871/30945/31337 全部超时（非拒绝），只有 30880 可达；**但用户确认 IIMS 服务端与 K8s 节点同一网段（集群外）**，NodePort 应可达 —— 属推断，**P0 必须在 IIMS 服务端实测**（§5.1） | curl 实测 + 用户确认 |
| **SSH 不可得（v0.3）** | 用户确认 2026-11-10：生产环境**拿不到 dfr-08/09/10 的 SSH 用户名/口令**，主机侧一切取数只能走 iims-agent 通道；「宿主机 SSH `df`/`du`」「SSH → `kubectl exec`」「SSH OS 指标」三条设计路径据此作废重构（§5 / §6） | 用户确认（运维约束，未再复核） |

> 校准提示 1：资产表写「RocketMQ 与 nacos/Redis 混部在 dfr-08/09/10」，现场一致；
> 但实际是 **K8s 工作负载 + 静态本地 PV**，不是宿主机进程，宿主机 9876/10911 探测不通属正常，
> 不能再按「SSH 上 `ps -ef | grep rocketmq`」设计巡检。
> 校准提示 2：「办公网不通」≠「生产网段不通」；「当前反亲和合规」≠「调度保证反亲和」。
> 这两处混淆是前两版草案的主要偏差，已在本版修正。
> 校准提示 3（v0.2 新增，评审 A1）：「`spec.local.path` 是目录」≠「有独立文件系统」；
> 「20Gi 声明」≠「运行时容量隔离」。此前把「宿主机 `df` 直接可见 6 块 20Gi PV 水位」
> 当已核实事实属证据跳跃，已在 §1 / §2 J5 / §4 R15 / §5 B2′ / §5.1 / §9 / §10 全面改正。
> 校准提示 4（v0.3 新增）：「SSH 不可得」≠「主机不可观测」——agent 通道本就是主机监控的一等
> 通道（`host_assets.collection_method='agent'`），dfr-08/09/10 登记为 agent 方式即可，也不影响
> A 面 API 与 NodePort 直连两条车道。但 **agent 外层命令超时默认 10s**
> （`iims-agent.sh` 的 `IIMS_AGENT_CMD_TIMEOUT:-10`），承载 `du`（数十秒）的三台主机必须调大
> 该值（§6.2 / §10 第 13 条），否则内层 `timeout 30` 永远先被外层杀掉。

---

## 2. 从事实推出的判断（本次头脑风暴的核心）

### 2.0 本次 YAML 带来的三处修正（先认账）

| # | 上一版说法 | 修正后 |
| --- | --- | --- |
| M1 | 「主从反亲和到位」，看起来像硬保证 | 实际是 **软反亲和 `preferred weight=5`**。当前 3 组跨节点只是此刻的调度结果，资源紧张时同组主从可落同一节点。→ R4 必须**每轮校验**，不能当一次性事实 |
| M2 | 「`dataPath` 落 `/tmp`，重启丢用户数据」 | **`users.properties` 不会丢** —— 它由 ConfigMap 以 `subPath` 挂载。真正的问题有两个：口令**明文在 ConfigMap**；`subPath` **不接收 ConfigMap 热更新**，手工改 ConfigMap 不会生效，必须靠 Helm 更新 Pod 模板的 `checksum/config` 注解触发**重建 Pod**。其余非挂载的运行时数据确实在 `/tmp` 会丢 |
| M3 | R6「3 个 NameServer 逐个可达」可从 NodePort 做到 | **做不到**。三个 NS 是 headless DNS（集群外不可解析）、Pod IP 在 `10.233.x.x`（集群外不可达），NodePort 31871 只是**一个 VIP**。→ P0 的 R6 只能做浅层，协议级三 NS 路由一致性**必须走集群内通道**（B3′ / P2 agent） |

> v0.2 追加修正（评审 A1，第 4 处）：**「宿主机 `df` 就能拿到 6 块 20Gi PV 水位」是证据跳转**。
> `spec.local.path` 只证明目录路径。若为目录型 PV，`df` 给的是宿主机根分区余量，与 20Gi 声明无关，
> 此时 R15 的「>80% 红」和「可撑 72h」都判错了对象。已拆成「`du` 对比 20Gi 声明」与
> 「`df` 看底层分区余量」两条独立判据，并把独立 FS 判定放进 §5.1 第 4 步、列进 P0 DoD。

### 2.1 判断正文

**J1｜没有自动切主，这是最大的单点，且 chart 也没准备好自动切主。**
现场是 3 组 `ASYNC_MASTER + SLAVE`（`broker-g0/1/2`），Controller 未部署、`enableControllerMode`
未设、无 DLedger、无 Operator。一台 master 挂掉，**同组从节点不会自动升主**：这组队列变成
「可读不可写」，而 K8s 侧所有 Pod 依旧 Running/Ready、Service 依旧有 endpoint。更要注意
`controllerDLegerPeers` 只有 `n0` —— **即便后续只是把 Controller 打开也仍是单点**。
报告必须把「每组 master 是否可写、主从配对是否完整、HA 连接是否正常」作为一等公民，
红灯写明「本集群无自动切换，需人工介入」。

**J2｜同网段打通了入口，但没打通 broker 数据面 —— 主路径必须是「集群内代理」。**
IIMS 服务端与节点同网段，NodePort 可达后 A / B1 / B2′ 取数不必再绕 SSH + `kubectl exec`
（B3′ 的集群内 exec 改走 apiserver，v0.3）。但要避开两个陷阱：
- broker **未设 `brokerIP1`**、**没有 Service**，向 NS 注册的是 `10.233.x.x` Pod IP。
  从 IIMS 侧以 `-n 10.178.8.113:31871` 跑 `mqadmin`，能连上 NS，但 `clusterList` /
  `consumerProgress` / `brokerStats` 需要**回连 broker**，集群外没有路由 → 超时或半截数据。
- 三个 NS 的 headless 地址在集群外既不能解析也不可达，NodePort 31871 是单 VIP（M3）。

因此 B 面分三条：
- **主：Dashboard REST（NodePort 31028）** —— Dashboard Pod **在集群内**，由它代跑 broker 交互，
  IIMS 只需 HTTP，天然绕开 Pod CIDR 隔离；纯 Python `requests` 零新依赖。
  ⚠️ 但 Dashboard 只连**一个 NS VIP**，这条要讲准（v0.3 改写）：ClusterIP 后面是 **3 个 NS
  endpoint**（每连接负载均衡），三个 broker 组又向**全部 3 个 NS** 注册路由，任一 NS 的路由表
  都应是全集——风险不在「视图不全」，而在 **①长连接可能钉在单一 NS Pod 上；②若某个 NS 路由
  缺失（恰是 R6b 要抓的故障），经 VIP 的查询可能命中它而少报 broker 数**。所以 R6a 不能只信它；
  且 Dashboard 2.1.0 的服务端**无法强制只读**（B4），IIMS 侧须自设 (method, path) 白名单。
- **主：agent 通道 PV 指标（B2′，v0.3）** —— SSH 凭据不可得，宿主机 `stat`/`df`/`du` 全部改由
  iims-agent 心跳指令段下发：`df` 看**底层分区余量**（目录型 PV 时直接复用现有主机 OS 指标），
  `du` 拆 `store`/`logs` 看**实际占用（对比 20Gi 声明）**；两者判据分开，不能互相代替
  （A1 / J5）；实现红线见 §6.2。
- **必需：B3′ apiserver pod/exec（v0.3）** —— 这是「R6b 三 NS 路由一致性」「master 可写」
  「HA 位点差」的**必需通道**，不是可有可无的兜底。SSH 没了，改用 **A 面同一套凭据**走
  kube-apiserver 的 pod/exec WebSocket（k8s 1.25 支持 `v4.channel.k8s.io`）进 NS/broker Pod
  跑只读 `mqadmin` 白名单；需 `pods/get,list` + `pods/exec create` 授权与 `websocket-client`
  依赖，§5.1 第 8 步前置验证；验证不通则 L1 协议级校验退到 P2 车道 C。
> 待实测（§5.1）：Pod 网段能否从集群外回连。**先经 A 面 API 读当前 broker Pod IP 再测**
> （11-09 实测值 `10.233.110.6`，Pod 重建后会变）。若可达（有静态路由），
> J2 的「不建议直连 mqadmin」可解除；但仍解决不了 headless DNS 解析问题。

**J3｜端口在 ≠ 服务健康，而且这套探针有 60 秒的判定盲区。**
现场无 livenessProbe；readiness 只探 TCP（dashboard 为 HTTP `/`），且 `failureThreshold=6 ×
period=10s` 意味着**连续约 60 秒异常才判 NotReady**。今晚 21:24 proxy Pod readiness 连续失败
16 次（≈160s 的 8080 不通）、另一个 proxy 重启 2 次，当前没有任何机制把它变成结论。
「探针缺失 / 阈值过宽」本身应作为配置基线巡检项，巡检自己必须用**协议层探测**而非 TCP 连通性。

**J4｜MQ 的头号风险是「静默停更」，和 Flink CDC 同构。** K8s 全绿、broker 活着，但：消费组全掉线、
积压单调上涨、DLQ 悄悄堆积、48h 保留期把未消费消息删掉导致位点丢失。必须把四条独立判据
交叉验证：**集群在 / 消息在动 / 消费跟得上 / 存储没满**，任意一条单独看都会骗人。

**J5｜容量是硬约束，但「20Gi 是不是一块盘」还没证实，取数和判据都要拆两路（v0.2 重写）。**
6 块 20Gi **静态本地 PV**（RWO、`Retain`、不能在线扩容）的 `spec.local.path` 是宿主机目录路径。
主机 OS 磁盘指标（SSH 与 agent 两通道同口径，`disk_usage` / `over_80_partitions`）
只看根分区 / 物理盘列表，覆盖不到这 6 个路径；**SSH 凭据不可得（v0.3）**，指定路径的
`stat`/`df`/`du` 改由 **agent 心跳指令段**下发（三条红线见 §6.2）——目录型 PV 时底层分区
就是根分区，可直接复用现有主机指标。关键分叉是
**`spec.local.path` 不等于独立挂载点**：
- 若是**独立 FS**：`df -hT <path>` 给出该 20Gi 分区使用率，`du -sh <path>` 给出实际占用，
  两者可互相印证；
- 若是**目录型 PV**（与根分区同一 FS，用 `stat -fc %d <path>` 与 `stat -fc %d /` 比对设备号判定）：
  `df` 返回的是**整块 300G 宿主机分区**余量，20Gi 只是调度声明、**运行时没有容量隔离** ——
  此时「>80% 红」判的是宿主机盘而不是 MQ 盘，只有 `du` 才是 MQ 实际占用。

因此 R15 拆两条独立判据：**R15a** 用 `du -sh` 拆 `store`/`logs` 与 20Gi 声明比
（日志不受 48h 清理、单调增长）；**R15b** 用 `df` 看底层分区余量与可撑时长（目录型 PV 时
直接复用主机根分区指标）。两者都进报告，阈值与处置分开写，不许用一个百分比互相代替。
代价栏还要计入 `du` 的目录读权限与 commitLog 海量小文件带来的耗时 / 超时（§5 B2′），
以及 **agent 外层命令超时默认 10s、承载 `du` 的主机必须调大 `IIMS_AGENT_CMD_TIMEOUT`**（§6.2）。

**J6｜配置基线一次采集就能发现一堆问题，性价比最高，YAML 到手后清单更长了。**
版本漂移、无配额、无 ACL、Dashboard 弱口令明文 + subPath 语义、堆 2G 配 limit 16G /
Burstable QoS、软反亲和、nodeSelector 依赖、探针缺失且阈值过宽、preStop 相对路径 + grace 偏短、
**NS 日志落 emptyDir（今天 proxy 异常的根因可能已经没证据了）**。这些不需要时序、不需要阈值，
做「与基线比对」即可，适合放 P0。安全整改项 IIMS 只报告、不代改；巡检自身凭据必须走
`secretstore`，绝不复用 Dashboard / KubeSphere 管理员口令。

**J7｜把 Dashboard 当主数据源，等于引入一个「可观测性单点」。**
Dashboard 只有 **1 副本**、无 livenessProbe、`securityContext: {}`（以镜像默认用户运行）、
`dataPath=/tmp`、`loginRequired=true`、口令明文在 ConfigMap。若把它作为 L2 唯一来源：
① Dashboard 挂了 → 全部业务指标变 `-`，绝不能静默跳过；
② 用它的账号巡检 = 把弱口令长期写进 `secretstore`；手工改口令还会因 `subPath` 不生效（M2）；
③ **Dashboard 2.1.0 的 `users.properties` 只有 admin/normal 两类角色，normal 仍可调用写接口**，
   所谓「专用只读账号」在服务端不成立，只读约束只能由 IIMS 客户端白名单实现（B4）。
**接入前确认项（P1，非 P0 关键路径）**：整改弱口令（通过 Helm 更新 `checksum/config` 触发 Pod
重建）、显式设 `runAsUser`、申请专用账号并配置 GET + 显式路径白名单。P0 只输出整改清单，
**不代改、不阻塞 P0**；整改未完成则 B1 按 Q7 退回 B3′，该备选路径须在 P0 DoD 中登记可执行。

**J8｜「静态现场事实」必须变成「每轮校验」，否则报告会过期。**
软反亲和、`nodeSelector: dfr.io/role=middleware`、`brokerName` 由 Pod 名尾号生成、
`Retain` 的静态 PV 节点绑定 —— 这些都是**可被调度/重建/人工改动改变**的：
节点 label 一丢就 Pending、同组主从可能被挤到同一节点、Pod 重建后若 PV 绑定变化会写错盘。
巡检不能把今天核对到的拓扑写死成常量，R4 / R5 要按 `broker-g0/1/2` 分组规则**动态重算**。

---

## 3. 四类失效模式与交叉验证

| 类 | 表现 | 只看 K8s 状态会怎样 | 必须补的判据 |
| --- | --- | --- | --- |
| **A. 真挂** | Pod 不 Ready / 重启 / master 进程死 | 能发现（但**从节点升不了主**这一半发现不了） | 每组 master 可写探测、主从配对、路由表 broker 数 |
| **B. 静默停更** | 消费组掉线、积压单调涨、位点不动 | **完全发现不了** | 积压绝对值 + 变化率、消费 TPS、上游是否仍在生产、DLQ 增长 |
| **C. 静默错误** | 消息被跳过、重试耗尽进死信、`%RETRY%` 堆积 | 发现不了 | DLQ / 重试 Topic 消息数、发送失败率、消费失败率 |
| **D. 集群层失效** | NS 掉一台 / 三 NS 路由不一致、proxy 端口通但不转发、NodePort 被防火墙掐断 | 看不到 | R6b 三地址逐个探（**需集群内**）、路由表覆盖 6 broker、R8 proxy 协议级探活、**四入口可达性** |

> 结论 1：关键指标同时要有**绝对阈值**与**变化率**；变化率依赖上一轮观测（`prior`），
> 没有 prior 时只判绝对值，不伪造红灯（沿用 Flink CDC 判定层口径）。
> 结论 2：**采集失败本身就是一个结论**。KubeSphere API 不通、Dashboard REST 401/超时、
> NodePort 不通、SSH 不通、`mqadmin` 超时，都不能降级成「跳过该检查项」——
> 集群整体失联时报告显示一片 `-` + `verdict=ok` 是最坏的假绿。
> **落地机制见 §6.1**：失败在定时车道落成 `lane_*_ok=0` + 错误分类裸指标，轮次判定读取后
> 必出 `fail` 或 R19 黄；「定时车道不判级」不等于「定时车道可以丢掉失败」。
> 结论 3：同网段可达后，**NodePort 可达性本身要成为巡检项**（R20）—— 但业务客户端是否经
> 这 4 个 NodePort 接入尚未确认（Q9）。**确认前 R20 只按「巡检通道可用性」判黄，不得判红、
> 不得写「业务客户端同受影响」**；红档待 Q9 结论配置化开启（A3）。
> 结论 4：**「Dashboard 显示 6 个 broker」不等于「三 NS 路由一致」**（J2 口径差异），
> 两个判据分开存为 R6a / R6b 两个独立 verdict，不许互相代替（B2）。

---

## 4. 巡检分层与指标清单（草案）

| 层 | 关注 | 采集车道 | 频率 | 影响结论 |
| --- | --- | --- | --- | --- |
| L0 存活与拓扑 | 副本基线、Pod、重启、事件、探针、节点分布、broker 分组 | A（K8s API） | 每轮 | 可直接 `fail` |
| L1 路由与 HA | NS 三地址、路由表 broker 数、3 组主从配对、HA 连接、master 可写 | B1（Dashboard）＋ **B3′（apiserver exec，必需）** | 每轮 | 可直接 `fail` |
| L2 消息面 | Topic 清单、生产/消费 TPS、积压、消费组、位点停滞、DLQ/重试 | B1 为主，B3′ 校准 | 每轮 | 积压/位点丢失直接红 |
| L3 容量与主从 | PV 用量（拆 store/logs，对比 20Gi 声明）+ 底层分区余量、可撑时长、48h 保留期、HA 位点差、堆/GC | **B2′（agent 指令段 + 主机 OS 指标）** + A + B3′ | 每轮 | 黄为主，逼近盘满转红 |
| L4 配置基线与趋势 | 镜像/label/配置漂移、ACL、配额、探针、调度约束、积压七日 P95、磁盘周增长 | A（+ 基线表） | 每日/每周 | 配置漂移黄，趋势只出建议 |

### 4.1 逐项清单（P0 候选，编号 R1–R20，含 a/b 拆分项）

| # | 检查项 | 取值方式 | 默认判据（待按业务基线校准） | 层 |
| --- | --- | --- | --- | --- |
| R1 | 5 个 workload 副本基线 | K8s API `readyReplicas/desired` | 3/3/3/2/1，任一不符即红 | L0 |
| R2 | Pod Running/Ready + restartCount | K8s API | 非 Running/Ready 红；`restartCount` 当日 +1 黄，连续增长红（「当日」基线存判定层 `state` 跨轮快照，照 `FlinkCheck.state` 口径，不另开表） | L0 |
| R3 | Warning 事件（Unhealthy/BackOff/OOMKilled/调度失败/**Pending**） | K8s events | 近 1h 新增即黄，同一对象持续 ≥3 轮红 | L0 |
| R4 | **按 `broker-g0/1/2` 动态重算** 3 组配对 + 跨节点分布 | Pod 名尾号 + `nodeName` + brokerId + `podAntiAffinity` 类型 | 组内缺 master/slave 红；同组主从落同一节点黄（软反亲和漂移）；**每轮重算，不写死常量** | L0 |
| R5 | 配置基线：无 livenessProbe、readiness 仅 TCP 且 60s 盲区、配额未设、软反亲和、`nodeSelector` label 存在、Burstable QoS、preStop/grace、NS 日志 emptyDir、ACL 未启用、镜像/label 漂移 | workload/namespace spec + ConfigMap | 与基线不符黄；`dfr.io/role=middleware` 节点 label 丢失红 | L4 |
| **R6a** | **P0 浅层 NS 就绪**（独立 verdict） | A 面：3 NS Pod Ready + NodePort 31871 VIP 路由存在性 + Dashboard broker 数=6 | 任一 NS 不 Ready 红；broker 数 ≠ 6 红。**报告必须标注「仅浅层，未做协议级一致性」，R6b 未启用时该结论保持「未覆盖」而不是「通过」** | L1 |
| **R6b** | **P1 三 NS 协议级路由一致性**（独立 verdict，B2） | B3′ 经 pod/exec 在集群内逐个连 3 个 headless 地址取路由表并比对 | 三 NS 路由表不一致红；任一地址不可达红。**P0 不产生此 verdict** | L1 |
| R7 | 3 组 master 可写 + SLAVE 在线 + HA 连接 | B3′ 集群内 `mqadmin clusterList` / brokerStats；B1 辅助 | 缺 master 或主从断链红；**文案注明无自动切主，Controller 模板本身也是单点** | L1 |
| R8 | Proxy 协议级探活（不是 TCP） | 同网段后从 IIMS 侧对 **30945(remoting)/31337(gRPC)** 发只读探测；手段由 **§5.1 第 7 步前置验证**选定 | 端口通但协议失败红（对应今晚 readiness 超时）。**实测无可用只读握手则 R8 保持 P1 并挂车道 C 前置，不得在 P0 声称「协议探活已完成」** | L1/D |
| R9 | Topic 清单与基线比对 | Dashboard `topic` 接口 | 核心 Topic 缺失红，新增未登记黄 | L2 |
| R10 | 消息积压（每 Topic/组 `diff`） | Dashboard consumer 接口（B3′ `consumerProgress` 校准） | 绝对值阈值 + **斜率**：连续 3 轮单调涨即黄，超上限红 | L2 |
| R11 | 消费组在线数与位点停滞 | Dashboard consumer 接口 | 组掉线红；上游仍在生产但位点不动红 | L2 |
| R12 | 生产/消费 TPS 与发送失败率 | Dashboard broker/topic 统计 | 消费 TPS 连续为 0 且生产 >0 红 | L2 |
| R13 | DLQ / `%RETRY%` 增长 | Dashboard topic 消息量 | 新增即黄，持续增红 | L2 |
| R14 | 48h 保留期与位点余量 | `fileReservedTime` + **消费位点 vs broker 最小位点**（Dashboard consumerProgress 已返回 `underlayValue`，位点比较即可；「最早可用消息的**时间**」Dashboard 无直接接口，不做时间口径） | 「消费位点早于最早可用消息」红，文案写明「只能补发/重置位点」 | L2/L3 |
| **R15a** | **6 块 PV 的 `store`/`logs` 实际占用（对比 20Gi 声明）**（A1） | agent 指令段 `timeout 30 du -sh <pv>/rocketmq-broker/{store,logs}`（服务端模板生成，§6.2；P0 前先人工取证拿基线，§5.1 第 4 步） | `store+logs` 对 20Gi 声明占比 >80% 红；**logs 单调涨且占比过高黄**；按日增长换算可撑时长 <72h 黄 | L3 |
| **R15b** | **底层分区余量**（A1） | 独立 FS 判定（`stat -fc %d`）与挂载点 `df -hT` 由 agent 指令段执行；**目录型 PV 时底层分区即根分区，直接复用现有主机 OS 指标**（agent 已采，零新增） | 独立 FS：`df` 使用率 >80% 红；目录型 PV（与根分区同设备）：根分区使用率反映的是**宿主机整块盘**，>80% 判黄并写明「MQ 与宿主共盘，20Gi 无隔离」（与主机磁盘告警同源，报告标注不重复计数）；两种情形处置不同 | L3 |
| R16 | 主从同步差距（HA 位点差） | B3′ `mqadmin brokerStats` / Dashboard broker 数据 | 异步复制下按基线余量判，持续扩大红 | L3 |
| R17 | 堆/GC 与 limit 比、`brokerRole` 值合法性 | K8s API + 配置 | 版本漂移黄；`brokerRole` 非 `SLAVE`/`SYNC_MASTER`/`ASYNC_MASTER` 红（会静默变主）；堆近 Xmx 红 | L3/L4 |
| R18 | Dashboard 弱口令明文、subPath 挂载语义、`dataPath=/tmp`、`securityContext: {}`、无 ACL、无配额 | ConfigMap / env 与基线比对 | 与基线不符黄，**P0 只出整改清单、不代改、不阻塞**；**B1 接入前确认整改状态，未整改走 B3′（Q7）**；处置写明「改口令须 Helm 更新 checksum 触发 Pod 重建」 | L4 |
| **R19** | **B 面数据源可用性**：Dashboard 200/JSON 形状、登录态、响应时间；B2′/B3′ 是否可用；**记录 Dashboard 单 NS VIP 口径**；**各车道 `lane_*_ok` 健康位（§6.1）** | 采集器自身健康 | 连续 2 轮不可用 → 黄并写明「业务面不可观测」，绝不出 `-` + 绿 | L0/L2 |
| **R20** | **客户端入口可达性**：从 IIMS 侧探 31028 / 31871 / 30945 / 31337（**P0：四端口 TCP + 31028 HTTP**；协议级响应挪 P1 与 R8 同批——31871 需纯 Python remoting 最小编码器，P0 不交付，见 §9） | IIMS 侧主动探测 | **默认判黄**（巡检通道可用性）；仅当 Q9 确认业务客户端确实经该 NodePort 接入时，按 `r20_business_impact=true` 判红并写「业务客户端同受影响」。**Q9 未定前不得判红**（A3） | D |

> 口径约定：**「N 项检查」按本轮实际命中数动态统计**，不写死 20（R6/R15 的 a/b 拆分项按
> 当期已启用的 verdict 计数）；指标网格自动铺排（沿用 Flink 报告卡片规则）。
> 阈值默认值照 Flink 同构（v0.3）：**字面量只写一份**（`rocketmq_verdict` 的展示定级阈值表），
> `dao/alert_rules` 从它 **import**（先例：`alert_rules.py` import `flink_verdict.DEFAULT_FLINK_THRESHOLDS`）；
> 告警侧登记 `rocketmq_*` 指标时同步登记 per-metric 上限（积压是**绝对条数**，参考
> `_METRIC_MAX` 里 `flink_lag_seconds: 86400` 的放宽先例）与中文标签表；P1 趋势页还要
> `timeseries.py` 的指标白名单 + 标签表（照 `FLINK_TIMESERIES_METRICS` / `FLINK_METRIC_LABELS` 形态）。
> 所有标注「待按业务基线校准」的判据，P0 验收时按本文给出的默认值放行并在配置表登记为
> 「临时默认值」；Q2 基线拍板后统一改写，未定阈值不阻塞 P0 验收。

---

## 5. 取数路径（v0.3：A + B1/B2′ 为主，B3′ 为 L1 必需，C 远期）

| 车道 | 怎么取 | 能覆盖 | 代价 / 风险 |
| --- | --- | --- | --- |
| **A. KubeSphere/k8s 只读 API**（P0 必做，**P0 第 1 号验证项**：认证，A2） | `ks-apiserver` 同源 API：`/apis/apps/v1/.../statefulsets\|deployments`、`/api/v1/.../pods\|events\|services\|persistentvolumeclaims\|persistentvolumes\|configmaps` | L0、L4、L3 部分 | **认证是命门**：浏览器读取靠登录 cookie，`.env` 的 `KUBESPHERE_URL` 无 token 参数，**不构成服务端凭据**。须实测 ① KubeSphere 3.4.1 网关是否放行原生 `/api/v1` `/apis/apps/v1` ② 只读账号/token 的 namespace 级 RBAC 授权（§5.1 第 0 步）。**失败备选：直连 apiserver + ServiceAccount token（最小 get/list/watch）**；凭据进 `secretstore`（AAD 绑 `record_id`）；字段与分页仍需逐个核实；API 不通必须判 `fail` 而非跳过 |
| **B1. Dashboard REST 直连**（P1 主路；接入前确认 R18 整改状态，未整改走 B3′ / Q7） | `http://<node>:31028`，专用账号登录保持会话，**只调 (method, path) 二元组白名单里的只读接口**（GET 优先；关键只读接口若仅 POST 可用，按 Q11 回退 B3′，不临时放宽白名单），调 cluster/topic/consumer/dashboard 类只读接口 | **L2 全部**、L1 大部分 | 纯 HTTP、零新依赖、天然绕开 Pod CIDR 隔离。**「专用只读账号」需修正（B4）**：Dashboard 2.1.0 的 `users.properties` 只有 admin/normal 角色，normal 仍能调写接口，服务端无法强制只读 → 只能由 IIMS 客户端硬约束：白名单按 **(method, path) 二元组**登记，禁止任何写类路径（建/删 Topic、重置位点、改配置、消费组操作），写进值班红线单测；P1 前按 apache/rocketmq-dashboard v2.1.0 源码核对角色过滤逻辑与关键接口方法（Q11）。**风险**：单副本、弱口令明文、subPath 语义、单 NS VIP 长连接钉 Pod、接口随 dashboard 2.1.0 版本变化 → 必须做「能力探测 + 解析器 + 假响应单测」；不可用时判 R19 黄而非跳过 |
| **B2′. agent 通道 PV 指标**（**P0 人工取证先行，常态化采集靠指令段**；v0.3 替换 B2，A1） | 三条红线见 §6.2：心跳计划的**独立指令段**（不碰 `COLLECTION_COMMANDS`）、**独立请求槽**（不借主机单槽）、**命令串服务端模板生成**（路径来自配置表 + 字符白名单）。对 6 个 `spec.local.path`：`stat -fc %d` 判是否独立 FS、`df -hT` 看挂载点余量、`du -sh .../rocketmq-broker/{store,logs}` 看实际占用（对比 20Gi 声明）；**目录型 PV 时 R15b 直接复用主机 OS 指标**（agent 已采根分区） | **R15a**（store/logs 用量）、**R15b**（底层分区余量） | 前提：dfr-08/09/10 已装 iims-agent 且 `collection_method='agent'`（§10 第 13 条；安装需运维经 KubeSphere 节点终端/堡垒机一次性执行），**且调大 `IIMS_AGENT_CMD_TIMEOUT`（默认 10s 承载不了 `du`）**。`du` 需要 store/logs 目录读权限、commitLog 海量小文件耗时数十秒 → 单路径超时按 §6.1 判「采集失败」，不得写 0；P0 先人工取证（§5.1 第 4 步）拿独立 FS 判定与基线；`Retain` 静态 PV 若换盘/改路径，配置表要同步 |
| **B3′. apiserver pod/exec + 只读 `mqadmin`**（**P1 必需，非兜底**；v0.3 替换 B3） | 用 A 面同一套凭据（KubeSphere token 经网关，或 SA token 直连 apiserver:6443）走 **pod/exec WebSocket**（k8s 1.25 支持 `v4.channel.k8s.io`）进 NS/broker Pod，执行**只读命令白名单**：`clusterList` / `topicList` / `consumerProgress` / `brokerStatus`；**逐个连 3 个 headless NS 地址取路由表比对** | **R6b 协议级一致性、R7 master 可写、R16 HA 差距、B1 校准** | 依赖：`websocket-client`（[server] extra 登记）+ RBAC `pods/get,list` + **`pods/exec create`**（namespace 级，与 A 面凭据合并申请）；两路通道以 §5.1 第 8 步实测为准（网关不放行则直连 apiserver）；输出随版本变化，必须做解析器 + 假输出单测；**严禁写操作**（不建 Topic、不改配置、不重置位点）。exec 通道验证不通时 L1 协议级校验退到 P2 车道 C |
| **C. 集群内 agent / Proxy gRPC 客户端**（P2 再议） | 集群内采集端上报，或为 IIMS 增加 RocketMQ 5.x gRPC 客户端（需 Java/Go 侧车） | 全部 + 分钟级 + R8 真协议探活 | Python 缺成熟的 5.x remoting/gRPC 客户端，直连 broker 又受 Pod CIDR 限制；要新增部署/依赖与维护成本 |

**明确不建议**：把 `mqadmin -n <nodeIP>:31871` 当取数主路。NS VIP 可达但 broker 注册的是
`10.233.x.x` 且**没有 Service**，集群外回连不通，会得到「命令看似成功、数据半截」的最坏结果。
只用它做「路由表存在性」这类**不需要回连 broker** 的轻量探测。

### 5.0 集群外可观测性边界（这张表决定哪些项不能放 P0）

| 想做的事 | 集群外（IIMS 侧） | 集群内（B3′ / agent） |
| --- | --- | --- |
| K8s 元数据（副本/事件/PVC/PV/ConfigMap） | ✅ A 面 KubeSphere API（**认证待 §5.1 第 0 步验证**） | — |
| Topic / 消费组 / 积压 / TPS / DLQ | ✅ B1 Dashboard REST（间接） | ✅ mqadmin 直连 |
| 6 块 PV 的 `store`/`logs` 用量（对比 20Gi 声明） | ✅ B2′ agent 指令段 `du`（P0 前先人工取证拿基线，§5.1 第 4 步） | — |
| 6 块 PV 的底层分区余量 | ✅ 目录型 PV：复用主机 OS 指标（agent 已采根分区）；独立 FS：B2′ 指令段 `df`（**是否独立 FS 待 §5.1 第 4 步人工取证判定，目录型时该值属于宿主机整块盘**） | — |
| 四个 NodePort 入口可达性 | ✅ 独占优势，集群内反而看不到 | — |
| **逐个探 3 个 NameServer、比对路由表** | ❌ headless DNS 不可解析、Pod IP 不可达，31871 只是单 VIP | ✅ |
| **master 可写 / HA 位点差** | ❌ broker 无 Service、Pod IP 不可达 | ✅ |
| **Proxy 真协议探活** | ⚠️ 只能发最小只读请求，手段待 §5.1 第 7 步前置验证 | ✅ |

### 5.1 P0 现场实测（在 IIMS 服务端执行，全只读）

`10.178.8.113:30880` 的浏览器读取靠登录 cookie，**不代表 IIMS 服务端有可用凭据**；
「同网段可达」目前仍是用户确认 + 推断。以下在生产服务器上跑一遍，把结果贴回来后方案据此
最后校准。**第 0 步是 P0 的第 1 号验证项**，未通过则整个 A 面要改走 apiserver 备选；
**第 4 步改为一次性人工取证**（v0.3：SSH 凭据不可得，脚本交运维经 KubeSphere 节点终端/
堡垒机执行一次），决定 R15a/R15b 的判据口径；第 7 步决定 R8 能否进 P1；
**第 8 步（v0.3 新增）决定 B3′ exec 通道能否进 P1**。

```bash
NODE=10.178.8.113   # master；NodePort 在全部节点上监听
KS=http://$NODE:30880

# 0) ★ A2：只读账号/token 能否经 KubeSphere 网关读原生 K8s API
#    用待申请的只读凭据（不是 admin cookie），把 $TOKEN 换成实际值
for p in /api/v1/namespaces/rocketmq/pods \
         /apis/apps/v1/namespaces/rocketmq/statefulsets; do
  printf "%-58s -> " "$p"
  curl -sS -m 5 -o /dev/null -w "HTTP %{http_code}\n" \
       -H "Authorization: Bearer $TOKEN" "$KS$p"
done
# 若网关 403/404：测直连 apiserver + ServiceAccount token 备选，记录地址与 status

# 1) 四个入口端口的 TCP 可达性（办公网超时，这里预期 OK）
for p in 31028 31871 30945 31337; do
  printf "%-6s -> " "$p"; nc -z -w 2 "$NODE" "$p" && echo TCP_OK || echo TCP_FAIL
done

# 2) Dashboard 是否在（31028 是 HTTP；30945/31337 不是 HTTP，别拿 curl 判健康）
curl -sS -m 5 -o /dev/null -w "dashboard HTTP %{http_code}\n" "http://$NODE:31028/"

# 3) 关键分叉：Pod 网段能否从集群外回连（预期不可达）
#    Pod IP 先经 A 面 API 读当前值（11-09 实测 10.233.110.6，Pod 重建后会变）
nc -z -w 2 10.233.110.6 10911 && echo POD_NET_REACHABLE || echo POD_NET_ISOLATED

# 4) ★ A1（v0.3 人工取证）：6 个 local PV 是独立文件系统还是普通目录？水位两路取数
#    SSH 凭据不可得 → 本步脚本交运维经 KubeSphere 节点终端/堡垒机在 dfr-08/09/10 各跑一次，
#    产出独立 FS 判定与 du/df 基线；常态化采集由 B2′ agent 指令段承担，不依赖 SSH
for h in 10.178.8.120 10.178.8.121 10.178.8.122; do
  ssh "$h" '
    echo "--- device / fs ---"
    stat -fc "root_dev=%d" /
    for p in /home/cdf-sa/rocketmq/local-pv-1 /home/cdf-sa/rocketmq/local-pv-2; do
      stat -fc "pv_dev=%d  $p" "$p"
      df -hT "$p"            # 独立 FS 显示 20Gi 分区；目录型显示整块 300G
    done
    echo "--- usage (每路径 30s 超时) ---"
    for p in /home/cdf-sa/rocketmq/local-pv-{1,2}; do
      timeout 30 du -sh "$p"/rocketmq-broker/store \
                        "$p"/rocketmq-broker/logs 2>/dev/null
    done'
done

# 5) ★ B4：Dashboard REST 能力探测——仅 GET + 只读路径，禁止任何写类路径
for ep in cluster/list.query topic/list.query consumer/list.query \
          dashboard/broker.query topic/stats.query; do
  printf "%-28s -> " "$ep"
  curl -sS -m 5 -b "$COOKIE" -o /tmp/rmq_probe.json \
       -w "HTTP %{http_code} %{size_download}B\n" "http://$NODE:31028/$ep"
done

# 6) nodeSelector 依赖：确认三台 worker 的 label 还在（丢了就 Pending）
kubectl get nodes -L dfr.io/role | grep -E 'dfr-08|dfr-09|dfr-10'

# 7) ★ B6：R8 前置验证——30945/31337 能否用只读握手拿到协议响应
for p in 30945 31337; do
  printf "%-6s -> " "$p"; nc -z -w 2 "$NODE" "$p" && echo TCP_OK || echo TCP_FAIL
done
# 候选只读请求（二选一，按现场客户端能力）：
#   remoting: GET_ROUTEINFO_BY_TOPIC 最小帧 / gRPC: health check
# 记录：是否拿到协议帧、是否产生任何写操作（应为否）、耗时

# 8) ★ v0.3 新增：B3′ pod/exec 通道前置验证（SSH 不可得后的集群内唯一通道；P1 的 R6b/R7/R16 依赖它）
#    两路都试：KubeSphere 网关 与 直连 apiserver。凭据需含 pods/get,list + pods/exec create（namespace 级）
NS_POD=$(curl -sS -m 5 -H "Authorization: Bearer $TOKEN" \
         "$KS/api/v1/namespaces/rocketmq/pods" | \
         python3 -c "import json,sys;print(json.load(sys.stdin)['items'][0]['metadata']['name'])")
curl -sS -m 5 -o /dev/null -w "ks-gateway exec  -> HTTP %{http_code}\n" \
     -H "Authorization: Bearer $TOKEN" -X POST \
     "$KS/api/v1/namespaces/rocketmq/pods/$NS_POD/exec?command=ls"
curl -sS -m 5 -k -o /dev/null -w "apiserver direct -> HTTP %{http_code}\n" \
     -H "Authorization: Bearer ${SA_TOKEN:-$TOKEN}" -X POST \
     "https://10.178.8.113:6443/api/v1/namespaces/rocketmq/pods/$NS_POD/exec?command=ls"
# 判读：HTTP 400（缺 WebSocket 子协议）= 通道在，P1 用 websocket-client 实现
#       v4.channel.k8s.io（新依赖记进 [server] extra）；403 = RBAC 不够（补申请 pods/exec create）；
#       404 = 该路网关不放行（只用另一路）；两路全死 → L1 协议级校验（R6b/R7/R16）退 P2 车道 C
```

> 第 0 步：任一 200 才算 A 面认证通过；403/404 必须切 apiserver + SA token 备选并重跑，
> 证据写进 P0 DoD。
> 第 3 步若返回 `POD_NET_REACHABLE`，J2 的「不建议直连 mqadmin」可解除（但 headless DNS 仍要 B3′）。
> 第 4 步（v0.3 人工取证）：`pv_dev == root_dev` → 目录型 PV，`df` 的百分比**属于宿主机分区**，
> 20Gi 无运行时隔离；`du` 值始终按 20Gi 声明判 R15a。这一结论写进配置表，决定 R15b 的阈值口径。
> 第 5 步的可用接口清单写进 `rocketmq_cluster.dashboard_api_profile`，**不要照抄本文候选路径**；
> 只登记只读 (method, path) 对（GET 优先），写类路径一律不登记。
> 第 6 步若本机没有 kubeconfig，改从 KubeSphere 节点列表 API 读 labels。
> 第 7 步：拿不到只读协议响应则 R8 保持 P1 并挂车道 C 前置，P0 不得声称协议探活已完成。
> 第 8 步：两路任一拿到「通道在」的证据（HTTP 400 = 缺子协议）即 B3′ 可进 P1；
> 403 先补 RBAC 再试；两路全死则 L1 协议级校验（R6b/R7/R16）整体退到 P2 车道 C，P1 只保 B1。

---

## 6. 与 IIMS 集成（对齐当前代码事实，不写理想设计）

| 层 | 落点 | 说明 |
| --- | --- | --- |
| 配置 | 新表 `rocketmq_cluster`（表为唯一权威） | 一个项目登记 1 个集群：`ks_api_url` + 只读凭据（密文走 `secretstore`，AAD 绑 `record_id`；**授权需含 namespace 级 `pods/get,list` + `pods/exec create`**，A 面与 B3′ 共用）、`dashboard_url`（31028）+ 专用账号、`nodeport_endpoints`（31028/31871/30945/31337）、`pv_paths`（6 个 `host→path`，含 `store`/`logs` 子目录与**独立 FS 判定结果**）、`broker_groups`（**只存预期形状：组数与组内 master+slave 配对；不存预期 Pod 名与节点**——J8 拓扑每轮现算，v0.3）、`ns_headless_addrs`（3 个，供 B3′）、`pv_hosts`（dfr-08/09/10，**要求已装 agent 且 `collection_method='agent'`**，§10 第 13 条）、`dashboard_api_profile`（实测只读 (method, path) 白名单）、`r20_business_impact`（默认 `false`，见 Q9）、核心 Topic/消费组基线、enabled；**不写项目 JSON** |
| 采集 | `collector/rocketmq_client.py`（纯 HTTP + B3′ WebSocket；B2′ 指令段由服务端构造、输出解析是纯函数） | 注入点照 flink 工厂形态（`_client_factory` 先例）：HTTP/WS 各一个工厂，B2′ 解析直接喂假输出文本；A/B1/B2′/B3′ 各车道独立超时与降级；**B1 客户端只调 (method, path) 白名单，写类路径硬禁止并有单测**；B1 解析器按 `dashboard_api_profile` 分派；B3′ 只读命令白名单硬编码；agent 指令段三条红线见 §6.2；测试**绝不连真实集群**（AGENTS.md §2 第 2 条） |
| 判定 | `rocketmq_verdict.py` 零 I/O 纯函数 | 契约照 `FlinkCheck` 真实字段：`verdict='ok'\|'fail'` + `severity` + `metrics` + `warnings`/`alerts`/`messages`/`actions`/`fail_reasons` + `state` + `alert_keys`/`warning_keys`（**无 `confidence` 字段，B1**）；`numeric_metrics(raw)` 照 Flink 实现为 `dict(raw.numeric)` 原样复制，**不做阈值比较、不补零**；**判级只在巡检轮次**（`run_id` 给了才调 `verdict()`） |
| 存储 | `rocketmq_metrics`（裸指标，含 §6.1 的 `lane_*` 健康位）+ `rocketmq_check`（`run_id NOT NULL`，每轮结论）+ `metric_timeseries`（`scope='rocketmq_cluster'`） | 迁移只在 `MIGRATIONS` 末尾追加；时间戳统一 `models.now_text()` |
| 编排 | `rocketmq_collect.dispatch(scope, conn, project_id, *, run_id=None, master_key=None, now=None, blocking=True, collector=None, ...)`（B3） | 照 `flink_collect.dispatch` 真实签名：`run_id=None` = 定时车道只写裸指标；自设 `ROCKETMQ_COLLECT_LOCK`（对应 Flink 的 `FLINK_COLLECT_LOCK`），`collect_*` 约定「**调用方必须已持有锁**」（与 `flink_collect.collect_link` 同口径）；不共用 `host_collect.COLLECTION_LOCK`；`INTERNAL` 只由 executor/scheduler 引用；不新增 APScheduler job、不新增 worker |
| 执行器/调度器集成（v0.3 新增） | `executor._worker` + `scheduler.py` 各加一处调用 | 轮次车道：`dispatch(internal_scope(), conn, slug, run_id=run_id)`，try/except 单向降级，**`verdict='fail'` 计入整轮结论**（照 flink：`fail_count + rocketmq_fails == 0` 才 ok，executor.py 的 flink 段同形态），走既有轮次异常通知；定时车道：非阻塞抢锁、只写裸指标、不写 last-run、抢不到跳过（照 `scheduler.py` 的 flink 车道 a 形态）；不新增通知链路 |
| 页面 | `web/routes_rocketmq*.py`（页面/写操作/API 三分）+ 模板 | 插在 monitoring 三段之后、alerts 之前（路由注册顺序） |
| 报告 | **`iims/core/report.py`**：`render_html()` / `write_html_report()` 新增 `rocketmq_report: dict \| None = None`，新增 `_rocketmq_section()` 复用 `.db-card` 骨架与 `_db_card_rows()` 自动铺排 | 现有 `flink_report` 参数 + `_flink_section()` 就是同一形态，**照它加一个可选参数**；默认 `None`，**不传时输出逐字节不变**（断言照 `tests/test_report_flink.py::test_without_flink_report_output_is_byte_identical` 同形态新增；v0.3 修正：真实落点不是 `tests/test_report.py`）；`iims_server/reporter/` 是另一套，不动；桌面端 v1.0 冻结不接 |
| 告警 | `iims_server/alert_engine.py` 新增 `check_rocketmq_alerts()`（与 `check_flink_alerts()` 同层），走项目级阈值与既有飞书/邮件 + 抑制窗口 | 红色预警与 `fail` 分开，避免把值班群刷屏；阈值来自 `alert_rules`；抑制键用 `alert_keys` 机器键 |
| DAO | `dao/rocketmq_clusters.py` | `scope` 必须是项目作用域查询**第一个位置参数且无默认值**（自动扫描守卫） |
| 主机层 | dfr-08/09/10 走 `host_assets` 且 **`collection_method='agent'`**（v0.3：SSH 凭据不可得；16 个 OS 指标照常进 `host_metrics`），PV 路径采集由 rocketmq 指令段承担（§6.2） | 前提待确认：三台是否已装 agent（§10 第 13 条）；静态本地 PV 所在宿主机故障会同时带走主/从（软反亲和下尤其要交叉验证），主机层证据要与 MQ 层结论交叉；目录型 PV 时宿主机盘指标与 R15b 同源，要标注避免重复计数 |

### 6.1 采集失败的裸指标契约（A4：把 §3 结论 2 落到数据上）

「定时车道只写裸指标」与「采集失败本身是结论」之间缺的就是这张契约。不定死它，定时车道会
静默丢掉失败，与 §3 直接矛盾。

| 环节 | 规则 |
| --- | --- |
| 裸 key | 每条车道固定写 `lane_{a,b1,b2,b3}_ok`（1/0）+ `lane_{a,b1,b2,b3}_error`（数值化错误分类：`1`=连接失败、`2`=认证失败、`3`=超时、`4`=响应形状异常、`5`=权限不足）；失败时**对应业务指标 key 不写入**，绝不写 0 / `-` / 空字符串 |
| 定时车道 | `numeric_metrics(raw)` 原样复制 `raw.numeric`（含全部 `lane_*` key），**不判级、不发通知、不补零**；输出中不得出现 `verdict` / `severity` |
| 巡检轮次 | 读 `lane_*_ok == 0` → 关键车道（A / B1）判 `verdict='fail'`，`fail_reasons` 写明车道与错误分类；非关键车道按 R19 判黄并写「业务面不可观测」；`alert_keys` 用机器键（如 `rocketmq.lane_b1.auth_failed`）供抑制窗口 |
| 报告 | 卡片显式展示车道健康行；任一关键车道失败时**不得**给出 K8s 面「全绿」结论 |
| 单测（P0 DoD） | ① 定时车道输出不含 verdict 且 `lane_*_ok` 存在；② 失败车道对应业务指标缺 key 不被当 0；③ 轮次读到 `ok=0` 必出结论（fail 或 R19 黄）；④ 连续 2 轮同一失败走同一抑制键、不重复通知 |

`lane_b2` = agent 指令段采集（B2′）、`lane_b3` = apiserver exec（B3′），错误分类表两车道通用。
P0 只有 A / B2′ 启用——B2′ 失败或未落地时，卡片上「PV 用量 / 底层分区」两格显示**「不可观测」**
（不是 `-`、不是 0），按 R19 判黄并写明，绝不当正常。

### 6.2 agent 指令段的三条红线（v0.3：B2′ 的实现边界）

1. **`COLLECTION_COMMANDS` 一个字节不动**——它是 16 个 OS 指标的唯一权威（AGENTS.md §3/§4.3）；
   rocketmq PV 命令（`stat -fc %d` / `df -hT <path>` / `du -sh <path>`）作为**心跳计划的独立指令段**
   下发，上报按**指令名命名空间分派解析**：OS 名字照旧走 `parse_metric_output` → `host_metrics`，
   `rmq_pv_*` 前缀走 rocketmq 自己的解析 → `rocketmq_metrics`。谁的名字谁解析，两套互不掺和。
2. **绝不借用主机待采槽**——`host_agent` 是单槽、同日定时与手动请求互相覆盖、不排队
   （`agent_collect.py` 的 TTL 注释与单槽语义）；rocketmq PV 请求必须用**独立请求槽**
   （新表或 kind 判别），否则会顶掉当天主机采集。指令段只在 rocketmq 采集轮次下发
   （`du` 数十秒，不能每分钟心跳都带）。
3. **命令串服务端模板生成**——路径只来自配置表 `pv_paths`，过字符白名单校验后拼进固定模板
   （`timeout 30 du -sh <path>`）；agent 现状是执行任意下发命令（`iims-agent.sh` 的
   `timeout $CMD_TIMEOUT sh -c "$CMD"`），rocketmq 段**绝不允许用户自由文本进命令模板**。
   另注意 agent 外层超时默认 10s（`IIMS_AGENT_CMD_TIMEOUT:-10`），承载 `du` 的三台主机
   必须调大（建议 ≥120s），否则内层 `timeout 30` 永远先被外层杀掉。

---

## 7. 误报抑制（必须写进判定层单测）

1. **取不到 ≠ 正常**：按 §6.1 契约，采集失败落 `lane_*_ok=0` + 错误分类；关键指标缺 key 时轮次
   必出 `fail` 或 R19 黄并写明原因，绝不静默当 0 / `-` / 跳过。
2. **积压看斜率**：单轮绝对值不判红；需 `prior`，连续 3 轮单调上升才升级。
3. **上游没在写就不算停更**：位点不动 + 生产 TPS=0 属业务低峰，不判红；只有「生产 >0 且消费不动」才红。
4. **异步复制有余量**：`ASYNC_MASTER` 下主从位点差是正常态，按基线余量 + 持续扩大判，不看瞬时差。
5. **事件去重**：同一对象同一 reason 的 Warning 按抑制键合并，不每轮重复通知。
6. **无自动切主不误报为「集群已恢复」**：master 恢复前，SLAVE 可读绝不算 HA 正常。
7. **单源不等于全绿（不新增 `confidence` 字段，B1）**：B1 可用而 B3′ 不可用（或反之）时打
   `single_source=true` 标记，并**映射到现有契约**：`warnings` 写明「仅单源、未交叉校验」、
   `severity` 下调一级（`critical → warning`，且不得因此升为 `fail`）、机器键进 `warning_keys`
   供抑制；两源数值不一致判黄并提示人工核对，**不取平均、不取任一方**。`RocketmqCheck`
   不引入 `confidence`，避免判定层 / 存储列 / 卡片三处同时加契约。
8. **Dashboard 挂了不当成 MQ 挂了**：R19 报「业务面不可观测」，不把 B 面缺值折算成 MQ 红灯；
   但也不许因此给出 K8s 面的「全绿」。
9. **拓扑不缓存**：R4 每轮按 Pod 名尾号重算 `broker-g0/1/2`；Pod 重建、软反亲和漂移、
   节点 label 变化都要重新判，禁止把 11-09 的分布写成常量。
10. **R6a 浅层不许冒充 R6b 协议级结论**：R6a 报告里显式标注「NS 一致性未做协议级校验」，
    避免「3 个 Pod Ready」被读成「三 NS 路由一致」；R6b 未启用时该结论在卡片上保持「未覆盖」
    而不是「通过」（B2）。
11. **B1 只读白名单硬约束（B4，v0.3 升级为 (method, path) 二元组）**：客户端只允许
    `dashboard_api_profile` 里登记的只读 (method, path) 对（GET 优先）；任何写类路径（建/删 Topic、
    重置位点、改配置、消费组操作）在代码里硬禁止并有单测。Dashboard 2.1.0 的 normal 角色仍能调写
    接口，「只读账号」不是服务端保证；关键只读接口若仅 POST 可用，按 Q11 回退 B3′，不临时放宽白名单。
12. **R20 未定业务影响前不判红（A3）**：Q9 未确认业务客户端走 NodePort 时，只按巡检通道
    可用性判黄；`r20_business_impact=false` 期间禁止生成「业务客户端同受影响」文案。

---

## 8. 报告卡片与人工 SOP（草案）

```
┌──────────────────────────────────────────────────────────────┐
│ rocketmq-helm · 本轮命中 N 项 · 4.1 s             [异常]      │
├──────────────────────────────────────────────────────────────┤
│ 副本      12/12 (3 NS+3 M+3 S+2 P+1 D)   分组  g0/g1/g2 3/3 ✓ │
│ 客户端入口 31028/31871/30945/31337 ✓      NS 就绪 3/3         │
│ NS 一致性  仅浅层（未做协议级）▲          路由 broker 6/6      │
│ 车道健康  A ✓ · B2 ✓ · B1 未启用 · B3 未启用                  │
│ 消息积压  12 480 ▲ 连续 3 轮上升           消费 TPS  0 ▲       │
│ 消费组    7/8 在线                         DLQ      +38 ▲      │
│ PV 用量   store 12.1G / logs 3.8G / 20G · logs 占比 ▲         │
│ 底层分区  余量 210G（目录型 PV，与宿主共盘，20G 无隔离）       │
│ 配置基线  软反亲和 ▲ · 无 liveness ▲ · 弱口令明文 ▲           │
│ 说明：订单消费组掉线，上游仍以 42 msg/s 写入，48h 保留期内    │
│       按当前积压增速约 26h 后将出现位点丢失。                  │
│ 处置：先恢复消费组实例（不是重启 broker）；若位点已被 48h      │
│       清理删除，只能按业务侧补发，不能重置位点假装恢复。        │
└──────────────────────────────────────────────────────────────┘
```

> 卡片与正文里的车道标 B2 / B3 即 B2′（agent 指令段）/ B3′（apiserver exec）的简写；
> B2′ 未落地或失败时，「PV 用量 / 底层分区」两格显示「不可观测」并按 R19 判黄。

**每日 3 分钟看 8 个数字**：副本基线 / 四入口可达（默认只看通道健康）/ `broker-g0/1/2`
配对与 master 可写 / 最大积压及其斜率 / 掉线消费组 / **PV 的 store、logs 用量（对比 20Gi）与
底层分区余量** / 48h 保留期余量 / 车道健康（A/B1/B2′/B3′）。
**每周**：积压 P95 七日曲线、PV 周增长（拆 store/logs）、配置漂移、Warning 事件趋势、proxy 重启次数。
**决策树**：`master 不可写` → 确认同组 SLAVE 与 HA 连接 → **人工切主**（无 Controller，
且 Controller 模板本身只有 n0 单点）→ 同时查同节点 PV 与宿主机；`积压上涨` → 查消费组在线数与
消费 TPS → 查 broker 写入与磁盘 → 最后才考虑扩容；`四入口任一不通` → **先按 Q9 区分「巡检通道」
还是「业务入口」**，前者判黄、后者判红并通知业务客户端侧，再判防火墙/kube-proxy/
NetworkPolicy 还是 Pod 本身；`Dashboard 不可用` → 报「业务面不可观测」并启用 B3′ 校准，
**不得把 K8s 面绿灯当全绿**；`KubeSphere API 不通 / 认证失败` → 按 §6.1 判 `fail` 并写明
「K8s 面不可观测」，同时验证 apiserver + SA token 备选是否可用。

**值班红线**：巡检只读；不建/删 Topic、不重置消费位点、不改 broker 配置、不重启 Pod。
**B1 客户端禁止任何 (method, path) 白名单之外的请求**（B4 单测覆盖）。
改 Dashboard 口令属整改动作，走 Helm + `checksum/config` 触发 Pod 重建，**不是巡检动作**，
且**不纳入 P0 关键路径**（B5）。

---

## 9. 分期与交付判据（按同网段 + YAML + 评审 A/B 修订）

| 期 | 内容 | Definition of Done |
| --- | --- | --- |
| **P0**（建议 1 周，**评审通过后估算**） | §5.1 现场实测（**含第 0 步 A 面认证、第 4 步一次性人工取证、第 7 步 R8 前置、第 8 步 B3′ exec 通道**）+ A 面采集器与配置表 + **R15b 复用主机 OS 指标（agent 方式）** + **R20 入口可达性（P0 只做四端口 TCP + 31028 HTTP）** + **§6.1 采集失败契约** + 判定层 + 报告卡片；**P0 只输出安全整改清单（不代改、不阻塞），B1 接入前再确认整改状态**（B5）；落地 R1–R5、R6a、R15b、R17–R20（R6a 仅浅层并显式标注；R15a 依赖 agent 指令段，允许顺延到 P1 早期，见 DoD ②） | ① A 面认证链路已用**非 admin 凭据**实测通过，或已切 apiserver + SA token 备选并留证（A2）；② **独立 FS 判定与 `du`/`df` 基线已由人工取证取得并登记进配置表**（A1）；agent 指令段若未在 P0 落地，R15a 常态化采集必须在 P1 早期补上；③ A 面取数失败判 `fail`、四入口失败按 Q9 结论判黄/红且不得静默（A3/A4）；④ §6.1 四条单测全绿；⑤ Q7 的 B3′ 备选路径已按第 8 步验证并登记结论（B5）；⑥ 未登记集群的项目报告与旧版逐字节一致 |
| **P1** | **B1 Dashboard REST**（能力探测 + (method, path) 白名单 + 解析器 + 单测，R9–R14）+ **B3′ apiserver pod/exec 只读 `mqadmin`**（**R6b** 协议级一致性、R7、R16、交叉校验；`websocket-client` 新依赖记进 `[server]` extra）+ **R8 协议级探活与 R20 协议级探测同批**（以 §5.1 第 7 步前置验证为前提，B6；31871 需纯 Python remoting 最小编码器）+ **B2′ agent 指令段常态化（R15a，若未在 P0 落地）** + 项目级告警 + 趋势（`timeseries.py` 白名单 + 标签表） | 能提前一轮发现真实积压增长与消费组掉线；三 NS 路由不一致能被 R6b 抓到（与 R6a 分开计数）；位点被 48h 清理判红且文案写明「只能补发」；B1 不可用时报「业务面不可观测」而非绿；B1 写类路径单测通过（B4） |
| **P2** | 集群内 agent / Proxy gRPC 客户端（车道 C）、Topic/消费组基线自动发现、拓扑视图 | 分钟级指标可用，仍需保留每日轮次为唯一判级点 |
| **P3** | 多集群、与 Flink CDC 链路卡片联动（同一条数据链路的上下游） | 按需 |

> 相比初版：B 面主路径从「SSH + kubectl exec」变成「HTTP 直连 + agent 指令段」（v0.3：
> SSH 凭据不可得，宿主机 `df`/`du` 也改由 agent 下发），P0 仍拿到入口可达性一项真实能力；
> 但 YAML 也说明 **B3′ 是 L1 协议级校验的必需通道**，因此 P1 不能省，只是不再承担
> 「唯一取数口」的重任。
> **v0.2 补充**：P0 的两个「白捡能力」现在都带前置验证 —— A 面要先用只读凭据过网关
> （§5.1 第 0 步），B2 要先判定独立 FS（第 4 步）。任一不通过，P0 DoD 不算完成。
> **v0.3 补充**：第 4 步改为一次性人工取证（SSH 不可得），P0 新增第 8 步 exec 通道验证；
> R15a 常态化采集依赖 agent 指令段 + 三台装 agent + 调大 `IIMS_AGENT_CMD_TIMEOUT`，
> 允许顺延到 P1 早期（取证值先行）。任一前置不通过，P0 DoD 不算完成。
> 所有带「待按业务基线校准」的阈值，按 §4.1 口径约定以默认值放行并登记为临时值，
> 不因 Q2 未拍板而阻塞 P0 验收。

通用出口：`pytest -q` 全绿、测试零真实网络/集群连接、新增 DAO 通过 scope 扫描守卫、
报告兼容性断言通过、§6.1 与 §7 的抑制/失败单测通过、AGENTS.md 与
`docs/dev/architecture.md` 同步更新。

---

## 10. 待确认清单（实现前必须拍板 / 实测）

1. ~~连通性~~ **已答**：IIMS 服务端与节点同网段、集群外 → B 面走直连。
   **仍需实测** §5.1 的 4 个端口 + `10.233.x.x` 回连 + Dashboard REST 能力清单 +
   `dfr.io/role` 节点 label。**新增第 0 步**：只读凭据能否经 KubeSphere 网关读原生 K8s API
   （A2 的 P0 第 1 号验证项），失败即切 apiserver + SA token。若 Pod 网段可达，J2 可再简化一档。
2. **业务基线**：核心 Topic / 消费组清单、允许的最大积压与最大可容忍延迟、业务低峰时段
   （决定 R10/R11 阈值与「上游没在写」的判据）。未定阈值按 §4.1 默认值放行，不阻塞 P0。
3. **HA 路线**：是否计划部署 Controller / 切 DLedger 自动选主？若近期要上，R7 处置文案与
   「无自动切主」结论需同步改写，并注意 `controllerDLegerPeers` 目前只有 `n0`，**必须扩到 3 副本**才谈得上 HA。
4. **今晚的 proxy 异常**：`rprnj` readiness 超时 16 次 + `fdv2n` restarts=2 的根因
   （CNI 抖动？堆/GC？proxy 与 NS 之间网络？）——**注意 NS 日志在 emptyDir，Pod 若已重建则证据已丢**，
   先确认日志还在再定 R8 阈值。
5. ~~存储实测~~ **取数路径已明确，但「独立 FS」假设待实测（A1）**：6 个 `spec.local.path`
   的目录型 / 独立挂载判定见 §5.1 第 4 步（**v0.3 改人工取证**：SSH 不可得，脚本交运维执行）；
   需拿一次真实 `du`（对比 20Gi 声明）与 `df`
   （底层分区余量）作阈值基线，并确认 logs 子目录是否需要单独清理策略。
   `metrics.k8s.io` 404、KubeSphere 概览页 CPU 数据源接口仍未知。
6. ~~版本解释~~ **基本有答案**：5 个 workload label 一律 5.4.0、镜像一律 5.5.02，
   更像 chart 模板写死。建议**以镜像 tag 为权威**、label 漂移只做报告项；请确认是否同意这个口径。
7. **安全整改（B5：不纳入 P0 关键路径）**：Dashboard 弱口令明文在 ConfigMap、
   `securityContext: {}`、`dataPath=/tmp`、无 ACL、项目无配额 —— 是否纳入本次整改范围
   （IIMS 只报告，不代改）？**P0 只出清单，不阻塞；P1 接 B1 前确认整改状态**。
   未整改则 B 面退回 B3′，该备选路径须在 P0 DoD 登记可执行。整改须走 Helm + checksum 触发 Pod 重建。
8. **凭据**：为 IIMS 申请 KubeSphere **只读**账号/token（**授权需含 namespace 级
   `pods/get,list` + `pods/exec create`**，A 面与 B3′ 共用）+ Dashboard **专用账号**（服务端无强制
   只读角色，靠客户端 (method, path) 白名单，B4）~~+ SSH 只读账号~~（**v0.3 取消**：生产拿不到
   SSH 凭据，主机侧走 agent），凭据进 `secretstore`；不用现有 admin，不复用默认口令。
   **申请前先验证网关放行 + namespace 级 RBAC 授权**（§5.1 第 0 步）与 **exec 通道**（第 8 步），
   A 面失败备选为 apiserver + ServiceAccount token。
9. **业务入口（口径已修正）**：NodePort 对办公网不通、对生产同网段可达 —— 确认业务客户端实际
   是否走这 4 个 NodePort（还是 nginx 反代 10.178.8.111/112 / 集群内 ClusterIP）。
   **R20 默认判黄**（巡检通道可用性）；仅当本条确认业务经 NodePort 接入，才把
   `r20_business_impact=true` 并启用红档 + 「业务客户端同受影响」文案（A3）。
   **顺带确认**：客户端用的是 NS VIP（31871）还是三地址，决定「NS 路由不一致」对业务的实际影响面。
10. **48h 保留期是否符合业务 SLA**：若消费端可能停机超过 48h，位点丢失是结构性风险，
    需在报告里长期展示而非临时告警。
11. **Dashboard 2.1.0 接口契约**：§5.1 第 5 步实测结果决定 `dashboard_api_profile`（**仅 GET
    只读路径白名单**）；若关键接口（消费组位点 / DLQ 量）缺失，R10/R11/R13 需回退到 B3′
    `mqadmin`，P1 排期顺延。
12. **软反亲和是否要升为 required**：当前 `preferred weight=5`，同组主从可被调度到同一节点。
    是否要求运维改成硬反亲和（会改变结论口径），还是接受「巡检每轮校验 + 漂移告警」。
13. **dfr-08/09/10 的 agent 安装状态与参数**（v0.3 新增，B2′ 的硬前提）：这三台在 `host_assets`
    是否已登记为 `collection_method='agent'` 且已装 iims-agent？没装的话，安装需运维经
    KubeSphere 节点终端/堡垒机执行一次 `install.sh`（SSH 不可得，属一次性运维动作）；
    **且这三台的 agent 环境必须调大 `IIMS_AGENT_CMD_TIMEOUT`（默认 10s 承载不了 `du`，
    建议 ≥120s）**。未装齐前 R15a 的常态化采集不可启动，人工取证值先行（§5.1 第 4 步）。

---

## 附 A：本次现场核实的只读端点（供 P0 复核）

```
GET /kapis/version
GET /kapis/resources.kubesphere.io/v1alpha3/namespaces/rocketmq/statefulsets|deployments|persistentvolumeclaims
GET /apis/apps/v1/namespaces/rocketmq/statefulsets|deployments
GET /api/v1/namespaces/rocketmq/pods|services|persistentvolumeclaims|configmaps|secrets|events
GET /api/v1/namespaces/rocketmq
GET /api/v1/persistentvolumes                             -> 6 个 PV 的 spec.local.path / nodeAffinity
GET /apis/metrics.k8s.io/v1beta1/namespaces/rocketmq/pods        -> 404（不可用）
GET /apis/rocketmq.apache.org/v1alpha1                            -> 404（无 Operator）
```

> 上述端点均为**浏览器登录 cookie 态**下核实；服务端只读 token 能否访问同一批路径，
> 由 §5.1 第 0 步验证（A2），未验证前不得视为 P0 已具备。

## 附 B：用户提供的部署 YAML 清单（22:36）

| 资源 | 本次新增的关键事实 |
| --- | --- |
| `ConfigMap/rocketmq-server-config` | `broker-base.conf` 无 `brokerIP1`/`aclEnable`；`controller-base.conf` 的 `controllerDLegerPeers` 仅 `n0`；`mq-server-start.sh` 生成 `brokerName=broker-g{seq}`、role 回落 `ASYNC_MASTER`；`proxy.json` 仅集群名 |
| `Deployment/rocketmq-proxy` | 3 个 headless `NAMESRV_ADDR`；readiness TCP 8080 / 60s 盲区；无 liveness；`preStop` 相对路径 + grace 15s；软反亲和；`dfr.io/role=middleware` |
| `Deployment/rocketmq-dashboard` | 单 NS ClusterIP；`users.properties` 由 ConfigMap **subPath** 挂载、口令明文；`dataPath=/tmp`；`securityContext: {}`；`checksum/config` 注解 |
| `StatefulSet/rocketmq-nameserver` | `Parallel` + headless service；日志挂 `emptyDir`（重建即丢）；`base-cm` 挂 Controller 模板但未启用 |
| `StatefulSet/rocketmq-broker-master` | `brokerId=0` / `ASYNC_MASTER`；`serviceName: ''`（**无 Service**）；store 与 logs 共享 20Gi PV subPath；Burstable QoS |
| `StatefulSet/rocketmq-broker-replica-id1` | `brokerId=1` / `SLAVE`；同尾号与 master 组成 `broker-g{seq}`；其余同上 |
