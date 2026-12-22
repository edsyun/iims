# K8s 集群巡检设计（规格）

> - 日期：2026-11-12
> - 状态：**实现已落地，本文为设计回写（规格化）**。本文不是待排期方案，也不是功能规划稿；
>   它把当前工作区里已经存在的 K8s 巡检实现、口径与边界逐条固化成可读规格，供后续维护、
>   评审与回归对齐。凡本文与代码冲突，以代码为准并顺手更新本文（AGENTS.md 开篇）。
> - 事实来源：本仓库 `iims_server/` / `iims/core/` / `tests/` 当前源码与测试，
>   `iims_server/migrations.py` 的 0024 迁移，以及 `tests/fixtures/` 冻结件。
>   本文不引入任何尚未落地的方案；「待办」集中在 §9 / §10，并明确标注性质。
> - 关联：[仓库约定](../../AGENTS.md)（§2 硬性边界 / §4 数据不变量 / §8 文档分类）、
>   [架构说明](../dev/architecture.md)、新增集群操作指南（原 原 docs/user-guide/k8s-add-cluster-guide.md（已移除），2026-11-23 起移除）、
>   [CMDB 资产台账设计](2026-11-12-cmdb-asset-management-design.md)、
>   [v1.1 API 规格](v1.1-api-spec.md)（趋势 / 告警 / 分级保留 REST 契约）、
>   [RocketMQ 巡检设计](2026-11-09-rocketmq-inspection-design.md)（同构参照）
> - 文档分类：AGENTS.md §8.1 → `docs/designs/`（已实现的实施设计规格，定义「做什么 + 为什么」）

---

## 0. 结论速览

| 问题 | 结论 | 代码落点 |
| --- | --- | --- |
| 定位 | 六类巡检能力之一，与 Flink / RocketMQ **同构**：纯函数判定层 + 编排层 + HTTP 采集层 + DAO + Web 三段 + 报告分区 | `iims_server/k8s_*.py`、`collector/k8s_*.py` |
| 采集边界 | **全程 GET-only、对集群零写入**；不读 Secret / ConfigMap 值 / 容器日志 / env 值；解析即脱敏 | `collector/k8s_client.py`、`k8s_models.py` |
| 取数分两条 | **T1** apiserver/console 清单快照（一次拉取、多判据共用）；**T2** apiserver 服务代理查集群内 Prometheus（固定 3 条 PromQL） | `collector/k8s_snapshot.py`、`k8s_prom.py` |
| 可达 ≠ 有权 | 异常三分法：不可达 / 凭据或权限 / API 未注册 **必须分开**，token 失效绝不误报成集群宕机 | `k8s_client.py`、`k8s_collect.py` |
| 能力探测先行 | 8 个 API 组逐组 `?limit=1` GET 探测，三态 `readable/forbidden/absent`；`endpointslices` 未放行时 K17/K18 **不输出结论**，绝不回退「0 后端判 F」 | `k8s_snapshot.py::probe_capabilities` |
| 缺数语义 | **取不到 ≠ 0**：失败写 `gaps[资源] = 中文原因`，200 空集合才是事实「0 个」；Prometheus 取不到时键缺失，不填 0 | `K8sRaw.gaps`、`k8s_verdict.py` |
| 判定 | 零 I/O 纯函数 `verdict()`；二值 `verdict`（ok/fail）+ 三色 `severity`（ok/warning/critical）；阈值**只有一个来源** | `iims_server/k8s_verdict.py` |
| 落库 | `k8s_check` 刻意**没有** `verdict` / `severity` 列，只落 `hits_json` + `fail_keys_fingerprint`；结论一律由 `derive_status()` 现算 | `dao/k8s_clusters.py`、`k8s_verdict.derive_status` |
| 两车道 | `run_id=None` 定时车道只写 `k8s_metrics` 裸指标，不判级、不写 check、不发通知；给了 `run_id` 才判级并写 `k8s_check` | `k8s_collect.dispatch`、`scheduler.py`、`executor.py` |
| fail 口径 | 7 个命中键（产品口径「fail 6 项」是检查项数，K1 占两个键），可由项目配置覆盖，口径变更有指纹护栏 | `K8S_FAIL_KEYS`、`fail_keys_fingerprint()` |
| 凭据 | 只读 SA token 密文入库（AAD 绑 `cluster_id`），600 权限文件为兜底；页面只显示「已设置 / 未设置」，绝不回显 | `dao/k8s_clusters.py::upsert_credential`、`web/routes_k8s.py` |
| P0 项 | 冻结清单 `tests/fixtures/k8s-inspection-p0-items.json` 是唯一需求快照；当前 26 项，**代码与测试不写死项数** | `K_ITEM_PHASE`、`tests/test_k8s_fixture_inventory.py` |
| S2 装配 | `K7 / K25 / K27 / K28` 标 `PHASE_S2` 是**批次归属不是未做**：验收落点在报告 / Web 装配出口；L4 治理三项只统计、不出判级键 | `K_ITEM_PHASE` 注释、`iims/core/report.py` |

---

## 1. 背景、范围与不变量

### 1.1 为什么有这份文档

K8s 巡检的实现先于设计文档落地：0024 迁移、六张表、判定层、采集层、Web 配置页、
报告分区、告警、时序、保留与一整套离线测试都已在仓库中，但 `docs/designs/` 下
缺一份对应该能力的规格文档，`docs/dev/architecture.md` 的模块清单与
`AGENTS.md` 的索引也还没同步到 K8s（见 §9.1）。本文补上这一层：

1. 把散落在模块 docstring / 测试头 / migration 注释里的**口径决策**集中成单一可读来源；
2. 明确哪些是硬红线、哪些是可配置项、哪些是刻意不做；
3. 给后续改动提供「改哪里、连带改哪些、被哪些测试钉住」的对照表。

### 1.2 范围

**在范围内**

- 集群级只读清单巡检：节点、工作负载、Pod、Service / Ingress / EndpointSlice、事件、PV/PVC、L4 治理清单；
- 集群内 Prometheus 的两个补充数据源（24h 容器重启增量、PVC 实际用量 / 容量）；
- 项目级多集群配置、范围白名单、人工事实登记、凭据管理、启停；
- 判定 → 落库 → 整轮结论 → 报告 → 主动告警 → 趋势 → 保留的完整链路；
- 全离线测试策略与 fixture 冻结件。

**不在范围内**

| 不做 | 理由 / 现状 |
| --- | --- |
| 对集群的任何写操作（含 `exec` / `attach` / `portforward` / `eviction` / `log` 子资源） | A1 红线，源码级守卫见 §3.1 |
| 采集 Secret、ConfigMap 值、容器日志、env 值 | 解析即脱敏，§3.5 |
| 控制台登录态通道 | `ConsoleLoginProvider` 首期显式抛 `K8sCredentialUnavailable`，只允许静态 token |
| 部署 / 变更 / 自动修复 | 巡检系统只出结论与处置建议 |
| 按命名空间扇出全量清单 | K4 需「节点全量 Pod」，集群级 list 才保持「同一快照」语义；只有 EndpointSlice 例外按 ns + labelSelector |
| 集群内逐 Pod 细粒度曲线进趋势页 | 节点名无法进固定白名单，留在 `k8s_metrics` 快照与卡片 |
| S2 之前的 L4 治理判级键 | K25/K27/K28 只统计、只出汇总提示（D1 裁决） |

### 1.3 必须遵守的仓库不变量（AGENTS.md §4 → K8s 落点）

| # | 不变量 | K8s 侧落点 |
| --- | --- | --- |
| 1 | 容量预警不改变 verdict | 超配率、卷水位等 `critical` 命中若不在 fail 键集合内，`verdict` 仍为 `ok`，卡片显示「需关注」 |
| 2 | 单向降级 | 单资源失败只进 `gaps`；能力探测 `forbidden/absent` 只收紧结论，绝不回退成「0 个」 |
| 3 | 拿不到的指标不输出该 key，也不用 0 冒充 | `K8sRaw.gaps` / `prom` 键缺失；`numeric_metrics()` 不出该键；探测失败只写 `lane_a_*` 健康位 |
| 4 | 每类阈值只有一个来源 | `k8s_verdict.DEFAULT_K8S_THRESHOLDS`；`dao/alert_rules.py` 只 `dict(...)` 派生登记，AST 守卫见 §8 |
| 5 | 面向用户的文案一律中文且可操作 | `ITEM_LABELS`、`_K17_STATE*_ACTION`、`alert_rules.METRIC_LABELS` |
| 6 | 口径差异必须写进报告 | Pending 300s 标注「工程默认值无现网校准」；重启 warning/critical 分列两个来源；缺 `serving` 回退给出统一说明 |

---

## 2. 总体架构

### 2.1 分层与模块清单

```
iims_server/
  collector/k8s_client.py      HTTP 客户端：GET-only、异常三分法、base 归一化、重试/超时
  collector/k8s_auth.py        provider：静态 token、token 文件（600）、console 通道占位
  collector/k8s_snapshot.py    T1：URL 常量唯一宿主、A15 能力探测、清单快照、gaps
  collector/k8s_prom.py        T2：服务代理 PromQL、目标白名单、同一 time=
  k8s_models.py                纯解析层：API JSON → 判定层 dataclass（解析即脱敏）
  k8s_verdict.py              纯判定层：阈值、命中键、规则体、结论现算（零 I/O）
  k8s_collect.py               编排层：凭据 → 探测 → 快照 → 判级 → 两车道落库
  dao/k8s_clusters.py          六张表 DAO、scope 第一参数、密文 AAD、check 行现算
  web/routes_k8s.py            配置页 / 写操作 / JSON API 三段
  executor.py / scheduler.py   轮次车道 / 定时车道入口
  alert_engine.py / timeseries.py / retention.py   告警 / 趋势 / 保留
iims/core/report.py            K8s 集群巡检报告分区（卡片 + 待人工确认区块）
tests/                         全离线用例 + fake apiserver + 冻结 fixture
```

边界纪律（与 `docs/dev/architecture.md` 一致）：

- **DAO 一律 scope 第一参数**，路由层做格式校验、DAO 只拆分不校验（`routes_k8s.py` docstring）；
- **URL 常量只有一个宿主**：`/apis/`、`/kapis/`、`/proxy/api/v1/query`、`/api/v1/nodes`
  字面量只许住在 `k8s_snapshot.py` / `k8s_prom.py`，全仓扫描守卫钉住（`test_k8s_client_readonly.py`）；
- **判定层不 import 采集层/DAO**：`K8sRaw` / `K8sScopeConfig` 是纯数据契约，判定层只读；
- **延迟导入保持单向**：`k8s_collect.dispatch()` 内才 import `dao.k8s_clusters`，DAO 不 import 编排层。

### 2.2 数据流与两车道

```
                       ┌──────────── 巡检轮次车道 (run_id 非 None) ────────────┐
scheduler / executor → k8s_collect.dispatch(scope, conn, project_id, run_id=…)
                            │
                            ├─ ① 凭据装配  k8s_cluster_credential.token_enc → 解密
                            │              或 token_file_path (600) 兜底
                            ├─ ② 免认证版本探针  → K1 不可达早退
                            ├─ ③ 认证存活探针    → K1 凭据失效早退
                            ├─ ④ A15 逐组能力探测（8 组，三态）
                            ├─ ⑤ T1 清单快照 → K8sRaw（gaps 记缺数）
                            ├─ ⑥ T2 Prometheus 代理（3 条查询、同一 time=）
                            └─ ⑦ verdict(raw, cfg, prior, fail_keys) → K8sCheck
                                     │
         ┌───────────────────────────┴────────────────────────────┐
         │ run_id=None：只写 k8s_metrics（含 lane_a_ok/lane_a_error）│
         │ run_id 给了：写 k8s_check（hits + 口径指纹）+ 整轮结论    │
         └───────────────────────────┬────────────────────────────┘
                                      ↓
        executor: verdict 汇总 / alert_engine / timeseries / iims.core.report / retention
```

车道硬边界（`k8s_collect.dispatch`）：

- `run_id=None`（`scheduler.py`，`blocking=False`）：**只**写 `k8s_metrics` 裸指标，
  绝不写 `k8s_check`、绝不判级、绝不发通知；
- `run_id` 给了（`executor.py`）：判级在 `collect_cluster()` 内完成并写 `k8s_check`，
  `verdict='fail'` 计入整轮 `fail_count`；
- `K8S_COLLECT_LOCK` **刻意独立**于 `COLLECTION_LOCK` / `FLINK_COLLECT_LOCK`；定时车道抢不到
  锁返回空列表跳过本轮，不排队、不阻塞其它巡检；
- 采集前失败（凭据缺失 / provider 装配异常 / 编排异常，一个请求都没发出去）：只落
  `lane_a_ok=0` + `lane_a_error`，**业务 key 绝不写 0**；轮次车道据此合成带标志的 raw 并必出
  K1 结论（两形态：凭据失效 ≠ 集群宕机）；
- `prior` 取**最后一轮** `k8s_check`（跨轮状态链，如 K17 摘流 streak），且必须在写本轮库之前取，
  否则 `latest_check_row` 会读到本轮自己；并列破序用 `collected_at DESC, id DESC`。

### 2.3 与 Flink / RocketMQ 的同构点

判定收敛、两车道、`*_check` / `*_metrics` 双表、报告分区、`*_report_payload_from_run` 重建路径、
主动告警两通道、趋势白名单、分级保留，全部沿用既有能力形态。差异集中在三点：

1. `K8sRaw` 没有 `numeric` 字段，集群级裸值由 `numeric_metrics(raw)` 现算；
2. `k8s_check` 明确不落 `verdict` / `severity`（结论现算纪律更严格）；
3. 报告卡多出一个 **K19b「待人工确认」独立区块**（首期唯一无法机器闭环的环节）。

---

## 3. 采集设计

### 3.1 只读红线（A1）

`collector/k8s_client.py` 把「巡检对集群零写入」变成机器事实，而不是文档承诺：

- `ALLOWED_METHODS = frozenset({"GET"})`；真正发请求查的是 `_TRANSPORT = {"GET": requests.get}`，
  `registered_methods()` 返回同一张表的键集合——**运行时与测试共用一份事实**，不存在「临时换个动词」的口子；
- `_request()` 收到非注册方法在**任何网络调用之前** `RuntimeError`；
- 测试三层钉：注册表事实 → 类公开可调用只有 `get()` → 源码词边界扫写动词与写类端点
  （exec / attach / portforward / eviction / log，连注释一起扫）；
- base 归一化 `_normalize_base()` 只保留 `scheme://host[:port]`，丢弃深链 path/query/fragment，
  拒绝 userinfo，scheme 只允许 `http` / `https`；
- `https://`（apiserver 6443 通道）**必须**带 CA 校验，代码里没有关闭校验的开关；
  `http://`（console NodePort）允许但 token 明文可截，风险写入 §9；
- 单请求超时 10 s，分页 `limit=500`；只对连接类失败重试 1 次（GET 幂等），
  401/403/404/5xx 不重试——重试只会把同一 token 再送一遍。

**异常三分法**（K1 的承重结构）：

| 异常 | 含义 | 处置 |
| --- | --- | --- |
| `K8sUnreachableError` | 连接失败 / 超时 / TLS 失败 / console 5xx / 响应非 JSON | `cluster_unreachable` |
| `K8sCredentialError` | 401 / 403 凭据无效或权限不足 | `credential_invalid`，**绝不与宕机混判** |
| `K8sApiAbsentError` | 404 API 未注册 | 能力探测记 `absent`；**未注册 ≠ 故障 ≠ 正常** |

### 3.2 探测序列（`collect_cluster()` 五步，顺序不可换）

1. **免认证版本探针**：`probe_version()` 按通道形态取路径——console `/kapis/version`、
   apiserver `/version`。失败即 `cluster_unreachable` 早退；版本面 404 视为「通道形态错配」，
   仍按不可达报，不冒充「可达但没版本」；
2. **认证存活探针**：`GET /api/v1/nodes?limit=1`（F15 实测 200）。可达性已过，
   此时 401/403 只剩「凭据失效」一种解释；
3. **A15 能力探测先行**：8 组各打一次 `?limit=1`，得到 `readable` / `forbidden` / `absent`；
   探测形态一律 GET，**绝不借道 authorization 自审子资源**（那是写形态）；
4. **T1 清单快照**；
5. **T2 Prometheus 代理**（凭据已挂 `credential_invalid` 则整段跳过，不再锤）。

每一步的异常都在编排层映射成带 `flags` 的极简 `K8sRaw`，判定层按标志早退——
「不可达」与「凭据失效」不会退化成一堆 `gaps` 里的对象级噪声。

**8 组能力探测路径**（`CAPABILITY_PROBES`）：`core` / `apps` / `discovery` /
`batch` / `networking` / `storage` / `policy` / `autoscaling`。
`discovery` 组（endpointslices）是 K17/K18 的前置条件：

- `readable` → 正常取该 Service 的**全部分片**；
- `forbidden` → `gaps["endpointslices"] = "discovery.k8s.io/v1 未授权（403）：请核对 ClusterRole 是否含 endpointslices"`；
- `absent` → `gaps["endpointslices"] = "…未注册（404）：集群版本过旧或 API 组未启用"`；

两种非 `readable` 情况下 K17/K18 **不输出结论**，绝不回退「0 后端判 F」。

### 3.3 T1 清单快照

`collector/k8s_snapshot.py::build_snapshot()` 一次拉取、多判据共用，是 URL 常量的唯一宿主。

| 组 | 资源 / 路径 | 说明 |
| --- | --- | --- |
| core | `nodes` `pods` `namespaces` `services` `events` `persistentvolumes` `persistentvolumeclaims` | events **只走 core**，不写 `events.k8s.io` 兼容分支 |
| apps | `/apis/apps/v1/{deployments,statefulsets,daemonsets}` | 三形态在解析层抹平为 `WorkloadInfo.kind` |
| networking | `/apis/networking.k8s.io/v1/ingresses` | K19c 现况行 |
| L4 轻清单（`LIGHT_GROUPS`，7 组） | resourcequotas / limitranges / horizontalpodautoscalers / poddisruptionbudgets / jobs / cronjobs / ingressclasses | 统一解析为 `LightObjectInfo`（只留标识），唯一消费者 `k8s_verdict._governance`，**只统计不判级** |
| discovery | `/apis/discovery.k8s.io/v1/namespaces/{ns}/endpointslices?labelSelector=kubernetes.io/service-name=…` | 只对「入口清单 ∪ Ingress 后端」逐服务取**全部分片** |
| 仅登记 + 探测 | `storageclasses`、`policy/v1beta1`、`autoscaling/v2beta2` | 前者没有消费者就不取（不造无主数据）；后两者实测 404 / 虽通但禁用，不写兼容分支 |

约束：

- **集群级 list 不按命名空间扇出**：K4 口径是「节点全量 Pod」，扇出会破坏「同一快照」语义并放大请求数；
- 分页走 `continue` token，`LIST_PAGE_LIMIT=500`、`max_pages=4`；快照有 `deadline_seconds`
  （默认 60 s；`deadline_or_none()` 把 `<=0` 转成 `None` = 不限）与单调时钟 `clock` 注入点；
- **空集合与取不到在数据结构上不同**：200 空 → 正常入元组（事实「0 个」）；
  4xx/5xx/超时/分页不齐 → `gaps[资源] = 中文原因`，凡没取到的资源必有 gaps 条目；
- **单向降级 + 认证失败上限**：单资源失败只进 gaps；连续两次 401/403 说明 token 中途失效，
  置 `credential_invalid` 标志后**不再发起任何请求**，未取资源全部记 gaps——
  一次配错绝不放大成逐对象几十条（判定层对标志早退，双保险）。

### 3.4 T2 Prometheus 服务代理

`collector/k8s_prom.py` 是 K11 / K23 补充数据的唯一权威，四条不得开口子的约束：

1. 路径固定 `/api/v1/namespaces/{ns}/services/http:{svc}:{port}/proxy/api/v1/query`，
   **只允许 GET + query 参数**（F15 实测 200 的形态）；
2. `(ns, svc)` 不在注入白名单里**在网络调用前直接拒绝**（`K8sPromTargetRejected`），
   把 RBAC 的宽口子在代码里收住；
3. **不许按 label 自行搜索服务**，目标只有 `(namespace, service, port)` 点名一种来源；
4. 三条查询共用**同一个 `time=`**（本轮快照 UTC 时刻），避免 K11 与 K23 取自两个瞬间。

固定 3 条 PromQL（一轮调用数固定 3，与对象数无关）：

| 常量 | PromQL | 消费方 |
| --- | --- | --- |
| `PROMQL_RESTARTS_24H` | `increase(kube_pod_container_status_restarts_total[24h])` | K11 critical 档 |
| `PROMQL_PVC_USED` | `kubelet_volume_stats_used_bytes` | K23 实际用量 |
| `PROMQL_PVC_CAPACITY` | `kubelet_volume_stats_capacity_bytes` | K23 卷容量 |

代理目标三元组是**项目级明文字段不是密文**（`k8s_cluster.monitoring_namespace` /
`prometheus_service` / `prometheus_port`，默认 `kubesphere-monitoring-system` /
`prometheus-k8s` / `9090`）：它是路由事实、非秘密，多项目各指自己的监控栈，配错的后果是被
RBAC 403 而不是扩大代理面。代理取不到 → `gaps["prometheus"]`：K11 退原生 `lastState` 增量
兜底、K23 整项不输出，**绝不把降级当正常、绝不填 0**。

### 3.5 解析即脱敏

`k8s_models.py` 是 API JSON → 判定层 dataclass 的纯解析层，也是脱敏边界：

- **不读** Secret、ConfigMap 值、容器日志、容器 env 值；
- `EndpointInfo` / `EndpointSliceInfo` 只保留 `ready` / `serving` / `terminating` 三个条件位，
  **不保存后端地址**；地址族只用于 `ADDRESS_TYPE_FAMILY` 归类
  （`IPv4/IPv6 → ip`、`Hostname → hostname`、`FQDN → fqdn`）；
- `endpoints: null` 与 `[]` 归一为同一个空集合；条件位三态 `None/True/False`，
  **缺 `serving` 键 ≠ 值为假**（缺键回退 `ready` 计数并给出统一说明）；
- 数量解析：CPU / 内存 quantity → float，时间字符串 → 时间戳；**解析失败返回 `None`，不用 0 冒充**。

主要 dataclass：`NodeInfo`、`PodInfo`、`WorkloadInfo`、`ServiceInfo`、`EndpointInfo`、
`EndpointSliceInfo`、`EventInfo`、`NamespaceInfo`、`PvInfo`、`PvcInfo`、`StorageClassInfo`、
`IngressInfo`、`LightObjectInfo`。

### 3.6 Effective requests / limits 口径

`_effective_request()` 按 K8s 官方口径计算：

```
effective = max( Σ 普通容器 requests/limits,  max(initContainers requests/limits) )
```

原生 sidecar（`restartPolicy: Always`）同时进入 Σ。口径版本钉在常量
`EFFECTIVE_RESOURCE_SPEC_VERSION = "k8s-effective-v1"`——**承诺量 / 可分配量**（K4 超配率）
与 **实际用量 / 卷容量**（K23 卷水位）是两种语义，文案与阈值都不许混用。

### 3.7 缺数语义速查

| 情形 | 数据结构 | 判定层行为 |
| --- | --- | --- |
| 200 且 `items: []` | 入空元组，`gaps` 无此键 | 事实「0 个」，正常参与判据（如「节点清单为空」出 R + 未评估标注，不升 F） |
| 401 / 403 / 404 / 超时 / 分页不齐 | `gaps[资源] = 中文原因` | 该资源相关判据不输出结论，记 `incomplete` |
| Prometheus 代理不可用 | `gaps["prometheus"]`，`prom` 对应键**缺失** | K11 退原生 lastState、K23 整项不输出 |
| 探测类早退（不可达 / 凭据失效） | `K8sRaw.flags` 带标志 | 判定层早退，只出 K1 结论 |
| 请求都没发出去（凭据装载失败） | 不写业务 key | 只写 `lane_a_ok=0` + `lane_a_error`；轮次车道合成 flagged raw |

---

## 4. 判定设计

### 4.1 输入 / 输出契约（零 I/O 纯函数）

`iims_server/k8s_verdict.py` 不发 HTTP、不落盘、不连集群、不读时钟以外的外部状态。

| 契约 | 内容 |
| --- | --- |
| `K8sRaw` | 一轮 T1 + T2 + 缺数记录：`nodes/pods/workloads/services/endpoint_slices/events/pvs/pvcs/namespaces`、`extras`、`prom`、`gaps`、`flags`、`elapsed_ms`。`endpoint_slices` 传入契约是**同一 Service 全部分片聚合后整体给入**（一片空 ≠ 无后端） |
| `K8sScopeConfig` | 全部来自表、不来自代码：`in_scope`、`workspace_of`、`expect_empty`、`entry_services`、`expected_master_count` / `expected_worker_count`、`event_window_seconds` |
| `K8sCheck` | `verdict` / `severity` / `hits` / `metrics` / `warnings` / `alerts` / `messages` / `actions` / `fail_reasons` / `pending_manual` / `state` / `alert_keys` / `warning_keys` |
| `verdict(raw, *, cfg, prior=None, now=None, fail_keys=None)` | **不接受 `thresholds` 参数**——报告颜色固定，阈值不可按项目漂移 |
| `numeric_metrics(raw)` | 集群级 / 逐节点裸指标，供 `k8s_metrics`、时序与告警取值 |

`state` 是给下一轮用的跨轮快照（纯 float、可 JSON 序列化），**不是展示数据**。

### 4.2 收敛规则与「结论现算」

`_finalize()` 与 `derive_status()` 同规则（照 `flink_verdict` 三色口径）：

- `verdict`：任一 `critical` 命中且该键 ∈ fail 口径 → `fail`，否则 `ok`（**二值**）；
- `severity`：有 `critical` → `critical`；否则有 `warning` → `warning`；否则 `ok`（**三色**）；
- `critical` 且 `verdict='ok'` 的卡片显示「**需关注**」而不是「异常」；
- 不在 fail 集合内的 `critical` 进 `alerts` / `alert_keys`（告警直发通道），
  在集合内的进 `fail_reasons`（轮次异常 + 飞书通知）。

**结论现算，不入库**：`k8s_check` 表刻意没有 `verdict` / `severity` 列。`insert_check()` 只落
`hits` 与派生的展示字段，`latest_check_row()` / `list_check_rows()` / `list_check_rows_for_run()`
经 `_check_from_row()` 一律调 `derive_status(hits, fail_keys=当前配置)` 重建结论。
因此「阈值单一来源」与「口径可配置」不冲突：展示定级不变，只有 fail 口径可变且有护栏。

### 4.3 阈值单一来源（§7 阈值）

`DEFAULT_K8S_THRESHOLDS` 是**展示定级唯一来源**，`dao/alert_rules.py` 只做
`dict(_K8S_THRESHOLDS[...])` 派生登记；`tests/test_k8s_threshold_single_source.py`
用 AST 扫「表形态字面量」，全仓生产源码不允许出现第二份。

| 指标键 | warning | critical | 口径与注意点 |
| --- | --- | --- | --- |
| `k8s_node_limits_mem_pct` | 85 | 100 | 承诺量 / 可分配量；与主机磁盘 80/85/70 无关 |
| `k8s_node_limits_cpu_pct` | 85 | 100 | 同上 |
| `k8s_node_pods_pct` | 90 | 100 | 分母 `status.capacity.pods`（实测 110），不用 250 缺省 |
| `k8s_workspace_limits_pct` | — | 100 | **只有红线、不设黄档**；`get_threshold` 缺档兜底 80 不是任何人的决定，告警侧不得查 warning |
| `k8s_container_restarts_24h` | 1 | 5 | warning 来自本轮原生 `lastState` 增量，critical 来自 `increase([24h])`，**两个来源必须在文案里分列** |
| `k8s_pending_seconds` | 300 | 300 | 工程默认值、**现网无校准数据**，报告与指标标签必须带这句；与 ImagePullBackOff（明确失败）分开判 |
| `k8s_pvc_used_pct` | 70 | 85 | 实际用量 / 卷容量，与超配率语义不同 |

`alert_rules.METRIC_MAX_THRESHOLDS` 另登记**值域上限**（不是阈值复刻）：超配率 / 工作空间汇总
→ 1000（现测 202% / 217–242%），卷水位 / 容器组占比 → 100，重启窗口 → 10000，
Pending → 86400。「可超过 100% 的百分比」与「用量百分比」分开登记，不许统一放开。

### 4.4 fail 口径与变更护栏

`K8S_FAIL_KEYS` 共 **7 个键**：

```
cluster_unreachable      K1 不可达（版本 / 存活探针不通）
credential_invalid       K1 凭据无效或权限不足（401/403）
node_not_ready           K2 节点未就绪
workload_ready_zero      K8 副本就绪数为 0
daemonset_gap_ge2        K9 DaemonSet 覆盖缺口 ≥2
entry_service_no_backend K17 对外入口无后端
pvc_lost                 K21 PVC 丢失
```

> 产品口径「fail 6 项」指的是**检查项数**（K1 占两个键），键集合是 7。
> 用户指南 `原 docs/user-guide/k8s-add-cluster-guide.md（已移除）` 的复选框与这 7 个键一一对应。

口径调整走项目配置 `k8s_cluster.fail_keys_json` + 变更记录，**不许改代码发版**。
`fail_keys_fingerprint()` = `sha256("\n".join(sorted(set(keys))))[:12]`，采集那一刻写进
`k8s_check.fail_keys_fingerprint`；重建视图拿它与当前配置比对，不一致必须在历史轮次上标
「口径已变更（生效于 X）」——这是「结论现算会重述历史」的**唯一可见性护栏，不是可选项**。

### 4.5 抑制规则与 K17 两态

判定层对易误报场景的收敛（对应 `ITEM_LABELS` 中非 fail 的 S1b 项）：

- **预期为 0 白名单**（`expect_empty`）：元素为三段式 `工作空间/命名空间/名称`，白名单外的
  「副本缩容到 0」出 R/Y 不出 F；
- **范围闸**（`in_scope`）：所有对象先过命名空间白名单；范围外明细只参与聚合，不进判定输出；
- **全分片聚合**（10a）：同一 Service 的一片空、另一片有后端 → 不得判悬空；
- **地址族**（10b）：`Hostname` / `FQDN` 排除计数，表外取值 → `entry_service_unevaluated`（未评估，不判 F）；
- **节点压力 / cordon / 控制面偏差 / 节点清单为空**：出 R/Y + 未评估标注，不升 F；
- **K1 两键分离**：凭据过期与集群宕机文案、处置都不同。

**K17 两态是两套不得互换的文案常量**（模块级常量，不是行内串）：

| 态 | 判据 | 文案方向 | 档位 |
| --- | --- | --- | --- |
| 态①「从未起来 / 非摘流」 | 无端点，或有端点但存在非 terminating 者（含缺 terminating 键） | 核对 selector / readyReplicas / 白名单漏配 | 可当轮判 F |
| 态②「正在摘流」 | 全部 `serving=false` 且全部 `terminating=true` | 滚动 / 排水窗口内属预期，观察下一轮 | 走连续轮次链，最多「需关注」；跨轮卡住（第 3 轮起）只换文案**不升 F** |

`entry_service_draining`（态②）与 `entry_service_unevaluated`（地址族未识别）是**两个不同事实**，
档位与文案都不同，绝不复用同一个 key。

### 4.6 范围与人工事实（全部来自表，不来自代码）

| 配置 | 表 / 来源 | 作用 |
| --- | --- | --- |
| `in_scope_json` | `k8s_cluster` | 命名空间白名单（已由工作空间展开） |
| `workspace_of` | namespace `kubesphere.io/workspace` 标签派生 | 工作空间归属；缺失记「未标记工作空间」，**不猜、不判红** |
| `k8s_expect_empty` | 独立表 | 「预期为 0」三段式标识 |
| `k8s_entry_service` | 独立表 | 对外入口清单（K17 成立的人工事实；不登记就只能把所有 NodePort 空后端一起冤枉判 F） |
| `expected_master_count` / `expected_worker_count` | `k8s_cluster` | K3 基线，配置事实不是阈值；`None` = 未配置不判 |
| `event_window_seconds` | `k8s_cluster`，默认 86400 | 事件窗口是周期事实、不是阈值，保留 |

`split_entry_ident()` 负责三段式标识拆分；格式校验在路由层（`routes_k8s.py`），DAO 只拆分不校验。

### 4.7 P0 检查项与批次归属

- **唯一需求快照**：`tests/fixtures/k8s-inspection-p0-items.json`，当前 26 项
  （K1–K7、K8–K14、K17/K18/K19/K19b/K19c、K20–K23、K25/K27/K28）。
  文件的 `items_from` / `verified_against` 两字段是逐项核对流程契约：
  清单变化则两字段一起前进并重置 items；**仅核对无变化也要前进 `verified_against`**
  （`items_changed=false`）——过期状态句比缺状态句更害人。
  `extraction` 里特别记了 K23 行的判级列是粗体 `**P0**`，按 `| P0` 前缀匹配会静默漏项。
- `K_ITEM_PHASE` **只登记批次归属，不写死项数**：L0（K1–K7）、L1（K8–K14）、
  L2 入口面（K17–K19c）、L3 事件与存储（K20–K23）、L4 治理汇总（K25/K27/K28）。
- **标 `PHASE_S2` 是归属不是未做**：K7（版本错配）与 L4 三项的验收落点本来就在
  S2 报告 / Web 装配出口；判定层对 L4 **只统计、只出汇总提示、不出判级键**，
  `ITEM_LABELS` 不含这三键是正确形态，不是缺口。

---

## 5. 数据模型（0024 迁移）

`iims_server/migrations.py::Migration(24, "k8s_inspection", …)` 建六张表，全部带 `scope`
并 `REFERENCES project(slug) ON DELETE CASCADE`；0025 是 CMDB，与之无关。

| 表 | 键 / 索引 | 用途 |
| --- | --- | --- |
| `k8s_cluster` | `PRIMARY KEY (scope, id)`、`UNIQUE (scope, name)`、`idx_k8s_cluster_scope` | 集群配置：base_url、auth_mode、T2 三元组、deadline、期望台数、事件窗口、`fail_keys_json`、`in_scope_json`、`token_file_path`、`enabled`、时间戳 |
| `k8s_expect_empty` | `PK (scope, cluster_id, ident)`，复合外键级联 | 「预期为 0」白名单 |
| `k8s_entry_service` | `PK (scope, cluster_id, ident)`，复合外键级联 | 对外入口清单 |
| `k8s_cluster_credential` | `PK (scope, cluster_id)` | `token_enc` 密文 + `updated_at` |
| `k8s_check` | `idx_k8s_check_query (scope, cluster_id, collected_at)` | 轮次命中集：`hits_json`、`fail_keys_fingerprint`，以及展示用 JSON 列与 `state_json`；`run_id` **无外键**（刻意，见下） |
| `k8s_metrics` | `idx_k8s_metrics_query (scope, cluster_id, collected_at)` | 裸指标快照（定时车道主要落点） |

三条设计要点：

1. **`k8s_check` 没有 `verdict` / `severity` 列**——结论现算纪律（§4.2）；
2. `k8s_check.run_id` **刻意不加外键**：清理轮次不会带走巡检结论，按 `run_id` 查是报告重建
   的唯一入口（`list_check_rows_for_run()`）；集群在该轮之后被删时，名称 LEFT JOIN 现取不到
   则回落 `cluster_id` + 默认口径（名字没了但结论还得展示）；
3. `k8s_expect_empty` / `k8s_entry_service` 用 `(scope, cluster_id)` 复合外键，删集群级联清白名单。

---

## 6. 服务端集成

### 6.1 执行器（`executor.py`，轮次车道）

```python
k8s_outcomes = k8s_collect.dispatch(internal_scope(), conn, slug, run_id=run_id)
k8s_results = [(o.cluster_name, o.check, o.raw) for o in k8s_outcomes if o.raw is not None]
k8s_fails = sum(1 for o in k8s_outcomes
                if o.check is not None and o.check.verdict == "fail")
verdict = "ok" if result.fail_count + flink_fails + rocketmq_fails + k8s_fails == 0 else "fail"
```

K8s `fail` 计入整轮结论；`k8s_note` 承载「本轮未完成采集的集群」提示（单集群失败不影响其它
巡检项）。随后 `alert_engine.process_alerts_for_run(..., k8s_results=...)`、
`timeseries.collect_and_store_timeseries(..., k8s_results=...)`、`_write_report(..., k8s_results=..., k8s_note=...)`。
`_k8s_report_payload()` 装配本轮载荷，`_k8s_report_payload_from_run()` 从 `k8s_check` 行重建
历史报告（`read_run_report` 用，见 §6.5）。

### 6.2 调度器（`scheduler.py`，定时车道）

```python
k8s_collect.dispatch(scope, conn, project_id,
                     run_id=None,            # 不判级
                     master_key=master_key,
                     now=now,
                     blocking=False)         # 非阻塞：抢不到锁就跳过
```

K8s 定时车道在 `COLLECTION_LOCK` **之外**、走独立 `K8S_COLLECT_LOCK`；只写裸指标，
不写 check 表、不发通知。

### 6.3 主动告警（`alert_engine.py` + `dao/alert_rules.py`）

两条通道，**指标命名空间不同，不得互换**：

- **(a) 纯阈值指标**（键形如 `k8s_*`，项目级可覆盖）：节点内存 / CPU 超配率、容器组数量占比
  走 `_k8s_threshold_values()` —— 从 `numeric_metrics(raw)` 的**逐节点键取最大值**，缺键不造 0。
  单档指标（`k8s_workspace_limits_pct`）不靠 `get_threshold` 的 80.0 兜底；
- **(b) verdict 直发**（键是检查项 key，标签取 `ITEM_LABELS`）：`K8sCheck.alert_keys` /
  `warning_keys` 中不可达 / 凭据失效以外的命中，载荷值恒为事件语义占位 `1.0`
  （`K8sRaw` 没有 numeric 字典，检查项键与 `k8s:…` 键不是同一命名空间，无可取真实值），
  这里只做「落记录 + 抑制窗口 + 发邮件」，判级已由判定层完成。

`check_k8s_alerts()` 只由巡检轮次传入 `k8s_results`；`process_alerts_for_run()` 的
`checked` 计数把它计入（主机 + DB + Flink + RocketMQ + K8s）。

### 6.4 趋势（`timeseries.py`）

`K8S_TIMESERIES_METRICS` 是 4 个**集群级固定键**（`scope='k8s_cluster'`）：

| 键 | 中文标签（`K8S_METRIC_LABELS`，趋势页唯一标签来源） |
| --- | --- |
| `k8s:nodes:total` | 节点总数 |
| `k8s:nodes:not_ready` | 未就绪节点数 |
| `k8s:pods:total` | 容器组总数 |
| `k8s:pods:unscheduled_pending` | 未调度 Pending 容器组数 |

逐节点键（`k8s:<节点名>:limits_mem_pct` 等）含节点名、无法进固定白名单，节点级曲线在
集群粒度趋势页也没有读者——留在 `k8s_metrics` 快照与报告卡片里。

### 6.5 报告（`iims/core/report.py`）

`k8s_report: dict | None` 是 keyword-only 可选分区；`_k8s_section()` 用 `<details>` 包裹
（有 fail 时自动展开），`_k8s_card()` 渲染单集群卡片：卡头（名称 / K8s 集群 / 耗时 / 检查项数 /
三色结论徽章）+ 指标网格 + 分级说明（异常 / 需关注 / 预警）+ **K19b 待人工确认独立区块**
+ 处置建议。与 RocketMQ 分区的唯一差异就是这个独立区块——首期唯一无法机器闭环的环节，
不许塞进处置建议小字。无集群但有问题提示时，分区标题为「K8s 集群巡检详情（本轮未采集到集群）」。

### 6.6 分级保留（`retention.py`）

`k8s_check` / `k8s_metrics` 均登记 **90 天**，按 `collected_at < ?` 分批 `LIMIT` 删除。
`k8s_expect_empty` / `k8s_entry_service` / `k8s_cluster_credential` 是配置型表、**不登记**清理
（与 `host_assets` 同理）。`flink_check` / `rocketmq_check` / `k8s_check` 虽带 `run_id`
但没有外键，清理轮次不带走它们。

---

## 7. Web 配置与凭据安全

### 7.1 路由（`web/routes_k8s.py`）

权限：读 `VIEW_REPORTS`，一切写 `EDIT_PROJECT`；所有写路由 `check_csrf`。

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/projects/{project_id}/k8s` | 集群列表（含「已设置 / 未设置」凭据二态） |
| GET | `/projects/{project_id}/k8s/new` | 新增表单 |
| GET | `/projects/{project_id}/k8s/{cluster_id}/edit` | 编辑表单 |
| POST | `/projects/{project_id}/k8s/clusters/new` | 创建 |
| POST | `/projects/{project_id}/k8s/clusters/{cluster_id}/update` | 更新 |
| POST | `/projects/{project_id}/k8s/clusters/{cluster_id}/delete` | 删除 |
| POST | `/projects/{project_id}/k8s/clusters/{cluster_id}/toggle` | 启停 |
| POST | `/projects/{project_id}/k8s/clusters/{cluster_id}/credential` | 保存 / 清除只读 SA token |
| GET | `/projects/{project_id}/k8s/api/clusters` | JSON API |

模板：`project_k8s.html`、`project_k8s_form.html`；入口在 `_project_nav_macro.html` 的
`('k8s', 'K8s 集群')`。表单含 T2 三元组、范围、三类白名单文本域、fail 口径复选框
（`_fail_keys_options()` 由 `sorted(K8S_FAIL_KEYS)` + `ITEM_LABELS` 生成）与凭据卡片。
字段校验口径与附录 A 的 RBAC 前置条件见 `原 docs/user-guide/k8s-add-cluster-guide.md（已移除）`。

### 7.2 凭据链路

```
页面保存 token (Form)
  → routes_k8s.k8s_save_credential：check_csrf + EDIT_PROJECT
  → dao.upsert_credential：三态 token（None=保留现有密文 / ""=显式清空 / 其它=加密落库）
      secretstore.encrypt_secret(..., record_id=cluster_id, project_id=...)
      AAD 绑 cluster_id 本身；要写非空密文而密钥不可读 → SecretKeyUnavailableError
      （绝不退化成写空串）；load_master_key 是文件 I/O，刻意留在事务之外
  → k8s_cluster_credential.token_enc（密文）
  → 采集时 k8s_collect._cluster_provider：
      ① 主通道 decrypt_or_reason(enc, master_key, record_id=cluster_id, …)
      ② 兜底 token_file_path → load_token_file()（组/其他可读即拒绝，要求 chmod 600）
      ③ 两级都没有 → K8sCredentialUnavailable（中文原因），**绝不退化成匿名继续**
  → K8sTokenProvider.authorization_header()；__repr__ 为 "<redacted>"
```

`ConsoleLoginProvider` 首期显式抛「console 登录通道未启用：请改用静态 token」，不留半实现。
`audit_log` 记 `action="save_k8s_credential"`、`detail={"token_changed": bool}`，**不记 token 内容**。

### 7.3 安全边界（红线清单）

| 约束 | 落点 |
| --- | --- |
| token 不进 URL / argv / 日志 / 报告 / 页面 | `_normalize_base` 拒绝 userinfo；日志只打集群名；`__repr__` 脱敏 |
| 页面只显示「已设置 / 未设置」 | `_credential_label()` |
| 密文 AAD 绑 `cluster_id`，跨集群 / 跨项目不可换用 | `secretstore` + `record_id` |
| token 文件权限 600 | `load_token_file()` 检查 `mode & 0o077` |
| 巡检全程 GET-only | §3.1 |
| 解析即脱敏 | §3.5 |
| 所有写操作 CSRF + 权限 | `routes_k8s.py` |

---

## 8. 测试策略（全部离线、零 I/O）

AGENTS.md §2 第 2 条：测试绝不连真实集群。手段是 fake client、fake snapshot、
`tests/support/k8s_fake_apiserver.py` 与 `tests/fixtures/` 冻结 JSON；
连真实时钟都用 `clock=`/`now=` 注入。

| 用例 | 钉住什么 |
| --- | --- |
| `test_k8s_client_readonly.py` | GET-only 三层守卫（注册表 / 类形态 / 源码文本扫写动词与写类端点）+ 路径唯一宿主扫描 |
| `test_k8s_client_offline.py` | base 归一化、异常三分法、重试与超时 |
| `test_k8s_snapshot_offline.py` | A15 三态、gaps 语义、分页不齐、连续 401/403 上限 |
| `test_k8s_prom_offline.py` | 3 条 PromQL、目标白名单在网络调用前生效、同一 `time=`、取不到不填 0 |
| `test_k8s_verdict_contract.py` | 契约骨架：`endpoints null/[]` 归一、条件位三态、`_serving_backends` 三族、全分片聚合、`derive_status`、effective requests 公式 |
| `test_k8s_verdict_rules.py` | 规则体判据（含 K17 两态、跨轮链、抑制规则） |
| `test_k8s_threshold_single_source.py` | AST 扫「默认阈值表形态字面量」全仓唯一来源 + 基线白名单必须保持为空 |
| `test_k8s_lane_split.py` | 定时 / 轮次车道严格分离、采集前失败只落 `lane_*`、锁不共用 |
| `test_k8s_collect_offline.py` | 探测序列、异常映射、凭据装配、prior 链 |
| `test_k8s_fixture_inventory.py` | 冻结件存在 + git tracked、脱敏守卫覆盖面、弃用件零引用、端到端脱敏 rc |
| `test_server_web_k8s.py` | 页面端到端：三栏白名单非空可创建、单段标识中文格式错误不 500、未知 fail key 中文错误 |

**守卫设计原则**：测试与运行时**共用同一份事实**（如 `_TRANSPORT`），
不给测试另建一份账；源码文本扫描把「文档承诺」升级为「改了就红」的机器约束。

---

## 9. 已知边界、风险与文档同步

### 9.1 文档滞后（本次发现的待补项，性质明确）

| 位置 | 现状 | 建议 |
| --- | --- | --- |
| `docs/dev/architecture.md` 模块清单 | 未列 `routes_k8s.py` / `dao/k8s_clusters.py` / K8s collector 模块 | 同步模块清单与路由注册顺序 |
| `AGENTS.md` §3 能力索引表 | 有 Flink / RocketMQ 行，无 K8s 行 | 增补一条，指向本文 |
| `AGENTS.md` §4.5 保留清理列表 | 未写 `k8s_check` / `k8s_metrics`，但 `retention.py` 已按 90 天登记 | 补齐，避免下一个代理按过时约定行事 |
| `AGENTS.md` 索引 | 无 K8s 设计文档条目 | 加链接 |

上述均为**文档同步**，不涉及代码改动；按 AGENTS.md §8.2「实现与文档必须同步」处理。

> **2026-11-13 收尾结果**：本表四项已全部完成。`architecture.md` 的 K8s / CMDB 模块清单、
> `dao/` 清单、app.py 注册顺序说明与 `alert_engine` / `timeseries` / `retention` 三行已同步；
> `AGENTS.md` 顶部子文档表已补本文链接；§3 / §4.5 的 K8s 条目此前已由 `268c61a6` 补齐并复核。
> S2 装配出口断言见 §10 与 `tests/test_report_k8s.py`。本表保留为**当时发现的滞后记录**，
> 不再代表当前待办。

### 9.2 运行期风险

| 风险 | 现状 / 缓解 |
| --- | --- |
| `http://` console 通道 token 明文可截 | 允许但已在本文与用户指南标注；`https://` 强制 CA 校验，无关闭开关 |
| RBAC 未放行 `endpointslices` | A15 探测 → `gaps` → K17/K18 不输出结论；用户指南附录 A 给 `view` ClusterRoleBinding + `kubectl auth can-i` 验证步骤 |
| `k8s_pending_seconds` 300 s 无现网校准 | 报告与指标标签强制带「工程默认值无现网校准」；与 ImagePullBackOff 分开判 |
| 结论现算会「重述历史」 | `fail_keys_fingerprint` 变更标注（§4.4）——**必须保留**，不是可选项 |
| 口径单一来源被复刻 | `test_k8s_threshold_single_source.py` 的 AST 守卫；基线白名单必须保持为空 |
| K19b 集群外上游指向无法机器闭环 | 报告 / Web 独立区块 + 固定待人工确认文案 |
| fixture 清单漂移 | 两字段流程契约：`verified_against` 每轮必须前进；K23 粗体 `**P0**` 抽取陷阱写在 `extraction` |
| 快照耗时 | `deadline_seconds` 默认 60 s 可配；单请求 10 s；不按 ns 扇出 |

### 9.3 刻意不做（避免后续误当缺口）

- `storageclasses` 只登记路径 + 能力探测、不取数——**没有消费者的取数就是无主数据**；
- `policy/v1beta1` 实测 404、`autoscaling/v2beta2` 虽通但禁用，不写兼容分支；
- L4 治理三项不出判级键；`ITEM_LABELS` 不含它们是正确形态；
- 节点级逐对象曲线不进趋势白名单；
- `console` 登录通道首期不启用，只留显式拒绝的占位实现。

---

## 10. 实施状态与后续动作

| 项 | 状态 | 说明 |
| --- | --- | --- |
| 0024 六表迁移、DAO、scope 隔离 | 已实现 | `migrations.py` / `dao/k8s_clusters.py` |
| GET-only 客户端、异常三分法、能力探测、T1/T2 | 已实现 | `collector/k8s_*.py` |
| 纯解析 + 纯判定 + 26 项 P0 规则体 | 已实现 | `k8s_models.py` / `k8s_verdict.py` |
| 两车道、整轮结论、告警、时序、报告、保留 | 已实现 | §6 |
| Web 配置页、凭据密文、白名单、启停、JSON API | 已实现 | §7 |
| 全离线测试与冻结 fixture | 已实现 | §8 |
| 用户侧新增集群指南 | 已实现 | `原 docs/user-guide/k8s-add-cluster-guide.md（已移除）`（含 v1.25.16 RBAC 附录） |
| **本文（设计回写）** | **本次交付** | 把上述实现规格化 |
| `architecture.md` / `AGENTS.md` 索引与保留列表同步 | **已完成（2026-11-13）** | §9.1 四项全部落地：`architecture.md` 补 `routes_k8s` / `routes_cmdb`、`dao/k8s_clusters`、8 个 K8s 顶层模块、路由注册顺序第 4 条；`AGENTS.md` §3 能力索引 / §4 阈值挂号 / §4.5 保留清单由前序提交补齐 |
| K7 / K25 / K27 / K28 的 S2 装配出口验收断言 | **已入测试套件 + K7 已实装（2026-11-13）** | 断言：`tests/test_report_k8s.py`（14 用例）：报告出口 + 轮次报告重建（Web 预览取数）出口，K25/K27/K28 用**绿灯基线差分**钉住「汇总提示可见、红绿灯不变」，K7 钉装配通路并同步守卫 `K_ITEM_PHASE["K7"] is PHASE_S2`。K7 **实装**：`k8s_collect._with_version_row` 把版本探针载荷注进 `check.metrics["组件版本"]`（此前 `probe_version` 取后即弃；落库走 `metrics_json` 两路不分叉），采集半边由 `tests/test_k8s_collect_offline.py` 钉住——「真采集注入行」（collect 层）与「装配通路」（test_report_k8s）构成完整链路 |
| `AGENTS.md` 顶部子文档表增补本文链接 | **已完成（2026-11-13）** | 同时补入 CMDB / 证书告警设计稿、v1.2 路线图与增量真机验收清单 |

> 版本号只从 `iims/__init__.py` 的 `__version__` 派生（AGENTS.md §2 第 7 条），
> 本文不写死任何版本号。

---

## 附录 A：P0 K 码分层与对应命中键（速查）

| 层 | K 码 | 主要命中键（见 `ITEM_LABELS`） | 批次 |
| --- | --- | --- | --- |
| L0 集群面 | K1 | `cluster_unreachable` / `credential_invalid` | S1b |
| | K2 | `node_not_ready` / `node_not_ready_risk` / `node_unschedulable` | S1b |
| | K3 | `controlplane_scale` / `nodes_list_empty` | S1b |
| | K4 | `limits_overcommit` | S1b |
| | K5 | `pod_count_capacity` | S1b |
| | K6 | `workspace_overcommit` | S1b |
| | K7 | 版本错配（验收在报告装配） | **S2** |
| L1 工作负载面 | K8 | `workload_ready_zero` / `workload_scaled_to_zero` / `workload_ready_partial` | S1b |
| | K9 | `daemonset_gap_ge2` / `daemonset_gap` | S1b |
| | K10 | `pod_abnormal_wait` | S1b |
| | K11 | `container_restarts` | S1b |
| | K12 | `replica_concentration` | S1b |
| | K13 | `pending_overdue` | S1b |
| | K14 | `probe_missing` | S1b |
| L2 入口面 | K17 | `entry_service_no_backend` / `entry_service_draining` / `entry_service_unevaluated` | S1b |
| | K18 | `service_no_backend` / `service_no_backend_selector` | S1b |
| | K19 / K19b / K19c | `nodeport_confusable` / 待人工确认区块 / IngressClass 现况行 | S1b |
| L3 事件与存储 | K20 | `warning_events` | S1b |
| | K21 | `pvc_lost` / `pvc_pending` | S1b |
| | K22 | PV 残留（`pv_residual`） | S1b |
| | K23 | `pvc_usage` | S1b |
| L4 治理汇总 | K25 / K27 / K28 | **只统计、只出汇总提示、不出判级键** | **S2** |

另有 P0 清单外但登记了中文标签的规则键：`incomplete`（巡检完整性）、
`rollout_stalled`（K15 滚动更新卡住）等；完整标签以 `k8s_verdict.ITEM_LABELS` 为准，
项数口径以冻结快照为准，代码与测试不写死数字。

## 附录 B：关键常量与文件速查

| 常量 / 函数 | 所在文件 | 值 / 作用 |
| --- | --- | --- |
| `ALLOWED_METHODS` / `_TRANSPORT` | `collector/k8s_client.py` | 只 `GET`，运行时与测试共用 |
| `DEFAULT_TIMEOUT_SECONDS` / `LIST_PAGE_LIMIT` | 同上 | 10.0 s / 500 |
| `CAPABILITY_PROBES` | `collector/k8s_snapshot.py` | 8 组，三态结论 |
| `CORE_LIST_RESOURCES` / `GROUPED_LIST_PATHS` / `LIGHT_GROUPS` | 同上 | URL 常量唯一宿主 |
| `VERSION_PROBE_PATHS` / `LIVENESS_PROBE_PATH` | 同上 | `/kapis/version`、`/version`；`/api/v1/nodes` |
| `PROMQL_*` / `PROM_PROXY_PATH` | `collector/k8s_prom.py` | 3 条固定查询 + 唯一代理路径 |
| `EFFECTIVE_RESOURCE_SPEC_VERSION` | `k8s_models.py` | `k8s-effective-v1` |
| `DEFAULT_K8S_THRESHOLDS` | `k8s_verdict.py` | 展示定级唯一来源（7 个键） |
| `K8S_FAIL_KEYS` / `ITEM_LABELS` / `K_ITEM_PHASE` | 同上 | fail 口径 / 中文标签 / 批次归属 |
| `derive_status()` / `fail_keys_fingerprint()` / `verdict()` / `numeric_metrics()` | 同上 | 结论现算 / 口径护栏 / 判定 / 裸指标 |
| `K8S_COLLECT_LOCK` | `k8s_collect.py` | 独立锁，不与其它巡检共用 |
| `K8S_TIMESERIES_METRICS` / `K8S_METRIC_LABELS` | `timeseries.py` | 4 个集群级趋势键 + 中文标签 |
| `k8s-inspection-p0-items.json` | `tests/fixtures/` | P0 项唯一冻结需求快照 |

---

**修订记录**

- 2026-11-13（v1.1）：S2 装配出口收尾——K7 版本探针载荷**实装**进报告行
  （`k8s_collect._with_version_row`，此前 `probe_version` 取后即弃；采集半边
  `tests/test_k8s_collect_offline.py`），出口断言由 `tests/test_report_k8s.py`
  承载。§10 表格同步。
- 2026-11-12（v1.0）：基于当前代码实现做设计回写。范围含架构、采集（T1/T2 + A15）、
  判定（阈值 / fail 口径 / 现算 / K17 两态）、数据模型、服务端集成、Web 与凭据安全、
  报告 / 告警 / 时序 / 保留、测试策略、已知边界与文档同步待办。
  明确标注「已实现 vs S2 归属 vs 文档待办」三种状态，避免把批次归属误读成功能缺口。
  回写后跑 `pytest tests/test_k8s_*.py tests/test_server_web_k8s.py`，**148 passed**，
  确认本文引用的契约与当前代码一致（仅新增文档，未改动任何源码）。
- 2026-11-13（v1.1，收尾）：§9.1 文档同步四项与 §10 的 S2 装配出口断言全部落地
  （`architecture.md` / `AGENTS.md` 索引、新增 `tests/test_report_k8s.py` 14 用例）。
  K7 规则体仍属 S2 批次——新增用例只钉装配通路与批次登记守卫，**不宣称规则体已实现**。
  K3 `nodes_list_empty` 的 critical 未评估标注是判定层既有行为，测试用一台正常节点构造
  绿灯基线，避免把 K3 的灯误算到 L4 头上。
