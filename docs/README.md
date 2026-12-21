# docs 目录导航

按「怎么用 → 怎么改 → 为什么 → 历史」组织（过程稿已于 2026-12-21 整体归档入
`_archive/2026-12-21-process/`）；分类规则见 [`AGENTS.md`](../AGENTS.md) §8.1，
新增文档先按规则归位再动笔。

**两份入口的分工**：`AGENTS.md` 放**约定**（硬性边界、实现规则、子文档清单），
本文件只放**导航**（去哪儿找）。想知道"能不能这么改"看 AGENTS，想知道"去哪篇文档"看这里。

| 目录 | 内容 | 适合谁 |
|---|---|---|
| [`../README.md`](../README.md) | 快速开始与功能总览 | 所有人（第一入口） |
| [`user-guide/`](user-guide/) | 用户手册（现行唯一权威 `user-manual.md`；截图/样式/样例在 `assets/`） | 使用者 |
| [`dev/`](dev/) | 开发者文档：架构、测试、踩坑、运维与部署；项目导航 16 入口勾选状态对照表见 [`project-nav-modules-reference.md`](dev/project-nav-modules-reference.md) | 贡献者（流程另见根 [`CONTRIBUTING.md`](../CONTRIBUTING.md)） |
| [`dev/reference/`](dev/reference/) | **代码参考**：架构分层、8 个包、225 条路由、59 张表、4 条主链路；机械抽取 + 本地模型撰写（入口 [`README`](dev/reference/README.md)） | 动代码前查「现在长什么样」 |
| [`dev/agent-notes/`](dev/agent-notes/) | **代理约定明细**：服务端能力、指标不变量、AOCI 协议、常用命令（从 AGENTS.md 下沉，按需读） | 代理接手 / 查"为什么不能这么改" |
| [`designs/`](designs/) | 设计决策库：每个能力的规格、口径与取舍 | 想知道「为什么这么设计」的人 |
| [`assets/`](assets/) | 非 Markdown 资产：建库脚本 `iims-schema.sql`、建表授权 SQL、公开排除清单 yml | 需要原始脚本/配置时 |
| [`_archive/`](_archive/) | 历史归档，仅供追溯（公开仓不携带）：`v1.0/` 过程稿、`orphans-2026-12/`、`2026-12-21-process/`（plans 全部过程稿、prompts 全部提示词、poc 全部 PoC 证据与 dev 三份一次性报告，去向见其 [README](_archive/2026-12-21-process/README.md)）、旧口径 HTML | 追溯历史时 |

## 按任务找文档

| 我要… | 去哪 |
|---|---|
| 装起来、跑第一次巡检 | 根 [`README.md`](../README.md) 快速开始 → [`user-guide/`](user-guide/) |
| 改某块代码前搞清现状 | [`dev/reference/`](dev/reference/README.md)（生成物）→ [`dev/architecture.md`](dev/architecture.md) |
| 查项目导航 16 入口的勾选状态 / key / 表单字段 | [`dev/project-nav-modules-reference.md`](dev/project-nav-modules-reference.md) |
| 知道某能力为什么这么设计 | [`designs/`](designs/) |
| 写测试 / 跑浏览器用例 | [`dev/testing.md`](dev/testing.md) / [`dev/playwright-functional-testcases.md`](dev/playwright-functional-testcases.md) |
| 查线上部署与升级 | [`dev/prod-deploy.md`](dev/prod-deploy.md) / [`dev/prod-release-update.md`](dev/prod-release-update.md) |
| 了解 M1 组合鉴别 / M2 职责分离 | 根 `AGENTS.md` 文档表 → `docs/designs/2026-12-01-*-design.md` |
| 配置飞书巡检异常通知 | [`飞书巡检轮次异常通知优化设计`](designs/2026-12-07-feishu-inspection-notify-design.md) |
| 改飞书消息样式 / 卡片 | [`飞书消息卡片化与样式优化设计`](designs/2026-12-08-feishu-card-design.md) |
| 关掉某项目的某类消息推送 | [`项目级消息推送场景开关设计`](designs/2026-12-08-notify-scene-toggle-design.md) |
| 对仓库代码提问（本地 RAG） | [`deploy/kb/README.md`](../deploy/kb/README.md) → [`dev/kb-index.md`](dev/kb-index.md) |
| 追查"阈值定义≠生效"这类 PoC 结论 | [`deploy/kb/README.md`](../deploy/kb/README.md)；过程证据在 [`_archive/2026-12-21-process/poc/`](_archive/2026-12-21-process/poc/) |
