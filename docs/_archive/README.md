# 文档归档区

本目录保存已从主干移除的历史文档，**仅供追溯，不代表当前事实**。引用时请注明归档身份；当前约定只认 `AGENTS.md` 及其索引的活动文档。

## `v1.0/`

IIMS v0.x → v1.0 开发周期的过程稿，按“只保留最终版本”原则整体归档：

- `plans/`：v0.2–v1.0 规划、实施计划、Docker 部署计划（最终交付形态见 `docs/dev/docker-deploy.md`、`docs/dev/server-ops.md`、`docs/dev/prod-deploy.md`）。
- `designs/`：v0.3 / v0.4 / v1.0 多用户服务端设计稿（当前事实以代码与 `docs/dev/architecture.md` 为准）。
- `acceptance/`：v1.0 真机验收清单（已被 2.0.0 server-only 形态取代，不再执行）。
- `superpowers-plans/`：2026-09 的逐步实施计划；对应最终设计稿已并入 `docs/designs/`（`docs/superpowers/` 目录已于 2026-11-23 清理移除）。

2.0.0 起桌面 GUI、独立 CLI、PySide6、Nuitka 打包及相关专属文档/脚本均已移除；本归档不再保存桌面端专属文档。

## 2026-12-02 文档整理新增

- `orphans-2026-12/`：12 篇**文件名从未被任何文件引用**的文档（设计 / 规划 / prompt / 功能清单评审），统一归档保留追溯，原位置清单见该目录 `README.md`。若日后启用，移回对应目录并补入口。
- `v1.0/user-guide-html/`：3 份旧口径 HTML 衍生物（`user-manual.html` / `feature-list.html` / `IIMS-系统功能清单.html`）。评估确认仍是 14 指标旧口径，已从 `docs/user-guide/` 移出；现行手册以 `docs/user-guide/user-manual.md` 为唯一权威。
- `v1.0/superpowers-plans/`：撤销分类名的历史留存，已补该目录 `README.md` 说明，不改名以免破坏历史引用链。

## 2026-12-21 过程稿整体归档

- `2026-12-21-process/`：**过程稿整体归档**——`docs/plans/`（25 份规划 / 评审 / 整改 / 核对稿）、
  `docs/prompts/`（22 份生成提示词）、`docs/poc/`（10 份 PoC 现场证据）三个目录整体迁入，
  另含 `docs/dev/` 三份一次性测试 / 探针报告（web 功能测试、OCR 扫描汇总、S0 探针）。
  结论已并入现行设计稿、dev 文档与 `AGENTS.md` 能力表；逐份去向与原因见该目录 `README.md`。
  原 `docs/plans/`、`docs/prompts/`、`docs/poc/` 目录随之撤销；仍生效的
  `docs/dev/split-routes-monitoring.md` 等**未**归档，理由见该目录 README 的保留说明。

## 零散归档（根目录）

- `design-workbench.md`：原 `docs/dev/` 的「docs/ui 设计稿工作台」约定——`docs/ui/` 视觉稿已随
  2026-11-23 清理移除，工作流下线，本文归档备查。
- `零售终端平台巡检-功能规划.md`：2026-09 的功能规划稿（未实现），已被实际产品演进取代。
- `verify_alert_rules_acceptance.py`：v1.1.3 时期的**一次性验收脚本**（AC3–AC7，手写 assert + print，非 pytest）。
  2026-12-02 归档——`sys.path` 硬编码了已删除的临时 worktree，实跑 5 项仅 AC6/AC7 通过（AC3/AC5 审计
  断言与当前 action 名不符、AC4 校验策略已变）；功能已由 `tests/test_server_alert_rules_page.py`
  与 `tests/test_server_alert_rules_two_levels.py` 覆盖，**不要再当活脚本执行**。

## 2026-11-23 开源脱敏出库说明

生产资料类文档（生产机清单 / 客户库 DDL / 生产审计与排障报告 / 真实慢 SQL 样例 /
Doris 部署参数 / workbench 数据等 45 个文件）已于 2026-11-23 **整体移出仓库、不在本目录留副本**
（先外部归档后删除，位置见 `2026-12-21-process/plans/2026-11-23-desensitize-execution-report.md`）。
原 `docs/reference/` 的墓碑说明并入本节；这类文件**永不进入公开仓库**。
