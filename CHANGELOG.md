# Changelog

面向使用者的版本变更要点；完整提交历史见 `git log`，特性口径以 `docs/designs/` 各设计稿为准。
版本号唯一来源是 `iims_server/__init__.py` 的 `__version__`（AGENTS.md §2 第 7 条）。

发布机制：GitLab CI（`.gitlab-ci.yml`）在 master 分支推送时构建并推送容器镜像，
镜像 tag 取 `iims_server/__init__.py` 的 `__version__`；生产机通过 `.env` 的
`IIMS_IMAGE_REPOSITORY` + `IIMS_VERSION` 拉取对应镜像（见 `docs/dev/prod-release-update.md`）。

## 2.1.0（2027-01-01）

对应 tag `v2.1.0`、分支 `master`。含迁移 **0051**（10 张部署表 + 项目导航回填）、**0052**
（2 张统一部署资源表）与 **0053**（SSH 主机指纹信任表），**升级前请备份数据库**；
存量项目导航默认新增「部署管理」入口（自定义过导航顺序的项目会自动追加，已关闭项不回弹）。

### 新增

- **CMDB 扩展：部署台账与拓扑**（项目侧栏「CMDB」新页签）：应用服务 / 环境 / 产物版本 /
  部署目标四类项目级台账（`deploy_app` / `deploy_environment` / `deploy_artifact` /
  `deploy_target`），从既有六类巡检资产「同步只补缺」纳管；拓扑页按成功部署现算当前版本。
  删除被部署目标引用的资产有中文预检提示；既有资产删除语义不变。
- **部署模板管理**：脚本 / Ansible / Helm / kubectl 四类执行器模板，定义与参数 schema
  白名单校验（占位符、类型、默认值、路径与凭据特征拒绝且不回显）；有需求单引用的模板禁止删除。
- **部署需求单与审批**：提交即冻结规格/参数/模板定义/目标快照并算 `spec_hash`（台账或模板
  改名不影响已冻结单据）；批准 / 拒绝 / 取消 / 24 小时惰性过期均为条件 UPDATE + 同事务审计；
  申请人不能自批、高风险动作 5 分钟内再鉴别、取消已批准单需再鉴别、并发审批只有一次成功；
  快照 hash 不一致拒绝并写 `deploy_snapshot_refused` 审计。
- **部署执行**：全局并发 1（`DEPLOY_LOCK`，跨项目共用）；执行器进程组独立会话、`shell=False`
  参数数组、最小环境变量闭集（不泄露 `IIMS_*`）、Ansible/Helm/kubectl 只走运维显式配置的
  绝对路径工具（见运维文档 §10）；运行日志先脱敏（部署模式：长 base64 / PEM / URL 内嵌凭据 /
  键值对 / Bearer）再落库，2000 行 / 256 KiB 上限截断并显式标记；非零退出 / 超时（终止进程组）/
  启动失败 / 校验失败收敛为中文 `note`；服务重启把遗留 queued/running 置为 `interrupted`，
  不自动重试。
- **回滚点**：运行开始固化「上一成功部署」完整快照；已结束运行可基于回滚点一键新建**待审批**
  需求单（`rollback_of_run_id` 可追溯，不绕过审批）。
- **部署后健康检查**：`health_check` 订单运行终态后按目标快照登记健康行并自动触发一轮既有巡检
  （与一键巡检同口径，一轮跑齐全部目标类型）；巡检忙（`skipped` 轮次）绝不写入健康行、
  保持待巡检可手动重试；页面读取时惰性同步结论——HTTP/DB 读该轮结果、主机复用
  `host_verdict` 现算、Flink/RocketMQ/K8s 读各自 check 表（K8s 走 `derive_status`）；
  无启用巡检项 / 无匹配 / 轮次缺失一律 `unknown` + 中文说明，绝不冒充 `ok`，无 `skipped` 状态。
- **变更记录与保留清理**：`/deploy/runs` 运行列表（状态/应用/环境/日期/需求单号筛选、50/页）
  与运行详情（日志/退出码/健康登记/回滚入口/`status.json` 轮询）；部署变更历史 365 天保留，
  只清理终态/等效过期且无在途运行的订单（FK 级联子表），清理计数只写服务日志；
  全局审计页部署动作中文标签与对象中文名齐备。
- **权限与导航**：新增项目能力 `RUN_DEPLOYMENT`（project_admin 与 operator）；项目二级导航
  新增「部署管理」入口（17 项，可按项目关闭）。
- **统一部署资源**（资产台账新页签「部署资源」）：云服务与 IDC 两类一张统一表纳管（仅以类别列区分）；
  公共属性显式列（名称/类别/类型/环境/IP/配置规格/部署应用/说明），类别专属属性
  `ext_json` 由 `validate_resource_ext` 唯一收口（VM：OS/系统盘数据盘/vSphere 集群/ESXi 主机/存储池；
  云：厂商/购买方式/数量/必选性/地域/计费说明）。同名查重、被需求单引用禁止删除。
- **部署需求单「部署资源」阶段**：提交时勾选资源随单据冻结（`deploy_order_resource`）；
  快照哈希仅在勾选资源时追加 `resources` 段，存量需求单复核逐字节兼容；
  回滚快照可选携带资源段，回滚新单继承资源；详情页新增「冻结的部署资源」表。
- 新建需求单页重排为四阶段步骤卡（变更内容 / 部署配置 / 部署目标 / 部署资源），
  部署资源为云服务与 IDC 合并的单张统一表（类别列区分，不适用列显「—」）；样式仅新增 `deploy-stage*` 类。

### 安全与运行加固

- **SSH 主机指纹校验**：Linux 主机指标采集在 SSH 用户认证前按项目、规范化 IP 与有效端口核对
  `host_key_trust`（迁移 0053）；首次写入成功后才继续认证，存储失败或密钥变化时关闭本次连接。
  支持预置及带条件的指纹轮换，校验项目能力、CSRF 与再鉴别并写审计。
- **登录来源 IP 限流**：`/login` 按来源 IP 增加原子计数配额，配置可信代理对端时使用真实客户端 IP；
  保留账号失败锁定与 MFA，不叠加第二套账号策略。
- **飞书 Webhook 校验**：保存与发送统一校验 HTTPS、端口、域名白名单与路径前缀，禁止重定向；
  修复校验错误提示被截断的问题。
- **安全响应头与容器降权**：统一设置 CSP、`X-Frame-Options`、`HSTS` 等响应头，保留路由显式声明与
  报告预览严格 CSP；Compose 修复重复挂载，以非 root UID/GID `10001:10001` 运行，启用
  `no-new-privileges`、`cap_drop: ALL` 与只读根文件系统。
- **依赖与传输安全**：AMD64 与 ARM64 镜像共用带哈希校验的 Python 运行依赖锁
  （`requirements-server.lock`），升级 `certifi` 与 `urllib3`；Cookie 默认 `Secure`。

### 升级注意

- 迁移 0051 一次性建 10 张部署表并回填导航，**升级前备份数据库**；导航被项目自定义过的
  会在末尾追加 `deploy` 项，不需要的可手动关闭。
- 迁移 0052 建统一部署资源表，迁移 0053 建 SSH 主机指纹信任表，均自动执行，无破坏性变更。
- 使用 Ansible / Helm / kubectl 执行器需运维预置工具绝对路径与配置（`IIMS_DEPLOY_*_BIN`、
  0600 的 kubeconfig / ansible.cfg），见 `docs/dev/server-ops.md` §10；缺失时页面与运行日志
  给中文提示，不影响脚本执行器。
- 使用反向代理时校准 `IIMS_TRUSTED_PROXY_IPS`，避免代理后的用户共享同一登录限流额度；
  确认容器 UID/GID `10001:10001` 可使用持久化数据与密钥目录。
- 升级前同时备份 SQLite 数据与配套加密密钥（缺一不可）。

## 2.0.2（2026-12-22）

对应 tag `v2.0.2`、分支 `develop`。含迁移 0049 与一处部署要求变更
（`IIMS_BASE_URL` 影响面扩大），升级前请备份。

### 新增

- **忘记密码自助重置（邮件闭环）**：登录页新增「忘记密码？」——已绑定**并完成核验**邮箱的
  启用账号可收邮件自助重置（链接 15 分钟内有效、只能使用一次、**打开不消耗**，提交新密码
  才生效）；重置成功后原有登录会话与 **API Token 全部吊销**，第二因子（MFA）保留。
  未绑定 / 未核验 / 高权限账号（超管与三类全局职责）照旧联系管理员重置。设计稿：
  `docs/designs/2026-12-19-password-reset-email-design.md`。
- **邮箱绑定与核验**（`/me` 新增「邮箱绑定」卡片）：申请后向新地址发核验邮件（15 分钟、
  一次性）；换绑需 5 分钟内再鉴别，成功后旧邮箱收到变更通知。`/me` 邮箱打码显示
  （防肩窥）；「用户管理」列表新增邮箱列与核验状态（只读，管理员不代填）。
- **系统级邮件通道**（侧栏「邮件通道」`/settings/system-smtp`，仅系统管理员）：系统 SMTP
  的配置与测试发送，供密码重置 / 邮箱核验邮件使用，独立于各项目的告警邮件配置。
  密码加密存储（AAD 绑 `system:smtp`）、永不回显；测试发送失败也留审计记录。
- **告警详情补全慢 SQL 语句详情**：告警详情页展示慢 SQL 完整语句，并接入
  `events_statements_history_long` 回查原文，无需再登库手工取证。
- **GitLab CI 镜像构建**：新增 `.gitlab-ci.yml`——master 分支推送即构建 linux/amd64
  镜像并推送 `<镜像仓>/iims:<版本>`（版本取自 `__version__`），
  非 master 分支以 `<版本>-<短SHA>` 为 tag，替代原 Forgejo Actions 车道。

### 变更

- **迁移 0049**：`user` 表加 `email` / `email_verified_at` 两列（可空，历史用户 = 未绑定 /
  未核验），新增 `user_email_token`（邮件令牌，库内只存 HMAC 哈希）与 `system_smtp`
  （系统级单行配置）两表。
- **审计新增动作**：`system_smtp_set` / `system_smtp_test` / `email_bind_requested` /
  `email_verified` / `password_reset_requested` / `password_reset_completed`——完整邮箱
  （PII）与令牌、密码绝不进审计，申请/绑定类动作只记收件域名与结果布尔。另有拒绝类
  动作 `password_reset_failed` / `email_verify_failed`（匿名凭据尝试被拒留痕，与
  `login_failed` 同粒度，只记固定枚举原因）。
- **安全强化（首轮代码评审修复，2026-12-20）**：系统邮件通道 STARTTLS 模式先 TLS 协商
  再认证发信（协商失败不降级明文）；系统通道发件人必填、缺失拒发（绝不回退收件人或
  SMTP user 当发件人）；支持免认证内网中继（用户名密码留空不尝试 AUTH）；重置提交失败
  （无效令牌 / 策略不符等）计入限流；**任何一次改密**（/me 改密、首登改密、管理员重置、
  邮件自助重置）都会使该用户在途的密码重置与邮箱验证链接全部失效；未核验邮箱不再永久
  占用——他人完成核验时原占用记录被清除。
- **UI 主题改造**：全站界面主题优化——深色主题补强（navy 系文字色覆盖、
  `alert_detail` 缺失令牌补齐）与「去 AI 味」样式改造（实色 navy 强调、内联 SVG
  图标、KPI 状态色条）。
- **文档过程稿归档**：`docs/plans/`、`docs/prompts/`、`docs/poc/` 过程稿整体移入
  `docs/_archive/2026-12-21-process/`（历史区只读、禁止新增），公开仓排除口径同步
  收紧为 `_archive/` 整目录排除。

### 部署要求

- **`IIMS_BASE_URL` 必配**：邮件里的重置 / 核验链接使用部署地址（子路径部署时包含前缀）；
  缺失或非法时这两类邮件**拒绝发送**（功能静默关闭，页面提示联系管理员），修复后重新
  发起即可。项目级告警 / 巡检通知邮件不受影响。
- 未配置系统邮件通道时，忘记密码与邮箱核验流程正常但不会发信；配置入口在
  侧栏「邮件通道」。

## 2.0.1（2026-12-04）

对应 tag `v2.0.1`、分支 `develop`。补丁版本，无迁移、无配置变更，可直接覆盖升级。

### 修复

- **context_path 部署下，再鉴别成功后的 303 落到 404**（issue #1）：`require_recent_reauth`
  把 `Referer` 的 path 或 `request.url.path` 当作 `next_path`，而这两者在 `/iims` 这类部署下
  **已带前缀**；下游 `context_url()` 又补一次，拼出 `/iims/iims/admin/grants` 并 404。
  新增 `deps.strip_context_path()`（与 `context_url()` 互逆、只剥一层），在两条来源分支与
  `/reauth` 的 GET/POST 上各剥一次；`next` 仍先剥再进 `_safe_next`，不放松白名单校验。
  根路径部署行为逐字不变。影响面不止项目授权——所有 `require_recent_reauth` 写路由
  （建/改用户、职责授予与审批、配置包导入、审计导出）在带前缀部署下都会中招。

## 2.0.0（2026-11-28）

对应 tag `v2.0.0`、分支 `develop`。**不兼容变更：只保留服务端一个形态，桌面 GUI 与独立 CLI 均移除。**

### 破坏性变更

- **桌面 GUI 整体移除**：删除 `iims/ui/` 全部模块、`iims/main.py`、PySide6 依赖（`desktop` extra）、
  Nuitka 打包脚本与三平台图标资源、`tests/test_ui.py`、`docs/dev/desktop-ui.md`、`docs/dev/packaging.md`。
- **独立 CLI 一并移除**：删除 `iims/cli.py`、`iims/__main__.py`、`tests/test_cli.py` 与
  `iims` 可执行命令；`python -m iims` 不再可用。原 `iims` 包已在本分支后续变更中整体并入 `iims_server`。
  定时任务改由服务端内置调度器 + 飞书 / SMTP 通知实现。
- **依赖精简**：`pyproject.toml` 删除 `desktop` 与 `build` extra、移除 `iims.ui` 包声明与
  `iims` console script；唯一入口是 `iims-server`（`python -m iims_server`）。
- **版本号默认值更新**：`docker-compose.yml` 镜像默认 tag 与 `build_and_push.sh` 默认标签
  改为从 `iims_server.__version__` 派生（2.0.0），不再写死 1.1.6。

### 合规清理

- **默认巡检清单去除客户生产信息**：`iims_server/core/config.py` 的 `_DEFAULT_TARGETS_SPEC` 从 46 项
  真实客户生产域名改为 6 项通用示例目标，使用 RFC 2606 保留域名
  （`example.com` / `example.org` / `example.net`）与"示例客户"占位。
  服务端建项目本就不播种该清单（`dao/projects.create` 不传 `seed_defaults`），行为不受影响；
  同步更新 config / projects / project_bundle 的相关测试断言。

### 结构合并

- **core 引擎并入服务端包**（分支 `feature/core-merge`）：`iims/core/` 整体迁入
  `iims_server/core/`，`iims` 包删除；版本号唯一来源迁至 `iims_server/__init__.py`，
  生产代码 / 测试 / 构建脚本 / 文档的 import 与路径同步改写。

### 保留

- 服务端（`iims_server`）行为不变，`core` 引擎已并入 `iims_server/core`；
  `tests/test_server_package.py` 的「core / server 绝不 import Qt」硬边界继续保留为防御性守卫。

### 升级注意

- 1.x 桌面端与 CLI 用户请停留在 1.1.x；2.0.0 不提供桌面安装包、CLI 命令与迁移工具。
- 服务端从 1.1.6 升级按 `docs/dev/prod-release-update.md` 既有流程执行，数据库迁移不受影响。

## 1.1.6（2026-11-22）

对应 tag `1.1.6`；相对上一版镜像（1.1.5，master@7036388b）新增 7 个提交，**新迁移 0037**（两张表）。

### 新功能

- **告警详情慢 SQL 增强**（8b6d7458，迁移 0037 新增 `alert_slow_sql_snapshot` 与
  `ai_slow_sql_diagnosis` 两张表）：
  - slow_sql_count 告警落库时同步快照当轮 TopN 慢 SQL 明细，告警详情页新增
    「触发轮次慢 SQL 明细」区（归因现算、条数打满 ≠ 慢 SQL 总数口径脚注）；
  - 告警详情页新增「AI 深度诊断」：系统用实例既有凭据**只读代查证据**
    （EXPLAIN / SHOW / information_schema 白名单，禁 EXPLAIN ANALYZE），模型不连库；
    结果幂等缓存（input_hash 含证据面摘要），缓存与留存 90 天；
    **生产需配置 `IIMS_LLM_*` 才可用**，未配置时零连库并给可操作提示；
  - 慢 SQL **分析窗口全局可配**（今天 / 近 7 天 / 近 30 天，默认近 7 天）：入口在数据库巡检页
    「慢 SQL 分析窗口」卡片（EDIT_PROJECT + 审计）；窗口内 0 条 + 计数器 > 0 =
    「N 天无慢 SQL」正常空态，不再与慢查询计数矛盾；`DB_DORIS_SLOW_SQL_LOOKBACK_DAYS`
    环境变量删除，由全局窗口取代。
- **修复巡检执行器丢检查项 id 的问题**：`slow_sql_history` 归档与周报趋势靠
  `detail_json.instance.id` 关联实例，此前加载路径丢失该 id 导致两者**静默为空**
  （自建库以来一直如此）；现已修复并有回归测试钉住。升级后首轮巡检起归档恢复正常。

### 行为变更（升级注意）

- 慢 SQL AI 建议的第二套配置已删除（d185cdaf，统一走 llm_gateway 唯一出口）：
  `IIMS_AI_ADVICE_ENDPOINT` / `_API_KEY` / `_MODEL` / `_TIMEOUT` **不再生效**，
  改用 `IIMS_LLM_BASE_URL` / `_API_KEY` / `_MODEL` / `_TIMEOUT_SECONDS`；
  `IIMS_AI_ADVICE_ENABLED`（默认 0，形态闸门）与 `IIMS_AI_ADVICE_TOP_N`（展示条数）保留。
- docker-compose.yml 补齐 `IIMS_LLM_*` / `IIMS_AI_ADVICE_ENABLED` / `IIMS_SELF_NOTIFY_WEBHOOK`
  环境变量透传——此前在 `.env` 配置这些键会**静默无效**。

### 文档与测试（不影响部署）

- 新增《生产环境发布更新手册》（`docs/dev/prod-release-update.md`：路线选择 / 备份 / 迁移 /
  验证 / 回滚）；
- AGENTS.md §7 增补 forgejo 备份远端与 `git pushboth` 双推约定；
- 运维统一门户调研规划与 P0 设计稿（Casdoor + 门户壳 + IIMS OIDC 接入，未实现）；
- 日志看板设计提示词与 Playwright 功能用例清单；浏览器测试改密断言对齐现版行为。

### 升级验证重点（对照 prod-release-update.md 附录 A）

1. 启动日志确认迁移执行到 **0037**（`select max(version) from schema_version`）；
2. 若曾为慢 SQL AI 建议单独配过 `IIMS_AI_ADVICE_ENDPOINT/_API_KEY/_MODEL`，
   迁移到 `IIMS_LLM_*` 后再开启 `IIMS_AI_ADVICE_ENABLED=1`；
3. 跑一轮一键巡检，确认慢 SQL 历史归档有新数据（修复验证）；
4. 其余按 v1.1 增量验收清单既有判据回归。
