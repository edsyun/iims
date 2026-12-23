# 密码重置邮件链路（系统 SMTP + 邮箱绑定核验 + 忘记/重置密码）设计（已实现）

- 日期：2026-12-19
- 状态：**已实现**（迁移 0049，D1–D4 分四段落地、D5 收尾）
- 影响面：`iims_server/migrations.py`（迁移 0049）、`iims_server/models.py`
  （`User.email` / `UserEmailToken` / `SystemSmtp`）、`iims_server/dao/users.py`
  （`normalize_email` / `set_email` / `clear_email` / `mark_email_verified` /
  `set_password_in_tx` / `get_by_email` / `EmailTakenError`）、`iims_server/dao/tokens.py`（新建）、
  `iims_server/dao/system_smtp.py`（新建）、`iims_server/system_mailer.py`（新建）、
  `iims_server/secretstore.py` + `iims_server/core/secrets.py`（系统级 AAD）、
  `iims_server/smtp_settings.py`（`validate_email_address` / `email_domain` / `smtp_connection_plan`）、
  `iims_server/email_notify.py`（连接方式抽公共函数）、`iims_server/auth.py`
  （`decoy_password_derivation`）、`iims_server/web/routes_system_smtp.py`（新建）、
  `iims_server/web/routes_email.py`（新建）、`iims_server/web/routes_home.py`（`POST /me/email`）、
  `iims_server/web/rendering.py`（`mask_email`）、`iims_server/web/nav.py` / `app.py`、
  模板五件（`system_smtp.html` / `email_verify.html` / `forgot_password.html` /
  `reset_password.html` / `me.html` 增卡片、`login.html` 加入口、`admin_users.html` 加列）、
  审计动作六枚（`system_smtp_set` / `system_smtp_test` / `email_bind_requested` /
  `email_verified` / `password_reset_requested` / `password_reset_completed`）
- 测试：`tests/test_server_migration_email_tokens.py`（22）、
  `tests/test_server_system_smtp.py`（30）、`tests/test_server_email_binding.py`（24）、
  `tests/test_server_password_reset.py`（19）；守卫同步：`test_server_audit_secrets.py`
  （审计键表 + 全表明文扫描）、`test_server_projects_isolation.py`（页面扫描豁免登记）、
  `test_server_models.py`（repr 不带凭据）、`test_server_db.py`（schema 形状）
- 关联设计：`docs/designs/2026-12-01-mfa-identity-design.md`（§7「不建短信/邮件身份核验
  平台」边界——本设计不是第二套核验基建，邮箱核验只是"对邮箱的控制权"一次确认）、
  `docs/designs/2026-11-05-smtp-config-ui-design.md`（项目级 SMTP 与错误归类）、
  `docs/designs/2026-11-22-llm-provider-settings-design.md`（MANAGE_SETTINGS 页面先例）

## 1. 背景与目标

忘记密码此前唯一出路是「联系管理员人工重置」（用户手册 FAQ 原口径）。管理员重置有三个
痛点：管理员不在场时用户被锁死在工作外；人工核验身份的成本转嫁给了管理员；重置完的
初始密码经第三者之手传递（聊天工具 / 口头），本身就是一个泄露面。

本设计补上**邮件自助重置**这条链路，顺带补齐它依赖的两块基建：

1. **系统级 SMTP 邮件通道**——密码重置发生在"还没登录"的时刻，走不通"先选项目再取
   配置"的路径，且通道不能随项目增删变化，必须是全局单例（迁移 0017 的项目级 `smtp_*`
   列因此不能复用）；
2. **邮箱绑定与核验闭环**——找回密码的资格前置是"账号有一个用户能收到邮件、且系统能
   证明这人是该邮箱的主人"，所以先有 `/me` 的绑定 + 邮件核验，才有匿名重置。

一句话目标：**已绑定并核验邮箱的普通账号，可以在登录页点「忘记密码？」收邮件自助重置；
其余账号照旧走管理员重置，路径不变。**

### 1.1 不做什么（边界）

- **不建短信 / 邮件身份核验平台**（MFA 设计 §7 的边界沿用）：邮箱核验只服务于
  "找回密码资格"这一个目的，不是通用身份核验基建，不向其它流程开放；
- **不做管理员代填 / 代核验邮箱**：绑定与核验只能由本人经邮件链接完成（管理页邮箱列
  只读）；
- **不做邮件队列 / 异步重发**：单次短超时、失败即返回归类结果（见 §8 已知限制）；
- **不动管理员重置路径**：`/admin/users` 的「重置密码」保持原语义（解锁 + 改密 +
  `must_change_password`）；
- **不改项目级 SMTP**：告警 / 轮次通知邮件仍走项目配置，两条通道互不影响。

## 2. 资格模型（谁可以自助重置）

申请侧与消费侧共用同一判定（`routes_email._self_reset_eligible`）：

| 条件 | 为什么 |
| --- | --- |
| **本地账号**（`user` 表行） | 邮件令牌与密码记录都挂在本地账号上 |
| **邮箱已绑定且 `email_verified_at` 非空** | 只有核验过的地址才被证明"账号主人能收到邮件"；未核验地址给重置链接等于把账号递给"填了别人邮箱的人" |
| **账号启用中**（`enabled`） | 停用账号的一切登录凭据路径都关闭 |
| **非高权限**：非 `is_superadmin` 且不持有任一全局职责（`global_roles_dao.current`） | 三类全局职责账号掌握站点级管理能力，重置链接一旦被截获等于站点失守；他们的找回走管理员重置 |

已核验邮箱亦可用于登录（启用状态同样是前置条件）；高权限排除只限制匿名自助重置，不限制邮箱登录。

- 邮箱「唯一」由库层 `idx_user_email`（lower(email) 表达式唯一索引）兜底，
  `get_by_email` 至多命中一行，应用层不再查一遍。
- **消费侧追加一条**：令牌里的 `email_snapshot` 必须仍等于该账号**当前**绑定地址
  （`_reset_target`）——申请之后换绑过 / 管理员清了绑定的链接一律作废。
- 资格任何一条不满足，申请侧渲染**逐字节一致**的统一文案（见 §6），消费侧渲染**同一张**
  统一失败页——响应上不可区分"邮箱不存在 / 未核验 / 已停用 / 已提权"。

### 2.1 未核验邮箱的占用语义（审查 F 拍板，2026-12-20）

邮箱被某账号占用但**未核验**时，其他账号申请绑定该地址的处理采用
**「未核验邮箱不阻止他人申请核验；后来者完成核验时，原占用者的未核验记录被清除」**：

- **为什么不是"先到先得 + 超时释放"**：超时释放需要额外的时间字段与清理任务，
  且"填了别人邮箱但一直不点验证邮件"的人在超时窗口内仍把真主人锁在门外；
  直接以"是否核验"划所有权线更简单，也没有死锁窗口（审查 F 点名的
  「永久占用死锁」）。
- **申请端**（`POST /me/email`）：占用者已核验 → 明确拒绝（"已被其他账号绑定并
  完成核验"）；占用者未核验 → 放行申请（令牌照建、邮件照发）。
- **消费端**（`/email/verify`）：后来者核验成功时清掉原占用者的未核验记录
  （`clear_email`）并作废其未消费令牌（`tokens.revoke_all`）——原占用者手里的
  旧核验链接随之统一失败页。两次检查之间不是同一事务，最终裁决是 `set_email`
  的唯一索引：并发下输家拿 `EmailTakenError`，同样统一失败页。
- **匿名面（忘记密码）不受此影响**：自助重置资格只认"已核验"，未核验占用
  本来就不给重置链接。

### 2.2 首次绑定同样要求近期再鉴别（审查 M6，2026-12-20）

`POST /me/email` 的再鉴别闸门**不区分首绑与换绑**——`user.email` 为空的首次绑定
与已绑定地址的变更一样，都过 `require_recent_reauth`（5 分钟窗口，未满足 →
303 `/reauth?next=/me`）。

- **为什么首绑不能免**：邮箱是自助重置的资格锚点。若首绑免再鉴别，一条被劫持的
  活跃会话（攻击者不知道旧密码、因此改不了密码也动不了既有绑定）可以给账号绑上
  **攻击者的邮箱** → 收核验信完成绑定 → 走 `/forgot-password` 自助重置改掉密码
  ——把"临时会话劫持"升级成**持久账号接管**，且旧邮箱全程收不到任何警报。
- **这是有意的安全代价**：首绑后再鉴别意味着用户要多走一次 `/reauth`
  （密码 + 第二因子）。换来的是"**改绑邮箱永远需要持有人在场**"这条不变量，
  与 `routes_admin` 各写路由、系统 SMTP 配置页的再鉴别口径一致。
- **换绑本就要求**（首轮已实现）：已绑定地址的变更要求再鉴别，旧地址还会收到
  不含新地址的变更通知（`/email/verify` 消费端），两道防线都不变。

## 3. 令牌模型（`user_email_token`，`dao.tokens`）

- **哈希存储**：`token_hash = HMAC-SHA256(服务端主密钥, 令牌明文)` 的 hex，唯一构造点
  `token_digest`（空密钥 fail-closed 抛错）。用 HMAC 而非裸 sha256（`api_token` /
  `host_agent` 先例）：邮件令牌以链接形式经公网投递、未登录也可消费，裸哈希在"库被拖走"
  时仍可离线枚举；HMAC 追加"还必须拿到密钥文件"这道墙（密钥文件本来就依赖——系统 SMTP
  密码同用一把主密钥，不新增部署要求）。**明文只出现在邮件里**，`token_urlsafe(32)`
  生成、签发方算完哈希即弃。
- **15 分钟有效**：`expires_at` 由签发时刻 + TTL 求出（`verify_email` 与 `password_reset`
  同一拍板值）；过期判定 `parse_text` 比较，时间坏掉按过期（fail-closed）。
- **单次消费**：`consumed_at` 非空即死；`consume` / `consume_in_tx` 在 UPDATE 里带
  `consumed_at IS NULL` 守并发双击，且**刻意不区分失败原因**（过期 / 已用 / 不存在同一句
  文案——把"存在但过期"与"根本没有"分开回答就是给攻击者的枚举通道）。
- **新替旧**：同一 `user_id + purpose` 签发新令牌时，`create` 在**同一事务**里把未消费的
  旧令牌全部置 `consumed_at`——旧邮件里的链接即点即失效，"重新申请"天然作废旧链接。
- **打开不消耗**（`password_reset` 特有，任务拍板）：`GET /reset-password` 查库渲染表单
  但**不写**；只有提交新密码才消费。`verify_email` 反之——GET 不查库、POST 才消费
  （核验页只有一颗确认按钮，没有"先回答链接可用性"的诉求，不给任何枚举 oracle）。
- **purpose 闭集**：`CHECK (purpose IN ('verify_email','password_reset'))`，DAO 侧
  `PURPOSES` 元组同款；新增取值必须走**新迁移**改 CHECK（迁移只追加，不回改 0049）。
- **跨入口不可互刷**：`password_reset` 令牌不能从邮箱核验入口消费、反之亦然——两个入口
  都先按 `purpose` 预检（廉价前置，不改变原子性），防止"白消费烧掉别人的重置链接"。
- **改密即失效**（审查 E 拍板，2026-12-20）：任何一次成功改密——`/me` 改密、受限登录态
  强制改密（首登改密）、管理员重置、邮件链接自助重置——都使该用户现存
  `password_reset` 与 `verify_email` **未消费令牌全部失效**。实现于
  `dao.users.set_password_in_tx`（所有改密路径的唯一汇合点，同一事务内调用
  `tokens.revoke_all_in_tx`）：单点保证，新增改密入口不可能忘记吊销；旧链接统一
  失败页，两个 purpose 一起作废（密码已随"可能泄露"存疑）。
- **生命周期清理**：`purge_expired` 只删 `expires_at` 已过 + 宽限 1 天的行（照 retention
  的 MFA 清理先例），不登记 `retention._TABLES`（配置与凭据表不按巡检分级保留）。
  **惰性触发**（审查 H 拍板）：没有周期任务挂点，挂在唯一的高频写路径——`create`
  签发前顺手清一次，行数被"宽限期 × 签发频率"自然封顶，不需要专门的后台任务。

## 4. 事务边界（D4 重置是"全有或全无"）

`POST /reset-password` 的落库是**一个事务**（`db.transaction`，不可嵌套——三个 `_in_tx`
版本在同一外层事务里组合，均为本次拆出）：

```
BEGIN
  tokens.consume_in_tx        # 原子消费（None = 被并发抢消费 → _TokenRaceError）
  users.set_password_in_tx    # 改密 + 清零失败计数/锁定；不动 email / email_verified_at /
                              # credential_version / MFA 因子与恢复码（任务拍板：保留 MFA）
  sessions.revoke_all_in_tx   # 吊销该用户全部登录会话
  api_tokens.revoke_all_in_tx # 吊销该用户全部 API Token（凭据材料已随"密码可能泄露"存疑，
                              # 刻意不照抄 /me 改密只吊销会话的口径）
COMMIT
```

- 中途任何一步失败整体回滚，唯一的"部分成功"形态是"全没发生"（失败方向安全）；
- 并发双击 / 重放：事务内 `consume_in_tx` 返回 `None` → `_TokenRaceError` → 统一失败页；
- 改密通知邮件在**事务外**发（best-effort，正文无链接无密码），失败只进运行日志，
  绝不影响已落库的重置结果。

D3 核验消费（`/email/verify`）刻意**不是**单事务：`set_email` + `mark_email_verified`
各一层事务（`db.transaction` 不可嵌套），中途挂掉留下"已绑定未核验"——失败方向同样安全
（找回密码只认"已核验"，不放大权限），重新申请一次验证即恢复。

## 5. 系统级 SMTP（`/settings/system-smtp`，`system_mailer`）

- **表**：`system_smtp` 单行 `id='system'`（CHECK 钉住"至多这一行"），行不存在 = 未配置；
  DAO `save` 是唯一写入点，永远 upsert 这一行。
- **权限**：只授予 system_admin，走既有全局能力 `MANAGE_SETTINGS`（模型设置页同款守卫，
  依赖解析期 404 不暴露存在性）；配置与测试两个写动作再叠加 5 分钟内再鉴别
  （`require_recent_reauth`）。不新增能力位。
- **密码密文**：secretstore 加密，AAD = **系统级构造** `system:smtp`
  （`core.secrets.system_aad`，新增的第三类 AAD——项目 `record_aad` / 用户 `user_aad` /
  系统 `system_aad` 三类在字节上不可能相撞）。明文解出后只在内存用一次，绝不进日志 /
  审计 / 模板上下文；页面只有「已设置 / 未设置」两态，**永不回显**。密码三分支
  （留空 = 原密文不动 / 填值 = 加密写入 / 勾清除 = 置空）照项目级口径。
- **发信服务**（`system_mailer.send_system_mail`）：与项目级通知三点不同——
  ① **单次短超时（30s）不重试**：用户在前台等，3×300s 的重试会把"忘记密码"卡死 15 分钟；
  ② 配置来源是系统级单行；③ `enabled=False` / 未配置是**正常态**，返回归类结果不发信。
  **绝不抛异常**，调用方直接渲染结果；异常原文只进运行日志（日志记 `type(exc).__name__`
  与归类码，不记 `str(exc)`、不记收件人地址——只记个数与域名）。
  **超时口径**（审查 K 复核，2026-12-20）：`SYSTEM_SMTP_TIMEOUT_SECONDS = 30` 是
  **smtplib 连接级超时**（socket connect / read / write 共用这一个值），不是"整封信
  必须在 30s 内发完"的硬上限；项目级 `email_notify` 同为 30s，差异在**重试策略**——
  系统级单次不重试，项目级 3 次重试、每次间隔 300s（`SMTP_RETRY_INTERVAL_SECONDS`）。
- **表单契约**（审查 B 复核，2026-12-20）：`validate_smtp_form` 是两页共用的单一实现，
  行为差异经关键字参数表达——项目级默认 `auth_optional=False`（用户名必填）；系统级
  `auth_optional=True`（用户名/密码允许为空 = 免认证内网中继，发送端对空用户名**不尝试
  AUTH**，日志不误报认证失败）。`from_addr` 的必填性由调用方决定：项目级可空（发送端
  回退用 SMTP user 当发件人，既有语义）；**系统级必填**（表单保存口就拦，发送端对空
  `from_addr` fail-closed 拒发，报「发件人地址未配置」）——系统通道**绝不**用收件人或
  SMTP user 充当发件人（用申请者自己填的收件人发信等于伪造发件人；回退语义只属于
  项目级）。
- **连接方式与调用顺序**（审查 A 修复，2026-12-20）：`smtp_connection_plan(port, use_tls)`
  （从 `email_notify` 抽出的公共函数，两个发送端共用同一份口径：465+TLS → SMTP_SSL、
  其余 TLS → STARTTLS、否则明文；第三返回值标记"隐式 TLS"，决定校验 context 交给
  构造器还是 `starttls()`）。STARTTLS 模式**必须先 `starttls()` 协商、后
  `login()` 认证、再 `sendmail()` 发信**——在明文连接上先认证等于把凭据暴露给中间人；
  协商失败异常直接穿出，**绝不降级明文继续发**，归类为 TLS 错误
  （`classify_smtp_error` 的 `SMTPNotSupportedError` 分支：服务器不支持 STARTTLS）。
- **服务器证书校验**（审查 N1 修复，2026-12-20）：两条加密路径都显式传
  `ssl.create_default_context()`（系统信任库 + 主机名匹配）——smtplib 的默认 context
  （`ssl._create_stdlib_context()`）`CERT_NONE` 且不校验主机名，等于接受任意证书：
  链路虽加密，中间人可出示自己的证书接管会话，截获 SMTP 凭据与含重置令牌的正文。
  项目级 `email_notify` 历史同款，本轮**一并修复**。**不提供跳过校验的开关**；
  自签名证书的部署用受信 CA 或把证书导入系统信任库（见
  `docs/dev/server-ops.md` §4.3），不由代码放宽校验。

## 6. 防枚举与限流（申请页 `/forgot-password` 的承重墙）

**统一文案**：邮箱格式合法的前提下，命中资格与否、SMTP 是否就绪、base_url 是否合法、
冷却是否命中——响应**逐字节一致**（`_UNIFIED_REQUEST_MESSAGE` 常量）；"这个邮箱有没有
可用账号"唯一的可靠信号是**邮件到没到**，响应本身不提供第二个信号。格式非法只附加一行
无账号信息的提示（`_FORMAT_NOTE`），不出现"账号不存在 / 未核验"字样。

**陪跑哈希**：所有"不发信"路径经 `no_send()` 收口——先
`auth.decoy_password_derivation()` 跑一次与真实密码校验**同代价**的 PBKDF2（结果丢弃，
`authenticate_password` "用户不存在"分支同款手法）再渲染。资格判定本身是纯读库（毫秒级），
不陪跑的话"响应快 = 邮箱不存在"就是计时侧信道；陪跑之后四条不发信路径耗时相近。

**限流**（任务拍板 N=5 / 15 分钟，两个维度各自计数；**账本落库**——迁移 0050
`rate_limit_hit` 表，Issue #6 A1，2026-12-22：一次记账一行、窗口内满格 = 数窗口内的
行数，语义与首版进程内 deque 账本逐字一致，**重启不再清零**）：

- 维度：来源 IP 与目标邮箱（规范化后）**各记各的**；只给**被放行**的请求计数（被拒的
  不追加，窗口滑走配额自然恢复）；
- **先于资格判定**、对格式合法与否都计数——只给"会发信的请求"计数的话，"被限流"本身
  就成了资格 oracle；
- 限流响应 **429**「请求太频繁」（任务拍板允许与统一文案不同：限流对资格命中与否都计数，
  它本身不泄露资格）；
- **重置提交失败也记账**（审查 D 拍板，2026-12-20）：`/reset-password` POST 的每个失败
  路径——令牌无效、资格复核不过、表单校验失败（两次不一致 / 与当前密码相同 / 策略不符）、
  并发抢消费——都往 `("reset_ip", ip)` 与 `("reset_token", 令牌哈希)` 两维记账，满格后
  一律统一失败页（429），不再区分令牌是否有效。没有这一层，"仅提交才消费"的 GET 宽容
  就成了对同一令牌无成本暴力尝试的通道。成功路径不记账；CSRF 失败不记账（表单重试
  路径，不是凭据尝试）；
- **账本行数有界**（审查 H 拍板的落库版口径；审查修复 P2-① 补强）：行只活在窗口内——
  每次闸前检查分批惰性删除窗口外的旧行（`dao.rate_limit.prune_older_than`，每批
  1000 行独立事务、循环删净，无后台任务），行数 ≤ 窗口 × 被放行请求数（被拒不记账、
  放行又被 IP 维度封顶）。**窗口内键数上限恢复**：`routes_email._MAX_RATE_KEYS = 4096`
  与进程内版同语义——记账后 `dao.rate_limit.trim_to_max_keys` 按「键首次出现顺序」
  （`MIN(id)`，等价 dict 插入序）淘汰最旧的整个键，被淘汰键重新从 0 计数；未超限
  只读不写。**审查修复 P3-3（性能）**：`prune_older_than` 每批前只读 EXISTS 预检，
  没有旧行不进写事务；`record_hits` 返回新增键数，仅新增键才调 `trim_to_max_keys`，
  且键数未超限时只读预检不进写事务；
- **墙钟跳变风险（审查修复 P2-②，仅说明、不改行为）**：`hit_at` 用 `time.time()`
  纪元秒（monotonic 不跨重启）。时钟向后校正 Δ 会把已有计数/窗口延长约 Δ（最坏
  回拨多久就多锁多久、对应键多久不释放），向前校正 Δ 会让旧行提前出窗、累计次数
  一次性清零；缓解思路（NTP slew、避免生产大幅改时钟、若需强一致可存 max-seen-now
  拒绝倒退或记告警）记在 `dao.rate_limit` 模块说明；
- **`key` 明文 PII 边界（审查修复 P2-③）**：匿名申请在资格判定与格式校验前记账，故
  匿名请求可写入任意邮箱输入（含不存在/格式不合法地址）到 `rate_limit_hit.key`。当前可接受：写入被 IP
  维度封顶（同 IP 15 分钟 ≤5 次、每请求 ≤2 行）、行只活 15 分钟窗口且闸前即清、
  无页面/API 读取该表、`user.email` 本就明文存已注册邮箱、靠数据目录权限保护；
  若收紧可改 HMAC 摘要/加密列（见 `dao.rate_limit` 模块说明）；
- **DB 故障 fail-closed（审查修复 P2-④）**：限流闸门的 SQLite `OperationalError`
  等异常原样上抛 → 500，不降级放行、不回退进程内计数、不把未知计数当 0；故障时
  不发信、不消费令牌、不写改密通知；
- 与**重发冷却**（`dao.tokens.RESEND_COOLDOWN_SECONDS = 300`，同 user+purpose 维度）
  的分工：冷却防骚扰（同一命中邮箱 5 分钟内不再发信，响应仍是统一文案——在这里提示
  "太频繁"等于告诉枚举者"该邮箱命中资格"），限流防滥用（批量枚举与邮件轰炸）。

**CSRF**：匿名页复用 `routes_auth` 的登录前双提交模式（token 绑在签名 cookie 上），
实现只 import 不复制；CSRF 失败 400 回表单（令牌在隐藏域里不损失）。

**响应头**：这些页面的 URL 与表单里带着令牌明文——每条响应显式
`Cache-Control: no-store` + `Referrer-Policy: no-referrer`（`_no_store`，模块内每条
响应都过它；仓库没有统一安全头中间件，`app.py` 只给静态资源加了 no-cache）。

## 7. 审计口径（六枚新动作 + 两条红线）

| 动作 | detail 键 | 何时写 |
| --- | --- | --- |
| `system_smtp_set` | state / host / port / use_tls / enabled / password_state | 保存成功 |
| `system_smtp_test` | state / error_code / recipients_count | **失败也写**（系统通道是密码重置承重链路，"测过、没通"必须留痕——与项目级 test_smtp"失败不写"刻意不同） |
| `email_bind_requested` | purpose(bind/rebind) / domain / sent | 每次申请（无论发信成败） |
| `email_verified` | domain / rebind | 核验成功 |
| `password_reset_requested` | user_id / domain / sent | 资格命中且令牌已建（申请者是匿名访客，`ip` 列是唯一归属） |
| `password_reset_completed` | user_id | 重置成功 |
| `password_reset_failed` | reason（固定枚举：token_invalid / target_unavailable / token_race） | 令牌消费层面的提交失败（审查 I，2026-12-20：与 `login_failed` 同粒度——匿名凭据尝试被拒必须留痕）。**表单校验类失败不写**：提交者已持有效令牌，是填写问题而非安全事件，滥用面由限流兜住 |
| `email_verify_failed` | reason（固定枚举：token_invalid / account_unavailable / email_conflict） | 核验消费失败，口径同上 |
| `password_reset_refused` | reason（固定枚举：no_eligible_target）/ domain | 忘记密码申请**资格未命中**（第二轮复核 L4 收口，2026-12-20）：与 `login_failed` 的"用户不存在也留痕"同一粒度。reason 刻意不区分未命中原因（不存在/停用/未核验/高权限）——审计页不该比统一响应更能区分它们；无资格目标可归属，`user_id`/`object_id` 留空，`ip` 列是唯一归属；完整邮箱绝不进审计（只记域名）。**命中不写**（`password_reset_requested` 已覆盖）、格式非法不写（表单校验类）、限流 429 不写（被闸门拦下的不是凭据评估）；写入有界（同 IP 15 分钟至多 5 次能走到这里），刷不成审计洪水 |

两条红线（`test_server_audit_secrets` 全表全列扫描盯着）：**完整邮箱绝不进审计**（PII，
域名是拍板允许的排障最低限度）；**令牌明文/哈希与新旧密码绝不进审计**（凭据材料——测试
把真实签发的令牌明文并进 Secrets 探针清单验证）。全部动作 `project_id` 为空
（`GLOBAL_ACTIONS` 登记）。

## 8. 部署要求与已知限制

### 8.1 部署要求

1. **迁移 0049 + 0050**：升级时由 `db.migrate` 自动执行（0049 两列两表；0050 限流
   账本表 `rate_limit_hit`，Issue #6 A1），均单事务；schema 版本守卫与既有约定一致。
2. **`IIMS_BASE_URL` 必配**：邮件里的链接 = `valid_base_url()`（借
   `run_notice.absolute_link` 的完整校验语义：scheme 白名单、禁 userinfo、主机名白名单）
   + context_path（缺前缀**补一次且只补一次**，`endswith` 判定防 `/iims/iims` 双前缀）+
   站内路径。缺失或非法时**拒绝发信**（`absolute_site_link` 返回空串）——发一条点不开的
   相对链接比不发更糟；令牌已入库、冷却已生效，运维修好后重新发起即可。
3. **邮件通道未配置时功能静默关闭**：`/me` 卡片显示「邮件通道未配置，请联系系统管理员」
   且不创建令牌；忘记密码申请页一切照旧（统一文案），只是永远不会有邮件发出；运维在
   运行日志能看到通道未配置告警（只记收件域名）。项目级告警 / 巡检通知邮件不受影响。

### 8.2 已知限制（如实写明，非缺陷隐瞒）

- **限流账本已持久化**（Issue #6 A1，2026-12-22）：首版 `_rate_hits` 是进程内账本、
  重启清零（重启即"重置计数"的口子）；迁移 0050 起记账落 `rate_limit_hit` 表，
  窗口内计数跨重启保留，重启不再清零。窗口与阈值语义不变（同窗口同阈值、滑动窗口、
  只给被放行的请求记账）；单 worker 部署下 SQLite 即全局账本，不设内存缓存层。
  账本行数由"窗口内分批惰性清理"封顶，窗口内键数另有 `_MAX_RATE_KEYS = 4096`
  上限（原进程内同语义）；墙钟跳变（向后校正会延长窗口约 Δ）与 `key` 明文邮箱
  PII 边界见 §6（审查修复 P2-②/P2-③），当前明确接受；DB 故障 fail-closed 500
  （P2-④）。
- **无邮件队列**：发信同步进行、单次短超时不重试。SMTP 抖动时该次申请收不到邮件
  （页面统一文案），等冷却过后重新申请即可；不做异步队列 / 重发补投。
- **通知邮件 best-effort**：换绑通知（发给旧邮箱）与改密成功通知都是"发了更好、失败不影响
  结果"；失败只进运行日志。
- **改密通知邮件不复用项目级场景开关**：`password_changed` 走系统级通道（`send_system_mail`），
  匿名重置流程没有项目概念，因此不受项目「消息推送」场景开关（`notify_scenes`）影响——
  行为有意维持，不是遗漏（state.md 已登记为已知取舍）。
- **`/reset-password` GET 查库**：与 D3 "GET 不查库"刻意不同（表单必须先回答
  "链接可不可用"），枚举面靠令牌 256 位熵 + 统一失败文案压平；这是已评审的取舍，不是疏忽。

## 9. 回滚方式

沿用 `db.migrate` 既有约定，**不提供反向迁移**：

1. **版本保护**：库 schema 版本（50）高于程序支持版本时 `SchemaTooNewError` 拒绝启动
   （降级保护）——旧版程序跑在新库上会立刻显式失败，而不是带着半懂的 schema 静默出错；
2. **备份恢复**：回退到旧版前，先恢复升级前的备份（`iims.db` 与密钥文件**成对**，缺一
   不可——邮箱与令牌哈希在库里、SMTP 密码密文与令牌哈希的 HMAC 密钥都依赖密钥文件）；
3. 迁移本身单事务（`_wrap` BEGIN/COMMIT + `db.migrate` 显式回滚半成品），升级中途失败
   整段回滚，不会留下"列加了表没建"的中间态；
4. 功能级止血（不动库）：管理员可在邮件通道页**取消勾选「启用系统邮件通道」**保存——
   两类系统邮件立刻静默关闭（页面提示联系管理员），其余功能不受影响。

## 10. 测试与验收口径

- 四个专项套件 95 例（见头部影响面）全部离线：SMTP 一律 monkeypatch
  （`system_mailer.smtplib` / 路由层 `send_system_mail`），绝不连真实邮件服务器；
  限流账本随用例临时库隔离（迁移 0050 前需 `_reset_rate_state()` 复位，落库后不再
  需要，故原 autouse 清账夹具已删且无需恢复）；重启保留用**新解释器子进程** +
  同一数据目录验证（直接查 `rate_limit_hit` 有落行、进程内无 `_rate_hits` 残留；
  申请页与重置提交失败两条线各一例，审查修复 P1-2）；窗口外旧行分批清理、
  键数上限、DB 故障注入 fail-closed 500 均有专项用例（P2-①/P2-④）；
- 审计红线：`_run_every_write` 真走"配置→测试→绑定→核验→换绑→核验→申请重置→打开→
  提交"全链路，把签发的**令牌明文**与新旧密码（拼 SECRET_1）并进探针，全表全列扫描
  断言审计与响应体都不含；
- 页面扫描守卫：四个新 GET 页面全部登记进 `test_server_projects_isolation` 的
  页面清单与豁免表（匿名面显式登记理由，豁免集合有钉死断言）；
- 模型边界：`UserEmailToken.token_hash` / `SystemSmtp.password_enc` 不进 repr
  （与 `User.password` 同一条硬边界）。
