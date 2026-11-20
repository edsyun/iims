# Flink CDC 运维巡检 —— 监控方案与手册

- 日期：2026-11-08
- 主题：Flink CDC 同步链路的自动化巡检指标、三色判定、误报抑制与人工处置手册
- 状态：方案待评审（尚未排期实现）；2026-11-08 修订：核实指标版本口径、位点判定方式、MySQL 8.4 语句、
  结论映射，并按现场信息（`flink --version` / tar 包清单 / 两次 `ps -ef`）校正部署形态相关判据：
  **Standalone + 3 台 ZooKeeper + 2 台 Flink**，据此新增 ZK quorum 巡检（§4.3 / §5.5）并撤回「JM 单点」结论（见 §5.0 与 §12）；
  同日晚再按 Flink Web UI 背后的 REST（`.132` / `.133` 两台，只读 `GET`）校正：**HA 已证实**、
  **state backend 是 RocksDB（撤回 HashMap 推断）**、重启策略 `fixed-delay` 3 次 + checkpoint 0 容忍 + 不保留、
  共享存储单点、REST 指标首读陈旧、当晚**零运行作业**，新增 #23–#25（§4.2）；
  同日**评审修订**：新增 §6.0「车道与检测点」（fail 通知在 1 分钟定时车道上原本不存在——
  `alert_engine` 只有 executor 一个调用点）、§6.2 阈值来源声明（展示定级 vs 主动告警两处、
  不许复刻）、Z7 精确堆不可采改近似组合（§4.3）、#10 补作业停止态余量公式、#19 `ErrorURL`
  对 Stream Load 不成立改 sink 栈口径、slot 黄档改组合条件、§12.3 新增第 10/11 项待拍板；
  **2026-11-09 拿到生产 `zoo.cfg` 与 `flink-conf.yaml`**：CDC 版本定为 **3.7.0**（生产取高版本）；
  ZK `autopurge.purgeInterval=1`（**已开清理**，原「默认 0」风险在现场不成立）、4lw 白名单未配置
  （**默认只 `srvr` 坐实**）、未配 `metricsProvider.className`（Prometheus 路径**排除**）、
  `dataDir` 确认且未配 `dataLogDir`（事务日志同盘）；flink-conf 与 §5.0 的 REST 推断一致，
  补 `high-availability.jobmanager.port: 6123` 与 `parallelism.default: 2`；
  `tolerable-failed-checkpoints` / 外部化保留确未配置（#14 / #25 判据成立）；
  同日补**全环境 29 台主机资产表**（链路相关 15 台：ZK 3 + MySQL 4 + Flink 2 + Doris FE 3 + BE 3；
  周边 14 台：nginx / K8s / nacos / RocketMQ / Redis / 构建 / 文件服务；全 Ubuntu 24.04，
  **dfr-zk1 四合一混部 ZK + MySQL + 镜像仓库 + 备份服务**，系统盘/数据盘分盘、多 vSphere 集群），
  **目标端 Doris 坐实**（3 FE + 3 BE）——见 §5.0、§12.2、§12.3
- 适用范围：MySQL → Doris / StarRocks / MySQL，**Standalone Session Cluster**
  （2026-11-08 现场确认，原稿写的 Kubernetes / YARN 不成立）
- 集群版本（2026-11-08 现场确认）：
  - **Flink 1.20.5**（`flink --version`，Commit ID `0980485`，Scala 2.12），**JDK 11**；
  - **CDC 版本：3.7.0**（2026-11-09 用户确认：生产环境取高版本；主机上 3.6.0 / 3.7.0 两个
    tar 包并存）。≥ 3.4、支持 Flink 1.20，§4.2 #7 的全量阶段指标可用，不需要 §6.1 的降级路径；
    JDK 11+ 要求与现场一致。
- **部署形态待定：CDC Pipeline（YAML + `flink-cdc.sh`）还是 Flink SQL 作业**——
  那两个 tar 是 pipeline 发行包，但 JM / TM 的 classpath 里**没有** `flink-cdc-dist-*.jar`
  （CDC 的 jar 随作业提交进 usrlib，从进程命令行看不出来），而 lib 里放着
  `mysql-connector-java-8.0.30.jar`（更像 SQL 作业的 JDBC 依赖）。确认办法见 §12.3 第 2 项；
  #12b（`schema.change.behavior`）**只在 pipeline 形态下适用**，#12 的收窄两种形态都成立。
- 现场事实（`ps` 输出、REST 配置与指标、内存、端口、拓扑）见 **§5.0**。它推翻了原稿与上一版的几处判据：
  **Flink REST 没有认证**（§5.1）、**Standalone 没有 `OOMKilled`**（§4.2 #20）、
  **重启次数阈值在 fixed-delay 下永远到不了**（§4.2 #3）、**「lib 无 rocksdb jar ⇒ 堆内 state」不成立**（§5.0）。
- 本方案指标口径按 Flink 1.15+ 的 REST 与 FLIP-33 source 指标编写，1.20.5 应当适用；
  P0 第一步先对着线上集群把 §5.1 的端点逐个 curl 一遍确认（**不要**假定字段名），
  **若将来升到 Flink 2.x，端点与指标名必须重新核对**（2.0 移除了若干遗留项）

---

## 1. 背景与目标

Flink CDC 承载的是**数据链路**，不是业务接口。它的失效形态和 IIMS 现有的 HTTP、数据库巡检
都不一样：

- HTTP 应用挂了有人投诉，数据库挂了连接不上，都会立刻被发现；
- Flink CDC **挂得很安静**——作业可以一直显示 `RUNNING`，而 binlog 位点早已不推进，
  下游表却还在被业务读取，等业务方发现「数据不对」时，通常已经错了两天。

所以本方案的目标不是「多监控一个组件」，而是**把四条互相独立的判据绑在一起交叉验证**：

1. 集群在（HA / 依赖层：ZooKeeper quorum、JM leader、slot）；
2. 作业活着（进程 / 状态层）；
3. 数据在动（时效层：lag、位点余量、吞吐）；
4. 数据对得上（正确性层：行数 / checksum 比对 + DDL）。

**任意一层单独看都会骗人**：状态绿 + lag 正常，可能是全量阶段卡住；lag 0 + 状态绿，
可能上游根本不再产生 binlog 而下游已经停更；一切绿但 DDL 变了，下游整列数据是错的；
而 ZK quorum 散掉时，Flink 侧的现象只是「连不上」，根因根本不在 Flink。

目标产物：一次巡检输出一张「同步链路」卡片（链路 / 状态 / 延迟 / 检查点 / 一致性 / 结论），
红灯必须自带处置建议，可直接进 IIMS 报告与值班群。

## 2. 范围与非目标

**范围内**

- Flink 集群级巡检：集群可达性（多地址）、TM / slot 数、JM 堆与 OOM；
- Flink CDC 作业级巡检：状态、重启、延迟、位点、checkpoint、反压、资源；
- **HA 依赖：ZooKeeper quorum 健康（现场 3 台 ZK）**——leader 数、多数派、延迟、znode 增长、数据盘与 autopurge；
- 源端（MySQL）binlog 可用性：保留期、位点余量、位点丢失异常；
- 目标端一致性抽检（关键表分片比对）与字段 / DDL 漂移；
- 与 IIMS 服务端集成：配置、采集、入库、报告卡片、告警规则；
- 人工巡检 SOP 与故障处置决策树（值班可直接照做）。

**非目标**

- 不做 Flink SQL 开发规范、作业上线审批、资源队列规划；
- 不做实时大屏与秒级告警（巡检粒度 1–5 分钟，不做流式监控替代品）；
- 不做数据修复工具（只判定、不代改数据，处置动作一律人工执行）；
- **不做 ZooKeeper 的深度调优与主机层巡检**：ZK 主机的磁盘 / CPU / 进程 / 端口走现有
  `host_assets` 主机巡检（**链路相关 15 台必须登记**，清单见 §5.0——ZK 3 + MySQL 4 +
  Flink 2 + Doris FE 3 + BE 3；注意 **dfr-zk1 四合一混部**：ZK + MySQL + 镜像仓库 + 备份服务），
  本方案只判 §4.3 的 quorum 与协议层指标；周边 14 台（nginx / K8s / 中间件）建议随整体巡检覆盖，不强制；
- 不覆盖 Kafka / Paimon / Hudi 等中间环节的深度巡检（只在链路拓扑里作为一跳展示）。

## 3. 核心判断：四类失效模式

| 失效模式 | 表现 | 只看作业状态会怎样 | 必须补的判据 |
| --- | --- | --- | --- |
| **A. 作业真挂** | `FAILED` / `RESTARTING` 循环 | 能发现 | 重启次数 + 根异常 + 是否 OOM（#20） |
| **B. 静默停更** | 状态 `RUNNING`，位点不动 | **发现不了** | `currentFetchEventTimeLag` 单调增长（#5/#6）+ binlog 余量与位点丢失异常（#9/#10） |
| **C. 静默错误** | 状态绿、延迟低，数据错 | **发现不了** | 记录处理错误（#11）+ DDL 漂移与 `schema.change.behavior`（#12/#12b）+ 分片 checksum 比对（#13） |
| **D. 集群层失效** | REST 连不上 / 作业全不见 / leader 反复切换 | **看不到**（连不上就没有状态可看） | ZK quorum（Z1/Z2）+ 集群可达性与 TM/slot 基线（#21）+ JM 堆与 OOM（#18/#20） |

**B 的典型根因**：反压（sink 慢）、单并行度热点、源库长事务导致 binlog 不提交、
消费位点被 purge 后作业空转。
**C 的典型根因**：源表加列/改类型未同步、Debezium 反序列化失败被跳过、下游主键冲突被忽略。
**D 的典型根因**：ZK 丢多数派（1 台挂 + 1 台网络分区）、ZK 数据盘被事务日志涨满
（`autopurge.purgeInterval` 默认 0 = 不清理）、ZK 堆 OOM 后被 `kill -9 %p` 直接踢出 quorum、
JM leader 反复切换（HA 抖动期间 REST 地址跟着漂）、TM slot 耗尽或 TM 进程被杀。

> 结论 1：巡检项必须**同时**有「绝对阈值」和「变化率」两类判据。只看绝对 lag，会给
> 「lag 从 5 分钟涨到 40 分钟但还没到你设的 300 秒阈值…（反过来）」这种场景留死角。
>
> 结论 2：D 类必须**「连不上本身就是一个结论」**——采集失败绝不能按 §4 第 2 条的
> 单向降级写成 `messages` 跳过。A/B/C 三类的指标都依赖 REST 可达，一旦降级为"拿不到就不判"，
> 集群整体挂掉时报告会显示成一片"-"+ `verdict=ok`，这是最坏的假绿。

## 4. 巡检分层与指标清单

### 4.1 分层

| 层 | 关注 | 采集频率 | 影响结论 |
| --- | --- | --- | --- |
| L0 存活与 HA | ZK quorum（Z1/Z2）、集群可达性、TM/slot 数、作业状态、重启、根异常 | 1 min | 可直接 `fail` |
| L1 时效 | lag、位点余量、吞吐 | 1–5 min | 可直接红（位点丢失） |
| L2 正确性 | 记录处理错误、DDL 漂移、分片比对 | 15 min 起步（可配，与 §8 一致——评审统一） | 红/黄 |
| L3 检查点与资源 | checkpoint 成功率/时长/大小、反压、内存、磁盘、ZK 延迟与 znode（Z3–Z7） | 5 min | 黄为主，连续失败转红 |
| L4 容量趋势 | state 增长、lag P95 七日、binlog 日增、磁盘余量 | 1 day | 只出趋势建议，不判红 |

### 4.2 指标清单（实现口径）

| # | 检查项 | 取值方式 | 默认判据 | 层级 |
| --- | --- | --- | --- | --- |
| 1 | 作业状态 | `GET /jobs/overview` → `state` | ≠ `RUNNING` → **红**（`RESTARTING` 走宽限窗，见 §6） | L0 |
| 2 | 任务数一致性 | 同上 `tasks.running / tasks.total` | `running < total` 且状态 RUNNING → 黄（部分子任务重启中） | L0 |
| 3 | 重启次数与**剩余重启预算** | `/jobs/{jid}/metrics?get=numRestarts`（作业提交以来累计）；预算上限取作业级 `/jobs/{jid}/config` 的重启策略，取不到退回集群级 `/jobmanager/config`（现场 `fixed-delay`、`attempts: 3`） | **fixed-delay 次数永不回血**（§5.0）：`numRestarts ≥ 1` → 黄（文案「重启预算剩 N/3」）；`numRestarts ≥ attempts − 1` → **红**（「再失败一次作业将直接 FAILED」）。策略是 `exponential-delay` / `failure-rate`（会重置或按窗口计）时退回「1h 增量 ≥ 3 → 黄、10min 内 ≥ 3 → 红」 | L0 |
| 4 | 上次失败根因 | `/jobs/{jid}/exceptions` | 有未清空异常 → 随状态判级，异常类名进 message | L0 |
| 5 | 消费延迟 | source 算子指标 `currentFetchEventTimeLag` / `currentEmitEventTimeLag`（ms） | 黄 ≥ 60 000；**红 ≥ 600 000** | L1 |
| 6 | 延迟变化率 | 同 #5 的近 15 min 序列 | 单调上升且斜率 > 30 s/min → 黄（**不等绝对阈值**） | L1 |
| 7 | 全量阶段进度 | source 指标 `isSnapshotting` / `numSnapshotSplitsFinished` / `numSnapshotSplitsRemaining`（CDC 3.4+ 才有，**现场 3.7.0 满足**；pipeline MySQL source 的指标清单与此同款；按表分组 `namespace.schema.table`，REST 下名字带分组前缀，按后缀匹配后跨表求和） | 10 min 内 Finished 不增且 Remaining > 0 → **红**（卡死）；阶段中 lag 不参与判级 | L1 |
| 8 | ~~Binlog 时效~~（已删） | 原定 Debezium `MilliSecondsBehindSource`：它是 Debezium JMX 指标，**不在 Flink CDC 官方指标清单里、REST 拿不到** | 时效统一以 #5 为准，不另设一项 | — |
| 9 | 位点已丢（事后） | `/jobs/{jid}/exceptions` 根异常文案含 `no longer available on the server`（Debezium 原文，实现前按目标版本复核） | 命中 → **红（数据缺口，不可自愈）** | L1 |
| 10 | 位点丢失风险（事前） | **作业 RUNNING 时**：余量 = 源库 binlog 保留窗口 − #5 消费延迟；**作业非 RUNNING 时**（评审补——这恰是最高危期，而此时 lag 拿不到、原公式输出空）：保守余量 = 保留窗口 −（now − 最近一次 completed checkpoint 时间）；保留窗口取 `binlog_expire_logs_seconds`（8.0+）/ `expire_logs_days`（5.7） | 余量 < 24h → 黄；< 6h → 红（作业一停就丢位点） | L1 |
| 11 | 记录处理错误 | Flink 标准 source 指标 `numRecordsInErrors`（Debezium 的 `NumberOfDeserializationErrors` 同 #8，REST 拿不到，不用） | > 0 → 黄；本次巡检增量 > 0 且持续增长 → 红 | L2 |
| 12 | 字段/DDL 漂移 | 源表与目标表 `information_schema.columns` 比对（关键表）；**只判「源有而目标缺 / 类型不兼容」** | 源列在目标缺失或类型不兼容 → **红**；目标多出列 → 只记 `messages`（见下方说明） | L2 |
| 12b | DDL 同步策略 | 作业 YAML 的 `pipeline.schema.change.behavior`（默认 `lenient`） | 配成 `ignore` → **红**（DDL 变更被丢弃，下游静默错）；`exception` → 黄（一次 DDL 就会停作业，值班需知情） | L2 |
| 13 | 分片一致性 | 源/目标分桶 `COUNT(*)` + `SUM(CRC32(...))`（比对窗口由 checkpoint 配置推出，现场下限 10 min，见 §5.3） | 任一桶不一致 → 红（需人工复核，见 §6） | L2 |
| 14 | Checkpoint 成功率 | `/jobs/{jid}/checkpoints` → `history[].status` 近 10 次终态（`counts` 字段为 `completed` / `failed` / `in_progress` / `restored` / `total`，是累计值，只做展示）；容忍度取 `/checkpoints/config` 的 `tolerable_failed_checkpoints` | `tolerable_failed_checkpoints = 0`（现场，官方默认）时**任何一次 `FAILED` → 红**：那一次已经触发 failover、吃掉一次重启预算（与 #3 联动，文案写明因果）；> 0 时：有失败 → 黄，连续失败达到容忍值或持续 ≥ 2×interval → 红 | L3 |
| 15 | Checkpoint 时长 | `history[].end_to_end_duration`（**不是** `duration`，1.20 REST 文档字段名）与 `/checkpoints/config` 的 `timeout`（现场 10 min） | ≥ 80% timeout（现场 8 min）→ 黄；在 0 容忍下超时 = 失败 = failover，所以这是 #14 的先行指标 | L3 |
| 16 | Checkpoint 大小趋势 | `history[].state_size`（全量 state 大小）；**不要用 `checkpointed_size`**——现场开了增量 checkpoint，它只是本次增量，忽大忽小没有趋势意义 | 24h 增长 > 20% → 黄（state 失控） | L3 |
| 17 | 反压 | `backPressuredTimeMsPerSecond`（1.15+，取代 backpressure-level） | ≥ 500 → 黄；≥ 900 → 红 | L3 |
| 18 | 资源 | JM/TM 的 G1 GC 指标（`/jobmanager/metrics`、`/taskmanagers/{tmid}/metrics`，当晚实测存在：`Status.JVM.GarbageCollector.G1_Old_Generation.Count` / `.Time`、`Status.JVM.GarbageCollector.All.TimeMsPerSecond`）；`Status.JVM.Memory.Heap.Used / Max` 只展示；slot 使用率（现场两台共 12 slots） | **不按瞬时堆使用率判级**（G1 锯齿形，空载 standby 实测 66%）：Old GC 次数本轮增量 ≥ 1 → 黄；`All.TimeMsPerSecond` ≥ 200 → 黄、≥ 500 → 红（初值，P1 上线后按基线校准） | L3 |
| 19 | 目标端写入 | sink 的 `numRecordsOutPerSecond`、失败重试数；写入异常走**作业 `/exceptions` 里的 sink 栈**（评审改：Flink Doris Connector 走 Stream Load（2PC），错误在 connector 的 HTTP 响应里、**事后查不到**——`SHOW LOAD` / `ErrorURL` 是 Broker/Routine Load 的口径，对本链路不成立；`ErrorURL` 仅 StarRocks `SHOW LOAD` 路径适用，并入 §12.3 第 4 项确认） | 吞吐归零而源端有流量 → 红 | L3 |
| 20 | OOM / 进程重启（Standalone 专用） | **没有 `OOMKilled` 可查**（那是容器状态）。**首选纯 REST 信号**：`/taskmanagers` 的 TM `id`（形如 `10.178.8.132:41651-80cbbf`，进程重启后端口与后缀都会变）与上一轮比对，集合变了 = 有 TM 重启过；辅以 SSH 查 `-XX:HeapDumpPath`（现场 `/home/cdf-sa/flink/logs`）新 dump 与日志 `OutOfMemoryError` | TM id 变化或新增 dump → **红**。RocksDB 原生内存超限时进程是被**内核 OOM killer** 杀的，**不留 heap dump、日志里也没有 `OutOfMemoryError`**——TM id 变化是能同时覆盖两种死法的唯一信号 | L3 |
| 21 | 集群可达性与 HA 冗余 | `rest_url` 里的**每个**地址都查 `/overview`（TM 数、slot 总数）；全部连不上时**不逐个作业判**，整条链路判一次 | 全部连不上 → **`fail`**，文案「Flink 集群不可达（JM 可能已宕或正在切主）」；**只有一台连不上 → 红**（「HA 已失去冗余，另一台 JM 再出问题集群即不可用」）；TM 数低于基线（现场 2）或 slot 总数低于基线（现场 12）→ 红 | L0 |
| 22 | 容量趋势 | 上述指标日聚合 | 只给结论与扩容建议，不参与判级 | L4 |
| 23 | HA / checkpoint 共享存储 | 现场 HA 元数据、checkpoint、savepoint 同在 `/mnt/pos-update/flink-shared`（§5.0）。走 SSH 在**两台 Flink 主机**上各执行一次：`stat -f -c '%T' <dir>`（文件系统类型）+ `df -P <dir>`（水位）+ 写一个临时探针文件再删掉（可写性） | 两台的文件系统类型不一致或任一台不是网络文件系统 → **红**（「HA 依赖的共享存储不是同一份，切主后作业无法恢复」）；任一台不可写或命令超时（NFS 挂死的典型表现）→ 红；水位 > 80% → 红、> 70% → 黄。命令属于 Flink 采集器，**不加进 `COLLECTION_COMMANDS`**（那是 16 个 OS 指标的唯一权威）；只复用主机的 SSH 凭据与连接层 | L0 |
| 24 | 安全基线 | `/config` 的 `features.web-submit` / `web-cancel` | 为 `true` 且 REST 无认证 → 黄，文案写明「能连 8081 的人即可上传 jar 执行任意代码；关闭 `web.submit.enable` 只隐藏 UI，REST 仍接受提交，需网络 ACL 或反向代理收口」。只提示、不参与 `verdict` | L4 |
| 25 | Checkpoint 保留策略（可恢复性基线） | `/jobs/{jid}/checkpoints/config` 的 `externalization.enabled` / `delete_on_cancellation`（1.20 REST 字段名，源码 `CheckpointConfigInfo`） | `enabled = false` → **黄**，文案「作业一旦 `FAILED`，checkpoint 会被自动删除，只能从 savepoint 恢复或重新全量」。现场集群级未配（§5.0），与 #3 的 fixed-delay 预算叠加后风险最大，见 §12.1 第 10 条。只提示、不参与 `verdict`；拿不到（无运行作业）不出现 | L4 |

**「拿不到」一律不等于「正常」**（沿用 IIMS 既有口径，见
[数据库指标设计](2026-09-11-database-metrics-monitoring-design.md) §6.3）：
某项取不到 → 该项不出现在指标里、`messages` 记一条中文原因，**不得**用 0 或「-」冒充已采集。

**#12 / #12b 为什么这么定（#12b 仅 pipeline 形态适用）**：若现场用的是 Flink CDC Pipeline，DDL 由框架的
`schema.change.behavior` 自动处理，默认 `lenient`（可选 `exception` / `evolve` / `try_evolve` /
`lenient` / `ignore`）。`lenient` 的语义是「转换后下发，保证不丢数据」，源表**删列**时目标表
通常保留该列（值为 NULL）——所以「目标多出列」是**框架的预期行为，不是数据错误**，判红必然天天误报。
真正要抓的是反向：**源有列而目标没有**（DDL 没跟上，新数据直接丢）与类型不兼容。
`ignore` 最危险（DDL 事件被丢弃，下游静默错），所以单列成 #12b 判红；
`exception` 会让任何一次 DDL 直接停作业，判黄提醒值班。
YAML 里的这个值属于**作业配置**，实现时随链路配置一起录入 `flink_link`（不解析 YAML 文件，见 §8）。
**若最终确认是 SQL 作业**（形态待确认，见 §12.3 第 2 项），DDL 不会自动同步、#12b 不适用，
但 #12 的判据不变：「目标多出列」同样可能来自人工加列，仍然只记 `messages`、不判红。

### 4.3 HA 依赖：ZooKeeper 巡检项（2026-11-08 新增，现场 3 台 ZK）

Flink 若配了 ZooKeeper HA，**ZK quorum 就是整条链路的命脉**：quorum 丢多数派 ⇒ Flink 选不出
leader JM ⇒ 所有作业停摆且无法恢复，而 Flink 侧的现象只是「集群连不上」，根因查不出来。
所以 ZK 必须自己判，不能只靠主机巡检（主机全绿、quorum 照样可能已经散了）。

| # | 检查项 | 取值方式 | 默认判据 |
| --- | --- | --- | --- |
| Z1 | quorum 角色与多数派 | 每个节点的 `srvr`（Mode: leader / follower）；3 台逐台查 | **leader 数 ≠ 1 → `fail`**（选主失败或脑裂）；连得上的节点 < 2（多数派丢失）→ **`fail`** |
| Z2 | 节点存活 | `ruok` → `imok`；退路：TCP 2181 连通 + `srvr` 有响应 | 单节点连不上 → 红（已掉出 quorum，剩下的还能撑，但要马上修） |
| Z3 | 延迟与积压 | `mntr` → `zk_avg_latency` / `zk_max_latency` / `zk_outstanding_requests` | avg > 100 ms 或 max > 1 000 ms → 黄；`outstanding_requests` 持续 > 10 → 红 |
| Z4 | 连接 / watch / 临时节点 | `zk_num_alive_connections`、`zk_watch_count`、`zk_ephemerals_count` | 与基线比突增或突降 → 黄。**`ephemerals_count` 变化直接反映 Flink JM 掉线重连**，是 HA 抖动的先行指标 |
| Z5 | znode 数量与数据量 | `zk_znode_count`、`zk_approximate_data_size` | 日增长 > 20% → 黄（HA 元数据堆积，通常是作业反复重启留下的垃圾 znode） |
| Z6 | 快照 / 事务日志 / 磁盘 | `dataDir` 所在盘水位，`version-2` 目录大小，`autopurge.purgeInterval` 取值（2026-11-09 生产 zoo.cfg：**已开 =1h**、snapRetainCount=3，`dataDir=/home/cdf-sa/zookeeper/data`，**未配 dataLogDir → 事务日志与快照同盘**，只看这一块）。**盘归属待确认**：资产表是系统盘 100G + 数据盘分盘口径，`/home` 挂在哪块盘决定 Z6 看哪块（zk1 数据盘 1000G 给了镜像仓库与备份，ZK 若在系统盘 100G 上则空间紧得多） | 盘 > 80% → 红；`purgeInterval=0`（默认不清理）→ 黄并提示开启——**现场已开，该黄档不触发；判据保留防配置漂移与其余集群**。**各台盘容量不一（zk1 1000G 数据盘 / zk2、zk3 300G），水位一律按百分比判，禁止比绝对值**。磁盘涨满会让 ZK 掉出 quorum，连锁打死 Flink HA |
| Z7 | ZK JVM（**精确堆不可采，按近似组合判**） | §5.5 三条路径（AdminServer / 4lw / Prometheus provider）暴露的都是 ServerMetrics（`zookeeper_*`），**不含 JVM 堆与 GC**——精确堆只在 JMX（默认仅本地），不默认开（评审改）。近似组合：① ZK 进程 RSS 趋势（走既有主机巡检，ZK 主机已要求登记 `host_assets`）；② heap dump 目录新文件（现场配了 `HeapDumpOnOutOfMemoryError`）；③ `mntr` 的 `zk_open_file_descriptor_count` 突增 | heap dump 目录新增文件 → **红**（现场配了 `-XX:OnOutOfMemoryError=kill -9 %p`，**OOM 即进程被杀、该节点立刻掉出 quorum**）；RSS 逼近 `-Xmx1000m` 上限或 fd 数突增 → 黄 |
| Z8 | 版本一致性 | `mntr` 的 `zk_version` vs `lib/zookeeper-*.jar` 版本 | 不一致 → 黄（§5.0 的 `target/classes` 疑点：跑的代码可能不是 lib 里的 3.9.6） |

**「拿不到」同样不等于「正常」**：4lw 命令默认只放行 `srvr`（`4lw.commands.whitelist` 的默认值），
`mntr` / `ruok` / `stat` **默认是被禁的**——取不到就记 `messages`「mntr 未在白名单内，
延迟/连接类指标不可得」，Z3–Z5 不出现在指标里，**不得**按 0 判绿。采集路径见 §5.5。

**分工**：Z1–Z8 是**集群级**检查（IIMS 服务端直连 ZK 端口）；ZK 主机的磁盘 / 进程 / 端口 / CPU
走现有 `host_assets` 主机巡检，3 台 ZK 主机同样要登记进去，不在这里重复实现。

## 5. 采集实现

### 5.0 现场集群事实（2026-11-08；来源：`flink --version`、tar 包清单、`ps -ef`，以及当晚对两台 JM 的 REST 只读查询）

当晚查询的端点：`/config`、`/overview`、`/jobs`、`/jobs/overview`、`/jobmanager/config`、
`/jobmanager/environment`、`/jobmanager/metrics`、`/taskmanagers`、`/taskmanagers/{id}/metrics`，
两台 JM（`http://10.178.8.132:8081`、`http://10.178.8.133:8081`）各查一遍，全部 `GET`。

| 项 | 现场值 | 对本方案的影响 |
| --- | --- | --- |
| 集群拓扑 | **dfr-flink1 = `10.178.8.132`、dfr-flink2 = `10.178.8.133`**，两台**各跑 1 个 JM + 1 个 TM**（`/jobmanager/environment` 的日志文件名、`/taskmanagers` 的 TM 地址）；ZK 三台 = `10.178.8.125/126/127:2181`（`high-availability.zookeeper.quorum`） | `rest_url` 填两台、`zk_endpoints` 填三台 IP。**hostname ↔ IP 映射已确认（2026-11-09）**：dfr-zk1/2/3 = `.125/.126/.127`，报告节点名可直接用 |
| **全链路主机清单**（2026-11-09 用户提供，链路相关 15 台，全环境 29 台） | **链路 15 台**：ZK——dfr-zk1 `.125`（8C16G，系统盘 100G + 数据盘 1000G，**四合一混部：ZooKeeper + MySQL + 私有镜像仓库 + 数据备份服务**）、dfr-zk2 `.126` / dfr-zk3 `.127`（8C16G，100G + 300G）；源端 MySQL——dfr-db1/2/3 `.128/.129/.130`（32C64G，100G + 900G，mysql 集群）、dfr-db4 `.131`（8C16G，100G + 1000G，**mysql-client，坐实 = 备份服务器**）；Flink——dfr-flink1/2 `.132/.133`（8C16G，100G + 200G）；Doris——FE dfr-doris1/2/3 `.134/.135/.136`（8C16G，100G + 200G）、BE dfr-doris4/5/6 `.137/.138/.139`（8C32G，100G + 900G）。**周边 14 台**（不在本方案范围）：nginx×2（keepalived）、k8s-master×2、k8s-worker×8（其中 3 台跑 nacos / RocketMQ / Redis）、构建服务器、openresty 文件服务。全部 Ubuntu 24.04，虚拟化层为多 vSphere 集群（逐台 ESXi 宿主与存储池见
[生产环境部署清单](../reference/other/production-inventory.md)——含同宿主复用点分析：
zk3 与 doris-be3 同宿主 `10.191.5.14`，单宿主故障为相关性故障） |① **dfr-zk1 四合一**：ZK 与 MySQL + 镜像仓库 + 备份服务抢 IO/CPU/磁盘——Z3 延迟与 Z6 盘水位异常时，第一怀疑对象是同机其它三个应用（§12.1 第 6 条、§9.3 决策树）；它独有 1000G 盘正因承载镜像仓库与备份。② **db4 = 备份服务器坐实**（原「用途待确认」关闭）。③ **分盘口径**：所有节点系统盘 100G 独立、数据盘另挂——IIMS `disk_usage` 只看根分区（= 系统盘），数据盘须靠 `over_80_partitions`（仅 `/dev/` 本地盘）或 §4.2 #23 类 SSH 专项；**ZK `dataDir` 在系统盘还是数据盘待确认**（决定 Z6 水位看哪块）。④ **虚拟化层隔离良好但 IIMS 看不见 ESXi**：三台 ZK 分属三个 vSphere 集群三台宿主、flink1/2 也分属两集群两宿主（反亲和到位）；但 **flink1 与一台 k8s-worker 同宿主**（`10.190.2.215`）——宿主层噪声邻居风险 IIMS 主机巡检无法覆盖，仅作运维上下文。⑤ 29 台建议全部登记 `host_assets`（链路 15 台是本方案前置，周边 14 台随整体巡检覆盖）；盘容量多档不一，一切水位按百分比 |
| 部署模式 | **Standalone Session Cluster**（`StandaloneSessionClusterEntrypoint`） | 原稿的 K8s / YARN 假设作废；**没有 `OOMKilled` 这类容器状态**（#20 代替） |
| **HA** | **已启用**：`high-availability: zookeeper`，`zookeeper.path.root: /flink-ha`，`high-availability.storageDir: file:///mnt/pos-update/flink-shared/ha-storage`，`high-availability.jobmanager.port: 6123`（2026-11-09 flink-conf.yaml 确认，此前 REST 推断与此一致） | §12.3 原第 6 项有答案了。**哪台是当前 leader 从 REST 看不出来**：两台的 `/overview` 返回同一份集群视图（standby 也能答），所以采集不依赖知道 leader 是谁 |
| **共享存储** | HA 元数据、checkpoint、savepoint **同在一个挂载点**：`file:///mnt/pos-update/flink-shared/{ha-storage,checkpoints,savepoints}` | `file://` 跨两台能 HA，前提是这个路径在两台上是**同一个网络文件系统**（目录名 `flink-shared` 像是 NFS，**待确认**）。它是整个集群新的单点，见 #23 与 §12.1 第 9 条 |
| **State backend** | **`state.backend: rocksdb`**，`state.backend.incremental: true`，`state.backend.rocksdb.memory.managed: true` | **上一版「lib 没有 rocksdb jar ⇒ 堆内 HashMap」的推断撤回**：RocksDB 是默认发行版自带的（官方「State Backends」页原文：RocksDB is part of the default Flink distribution），不需要往 lib 放 jar。managed memory 1.34 GiB 归 RocksDB 用，不是闲置。注意现场用的是旧键 `state.backend`（1.20 文档用 `state.backend.type`，默认 `hashmap`）——旧键是否仍被读入，作业跑起来后看 `/jobs/{jid}/checkpoints/config` 的 `state_backend` 字段一眼即可确认 |
| Checkpoint | `interval 5min` / `timeout 10min` / `min-pause 1min` / `max-concurrent 1`；**未配** `tolerable-failed-checkpoints`（官方默认 **0**：一次 checkpoint 失败即 failover）；**未配** `execution.checkpointing.externalized-checkpoint-retention`（官方默认 `NO_EXTERNALIZED_CHECKPOINTS`） | #14 / #15 的阈值按这组值落地；**0 容忍 + 下一行的重启策略**是一条会让作业静默死掉的链，见 §12.1 第 10 条。保留策略为默认值时 checkpoint「only used to resume a job from failures」，作业进入 `FAILED` / 被取消后**自动删除**（源码 `CheckpointProperties.CHECKPOINT_NEVER_RETAINED`：Delete on failure / cancellation 均为 true）——预算用尽那一刻连重新提交的起点也没了。作业代码可能单独开启，作业跑起来后看 #25 |
| **重启策略** | **`fixed-delay`，`attempts: 3`，`delay: 30s`**（显式配置，覆盖了 1.20 开启 checkpoint 时的默认 `exponential-delay`） | fixed-delay 的次数是**作业生命周期总数、永不回血**（官方：「The number of times that Flink retries the execution before the job is declared as failed」，与 exponential-delay 的重置机制相对）。⇒ 原稿 #3 的「1h ≥ 5 次判红」在这里**永远到不了**——第 4 次失败作业就直接 `FAILED` 了。#3 改为按剩余重启预算判级 |
| 作业现状 | **当晚 `jobs-running = 0`，12 个 slot 全空**；`/overview` 计数 `jobs-cancelled = 3`，但 `/jobs` 与 `/jobs/overview` 都为空 | **这个集群上此刻没有在跑的 CDC 作业**（§12.3 第 7 项）。被取消的作业从作业列表里消失、只剩计数 ⇒ 「作业还在不在」只能拿 `flink_link.job_name` 去匹配，「列表里没有」必须判 `fail`（§5.1 已是这个口径） |
| REST 与 Web 提交 | `rest.bind-address: 0.0.0.0`、无认证、`/config` 的 `features.web-submit = true` / `web-cancel = true` | 能连 8081 的任何人都能**上传 jar 执行任意代码**、取消作业。官方说明 `web.submit.enable=false` **只隐藏 UI 入口，REST 照样接受提交**——真正的收口是网络 ACL / 反向代理。#24 判黄提示；IIMS 采集器**只许 `GET`**（§5.4） |
| REST 地址 | 两台都能访问，返回一致 | `rest_url` 填两台、每轮都探（不是「第一个通了就不管另一个」）：一台不通 = HA 冗余已失，判红（#21） |
| Flink home / JDK | `/home/cdf-sa/flink/apps/flink-1.20.5`；OpenJDK 11.0.32.1（Eclipse Adoptium），G1 GC | GC 指标名按 G1 落地：`Status.JVM.GarbageCollector.G1_Old_Generation.Count` 等（#18，当晚实测存在） |
| 主机硬件 | 每台 8 核、物理内存 15.1 GiB（`/taskmanagers` 的 `hardware`）；磁盘 300G（2026-11-09 主机清单） | 每台 JM 4 GiB + TM 4 GiB（两者 `memory.process.size` 都是 4096m）= 8 GiB，余量约 7 GiB 给 OS 与 RocksDB 之外的开销 |
| 默认并行度 | `parallelism.default: 2`（2026-11-09 flink-conf.yaml 确认） | slot sharing（默认开）下一条并行度 2 的链路单作业约占 2 slot——12 slot 的池子能容纳约 6 条这样的链路；slot 判级（#21 / §6.2）按此预算理解 |
| JM 内存 | heap ≈ **3.2 GiB**（`-Xms = -Xmx`）；当晚**零作业**时 heap used：`.132` 43%、`.133` **66%** | G1 下瞬时 heap 使用率是锯齿形的：**空载的 standby 也能到 66%**，按「堆 > 85%」判级会天天误报。#18 改判 Old GC 次数增量与 GC 耗时 |
| TM 内存 | task heap 1.43 GiB + framework heap 128 MiB、**managed 1.34 GiB（给 RocksDB）**、network 343 MiB；**6 slots / 6 cores，两台共 12 slots**；当晚零作业时 heap used 47% | RocksDB 的 state 在堆外（受 managed memory 约束），TM 堆压力主要来自 sink 缓冲与大事务，而 RocksDB 原生内存失控的表现是**进程被内核 OOM killer 杀掉、不留 heap dump**（#20） |
| OOM 诊断 | `env.java.opts.all` 里 `-XX:+HeapDumpOnOutOfMemoryError -XX:HeapDumpPath=/home/cdf-sa/flink/logs` | 只能抓 Java 堆 OOM；内核杀进程靠 TM id 变化识别（#20） |
| 本地临时目录 | 未配 `io.tmp.dirs` / `state.backend.rocksdb.localdir` | Standalone 下 `io.tmp.dirs` 默认 `java.io.tmpdir`（官方配置页），即 **`/tmp`**；RocksDB 未配 localdir 时落在 TM 临时目录（按 Flink 惯例，**未在 1.20 文档里查到原文**）⇒ RocksDB 工作文件与上传的 jar（`web.tmpdir: /tmp/flink-web-…`）都在根分区：根分区水位由现有主机巡检 `disk_usage` 覆盖；**`/tmp` 会不会被 `systemd-tmpfiles` 定期清理待确认**（被清掉会让长跑作业恢复失败） |
| lib 清单 | `flink-cep` / `connector-files` / `csv` / `json` / `scala_2.12` / `table-*` / `log4j×5` / **`mysql-connector-java-8.0.30`** / `flink-dist` | **没有** `flink-metrics-prometheus`（当晚 `/jobmanager/config` 也没有任何 `metrics.reporter` 键）⇒ P0 必须走 REST；**没有** CDC / Doris jar ⇒ 随作业提交，形态与版本从进程看不出来 |
| ZooKeeper | **3.9.6**，`-Xmx1000m`，`-XX:OnOutOfMemoryError=kill -9 %p`，classpath 有 `zookeeper-prometheus-metrics-3.9.6.jar` 与 jetty 9.4.58（AdminServer），混入 `target/classes` 源码构建目录；**2026-11-09 生产 zoo.cfg**：`autopurge.snapRetainCount=3`、`autopurge.purgeInterval=1`（**清理已开**）、`dataDir=/home/cdf-sa/zookeeper/data`（未配 `dataLogDir` → 事务日志同盘）、`server.1/2/3` 与三台 IP 对上、未配 `4lw.commands.whitelist`（**默认只 `srvr` 坐实**）、未配 `metricsProvider.className`（**Prometheus 路径排除**）、未配 `admin.enableServer`（默认开 8080） | ZK 是 HA 的命脉，**必须单独巡检**（§4.3 / §5.5）；堆一满进程直接被杀、掉出 quorum。autopurge 已开 ⇒ §4.3 Z6 的「未开清理」黄档现场不触发（判据保留防漂移）；4lw 只放行 `srvr` ⇒ Z3–Z5 开箱确实取不到，ZK 采集路径以 AdminServer 为首选（§5.5） |
| 其它 JVM 参数 | `-XX:MaxMetaspaceSize` 出现两次（256m 来自内存模型、1024m 来自 `env.java.opts.all`），后者生效 | 无害；`env.java.opts.all` 是拼接点，改配置时别再加重复项 |

**一个只有当晚才看得到的采集陷阱：REST 指标首读是陈旧的。**
第一次查 `.132` 的 `/jobmanager/metrics` 拿到 `numRunningJobs=2`、`taskSlotsAvailable=10`，
同一秒的 `/overview` 却是运行 0 个、空闲 12 个；之后每隔 6 秒连查三次，指标都变成了 0 / 12，
与 `/overview` 一致。`.133` 第一次查甚至返回空数组 `[]`，十几秒后才有值。
原因是 Web 端的 `MetricFetcher` **异步、按需**拉取指标：请求到来时先把缓存里的旧值返回，
再在后台更新（更新间隔 `metrics.fetcher.update-interval`，默认 10 s，官方配置页；
「更新后首次请求返回陈旧值」是已登记的问题 FLINK-32173）。而缓存可以旧到**作业取消之前**。
落地规则见 §5.1「指标预热」——不这么做，巡检会把一个早已停掉的作业报成「运行中」，
这正是本方案要抓的那种假绿。

**ZK 那份 classpath 里的一个可疑点**：`-cp` 里同时有 `zookeeper-server/target/classes`、
`build/classes` 这些**源码构建目录**和 `lib/*.jar`，说明这套 ZK 不是官方 binary 发行包解压出来的，
而是从源码构建（或混用了两种布局）。类加载顺序由 `-cp` 决定，`target/classes` 排在 jar 前面，
一旦构建目录里残留旧版本 class，就会出现「jar 是 3.9.6、跑的却是旧代码」这类难查的问题。
巡检用 Z8（`zk_version` vs jar 版本）兜，周检里核对一次（§9.2）。

**仍需 2 台主机上确认的三件事**（REST 看不到，命令见 §12.3 第 2 项）：

1. `/mnt/pos-update` 在两台上是不是**同一个** NFS（或其它共享文件系统）挂载——
   如果是两块各自的本地盘，HA 切换时新 leader 读不到对方写的 job graph 与 checkpoint，
   **HA 形同虚设**，而且平时一点症状都没有；
2. 该挂载点的类型：现有主机巡检的 `over_80_partitions` 只统计 `/dev/` 开头的本地块设备
   （`ssh_collector.py` 里的 `df -h | awk '$1 ~ /^\/dev\//…'`），**NFS 挂载不在它的覆盖范围内**——
   所以共享存储的水位必须由 #23 单独看，不能指望主机巡检；
3. `/tmp` 的清理策略（`systemd-tmpfiles`），见上表「本地临时目录」。

### 5.1 Flink 侧：REST 优先，Prometheus 可选

不新增常驻组件，走 Flink 自带 REST。**Flink REST 本身不提供任何认证**（无 Basic / Token / 会话），
官方立场是需要鉴权就在前面挂反向代理（见 FLINK-10371、FLINK-21108）：

```
GET /overview                           # 集群：TM 数、slot 总数/空闲、作业计数（不走指标缓存）
GET /jobs/overview                      # 一次拿全部作业：状态、tasks 计数、start-time
GET /jobs/{jid}/checkpoints             # counts + history（status / end_to_end_duration / state_size）
GET /jobs/{jid}/checkpoints/config      # interval / timeout / tolerable_failed_checkpoints / externalization / state_backend / checkpoint_storage
GET /jobs/{jid}/config                  # 作业级执行配置（重启策略，#3 的预算上限）
GET /jobs/{jid}/exceptions              # 根异常栈（截断首行入库）
GET /jobs/{jid}/metrics?get=numRestarts
GET /jobs/{jid}/vertices/{vid}/metrics?get=<算子指标>   # 逐算子、逐子任务
GET /taskmanagers                       # TM id 集合（#20 重启识别）与内存配置
GET /config                             # features.web-submit / web-cancel（#24）
```

- **认证**：`flink_link.rest_url` 默认只填地址（现场两台 `http://10.178.8.132:8081`、`http://10.178.8.133:8081`，无认证）。
  `flink_link` 保留**可选**的用户名 / 密码字段（走 `secretstore` 加密）供「前面挂了反向代理并开了
  Basic Auth」的集群使用，留空即不带 `Authorization` 头。**不要**为了"安全"给 Flink 配什么 token——
  它不认；401/403 一律按「集群不可达或需代理凭据」报中文原因；
- **一次调用取多个指标**：`metrics?get=a,b,c` 用逗号分隔，避免 N 次请求；
- **指标预热（硬规则，§5.0 当晚实测）**：所有 `…/metrics` 端点走 Web 端的异步缓存，
  **首读可能是任意旧的值**（实测拿到过作业取消之前的 `numRunningJobs=2`），也可能是空数组。
  因此：① **状态与计数类事实一律取 `/overview`、`/jobs/overview`、`/jobs/{jid}`**（直接问 Dispatcher，不走指标缓存），
  指标端点只用来取 lag / 反压 / GC 这类「本来就是指标」的值；② 每轮先把本轮要用的 `metrics?get=…` 全部打一遍
  当预热、丢弃结果，等待 `metrics.fetcher.update-interval` + 2 s（现场默认 10 s → 12 s）后再正式读；
  ③ 正式读仍返回 `[]` 或缺某个 key → 该项「不可得」，记 `messages`，**不得**按 0 判绿；
- 算子级指标（lag / 反压 / 记录错误）需要 `vertices` 路径。采集器先
  `GET /jobs/{jid}` 拿 vertices 列表，再按算子名匹配。
  **若是 pipeline 形态，拓扑由框架生成、不能像 SQL 作业那样自定义 uid**，只能按名字匹配：
  source / schema operator / sink 的名字形如 `Source: MySQL Source`、`Schema Operator`、
  `Sink: Doris Sink`——**这些字符串必须在 P0 用 `/jobs/{jid}` 实测拿到后写进常量表**，
  不要照抄本文或凭印象硬编码（随 CDC 版本、部署形态与 YAML 的 `name` 字段变化）。
  匹配策略用「前缀 + 关键字」而非全等，**匹配不到算子不判红**——
  记 `messages`「未找到 source 算子，延迟指标不可得」；
- 多子任务取**最大值**（最慢的那条决定链路时效），并在文案里标注「并行度 N，取最差」；
- **一个集群可能跑多条链路**（session cluster 是多作业共存的）：`/jobs/overview` 会返回全部作业，
  采集器按 `flink_link` 里配置的**作业名**筛选，匹配不到就报「集群上找不到该作业」并判 `fail`
  （不要静默跳过——作业被误删或被改名是需要人知道的）；同一作业名有多条（历史残留）时取最新一条并在
  `messages` 里注明。

可选增强（有 Prometheus 时）：打开 `flink-metrics-prometheus` reporter，用
`flink_taskmanager_job_task_operator_currentFetchEventTimeLag` 等名字直查，省掉
vertices 遍历与算子名匹配的脆弱性。**现场 lib 里没有这个 jar**（§5.0），
启用需要往 `$FLINK_HOME/lib` 放 jar 并重启 JM/TM，属于集群变更、要走运维流程，
所以**本方案默认零外部依赖、不把它当前置条件**；将来若集群因其它原因要重启，可顺带装上。

### 5.2 源端：binlog 可用性（最容易被忽略、后果最重）

```sql
SELECT VERSION();                          -- 先取版本，决定下一条用哪个语句
SHOW BINARY LOG STATUS;                    -- MySQL ≥ 8.4（8.4 已移除 SHOW MASTER STATUS）
SHOW MASTER STATUS;                        -- MariaDB / 5.7 / 8.0.x / 版本解析失败
SHOW BINARY LOGS;                          -- 只有文件名与大小，**没有时间戳**（评审改）：
                                          -- 拿最早文件名与 #9 异常文案互证用；实际保留窗口
                                          -- 只能按过期参数估算，或走 P1 的 SSH 取文件 mtime
SHOW VARIABLES LIKE 'binlog_expire_logs_seconds';  -- 8.0+（5.7 用 expire_logs_days）
SHOW VARIABLES LIKE 'log_bin';             -- 未开启直接判红
```

**版本分派复用现有实现**：`iims/core/db_checkers.py` 里已有
`_mysql_version_numbers` / `_replica_probe_style`（主从探测按 `VERSION()` 选方言，MariaDB 与
解析失败回旧语句）。Flink 采集器在服务端，不该 import core 的 `_` 私有名（AGENTS.md §4 第 7 条同口径），
实现时把版本解析提成 core 的公开函数，两处共用，**不另写一份版本判断**。

**为什么不比「消费位点文件 vs 最早 binlog 文件」**：Flink REST 不暴露 CDC 的消费位点。
官方文档只说明位点在每次 checkpoint 时以 INFO 日志
`Binlog offset on checkpoint {checkpoint-id}` 打印；去拉 TaskManager 日志解析，
日志会滚动、格式随版本变，太脆弱。所以位点丢失拆成事前、事后两项：

- **事后（#9）**：作业重启或恢复时要读的 binlog 已被清掉，根异常里会出现
  `no longer available on the server`。命中即红，这时已经是事故，只能重跑全量；
- **事前（#10）**：余量分两态算（评审补）——作业 RUNNING 时 = 保留窗口 − 消费延迟
  （MySQL 不会清理正被 dump 线程读取的文件，此时余量反映「落后多少」）；作业非 RUNNING
  时 = 保留窗口 −（now − 最近一次 completed checkpoint 时间），这才是字面意义的
  「还能停多久」，而且**只有这个态下公式还有输出**——lag 在作业停止时拿不到，
  只靠 lag 的实现会在最高危的窗口失明。这一项**必须每天都查**，不能只靠 lag；
  停止态判定进 P1（见 §11）。

已知局限：保留窗口按过期参数估算，**有人手工 `PURGE BINARY LOGS` 时估算会偏乐观**。
可选增强：源库主机已在 `host_assets` 里时，经 SSH 取最早 binlog 文件的修改时间，算出实际保留窗口。

### 5.3 目标端：一致性抽检

不做全库比对（代价不可接受），只对**关键表**做分桶比对：

```sql
-- 每个桶一次，桶数按表大小取 8/16/32
SELECT COUNT(*) AS cnt, SUM(CRC32(CONCAT_WS('#', id, update_time, status))) AS sig
FROM t
WHERE id % 16 = :bucket
  AND update_time < NOW() - INTERVAL :window MINUTE;   -- 避开未提交/在途事务与未提交的 sink 事务
```

- 两侧 `cnt` 与 `sig` 都必须一致；`sig` 用 `SUM(CRC32(...))` 而非 `BIT_XOR`，
  避免同值互相抵消；
- **比对窗口不是固定的 10 分钟，要由 checkpoint 配置推出来**：Doris sink 默认开两阶段提交
  （`sink.enable-2pc` 默认 `true`，Doris 官方「Writing Data to Doris」），数据要等 checkpoint 完成
  才对查询可见。所以目标端的「可见延迟」下限是 checkpoint 间隔，而不是 #5 的 source lag。
  窗口 = `interval` + 最近一次完成的 `end_to_end_duration` + 2 min，下限 10 min；
  现场 `interval = 5min`，checkpoint 若耗时 3 分钟窗口就是 10 分钟，耗时 8 分钟就得放到 15 分钟——
  写死 10 分钟会在 checkpoint 变慢时制造假红灯。目标端是否 Doris、是否 2PC 待确认（§12.3 第 4 项）；
- 窗口取 `update_time` 早于上述时点的数据，否则高峰期必然误报；
- 抽样表清单写在项目配置里（每项目 3–10 张核心表），**不自动全库发现**；
- **跨引擎的 CRC 口径差异是这一项的头号误报源**：MySQL 与 Doris / StarRocks 对同一份数据的
  字符串表示可能不同（`DECIMAL` 尾零、`DATETIME` 精度与 fractional seconds、`FLOAT/DOUBLE`
  的格式化、字符集与排序规则、`NULL` 在 `CONCAT_WS` 里的处理）。这些差异会让 `sig` 不等
  而数据其实是对的。三条硬要求：
  1. 参与 CRC 的列**只选主键 + 整型 + 时间戳**，不要放浮点与不定长文本；确需放 `DECIMAL`
     就先 `CAST(... AS CHAR)` 并统一精度；
  2. 每条链路上线时先跑一次**基线校准**（在确认数据一致的时点比一次），基线就不一致 ⇒
     是口径问题，先修比对 SQL，**不许**直接判红；
  3. 比对 SQL 两侧必须各自可解释：`messages` 里带上实际执行的语句与桶号，红灯时人能复算。

### 5.4 采集器约束

- 纯 `requests` + 标准库，**不引入 Flink 客户端 jar / JVM 依赖**；
- 单实例超时 5 s，失败重试 1 次（`GET` 幂等），仍失败则该实例 `fail` + 原因；
- **抢 `COLLECTION_LOCK`、锁内串行**（评审改：原稿「并发 4 + COLLECTION_LOCK 串行化」自相矛盾——那是全局单锁，拿住它就没有并发可言）。链路数多时轮次内总耗时 = 各链路顺序累加（§5.4 的「同集群只采一次」约束把集群级查询摊薄成一次，2 Flink + 3 ZK 的现场一轮约 30 s，含 12 s 指标预热等待，可接受；链路数 > 10 再评估是否放开为独立小锁）；
- 凭据（反向代理的 Basic Auth 口令、源库账号）走 `secretstore` 加密，**绝不进日志、不进报告**
  （[日志设计](2026-11-08-logging-design.md) 红线）；Flink REST 自身无认证（§5.1），
  所以 `rest_url` 是明文配置、**不算秘密**，但代理口令算；
- **一个集群一次 `/jobs/overview`，按作业名分发给各条链路**（session cluster 多作业共存），
  不要每条链路各拉一遍全量作业列表；集群不可达时所有链路共享同一次失败结论。
- **`rest_url` 支持多地址**（逗号分隔，现场 `http://10.178.8.132:8081,http://10.178.8.133:8081`）：
  **每轮每个地址都探**——数据取第一个成功的地址（两台返回同一份集群视图，§5.0 实测），
  另一台不通就按 #21 判红（HA 冗余已失）；全部失败才判集群不可达；
- **采集器只许发 `GET`**：Flink REST 无认证，`POST /jars/upload`、`PATCH /jobs/{jid}`（取消）这类写接口
  对任何能连上的人都开放（§5.0）。HTTP 客户端封装层只暴露 `get()`，单元测试钉住
  「采集代码里不出现 POST / PATCH / DELETE」，与 IIMS「系统全程只读、绝不代改」同一口径。

### 5.5 ZooKeeper 侧：三条路径，按可用性降级

ZK 3.9.6 的指标有三个入口，**优先级从高到低**，前一条取不到就退下一条，全程纯
`requests` + `socket`，不引入 ZK 客户端 jar：

1. **AdminServer（HTTP JSON，首选）**：`GET http://<zk-host>:8080/commands/srvr`、
   `/commands/mntr`、`/commands/ruok`（默认端口 8080，可用 `admin.serverPort` 改）。
   现场 ZK 的 classpath 里有 jetty 9.4.58 ⇒ AdminServer 大概率已启用；**2026-11-09 生产
   zoo.cfg 未配 `admin.enableServer`（默认开）**——静态配置层面没有禁用，剩下只是 8080
   可达性与防火墙，P0 curl 一次即知。
   返回 JSON，解析比 4lw 文本稳。
   > AdminServer 的 `/commands/mntr` 是否也受 `4lw.commands.whitelist` 限制，**我没核实**，
   > P0 实测时两条路径都试一次，按实测结果定采集顺序。
2. **4lw（TCP 文本）**：连 2181 发 `srvr` / `mntr` / `ruok`。
   **默认白名单只有 `srvr`**（官方 `4lw.commands.whitelist` 默认值），要用 `mntr` 得在 `zoo.cfg` 加
   `4lw.commands.whitelist=srvr,mntr,ruok,stat,cons`——这是**集群配置变更，要走运维流程**，
   没批下来之前 Z3–Z5 就是「不可得」，不能假装能采。
3. **Prometheus（2026-11-09 已排除）**：现场 lib 里虽有 `zookeeper-prometheus-metrics-3.9.6.jar`，
   但生产 zoo.cfg **未配 `metricsProvider.className`**（配了才有 7000 端口 `/metrics`）——
   **这条路现场不可用**，jar 在 lib 里只是随包分发。除非将来改 zoo.cfg 启用（集群变更，走流程）。

采集约束：

- 3 台节点并发查、单节点超时 3 s；**多数派与 leader 判定在服务端算**
  （连得上 ≥ 2 台且恰有 1 个 leader 才算 quorum 健康），不要信单台自报的 `Mode`；
- **同一个 ZK 集群只采一次**：多条 Flink 链路引用同一组 `zk_endpoints` 时结果共享
  （与 §5.4 的「一个集群一次 `/jobs/overview`」同口径），否则 3 台 ZK 会被打 N 遍；
- `dataDir` / `dataLogDir` 的盘水位与目录大小**不从 ZK 协议取**：
  走 3 台 ZK 主机的既有主机巡检（`host_assets` + SSH/agent），Z6 只负责把结论关联起来；
- ZK 无认证（4lw 与 AdminServer 默认都不鉴权），所以 `zk_endpoints` 是明文配置、不算秘密。

## 6. 三色判定与误报抑制

### 6.0 车道与检测点（先拍板，再谈判级——2026-11-08 评审新增）

现状事实：`alert_engine.process_alerts_for_run` 全仓**只有 `executor._worker` 一个调用点**
（巡检轮次车道）；定时采集车道（scheduler → `host_collect`，`COLLECTION_LOCK`）没有任何
告警检测路径。而 §8 把 Flink 采集「并入定时采集（1 min）」、§6.1 却把 `fail` 项接到
「轮次异常通知」——原稿这两处**互相打架**：1 分钟车道里链路 `fail` 了，既没有
`inspection_run` 可挂、`alert_engine` 也不会看它，最核心的 fail 通知在主车道上不存在。

**方案 a（2026-11-09 评审拍板采纳）**：

| 车道 | 跑什么 | 判级 | 通知 |
| --- | --- | --- | --- |
| **巡检轮次**（executor，一键巡检/到点触发） | 全量检查（§4.2 + §4.3）→ 报告卡片 | 完整三色判定；`fail` 项 → `verdict=fail` | `fail` → 轮次异常通知（飞书 + 邮件）；红色/黄色预警 → `alert_engine` 邮件 |
| **定时采集**（scheduler，1 min 轻量） | 状态/延迟/checkpoint/ZK quorum → 只写 `flink_metrics` / `zk_metrics` 与时序 | **不判级、不通知**（与时序趋势定位一致） | 无 |

- 红色预警的时效 = 巡检周期（到点巡检，分钟级），不是 1 分钟——**这是方案 a 明确接受的取舍**；
  若业务要求秒级发现，那是 Prometheus + 告警系统的职责（本方案非目标，§2）；
- 备选方案 b（若评审要求 1 分钟时效）：给定时采集车道新增轻量检测点（在 scheduler 采集
  收尾处调 `alert_engine`），**双发抑制依赖 `alert_records` 抑制窗口**（同一
  (scope+对象+metric+level) 两车道只通知一次）——机制现成但要写测试钉住，且 `fail` 项
  仍只在轮次车道报（轮次异常通知只有轮次能挂）。两案都改不了这个事实：**轮次异常通知
  只属于轮次**。
- §3 四类失效模式的**判定发生地**：A/B/C 三类在巡检轮次判（卡片 + 告警引擎）；D 类
  （集群/ZK 不可达）两条车道都能「发现」（轮次判级、定时车道只是数据断流——断流本身
  可作为巡检侧 `messages` 的旁证，不单独判级）。

**落地约束（拍板后补充，实现必须钉住）**：

- 定时车道**不得**写 `flink_check`、不得调用 `flink_verdict.verdict()`、不得构造
  `alert_records`；它只写 `flink_metrics` / `zk_metrics` / `metric_timeseries`。
  `flink_check` 是轮次车道独有的产物，`run_id` 不设可空。
- 判定层给定时车道的唯一出口是 `numeric_metrics()`（裸值副本，不含结论字段）；
  `FlinkCheck` 只由轮次车道构造，因此 `verdict` 收敛为 IIMS 的 `ok` / `fail` 两值，
  卡片三色由 `severity` 单独承载，`alerts` 承载「红色预警」、`warnings` 承载黄标。
- `tests/test_flink_lane_split.py`（T9）必须断言：定时车道落库记录里没有
  `verdict` / `severity` / `warnings` / `alerts` 任何字段，且轮次车道的 `fail` 项
  才会触发轮次异常通知。方案 b 的「两车道同触发只通知一次」测试**不需要**。

### 6.1 判定规则

实例三色 = 所有命中项中的**最差级别**。IIMS 的 `verdict` 只有 `ok` / `fail` 两值，
`warnings` 是黄标、不改变 `verdict`（AGENTS.md §4 第 1 条）。**红灯不能一律映射成 `fail`**：
执行器只要有一项 `fail` 就把整轮判 `fail`（`executor.py` 的 `result.fail_count`），
进而触发飞书 + 邮件的轮次异常通知。如果 checkpoint 偶发失败、反压升高这类红灯也算 `fail`，
值班群会被刷屏，轮次异常也就没人看了。

建议映射（**待评审确认，见 §12 待确认 1**）：

| 级别 | 命中项 | 落点 | 通知链路 |
| --- | --- | --- | --- |
| `fail`（链路不可用 / 已丢数据） | **Z1 quorum 无 leader 或丢多数派**、#21 集群全部不可达、#1 作业非 RUNNING（过宽限窗；**fixed-delay 预算用尽后的 `FAILED` 不再有宽限**）、#9 位点已丢、#12 源列缺失或类型不兼容、#12b `schema.change.behavior=ignore`、#13 两次复核仍不一致、`log_bin=OFF`（#10 的源端前置检查，§5.2） | `verdict=fail` | 轮次异常通知（飞书 + 邮件），连续失败升级 |
| 红色预警（可用但在恶化） | #3 重启预算将尽、#5 延迟、#7 全量卡死、#10 余量 < 6h、#14 checkpoint 失败（0 容忍下即一次 failover）、#17 反压、#18 GC 耗时、#19 吞吐归零、#20 TM 重启 / OOM、**#21 单台 JM 不可达（HA 冗余已失）、#23 共享存储异常**、**Z2 单 ZK 节点掉线、Z3 ZK 延迟、Z5 znode 暴涨、Z6 purge 未开 / 盘水位、Z7 ZK 堆** | `warnings` + 卡片红色标记，`verdict` 保持 `ok` | `alert_engine` critical 邮件（抑制窗口内只发一次） |
| 黄色预警 | 其余黄档（含 #24 安全基线、#25 checkpoint 保留策略） | `warnings` | `alert_engine` warning（#24 / #25 只进报告、不发通知：它们是常态配置问题，天天发等于噪声） |

与现有 `alert_engine` 同一条分工：**已判 `fail` 的不再进告警引擎**（参见
`alert_engine.py` 头注释「复制线程断……由轮次异常通知链路负责，两条链路不重复报警」）。
卡片徽标要区分红色预警与 `fail`，否则「结论正常 + 红色指标」并排会让人困惑；
红色预警在卡片上显示「需关注」，不显示「异常」。

必须抑制的四类假红灯（都真实发生过）：

| 场景 | 现象 | 抑制规则 |
| --- | --- | --- |
| **重启宽限** | 作业 `RESTARTING`，1 分钟内自愈 | `RESTARTING` 且 `numRestarts` 刚 +1 → 30 min 宽限窗内记黄不记红，窗口结束仍非 RUNNING 转红。**宽限只作用于作业状态，不豁免 #3 的预算判级**：fixed-delay 下这次重启已经永久用掉一次额度，自愈了也要报「剩 N/3」 |
| **全量阶段** | 全量快照时 lag 天然巨大 | `isSnapshotting=1` → lag 类（#5/#6）**不参与判级**，改看 #7 进度是否推进。现场 CDC 3.7.0 有此指标，不需要降级；**若将来接入 < 3.4 的集群**，判不出阶段时 lag 红档降为黄，`messages` 注明「无法判定是否处于全量阶段（需 Flink CDC 3.4+）」 |
| **Checkpoint 进行中** | 采到 `IN_PROGRESS` 计入失败 | 只统计 `COMPLETED` / `FAILED` 终态，`IN_PROGRESS` 不计入分母 |
| **比对窗口** | 高峰期两侧差几十行；checkpoint 变慢时 2PC 未提交的数据在目标端不可见 | 比对窗口按 §5.3 由 `interval` + 最近 checkpoint 耗时推出（下限 10 min）；仍不一致时先自动复核一次（间隔 2 min 重查），两次都不一致才判红 |

### 6.2 阈值分级（默认值，可按项目覆盖）

**阈值来源声明（对齐 AGENTS.md §4 第 4 条「每类阈值只有一个来源」，评审新增）**——
下表同一组数字服务两个用途，但**存储位置是两处、不许复刻**：

| 用途 | 唯一来源 | 可否按项目覆盖 |
| --- | --- | --- |
| **卡片三色展示定级**（§6.1 映射、§7 上色） | 实现时的展示定级常量模块（服务端，类比 `slow_sql_thresholds` 的定位；随 P0 落库） | 否——报告颜色对同一项目下所有 viewer 必须一致，不随个人配置漂移 |
| **主动告警**（`alert_engine` 邮件） | `dao/alert_rules.DEFAULT_THRESHOLDS` + 项目级自定义 | 是（v1.1.2 起的既有机制） |

两处默认值**刻意相同**（告警与报告不打架），但告警侧被项目覆盖后，卡片颜色**不跟着变**——
这是有意行为：报告展示「按系统基线看」，告警通知「按项目自定口径报」。Flink 指标加入
`alert_rules` 时**复用 `max_threshold` 按指标放宽值域的机制**（v1.1 为 `db_replication_lag`
建的，秒/次/小时类指标逐个登记单位与上限，见 §8 告警行），不要再新造校验。

| 指标 | 黄 | 红 |
| --- | --- | --- |
| 消费延迟 | 60 s | 600 s |
| 重启预算（`fixed-delay`，现场 attempts=3，**终身累计不回血**，见 §5.0） | `numRestarts` ≥ 1（文案「剩 N/3 次」） | `numRestarts` ≥ attempts − 1（再失败一次即 `FAILED`） |
| 重启次数（1h，**仅 `failure-rate` / `exponential-delay` 策略**时使用） | 3 | 5 |
| Checkpoint 失败（现场 `tolerable-failed-checkpoints` 未配 = 0） | — | 窗口内出现 1 次 `FAILED` 即红（0 容忍下每次失败都触发一次 failover、吃掉一次重启预算）；tolerable > 0 的集群回落到「1 次黄 / 3 次或 ≥ 2×interval 红」 |
| Checkpoint 时长（`end_to_end_duration`） | ≥ 80% × timeout（现场 8 min） | 超时即失败，按上一行判 |
| 反压占比 | 500 ms/s | 900 ms/s |
| 位点已丢 | — | 直接 `fail` |
| 分片不一致 | — | 直接 `fail`（两次复核后） |
| Binlog 余量（保留窗口 − 消费延迟） | < 24 h | < 6 h |
| TM GC（G1；**不看瞬时堆%**，锯齿形，空闲 standby JM 都能到 66%） | 相邻两轮 Old GC 次数增量 ≥ 1，或 `GarbageCollector.All.TimeMsPerSecond` ≥ 200 | `TimeMsPerSecond` ≥ 500，或发生 OOM（heap dump / 日志命中 / TM id 变化，见 #20）。200 / 500 为初值，P0 按实测校准 |
| 集群 slot（现场基线 2 TM / 12 slot） | 可用 slot = 0 **且**存在非 RUNNING 作业（排队中）——满载本身是正常稳态，单独判必误报（评审改） | TM 数 < 2 或 slot 总数 < 12（低于基线） |
| JM 冗余（`rest_url` 两个地址逐个探测） | — | 单个地址不可达 = 红（HA 冗余已失，再挂一台就全停）；全部不可达 = 直接 `fail` |
| 共享存储（`/mnt/pos-update/flink-shared`，两台 SSH 各查一次） | 水位 > 70% | 水位 > 80%、写探测失败 / 超时、两台挂载源不一致或不是网络文件系统（= 假 HA，见 #23） |
| 安全基线（#24） | `web.submit.enable=true` 且 REST 无认证 | —（只进报告，不发通知） |
| Checkpoint 保留（#25） | `externalization.enabled=false`（FAILED 后 checkpoint 被删） | —（只进报告，不发通知） |
| ZK quorum | 单节点连不上（Z2） | leader ≠ 1 或多数派丢失（Z1）→ 直接 `fail` |
| ZK 延迟 | `zk_avg_latency` > 100 ms 或 `zk_max_latency` > 1 000 ms | `zk_outstanding_requests` 持续 > 10 |
| ZK JVM（现场 `-Xmx1000m`，精确堆不可采，见 Z7 近似组合） | RSS 逼近堆上限或 fd 数突增（`zk_open_file_descriptor_count`） | heap dump 目录新增文件 = 已发生 OOM（会被 `kill -9`，节点掉出 quorum） |
| ZK 数据盘（现场 `dataDir=/home/cdf-sa/zookeeper/data`，未配 `dataLogDir`：事务日志同盘；三台盘容量不一 1000G/300G/300G，**按百分比判**） | `autopurge.purgeInterval=0`（**现场已开 =1h，不触发**；判据保留防漂移） | 盘水位 > 80% |

上表是**展示定级的默认值**（固定）；主动告警侧同样以这组数字为 `DEFAULT_THRESHOLDS` 的
初值，走 `alert_rules` 项目级覆盖——两侧各自的唯一来源见本节开头的声明表。

## 7. 报告卡片

一次巡检产出**每链路一张卡片**，与现有 DB / 主机卡片并列复用 `.db-card` 骨架
（不用 flex/grid，保持 Qt 富文本预览兼容，见
[报告布局](../dev/report-layout.md)）：

```
┌──────────────────────────────────────────────────────────────┐
│ 订单库→Doris · MySQL CDC · N 项检查 · 3.2 s       [异常]      │
├──────────────────────────────────────────────────────────────┤
│ 作业状态    RUNNING(预算剩 1/3) ▲ 消费延迟   1 842 s ▲        │
│ Checkpoint  9/10 成功 ▲           反压       780 ms/s ▲       │
│ Binlog 余量 3.1 天                一致性     2 桶不一致 ▲     │
│ TM GC       Old +0 · slot 12/12（用/总）                      │
│ ZK quorum  1 leader + 2 follower                              │
│                                                              │
│ 说明：延迟持续上升 47 分钟；反压集中在 sink 算子。            │
│ 处置：确认 Doris 写入失败（见作业 exceptions 的 sink 栈），    │
│       修复后无需重跑。                                        │
└──────────────────────────────────────────────────────────────┘
```

> 示例口径（评审改）：「N 项检查」= 本轮实际命中的检查项数（**动态**，别在实现里写死 18/25）；
> slot 一律「已用/总数」；处置文案不得引用查不到的字段（原示例的 `ErrorURL 有 12 条`
> 已随 #19 口径修正删去）。

规则：

- 指标网格**自动铺排**（短指标两两并排、长值独占整行），不硬编码指标清单——
  否则新增检查项会从报告里静默消失；
- **红灯必须带处置建议**，且建议要可执行（「重启作业」不算建议，
  「binlog 位点已丢，savepoint 里的位点同样不可用，只能重新全量同步」才算）；
- 汇总区单独统计 Flink 链路（不并入 HTTP 总览，口径与 DB 分区一致）。

## 8. 与 IIMS 集成

服务端是唯一主线，桌面端（v1.0 起冻结）**不接**。

| 层 | 落点 | 说明 |
| --- | --- | --- |
| 配置 | 新表 `flink_link`（`project_id` / `name` / **`rest_url`（多地址，逗号分隔）** / `cluster` / **`job_name`** / **`zk_endpoints`（可选，`host:port` 列表）** / `source_kind` / `target_kind` / `consistency_tables` / `schema_change_behavior` / `enabled`）+ 可选代理凭据走 `secretstore` | 与 `host_assets` 同款「表为唯一权威」，不写项目 JSON。**`job_name` 是承重的**：session cluster 上多作业共存，靠它从 `/jobs/overview` 里挑出本链路（§5.1）。现场 `rest_url` = `http://10.178.8.132:8081,http://10.178.8.133:8081`（两台都跑 JM，REST 看到的是同一份集群视图；每轮**两个都探测**，单个不通即 #21 红），`zk_endpoints` = `10.178.8.125:2181,10.178.8.126:2181,10.178.8.127:2181`。**不解析集群上的 YAML / SQL / conf 文件**（会随发布漂移）：`schema_change_behavior`、抽样表清单等在 Web 页面录入，录入即权威 |
| 采集 | `iims_server/collector/flink_collector.py` + `zk_collector.py` | 纯 HTTP / socket；`check_link(link, _client=None)`、`check_quorum(endpoints, _client=None)` 注入假客户端，测试不连真集群。**链路 15 台主机必须登记进 `host_assets`**（§5.0 清单；主机层故障会带走整个集群，只巡检 REST 会漏——尤其 dfr-zk1 四合一混部）；周边 14 台随整体覆盖 |
| 调度 | **两条车道（§6.0，评审改）**：定时采集（scheduler，1 min 轻量：状态/延迟/checkpoint/ZK quorum → 只写 `flink_metrics`/`zk_metrics` 与时序，**不判级不通知**）；巡检轮次（executor）跑全量检查（§4.2 + §4.3，含一致性）→ 卡片与三色判定 | 复用 `COLLECTION_LOCK`，**单 worker**；同一 Flink 集群与同一 ZK 集群**每轮各采一次**，结论分发给引用它们的链路（§5.4 / §5.5）；方案 b（定时车道加检测点）若被 §12.3 第 10 项采纳，再补轻量检测点与双发抑制 |
| 存储 | `flink_metrics`（链路明细）+ `zk_metrics`（quorum 明细，按 `zk_endpoints` 去重存一份）+ `metric_timeseries`（趋势，前缀 `flink_` / `zk_`） | 保留期沿用分级策略；ZK 的 `ephemerals_count` / `znode_count` 必须进时序，它们是 HA 抖动的先行指标（§4.3 Z4/Z5） |
| 页面 | `routes_monitoring_flink.py`（页面 / 写操作 / API 三分，遵守 [split-routes-monitoring](../dev/split-routes-monitoring.md)） | 链路列表 + 单链路指标 + 历史趋势 |
| 报告 | `reporter` 新增「数据同步巡检」分区 | 卡片见 §7 |
| 告警 | `alert_engine` 新增（含单位与值域上限，登记进 `METRIC_MAX_THRESHOLDS`，复用 `max_threshold` 机制——评审补）：`flink_lag_seconds`（秒，86400）/ `flink_restarts`（次，100）/ `flink_checkpoint_failed`（次，100）/ `flink_binlog_margin_hours`（小时，168）/ `zk_outstanding_requests`（个，10000）/ `zk_fd_count`（个，100000，替代原 `zk_heap_usage`——精确堆不可采，见 Z7）/ `zk_data_dir_usage`（百分比，100） | 只接 §6.1 的红色 / 黄色预警项；`fail` 项（ZK 丢多数派、位点已丢、作业不可用等）走轮次异常通知，**不进告警引擎**，避免两条链路重复报警。**告警对象标识（评审定）**：`AlertTrigger.ip` 列填 **`flink_link.name`（链路名）**，ZK 集群级指标填 `zk:<endpoints 摘要>`——多链路共用集群时抑制键不互吞，`alert_records.ip` 是文本列无格式约束（与 DB 侧 `host:port` 同思路） |
| 角色 | 沿用 4 角色：配置链路 = 管理员/项目负责人，查看 = 只读 | 行级过滤按项目作用域，`scope` 为 DAO 第一个位置参数 |

## 9. 人工巡检 SOP（值班可直接照做）

### 9.1 每日（3 分钟，看 7 个数字）

1. **ZK quorum 是否完整**：3 台里是不是恰好 1 个 leader + 2 个 follower（HA 的根，先看它）；
2. 集群还在不在：`.132` / `.133` **两个** Web UI 都要能打开（只开得了一个 = HA 冗余已失），
   TM 数与 slot 总数是否等于基线（2 TM / 12 slot）；
3. 作业状态是不是 `RUNNING`，`numRestarts` 是否增加——现场 `fixed-delay` 3 次是**终身额度**，
   用掉一次就少一次（§5.0），今天 +1 也要追原因；
4. 消费延迟是否在涨（看趋势，不看单点绝对值）；
5. Checkpoint 近 10 次有没有失败、时长是否逼近 timeout；
6. **Binlog 余量还剩几天**（这一项决定「出事能不能救」）；
7. 一致性比对是否有红桶。

### 9.2 每周（15 分钟）

- state 大小（`state_size`）与 checkpoint 耗时（`end_to_end_duration`）的周增长（决定要不要扩资源）；
  现场是 RocksDB 增量 checkpoint（§5.0），顺带看 Old GC 次数、slot 占用
  （12 slot 是否长期占满，满了新作业就起不来）；
- **共享存储**：两台上 `df -hT /mnt/pos-update/flink-shared` 的挂载源是否**同一个**、类型是否是网络文件系统、
  水位与周增长（ha-storage / checkpoints / savepoints 全在这一块盘上，#23）；
- **重启预算**：每个作业的 `numRestarts` 还剩几次（`fixed-delay` 不回血，用完那次失败就是 `FAILED`）；
- 源端/目标端表结构变更记录与作业是否同步（DDL 是静默错误的头号来源）；
  pipeline 形态下还要确认 `schema.change.behavior` 没被改成 `ignore`（#12b）；
- 并行度、checkpoint 间隔、内存配置与基线是否一致（配置漂移）；
- **ZK 侧**：`zk_version` 与 `lib/zookeeper-*.jar` 是否一致（Z8，§5.0 的 `target/classes` 疑点）、
  `znode_count` / `approximate_data_size` 周增长（Z5）、`autopurge` 是否开着（Z6）、
  3 台的 heap dump 目录有没有新文件（Z7，现场 `OnOutOfMemoryError=kill -9`）；
- 报告里 lag P95 的七日曲线，提前发现容量拐点。

### 9.3 故障决策树

```
REST 打不开 / 作业全不见
├─ **先查 ZK quorum**（3 台逐台 `srvr`，看 leader 数与可连通数）
│  ├─ leader ≠ 1 或只连得上 ≤1 台 → 根因在 ZK：Flink 选不出 leader JM，作业全停
│  │     → 先修 ZK（进程 / 磁盘 / 网络），**别急着重启 Flink**；ZK 恢复后 JM 会自动选主
│  │     → 若异常的是 dfr-zk1（.125）：它四合一混部 ZK + MySQL + 镜像仓库 + 备份服务
│  │       （§5.0 主机清单）——先看同机三个应用的 IO/CPU/磁盘（主机巡检证据：
│  │       MySQL 写入 / 镜像仓库推送 / 备份任务高峰都会拖累 ZK）
│  │     → 若 ZK 数据目录被清过或 myid 变了，HA 元数据丢失，作业需手工重新提交
│  └─ quorum 正常 → 往下看 Flink 侧
└─ Flink 侧：
   ├─ 两台 Flink 都查（HA 下 leader 会漂移，只查一台会误判）：JM 进程在不在、8081 谁在监听
   ├─ 只有一台不通 → 集群还在跑（另一台 JM 接管），但 HA 冗余已失：查那台主机与进程，
   │                 **别动另一台**
   ├─ JM 进程都没了 → 拉起集群；HA 已启用（ZK + `/mnt/pos-update/flink-shared/ha-storage`），
   │                 作业元数据在共享存储里，JM 选主后会自动恢复；**共享存储不可读时恢复不了**，
   │                 先查 #23 再拉 Flink
   └─ JM 在但 REST 不通 → 查 8081 监听与中间防火墙（REST 绑 0.0.0.0），别急着重启集群

作业 FAILED（不是 RESTARTING）
├─ 先看 `numRestarts`：= attempts（现场 3）→ `fixed-delay` 预算用尽，集群**不会再自己重试**
│     → 修根因后找恢复起点：
│       ├─ #25 显示开了保留（`externalization.enabled=true`）→ 从最近一次 completed checkpoint
│       │     重新提交（`flink run -s <chk-path>`，路径在 `/jobs/{jid}/checkpoints` 的
│       │     `latest.completed.external_path`——**该字段在 NO_EXTERNALIZED（现场默认）下为空**，
│       │     所以这条分支必然排在「开了保留」之后；或直接找
│       │     `/mnt/pos-update/flink-shared/checkpoints/<jid>/chk-*`）
│       ├─ 没开保留 → checkpoint 已随 FAILED 被删，只能从 `savepoints/` 下最近的 savepoint 起
│       └─ 两者都没有 → 只能重新全量（并确认 binlog 余量够不够撑完全量，#10）
└─ 预算没用完就 FAILED → 不可恢复异常（如 binlog 位点丢失 #9），按对应分支处理

延迟上涨
├─ 有反压？
│  ├─ 是 → 定位反压算子（busyTime 最高的那个）
│  │       ├─ sink 侧 → 查目标库写入失败/慢（Doris ErrorURL、连接池、主键冲突）
│  │       └─ 中间算子 → 扩并行度 or 加 TM（注意：改并行度必须走 savepoint）
│  └─ 否 → 源端问题
│          ├─ binlog 位点被 purge → 【事故】停作业 → 重新全量
│          ├─ 源库长事务/大事务 → 联系 DBA，事务提交后自动恢复
│          └─ 上游确实没流量 → 正常，看 sourceIdleTime 确认闲置
├─ 作业反复重启
│  ├─ TM 反复重启（现场是 Standalone，没有 OOMKilled 可看；#20 看 TM id 是否变化）
│  │     ├─ heap dump 目录有新文件 / 日志有 `OutOfMemoryError` → 堆不够，调 TM task heap
│  │     └─ 没有 dump、日志戛然而止 → 多半是**内核 OOM killer**（RocksDB 用的是堆外 native 内存）：
│  │           `dmesg -T | grep -i 'killed process'`；处置看 managed memory 与主机余量，别只加堆
│  ├─ Old GC 频繁但没 OOM → state 已在 RocksDB（堆外），堆压力多来自 sink 攒批缓冲 / 大事务 /
│  │     宽表反序列化：查 Doris sink 的 buffer 配置与源端大事务，再决定加 task heap
│  ├─ Checkpoint 超时（现场 timeout 10 min、0 容忍 → 每次超时都是一次 failover）
│  │     → 先查共享存储 `/mnt/pos-update/flink-shared`（#23：写探测耗时、水位、NFS 服务端），
│  │       再看 RocksDB 本地目录（默认 `/tmp`）所在盘；根因在存储时**加资源无效**
│  └─ 记录处理错误（#11）持续增长 → 源表结构变更，补 schema 或升级 CDC 版本
└─ 数据不一致
   ├─ 先看记录处理错误数与 DDL 差异（多数根因在这里；pipeline 形态还要看 schema.change.behavior）
   ├─ 再排除比对口径问题（§5.3：跨引擎 CRC 表示差异，基线校准没过就不算数据问题）
   └─ 确认是丢了增量 → 单表重跑：停作业(savepoint) → 目标表按主键区间补 → 从 savepoint 恢复
```

### 9.4 严禁动作（写进值班红线）

- **不要**直接 `cancel` 不带 savepoint —— 位点丢了，只能全量重跑；
- **不要**用 `startup-mode=latest-offset` 重启 —— 看起来立刻恢复，实际静默丢掉整段数据；
- **不要**在没想清楚恢复方式时重启 JM —— 现场 HA 已启用，但也要等 standby 接管完再动另一台，
  **不要两台同时重启**（会连带触发全量恢复甚至丢状态）；
- **不要**手工删 `/mnt/pos-update/flink-shared` 下的 `ha-storage` / `checkpoints` / `savepoints` ——
  `ha-storage` 是 JM 选主后恢复作业的唯一依据，`checkpoints` 是 `FAILED` 后重新提交的唯一起点；
  清理只靠 Flink 自己的 retained checkpoints 机制；
- **不要**在作业运行时 `TRUNCATE` 目标表 —— 会和正在写入的增量打架；
- **不要**随手改并行度 —— 需要 `--allowNonRestoredState` 或先重建 savepoint，否则起不来；
- **不要**在源库 `PURGE BINARY LOGS` —— 先确认所有下游消费位点；
- **不要**只重启 TM 就往 `$FLINK_HOME/lib` 塞新 jar（如 Prometheus reporter、connector / JDBC 驱动）——
  JM 与 TM 的 classpath 要一致，混着来会出现「作业能提交但运行时 `ClassNotFoundException`」；
- **不要**同时重启多台 ZK，也**不要**清 ZK 的 `dataDir` / `dataLogDir` ——
  quorum 丢多数派会直接打死 Flink HA；清数据目录等于丢掉 leader 选举与作业恢复元数据。
  要清理只能靠 `autopurge`（Z6）或停单台、逐台做。

## 10. 测试策略

遵守既有红线：**测试与冒烟绝不连真实集群、不发真实请求**（AGENTS.md §2 第 2 条）。

| 用例组 | 覆盖 |
| --- | --- |
| `test_flink_collector.py` | 假 REST 客户端：状态异常 / 重启宽限 / 全量阶段抑制 / 指标缺失不冒充 0 / 多子任务取最差 / **算子名匹配不到时降级不判红** / 超时与 401 / **指标预热：首读返回陈旧值或 `[]` 时以 12 s 后的二读为准，状态与计数只认 `/overview` / `/jobs/overview`**（FLINK-32173 那晚的 `numRunningJobs=2` vs 实际 0 做成固定用例） / **重启预算：fixed-delay attempts=3 时 `numRestarts` 0→正常、1→黄、2→红，策略换成 `failure-rate` 时回落到 1h 增量口径** / **#25 `externalization.enabled=false` 判黄且不进 `verdict`** |
| `test_flink_cluster.py` | 集群不可达只判一次 `fail`（不逐作业重复报）、**多地址 `rest_url` 每轮全部探测（单个不通判红、全部不通才判 `fail`；不是「第一个通了就停」）**、TM 数 < 2 或 slot < 12 判红、**TM id 集合与上一轮不同判红（覆盖内核 OOM killer，无 heap dump 也要报）**、**按 `job_name` 筛选**（找不到作业判 `fail`、同名多作业取最新并注明）、heap dump 目录新增文件判红（重定向到临时目录，**不碰真实路径**）、**#23 共享存储：两台 `%T` 不一致 / 非网络文件系统 / 写探测超时各判红（假 SSH）**、**#24 `web-submit=true` 判黄不进 `verdict`** |
| `test_flink_client_readonly.py` | **GET-only 守卫**：REST 客户端类只暴露 `get()`，扫描采集器源码不得出现 `post` / `patch` / `delete` / `/jars/upload` / `/jars/{id}/run` / `yarn-cancel`（巡检系统全程只读，§5.4） |
| `test_flink_zk.py` | 假 4lw / AdminServer 响应：leader ≠ 1 判 `fail`、只连上 1 台判多数派丢失、单台掉线判红不判 `fail`、**`mntr` 不在白名单时 Z3–Z5 记「不可得」而非按 0 判绿**、`purgeInterval=0` 判黄、同一 ZK 集群被多链路引用只采一次 |
| `test_flink_checkpoint.py` | 成功率统计只算终态（`IN_PROGRESS` 不进分母）、**`tolerable_failed_checkpoints=0` 时一次 `FAILED` 即红、> 0 时回落到连续失败口径**、时长取 `end_to_end_duration`（**不是** `duration`）逼近 timeout 的 80% 判黄、state 大小取 `state_size`（**不是** `checkpointed_size`，增量 checkpoint 下后者只是增量） |
| `test_flink_binlog.py` | 假 cursor：根异常文案命中判 `fail`、余量（保留窗口 − 延迟）分档、`log_bin=OFF`、8.4 走 `SHOW BINARY LOG STATUS` / 其余走旧语句 |
| `test_flink_consistency.py` | 桶比对一致/不一致、窗口前移、二次复核才判红 |
| `test_flink_schema.py` | 假 `information_schema` 行：源列缺失判 `fail`、**目标多出列只记 `messages`（lenient 预期行为，不得判红）**、类型不兼容判红、`schema.change.behavior` 为 `ignore` 判红 / `exception` 判黄 / `lenient` 正常 |
| `test_report_flink.py` | 卡片渲染、红灯带处置文案、无实例时不渲染分区（兼容旧报告） |
| `test_flink_routes.py` | 项目隔离（A 项目看不到 B 项目链路）、只读角色不能改配置 |
| `test_flink_lane_split.py` | **§6.0 车道分工（评审新增）**：定时采集落库的记录只含 metrics（无 verdict/warnings）；轮次车道判级且 `fail` 项触发轮次异常通知（executor 集成路径）；若 §12.3 第 10 项采纳方案 b，补「两车道同触发只通知一次」（依赖 `alert_records` 抑制窗口） |

落盘类用例必须重定向 `config.DATA_DIR` / `REPORTS_DIR`（AGENTS.md §2 第 3 条）。

## 11. 分期落地

| 期 | 内容 | 交付判据 |
| --- | --- | --- |
| **P0**（1 周） | 先跑 §12.3 第 2 项那组现场确认命令（形态 / CDC 版本 / 算子名 / 共享存储 / ZK 采集路径）→ 采集器（含指标预热）+ 集群可达性(#21，**`.132` / `.133` 两个地址每轮都探**) + **ZK quorum（Z1/Z2，只用默认放行的 `srvr`，不需要集群配置变更）** + 状态/重启预算/延迟/checkpoint + 共享存储 #23 + 报告卡片。**前置条件：集群上要有一条真实在跑的 CDC 作业**——2026-11-08 当晚 `jobs-running = 0`（§5.0），算子名常量表只能从运行中作业的 `/jobs/{jid}` `vertices` 实测，没有作业 P0 交付不了 | 一条真实链路能出卡片，红灯能说清原因；算子名常量表有实测依据；ZK 丢多数派、单台 JM 掉线、共享存储挂死都能被立刻发现 |
| **P1**（1 周） | binlog 余量（**两态**：RUNNING 差分 + **非 RUNNING 停止态**「保留窗口 − 距最近 completed checkpoint 的时长」，§4.2 #10）+ 位点丢失异常匹配 + 反压 + ZK 的 Z3–Z8（依赖 `mntr` 白名单或 AdminServer / Prometheus，见 §5.5；**Z7 按近似组合落地**）+ 告警规则接入（可选：SSH 取最早 binlog 文件时间） | binlog 余量不足能提前一天预警（含作业停止期间）；ZK 延迟 / znode / 磁盘能出趋势 |
| **P2**（1–2 周） | 一致性抽检 + 字段漂移比对 + 趋势页 | 能发现一次真实的静默数据错误 |
| **P3** | 多集群管理、链路拓扑视图 | 按需 |

## 12. 风险与开放问题

### 12.1 风险

1. **算子名匹配脆弱**：算子名随部署形态、CDC 版本与 YAML `name` 字段变化；若是 pipeline 形态，
   拓扑由框架生成、**不能自定义 uid**（见 §5.1），只能按名字前缀 + 关键字匹配。
   缓解：P0 实测后把名字写进常量表并配单元测试固定；匹配不到一律降级为「指标不可得」而非判红；
   现场**没有** Prometheus reporter（§5.0），所以这条脆弱性绕不过去，只能做扎实。
2. **多子任务取最差是否合理**：单并行度热点会让整条链路判红，但这是真实问题（该扩并行度）。
   保留「取最差」，文案里标出并行度与最差子任务序号，便于定位。
3. **一致性比对成本与口径**：大表 `SUM(CRC32(...))` 会扫全表，只允许配 3–10 张核心表、
   必须走索引列分桶、禁止对无主键表配比对；更麻烦的是**跨引擎的字符串表示差异**会造成假红灯，
   必须按 §5.3 的三条硬要求（限定列类型、上线前基线校准、比对 SQL 可复算）执行。
4. **Binlog 余量是估算值**：按过期参数推算保留窗口，手工 `PURGE` 会让它偏乐观（§5.2）。
   #9 事后判定兜底，但那时已经是事故；SSH 取文件时间的增强建议放进 P1。
5. **HA 已确认启用，但它把单点从 JM 挪到了 ZK 和共享存储上**（§5.0）：`high-availability: zookeeper`，
   两台各一个 JM，REST 看不出谁是 leader（standby 也返回同一份集群视图）。
   缓解：`rest_url` 填两个地址、**每轮都探**（一台不通判红，#21）；2 台 Flink + 3 台 ZK 主机全部纳入
   `host_assets`；§9.3 的「REST 打不开」分支**先查 ZK quorum 再查 Flink**；共享存储见第 9 条。
6. **ZK 是 HA 的单点集群，而它自己的默认配置对巡检不友好**：
   - `4lw.commands.whitelist` **默认只放行 `srvr`**（2026-11-09 生产 zoo.cfg 未配该项，默认坐实），
     `mntr` / `ruok` 默认被禁 ⇒ Z3–Z5 开箱取不到，
     要么走 AdminServer（默认 8080，`/commands/mntr`），要么申请改 `zoo.cfg`（集群变更，走流程）；
   - ~~`autopurge.purgeInterval` 默认 0（不清理）~~ **2026-11-09 生产 zoo.cfg 已开（=1h、
     snapRetainCount=3）**——该风险在现场不成立，Z6 的「未开清理」黄档不触发、判据保留防配置
     漂移；磁盘水位仍是每日必看（事务日志与快照同盘，见 §4.3 Z6）；
   - ZK `-Xmx1000m` 且 `OnOutOfMemoryError=kill -9 %p` ⇒ **堆一满进程直接被杀**，
     znode 数量失控（Z5）与堆 OOM（Z7）是同一条因果链的两端；
   - **dfr-zk1（.125）四合一混部**（2026-11-09 资产表：ZooKeeper + MySQL + 私有镜像仓库 +
     数据备份服务）：同机三个应用的 IO/CPU/磁盘压力都会直接拖累 ZK——quorum 延迟（Z3）异常、
     盘水位（Z6）异常时，**第一怀疑对象是同机 MySQL / 镜像仓库推送 / 备份任务，而不是 ZK 自身**；
     它独有 1000G 数据盘正是为承载镜像仓库与备份。§9.3 决策树已加对应分支。
     虚拟化层隔离到位（三台 ZK 分属三个 vSphere 集群三台宿主），但**宿主内的应用混部
     IIMS 与 vSphere 都不会自动兜底**，Z3/Z6 是仅有的观察窗。
7. **RocksDB 本地工作目录在 `/tmp`**（§5.0）：未配 `io.tmp.dirs` / `state.backend.rocksdb.localdir`，
   RocksDB 的 SST 工作文件与 Web 上传的 jar 都落在根分区的 `/tmp`。两个后果：
   根分区被 state 撑满时现有主机巡检的 `disk_usage` 会先报（这条已覆盖）；
   但若 `systemd-tmpfiles` 按天龄清 `/tmp`，长跑 TM 的本地文件会被删掉，表现为**无明显原因的 task 失败 → 重启**，
   在 fixed-delay 下直接消耗重启预算（第 10 条）。缓解：§12.3 确认清理规则；建议（不由 IIMS 改）把
   `io.tmp.dirs` 指到独立数据盘。另：上一版据「lib 没有 rocksdb jar」推断的「堆内 HashMap 容量天花板」已撤回
   ——RocksDB 随 `flink-dist` 发行，conf 里也确实是 `rocksdb`。
8. **ZK 那套 classpath 混了源码构建目录**（§5.0）：`target/classes` 排在 jar 之前，
   可能出现「jar 是 3.9.6、跑的却是旧 class」。巡检层面用 Z8（`zk_version` vs jar 版本）兜，
   但这属于部署卫生问题，建议运维侧清理。
9. **共享存储是新的单点，而且现有主机巡检看不见它**：HA 元数据、checkpoint、savepoint 全在
   `/mnt/pos-update/flink-shared` 一个挂载点上（§5.0）。
   - 若它在两台上**不是同一份**网络文件系统（比如各自一块本地盘），HA 是「假的」：切主后新 leader
     读不到 `ha-storage`，作业恢复不了——平时完全看不出来，只有切主那一刻才暴露；
   - 若是 NFS，服务端一抖 checkpoint 就超时（第 10 条的起点），硬挂载下进程还会卡在 D 状态；
   - 现有 `over_80_partitions` 的命令只看 `$1 ~ /^\/dev\//` 的分区（`ssh_collector.py`），
     **NFS 挂载（`host:/path`）根本不在统计范围内**，`disk_usage` 又只看根分区 ⇒ 这块盘满了 IIMS 不会报。
   缓解：#23 走 SSH 在两台各查类型 / 水位 / 可写性；不改 `COLLECTION_COMMANDS`（改了会影响所有项目的 16 项口径）。
10. **一条会让作业静默死掉的链**（§5.0 四项配置叠加）：
    共享存储变慢 → checkpoint 超时（10 min）→ `tolerable-failed-checkpoints = 0`，**一次就 failover**
    → 吃掉 `fixed-delay` 3 次里的 1 次，**且永不回血** → 几周内攒满 3 次，第 4 次失败作业直接 `FAILED`
    → 保留策略是默认 `NO_EXTERNALIZED_CHECKPOINTS`，**checkpoint 随 FAILED 一起被删**
    → 只剩 savepoint 或重新全量；而全量期间 binlog 余量（#10）若不够，就是数据事故。
    每一环单看都「正常」，lag 在 `FAILED` 之前也可能一直是绿的。
    缓解（巡检侧）：#3 按剩余预算判级、#14 在 0 容忍下一次失败即红并写明因果、#15 作先行指标、#25 提示保留策略。
    **建议（配置侧，IIMS 只提示不代改）**：评估改用 `exponential-delay`（1.20 开启 checkpoint 时的默认策略，
    稳定运行一段时间后会重置）或 `failure-rate`；`tolerable-failed-checkpoints` 设为 > 0；
    开启 `RETAIN_ON_CANCELLATION` 或 `DELETE_ON_CANCELLATION`。三项都要作业重启生效，走变更流程。
11. **8081 对任何能连上的人开放代码执行**（§5.0 / #24）：`rest.bind-address: 0.0.0.0`、无认证、
    `web-submit = true`。这不是巡检能解决的问题，但巡检要每天把它摆在报告上；
    关 `web.submit.enable` 只藏 UI，真正的收口是网络 ACL 或带鉴权的反向代理。
    IIMS 自己也是这个面上的一员，所以采集器**只许 `GET`**，并用 `test_flink_client_readonly.py` 钉住。

### 12.2 已核实与现场确认（2026-11-08；原稿凭经验写错的部分已改正文）

| 项 | 原稿写法 | 核实结论（来源） | 改动位置 |
| --- | --- | --- | --- |
| 全量进度指标 | `numSnapshotSplitsFinished / numSnapshotSplits`，CDC 2.3+ | 官方「Available Source metrics」从 **3.4** 文档起才列出 `isSnapshotting` / `numSnapshotSplitsFinished` / `numSnapshotSplitsRemaining` 等；**不存在** `numSnapshotSplits` 总数指标（官方文档） | §4.2 #7、§6.1 全量阶段 |
| Debezium 指标 | `MilliSecondsBehindSource`、`NumberOfDeserializationErrors` | 是 Debezium JMX 指标，不在 Flink CDC 指标清单里，REST 拿不到（官方文档） | §4.2 #8 删除、#11 改用 `numRecordsInErrors` |
| 消费位点 | 比对「消费位点文件 vs 最早 binlog 文件」 | Flink REST 不暴露位点，官方只在 checkpoint 时以 INFO 日志打印（官方文档） | §4.2 #9/#10、§5.2 改为事后异常匹配 + 事前余量估算 |
| 源库语句 | `SHOW MASTER STATUS` | MySQL 8.4 已移除，改为 `SHOW BINARY LOG STATUS`；按 `VERSION()` 分派，复用 core 现有版本解析（MySQL 官方文档） | §5.2 |
| REST 认证 | 「HTTP Basic / Token 认证，凭据与 `secretstore` 同源」 | **Flink REST 自身不支持认证**，官方立场是要鉴权就挂反向代理（FLINK-10371 / FLINK-21108） | §5.1、§5.4、§8（代理凭据改为可选字段） |
| 集群形态 | 「运行在 Kubernetes 或 YARN」 | 现场是 **Standalone Session Cluster**（`StandaloneSessionClusterEntrypoint`，`--executionMode cluster`），拓扑 **3 台 ZK（`10.178.8.125/126/127`）+ 2 台 Flink（dfr-flink1 = `10.178.8.132`、dfr-flink2 = `10.178.8.133`，各跑 1 JM + 1 TM）**，REST 两台都是 `:8081`，6 slots/TM、共 12（现场 `ps` + 用户确认 + REST `/taskmanagers` / `/jobmanager/config`） | 文档头、§5.0、§8、§9.1 |
| JM 单点 | 上一版据「命令行无 HA 参数」判定 JM 是单点 | **结论撤回且已证实**：`/jobmanager/config` 有 `high-availability: zookeeper`、`zookeeper.path.root: /flink-ha`、`storageDir: file:///mnt/pos-update/flink-shared/ha-storage`。REST 看不出 leader（两台返回同一份视图） | §5.0、§8、§12.1 第 5 条 |
| ZooKeeper | 未提 | **3.9.6**，`-Xmx1000m`，`OnOutOfMemoryError=kill -9 %p`（OOM 即掉出 quorum），classpath 含 `zookeeper-prometheus-metrics-3.9.6.jar` + jetty 9.4.58（AdminServer），且混入 `target/classes` 源码构建目录（现场 `ps`） | §4.3（新增 Z1–Z8）、§5.5、§9.1/§9.3/§9.4、§12.1 第 6/8 条 |
| 4lw 白名单 | 假定 `mntr` / `ruok` 可直接用 | `4lw.commands.whitelist` **默认只有 `srvr`**（ZooKeeper 官方管理员指南），`mntr` / `ruok` 默认被禁 ⇒ Z3–Z5 需走 AdminServer 或申请改 `zoo.cfg` | §4.3 末尾、§5.5、§12.1 第 6 条 |
| ZK 自动清理 | 未提 | `autopurge.purgeInterval` **默认 0 = 不清理**、`snapRetainCount` 默认 3（官方指南）⇒ 数据盘会一直涨，是 quorum 的常见死因 | §4.3 Z6、§6.2、§12.1 第 6 条 |
| ZK 采集端口 | 未提 | AdminServer **默认 8080**、命令在 `/commands/<cmd>`；Prometheus provider **默认 7000** `/metrics`（官方 Monitor 指南），但是否启用取决于 `zoo.cfg` | §5.5、§12.3 |
| `OOMKilled` | 原 #18（OOM 项）以 `OOMKilled > 0` 判红 | 那是**容器状态**，Standalone 拿不到；现场改用 `-XX:HeapDumpPath=/home/cdf-sa/flink/logs` 的 dump 文件 + 进程 uptime + 日志 `OutOfMemoryError`（`ps -ef` 的 JVM 参数） | §4.2 #20（从原 #18 拆出、重新编号）、§9.3 |
| Prometheus | 「有 Prometheus 时走 reporter」 | 现场 lib 里**没有** `flink-metrics-prometheus` jar ⇒ 未启用；P0 必须走 REST（`ps -ef` 的 classpath） | §5.1、§12.1 第 1 条 |
| State backend | 未提；上一版据「lib 没有 `flink-statebackend-rocksdb` jar」推断为 HashMap（堆内） | **推断撤回**：conf 是 `state.backend: rocksdb` + 增量 + managed memory；RocksDB 随 `flink-dist` 发行（官方 State Backends 1.20：「RocksDB is part of the default Flink distribution」），不需要单独 jar。managed 1.34 GiB 是给 RocksDB 用的、不是闲置。旧键 `state.backend` 是否仍生效，作业跑起来看 `/checkpoints/config` 的 `state_backend` | §5.0、§4.2 #18/#20、§6.2、§9.2–9.4、§12.1 第 7 条 |
| REST 指标首读 | 默认 REST 读到的就是当前值 | **不是**：`MetricFetcher` 异步按需拉取、先返回缓存（`metrics.fetcher.update-interval` 默认 10 s，官方配置页；FLINK-32173）。当晚 `.132` 首读 `numRunningJobs=2` / 空闲 slot 10，同时 `/overview` 是 0 / 12；`.133` 首读 `[]` | §5.0、§5.1「指标预热」、§10 |
| 重启策略 | #3 按「1h 内 ≥ 5 次判红」 | 现场 `fixed-delay` attempts 3 / delay 30s；官方 Task Failure Recovery 1.20：attempts 是「retries … before the job is declared as failed」，**生命周期总数、不回血** ⇒ 第 4 次失败就 `FAILED`，原阈值永远到不了 | §4.2 #3、§6.2、§9.3、§12.1 第 10 条 |
| Checkpoint 容忍度 | 「1 次黄 / 3 次红」 | `execution.checkpointing.tolerable-failed-checkpoints` 现场未配，官方默认 **0**：一次失败即 failover | §4.2 #14、§6.2、§12.1 第 10 条 |
| Checkpoint 保留 | 默认 checkpoint 一直在 | `execution.checkpointing.externalized-checkpoint-retention` 现场未配，官方默认 `NO_EXTERNALIZED_CHECKPOINTS`；源码 `CheckpointProperties.CHECKPOINT_NEVER_RETAINED` 对 failure / cancellation 都是删除 ⇒ `FAILED` 后无 checkpoint 可起 | §4.2 #25、§5.0、§9.3、§12.1 第 10 条 |
| Checkpoint 字段名 | `history[].duration` / `size` | 1.20 REST 是 `end_to_end_duration`、`state_size`（全量）/ `checkpointed_size`（增量）；配置端点字段 `tolerable_failed_checkpoints` / `externalization.enabled`（REST API 1.20 + 源码 `CheckpointConfigInfo`） | §4.2 #15/#16/#25、§5.1、§10 |
| Web 提交 | 未提 | `/config` 的 `features.web-submit = true`、REST 无认证、绑 `0.0.0.0`；官方 `web.submit.enable` 说明：关掉只隐藏 UI，REST 仍可提交 | §4.2 #24、§12.1 第 11 条 |
| NFS 覆盖 | 默认主机巡检能看到所有盘 | `over_80_partitions` 只统计 `$1 ~ /^\/dev\//`，`disk_usage` 只看根分区 ⇒ NFS 挂载不在任何一项里（`ssh_collector.py`） | §4.2 #23、§12.1 第 9 条 |
| Doris 2PC | 比对窗口固定 T-10min | Doris Flink Connector `sink.enable-2pc` 默认 `true`（Doris 官方「Writing Data to Doris」）：数据在 checkpoint 完成后才可见 ⇒ 窗口按 `interval + 最近 end_to_end_duration + 2 min`、下限 10 min | §5.3、§6.1 |
| 作业现状 | 默认集群上有在跑的链路 | 2026-11-08 当晚 `jobs-running = 0`、12 slot 全空、`jobs-cancelled = 3` 但 `/jobs` 为空 | §5.0、§11 P0 前置条件、§12.3 第 7 项 |
| 集群版本 | 未写明 | `flink --version` = **1.20.5**（Commit `0980485`，Scala 2.12）+ **JDK 11**（`/home/cdf-sa/flink/apps/jdk11`）；主机上有 `flink-cdc-3.6.0-1.20` 与 `flink-cdc-3.7.0-1.20` 两个 pipeline 发行包，均 ≥ 3.4 → 全量指标可用（现场 + 官方兼容表） | 文档头、§4.2 #7、§5.0 |
| 部署形态 | 按 SQL 作业写（`SET 'pipeline.operator-chaining'` + uid），上一版又改成 pipeline | **仍未定**：tar 包是 pipeline 发行包，但 JM/TM classpath 里没有 `flink-cdc-dist`，而 lib 里有 `mysql-connector-java-8.0.30`（更像 SQL 作业的 JDBC 依赖）；CDC 的 jar 随作业提交进 usrlib，从进程命令行看不出。已把 #12b 标为「仅 pipeline 形态适用」，#12 的收窄两种形态都成立 | 文档头、§4.2 #12/#12b、§5.1、§12.3 第 2 项 |
| CDC 版本 | 3.6.0 / 3.7.0 两个包，用哪个待确认 | **3.7.0**（2026-11-09 用户确认：生产环境取高版本） | 文档头、§4.2 #7、§6.1、§12.3 第 2 项 |
| zoo.cfg | 未提（按默认值推断） | **已拿到生产配置**：`autopurge.purgeInterval=1`（已开清理）、`dataDir=/home/cdf-sa/zookeeper/data`（未配 `dataLogDir`，事务日志同盘）、未配 4lw 白名单（默认只 `srvr` 坐实）、未配 `metricsProvider.className`（Prometheus 路径排除）、未配 `admin.enableServer`（默认开）、`server.1/2/3` = `.125/.126/.127` | §4.3 Z6、§5.0、§5.5、§12.1 第 6 条、§12.3 第 8 项 |
| flink-conf.yaml | 按 REST `/jobmanager/config` 推断 | **已拿到生产配置，与推断一致**（HA / RocksDB 增量 / checkpoint 5min/10min / fixed-delay 3 次 / 堆 dump 路径）；新增 `high-availability.jobmanager.port: 6123`、`parallelism.default: 2`、`rest.address: 0.0.0.0`；`tolerable-failed-checkpoints` 与外部化保留确未配置（#14 一次失败即红、#25 判黄成立） | §5.0、§4.2 #14/#25、§6.2 |
| 全链路主机 | 未提 | **29 台全环境资产表确认（2026-11-09）**：链路 15 台——ZK 3（**zk1 四合一：ZK + MySQL + 私有镜像仓库 + 数据备份服务**）+ MySQL 4（**db4 = 备份服务器坐实**）+ Flink 2 + Doris FE 3 + BE 3；周边 14 台（nginx×2 keepalived、k8s-master×2、worker×8 含 nacos/RocketMQ/Redis×3、构建×1、文件服务×1）。系统盘 100G 独立 + 数据盘 200–1000G 分盘；多 vSphere 集群（三台 ZK 分属三集群三宿主，flink1/2 两集群两宿主；flink1 与一台 k8s-worker 同宿主 `10.190.2.215`） | §2、§5.0、§8、§9.3、§12.1 第 6 条、§12.3 第 8 项 |
| 目标端 | 「是否统一 Doris」待确认 | **Doris 坐实**（3 FE `.134-.136` + 3 BE `.137-.139`，主机清单）——剩余仅 CRC32/CONCAT_WS 可用性验证（P0 空跑）与 FE/BE 是否已入 IIMS 数据库巡检 | §12.3 第 4 项 |

### 12.3 待确认（实现前需评审拍板）

1. **结论映射**：红灯是否按 §6.1 拆成「`fail`」与「红色预警」两档？这决定哪些问题会进飞书群。
   建议采纳 §6.1 的表；如果团队希望所有红灯都进群，就要接受轮次异常的噪声上升，
   并重新评估 `ESCALATE_AFTER=3` 是否还合适。
2. **部署形态（pipeline 还是 SQL）**（CDC 版本**已定 3.7.0**，2026-11-09 用户确认取高版本）——
   这一项能顺带把 §5.1 的算子名常量表定下来，建议在 P0 开工前一次跑完：

   ```bash
   FH=/home/cdf-sa/flink/apps/flink-1.20.5
   ls $FH/lib $FH/usrlib 2>/dev/null | grep -Ei 'cdc|doris|starrocks|jdbc|prometheus'
   # 作业跑起来以后（当晚零作业，这两条只能等上线）——两台任选其一即可，视图一致
   curl -s http://10.178.8.132:8081/jobs/overview             # 作业名 → pipeline 用 YAML 的 pipeline.name，SQL 作业名是 SQL 片段
   curl -s http://10.178.8.132:8081/jobs/<jid>                 # vertices 名字 = 算子名常量表的实测来源
   curl -s http://10.178.8.132:8081/jobs/<jid>/checkpoints/config   # state_backend / externalization / tolerable_failed_checkpoints
   # 共享存储：两台都跑，比对挂载源与类型是否完全一致（#23、§12.1 第 9 条）
   for h in 10.178.8.132 10.178.8.133; do echo "== $h"; ssh cdf-sa@$h \
     'df -hT /mnt/pos-update/flink-shared; stat -f -c "%T" /mnt/pos-update/flink-shared; findmnt -T /mnt/pos-update/flink-shared'; done
   # /tmp 会不会被定期清（§5.0 本地临时目录、§12.1 第 7 条）
   systemd-tmpfiles --cat-config 2>/dev/null | grep -E '^[^#].*\s/tmp(\s|$)'
   # 当前 leader 是哪台（REST 看不出来，只能看日志；两台都查，以最新一条的时间为准）
   grep -h 'granted leadership' $FH/log/*standalonesession*.log | tail -n 3
   # ZK 采集路径三选一，按能通的定（§5.5）
   for h in 10.178.8.125 10.178.8.126 10.178.8.127; do echo "== $h"; curl -s -m 3 http://$h:8080/commands/srvr; done
   for h in 10.178.8.125 10.178.8.126 10.178.8.127; do echo "== $h"; curl -s -m 3 http://$h:8080/commands/mntr; done
   echo srvr | timeout 3 nc 10.178.8.125 2181                  # 4lw 默认只放行 srvr
   echo mntr | timeout 3 nc 10.178.8.125 2181                  # 若返回 "not executed because it is not in the whitelist" 就印证了默认白名单
   grep -E '4lw|autopurge|admin\.|metricsProvider|dataDir|dataLogDir|^server\.' /home/cdf-sa/zookeeper/conf/zoo.cfg
   ```

   版本已定 3.7.0（≥ 3.4、支持 Flink 1.20），§4.2 的指标口径与全量阶段判定不受影响。
   但**形态会影响 #12b 是否适用**，`vertices` 的实测结果会直接决定采集器怎么匹配算子。
3. **位点丢失异常文案**：`no longer available on the server` 取自 Debezium 原文，
   需在线上实际版本的源码或一次演练中复核，否则 #9 会静默失效。
4. **目标端**：~~是否统一 Doris~~ → **Doris 坐实**（2026-11-09 主机清单：3 FE `.134-.136` +
   3 BE `.137-.139`），StarRocks 不在生产拓扑里。剩余两件：
   ① Doris FE 是否已作为 db_instance 登记进 IIMS 数据库巡检（覆盖了就别在 Flink 侧重复判
   Doris 健康——BE 资源指标是 Doris 巡检既有项）；
   ② **比对函数可用性 P0 必须空跑验证**：目标端执行
   `SELECT COUNT(*), SUM(CRC32(CONCAT_WS('#', 1, 'x')))`——若无同名同参的 `CRC32` /
   `CONCAT_WS`，§5.3 的 `sig` 比对整个不成立，需退化为双列 `COUNT` + 主键区间
   `MIN/MAX` 比对。（#19 已改口径：Stream Load 的写入错误走作业 exceptions 的 sink 栈，
   `SHOW LOAD` / `ErrorURL` 一路径不再依赖。）
5. **两台 Flink 的角色分配与 IP**：**已解决**（REST，§5.0）——dfr-flink1 = `10.178.8.132`、
   dfr-flink2 = `10.178.8.133`，各跑 1 JM + 1 TM。剩下的只有「当前 leader 是哪台」，
   不影响采集（两台都探），只影响值班排障时先看哪台的日志（命令见第 2 项）。
6. **共享存储 `/mnt/pos-update/flink-shared`**（原第 6 项 HA / state backend / checkpoint 存储已由 REST 回答，§5.0）：
   两台上是不是**同一个**网络文件系统（NFS 服务端地址、导出路径、挂载参数 `hard`/`soft`、`timeo`）、
   容量多大、有没有人在管它的备份。这一项决定 HA 是真是假（§12.1 第 9 条），#23 的判据也按答案定稿。
7. **作业清单与 `job_name`**：2026-11-08 当晚集群上**一个运行中的作业都没有**（`jobs-running = 0`，
   `jobs-cancelled = 3`）——链路是还没上线、迁到别的集群了，还是那 3 个被取消的就是原来的链路？
   上线后每条链路的作业名是什么？`flink_link.job_name` 要逐条填对，否则会多出一类「找不到作业」的假故障；
   而没有运行作业，P0 的算子名常量表也定不下来（§11）。
8. **ZK 采集路径**：~~`zoo.cfg` 静态部分~~ → **2026-11-09 已拿到生产 zoo.cfg，全部回答**：
   `4lw.commands.whitelist` 未配（默认只 `srvr` **坐实**）、未配 `metricsProvider.className`
   （**Prometheus 路径排除**）、`autopurge.purgeInterval=1`（已开）、`dataDir` 确认且无独立
   `dataLogDir`（事务日志同盘）、`admin.enableServer` 未配（默认开）、`server.1/2/3` 地址确认。
   **剩余 P0 实测三件事**：① `curl http://<zk>:8080/commands/srvr` 可达性（默认开但防火墙
   未知）；② `/commands/mntr` 是否也受 4lw 白名单限制（我没核实，实测即知——受限的话 Z3–Z5
   只能走 4lw 白名单变更流程，P0 就只有 Z1/Z2 + AdminServer 的 `srvr`）；
   ③ **`df /home/cdf-sa/zookeeper/data` 看盘归属**（资产表是系统盘 100G + 数据盘分盘口径，
   dataDir 在系统盘还是数据盘决定 Z6 水位看哪块；zk1 的 1000G 数据盘已给镜像仓库与备份，
   若 ZK 落在系统盘 100G 上空间余量差得多）。
9. **重启策略与 checkpoint 容忍度是不是刻意选的**：`fixed-delay` 3 次（终身）+ `tolerable-failed-checkpoints = 0`
   + 不保留 checkpoint，三者叠加就是 §12.1 第 10 条那条静默死亡链。如果是有意为之（例如宁可停下也不要反复重放），
   巡检保持现口径即可；如果只是沿用了旧模板，建议走变更评估 §12.1 第 10 条的三项调整。
   **这一项的答案不改变巡检判据**（#3 / #14 / #25 都按实际配置读），只决定报告里的处置建议怎么写。
10. **车道与检测点方案（评审新增，§6.0）**：~~方案 a 还是方案 b~~
    → **2026-11-09 拍板：采纳方案 a**（巡检轮次判级 + 定时车道只记数据，红色预警时效 =
    巡检周期；分钟级实时告警归外部 Prometheus）。机制零新增、双发零风险。
    §6.1 映射表因此**全部落在轮次车道**；落地约束已补进 §6.0。
11. **卡片颜色是否随项目告警配置漂移（评审新增，§6.2 声明表）**
    → **2026-11-09 拍板：不漂移**，按本稿原案执行——展示定级用固定基线
    （`flink_verdict.DEFAULT_FLINK_THRESHOLDS`，`verdict()` 不收 `thresholds` 参数），
    主动告警用 `alert_rules` 项目级覆盖值，两处默认值刻意相同、存储位置两处不许复刻。
    卡片渲染**不读** `alert_rules`。
