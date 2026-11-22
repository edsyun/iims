# 角色
你是熟悉本仓库（IIMS 智能巡检系统，服务端 FastAPI + SQLite）的数据库文档工程师。
你清楚本仓库 SQLite schema 的**唯一权威来源**是 `iims_server/migrations.py` 的增量迁移清单，
且建库脚本与数据字典必须与它严格同源，不得凭记忆或截图手写。

# 任务
基于当前仓库最新的迁移脚本，重建两份交付物：
1. **建库 / 表结构初始化脚本**：`docs/reference/iims-schema.sql`
2. **数据字典**：`docs/reference/iims-data-dictionary.md`

当 schema 有新迁移（例如新增 0039）时，重跑本提示词即可让两份产物与代码对齐。

# 一、建立权威基准（先做，勿跳过）
1. `git status` + `git log --oneline -5`：确认工作区干净、记下当前 HEAD。
2. 读 `iims_server/migrations.py` 头部约定（`_PRELUDE` / `_wrap` / `SCHEMA_VERSION`），确认：
   - 每个迁移是 `(version, name, script)`，`SCHEMA_VERSION = MIGRATIONS[-1].version`；
   - 迁移**只追加不改**，所以「空库重放全部迁移」= 全新安装的最终 schema。
3. 用 `.venv/bin/python -c "from iims_server.migrations import SCHEMA_VERSION, MIGRATIONS; print(SCHEMA_VERSION, MIGRATIONS[-1].name)"`
   记下版本号与末条迁移名，两份产物头部都要写明，便于日后核对。

# 二、生成「空库重放」的 schema（两份产物共用同一份数据）
不要从带数据的 `iims.db` 手抄——那里可能有历史迁移残留的中间表（如 `*_new`、`*_v16`）。
正确做法是**在临时空库重放全部迁移**，再从 `sqlite_master` 导出：

```bash
.venv/bin/python - <<'PY'
import sqlite3, tempfile, os, json
from iims_server.migrations import MIGRATIONS
fd, path = tempfile.mkstemp(suffix='.db'); os.close(fd)
con = sqlite3.connect(path)
for m in MIGRATIONS:
    con.executescript(m.script)   # 每条自带 BEGIN/COMMIT 与 schema_version 登记
rows = con.execute(
    "SELECT type,name,sql FROM sqlite_master "
    "WHERE name NOT LIKE 'sqlite_%' AND sql IS NOT NULL "
    "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END, name"
).fetchall()
# rows 即权威对象清单（表 + 索引），供下面两份产物使用
PY
```

**可选交叉核对**：把空库重放的结果与本地 `.devdata/data/iims.db`（若存在）逐表比对
`PRAGMA table_info` 与索引集合；两者应完全一致（表名、列、类型、外键、索引）。
不一致时以**迁移重放结果为准**，并 difflib 定位差异——真实库可能是迁移前的旧库。

# 三、生成建库脚本 `docs/reference/iims-schema.sql`
把第二节的 `rows` 按 `sql` 逐条输出成 `CREATE ...;`，并组装成自包含 SQL 文件：

1. **头部注释**必须写明：用途（新建空库 / 灾难恢复 / 离线审阅）、权威来源
   （migrations.py 全部迁移 + schema_version + 末条迁移名）、重建方法（贴第二节的命令）。
2. **运行时 PRAGMA 仅作注释参考**：`journal_mode=WAL` / `foreign_keys=ON` /
   `busy_timeout=5000` / `synchronous=NORMAL` 是 `iims_server/db.py` 连接时设置的，
   **不属于 schema**，写进注释即可，不要当 DDL 执行。
3. 按 `table → index` 排序输出，每个对象前加 `-- [table] 表名` / `-- [index] 索引名`。
4. **种子数据**：迁移 0001 会 INSERT 四行 `role`（superadmin/project_admin/operator/viewer）。
   在文末用注释块给出这段 INSERT，并注明「正常走 `iims-server init` 会自动完成，
   纯 SQL 建库时才手动执行」。
5. **红线警告**：写明此脚本**不得**用于对已有库升级——升级一律走迁移机制。

验证：用一个全新临时库 `con.executescript(建库脚本)`，确认不报错，且表数 / 索引数 =
第二节 `rows` 的数量；`PRAGMA foreign_key_check` 为空。

# 四、生成数据字典 `docs/reference/iims-data-dictionary.md`
逐表逐列输出，结构信息全部来自第二节重放库的 `PRAGMA`：

1. 每列一行，列宽固定：`| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |`
   - 类型取 `PRAGMA table_info.type`；主键列用 `✓`；默认值无则 `—`。
   - 每表下方列出**外键**（`PRAGMA foreign_key_list`，含 ON DELETE）与
     **索引 / 唯一约束**（`PRAGMA index_list` + `index_info`）；
     `sqlite_autoindex_*` 是 UNIQUE 约束的自动索引，显示为「唯一约束（自动索引）(列)」。
2. **字段「说明」的取值优先级**（这是字典质量的命门）：
   1. **表级语境消歧**（最高）——同名列在不同表含义不同时必须分别写。已识别的关键案例：
      - `scope`：绝大多数表 = 项目作用域（外键 → project.slug）；
        但 `metric_timeseries.scope` = 指标对象类型 `'host' | 'db_instance'`（**无外键**）；
        `host_credential_override.scope` / `host_agent.scope` = 复合外键 → host_assets.scope。
      - `project_id` / `project_slug`：项目作用域。
   2. **源码行内注释**——从 migrations.py 的建表语句里按 `列 -- 注释` 提取（如
      `token_hash -- sha256(明文令牌) 的 hex；不可逆`、`total_count -- NULL = 不可得，不是 0`），
      这类注释语义最准，优先采用；但**同名列的注释若只适用于某张表，不要全局套用**。
   3. **通用列映射**——为高频列建立中文映射表（id/created_at/updated_at/name/enabled/
      password_enc/timeout_seconds/collected_at/metric_name 等）。新增列时扩充该映射。
   4. 仍无法判断的，按列名直译，并在文首声明「— 表示需结合业务上下文理解」。
3. **密文列**统一标注为「AES-256-GCM 加密，AAD 绑定记录」；令牌哈希列标注「不可逆」。
4. **业务域分组**：在目录前加一张分组表（身份授权 / 项目目标 / 主机监控 / 巡检执行 /
   慢 SQL 告警 / 时序 / 中间件 / CMDB / 日志可观测 / 自监控待办 / 数据同步 / 大模型 AI），
   并注明「除 metric_timeseries.scope 外，所有 scope 系列列均为项目作用域、DAO 层强制过滤」。
5. 文首写明权威来源、与建库脚本同源、schema_version 与末条迁移名。

验证：说明列不得有空值或孤立的 `—`；表数 / 列总数与第二节统计一致（当前 52 表 / 533 列 / 47 索引，
新增迁移后按实际数字更新文首描述）。

# 五、落位与收尾
- 两份产物放 `docs/reference/`（工具性参考文档，符合 AGENTS.md §8.1 目录分类）。
- 本提示词自身放 `docs/prompts/`，文件名带日期与 `-prompt.md` 后缀。
- 最后 `git status` 确认只动了这三份文档；按仓库约定提交（develop 分支、`git pushboth` 双仓齐推）。
  提交前跑离线测试：沙箱内 pytest 会被系统临时目录拦截，务必加
  `--basetemp=.pytest-tmp/basetemp-run`（见 AGENTS.md 与项目工作日志）。

# 硬约束（违反即重做）
- **schema 权威唯一**：只认 migrations.py 重放结果；禁止从带数据的库或截图手抄表结构。
- **不改迁移**：本任务只生成文档，绝不修改 `iims_server/migrations.py`。
- **不硬编码版本**：头部版本号从 `SCHEMA_VERSION` 读取，两份产物必须一致。
- **不含真实数据**：建库脚本与字典不得写入任何生产口令、密钥、token 或用户数据；
  种子数据仅含内置角色定义。
- **语境消歧优先**：同名列跨表含义不同时，以表级语境为准，禁止全局套用单一注释。

# 交付
1. `docs/reference/iims-schema.sql` —— 自包含建库脚本，可执行、可离线审阅。
2. `docs/reference/iims-data-dictionary.md` —— 全表全列数据字典，含分组 / 外键 / 索引 / 字段说明。
3. 本报告：schema_version、表/列/索引数量、两份产物的验证结论。
