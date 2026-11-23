# CMDB 资产管理（资产台账）设计（规格）

> - 日期：2026-11-12
> - 状态：已确认定位（方案 A，2026-11-12 用户拍板），待评审实施细节
> - 目标版本：**v1.2.0**（新功能按版本规则第二段进位；撰写时源码 `iims/__init__.py` 为
>   `1.1.4`，服务端能力口径已到 v1.1.5。**2026-11-13 收尾已按此口径 bump 至 `1.2.0`**，
>   唯一来源仍是 `iims/__init__.py`，不写死到任何模块——AGENTS.md §2 第 7 条）
> - 关联：`AGENTS.md`（§2 硬性边界 / §3 表为唯一权威 / §4 不变量）、
>   `docs/designs/v1.1-api-spec.md`（JSON 错误格式）、
>   `iims_server/web/templates/product.html`（产品承诺出处）

## 0. 结论速览

| 问题 | 结论 |
| --- | --- |
| 定位 | **方案 A 纯引用层**：`cmdb_asset` 只存业务元数据 + 关系，弱引用六类资产表；巡检配置仍归各能力模块 |
| 资产类型 | 六类闭集（http_target / db_instance / host / flink_link / rocketmq_cluster / k8s_cluster），CHECK 约束钉死 |
| 名称 / 结论 | **一律现算**，不落库（装配层读六表左连），杜绝第二权威 |
| 同步 | 手动一键「从巡检配置同步」：**只补缺新增，绝不更新 / 删除**既有元数据 |
| 悬空 | 源资产删除后**现算标记**「源已删除」，显式清理；同步绝不自动删行 |
| 关系 | 列表级有向关系（部署在 / 连接 / 依赖 三种闭集），MVP 无拓扑图 |
| 变更历史 | **复用 `audit_log`**（365 天保留已够），不建独立 diff 表 |
| 权限 | 读 `VIEW_REPORTS`；一切写（元数据 / 关系 / 同步 / 清理）`EDIT_PROJECT` |
| 六类巡检模块 | **零改动**（表结构、判定口径、执行链路、agent、凭据全不碰） |

## 1. 背景与目标

### 1.1 背景

产品站点页已对外承诺（`iims_server/web/templates/product.html:644-646`）：

> **CMDB 资产管理** —— HTTP / 数据库 / 主机 / Flink / RocketMQ / K8s 全部纳管，配置包加密导入导出，资产即代码。

现状是六类资产**各自建表、各自页面**，彼此不知情：

| 源表（唯一权威） | DAO | 键形态 | 现有业务字段 |
| --- | --- | --- | --- |
| `http_target` | `dao/targets.py::list_for_project` | `id`（uuid hex） | `system` |
| `db_instance` | `dao/instances.py::list_for_project` | `id`（uuid hex） | `system` |
| `host_assets` | `dao/host_monitor.py::list_assets` | `(scope, ip)` 自然键 | `type` / `environment` |
| `flink_link` | `dao/flink_links.py::list_links` | `id`（uuid hex） | — |
| `rocketmq_cluster` | `dao/rocketmq_clusters.py::list_clusters` | `id`（uuid hex） | — |
| `k8s_cluster` | `dao/k8s_clusters.py::list_clusters` | `id`（uuid hex） | — |

（DDL 全景见 `iims_server/migrations.py`，schema 当前到 v24。）

于是：看不到「这个项目到底管着哪些资产」；看不到资产间依赖（应用→数据库→主机→集群）；
环境 / 负责人 / 重要性等**台账元数据**无处落（`system` 只有两类有、`environment` 只有主机有）；
变更无从追溯。首页总览也只统计 3 类（`web/overview.py:146-148` 只数 targets / instances / hosts，
Flink / RocketMQ / K8s 不在内）——与产品页「资产总览」样貌（`product.html:646`）不符。

### 1.2 目标

1. **统一台账**：一个页面看全项目六类资产，支持按类型 / 环境 / 重要性 / 关键词筛选；
2. **业务元数据**：环境、负责人、部门、重要性（低 / 普通 / 重要 / 核心）、备注——对六类资产统一可填；
3. **资产关系**：列表级有向关系（A 部署在 B / A 连接 B / A 依赖 B），详情页可看出入两边；
4. **一键同步**：从六类源表补缺纳管，幂等；源资产删除后悬空行可见、可显式清理；
5. **零侵入**：六类巡检模块的表结构、DAO 签名、路由、执行链路、报告口径**一行不改**。

### 1.3 非目标（本版明确不做）

- **自定义字段**（用户自定 schema）：元数据字段固定五个 + 备注，够用再说；
- **自动发现**（扫网段 / 探端口自动注册资产）：资产进入台账的唯一途径是六类源表同步；
- **拓扑图**：MVP 只有列表级关系，inline SVG 拓扑放 P1；
- **从台账反向生成巡检配置**（"资产即代码"的编排方向）：本版台账只读源表，不写源表；
- **Excel 批量导入导出、配置包携带 CMDB 元数据**：见 §7 集成点清单，P2 评估；
- **告警分级受重要性影响**：动告警口径必须按 AGENTS.md §4 第 4 条挂号，本版不动；
- **多级关系 / 图结构**：`cmdb_relation` 是平表，不是图。

## 2. 关键决策与取舍

### 2.1 决策 1：定位 = 方案 A 纯引用层（已确认）

| 方案 | 内容 | 判定 |
| --- | --- | --- |
| A. 纯引用层 | `cmdb_asset` 只存元数据 + 关系，`(asset_type, asset_key)` 弱引用六类表 | **采纳** |
| B. 统一主数据 | 六类资产迁入 CMDB，巡检模块改读 CMDB | 否决 |
| C. 引用 + 原生资产 | 存量走引用，另设原生表登记无巡检能力的新资产 | 暂缓 |

**采纳 A 的理由**：

1. AGENTS.md §3「表为唯一权威」是本仓库最容易被新代理走错的一条；B 直接推翻它，
   六个模块的 DAO / 路由 / 执行器 / 报告重建 / 配置包格式全要动，而**桌面端 v1.0 起冻结**，
   配置包格式是桌面端↔服务端共享契约，动不了；
2. A 的失败面最小：六类巡检模块零改动，CMDB 是纯增量（两张新表 + 一个新路由模块）；
3. 仓库已有**弱引用先例**：`flink_link.db_instance_id` 是 `TEXT NOT NULL DEFAULT ''`、
   **无外键**（`migrations.py:562`）——删实例后链路侧悬空，靠页面展示兜底。A 与既有实践同构；
4. 代价（弱引用无完整性保障）由 §2.3 的「现算标记 + 显式清理」承接，不做隐式级联。

**C 暂缓的理由**：产品页承诺的「全部纳管」指的就是现有六类；原生资产（网络设备 / 中间件等）
目前没有真实需求输入。A 的 `asset_type` 是 CHECK 闭集，将来真要做 C = 新增一条迁移放宽枚举
+ 加一张原生表，A 不堵这条路。

### 2.2 决策 2：名称与一切结论**现算**，`cmdb_asset` 不冗余名称

台账行**不存资产名称**。列表 / 详情 / API 的名称、启停状态、跳转链接，一律由装配层
（`cmdb_ledger.py`，§4）读六类源表**当场解析**。

- 先例：主机摘里不再有 `over_threshold` 派生字段——「结论一律现算，落盘那份与重建那份不可能分叉」
  （AGENTS.md §4.2）；`web/overview.py` 也是读时跨 DAO 装配；
- 若冗余名称，源表改名后台账就出现第二权威，同步刷名又引入"何时刷"的问题——不给它落脚点；
- 量级假设：单项目资产数百~数千行，六次 `list_*` 全量读 + 内存左连，单 worker 下毫秒级，
  不做缓存、不做分页（分页见 §10 开放问题）。

### 2.3 决策 3：同步**只补缺**；悬空**现算标记 + 显式清理**

- **同步语义**（`cmdb_ledger.sync_from_sources`）：对六类源表逐类 `list_*`，按
  `(scope, asset_type, asset_key)` 查 `cmdb_asset`，**缺才 INSERT**；已存在的行**一个字段都不碰**
  （用户填的元数据是用户的数据，同步无权覆盖）。单事务、幂等（跑两遍行数不变）。
- **悬空语义**：源键不存在 → 装配层现算 `dangling=True`，列表页红字「源已删除」徽标；
  同步**绝不**据此删行（防误删用户元数据——同 AGENTS.md §2.6「键缺失/为空绝不清空」同一价值观）；
  清理是显式动作（详情页 / 列表页「删除」按钮，`EDIT_PROJECT` + CSRF + 审计）。
- **同键复用**：悬空行的元数据跟随键不跟随生命周期——主机删了再以同 IP 加回来，原台账行
  自动"复活"（元数据保留、悬空标记消失），同步视为已纳管。这是想要的：换机器不重填台账。
- **未纳管提示**：装配层同时算反向差集（源表有、台账无），列表页顶部提示
  「有 N 项资产未纳管」+ 同步按钮——同步不是必须的前置步骤，台账空白也不影响看清单以外的东西
  （名称 / 类型 / 跳转都能现算出来）。

### 2.4 决策 4：变更历史复用 `audit_log`，不建独立 diff 表

`audit_log` 已有 `action / object_type / object_id / project_id / detail_json / user_id / ip / at`
（`migrations.py:94-105`），保留 365 天（AGENTS.md §4.5）。CMDB 写操作登记
（动作名按仓库既有 `动词_宾语` 惯例（`create_k8s_cluster` 同款）；
**`audit_dao.record` 必须直调 + 字面量 action**——`test_server_audit_labels.py` 用 AST
扫调用点，包装变量会被守卫当场红）：

| 动作 | action | object_type | detail_json |
| --- | --- | --- | --- |
| 同步补缺 | `sync_cmdb` | `cmdb` | `{"created": N, "by_type": {...}}` |
| 元数据修改 | `update_cmdb_asset` | `cmdb_asset` | `{"changed": ["owner", ...]}`（只记字段名，不记前后值——`update_target` 同款键） |
| 台账行删除 | `delete_cmdb_asset` | `cmdb_asset` | `{"asset_type": ..., "asset_key": ...}` |
| 关系新增 / 删除 | `create_cmdb_relation` / `delete_cmdb_relation` | `cmdb_relation` | `{"from": id, "to": id, "kind": ...}` |

带 `project_id` 的审计行必须凑齐 `user_id + ip`（AGENTS.md §4.4 口径，同步按钮是人的操作，
不适用定时轮次例外）。不建独立变更表的理由：审计已覆盖"谁在何时改了什么"；字段级 diff
（旧值 / 新值）当前无消费方，先不做（§10 开放问题挂账）。

### 2.5 决策 5：零新增阈值、零口径变更

CMDB 不引入任何阈值、不参与任何判定，AGENTS.md §4 第 4 条（阈值唯一来源 + 挂号）**不触发**。
`cmdb_asset.criticality` 是台账分类字段，**本版不接告警引擎**（§7），所以它不是阈值。

## 3. 数据模型

### 3.1 DDL 草案（`migrations.py` 追加 Migration 25，名 `"cmdb"`）

迁移只许在末尾追加、不改既有迁移（`migrations.py` 模块 docstring 约定），下一版本号 = 25。

```sql
CREATE TABLE cmdb_asset (
    scope       TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id          TEXT NOT NULL,                -- 台账行自己的主键（uuid4().hex），与源表 id 无关
    asset_type  TEXT NOT NULL CHECK(asset_type IN (
                    'http_target', 'db_instance', 'host',
                    'flink_link', 'rocketmq_cluster', 'k8s_cluster')),
    asset_key   TEXT NOT NULL,                -- 弱引用键：五类 = 源表 id；host = ip（§3.2）
    environment TEXT NOT NULL DEFAULT '',     -- 台账环境（生产 / 测试 / …，自由文本）
    owner       TEXT NOT NULL DEFAULT '',     -- 负责人
    department  TEXT NOT NULL DEFAULT '',     -- 部门 / 归属团队
    criticality TEXT NOT NULL DEFAULT 'normal'
                CHECK(criticality IN ('low', 'normal', 'high', 'critical')),
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (scope, id),
    UNIQUE (scope, asset_type, asset_key)     -- 同一源资产至多一行台账
);
CREATE INDEX IF NOT EXISTS idx_cmdb_asset_scope ON cmdb_asset(scope);

CREATE TABLE cmdb_relation (
    scope      TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    from_id    TEXT NOT NULL,                 -- 依赖方（应用侧）
    to_id      TEXT NOT NULL,                 -- 被依赖方（资源侧）
    rel_kind   TEXT NOT NULL CHECK(rel_kind IN ('deployed_on', 'connects_to', 'depends_on')),
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope, from_id, to_id, rel_kind),
    FOREIGN KEY (scope, from_id) REFERENCES cmdb_asset(scope, id) ON DELETE CASCADE,
    FOREIGN KEY (scope, to_id)   REFERENCES cmdb_asset(scope, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_cmdb_relation_to ON cmdb_relation(scope, to_id);
```

设计要点：

- **复合外键** `(scope, id)` 引用与 `host_credential_override → host_assets`、
  `k8s_expect_empty → k8s_cluster` 同款（`migrations.py` 0005 / 0024），保证关系行
  不跨项目指错台账；删除台账行时关系级联清（这是**台账内部**的强一致，与 §2.3 对**源表**
  的弱引用是两回事——台账行是自己的数据，自己删自己级联；源资产是别人的数据，绝不碰）；
- 项目删除时 `scope` 外键级联清台账（与六类源表同款 `ON DELETE CASCADE`，零额外代码）；
- **两表都不是「每次巡检写一行」的追加型表**，**不登记** `retention._TABLES`
  （与 `host_assets` 不登记同一理由）；变更历史在 `audit_log`，已登记 365 天；
- `environment` 是**台账字段**，与 `host_assets.environment`（采集侧主机分类，参与展示与
  阈值上下文）语义不同。同步首次创建 host 行时把采集侧环境**预填一次**作初始值
  （见 §3.3），此后两处独立、互不回写——不回写采集侧（那会改巡检行为），不同步回填
  （那会覆盖用户在台账侧的修改）。

### 3.2 与六类资产表的关系（类型分派）

| `asset_type` | 源表 | `asset_key` | 名称来源 | 列表取数（全部 scope 第一参数） | 台账 → 源配置页跳转 |
| --- | --- | --- | --- | --- | --- |
| `http_target` | `http_target` | `id` | `.name` | `targets_dao.list_for_project` | `/projects/{id}/targets` |
| `db_instance` | `db_instance` | `id` | `.name` | `instances_dao.list_for_project` | `/projects/{id}/instances` |
| `host` | `host_assets` | `ip` | `.ip` | `host_monitor.list_assets` | `/projects/{id}/monitoring` |
| `flink_link` | `flink_link` | `id` | `.name` | `flink_links.list_links` | `/projects/{id}/flink` |
| `rocketmq_cluster` | `rocketmq_cluster` | `id` | `.name` | `rocketmq_clusters.list_clusters` | `/projects/{id}/rocketmq` |
| `k8s_cluster` | `k8s_cluster` | `id` | `.name` | `k8s_clusters.list_clusters` | `/projects/{id}/k8s` |

**键形态分型是本设计最容易走错的地方**：`host_assets` 的主键是 `(scope, ip)` 自然键，
没有 id 列；其余五类是 `(scope, id)`。`asset_key` 对 host 存 `ip`、对其余存源表 `id`。
这个分派**只许**在 `cmdb_ledger.py` 的类型注册表里写一份（`ASSET_TYPES`，含键提取函数与
名称提取函数），同步、装配、校验三方共用——谁都不许另写一份 if/else（同
「`COLLECTION_COMMANDS` 是指标清单唯一权威」的纪律）。

### 3.3 同步的逐类行为

| 步骤 | 行为 |
| --- | --- |
| 逐类取源 | 按 §3.2 调六个 DAO（同一个 `Scope` 透传） |
| 建索引 | `(asset_type, asset_key) → 源行` |
| 补缺 | 台账缺行的 `(type, key)` → INSERT（单事务批量）；host 行**首次创建**时 `environment` 预填源行 `environment`（其余字段留空） |
| 保留 | 已有行（含悬空行）一个字段不碰 |
| 返回 | `{"created": N, "by_type": {type: n}}` → 路由层写审计 |

## 4. 模块划分（对齐 AGENTS.md §3 能力表格式）

| 模块 | 职责 | 边界 |
| --- | --- | --- |
| `iims_server/dao/cmdb.py` | `cmdb_asset` / `cmdb_relation` 读写入口：`list_assets` / `get_asset` / `create_asset` / `update_asset` / `delete_asset` / `list_relations` / `create_relation` / `delete_relation` | `scope` 第一位置参数、无默认值（漏传即 `TypeError`，守卫测试 §9 自动覆盖）；dataclass + `from_row`、`db.transaction` 单事务 UPSERT，对齐 `dao/alert_rules.py` 风格 |
| `iims_server/cmdb_ledger.py` | **类型注册表 `ASSET_TYPES`（唯一）** + `sync_from_sources`（补缺同步）+ `assemble_rows`（展示装配：左连源表解析名称 / 启停 / 悬空 / 未纳管差集） | 只读六类 DAO，绝不写源表；纯函数风格便于离线测试；服务端模块，不进 `iims/core`（core 不许知道服务端表，§2.1） |
| `iims_server/web/routes_cmdb.py` | 页面 / 写操作 / API 三段（对齐 `routes_k8s.py` 的分段与 `_REQUIRE_VIEW` / `_REQUIRE_EDIT` 常量模式） | 路径参数逐字 `project_id`（`web/deps.py::require_project` 的硬约定）；写路由全部 `check_csrf`；静态段路由先于动态段注册（§5） |
| `web/templates/cmdb.html` | 台账列表页（筛选条 + 表格 + 未纳管提示 + 同步按钮） | 模板零取数零格式化，上下文由 `assemble_rows` 备好（`core/host_overview.py`「模板零阈值」同一纪律） |
| `web/templates/cmdb_detail.html` | 资产详情页（元数据卡 + 关系卡 + 悬空警示） | 同上 |
| `web/templates/cmdb_edit.html` | 元数据编辑表单（对齐 `host_form.html` 原地红条：校验失败回显已填内容，200 重渲染——与 CSRF 400 是两回事，`routes_admin` 口径） | 只编辑台账字段，无任何源表字段 |
| `iims_server/migrations.py` | `Migration(25, "cmdb", …)` | 只追加；`SCHEMA_VERSION` 自动 = 25 |
| `web/templates/_project_nav_macro.html` | 入口清单加第 10 项 `('cmdb', '资产台账')` | 宏注释声明「权威 9 入口」与 `tests/test_server_web_project_entries.py` 一一对应——**两者必须同步改**，否则守卫测试红 |
| `web/overview.py` | （P1）KPI 区加「纳管资产」卡：读 `dao/cmdb.count_for_project` 汇总 | 只读装配不动现有三卡；项目构成条暂不扩 |

不新增的东西：不改六个 DAO 的任何签名；不动 `executor` / `scheduler` / `timeseries` /
`alert_engine` / `notify` / `bundle_*`；不新增静态资源（沿用现有 CSS 类）。

## 5. API 契约（路由表）

页面路由全部服务端渲染；JSON API 错误格式对齐 `docs/designs/v1.1-api-spec.md`
（`{"error": {"code", "message"}}`）。**静态段路由注册先于动态段**（`/alerts/rules` 先于
`/alerts/{alert_id}` 的既有教训；本表已按此排序）。

| 方法 | 路径 | 能力 | CSRF | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/cmdb` | `VIEW_REPORTS` | — | 列表页。查询串筛选：`type` / `environment` / `criticality` / `q`（关键词，装配层对解析后的名称做包含匹配） |
| POST | `/projects/{project_id}/cmdb/sync` | `EDIT_PROJECT` | ✓ | 一键同步补缺；303 回列表页 `?created=N` 带中文结果；审计 `sync_cmdb` |
| POST | `/projects/{project_id}/cmdb/relations` | `EDIT_PROJECT` | ✓ | 新增关系（表单：from 资产 / kind / to 资产 / 备注）；校验失败 **200 回显详情页 + 红条**（`routes_admin` 口径：表单校验失败重试无意义才 400，CSRF 才是 400）；审计 `create_cmdb_relation` |
| POST | `/projects/{project_id}/cmdb/relations/delete` | `EDIT_PROJECT` | ✓ | 删除关系（表单传三元组 + `?back=` 回跳资产）；审计 `delete_cmdb_relation` |
| GET | `/projects/{project_id}/cmdb/assets/{asset_id}` | `VIEW_REPORTS` | — | 详情页 |
| GET | `/projects/{project_id}/cmdb/assets/{asset_id}/edit` | `EDIT_PROJECT` | — | 编辑表单页 |
| POST | `/projects/{project_id}/cmdb/assets/{asset_id}/update` | `EDIT_PROJECT` | ✓ | 保存元数据（environment / owner / department / criticality / note）；校验失败 200 回显；审计 `update_cmdb_asset` |
| POST | `/projects/{project_id}/cmdb/assets/{asset_id}/delete` | `EDIT_PROJECT` | ✓ | 删除台账行（含悬空清理）；关系级联；审计 `delete_cmdb_asset` |
| GET | `/projects/{project_id}/cmdb/api/assets` | `VIEW_REPORTS` | — | JSON 列表（`assemble_rows` 全量，含悬空标记与解析名称），给后续拓扑 / 外部消费 |

要点：

- 权限矩阵按角色（`rbac.py:66 ROLE_CAPABILITIES`）：`viewer` 只读、`operator` 只读
  （`RUN_INSPECTION` 不够格——同步与元数据是配置维护，不是巡检执行）、`project_admin`
  可写、`superadmin` 全通；越权与项目不存在统一 404（`Scope.require` → `PermissionError`
  → 404，`dao/scope.py:68-71`，无存在性 oracle）；
- 本功能**没有** `/api/agent/*` 式例外：一切写路由都在 `check_csrf` 之内（AGENTS.md §3
  「服务端三件容易踩错的事」第 3 条）；
- `POST /cmdb/sync` 与 `POST /cmdb/relations*` 是静态段，注册在 `/cmdb/assets/{asset_id}*`
  动态段**之前**——尽管段数不同天然不碰撞，顺序仍按守卫口径写死，防将来加
  `GET /cmdb/{asset_id}` 这类裸动态路由时踩坑。

## 6. 页面设计

服务端渲染，复用现有 `base.html` / 项目页框架与 CSS 类，不引第三方 JS（同
`web/overview.py` 三条硬约束的精神：内网交付不赌 CDN）。

### 6.1 列表页 `/projects/{project_id}/cmdb`

```
┌ 二级导航：… | 消息队列 | K8s 集群 | 资产台账 | 告警管理 | … ┐
│ 资产台账                                     [从巡检配置同步] │
│ ⚠ 有 3 项资产未纳管，点「从巡检配置同步」补齐（仅提示，不阻断）   │
│ 筛选：[类型▾] [环境▾] [重要性▾] [关键词____]                   │
│ ┌──────┬──────┬──────┬──────┬──────┬──────┬────────┐      │
│ │ 名称  │ 类型 │ 环境 │ 负责人│ 重要性│ 关系数│ 源状态   │      │
│ │ 订单库│ 数据库│ 生产 │ 张三  │ 核心  │  2   │ 正常    │      │
│ │ 192.0.2.8│ 主机│ 生产 │      │ 普通 │  5   │ 源已删除⚠│     │
│ └──────┴──────┴──────┴──────┴──────┴──────┴────────┘      │
└──────────────────────────────────────────────────────┘
```

- 名称列 = 现算解析名，链接到**详情页**；「源状态」列：正常（源在）/ **源已删除**
  （悬空，红字）/ 未纳管（不在台账，只在反向差集提示里计数，不出现在主表——主表 =
  台账行）；名称列旁放小链接直跳源配置页（§3.2 跳转列）；
- 重要性用现有告警页同款徽标样式（`low` 灰 / `normal` 青 / `high` 琥珀 / `critical` 红），
  只上色不打分；
- 默认排序：类型 → 名称；空态：「台账为空，点『从巡检配置同步』从巡检配置一键纳管」。

### 6.2 详情页 `/projects/{project_id}/cmdb/assets/{asset_id}`

三张卡：**元数据**（环境 / 负责人 / 部门 / 重要性 / 备注 + 「编辑」按钮）、
**资产信息**（类型 / 源键 / 启停状态 / 跳转源配置页——全部现算；悬空时整卡红字警示 +
「删除台账行」按钮）、**关系**（出边「依赖 X / 部署在 X / 连接 X」+ 入边「被 Y 依赖」，
每条带删除按钮；底部「新增关系」表单，to 资产从本项目台账下拉选）。

MVP 不在详情页聚合巡检结论（最新一轮该资产的 verdict）——那要跨六类检查结果表装配，
价值与复杂度都不属于台账本版，§10 挂开放问题。

### 6.3 编辑表单 `/projects/{project_id}/cmdb/assets/{asset_id}/edit`

五个字段 + 备注，全部可选；`criticality` 用下拉闭集；校验失败原地红条 + 已填内容原样带回
（`docs/user-guide/k8s-add-cluster-guide.md` 交互先例）；保存后 303 回详情页。

### 6.4 二级导航第 10 入口

`_project_nav_macro.html` 入口清单追加 `('cmdb', '资产台账')`（四字对齐现有九项命名风格）。
**同步改** `tests/test_server_web_project_entries.py` 的入口清单（宏注释声明两者一一对应）。
入口能力与其他九项一致走 `VIEW_REPORTS`（viewer 不断链）。

## 7. 集成点清单（逐个做 / 不做）

| 集成点 | 本版 | 理由 |
| --- | --- | --- |
| 二级导航入口 | **做**（P0） | 台账是项目级日常入口 |
| 首页总览 KPI「纳管资产」卡 | **做**（P1） | 兑现产品页「资产总览」样貌；只读一张 `count_for_project`，改动极小 |
| 首页项目构成条扩到六类 | 不做 | `overview._mix` 语义是"巡检对象构成"，六类全塞会把图挤爆；口径变化需单独评审 |
| 日报「资产清单」分区 | 不做 | 日报主视图已稳定；清单是台账场景，周报更适合，后续评估 |
| 告警分级联动 `criticality` | 不做 | 动告警口径必须按 AGENTS.md §4 第 4 条挂号 + 评审；无真实需求输入前不动 |
| 配置包携带 CMDB 元数据 | 不做 | 包格式是桌面端↔服务端共享契约（`core/project_bundle.py`），桌面端冻结期不动格式。后续可在服务端导出加**可选段**（桌面端导出的包永远不含该段，导入端缺段 = 不动台账，同 §2.6「键缺失 = 不许动」语义） |
| Excel / CSV 批量导入导出 | 不做（P2 评估） | 复用 `host_csv.py` 纯函数校验先例即可，但 MVP 手工量小，先验证台账本身的价值 |
| agent / SSH 凭据 / 巡检执行 / 调度 / 通知 | **零改动** | CMDB 是元数据层，不进采集、判定、报告、通知任何链路 |

## 8. 分阶段实施计划

| 阶段 | 内容 | 出口判据 |
| --- | --- | --- |
| **P0（MVP）** | Migration 25 + `dao/cmdb.py` + `cmdb_ledger.py`（注册表 / 同步 / 装配）+ `routes_cmdb.py` + 三个模板 + 二级导航入口 + 审计埋点 + 全部测试（§9） | 六类资产各建一条 → 同步 → 列表可见可筛；改元数据 / 建关系 / 删源表资产 → 悬空标记 → 清理；`pytest` 全绿；`smoke_server` 通过 |
| **P1** | 首页 KPI「纳管资产」卡；同类型多选批量编辑（环境 / 负责人 / 重要性）；inline SVG 关系拓扑（`web/overview.py::donut_geometry` 的"几何在服务端算好"模式） | 拓扑页离线渲染正确；批量编辑单事务 + 审计 |
| **P2** | Excel 导入导出；配置包可选段；`criticality` 告警联动（走挂号流程）；跨项目全局搜索（超管视角） | 各自单独设计评审 |

P0 刻意不含任何"读便利"以外的集成——台账先证明自己被用，再长手脚。

## 9. 测试策略（全部离线）

沿用本仓三条既有纪律：假连接注入（不连真实目标）、数据目录重定向（`tests/conftest.py`
autouse 夹具已兜住 `SETTINGS_DIR`）、无 Qt。

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_server_cmdb_dao.py` | CRUD / UPSERT 幂等 / `UNIQUE(scope, asset_type, asset_key)` 冲突中文报错；**scope 防线**：空 scope 什么都看不到、越权 `PermissionError`——通用守卫 `test_every_scoped_dao_function_puts_scope_first_without_default`（`pkgutil` 遍历 `iims_server/dao/`）对新模块**自动生效**，不写也会被扫到 |
| `tests/test_server_cmdb_ledger.py` | 类型注册表分派正确（host 用 ip、其余用 id）；同步幂等（两遍行数不变）；同步**不**覆盖已填元数据；源删除 → `assemble_rows` 现算 `dangling`；反向差集「未纳管」；同键复用（删主机再同 IP 加回 → 元数据保留）；host 环境仅首次预填、之后采集侧变更不回填 |
| `tests/test_server_web_cmdb.py` | 页面渲染（列表 / 详情 / 编辑）；权限矩阵（viewer 打不开 edit、operator 404 写路由、project_admin 全通）；CSRF 缺失 400；路由顺序（静态段先于动态段）；审计行凑齐 `user_id + ip`（对齐 `tests/test_server_audit_secrets.py` 口径）；关系自环 / 跨项目 to 资产被拒；JSON API 错误格式 `{"error": {...}}` |
| `tests/test_server_web_project_entries.py` | 入口清单改 10 项（与宏同步，宏注释已声明两者绑定） |

不做浏览器自动化（`docs/dev/browser-testing.md` 车道是 opt-in，本功能页面形态与既有
K8s / RocketMQ 页面同构，页面级测试用离线模板断言覆盖足够）。

## 10. 风险与开放问题

| # | 风险 / 问题 | 处置 |
| --- | --- | --- |
| 1 | **键形态分型**（host=ip、其余=id）写错会让同步静默错配 | 只许在 `cmdb_ledger.ASSET_TYPES` 一处实现 + `test_server_cmdb_ledger` 逐类钉住；设计文档 §3.2 显式列表 |
| 2 | **悬空累积**：用户从不清理，悬空行长期滞留 | 悬空可见（红字徽标）+ 清理一键化；不做自动清理（自动删用户数据违反本仓价值观） |
| 3 | **host 环境双处语义**（采集侧 vs 台账侧）让用户困惑"哪个是真的" | 一次性预填 + 两处互不回写写进表单提示文案；长期看采集侧 `environment` 是主机分类、台账侧是资产环境，用途不同 |
| 4 | **量级**：单项目数千行时全量装配 + 关键词过滤的延迟 | 现量级（单项目数百）无压力；真超了再上分页 + SQL 侧过滤（装配层接口已按 list-of-dict 收敛，改造成本局部） |
| 5 | 名称现算意味着列表页每次读六表 | 六次 `list_*` 都是项目级索引查询，单 worker 下可承受；不做缓存（缓存一致性成本 > 收益） |
| 6 | **开放**：审计要不要字段级 diff（旧值 / 新值） | 本版不做（无消费方）；要做时在 `cmdb.asset.update` 的 `detail_json` 里加 `before/after`，不需要新表 |
| 7 | **开放**：详情页要不要聚合该资产最新巡检结论 | 本版不做；P1 评估（六类检查结果表形态各异，装配成本不小） |
| 8 | **开放**：方案 C（原生资产类型）何时启动 | 等真实需求（网络设备 / 中间件登记）；`asset_type` CHECK 放宽 = 一条新迁移，A 不堵路 |
| 9 | **开放**：`cmdb_relation` 会不会长出传递闭包查询（A→B→C） | 列表级关系不做闭包；拓扑页也只画一跳；图查询是 P2+ 的事 |
