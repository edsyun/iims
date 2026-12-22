# K8s 巡检回归 fixture 样本清单（DevOps 出样，2026-11-10T03:10Z 组装）

统一约定：
- **守卫覆盖面 = shared 下全部协作文件，不只 fixture**；按文件类型枚举到级别、逐类计数（当前 17 项，新增文件必须按同口径计入）：**9 个 fixture `.json`**（verbatim / synthetic / hybrid / 已 `_DEPRECATED` 件全在内，弃件不作废守卫）、**2 个凭据草案 `.yaml`**（v1 已取代件 + v2）、**5 个 `.md`**（后端设计、实施计划、范围与验收、测试用例、**本 manifest 自身**）、**1 个 `.py` = `fixture_mask_guard.py` 自身——明确计入被测面**（不选"脚本不在面内、由它自证"：脚本被贴进字面量样例、或正则被放宽成漏判，都只有把它自己放进扫描面才抓得到；跑法见下）。判定口径是**形态**而非私网范围：任何点分四段数字字面量一律禁，**含文档保留段地址与网段/CIDR 整段写法**——换非现网地址不能过守卫，只有去字面量化（改形态描述如 `10.<n>.<n>.<n>`、`<IP-masked>` 占位，或运行时拼接构造探针值）才是合法修法。缺陷记录/派活消息本身也在此面内：写"证据"时把样例值贴进正文就会把自己 REJECT 掉（§11-N18 实录）。全量复跑按上述枚举报范围：`python3 fixture_mask_guard.py *.json *.yaml *.md fixture_mask_guard.py`（在 shared 目录内执行，逐类显式传参，不用 `.` 递归以免扫进缓存）。
- **合成件与 verbatim 件同受三条脱敏红线约束**（2026-11-10T03:52Z 补，D11 整改）：任何 fixture（含 `_synthetic` 块）落盘前**必过统一守卫** `shared/fixture_mask_guard.py`（裸 IP/IPv6/JWT 命中即拒绝写出、退出码非 0）。D11 根因即合成块字段照抄实测对象但脱敏只跑了 verbatim 路径——该路径缺陷已由守卫堵死，测试 TC-ENV-18 可解挂。
- **采集时刻**：除标注外全部为 2026-11-10T03:02Z–03:08Z 实测；现网值随重建/滚动会漂移，**测试断言只准引用本目录冻结文件，禁止到现网重采再断言**。
- **「同一对象两次采集状态翻转」的 drift 登记纪律继续生效**（现行范例：synthetic `_provenance.drift_warning` 与 verbatim 件 nacos 漂移记录）——它是发现假告警面的唯一途径，后续 fixture 重采一律保留并追加，不覆盖历史漂移行。
- **drift 登记追加（2026-11-10T04:04Z，引用重定向收口）**：旧版合成件（sha256 `1a4ac71a…a71f7`，D11 未脱敏版）**已作废、仅留存审计轨迹、禁止取数**。
- **drift 登记追加（2026-11-10T04:12Z，N5 结构整改重定向）**：合成件 `0f1a0150…abed7`（headless 标签同服务两片不一致的版本）自此刻作废、仅留审计；**一切引用只锚 `5fc1e700…aad8e`**（14457B：zero-svc 两片标签一致不带 headless/端点无 hostname；headless 豁免形态由独立服务 `<synthetic>-hs-svc` 两片一致覆盖并在 `_provenance` 写明其断言归属）。同类复查结论：verbatim 件 0 处不一致；已弃用的 k17-forms 件的 multi_shard 合成块存在同型不一致（redis-headless 一片带一片不带），因该文件已整体禁取，保持原样作审计证据不修。仓库落位三件（synthetic/verbatim/guard）已入库 @commit `2af2d04a76ddb8149729e08c6003b2944230b1fc`（分支 `task/k8s-s1-contract-20261110-112813`，MR !5 未合；项目管理员按远程字节复算逐字节一致，无第二份漂移）。
- **脱敏红线（全文件生效）**：任何 IP → `<IP-masked>`；`podIP/hostIP` 剔除；容器 env 只留键名（`env_keys`），值不出境；`managedFields` 剔除；Authorization 一律 `<SA_TOKEN_PLACEHOLDER>`；无 JWT、无口令、无真实主机地址。命名空间/工作负载/节点名（demo-08 等）为巡检对象事实，按派工要求保留。
- **来源分级**：`measured`=全字段实测；`hybrid`=实测数值+合成结构（逐字段见文件内 `_source_matrix`/`_provenance`）；`synthetic` 块=结构合成（形态取自实测同类对象），文件内以 `_synthetic: true` 显式标记，**产品/测试引用合成块时不得当作现网快照断言数值**。

| 文件 | 时点 | 来源 | 内容 | 适用断言 |
| --- | --- | --- | --- | --- |
| `k8s-inspection-fixture-redis-node0-postrebuild-20261110T023407Z.json` | 重建后现态 | measured | redis-node-0 Pod 片段（Running、restartSum=0、startTime=02:34:07Z）+ nodes 片段（demo-01 正常对照 / demo-08 超配 202%） | Fx 类；K1–K6 基线；「已知正常不许报」负向断言数据源 |
| `k8s-inspection-fixture-redis-node0-crashstate-20261109T150000Z.json` | 2026-11-09T15:00:00Z 崩溃态 | hybrid | 同 Pod 崩溃态：restartCount=1412（Prometheus 历史点实测）、waiting=CrashLoopBackOff（实测）、ready redis=0/sentinel=1（实测）；`lastState` **取不到→不输出**（§4 口径示范）；Pod 对象历史形态**取不到**（K8s 无对象快照，结构为合成） | 与上行**成对**使用：证明「计数归零但 24h 窗口仍 +260」假绿灯抑制规则 |
| `k8s-inspection-fixture-events-backoff-redis-node0.json` | 11-09 窗 + 现窗对照 | hybrid | redis 崩溃当时 BackOff 事件**已出窗，取不到**（实测当前全集群 reason=BackOff 仅 2 条，均非 redis）→ 事件实例为合成（count=36862 出处=留档）；对象形态取自现窗实测 nacos/rocketmq 事件（附 measured_reference） | K20 事件窗口增量、K10 异常等待原因；合成部分只做**结构**断言 |
| `k8s-inspection-fixture-prometheus-k11-increase24h.json` | 现态 | measured | `services/proxy` 查 Prometheus 的请求样例 + `increase(…[24h])` 真实响应：**8 条序列并存**（重建前后计数段），仅 1 条 +260.26 其余 0 | K11；判级实现**必须先按 (ns,pod,container) 聚合再判**的用例依据（0 值序列稀释=假绿灯另一半） |
| `k8s-inspection-fixture-prometheus-k23-volume-stats.json` | 现态 | measured+synthetic 块 | used/capacity 实测响应：**本时点 11/11 全配对**；`_provenance` 记录 02:4xZ 实测曾为 **9 序列 vs 11 Bound**（redis 重建后补齐）；「无 stats 的 PVC 不输出、不记缺数」场景改用 `synthetic_missing_stats_example` | K23；缺数不假报用例 |
| `k8s-inspection-fixture-endpointslices-k17.json` | 现态 | measured | K17 新判级源 EndpointSlice 两切片实测脱敏样例；已实测验证 cluster list 与 ns list 经 console 代理均 200，业务切片 conditions 三键 `ready/serving/terminating` 齐全（`default/kubernetes` 特例只有 ready——勿据此设计） | K17 悬空入口 fail 项；serving 计数口径 |
| `k8s-inspection-fixture-endpointslices-k17-forms.json` | 现态（03:12Z） | measured 为主 + 2 个合成形态 | **A15/抑制规则第 10 条形态全集**：measured 5 形态——正常三键、**conditions 缺 serving 键（12 例，按 serving 计数会假悬空）**、**endpoints=null（dfr 两个悬空 NodePort 服务实测原形，不是空数组）**、ready=true/serving=false（headless 真例）、全 false（terminating 窗口真例）；synthetic 2 形态——多分片与「首片空但另有 serving 片」（现网 31 切片全单分片，**实测不存在、明说取不到**，结构合成） | K17；「先按服务聚合全分片再数 serving=true」两条用例 |

补充实测事实（03:09Z–03:14Z，供产品/测试引用）：

> **2026-11-10T03:42Z EndpointSlice 样本口径更正（D1 整改后）**
> - **唯一准**：`k8s-inspection-fixture-endpointslices-verbatim-20261110T0340Z.json`（31 切片 verbatim，仅执行三条脱敏红线；实测确认 list item 上**不存在** apiVersion/kind 键——TypeMeta 由顶层 `EndpointSliceList` 承载，读侧断言不要依赖 item 级 TypeMeta）+ `k8s-inspection-fixture-endpointslices-synthetic-d3d4-20261110.json`（D3/D4 合成对，明说现网取不到后按纪律合成）。
> - `k8s-inspection-fixture-endpointslices-k17.json` 与 `-k17-forms.json` 已标 `_DEPRECATED`（apiVersion/kind 置空缺陷 + nacos 状态漂移），**测试停止引用**。
> - verbatim 定论：addressType 31/31 原样 `"IPv4"`（v1 常量 AddressTypeIP 即 "IPv4"，文件内附上游依据与 kubectl 复核动作）；Hostname 片现网**取不到**（0 例）；`endpoints=null` 真实 2 例（dfr 两悬空服务，F 分支一有实测样本）；terminating=true 现网 0 例（降级合成）；「serving 显式=false 聚合全 0」现网 0 例——default/kubernetes 与 kubelet 那 2 例是 **conditions 缺 serving 键**（证明"缺键回退 ready"规则），不是 F 分支二（已合成补齐）。

1. 判级路径 8 组 API + Role proxy 路径**经 console 代理全放行**（200），A15 三态底版表已回项目管理员；`policy/v1beta1` 404（代码必须走 policy/v1）。
2. 现网对象数为 0 的组：resourcequotas / limitranges / jobs / cronjobs / ingresses / ingressclasses / hpa——"权限给了、API 通、集合为空"是正常态，判级空输入**不得**当 403 或异常处理。
3. **ingressclasses 实测为空**：无入口控制器实例信号，与 ingresses=0 互证「业务入口走 NodePort」——悬空入口白名单决策（Q5）的事实输入。

给产品定稿的两条实测提醒：
1. **K23 的「9/11」形态是短时真实**（上一采集点实测如此，redis 重建后消失）——阈值判据别把「序列数<Bound 数」本身当告警条件，那只是挂载状态的自然结果；「取不到不输出」规则不受影响。
2. K11 聚合口径（先聚合再判）与「本轮<上轮=新基线」两条抑制规则，本 fixture 组已提供成对正反样本，A12/A13 可落地执行。

## 判据快照（需求快照，非样本——单列，不混入 verbatim / hybrid / synthetic 分级）

- **文件**：`tests/fixtures/k8s-inspection-p0-items.json` @commit `616a3c017da9886ea7dfaeae0029bfa56ff5f6b5`（!7 / 分支 `task/k8s-s2-prep-20261110-131500`，MR head 与分支 tip 一致，DevOps 按字节核过）。
- **性质**：产品稿 P0 K 码清单的带出处快照。它**不是巡检样本**：不含任何现场值、不经脱敏流程（无东西可脱敏）；但**在脱敏守卫覆盖面内**（守卫带参单跑该件 PASS、全量 RC=0，防未来改版误引入现场数据）。
- **来源双字段（语义分离，勿合并成一根游标）**：
  - `items_from` = v4.9 / sha256 `881be632…e3835` —— 清单**内容**抽取自哪一版；
  - `verified_against` = v5.1 / sha256 `0737a56b…5c0b` / `items_changed=false` / 2026-11-10 —— **最后一次逐项核对**至哪一版；"无需重抽"的轮次也要前进该字段（§11-N14/N15 契约，快照文件 `reextract` 段自带）。
- **内容核对结论（本次登记时实测）**：items 共 26 码、含 K23（粗体 `**P0**` 形态围栏已过）、与 v5.1 逐行数出的集合差集为空；抽取方法在 `extraction` 段自述（grep 行首 K 码 + `grep P0`，不写绝对行号）。
- **引用纪律**：下游（测试 TC-DOC-07 等）只锚本文件 `items` 集合，**禁止裸 26**；判据稿权威锚以项目管理员锚点广播为唯一来源，本处双字段只是随附记录。
