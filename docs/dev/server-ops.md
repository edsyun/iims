# 服务端运维要点（v1.0）

> 本文是 [`AGENTS.md`](../../AGENTS.md) 的子文档。S1 只覆盖"目录布局 + 密钥 + 备份"等
> **必须提前说清**的事；`install.sh` / systemd / nginx 的完整落地在 S6 补齐。
>
> **范围如实说明**：S1/S2 覆盖身份与权限（登录 / 用户管理 / 项目授权 / 审计 / 项目级隔离）
> 以及 Web 上的**项目 / 检查项配置与配置包导入**，**Web 上还不能跑巡检**——巡检执行与报告是 S3。
> 别把本文当成"装完就能巡检"。分层与模块清单见 [architecture.md](architecture.md)、硬性边界见 AGENTS.md §2，测试与冒烟分工见 [testing.md](testing.md) §7。

## 1. 目录布局

| 路径 | 内容 | 环境变量 |
| --- | --- | --- |
| `/var/lib/iims/` | `iims.db`（WAL 模式下还有 `iims.db-wal` / `iims.db-shm`）与 `reports/` | `IIMS_DATA_DIR` |
| `/var/lib/iims/backups/<时间戳>/<slug>.json` | **配置包导入（覆盖/合并）前的行快照**：每项目一份，`bundle_import._backup_projects()` 写；快照里**只有密文列**，没有明文口令 / webhook | `IIMS_DATA_DIR` |
| `/var/lib/iims/imports/` | **配置包上传件的临时目录**（`routes_bundle.uploads_dir()`）：`<token>.iims.json`（上传原件）、`<token>.preview.json`（预览展示件）、`<token>.lock`（apply 互斥锁，`0600` 空文件）。新上传开始时会清掉 **1 小时**（`UPLOAD_TTL_SECONDS`）前的残留；apply 成功后本次三件即删 | `IIMS_DATA_DIR` |
| `/etc/iims/secret.key` | 敏感字段加密密钥（`0600`） | `IIMS_SECRET_KEY_PATH` |

- 两个变量都由 `iims_server/paths.py` 在**调用时**读取（AGENTS.md §2 第 5 条），
  所以测试与冒烟可以整体重定向到临时目录。
- **密钥刻意不在数据目录里**：这样"拷走数据目录"或"恢复一份数据备份"都拿不到密钥——
  数据与密钥是两条独立边界，丢一边不至于泄漏密文里的数据库密码与飞书 webhook。
- 目录与文件的权限由部署层保证（systemd `UMask=0077`，S6）；应用侧只保证
  `secret.key` 由 `os.open(..., 0o600)` 创建。
- **密文已落库**：检查项口令在 `db_instance.password_enc`、项目飞书 webhook 在
  `project.feishu_webhook_enc`（均为 `v1.<base64url>` 信封，AAD 里的项目身份是 **slug**）。
  所以备份必须连 `secret.key` 一起（见 §2）。**轮换密钥的工具 `rekey` / `reset-secrets`
  仍在 S6**——现在没有"换一把密钥并把旧密文重加密"的命令，别手改库里的密文列。

## 2. 密钥与备份（备份必须成对）

**绝不能直接 `cp iims.db`**：WAL 模式下已提交的数据可能还在 `-wal` 里，`cp` 主库文件会丢数据
（实测：写完未 checkpoint 时 `cp` 出来的副本打开报 `no such table`）。正确做法是 SQLite 的
一致性快照 `VACUUM INTO`：

```bash
# S6 会有：iims-server backup --to /backup/iims/<日期>   ← 该子命令目前**不存在**（S1 未实现）
# S1 先手动三步（先建目录；VACUUM INTO 要求目标文件不存在）：
mkdir -p /backup/iims/2026-09-14
sqlite3 /var/lib/iims/iims.db "VACUUM INTO '/backup/iims/2026-09-14/iims.db'"
cp -a /var/lib/iims/reports  /backup/iims/2026-09-14/
cp -a /etc/iims/secret.key   /backup/iims/2026-09-14/
```

- **缺密钥 = 库里已加密的敏感字段全部不可解**（AES-256-GCM，没有后门；S2 起落库的
  数据库密码与飞书 webhook 都靠它）。所以备份必须**成对**：数据 + 密钥。
- `iims-server doctor` 会打印**密钥指纹**（形如
  `[✓] 密钥可读：/etc/iims/secret.key（指纹 <16 位十六进制>）`），用它核对
  "备份里那把密钥是不是这一把"——指纹不同就别覆盖恢复。
- 恢复是逆过程：停服 → 把 `VACUUM INTO` 出的 `iims.db` 放回 `IIMS_DATA_DIR`、`secret.key`
  放回 `IIMS_SECRET_KEY_PATH` → `iims-server migrate` → `iims-server doctor`。

## 3. 口令规则

管理员初始密码只从环境变量 `IIMS_ADMIN_PASSWORD` 或**终端交互**读取，
**不接受命令行参数**——`ps` 里本机所有用户都看得到 argv。
这条与配置包口令（AGENTS.md §2 第 6 条）是同一条理由。

```bash
IIMS_ADMIN_PASSWORD='…' iims-server init        # 非交互（脚本 / 流水线）
iims-server init                                # 终端里会 getpass 提示两次
iims-server init-admin --password '…'           # ✗ 会被 argparse 拒绝（退出码 2）
```

## 3.1 时钟同步（第二因子的硬前提）

TOTP 是按**时间步**校验的：窗口固定为前后各一步（±30 秒，`totp.VALID_WINDOW = 1`），
**没有放宽入口**——放宽窗口等于放宽重放防线。

因此**服务器与用户手机必须时钟同步**，且服务端时钟漂移超过约 30 秒就会出现
"用户手机上的码永远不对"的批量故障，而日志里只会看到一串 `mfa_verify_failed`，
看起来像"用户操作错误"。

```bash
timedatectl status                # 确认 System clock synchronized: yes
timedatectl timesync-status       # 看 offset，超过 ±5s 就该处理
```

容器部署时特别注意：**容器继承宿主时钟**，不要在容器里跑独立 NTP 守护进程。
宿主（或虚拟化平台）负责同步即可。宿主机时区不影响校验（TOTP 用 UTC 时间步），
但影响审计日志里的时间可读性，仍应设为 `Asia/Shanghai`。

排查顺序：先 `timedatectl` 看宿主 → 再看用户手机是否开了自动时间 → 最后才怀疑种子。
**不要**为了"先让用户登进来"去调 `VALID_WINDOW`：那是把故障从"登不进"变成"重放窗口变大"。

## 4. 日常命令

```bash
iims-server init            # 初始化数据目录 / 库 / 密钥，并在库里还没有用户时建首个超管
iims-server init-admin      # 只建首个超管；**仅当库里还没有用户时可用**（已有用户 → 退出码 1）
iims-server migrate         # 升级 schema；库版本比程序新时按降级保护**拒绝**（退出码 1）
iims-server doctor          # 自检：Python(>=3.11) / 依赖 / 目录 / 库 schema / 密钥 / 时区
iims-server serve           # 起 uvicorn（单 worker；--host / --port / --log-level）
iims-server mfa-issue-permit --username alice --purpose initial_bind --reason "工单 OPS-1234"
```

### 4.0 第二因子绑定许可（组合鉴别 M1）

M1 **没有自助绑定入口**：第二因子的种子必须由一个"与目标用户不同的人"签发许可后，
目标用户才能在登录页扫码绑定。这是 PRD §4.3 第 1 条"独立交付渠道"的最小落点。

```bash
# 页面通道（推荐）：管理员登录 → 用户管理 → 目标用户行「签发绑定许可」
# 离线通道（页面不可用 / 唯一管理员丢失验证器时）：
iims-server mfa-issue-permit --username alice --purpose rebind --reason "工单 OPS-1234"
```

- **许可明文只出现在那一处**：页面显示一次即丢弃，CLI 只打 stdout。库里只有 sha256 摘要，
  丢了就重新签一张——没有任何"再显示一次"的入口。
- `--purpose`：`initial_bind` 只对**从未绑定**的账号有效；`active` / `reset` 状态必须用 `rebind`。
  用错会被拒（否则一张首绑许可能静默替换掉一个正在用的验证器）。
- 有效期 30 分钟（`mfa_permit_ttl_minutes`）。签发新许可会作废同一用途的旧许可。
- CLI 通道用 `issued_by="offline-cli"`，**刻意绕过**"执行人 ≠ 目标"的校验——能登到宿主机
  就是 root 信任域，再假装校验只是自欺。因此**谁有 shell 谁就能给任何人签许可**，
  这个命令的使用应进变更审计（`--reason` 建议写工单号）。

- 退出码：`0` 成功 / `1` 环境或自检未通过 / `2` 用法错误（S6 的 `install.sh` 会拿它当门禁）。
- `init-admin` 绕过所有权限检查，所以"**仅当用户表为空**"是它的安全属性：
  一旦库里已有任何用户就必须拒绝，免得被用来偷偷种一个超管。
- **起服**：`iims-server serve`（`--host` / `--port` / `--log-level`；`--workers` 只接受 `1`，
  >1 由 argparse 直接拒绝，见 §6）。`--log-level` 同时管 **uvicorn 与应用命名空间**两级日志
  （六个值：critical/error/warning/info/debug/trace；默认取 `IIMS_LOG_LEVEL` 环境变量，缺省 `info`，
  运行日志的完整口径见 §7.7.1）。systemd 单元 / `install.sh` 仍属 S6，尚未提供。
  端到端验证过的起服方式是冒烟脚本：`.venv311/bin/python scripts/smoke_server.py`
  （真 uvicorn + 真 HTTP，全程临时目录）。`iims_server/smoke_app.py` 是**冒烟专用**入口
  （`cookie_secure=False`，且要求 `IIMS_SMOKE=1` 才允许导入），**不要**拿它当生产入口。

### 4.0.1 全局职责离线命令（职责分离 M2）

三类全局职责（系统管理员 / 安全管理员 / 审计管理员）的**日常**变更是"安全管理员申请 →
独立系统管理员审批"。离线命令只用于**首次初始化**与**受控恢复**（唯一职责人员失效、
还没有第二个人能在线审批）；它们只写 `user_global_role` + 审计，**不**替 M4 切换强制模式。

```bash
iims-server duties-status                                   # 迁移前核对：强制模式/旧超管/三类有效人数
iims-server duty-grant  --username alice --role system_admin
iims-server duty-revoke --username alice
```

- `--role` 只有三值：`system_admin` / `security_admin` / `audit_admin`；一人一职责，
  换职责必须先 `duty-revoke` 再 `duty-grant`（日常流程下是两次审批）。
- `duty-grant` **不要求目标已绑定 MFA**（首次初始化时还没有人能在线审批），但
  `duties-status` 会把它算作"无效人员"；启用强制模式前必须先完成绑定并确认三类职责各有人。
- `duty-revoke` **仍校验"最后一名有效职责人员"**（有效 = 启用 ∧ 已完成 MFA），离线也不能拆掉最后一根柱子。
- 离线动作的审计 `user_id` 为空、`detail.offline=True`、`granted_by='offline-cli'`；
  能登宿主机就是 root 信任域，程序只如实留痕，不假装校验"申请人≠目标"。

## 4.1 SMTP 运维命令（v1.1.1 起）

配置与测试项目的 SMTP 邮件通知（告警邮件发送）。

```bash
# 首次配置 SMTP（--host 必填，密码从环境变量读取）
IIMS_SMTP_PASSWORD='…' iims-server smtp-set \
    --project my-project \
    --host smtp.example.com \
    --port 465 \
    --user noreply@example.com \
    --from noreply@example.com \
    --recipients admin@example.com,ops@example.com

# 部分更新：只改收件人，其他字段沿用现有配置
iims-server smtp-set --project my-project --recipients new-admin@example.com

# 清空密码（保留其他配置，仅清除口令）—— 不需要再传 --host
iims-server smtp-set --project my-project --clear-password

# 禁用 TLS（少数老式 SMTP 服务器需要）
iims-server smtp-set --project my-project --no-tls

# 发送测试邮件（验证配置是否正确）
iims-server smtp-test --project my-project

# 指定测试收件人（不填则用项目配置的收件人）
iims-server smtp-test --project my-project --to your-email@example.com

# ✗ 错误示范：密码绝不能进 argv
iims-server smtp-set --project my-project --host smtp.example.com --password 'secret'
# argparse 会直接拒绝（退出码 2），因为 --password 参数**不存在**
```

**部分更新语义**：`smtp-set` 采用"未提供即保留"策略——未显式提供的参数沿用现有配置，
而不是用 argparse 默认值覆盖。首次配置（项目尚无 SMTP 配置）时 `--host` 必填；
已有配置时 `--host` 可省略（沿用现有值）。确实要清空某个字段时显式传空串
（如 `--recipients ""`）。

**口令规则**：SMTP 密码只从环境变量 `IIMS_SMTP_PASSWORD` 或终端交互 getpass 读取，
**绝不接受命令行参数**——argv 在 `ps` 里对本机所有用户可见（与管理员密码同一条约束，
AGENTS.md §2.6）。

**参数说明**：

| 参数 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--project` | 是 | — | 项目 slug |
| `--host` | 首次配置必填 | 沿用现有 | SMTP 服务器地址 |
| `--port` | 否 | 沿用现有（首次 465） | SMTP 端口（1-65535；465=SSL，587=STARTTLS） |
| `--user` | 否 | 沿用现有 | SMTP 用户名 |
| `--from` | 否 | 沿用现有（缺省回退到 user） | 发件人地址 |
| `--recipients` | 否 | 沿用现有 | 收件人列表（逗号分隔；显式传 `""` 清空） |
| `--tls` / `--no-tls` | 否 | 沿用现有（首次 true） | 启用/禁用 TLS/SSL |
| `--clear-password` | 否 | false | 清空密码（不提供新密码） |
| `--to` | 否（smtp-test） | 项目配置 | 测试邮件收件人 |

**审计**：CLI 无用户上下文，不写审计行（带 `project_id` 的审计行必须凑齐 `user_id`+`ip`，
这是 AGENTS.md §4.4 的"定时轮次没有操作者"同款例外）。

## 4.2 SMTP Web 页面配置入口（v1.1.3 起）

同一份配置的第二个入口：项目详情页的「邮件通知（SMTP）」卡片
（`iims_server/web/templates/project_detail.html`，在飞书 webhook 卡片下方）。
路由在 `web/routes_projects.py`：`POST /projects/{id}/smtp`（保存 / 清空）与
`POST /projects/{id}/smtp/test`（测试邮件），页面上下文由 `_smtp_context()` 装配。
设计稿：`docs/designs/2026-11-05-smtp-config-ui-design.md`。

- **与 CLI 完全同源**：读写的都是迁移 17 那 7 个 `smtp_*` 列 + secretstore 密文
  （AAD 绑项目 slug、`record_id="smtp_password"`）。页面存的值 `load_smtp_config()` 直接可用，
  CLI 与页面可以交替使用，不存在第二份配置。
- **权限**：查看状态与配置值 = `VIEW_REPORTS`（operator / viewer 看得到卡片，但看不到表单、
  测试与清空按钮，密码除外）；保存 / 清空 / 测试 = `EDIT_PROJECT`；无能力或项目不可见 → 404
  （与"不存在"字节一致）；缺 CSRF → 400。
- **密码只写不读**：页面只显示「已设置 / 未设置」，密码框永远为空。留空提交 = 保留原密文
  （`preserve_password=True`，不重新加密）；勾选「清空密码」才置空。页面、日志、审计三处
  都不出现明文或密文。
- **停用方式**（v1.1.3 **没有**启用/停用开关）：要么「清空配置」（7 字段全空、端口显式回 465、
  TLS 显式回开），要么只清空收件人（保留服务器与账号，`load_smtp_config` 因收件人为空而跳过发信）。
  P1 的 `smtp_enabled` 开关设计保留在设计稿 §7.2，本版本未实施。
- **收件人规则单一实现源**：`iims_server/smtp_settings.py` 的 `normalize_recipients()` /
  `validate_recipients()`——分隔符支持中英文逗号、中英文分号、换行，去重保序，上限 50 个、
  单地址 ≤254 字符、拒绝 CRLF 与控制字符。CLI、页面保存路径、页面测试路径与装载端共用这一份，
  谁都不许另写一套（另写必然漂移，症状是"保存能过、测试被拒"）。
- **测试邮件**：用**已保存**的配置（改完表单要先保存再测），可临时覆盖收件人（覆盖值同样过
  `validate_recipients`）；不重试、30 秒超时；失败经 `classify_smtp_error()` 归类成中文
  （认证 / TLS 证书 / 连接 / 发件人拒绝 / 收件人拒绝，兜底只保留异常类型名），
  **绝不把原始异常文本渲染到页面**；成功写审计，失败不写审计、不 500。
- **审计**：`set_smtp_config`（标签「设置邮件通知」）detail =
  `{state, host, port, use_tls, recipients_count, password_state}`；`test_smtp`（标签「测试邮件通知」）
  detail = `{state, recipients_count, override}`。键集合由
  `tests/test_server_audit_secrets.py::DETAIL_KEYS` **精确**守卫（多一个少一个都红）；
  收件人地址明细、密码明文与密文一律不入审计。

### 4.3 SMTP 服务器证书校验（2026-12-20 起，含历史项目级通道）

两条邮件通道（项目级告警通知 `email_notify` 与系统级密码重置通道 `system_mailer`）的
TLS 连接都会**校验服务器证书与主机名**（`ssl.create_default_context()`：系统信任库 +
`check_hostname`）。此前 smtplib 的默认 context 不校验证书——链路虽加密，中间人却可以
出示任意证书接管会话、截获 SMTP 凭据与邮件正文；该缺口已在两条通道上同步关闭，且
**不提供"跳过校验"的配置项**（校验一旦可关，就等于永远会被关）。

**自签名 / 内部 CA 证书的部署怎么办**（按优先级）：

1. **换受信 CA 签发的证书**（推荐）：公网 CA（Let's Encrypt 等）或公司内部 CA
   （把内部 CA 根证书装进系统信任库后同样受信）。
2. **把自签名证书导入系统信任库**：将 SMTP 服务器的证书（或其签发 CA）追加到
   容器/主机的系统 CA 束（Debian/Ubuntu：`update-ca-certificates`；Alpine：
   `/etc/ssl/certs/ca-certificates.crt`）。IIMS 容器镜像基于系统 CA 束做校验，
   挂载进标准位置即可生效，无需改代码。
3. **实在不能修证书时**：改用**明文 + 无认证的内网中继**（`--no-tls` / 系统通道
   关闭 TLS，端口 25）——这是明确定义的降级形态，凭据面为零（免认证中继不发送
   密码），且只应出现在可信内网；它不是"跳过校验"，而是不建立 TLS。

症状对照：升级后邮件突然发不出、错误归类为「TLS 证书校验失败」——就是上面第 1/2 步
没做（服务器证书不受信任或主机名不匹配），按错误提示处理证书，不要找关闭校验的开关
（没有这个开关）。

## 5. nginx 反代契约（S6 落地，先记下）

- 443 + 内网证书；`/static/` 由 nginx **直发**；反代 `127.0.0.1:{DEFAULT_LISTEN_PORT}`——
  **uvicorn 不直接对外**。
- 透传真实客户端 IP：`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`
  应用侧 `client_ip()` **取最右那条非空条目**：nginx 是**追加**，最左那条是客户端自己写的、
  可以伪造；最右那条才是我们自己的 nginx 加上的。
- 应用**只信任来自回环对端（`127.0.0.1` / `::1`）的 `X-Forwarded-For`**；对端不是回环就退回
  直连地址。因此 nginx 必须与 uvicorn 同机、且 uvicorn 只监听回环。
- `client_max_body_size 24m`——**刻意大于** `project_bundle.MAX_FILE_BYTES`（20 MB）：
  multipart 信封与其它字段还有开销，卡在 20m 会让"刚好 20 MB 的合法包"被 nginx 先一步
  以 413 拒掉，而不是应用层那句可操作的中文提示。

## 6. 单 worker（硬约束）

uvicorn **只能单 worker**，因为：

- 调度器是**进程内**的（S4 落地），多 worker 会让定时任务**重复触发**；
- SQLite 是单写者，多进程写只会互相锁。

因此配置里不要出现 `--workers N`（N>1）或 `WEB_CONCURRENCY>1`。

## 7. Docker 化部署（v1.0 S6 起）

> 容器化部署以 Docker Compose **单 service** 形式交付，由**公司公网 nginx** 反代进入。
> 现行操作以 [`docs/dev/docker-deploy.md`](docker-deploy.md) 为准；v1.0 实施计划已归档至 `docs/_archive/v1.0/plans/`。

### 7.1 卷与目录布局

| 卷 | 容器内路径 | 挂载点语义 |
| --- | --- | --- |
| `iims-data` | `/var/lib/iims` | `iims.db` + `reports/`（`VACUUM INTO` 热备份目标） |
| `iims-secret` | `/etc/iims` | `secret.key`（`0600`，**不在数据目录里**） |

- **不要把 secret 卷挂到 `/var/lib/iims/` 下**——一旦挂错就违背 §6.2，且没有回头路。
- compose **用的是宿主机绝对路径的 bind mount**（生产机上就是 `/mnt/disk1/work/psp/iims/iims-{data,secret}`），
  不是 named volume。两个源路径都由变量给出，**不写变量时就是生产机的那两条路径**：
  `IIMS_DATA_HOST_DIR` / `IIMS_SECRET_HOST_DIR`（见 §7.2 与 §7.9）。

### 7.2 环境变量

容器内的（`environment:` 段）：

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `IIMS_DATA_DIR` | `/var/lib/iims` | 数据目录（db + 报告） |
| `IIMS_SECRET_KEY_PATH` | `/etc/iims/secret.key` | 加密密钥路径 |
| `IIMS_COOKIE_SECURE` | `"1"` | 内网 HTTP 设 `"0"`，否则 Secure cookie 不回传 |
| `IIMS_CONTEXT_PATH` | `/iims`（compose 默认） | 应用 context path；路由前缀、静态挂载点与 cookie `Path` 都跟着它走。容器内留空 = 根路径部署 |
| `IIMS_BASE_URL` | 空 | 群通知使用的对外地址；子路径部署时包含前缀，如 `https://iims.example/iims` |
| `IIMS_FEISHU_RUN_FORMAT` | `text` | 设为 `card` 启用轮次异常卡片，要求该轮有报告且对外地址有效；否则发纯文本 |
| `IIMS_ADMIN_USERNAME` | `"admin"` | 首次 init 的超管用户名 |
| `IIMS_ADMIN_PASSWORD` | — | 首次 init 的管理员口令（**从环境变量或 TTY 取，不进 compose 文件**） |
| `IIMS_AUTO_INIT` | `"1"` | 首次启动自动 init；之后改 `"0"` 避免每次重启重跑 |
| `TZ` | `Asia/Shanghai` | 容器时区 |
| `IIMS_NGX_LITE_DIR` | `/app/log`（compose 默认，`${IIMS_NGX_LITE_DIR-/app/log}`） | 入口看板 lite 数据源：共享日志目录在**容器内**的挂载点（compose 以 `:ro` 挂入）。`.env` 写 `IIMS_NGX_LITE_DIR=`（空）= 关闭 lite 源；目录缺失 = lite 不可用，看板页走失败态、**绝不显示 0** |

宿主机侧的（只影响 compose 怎么挂盘，**不进容器**）：`.env` 里的这三个键——

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `IIMS_DATA_HOST_DIR` | `/mnt/disk1/work/psp/iims/iims-data` | 挂到容器 `/var/lib/iims` 的**宿主**目录 |
| `IIMS_SECRET_HOST_DIR` | `/mnt/disk1/work/psp/iims/iims-secret` | 挂到容器 `/etc/iims` 的**宿主**目录 |
| `APP_LOG_DIR` | `/mnt/disk1/work/psp/iims/app-log` | 入口机共享日志目录挂到容器 `/app/log`（`:ro`）的**宿主**目录。约定子目录 = 节点：每台入口机一个子目录 `web01/`、`web02/`（各含 `access.jsonl` 及其轮转件；app11 实际挂载点以现场为准） |

> ⚠️ `.env` 只对 compose 文件里写成 `${…}` 的键生效。往 `.env` 里加一个 compose 没引用的键
> （或 compose 里硬编码了字面量）**不会报错，也完全没作用**——"改了没反应"最难查。

### 7.3 启动顺序

1. **只起 `iims` 单 service**；公司 nginx 独立部署在外层（§1.3 用户决议：去掉 nginx sidecar）。
2. entrypoint 三段式：`init`（条件）→ 健康起服（轮询 `/healthz`）→ `uvicorn serve --workers 1`。
3. 容器必须 listen `0.0.0.0`（由 entrypoint 写死），让公司 nginx（同机）从回环 `127.0.0.1:8642` 进来。
   **端口统一**：容器化与裸机部署都默认监听 8642（2026-09-16 用户决议），nginx `proxy_pass` 端口一致。

### 7.4 公司 nginx 契约（最小配置片段）

公司公网 nginx 必须与 iims **同机部署**（对端是 `127.0.0.1`，`client_ip()` 才认）。

下例假设应用跑在 **context path `/iims`** 下（compose 里的 `IIMS_CONTEXT_PATH: /iims`，全站
路由与静态资源都在 `/iims/...`）。根路径部署（`IIMS_CONTEXT_PATH` 留空）时把 `location` 改回
`/` 即可，其余不变。

```nginx
server {
    listen 443 ssl;
    server_name iims.example.com;

    ssl_certificate     /etc/nginx/certs/iims.example.com.crt;
    ssl_certificate_key /etc/nginx/certs/iims.example.com.key;

    client_max_body_size 24m;

    location /iims {
        # ⚠️ **不带**尾部斜杠：`proxy_pass …/;` 会把匹配到的 `/iims` 替换成 `/`，
        # 而上游应用自己就带 `/iims` 前缀（`IIMS_CONTEXT_PATH`），再剥一次就 404。
        proxy_pass http://127.0.0.1:8642;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_read_timeout 60s;
    }
}
```

**关键契约**：
- `client_max_body_size 24m` 必须大于 `project_bundle.MAX_FILE_BYTES`（20 MB）。
- **追加**而非覆盖 `X-Forwarded-For`；`client_ip()` 才拿得到真实客户端。
- 公司 nginx 必须与 iims **同机部署**（compose ports 显式 `127.0.0.1:8642:8642` 强制仅回环暴露）。
- `location` 前缀必须与 `IIMS_CONTEXT_PATH` **一致**，且 `proxy_pass` **不带**尾部斜杠——
  两者都由应用自己处理前缀，中间任何一处"顺手剥掉"都会让全站 404。
  `/healthz`、`/readyz` **刻意留在根路径**（供容器 healthcheck 直连回环用），不经 nginx 暴露。

### 7.5 不要做的事

- **不要 `--workers>1`**（`serve` 子命令拒绝，compose 只一个实例）。
- **不要把 `iims` 端口暴露到宿主非回环**（攻击面）。
- **不要把 secret 卷和数据卷合并**（违背 §6.2）。
- **不要给 iims 容器挂证书卷 / 不要在容器内配 nginx**（HTTPS 终止在公司公网 nginx）。

### 7.6 备份与升级

- 备份：**容器里没有 `sqlite3` CLI**（见 §7.8.3），用 Python 的 `sqlite3` 模块；完整示例见
  [`docker-deploy.md`](docker-deploy.md) §5.3。一行版（先 `docker compose exec iims mkdir -p /var/lib/iims/backups`）：
  `docker compose exec iims python -c "import sqlite3; sqlite3.connect('/var/lib/iims/iims.db').execute(\"VACUUM INTO '/var/lib/iims/backups/manual.db'\")"`，再 `docker cp` 到宿主机。
- 升级：`docker compose pull && docker compose up -d`；先 `migrate`（容器内或宿主机都行）。

### 7.7 故障排查速查

```bash
docker compose logs iims --tail 200                    # 容器进不去？
docker compose exec iims python -m iims_server doctor  # /readyz 503？
docker compose ps                                      # 端口冲突？看是否 healthy
docker compose exec iims grep -E 'IIMS_COOKIE_SECURE' /proc/1/environ  # 登录失败（cookie 没回传）？
```

#### 7.7.1 运行日志（2026-11-08 起）

应用日志（`iims_server.*` / `iims.*` 命名空间）经 `iims_server/logging_setup.py` 统一出站，
格式：`时间 级别 [logger 名] 中文消息`。设计见
[`docs/designs/2026-11-08-logging-design.md`](../designs/2026-11-08-logging-design.md)。

- **容器部署**：**双写**（compose 已设 `IIMS_LOG_FILE=/var/lib/iims/logs/iims-server.log`）——
  文件经数据卷落在宿主机 `<数据目录>/logs/`（`iims-server.log` + `.1`~`.5`，应用内 10MB × 5
  轮转），同时 stderr → Docker json-file（100m × 3，见 `docker-compose.yml`），
  `docker compose logs` 照常可用。
- **systemd / 裸机部署**：设 `IIMS_LOG_FILE=/var/lib/iims/logs/iims-server.log`（完整路径），
  单文件 10MB × 5 个自动轮转；stderr 同时保留。
- **级别**：默认 `info`。`IIMS_LOG_LEVEL` 环境变量或 `serve --log-level` 可调（后者压过前者）；
  排障设 `debug`。非法值回退 `info` 并打一行中文警告。
- **一条巡检的完整链路**（从日志还原）：`定时巡检已启动：run_id=…`（scheduler）→
  `巡检轮次 #N 开始：项目=… 类型=…`（executor）→ 时序写入 / 告警检测 →
  `巡检轮次 #N 完成：… 耗时=…`（executor）→ `通知已发出 / 通知被抑制`（notify）。
- **红线**：密码、密钥、令牌、webhook/SMTP 密码**绝不进日志**；密钥只打指纹
  （`iims_server/logging_setup.py` 模块 docstring 有完整清单，评审新增日志按它对）。

### 7.8 构建与启动（首装与日常）

> 容器化部署构建需要在线下载依赖；默认使用公开 PyPI，也支持通过 `PYPI_INDEX_URL`
> 指向企业镜像。BuildKit 分层缓存用于缩短重复构建时间，本地 wheels 离线构建已移除，原因见 §7.8.1。

#### 7.8.1 首次构建

```bash
cd <项目根目录>
docker compose up -d --build      # 首次约 1-3 分钟（apt + 在线安装依赖）
```

**构建怎么拿依赖**：
- `Dockerfile` 第 63-67 行是 `pip install --prefix=/install '.[server]'`，源由 `PIP_INDEX_URL`
  指向公开 PyPI（可用构建参数覆盖）；`--retries 5 --timeout 120` 是给网络抖动留的余量。
- **构建机必须能访问 PyPI 或配置的企业镜像**。装不动是网络问题，不是镜像本身的问题。
- 早先的做法是"先在宿主机 `pip download -d dist/wheels`，再用 `--find-links=/wheels` 离线装"，
  **已移除**：那份目录 gitignore、别人 clone 不到，构建行为随机器而异；还得人工跟
  `pyproject.toml` 保持同步（实测漏过 `paramiko`，而 pip 找不到时**静默回退联网**——
  "离线"从来没被真正保证过）。真正的离线诉求请交给 CI 缓存或内网 PyPI 镜像。
- 版本号唯一来源是 `iims_server/__init__.py` 的 `__version__`；`pyproject.toml` 用 `dynamic = ["version"]`
  + `attr = "iims_server.__version__"` 读它，所以 `iims_server` 包必须和 `pyproject.toml` 一起 COPY 进 builder。
  仓库里**没有 `setup.py`**，也别加——AGENTS.md §7 禁止出现第二个版本号来源

#### 7.8.2 日常构建（缓存命中，秒级完成）

```bash
# 修改代码后重新部署
docker compose up -d --build
# 预期：所有层 CACHED，总耗时 < 1 秒

# 仅修改代码（未改 pyproject.toml）：同上，全部命中缓存

# 修改依赖（增删 pyproject.toml 或 requirements）：直接重建即可（会重新从配置的索引解析）
docker compose up -d --build
```

#### 7.8.3 常用运维命令

```bash
docker compose ps                  # 查看容器状态（应显示 healthy）
docker compose logs -f iims        # 跟踪服务日志
docker compose restart iims        # 重启（不重建镜像）
docker compose down                # 停止并移除容器（保留数据卷）
docker compose down -v             # ⚠️ 同时删除数据卷（会丢数据！）

# 进入容器调试
docker compose exec iims bash
docker compose exec iims python -m iims_server doctor
# 容器里**没有 sqlite3 CLI**（slim 基础镜像不带，见 docker-deploy.md §8），用 Python 的 sqlite3 模块替代
docker compose exec iims python -c "import sqlite3; print(sorted(r[0] for r in sqlite3.connect('/var/lib/iims/iims.db').execute('select name from sqlite_master')))"

# 重置超级管理员（先 down 再清卷，或用 SQL）
docker compose down && docker volume rm psp-iims_iims-data
docker compose up -d
docker compose exec -e IIMS_ADMIN_PASSWORD='NewPass!' iims \
    iims-server init-admin --username admin
```

#### 7.8.4 构建优化要点（Dockerfile 关键策略）

| 策略 | 实现位置 | 效果 |
| --- | --- | --- |
| apt 使用国内镜像站（默认阿里云，可覆盖） | 两个 Dockerfile 的 apt RUN 前置 sed | 官方源 deb.debian.org 国内慢；改 `--build-arg APT_DEBIAN_MIRROR=…` 可换源 |
| pip 使用国内镜像站（默认腾讯云，可覆盖） | Dockerfile 的 `PYPI_INDEX_URL` ARG | **构建需要网络**；企业环境可传 `PYPI_INDEX_URL` 覆盖 |
| 源代码与 pyproject.toml 同层 COPY | Dockerfile 第 55-57 行 | 避免 `iims_server.__version__` 解析失败 |
| BuildKit pip 缓存挂载 + `--no-compile` | Dockerfile 第 63 行 | 缓存不进入镜像层、不写 `.pyc` |
| `--retries` / `--timeout` 放宽 | Dockerfile 第 63-67 行 | 国内网络单次抖动不至于整轮构建失败 |
| **多阶段构建**（builder → runtime） | Dockerfile 第 36、77 行 | 构建期产物不进最终镜像（实测 361MB → 286MB）；**pip / setuptools 仍来自基础镜像**（~11.7 MB、`pip --version` 可用），不是被多阶段删掉的 |
| 清理 `__pycache__` / `tests` / `*.pyc` | Dockerfile 第 71-74 行 | site-packages 69 MB → 51 MB；运行时压根用不到测试集 |
| 安装到独立 prefix `/install` 后再 COPY | Dockerfile 第 66、94 行 | 装包与运行解耦，运行时镜像白净 |

**再次构建时间对比**（2026-09 重新打包实测）：
- 首次构建：~3 分钟（含 apt 与在线安装依赖，下载量约 40 MB；网络差会更久）
- 改代码再次构建：~0.4 秒（全部 CACHED）
- 改 pyproject.toml 后再次构建：~30 秒（builder 阶段仅重装依赖，runtime 阶段全部命中缓存）
- 改 Dockerfile 后再次构建：~1-2 分钟（runtime 基础层失效）

**镜像体积**（2026-09 实测，**目标 < 300 MB，实测 286 MB**——`docker images` 口径）：
- 多阶段相对旧单阶段的 361 MB 省了 **75 MB**（`docker inspect .Size` 口径 91.7 MB → 62.2 MB）。
  省下的是 **pip 缓存层（旧版 `--cache-dir` 留了 ~16 MB）与 `*.pyc`**。
- 基础层 ~222 MB（`Dockerfile`: `python:3.14.2-slim` / `Dockerfile-linuxarm64`: `python:3.14.2-slim-linuxarm64`；
  **已含**基础镜像自带的 `pip` ~8 MB + `setuptools` ~3.4 MB。多阶段**不会**删掉它们——实测最终镜像里
  `pip --version` 可用，所以别按"多阶段就没有 pip"去估体积）
- 依赖 site-packages：~40 MB，其中 `cryptography/_rust.abi3.so` ~13 MB（Rust 编译产物，**不能删**）、
  `pydantic_core`（`.so`）~4.3 MB、`paramiko` + `bcrypt` + `pynacl` ~5 MB，其余（fastapi / starlette / jinja2 /
  apscheduler / itsdangerous / uvicorn / requests / redis / PyMySQL / certifi / typing-extensions / click /
  h11 / anyio / pydantic / markupsafe / tzlocal）：~18 MB
- 业务包 `iims` / `iims_server` 源码：~2 MB
- 其它（apt tzdata + ca-certificates、entrypoint、非 root 用户、locale）：~10 MB
- ⚠️ 以上体积/耗时是 2026-09 在 `python:3.11-slim` 上的实测基线；底座已在 2026-12-04 更新为
  Python 3.14.2（本地 arm 走 `-linuxarm64` tag、远程 amd 走官方 `python:3.14.2-slim`，
  见 [`image-build-guide.md`](image-build-guide.md) §2.3），实际数字以重新构建后的 `docker images` 为准。
- **不占最终镜像体积**：pip 缓存层与各依赖包的 `tests/` 子树、`*.pyc` 在 builder 阶段就地删掉，
  `/wheels` 那类本地目录（若哪天再加回来）也从不 COPY 到 runtime

#### 7.8.5 定时巡检 / 定时采集（S4）

- **怎么开**：**两个入口、同一份配置**——项目页的「**定时巡检**」卡片，或项目 →「主机监控」页的
  「定时任务」卡片；勾启用 + 选时刻（`HH:MM`，服务器本地时区）即可。
  只有该项目管理员（`project_admin`）能改；改动记 `audit_log`（`set_collect_schedule`）。
- **跑什么**：每天到点跑**两件事**——① **一键巡检**（HTTP + 数据库 + 主机，产出一份合并报告）；
  ② 对**该项目已启用**的主机采集一次 16 个 OS 指标（与手动点击同一套 `collect_hosts`）。
  两件事**各记各的 last-run**（巡检看页面的「上次定时巡检」），所以一个跑了不会把另一个顶掉。
- **错过不补跑**：服务器在预定时刻没运行，那一次就跳过。想让当天有数据，用手动「一键巡检」/
  「立即采集」补。
- **单副本**：调度器启动时抢 `<数据目录>/scheduler.lock`；抢不到就**不启动**（并打一行中文日志）。
  `docker compose` 起多副本时只会有一个真正在跑——**但别依赖它**，本就该只跑一个副本。
- **怎么确认在跑**：`docker compose logs iims | grep 定时`（2026-11-08 起 INFO 级日志已可见，
  能看到「定时巡检已启动：run_id=…」「定时采集完成：…」与「巡检轮次 #N 完成」，见 §7.7.1）；
  页面上「上次定时执行 / 上次定时巡检」有时间就说明跑过。

#### 7.8.6 本地开发机（macOS / Windows）跑容器

生产 compose 里的两个挂载源是**服务器绝对路径**（`/mnt/disk1/...`）。在 macOS 上
`/mnt` 根本不存在（根目录受 SIP 保护，也建不出来），Docker Desktop 会直接拒绝起容器：

```
Error response from daemon: mounts denied:
The path /mnt/disk1/work/psp/iims/iims-secret is not shared from the host ...
```

**不要**为此去改 `Docker -> Preferences -> Resources -> File Sharing`（加不了不存在的路径）；
在 `.env`（已 gitignore）里把宿主目录指到仓库内即可，compose 会自动用相对路径解析：

```bash
# .env —— 本地开发追加这三行（lite 本地目录随便造几个 jsonl 行即可；不设 = lite 不可用）
IIMS_DATA_HOST_DIR=./.devdata/data
IIMS_SECRET_HOST_DIR=./.devdata/secret
APP_LOG_DIR=./.devdata/openresty
```

```bash
docker compose up -d --build
curl -s http://127.0.0.1:8642/healthz          # ok（探针在根路径）
open http://127.0.0.1:8642/iims/login          # 页面在 context path 下
```

`.devdata/` 已在 `.gitignore` 里（里面有 `secret.key` 与 `iims.db`，**绝不能入库**）。

> 只是想在本地看页面、不关心容器的话，**别用 Docker**——直接跑更省事（无需构建、改完即生效）：
>
> ```bash
> export IIMS_DATA_DIR="$PWD/.devdata/data" \
>        IIMS_SECRET_KEY_PATH="$PWD/.devdata/secret/secret.key" \
>        IIMS_CONTEXT_PATH=/iims IIMS_COOKIE_SECURE=0
> .venv311/bin/python -m iims_server init --username admin   # 口令从 IIMS_ADMIN_PASSWORD 或 TTY 取
> .venv311/bin/python -m iims_server serve --host 127.0.0.1 --port 8642
> ```

---

## 8. 主机监控运维（v1.0 S5）

### 8.1 SSH 凭据怎么配、存在哪

- 凭据是**项目级**的（一个项目一套），在「项目 → 主机监控」页底部配置：
  登录用户名 + 密码，**或**服务端上一个私钥文件路径。
- 库里 `host_credential.password_enc` / `key_path_enc` 都是**密文**
  （AES-256-GCM，AAD 绑 `record_id` + 项目 slug），与实例口令、飞书 webhook 共用同一把主密钥。
- **两个字段的 AAD 不同**（`host_credential` vs `host_credential_key`）：把密文从一列搬到另一列
  会**响亮地解密失败**，而不是"在私钥路径框里显示出一个密码"。所以**不要手工 UPDATE 这两列**。
- 页面只显示「已设置 / 未设置 / 密钥不可读」三态，**不回显**；采集时解出的明文只作为实参传给
  采集器，不写日志、不进 URL。

### 8.1.1 主机级覆盖（两级回退，表 `host_credential_override`）

- 项目级凭据仍是**默认**；个别机器需要不同账号时，在那台主机的**详情页**配"主机级覆盖"。
- 生效规则：**覆盖非空就用覆盖，否则回退项目默认**；两处都没有则采集前报错（**一个请求都不发**）。
- 覆盖**坏掉时不会回退**去用项目默认——那会以错误身份登录，比直接失败更难排查。
- 覆盖的密文 AAD 绑了该主机的 ip，所以**不能**把 A 机的密文拷到 B 机（会解不开）。
- 「本机覆盖」只有**一个**定义：覆盖里至少有一个非空密文（详情页的"生效来源"与列表页的
  「本机凭据」标记用的是同一条规则，不会出现"详情说已覆盖、列表却没标记"）。
- 停止巡检某台机器用列表页的**停用**（批量按钮勾一行即可）：停用后不采集、不进报告、
  不计入磁盘告警；历史指标保留，列表/详情仍可查。批量按钮的"已停用 N 台"是**命中数**
  （本来就停用的也计入），不是"这一次变化了几台"。

### 8.1.2 SSH 端口（v7 加主机级、v8 补齐项目级）

- 端口**两级都有**：项目级默认在 `host_credential.port`，主机级覆盖在
  `host_credential_override.port`（两列都是 `INTEGER NOT NULL DEFAULT 22`）。
  v7 只给主机级覆盖加了该列，项目级默认被**硬编码成 22**；v8 把项目级补齐，于是
  "整个项目换端口"不必逐台配覆盖。**单台机器**要不同端口仍到主机详情页配**本机覆盖**。
- 端口**不是秘密**：不加密、不进 AAD；列就是普通整数，下游采集器 `client.connect(port=…)`
  直接喂给 paramiko。**未设**时（DDL 默认 22）按 22 处理。
- 范围校验在路由层（项目级 `save_credential`、主机级 `save_host_credential` 各一处）：
  `port` 留空 = 保留现有值（**不是**"清空"，端口永远有值），非空则必须 1-65535 的整数——
  越界 200 重渲染 + 中文错误，不写库。
- 审计：项目级 `set_host_credential` 与主机级 `set_host_credential_override` 的 `detail`
  各多一个布尔 `port_changed`（与 `password_changed` / `key_path_changed` 同形）；
  主机级 clear 走 `port_before` 记录删前值。
- 优先级：覆盖里的端口 > 项目级 `host_credential.port` > 主机静态信息
  （`HostInfo.ssh_port`，暂未用）> 22；`CollectCredentials.ssh_port` 把端口带进采集端，
  与 `username` / `password` / `key_path` 一起经 `client.connect(port=…)` 生效。
- 主机详情页的**本机覆盖表单**端口默认值按"覆盖端口 → 项目级端口 → 22"三档回显
  （v8 起项目级可非 22；若这里硬写 22，在项目级端口为 2222 的项目里新建覆盖会默认提交 22、
  把主机悄悄拽回 22）。

### 8.2 私钥必须放在服务端

`key_path_enc` 存的是**路径**，不是密钥内容。走密钥登录时：

- 私钥文件必须在**服务端**（容器里就是挂进 `/etc/iims/` 或数据卷）且 `iims` 进程可读；
- 容器内路径按 `docker-compose.yml` 的挂载写（见 §7.1 的卷布局）；
- 权限收紧到 600、属主给运行用户；**不要把私钥放进数据卷里跟库一起备份**。
- 本期**不做**浏览器上传私钥（那会引入"把私钥写进服务器"的额外权限面）。

### 8.3 采集：为什么是同步的、上限在哪

点「立即采集」是**同步**完成的，所以没有进度条、没有 SSE、也没有轮询端点。这依赖两条
"快失败"设置（`iims_server/collector/ssh_collector.py` 的常量）：

| 常量 | 默认 | 说明 |
| --- | --- | --- |
| `COLLECT_CONNECT_TIMEOUT` | 5 秒 | 连不上的主机 5 秒内出结果 |
| `COLLECT_COMMAND_TIMEOUT` | 10 秒 | 单条远程命令（`top -bn1` 最慢） |
| `COLLECT_BUDGET_SECONDS` | 120 秒 | 整轮总预算；用尽后**不再派发**新主机，未采集的以"超出本轮时间预算"上报 |
| `COLLECT_MAX_WORKERS` | 20 | 并发 SSH 连接数 |

典型值：60 台健康主机 ≈ 12–15 秒；60 台全不可达 ≈ 15 秒（5 秒超时 ÷ 20 并发 × 3 批）。
**超过几百台请分批采集**（一次勾选太多会撞时间预算，页面上会如实显示哪几台没采完）。

### 8.4 数据量与清理

- 每次采集每台主机写 **16 行** `host_metrics`（一行一个指标，个数派生自 `COLLECTION_COMMANDS`，
  一天一次 → 一年约 5.8 万行/台，SQLite 毫无压力；别在这里手写死数字）。
- 查询走 `idx_metrics_scope_ip_time (scope, ip, collected_at)`，详情页默认只看最近 7 天。
- **删主机时它的全部历史指标会一并删除**（`delete_asset` 在同一事务里做的；两张表之间
  **没有**外键，别指望 CASCADE）。批量删除前页面会确认。
- 想只清历史、留主机：直接 `DELETE FROM host_metrics WHERE collected_at < '<cutoff>'`
  （先备份，见 §2）。
- `host_assets.scope` 与 `host_credential.scope` 都 FK 到 `project(slug)`，删项目时会自动清掉。

### 8.5 报告

「下载报告」产出**自包含 HTML**（无外部资源、无 `<script>`），可以直接发给别人或存进飞书。
文件名形如 `主机监控-<项目名>-<YYYYMMDD>.html`，项目名过 `core/report.py::safe_name_component`。

### 8.6 主机上报（agent）通道

服务端 SSH 不到的主机（网络策略、没开 sshd、只允许出站）可以改用**主机侧 agent 主动上报**：
主机上每分钟跑一次脚本，先心跳问服务端"现在采吗"，要采就自己跑那 14 条命令、
把**原始输出**回传，服务端用**与 SSH 完全相同的解析口径**落进同一张 `host_metrics`。
报告与页面无需任何改动。

**安装（在主机详情页点「生成上报令牌」，把页面给出的那一行拷到主机上执行）**

```sh
curl -fsSL https://iims.example.com/iims/api/agent/install.sh \
  -H 'Authorization: Bearer iims_agent_xxxxxxxx' | sudo sh
```

> **注意**：如果部署时设置了 `IIMS_CONTEXT_PATH`（如 `/iims`），安装命令中必须包含该前缀。
> 页面生成的安装命令会自动加上 context path；手工执行时请自行补上。

> **常见错误**：用 `http://` 代替 `https://` 访问 443 端口会拿到 nginx 的 400 错误——
> 443 是 HTTPS 端口，必须用 `https://` 协议。

安装器会做四件事：写 `/etc/iims-agent/agent.conf`（**0600**，含对外地址与令牌）、
写 `/usr/local/bin/iims-agent.sh`（0755）、装定时器（有 systemd 用 `iims-agent.timer` 每分钟触发，
否则退化成 `/etc/cron.d/iims-agent`）、最后**立刻自检一次心跳**。

- **自检成功**：末行 `安装完成。卸载：sudo /usr/local/bin/iims-agent.sh --uninstall`，
  且服务端该主机详情页随即出现「最近心跳」。
- **自检失败**（`心跳失败（HTTP 401）` / `连接超时` / `未安装 curl`）：安装仍然算完成
  （配置与定时器已落盘），但**每一分钟的日志都会重复这条错误**。按提示排查：
  401 ⇒ 令牌被作废了（重新生成后重装）；超时 ⇒ 主机的出站网络到不了该地址；
  `SSL certificate problem` ⇒ 自签证书场景，往配置里加一行 `IIMS_CACERT=/etc/pki/tls/certs/xxx.crt`
  （**不要**用 `curl -k`——它同时也关掉了主机对服务端的身份校验）。

**文件位置**

| 路径 | 权限 | 说明 |
| --- | --- | --- |
| `/etc/iims-agent/agent.conf` | 0700 目录 / 0600 文件 | `IIMS_SERVER=` / `IIMS_TOKEN=`（明文，**主机上只此一份**）；自签场景可加 `IIMS_CACERT=` |
| `/usr/local/bin/iims-agent.sh` | 0755 | agent 本体（与 `iims_server/agent_scripts/iims-agent.sh` 同源，安装时 base64 内嵌下发） |
| `/etc/systemd/system/iims-agent.{service,timer}` 或 `/etc/cron.d/iims-agent` | — | 每分钟触发一次；两者**只会存在一种** |

**卸载**：`sudo /usr/local/bin/iims-agent.sh --uninstall`（停并删掉定时器、删掉 `/etc/iims-agent/`；
脚本本体保留，可手动删）。服务端那边请点「吊销令牌并切回 SSH」——**只删主机侧不吊销**，
那台主机在页面上会一直是"逾期未上报"。

**日志**：`journalctl -t iims-agent -f`（systemd 系）或 `grep iims-agent /var/log/messages`（cron 系）。
`no_request` 是常态（每分钟心跳、一天只采一次），**不写日志**，所以日志里出现的都是值得看的。

**令牌轮换**：页面上点「重新生成（会作废旧令牌）」⇒ 立刻作废旧的，**必须拿着新命令重装/改配置**。
危险点：**刷新那个显示安装命令的结果页 = 重新提交表单 = 再生成一个令牌**，
而旧令牌同时被作废——刚装好的主机会立刻开始 401。

**shell history 暴露面**：上面那行 `curl … -H 'Authorization: Bearer …' | sudo sh` 会把
**明文令牌写进主机的 `~/.bash_history`**（也写进服务端页面的滚动记录）。让令牌不进 history 的做法：

```sh
read -rs IIMS_T && echo                     # 粘贴令牌（不回显、不进 history）
sudo sh -c "curl -fsSL https://iims.example.com/iims/api/agent/install.sh \
  -H \"Authorization: Bearer $IIMS_T\" | sh" && unset IIMS_T
```

（history 里那份**可以靠页面上「重新生成」一键作废**，这也是轮换比"手工清理 history"更省事的原因。）

**nginx 契约**：上报正文是 base64 后的原始命令输出，**可能到几百 KB**——
需要允许 **≥ 1 MiB** 的请求体（`client_max_body_size 1m;`），否则心跳/上报会拿到 **413**，
症状是主机日志里 `上报失败（HTTP 413）`。服务端自己也有一道 1 MiB 的闸门
（`AGENT_MAX_BODY_BYTES`，超限 413 且**不解析**），两道都要放得下。

**不要做的两件事**：① 不要让 agent 自己决定"什么时候采"（服务端是调度的**唯一权威**，
主机侧没有时刻表）；② 不要在主机上手工改 `host_metrics`/直连 SQLite——agent 只经 HTTP 说话。

---

## 9. 单 worker 补充说明（容器化场景）

Docker 化部署同样遵守"单 worker"硬约束：compose 只起一个 `iims` service，entrypoint 写死 `--workers 1`。

---

## 10. 部署管理执行器运维（v2.1）

部署执行器由运维预置工具与配置，部署系统只读取并做白名单校验，不通过页面或环境变量传递凭据。

**目录布局（`<DATA_DIR>/deploy/`，按当前数据目录解析）**

| 路径 | 要求 | 说明 |
| --- | --- | --- |
| `scripts/` | 运维只读 | 脚本执行器；脚本须为普通文件且带可执行位（0700/0755），路径只接受该目录下的相对路径 |
| `playbooks/` | 运维只读 | Ansible playbook 文件 |
| `charts/` | 运维只读 | Helm chart 目录（须已存在，不联网拉取） |
| `manifests/` | 运维只读 | kubectl manifest 文件或目录，P0 只支持 `apply -f` |
| `artifacts/` | 运维只读 | 本地包产物只读根，路径按实际根目录复核并拒绝越界符号链接 |
| `config/ansible.cfg` | 0600 | Ansible 连接与 SSH 配置（由运维显式提供）；每次运行通过环境变量 `ANSIBLE_CONFIG` 指向该文件 |
| `config/kubeconfig` | 0600 | Helm / kubectl 使用的 kubeconfig；每次运行通过环境变量 `KUBECONFIG` 指向该文件，不回退读取 `~/.kube/config` |
| `tmp/` | 0700 | 每次运行独立子目录，参数/values/inventory 临时文件 0600，结束后清理 |

**外部工具路径（绝对路径，可执行普通文件）**

```sh
IIMS_DEPLOY_ANSIBLE_BIN=/usr/local/bin/ansible-playbook
IIMS_DEPLOY_HELM_BIN=/usr/local/bin/helm
IIMS_DEPLOY_KUBECTL_BIN=/usr/local/bin/kubectl
```

未配置或不可执行时，使用对应模板/运行会返回中文原因并停止，不会回退到 `PATH` 搜索同名命令。
子进程环境只保留 `PATH`（取服务进程现值）、`LANG`、`LC_ALL`、`TZ`，并按执行器追加
`ANSIBLE_CONFIG` 或 `KUBECONFIG`；不继承其他 `IIMS_*` 或服务进程环境变量。
