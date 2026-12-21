# IIMS 企业安全与等保三级差距预评估报告

评估日期：2026-12-01。源码基线：`develop` / `c29f349a`。目标：用户明确指定等保三级。

## 1. 结论

**项目已有实质性的安全基础，但当前源码和随附部署方案存在明确差距，尚未达到可以证明满足企业安全要求及等保三级要求的状态。** 不应据此签署“等保三级达标”或“可直接通过三级测评”的验收结论。

主要差距为：密码单因素认证、管理与审计职责无法独立授权、关键拒绝访问事件未进入应用审计、SSH 主机身份未持久校验、部分带凭据连接缺少传输保护，以及默认容器运行身份和 Cookie 配置需要加固。异地实时备份、热冗余、集中审计、主机及网络防护、制度和运行记录等尚无部署证据，必须现场核验。

本报告是源码和文档预评估，包含可重复的离线行为验证；不构成正式等级测评结论，也未对全部接口完成渗透测试。没有发现证据的环境控制统一记为“待核验”，不直接判定其不存在。

## 2. 依据、范围与判定口径

2026-12-01 查询国家标准全文公开系统：GB/T 22239-2019《信息安全技术 网络安全等级保护基本要求》和 GB/T 28448-2019《信息安全技术 网络安全等级保护测评要求》均标注“现行”，发布日期为 2019-05-10，实施日期为 2019-12-01。本次具体条款映射采用 GB/T 22239-2019 第 8 章；GB/T 28448-2019 用于明确后续测评依据，本次未完成该标准全部测评单元的逐项验证。

来源记录：

| 来源 | 定位与用途 |
| --- | --- |
| 国家市场监督管理总局，GB/T 22239-2019 标准信息 | `https://openstd.samr.gov.cn/bzgk/gb/newGbInfo?hcno=BAFB47E8874764186BDB7865E8344DAF`；核对名称、状态及日期 |
| 国家市场监督管理总局，GB/T 28448-2019 标准信息 | `https://openstd.samr.gov.cn/bzgk/gb/newGbInfo?hcno=7E736CDF4502B6FF1258DD250AA3EC8C`；核对名称、状态及日期 |
| 中国科学院合肥物质科学研究院站点提供的 GB/T 22239-2019 文本 | `https://hf.cas.cn/xxzx/gzzd/202209/P020220928382516409602.pdf`；核对第 8 章，重点为正文第 29—31、37 页；该文件为标准文本的机构转载 |

评估对象为仓库内 Python/FastAPI 服务、身份与项目授权、审计、凭据、采集客户端、Docker 部署和发布运维文档。未访问生产环境，未验证真实网络边界、机房、主机基线、实际镜像配置、第三方安全平台或组织制度。云计算等扩展要求需在部署形态确定后补充评估。

“已实现”仅表示本次范围存在实现和相应证据；“部分”表示已有控制但覆盖不完整；“明确缺口”表示源码或离线探针直接证明；“待核验”表示需要运行环境、人员访谈或记录支撑。以下优先级是整改建议，不是测评机构的风险等级或计分。

## 3. 已有的安全基础

| 控制 | 实际证据 | 本次判断及边界 |
| --- | --- | --- |
| 密码与登录失败处理 | [auth.py](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/auth.py:192)、[密码派生](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/core/auth.py:43)、[默认策略](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/dao/settings.py:29) | PBKDF2-HMAC-SHA256、随机盐；默认至少 10 字符且含字母数字，5 次失败锁定 15 分钟；服务端遇损坏密码记录时拒绝登录 |
| 会话控制 | [会话校验](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/deps.py:99)、[Cookie](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_auth.py:90) | 签名、过期、吊销、账号启用校验；HttpOnly、SameSite=Lax；Secure 取决于部署配置 |
| 服务端授权与项目隔离 | [rbac.py](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/rbac.py:96)、[require_project](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/deps.py:348) | 路由按路径项目检查能力与 Scope，DAO 做行过滤；已验证普通角色不能读取未授权项目 |
| CSRF 与报告预览隔离 | [CSRF](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/deps.py:260)、[报告响应](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_inspection.py:466)、[预览模板](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/templates/report_preview.html:18) | 会话写操作校验 CSRF；报告 iframe sandbox 与 CSP 限制脚本 |
| 敏感字段与令牌 | [AES-GCM](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/core/secrets.py:257)、[密钥写入权限](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/core/secrets.py:162)、[API Token](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/dao/api_tokens.py:51) | 凭据使用 AES-256-GCM，AAD 绑定对象/项目；密钥 0600；随机 API Token 只存 SHA256，属主权限实时派生，只读路由范围受限 |
| 操作审计与留存 | [审计写入](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/dao/audit.py:257)、[留存表](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/retention.py:85) | 已有登录及多类管理、操作、下载审计；应用审计默认保留 365 天；日志敏感字段有专项测试 |
| 发布与漏洞检查 | [CI](/Users/zhangxc/workspace/pspprj/psp-iims/.forgejo/workflows/ci.yml:50) | 配置了 gitleaks、pip-audit、离线测试、覆盖率门槛和 Docker 冒烟；本次未读取最新 CI 执行记录，因此不声称当前依赖无已知漏洞 |

前一轮权限评审的结论仍成立：同一用户在 A 为项目管理员、在 B 为 viewer 时，B 页面可能错显编辑按钮，但验证中的 GET/POST 均被后端拒绝，且未创建数据。**这是展示权限错误，不能表述为已证明存在写入越权。** 详细证据见 [RBAC 评审报告](/Users/zhangxc/workspace/pspprj/psp-iims/docs/plans/2026-12-01-rbac-menu-permission-review-report.md)。

## 4. 高优先级差距

### S01 · 高：登录认证组合与身份生命周期不完整

- 状态：应用侧明确缺口，外部补偿控制待核验。
- 证据：[认证主链](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/auth.py:192)只验证密码；[用户结构](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/migrations.py:51)和[设置](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/dao/settings.py:29)未提供 MFA、密码到期或周期更换机制。定向检索未发现 OIDC/SAML/LDAP/WebAuthn/TOTP 的服务端接入。
- 影响：密码失窃即可形成完整交互登录；初始强制改密无法覆盖持续的身份生命周期要求。默认 `session_hours=12` 也缺少独立的较短闲置超时策略。
- 对应：8.1.4.1 a、b、d，涉及鉴别信息更新、超时退出和组合鉴别，其中一种使用密码技术。
- 整改：接企业统一身份源并强制满足目标要求的组合鉴别，或实现经过评估的本地方案；明确绑定、恢复、丢失、停用和应急账号流程。按单位策略管理定期改密，分别定义闲置时长和绝对会话时长。
- 验收：无第二种鉴别不能获取正常会话；直连服务、旧登录入口和应急账号均受控；禁用/离职即失效。非交互令牌另按机器身份管理，不能把它变成交互 MFA 的旁路。

会话并非永不过期：[签名校验](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/auth.py:239)限制签发后的有效年龄，数据库会话还会延长到期时间。本次问题是策略粒度和默认时长，不是宣称会话无限续期。标准没有在本报告所引条款中给出统一“30 分钟”或“90 天”的固定数值。

### S02 · 高：当前角色模型不能实现管理权限分离

- 状态：明确缺口。
- 证据：[全局能力](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/rbac.py:54)仅给 superadmin；[超管判断](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/rbac.py:110)直接放行所有能力；[审计页面](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_admin.py:467)复用 `MANAGE_USERS`。无法仅授权审计查看/分析而不同时拥有用户管理能力。
- 影响：用户、授权、安全配置和审计查看集中到同一超级身份，难以独立监督管理员操作。
- 对应：8.1.4.2 d、8.1.5.1—8.1.5.3、8.1.7.1—8.1.7.2。
- 整改：增加可独立授予的系统管理、安全策略/授权、审计查看/分析能力；保留项目角色并扩展全局职责。超级账号只作受控应急用途，业务日常使用具名最小权限账号；人员岗位分离同时落实。
- 验收：审计人员不能改用户/授权，用户管理员不能修改审计策略或绕过安全授权；管理与审计操作本身也进入独立保护的审计链。外部平台承担部分职责时，需证明覆盖范围和无法绕过的约束。

无需为了这一目标先做菜单表或通用自定义角色编辑器；但原 PRD 中“超管机制、全部能力和角色能力一律不改”的限制，应在三级建设需求中重新评审。

### S03 · 高：审计覆盖、独立保护和集中分析尚未闭环

- 状态：拒绝事件漏记已验证；外部保护和集中审计待核验。
- 证据：[审计表](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/migrations.py:94)与业务共用 SQLite；[写入接口](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/dao/audit.py:257)无统一结果/原因结构，已有部分动作通过事件名表达成功失败，不能因此说“所有事件都无结果”。[权限异常处理](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/app.py:319)仅返回 404；离线探针确认已登录普通用户访问 `/admin/users` 被拒绝后，审计行数不变。CSRF 拒绝的公共处理也未记录安全事件。
- 影响：无法完整追溯探测管理入口等关键行为；应用或主机权限失陷后，本地审计可能与业务数据一起被修改。365 天本地留存不能单独证明防篡改、备份及集中分析。
- 对应：8.1.4.3、8.1.5.2、8.1.5.4 d。
- 整改：建立统一安全事件格式，含主体、时间、动作、对象、结果、原因、可信来源地址及关联号；覆盖登录、拒绝授权、关键配置/授权变更、令牌、导入导出和高风险失败。汇聚到独立权限域的日志平台，落实传输保护、容量告警、备份和审计服务保护。只追加存储、签名或不可变存储可作为工程实现选择，不把某一产品当作标准唯一指定方式。
- 验收：重复越权、异常令牌、CSRF 拒绝和管理员变更可关联检索；服务账号不能删除远端副本；断链、磁盘满和采集服务中断有告警及补偿策略。对可能被利用刷日志的事件做限流聚合，仍保留调查线索。

### S04 · 高：SSH 自动信任实际上未形成持久 TOFU

- 状态：明确缺口，离线复现。
- 证据：[SSHClient 构造](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/collector/ssh_collector.py:285)每次新建并使用 `AutoAddPolicy`，未加载或持久化 known_hosts；[连接路径](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/collector/ssh_collector.py:388)未补充校验。探针中同一主机名在两次新建客户端中使用不同主机密钥，均被接受。
- 影响：在攻击者能劫持网络或目标地址时，后续连接仍可能接受假主机；密码认证凭据及采集结果的可信性受到影响。源码注释把风险仅描述为首次连接，低估了实际范围。
- 对应：远程管理鉴别信息保护、重要数据传输完整性/保密性（8.1.4.1 c、8.1.4.7—8.1.4.8）的实现风险。
- 整改：通过可信资产导入或人工核验登记指纹/主机 CA；加载持久信任库，默认拒绝未知或变更密钥，建立有审计的换钥流程。采集账号使用完成只读任务所需的最小权限。
- 验收：已登记主机换钥时在发出凭据前失败；未经审核的目标不被自动信任；合法轮换后正常采集。探针未进行真实中间人攻击，也未连接真实 SSH 主机。

### S05 · 高：带凭据的采集与模型连接缺少统一传输安全基线

- 状态：数据库未配置 TLS、HTTP 可携带凭据均有实现证据；生产是否已有网络加密隧道待核验。
- 证据：[MySQL/Doris](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/core/db_checkers.py:230)和[Redis](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/core/db_checkers.py:254)连接未传入 TLS/CA/主机名校验参数，实例模型也未提供相应配置；假驱动探针确认实际装配参数不含 TLS。须结合具体数据库认证插件判断口令交换细节，不能一概说 MySQL 直接发送明文密码。
- 证据：[K8s 客户端](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/collector/k8s_client.py:81)接受 HTTP，[请求组装](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/collector/k8s_client.py:145)附带 Authorization；假传输确认 HTTP 端点收到 Bearer。其 HTTPS 路径确实默认校验证书，`verify=True` 对 HTTP 不产生加密作用。
- 补充证据：[Flink](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/collector/flink_client.py:79)允许按配置的地址发送 Basic Auth；[模型地址校验](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/llm_settings.py:262)接受 HTTP，[模型出口](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/llm_gateway.py:169)按该地址发带认证头的请求。风险在这些功能被配置为明文网络连接时成立。
- 对应：8.1.4.1 c、8.1.4.7—8.1.4.8。
- 整改：补齐数据库 TLS 配置、可信 CA 和服务身份验证；带凭据的 HTTP 默认拒绝，确需本机代理或受保护隧道的例外应显式限定并留痕。对管理/采集目标限制角色、协议、端口和出站边界；考虑重定向后的目标校验。巡检本来需要访问内网，不宜简单禁止全部私网地址。
- 验收：不可信 CA、错误主机名、降级明文和重定向至未批准目标均有明确行为；若由隧道保护，验证保护的完整路径和直连旁路。

[HTTP 目标默认跳过校验](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/web/routes_targets.py:196)也需调整默认值或增加明确的诊断模式。诊断坏证书与使用凭据建立可信连接应分别定义；不能把只为观察坏证书而读取证书的操作都定性为漏洞。

## 5. 部署、灾备和持续保障差距

### S06 · 中：提供的容器默认运行身份与 Cookie 基线需加固

证据：[Dockerfile](/Users/zhangxc/workspace/pspprj/psp-iims/Dockerfile:112)创建了 uid 10001，但没有 `USER`；[entrypoint](/Users/zhangxc/workspace/pspprj/psp-iims/docker-entrypoint.sh:50)直接 exec 服务，未降权；Compose 未覆盖用户。因此按仓库方案构建并启动时，服务沿用基础镜像的 root 身份。实际线上是否额外指定 user 仍需验证。

[Compose](/Users/zhangxc/workspace/pspprj/psp-iims/docker-compose.yml:21)将 `IIMS_COOKIE_SECURE` 默认设为 0。回环发布端口和前置 nginx 是已有控制，但应提供生产 HTTPS 配置、强制 Secure Cookie 和防止旁路的完整证据。

建议将初始化目录权限与长期运行身份分开，最终以非 root 用户运行；配合宿主权限验证，再选择移除不必要 capabilities、禁止新增特权、只读根文件系统等措施。后者是加固手段，不宣称是等保条款指定的唯一配置。保留所需数据/日志写入和既有健康检查。验收应读取实际镜像与运行容器身份、目录访问范围，以及经 HTTPS 登录收到的 Cookie 属性。本次未构建/启动 Docker。

### S07 · 高优先核验：备份恢复有操作手册，三级灾备能力缺乏可验证证据

对应 8.1.4.9、8.1.2.1 e、8.1.10.11 及应急管理相关条款。

现有 [备份手册](/Users/zhangxc/workspace/pspprj/psp-iims/docs/dev/server-ops.md:30)使用 `VACUUM INTO` 生成一致性 SQLite 快照，并包含报告与密钥；[发布更新手册](/Users/zhangxc/workspace/pspprj/psp-iims/docs/dev/prod-release-update.md:108)补充升级前备份和回滚，并建议保存机外副本。不能说项目完全没有备份或恢复设计。

目前证据尚不能证明重要数据的异地实时备份、重要数据处理系统的热冗余、关键设施冗余，以及可重复的恢复和切换演练。发布前手工备份不足以证明这些运行能力。

整改与验收：先界定重要数据和关键处理系统，落实相应备份、冗余和恢复架构；记录业务认可的 RPO/RTO，并以实际丢失主机、数据损坏、密钥不可用和切换演练验证。RPO/RTO 指标用于落实与验证，不能自行替代条款要求；适用性和边界需与测评方确认。

[单 worker 约束](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/cli.py:464)与进程内调度要求主备设计同时解决调度唯一执行、写入所有权和故障隔离。不能直接增加 worker 或无协调地运行多个副本；SQLite 本身也不是自动判定不合规的理由。需要评估单活主备、调度隔离或进一步存储改造，而非预先指定数据库迁移为唯一答案。

### S08 · 中：加密覆盖、密钥全生命周期与密码合规需要补齐

对应 8.1.4.7—8.1.4.8、8.1.10.9。

凭据已有 AES-GCM 保护，数据与密钥在服务端默认路径分离。但 [运维文档](/Users/zhangxc/workspace/pspprj/psp-iims/docs/dev/server-ops.md:21)确认密钥轮换/重加密工具尚未实现，CLI 也未发现相应入口。当前未证明密钥分权托管、定期轮换、应急撤销和旧备份密钥恢复机制。

同时，密文字段只覆盖部分凭据，不代表 SQLite 中的巡检信息、SQL 文本、报告和审计都已具备重要数据所需的保护。应先按业务和部署环境分类分级，再确定重要数据的传输与存储保密性、完整性、访问和销毁措施。

建议落实受控密钥托管、可回滚的轮换和恢复演练；备份数据与恢复所需密钥需对应可恢复，但访问和托管权限应分离，避免把两者放进未经保护的同一备份包。依据适用的密码管理要求核验技术和产品合规性，另行确定商用密码应用安全性评估适用范围。**使用 AES/TLS 不能直接证明密码合规，也不能由此简单推出所有位置一律替换为某一种算法。** 本次未做密码应用专项测评。

### S09 · 中：供应链已有扫描，交付证据与依赖可重复性仍需完善

[CI](/Users/zhangxc/workspace/pspprj/psp-iims/.forgejo/workflows/ci.yml:50)已有密钥与依赖扫描；[依赖清单](/Users/zhangxc/workspace/pspprj/psp-iims/pyproject.toml:22)多为版本下界；Docker 基础镜像固定版本标签，未固定 digest。未发现运行依赖锁定及哈希清单、SBOM、镜像签名验证的完整链路，下载 gitleaks 后也未见校验摘要。

建议保存实际发布的依赖清单、扫描报告和修复闭环，提供可重复安装的约束及完整性校验，保护 CI 凭据与制品发布权限；可增加 SBOM 和制品签名验证。上述工具形式是工程建议，等保关联重点为漏洞风险管理、软件采购/开发和变更管理。扫描配置存在不代表每次实际执行成功；本次没有运行在线依赖漏洞扫描，也不判断具体 CVE 暴露。

### S10 · 低：安全说明存在过时信息，影响配置和举证

[SECURITY.md](/Users/zhangxc/workspace/pspprj/psp-iims/SECURITY.md:24)仍称密钥与数据同目录，和当前服务端默认 `/etc/iims/secret.key` 分离的方案不一致；SSH 注释所称“首次信任”与每次重建客户端的实际行为不符。建议按真实服务端行为统一安全边界、部署基线及已知限制，明确资料版本、负责人和证据日期。

## 6. 需要运营单位提供的证据

以下项目没有足够证据，当前均记为待核验；不能把应用的项目巡检、自监控和告警等同于整个定级系统的安全管理中心。

| 领域 | 需要验证的材料与运行证据 |
| --- | --- |
| 定级与系统边界 | 定级、备案相关材料，保护对象/边界、资产清单、网络拓扑、云或传统部署适用条款、第三方服务范围 |
| 身份与职责 | VPN/IAM/堡垒机 MFA 的覆盖和旁路验证，具名账号、岗位分离、入转离流程、定期权限复核及应急账号记录 |
| 物理、网络与主机 | 机房/云侧责任证明，分区分域与 ACL、管理区、出站限制、远程运维通道，主机/容器基线、补丁、入侵和恶意代码防护；可信验证按具体条款适用性评估 |
| 审计 | 时间同步、可信来源地址、集中采集和检索、权限保护、容量/断链告警、备份和实际留存、事件调查样例 |
| 数据与密码 | 数据分类分级、重要数据清单、报告与导出流向、密码技术/产品及密钥管理方案、相关评估适用性材料 |
| AI 与通知出口 | 供应商和域名白名单、出站网关、两档脱敏适用政策、模型数据留存/训练约定、飞书/邮件/报告下载的外发权限；配置了 provider 后部分 AI 场景可启用，须按实际配置取证 |
| 灾备与运维 | 本地/异地备份任务、实时保护及热冗余方案、恢复/切换演练、RPO/RTO 实测、变更回滚和密钥恢复记录 |
| 管理与持续保障 | 安全制度、岗位与人员、培训、供应商管理、应急预案及演练、漏洞修复记录、授权扫描/渗透报告、正式测评及整改闭环 |

已有 [脱敏代码](/Users/zhangxc/workspace/pspprj/psp-iims/iims_server/llm_redact.py:36)和 AI 默认闸门，但这些不能证明业务数据已获批准向具体第三方发送。对 AI 和通知功能的判断应结合数据内容、供应商合同与网络策略，本次未证明发生过实际数据泄露。

## 7. 建议整改顺序与退出条件

| 阶段 | 建议范围 | 可验收的退出条件 |
| --- | --- | --- |
| P0：可信接入与关键控制 | S01 组合鉴别、S02 管理职责、S03 审计关键事件与独立保护、S04 SSH 信任、S05 带凭据连接；同步关闭生产部署基线中的高风险配置 | 登录旁路被封堵，权限职责矩阵通过，安全事件可在独立平台追溯，假主机/错误证书被拒绝，敏感连接受保护，实际运行用户和 HTTPS Cookie 可证明 |
| P1：运行保障与数据保护 | S07 灾备、S08 数据分类与密钥、S09 漏洞/交付闭环；补齐网络主机和制度证据 | 备份及故障切换演练达成经确认的方案和业务指标，密钥恢复/轮换可重复，最新发布有资产/依赖/扫描/变更记录 |
| P2：优化与资料一致性 | 混合项目角色按钮错显、导航体验、S10 文档及指标 | 按项目展示控件；普通与混合角色回归通过；安全说明、运维基线、测试证据与实际部署一致 |

将定级边界、基础设施控制和测评配合从现在开始推进，不应等代码整改结束后再补。任何由外部 IAM、日志、隧道或备份平台承担的控制，均需验证覆盖范围、账号权限、故障行为和绕过路径。

## 8. 对权限增强 PRD 的补充意见

原 [菜单权限 PRD](/Users/zhangxc/workspace/pspprj/psp-iims/deliverables/product-strategy/prd-rbac-menu-permission-2026-12-01.md)主要改善导航和控件展示，不能作为企业安全或等保三级建设方案。

建议在产品层增加独立的“三级安全建设”工作项，至少包含组合鉴别与身份生命周期、系统/安全/审计职责、关键安全事件及独立审计、可信采集连接、数据/密钥、灾备、运行环境和测评证据。每项写明由应用还是外部平台承担、适用边界、负责人和负向验收用例。

原文 viewer 仅 7/16 入口可用的基础数据已被前一轮路由与探针证伪，不能沿用为安全差距或整改收益；`3847 passed` 是历史结果，不能替代当前提交的验收记录。展示错误与实际授权绕过应保持不同定性。

## 9. 本次验证和限制

本轮新增执行：

```text
.venv311/bin/python -m pytest -q tests/test_server_auth.py tests/test_server_sessions.py tests/test_server_web_auth.py tests/test_server_secretstore.py tests/test_core_secrets.py tests/test_server_audit_secrets.py tests/test_server_audit_labels.py tests/test_project_bundle.py
200 passed，2 warnings，10.61s

.venv311/bin/python -m pytest -q -s -p tests.conftest .planning/mlps3-preassessment-2026-12-01/probe_security_controls.py
5 passed，0.74s
```

[证据探针](/Users/zhangxc/workspace/pspprj/psp-iims/.planning/mlps3-preassessment-2026-12-01/probe_security_controls.py)分别确认：不同 SSH 客户端接受同名主机不同密钥；MySQL 和 Redis 的真实参数装配不含 TLS；一次管理入口越权拒绝不新增审计；HTTP K8s 地址可向假传输发送认证头。这些测试刻意断言当前缺口以固定证据，**通过代表复现成功，不代表系统安全达标**。整改后需改为安全行为的回归断言。

复用前一轮权限评审证据：71 passed；补充回归 160 passed / 1 failed；8 个权限探针通过。唯一已知失败是 [路由顺序结构断言](/Users/zhangxc/workspace/pspprj/psp-iims/tests/test_server_projects_isolation.py:1757)与当前 FastAPI 路由包装形态兼容问题；实际导入入口响应正常，详见前一报告，本轮未改测试掩盖失败。

本次没有修改业务源码、部署配置或原 PRD；没有运行完整测试套件、浏览器车道、真实攻击、在线漏洞扫描、生产配置审计或恢复演练。测试采用临时库与密钥、假驱动及假 HTTP 传输，未连接真实数据库、SSH、K8s、模型服务或 webhook。

因此，205 项新增专项验证与既有权限证据足以支撑本报告列出的实现事实和差距，不能换算成等保通过率，也不能代替覆盖保护对象全边界的正式测评。
