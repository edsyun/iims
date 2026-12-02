# state.md — 当前交接状态

> 切换进来的代理先读本文件，不用重新问一遍。约定看 [`AGENTS.md`](AGENTS.md)，
> 导航看 [`docs/README.md`](docs/README.md)，坑看 [`避坑.md`](避坑.md)，逐次改动看 [`时间线.md`](时间线.md)。

- **最后更新**：2026-12-02 23:39（自动）
- **分支**：`develop`（`workbuddy/develop-87e6069c` 等临时分支已于 2026-12-02 清理完毕）
- **HEAD / 远端**：`b37430d0`（`origin/develop` = `58fa86a5`；自动同步于 2026-12-02 23:39）
- **工作区**：干净

## 一句话现状

代码知识索引选型闭环：调研 → PoC（方案 B/C）→ 产品化 `deploy/kb` → 文档沉淀与目录整理。
企微告警通知（2026-11-27，迁移 0039 + `wecom_notify.py` + 配置包兼容）已完成，全量测试 2829 passed / 158 skipped；
详见 [`2026-11-27-wecom-alert-notify-planning.md`](docs/plans/2026-11-27-wecom-alert-notify-planning.md)。
以上成果均已推 `origin/develop` 与 `origin/master`。

## 已测通（实证）

| 能力 | 结果 | 证据 |
|---|---|---|
| 方案 C + DeepSeek 建图 | 300 节点 / 515 边 / 11 社区，1m40s，$0.043 | `docs/poc/PoC-实测报告.md` §9 |
| 方案 C + 本地 omlx | 379 / 623 / 41，21m20s，零出网，比云版细但慢 13 倍 | 同上 §11 |
| 方案 B 全仓问答 | 537 块 / 10m49s / 68MB；首问 674s，二次 6.6s | 同上 §13 |
| 本地流程 HTML 增量 | 改 1 文件 → 2 秒、零 LLM，379→380 节点 | 生成物在 `$HOME/.iims-poc/` |
| `deploy/kb` 链路 | up/reindex/ask 全通；544 块 / 12m16s，二次 9.4s | `deploy/kb/README.md` |
| 流程文档 2 篇 | 巡检 7 阶段 + 权限 3 图，行号已核实 | `docs/poc/*业务流程说明.md` |
| 文档整理 | 断链 154→119（新增 0）、孤儿 0、verify 24 篇 0 问题 | 提交 `dcfd2c65` |

## 环境与入口（别重复搭）

- **omlx**：`127.0.0.1:8000/v1`，Qwen3.6-35B-A3B-4bit（窗口 131072）+ bge-m3-mlx-4bit；`~/.omlx/model_settings.json` 已调优（见 `避坑.md` 第 1 条）
- **密钥**：仓库根 `.env` 不在此 worktree，真实位置 `/Users/zhangxc/workspace/pspprj/psp-iims/.env`；`deploy/kb/.env` 已生成（600、gitignore）
- **KB 服务**：容器 `kb-deepwiki`，前端 3000 / API 8001，healthy；索引 `~/.kb-index/deepwiki`（68MB）
- **生成物**：`$HOME/.iims-poc/`（graphify）；`/tmp/poc-graphify`（venv，供重跑）

## 下一步

1. 全量 Graphify + DeepSeek 曾中止（8/36，用户要求停止），半成品已清；如需全量从零跑 `--force`（36 chunk，$1–2）。
2. KB 索引建于 21:03，之后代码有提交（文档为主）；问答与代码不符时跑 `deploy/kb/scripts/reindex.sh --yes`。
3. `docs/dev/reference/` 未随最新代码重生成，但数字（210 路由 / 57 表）经 `extract.py` 复核仍准、`verify.py` 0 问题，**非必须**；代码再变才按 `scripts/docsgen/` 重跑。

## 交接注意

- **强制同步**：实质改动后更新本文件与 `时间线.md`，踩坑追加 `避坑.md`；post-commit 钩子自动补时间线并刷新 HEAD（主题 `chore(handoff):` 防递归）。
- `develop` 在另一个 worktree（`/Users/zhangxc/workspace/pspprj/psp-iims`）被检出，本目录不能 checkout；用 `git push origin HEAD:develop` 更新远端，那边自行 `git pull`。
- 历史规划稿/提示词仍以纯文本提旧截图路径 `user-manual/images/`，按"不改历史"保留。
- "文档说一套、代码另一套"时回读代码为准；RAG 行号会漂（见 `避坑.md` 第 12 条）。
