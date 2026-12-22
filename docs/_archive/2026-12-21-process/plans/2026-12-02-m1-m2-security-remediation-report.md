# M1/M2 安全修订执行报告（2026-12-02）

**基线**：`develop` / `f64d4228`  
**输入**：[M1/M2 安全增量代码评审](2026-12-02-m1-m2-security-code-review.md)、[无人值守修订提示词](../prompts/2026-12-02-security-remediation-unattended-prompt.md)  
**结果**：P1 3/3、P2 6/6、P3 6/6 已处理；未新增数据库迁移，审批摘要采用版本前缀向后兼容。

## 1. 变更清单

### P1-1 账号级 MFA 锁定绕过

- `iims_server/web/deps.py`：`get_stepup` 在用户启用检查后增加 `is_locked()` 拦截。
- `iims_server/mfa.py`：`verify_factor` 入口从库里重读用户并检查锁定（不再依赖挑战创建时的快照）。
- `iims_server/dao/mfa.py`：`register_challenge_failure` 触发账号锁时，同一事务删除该用户全部 `mfa_challenge`。
- 用例：`tests/test_server_mfa.py::test_account_lock_invalidates_other_challenges_and_blocks_verify`。

### P1-2 重发恢复码未吊销会话/未换发新会话

- `iims_server/dao/mfa.py`：`replace_recovery_codes` 在同一事务替换恢复码并 `credential_version + 1`，返回新版本。
- `iims_server/web/routes_home.py`：`/me/mfa/recovery` 在重发后吊销全部会话与 Token、创建新会话、写回 cookie，并把新 CSRF token 用于当页渲染。
- 用例：`tests/test_server_mfa.py::test_recovery_regeneration_rotates_sessions_tokens_and_version`。

### P1-3 审批执行前复核在写锁外

- `iims_server/global_roles.py`：`approve` 的权威复核移到 `BEGIN IMMEDIATE` 内；事务内重读行、复查审批人能力、`_verify_execution`、状态与过期时间。
- `iims_server/dao/approvals.py`：`mark_executed_in_tx` 的 WHERE 增加 `expires_at > now`。
- 用例：`tests/test_server_global_roles.py::test_r03_execution_recheck_happens_under_write_lock`（用第二个连接 `BEGIN IMMEDIATE` 断言复核时已持写锁）。

### P2-1 直接停用未吊销 OpenAPI Token

- `iims_server/web/routes_admin.py`：`disable_user` 在吊销会话后补 `api_tokens.revoke_all_for_user`。
- 用例：`tests/test_server_global_roles.py::test_direct_disable_revokes_api_tokens`（停用 → 启用后旧 Token 仍失效）。

### P2-2 首次绑定/MFA 重置未作废其他挑战

- `iims_server/dao/mfa.py`：`activate_binding` 增加 `challenge_id` 参数，删除除当前挑战外的其他挑战；`reset_factor_in_tx` 删除该用户全部挑战。
- `iims_server/mfa.py`：`confirm_binding` 透传 `challenge_id`。
- `iims_server/web/routes_auth.py`：绑定确认传入 `stepup.id`。
- 用例：`test_binding_revokes_other_challenges_but_keeps_current`、`test_reset_puts_user_into_rebind_state_not_password_only`（新增旧挑战断言）。

### P2-3 受限态首登改密未吊销旧会话/Token

- `iims_server/web/routes_auth.py`：`stepup_password_submit` 在 `set_password` 前吊销全部会话与 API Token（失败安全顺序与 `/me` 一致）。
- 用例：`tests/test_server_mfa.py::test_forced_password_change_revokes_sessions_and_tokens`。

### P2-4 审批摘要未绑定 kind/target/expires_at

- `iims_server/global_roles.py`：`payload_digest` 改为覆盖 `kind + target_user_id + payload + expires_at`，返回 `v2:` 前缀；`payload_hash_matches` 兼容旧行（裸 hex 只校验 payload）。
- `iims_server/dao/approvals.py`：新增 `expires_at_for`，`create_in_tx` 接受预计算的 `expires_at`，保证摘要与落库同一时刻。
- 用例：`tests/test_server_global_roles.py::test_r03_target_and_expiry_are_bound_into_digest`。

### P2-5 审批幂等检查在事务外

- `iims_server/global_roles.py`：幂等查询移入 `BEGIN IMMEDIATE`，并使用**既有行自己的 expires_at** 重算摘要，避免新请求的到期时间让幂等永远失效。
- 用例：`test_r03_approval_is_idempotent_and_binds_payload`（既有）、`test_r03_concurrent_duplicate_requests_create_one_pending`（双线程 barrier，断言只落一条 pending）、`test_r03_execution_recheck_happens_under_write_lock`（复核在写锁内）。

### P2-6 审批申请无保留清理

- `iims_server/dao/approvals.py`：新增 `delete_terminal_older_than`，只删 `executed/rejected/expired` 且超过截止时间的行，pending 保留。
- `iims_server/retention.py`：新增 `APPROVAL_RETENTION_DAYS = 365`，在保留清理中单独执行，不并入 `_TABLES` 的审计键集。
- 用例：`tests/test_server_timeseries_retention.py::test_old_terminal_approvals_are_pruned_pending_kept`。
- 文档：M2 设计 §4.2 更新为“M2 已登记终止态 365 天清理，pending 永不删”。

### P3 收尾

- **P3-1**：随 P1-3 关闭（`mark_executed_in_tx` 绑定 `expires_at`）。
- **P3-2**：`mfa.py` 新增 `PERMIT_TTL_MINUTES_RANGE=(5,120)`，`policy()` 对 `mfa_permit_ttl_minutes` 夹紧；`issue_permit` / `issue_self_service_permit` 改用 `policy().permit_ttl_minutes`。用例 `test_permit_ttl_is_clamped`。
- **P3-3**：`clear_failures` 返回是否解除过锁；`VerifyResult.unlocked` 透传；登录 step-up、`/reauth`、`/me` 再鉴别成功后补 `mfa_unlocked` 审计；审计键集登记为空 detail。用例 `test_clear_failures_reports_active_lock`。
- **P3-4**：M1 设计 §1.4 把“绑定 ip/user_agent”改为“仅记录留痕，不比对”，与实现一致。
- **P3-5**：`test_bundle_router_is_included_before_projects_router` 兼容 FastAPI 新版 `_IncludedRouter` 包装，改为从 `original_router.routes` 取 endpoint，同时保留顶层 route 顺序断言。该测试已转绿。
- **P3-6**：`issue_permit` / `reset_factor` docstring 明确“能力校验在路由依赖/审批，CLI 是离线信任域”，避免未来调用方误当授权入口。

## 2. 兼容性与数据影响

- **无新增迁移**：审批摘要用 `v2:` 前缀区分；旧 pending/历史行继续按旧口径校验（只保护 payload），新行绑定 kind/target/expires_at。若要把旧行也升级到 v2，需要另做一次数据迁移；本轮不做，避免删改历史审批证据。
- **`approval_request` 清理**：只删 365 天前的已终结行；pending 永不删。审计 `cleanup_retention` 的 detail 键集不变。
- **恢复码重发**：会提升 `credential_version`，因此签发于重发前的绑定许可失效；用户需要在同一响应中拿到新会话。
- **MFA 解锁审计**：锁定到期后第一次成功验证会补一条 `mfa_unlocked`，不是定时任务主动写。

## 3. 验证记录

| 命令 | 结果 |
| --- | --- |
| `ruff check .` | 通过 |
| `pytest tests/test_server_mfa.py tests/test_server_global_roles.py tests/test_server_timeseries_retention.py -q` | 68 passed |
| `pytest tests/test_server_api_token.py tests/test_server_scope.py tests/test_server_rbac.py tests/test_server_web_admin_grants.py -q` | 89 passed |
| `pytest tests/test_server_auth.py tests/test_auth.py tests/test_server_web_auth.py tests/test_server_web_admin_users.py -q` | 97 passed |
| `pytest tests/test_server_audit_secrets.py::test_every_action_detail_has_the_expected_keys -q` | 1 passed |
| `pytest tests/test_server_projects_isolation.py::test_bundle_router_is_included_before_projects_router -q` | 1 passed |
| 全量 `pytest -q` | 见本节末尾回填 |

全量回归：`pytest -q -m "not browser"` → **3932 passed, 1 skipped, 121 deselected**, 2 warnings，572.05s，退出码 0（browser 车道按约定未启动，121 项被 marker 排除）。未连接真实数据库/主机/模型/webhook。

## 4. 残余风险

- **旧审批行只保护 payload**：本轮前已存在的 pending 行没有 target/expiry 绑定；升级后新行才有 v2 摘要。若生产已有 pending 行，建议在发布说明中提示“重新发起或按新摘要校验”的窗口。
- **IP/UA 不强制比对**：按设计只留痕；若产品要求强绑定，需要单独评估 NAT/代理影响并改设计与实现。
- **并发用例是“持锁断言”而非全链路多线程压测**：它证明复核发生在写锁内，但不替代真实并发压测；上线前可在预发做一次双审批并发演练。
- **M3/M4 未交付**：独立审计端、强制启用/回滚不在本轮；相关 L/U 验收仍为未完成。

## 5. 建议提交拆分

| 提交 | 内容 |
| --- | --- |
| `fix(mfa): 锁定入口与挑战作废` | P1-1、P2-2；`mfa.py` / `dao/mfa.py` / `deps.py` / `routes_auth.py` + MFA 用例 |
| `fix(mfa): 凭据轮换补齐` | P1-2、P2-3；`routes_home.py` / `routes_auth.py` / `dao/mfa.py` + 用例 |
| `fix(rbac): 审批事务与摘要绑定` | P1-3、P2-4、P2-5；`global_roles.py` / `dao/approvals.py` + 职责用例 |
| `fix(retention): 审批终止态清理` | P2-6；`retention.py` / `dao/approvals.py` + 保留用例 |
| `chore(mfa): 收尾审计与测试` | P3；TTL 夹紧、`mfa_unlocked`、F18 测试、设计稿同步 |

每批提交前跑对应定向用例；最后一批附全量回归结果。
