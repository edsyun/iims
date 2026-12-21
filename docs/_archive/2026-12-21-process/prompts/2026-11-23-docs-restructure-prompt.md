# IIMS docs/ 目录重构提示词（面向开源开发者的信息架构）

> 生成日期：2026-11-23
> 核验对象：develop `c0dbf80c`
> 定位：[`docs/prompts/2026-11-23-apache2-opensource-execution-prompts.md`](2026-11-23-apache2-opensource-execution-prompts.md)
> 的前置步骤——在提示词 3（orphan 公开仓生成）**之前**执行最合适：重构顺手产出
> 「公开保留 / 公开排除」映射表，提示词 3 直接消费。
> 拍板背景：Gitee / Apache-2.0 个人版权 / 仓库名 `iims` / 客户授权暂无（最严口径）。

---

## 0. 现状核验（2026-11-23 逐项验证，执行前请复核）

### 0.1 目录现状（共约 173 个文件）

| 目录 | 文件数 | 判断 |
| --- | --- | --- |
| `docs/designs/` | 49 | 设计决策库，公开价值最高；含真实 IP 的稿件待脱敏（提示词 2 下批） |
| `docs/dev/` | 19 | 开发者文档（架构 / 测试 / 踩坑 / 运维 / 发布），公开保留主体 |
| `docs/plans/` | 13 | 内部规划与执行过程稿，含内部决策细节 → 公开默认排除 |
| `docs/prompts/` | 25 | AI 提示词，含内网检索模式 → 公开默认排除；**仓库约定它是生成 prompt 默认保存位置（AGENTS §8.1），不得迁移** |
| `docs/user-guide/` | 34 | 用户手册 + 28 张截图（截图逐张核验重拍待做，提示词 2 E） |
| `docs/_archive/` | 29 | v1.0 归档体系（`2229d9eb` 建立）→ 公开仓排除；**本任务一律不碰** |
| `docs/reference/` | 1 | 只剩 `other/README.md` 墓碑——实体已全部出库，分类已失义 |
| `docs/req/` | 3 | `hosts.sample.json` + 2 份内部规划稿；无客户标识命中 |
| `docs/ui/`、`docs/superpowers/` | 已删除 | `3a5d49ae` 清理，视觉稿未归档直接删除（git 历史可追回） |

### 0.2 本次重构必须顺带修的死引用（今日清理的遗留，已核验）

| 位置 | 问题 |
| --- | --- |
| `README.md:119-128` | 「界面预览」整节引用不存在的 `docs/ui/*.html`（4 个视觉稿已删） |
| `AGENTS.md` 行 15 / 45 / 153 / 169 / 596 / 598 | 引用 `docs/ui` 与 `docs/superpowers`（行号以执行时 grep 为准） |
| `AGENTS.md` §8.1 | 分类规则表仍把 `superpowers/`、`ui/` 列为"已有子目录"，`reference/` 规则已失义——**规则本身过时，必须整体重写**，否则后续代理按旧规则归档文件 |
| `docs/dev/design-workbench.md` | 内容是"docs/ui 设计稿约定"，目标目录已不存在 → 归档或改写为下线说明 |

### 0.3 硬约束

- 敏感面：**17 个文件**（不含 `_archive` 与今日方案文档）仍含 `tcc-cloud / 10.178. / cdf-hn`——
  属提示词 2 下批脱敏。**重构只动位置、零内容改动**，且不得把待脱敏文件挪进"公开保留"区。
- 仓库无链接检查器（AGENTS §6 明确无 lint / formatter）——本任务**新建**
  `scripts/check_doc_links.py`（相对链接存在性校验），这是新工具，不是"发明 lint 命令"。

---

## 提示词（可整体复制）

```text
你是文档信息架构师。仓库路径：/Users/zhangxc/.zcode/worktrees/fcea/psp-iims（develop 分支）。
任务：把 docs/ 按内容功能重新规划目录结构，目标读者是首次接触本仓库的开源开发者
（平台 Gitee、Apache-2.0 个人版权已拍板），同时不破坏内部仓库的工作流。
分两步走：先产出方案并停下等人工确认，批准后再执行移动。

—— 第一步：盘点与方案（产出 docs/plans/2026-11-23-docs-restructure-plan.md，停下等确认）——

1. 用 git ls-files 盘点 docs/ 全部文件的现状（当前 8 个子目录；ui/superpowers/workbench/
   exports 已删除），逐目录标注四类归属：公开保留 / 公开排除（orphan 公开仓不带）/
   待脱敏后保留 / 归档。
2. 给出目标信息架构，必须满足以下开源开发者阅读路径：
   - 陌生人 5 分钟链路：README → 快速开始 → 用户手册 → 架构总览 → CONTRIBUTING；
   - 「怎么用 / 怎么改 / 为什么这么设计 / 历史沿革」四层清晰分离；
   - 目录名用开源社区惯例（英文小写），目录内容仍是中文；
   - 每个一级目录一个 README.md（不超过 10 行：这个目录是什么、入口文件是谁）。
3. 产出迁移映射表：{原路径, 目标路径, 理由, 需同步修改的引用方}，必须全量覆盖
   （映射行数 + 显式保留说明 = 盘点总数）。以下强制决策不得违反：
   - docs/prompts/ 保持原位不动——AGENTS §8.1 规定它是生成 prompt 的默认保存位置，
     迁移会破坏约定与既有引用；方案中标注"公开仓默认排除"。
   - docs/reference/ 撤销分类：墓碑 README 的信息并入 docs/_archive/README.md，目录删除。
   - docs/req/ 撤销分类：hosts.sample.json 并入 docs/dev/ 或 tests/fixtures/
     （给出取舍理由）；两份内部规划稿并入 docs/plans/ 或 docs/_archive/，按内容判断。
   - user-guide/ 是否更名（如 guide/）：给出收益与改链成本，倾向保守——改名收益
     不明显就保留原名。
   - plans/ 与 designs/ 的边界写清楚（designs = 已实现/已定稿的设计规格；
     plans = 规划与执行过程稿），并把"公开仓排除 plans/ prompts/ _archive/ 及全部
     待脱敏文件"写成机器可读的排除清单（YAML 或表格），供提示词 3 的 orphan
     公开分支直接消费。
4. 死引用清理与规则重写：
   - README「界面预览」死节删除（docs/ui 已不存在，视觉稿不进公开仓）；
   - AGENTS.md 中全部 docs/ui / docs/superpowers 引用清理（grep 实际结果为准）；
   - AGENTS.md §8.1 分类规则表整体重写，新规则必须与磁盘现状一致，
     并写明"新增文档归哪类"的判定流程。
   - docs/dev/design-workbench.md 处置：归档到 _archive/ 或改写为工作流下线说明。
5. 新建 scripts/check_doc_links.py：递归校验 README、AGENTS.md、docs/ 内全部相对
   链接指向的文件存在，输出断链清单，退出码 0/1 可当门禁；CI 接入留给提示词 4，
   本任务先保证手动可跑。
6. 回滚方案：整分支操作；给出提交拆分建议使每个提交可独立 revert。

—— 第二步：执行（方案获人工批准后）——

7. 按映射表移动，一律用 git mv 保留历史，内容零改动（脱敏是提示词 2 下批的事）；
   每完成一个目录组跑一次 scripts/check_doc_links.py，保持零断链。
8. 提交拆分：方案文档一个提交、迁移执行一个提交、AGENTS/README 规则重写一个提交、
   链接校验脚本一个提交——逐个可 revert。

约束：
- 不删除任何文件（只移动与改写引用）；docs/_archive/ 一律不碰。
- 不得把含 tcc-cloud / 10.178. / cdf-hn / dfrhn 的文件挪进"公开保留"目录：
  映射前先对每个候选文件 grep 核验，拿不准的默认公开排除——客户授权暂无，最严口径。
- 全程离线；完成后跑全量 pytest -q 确认全绿（docs 移动理论上不影响测试，以实测为准）。
- 面向用户的文案一律中文；新写的目录 README 用中文。
```

---

## 验收清单（机器可验证）

| # | 检查 | 通过判据 |
| --- | --- | --- |
| 1 | 方案文档存在且映射全量覆盖 | 映射行数 + 显式保留说明 = `git ls-files docs/ \| wc -l` |
| 2 | 死引用清零 | `grep -rn "docs/ui\|docs/superpowers" README.md AGENTS.md docs/dev/` 空输出（_archive 除外） |
| 3 | 链接校验 | `python scripts/check_doc_links.py` 退出码 0 |
| 4 | 历史保留 | 抽查 3 个移动文件 `git log --follow` 可追溯到原路径 |
| 5 | 测试 | `pytest -q` 全绿（当前基线 3872 passed / 120 skipped） |
| 6 | 公开排除清单 | 机器可读格式存在，且不含任何含客户标识的文件（grep 复核） |
| 7 | 规则与现实一致 | 按 AGENTS §8.1 新规则抽查 3 个新文件能唯一归位 |
