# 模块地图

> 代码参考文档 · 由 graphify 结构抽取 + 人工校订（2026-12-02）
> 统计口径：`iims_server/` 下 `.py` 文件，排除 `__pycache__`；行数含空行与注释
> 维护：文件增删后重跑 `graphify scan` 更新规模数据

## 一、总体形状

```
iims_server/                 8 个功能包 + 60 余个顶层模块
├── core/        12,017 行   巡检内核：模型、检查器、报告渲染、项目与存储
├── dao/         13,346 行   SQLite 数据访问：每张业务表一个模块
├── web/         20,430 行   FastAPI 路由 + Jinja2 模板 + 静态资源
├── collector/    3,189 行   主机 SSH / Flink / RocketMQ / K8s 的纯采集
├── db_tools/     1,677 行   数据库工具箱：表结构、变更脚本、对账
├── reporter/     1,236 行   HTML 日报 / Excel 周报渲染
├── llm/            764 行   大模型解读：提示词、脱敏、校验、缓存
└── agent_scripts/   58 行   主机 agent 侧脚本
```

顶层模块承担**编排与领域服务**，包内只放同质能力。判断一个新文件该放哪：先看它是不是
「纯采集 / 纯 SQL / 纯渲染」，是则进对应包；否则留在顶层，按领域命名为 `<领域>_<角色>.py`。

## 二、八个包的职责边界

| 包 | 一句话职责 | 不该出现的东西 |
| --- | --- | --- |
| `core` | 巡检内核：数据模型、HTTP/DB 检查器、阈值判定、HTML 报告、项目与存储目录 | Qt / FastAPI / SQLite 连接 |
| `dao` | 每个模块对应一组表，函数收 `Scope` 或 `project_id`，SQL 只在这里 | 业务判定、HTTP、模板 |
| `web` | 路由（`routes_*.py`）、依赖注入（`deps.py`）、渲染（`rendering.py`）、模板 | 直接写 SQL、直接连 SSH |
| `collector` | 只拿数据不判定：SSH、Flink REST、RocketMQ、K8s API/Prometheus | 落库、阈值判定 |
| `db_tools` | 表结构比对、变更脚本、数据对账的纯工具 | 页面、调度 |
| `reporter` | 把已装配好的视图模型渲染成 HTML / XLSX | 取数、判定 |
| `llm` | 提示词构造、出网脱敏、输出校验、调用编排 | HTTP 客户端、数据库连接 |
| `agent_scripts` | 主机侧执行的脚本载体 | 服务端逻辑 |

## 三、顶层模块分组

顶层模块不是杂物间，按角色可分七组（每组的模块名即文件名）：

| 分组 | 模块 | 说明 |
| --- | --- | --- |
| 进程装配与基础设施 | `__init__` `__main__` `cli` `smoke_app` `coreenv` `paths` `db` `migrations` `models` `logging_setup` | 入口、路径、SQLite 连接与迁移、日志装配 |
| 鉴别与授权 | `auth` `mfa` `totp` `rbac` `global_roles` `secretstore` | 登录/会话/CSRF、MFA 状态机、TOTP、能力表、职责分离、密文存取 |
| 巡检执行与调度 | `executor` `scheduler` `timeseries` `alert_engine` `retention` | 巡检线程、定时采集、时序写入、告警判定、保留清理 |
| 采集编排 | `host_collect` `agent_collect` `agent_protocol` `flink_collect` `k8s_collect` `rocketmq_collect` `host_csv` | 凭据装载 → 调 `collector` → 落库 |
| 判定层（零 I/O） | `flink_verdict` `k8s_verdict` `rocketmq_verdict` `k8s_models` | 原始指标 → 三色结论，纯函数，可单测 |
| 通知 | `notify` `email_notify` `wecom_notify` `project_notify` `ops_todo_notify` `self_check` | 飞书 / 企业微信 / SMTP，只报忧 + 去重 + 升级 |
| 大模型 | `llm_gateway` `llm_redact` `llm_settings` `ai_advisor` `slow_sql_diagnostics` | 供应商装配、两档脱敏、网关、解读编排、只读证据采集 |
| 统计、对账与配置包 | `api_call_stats` `sync_check` `cmdb_ledger` `bundle_export` `bundle_import` `weekly_report` `smtp_settings` `doris_pool` `log_query` `ngx_lite_source` | 日志聚合、DTS 对账、CMDB 装配、配置包适配、周报装配、Doris 只读查询 |

## 四、包级依赖方向

```
web ──► collector ──► core
 │        │
 │        └──► 判定层（flink/k8s/rocketmq_verdict）
 ├──► dao ──► core
 ├──► llm ──► dao
 ├──► reporter ──► core
 └──► db_tools ──► core
```

箭头是「调用/依赖」。两条结构性事实：

1. **`core` 不被任何包反向依赖**（`reporter`、`db_tools`、`collector`、`dao` 都单向指向它），
   因此 `core` 必须保持无 Web / 无 SQLite / 无 Qt。
2. **`web` 是唯一同时依赖所有包的层**，任何跨包编排都该停在 `web` 或顶层编排模块，
   不要下沉成 `dao → collector` 这种反向边。

完整边表与文件级证据见 [`dependency-graph.md`](dependency-graph.md)。

## 五、按改动意图定位

| 你要改的东西 | 先看 | 再看 |
| --- | --- | --- |
| 新增一个巡检项 | `core/checkers.py`、`core/db_checkers.py` | `core/models.py`、报告渲染 |
| 新增一张表 | `migrations.py` 末尾追加 | `dao/<域>.py`、`models.py` |
| 新增一个页面 | `web/routes_*.py` + `web/templates/` | `web/app.py` 注册顺序、`deps.py` 鉴权 |
| 新增告警类型 | `alert_engine.py` | `dao/alert_rules.py`、`notify.py` |
| 新增中间件巡检 | `collector/<x>_client.py` | `<x>_collect.py` 编排、`<x>_verdict.py` 判定 |
| 改报告版式 | `core/report.py`、`reporter/html_report.py` | `docs/dev/report-layout.md` |
