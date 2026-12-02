# docs/ 目录重构方案（面向开源开发者的信息架构）

> 日期：2026-11-23　执行依据：[`docs/prompts/2026-11-23-docs-restructure-prompt.md`](../prompts/2026-11-23-docs-restructure-prompt.md)
> 基线：develop `c0dbf80c`（盘点总数 173 个文件）　拍板背景：Gitee / 个人版权 / 客户授权暂无（最严口径）

## 0. 结论

`designs / dev / plans / prompts / user-guide` 五个目录的**分类学本身是健全的**，不推倒重来；
本次重构做四件事：① 撤销两个失义目录（`reference/` 只剩墓碑、`req/` 是三个杂件）；
② 补齐导航层（docs 总入口 + 每目录 README）；③ 清理 ui/superpowers 删除后的死引用并重写
AGENTS §8.1 分类规则；④ 产出机器可读的公开排除清单，供提示词 3 直接消费。

## 1. 目标结构

```
docs/
├── README.md        ★新增：目录总导航（怎么用 / 怎么改 / 为什么 / 过程稿 / 历史 五层入口）
├── designs/         设计决策库（49 个，含 6 个待脱敏 → 公开排除）
├── dev/             开发者文档（19 → 18 个，design-workbench 归档；含 6 个待脱敏）
├── plans/           规划与执行过程稿（13 → 14 个；整目录公开排除）
├── prompts/         AI 提示词（25 个；整目录公开排除；不迁移——AGENTS §8.1 保存位置约定）
├── user-guide/      用户手册（34 → 35 个，hosts.sample 并入；正文与截图公开排除）
└── _archive/        历史归档（29 → 31 个；整目录公开排除；本任务唯一允许扩充的归档区）
```

撤销：`docs/reference/`（墓碑信息并入 `_archive/README.md`）、`docs/req/`（三件分流）。
不更名 `user-guide/`：改名收益不明显、改链成本实打实（保守取向）。

## 2. 迁移映射表（全量覆盖核对：173 = 保留 168 + 显式移动 4 + 合并后删除 1）

| # | 原路径 | 去向 | 理由 | 需改引用 |
| --- | --- | --- | --- | --- |
| 1 | `docs/req/hosts.sample.json` | `docs/user-guide/hosts.sample.json` | 主机导入功能的用户侧示例；**含真实内网 IP（10.196.x）→ 公开排除待脱敏** | 无（此前无引用） |
| 2 | `docs/req/主机监控Web界面-实施规划.md` | `docs/plans/`（原名保留） | 已实施完成（S0–S7）的规划稿，保留作决策记录 | 无 |
| 3 | `docs/req/零售终端平台巡检-功能规划.md` | `docs/_archive/` | 2026-09 陈旧未实现稿，已被实际产品演进取代 | 无 |
| 4 | `docs/dev/design-workbench.md` | `docs/_archive/design-workbench.md` | 描述的 `docs/ui/` 工作流已随视觉稿删除而下线 | AGENTS.md 行 15 表行移除 |
| 5 | `docs/reference/other/README.md` | 删除（内容并入 `_archive/README.md`） | reference 分类撤销 | 无 |

新增（不在盘点基数内）：`docs/README.md`、5 份目录 README（designs / dev / plans / prompts /
user-guide）、`scripts/check_doc_links.py`、`docs/assets/2026-11-23-public-exclusions.yml`。

## 3. 死引用清理清单（今日 ui/superpowers 删除的遗留）

| 位置 | 处置 |
| --- | --- |
| README「界面预览」节（`docs/ui/` 四个视觉稿表格） | 删除视觉稿表格，保留一行指向 user-guide 实拍截图 |
| AGENTS.md 行 15（design-workbench 表行） | 随 #4 归档移除 |
| AGENTS.md 行 45（§1 形态表的 `docs/ui/` 行） | 移除 |
| AGENTS.md 行 153（`docs/superpowers/specs/ 或 docs/designs/`） | 改为 `docs/designs/` |
| AGENTS.md 行 169（host-overview 设计稿列引用 `docs/ui/...html`） | 改为指向设计稿本身 |
| AGENTS.md 行 596 / 598（§8.1 已有子目录清单） | 随 §8.1 整体重写处理 |
| `_archive/README.md`「对应最终设计稿仍保留在 docs/superpowers/specs/」 | 改为指向 designs / 归档实况 |

## 4. 公开排除清单

见 [`2026-11-23-public-exclusions.yml`](../assets/2026-11-23-public-exclusions.yml)（机器可读，提示词 3 直接消费）：
整目录排除 `plans/ prompts/ _archive/`；逐文件排除 6 designs + 6 dev + 4 user-guide + hosts.sample；
`user-manual/images/` 28 张截图人工核验（提示词 2 E）通过前整目录排除。
扫描口径：`tcc-cloud / 10.178. / 10.190. / 10.191. / 10.196. / cdf-hn / dfrhn / 中免`（含 10/8 内网段兜底）。

## 5. 提交拆分（逐个可 revert）

1. `docs(plans)`：本方案 + 排除清单（纯新增）
2. `docs`：死引用清理 + design-workbench 归档（README / AGENTS 修复）
3. `chore(scripts)`：`scripts/check_doc_links.py` 链接校验（跑通零断链）
4. `refactor(docs)`：迁移执行 + docs/README + 各目录 README + _archive 扩充
5. `docs`：AGENTS §8.1 分类规则整体重写

回滚：任一提交 `git revert` 即可；迁移全部 `git mv`，`git log --follow` 可追溯。
