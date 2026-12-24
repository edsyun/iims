# 代码参考（docs/dev/reference）

> 面向「我要改这块代码」的**代码级参考**：结构、接口、表、依赖、流程各一份，事实来自当前源码与迁移。
> 设计与取舍**不在这里**——那是 [`docs/designs/`](../../designs/) 的职责；本目录只回答「现在长什么样」。

## 一、按用途分四组

| 组 | 回答的问题 | 什么时候看 |
| --- | --- | --- |
| [`architecture/`](architecture/) | 系统怎么分层、模块怎么依赖、改动该放哪一层 | 第一次读代码 / 加新模块前 |
| [`modules/`](modules/) | 每个包内部有什么、对外暴露什么、有哪些硬约束 | 改某个包之前 |
| [`api/`](api/) | 264 条路由分别在哪、谁鉴权、什么状态码 | 改页面、加接口、排查 404/400 |
| [`data/`](data/) | 70 张表、列定义、表间关系、49 次迁移怎么演进 | 加表、改列、写 SQL 前 |
| [`flows/`](flows/) | 巡检、告警、报告、鉴权、部署五条主链路的时序 | 排查「为什么没触发」「为什么没通知」 |

## 二、文档清单

**架构（3 篇人工校订 + 1 份交互图谱）**

| 文档 | 内容 |
| --- | --- |
| [`architecture/layering.md`](architecture/layering.md) | 五层结构、四条承重边界、`web` 直连 SQL 的 4 处既有例外 |
| [`architecture/module-map.md`](architecture/module-map.md) | 8 个包的职责边界、顶层模块七分组、按改动意图定位表 |
| [`architecture/dependency-graph.md`](architecture/dependency-graph.md) | 包级依赖图与邻接表、顶层模块关键边、复查命令 |
| [`graph/graph.html`](graph/graph.html) | **交互图谱**：205 个文件 / 1101 条文件级依赖，滚轮缩放、拖拽、搜索、按包过滤、点节点看邻居 |

**模块（8 篇，每包一篇）**

| 文档 | 规模 | 内容 |
| --- | --- | --- |
| [`modules/core.md`](modules/core.md) | 29 文件 / 12,320 行 | 巡检内核：模型、检查器、阈值、报告渲染 |
| [`modules/dao.md`](modules/dao.md) | 42 / 15,400 | 数据访问：每张业务表一个模块，行级 scope |
| [`modules/web.md`](modules/web.md) | 44 / 23,432 | 路由、依赖注入、渲染管线、模板 |
| [`modules/collector.md`](modules/collector.md) | 11 / 3,189 | SSH / Flink / RocketMQ / K8s 纯采集 |
| [`modules/db_tools.md`](modules/db_tools.md) | 6 / 1,677 | 表结构、变更脚本、对账工具 |
| [`modules/reporter.md`](modules/reporter.md) | 5 / 1,249 | HTML 日报与 Excel 周报渲染 |
| [`modules/llm.md`](modules/llm.md) | 5 / 773 | 提示词、脱敏、校验、网关调用 |
| [`modules/agent_scripts.md`](modules/agent_scripts.md) | 1 / 58 | 主机侧脚本载体 |

**接口（7 篇，按业务域拆分）**

| 文档 | 覆盖 |
| --- | --- |
| [`api/auth-admin.md`](api/auth-admin.md) | 登录/会话/MFA、用户与角色、治理审批、模型设置、配置包 |
| [`api/projects-assets.md`](api/projects-assets.md) | 首页与项目、应用目标、数据库实例、主机与 agent、CMDB |
| [`api/monitoring-inspection.md`](api/monitoring-inspection.md) | 监控总览/表单/视图/报告、巡检执行、运行日志、NGX |
| [`api/alerts-ai.md`](api/alerts-ai.md) | 告警规则与记录、告警页、AI 解读、运维待办、对账、表统计 |
| [`api/middleware.md`](api/middleware.md) | Flink CDC、RocketMQ、K8s 巡检页与接口 |
| [`api/db-tools.md`](api/db-tools.md) | 数据库工具箱、慢 SQL 分析 |
| [`api/deploy-cmdb.md`](api/deploy-cmdb.md) | 部署管理（模板/需求单/执行/运行/回滚/健康）与 CMDB 部署页签 |

**数据（2 篇）**

| 文档 | 内容 |
| --- | --- |
| [`data/schema.md`](data/schema.md) | 70 张表按业务域分组 + 关键关系 + 完整列定义（机械抽取） |
| [`data/migrations.md`](data/migrations.md) | 49 次迁移的五段演进、只追加约定、升级与备份口径 |

**流程（5 篇）**

| 文档 | 内容 |
| --- | --- |
| [`flows/inspection-run.md`](flows/inspection-run.md) | 触发 → 并发巡检 → 落库 → 报告可用的链路 |
| [`flows/alerting.md`](flows/alerting.md) | 指标写入 → 阈值判定 → 抑制 → 通知 |
| [`flows/report-generation.md`](flows/report-generation.md) | 视图装配 → HTML/XLSX 渲染 → 预览与分享 |
| [`flows/auth-rbac.md`](flows/auth-rbac.md) | 登录 / MFA / 会话 / 能力校验 / 审计 |
| [`flows/deploy-lifecycle.md`](flows/deploy-lifecycle.md) | 需求单冻结 → 审批 → 锁交接执行 → 日志/终态 → 健康登记 → 回滚与保留清理 |

## 三、怎么生成、怎么更新

两条流水线，机械部分与叙述部分分开：

```
graphify（标准库 AST 扫描）→ graph.json（205 文件 / 1101 依赖边）
        ↓
scripts/docsgen/extract.py  → facts.json（包规模 / 264 路由 / 70 表 / 49 迁移 / 包级依赖）
        ↓
scripts/docsgen/gen.py      → 本地 oMLX（Qwen4-35B-A3B-4bit）撰写叙述
        ↓
scripts/docsgen/graph_html.py → graph/graph.html（205 节点 / 1101 边，单文件离线可开）
        ↓
scripts/docsgen/verify.py   → 校验文件 / 符号 / 路由 / 过时表述
```

```bash
# 前置：本地 oMLX 在 8000 端口（OpenAI 兼容），模型名见 gen.py 的 MODEL（随服务现状更新）
# 凭据走 IIMS_OMLX_API_KEY 或 ~/.omlx/settings.json，绝不入库

python3 ~/.workbuddy/skills/graphify/run.py --command=scan --path=iims_server --output=/tmp/graph.json
python3 scripts/docsgen/extract.py                 # 产出 facts.json（默认在系统临时目录）
python3 scripts/docsgen/gen.py modules             # 组名：modules / api / data / flows，可写具体 id
python3 scripts/docsgen/graph_html.py              # 重算文件级依赖，重写 graph/graph.html
python3 scripts/docsgen/verify.py                  # 退出码 0 才算过
python3 scripts/check_doc_links.py                 # 相对链接与锚点
```

**改了哪里，重跑哪一组**：新增/删除包内文件 → `modules/<包>`；改路由 → 对应 `api/<域>`；
加迁移 → `data`；改主链路 → 对应 `flows`；包级 import 变了 → 手工更新 `architecture/dependency-graph.md`。

## 四、可信度分级

| 部分 | 来源 | 可信度 | 出问题时怎么办 |
| --- | --- | --- | --- |
| 文件表、路由表、表结构与列定义、迁移清单、依赖边 | AST / SQL 机械抽取 | 高，等价于 `grep` | 重跑 extract 即可 |
| 模块叙述、流程步骤、注意事项 | 本地 35B 模型据摘要撰写 | 中，已过符号/路由/文件校验 | 以代码为准，直接改正文 |
| 分层规则、已知例外、改动指引 | 人工校订 | 高，但仍可能滞后 | 与代码冲突时改本文并在 PR 说明 |

`verify.py` 能查出的：编造的文件名、模块内不存在的函数、不存在的路由、过时表述（如桌面端）。
**查不出的**：语义错误——例如「这个函数会在 X 时被调用」但代码里没有这条路径。叙述部分的断言请回到源码确认。
