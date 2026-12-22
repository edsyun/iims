# 企业微信告警通知设计

## 1. 背景与目标

IIMS 已支持项目级飞书机器人与 SMTP 通知，告警引擎能够按指标阈值生成 `alert_records`，并按 12 小时窗口抑制重复告警。本能力增加企业微信通知，让项目管理员可以把告警推送到企业微信群，同时保持现有告警判定、抑制、确认和处理流程不变。

一期目标：项目级配置一个企业微信“消息推送（原群机器人）” webhook；新产生的未抑制告警按项目和巡检轮次聚合成一条 Markdown 消息，和现有邮件并行发送；企微发送失败不影响巡检和告警落库。

## 2. 竞品调研结论

调研来源为企业微信开发者中心：

- [消息推送配置说明](https://developer.work.weixin.qq.com/document/path/91770)，页面最后更新 2025/08/07。
- [发送应用消息](https://developer.work.weixin.qq.com/document/path/90236)。

| 能力 | 企业微信消息推送（群机器人） | 企业微信应用消息 | 对 IIMS 的判断 |
| --- | --- | --- | --- |
| 接入方式 | 创建消息推送后获得带 `key` 的 webhook，POST JSON | `access_token` + `agentid` + 成员/部门/标签接收范围 | 一期选群机器人，配置成本低，符合“一个项目一套通知出口” |
| 消息 | text、markdown、markdown_v2、图片、图文、文件、语音、模板卡片 | 文本、Markdown、图文、模板卡片等 | 一期用 markdown，保留模板卡片升级空间 |
| 触达对象 | 创建该推送的群 | 指定成员、部门或标签 | 一期不做通讯录同步和成员选择器 |
| 限制 | 每个消息推送不超过 20 条/分钟；Markdown 不超过 4096 字节 | 每应用按账号和成员限频；支持重复消息检查 | 必须按轮次聚合，避免每个触发项发一条 |
| @能力 | text/markdown 支持成员 ID 或手机号 @；markdown_v2 不支持 | 由接收范围控制 | 一期不默认 @全体，避免误触达和配置复杂度 |
| 安全 | 官方明确要求保护 webhook，泄露后可被滥发 | 需要管理 access_token、应用权限和可见范围 | webhook 按密文凭据处理，不能回显或进入日志 |
| 失败反馈 | webhook 返回 HTTP/JSON 结果，可判定 `errcode` | 返回 `errcode`、无效接收人等 | 解析 HTTP 状态和 JSON `errcode`，失败写通知原因 |

竞品的核心体验是“配置简单、消息到群、内容可读、失败有反馈”。IIMS 的差异点应放在项目级隔离、告警抑制、告警状态闭环和与巡检报告的链接，而不是复制企业微信的通讯录与应用管理。

## 3. 产品方案

### 3.1 项目设置

在项目详情页新增“企业微信告警通知”卡片，放在飞书回调和 SMTP 卡片附近，沿用现有密文配置交互：

1. 状态：未设置、已设置、密钥不可读、密文无法解密。
2. 输入：企微消息推送 webhook，使用密码输入框，保存后不回显。
3. 操作：保存、清空、发送测试通知。
4. 权限：状态对有项目查看权限的用户可见；保存、清空、测试要求 `EDIT_PROJECT`。
5. 保存空值表示不修改；勾选清空才清空，和飞书 webhook 保持一致。
6. URL 校验只接受 HTTPS、`qyapi.weixin.qq.com` 主机、`/cgi-bin/webhook/send` 路径和非空 `key` 查询参数；不接受任意外部 URL，避免把配置项变成 SSRF 入口。

测试消息使用固定文本，包含项目名和“如果看到这条，说明企业微信回调可用”，测试失败在页面 200 重渲染为中文原因，不抛 500。

### 3.2 告警触发口径

- 触发范围：`alert_engine.process_alerts_for_run` 中新产生且未被 12 小时抑制的阈值告警。
- 一次项目巡检轮次最多发送一条企微消息，消息包含本轮该项目所有新告警；同一轮没有新告警则不发。
- 被抑制的告警不进入企微消息；告警恢复通知、按成员 @、按告警规则单独选择渠道列入后续版本。
- 企微和现有邮件并行，任一通道成功都可以把 `alert_records.notified` 记为真；`notify_channel` 使用逗号分隔的 `email`、`wecom`，失败原因合并到 `notify_error` 并截断 500 字符。
- 企微发送失败不回滚告警记录，不改变告警级别，不影响巡检轮次；只记录结构化日志和通知错误。
- 一期不自动重试企微请求，避免超时后重试造成重复消息；用户可使用测试按钮重发。请求超时建议 5 秒。

### 3.3 消息格式

使用企业微信 `markdown` 消息，不使用 `markdown_v2`，以保留颜色和后续 @能力。推荐结构：

```text
<font color="warning">IIMS 告警 · 严重</font>
**项目**：订单中心
**对象**：10.0.0.8
**指标**：CPU 使用率
**当前值**：96%
**阈值**：90%
**发生时间**：2026-11-27 10:15:02+08:00
**本轮新增**：3 条
[查看告警详情](https://iims.example/projects/order/alerts/123)
```

- 混合级别时标题取最高级别：`critical` 高于 `warning`。
- 明细最多展示 10 条，其余显示“还有 N 条，请进入告警页查看”。
- 发送前按 UTF-8 字节数截断，保留 3800 字节以内的安全余量；对象名、指标名和项目名需做 Markdown 特殊字符转义。
- 不在消息中输出密码、webhook、密文、SSH 信息或数据库连接串。

## 4. 技术设计

### 4.1 数据与密钥

新增迁移 `0039`：

```sql
ALTER TABLE project ADD COLUMN wecom_webhook_enc TEXT NOT NULL DEFAULT '';
```

同步修改：

- `Project` 模型增加 `wecom_webhook_enc`，`repr=False`，旧快照缺列时回落空串。
- `dao.projects` 增加 `WECOM_WEBHOOK_RECORD_ID = "wecom_webhook"`、`set_wecom_webhook_enc`、`wecom_webhook_enc`。
- 使用现有 `secretstore.encrypt_secret/decrypt_or_reason`，AAD 绑定项目 slug；主密钥不可读时拒绝写入非空密文。
- 配置包导出/导入增加 `wecom_webhook`：只有加密包且 `include_secrets=true` 才携带明文到导出加密层；不含凭据的包不得清空本地企微配置，沿用飞书语义。
- 项目删除、密钥轮换和审计脱敏沿用飞书/SMTP 现有路径。

### 4.2 发送适配器

新增 `iims_server/wecom_notify.py`，保持协议和业务策略分层：

- `validate_wecom_webhook(url) -> list[str]`：HTTPS、域名、路径、key、空白校验。
- `build_alert_markdown(project_name, alerts, report_url) -> str`：纯函数，负责级别、字段、排序、数量上限和字节截断。
- `send_wecom_webhook(url, content, *, timeout=5.0) -> None`：POST `{"msgtype":"markdown","markdown":{"content":...}}`；HTTP 非 2xx、JSON 非对象、`errcode != 0` 均抛受控的 `WecomError`，错误文案不得包含完整 URL 或 key。
- 发送函数接受注入的 HTTP sender 或 `requests.post` monkeypatch，测试不得访问真实企业微信。

告警编排建议从 `alert_engine.process_alerts_for_run` 中抽出一个项目级发送步骤：先完成现有逐项判定和告警记录，再对本轮新告警构建一条企微消息；邮件的现有重试和格式保持不变。不要把企微接到 `notify.run_completed`，避免轮次异常通知与阈值告警重复发两条。

### 4.3 页面、路由和审计

在 `web/routes_projects.py` 增加：

- `POST /projects/{project_id}/wecom-webhook`：保存/清空，依赖 `EDIT_PROJECT` + CSRF。
- `POST /projects/{project_id}/wecom-webhook/test`：测试发送，依赖 `EDIT_PROJECT` + CSRF。

审计动作增加：

- `set_project_wecom_webhook`：detail 只记 `state=set|cleared`。
- `test_wecom_webhook`：detail 只记 `state=ok|failed`，不记 URL、key、密文或错误原文中的凭据。

同时更新审计动作标签和 `tests/test_server_audit_secrets.py` 的 detail 键白名单。

## 5. 验收标准

### P0

1. 项目管理员可以保存、清空和测试企微 webhook；viewer/operator 只能看到状态，不能看到表单和操作按钮。
2. 数据库中保存的是密文，页面 HTML、`repr(Project)`、审计、日志和错误提示不出现 webhook 明文或 `key`。
3. URL 校验拒绝 HTTP、错误域名、错误路径、缺 key、空白和过长输入。
4. 新告警按项目和轮次最多发一条企微 Markdown；多条告警能聚合，超长内容会截断且不破坏 JSON。
5. 企业微信返回 `errcode != 0`、HTTP 错误、网络异常和超时都能被捕获；告警记录仍然落库，巡检不失败。
6. 企微成功时 `notify_channel` 含 `wecom`；邮件和企微同时成功时含 `email,wecom`；两者均失败时 `notified=0` 且 `notify_error` 可读。
7. 已有飞书通知、SMTP 通知、告警抑制、告警状态流转和报告重建测试保持通过。

### P1

- 模板卡片消息：显示告警摘要、查看详情按钮、确认/处理按钮（需 CSRF/登录态设计，不能把 webhook 当作写接口）。
- 企业微信应用消息：配置企业 ID/应用 Secret/agentid 和成员/部门/标签，支持定向接收与重复消息检查。
- 恢复通知、通知渠道按规则选择、通知历史与重试队列。

## 6. 风险与取舍

- 群机器人 webhook 是“持有密钥即可发消息”的能力，不能证明消息来自某个 IIMS 用户；因此一期只做告警推送，不把它当作确认/处理告警的认证入口。
- 企微 20 条/分钟限制决定了一期必须批量聚合；未来若需要逐告警交互，应引入队列、限流和幂等键。
- webhook 失效、机器人被移出群、群被解散时只能依赖测试按钮和发送错误反馈发现；可在后续自检中增加企微通道健康状态，但不应在本期阻塞巡检。
