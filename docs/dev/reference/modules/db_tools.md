# db_tools — 数据库工具箱

> 代码参考文档 · 依据 `db_tools` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`db_tools` 是 IIMS 的数据库结构对比与变更脚本生成工具包，共 6 个 `.py` 文件、1677 行代码。其核心职责分三层：

1. **快照采集**（`snapshot.py`，345 行）——通过数据库驱动连接目标实例，批量读取库/表/列/索引/外键的元信息，产出 `Snapshot` 数据对象。该模块是包内**唯一**碰网络与驱动的模块。
2. **结构差异计算**（`diff.py`，511 行）——纯函数，吃两个 `Snapshot`，吐 `SchemaDiff`。决定哪些差异可自动生成 SQL、哪些归入 `manual` 列表。
3. **变更脚本渲染与落盘**（`sqlgen.py`，537 行 + `artifacts.py`，152 行）——纯函数将 `SchemaDiff` 与源快照渲染为完整 SQL 脚本，再由 `artifacts` 模块写入 `reports/<slug>/` 目录。

包内分工铁律（spec §3）：`snapshot` 是唯一碰网络/驱动的模块；`diff` 与 `sqlgen` 是纯函数（不碰网络、不碰文件、不碰 SQLite）；`artifacts` 是唯一碰文件系统的模块（spec §8）。

## 关键文件（机械抽取）

`iims_server/db_tools` 共 6 个文件、1677 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

| 文件 | 行数 | 模块说明 |
| --- | --- | --- |
| `iims_server/db_tools/__init__.py` | 28 | 数据库结构对比工具（**只读**：不执行任何变更，脚本交 DBA）。  |
| `iims_server/db_tools/artifacts.py` | 152 | 变更脚本的落盘 / 命名 / 列举：**唯一**碰文件系统的模块（spec §8）。  |
| `iims_server/db_tools/diff.py` | 511 | 结构差异的**纯函数**实现：吃两个 `Snapshot`，吐 `SchemaDiff`。  |
| `iims_server/db_tools/models.py` | 104 | 数据库结构快照的数据类（**不对应任何表**）。  |
| `iims_server/db_tools/snapshot.py` | 345 | 结构快照：**唯一**碰网络/驱动的模块（spec §3 分工铁律）。  |
| `iims_server/db_tools/sqlgen.py` | 537 | 把 ``SchemaDiff`` + 源快照渲染成交给 DBA 的 SQL 脚本（**纯函数**）。  |


## 对外接口

`db_tools` 被 `web` 包依赖，以下为 `web` 层实际调用的公开函数/类：

| 名称 | 所在模块 | 说明 |
|---|---|---|
| `Snapshot` | `models` | 库结构快照的数据类（`frozen=True`），承载 4+2 条批量查询的结果 |
| `Table` | `models` | 单表结构（列、索引、外键的容器） |
| `Column` | `models` | 单列的完整结构描述 |
| `Index` | `models` | 单索引的结构描述 |
| `ForeignKey` | `models` | 单外键的结构描述 |
| `list_databases` | `snapshot` | 列出实例上可见的库名（过滤系统库，支持 `prefix` 字面量前缀） |
| `read_snapshot` | `snapshot` | 读取一个库的完整结构快照 |
| `read_create_table` | `snapshot` | 取单表的 `SHOW CREATE TABLE` 原文（只给要新建的表用，spec §4.2） |
| `SchemaDiff` | `diff` | 差异结果对象，含 `changed` / `only_in_source` / `only_in_target` / `manual` 四个列表 |
| `IgnoreOptions` | `diff` | 三个可勾选的忽略开关（spec §5.4），默认全 `False` 即严格模式 |
| `ScriptMeta` | `sqlgen` | 脚本头部元信息，由路由层从请求上下文算好后传入 |
| `write_script` | `artifacts` | 将 SQL 脚本先写临时名再 `replace` 落盘，失败不留半个文件 |
| `list_scripts` | `artifacts` | 列出项目报告目录下的 `.sql` 文件，按修改时间倒序 |

## 关键约束

1. **只读原则**：整个 `db_tools` 包不执行任何 DDL 变更；产出的 SQL 脚本交由 DBA 人工审核执行。
2. **纯函数边界**：`diff` 与 `sqlgen` 模块不碰网络、不碰文件系统、不碰 SQLite，所有输入输出均为内存中的数据对象；只有 `snapshot`（碰驱动）和 `artifacts`（碰文件系统）有 I/O 副作用。
3. **快照不可变**：`models.py` 中所有数据类均声明 `frozen=True`，快照一旦读出不可被改写，`diff` 的相等性比较依赖值相等语义。
4. **目录穿越防护**：`artifacts._checked_slug` 校验 slug 必须是 `reports/` 下的**单个**普通目录名，防止目录穿越或任意建目录。
5. **写入原子性**：`write_script` 采用"先写临时名再 `replace`"策略，失败不留半个文件。
6. **批量查询上限**：`read_snapshot` 使用 4+2 条批量查询读取整个库的结构，绝不逐表查询，避免 N+1 性能问题。

## 依赖关系

- **内部依赖**：`db_tools` → `core`（包级依赖声明）。
- **被依赖**：`web` 包调用 `db_tools` 的公开接口完成路由层的快照采集、差异计算与脚本生成流程。
- **外部依赖**：`snapshot` 模块通过数据库驱动连接 MySQL 实例，读取 `information_schema` 中的 `COLUMNS`、`STATISTICS`、`KEY_COLUMN_USAGE`、`REFERENTIAL_CONSTRAINTS` 等系统视图。
- **落盘路径**：变更脚本写入 `reports/<slug>/`，复用既有路径持有者，零新目录，不动 `storage.apply(layout)`；历史报告列表只 glob `*.html`，因此 `.sql` 文件不会被报告列表误列。

## 改动指引

**新增差异类型的处理**：在 `diff.py` 中扩展 `_route_changes` 的分流逻辑（该函数是核心不变量的唯一执行点），确保新差异要么进入 `changed` 生成 SQL，要么进入 `manual`；随后在 `sqlgen.py` 中实现对应的渲染函数。`sqlgen` 只消费 `diff` 的结果，不存在反向依赖。

**新增忽略开关**：在 `IgnoreOptions` 类中添加字段，并在 `diff.py` 的 `_is_ignored` 判定中引用；不在 `_IGNORABLE` 集合里的字段永不可忽略。

**修改快照采集逻辑**：仅改 `snapshot.py`。注意 `_read_columns` 在 `GENERATION_EXPRESSION` 缺失时需降级并留字（不是静默当没有），`_is_unknown_generated_column` 用于检测 MySQL 1054 错误。

**修改脚本输出格式**：`sqlgen.py` 的渲染同时吃 `diff` 与**源快照**——因为 `ADD MODIFY COLUMN` 需要写源库那份完整定义，而 `FieldChange` 只装变化的字段。改动时需保持这一双输入约定。

**文件命名规则**：`artifacts.script_filename` 生成格式为 `<项目名>_变更脚本_<源库>_to_<目标库>[_<摘要>]_<YYYY-MM-DD_HHMMSS>.sql`；`_pair_digest` 的短摘要仅在清洗撞名时区分文件名，不是密码学用途。
