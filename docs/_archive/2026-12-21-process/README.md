# 过程稿归档（2026-12-21）

> **只读归档：本目录为只读历史区，禁止新增文件；含内网信息，禁止外发（不进公开仓）。**
> 新过程稿 / prompt / PoC 证据默认不入库，确需入库先请示仓库主人另行定落点。
> 归档件内部相对链接按归档前路径书写，可能失效；请按本 README 的原→新映射表定位。

**归档原因**：`docs/plans/`、`docs/prompts/`、`docs/poc/` 三类均为一次性过程产物
（规划 / 评审 / 整改 / 核对报告、生成提示词、PoC 现场证据），结论已并入现行设计稿
（`docs/designs/`）、开发者文档（`docs/dev/`）与 `AGENTS.md` 能力表，不再作为现行事实来源；
另含 `docs/dev/` 下三份绑定特定日期 / 特定执行的一次性报告。
全部文件 `git mv` 迁入，历史可溯。**仅供追溯，不代表当前事实**；
现行入口只认 `docs/README.md` 与 `AGENTS.md`。

## `plans/`（原 `docs/plans/`，25 份）

规划 / 实施 / 评审 / 整改 / 核对 / 执行报告类过程稿：结论已并入对应现行设计稿与代码
（"实现后回写"口径由 `docs/designs/` 与 `AGENTS.md` 承接）。
其中 `2026-11-13-v1.2-roadmap-planning.md` 的 D1-D5 决策点仍待拍板，
启用时先请示仓库主人定落点（过程稿默认不入库，`docs/plans/` 目录已撤销不重建），
并恢复 `AGENTS.md` 文档表入口。

| 原路径 | 新路径 |
|---|---|
| docs/plans/2026-11-13-openresty-iims-night-run-state.md | plans/2026-11-13-openresty-iims-night-run-state.md |
| docs/plans/2026-11-13-openresty-iims-observability-planning.md | plans/2026-11-13-openresty-iims-observability-planning.md |
| docs/plans/2026-11-13-v1.2-roadmap-planning.md | plans/2026-11-13-v1.2-roadmap-planning.md |
| docs/plans/2026-11-14-openresty-access-dashboard-planning.md | plans/2026-11-14-openresty-access-dashboard-planning.md |
| docs/plans/2026-11-17-iims功能实现核对报告.md | plans/2026-11-17-iims功能实现核对报告.md |
| docs/plans/2026-11-18-dts-reconciliation-planning.md | plans/2026-11-18-dts-reconciliation-planning.md |
| docs/plans/2026-11-18-llm-aiops-planning.md | plans/2026-11-18-llm-aiops-planning.md |
| docs/plans/2026-11-20-unified-ops-portal-planning.md | plans/2026-11-20-unified-ops-portal-planning.md |
| docs/plans/2026-11-23-cache-mechanism-assessment-planning.md | plans/2026-11-23-cache-mechanism-assessment-planning.md |
| docs/plans/2026-11-23-desensitize-execution-report.md | plans/2026-11-23-desensitize-execution-report.md |
| docs/plans/2026-11-23-docs-restructure-plan.md | plans/2026-11-23-docs-restructure-plan.md |
| docs/plans/2026-11-23-open-source-compliance-plan.md | plans/2026-11-23-open-source-compliance-plan.md |
| docs/plans/2026-11-27-wecom-alert-notify-findings-planning.md | plans/2026-11-27-wecom-alert-notify-findings-planning.md |
| docs/plans/2026-11-27-wecom-alert-notify-planning.md | plans/2026-11-27-wecom-alert-notify-planning.md |
| docs/plans/2026-12-01-enterprise-security-mlps3-preassessment-report.md | plans/2026-12-01-enterprise-security-mlps3-preassessment-report.md |
| docs/plans/2026-12-01-rbac-menu-permission-prd-final-review.md | plans/2026-12-01-rbac-menu-permission-prd-final-review.md |
| docs/plans/2026-12-01-rbac-menu-permission-prd-v2-review.md | plans/2026-12-01-rbac-menu-permission-prd-v2-review.md |
| docs/plans/2026-12-01-rbac-menu-permission-prd-v4-traceability.md | plans/2026-12-01-rbac-menu-permission-prd-v4-traceability.md |
| docs/plans/2026-12-01-rbac-menu-permission-review-report.md | plans/2026-12-01-rbac-menu-permission-review-report.md |
| docs/plans/2026-12-02-m1-m2-security-code-review.md | plans/2026-12-02-m1-m2-security-code-review.md |
| docs/plans/2026-12-02-m1-m2-security-remediation-report.md | plans/2026-12-02-m1-m2-security-remediation-report.md |
| docs/plans/2026-12-05-full-code-review-report.md | plans/2026-12-05-full-code-review-report.md |
| docs/plans/2026-12-07-feishu-inspection-notify-plan.md | plans/2026-12-07-feishu-inspection-notify-plan.md |
| docs/plans/README.md | plans/README.md |
| docs/plans/主机监控Web界面-实施规划.md | plans/主机监控Web界面-实施规划.md |

## `prompts/`（原 `docs/prompts/`，22 份）

AI 生成提示词的历史执行记录：提示词对应的产出已实现并回写进设计稿 / 代码，
prompt 本体仅留档（`AGENTS.md` §8.1 原"生成的 prompt 默认保存位置"规则随之失效，
新 prompt 不再单独立目录归档）。

| 原路径 | 新路径 |
|---|---|
| docs/prompts/2026-11-13-openresty-access-dashboard-prompt.md | prompts/2026-11-13-openresty-access-dashboard-prompt.md |
| docs/prompts/2026-11-17-api-call-stats-prompt.md | prompts/2026-11-17-api-call-stats-prompt.md |
| docs/prompts/2026-11-17-iims功能实现核对-prompt.md | prompts/2026-11-17-iims功能实现核对-prompt.md |
| docs/prompts/2026-11-17-playwright功能测试用例编写-prompt.md | prompts/2026-11-17-playwright功能测试用例编写-prompt.md |
| docs/prompts/2026-11-18-db-table-stats-prompt.md | prompts/2026-11-18-db-table-stats-prompt.md |
| docs/prompts/2026-11-18-dts-reconciliation-prompt.md | prompts/2026-11-18-dts-reconciliation-prompt.md |
| docs/prompts/2026-11-18-llm-aiops-planning-prompt.md | prompts/2026-11-18-llm-aiops-planning-prompt.md |
| docs/prompts/2026-11-19-slow-sql-analysis-topic-prompt.md | prompts/2026-11-19-slow-sql-analysis-topic-prompt.md |
| docs/prompts/2026-11-20-llm-settings-ui-prompt.md | prompts/2026-11-20-llm-settings-ui-prompt.md |
| docs/prompts/2026-11-21-home-portal-prompt.md | prompts/2026-11-21-home-portal-prompt.md |
| docs/prompts/2026-11-22-inspection-item-progress-prompt.md | prompts/2026-11-22-inspection-item-progress-prompt.md |
| docs/prompts/2026-11-22-playwright功能核对与文档再生成-prompt.md | prompts/2026-11-22-playwright功能核对与文档再生成-prompt.md |
| docs/prompts/2026-11-22-slow-sql-alert-diagnosis-prompt.md | prompts/2026-11-22-slow-sql-alert-diagnosis-prompt.md |
| docs/prompts/2026-11-23-apache2-opensource-execution-prompts.md | prompts/2026-11-23-apache2-opensource-execution-prompts.md |
| docs/prompts/2026-11-23-cache-mechanism-assessment-prompt.md | prompts/2026-11-23-cache-mechanism-assessment-prompt.md |
| docs/prompts/2026-11-23-docs-restructure-prompt.md | prompts/2026-11-23-docs-restructure-prompt.md |
| docs/prompts/2026-11-23-open-source-readiness-prompts.md | prompts/2026-11-23-open-source-readiness-prompts.md |
| docs/prompts/2026-11-27-wecom-alert-notification-prompt.md | prompts/2026-11-27-wecom-alert-notification-prompt.md |
| docs/prompts/2026-12-02-security-remediation-unattended-prompt.md | prompts/2026-12-02-security-remediation-unattended-prompt.md |
| docs/prompts/README.md | prompts/README.md |
| docs/prompts/log-monitor-into-iims-prompt.md | prompts/log-monitor-into-iims-prompt.md |
| docs/prompts/log-slow-sql-dashboard-prompt.md | prompts/log-slow-sql-dashboard-prompt.md |

## `poc/`（原 `docs/poc/`，10 份）

代码知识索引 PoC 现场证据（实测报告 / 问答原文 / 流程样例 / 复现脚本）：
选型结论已并入 `deploy/kb/` 与 `docs/dev/kb-index.md`；可重建生成物在 `$HOME/.iims-poc/`，不入库。

| 原路径 | 新路径 |
|---|---|
| docs/poc/DeepWiki全量问答样本.txt | poc/DeepWiki全量问答样本.txt |
| docs/poc/DeepWiki问答样本.txt | poc/DeepWiki问答样本.txt |
| docs/poc/PoC-实测报告.md | poc/PoC-实测报告.md |
| docs/poc/run_deepwiki_poc.sh | poc/run_deepwiki_poc.sh |
| docs/poc/run_local_llm_poc.py | poc/run_local_llm_poc.py |
| docs/poc/主动告警-业务流程说明样例.md | poc/主动告警-业务流程说明样例.md |
| docs/poc/全仓库代码问答报告.md | poc/全仓库代码问答报告.md |
| docs/poc/巡检业务流程说明.md | poc/巡检业务流程说明.md |
| docs/poc/本地LLM生成-告警流程说明.md | poc/本地LLM生成-告警流程说明.md |
| docs/poc/用户与权限流程说明.md | poc/用户与权限流程说明.md |

## `dev/`（原 `docs/dev/`，3 份）

绑定特定日期 / 特定一次执行的一次性报告，结论已被现行文档覆盖：

| 原路径 | 新路径 | 归档原因 |
|---|---|---|
| docs/dev/2026-12-04-web-functional-test-report.md | dev/2026-12-04-web-functional-test-report.md | 2026-12-04 单次真机测试报告（52 用例全过），用例口径已沉淀于 `docs/dev/playwright-functional-testcases.md` |
| docs/dev/ocr-full-scan-report.md | dev/ocr-full-scan-report.md | 2026-12-05 单次全仓 OCR 扫描汇总，改进项已消化进现行文档与代码 |
| docs/dev/server-s0-probe.md | dev/server-s0-probe.md | 2.0.0 前独立 CLI 形态的 S0 连通性探针（正文已自带历史提示）；现行部署见 `docs/dev/prod-deploy.md` / `server-ops.md` |

## 保留说明（未归档的边界判断）

- `docs/dev/split-routes-monitoring.md` **保留**：虽为一次拆分评估，但被 `docs/dev/architecture.md`、
  `docs/dev/README.md`、`docs/dev/agent-notes/capabilities.md`、`docs/dev/reference/api/middleware.md`
  与两篇 design 作为现行路由拆分约定引用，仍是生效规范。
- `docs/dev/ocr-setup-guide.md` **保留**：工具用法说明（非一次执行报告）。
- `docs/designs/2026-11-08-flink-cdc-implementation-plan.md` **保留**：实现计划位于 designs/ 且仍被
  Flink CDC 设计稿引用，不在本轮 plans/ 归档范围。
