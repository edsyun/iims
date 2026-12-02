# 组合鉴别（M1）技术设计

**日期**：2026-12-01
**状态**：M1 已实现（2026-12-02 核对，合入 `develop`）
**需求基线**：[PRD v4](../plans/2026-12-01-rbac-menu-permission-prd-v4.md) §3、§4、§9.1、§11（A01–A08）
**范围**：仅 M1（身份流程）。职责分离（M2）、独立审计端（M3）、强制启用（M4）不在本设计内。

本设计回答 PRD §10 要求的四件事中属于 M1 的三件：**状态机**、**数据迁移**、**许可交付与再鉴别**。第四件（独立接收端协议）随 M3。

---

## 1. 状态机

### 1.1 两个正交维度

PRD §9.1 明确"准备模式不等于第二因子可跳过"，因此**全局模式**与**用户因子状态**必须分开建模，登录要求由二者的笛卡尔积决定。

**全局模式**（`app_setting.mfa_mode`）：`prepare`（默认）| `enforced`。
默认 `prepare` 是存量兼容决策：升级后不改变任何现有账号的登录方式，直到运维显式切换。

**用户因子状态**（`user_mfa_factor.state`）：

| 值 | 含义 | 进入条件 | 离开条件 |
| --- | --- | --- | --- |
| 无行 | 从未绑定 | 初始 | 首次绑定成功 |
| `pending` | 待确认（种子已生成、未验证） | 凭有效绑定许可开始绑定 | 确认成功 → `active`；超时/取消 → 删除行 |
| `active` | 已绑定 | 确认成功 | 管理重置 → `reset` |
| `reset` | 管理重置后待重绑 | 管理员执行 MFA 重置 | 凭重绑许可重新绑定 → `active` |

`pending` 不参与登录判定（未确认的因子不得生效），但**必须存在**：否则用户刷新绑定页会拿到第二个种子，两个种子都可能是用户真正扫进手机的那个。

### 1.2 登录判定表（实现即 `mfa.login_requirement()`）

| 全局模式 | 因子状态 | 密码通过后的下一步 |
| --- | --- | --- |
| `prepare` | 无行 | 直接签发完整会话（兼容路径，界面标记"安全增强未强制启用"） |
| `prepare` / `enforced` | `active` | 建 `purpose=login` 挑战 → 受限态 |
| `prepare` / `enforced` | `reset` | 建 `purpose=bind` 挑战（须重绑许可）→ 受限态 |
| `enforced` | 无行 | 建 `purpose=bind` 挑战（须绑定许可）→ 受限态 |

**关键点**：只要用户自己完成了绑定，即使全局还在 `prepare`，该用户也必须过第二因子。这是 A01/A03 能在准备模式下验收的前提，也是"准备模式"与"第二因子可跳过"的分界。

### 1.3 受限登录态

**受限态不是会话。** 这是本设计最重要的一个结构选择：

- 完整会话 = `session` 表一行 + `iims_session` cookie（签名会话 id）；
- 受限态 = `mfa_challenge` 表一行 + `iims_stepup` cookie（**另一把 salt 签名**的挑战 id）。

`deps.get_current_user()` 只读 `iims_session`，因此"未完成第二因子的 cookie 不能被业务认证依赖接受"在**结构上**成立，不依赖任何 `if` 判断。反之，受限态路由只读 `iims_stepup`，完整会话不能用来走绑定/改密流程（避免用长效会话绕过再鉴别）。

A01 的"访问 `/me` 与 `/me/tokens` 均拒绝"由此自动满足：受限态没有会话，`get_current_user` 抛 `NotAuthenticated`。

**不扩大 `must_change_password` 白名单。** 现有白名单是 `{/me, /logout}`，而 `/me` 含令牌创建表单。受限态改密走 `/login/step-up/password` 专用路由，白名单一个字不改。

### 1.4 挑战生命周期

```
创建（密码通过）
  ├─ 有效期：app_setting.mfa_challenge_ttl_minutes（默认 5，范围 1–5）
  ├─ 绑定：user_id + purpose + csrf_token；ip / user_agent 仅记录留痕（**不比对**，兼容 NAT/代理）
  ├─ 一次性：consumed_at 非空即不可再用
  └─ 过期：expires_at 之后一律拒绝（读取时判定，不靠定时任务）

消费（验证成功）
  ├─ 原子置 consumed_at（UPDATE ... WHERE consumed_at IS NULL，rowcount=0 即并发失败）
  ├─ 清零 mfa_failed_attempts / mfa_locked_until
  └─ 签发**新**会话 id（不复用挑战 id，见 MFA-03）

失败
  ├─ challenge.failed_attempts += 1（达 mfa_challenge_max_failures 即作废该挑战）
  └─ user.mfa_failed_attempts += 1（达 mfa_account_max_failures 即写 mfa_locked_until）
```

**两级计数必须分开存储**，这是 MFA-05 的核心：

- 挑战级（`mfa_challenge.failed_attempts`）：防止单个挑战被反复试；
- 账号级（`user.mfa_failed_attempts`）：防止"换一个新挑战重新试"绕过限制。

若只做挑战级，攻击者每 5 次失败就重新登录拿新挑战，等于无限次尝试。若只做账号级，无法表达"这个挑战已作废"。

### 1.5 时间步防重放（MFA-04）

`user_mfa_factor.last_used_step` 记录**已消费的最大时间步**。验证时：

```sql
UPDATE user_mfa_factor
   SET last_used_step = :step
 WHERE user_id = :uid
   AND (last_used_step IS NULL OR last_used_step < :step)
```

`rowcount = 0` 即"该时间步已被消费"，原子拒绝。用 `UPDATE ... WHERE` 而不是"先查再写"，是因为两个并发请求都能通过"先查"，只有一个能通过 `WHERE`。

窗口为前后各一个时间步（`valid_window=1`），所以同一时刻可能有 3 个合法码，但只有**当前步**被记录——窗口内的旧码在消费后自然失效。

**绑定确认这条路径单独说明**（实现时踩过）：`confirm_binding` 执行时该行还是 `state='pending'`，而上面这条 `UPDATE` 只认 `active`，所以**不能**在那里调 `consume_totp_step`——必然 `rowcount=0`，表现为用户一次都绑不上，还看到"该验证码已使用"的误导提示。

正确做法是把**确认绑定用掉的那个时间步**作为参数交给 `activate_binding`，随激活一起落库：

```sql
UPDATE user_mfa_factor
   SET state = 'active', secret_enc = pending_secret_enc, ..., last_used_step = :step
 WHERE user_id = :uid AND pending_secret_enc <> ''
```

少了这一步，绑定成功后 30 秒内同一个验证码还能再换一个会话——重放防线就只存在于登录路径上，而绑定路径恰好是攻击者已经拿到过一次码的地方。回归用例 `test_binding_code_cannot_be_reused_to_log_in` 钉住这一条。

绑定路径本身**不需要**独立的重放保护：许可是一次性的（`activate_binding` 内原子核销），且 `start_pending` 每次都会重新生成候选种子。

### 1.6 凭据版本与吊销

`user.credential_version` 在**任何因子变更**（首次绑定、更换验证器、管理重置、重发恢复码）时 +1，并同时：

1. `sessions_dao.revoke_all_for_user()`——所有会话失效；
2. `api_tokens.revoke_all_for_user()`——所有 OpenAPI Token 失效（M1 新增该函数）。

重发恢复码（`/me/mfa/recovery`）在同一响应里换发新的 MFA 会话：否则用户刚轮换完凭据就被踢回登录页，
且旧会话还有效。首次绑定/更换因子由绑定确认路径完成同样的吊销 + 换发。

PRD §4.2 明确"首次绑定完成即提升用户凭据版本"，不能推迟到强制启用——否则已绑定账号仍可用准备模式下发的旧凭据绕过。

`credential_version` 同时写入 `mfa_bind_permit.credential_version`：许可绑定签发时的凭据版本，核销时比对。版本变了说明期间发生过因子变更，许可作废。

---

## 2. 数据迁移（0040）

现有 `MIGRATIONS` 最大序号 39，本期取 **0040**（`mfa_identity`）。

### 2.1 user 表新增列

| 列 | 类型 | 默认 | 用途 |
| --- | --- | --- | --- |
| `mfa_failed_attempts` | INTEGER | 0 | 账号级 MFA 失败计数（**不复用** `failed_attempts`） |
| `mfa_locked_until` | TEXT | NULL | MFA 锁定到期（与密码锁定分开） |
| `credential_version` | INTEGER | 1 | 凭据版本，因子变更即 +1 |

`is_locked()` 改为"密码锁定 ∨ MFA 锁定"。分开存而不是复用 `locked_until`，原因见 §3.1。

### 2.2 四张新表

```sql
CREATE TABLE user_mfa_factor (
    user_id            TEXT PRIMARY KEY REFERENCES user(id) ON DELETE CASCADE,
    state              TEXT NOT NULL CHECK (state IN ('pending','active','reset')),
    secret_enc         TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    activated_at       TEXT,
    reset_at           TEXT,
    pending_expires_at TEXT,
    last_used_step     INTEGER
);

CREATE TABLE mfa_recovery_code (
    user_id    TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    code_hash  TEXT NOT NULL,
    created_at TEXT NOT NULL,
    used_at    TEXT,
    PRIMARY KEY (user_id, code_hash)
);

CREATE TABLE mfa_challenge (
    id              TEXT PRIMARY KEY,
    user_id         TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    purpose         TEXT NOT NULL CHECK (purpose IN ('login','bind','password')),
    csrf_token      TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    consumed_at     TEXT,
    ip              TEXT NOT NULL DEFAULT '',
    user_agent      TEXT NOT NULL DEFAULT ''
);

CREATE TABLE mfa_bind_permit (
    id                 TEXT PRIMARY KEY,
    user_id            TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    purpose            TEXT NOT NULL CHECK (purpose IN ('initial_bind','rebind')),
    token_digest       TEXT NOT NULL UNIQUE,
    credential_version INTEGER NOT NULL,
    issued_by          TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    expires_at         TEXT NOT NULL,
    consumed_at        TEXT
);
```

四张表**都不登记** `retention._TABLES`：挑战与许可是短生命周期状态（过期即不可用，由清理任务按 `expires_at` 删除），因子与恢复码是**认证材料**，必须与账号同生命周期，绝不能被 90 天保留任务清掉——清掉等于悄悄解绑所有人的第二因子。

`mfa_challenge` / `mfa_bind_permit` 的清理走 `retention` 的独立小任务（按 `expires_at < now - 1 天`），**只删已过期行**。

### 2.3 恢复码存储

恢复码是高熵随机值（10 字节 base32，约 80 bit），**用 sha256 而非 PBKDF2**：

- PBKDF2 的 26 万次迭代是为低熵密码设计的，10 个码 × 26 万次会让"重发恢复码"耗时数秒；
- 80 bit 随机值离线爆破不可行，慢哈希不带来实际收益。

摘要绑定用户：`sha256(f"{user_id}:{code}")`，防止 A 用户的码在 B 用户处命中。

### 2.4 加密与 AAD

MFA 种子是**用户级、无项目维度**的秘密。现有 `record_aad(record_id, project_id)` 无法表达"用户 + 用途"，而 `secretstore` 模块约定写死"AAD 只从 `record_aad` 构造"。

本期**新增** `core.secrets.user_aad(user_id, purpose)`（与 `record_aad` 同构、独立函数），并在 `secretstore` 增加 `encrypt_user_secret` / `decrypt_user_secret`，同时改写模块约定第 2 条。

**禁止**把 `user_id` 塞进 `record_aad` 的 `project_id` 位置：AAD 错配表现为"密文无法解密"，会被误判为密钥损坏，正是该文件头警告的头号陷阱。

用途串固定为 `"totp"`，写进 AAD 后不可改（改了已存密文全解不开），与 `GLOBAL_AAD_SCOPE` 同一口径。

---

## 3. 与现有代码的接缝

### 3.1 密码步与组合鉴别步拆分（MFA-05）

现状：`auth.authenticate()` 在密码校验通过后**立即**调 `users_dao.register_success()`，该函数把 `failed_attempts` 与 `locked_until` 一并清零。

若 MFA 失败复用同一计数器，攻击者只要掌握密码，每次提交正确密码即清零计数 → TOTP 可无限爆破。因此：

| 步骤 | 触发点 | 清零对象 |
| --- | --- | --- |
| 密码步成功 | `auth.authenticate()` | 仅 `failed_attempts` / `locked_until`（密码计数） |
| 组合鉴别成功 | `mfa.consume_challenge()` | `mfa_failed_attempts` / `mfa_locked_until` |

实现上**不改** `register_success()` 的既有语义（它清的是密码计数，正确），而是把 MFA 计数放在**独立的列**（§2.1）。这样"密码正确不清除第二因子失败状态"由**列隔离**保证，不依赖调用顺序。

`is_locked()` 同时看两列：任一未到期即锁定。`authenticate()` 在密码校验**之前**判锁定——包括 MFA 锁定，因为"账号已锁定"不应因攻击者掌握密码而放行。

### 3.2 首次绑定许可

`mfa_bind_permit` 是**一次性高熵许可**：

- 明文只在签发响应里出现一次（管理页 / CLI stdout），库里只存 sha256；
- 绑定 `user_id` + `purpose` + `credential_version` + 到期（默认 30 分钟）；
- 核销与确认因子、提升版本、吊销旧凭据在**同一事务**内完成；
- 重发使旧许可失效（同一用户同一 purpose 的未核销许可作废）。

**交付**：PRD 要求"经与初始密码不同的已核实渠道交付本人"。这是流程要求，程序只保证"许可不由密码通知携带"——管理页把许可单独显示并要求管理员另行传递，CLI `iims-server mfa-issue-permit` 输出到 stdout 供人工转交。

**职责分离的 M1 过渡**：`MANAGE_IDENTITY_POLICY` 能力本期引入，但 M1 阶段仍由 `is_superadmin` 短路覆盖（M2 才把全局能力改挂到三类职责）。为避免 M1 出现"单个管理员自签自绑"，服务层强制：

- `mfa_bind_permit.issued_by` 不得等于目标用户本人（不得为本人签发）；
- 管理重置的执行人不得等于随后签发重绑许可的人——落点是 `user_mfa_factor.reset_by`
  （**独立一列**，不是从 `reset_at` 反推：反推只能知道"什么时候"，不知道"谁"）。

两条都在**签发时**校验，不是事后查审计：审计能告诉你发生过什么，但拦不住它发生。

单人环境因此会死锁，这是 PRD §5.2 要的结果（"明确拒绝并指向 §5.3 受控离线恢复，禁止临时自批、兼任或取消 MFA"）。逃生口是 `iims-server mfa-issue-permit`：它以 `issued_by='offline-cli'` 直接写 DAO 层，与任何真实管理员 id 都不相等，所以**永远不受这两条约束**——能登宿主机本来就是更高的信任域，在这里假装校验只是自欺。

M2 接入审批后，审批记录成为第三道约束，这两条继续保留。

### 3.2.1 自助换绑许可（PRD §4.3 第 2 条）

"首次绑定"与"更换验证器"的门槛不同，不是同一套许可：

| 场景 | 因子现状 | 门槛 | 签发者 |
| --- | --- | --- | --- |
| 首次绑定 | 无行 / `pending` | 管理员签发的 `initial_bind` 许可 | 另一名管理员或 CLI |
| 更换验证器 | `active` | **当前密码 + 当前因子一次**（TOTP 或恢复码） | 本人 |
| 重置后重绑 | `reset` | 管理员签发的 `rebind` 许可 | 另一名管理员或 CLI |

自助路径调 `mfa.issue_self_service_permit(conn, user=user)`：它只豁免"签发人≠目标"
一条，其余校验（`purpose='rebind'`、按当前 `credential_version` 绑定、30 分钟 TTL、
一次性）逐条不变。**要求因子必须是 `active`**——`none` / `reset` 一律拒绝，否则
"仅掌握密码"就能给自己发钥匙。

为什么不给自助路径开一条"无许可直接激活"的捷径：`activate_binding` 的原子性建立在
"核销许可"这一步上（许可核销失败 → 整体回滚，不会留下"旧因子已删、新因子未立"的
中间态）。多一条无许可入口，等于在整条链最关键的写事务里加一个没有守卫的分支，
代价远大于省下的一行许可记录。

许可用途在确认时由 `_permit_purpose(conn, user)` **按用户当前状态**决定，不由客户端
传入：`active` / `reset` 只接受 `rebind`，其余只接受 `initial_bind`。否则一张
`initial_bind` 许可就能替换掉正在使用的验证器，绕过上面"密码 + 当前因子"那道门。

### 3.3 受限态改密

`/login/step-up/password`：

- 只接受 `iims_stepup` cookie 且 `challenge.purpose == 'password'`；
- 校验当前密码（防"捡到别人的手机"）+ 新密码策略；
- 成功后按 §1.2 判定表推进：仍需绑定时建 `purpose=bind` 挑战，否则签发完整会话。

`must_change_password` 白名单保持 `{/me, /logout}` 不变。

### 3.4 时间与锁定口径

- 挑战与锁定的 `expires_at` / `locked_until` 用 `models.now_text()`（本地时区 + 偏移），比较走 `parse_text()`，**不做字符串比较**——`sessions.py` 头注释记录的"跨偏移字符串序 ≠ 时间序"边界在这里同样成立。
- 锁定解除不需要定时任务：`is_locked()` 现算。
- 时钟漂移是 TOTP 的已知风险（PRD §12）：部署手册需写明 NTP 依赖。设计上不做"放宽窗口"的可配置项，窗口固定前后各一步。

---

## 4. 能力与设置

### 4.1 新增能力（M1 只引入，M2 才绑定到职责）

| 能力 | M1 用途 | M2 归属 |
| --- | --- | --- |
| `MANAGE_IDENTITY_POLICY` | 签发绑定许可、执行 MFA 重置、修改鉴别策略 | 安全管理员 |
| `APPROVE_IDENTITY_REQUEST` | M1 未启用（审批框架在 M2） | 系统管理员 |

M1 阶段二者都进 `GLOBAL_CAPABILITIES`，实际由 `is_superadmin` 短路放行——与现有四个全局能力同状态。M2 再把 `GLOBAL_CAPABILITIES` 改为"职责 → 能力"映射的并集。

### 4.2 设置项（`dao/settings.DEFAULTS`）

| 键 | 默认 | 范围 | 说明 |
| --- | --- | --- | --- |
| `mfa_mode` | `prepare` | prepare / enforced | 全局模式 |
| `mfa_challenge_ttl_minutes` | 5 | 1–5 | 挑战有效期 |
| `mfa_challenge_max_failures` | 5 | 3–5 | 挑战级阈值 |
| `mfa_account_max_failures` | 5 | 3–5 | 账号级阈值 |
| `mfa_lock_minutes` | 15 | 15–60 | MFA 锁定时长 |

范围校验在写入路由做，越界拒绝（A08）。**不提供**"关闭锁定""无限挑战""放宽窗口"的键——PRD §3 明确这三项不可配。

会话时长、密码失败阈值、密码长度沿用现有默认值，本期不新增写入页面。

---

## 5. 审计动作

新增动作（`dao/audit.ACTION_LABELS` + `tests/test_server_audit_secrets.DETAIL_KEYS` 两处登记）：

| 动作 | detail 键 | 绝不记录 |
| --- | --- | --- |
| `mfa_bind_started` | `purpose`、`self_service` | 种子、二维码内容、otpauth URI |
| `mfa_bound` | `purpose` | 种子、二维码内容、otpauth URI |
| `mfa_bind_failed` | `reason` | 用户提交的验证码 |
| `mfa_verified` | `method`（totp / recovery） | 验证码、恢复码 |
| `mfa_verify_failed` | `reason`、`locked` | 验证码 |
| `mfa_locked` | `minutes` | — |
| `mfa_unlocked` | （空对象） | — |
| `mfa_reset` | `target_username` | 旧种子、恢复码 |
| `mfa_permit_issued` | `purpose`、`expires_at` | **许可明文** |
| `mfa_recovery_regenerated` | `count`、`method` | 恢复码明文 |

`object_type='user'`，`object_id` = 目标用户 id（与既有 user 语义一致）。

`mfa_bind_started` 的 `self_service` 在**两条路径上都写**（首次绑定写 `false`，自助换绑写
`true`），而不是"自助多一个键"。键集合必须按**动作**固定：导出与检索按动作取字段，
同一动作两种形状会让下游拿到 `KeyError`；而"这次是谁发起的"本身是审计要回答的问题之一，
藏进"键的有无"里既不可查询也不可读。

**三处刻意不写**（设计初稿列过，实现时删掉，理由记在这里免得下次又被加回来）：

- `mfa_permit_consumed`——许可核销与因子激活在**同一事务**里，`mfa_bound` 就是它的记录。
  再写一条只会让"绑定成功"在审计里出现两行，读的人还得自己判断哪条是主事件。
- `mfa_policy_changed`——M1 **没有**鉴别策略的写路由（`mfa_mode` 等只读，改值走库/运维），
  没有变更就没有事件。等 M4 做强制启用开关时一并加。
- `mfa_challenge_expired`——挑战过期是**被动**结果（用户关页面），没有动作发生。
  记它会让审计表被"什么都没做"的行淹没；清理仍由 `retention` 按 `expires_at` 做。

---

## 6. 验收映射（A01–A08）

| 编号 | 本设计的落点 |
| --- | --- |
| A01 | §1.3 受限态不是会话 → 业务/管理/令牌/`/me` 全部 303 到登录页 |
| A02 | §1.2 判定表 + §3.2 许可；绑定未确认不生效（`pending` 不参与登录） |
| A03 | §1.5 时间步原子消费 + §1.4 两级计数 + §3.1 列隔离 |
| A04 | §1.6 版本提升 + 会话/Token 全吊销 |
| A05 | §2.4 用户维度 AAD；跨用户解密失败有专测 |
| A06 | §3.2 许可一次性 + 签发人≠目标 + 版本绑定 |
| A07 | §1.6 旧凭据失效；`reset` 状态不退为"从未绑定" |
| A08 | §4.2 范围校验；`mfa_mode` 无普通开关可退出强制 |

---

## 7. 本期刻意不做

- **记住设备 / 长期免验证**：PRD §4.2 明确不提供。
- **短信 / 邮件身份核验平台**：许可能力是流程要求，不建第二套核验基建。
- **TOTP 之外的因子**（WebAuthn、推送）：PRD §1.2 暂不纳入。
- **全系统主密钥轮换**：PRD §9.4 明确本期不承诺，M4 前只做备份/恢复演练。
- **M2 的审批框架**：M1 只用"签发人≠目标""重置人≠发许可人"两条硬约束兜底。
