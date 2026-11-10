# K8s 集群巡检 —— KubeSphere v3.4.1 现场约束下的方案

- 日期：2026-11-10
- 主题：在现有 IIMS 巡检体系里新增「K8s 集群」检查项时，如何对待现场 KubeSphere v3.4.1
- 状态：**一期接入方案已定 = A（集群外 + 长期只读 SA token），2026-11-10 用户拍板**；
  **已按该方案落地实现（2026-11-10，见 §9 实施记录）**。
  仍待平台方确认 §6 的现场条件（不阻塞已落地的配置页与报告卡片）
- 2026-11-10 补充：新增 §2.1「集群节点外部访问可行性」，论证只读 SA + ClusterRole
  在集群外可用，给出版本分界、凭据选型、可直接审批的 RBAC YAML 与连通性自检；
  新增 §2.2「部署位置权衡」，评估把 IIMS 放进集群的收益与代价，结论维持集群外部署；
  用户拍板 **A** 后新增 §5.1「Web 配置页字段规格」（表单字段、测试连接、凭据边界、
  告警只登记一条 `k8s_cluster_fail`）
- 2026-11-10 实施：按 §4 清单逐项落地（migration 0023 / 采集 / 判定 / 编排 / DAO /
  executor 接线 / 报告分区 / 告警 / 配置页），实现与本文的差异只记 §9，不改前文的决策
- 现场事实（用户 2026-11-10 确认）：**KubeSphere v3.4.1，不支持内置 KubeEye**
- 适用范围：服务端（`iims_server/`）主线，桌面端 v1.0 起冻结不纳入

---

## 0. 结论先行

上一版方案的主路径是「IIMS 汇聚 KubeEye 巡检结果」。现场版本确认为 v3.4.1 后，该前提不成立，
结论相应调整为：

1. **KubeSphere v3.4.1 没有内置 KubeEye**——KubeEye 作为 KubeSphere 扩展是 **v4.2.1 起**才提供的
   （官方文档「KubeEye 巡检」，更新时间 2026-10-29）。
2. **更重要的不是"没有 KubeEye"，而是这个版本已 EOL**：按官方产品生命周期表，
   v3.4（含开源版）**EoL = 2025-12-25**，当前（2026-11）已停止官方安全更新与缺陷修复近一年。
   在一个 EOL 且架构与 v4 断层的组件上新建集成，会把 IIMS 的可用性与一个没人维护的 API 绑在一起。
3. **因此一期绕开 KubeSphere 作为数据源**：IIMS 直连 `kube-apiserver` 做**只读**巡检；
   KubeSphere 降级为「值班人工复核时的可视化入口」，只作为报告里的跳转链接，不承担数据链路。
4. **KubeEye 不进一期**。开源版可独立 Helm 安装（`kubeeye` v1.0.0 离线包含 chart / demo rules / 镜像，
   其 README 未要求 KubeSphere 前置），这条留作二期可选增强，且必须由平台方决定是否允许在集群里装东西。

> 一句话：**不要再"借助 KubeSphere"，改为"巡检 K8s、顺带在报告里给个 KubeSphere 入口"。**
> 这也落实了上一版就提出的判断——KubeSphere 是控制台/权限层，不是数据源本身。

---

## 1. 三条路径重估

| 路径 | v3.4.1 下是否可行 | 评价 |
| --- | --- | --- |
| **A. 汇聚内置 KubeEye 结果** | ✗ 不可行 | 扩展是 v4.2.1 起；v3.4.1 无 `kubeeye-apiserver` / `InspectResult` CRD |
| **A′. 独立 Helm 装 KubeEye，再汇聚** | △ 技术上可行，治理上要审批 | 离线包适合内网；但要在生产集群部署 CRD + controller + Job，**对 EOL 老平台有侵入**；且一套规则引擎带来第二处阈值来源，与仓库「阈值唯一来源」约定冲突。二期再说 |
| **B. 走 ks-apiserver `/kapis`** | △ 能用但不推荐 | v3.4.1 确实有 ks-apiserver、多集群代理与 Bearer token 认证；但 `/kapis` 是内部 API、未承诺稳定，v3→v4（LuBan 微内核 + 扩展化）架构断层，加上 EOL，属于「一次性适配、无人维护」 |
| **C. 直连 kube-apiserver 只读巡检**（**一期采用**） | ✓ 可行 | K8s OpenAPI 是稳定契约；只需一个只读 ServiceAccount，**集群里不用装任何东西**；对 EOL 平台零侵入 |

**B 相对 C 的唯一优势**是：多集群时一份 KubeSphere 凭据可通过 `/clusters/{member}/...` 代理多套集群。
采用 C 的代价是每套集群一份 kubeconfig / token——如实记入 §6 待拍板项，不隐藏。

---

## 2. 为什么 C 与本系统契合

- IIMS 的定位本就是「连 VPN 后一键只读巡检」，HTTP / 数据库 / 主机（SSH/agent）都不改被检对象，
  K8s 保持一致：**只 `get` / `list`，绝不 `create` / `patch` / `delete`**。
- 一期指标全部可由 kube-apiserver 只读端点取得，**不需要 Prometheus、不需要节点 agent、
  不需要 metrics-server**（老集群常缺这些，缺了也不影响一期结论）。
- 凭据形态与现有体系同构：`secretstore` 已有 AES-256-GCM + AAD 绑行的成熟入口，
  kubeconfig / token 直接复用，无需新增加密方案。
- 参照实现是 Flink 那次「新增一类资源」，不是主机 SSH 采集——K8s 是**结论型 findings**，
  不是 16 项固定 OS 指标，别照搬 `COLLECTION_COMMANDS` 那套清单驱动模型。

---

## 2.1 集群节点外部访问可行性：只读 ServiceAccount + ClusterRole

> 2026-11-10 补充：回答「IIMS 部署在集群节点外部，能否靠集群内的只读 SA 访问资源」。

**结论：可以，这是 K8s 的标准认证方式，与客户端是否在集群内无关。**

- kube-apiserver 只用 `Authorization: Bearer <token>` 校验 JWT 并做 RBAC 鉴权，
  **不按来源 IP 判身份**；集群外客户端拿到 `server` 地址 + CA + token，
  就等价于 kubectl 用 kubeconfig 访问，不需要 Pod、不需要 agent、不需要在节点上装东西。
- ServiceAccount 是 namespace 级对象，但通过 **ClusterRoleBinding** 绑定 ClusterRole 后，
  一个 SA 即可跨 namespace 读集群级资源（nodes 等）与各 namespace 下的工作负载。

### 三个缺一不可的前置条件

1. **网络**：VPN 后能到 **kube-apiserver**（默认 TCP 6443，也可能在 LB 后是 443 或自定义端口），
   防火墙 / 安全组 / 云 ACL 放行。注意这不是 KubeSphere 控制台的 30880，也不是 ks-apiserver。
2. **TLS**：apiserver 服务端证书的 SAN 必须覆盖你实际访问的地址（IP 或域名）；
   自签集群要把集群 CA 证书一起带出来配到客户端。
   **不要用 `curl --insecure` 或关掉证书校验**——官方文档明确标注这是 MITM 风险。
3. **RBAC**：SA + ClusterRole + ClusterRoleBinding，YAML 见下。

### ⚠️ 别拿错凭据：KubeSphere「服务账户」≠ Kubernetes ServiceAccount

KubeSphere 控制台里的「服务账户」是给应用访问 **ks-apiserver**（KubeSphere 自己的 API）用的令牌，
**不能用来直连 kube-apiserver**；v3.4.1 的 KubeSphere RBAC 也管不到 K8s 原生 SA。
本节说的是 **K8s 原生 ServiceAccount，用 `kubectl` 创建**，走 kube-apiserver 自身的 RBAC。

好处是完全绕开 EOL 的 KubeSphere 权限体系；代价是
**KubeSphere 控制台里看不到这个 SA 的权限视图**，必须向平台方报备并留档，
否则安全审计时容易被当成「来路不明的 token」。

### ★ K8s 版本分界决定凭据形态（现场 v3.4.1 常见 1.20–1.26，正好跨线）

| K8s 版本 | 行为 | IIMS 该怎么做 |
| --- | --- | --- |
| < 1.24 | 建 SA 自动生成长期 token Secret | 直接取 `.data.token` |
| ≥ 1.24 | 不再自动生成（`LegacyServiceAccountTokenNoAutoGeneration` 在 1.24–1.26 默认启用，1.27 起 GA、门控移除） | 手动建 `kubernetes.io/service-account-token` Secret 由控制面回填 token，或改用 TokenRequest 短时效令牌 |
| ≥ 1.29 | 自动生成的 legacy token 长期未使用会被标记失效并清理 | 更不该依赖任何自动生成的 token |

### 凭据形态选型（一期建议）

官方对**集群外应用**使用长期 SA token 有明确保留意见：静态 Bearer token 一旦泄漏即可冒用，
建议改用客户端证书、认证 webhook 或 TokenRequest 短时效令牌。但结合 IIMS 的实际约束
（VPN 内网 / 每天定时无人值守 / 只读）：

- **TokenRequest 短时效**：需要另一个长期凭据去定期换发，形成鸡生蛋，不适合无人值守定时任务；
- **客户端证书**（官方推荐的替代）：需 CSR 由集群 CA 签发 + 证书有效期与吊销管理，一期成本偏高；
- **一期建议手动创建长期 token Secret**，用下列缓解把风险压住：每集群一个独立 SA（便于单独吊销）、
  权限严格 `get/list`、token 只存 `secretstore`（AES-256-GCM、AAD 绑行）、
  绝不进日志 / argv / 报告、约定轮换周期（建议 90 天）且轮换做成「重配凭据」而非改代码。

若安全团队不接受长期 token，就退到客户端证书方案，届时另补一节设计。

### 可直接拿去审批的 RBAC（只读）

```yaml
apiVersion: v1
kind: ServiceAccount
metadata:
  name: iims-inspect
  namespace: kube-system          # 放哪个 namespace 都行，ClusterRoleBinding 不受其限制
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: iims-inspect-readonly
rules:
  - apiGroups: [""]
    resources: ["nodes", "namespaces", "pods", "services", "endpoints",
                "events", "persistentvolumeclaims", "resourcequotas"]
    verbs: ["get", "list"]
  - apiGroups: ["apps"]
    resources: ["deployments", "statefulsets", "daemonsets"]
    verbs: ["get", "list"]
  # /version、/api、/apis 通常由默认 system:discovery（绑定 system:authenticated）覆盖，
  # /healthz 通常无需认证。若现场收紧过，再单独补 nonResourceURLs: ["/version", "/healthz"]。
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: iims-inspect-readonly
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: iims-inspect-readonly
subjects:
  - kind: ServiceAccount
    name: iims-inspect
    namespace: kube-system
---
# 仅 K8s >= 1.24（或需显式长期 token）时使用；< 1.24 会自动生成，无需手工建
apiVersion: v1
kind: Secret
metadata:
  name: iims-inspect-token
  namespace: kube-system
  annotations:
    kubernetes.io/service-account.name: iims-inspect
type: kubernetes.io/service-account-token
```

明确不给：`secrets` / `configmaps` / `pods/log` / `pods/exec` / 任何写动词。

### 连通性自检（平台方执行，全部只读）

```bash
TOKEN=$(kubectl -n kube-system get secret iims-inspect-token -o jsonpath='{.data.token}' | base64 -d)
kubectl -n kube-system get secret iims-inspect-token -o jsonpath='{.data.ca\.crt}' | base64 -d > ca.crt

curl --cacert ca.crt -H "Authorization: Bearer $TOKEN" https://<apiserver>:6443/version
curl --cacert ca.crt -H "Authorization: Bearer $TOKEN" https://<apiserver>:6443/api/v1/nodes

# 反向验证：应返回 403 —— 这是权限最小化的验收判据，别省
curl --cacert ca.crt -H "Authorization: Bearer $TOKEN" \
  https://<apiserver>:6443/api/v1/namespaces/kube-system/secrets
```

---

## 2.2 部署位置权衡：把 IIMS 放进集群会不会更简单

> 2026-11-10 补充：评估「把 IIMS 部署到集群内部，凭据获取是否更省事」。

**结论：凭据这一段确实显著变简单，但这是拿一个局部问题换一个全局问题。
在 IIMS 现有形态下不划算，一期维持集群外。**

### 确实简化的部分（官方推荐的 in-cluster 路径）

- Pod 由 ServiceAccount 准入控制器自动挂一个投射卷，含 `token` / `ca.crt` / `namespace`；
  kubelet 通过 TokenRequest API 取**有时效**令牌（默认 `expirationSeconds: 3607` ≈ 1 小时），
  并在 TTL 达 80% 或超过 24 小时时主动轮换。
- **不用手工建 Secret、不用 90 天轮换、不存长期 Bearer token** —— 正好绕开 §2.1 里
  官方对「集群外应用使用长期 SA token」的安全保留意见。
- 网络与 TLS 一并省掉：直接访问 `https://kubernetes.default.svc`，CA 就在 Pod 里，
  不用管 VPN 端口、LB、apiserver 证书 SAN。
- **RBAC 三件套不变**：默认 SA 权限很小，仍要显式 `ClusterRoleBinding` 到 §2.1 那份只读角色。

★ **但也不是零成本**：token 会轮换，**应用必须自己重载**。若采集器在启动时
`load_incluster_config()` 读一次，约 1 小时后就会开始 401。要么每轮巡检重读 token 文件，
要么用客户端的 refresh 回调（官方建议按约 5 分钟周期重读即可）。
这条要写进采集器实现与用例，不是「配一下就完事」。

### 代价（按 IIMS 现状逐条）

1. **巡检对象大头在集群外**。按 `docs/designs/2026-11-08-flink-cdc-monitoring-design.md` §5.0，
   现场是全环境 29 台主机 + HTTPS 应用 + MySQL / Redis / Doris + Flink Standalone，
   K8s 只是周边 14 台里的一项。挪进集群后，去巡检这些集群外目标反而要打通
   egress（NetworkPolicy / VPN 客户端 / 路由 / 防火墙）——**复杂度只是转移，没有消失**。
2. **部署形态是架构级改动**。服务端是单 worker + 进程内调度（禁多 worker，否则定时任务重复触发）、
   SQLite + 本地报告目录（`DATA_DIR` / `REPORTS_DIR`）、自包含 HTML 日报落盘与本地路径预览、
   邮件/飞书凭据。进 K8s 要处理 PVC、单副本约束、Pod 重建后的历史报告、Ingress、密钥管理。
   不是搬一个二进制。
3. **自监控盲区（最该拒绝的理由）**。IIMS 的核心价值就是「被检对象挂了要出日报和告警」。
   若它跑在被巡检集群里，集群控制面或节点故障时 IIMS 一起挂，
   **最需要告警的时刻恰恰没有观测能力**。
4. **凭据来源分叉**。IIMS 有服务端与 CLI 两种可运行形态（桌面端已冻结）。
   in-cluster 凭据只对「服务端且恰好部署在该集群」成立，CLI（cron / 服务器直跑）
   仍要外部凭据。同一套 K8s 采集维护两条凭据路径，与仓库「以精简并删除历史冗余实现为荣」
   相悖；Web 配置页还得多做「集群内 / 集群外」双模式。
5. **平台依赖**。把核心系统放到已 EOL 的 v3.4.1 集群上，将来升级或迁移时 IIMS 要跟着动。

### 选项对比

| 选项 | 凭据复杂度 | 架构改动 | 自监控盲区 | 结论 |
| --- | --- | --- | --- | --- |
| **✅ A 集群外 + 长期 token**（§2.1 一期建议） | 中（需轮换） | 无 | 无 | **已选定，一期采用** |
| A′ 集群外 + 客户端证书 | 中高（CSR / 吊销） | 小 | 无 | 安全团队不接受长期 token 时退到这里 |
| B 集群内放轻量只读采集代理，IIMS 外部拉结果 | 低（Pod 自动轮换） | 中（新部署 + 新鉴权 + 出口可达） | 无 | 打破「集群零侵入」；代理要暴露到集群外，网络问题又回来 |
| C IIMS 整体进集群 | 最低 | 大 | **有** | 不建议，除非本来就要容器化 IIMS 且 K8s 是主要被检对象 |

> **2026-11-10 拍板：选 A。** 一期 IIMS 保持集群外部署，凭据用手工创建的长期只读 SA token，
> 集群零侵入；容器化不在本期范围（若另有容器化规划，另立议题）。

### 需要先分清的一件事

把 IIMS 放进集群，是**本来就在规划 IIMS 容器化**（那主因不是 K8s 巡检凭据，
应另立议题一起评估部署形态），还是**单纯为了省掉一个 token**？
若为后者，结论是不值得——省下的只是一次 Secret 创建和一套轮换流程，
换来的却是部署、网络、自监控与代码分叉四笔账。

### 若将来确实要容器化，先补这三件事

- 采集器抽象出「凭据来源」并显式支持两种模式，**集群内模式必须处理 token 轮换重载**；
- 单副本 + PVC + 报告目录持久化 + 报告预览路径先做设计，别等上线再补；
- 至少保留一条**集群外的独立巡检通道或心跳**，避免自监控盲区。

---

## 3. 一期指标清单（P0）

原则：**先做能稳定判定 ok/fail 的项，不做需要趋势/阈值调参的项**。每组给出判据与结论口径。

| 组 | 只读端点 | 判据 | 结论口径 |
| --- | --- | --- | --- |
| G1 集群可达 | `GET /version`、`/healthz`（或 `/readyz`） | 连接超时 / TLS 失败 / 非 2xx → `fail`；顺带记录 K8s 版本 | 集群级，连不上时整组不发请求 |
| G2 节点 | `list nodes` | `Ready != True` 的节点数；`MemoryPressure` / `DiskPressure` / `PIDPressure` 为真；`unschedulable` 节点；kubelet 版本不一致 | 任一成立 → `fail`，并列明节点名 |
| G3 工作负载 | `list deployments / statefulsets / daemonsets`（按 namespace） | `readyReplicas < replicas`；`list pods` 中 `Waiting.Reason` ∈ `CrashLoopBackOff` / `ImagePullBackOff` / `ErrImagePull` / `CreateContainerConfigError`；`lastState.terminated.reason = OOMKilled`；容器重启次数超基线 | 按工作负载聚合，不做逐 Pod 罗列 |
| G4 存储与服务 | `list pvc / services / endpoints` | PVC 长期 `Pending`；Service 无对应 Endpoint；Endpoint 无就绪地址 | 只报数量 + Top N，避免过度告警 |
| G5 事件与配额 | `list events`（`type=Warning`，限近 N 分钟）、`list resourcequotas` | Warning 事件条数；配额使用率逼近上限；无 `requests`/`limits` 的工作负载数量 | **仅展示，不参与 fail 判定**（噪声最大，先观察一轮） |

**定级映射（必须先拍板，否则日报与告警会打架）**

- KubeEye 的规则等级是 `danger / warning / ignore`，IIMS 单项 `verdict` 只有 `ok | fail`，
  `warn` 是 `core.report` 派生的「ok 之上的黄色标记」。
- **一期只出 `ok` / `fail` 两态**：G1–G4 命中即 `fail` 且必须自带处置建议；G5 一律只做黄色提示。
- 加权健康评分 `_HEALTH_WEIGHTS` 现为应用 5 / 数据库 10 / 主机 3，**只扣 fail**。
  新增板块要么明确给权重并同步改用例，要么一期不计入评分——建议**一期不计入**，先观察数据质量。

---

## 4. IIMS 集成改动清单

按现有代码事实列出，标 ★ 的是最容易漏的：

1. ★ **放宽两处 CHECK**：`item_result.kind` 现为 `('http','db','hosts')`、
   `inspection_run.kind` 现为 `('http','db')`（0011 重建时未放宽）；`executor.start_run`
   还有 kind 硬校验。三者要一起改，只改表会静默丢结果。
2. **新增独立资源表 `k8s_cluster`**（或 `k8s_cluster_target`），不要塞进
   `http_target` / `db_instance` / `host_assets`。遵守「表为唯一权威」，不落 JSON。
3. **新增 `k8s_collect.dispatch`**，对齐 `flink_collect.dispatch` / `host_collect.dispatch_collection`
   的分流位置；`executor._worker` 里加一路 payload 装配（参照 `_flink_report_payload`）。
4. **凭据走 `secretstore`**（AES-256-GCM，`v1.<nonce||ct+tag>`，AAD 绑行）。
   ★ 若要支持配置包导出/导入，必须同步 `bundle_export.py` / `bundle_import.py`，
   否则「可手工恢复」是假话；`host_assets` 键「存在性」承重语义不要套用到新资源上。
5. **报告改动**：`core.report.render_html` 加 `k8s_report` 形参（默认 `None`）、
   新增 `_k8s_section` 与 `_k8s_card`；`overview` 计数；Excel 周报 `weekly_report.py` 同步加行。
6. **告警改动**：`dao/alert_rules.py` 的 `METRIC_LABELS` / `METRIC_MAX_THRESHOLDS` / `DEFAULT_THRESHOLDS`
   登记新 metric，新增 `check_k8s_alerts`，复用现有抑制窗口 + 飞书/邮件，不另起通知链。
7. **测试**：注入假 `_client`，**绝不连真实集群、绝不放真实 kubeconfig**（`AGENTS.md §2` 第 2 条）；
   DAO `scope` 首位且无默认值；单 worker 不变；`INTERNAL` 只许 executor / scheduler 引用。
8. **驱动依赖**：若用 `kubernetes` Python SDK，按仓库约定**函数内延迟导入**、失败时转中文 `fail`，
   别在模块顶层 import（无该依赖的环境连 import 都会挂）。

---

## 5. 报告卡片信息架构

遵守 `docs/dev/report-layout.md` 的既有约定，不另创版式：

- **三栏概览卡片**：现状是「应用 / 数据库 / 主机」且**只出有数据的板块**。
  新增「K8s 集群」板块时，必须保证 **`k8s_report=None` 时输出与旧版逐字一致**——
  `tests/test_server_report_html.py::test_render_without_db_report_is_unchanged` 是事实快照守卫，
  别把它改坏了。
- **详情区**：复用 `_wrap_details`，有异常自动 `open`、全正常默认折叠，summary 带 🔴/🟡/✅ + 条数。
  板块 `<h2>` 已由 summary 取代，不要往详情区里补标题。
- **卡片按 metrics 自动铺排**，不硬编码指标清单（数据库卡片的既定做法）；
  K8s findings 是变长列表，沿用「前 5 项 + 等 N 项、全文进 `title`」的行高有界策略。
- **不把外部 HTML 报告嵌进来重绘**：报告预览跑在不带 `allow-scripts` 的沙箱 iframe 里
  （`default-src 'none'`），外链/脚本都不可靠。只放摘要 + 一个指向 KubeSphere 控制台的跳转链接。

单集群卡片示意：

```
┌ K8s 集群 · prod-ks / v1.24.x                    [🔴 异常] ┐
│ 节点 6/6 Ready  │ 异常工作负载 3  │ 采集于 10:05        │
│ ─────────────────────────────────────────────────────── │
│ G1 集群可达    ✅  │ G2 节点       ✅                    │
│ G3 工作负载    🔴  │ G4 存储/服务  ✅                    │
│ G5 事件/配额   🟡 12 条 Warning（不计分）                │
│ 处置建议：ns-pay/api Deployment 3/5 就绪，2 Pod        │
│          CrashLoopBackOff → 查镜像 tag 与就绪探针         │
│ [KubeSphere 控制台 ↗]  [展开 3 条 findings]              │
└──────────────────────────────────────────────────────────┘
```

**非目标**：不做实时大屏与秒级告警、不做自动修复、不做 Pod 日志检索、
不在一期复刻 KubeEye 的 OPA/Rego 规则引擎。

---

## 5.1 A 方案定稿后的 Web 配置页规格

> 2026-11-10 补充：凭据形态定为「集群外 + 长期只读 SA token」后，配置页字段随之收敛。
> 路由仍遵守 `docs/dev/architecture.md`：静态段（`/new` / `/test` 等）先于动态段、
> 路径含 `{project_id}` 且走 `deps.require_project`、URL 一律 `deps.context_url`。

### 集群配置表单（一个集群 = 一条记录，项目级隔离）

| 字段 | 控件 | 校验与约定 |
| --- | --- | --- |
| 集群名称 | 文本，必填 | 项目内唯一，只作显示名，不参与鉴权 |
| apiserver 地址 | 文本，必填 | 必须 `https://host:port`；不接受 `http://` |
| CA 证书 | 多行 PEM，选填 | 自签集群必填；空则用系统信任链 |
| SA Token | **密码域，必填（新建时）** | **只写不回显**；编辑时显示「已配置，留空保持不变」 |
| 跳过 TLS 校验 | —— | **不提供此开关**（红线）。证书 SAN 不匹配就改地址或补 CA |
| 命名空间范围 | 多选，默认全部 | 大集群用来收敛 `list` 规模，不给「排除系统命名空间」这类隐含规则 |
| 采集超时 / 单次 list 上限 | 数字，默认 10s / 500 | 配合 `limit` 分页，防止把巡检做成压测 |
| 启用 | 开关，默认关 | 未测试连接前不允许启用 |
| 备注 | 文本，选填 | —— |

### 交互与凭据边界

- **「测试连接」**：只读打 `/version` + 一次带 `limit` 的 `list nodes`，回显 K8s 版本 / 节点数 / 耗时；
  成功前「启用」不可点。权限最小化的 403 反向验证由平台方按 §2.1 自检执行，**不放进页面**。
- 保存即经 `secretstore` 加密（AES-256-GCM、AAD 绑行）；
  **列表页 / 编辑页 / 日志 / 报告 / 导出包里都不出现 token 明文**。
- 错误提示中文化且可行动：连不上 → 查 VPN 与 6443；TLS 失败 → 查地址与 CA；
  401 → token 失效，提示走轮换；403 → RBAC 未绑定，提示贴 §2.1 的 ClusterRoleBinding。
- **「更换 Token」独立入口**：轮换只改凭据、不动其它字段，轮换时间写审计；
  页面提示建议周期 90 天。删除集群时同步吊销对应 SA 的提醒（人工执行）。

### 告警登记（避免第二处口径）

一期**只登记一条 `k8s_cluster_fail`**：采集器判出集群级 `fail` 即进现有
`alert_engine` 抑制窗口 + 飞书/邮件。判据仍以 §3 采集器为唯一来源，
**不在 `alert_rules` 里按 G1–G4 各复刻一套阈值**（Flink 设计 §6.2 已明确「展示定级 vs
主动告警两处不许复刻」）。G5 事件/配额不登记阈值、不告警。

### 报告卡片字段来源

集群名 / K8s 版本 / 节点 Ready 数 / 异常工作负载数 / G1–G5 五组结论 /
最近采集时间 / 处置建议 / KubeSphere 控制台链接（**配了才显示**）。
findings 沿用「前 5 项 + 等 N 项、全文进 `title`」；`k8s_report=None` 时报告与旧版逐字一致。

---

## 6. 待拍板项（开工前必须现场确认）

1. 现场 **K8s 版本**（v3.4.x 通常对应 K8s 1.20–1.26；带星号版本部分功能受限），
   以及是**单集群还是 Host/Member 多集群**、共几套 kubeconfig。
2. 是否允许在集群创建**只读 ServiceAccount + ClusterRole**（可行性论证与可直接审批的
   RBAC YAML 见 **§2.1**）。**若不允许，方案 C 不成立**，只能退到「沿用平台现有只读凭据」或暂缓。
   该项内部还含三个子决策：① K8s 版本是否 ≥ 1.24（决定 token 是自动生成还是手工建 Secret）；
   ② **已按 A 决定采用长期 SA token（2026-11-10）**，剩余动作是向安全团队备案；
   若被否决则退到 A′ 客户端证书；③ 90 天轮换周期与责任人。
3. `kube-apiserver` 从 IIMS 服务器（VPN 后）是否可达、端口、证书是否自签
   （自签需要把 CA 一并纳入凭据，而不是关掉校验）。
4. 一期是否确实不要 KubeEye（**建议不要**），以及平台方是否接受将来独立 Helm 安装。
5. **KubeSphere v3.4.1 EOL 是否有升级计划**——这决定「要不要保留任何 KubeSphere 侧集成」。
   若近期升 v4.2+，可把 A′ 路径留作升级后的自然演进；若长期不动，就彻底按 C 走。
6. **是否已有 IIMS 服务端容器化计划**（见 §2.2）。**已按 A 决定：一期不容器化**，
   此项降为背景信息、不阻塞 K8s 巡检；若本来另有容器化规划，部署形态另立议题一起评估。

---

## 7. 风险与红线

- **只读 + 最小权限**：巡检账号绝不授予写权限；所有端点只 `get` / `list`。
- **凭据绝不进日志**（仓库既有红线）；kubeconfig / token 不落明文、不进 argv、不进报告。
- **大集群开销**：`list pods` 全量拉取有性能与超时风险，须用
  `fieldSelector` / `labelSelector` + `limit` 分页 + 单次总超时收敛，别把巡检做成压测。
- **G5 先不告警**：Warning 事件噪声大，一期只展示，观察一轮真实数据后再定阈值。
- **不依赖 EOL 组件的可维护性**：任何 KubeSphere 侧 API 适配都必须是可摘除的，
  不能成为巡检主链路的单点。

---

## 8. 参照

- `docs/designs/2026-11-08-flink-cdc-monitoring-design.md`（最近一次「新增一类资源」的方案范式；
  §5.0 现场事实记录方式）
- `docs/designs/2026-11-08-flink-cdc-implementation-plan.md`（实施计划拆分方式）
- `docs/dev/report-layout.md`（V2 概览区 / 卡片 / `<details>` / 预览沙箱）
- `docs/dev/architecture.md`（路由注册顺序、五条跨切约定、表为唯一权威）
- `AGENTS.md §2`（禁 Qt、禁真实连接、路径按现值、加密包、DAO scope、单 worker）

---

## 9. 实施记录（2026-11-10）

### 9.1 落地文件（全部按 §4 清单，无新增资源形态）

| 层 | 文件 | 职责 |
| --- | --- | --- |
| 表 | `iims_server/migrations.py`（0023） | `k8s_cluster` / `k8s_cluster_credential` / `k8s_check`；重建 `inspection_run`、`item_result` 放宽两处 CHECK（§4 第 1 条） |
| 采集 | `collector/k8s_client.py` | 只暴露 `get()`；强制 https、CA PEM 落临时文件、401/403/TLS 中文文案、连接错误重试一次 |
| 采集 | `collector/k8s_collector.py` | G1–G5 分组采集、`limit` + `continue` 分页与总量上限、G1 失败短路、`probe_connection` |
| 判定 | `k8s_verdict.py` | 两态判级 + 五组结论（由 findings 派生）、G5 强制 warn、`ALERT_METRIC` |
| 编排 | `k8s_collect.py` | 凭据解密（AAD 绑 cluster_id）、PVC 跨轮升级、判级落库、`K8S_COLLECT_LOCK` |
| DAO | `dao/k8s_clusters.py` | 配置 CRUD、token 三态与 AAD、`record_test`、结论历史与 `latest_state` |
| 接线 | `executor.py` | `start_run` 放宽 kind；`_worker` 装配 `k8s_results`（4 元组含控制台 URL） |
| 报告 | `iims/core/report.py` | `k8s_report` 形参、概览卡片、`_k8s_section/_k8s_card`、`_HEALTH_WEIGHTS["K8s 集群"]=0` |
| 告警 | `dao/alert_rules.py` + `alert_engine.py` | 唯一一条 `k8s_cluster_fail`（阈值 1.0）、`check_k8s_alerts`、布尔文案「异常」 |
| 配置页 | `web/routes_k8s.py` + 两个模板 | 列表 / 新建 / 编辑 / 测试连接 / 更换 Token / 危险区 |
| 测试 | `tests/test_server_k8s.py` | 判定、采集（假客户端）、编排、DAO、报告、告警、配置页七层 |

### 9.2 与本文的两处偏差（都不改决策，只改实现方式）

1. **周报 xlsx（§4 第 5 条「Excel 周报同步加行」）一期不做**。核对实现事实：
   `reporter/xlsx_weekly.py` 当前**只有主机板块**（summary / details / risks / followups），
   连既有的 http / db / flink 都没有对应行。只给 K8s 加一格会出现「唯一一个进周报的
   非主机板块」的不对称，且周报的数据源 `WeeklyReport` 目前根本不携带这些板块。
   正确做法是把周报扩成多板块（一次改动四个板块的数据契约），单独立项；一期 K8s 的
   观测面是**每日巡检报告 + 告警**，不缺周报这一层。
2. **`k8s_check.state_json` 存 PVC 机器键**而非 finding 文本（§3 G4 的跨轮升级）。
   文案会随措辞调整而变，用文本作键会让升级在第一周后悄悄失效；机器键形如
   `pvc_pending:<namespace>/<name>`，由采集器逐对象生成。

- 外部事实：KubeSphere 官方生命周期政策（v3.4 EoL 2025-12-25）；
  KubeSphere v4.2.1 官方文档「KubeEye 巡检」；KubeSphere 官方文档「服务帐户」（指向 ks-apiserver）；
  `kubesphere/kubeeye` v1.0.0 `README_zh.md`；
  Kubernetes 官方文档「服务账号」「Managing Service Accounts」「Access Applications in a Cluster」
  「Configure Service Accounts for Pods」「Ports and Protocols」
  （Bearer token 认证、1.24 token 分界、CA 校验、6443、投射卷 3607s 与 80% TTL 轮换、应用需重载）
