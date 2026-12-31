# 统一部署资源设计(线下 VM / 线上云资源)

状态:已实现(迁移 0052)。本文记录口径与不变量;过程稿见 worktree `.planning/`(不入库)。

## 1. 背景与目标

部署资源分两类:**IDC 机房资源**(vSphere 节点:配置/系统盘数据盘/集群/ESXi 主机/存储池)
与**云服务**(CVM/CLB/Polaris/TDMQ 等:规格/购买方式/数量/必选性/地域/计费)。
系统用**一张统一资源表**纳管两类(存储层单一模型,仅以 `class` 区分 云服务/IDC),
公共属性显式列、类别专属属性 `ext_json` + 唯一校验源;需求单页面同为**一张统一表**
(类别列 + 全列集,不适用列显「—」),不再拆两个子表;
部署需求单按「方案 C 步骤卡片流」重排,并把勾选的资源冻结进单据快照。

## 2. 数据模型(迁移 0052)

### 2.1 `deploy_resource`(统一部署资源)

公共显式列:`scope/id/class/kind/name/environment_id/ip/spec_text/apps/note/ext_json/created_by/created_at/updated_at`。

- `class` CHECK 只收 `onprem_vm`(IDC)/ `cloud`(云服务)(库内枚举值不变,展示名见 `RESOURCE_CLASSES`);`UNIQUE(scope, name)` 同名查重。
- `kind` 为展示枚举(VM/CVM/CLB/资源包/配置注册中心/消息队列/云数据库/其他),未知值原样展示。
- `ext_json` 类别专属键集合**唯一权威**是 `deploy_ledger.validate_resource_ext`:
  - `onprem_vm`:`os / system_disk / data_disk / vsphere_cluster / esxi_host / datastore`;
  - `cloud`:`provider / purchase_type / spec_detail / billing_note / quantity(1-999 整数) / optionality(must|optional) / region`。
  未知键、超长值、凭据特征一律拒绝;保存时重规范序列化(排序键),保证快照哈希稳定。

### 2.2 `deploy_order_resource`(需求单资源快照)

与 `deploy_order_target` 同构:`scope/order_id/seq/resource_id/class/kind/name/ip/spec_text/apps/note/ext_json`,
订单 FK 级联删除;提交时从 `deploy_resource` 冻结,`ext_json` 规范化副本。

## 3. 冻结与哈希兼容(不变量)

- `canonical_payload(spec, targets, resources)` **仅在资源行非空时**追加 `"resources"` 段——
  0052 之前的存量需求单无资源行,`spec_hash` 复核逐字节兼容,不会批量 `SNAPSHOT_MISMATCH`。
- 回滚快照(`deploy_run.rollback_spec_json`)可选携带 `resources` 段;旧格式(spec+targets)保持有效;
  回滚新单继承资源快照。
- 台账 CRUD 走 `LedgerModel("deploy_resource", "resources", ...)`,与四类既有台账同一套
  查重/外链/删除保护(`deploy_order_resource.resource_id` 引用即禁止删除)与审计动作
  `change_deploy_resource`。

## 4. 页面(方案 C:步骤卡片流)

新建需求单页四阶段:① 变更内容 → ② 部署配置 → ③ 部署目标(既有巡检资产目标勾选,执行与健康检查语义不变)
→ ④ 部署资源(线下 VM 表 + 线上云资源表,勾选冻结)。样式只新增 `deploy-stage*` 类,零破坏约定不变。
需求单详情新增「冻结的部署资源」表;资产台账新增「部署资源」页签(列表/新建/编辑/删除)。

## 5. 验收

- 新增 `tests/test_server_deploy_resources.py` 10 项:ext 收口/查重/类别与环境外链/冻结与复核/
  哈希字节兼容/回滚双格式/删除保护/表单两类表渲染/详情渲染/台账页。
- 全量离线回归 4466 passed / 0 failed;schema 形状守卫、页面扫描清单、审计标签、迁移守卫同步更新。
