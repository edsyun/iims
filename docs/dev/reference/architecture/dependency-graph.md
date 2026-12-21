# 依赖关系图

> 代码参考文档 · 由 AST 解析 `from iims_server.*` 与相对导入机械生成（2026-12-02）
> 维护：改了跨包 import 后重跑 `python3 scripts/docsgen/graph_html.py` 与本文；图与表都由真实 import 推出，不含设计意图
> 交互版（文件级、可缩放/搜索）：[`../graph/graph.html`](../graph/graph.html)

## 一、包级依赖

```mermaid
graph TD
    web[web<br/>22,665 行]:::leaf
    dao[dao<br/>14,320 行]:::mid
    core[core<br/>12,285 行]:::base
    llm[llm<br/>773 行]:::mid
    db_tools[db_tools<br/>1,677 行]:::mid
    reporter[reporter<br/>1,236 行]:::mid
    collector[collector<br/>3,189 行]:::mid
    agent[agent_scripts<br/>58 行]

    web --> dao
    web --> core
    web --> collector
    web --> llm
    web --> db_tools
    web --> reporter
    dao --> core
    collector --> core
    llm --> dao
    db_tools --> core
    reporter --> core

    classDef base fill:#e8f4ea,stroke:#3f8f4a,color:#1c3d22
    classDef mid fill:#eef3fb,stroke:#3d6fb5,color:#1b2f4d
    classDef leaf fill:#fbf1e6,stroke:#b5763d,color:#4a2c12
```

**读法**：箭头是编译期 import 关系，不是运行时调用顺序。三条可验证的结论：

1. `core` 没有任何指向其他包的边——它是最底层，因此不能引入 Web/SQLite/Qt 概念。
2. `dao` 只依赖 `core`，**不依赖 `web`**；页面需要的跨表装配放在 `web` 或顶层编排模块。
3. `llm` 依赖 `dao`（读配置与缓存），但 `core` 不依赖 `llm`——巡检内核不感知大模型。

## 二、包级邻接表（机器可读）

| 包 | 依赖（出边） | 被依赖（入边） |
| --- | --- | --- |
| `web` | `bundle_import`(顶层) `collector` `core` `coreenv`(顶层) `dao` `db_tools` `k8s_verdict`(顶层) `llm` `models`(顶层) `reporter` `smtp_settings`(顶层) `system_mailer`(顶层) `timeseries`(顶层) `weekly_report`(顶层) | — |
| `dao` | `core` `db`(顶层) `flink_verdict` `k8s_verdict` `models` `rocketmq_verdict` | `llm` `web` |
| `core` | — | `collector` `dao` `db_tools` `reporter` `web` |
| `collector` | `core` `flink_verdict` `k8s_models` `k8s_verdict` `rocketmq_verdict` | `web` |
| `llm` | `dao` `slow_sql_diagnostics`(顶层) | `web` |
| `db_tools` | `core` | `web` |
| `reporter` | `core` | `web` |
| `agent_scripts` | — | — |

> `(顶层)` 表示依赖目标是 `iims_server/` 下的单文件模块，而不是子包。顶层模块本身大量依赖
> `core` / `dao` / `models`，它们是「编排层」，不构成可复用底座。

## 三、顶层模块的关键边

| 边 | 证据文件（示例） | 含义 |
| --- | --- | --- |
| `executor → k8s_verdict / rocketmq_verdict / flink_verdict` | `executor.py` | 巡检执行器直接调用三套判定层 |
| `alert_engine → k8s_verdict / rocketmq_verdict / flink_verdict` | `alert_engine.py` | 告警判定复用同一套三色结论 |
| `dao → k8s_verdict / rocketmq_verdict / flink_verdict` | `dao/k8s_clusters.py` 等 | DAO 只读取判定结果字段，不重新判定 |
| `web → bundle_import / weekly_report / timeseries` | `routes_bundle.py`、`routes_monitoring_reports.py` | 页面触发导入、周报装配、时序查询 |
| `executor → llm` | `executor.py` | 巡检完成后 fire-and-forget 生成 AI 解读 |
| `scheduler → reporter` | `scheduler.py` | 定时任务产周报/日报文件 |
| `smoke_app / api_call_stats → web` | `smoke_app.py`、`api_call_stats.py` | 冒烟入口与看板装配复用 `create_app` |

## 四、怎么复查

```bash
# 1. 结构扫描（graphify，标准库 AST，不联网）
python3 ~/.workbuddy/skills/graphify/run.py --command=scan --path=iims_server --output=/tmp/graph.json

# 2. 粗看包级依赖（本文件第二节即由同类规则产出）
grep -rn "from iims_server\.\|from \.\." iims_server --include="*.py" | grep -v __pycache__

# 3. 确认没有反向边（应为空）
grep -rn "import .*web" iims_server/core iims_server/dao --include="*.py"
```
