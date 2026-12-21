# 企业微信告警通知实现提示词

你在仓库 `/Users/zhangxc/workspace/pspprj/psp-iims` 中实现“企业微信告警通知”功能。请先阅读根目录 `AGENTS.md`、`docs/dev/architecture.md`、`docs/dev/testing.md`、`docs/designs/v1.1-api-spec.md`，再阅读 `iims_server/alert_engine.py`、`iims_server/project_notify.py`、`iims_server/notify.py`、`iims_server/email_notify.py`、`iims_server/web/routes_projects.py`、`iims_server/web/templates/project_detail.html`、`iims_server/migrations.py`、`iims_server/dao/projects.py` 和相关测试。不要脱离现有代码另起一套项目、告警或权限模型。

## 目标

为每个项目增加企业微信“消息推送（原群机器人）” webhook 配置。新产生且未被 12 小时窗口抑制的告警，按项目和巡检轮次聚合成一条企业微信 Markdown 消息，与现有邮件并行发送。企微发送失败不能影响巡检轮次、告警记录或页面。

官方能力边界：

- 配置文档：`https://developer.work.weixin.qq.com/document/path/91770`
- 使用 `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...`，消息类型使用 `markdown`。
- Markdown 内容最多 4096 字节；每个消息推送最多 20 条/分钟；官方要求保护 webhook。
- 本期不接企业自建应用、access_token、通讯录同步、成员选择器、模板卡片、恢复通知和告警操作回调。

## 实现要求

### 1. 配置和密钥

1. 追加迁移 `0039`，给 `project` 增加 `wecom_webhook_enc TEXT NOT NULL DEFAULT ''`。
2. `Project` 增加 `wecom_webhook_enc`，`repr=False`；旧快照缺列时回落空串。
3. `dao.projects` 增加 `WECOM_WEBHOOK_RECORD_ID = "wecom_webhook"`、保存和读取 DAO。复用现有 `secretstore`，AAD 必须绑定项目 slug；密钥不可读时拒绝写入非空配置。
4. 配置包导出/导入按飞书 webhook 的密文语义增加 `wecom_webhook`：无凭据包不能清空本地配置，明文只能出现在加密包的加密层中。
5. 任何页面、日志、审计、异常文案、模型 repr 和普通导出都不得出现 webhook 明文、key 或密文。

### 2. 企业微信发送适配器

新增 `iims_server/wecom_notify.py`：

- `validate_wecom_webhook(url) -> list[str]`：只接受 HTTPS、主机 `qyapi.weixin.qq.com`、路径 `/cgi-bin/webhook/send`、非空 `key`，拒绝空白、错误域名/路径、HTTP 和过长输入。
- `build_alert_markdown(project_name, alerts, report_url) -> str`：纯函数，按 critical > warning 排序，最多显示 10 条，超出的写“还有 N 条”；转义 Markdown 特殊字符；UTF-8 不超过 3800 字节；包含项目、级别、对象、指标、当前值、阈值、时间和告警详情链接。
- `send_wecom_webhook(url, content, *, timeout=5.0) -> None`：POST `{"msgtype":"markdown","markdown":{"content":content}}`；HTTP 非 2xx、JSON 非对象、`errcode != 0` 均转为受控 `WecomError`；错误文案不能包含完整 URL 或 key。
- 发送器必须可注入/可 monkeypatch，单元测试严禁真实网络。

### 3. 项目详情页和路由

沿用飞书 webhook 的页面交互，在项目详情页新增“企业微信告警通知”卡片：

- 状态：未设置、已设置、密钥不可读、密文无法解密。
- 保存、清空、测试三个操作；输入用密码框，保存后不回显。
- 状态对项目可见用户可见；写操作只允许 `EDIT_PROJECT`，所有 POST 都做 CSRF 校验。
- 新增 `POST /projects/{project_id}/wecom-webhook` 和 `POST /projects/{project_id}/wecom-webhook/test`。
- 测试消息只包含项目名和固定测试文案；失败时 200 重渲染为中文错误，不返回 500。
- 审计动作使用 `set_project_wecom_webhook`、`test_wecom_webhook`，并同步 `ACTION_LABELS` 与审计 detail 白名单；detail 只记状态，不记 URL/key/密文。

### 4. 告警编排

1. 保留现有告警判定、12 小时抑制、告警状态和 SMTP 发送语义。
2. 不要把企微接入 `notify.run_completed`，避免轮次异常通知和阈值告警重复发送。
3. 在 `alert_engine.process_alerts_for_run` 中收集本轮项目所有“未抑制的新触发”，先落库，再按项目/轮次发送一条企微摘要。
4. 不按触发项逐条发送企微，避免 20 条/分钟限制；同一项目同一轮最多一个企微请求。
5. 企微与邮件并行：任一成功即可让 `alert_records.notified=1`；`notify_channel` 记录 `email`、`wecom` 或 `email,wecom`；失败原因合并到 `notify_error`，最多 500 字符。
6. 企微不自动重试；网络异常、超时、HTTP 错误、`errcode != 0` 都只记录失败，不回滚告警，不影响巡检。
7. 未配置企微时静默跳过；不能因为企微未配置或解密失败让整条告警流程报错。

### 5. 测试与验证

补充离线测试，至少覆盖：

- webhook URL 校验通过/拒绝边界。
- 加密保存、解密发送、清空、密钥不可读、密文损坏和密文不泄漏。
- 项目详情页的状态、权限、CSRF、测试发送成功/失败。
- Markdown 字节截断、级别排序、10 条明细上限和报告链接。
- 企业微信成功、HTTP 错误、`errcode != 0`、非 JSON、超时、网络异常。
- 多条告警聚合为一次企微发送；抑制告警不发送；企微失败仍落库；邮件与企微组合时 `notify_channel` 正确。
- 现有飞书、SMTP、告警抑制、审计、配置包和全量服务端测试不回归。

## 工作方式

- 先给出仓库现状、改动文件和迁移编号的简短判断，然后直接实现，不要停在泛化方案。
- 遵守 `AGENTS.md`：DAO 的 scope 参数必须第一且无默认值；测试只用假连接/假 HTTP；敏感值不进 argv、日志、审计和页面；路径按调用时配置读取；注释用中文。
- 使用现有命名、路由注册顺序、模板样式和审计模式；不要顺手重构无关模块。
- 完成后运行针对性测试，再运行与告警/通知/项目设置相关的回归测试；报告实际执行的命令、结果和剩余风险。
