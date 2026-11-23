# SMTP 邮件配置管理界面设计（规格）

- 状态：设计稿 v3（后端、前端、测试三方评审已并入，可进入开发）
- 版本：v1.1.3
- 日期：2026-11-05
- 负责人：产品经理
- 关联需求：SMTP 邮件配置增加管理界面

## 0. 结论与推荐

1. **入口放在项目详情页**，在「飞书回调（webhook）」卡片之后新增「邮件通知（SMTP）」卡片，复用 webhook 的交互模式（状态行 + 只写不读的密码 + 测试按钮）。
2. **本期（P0）零数据库迁移**：直接复用 v17 已有的 7 个 `smtp_*` 列，完成查看状态、编辑保存、发送测试邮件、清空配置、审计与权限控制。
3. **P1「启用/停用邮件通知」开关本版本不纳入（2026-11-05 已确认）**：本版本只做 P0；停用方式为「清空配置」。P1 迁移 20 与 `smtp_enabled` 列作为后续独立需求，设计保留在 §7.2 供下次直接实施。
4. **不改邮件发送口径**：轮次异常通知与阈值告警仍走 `notify.py` / `alert_engine.py`，只报忧、失败重试 3 次（间隔 5 分钟）、测试邮件不重试、发送失败不影响巡检。
5. **密码永远只写不读**：页面、日志、审计、错误信息中都不出现明文或密文，只暴露「已设置 / 未设置 / 已清空」三态。

---

## 1. 背景与现状

### 1.1 已有能力（代码事实）

| 事实 | 位置 |
| --- | --- |
| 项目表已有 7 个 SMTP 列：`smtp_host` / `smtp_port` / `smtp_user` / `smtp_password_enc` / `smtp_from` / `smtp_use_tls` / `smtp_recipients` | `iims_server/migrations.py:417-426`（迁移 17） |
| 模型字段与默认值（端口 465、TLS 默认开、收件人为逗号分隔字符串） | `iims_server/models.py:277-284` |
| DAO 已具备写/读：`set_smtp_config()` / `smtp_config()`；密码用 `secretstore` 加密，AAD 绑项目 slug，`record_id="smtp_password"` | `iims_server/dao/projects.py:631-731`、`iims_server/secretstore.py:52-56` |
| 配置装载与校验：缺 host / user / recipients 时返回中文原因并跳过发送；密码密文解不开时返回「请重新保存一次」 | `iims_server/email_notify.py:74-132` |
| 发送实现：端口 465 走 `SMTP_SSL`，其他端口且启用 TLS 走 `STARTTLS`，未启用 TLS 走明文；告警邮件重试 3 次、测试邮件不重试；连接超时 30 秒 | `iims_server/email_notify.py:222-283` |
| CLI 已有 `smtp-set` / `smtp-test`，密码只从 `IIMS_SMTP_PASSWORD` 或 `getpass` 读取，绝不进 argv | `iims_server/cli.py:104-128`、`476-636` |
| 轮次级通知（巡检 fail）走飞书 + 邮件 | `iims_server/notify.py:121-148` |
| 阈值告警邮件（warning / critical）由告警引擎发送 | `iims_server/alert_engine.py:170-196` |
| 页面侧只有飞书 webhook 的成熟交互范式：三态状态行、密码不回显、测试按钮、`EDIT_PROJECT` 权限、审计 | `iims_server/web/routes_projects.py:534-637`、`iims_server/web/templates/project_detail.html:104-138` |
| 审计动作中文标签集中在 `ACTION_LABELS`，测试用 AST 守卫检查「标签与调用点双向一致」 | `iims_server/dao/audit.py:55-162`、`tests/test_server_audit_labels.py` |
| 新路由注册顺序 = 匹配优先级；`routes_projects` 在 `routes_bundle` 之后注册 | `iims_server/web/app.py:205-242` |

### 1.2 问题

- SMTP 配置只能登录服务器用 CLI 改，或在环境变量里传密码；**运维无法在页面上看到"现在到底配没配、配得对不对"**。
- 告警邮件只在巡检异常时发送，**配错（端口、TLS、授权码、收件人）平时完全看不出来**，往往在真出事那天才发现没发出去。
- 收件人是逗号分隔的裸字符串，CLI 与未来的页面各自解析必然漂移（当前装载端只按英文逗号切分，用户填中文逗号会得到一整串无效地址）。
- 改配置后无法当场验证；没有页面上可追溯的审计记录。

### 1.3 已有约束（不可违反）

- `AGENTS.md §2.2`：测试与冒烟绝不连真实 SMTP / 真实网络，必须用假实现。
- `AGENTS.md §2.6` / webhook 同款约定：密码只写不读，明文与密文都不进页面、日志、审计。
- `AGENTS.md §4.2`：阈值唯一来源是 `core/host_thresholds.py` 与告警规则表；本需求不新增任何阈值。
- 行级过滤只在 DAO 层，`scope` 必须是项目作用域查询的第一个位置参数。
- 所有写路由必须 `check_csrf`；越权项目返回 404，不泄露存在性。

---

## 2. 目标与非目标

### 2.1 目标

- **G1** 项目管理员/超管可在页面上查看 SMTP 配置状态，并完整编辑 host、port、user、password、from、TLS、recipients。
- **G2** 密码只写不读：页面只显示「已设置 / 未设置 / 已清空」，留空保存 = 保留原密码，勾选清空才删除。
- **G3** 可当场发送测试邮件验证配置；测试失败显示中文可操作原因，不返回 500，不影响巡检。
- **G4** 所有写操作遵循现有 RBAC、CSRF、行级作用域与审计约定；审计不含密码、密文、收件人地址明细。
- **G5** 页面保存的配置能被现有 `load_smtp_config()` 直接消费，轮次通知与阈值告警无需改口径。

### 2.2 非目标

- **N1** 不做全局 SMTP 默认配置与项目级覆盖（现数据模型是项目级；若需要，另立设计）。
- **N2** 不新增通知渠道（企业微信、短信、Webhook 通用化）。
- **N3** 不提供邮件模板编辑、收件人分组、按告警级别路由收件人。
- **N4** 不做发送队列、失败补偿、送达率统计（现有「失败重试 3 次」保持不变）。
- **N5** 不支持 OAuth2 / Exchange 专用认证；仍是无密码或用户名+密码的 SMTP AUTH。
- **N6** 不把 SMTP 配置纳入配置包导出/导入（当前 `bundle_export` 不含 SMTP；作为后续独立需求）。
- **N7** 不提供「跳过 TLS 证书校验」选项（安全边界；自签证书场景先以部署文档说明）。

---

## 3. 用户与权限

| 动作 | 能力 | 角色 | 失败语义 |
| --- | --- | --- | --- |
| 查看 SMTP 卡片的配置与状态 | `VIEW_REPORTS` | 全部项目成员（viewer / operator / project_admin / superadmin） | 项目不可见 → 404 |
| 保存配置 / 清空配置 | `EDIT_PROJECT` | 项目管理员、超管 | 无能力 → 404；CSRF 失败 → 400 |
| 发送测试邮件 | `EDIT_PROJECT` | 项目管理员、超管 | 同上 |

- operator / viewer **能看到状态与当前配置值（密码除外）**，但页面不渲染任何表单、测试按钮与清空入口。
- 「页面隐藏」只是体验层；权限由路由依赖每请求重校验，直接 POST 仍返回 404/400。
- 不新增能力枚举，复用 `EDIT_PROJECT` / `VIEW_REPORTS`。

---

## 4. 信息架构与入口

### 4.1 推荐方案 A：项目详情页卡片（本期采用）

- 位置：`/projects/{project_id}` 页面，紧跟在「飞书回调（webhook）」卡片之后。
- 理由：
  1. 两个通知渠道（飞书、邮件）在同一个项目页成对出现，运维配置心智一致；
  2. 复用现有 webhook 的页面结构、权限依赖、审计与测试范式，回归面最小；
  3. 不新增路由分组，不移动既有 webhook 表单，避免破坏既有测试。
- 入口：项目详情页直接可见，无需额外导航；项目页顶部面包屑不新增链接。

### 4.2 备选方案 B：独立「通知设置」页（后续演进）

- `/projects/{project_id}/notifications`，页面内分「飞书」「邮件」两节，项目页只留状态摘要 + 入口。
- 适用条件：再增加第三种通知渠道，或 SMTP 表单继续变长时。
- 本期不做：会牵动 webhook 卡片迁移与既有测试，收益不足。

---

## 5. 页面设计

### 5.1 状态区（只读，所有角色可见）

页面顶部一行「状态」，取值与判定优先级如下（**按状态码分支渲染，不按文案字符串判断**）：

| 优先级 | 状态码 | 判定条件 | 页面文案 | 颜色 |
| --- | --- | --- | --- | --- |
| 1 | `unconfigured` | `smtp_host` 为空 | 未配置（不会发送邮件） | 红 |
| 2 | `key_unreadable` | 有密码密文，但主密钥文件不可读 | 密钥不可读（请检查 `IIMS_SECRET_KEY_PATH` 与密钥文件） | 红 |
| 3 | `decrypt_failed` | 有密码密文，但解密失败 | 密文无法解密（请重新保存一次密码） | 红 |
| 4 | `disabled` | P1 开关关闭（`smtp_enabled=0`） | 已停用（配置保留，不发送邮件） | 灰 |
| 5 | `incomplete` | host 有值，但 user 为空或 recipients 为空 | 配置不完整（缺用户名 / 收件人，邮件通知已暂停） | 黄 |
| 6 | `ready` | 以上都不满足 | 已启用 | 绿 |

补充状态行（只在 `ready` / `incomplete` 显示）：

- 密码：`已设置` / `未设置（仅当服务器允许匿名或免认证时可用）`；
- 发件人：显示实际生效值（`smtp_from` 为空时等于 `smtp_user`）；
- 加密方式：`SSL（465）` / `STARTTLS（非 465）` / `明文（不推荐）`；
- 收件人数：`N 个`（不展开地址）。

**文案硬要求**：

> 巡检异常与阈值告警会自动发送邮件；发送失败不影响巡检本身。
> 告警邮件失败会重试 3 次（间隔 5 分钟），测试邮件不重试。
> 密码保存后不再回显；密文以项目标识做 AAD 绑定入库。

### 5.2 编辑表单（仅 `can_edit`）

| 字段 | 必填 | 默认/回显 | 校验 | 错误文案（示例） |
| --- | --- | --- | --- | --- |
| SMTP 服务器 | 是 | `smtp_host` | 去掉首尾空白；长度 1–255；不得含空白、`/`、`@`、控制字符；不得带协议前缀 | 「只填服务器主机名或 IP，不要带 smtp:// 或路径」 |
| 端口 | 是 | `smtp_port`（默认 465） | 整数 1–65535 | 「端口必须是 1–65535 的整数」 |
| 用户名 | 是 | `smtp_user` | 去空白；长度 1–255；不得含 CR/LF、控制字符；不强制邮箱格式 | 「用户名不能为空，且不能包含换行」 |
| 密码 | 否 | **永不回显**；占位提示「留空 = 不修改」 | 长度 ≤ 256；**不 strip**（空白可以是合法密码字符）；不落页面上下文 | 「密码过长（最多 256 字符）」 |
| 清空密码 | 否 | 未勾选 | 勾选后忽略密码输入框 | — |
| 发件人 | 否 | `smtp_from` | 留空 = 同用户名；填写则须为邮箱，长度 ≤ 254，不得含 CR/LF | 「发件人必须是邮箱地址」 |
| 加密 | 否 | `smtp_use_tls`（默认勾选） | 布尔 | — |
| 收件人 | 否（空 = 暂停） | `smtp_recipients` | 支持 `,` `，` `;` `；` 与换行分隔；逐个校验邮箱；去重保序；最多 50 个；每个 ≤ 254；不得含 CR/LF | 「第 N 个收件人不是合法邮箱：…」/「收件人最多 50 个」 |
| 启用邮件通知（P1，本版本**不渲染**） | 否 | `smtp_enabled`（默认勾选） | 布尔 | — |

说明：

- **收件人留空允许保存**，语义是「暂停邮件通知但保留其他配置」；状态显示 `incomplete`。P1 上线后，暂停改用开关，收件人在启用时恢复为必填。
- **端口与 TLS 的组合语义**（与后端实现一致，页面必须写清楚）：
  - 端口 465 + 勾选 TLS → `SMTP_SSL`；
  - 非 465 + 勾选 TLS → 明文连接后 `STARTTLS`；
  - 未勾选 TLS → 明文 SMTP（页面显示红色提示「不推荐，凭据可能被窃听」）。
- **发件人留空 = 使用用户名**；保存后数据库写入 `smtp_from = 输入值 or user`，页面回显实际值。
- 表单采用 `POST` + `csrf_token`；保存成功后 303 回项目页（PRG，避免刷新重复提交）。

### 5.3 只读态（viewer / operator）

- 显示状态行、host、port、user、from、TLS、收件人数、密码状态；
- 只读值用 `.table.info-list` 的键值对样式呈现（与项目元数据表同款），**不渲染成禁用输入框**——禁用输入框会让人误以为"改一下就能保存"；
- **不显示**密码输入框、保存/测试/清空按钮；
- 底部一行：「你在该项目里的角色没有编辑权限。」
- **模板 + 路由双保险**：模板用 `can_edit` 包裹表单；路由对两个 POST 仍每请求校验 `EDIT_PROJECT`，直接 POST 返回 404。页面隐藏只是体验层，不是安全边界。

### 5.4 测试邮件

- 入口：`ready` 或 `incomplete` 且 host/user 有值时显示「发送测试邮件」区；`unconfigured` / 密钥不可读 / 解密失败时不显示。
- 可选输入「测试收件人（留空使用已保存的收件人）」：
  - 留空 → 使用 `smtp_recipients`；
  - 填写 → 覆盖本次测试收件人，仍使用**已保存**的服务器/账号/密码。
- **关键文案**（用 `.alert.warn` 黄色警示块，不要用普通 `muted` 小字）：「测试邮件使用已保存的配置；修改后请先保存再测试。」用户常常改完表单直接点测试，以为测的是未保存的值；
- 点击后按钮**必须**用最小 JS 置 `disabled = true` 并改文案为「发送中…」：SMTP 超时 30 秒，双击会真的发出两封邮件。成功/失败重渲染后按钮自然恢复；
- 服务端 30 秒超时、**不重试**。
- 结果：
  - 成功 → 200 原地重渲染 + 绿色提示「测试邮件已发送到 N 个收件人，请查收」；
  - 失败 → 200 原地重渲染 + 红色中文原因（连接失败 / 认证失败 / TLS 失败 / 发件人拒绝 / 收件人拒绝），**不返回 500**；
  - 未配置 / 密文不可读 → 200 + 现有 `load_smtp_config` 的中文原因。
- 审计：**仅成功**记一条 `test_smtp`（与 webhook 测试一致）；失败不记审计，避免把服务器原始错误写进日志表。

### 5.5 清空配置

- 表单底部 danger 区：「清空邮件通知配置」复选框 + 保存按钮（按钮用 `.btn.danger`，视觉上必须与普通「保存」区分）；
- 勾选后忽略上方输入，保存时把 7 个字段全部置空（端口回默认 465、TLS 回默认开），密码密文一并清空；
- 二次确认：`onsubmit="return confirm('确定清空本项目的邮件通知配置？清空后不再发送邮件。')"`（**静态文案，绝不插值项目名**）；
  - 文案口径（2026-11-05 PM 定稿）：用户面文案统一用「邮件通知配置」，与按钮「清空邮件通知配置」、卡片标题「邮件通知（SMTP）」一致；`confirm` 实参里**不出现拉丁字母**，避免与 `test_project_name_is_never_interpolated_into_inline_js` 的字符重叠启发式误判（该守卫现已升级为静态白名单 `ALLOWED_CONFIRM_LITERALS`，新增 confirm 必须登记）。
- 提交后按钮禁用并改文案为「清空中…」，防止重复提交（与测试按钮同款最小 JS，不引入框架）；
- 审计：`set_smtp_config`，`detail={"state": "cleared"}`；
- 结果：状态变为 `unconfigured`。

### 5.6 线框图（文本）

```
┌─ 邮件通知（SMTP） ─────────────────────────────────────────────┐
│ 状态：● 已启用                                                 │
│ 密码：已设置 ｜ 发件人：alerts@example.com ｜ 加密：SSL（465） │
│ 收件人：3 个                                                   │
│                                                                │
│ 巡检异常与阈值告警会自动发送邮件；发送失败不影响巡检本身。     │
│ 告警邮件失败会重试 3 次（间隔 5 分钟），测试邮件不重试。       │
│                                                                │
│ SMTP 服务器*   [smtp.example.com                  ]            │
│ 端口*          [465        ]  465=SSL / 587=STARTTLS           │
│ 用户名*        [alerts@example.com                ]            │
│ 密码           [••••••••••                        ] 留空=不修改│
│                [ ] 清空密码                                    │
│ 发件人         [alerts@example.com                ] 留空=同用户名│
│ 加密           [x] 使用 TLS/SSL                                │
│ 收件人         [a@x.com, b@y.com                  ]            │
│                逗号分隔，最多 50 个；留空 = 暂停邮件通知        │
│ [保存]                                                         │
│                                                                │
│ 测试收件人（留空用已保存的收件人）[__________] [发送测试邮件]  │
│ 测试邮件使用已保存的配置；修改后请先保存再测试。               │
│                                                                │
│ ── 危险操作 ──                                                 │
│ [ ] 清空邮件通知配置（勾选后忽略上方输入）      [保存并清空]    │
└────────────────────────────────────────────────────────────────┘
```

### 5.7 文案清单（面向用户，全部中文、可操作）

- 未配置：「未配置（不会发送邮件）」
- 配置不完整：「配置不完整（缺用户名 / 收件人，邮件通知已暂停）」
- 密钥不可读：「密钥不可读（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）」
- 解密失败：「密文无法解密（请重新保存一次密码）」
- 保存成功：「邮件通知配置已保存，下一轮巡检 / 下一条告警生效」
- 清空成功：「邮件通知配置已清空，不再发送邮件」
- 测试成功：「测试邮件已发送到 N 个收件人，请查收」
- 测试失败：「测试邮件发送失败：<中文归类原因>」
- 明文 TLS 提示：「未启用 TLS：凭据与邮件内容可能被窃听，仅建议在内网可信环境使用」

### 5.8 布局与标记约定（前端实现）

- 全部改动落在 `iims_server/web/templates/project_detail.html` 一个新卡片里；**P0 不新增前端路由、不新增模板文件**（与「零迁移」一致）。
- 复用既有 class：`.card` / `.card-header` / `.form` / `.grid-form` / `.field` / `.check` / `.btn` / `.btn.danger` / `.alert` / `.alert.warn` / `.table.info-list`；**不新增样式表**。
- 表单用 `.grid-form` 两列 `auto-fit`：
  - 「SMTP 服务器」独占一行；
  - 「端口」与「加密」同一行（端口短、勾选短，放一起减少纵向滚动）；
  - 「用户名」「密码」「发件人」「收件人」各占整行；
  - 收件人用 `<textarea rows="3">`，不要单行 `<input>`（50 个地址单行无法审阅）。
- 密码输入框必须带 `autocomplete="new-password"`（与 webhook 一致），避免浏览器用后台密码自动填充；`value` 永远为空。
- 清空确认与防抖 JS 写在模板末尾的小段内联脚本里，**只绑本卡片内的表单**，不污染项目页其它按钮。

---

## 6. 交互流程与状态机

### 6.1 保存

```
提交表单
  ├─ CSRF 失败 → 400
  ├─ 项目不可见 / 无 EDIT_PROJECT → 404
  ├─ 勾选「清空配置」 → 写空值 + 清密码 → 审计(state=cleared) → 303 ?smtp=cleared
  ├─ 字段校验失败 → 200 原地重渲染 + 中文错误 + 保留已填值（不写库、不审计）
  ├─ 密码留空且原密文存在 → preserve_password=True（不重新加密、不清空）
  ├─ 密码留空且原密文不存在 → 不设置密码（允许匿名场景）
  ├─ 勾选「清空密码」 → 密码密文置空
  ├─ 填写新密码 → 加密后写入
  ├─ 主密钥不可读且需要加密 → 200 中文错误 + 不写库 + 不审计
  └─ 成功 → 写库 → 审计(state=saved) → 303 ?smtp=saved
```

### 6.2 测试

```
POST /smtp/test
  ├─ 读取已保存配置（忽略 P1 停用开关；有测试收件人覆盖时不要求已保存收件人）
  ├─ 配置不可用 → 200 + 中文原因
  ├─ 收件人覆盖非法 → 200 + 中文错误
  ├─ 发送成功 → 审计(test_smtp, state=ok) → 200 + 绿色提示
  └─ 发送失败 → 200 + 中文归类原因（不审计、不 500、不回显密码）
```

### 6.3 状态刷新

- 保存/清空后 303 回 `/projects/{id}?smtp=saved|cleared`；项目详情 GET 读取该参数渲染绿色提示。
- 测试结果直接 200 重渲染（与 webhook 测试一致），不引入查询参数传递错误文本（避免 URL 过长与信息泄露）。

---

## 7. 数据模型与迁移

### 7.1 P0：零迁移

复用迁移 17 的列，不新增表、不新增索引。收件人仍存为**规范化的英文逗号分隔字符串**：

- 输入 `a@x.com，b@y.com; c@z.com` → 存储 `a@x.com, b@y.com, c@z.com`；
- 去重、保序、去首尾空白；
- 存储格式由服务端统一规范化，页面回显时按 `, ` 展示。

### 7.2 P1（本版本不实施，设计保留）：启用/停用开关

> 2026-11-05 已确认：本版本只做 P0，不做该开关。停用方式为「清空配置」。以下内容留给后续独立需求直接实施。

迁移 20 `smtp_enabled`：

```sql
ALTER TABLE project ADD COLUMN smtp_enabled INTEGER NOT NULL DEFAULT 1;
```

- 默认 1：既有已配置项目行为不变；
- `load_smtp_config()` 在 `respect_enabled=True`（默认）时，若 `smtp_enabled=0` 返回 `(None, "项目已停用邮件通知")`；
- 测试邮件调用 `respect_enabled=False`，停用状态下仍可验证配置；
- `set_smtp_config()` 增加 `enabled: bool | None = None`：`None` = 保留现有值（CLI 不传时不会意外把停用改回启用），新项目默认 True；
- `smtp_config()` 返回值增加 `enabled`；
- **`respect_enabled=False` 只是跳过「停用则返回 None」这一判断，仍必须读取 `enabled` 列**，不能因为忽略开关就不查该字段（否则 P1 渲染状态会永远显示启用）；
- 审计 detail 增加 `enabled`。

### 7.3 不落库的内容

- 测试邮件发送记录不落库（复用日志即可）；
- 不存密码明文、不存密码哈希、不存测试收件人历史。

---

## 8. 接口契约

### 8.1 查看

`GET /projects/{project_id}`（既有页面）

- 权限：`VIEW_REPORTS`；
- 新增模板上下文（**绝不包含 `password_enc` 与明文**）：

```python
{
  "smtp_state": "unconfigured|key_unreadable|decrypt_failed|disabled|incomplete|ready",
  "smtp_state_reason": str,   # 面向用户的中文原因；ready 时为空串
  "smtp_values": {
      "host": str, "port": int, "user": str, "from_addr": str,
      "use_tls": bool, "recipients": str, "enabled": bool,
  },
  "smtp_password_set": bool,
  "smtp_recipients_count": int,
  "smtp_effective_from": str,
  "can_edit": bool,   # 既有
}
```

- **P0 无 `smtp_enabled` 列**：`smtp_values.enabled` 恒为 `True`，模板不渲染开关；`disabled` 状态分支保留但不可达（P1 再启用）；
- 状态计算在路由层辅助函数 `_smtp_context(project)` 内完成：
  - 主机密钥按**调用时** `secretstore.load_master_key()` 读取（与 `_webhook_state` 同一条约定，不用 `app.state.master_key`）；
  - 用 `secretstore.decrypt_or_reason()` 得到 `(ok, reason)`；
  - 按 §5.1 的优先级映射状态码，并把中文原因同时放进 `smtp_state_reason`；
  - 模板按 `smtp_state` 分支，**不按文案字符串判断**（避免"密码恰好等于状态文案"类歧义）；
  - **P0 模板必须一次写齐六个 `{% if/elif %}` 分支**（`disabled` 在 P0 不可达也保留），避免 P1 上线时再改结构；
  - 不采用 webhook 那种「布尔 + 原因字符串」的嵌套判断（`smtp_state_reason` 只用于展示，不参与分支）。

### 8.2 保存 / 清空

`POST /projects/{project_id}/smtp`（`EDIT_PROJECT`）

表单字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `csrf_token` | str | 必填 |
| `host` | str | 必填（清空分支除外） |
| `port` | str/int | 必填，1–65535 |
| `user` | str | 必填 |
| `password` | str | 可空；**不 strip** |
| `clear_password` | `"1"` / 空 | 勾选则清空密码 |
| `from_addr` | str | 可空，空 = user |
| `use_tls` | `"1"` / 空 | 勾选 = 启用 |
| `recipients` | str | 可空（空 = 暂停） |
| `enabled` | `"1"` / 空 | P1；本版本无该列，**忽略此字段**（`smtp_enabled` 后置） |
| `clear_smtp` | `"1"` / 空 | 勾选则清空全部配置，忽略其他字段 |

行为：

- 成功：写库 + 审计 + `303` 到 `/projects/{project_id}?smtp=saved`（清空为 `?smtp=cleared`）；
- 校验失败：`200` 原地重渲染 + 中文错误 + 保留表单值，**不写库、不审计**；
- 密钥不可读（需要加密新密码时）：`200` + `SecretKeyUnavailableError` 中文文案，**不写库、不审计**；
- CSRF 失败：`400`；项目不可见/无权限：`404`。

### 8.3 测试邮件

`POST /projects/{project_id}/smtp/test`（`EDIT_PROJECT`）

表单字段：`csrf_token`、`test_recipients`（可空，逗号分隔，≤ 50 个）。

行为：

- 调用 `email_notify.send_smtp_test_email(slug, conn=conn, test_recipients=...)`；
- 使用**已保存**配置；测试收件人覆盖仅影响本次发送；
- 成功：`200` 原地重渲染 + 绿色提示 + 审计 `test_smtp`；
- 失败：`200` 原地重渲染 + 中文原因；不审计、不 500、不回显密码；
- 配置未就绪：`200` + 现有中文原因。

### 8.4 服务层调整（后端实现契约）

1. `email_notify.load_smtp_config()` 增加关键字参数：

```python
def load_smtp_config(
    slug: str, *, conn: sqlite3.Connection,
    require_recipients: bool = True,
) -> tuple[SmtpConfig | None, str]:
```

- **本版本只加 `require_recipients`**：`require_recipients=False` 用于测试邮件覆盖收件人时跳过「收件人为空」检查；
- `respect_enabled` 属 P1（本版本不实施）：P1 落地时再加该参数，默认 `True` 保持现有通知链路行为不变；
- 默认值保持现有通知链路行为不变。

2. `email_notify.send_smtp_test_email()` 内部按「有测试收件人则 `require_recipients=False`」装载配置（P1 落地后再加 `respect_enabled=False`）。

3. 新增纯函数模块 `iims_server/smtp_settings.py`（无 DB、无网络，便于单测与 CLI/Web 共用）：

```python
normalize_recipients(raw: str) -> list[str]
validate_smtp_form(values: dict) -> dict[str, str]   # 字段名 -> 中文错误；空 dict = 通过
classify_smtp_error(exc: Exception) -> str            # 连接/认证/TLS/发件人/收件人 中文归类
```

- `load_smtp_config()` 改用 `normalize_recipients()` 解析收件人，消除「只认英文逗号」的漂移；
- CLI 的 `--recipients` 可同样复用（可选，不改变 CLI 参数）。
- `classify_smtp_error()` 映射口径（兜底**保留异常类型名**，便于运维排查新问题）：

  | 异常 | 页面文案 |
  | --- | --- |
  | `smtplib.SMTPAuthenticationError` | 认证失败（请检查用户名 / 密码或授权码） |
  | `ssl.SSLError` / `ssl.SSLCertVerificationError` | TLS 证书校验失败（自签证书请换用受信证书） |
  | `ConnectionRefusedError` / `socket.gaierror` / 超时 | 连接失败（请检查服务器地址、端口与网络） |
  | `smtplib.SMTPRecipientsRefused` | 收件人拒绝（服务器不接受该收件人） |
  | `smtplib.SMTPSenderRefused` | 发件人拒绝（服务器不接受该发件人） |
  | 其它 | `发送失败：<异常类型名>` |

- **路由层不得直接把 `EmailNotifyOutcome.reason` 渲染到页面**：`send_smtp_test_email()` 当前把原始异常拼进 reason（`email_notify.py:217`），必须经 `classify_smtp_error()` 转换后再展示，避免 Python 异常细节泄露到前端。

4. DAO：

- P0：复用 `set_smtp_config()` / `smtp_config()`；不新增 DAO；
- P1：`set_smtp_config(..., enabled: bool | None = None)`、`smtp_config()` 返回 `enabled`；
- 清空配置：复用 `set_smtp_config()` 写空值（host/port/user/password/from/recipients），不新增 DAO。

### 8.5 审计契约

在 `iims_server/dao/audit.py` 的 `ACTION_LABELS` 新增：

```python
"set_smtp_config": "设置邮件通知",
"test_smtp": "测试邮件通知",
```

`detail` 键集合（同步更新 `tests/test_server_audit_secrets.py::DETAIL_KEYS`）：

| 动作 | detail |
| --- | --- |
| `set_smtp_config` | `{"state": "saved" / "cleared", "host": str, "port": int, "use_tls": bool, "recipients_count": int, "password_state": "set" / "kept" / "cleared" / "unset"}` |
| `test_smtp` | `{"state": "ok", "recipients_count": int, "override": bool}` |

> P1 落地时 `set_smtp_config` 再增加 `enabled` 键；本版本无该列，**不要**写入 `DETAIL_KEYS`，否则守卫会红。

硬边界：

- **绝不**记录 `password`、`password_enc`、收件人地址明细；
- `host` 允许记录（基础设施信息，非凭据）；
- 失败分支不写审计（与 `test_webhook` 一致）；
- `DETAIL_KEYS` 是**精确键集合匹配**（多一个或少一个都红）：实现时 `audit_dao.record(detail={...})` 的键必须与上表逐字一致；
- `ACTION_LABELS`、`DETAIL_KEYS` 与路由代码**必须在同一步落地**，否则 AST 守卫直接红；
- 两条审计都带 `project_id` ⇒ 必须同时写 `user_id` 与 `ip`（现有审计口径 2）。

### 8.6 状态码口径

| 场景 | 状态码 |
| --- | --- |
| 保存/清空成功 | 303（PRG） |
| 表单校验失败 | 200（原地重渲染） |
| 密钥不可读导致加密失败 | 200（原地重渲染） |
| 测试成功/失败 | 200（原地重渲染） |
| CSRF 失败 | 400 |
| 项目不可见 / 无权限 | 404 |

### 8.7 路由注册位置

- 两个 POST 路由都挂在 `routes_projects.router` 上（与 webhook 路由同文件同 router），**不新增路由模块**；
- 路径 `/projects/{project_id}/smtp` 与 `/projects/{project_id}/smtp/test` 都是 POST 且路径不同，注册先后不敏感；
- 路由层先用 `deps.get_scope` 校验项目可见性，再调用 `send_smtp_test_email()`（其内部 `load_smtp_config()` 使用 `internal_scope()` 只做 DAO 读取，不对外暴露）。

---

## 9. 邮件发送链路与生效时点

| 链路 | 触发 | 当前行为 | 本需求影响 |
| --- | --- | --- | --- |
| 轮次级通知 | 巡检终态为 fail | `notify.py` 飞书 + 邮件；连续 3 次失败升级 | 无；只换配置来源（同一份 DB 列） |
| 阈值告警 | 主机/数据库指标超阈值且未被抑制 | `alert_engine.py` 每告警一封 A6 模板邮件 | 无；阈值仍来自告警规则表 |
| 测试邮件 | 页面按钮 / CLI | 不重试，30 秒超时 | 页面新增入口；使用已保存配置 |

- **生效时点**：保存后**下一轮巡检 / 下一条未被抑制的告警**生效；历史告警记录、已发送邮件不回填。
- **失败隔离**：邮件发送失败只记录原因，**绝不影响巡检结论与报告落库**（既有口径）。
- **P1 停用（本版本不实施）**：停用后两条通知链路都跳过邮件，但飞书不受影响；页面测试仍可用。本版本的停用方式是清空配置。
- **发件人**：`smtp_from` 为空时使用 `smtp_user`；页面显示实际生效值。
- **收件人规范化**：页面保存时统一为英文逗号分隔；装载端与页面共用同一解析函数。

---

## 10. 安全与审计

| 风险 | 措施 |
| --- | --- |
| 密码回显 / 进日志 / 进审计 | 模板上下文只传 `smtp_password_set` 布尔；DAO 返回的 `password_enc` 不进模板；审计只记 `password_state`；错误信息不拼接密码 |
| 密文被换项目解密 | 沿用 `secretstore` 的 AAD = 项目 slug + `record_id="smtp_password"`；slug 不可变 |
| CSRF | 所有 POST 调用 `deps.check_csrf`，失败 400 |
| 越权 | `_REQUIRE_EDIT` / `VIEW_REPORTS` 每请求校验；越权 404 |
| SMTP 头注入（CRLF） | host / user / from / recipients 逐个拒绝 `\r`、`\n` 与控制字符；密码不 strip 但限制长度 |
| XSS | 所有值走 Jinja autoescape；清空确认文案为静态字符串，**绝不插值项目名**（沿用 webhook 的 XSS 教训） |
| TLS 证书 | Python 默认证书校验；自签证书会失败并在页面显示「TLS 证书校验失败」；本期不提供跳过校验开关 |
| SSRF / 内网探测 | host 由项目管理员控制，属可信运维角色；本期不加白名单，记录为已接受风险 |
| 测试邮件刷屏 | 仅 `EDIT_PROJECT` 可触发；本期不加频率限制，后续可加 60 秒冷却（非目标） |
| 审计泄露 PII | 收件人只记数量，不记地址；`user` 不记；`host` 允许记 |

---

## 11. 测试方案

### 11.1 纯函数单测（新增 `tests/test_server_smtp_settings.py`）

- `normalize_recipients`：英文逗号 / 中文逗号 / 分号 / 换行 / 多空白 / 重复地址 / 空串；
- `normalize_recipients` **去重保序**：`a@x.com, a@x.com, b@y.com` → `a@x.com, b@y.com`（顺序不变）；
- `validate_smtp_form`：host 带 `smtp://`、port 0/65536/**非数字 `"abc"`**、user 含换行、from 非法、收件人非法 / 超过 50、CRLF 注入；
- `validate_smtp_form` **边界值**：host 长度 0 / 1 / 255 / 256（256 拒绝）；密码长度 0 / 1 / 256 / 257（257 拒绝）；
- `validate_smtp_form` **密码不 strip**：`"  password  "` 视为合法且长度按原串计算（空白是合法密码字符）；
- `validate_smtp_form` **发件人留空语义**：空值通过校验，落库由 DAO 填成 `user`（该断言放在路由/DAO 层更有意义，此处只验证"空值不报错"）；
- `classify_smtp_error`：连接拒绝、认证失败、TLS 失败、发件人拒绝、收件人拒绝 → 中文归类。

### 11.2 路由测试（新增 `tests/test_server_web_smtp.py`）

复用 `tests/test_server_web_projects.py` 的 `server_client` / `world` / `_login_as` / `_csrf` 范式；SMTP 全部用假实现（monkeypatch `email_notify.smtplib.SMTP` / `SMTP_SSL` 或 `email_notify._send_via_smtp`），**绝不连真实网络**。

1. viewer 看到状态与只读值，看不到表单/测试/清空按钮；
2. project_admin 看到完整表单；
3. 保存完整配置：DB 七个字段正确、密码密文 ≠ 明文、密码可被 `smtp_config` 解出（用测试密钥）、审计一条 `set_smtp_config`；
4. 密码留空保存：原密文不变（逐字节相等）；`preserve_password` 语义正确；
5. 勾选清空密码：密文变空串；其他字段保留；
6. 勾选清空配置：七字段全空、端口 465、TLS 1、密码空、状态 `unconfigured`、审计 `state=cleared`；
7. 非法输入（host 带协议 / port 越界 / from 非法 / 收件人非法 / 超过 50 / CRLF）：200 + 中文错误 + DB 不变 + 无审计；
8. 中文逗号 / 分号 / 换行收件人：保存后规范化为英文逗号串；
9. 主密钥缺失时保存新密码：200 + 中文错误 + DB 不变 + 无审计；
10. 主密钥缺失时页面状态为 `key_unreadable`，不 500；
11. 测试邮件成功：假 SMTP 收到正确的 host/port/user/from/recipients/TLS 分支，页面 200 绿色提示，审计 `test_smtp`；
12. 测试邮件失败：200 + 中文原因，无审计，响应体不含密码；
13. 测试收件人覆盖：使用覆盖地址，且不要求已保存收件人；
14. 未配置时测试：200 + 中文原因；
15. viewer 直接 POST 保存/测试/清空：404；跨项目：404；缺 CSRF：400；
16. 页面与审计中搜索明文密码：均不存在。
17. 保存成功 303 到 `?smtp=saved`、清空成功 303 到 `?smtp=cleared`；GET 详情页分别渲染绿色提示；
18. 跨项目越权单独成例：alice 已登录、对 beta 项目的保存/测试/清空 POST → 404（与 webhook 同款守卫）；
19. 审计守卫联动：`tests/test_server_audit_secrets.py::DETAIL_KEYS` 含 `set_smtp_config` / `test_smtp` 两条且键集合与 §8.5 完全一致；`ACTION_LABELS` 含两条中文标签；
20. `decrypt_failed` 状态：写入无法解开的密文 → 页面显示「密文无法解密」且不 500（与 `key_unreadable` 分开覆盖）；
21. 收件人边界：恰好 50 个通过、51 个拒绝；单个地址 254 字符通过、255 字符拒绝；
22. 超时参数：假 SMTP 断言构造时传入 `timeout=30`；
23. （P1 后置，不在本版本）`respect_enabled=False` 时停用状态仍可发送测试邮件；默认 `respect_enabled=True` 时轮次通知与阈值告警都跳过邮件；
24. 清空后端口显式断言回 `465`、TLS 回 `1`（不止断言字段为空）；
25. 密码保留分支断言「与保存前密文逐字节相等」，不是「不为空」。

### 11.3 回归

- `tests/test_server_cli_smtp.py`：CLI 行为不变；
- `tests/test_server_alert_fixes.py`：轮次通知与阈值告警邮件行为不变；
- `tests/test_server_notify.py`：飞书通知不受影响（webhook 与 SMTP 是两条独立链路）；
- `tests/test_server_alert_rules_page.py` / `test_server_alert_rules_two_levels.py`：告警规则页不受影响；
- `tests/test_server_scheduler.py`：定时调度不受影响（P1 的 `smtp_enabled` 不改变调度行为）；
- `tests/test_server_executor.py`：巡检执行器不受影响；
- `tests/test_server_bundle_export.py` / `test_server_bundle_roundtrip.py`：配置包导出/导入仍不含 SMTP（§2.2 N6）；
- `tests/test_server_dao_projects.py`：DAO 的 `set_smtp_config` / `smtp_config` 现有测试不被破坏；
- `tests/test_server_web_projects.py`：webhook 与项目页不被破坏；
- `tests/test_server_audit_labels.py` / `test_server_audit_secrets.py`：新动作标签与 detail 键通过；
- 全量离线：`.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py`。

### 11.4 手工验收（部署后，可选）

- 用一个真实测试邮箱配置一次，点「发送测试邮件」确认收到；
- 故意填错端口 / 密码，确认页面返回中文原因且巡检不受影响；
- 连续触发一次巡检异常，确认告警邮件按既有重试口径发送。

---

## 12. 验收标准

### P0（本期必须）

- **AC1** 项目详情页出现「邮件通知（SMTP）」卡片；未登录访问详情页跳登录；项目不可见 404。
- **AC2** P0 可复现并验收 `unconfigured` / `key_unreadable` / `decrypt_failed` / `incomplete` / `ready` 五种状态；`disabled` 分支代码与模板结构在 P0 一次写齐但不可达，P1 上线后补验收。模板按状态码分支，不按文案字符串判断。
- **AC3** project_admin 保存完整配置后：DB 七个字段正确、密码为密文、页面状态变为「已启用」、审计新增一条 `set_smtp_config`。
- **AC4** 密码留空保存不清空原密码；勾选「清空密码」才清空；勾选「清空配置」清空全部字段并将状态置为「未配置」。
- **AC5** 非法 host / port / from / 收件人 / CRLF 输入均被拒绝：200 + 中文错误、DB 不变、无审计。
- **AC6** 中文逗号、分号、换行分隔的收件人被规范化为英文逗号串并去重。
- **AC7** 测试邮件成功显示绿色提示并记审计；失败显示中文原因、不返回 500、不记审计、不泄露密码。
- **AC8** 页面、审计、日志中均不出现 SMTP 密码明文或密文；页面只显示密码三态。
- **AC9** viewer / operator 可查看状态与配置（密码除外），但看不到表单/测试/清空按钮；直接 POST 返回 404；缺 CSRF 返回 400。
- **AC10** 页面保存的配置可被 `load_smtp_config()` 直接装载，轮次通知与阈值告警邮件行为不变。
- **AC11** 全量离线测试通过；不连真实 SMTP、不发真实网络请求。
- **AC12** 保存成功 303 到 `?smtp=saved`、清空成功 303 到 `?smtp=cleared`，项目页渲染对应绿色提示。
- **AC13** 跨项目越权：非成员对目标项目 POST 保存/测试/清空均返回 404（不泄露项目是否存在）。
- **AC14** 审计 detail 键集合守卫通过：`tests/test_server_audit_secrets.py::DETAIL_KEYS` 含 `set_smtp_config` / `test_smtp`，且实际写入的键集合与 §8.5 完全一致（多一个或少一个都红）。
- **AC15** 审计动作标签守卫通过：`ACTION_LABELS` 含 `set_smtp_config: "设置邮件通知"`、`test_smtp: "测试邮件通知"`。
- **AC16** 测试邮件 30 秒超时不阻塞事件循环：路由用同步 `def`（走线程池）；并发发两封测试邮件时第二封不被第一封阻塞。
- **AC17** 清空配置后端口显式回到 `465`、TLS 显式回到 `1`（不是仅字段为空）。
- **AC18** 密码三态（已设置 / 未设置 / 已清空）与审计 `password_state` 四态（set / kept / cleared / unset）分别渲染/记录正确，两个口径不混用。
- **AC19** 收件人边界：恰好 50 个通过、51 个拒绝；单个地址 254 字符通过、255 字符拒绝。
- **AC20** CRLF 注入在 host / user / from / recipients 四个字段分别被拒绝。
- **AC21** 测试邮件失败时，响应体、日志、审计三处均不含密码明文或密文。

### P1（本版本不实施，不进入本次验收）

- **AC22（P1 后续）** 迁移 20 可重复执行（幂等）；既有项目升级后 `smtp_enabled=1`，新项目默认 `smtp_enabled=1`，行为不变。
- **AC23（P1 后续）** 关闭「启用邮件通知」后：轮次通知与阈值告警都跳过邮件（飞书不受影响），页面状态显示「已停用」，测试邮件仍可发送（`respect_enabled=False`）；重新开启后恢复。

---

## 13. 风险与应对

| 风险 | 影响 | 应对 |
| --- | --- | --- |
| 测试邮件 30 秒超时阻塞页面 | 管理员体验差 | 同步 `def` 路由走线程池，不阻塞事件循环；按钮显示「发送中…」；确认不重试；文档说明 |
| 自签 TLS 证书导致发送失败 | 内网 SMTP 常见 | 页面错误归类为「TLS 证书校验失败」并给出部署建议；本期不提供跳过校验（安全边界） |
| 密码保留逻辑写错 | 用户被锁在错误凭据上 | `preserve_password` 专项单测（逐字节比较密文）；留空/勾选清空/新密码三分支覆盖 |
| 收件人解析与装载端漂移 | 页面保存后邮件发不出 | 抽出 `normalize_recipients()` 单一实现，装载端与页面共用 |
| 审计泄露凭据 | 安全事故 | `DETAIL_KEYS` 契约 + 全表扫描测试；只记 `password_state` |
| 测试邮件直接展示原始异常 | 泄露 Python 实现细节 | 路由层统一过 `classify_smtp_error()`；兜底只保留异常类型名 |
| 审计标签 / detail 键未同步 | AST 守卫直接红、CI 阻塞 | 与路由代码同一步落地；§8.5 键集合逐字对齐 |
| 配置包导出不含 SMTP | 迁移项目时漏配 | 明确列为非目标，后续独立需求；文档提示 |
| P1 开关被 CLI 意外改写 | 停用配置被重新启用 | `set_smtp_config(enabled=None)` 语义 = 保留；CLI 不传即保留 |
| 项目级 vs 全局配置预期不一致 | 用户以为改一次全项目生效 | 页面文案标注「项目级」；待确认问题第 1 条 |

---

## 14. 交付分工与实施顺序

> 工作量仅为相对估算，具体排期由开发负责人确认；不承诺交付日期。

| 角色 | 范围 |
| --- | --- |
| 后端工程师 | `smtp_settings.py` 纯函数；`load_smtp_config` 增加 `require_recipients`；`send_smtp_test_email` 调整；`routes_projects.py` 两个 POST 路由 + 状态上下文；审计标签与 detail；单测（P1 迁移 20 与 `enabled` 字段不在本版本） |
| 前端工程师 | `project_detail.html` 的 SMTP 卡片（状态区 / 表单 / 只读态 / 测试区 / 清空区）；文案与样式复用 `card` / `form` / `btn`；页面测试 |
| 测试工程师 | 独立验收 AC1–AC23；假 SMTP 路由测试；CLI / 告警邮件 / 飞书 / 调度 / 执行器 / 配置包回归；全量离线测试 |
| 产品经理 | 本设计稿、验收口径、文案确认、上线说明 |

实施顺序：

1. `smtp_settings.py` 纯函数（含异常映射兜底）+ `load_smtp_config` 参数扩展（后端，可先合入，带单测）；
2. 页面状态上下文 + 保存/清空路由 + **`ACTION_LABELS` / `DETAIL_KEYS` 同步落地**（后端一步完成，避免守卫红）；前端并行做卡片结构；
3. 测试邮件路由：路由层经 `classify_smtp_error()` 转换后再展示；
4. P1 迁移与开关：**本版本已确认不实施**，作为后续独立需求；
5. 测试验收与文档更新。

文档同步：

- 本文件：`docs/superpowers/specs/2026-11-05-smtp-config-ui-design.md`；
- 更新 `docs/dev/server-ops.md` 的 SMTP 章节，补充「Web 页面配置入口」；
- 更新 `docs/designs/v1.1-api-spec.md` 的通知口径（如需）。

---

## 15. 待确认问题

1. **配置层级（已确认 2026-11-05，zhangxc）**：采用**项目级 SMTP**（当前数据模型）；「全局默认 + 项目覆盖」不纳入本需求，若后续需要另立设计。
2. **暂停方式（已确认 2026-11-05，zhangxc）**：P1「启用/停用」开关**不纳入本版本**；本版本用「清空配置」停用（会丢失配置），P1 作为后续独立需求。
3. **自签证书（已确认 2026-11-05，zhangxc）**：本期**不支持**跳过证书校验；遇到自签证书按「TLS 证书校验失败」提示，部署侧换用受信证书。
4. **配置包（已确认 2026-11-05，zhangxc）**：SMTP **不纳入**配置包导出/导入，作为后续独立需求。
5. **收件人规则**：最多 50 个、不支持显示名（`Name <addr>`）、不支持按级别分流，是否满足当前运维场景？
6. **测试收件人**：是否允许页面输入临时测试收件人（本期设计为允许，留空用已保存收件人）？

---

## 16. 参考

- `iims_server/migrations.py`（迁移 17 / 19）
- `iims_server/models.py`（Project 的 SMTP 字段）
- `iims_server/dao/projects.py`（`set_smtp_config` / `smtp_config`）
- `iims_server/email_notify.py`（装载、发送、测试邮件、模板）
- `iims_server/notify.py`、`iims_server/alert_engine.py`（通知链路）
- `iims_server/cli.py`（`smtp-set` / `smtp-test`）
- `iims_server/web/routes_projects.py`、`iims_server/web/templates/project_detail.html`（webhook 交互范式）
- `iims_server/secretstore.py`（密文三态与 AAD）
- `iims_server/dao/audit.py`、`tests/test_server_audit_labels.py`、`tests/test_server_audit_secrets.py`
- `docs/superpowers/specs/2026-11-05-alert-rule-settings-design.md`（同类项目级配置页的设计范式）

---

## 17. 评审记录

| 角色 | 结论 | 已并入本稿的修改 |
| --- | --- | --- |
| 前端工程师 | 方案 A 可接受，无阻塞性问题 | §5.3 只读态改用 `.table.info-list` + 路由双保险；§5.4 测试提示改 `.alert.warn`、按钮强制「发送中…」；§5.5 清空按钮 `.btn.danger` + 「清空中…」防抖；§5.8 新增布局与标记约定；§8.1 增加 `smtp_state_reason` 并明确六态分支一次写齐 |
| 测试工程师 | 覆盖主要场景，建议补边界与守卫联动 | §11.1 补边界值/不 strip/去重保序；§11.2 补 9 条（303 参数、跨项目、守卫联动、decrypt_failed、收件人与地址边界、timeout=30、P1 开关、清空默认值、密文逐字节相等）；§11.3 补飞书/告警规则/调度/执行器/配置包/DAO 回归；§12 拆出 AC12–AC23 |
| 后端工程师 | 可行，四个重点均无阻塞性遗漏 | §8.4 补 `classify_smtp_error` 异常映射表与「路由不得透传原始 reason」；§8.5 补精确键集合、标签与 detail 同步落地、审计口径；§8.7 补路由归属与作用域说明；§7.2 补 `respect_enabled=False` 仍须读取 `enabled` |

**决策记录**

- 2026-11-05：zhangxc 确认**配置层级 = 项目级 SMTP**（§15 第 1 条关闭）。
- 2026-11-05：zhangxc 确认 **P1 启用/停用开关不纳入本版本**（§15 第 2 条关闭），本版本停用方式为清空配置。
- 2026-11-05：zhangxc 确认**自签证书不支持跳过校验**（§15 第 3 条关闭）。
- 2026-11-05：zhangxc 确认 **SMTP 不纳入配置包导出/导入**（§15 第 4 条关闭）。
- 2026-11-05：PM 定稿清空确认文案为「确定清空本项目的邮件通知配置？清空后不再发送邮件。」（§5.5），并把 `tests/test_server_web_projects.py` 的内联 JS 守卫从「字符不重叠」升级为 `ALLOWED_CONFIRM_LITERALS` 静态白名单——新增任何 `confirm()` 都必须登记，否则守卫红。
- 结论：本版本范围锁定为 **P0（零迁移）**；AC1–AC21 为本次验收范围，AC22–AC23 属后续 P1。
