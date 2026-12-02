# db_tools — 数据库工具箱

> 代码参考文档 · 依据 `db_tools` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`iims_server/db_tools` 是数据库结构对比与变更脚本生成工具包，严格遵循只读原则，不执行任何数据库变更。模块通过 `snapshot` 获取源/目标库的结构快照，经 `diff` 计算差异，最终由 `sqlgen` 生成供 DBA 审核执行的 SQL 脚本。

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

以下函数/类为其他包（如 `web`）调用的公开接口：

1.  `iims_server.db_tools.snapshot.list_databases`：列出实例上可见的库名（过滤系统库，支持前缀匹配）。
2.  `iims_server.db_tools.snapshot.read_snapshot`：读取指定库的结构快照（包含表、列、索引、外键信息）。
3.  `iims_server.db_tools.snapshot.read_create_table`：获取单表的 `SHOW CREATE TABLE` 原文（仅用于新建表场景）。
4.  `iims_server.db_tools.diff.IgnoreOptions`：定义差异比较时的忽略开关（默认全 False，即严格模式）。
5.  `iims_server.db_tools.diff.SchemaDiff`：结构差异数据类，包含 `changed`、`only_in_source`、`only_in_target` 及 `manual` 字段。
6.  `iims_server.db_tools.diff.TableDiff`：表级差异数据类。
7.  `iims_server.db_tools.models.Snapshot`：数据库结构快照的数据类（对应 `Snapshot` 对象，不含实际数据）。
8.  `iims_server.db_tools.models.Table`：表结构数据类。
9.  `iims_server.db_tools.models.Column`：列结构数据类。
10. `iims_server.db_tools.models.Index`：索引结构数据类。
11. `iims_server.db_tools.models.ForeignKey`：外键结构数据类。
12. `iims_server.db_tools.artifacts.write_script`：将生成的 SQL 脚本写入文件系统（先写临时名再 replace，保证原子性）。

## 关键约束

1.  **只读铁律**：`snapshot` 模块是唯一允许接触网络驱动和数据库连接的模块；`diff` 和 `sqlgen` 必须是纯函数，严禁触碰网络、文件或数据库。
2.  **核心不变量**：`SchemaDiff` 中 `changed`、`only_in_source`、`only_in_target` 列表内的每一项差异必须生成对应的 SQL 语句；无法自动生成的差异必须归入 `manual` 列表，由人工处理。
3.  **文件系统安全**：`artifacts.py` 是唯一接触文件系统的模块，所有脚本必须落盘至 `reports/<slug>/` 目录下。`_checked_slug` 必须严格校验 slug 为 `reports/` 下的单个普通目录名，防止目录穿越或任意建目录。
4.  **数据不可变性**：`models.py` 中所有数据类（如 `Snapshot`, `Table` 等）必须设置 `frozen=True`，确保快照读出后不可被意外改写，依赖值相等进行 diff 比较。
5.  **生成列处理**：`diff.py` 中的 `_sink_column` 逻辑决定了某些列（如生成列存储方式变更）必须整列下沉，不生成任何 SQL 语句；`sqlgen.py` 需根据源快照中的 `GENERATED ALWAYS AS (...) VIRTUAL|STORED` 子句正确渲染生成列定义。

## 依赖关系

*   **内部依赖**：`db_tools` 依赖 `core` 模块（具体核心组件需核实，材料仅提及 `['core']`）。
*   **被依赖方**：`db_tools` 被 `web` 模块调用（用于提供 API 接口）。
*   **模块间依赖**：
    *   `snapshot.py` 负责数据获取，输出 `Snapshot` 对象。
    *   `diff.py` 消费两个 `Snapshot`，输出 `SchemaDiff`。
    *   `sqlgen.py` 消费 `SchemaDiff` 和源 `Snapshot`，输出 SQL 字符串。
    *   `artifacts.py` 消费 SQL 字符串，写入文件系统。

## 改动指引

1.  **新增差异类型**：若需支持新的数据库对象或属性差异，需在 `diff.py` 中扩展对应的 `_diff_*` 函数（如 `_diff_columns`, `_diff_indexes`），并确保新差异能正确路由至 `changed` 或 `manual`。同时需在 `sqlgen.py` 中实现对应的 `_*_statements` 渲染逻辑，保证“核心不变量”成立。
2.  **修改忽略规则**：调整 `IgnoreOptions` 或 `_IGNORABLE` 集合以控制哪些差异被忽略。注意 `_is_ignored` 函数判定逻辑，确保不在白名单内的字段永不可忽略。
3.  **变更脚本命名与存储**：修改 `artifacts.py` 中的 `script_filename` 或 `_script_dir` 逻辑时，必须确保文件名格式 `<项目名>_变更脚本_<源库>_to_<目标库>[_<摘要>]_<YYYY-MM-DD_HHMMSS>.sql` 不变，且写入操作遵循“先临时名后 replace”的原子性原则，避免产生残缺文件。
4.  **快照读取逻辑**：修改 `snapshot.py` 中的 `_read_*` 函数（如 `_read_columns`, `_read_indexes`）时，需保持批量查询策略（4+2 条查询），避免逐表查询导致的性能问题。若数据库版本升级导致元数据表结构变化（如 `GENERATION_EXPRESSION` 列的可用性），需同步更新 `_is_unknown_generated_column` 等降级逻辑。
5.  **模型扩展**：若需增加新的数据结构（如视图、触发器），需在 `models.py` 中新增对应的 `frozen=True` 数据类，并在 `snapshot.py` 中增加读取逻辑，在 `diff.py` 中增加比较逻辑，最后在 `sqlgen.py` 中增加生成逻辑。

