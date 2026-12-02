# iims/core 合并到 iims_server 评估

> 日期：2026-11-23
> 背景：2.0.0 已移除桌面 GUI 与独立 CLI，仓库只剩服务端一个形态。
> 问题：`iims/core`（31 个模块 / 约 18k 行）是否应合并进 `iims_server`？
> 性质：评估方案。**已于 2026-11-23 在分支 `feature/core-merge` 执行完毕**：
> `iims/core` → `iims_server/core`、`iims` 包删除、版本号唯一来源迁至 `iims_server/__init__.py`，
> 生产代码 / 测试 / 构建脚本 / 文档的 import 与路径同步改写。以下正文保留为当时的评估记录。

---

## 1. 结论

**技术上可行，建议执行，但应作为独立分支的单一关注点变更，不与行为改动混在一起。**

合并的收益是真实的（消除双包认知负担、单一入口、版本号来源归一）；成本主要是机械性的
import 改写与测试迁移，风险中等偏低。当前 2.0.0 分支已完成形态收敛与合规清理，正是做这次
结构性收尾的合适时点。

**不建议继续维持 `iims` 与 `iims_server` 双包的理由**：2.0.0 起 `iims` 包实际只剩
`__init__.py`（版本号）与 `core/`（引擎），它已经不是一个独立产品形态，只是一个历史分层残留。

---

## 2. 现状事实（均可核验）

### 2.1 core 被服务端引用情况

31 个 core 模块中，**27 个被 iims_server 引用**。高频依赖：

| 模块 | 引用文件数 | 模块 | 引用文件数 |
| --- | --- | --- | --- |
| `config` | 13 | `db_models` | 13 |
| `host_thresholds` | 13 | `report` | 8 |
| `db_checkers` | 8 | `secrets` | 7 |
| `log_view` | 5 | `models` | 5 |
| `share` / `projects` / `project_bundle` | 各 3 | `auth` / `slow_sql_thresholds` / `slow_audit_view` | 各 2 |

**未被服务端引用**（6 个）：`engine`、`db_engine`、`db_config`（间接引用）、`inspection_runner`、
`db_metrics_history` 等——部分是桌面端/CLI 巡检编排遗留，合并时是顺手删除的候选。

### 2.2 core 内部依赖

core 内部使用大量相对 import（`from .config import …`、`from .db_models import …`），
**整体移动到 `iims_server/core/` 子包后这些相对 import 无需改动**——这是降低风险的关键点。

### 2.3 版本号来源耦合（主要迁移成本）

`pyproject.toml` 用 `dynamic = ["version"]` + `attr = "iims.__version__"` 读取版本号。
服务端 5 处、core 2 处引用 `from iims import version_string`：
- `iims_server/bundle_export.py:47`
- `iims_server/web/routes_home.py:24`（还用 `build_time` / `git_revision`）
- `iims_server/web/rendering.py:21`
- `iims_server/cli.py:28`
- `iims_server/email_notify.py:670`
- `iims/core/project_bundle.py:40`、`iims/core/report.py:11`

`tests/test_version.py` 有 **20+ 处**断言写死 `iims.__version__` 与
`"iims.__version__"` 字符串，全部需要改为 `iims_server.__version__`。

### 2.4 路径绑定机制（合并后仍成立）

`iims_server/coreenv.py` 在装配期把 core 的 6 处路径全局绑定到服务端目录
（`config.DATA_DIR` / `REPORTS_DIR` / `TARGETS_PATH` / `SHARE_PATH`、`db_config.DATA_DIR`、
`report.REPORTS_DIR`），并强制清空 `config.ACTIVE_PROJECT`。这套机制与 core 的物理位置无关，
合并后只需改 import 路径，语义不变。

### 2.5 测试分布

- 约 70 个测试文件直接测试 core（非 `test_server*` 前缀）
- 这些测试 import `iims.core.*` 与 `from iims.core.models import …`
- 好消息：绝大多数是 `import iims.core.X as X` 形态，机械替换为 `iims_server.core.X` 即可

---

## 3. 合并方案（建议）

### 3.1 目标结构

```
iims_server/
  __init__.py        ← 版本号唯一来源迁移到这里（__version__ / version_string / version_tuple / build_id 等）
  core/              ← 原 iims/core/* 整体迁入（31 个模块，内部相对 import 不变）
  cli.py / web/ / dao/ / collector/ / reporter/ / llm/ / db_tools/ / agent_scripts/
tests/               ← 所有 iims.core.* import 改为 iims_server.core.*
```

根目录 `iims/` 整体删除；`pyproject.toml` 的 `[tool.setuptools] packages` 移除 `iims` 与
`iims.*`，新增 `iims_server.core`。

### 3.2 执行步骤（6 步，每步可独立验证）

1. **迁移版本号**：把 `iims/__init__.py` 的 `__version__` / `build_id()` / `version_string()` /
   `version_tuple()` / git 辅助函数整体搬到 `iims_server/__init__.py`；更新
   `pyproject.toml` 的 `version.attr` 为 `iims_server.__version__`。
2. **迁移 core 目录**：`git mv iims/core iims_server/core`；同步改
   `pyproject.toml` 的 packages 列表。
3. **批量改 import（生产代码）**：`iims.core.X` → `iims_server.core.X`；
   `from iims import version_string` → `from iims_server import version_string`。
4. **批量改 import（测试代码）**：同上，覆盖约 70 个测试文件。
5. **更新测试断言**：`tests/test_version.py` 中 `iims.__version__` → `iims_server.__version__`，
   字符串 `"iims.__version__"` → `"iims_server.__version__"`。
6. **清理文档与脚本**：AGENTS.md §2 版本号来源、§3 分层图、README 版本号说明、
   `scripts/stamp_build.py` 的 import 与注释、`.gitignore` 中 `iims/_buildinfo.py` 路径。

### 3.3 顺手清理的候选（可选，建议一并做）

合并时以下 6 个模块服务端未引用，可评估删除：
`engine.py` / `db_engine.py` / `inspection_runner.py` / `db_metrics_history.py` /
`db_config.py`（若间接引用可保留）/ `storage.py`（服务端不调用 `storage.apply`）。

**保守做法**：先原样迁入，合并完成后另起一次清理提交。避免把"移动"与"删除"混在一次变更里，
出问题时难以定位。

### 3.4 风险与缓解

| 风险 | 缓解 |
| --- | --- |
| import 批量替换引入 typo | 每步后跑 `python -m compileall iims_server tests` 与全量 pytest |
| 版本号迁移后 wheel 元数据不一致 | `test_version.py` 的严格分支会捕获；构建后核对 `pip show iims` |
| core 内部相对 import 被误改 | 整体 `git mv` 保持目录结构，相对 import 天然有效；只改跨包 import |
| `stamp_build.py` 仍指向旧路径 | 步骤 6 显式列入清单 |
| 大范围 churn 掩盖真实回归 | 用独立分支 + 分 6 步提交，每步可回滚 |

### 3.5 验收清单

- `grep -rn 'iims\.core' .` 无命中（历史文档除外）
- `grep -rn 'from iims import' iims_server/ iims_server/core/` 无命中
- `python -m iims_server --version` 输出正确版本
- 全量 pytest 通过（除已知的两个环境问题：Python 3.13 vs 3.11、`mkdir(exist_ok=True)` shim EEXIST）
- `pip wheel .` 构建成功，元数据版本号与代码一致
- README / AGENTS.md 中分层与版本号来源描述已更新

---

## 4. 本次未做的事项

按用户决定，以下均在独立分支处理，当前分支不动：
1. core → iims_server 的迁移（本文件只是方案）
2. 顺手删除未引用的 core 模块
3. 版本号来源迁移后的发布链路回归
