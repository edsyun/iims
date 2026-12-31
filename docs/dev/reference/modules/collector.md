# collector — 采集器

> 代码参考文档 · 依据 `collector` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`iims_server/collector` 是 IIMS 的纯采集层，覆盖主机（SSH）、Flink、K8s、RocketMQ、ZooKeeper 五类基础设施的指标获取。所有子模块遵循同一分层原则：**只采集、只算数、只摆事实，不做判定**——判定逻辑分别位于 `flink_verdict`、`k8s_verdict`、`rocketmq_verdict` 等 verdict 包，编排在对应的 `*_collect` 模块。包内 11 个 `.py` 文件共 3189 行，按技术域拆分为 client（HTTP/TCP 只读客户端）、collector（采集编排与原始数据组装）、auth（凭据管理）三类角色。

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

| 公开函数/类 | 所在模块 | 说明 |
|---|---|---|
| `check_link` | `flink_collector` | 采集一条 Flink CDC 链路，返回 `FlinkRaw`（裸指标 + 中文展示行 + messages + flags） |
| `FlinkRestClient` | `flink_client` | 单个 Flink REST 地址的只读客户端，只暴露 `get()` |
| `FlinkUnreachableError` | `flink_client` | REST 不可达 / HTTP 错误异常，`str(exc)` 为可直接展示给用户的中文原因 |
| `FlinkCredentials` | `flink_collector` | 反向代理 Basic Auth 凭据（可选；两个空串 = 不带 Authorization） |
| `build_snapshot` | `k8s_snapshot` | 拉一轮 T1 清单 → `K8sRaw`（判定层的唯一输入，零判级语义） |
| `probe_version` | `k8s_snapshot` | 免认证版本探针，把"不可达"与"凭据失效"分开 |
| `probe_capabilities` | `k8s_snapshot` | 8 组逐一探测，403/404/200 三态结论必须不同 |
| `prom_query` | `k8s_prom` | 一次白名单校验过的 T2 查询 → `{对象标识 → 值}` |
| `check_cluster` | `rocketmq_collector` | 采一个 RocketMQ 集群（A 面），返回 `rocketmq_verdict.MqRaw` |
| `K8sClient` | `k8s_client` | 单个集群端点的只读客户端 |
| `collect_host_metrics` | `ssh_collector` | 采集单个主机的全部 16 个 OS 指标（连一次，跑完 16 条命令） |
| `collect_all_hosts` | `ssh_collector` | 批量并发采集；每台主机都会出现在返回值里 |
| `check_quorum` | `zk_collector` | 探一组 ZK 端点并裁定 quorum 健康（Z1/Z2） |

## 关键约束

1. **GET-only 硬约束**：Flink REST、K8s API、KubeSphere API 的客户端全部只暴露 `get()`，巡检系统全程只读，与「绝不代改库」同一口径。`tests/test_flink_client_readonly.py`、`tests/test_rocketmq_client_readonly.py` 用词边界正则钉住采集器源码不得出现写动词。
2. **采集层不碰 SQLite、不解密凭据、不做判定**：`flink_collector` 产出 `FlinkRaw`，`rocketmq_collector` 产出 `MqRaw`，`k8s_snapshot` 产出 `K8sRaw`——方向只能是 collector → verdict，不可反向。
3. **K8s 侧 URL 常量的唯一宿主是 `k8s_snapshot`**：判定层、DAO、路由都不许再拼路径；`tests/test_k8s_client_readonly.py` 全仓扫 `/apis/` 字面量，出现第二处即红。
4. **主机清单唯一权威是 SQLite 的 `host_assets` 表**：`__init__.py` 刻意不再导出 `parse_hosts_json`，"从 json 文件读主机"是没有任何调用点的死路径。
5. **ZK 探测只用默认放行的 `srvr`**：现场 `zoo.cfg` 未配 `4lw.commands.whitelist`，`mntr`/`ruok` 默认被禁，不假装能采；将来白名单变更走运维流程，同一模块再补 mntr 解析。
6. **K8s Prometheus 代理路径固定**：`/api/v1/namespaces/{ns}/services/http:{svc}:{port}/proxy/api/v1/query`，只允许 GET + query 参数，白名单校验不过则请求根本不发出。

## 依赖关系

**上游依赖**（collector 导入）：`core`（公共工具）、`flink_verdict`（`FlinkRaw` 数据类）、`k8s_models`（`K8sRaw` 数据类）、`k8s_verdict`（K8s 判定逻辑）、`rocketmq_verdict`（`MqRaw` 数据类）。

**被依赖**（导入 collector）：`(root)`（应用入口）、`web`（路由层）。

`ssh_collector` 通过 paramiko 远程执行 shell 命令，是唯一涉及 SSH 协议的子模块；其余子模块均通过 HTTP GET 与目标系统交互。`k8s_auth` 提供 `K8sTokenProvider`（通道 B 静态 token，默认）和 `ConsoleLoginProvider`（通道 A，首期不实现、不留 TODO 桩）两种凭据获取方式，`k8s_snapshot` 只接 `authorization_header()` 回调，不感知认证细节。

## 改动指引

- **新增采集域**：在 `collector/` 下新建 `*_client.py`（只读 HTTP 客户端，只暴露 `get()`）+ `*_collector.py`（采集编排，产出 `*Raw` 数据类），verdict 包放判定逻辑，保持 collector → verdict 单向依赖。
- **新增 OS 指标**：在 `ssh_collector.py` 的 `MetricSpec` 定义中追加条目，`collect_host_metrics` 会自动遍历执行；`parse_metric_output` 集中处理成败判定。
- **修改 K8s 路径**：只改 `k8s_snapshot.py`（URL 常量唯一宿主），改后跑 `tests/test_k8s_client_readonly.py` 全仓扫描确认无第二处 `/apis/` 字面量。
- **测试注入**：`rocketmq_collector` 暴露 `_client_factory`、`_tcp_probe`、`_http_probe` 三个注入点；`ssh_collector` 的 `_open_ssh_client` 是全模块唯一连接构造点，也是测试的注入缝。
- **凭据变更**：`FlinkCredentials`、`RocketMQCredentials`、`CollectCredentials` 均为明文只在本次调用内存活，不进日志/报告；`K8sTokenProvider` 的 `load_token_file` 是兜底通道，只作通道 B 不可用时的备份。
