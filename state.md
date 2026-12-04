# state.md — 当前交接状态

> 切换进来的代理先读本文件，不用重新问一遍。约定看 [`AGENTS.md`](AGENTS.md)，
> 导航看 [`docs/README.md`](docs/README.md)，坑看 [`避坑.md`](避坑.md)，逐次改动看 [`时间线.md`](时间线.md)。

- **最后更新**：2026-12-04 19:26（CI 镜像统一，手工同步）
- **分支**：`develop-local`（`develop` 在另一 worktree 被检出；远端 `develop` 已到 `4733134d`）
- **HEAD / 远端**：`2c4c244f`（本地 `develop-local`；`origin/develop` = `4733134d`，领先 2 个交接提交）
- **工作区**：有未提交改动（CI 提速：`.forgejo/ci/Dockerfile` 新增、`.forgejo/workflows/ci.yml`、
  `Dockerfile`、`docs/dev/ci-cd.md`、`image-build-guide.md`、`server-ops.md`、`state.md`、`时间线.md`）

## 一句话现状

代码知识索引选型闭环：调研 → PoC（方案 B/C）→ 产品化 `deploy/kb` → 文档沉淀与目录整理。
企微告警通知（2026-11-27，迁移 0039 + `wecom_notify.py` + 配置包兼容）已完成，全量测试 2829 passed / 158 skipped；
详见 [`2026-11-27-wecom-alert-notify-planning.md`](docs/plans/2026-11-27-wecom-alert-notify-planning.md)。
以上成果均已推 `origin/develop` 与 `origin/master`。

孤儿巡检轮次修复（2026-12-03）：进程重启遗留的 `status='running'` 行不再显示停止按钮、
项目页不再假显示"正在巡检"；判据统一收在 `executor.can_stop()`（`_stop_events`）。
全量 4061 passed / 1 skipped；唯一失败 `test_lite_path_passes_bounds_to_scan` 是 WorkBuddy
shim 违反 `mkdir(exist_ok=True)` 语义所致（见避坑.md 第 14 条），与改动无关。

侧栏一级导航分组（2026-12-04，**未提交**）：11 个入口平铺改为「组 = 全局职责」——
巡检业务 / 系统管理员 / 安全管理员 / 审计管理员，组标题取职责中文名，可见性只看能力；
「关于 IIMS」移出主导航、进内容页页脚；`/admin/duties` 页面标题改为「职责分配」。
声明表在 `iims_server/web/nav.py`，模板零 if。已测：新增 13 例全绿、全量 3956 passed
（唯一失败仍是上条 shim 噪声）、浏览器 `TC-SHELL-002` 实跑通过。
设计见 [`2026-12-04-sidebar-nav-grouping-design.md`](docs/designs/2026-12-04-sidebar-nav-grouping-design.md)。
**下一步**：提交本改动，再与 `develop`（已到 2.0.1，领先 3 个提交）合并。

CI 提速与镜像统一（2026-12-04 晚，**未提交**）：所有镜像底座统一为
`python:3.14.2-slim-linuxarm64`（生产 Dockerfile 两阶段 + CI 派生镜像）。新增 `.forgejo/ci/Dockerfile`
把 node/git/依赖/gitleaks 一次烘进 `iims-ci:py314`，工作流删掉每次 apt / 全量 pip / curl 下载三步。
已实测：Python 3.14.2 下 `3959 passed / 120 skipped`，ruff / Qt / gitleaks / 文档 / 版本 /
开源门禁 / pip-audit 全绿。唯一红项是覆盖率 **89.49% < 90%**：容器无 playwright，
120 个 browser 用例 skip（本地有 playwright 时过线）；阈值未擅自下调，待定夺。
详见 [`docs/dev/ci-cd.md`](docs/dev/ci-cd.md) §2.1。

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
| 孤儿巡检轮次修复回归 | 局部 85 + 项目页 159 全绿；变异探针双向变红（恒 True→3 红 / 恒 False→2 红） | `tests/test_server_inspection.py` 新增 2 例、改 3 例 |

## 环境与入口（别重复搭）

- **omlx**：`127.0.0.1:8000/v1`，Qwen3.6-35B-A3B-4bit（窗口 131072）+ bge-m3-mlx-4bit；`~/.omlx/model_settings.json` 已调优（见 `避坑.md` 第 1 条）
- **密钥**：仓库根 `.env` 不在此 worktree，真实位置 `/Users/zhangxc/workspace/pspprj/psp-iims/.env`；`deploy/kb/.env` 已生成（600、gitignore）
- **KB 服务**：容器 `kb-deepwiki`，前端 3000 / API 8001，healthy；索引 `~/.kb-index/deepwiki`（68MB）
- **生成物**：`$HOME/.iims-poc/`（graphify）；`/tmp/poc-graphify`（venv，供重跑）

## 下一步

1. 全量 Graphify + DeepSeek 曾中止（8/36，用户要求停止），半成品已清；如需全量从零跑 `--force`（36 chunk，$1–2）。
2. KB 索引建于 21:03，之后代码有提交（文档为主）；问答与代码不符时跑 `deploy/kb/scripts/reindex.sh --yes`。
3. `docs/dev/reference/` 未随最新代码重生成，但数字（210 路由 / 57 表）经 `extract.py` 复核仍准、`verify.py` 0 问题，**非必须**；代码再变才按 `scripts/docsgen/` 重跑。
4. CI 改动未提交：先与远端 `develop`（`4733134d`）合并（保留其 `--skip-editable` 修复——新工作流已含），
   合并在跑 CI 的机器执行一次 `docker build -t iims-ci:py314 -f .forgejo/ci/Dockerfile .`。
5. 待定夺：覆盖率 90% 门禁在 CI（无 playwright）下实测 89.49%。选项：CI 装 Chromium 跑 browser 车道，
   或把 browser 用例从覆盖率统计中显式排除（不改阈值），或正式下调阈值。**不要静默改阈值**。

## 交接注意

- **强制同步**：实质改动后更新本文件与 `时间线.md`，踩坑追加 `避坑.md`；post-commit 钩子自动补时间线并刷新 HEAD（主题 `chore(handoff):` 防递归）。
- `develop` 在另一个 worktree（`/Users/zhangxc/workspace/pspprj/psp-iims`）被检出，本目录不能 checkout；用 `git push origin HEAD:develop` 更新远端，那边自行 `git pull`。
- 历史规划稿/提示词仍以纯文本提旧截图路径 `user-manual/images/`，按"不改历史"保留。
- "文档说一套、代码另一套"时回读代码为准；RAG 行号会漂（见 `避坑.md` 第 12 条）。
