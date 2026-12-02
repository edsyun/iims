# state.md — 当前交接状态

> **切换进来的代理先读本文件**，不用重新问一遍。
> 约定看 [`AGENTS.md`](AGENTS.md)，文档导航看 [`docs/README.md`](docs/README.md)，
> 踩过的坑看 [`避坑.md`](避坑.md)，逐次改动看 [`时间线.md`](时间线.md)。

- **最后更新**：2026-12-02 23:11（自动）
- **分支**：`workbuddy/develop-87e6069c`
- **HEAD / 远端**：`d02b8c1d`（`origin/develop` = `b242289a`；自动同步于 2026-12-02 23:11）
- **工作区**：干净，无待提交改动

## 一句话现状

代码知识索引选型已完成闭环：调研 → PoC（方案 B/C）→ 团队产品化（`deploy/kb`）→ 文档沉淀与目录整理。
**所有成果已提交并推送到 `origin/develop` 与 `origin/master`**（2026-12-02 23:04 master 快进至同一提交），本机索引服务在跑。

## 已测通（都有实证）

| 能力 | 验证结果 | 证据 |
|---|---|---|
| 方案 C + DeepSeek 建图 | 300 节点 / 515 边 / 11 社区，extract 1m40s，$0.043 | `docs/poc/PoC-实测报告.md` §9 |
| 方案 C + 本地 omlx 建图 | 379 / 623 / 41，21m20s，**零出网**，比云版细但慢 13 倍 | 同上 §11 |
| 方案 B 全仓库问答 | 537 块索引 10m49s / 68MB；首问 674s，二次 6.6s | 同上 §13 |
| 本地流程 HTML 增量刷新 | 改 1 个文件 → **2 秒、零 LLM**，379→380 节点 / 624 边 | `docs/poc/graphify-input`（已迁 `$HOME/.iims-poc/`） |
| `deploy/kb` 生产化链路 | `up.sh` + `reindex.sh` + `ask.sh` 全通；544 块 / 12m16s，二次 9.4s | `deploy/kb/README.md` |
| 巡检流程文档 | 7 阶段 + 全景图 + 时序图，11 条规则，代码行号已核实 | `docs/poc/巡检业务流程说明.md` |
| 用户与权限流程文档 | 3 张图（含职责审批状态机与跨角色时序），代码行号已核实 | `docs/poc/用户与权限流程说明.md` |
| 文档结构整理 | 断链 154→119（新增 0）、现行目录孤儿 0、`verify.py` 24 篇 0 问题 | 提交 `dcfd2c65` |

## 环境与入口（别重复搭）

- **omlx**：`http://127.0.0.1:8000/v1`，模型 `Qwen3.6-35B-A3B-4bit`（窗口 131072）+ `bge-m3-mlx-4bit`；配置 `~/.omlx/model_settings.json` 已调优（详见 `避坑.md` 第 1 条）
- **密钥**：仓库根 `.env` **不在这个 worktree**，真实位置 `/Users/zhangxc/workspace/pspprj/psp-iims/.env`；`deploy/kb/.env` 已生成（600、gitignore）
- **KB 服务**：容器 `kb-deepwiki`，前端 3000 / API 8001，当前 healthy；索引缓存 `~/.kb-index/deepwiki`（68MB）
- **PoC 生成物**：`$HOME/.iims-poc/`（graphify 图与迷你仓库，已移出 docs）
- **工具环境**：`/tmp/poc-graphify`（graphify venv），保留供重跑

## 未完成 / 下一步（按优先级）

1. **全量 Graphify + DeepSeek 建图曾中止**（8/36，用户要求停止），半成品已清理。若需要全量图，从零重跑 `graphify extract /tmp/iims-full --force`；预计 36 chunk、$1–2。
2. **KB 索引建于 21:03**，之后代码又有提交（文档整理为主）。若发现问答与代码不一致，跑 `deploy/kb/scripts/reindex.sh --yes`。
3. **`docs/dev/reference/` 未随最新代码重生成**。当前数字（210 路由 / 57 表）经 `extract.py` 复核仍准确、`verify.py` 0 问题，**不是必须做**；若代码再变，按 `scripts/docsgen/` 流程重跑。
4. **历史规划稿/提示词仍以纯文本提旧截图路径** `user-manual/images/`，按"不改历史记录"原则保留（现行文档、排除清单、截图脚本均已更新）。
5. **不要重做**：已调好的 omlx 配置、已入库的 `deploy/kb`、已迁入 `docs/poc` 的 PoC 证据、已同步的 README/AGENTS。

## 交接注意

- **交接同步是强制动作**：每次实质改动后更新本文件与 `时间线.md`，踩坑后追加 `避坑.md`；
  本地 `post-commit` 钩子会调用 `scripts/handoff_sync.py` 自动补时间线并刷新 HEAD。
- `develop` 在另一个 worktree（`/Users/zhangxc/workspace/pspprj/psp-iims`）被检出，本目录**不能 checkout develop**；更新远端用 `git push origin HEAD:develop`，那个目录需要自行 `git pull`。
- 任何"文档说一套、代码另一套"的判断，回读代码为准；RAG 行号会漂（详见 `避坑.md` 第 12 条）。
