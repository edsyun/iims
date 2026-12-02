# M1/M2 安全增量代码评审（2026-12-02）

**评审对象**：`develop` / `f64d4228`（M1 `9c440cb7`、M2 `57053d3f`）  
**需求基线**：[PRD v4](../designs/prd-rbac-menu-permission-2026-12-01.md)、[M1 设计](../designs/2026-12-01-mfa-identity-design.md)、[M2 设计](../designs/2026-12-01-rbac-separation-design.md)  
**方法**：静态代码核对 + 离线用例；未连接真实数据库、主机、模型或 webhook；未修改业务代码。  
**结论**：M1/M2 主路径完整，A01–A08 与 R01–R07 均有可执行覆盖；本轮发现 **3 项 P1、6 项 P2、6 项 P3**，集中在锁定绕过、凭据轮换遗漏、审批并发与绑定摘要。  
**修订状态（2026-12-02）**：P1/P2/P3 已按 [无人值守修订执行报告](2026-12-02-m1-m2-security-remediation-report.md) 落代码与用例；本报告保留原始评审结论，供追溯。

## 1. 发现汇总

| 编号 | 级别 | 位置 | 问题 | 影响 |
| --- | --- | --- | --- | --- |
| P1-1 | P1 | [mfa.py:444](../../iims_server/mfa.py)、[deps.py:222](../../iims_server/web/deps.py) | 账号级 MFA 锁定未在验证入口检查；已存在的其他挑战仍可继续验证 | 预建 N 个挑战可把一次锁定变成 N × 账号阈值次尝试，账号锁定失效 |
| P1-2 | P1 | [routes_home.py:449](../../iims_server/web/routes_home.py) | 重发恢复码只吊销 API Token，未吊销会话、未换发新 MFA 会话 | 与 PRD v4 §4.3 第 2 条冲突；被盗会话在重发后仍有效 |
| P1-3 | P1 | [global_roles.py:592](../../iims_server/global_roles.py) | 审批执行前复核在 `BEGIN IMMEDIATE` 之前；事务内不复核 | 并发审批可同时通过“最后一名有效人员”/“一人一职责”检查，破坏不变量 |
| P2-1 | P2 | [routes_admin.py:239](../../iims_server/web/routes_admin.py) | 直接停用用户只吊销会话，未吊销 OpenAPI Token | 与 PRD v4 §4.4 第 141 行冲突；重新启用后旧 Token 复活（审批停用路径已吊销） |
| P2-2 | P2 | [dao/mfa.py:206](../../iims_server/dao/mfa.py)、[dao/mfa.py:283](../../iims_server/dao/mfa.py) | 首次绑定与 MFA 重置未删除该用户其他 `mfa_challenge` | 与 PRD v4 §4.2/§4.3 的“撤销受限挑战”冲突；旧挑战残留 |
| P2-3 | P2 | [routes_auth.py:559](../../iims_server/web/routes_auth.py) | 受限态首登改密未吊销旧会话/Token | 与 `/me` 改密路径不一致；临时密码创建的旧会话在改密后仍有效 |
| P2-4 | P2 | [global_roles.py:133](../../iims_server/global_roles.py) | `payload_hash` 只覆盖 payload，不覆盖 kind/target/expires_at | 审批行 target 被改动时摘要仍匹配，不满足“审批绑定目标/到期时间” |
| P2-5 | P2 | [global_roles.py:315](../../iims_server/global_roles.py) | 幂等检查在事务外，`approval_request` 无 pending 唯一约束 | 并发重复申请会生成两条 pending，审批与审计重复 |
| P2-6 | P2 | [retention.py](../../iims_server/retention.py) | `approval_request` 未登记保留清理（设计明确延后到 M3） | M3 前长期运行只增不减；需登记容量/保留责任 |
| P3-1 | P3 | [dao/approvals.py:187](../../iims_server/dao/approvals.py) | `mark_executed_in_tx` 只校验 `status='pending'`，未校验 `expires_at > now` | 过期与执行之间的竞态窗口仍可执行（`_load_pending` 只在前置检查） |
| P3-2 | P3 | [mfa.py:252](../../iims_server/mfa.py) | `mfa_permit_ttl_minutes` 未纳入 `POLICY_RANGES` 夹紧 | 手工写库成 0/超大值时许可立即过期或长期有效 |
| P3-3 | P3 | [routes_auth.py:425](../../iims_server/web/routes_auth.py) | 记录 `mfa_locked`，无对应解锁审计 | 与 MFA-05“锁定与解锁有审计”不完全一致 |
| P3-4 | P3 | [deps.py:241](../../iims_server/web/deps.py) | 挑战记录 ip/user_agent 但不比对 | 设计 §1.4 的“绑定 ip+ua”实际只是留痕 |
| P3-5 | P3 | [tests/test_server_projects_isolation.py](../../tests/test_server_projects_isolation.py) | `test_bundle_router_is_included_before_projects_router` 仍失败 | v4 §11 要求 M1 前定论；持续污染回归基线 |
| P3-6 | P3 | [mfa.py:203](../../iims_server/mfa.py)、[mfa.py:569](../../iims_server/mfa.py) | `issue_permit` / `reset_factor` 服务函数不校验能力，依赖路由依赖 | 直接调用方（未来服务/脚本）绕过路由守卫；CLI 是明确信任域 |

## 2. P1 详述

### P1-1 账号级 MFA 锁定可被既有挑战绕过

`User.is_locked()` 同时看 `locked_until` 与 `mfa_locked_until`（[models.py:191](../../iims_server/models.py)），密码步 `authenticate_password` 也检查它（[auth.py:208](../../iims_server/auth.py)）。但：

- `deps.get_stepup` 只检查用户启用，不检查锁定（[deps.py:244](../../iims_server/web/deps.py)）；
- `mfa.verify_factor` 入口不检查锁定（[mfa.py:444](../../iims_server/mfa.py)）；
- `register_challenge_failure` 达阈值时写 `mfa_locked_until` 并清零账号计数（[dao/mfa.py:520](../../iims_server/dao/mfa.py)），但不删除该用户其他挑战。

**复现路径**：掌握密码的攻击者先并发发起 N 次密码登录，拿到 N 个 `bind/login` 挑战 cookie；在挑战 A 上连续输错达到账号阈值（默认 3）触发账号锁；此时挑战 B 仍可用，`verify_factor` 不检查锁定，继续尝试（账号计数已清零，B 可再试到再次触发锁定）。若 B 上出现正确码，`clear_failures` 还会清掉锁定。账号级锁定因此不能把总尝试次数封顶，N 个预建挑战就把上限放大到约 N × 账号阈值。

**建议**：在 `get_stepup` 与 `verify_factor` 入口检查 `is_locked(now)`（`verify_factor` 内重新读一次用户，避免用挑战创建时的快照）；触发锁定时在同一事务删除该用户其他挑战（或至少标记作废）。补用例：两个预建挑战，A 触发锁定后 B 即使提交正确码也必须拒绝。

### P1-2 重发恢复码未吊销会话/未换发新会话

PRD v4 §4.3 第 2 条要求“更换验证器、重新生成恢复码……成功后均吊销已有会话及该用户 OpenAPI Token，换发新的 MFA 会话”。当前 [routes_home.py:449](../../iims_server/web/routes_home.py) 只调用 `api_tokens.revoke_all_for_user`，没有 `sessions_dao.revoke_all_for_user`，也没有新建会话；[mfa.regenerate_recovery_codes:555](../../iims_server/mfa.py) 也不提升 `credential_version`（与 M1 设计 §1.6 不符）。

**影响**：用户因怀疑设备/会话泄露而重发恢复码时，旧会话仍然可用；恢复码轮换失去“切断旧凭据”的意义。

**建议**：在重发事务成功后按 `/me` 改密路径轮换：吊销全部会话与 Token、提升凭据版本（按设计）、创建新会话并把新 cookie 写回当前响应；渲染页面的 CSRF 上下文要换成新会话的 token（或在响应后 303 到 `/me`，用一次性服务端暂存展示恢复码）。补用例：旧会话 303/未认证、旧 Token 失效、新会话可用。

### P1-3 审批执行前复核位于写锁之外

`approve` 在 [global_roles.py:592](../../iims_server/global_roles.py) 先调用 `_verify_execution`，到 594 行才 `BEGIN IMMEDIATE`。`BEGIN IMMEDIATE` 只串行化写，不串行化之前的读；两个审批请求可以：

1. 同时读到“目标没有职责” → 都通过 `_assert_role_can_be_assigned`；
2. 依次提交 → 第一条授予职责 A，第二条把同一目标改授职责 B（`grant_in_tx` 是 upsert），两条审批都标记 executed。

撤销路径更直接：两个不同职责人员的撤销申请同时通过“最后一名有效人员”检查（各自看到对方还在），随后依次撤销，最终该类职责有效人数为 0。

**建议**：把 `approvals_dao.get` 重读与 `_verify_execution` 移入事务内（`BEGIN IMMEDIATE` 之后、`mark_executed` 之前），事务内重新校验 status/expiry/两两不同/最后一人/职责互斥；`mark_executed_in_tx` 同时加 `expires_at > now`。补并发用例：两个审批线程用 barrier 同时进入，断言只有一个成功且不变量成立。

## 3. P2/P3 修订建议

- **P2-1**：在 [routes_admin.py:239](../../iims_server/web/routes_admin.py) 的停用路径补 `api_tokens.revoke_all_for_user(conn, user_id)`，与审批停用路径（[global_roles.py:489](../../iims_server/global_roles.py)）对齐；补“停用→启用→旧 Token 仍失效”用例。
- **P2-2**：绑定成功时删除**除当前挑战外**的其他挑战（当前挑战由路由随后消费，直接全删会让 `_consume_quietly` 返回 False）；MFA 重置时删除该用户全部挑战。建议在 DAO 增加 `delete_challenges_for_user(conn, user_id, keep_id="")`，在 `activate_binding`/`reset_factor_in_tx` 同一事务调用。
- **P2-3**：受限态改密在 `set_password` 前补 `sessions_dao.revoke_all_for_user` 与 `api_tokens.revoke_all_for_user`（失败安全顺序与 `/me` 一致：先吊销后设密）。补“旧会话/旧 Token 失效、新会话可用”用例。
- **P2-4**：把摘要输入改为 `{"kind", "target_user_id", "payload", "expires_at"}` 的规范 JSON；`_verify_execution` 用同一结构重算。需要迁移：为 pending 行补算新摘要；executed/rejected 行保留旧摘要并只读展示。补“篡改 target/expires_at 后审批被拒”用例。
- **P2-5**：迁移新增 partial unique index：`UNIQUE(kind, target_user_id, payload_hash) WHERE status='pending'`；`request` 捕获 `IntegrityError` 后查询既有 pending 行返回。迁移前先对现有 pending 去重（保留最早一行，其余标记 rejected 并写审计）。
- **P2-6**：M3 前至少给 `approval_request` 一个明确容量/保留策略；若按设计 365 天，登记进 `retention._TABLES` 时需确认不会删除未执行审批证据（建议只清理 executed/rejected/expired 且超过 365 天的行）。
- **P3-1**：`mark_executed_in_tx` 的 WHERE 加 `expires_at > ?`，与 `_load_pending` 双保险。
- **P3-2**：把 `mfa_permit_ttl_minutes` 纳入范围夹紧（例如 5–120 分钟），或加入 `POLICY_RANGES` 的只读校验；当前 `get_int` 直接使用库值。
- **P3-3**：补 `mfa_unlocked` 审计（锁定到期后首次成功验证时记录），或在设计稿明确“解锁为时间到期、不单独记事件”。
- **P3-4**：要么在 `get_stepup` 比对 `challenge.ip`/`user_agent`（注意 NAT/代理），要么把设计 §1.4 的“绑定”改为“留痕”，避免文档承诺强于实现。
- **P3-5**：按 v4 §11 在 M1 后立即定论该测试（修测试或修断言），不要继续留在回归基线。
- **P3-6**：在 `issue_permit`/`reset_factor` 增加可选的能力/职责校验（strict 模式下按 `MANAGE_IDENTITY_POLICY`），路由与 CLI 仍可显式传信任标记；至少加注释说明“调用方必须已校验”，避免未来服务层直调绕过。

## 4. 验收映射

| 发现 | 对应需求/验收 |
| --- | --- |
| P1-1 | MFA-05、A03“连续错误触发账号锁定，不能由新挑战绕过” |
| P1-2 | §4.3 第 2 条、A04/A07 |
| P1-3 | §5.2 审批、R03/R06 |
| P2-1 | §4.4 第 141 行“账号停用须吊销 Token” |
| P2-2 | §4.2“首次绑定吊销受限挑战”、§4.3 第 4 条“撤销挑战” |
| P2-3 | §4.2 首登改密流程（与 `/me` 同口径） |
| P2-4/P2-5 | §5.2“审批绑定目标/参数版本”、R03 幂等 |
| P3-3 | MFA-05“锁定与解锁有审计” |
| P3-5 | §11“须在 M1 开始前定论” |

## 5. 验证记录

| 命令 | 结果 |
| --- | --- |
| `.venv311/bin/python -m ruff check .` | All checks passed |
| `pytest tests/test_server_mfa.py tests/test_server_global_roles.py tests/test_server_rbac.py -q` | 53 passed |
| `pytest tests/test_server_scope.py tests/test_server_package.py -q` | 37 passed |
| `pytest tests/test_server_audit_secrets.py tests/test_server_web_project_entries.py tests/test_server_projects_isolation.py -q` | 134 passed, 1 failed（P3-5 的已知失败） |

本轮未运行完整 3847 项回归，未启动浏览器车道；结论来自静态核对与上述离线用例。修复 P1/P2 时建议为每项补一条负向用例，再跑完整回归。
