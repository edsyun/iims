# K8s 集群巡检——新增集群

> 适用对象：运维 / 项目管理员。
> 操作前提：已登录 IIMS 服务端，并对目标项目拥有「编辑」权限（只有查看权限时能看集群列表，但看不到「新增集群」等操作入口）。

## 一、前置条件

### 1. 需要准备什么

| 事项 | 说明 |
| --- | --- |
| 账号权限 | 对目标项目的「编辑」权限 |
| 只读 SA token | 一枚只读 ServiceAccount token，向集群 / 平台管理员索取 |

### 2. 什么是只读 SA token

ServiceAccount（SA）是 Kubernetes 里给**程序**用的身份（不是给人登录用的账号）；SA token 是这层身份的凭据，表现为一长串字符串，程序访问集群 API 时以 Bearer 方式携带它。

「只读」指这个 SA 绑定的角色只有**查询**权限：能看节点、工作负载、Service、持久卷、事件等，不能创建、修改、删除任何资源。

### 3. 为什么只读就够

IIMS 对集群**全程只读**：拉取节点 / 工作负载 / 入口 / 存储清单、读取 Warning 事件、经 T2 监控代理读取 Prometheus 指标——整个巡检不改动任何集群状态。因此只读权限即可覆盖全部检查项，不需要也不应该给更高权限。

### 4. 如何索取

请集群 / 平台管理员：为 IIMS 新建一个**专用**的 ServiceAccount（不要复用个人账号，也不要复用其它系统的 token）→ 绑定只读角色 → 生成并交付 token。token 属于敏感凭据：不要留在聊天记录、文档或工单里。

完整命令行操作见文末**附录 A**。

## 二、新增集群：分步操作

**入口**：项目页 → 二级导航「K8s 巡检」→ 集群列表页 → 点「新增集群」打开表单。

表单分四个区，逐区填写。保存时格式有误会**原地红条提示**（已填内容原样带回，不会静默保存），修正后重新提交即可。

### 第 1 区：基本信息

| 字段 | 必填 | 默认值 | 填写说明 |
| --- | --- | --- | --- |
| 集群名称 | 是 | 无 | 便于识别的名字，如 `prod-k8s` |
| API 地址 | 是 | 无 | 必须以 `http://` 或 `https://` 开头；填 KubeSphere 网关或 apiserver 地址，如 `https://10.178.8.113:30880`。只读凭据**不在这里填**，见第三章 |
| 认证通道 | 固定 | 静态 token | 首期只有「静态 token（static_token）」一种，console 登录通道未启用。token 在凭据区单独保存（见第三章） |
| token 文件路径（兜底） | 否 | 留空 | 兜底通道：仅当 token 以文件形式放在**服务器本机**时才填写，且文件必须 `chmod 600`（属主可读之外不能有组 / 其他权限位）。已在凭据区保存过 token 时优先用密文，文件仅在密文缺失时才被读取——通常留空即可 |

### 第 2 区：T2 监控代理（Prometheus）

IIMS 经 apiserver 服务代理访问集群内的 Prometheus 读取指标，这一区填的是该代理的定位信息：

| 字段 | 默认值 | 填写说明 |
| --- | --- | --- |
| 监控命名空间 | `kubesphere-monitoring-system` | Prometheus 所在命名空间（KubeSphere 监控体系默认值，一般不用改） |
| 代理 Service | `prometheus-k8s` | Prometheus 的 Service 名称 |
| 代理端口 | `9090` | 合法范围 1-65535 |
| 快照截止（秒） | `60` | 单轮快照采集的时间上限；`0` = 不限制。超时会停在本轮已完成部分，**绝不拖垮整轮巡检** |

### 第 3 区：范围与人工事实

**命名空间白名单**（多行文本框，每行一个命名空间）

- 留空 = **全集群范围**；
- 白名单外的对象**不进判定**：明细、命中项与指标都只覆盖白名单内；
- 示例：

```text
prod-web
prod-pay
```

**「预期为 0」白名单**（多行文本框）

- 每行一条，**三段式**「工作空间/命名空间/名称」或**两段式**「命名空间/名称」；
- 登记计划内副本为 0 的对象（如定时清理的 Job）；不登记的话，「副本缩容到 0」会按异常预警；
- 示例：

```text
ops-workspace/prod-batch/nightly-cleanup-job
prod-batch/nightly-report-job
```

**对外入口清单**（多行文本框）

- 每行一条**三段式**「工作空间/命名空间/名称」；
- 这是「对外入口无后端」判据的**人工事实**：不登记的话，所有 NodePort 空后端会被一起误判；
- 示例：

```text
prod-workspace/prod-web/web-gateway-svc
```

**期望 master / worker 台数**

- 数字，如 master `3`、worker `4`；
- 留空 = 不做台数比对。

**事件窗口（秒）**

- 默认 `86400`（24 小时），必须大于 0；
- Warning 事件按这个窗口计算增量。

### 第 4 区：判定口径

**判 fail 的检查项**（复选框，共 7 项）：

| 选项 | key |
| --- | --- |
| 集群可达性 | `cluster_unreachable` |
| 巡检凭据 | `credential_invalid` |
| 节点就绪 | `node_not_ready` |
| 副本就绪数 | `workload_ready_zero` |
| DaemonSet 覆盖缺口 | `daemonset_gap_ge2` |
| 对外入口后端 | `entry_service_no_backend` |
| 持久卷声明丢失 | `pvc_lost` |

判定规则：

- **勾选**项命中红档 → 整轮巡检判「异常」，并触发轮次异常通知；
- **未勾**项命中 → 只影响卡片颜色与预警，不改变整轮结论；
- **全部不勾** = 按系统默认口径。

**启用**：勾选 = 参与定时采集与每日巡检。

### 提交

点「创建集群」，保存成功后自动回到集群列表页。集群此时已建好，但**还差一步**：保存凭据（下一章）。

## 三、保存凭据（创建后必做一步）

凭据与集群配置**分开保存**：新建表单里没有 token 输入框，创建成功后要回编辑页补一次。

1. 集群列表页 →「操作」列点「编辑」；
2. 页面底部找到「凭据（只读 SA token）」卡片，可看到当前状态「已设置 / 未设置」；
3. 在「SA token」输入框粘贴管理员交付的 token → 点「保存凭据」。

**三态语义**（务必分清）：

| 你做了什么 | 结果 |
| --- | --- |
| 输入框**留空**，直接保存 | 不修改，保留现有密文 |
| 勾选「**清空凭据**」，保存 | 显式清空（勾选后无论输入框填了什么，token 都会被清空） |
| 输入框**填入新值**，保存 | 覆盖为新 token |

**安全口径**：token 密文入库；页面任何位置只显示「已设置 / 未设置」二态，**绝不回显**密文或明文。

**两条凭据通道的优先级**：巡检采集时先读库内密文；密文未设置才读表单里的 token 文件路径（要求权限 600）；两条通道都没配 → 该集群本轮按「巡检凭据」异常上报。

## 四、保存后如何验证

1. **看列表页**：该集群行「凭据」列显示「已设置」，「状态」列处于启用状态；
2. **跑一轮巡检**：在项目页手动触发一键巡检，或等到下一轮定时巡检；
3. **看报告**：在巡检报告中查看 K8s 分区——集群可达性应正常；若报「巡检凭据」异常，回到第三章核对 token。

## 五、常见保存报错与处置

校验不通过会在表单顶部红条提示（原文如下），已填内容原样保留，修正后重新提交即可。

| 报错原文 | 原因 | 处置 |
| --- | --- | --- |
| 「API 地址必须以 http:// 或 https:// 开头」 | API 地址缺协议前缀 | 补上 `https://` 或 `http://` 前缀 |
| 「T2 代理端口必须是 1-65535」 | 端口超出合法范围 | 填 1-65535 内的整数，一般保持默认 9090 |
| 「{白名单名}每行须为 三段式（工作空间/命名空间/名称）或两段式（命名空间/名称）标识」 | 标识行格式不对（斜杠段数不符、存在空段等） | 逐行核对：两段式正好 1 个 `/`，三段式正好 2 个 `/`，每段非空 |
| 「token 文件权限过宽（组/其他可读）：请 chmod 600 后重试」 | token 文件权限位过宽 | 到服务器上执行 `chmod 600 <文件路径>` 后重试 |

## 六、与删除 / 启停的关系

- **启停**：在集群列表页「操作」列用「停用 / 启用」按钮切换。停用后该集群不参与定时采集与每日巡检，需要时再启用即可。集群的启停请使用列表页按钮操作。
- **删除**：列表页「操作」列「删除」，删除前有确认框：「确认删除此集群？白名单与凭据一并删除，历史巡检记录不会删除。」即——集群配置、各白名单与已存凭据一起删除；**历史巡检与指标记录保留**。

## 附录 A：命令行创建只读 SA 并获取 token

> **环境基线**：Kubernetes **v1.25.16**（服务端与 kubectl 均为 1.25，属 ≥ 1.24 路径——创建 SA **不会**自动生成长期 token，需手工建 Secret）。
> **示例统一值**（替换成自己的即可）：命名空间 `iims-monitoring`、SA 名称 `iims-inspection`、token 文件 `/etc/iims/iims-inspection.token`。
> **安全红线**：token 不进 shell history、不进聊天记录 / 文档 / 工单；落盘必须 600。

### A.1 前提

- 管理员具备 RBAC 修改权限（能创建 SA / ClusterRoleBinding / Secret）；
- kubectl 已连上目标集群，`kubectl version` 确认版本（本文命令以 1.24 为分界）。

### A.2 第 1 步：创建专用 ServiceAccount

```bash
kubectl create namespace iims-monitoring
# namespace/iims-monitoring created（已存在会报 AlreadyExists，跳过即可）

kubectl create serviceaccount iims-inspection -n iims-monitoring
# serviceaccount/iims-inspection created
```

「专用」= 只给 IIMS 用：出问题可以单独吊销，不影响任何人。

### A.3 第 2 步：绑定只读角色（方案 A / B 二选一）

**方案 A（推荐）：内置 `view` + ClusterRoleBinding**

```bash
kubectl create clusterrolebinding iims-inspection-view \
  --clusterrole=view \
  --serviceaccount=iims-monitoring:iims-inspection
# clusterrolebinding.rbac.authorization.k8s.io/iims-inspection-view created
```

- 为什么是 **ClusterRoleBinding** 而不是 RoleBinding：`view` 是 ClusterRole，若误用 RoleBinding 只会把权限授进单个命名空间，**读不到集群级资源 `nodes`**——而节点检查（节点就绪、控制面规模等）必须读 nodes。
- 巡检范围按命名空间收窄，交给 IIMS 表单里的「命名空间白名单」，不靠 RBAC 再切。

**方案 B：自定义最小权限 ClusterRole（只授巡检所需资源的读权限）**

```yaml
# iims-inspection-reader.yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: iims-inspection-reader
rules:
  - apiGroups: [""]
    resources: [nodes, pods, services, persistentvolumeclaims, events]
    verbs: [get, list, watch]
  - apiGroups: ["apps"]
    resources: [deployments, replicasets, statefulsets, daemonsets]
    verbs: [get, list, watch]
  - apiGroups: ["discovery.k8s.io"]
    resources: [endpointslices]
    verbs: [get, list, watch]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: iims-inspection-reader
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: iims-inspection-reader
subjects:
  - kind: ServiceAccount
    name: iims-inspection
    namespace: iims-monitoring
```

```bash
kubectl apply -f iims-inspection-reader.yaml
```

**取舍**：方案 A 省事，权限随集群升级自动覆盖新增只读资源；方案 B 最小化，但巡检今后新增依赖资源时要补 rules。拿不准选 A。

### A.4 第 3 步：生成长期 token（v1.25 = ≥ 1.24 路径）

**手工创建 token Secret**（token 由控制器自动回填，通常立即完成；若取值为空，等几秒重试）：

```bash
kubectl apply -f - <<'EOF'
apiVersion: v1
kind: Secret
metadata:
  name: iims-inspection-token
  namespace: iims-monitoring
  annotations:
    kubernetes.io/service-account.name: iims-inspection
type: kubernetes.io/service-account-token
EOF
```

可用 `kubectl describe secret iims-inspection-token -n iims-monitoring` 确认 Data 段已出现 `token` / `ca.crt`。

**坑（务必避开）**：`kubectl create token iims-inspection -n iims-monitoring` 也能拿到 token，但那是**有时效的短期 token**（默认约 1 小时，`--duration` 延长也终会到期）——到期后 IIMS 侧表现为「巡检凭据」异常。无人值守巡检必须用 Secret 长期 token，不要用这条命令的输出做正式凭据。

> Kubernetes < 1.24 的老集群：SA 创建时已自动生成含 token 的 Secret（`kubectl describe sa iims-inspection -n iims-monitoring` 可见），跳过本步，直接取那个 Secret 即可。

### A.5 第 4 步：取出 token（落盘 600，不回显到终端）

```bash
mkdir -p /etc/iims && install -m 600 /dev/null /etc/iims/iims-inspection.token
kubectl get secret iims-inspection-token -n iims-monitoring \
  -o jsonpath='{.data.token}' | base64 -d > /etc/iims/iims-inspection.token

wc -c /etc/iims/iims-inspection.token
# 期望几百字节；若为 0 说明控制器还没回填，等几秒重跑上一条取值命令
```

后续命令一律用 `$(cat /etc/iims/iims-inspection.token)` 引用，**不要** `echo` 出 token、不要把 token 粘到聊天工具或工单。

### A.6 第 5 步：验证只读与连通

```bash
# RBAC 验证：读应 yes、写应 no
kubectl auth can-i --as=system:serviceaccount:iims-monitoring:iims-inspection \
  get nodes                        # 期望 yes
kubectl auth can-i --as=system:serviceaccount:iims-monitoring:iims-inspection \
  create pods -n iims-monitoring   # 期望 no

# 连通验证：对《新增集群》表单里要填的 API 地址实调一次（与 IIMS 巡检的实际调用方式一致）
TOKEN=$(cat /etc/iims/iims-inspection.token)
curl -sSk -H "Authorization: Bearer $TOKEN" \
  "https://<表单里的API地址>/api/v1/nodes?limit=1" | head -c 200
# 期望返回 {"kind":"NodeList",...}；-k 仅用于自签证书场景的人工验证
```

### A.7 交付进 IIMS（二选一，密文优先）

1. **密文入库（推荐）**：把 token 粘贴进该集群编辑页底部「凭据（只读 SA token）」卡片，点「保存凭据」——页面只显示「已设置 / 未设置」，绝不回显；
2. **文件通道（兜底）**：token 已在服务器本机 `/etc/iims/iims-inspection.token`（600）时，编辑表单「token 文件路径」填该路径。两条通道都配了，密文优先。

### A.8 常见问题排查

| 现象 | 原因 | 处置 |
| --- | --- | --- |
| curl / 巡检报 401 | token 错或已过期（用了短期 `create token` 的典型症状） | 改用 Secret 长期 token（A.4），重新取值并更新 IIMS 凭据 |
| curl / 巡检报 403，`can-i get nodes` 为 no | 只读角色没绑对（典型：误用 RoleBinding，读不到集群级 nodes） | 改绑 ClusterRoleBinding（A.3 方案 A） |
| IIMS 列表页凭据「已设置」，巡检报告却报「巡检凭据」异常 | 凭据通道或 RBAC 权限问题 | 按 A.6 回溯：先 can-i 验证读/写，再 curl 表单里的 API 地址 |
