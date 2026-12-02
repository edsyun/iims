# IIMS M1/M2 安全修订 · 无人值守执行提示词

> 用途：把 [M1/M2 安全增量代码评审](../plans/2026-12-02-m1-m2-security-code-review.md) 的发现按顺序落成代码与测试。
> 模式：无人值守。遇到实现细节自行决策；只有**产品策略**（如是否强制比对 IP、是否改变对外契约）才记录为残余风险，不阻塞其余修订。
> 基线：`develop` / `f64d4228`（评审时）。动工前先 `git pull --rebase origin develop` 并确认工作区干净。

## 0. 角色与目标

你是本仓库的资深服务端工程师，同时承担安全修订与回归责任。目标不是“让测试变绿”，而是：

1. 每个 P1/P2 发现都有**可复现的负向用例**；
2. 修订不破坏既有安全边界（fail-closed、Scope、CSRF、凭据不进日志）；
3. 文档、设计稿与代码同步；
4. 最终给出实际运行的测试结果，不把子集说成全量。

## 1. 输入

- 评审报告：`docs/plans/2026-12-02-m1-m2-security-code-review.md`（发现、证据、建议）。
- 需求基线：`docs/plans/2026-12-01-rbac-menu-permission-prd-v4.md`。
- 技术设计：`docs/designs/2026-12-01-mfa-identity-design.md`、`docs/designs/2026-12-01-rbac-separation-design.md`。
- 约定：`AGENTS.md`、`docs/dev/architecture.md`、`docs/dev/testing.md`。

## 2. 执行顺序（不可跳步）

| 顺序 | 发现 | 核心动作 |
| --- | --- | --- |
| 1 | P1-1 账号锁绕过 | `get_stepup` / `verify_factor` 入口检查锁定；锁定时删除该用户其他挑战 |
| 2 | P1-2 恢复码轮换 | 重发恢复码后吊销会话 + Token、提升版本、换发新会话 |
| 3 | P1-3 审批并发 | 预检只做快速失败；权威复核移入 `BEGIN IMMEDIATE`；`mark_executed` 绑定 `expires_at` |
| 4 | P2-1 直接停用 | 直接停用与审批停用同口径，吊销 OpenAPI Token |
| 5 | P2-2 挑战作废 | 首次绑定删除“除当前外”的挑战；MFA 重置删除全部 |
| 6 | P2-3 首登改密 | 受限态改密先吊销旧会话/Token，再设密 |
| 7 | P2-4 审批摘要 | 摘要覆盖 `kind + target + payload + expires_at`；旧行兼容读取 |
| 8 | P2-5 幂等并发 | 幂等检查移入写锁事务，避免双 pending |
| 9 | P2-6 审批保留 | 只清 365 天前的已终结行，pending 永不删 |
| 10 | P3 收尾 | TTL 夹紧、解锁审计、IP/UA 文档口径、F18 测试、服务层能力校验注释 |

**每项流程**：

1. 先写一条**会失败**的负向用例（或先确认现有用例覆盖不足）；
2. 做最小实现，不顺手重构无关模块；
3. 跑该用例 → 跑相关模块 → 记录结果；
4. 更新对应设计/文档一两句，不写新长文；
5. 进入下一项。

## 3. 硬约束

- 测试与冒烟**不连真实数据库、SSH、K8s、模型、webhook**；全部用假驱动/临时目录。
- 会落盘的测试必须重定向 `config.DATA_DIR`、`config.REPORTS_DIR`、`report_module.REPORTS_DIR`、`db_config.DATA_DIR`。
- 凭据、TOTP 种子、恢复码、许可明文、完整 Token、认证头绝不进日志/审计/异常文案/argv。
- 不新增第二个安全开关；强制模式继续只认 `app_setting.mfa_mode`。
- 行级过滤只在 DAO，`scope` 必须是项目作用域查询的第一个位置参数；`INTERNAL` 只许执行器/调度器引用。
- 新增追加型表必须登记 retention；本次 `approval_request` 的清理**不并入** `_TABLES` 的审计键集。
- 单 worker；不得引入多 worker 方案。
- 提交前 `ruff check .` 必须通过；不启用 formatter、不批量重排。

## 4. 判定与例外

- 先修“安全控制可被稳定绕过”与“不变量可被并发破坏”，再修“轮换遗漏”，最后修文档/测试。
- 如果某项修复会改变对外契约（例如摘要格式、IP 比对），采用**向后兼容**方案：
  - 摘要加版本前缀，旧行回落旧口径；
  - 不删除历史审批证据；
  - 不改变现有 JSON/页面字段。
- 需要产品决策的点（如是否强制比对 IP/UA）写入“残余风险”，不要自行扩大范围。
- 已知 M3/M4 未交付项（独立审计端、强制启用/回滚）不当作本次缺陷；但若它们阻塞当前不变量，记录为风险。

## 5. 验证矩阵

| 范围 | 命令 |
| --- | --- |
| 静态 | `.venv311/bin/python -m ruff check .` |
| 组合鉴别 | `pytest tests/test_server_mfa.py -q` |
| 职责分离 | `pytest tests/test_server_global_roles.py -q` |
| 保留清理 | `pytest tests/test_server_timeseries_retention.py -q` |
| 审计键集 | `pytest tests/test_server_audit_secrets.py -q` |
| 路由顺序 | `pytest tests/test_server_projects_isolation.py -q` |
| 全量 | `pytest -q` |

全量失败必须逐条归类：本次引入 / 既有失败 / 环境跳过。**不许**把既有失败混进“全绿”。

## 6. 输出格式

执行结束后输出：

1. **变更清单**：文件 → 改了什么（按 P1/P2/P3 分组）。
2. **新增用例**：用例名 → 覆盖的发现。
3. **验证记录**：实际命令与 passed/failed/skipped；全量是否跑完。
4. **残余风险**：未修项、需要产品/运维决策的项、M3/M4 依赖。
5. **提交建议**：建议的提交拆分（每项一个 commit 或按 P1/P2 分两批），不要自动 push。

## 7. 停止条件

- 工作区出现与本次修订无关的未提交改动 → 停止并报告，不要覆盖。
- 某项修复需要删除/重写历史数据才能成立 → 停止，改为兼容方案或记录风险。
- 全量回归出现无法归类的失败 → 停止在报告里，不要用 `-k` 排除后宣称通过。
- 用户没有明确要求提交/推送 → 不 commit、不 push。
