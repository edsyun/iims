# 职责分离（M2）技术设计

**日期**：2026-12-01
**状态**：M2 已实现（2026-12-02 核对，合入 `develop`）
**需求基线**：[PRD v4](../plans/2026-12-01-rbac-menu-permission-prd-v4.md) §3、§5、§8、§9.1、§9.3、§10、§11（R01–R07、C01）
**范围**：仅 M2（职责与审批）。组合鉴别（M1）已实现；独立审计保护（M3）与强制铺开（M4）不在本设计内。

本设计回答 PRD §10 对 M2 的四件事：**全局职责与能力矩阵**、**互斥与审批**、**管理投影与导入边界**、**旧超管迁移与离线恢复**。M3 的审计接收端、M4 的启用/回滚流程只保留接缝。

---

## 1. 与现有代码的接缝

现状（2026-12-01，M1 已合入）：

| 位置 | 现状 | M2 落点 |
| --- | --- | --- |
| `rbac.Capability` | 6 个全局能力 + 5 个项目能力；新增的 3 个 M1 能力已登记 | 再补 5 个审计能力（§3） |
| `rbac.GLOBAL_CAPABILITIES` | 6 个能力的并集，实际只有 `is_superadmin` 能用 | 改为 11 个能力的并集；按三类职责映射 |
| `rbac.can / capabilities_for / scope_for_user` | 三处 `is_superadmin` 直接短路 | 增加 `strict` 参数：准备模式保留旧行为，强制模式按职责 ∪ 项目角色 |
| `deps.get_current_user` | 每请求查一次 membership，缓存 `roles` / `capabilities` | 同一请求再查一次 `user_global_role`，缓存 `global_role`；三处短路都从这里装配 |
| `mfa_challenge(purpose=password)` | 只服务"受限态首登改密" | 不改；再鉴别用 `purpose=login` 的挑战（复用失败计数/防重放） |
| `session` | 只有登录态与 CSRF | 新增 `reauth_at`：最近一次强鉴别的时刻（§7） |
| `audit_log` | `is_superadmin` 相关动作已有 | 新增职责/审批/再鉴别动作（§10） |
| 页面 | `/admin/users`、`/admin/grants`、`/admin/audit` 三块 | 审计改挂 `VIEW_AUDIT`；新增职责/审批/项目注册三页（§9） |

**强制模式的开关只有一个**：`app_setting.mfa_mode == 'enforced'`（M1 已定义、默认 `prepare`）。
M2 不新增第二个"RBAC 严格模式"开关——两套开关必然漂移，而 PRD §9.1 的强制启用本来就是
组合鉴别与职责分离的联合门槛。准备模式下：旧超管仍按 `ALL_CAPABILITIES` 工作（存量兼容），
新职责可以并行授予并使用；强制模式下：旧超管标志不再产生任何能力或范围（§8）。

---

## 2. 全局职责与能力矩阵

新增三类固定全局职责（`user_global_role.role_code`）：

| 职责 | 能力集合（唯一来源 `rbac.GLOBAL_ROLE_CAPABILITIES`） |
| --- | --- |
| `system_admin` | `MANAGE_USERS`、`MANAGE_PROJECTS`、`MANAGE_SETTINGS`、`APPROVE_IDENTITY_REQUEST`、`VIEW_AUDIT_HEALTH` |
| `security_admin` | `MANAGE_GRANTS`、`MANAGE_IDENTITY_POLICY`、`APPROVE_AUDIT_POLICY`、`VIEW_AUDIT_HEALTH` |
| `audit_admin` | `VIEW_AUDIT`、`EXPORT_AUDIT`、`MANAGE_AUDIT_POLICY`、`VIEW_AUDIT_HEALTH` |

完整能力清单（PRD §5.1.1，11 项，**闭合枚举**）：

| 能力 | 含义 | 归属 | 状态 |
| --- | --- | --- | --- |
| `MANAGE_USERS` | 创建、启停、删除账号，重置密码 | 系统管理员 | 现有 |
| `MANAGE_PROJECTS` | 新建/删除项目注册；导入配置包还须遵守 §6 | 系统管理员 | 现有 |
| `MANAGE_SETTINGS` | 系统级配置（当前仅 `/settings/llm`） | 系统管理员 | 现有 |
| `MANAGE_GRANTS` | 授予/收回项目角色；申请全局职责变更与管理职责启停 | 安全管理员 | 现有，**改归属** |
| `MANAGE_IDENTITY_POLICY` | 组合鉴别策略、签发非本人绑定许可、发起 MFA 重置 | 安全管理员 | 新增 |
| `APPROVE_IDENTITY_REQUEST` | 审批全局职责变更、MFA 重置、组合鉴别策略降级 | 系统管理员 | 新增 |
| `APPROVE_AUDIT_POLICY` | 审批审计目的地、保护与留存策略变更 | 安全管理员 | 新增 |
| `VIEW_AUDIT` | 查询审计事件全文 | 审计管理员 | 新增 |
| `EXPORT_AUDIT` | 导出审计事件 | 审计管理员 | 新增 |
| `MANAGE_AUDIT_POLICY` | 维护审计目的地、保护与留存策略 | 审计管理员 | 新增 |
| `VIEW_AUDIT_HEALTH` | 查看投递健康摘要（三类职责粒度不同） | 三类职责均持有 | 新增 |

`GLOBAL_CAPABILITIES` 改为上表 11 项的并集；三个项目角色的 `ROLE_CAPABILITIES` 一个字不动。

**五点实现约束**：

1. `MANAGE_SETTINGS` 本期不拆分：它覆盖 `routes_llm_settings.py` 的全部现有路由，不按"四条路由"算。
2. `MANAGE_GRANTS` 改归安全管理员，即 `/admin/grants` 三条路由移交；该能力同时承载"申请全局职责变更"。
3. `/admin/audit` 从 `MANAGE_USERS` 改挂 `VIEW_AUDIT`（路由守卫与侧栏入口两处一起改）。
   这是**既有行为变更**：只被授予系统管理员职责的账号将失去审计查询入口，需要写进迁移清单与发布说明。
4. `VIEW_AUDIT_HEALTH` 是同一能力、不同字段粒度：系统/安全管理员只看状态与错误码，审计管理员额外看队列深度与回执详情。粒度由服务层按职责裁剪，不拆能力。
5. 矩阵里每个"可"必须对应上表某个能力，不存在无能力承载的"可"（R01 的逐行核对口径）。

**为什么模型只加一张关联表、不建角色表**：三个职责是代码闭集，建 `role` 表会让"能力矩阵"
出现第二份可写副本；`user_global_role` 只存"谁是什么职责"，能力仍以 `rbac.py` 为唯一来源。

---

## 3. 判定模型（`rbac.py`）

`rbac.py` 保持**纯函数、不碰数据库**。新增参数由 `deps` 装配：

```python
def can(user, capability, *, project_id=None, roles=None,
        global_role=None, strict=False) -> bool: ...
def capabilities_for(user, *, roles=None, global_role=None, strict=False) -> frozenset[Capability]: ...
def scope_for_user(user, roles=None, *, strict=False) -> Scope: ...
```

判定顺序（`can`）：

1. 用户不存在/停用 → `False`（含超管，"停用就是真停用"）。
2. `strict=False` 且 `user.is_superadmin` → `True`（准备模式兼容路径，**逐字节保留**旧行为）。
3. 能力在 `GLOBAL_CAPABILITIES` → 只看 `global_role` 是否持有该能力；项目角色不贡献全局能力。
4. 项目能力 → 只看 `roles[project_id]` 的 `ROLE_CAPABILITIES`；全局职责**不**扩张项目能力。

`capabilities_for` 是展示用并集：全局职责能力 ∪ 全部项目角色能力；`strict=False` 时超管仍返回
`ALL_CAPABILITIES`。`scope_for_user`：`strict=False` 时超管仍 `all_scope()`；强制模式下只按显式
项目角色派生，**全局职责不扩张项目 Scope**（R04 的核心：只改 `can()` 会留下"进不了页面但列表
仍返回全量数据"的洞）。

**未知职责/未知角色一律空集合（fail-closed）**，与现有 `ROLE_CAPABILITIES.get(role, frozenset())` 同向。

`deps.get_current_user` 每请求：

```python
roles = grants.roles_of(conn, user.id)
global_role = global_roles.current(conn, user.id)      # 0/1 行
strict = mfa.policy(conn).enforced
request.state.global_role = global_role
request.state.capabilities = rbac.capabilities_for(
    user, roles=roles, global_role=global_role, strict=strict
)
```

`get_roles` / `get_capabilities` / `get_scope` 复用 `request.state`，不重复查询。角色/职责变更
**下一请求立即生效**——没有进程内缓存，也不需要主动清缓存。

---

## 4. 数据模型（迁移 0041 `rbac_separation`）

### 4.1 `user_global_role`（互斥由主键保证）

```sql
CREATE TABLE IF NOT EXISTS user_global_role (
    user_id     TEXT PRIMARY KEY REFERENCES user(id) ON DELETE CASCADE,
    role_code   TEXT NOT NULL CHECK (role_code IN
                    ('system_admin','security_admin','audit_admin')),
    granted_by  TEXT NOT NULL DEFAULT '',
    granted_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_global_role_code ON user_global_role(role_code);
```

`PRIMARY KEY(user_id)` 就是"每个账号至多一个全局职责"的库层约束；三类职责互斥不再靠应用层
`if`。`granted_by` 记批准执行人（离线 CLI 记 `offline-cli`）。

### 4.2 `approval_request`（申请即证据）

```sql
CREATE TABLE IF NOT EXISTS approval_request (
    id             TEXT PRIMARY KEY,
    kind           TEXT NOT NULL CHECK (kind IN
                       ('grant_duty','revoke_duty','disable_user','enable_user',
                        'delete_user','mfa_reset','identity_policy_change')),
    target_user_id TEXT NOT NULL DEFAULT '',
    requested_by   TEXT NOT NULL,
    payload_json   TEXT NOT NULL,
    payload_hash   TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN
                       ('pending','executed','rejected','expired')),
    note           TEXT NOT NULL DEFAULT '',          -- 申请人说明
    decision_note  TEXT NOT NULL DEFAULT '',          -- 审批人说明
    created_at     TEXT NOT NULL,
    expires_at     TEXT NOT NULL,
    decided_by     TEXT NOT NULL DEFAULT '',
    decided_at     TEXT,
    executed_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_approval_pending ON approval_request(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_approval_target ON approval_request(kind, target_user_id, status);
```

**为什么申请/审批/执行共用一行**：审批的"参数版本"就是这一行的 `payload_json`；把参数拆到
另一张表会让"审批的是 A 版本、执行的是 B 版本"重新变成可能。`payload_hash = sha256(规范化 JSON)`，
执行前重算并比对，DB 被手改即拒绝。

`target_user_id` / `requested_by` / `decided_by` **刻意无外键**：审计与审批记录必须比账号活得久
（与 `audit_log`、`ops_todo.last_run_id` 同一口径）。用户删除后记录仍在，页面按「已删除用户」显示。

### 4.3 `session.reauth_at`

```sql
ALTER TABLE session ADD COLUMN reauth_at TEXT NOT NULL DEFAULT '';
```

`reauth_at` = 最近一次**强鉴别**（密码 + 当前第二因子；准备模式下未绑定账号允许仅密码）的时刻。
新会话创建时写 `created_at` 的值——刚登录完的 5 分钟内本来就不需要再验一次。历史会话迁移后
`reauth_at=''`，按"从未再鉴别"处理（下一次高风险操作会要求再鉴别，失败方向安全）。

三张表都不登记 `retention._TABLES`：`user_global_role` 与账号同生命周期；`session` 本就随过期清理。
`approval_request` 是安全证据，保留期与 `audit_log` 同级（365 天）：M2 按
`retention.APPROVAL_RETENTION_DAYS` 只清理已终结（executed/rejected/expired）且超过 365 天的行，
**pending 永不清理**（删掉等于替人做决定）。**不**把 `approval_request` 交给 90 天的追加型保留任务——
那会悄悄删掉审批证据。

---

## 5. 互斥与不变量

实现集中在 `iims_server/global_roles.py`（服务层，唯一写入点），DAO 在 `dao/global_roles.py`。

1. **一人一职责**：`user_global_role` 主键保证；重复授予同一职责是幂等 no-op（更新 `updated_at`），
   换成另一职责必须走 `revoke` + `grant` 两次审批（防止"一次审批换掉职责"绕过目标检查）。
2. **审计管理员不得兼任项目 operator/project_admin**：
   - 授予 `audit_admin` 前检查目标现有 membership；有 operator/project_admin → 拒绝。
   - 给 `audit_admin` 授予 operator/project_admin → 拒绝；viewer 允许。
   - 既有数据可能已经违规：迁移不静默改数据，M2 只阻止**新**违规；违规账号在强制模式下由
     `audit_admin` 的项目能力判定自然失败关闭（审计管理员只有 viewer 才保留项目读）。
3. **最后一名有效职责人员不得被移除/停用/删除**：
   - 有效 = 账号启用 ∧ 持有 `user_mfa_factor.state='active'`。
   - 判定在**申请时**与**执行时**各跑一次；执行时以实时人员状态为准（R03：不凭申请时快照放行）。
   - 唯一系统管理员/安全管理员作为目标时没有独立审批人，普通流程明确拒绝并指向离线恢复（§8）。
4. **申请人/审批人/目标两两不同**：
   - `requested_by != target_user_id`（不得为自己申请）；
   - `decided_by != target_user_id`（不得审批涉及自己的申请）；
   - `requested_by != decided_by`（不得自提自批）。
   三条在服务层校验，不靠页面隐藏。
5. **管理账号的启停/删除**：目标当前持有全局职责才走审批；普通账号仍由系统管理员直接操作
   （PRD §5.2 只把"管理职责账号"纳入审批）。职责被撤销后再停用同一目标**不能**绕过审批：
   撤销请求本身已经走审批，停用请求按"执行时目标是否仍有职责"判断，撤销后目标已无职责则按
   普通账号处理——这正是 PRD 要求的"撤销本身就是审批过的动作"，不是漏洞。
6. **项目角色授予不得给自己**（PRD §5.1 矩阵"安全管理员授予/收回项目角色，不得给自己授权"）：
   `/admin/grants` 的 POST 在 `target.id == actor.id` 时拒绝。

---

## 6. 审批框架

### 6.1 谁能发起、谁能审批

| kind | 发起能力 | 审批能力 | 说明 |
| --- | --- | --- | --- |
| `grant_duty` / `revoke_duty` | `MANAGE_GRANTS`（安全管理员） | `APPROVE_IDENTITY_REQUEST`（系统管理员） | 目标必须启用且已完成 MFA |
| `disable_user` / `enable_user` / `delete_user` | `MANAGE_GRANTS`（安全管理员） | `APPROVE_IDENTITY_REQUEST`（系统管理员） | 仅当目标持有全局职责 |
| `mfa_reset` | `MANAGE_IDENTITY_POLICY`（安全管理员） | `APPROVE_IDENTITY_REQUEST`（系统管理员） | 替代 M1 的 Web 直接重置 |
| `identity_policy_change` | `MANAGE_IDENTITY_POLICY`（安全管理员） | `APPROVE_IDENTITY_REQUEST`（系统管理员） | 仅"向较弱方向"需要审批 |

审计策略变更（`APPROVE_AUDIT_POLICY` / `MANAGE_AUDIT_POLICY`）在 M3 接入；M2 只定义能力与归属，
不建无接收端的审批入口。

**准备模式的兼容例外**：`/admin/users/{id}/mfa/reset` 在"旧超管 ∧ `mfa_mode=prepare`"时保留
M1 的直接重置（仍需再鉴别与"执行人≠目标"），强制模式或职责账号一律走申请+审批。理由：准备模式下
旧超管本来仍是 M1 的全能身份，若唯一管理员在 M2 上线当天丢失验证器且还没有安全管理员，
直接重置是唯一在线恢复路径；强制模式（M4）后该例外自动消失。

### 6.2 状态机

```
                 approve（系统管理员，非申请人/非目标）
pending ─────────────────────────────────────► executed
   │                                                ▲
   │ reject（系统管理员）                            │ 授权变更 + 审计 + 申请状态
   └──────────────► rejected                        │ 同一事务提交
   │
   └─ 到期（24h）──► expired（执行/拒绝时惰性标记；列表按 pending + 过期时间显示"已过期"）
```

- **approved 不是独立状态**：PRD 要求"审批执行与授权变更、审计待投递记录同事务提交"；把
  "批准"和"执行"拆成两次点击会留下"已批准但未执行"的中间态，需要第二套权限与补偿逻辑。
  因此审批 POST 一步完成，状态直接 `executed`。
- **幂等**：对已 `executed` 的申请再次 approve → 返回既有结果（303 到详情/列表，页面提示"已执行"），
  不重复写角色/审计；对 `rejected`/`expired` → 明确拒绝。
- **历史状态**：列表显示 pending / executed / rejected / expired 四种；过期行不删除，保留证据。

### 6.3 参数绑定与实时复核

执行前（预检只用于快速失败；**权威复核在 `BEGIN IMMEDIATE` 内**重读后执行）：

1. `payload_hash` 重算比对（覆盖 `kind + target_user_id + payload + expires_at`；防参数/目标/到期时间被改）；
2. 审批人仍有 `APPROVE_IDENTITY_REQUEST`、仍启用；
3. 申请人与审批人仍两两不同（人员职责可能在申请后变更）；
4. 目标仍存在、状态符合（如撤销职责时目标仍持有该职责；停用时目标仍启用）；
5. 最后一名有效职责人员不变量（§5.3）；
6. 审计管理员项目角色冲突（§5.2）。

失败 → `status='rejected'`？不：**不改变申请状态**（避免一次失败的执行把可重试的申请烧掉），
返回 200 中文原因；申请人可重新发起。只有审批人明确点"拒绝"才写 `rejected`。

### 6.4 事务边界

`db.transaction` 不可嵌套。执行审批时**不调用** `audit_dao.record` / `grants.grant`（各自开事务），
而是由 `global_roles.approve()` 在一个事务里：

```
UPDATE approval_request SET status='executed', decided_by=?, decided_at=?, executed_at=?
 WHERE id=? AND status='pending' AND expires_at > ?
INSERT/UPDATE/DELETE user_global_role / user / membership ...
INSERT INTO audit_log(...)
```

`UPDATE ... WHERE status='pending' AND expires_at > ?` 的 rowcount 是并发/过期闸门：两个审批人同时点，
只有一个生效；刚好跨过到期时刻的申请不会被“补执行”。预检（`_load_pending`）与写锁之间的窗口由
事务内重读 + 重复核关闭，不能在 `BEGIN IMMEDIATE` 之外做最后一人/一人一职责判断。
审计动作按 kind 落 `global_role_granted` / `global_role_revoked` / `disable_user` / `enable_user` /
`delete_user` / `mfa_reset`，detail 固定键集（不因执行路径不同换形状）。

---

## 7. 高风险操作的近期再鉴别（5 分钟）

PRD §5.2：账号管理、项目角色授予/撤销、绑定许可签发、职责变更、MFA 重置、策略变更、项目删除/
配置包应用、审计导出及其审批，要求操作者在最近 5 分钟重新验证密码与第二因子。

**机制**：`session.reauth_at` + `deps.require_recent_reauth(request)`。

- 通过条件：`parse_text(session.reauth_at)` 距现在 ≤ 300 秒。
- 不通过 → 抛 `deps.ReauthRequired`，异常处理器 303 到 `/reauth?next=<当前路径>`。
- `/reauth`：GET 渲染表单（当前密码 + 验证码/恢复码），POST 校验：
  - 密码必须正确（`core_auth.verify_password_record`）；
  - 因子为 `active` 时，必须再验一次 TOTP/恢复码（复用 `purpose='login'` 挑战的失败计数与
    时间步防重放，`routes_home._reauth_with_factor` 同款）；
  - 因子非 `active` 时只允许**准备模式**下的密码再鉴别，并在页面明示"尚未绑定第二因子"——
    强制模式下不存在这种账号的完整会话（M1 已保证），所以不是绕过。
  - 成功后 `UPDATE session SET reauth_at=now`，审计 `reauth_success`，303 回 `next`（只接受
    站内绝对路径，`//` 与带 scheme 的值一律回落 `/`）。
- 失败 → 200 重渲染 + 审计 `reauth_failed`（detail 只记原因码，**验证码不进审计**）。
  密码错误按登录同口径计入密码失败计数并可能锁定账号（否则被盗会话可以在 `/reauth`
  上无限试密码）；再鉴别成功清密码计数，**不动** MFA 计数/锁定（那由因子验证路径管）。

挂载点（逐条显式调用，不挂 router 级）：`/admin/users` 的五个写路由、MFA 许可/重置、
`/admin/grants` 两个写路由、职责/审批/策略写路由、`/projects` 新建、`/projects/{id}/delete`、
配置包**应用**（上传/预览是读路径，按 PRD §5.2 只对"应用"要求再鉴别）。读页面不要求再鉴别。

**测试兼容**：`sessions_dao.create` 默认 `reauth_at=created_at`，所以测试里刚登录的会话天然通过；
需要验证拦截的用例显式把 `reauth_at` 改成 10 分钟前。

---

## 8. 管理投影、导入边界与旧超管迁移

### 8.1 最小管理投影

- 新增 `projects_dao.list_management_directory(conn)`：只返回 `slug / name / enabled`，
  **不接 Scope**、不读报告/检查项/凭据。使用点只有项目注册页与授权页的项目下拉。
- 新增项目注册页 `GET /admin/projects`（`MANAGE_PROJECTS`）：目录 + 新建表单 + 删除按钮；
  新建成功后 303 回本页，**不自动打开项目数据页**；不自动授予操作者项目角色。
- `/admin/grants` 的项目下拉从 `list_visible(all_scope())` 改为最小目录；用户下拉继续保留
  "被授权者"（安全管理员需要看到账号状态，但不含密码摘要/因子材料）。
- 账号选择目录的唯一来源是 `dao/users.list_directory()`（`UserDirectoryEntry`：
  id / username / display_name / enabled / is_superadmin）。职责、授权、审批页只用它，
  **不把完整 `User` 对象传进这些页面上下文**；`admin_users` 页仍用完整对象（系统管理员
  要显示第二因子状态，且该页既有口径不变）。
- 业务项目列表 `/projects` 保持按 Scope 过滤；系统管理员没有项目角色时看到空列表，但侧栏
  有"项目注册"入口——项目数据与项目注册两条路径在**结构上**分开。

### 8.2 配置包导入边界

`MANAGE_PROJECTS` 只是"可以进入导入流程"，不是"可以覆盖任何项目"：

- 上传/预览/应用三个阶段都已在路由依赖上校验 `MANAGE_PROJECTS`；
- 预览与执行时，对每个 `matched_slug` 非空且 `mode ∈ {merge, overwrite}` 的计划行，
  追加 `rbac.can(actor, EDIT_PROJECT, project_id=matched_slug, roles=roles)` 校验；
- 任一目标无权 → 整批拒绝（预览页/上传页中文错误，**零写入**），不提供"跳过无权项目"的部分导入；
- `mode='new'` 不受此限（新建是 `MANAGE_PROJECTS` 的明确语义），但新建后同样不自动授予角色。

### 8.3 旧超管迁移

- **准备模式**：`is_superadmin` 继续等价 `ALL_CAPABILITIES`（M1 行为逐字节不变）。
- **强制模式**（`mfa_mode=enforced`）：
  - `rbac.can` / `capabilities_for` / `scope_for_user` 三处短路全部失效，按职责 ∪ 项目角色判断；
  - `scope_for_user` 无项目角色即空范围（**只改 can 不改 scope 是 M2 的头号回归风险**）；
  - 其余 `is_superadmin` 使用点逐项处置（清单见 §8.3.1）；
  - Web 不允许再授予旧超管标志（`create_user` 收到 `is_superadmin=1` 时拒绝并提示用职责）；
  - 旧超管账号仍保留 `is_superadmin` 列（兼容数据），但不再产生能力；页面显示"旧超管（未迁移）"。
- **离线运维命令**（仅 CLI，不启无认证 Web 入口）：
  - `iims-server duty-grant --username <u> --role system_admin|security_admin|audit_admin`：
    直接写 `user_global_role`，`granted_by='offline-cli'`，写审计；不受"申请人≠目标"约束
    （宿主机 root 是更高信任域，与 M1 的 `mfa-issue-permit` 同一口径）。
  - `iims-server duty-revoke --username <u>`：同一通道，仍校验最后一名有效职责人员不变量。
  - `iims-server duties-status`：打印强制模式、旧超管账号、三类职责的有效人员数，供迁移前核对。
  - 强制模式启用本身仍由 M4 的发布流程执行；M2 只提供把职责先配齐的工具。

#### 8.3.1 `is_superadmin` 使用点清单

| 文件 | 用途 | 强制模式处置 |
| --- | --- | --- |
| `rbac.can` | 能力全通 | 失效，按职责 ∪ 项目角色 |
| `rbac.capabilities_for` | 全部能力（展示） | 失效，取并集 |
| `rbac.scope_for_user` | 全量范围 | 失效，按显式项目角色 |
| `routes_admin.create_user` | 新建时授予旧标志 | 拒绝；提示用职责 + 审批 |
| `routes_admin._grants_page` | 用户下拉排除旧超管 | 强制模式下不再按旧标志排除（职责账号可另授项目角色；审计管理员的 operator/project_admin 由互斥检查拦） |
| `routes_home` 摘要/密钥指纹 | 超管才看全局统计/指纹 | 改为 `VIEW_AUDIT_HEALTH` / `MANAGE_USERS` 派生 |
| `portal._message_box` | 全局 system_health 键仅超管 | 改为 `VIEW_AUDIT_HEALTH`；项目级键仍按 scope |
| `overview.build` | 超管展示全部项目 | 强制模式下按 scope（空则空） |
| `routes_projects._project_row` | 角色文案显示"超级管理员" | 改为显示职责中文名或"旧超管（未迁移）" |
| `cli._cmd_init_admin` | 初始化写旧标志 | 保留（引导账号），职责由 `duty-grant` 配齐 |

---

## 9. 页面、路由与导航

| 路由 | 能力 | 说明 |
| --- | --- | --- |
| `GET /admin/users` + 5 个写路由 | `MANAGE_USERS` | 增加"全局职责"列；写操作先过再鉴别 |
| `GET /admin/grants` + 2 个写路由 | `MANAGE_GRANTS` | 项目下拉改最小目录；禁止给自己授权 |
| `GET /admin/duties` + `POST /admin/duties/request` | `MANAGE_GRANTS` | 职责一览、申请授予/撤销、管理账号启停/删除申请 |
| `GET /admin/approvals` + approve/reject | `APPROVE_IDENTITY_REQUEST`（看也允许 `MANAGE_GRANTS` 看自己提的） | 待审列表 + 最近决定 |
| `GET /admin/projects` + create/delete | `MANAGE_PROJECTS` | 最小目录；新建不自动打开项目 |
| `GET /admin/identity` + `POST /admin/identity` | `MANAGE_IDENTITY_POLICY` | 组合鉴别参数；向弱方向调整生成审批申请 |
| `GET /admin/audit` | `VIEW_AUDIT` | 既有页面改能力 |
| `GET/POST /reauth` | 登录即可 | 5 分钟再鉴别 |

侧栏（`base.html`）按能力显示：

- `manage_users` → 用户管理
- `manage_grants` → 项目授权、安全管理（职责）
- `approve_identity_request` → 审批记录
- `manage_projects` → 项目注册
- `manage_identity_policy` → 身份策略
- `view_audit` → 操作审计（**不再**用 `manage_users`）
- 模型设置不变（`manage_settings`）

全局入口不计入项目二级导航的 16 入口守卫（PRD §8 校正），不改 `_project_nav_macro.html`。

---

## 10. 审计动作与敏感面

新增动作（`audit_dao.ACTION_LABELS` + 两处键集登记同步）：

| 动作 | detail 键 | 绝不写入 |
| --- | --- | --- |
| `approval_requested` | `kind`、`role_code`、`target_username`、`approval_id` | — |
| `approval_approved` | `kind`、`role_code`、`target_username`、`approval_id` | 参数正文（只记键） |
| `approval_rejected` | `kind`、`role_code`、`target_username`、`approval_id` | 申请人/审批人备注全文 |
| `approval_expired` | `kind`、`role_code`、`target_username`、`approval_id` | — |
| `global_role_granted` | `role_code`、`target_username`、`approval_id`、`offline` | — |
| `global_role_revoked` | `role_code`、`target_username`、`approval_id`、`offline` | — |
| `identity_policy_changed` | `keys`、`approval_id` | 策略值逐条（只记键名） |
| `reauth_success` | `method`（`totp`/`recovery`/`password`） | 验证码、密码 |
| `reauth_failed` | `reason`（`password`/`code`/`locked`/`mfa_required`） | 验证码、密码 |

`disable_user` / `enable_user` / `delete_user` / `mfa_reset` 沿用 M1 动作，**detail 形状与
直接路由逐字一致**（enable/disable 为空、delete 记 `username`、mfa_reset 记
`target_username`）；审批关联由 `approval_approved` 行承担，不往领域动作里塞 `approval_id`。

**键集按动作固定**（M1 的 `mfa_bind_started` 先例）：同一动作的直接路径与审批路径写
**完全相同**的键集，审批关联不改变领域动作的形状，避免下游导出/检索 KeyError。

---

## 11. 验收映射（R01–R07）

| 编号 | 落点 | 测试 |
| --- | --- | --- |
| R01 | §2 能力矩阵 + 逐路由能力绑定；直接 URL/构造请求同样校验 | `test_server_global_roles.py::test_r01_*`：三职责 × 11 能力矩阵；四职责访问对方页面 404 |
| R02 | §5 互斥 + §6 两两不同；自授/自批/给自己授项目角色/冲突职责并发 | `test_r02_*`：服务层拒绝、零部分生效 |
| R03 | §6.2 状态机 + §5.3 实时复核；过期/参数变/人员失权/重复执行/最后一人 | `test_r03_*`：幂等、过期拒绝、最后有效职责人员不可移除 |
| R04 | §8.3 三处短路 + 使用点清单；旧标志/旧会话/跨项目角色 | `test_r04_*`：强制模式下旧超管无能力、scope 为空；准备模式旧行为不变 |
| R05 | §2 审计管理员约束 + 审计页能力；兼任项目写角色/系统管理员查审计全文 | `test_r05_*`：授予冲突拒绝；`/admin/audit` 按 `VIEW_AUDIT` 判定 |
| R06 | §5.3 最后有效职责人员；唯一管理员重置/启停；六人冗余 | `test_r06_*`：唯一职责人员普通流程拒绝，离线 CLI 可恢复 |
| R07 | §8.1 最小管理投影 + §8.2 导入边界 | `test_r07_*`：目录不含敏感字段；越权 merge/overwrite 整批零写入 |

---

## 12. 本期刻意不做

- **M3 独立审计接收端**：`VIEW_AUDIT` / `EXPORT_AUDIT` / `MANAGE_AUDIT_POLICY` 能力与归属已定，
  但没有接收端、队列、健康页；不建空壳页面冒充已交付。
- **M4 强制启用与回滚**：不改 `mfa_mode` 的写入入口；`duty-grant` 只配职责，不替 M4 切换模式。
- **通用角色编辑器 / menu 表 / role_menu**：PRD 明确不做。
- **给已有八个模块补 `_can_edit` 项目化**：PRD §1.1 的已知不修清单，本期只保证**新增**控件按当前项目能力判断。
- **密码周期、会话闲置超时、OIDC/SAML/LDAP**：PRD §1.2 暂不纳入。
