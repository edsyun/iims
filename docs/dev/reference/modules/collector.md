# collector — 采集器

> 代码参考文档 · 依据 `collector` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`iims_server/collector` 是 IIMS 的纯采集层，负责通过 SSH、Flink REST、K8s API、RocketMQ API 及 ZooKeeper 协议获取原始运维数据。模块严格遵循“只读”与“结论现算”原则：不碰 SQLite、不解密凭据（明文仅存于调用栈内存）、不做判定（判定逻辑位于 `flink_verdict`、`k8s_verdict` 等下游包）。产出物为 `FlinkRaw`、`K8sRaw`、`MqRaw` 等裸指标对象，仅包含事实数据、中文展示行及错误信息（messages）。

## 关键文件（机械抽取）

`iims_server/collector` 共 11 个文件、3189 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

| 文件 | 行数 | 模块说明 |
| --- | --- | --- |
| `iims_server/collector/__init__.py` | 31 | iims_server/collector/__init__.py — SSH 采集模块。  |
| `iims_server/collector/flink_client.py` | 110 | Flink REST 的 **GET-only** 客户端封装（方案 §5.1 / §5.4）。  |
| `iims_server/collector/flink_collector.py` | 743 | Flink CDC 链路的**纯采集层**：REST + 源库 binlog 四连查 → `FlinkRaw`（裸指标，无结论）。  |
| `iims_server/collector/k8s_auth.py` | 87 | 认证 provider（设计 §3.2）：**通道 B 静态 token**；通道 A（console 登录）只留接口。  |
| `iims_server/collector/k8s_client.py` | 196 | K8s 清单取数的 **GET-only** HTTP 客户端（设计稿 §3.1，A1 的机器化）。  |
| `iims_server/collector/k8s_prom.py` | 158 | T2：apiserver **服务代理**查集群内 Prometheus（设计 §3.3，K11/K23 的唯一权威）。  |
| `iims_server/collector/k8s_snapshot.py` | 315 | T1 清单快照：一次拉取、多判据共用、**唯一拼路径处**（设计 §3.4）。  |
| `iims_server/collector/rocketmq_client.py` | 172 | KubeSphere/k8s 只读 API 的 **GET-only** 客户端 + NodePort 探测（RocketMQ 巡检 A 面）。  |
| `iims_server/collector/rocketmq_collector.py` | 669 | RocketMQ 集群 A 面（KubeSphere/k8s 只读 API + NodePort 探测）采集器。  |
| `iims_server/collector/ssh_collector.py` | 496 | iims_server/collector/ssh_collector.py — SSH 远程采集 OS 指标。  |
| `iims_server/collector/zk_collector.py` | 212 | ZooKeeper quorum 采集（方案 §4.3 / §5.5）——Flink HA 的命脉，必须自己判。  |


## 对外接口

以下公开函数/类供 `core`、`web` 及其他判定包调用：

1.  `class FlinkRestClient`: Flink REST 地址的只读客户端，仅暴露 ``get()``。
2.  `class FlinkUnreachableError`: REST 不可达或 HTTP 错误异常。
3.  `function check_link`: 采集一条 Flink CDC 链路，返回 `FlinkRaw`。
4.  `class K8sClient`: K8s 清单取数的只读 HTTP 客户端。
5.  `function registered_methods`: 返回当前注册的 HTTP 方法集合（断言 ``{"GET"}``）。
6.  `function build_snapshot`: 拉取一轮 T1 清单，返回 `K8sRaw`。
7.  `function probe_version`: 免认证版本探针，区分“不可达”与“凭据失效”。
8.  `function probe_capabilities`: 8 组逐一探测，返回三态结论。
9.  `class KubeSphereClient`: KubeSphere/k8s API 地址的只读客户端。
10. `function probe_nodeport_tcp`: TCP 三次握手探测（通道可用性）。
11. `function check_cluster`: 采集一个 RocketMQ 集群（A 面），返回 ``rocketmq_verdict.MqRaw``。
12. `function collect_host_metrics`: 采集单个主机的全部 16 个 OS 指标。
13. `function collect_all_hosts`: 批量并发采集，每台主机均出现在返回值中。
14. `function check_quorum`: 探一组 ZK 端点并裁定 quorum 健康。

## 关键约束

1.  **HTTP 方法硬约束**：所有 REST/HTTP 客户端（`FlinkRestClient`、`K8sClient`、`KubeSphereClient`）仅允许 ``GET`` 请求，严禁任何写入操作，以应对无认证且 `web-submit = true` 的安全风险。
2.  **凭据生命周期**：`CollectCredentials`、`FlinkCredentials`、`RocketMQCredentials` 中的明文凭据仅在单次调用栈内存活，严禁写入日志、报告或持久化存储。
3.  **错误语义隔离**：`K8sUnreachableError`（连接/超时/TLS 失败）与 `K8sCredentialError`（401/403）必须分列，以区分网络层故障与权限配置错误。
4.  **空值处理原则**：所有采集函数在获取不到数据时，必须返回 ``None``、空列表或标记为失败，严禁冒充 0 或正常值（“拿不到 ≠ 正常”）。
5.  **ZK 协议限制**：ZooKeeper 采集仅使用默认放行的 ``srvr`` 命令，若现场 `zoo.cfg` 未配置 `4lw.commands.whitelist`，则 ``mntr``/``ruok`` 不可用，模块不假装能采。

## 依赖关系

*   **上游依赖**：`core`、`flink_verdict`、`k8s_models`、`k8s_verdict`、`rocketmq_verdict`。
*   **下游依赖**：`(root)`、`web`。
*   **内部模块**：`__init__.py` 刻意不导出 `parse_hosts_json`，主机清单权威来源为 SQLite 的 ``host_assets`` 表。

## 改动指引

1.  **新增采集器**：若需支持新中间件，需新建 `*_collector.py` 和 `*_client.py`。客户端类必须继承只读语义，仅暴露 ``get()`` 或等效读取方法，并在 `tests/test_*_client_readonly.py` 中通过词边界正则验证源码无写动词。
2.  **修改主机清单**：严禁修改 `parse_hosts_json` 或从 JSON 文件读取主机。所有主机信息必须通过 ``host_assets`` 表获取，`__init__.py` 已移除旧路径。
3.  **调整判定逻辑**：采集层（`collector`）不执行任何判定（如健康状态、阈值比较）。若需新增判据，应在对应的 `*_verdict` 包中实现，采集层仅负责产出 `*Raw` 对象。
4.  **测试注入**：所有采集器必须支持依赖注入以绕过真实集群连接。例如 `rocketmq_collector` 通过 ``_client_factory`` 注入假 K8s 客户端，`ssh_collector` 通过 ``_open_ssh_client`` 注入假 SSH 连接。测试代码（如 `tests/test_*`）严禁连接真实集群。
5.  **路径常量管理**：K8s 侧 URL 常量（如 `/apis/`）的唯一宿主为 `k8s_snapshot.py`。判定层、DAO 和路由不得再拼接路径，否则 `tests/test_k8s_client_readonly.py` 会报错。

