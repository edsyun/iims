# 数据库结构对比工具（**只对比、不执行**）设计

**日期**: 2026-09-20
**状态**: 设计（已逐节确认；待复核后转 writing-plans）
**模块路径**: `iims_server/db_tools/` + `iims_server/web/routes_db_tools.py`
**替代**: 同名草案。草案假设"服务端审核后一键执行变更"，已被 D1 否决；逐条差异见[附录 A](#附录-a与原草案的差异)。

---

## 0. 决策记录（逐条拍板）

| # | 决定 | 依据 |
| --- | --- | --- |
| **D1** | **只对比，不执行**。生成的 `.sql` 交给 DBA 人工执行；服务端**没有任何修改外部库的代码路径** | 用户拍板。这一条把草案里的全部不可逆风险（DDL 隐式提交不可回滚、`SET FOREIGN_KEY_CHECKS=0`、用字符串过滤拦危险 SQL、威胁模型抬高）整类去掉 |
| **D2** | 输入**只直连数据库**，复用 `db_instance` 里已有的 MySQL 实例；**不新建连接表、不做文件上传** | 用户拍板。`db_instance` 已是"怎么连数据库"的唯一权威（AGENTS §3 跨切约定 1） |
| **D3** | 生成的 `.sql` 落到 `reports/<slug>/`，并给它一个列表入口 | 用户拍板。零新目录 ⇒ 不动 `storage.apply(layout)`（AGENTS §2 第 8 条） |
| **D4** | 读口径 `VIEW_REPORTS`；落盘口径 `POST + CSRF + EDIT_PROJECT` | 用户拍板。落盘是一次项目级写入，仓库里 GET 不带 CSRF（周报能用 GET 是因为它**按需生成不落盘**） |
| **D5** | MVP **只比表**：列 + 索引 + 外键 + 表选项 | 用户拍板。实测依据见 §1 |
| **D6** | 差异**严格默认 + 可勾选忽略**（注释 / AUTO_INCREMENT 起点 / 字符集排序规则），**被忽略的项仍然可见** | 用户拍板。对应"口径差异必须写进报告，不要抹平"（AGENTS §4 第 6 条） |
| **D7** | **同步 + 纯函数核心**：零新表、零迁移、零后台线程 | 用户拍板。实测规模见 §1；异步那套（新表/迁移/DAO/scope 守卫/worker 自开连接/进度状态机）的收益只在"真的很慢"时才兑现 |
| **D8** | 「新建表」用源库 `SHOW CREATE TABLE` **逐字复制** | 信息模式重建会丢分区、生成列、索引细节；头部单列"新建表 N 张"让其显眼 |
| **D9** | 忽略开关记进 URL 查询串（对比是 GET，可刷新可分享） | 与 D4 同源 |
| **D10** | 对比结果**不导出** Excel/HTML 报告 | YAGNI；真需要时复用 `iims_server/reporter/` 与报告预览那一套 |

---

## 1. 现状（读码 / 实测确认过的）

写这份设计前逐条核对过的事实。**这些是设计的地基，改了就要回来改这份文档。**

| # | 事实 | 出处 |
| --- | --- | --- |
| 1 | 服务端已有数据库实例：`db_instance`（`id` / `project_id`=**slug** / `name` / `system` / `kind` / `host` / `port` / `username` / `password_enc`(TEXT) / `database` / `timeout_seconds` / `enabled` / `note`），密文走 `secretstore`（AAD = `record_aad(record_id=行主键, project_id=slug)`） | `iims_server/migrations.py` 的 `_M0002_PROJECTS`；`iims_server/dao/instances.py` |
| 2 | 该 DAO **刻意不提供**"顺手解密"的读接口，解密只在执行器需要连库那一刻发生 | `dao/instances.py` 模块 docstring 第 6 条 |
| 3 | 支持三种 `kind`：`mysql` / `redis` / `doris`；只有 MySQL 协议侧有 `information_schema` | `iims/core/db_models.py` |
| 4 | 唯一已有的连库实现是 `core/db_checkers._open_mysql(instance, _connect)`（**私有**，延迟导入 `pymysql`，抛中文 `DbDriverMissingError`，且已支持 `_connect` 注入） | `iims/core/db_checkers.py:88` |
| 5 | 已装 PyMySQL 2.2.8，其 `DEFAULT_CHARSET = utf8mb4` ⇒ 读含中文/emoji 的列注释没问题（连库函数**不显式传 charset**，本设计不改它） | `pymysql.connections.DEFAULT_CHARSET` |
| 6 | 报告目录 = `<数据目录>/reports`，项目内 = `reports/<slug>/`；`paths.reports_dir()` 按**调用时**读环境变量 | `iims_server/paths.py` |
| 7 | 历史报告列表**只** `glob("*.html")` 且要求 `report_date_of()` 认得出日期 ⇒ 放进去的 `.sql` 不会被它列出来 | `web/routes_inspection.py::list_archived_reports` |
| 8 | 归档报告下载口 `GET /projects/{id}/reports/{filename}` **没有扩展名白名单**，只做包含性校验，且媒体类型写死 `text/html`、审计动作是 `download_report` | `web/routes_inspection.py::download_archived_report` |
| 9 | 包含性校验 `_contained_report_file()` 是**私有**函数，自己的 docstring 写着"安全逻辑绝不复制"；只有 `routes_inspection` 内部两处调用，**没有任何测试直接 import 它**（只在两处 docstring 里被提到） | `web/routes_inspection.py:340`；`tests/test_server_report_preview.py:236`（docstring） |
| 10 | 项目级路由的路径参数**必须**叫 `project_id`：`deps.require_project` 只从 `request.path_params` 取，取不到抛中文 `RuntimeError`（→500）。裸前缀路由（如 `/api/monitoring/*`）当初就是这么全挂的 | `web/deps.py::require_project`；`docs/dev/architecture.md` §3 |
| 11 | 全仓路由只有 GET / POST（39 / 38），**零 PUT/DELETE**：服务端渲染表单 + CSRF token 走 POST | `grep '@router\.' iims_server/web/routes_*.py` |
| 12 | 能力就那些，**没有** `VIEW_PROJECT`；项目级只有 `EDIT_PROJECT` / `CONFIGURE_SCHEDULE` / `RUN_INSPECTION` / `VIEW_REPORTS` / `SHARE_REPORTS` | `iims_server/rbac.py` |
| 13 | `ROLE_CAPABILITIES` 被**精确集合相等**断言钉死 ⇒ 本设计刻意**不加新能力** | `tests/test_server_rbac.py` |
| 14 | 迁移是 `migrations.py` 里的 `Migration(version, name, script)` 元组 + `_wrap()`（自带 BEGIN/COMMIT + 版本登记），**只在末尾追加**；当前最新 v11；仓库里**没有** `migrations/` 目录 | `iims_server/migrations.py` |
| 15 | 审计动作必须同时登记中文标签，且守卫**两个方向**都扫（没标签 / 有孤儿） | `dao/audit.py::ACTION_LABELS`；`tests/test_server_audit_labels.py` |
| 16 | `reports/<slug>/` 里同名即覆盖（`report_filename()` 只带日期）——那是报告"同日重跑覆盖"的语义 | `core/report.py::report_filename`；`executor._write_report` |
| 17 | `docs/exports/ddl/` 有 21 份**真实** DDL dump（`dfr_ddl_dev@20260920.sql` 合并版 1.6MB + 20 份单库版），合并版共 **737 个对象全是 `CREATE TABLE`**（`CREATE VIEW` 0 个）；38 处 `CREATE DATABASE … DEFAULT COLLATE general_ci;` 缺 `utf8mb4_` 前缀，是**无效 SQL**；文件头却写"包含视图、存储过程、触发器" | 实测：`grep -cE '^CREATE TABLE'` / `grep -c 'CREATE VIEW'` |
| 18 | 表列可以带**逐列**字符集/排序规则（`varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin`），而表默认是 `utf8mb4_general_ci` | 同上 dump |
| 19 | `deps.require_project` 对"能力不足"与"项目不存在"给同一个 404（无存在性 oracle） | `web/deps.py::require_project` |
| 20 | Jinja2 环境 `autoescape=jinja2.select_autoescape()` ⇒ `.html` 模板默认转义 | `web/rendering.py`；Starlette 1.6 `Jinja2Templates.__init__` |

**第 17 条的教训直接写进口径**：那批 dump 头部宣称的东西实际一个都没有。所以本工具对"某维度没采到 / 不支持"必须**如实说**，绝不能让它长得像"没有差异"（AGENTS §4 第 2/3 条）。

---

## 2. 范围与明确不做

### 2.1 做

在项目页上：挑两个 **MySQL** 库（同实例或跨实例）→ 抓结构快照 → 按开关算差异 → 页面展示（含"需人工处理"清单）→ 生成 `.sql` → 落盘 `reports/<slug>/` → 列表 + 下载。

### 2.2 明确不做（YAGNI，防止后来者"顺手加上"）

| 不做 | 理由 |
| --- | --- |
| **执行任何变更**（草案的 `executor.py`、审核状态机、`SET FOREIGN_KEY_CHECKS=0`、危险 SQL 黑名单） | D1。本功能不含写外部库的代码路径，spec 里显式声明 |
| 新建 `db_connections` 表 / 第二套凭据 / `label_encrypted` 列 | D2；`db_instance` 已是唯一权威，两套必然漂移 |
| 上传 `.sql` 文件对比 | D2 |
| 缓存"发现到的库"（草案的 `db_databases` 表） | 派生状态**现算**，避免"落盘那份与现查那份分叉"（主机 `over_threshold` 的同一条决定） |
| 对比记录落库（草案的 `db_schema_changes` 表及其 7 个 status） | 零迁移；谁在何时比了哪两个库、生成了什么文件，由 `audit_log` 回答 |
| Redis / Doris | 只有 MySQL 协议侧有 `information_schema`（事实 3） |
| 视图 / 存储过程 / 函数 / 触发器 / 事件 | D5。且在真实 dump 里一个都没有（事实 17），需求未证实 |
| 分区重定义、生成列表达式变更、主键列类型变更、列顺序调整 | **只提示不生成**（§6.3）。这些要么需要重建表，要么风险与本工具的"只读助手"定位不符 |
| 数据行比对 / 数据同步 / 备份恢复 / 在线 SQL 查询器 | 与本需求无关；草案的"后续扩展"一节整节删除 |
| 异步任务 + 进度条 + 轮询 | D7；实测规模（20 库 / 737 表）一次批量查询就够 |
| Excel / HTML 差异报告导出 | D10 |

---

## 3. 架构与模块

```
iims_server/db_tools/                # 新子包（不 import Qt；同步 pyproject 的 packages）
├── __init__.py                      # 对外 API 再导出
├── models.py                        # 快照 / 差异数据类（**不对应表**，故不放进 iims_server/models.py）
├── snapshot.py                      # 唯一碰网络：连库 → Snapshot（_connect 可注入）
├── diff.py                          # 纯函数：diff(source, target, *, ignore) -> SchemaDiff
├── sqlgen.py                        # 纯函数：render_sql(diff, meta) -> str
└── artifacts.py                     # 落盘 / 命名 / 列举（路径按调用时取 paths.reports_dir()）

iims_server/web/routes_db_tools.py    # 本功能全部路由
iims_server/web/templates/db_tools.html
```

**分工铁律**（可直接写进用例）：

1. `snapshot.py` 是**唯一**碰网络/驱动的模块；
2. `diff.py` / `sqlgen.py` 是**纯函数**，不碰网络、不碰文件、不碰 SQLite——所以"差异算得对不对"可以用快照字面量穷尽测；
3. `artifacts.py` 是唯一碰文件系统的模块，且路径**按调用时**取（AGENTS §2 第 5 条）；
4. 路由层只做：取实例 → 解密口令 → 抓快照 → 算差异 → 渲染 / 落盘。

数据类**不放** `iims_server/models.py`：那个模块的语义是"与表一一对应"（`DbInstance` / `HostAsset`…），而快照与差异**不对应任何表**。

### 3.1 对既有代码的两处小改动

| 改动 | 为什么必须改 |
| --- | --- |
| `core/db_checkers._open_mysql(instance, _connect)` → 公开为 `open_mysql_connection(instance, _connect=None)`，加进 `__all__` | 服务端要连远端库，必须复用**唯一**那份连库实现（延迟导入驱动、中文 `DbDriverMissingError`、`_connect` 注入），而不是在 `db_tools` 里重写一份 `pymysql.connect`。它本来就长成可注入的形状 |
| `web/routes_inspection._contained_report_file` → 提升为 `paths.contained_report_file(rel_path)`，`routes_inspection` 两处调用点改 import | 下载 `.sql` 要用**同一份**包含性校验。它自己的 docstring 写着"安全逻辑绝不复制"（事实 9），所以只能提升、不能新写。已确认没有测试直接 import 这个私有名（事实 9），只是两处 docstring 提到它——那两处 docstring 一并更新 |

两处都是"改到就顺手修"，不是无关重构；无行为变化，既有用例即回归。

---

## 4. 数据来源（SQL 与规模）

### 4.1 库列表

一条 `information_schema.SCHEMATA`，过滤 `information_schema` / `performance_schema` / `mysql` / `sys` + 请求方的前缀（`?prefix=dfrhn_`）。**不缓存、不落库**，每次现查。

### 4.2 结构快照：每个库 4 条批量查询

全部 `WHERE TABLE_SCHEMA = %s` 一次拿全库，**不是**逐表查。

| 维度 | 来源 | 取的列 |
| --- | --- | --- |
| 表选项 | `information_schema.TABLES` | `TABLE_NAME` / `ENGINE` / `TABLE_COLLATION` / `TABLE_COMMENT` / `AUTO_INCREMENT` / `CREATE_OPTIONS`（含 `partitioned`）、`TABLE_TYPE='BASE TABLE'` |
| 列 | `information_schema.COLUMNS` | `COLUMN_NAME` / `ORDINAL_POSITION` / **`COLUMN_TYPE`**（含 `unsigned` / 长度 / 枚举值，**不用** `DATA_TYPE`）/ `IS_NULLABLE` / `COLUMN_DEFAULT` / `EXTRA` / `COLUMN_COMMENT` / `CHARACTER_SET_NAME` / `COLLATION_NAME` / `GENERATION_EXPRESSION` |
| 索引 | `information_schema.STATISTICS` | `INDEX_NAME` / `NON_UNIQUE` / `SEQ_IN_INDEX` / `COLUMN_NAME` / `SUB_PART` / `INDEX_TYPE` / `COLLATION`（列升降序） |
| 外键 | `information_schema.KEY_COLUMN_USAGE`（`REFERENCED_TABLE_NAME IS NOT NULL`）+ `information_schema.REFERENTIAL_CONSTRAINTS` | 约束名 / 列序 / 引用表列 / `UPDATE_RULE` / `DELETE_RULE` |

`SHOW CREATE TABLE` **不参与对比**，且**只在需要时按表调用**：仅对 `only_in_source`（要新建的表）里那些表，由 `snapshot.read_create_table()` 抓成文本后作为**入参**交给 `sqlgen.render_sql(diff, meta, create_sql={表名: DDL})`。这样"取 DDL"仍归 `snapshot.py`（唯一碰网络的模块），而 `sqlgen` 保持纯函数；某张表抓不到时 `create_sql` 里就没有它 → §10 的降级分支。

### 4.3 版本兼容的**单向降级**（不许静默）

| 维度 | 需要 | 探测不到时 |
| --- | --- | --- |
| 生成列 `GENERATION_EXPRESSION` | MySQL 5.7+ | 该维度标"该实例不支持生成列对比" → 进 `Snapshot.notes` → 结果页显示；**不当成"没有生成列"** |
| 函数索引 `STATISTICS.EXPRESSION` | MySQL 8.0.13+ | 同上（本设计的索引对比按 `COLUMN_NAME` + `SUB_PART` 建模型，函数索引天然归入"不支持"提示） |

探测方式：查 `information_schema.COLUMNS` 自身是否含该列名。降级只影响该维度，其余维度照常对比（AGENTS §4 第 2 条）。

### 4.4 连接

- 复用 `open_mysql_connection(instance, _connect=None)`；`instance` 由 `db_instance` 行 + **解密后**的口令构造出 core `DbInstance`；
- **不 `USE` 具体库**（只查 `information_schema` + 显式 schema 名）；
- 源与目标在**同一个 `db_instance`**（最常见的"同实例两个库"）时**只连一次**；
- 每次快照结束即关连接（`finally`）。

### 4.5 规模依据（为什么不异步）

`docs/exports/ddl/` 实测：20 库 / **737 张表**，最大的单库 72 张表。每库 4 条批量查询 ⇒ 单个库的对比是"个位数查询"。同步做，**只有实测到超时才谈异步**（D7）。

---

## 5. 差异模型与口径

### 5.1 快照（`models.py`）

```python
@dataclass(frozen=True)
class Column:
    name: str
    column_type: str          # information_schema.COLUMNS.COLUMN_TYPE（不是 DATA_TYPE）
    nullable: bool
    default: str | None       # 保留 NULL 与 'NULL' 的区别
    extra: str                # auto_increment / on update CURRENT_TIMESTAMP / VIRTUAL GENERATED …
    comment: str
    charset: str | None
    collation: str | None
    generation_expression: str | None = None   # None = 不是生成列**或**该实例读不到该维度
                                               # （§4.3 降级；降级事实在 Snapshot.notes）

    @property
    def is_generated(self) -> bool:
        """只认真正的生成列标记（`VIRTUAL GENERATED` / `STORED GENERATED`）。

        刻意**不**用"`EXTRA` 里含 GENERATED 子串"：MySQL 8 会给表达式默认值列加
        `DEFAULT_GENERATED`（`DEFAULT CURRENT_TIMESTAMP` 就属此类），那是**普通列**。
        误判不会报错，只会把普通列当成生成列、在脚本里静默漏掉它的 MODIFY。
        """

    @property
    def extra_normalized(self) -> str:
        """剥掉 MySQL 8 的内部标记 `DEFAULT_GENERATED` 后的 `EXTRA`。

        比较与生成都用它：那是"表达式默认值"的内部记账，不是结构差异（5.7 的同一列没有它）。
        **归一规则只此一份**，`diff` 与 `sqlgen` 都不要各写一遍。
        """

@dataclass(frozen=True)
class IndexPart:
    column: str | None
    sub_part: int | None = None      # 前缀长度，KEY(CODE(20))
    descending: bool = False         # STATISTICS.COLLATION == 'D'

@dataclass(frozen=True)
class Index:
    name: str
    unique: bool
    index_type: str           # BTREE / FULLTEXT / SPATIAL / HASH
    parts: tuple[IndexPart, ...]

@dataclass(frozen=True)
class ForeignKey:
    name: str
    columns: tuple[str, ...]
    ref_table: str
    ref_columns: tuple[str, ...]
    on_delete: str            # CASCADE / RESTRICT / SET NULL / NO ACTION
    on_update: str

@dataclass(frozen=True)
class Table:
    name: str
    engine: str | None
    collation: str | None     # 表默认排序规则
    comment: str
    auto_increment: int | None
    partitioned: bool
    columns: tuple[Column, ...]        # 保序（ORDINAL_POSITION）
    indexes: tuple[Index, ...]
    fks: tuple[ForeignKey, ...]

@dataclass(frozen=True)
class Snapshot:
    database: str
    default_charset: str | None
    default_collation: str | None
    tables: tuple[Table, ...]
    notes: tuple[str, ...] = ()   # 降级说明（§4.3），逐字渲染到结果页

    def table(self, name: str) -> Table | None:
        """按名取表；未命中返回 ``None``（线性扫描，单库几十~几百张表够用）。"""
```

### 5.2 差异（`diff.py` 的输出）

```python
@dataclass(frozen=True)
class FieldChange:
    field: str                # 'column_type' / 'nullable' / 'delete_rule' / 'engine' …
    source: str | None        # 源库值（None 渲染成「无」）
    target: str | None        # 目标库值

@dataclass(frozen=True)
class ColumnDiff:
    name: str
    kind: str                 # 'added'（源有目标无） / 'changed'（两边都有但有差异）
                              # 注意**没有** 'removed'：删除列一律进 manual（§6.3）
    changes: tuple[FieldChange, ...]

@dataclass(frozen=True)
class IndexDiff:
    name: str
    kind: str                 # 'added' / 'removed' / 'changed'
    changes: tuple[FieldChange, ...]

@dataclass(frozen=True)
class FkDiff:
    name: str
    kind: str
    changes: tuple[FieldChange, ...]

@dataclass(frozen=True)
class TableDiff:
    name: str
    option_changes: tuple[FieldChange, ...]   # 表级：engine / collation / comment / auto_increment
    column_diffs: tuple[ColumnDiff, ...]
    index_diffs: tuple[IndexDiff, ...]
    fk_diffs: tuple[FkDiff, ...]

@dataclass(frozen=True)
class ManualItem:
    """**不生成 SQL** 的差异：只提示人工处理（§6.3）。"""
    table: str                # 表名；库级差异用空串（页面上渲染成「（库级）」）
    kind: str                 # 'table_only_in_target' / 'column_only_in_target' /
                              # 'column_order' / 'partition' / 'generated_column' /
                              # 'pk_type' / 'database_default'
    detail: str

@dataclass(frozen=True)
class IgnoredItem:
    """被开关忽略的差异：**从 changed/manual 移过来，不丢弃**（§5.4 第 2 条）。"""
    table: str
    where: str                # 人类可读位置：'表选项' / '列 `NAME`' / '索引 `idx`' / '外键 `fk`'
    field: str                # 'comment' / 'auto_increment' / 'collation' / 'charset' …
    source: str | None
    target: str | None

@dataclass(frozen=True)
class SchemaDiff:
    source_db: str
    target_db: str
    only_in_source: tuple[str, ...]     # 源有目标无的表
    only_in_target: tuple[str, ...]     # 目标有源无的表
    changed: tuple[TableDiff, ...]
    manual: tuple[ManualItem, ...]      # 「需人工处理 N 项」
    ignored: tuple[IgnoredItem, ...]    # 被开关忽略的差异（**仍然可见**）
    notes: tuple[str, ...]              # 快照的降级说明
    counts: dict[str, int]              # tables_scanned / tables_changed / tables_created /
                                        # tables_only_in_target / manual / ignored
```

> **哈希性口径**：`Snapshot` 需要**值语义 + 可哈希**（`diff` 用 `==` 比，可能还要进 `set`），所以它的字段全是不可变标量或元组；`SchemaDiff` **刻意不可哈希**（`counts` 是 `dict`），它只被渲染与消费、不进 `set`。两条口径并存是有意的——别为了"统一"把 `counts` 改成元组，也别往 `Snapshot` 里加可变容器（`tests/test_db_tools_models.py` 钉住了这一点）。

### 5.3 方向语义（最容易出事的地方）

**以「源」为基准，去改「目标」。** 页面上两栏的标题固定写成「基准库（源）」与「待改库（目标）」，结果区顶部有一行**方向横幅**：`把 <目标> 改成 <源> 的样子`。脚本头部逐字重复这条。草案里"以 A 为源、B 为目标"这种字母说法就是选反的温床。

### 5.4 忽略开关（D6）

```python
@dataclass(frozen=True)
class IgnoreOptions:
    comments: bool = False        # 表注释 + 列注释
    auto_increment: bool = False  # AUTO_INCREMENT 当前起点
    charset: bool = False         # 表默认排序规则 + 列字符集/排序规则
```

三条硬要求：

1. **字段级粒度**：忽略的是"字段"（如只忽略 `comment`），同一列的其他差异照常报；
2. **被忽略的项不消失**：移进 `SchemaDiff.ignored`（保留源值/目标值），页面上单列一块「已忽略 N 项」可展开；脚本头部注明本次忽略了哪几类；
3. **同一份 `SchemaDiff` 既渲染页面又渲染脚本**：忽略逻辑只有一处实现，不允许"页面显示 X、脚本生成 Y"（这正是主机侧删掉 `over_threshold` 的同一条理由）。

### 5.5 从不读取的字段

`TABLE_ROWS` / 数据量 / 索引基数 / 统计信息 / 自增"下一个值"以外的统计量——一个都不读，避免"数据不同"被误报成"结构不同"。

---

## 6. SQL 生成规则（`sqlgen.py`）

### 6.1 脚本头部（固定格式）

```sql
-- IIMS 数据库结构变更脚本 —— 本脚本由 IIMS 生成，但**不由 IIMS 执行**
-- 项目：<项目名>
-- 基准库（源）：<连接名> / <库名>
-- 待改库（目标）：<连接名> / <库名>
-- 生成时间：<本地时间带时区偏移>
-- 方向：把「待改库」改成「基准库」的样子
-- 忽略项：<无 / 注释 / AUTO_INCREMENT 起点 / 字符集排序规则，逗号分隔>
-- 待人工处理：N 项（见文件末尾清单）
-- 本脚本不含 DROP TABLE / DROP COLUMN / TRUNCATE / SET FOREIGN_KEY_CHECKS=0 / CONVERT TO CHARACTER SET
```

### 6.2 生成规则

> **本设计的核心不变量：`SchemaDiff.changed`、`only_in_source`、`only_in_target` 里的每一条都会生成 SQL；凡是**不生成**的差异，一律在 `manual` 里。**
> 这条把"页面上列了什么"与"脚本里生成了什么"锁成同一份事实，也让"某类差异不生成"只有一处实现（`diff.py`），`sqlgen.py` 只消费结果——不存在"生成器绕过清单"的可能。判定规则见本节末。

| 差异 | 生成的 SQL |
| --- | --- |
| 源有目标无的表 | `CREATE TABLE` —— **逐字取源库 `SHOW CREATE TABLE`**（D8） |
| 目标有源无的表 | **不生成** `DROP`；进 `manual` |
| 列新增 | `ALTER TABLE t ADD COLUMN <完整定义>` + `FIRST` / `AFTER <源库前一列>`（对齐位置） |
| 列删除 | **不生成** `DROP COLUMN`；进 `manual` |
| 列类型 / 可空 / 默认值 / `EXTRA` / 注释 / 字符集排序规则变更 | **一条** `ALTER TABLE t MODIFY COLUMN <源库完整定义>`（合并成一条：多条 MODIFY 会互相覆盖，且合并后注释变更不会被漏掉） |
| 索引新增 | `ALTER TABLE t ADD PRIMARY KEY … / ADD UNIQUE KEY … / ADD INDEX … / ADD FULLTEXT … / ADD SPATIAL …`（按 `index_type` 与唯一性选关键字；含前缀长度与 `DESC`） |
| 索引删除 | `ALTER TABLE t DROP INDEX name`；主键用 `DROP PRIMARY KEY` |
| 索引变更 | 同一条 `ALTER TABLE` 里 `DROP INDEX … , ADD …` |
| 外键新增 | `ALTER TABLE t ADD CONSTRAINT name FOREIGN KEY (…) REFERENCES … (…) ON DELETE … ON UPDATE …` |
| 外键删除 | `ALTER TABLE t DROP FOREIGN KEY name` |
| 外键动作 / 列变更 | 同一条 `ALTER TABLE` 里 `DROP FOREIGN KEY … , ADD CONSTRAINT …` |
| 表引擎变更 | `ALTER TABLE t ENGINE=InnoDB` |
| 表**默认**字符集/排序规则变更 | `ALTER TABLE t DEFAULT CHARACTER SET x COLLATE y` |
| 表注释变更 | `ALTER TABLE t COMMENT='…'`（转义单引号） |
| `AUTO_INCREMENT` 起点（**未忽略**时） | `ALTER TABLE t AUTO_INCREMENT=N` |

**两条"整列进 `manual`、连一条 `MODIFY` 都不生成"的例外**：

1. **主键列的类型变更**（`column_type` 不同且该列在主键里）→ `ManualItem(kind='pk_type')`，该列**不出现在** `changed`；
2. **生成列（`EXTRA` 含 `VIRTUAL GENERATED` / `STORED GENERATED`）的定义变更** → `ManualItem(kind='generated_column')`，同样不进 `changed`。

两条例外都放在 `diff.py` 判定，理由见本节开头的不变量：如果让它们同时出现在 `changed` 与 `manual` 里，"页面列了但脚本没有"就成了常态，DBA 每次都要逐条核对。（主键列的**其它**变更——注释、默认值等——照常生成 `MODIFY`，只有 `column_type` 这一项会触发整列下沉。）

### 6.3 只提示、不生成（`manual` 清单）

| 差异 | `kind` | 为什么 |
| --- | --- | --- |
| 目标独有的表 | `table_only_in_target` | 删表不可逆（该表同时出现在 `only_in_target`，页面单列） |
| 目标多出的列 | `column_only_in_target` | 删列丢数据、不可逆 |
| 列顺序不同（列的**集合**相同、**次序**不同） | `column_order` | 改列序要重建表 |
| 分区定义不同 | `partition` | 分区维护要重建/`ALTER TABLE … PARTITION`，语义复杂 |
| 生成列表达式不同 | `generated_column` | 需要 `DROP`+`ADD` 或重建 |
| 主键列类型变更 | `pk_type` | 值域/数据风险最高的一类 |
| 两库**默认**字符集/排序规则不同 | `database_default` | 要改得用 `ALTER DATABASE`，与本脚本"只改表"的定位不同，交人工决定 |

页面上这一节标题固定为「**需人工处理 N 项**」，每条给出"表 / 类型 / 说明"，并同样写进脚本结尾注释——**不生成 ≠ 不告诉你**。

### 6.4 三条刻意不生成（写进 spec 与脚本头，防止被"优化"回来）

1. **不生成 `CONVERT TO CHARACTER SET`**：那会重写整表数据。表默认值用 `DEFAULT CHARACTER SET`，已有列的排序规则差异逐列 `MODIFY COLUMN` 表达——DBA 能看到每一条的代价。
2. **不生成 `SET FOREIGN_KEY_CHECKS=0`**：那是让本该失败的变更**静默成功**。改为语句排序（§6.5）+ 头部提示；真遇阻碍由 DBA 判断。
3. **不生成 `DROP TABLE` / `DROP COLUMN` / `TRUNCATE` / `DELETE` / `UPDATE`**（`DROP INDEX` / `DROP FOREIGN KEY` 生成——可逆、无数据损失）。

> 草案用"脚本里禁 `DROP TABLE`/`TRUNCATE`/`DELETE`/`UPDATE`"的**字符串过滤**来兜安全，而脚本又允许用户**自由编辑**——那种过滤形同虚设，且给假的安全感。本设计从**生成侧**就不产生这些语句，不存在"过滤被绕过"。

### 6.5 语句顺序（稳定、可测）

1. `CREATE TABLE`（按**引用拓扑序**：被引用的先建）
2. 表选项
3. 列变更（`MODIFY` / `ADD`）
4. **外键 `DROP FOREIGN KEY`**（必须先于第 5 步）
5. 索引（`DROP` 在前、`ADD` 在后）
6. **外键 `ADD CONSTRAINT`**（排在索引 `ADD` 之后）
7. `AUTO_INCREMENT` 起点

> **实施回修（2026-09-20，见计划《回修 14》提交 `67551fa`）**：原第 4/5 条把索引放在外键之前，
> 但 MySQL 会**拒绝 `DROP INDEX` 掉一个仍被外键需要的索引**（ERROR 1553
> `Cannot drop index …: needed in a foreign key constraint`）；DDL 非事务、脚本头部又刻意不生成
> `SET FOREIGN_KEY_CHECKS=0`，顺序反了就是一份**执行到一半**的脚本且没有逃生口。故拆成
> 「FK DROP → 索引 DROP/ADD → FK ADD」：先把外键拆掉再动索引；索引先建好，外键才有索引可用。

拓扑排序只在"新建表"之间做；**有环**（互相引用）时退化为按名字典序，并在脚本里插一条注释提醒"DBA 若遇外键阻碍请调整顺序"——不假装排序一定正确。

---

## 7. 路由、页面、权限、审计

### 7.1 路由

| 方法 | 路径 | 能力 | 说明 |
| --- | --- | --- | --- |
| GET | `/projects/{project_id}/db-tools` | `VIEW_REPORTS` | 对比页（含"已保存脚本"区块） |
| GET | `/projects/{project_id}/db-tools/databases` | `VIEW_REPORTS` | 某实例可见库（JSON：`{ok, databases: [...], reason}`），供下拉 |
| GET | `/projects/{project_id}/db-tools/compare` | `VIEW_REPORTS` | 执行对比并渲染结果（**只读**；查询串：`source` / `target` / `prefix` / 三个开关） |
| POST | `/projects/{project_id}/db-tools/scripts` | `EDIT_PROJECT` + CSRF | 按同样参数**重新对比**并落盘 `.sql`，303 回对比页 |
| GET | `/projects/{project_id}/db-tools/scripts/{filename}` | `VIEW_REPORTS` | 下载已存脚本 |

- 路径参数逐字 `project_id`（事实 10）；前缀全部落在 `/projects/{project_id}/db-tools/…` 下，**没有**裸前缀路由；
- 已核对全仓路由表：第二段全是静态段（`instances`/`monitoring`/`reports`/`targets`/`webhook`/…），`db-tools` **不会**被任何通配吞掉，**不需要**在 `app.py` 里插到特定位置（只需 `include_router`）；
- 对比用 **GET**：只读、可刷新、可分享（D9）；唯一的写动作（落盘）是 **POST + CSRF**；
- **落盘时重新对比，不接受客户端回传的 SQL**：否则"把任意 SQL 写进项目目录"就成了用户可控输入。服务端重算一次的成本可以忽略（§4.5）。

### 7.2 页面（一个页面，两个区块；不新开页面）

入口：`project_detail.html` 加一张卡片（与「主机巡检」卡片并列）。

**区块 1「结构对比」**

- 源：实例下拉（只列 `kind='mysql'` 且 `enabled` 的）+ 库下拉（`?prefix=` 过滤）+ 目标：同样一组
- 三个忽略开关（D6）+「开始对比」
- 结果区：方向横幅 → 计数概览（扫描 N 表 / 差异 M 表 / 新建 X / 待人工 Y / 已忽略 Z）→「仅源有」/「仅目标有」→ 逐表差异（可展开：表选项 / 列 / 索引 / 外键，逐条"源值 → 目标值"）→ **「需人工处理 N 项」** → `notes` → 变更脚本预览（`<pre>` + `{{ }}` 自动转义）→「保存到报告目录」

**区块 2「已保存的变更脚本」**

`reports/<slug>/*.sql` 按文件名倒序（时间戳在名字里），每行：文件名 / 大小 / 下载链接。

### 7.3 审计

必须同时补 `audit_dao.ACTION_LABELS` 的中文标签（事实 15，守卫两个方向都扫）。

| action | 触发 | `detail`（**绝不含口令/密文**） |
| --- | --- | --- |
| `compare_db_schema` | 每次对比 | 源/目标的 `instance_id` + 库名 + 三个开关 + `counts` + `notes` 条数 |
| `save_db_schema_script` | 落盘 | 同上 + `filename` + 语句条数 |
| `download_db_schema_script` | 下载 | `filename` |

- 三条都带 `project_id` + `user_id` + `ip`（既有口径：带 `project_id` 的审计行必须凑齐 user_id 与 ip）；
- `list_databases`（下拉的 JSON）**不写审计**：它是页面的从属请求，一次对比会产生多次，而且它什么都没改。这条写进 spec 是为了说明"不是漏写"。

---

## 8. 落盘与下载

- **目录**：`<数据目录>/reports/<slug>/`（既有路径持有者，**不改** `storage.apply`）
- **命名**：`<项目名>_变更脚本_<源库>_to_<目标库>_<YYYY-MM-DD_HHMMSS>.sql`
  - 各片段过 `core.report.safe_name_component()`；库名再限 `[A-Za-z0-9_$]`（MySQL 库名字符集），过滤后为空则回退成 `db`
  - **带时分秒**：报告那套"同日覆盖"语义在这里是**错的**——覆盖会静默销毁 DBA 已经下载过的脚本（事实 16）
- **写入**：先写临时名再 `Path.replace()`（照 `executor._write_report` 的做法），失败不留半个文件
- **下载**：`media_type="application/sql; charset=utf-8"`，`Content-Disposition: attachment` + RFC 5987 中文名（**必须**拆成 `filename=` 与 `filename*=` 两段——既有踩坑注释：连写时空引号会把 f-string 截断，中文名静默退化成 ASCII 兜底）
- **不提供 inline 预览**：脚本不是 HTML 报告，不给第二个渲染面，也不复用 `inline_report_headers()`
- **路径校验**：一律走提升后的 `paths.contained_report_file()`
- **列表**：只 `glob("*.sql")`；与历史报告（只 `glob("*.html")`，事实 7）互不干扰

---

## 9. 安全口径

1. **只读**：本功能只发 `SELECT` / `SHOW`；`SHOW CREATE TABLE` 只在生成"新建表"语句时用。**代码里不存在任何修改外部库的路径**（D1）——这是本设计最重要的安全性质，spec 显式声明。
2. **口令只在内存**：照 `dao/instances.py` 的既定口径，连库那一刻才 `secretstore.decrypt_secret(...)`；明文不进日志、不进审计、不进模板、不进异常文本。`db_instance` 的读接口继续只返回 `password_enc`（事实 2）。
3. **错误文本收敛**：连接失败的中文原因不回显口令/DSN（复用 `db_checkers._describe_error` 的收敛风格）。
4. **DDL 一律按文本转义渲染**（事实 20：`.html` 模板 autoescape 已开），**绝不 `|safe`**。DDL 含生产库的表名/列名/注释。
5. **路径**：下载走 `paths.contained_report_file()`（提升后唯一一份实现）。
6. **项目隔离**：实例一律从 `scope` 过滤后的 `db_instance` 取；跨项目 id → 404（与既有口径一致，无存在性 oracle，事实 19）。
7. **不引入新秘密、不动密钥文件**：`.sql` 是文本，落进既有的 `reports/`，备份/搬迁口径不变（这是 D3 选它而不是新目录的附带收益）。
8. **威胁模型不变**：本功能不扩大"拿到服务器 root 的人能做什么"——他能做的破坏远大于看几个 schema；而且它**没有写权限路径**。这一点要写进 spec，避免评审时被当成新的高危面。

---

## 10. 错误处理与降级

| 情况 | 处理 |
| --- | --- |
| 实例不可达 / 认证失败 | 中文原因，对比不产出（**不是 500**，也不产出半份结果） |
| 缺少库可见性 | 如实说"该账号看不到这些库"，并给出需要的最低权限（`information_schema` 可见性 + 目标库 `SELECT`） |
| 某一维度查询失败（§4.3） | 单向降级：该维度进 `notes`，其余维度照常对比 |
| 库不存在 / 已改名 | 404 或中文原因，不抛栈 |
| 两库结构一致 | 明确的空状态「两库结构一致，无需生成变更脚本」+ 仍显示 `notes` |
| 实例 `kind` 不是 mysql | 下拉里就不出现；直接构造 URL 绕过 → 中文原因（不是 500） |
| 落盘失败（磁盘/权限） | 中文错误 + 不留半个文件（§8） |
| `SHOW CREATE TABLE` 失败（单表） | 该表的新建语句退化成注释说明"DBA 请手工导出该表结构"，并在结果页标黄——**不静默省略** |

---

## 11. 测试策略

全部离线（AGENTS §2 第 2 条：测试与冒烟绝不连真实数据库）。

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_db_tools_snapshot.py` | 假连接（`_connect=` 注入）逐条断言 SQL 文本与解析结果；含 §4.3 的两个降级分支；含"同实例只连一次" |
| `tests/test_db_tools_diff.py` | **纯函数**：快照字面量进、diff 出。必须覆盖：逐列 collation 差异（事实 18）、索引前缀长度 / 类型 / `DESC`、外键 `ON DELETE`/`ON UPDATE` 动作、只源有 / 只目标有、**三个开关各自**把差异移进 `ignored` 而不是让它消失 |
| `tests/test_db_tools_sqlgen.py` | 给定 diff → **逐字**断言 SQL 与语句顺序；反断言：输出中**不出现** `DROP TABLE` / `DROP COLUMN` / `TRUNCATE` / `FOREIGN_KEY_CHECKS` / `CONVERT TO CHARACTER SET`；合并 MODIFY 只出现一条；有环拓扑退化时带提示注释 |
| `tests/test_server_db_tools.py` | 路由级（TestClient + 假连接 + 临时数据目录）：权限矩阵（viewer 能看不能存、跨项目 404）、CSRF、三条审计动作、命名规则、路径穿越（`?filename=../../etc/passwd`）404、媒体类型、`manual` 清单出现在页面 |
| `tests/fixtures/db_tools/` | **golden fixture**：从 `docs/exports/ddl/` 挑两份真实 dump，清理成最小可解析输入（见 U1） |

**golden 用例的价值**：事实 18 那种"逐列 collation"不是构造出来的边角，而是真实数据里的常态——用真实 dump 做"同库自比 ⇒ 空 diff"能钉住"漏报/误报"两个方向。

既有守卫自动覆盖新代码：`test_server_package.py`（Qt 导入扫描）、`test_server_audit_labels.py`（两个方向）、`test_server_scope.py`（本设计**不新增 DAO、不引用 `INTERNAL`**，无影响）。

真机验收（写入 v1.0 验收清单的附录，不进单测）：中文注释的表比对正确（事实 5）、权限最小的账号能列库并读结构。

---

## 12. 影响面清单与实施顺序

| # | 文件 | 动作 |
| --- | --- | --- |
| 1 | `pyproject.toml` | `[tool.setuptools] packages` 加 `iims_server.db_tools`（漏了只在非 editable 安装时炸：Docker / wheel） |
| 2 | `iims/core/db_checkers.py` | `_open_mysql` → `open_mysql_connection`，加进 `__all__` |
| 3 | `iims_server/paths.py` | 新增 `contained_report_file(rel_path)`（从 `routes_inspection` 移入） |
| 4 | `iims_server/web/routes_inspection.py` | 删私有实现、改 import、更新两处 docstring 里的名字 |
| 5 | `iims_server/db_tools/{__init__,models,snapshot,diff,sqlgen,artifacts}.py` | 新增 |
| 6 | `iims_server/web/routes_db_tools.py` + `web/app.py`（`include_router`） | 新增 |
| 7 | `web/templates/db_tools.html`、`project_detail.html`（卡片） | 新增 / 改 |
| 8 | `iims_server/dao/audit.py` | 三条新 action 的中文标签 |
| 9 | `tests/…`（4 个新文件 + fixtures） | 新增 |
| 10 | `docs/dev/architecture.md` 模块清单、`AGENTS.md` §3 摘要 | 同步 |

**顺序**：2/3/4（对既有代码的两处小改动，先做、单独可回归）→ 5（纯函数，TDD）→ 6/7/8 → 9 → 10。

**没有迁移**（零新表），所以不存在"迁移与发布顺序"的问题；也没有新的后台任务，所以 `scheduler.lock` / `INSPECTION_LOCK` / 单 worker 那几条口径都不受影响。

---

## 13. 文档同步

| 文档 | 改什么 |
| --- | --- |
| `docs/dev/architecture.md` | `iims_server/` 的模块清单加 `db_tools/` 与 `routes_db_tools.py` |
| `AGENTS.md` §3 | 摘要里加一句本功能（只对比、不执行） |
| `docs/dev/pitfalls.md` | 加一条：`docs/exports/ddl/` 那批 dump 的教训（头部宣称的对象类型实际为 0）——"降级/空结果必须如实说，否则看起来像没有差异" |
| `docs/_archive/v1.0/acceptance/v1.0-acceptance-checklist.md` | 附录加两条真机检查（中文注释、最小权限账号） |

本 spec 本身替换掉现在这份未入库的草案（`docs/superpowers/specs/2026-09-20-db-tools-design.md` 目前是 `??` 未跟踪状态）。

---

## 14. 未决项

| # | 未决 | 我的建议 | 影响 |
| --- | --- | --- | --- |
| **U1** | golden fixture 用哪两份 dump、以及**是否可以把内部表结构提交进仓库** | 用 `dfrhn_base_test.sql`（27 表）+ `dfrhn_pos_test.sql`（72 表），清理掉 `CREATE DATABASE` 段（那行 `COLLATE` 是无效 SQL）后入库；若内部结构不便入库，就退化成"测试内手动构造的快照字面量"，覆盖率略降但无外部依赖 | 只影响测试的输入来源，不影响设计 |
| **U2** | 是否需要"上一次对比结果"对比（同一对库两次对比的差异） | 不做（依赖落库，D3/D7 已排除） | — |
| **U3** | 对比是否需要支持"跨项目"选库（超级管理员跨项目比） | 不做：跨项目读取会让 `scope` 从"项目内"破一个口子，与本功能的定位不符 | 若将来要做，需先改规格的行级过滤章节 |

---

## 附录 A：与原草案的差异

### A.1 与代码事实冲突（照抄即 bug）

| 草案写的 | 事实 | 本设计 |
| --- | --- | --- |
| 权限 `VIEW_PROJECT` | 不存在（事实 12） | `VIEW_REPORTS` / `EDIT_PROJECT` |
| 路由前缀 `/db-tools/...`，注册在 `/projects/{id}/...` **之后** | `deps.require_project` 只认路径参数 `project_id`，裸前缀**每个请求 500**（事实 10）；且草案 §5.1 与 §5.2 自相矛盾 | 全部挂在 `/projects/{project_id}/db-tools/…` 下 |
| 加密"参考 `core/project_bundle.py`"，AAD 绑**连接名** | 服务端字段级加密的唯一复用点是 `secretstore` + `core.secrets`，AAD 必须是 `record_aad(record_id=行主键, project_id=slug)`；绑连接名会让改名后密文永久解不开（事实 1） | **不引入新秘密**（D2）：直接复用 `db_instance` 的密文 |
| `password_encrypted` 用 `BLOB` | 现有是 `TEXT`，密文形态 `v1.<base64url>`（事实 1） | 同上，不新建列 |
| `migrations/` 目录 + `def migrate(db)` 的 v12 脚本 | 没有该目录；迁移是 `Migration(...)` 元组 + `_wrap()`（事实 14） | **零迁移** |
| DAO `create_connection(scope, name, host, …)` | 真实签名是 `(scope, conn, project_id, *, …)`，且 `project_id` 是 slug（事实 1） | 不新增 DAO |
| 公开 `decrypt_password(connection) -> str` | 既有 DAO 明确**不提供**解密读接口（事实 2） | 解密只在 `snapshot.py` 连库那一刻 |
| 测试"使用假 SSH 连接（复用现有测试模式）" | 本功能与 SSH 无关；且草案的函数签名**没有可注入连接** ⇒ 按仓库规矩不可测 | 假连接注入 + 纯函数 + golden fixture（§11） |
| `status` 枚举 §3.3（无 `ready`）与 §4.2.3（`discovering` → `ready`）不一致 | 同一文档自相矛盾 | 无状态机 |
| 路由用 `PUT` / `DELETE` | 全仓只有 GET / POST（事实 11）；PUT/DELETE 携带不了约定形态的 CSRF token | 读 GET、写 POST |

### A.2 被否决的设计取向

| 草案 | 否决理由 |
| --- | --- |
| `db_connections` 第二套连接权威 | 与"`db_instance` 是唯一权威"（AGENTS §3 跨切约定 1）冲突；两套必然漂移 |
| `db_databases` 缓存表 | 派生状态应现算 |
| `db_schema_changes` + 7 个 status + `progress_pct` + 轮询 | 无执行 ⇒ 状态机没有意义；规模也不需要异步 |
| `executor.py`：`SET FOREIGN_KEY_CHECKS=0` + 事务包裹 + ROLLBACK | **MySQL 的 DDL 会隐式提交，`ALTER TABLE` 无法回滚**——"失败回滚、数据不受影响"是假承诺；且关外键检查会让本该失败的变更静默成功 |
| 用字符串黑名单拦 `DROP`/`TRUNCATE`/`DELETE`/`UPDATE` | 注释、大小写、`/*!*/`、换行都能绕过，而脚本又允许用户自由编辑；且草案一边说"不删除有数据的字段"、一边生成 `DROP COLUMN` |
| 把 `charset_diff` 压成表级 `bool` | 真实数据里差异常态是**逐列** collation（事实 18），压成表级 bool 恰好漏掉最常见的差异 |
| `label_encrypted`（AAD 绑 name） | 无先例、无必要 |
| 后续扩展：数据同步、在线 SQL 查询器、连接池、多租户、定时备份 | 全部与本需求无关，整节删除 |
