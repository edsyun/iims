# 分层与边界

> 代码参考文档 · 依据 `AGENTS.md` §2 的硬性边界与代码现状整理（2026-12-02）
> 与代码冲突时以代码为准，并顺手改本文件

## 一、五层，一次请求从上到下

```
页面/接口   web/routes_*.py            只做参数校验、鉴权、编排、渲染
编排     顶层模块（executor / alert_engine / *_collect / ai_advisor …）
领域      core/（模型·检查器·阈值·报告）  llm/（提示词·脱敏·校验）
数据      dao/（SQL 只在这里）            db.py（连接与迁移）
外部      collector/（SSH·Flink·RocketMQ·K8s）  db_tools/（只读库操作）
```

跨层规则只有一句：**依赖只能向下，SQL 默认只在 `dao`，外部连接只在 `collector` / `db_tools`。**
`web` 可以直接调 `core`，但 `core` 不许反过来 import `web`、`dao`、`sqlite3` 或 FastAPI。

### 已知例外：`web` 里有 4 处直连 SQL（既有事实，不要照抄）

`grep -rn "\.execute(" iims_server/web --include="*.py"` 当前有 4 处：

| 位置 | 内容 | 为什么没下沉 |
| --- | --- | --- |
| `routes_auth.py:781` `_pending_permit` | 查 `mfa_bind_permit` 最近一条未核销许可 | 只在 MFA 绑定确认里用一次，DAO 化收益低 |
| `routes_projects.py:409`、`routes_projects.py:532` | 主机概览的关联子查询（每台最近采集时间） | 单查询避免 N+1，形状只服务这一个页面 |
| `routes_slow_sql.py:278` | 取最近一轮 `ai_slow_sql_advice` 的 `run_id` | 两行查询，包一层 DAO 反而更绕 |

新增代码**不要**再往这个清单里加；要么进 `dao`，要么复用上述函数。

## 二、四条承重边界（违反即 bug）

| 边界 | 具体规则 | 自检方式 |
| --- | --- | --- |
| 无 Qt | `core` 与顶层模块不得 import PySide6 / PyQt / 已移除的 UI 模块 | 见 `AGENTS.md` §2 第 1 条的正则，输出应为空 |
| 驱动延迟导入 | `pymysql` / `redis` 只在连接函数内部 import，失败抛 `DbDriverMissingError` 并转中文 `fail` | `grep -rn "^\s*import \(pymysql\|redis\)" iims_server/core` 应只命中 `db_checkers.py` 函数体内 |
| 路径按现值 | 路径函数在调用时读 `config.DATA_DIR` / `ACTIVE_PROJECT`，不在模块级固化 | 搜索模块级 `= Path(...)` 常量 |
| SQL 收敛 | 建表/查询/事务默认在 `dao/` 与 `db.py`；`web` 只有上表 4 处既有例外 | `grep -rn "\.execute(" iims_server/web` 应仍是 4 处 |

## 三、`core` 的复用前提

`core` 能被服务端、定时任务、CI 同时复用，靠的是三件事，改动时不能破坏：

1. **只依赖标准库 + `requests`/`certifi`**，不 import FastAPI、SQLite、Qt。
2. **模型是 dataclass**（`core/models.py`、`core/db_models.py`），不带 ORM 会话。
3. **报告渲染是纯函数**（`core/report.py`），输入视图模型、输出 HTML 字符串，不读数据库。

## 四、`web` 的两条页面口径

- **鉴权在路由上重新校验**，模板隐藏只是体验：每个写操作都要 `require_project(<能力>)`，
  能力表在 `rbac.py`，页面与路由用的是同一份。
- **404 不泄露存在性**：无能力、越权、项目不存在、对象不属于本项目，一律 404 且页面字节一致。

## 五、`dao` 的 scope 强制

所有按项目隔离的表，DAO 函数首参必须是 `Scope` 或显式 `project_id`，SQL 里必须带
`project_id = ?`。跨项目读取只能走管理面显式授权的函数，不允许「先查全表再在 Python 里过滤」。

## 六、判定层为什么单独存在

`flink_verdict` / `k8s_verdict` / `rocketmq_verdict` 是**零 I/O 纯函数**：输入一轮原始指标，
输出三色结论与处置建议。好处是判定规则可以被单测直接覆盖，采集失败也不会污染判定逻辑。
新增判据时改判定层，不要在 `collector` 或模板里写阈值。
