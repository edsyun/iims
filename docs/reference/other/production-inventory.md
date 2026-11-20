# 生产环境部署清单（dfr 集群）

- 日期：2026-11-09（用户提供资产表，首次入库）
- 范围：dfr 环境**全量 29 台**虚拟机——链路相关 15 台（ZooKeeper / MySQL / Flink / Doris）+
  周边 14 台（nginx / K8s / 中间件 / 构建 / 文件服务）
- 用途：IIMS 巡检对象登记依据（`host_assets`）与运维排障速查
- 关联文档：[Flink CDC 巡检设计](../../designs/2026-11-08-flink-cdc-monitoring-design.md)（§5.0 现场事实、
  §4.3 ZK 巡检项）；运维约束与指标口径以该设计稿为准，本文件只记**静态资产事实**
- 维护约定：节点增减 / 规格变更 / 用途变更时**先改本文件再动环境**，变更记录见文末

## 1. 全量清单（29 台）

| 序号 | 节点 | IP | 配置 | 系统 | 部署应用 | 用途 | 系统盘/数据盘 | vSphere 集群 | ESXi 宿主 | 存储池 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | dfr-nginx1 | 10.178.8.111 | 8C 16G 300G | Ubuntu 24.04 | nginx, keepalived | 入口（主） | 100G/200G | HTW-Cluster1 | 10.178.20.35 | vsanDatastore-1 |
| 2 | dfr-nginx2 | 10.178.8.112 | 8C 16G 300G | Ubuntu 24.04 | nginx, keepalived | 入口（备） | 100G/200G | HTW-Cluster4 | 10.178.20.12 | vsanDatastore-4 |
| 3 | dfr-01 | 10.178.8.113 | 8C 16G 300G | Ubuntu 24.04 | k8s-master | K8s 控制面 | 100G/200G | HTW-Cluster1 | 10.178.20.31 | vsanDatastore-1 |
| 4 | dfr-02 | 10.178.8.114 | 8C 16G 300G | Ubuntu 24.04 | k8s-master | K8s 控制面 | 100G/200G | HTW-Cluster4 | 10.178.20.14 | vsanDatastore-4 |
| 5 | dfr-03 | 10.178.8.115 | 8C 64G 300G | Ubuntu 24.04 | k8s-worker | K8s 工作负载 | 100G/200G | HTW-Cluster1 | 10.178.20.33 | vsanDatastore-1 |
| 6 | dfr-04 | 10.178.8.116 | 8C 64G 300G | Ubuntu 24.04 | k8s-worker | K8s 工作负载 | 100G/200G | HTW-Cluster4 | 10.178.20.16 | vsanDatastore-4 |
| 7 | dfr-05 | 10.178.8.117 | 8C 64G 300G | Ubuntu 24.04 | k8s-worker | K8s 工作负载 | 100G/200G | Cluster-HNGS2-AB | 10.191.5.12 | app-storage3 |
| 8 | dfr-06 | 10.178.8.118 | 8C 64G 300G | Ubuntu 24.04 | k8s-worker | K8s 工作负载 | 100G/200G | Cluster-HNGS2-AB | 10.191.5.13 | app-storage3 |
| 9 | dfr-07 | 10.178.8.119 | 8C 64G 300G | Ubuntu 24.04 | k8s-worker | K8s 工作负载 | 100G/200G | HTW-Cluster3 | 10.190.2.215 | app-storage5(ssd) |
| 10 | dfr-08 | 10.178.8.120 | 8C 32G 300G | Ubuntu 24.04 | k8s-worker | 基础服务、nacos、RocketMQ、Redis | 100G/200G | HTW-Cluster1 | 10.178.20.31 | vsanDatastore-1 |
| 11 | dfr-09 | 10.178.8.121 | 8C 32G 300G | Ubuntu 24.04 | k8s-worker | 基础服务、nacos、RocketMQ、Redis | 100G/200G | HTW-Cluster4 | 10.178.20.13 | vsanDatastore-4 |
| 12 | dfr-10 | 10.178.8.122 | 8C 32G 300G | Ubuntu 24.04 | k8s-worker | 基础服务、nacos、RocketMQ、Redis | 100G/200G | Cluster-HNGS2-AB | 10.191.5.13 | app-storage3 |
| 13 | dfr-11 | 10.178.8.123 | 8C 32G 300G | Ubuntu 24.04 | — | 构建服务器 | 100G/200G | HTW-Cluster3 | 10.190.2.214 | app-storage |
| 14 | dfr-12 | 10.178.8.124 | 8C 16G 1000G | Ubuntu 24.04 | openresty | 文件服务 | 100G/900G | HTW-Cluster3 | 10.190.2.216 | app-storage |
| 15 | dfr-zk1 | 10.178.8.125 | 8C 16G 1000G | Ubuntu 24.04 | ZooKeeper、mysql | **ZooKeeper、私有镜像仓库、数据备份服务（四合一混部）** | 100G/1000G | HTW-Cluster3 | 10.190.2.212 | app-storage |
| 16 | dfr-zk2 | 10.178.8.126 | 8C 16G 300G | Ubuntu 24.04 | ZooKeeper | ZooKeeper | 100G/200G | HTW-Cluster1 | 10.178.20.33 | vsanDatastore-1 |
| 17 | dfr-zk3 | 10.178.8.127 | 8C 16G 300G | Ubuntu 24.04 | ZooKeeper | ZooKeeper | 100G/200G | Cluster-HNGS2-AB | 10.191.5.14 | app-storage3 |
| 18 | dfr-db1 | 10.178.8.128 | 32C 64G 1000G | Ubuntu 24.04 | mysql | mysql 集群 | 100G/900G | HTW-Cluster1 | 10.178.20.32 | vsanDatastore-1 |
| 19 | dfr-db2 | 10.178.8.129 | 32C 64G 1000G | Ubuntu 24.04 | mysql | mysql 集群 | 100G/900G | HTW-Cluster4 | 10.178.20.15 | vsanDatastore-4 |
| 20 | dfr-db3 | 10.178.8.130 | 32C 64G 1000G | Ubuntu 24.04 | mysql | mysql 集群 | 100G/900G | Cluster-HNGS2-AB | 10.191.5.12 | app-storage4(ssd) |
| 21 | dfr-db4 | 10.178.8.131 | 8C 16G 1000G | Ubuntu 24.04 | mysql-client | mysql 备份服务器 | 100G/1000G | HTW-Cluster3 | 10.190.2.213 | app-storage2 |
| 22 | dfr-flink1 | 10.178.8.132 | 8C 16G 300G | Ubuntu 24.04 | Flink、Flink CDC | CDC 同步（JM+TM） | 100G/200G | HTW-Cluster3 | 10.190.2.215 | app-storage5(ssd) |
| 23 | dfr-flink2 | 10.178.8.133 | 8C 16G 300G | Ubuntu 24.04 | Flink、Flink CDC | CDC 同步（JM+TM，HA 备） | 100G/200G | Cluster-HNGS2-AB | 10.191.5.16 | app-storage3 |
| 24 | dfr-doris1 | 10.178.8.134 | 8C 16G 300G | Ubuntu 24.04 | doris-fe | doris 集群 | 100G/200G | HTW-Cluster1 | 10.178.20.36 | vsanDatastore-1 |
| 25 | dfr-doris2 | 10.178.8.135 | 8C 16G 300G | Ubuntu 24.04 | doris-fe | doris 集群 | 100G/200G | HTW-Cluster4 | 10.178.20.11 | vsanDatastore-4 |
| 26 | dfr-doris3 | 10.178.8.136 | 8C 16G 300G | Ubuntu 24.04 | doris-fe | doris 集群 | 100G/200G | Cluster-HNGS2-AB | 10.191.5.15 | app-storage4(ssd) |
| 27 | dfr-doris4 | 10.178.8.137 | 8C 32G 500G | Ubuntu 24.04 | doris-be | doris 集群 | 100G/900G | HTW-Cluster3 | 10.190.2.211 | app-storage5(ssd) |
| 28 | dfr-doris5 | 10.178.8.138 | 8C 32G 500G | Ubuntu 24.04 | doris-be | doris 集群 | 100G/900G | HTW-Cluster1 | 10.178.20.34 | vsanDatastore-1 |
| 29 | dfr-doris6 | 10.178.8.139 | 8C 32G 500G | Ubuntu 24.04 | doris-be | doris 集群 | 100G/900G | Cluster-HNGS2-AB | 10.191.5.14 | app-storage4(ssd) |

## 2. 按角色分组（IIMS 登记视角）

| 角色 | 节点 | 登记要求 |
| --- | --- | --- |
| **CDC 链路——ZooKeeper** | dfr-zk1（.125）、dfr-zk2（.126）、dfr-zk3（.127） | `host_assets` 必须；协议层巡检见 Flink 设计稿 §4.3（Z1–Z8） |
| **CDC 链路——源端 MySQL** | dfr-db1/2/3（.128/.129/.130，32C64G）、dfr-db4（.131，备份服务器，仅 mysql-client） | db1–db3 登 `db_instance` + `host_assets`；db4 只登主机（无 mysqld 实例），备份任务成功性属 mysql 集群巡检延伸（另行设计） |
| **CDC 链路——Flink** | dfr-flink1（.132）、dfr-flink2（.133） | `host_assets` 必须；REST 巡检 `rest_url` 填两台 |
| **CDC 链路——目标端 Doris** | FE ×3（.134/.135/.136）、BE ×3（.137/.138/.139，8C 32G 500G） | FE 登 `db_instance`（Doris 巡检含 BE 资源指标）；主机照登 |
| 周边（非 Flink 方案强制） | nginx×2、k8s-master×2、k8s-worker×8、构建×1、文件服务×1 | 建议随整体巡检覆盖；nacos / RocketMQ / Redis 深度巡检另行立项 |

## 3. 巡检相关的口径要点

1. **dfr-zk1 四合一混部**（ZooKeeper + MySQL + 私有镜像仓库 + 数据备份服务）：ZK 延迟 /
   磁盘异常时第一怀疑对象是同机三个邻居，不是 ZK 自身（Flink 设计稿 §12.1 第 6 条）；
   它独有 1000G 数据盘正因承载镜像仓库与备份。
2. **分盘口径**：全部节点系统盘 100G 独立、数据盘 200–1000G 另挂。IIMS `disk_usage` 只看
   根分区（= 系统盘）；数据盘靠 `over_80_partitions`（仅 `/dev/` 本地盘）或 SSH 专项。各台
   数据盘容量不一（300G / 500G / 900G / 1000G），**水位一律按百分比判**。
3. **待确认**：ZK `dataDir=/home/cdf-sa/zookeeper/data` 在系统盘还是数据盘（决定 Z6 水位
   看哪块；P0 `df` 实测，见 Flink 设计稿 §12.3 第 8 项）。
4. **虚拟化层（IIMS 覆盖不到，仅运维上下文）**：三台 ZK 分属三个 vSphere 集群三台宿主、
   flink1/2 两集群两宿主——反亲和到位。**同宿主复用点**（一台宿主故障同时影响两台 VM）：
   `10.178.20.31`（dfr-01 + dfr-08）、`10.178.20.33`（dfr-03 + dfr-zk2）、`10.191.5.12`
   （dfr-05 + dfr-db3）、`10.191.5.13`（dfr-06 + dfr-10）、`10.190.2.215`（dfr-07 +
   dfr-flink1，k8s-worker 是 Flink 的宿主邻居）、**`10.191.5.14`（dfr-zk3 + dfr-doris6）**。
   其中最后一对值得注意：**zk3 与 doris-be3 同宿主**——单宿主故障会同时掉一台 ZK 与一台
   Doris BE（相关性故障）：ZK 剩 2/3 仍够 quorum、Doris 剩 2/3 BE 仍可服务，但排障时要把
   两个组件的异常当成同一根因看。其余同宿主对均为「链路组件 × 周边应用」跨角色复用。

## 4. 变更记录

| 日期 | 变更 |
| --- | --- |
| 2026-11-09 | 首次入库（用户提供资产表 29 台）；db4 用途坐实为 mysql 备份服务器、zk1 用途补全为四合一混部 |
