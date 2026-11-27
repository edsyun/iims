# 调研发现

## 仓库现状

- 告警引擎 `alert_engine.process_alerts_for_run` 负责检测、12 小时抑制、写入 `alert_record`，并直接调用 `email_notify.send_threshold_alert_email`；通知通道失败不能影响巡检结果。
- 轮次异常通知 `notify.run_completed` 已有飞书 + SMTP 双通道，按项目配置，连续失败 3 次升级，3 小时抑制，只推最新失败轮次；`project_notify.send_project_notice` 是可复用的双通道公共发送层。
- 飞书 Webhook 存在项目表 `project.feishu_webhook_enc`，使用主密钥加密、slug 绑定 AAD，页面不回显明文；发送实现位于 `core.share.send_feishu_webhook`，当前只发送文本消息。
- SMTP 配置位于项目表的 6 个字段，密码密文存储，已有配置/测试发送/失败降级/重试约定。
- 项目设置页已有飞书 Webhook 与 SMTP 配置入口；告警规则页只配置阈值，不配置通知渠道。告警通知目前的“已通知”是一个布尔结果，尚未按通道记录投递详情。
- 数据库迁移统一追加在 `iims_server/migrations.py`；敏感字段必须加密，测试禁止真实网络、真实 webhook 或真实数据库。

## 企业微信能力

- 官方文档：`https://developer.work.weixin.qq.com/document/path/91770`，标题为“消息推送配置说明”，页面标注最后更新 2025/08/07。
- 消息推送（原“群机器人”）使用创建后生成的专属 webhook URL（示例为 `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...`），官方明确要求保护 webhook，避免泄露后被滥发垃圾消息。
- 支持八类消息：`text`、`markdown`、`markdown_v2`、`image`、`news`、`file`、`voice`、`template_card`。普通 markdown 内容上限 4096 字节；text 上限 2048 字节；markdown_v2 不支持字体颜色和 @ 群成员。
- text/markdown 支持 `mentioned_list` 或 `mentioned_mobile_list` 的成员 @，但一期不掌握企业微信成员目录时不应默认做成员级 @；可保留后续扩展点。
- 官方限制：每个消息推送发送消息不超过 20 条/分钟；文件/语音需额外上传 `media_id`，且 media_id 仅 3 天有效，一期告警不需要附件。
- 官方应用消息接口（`https://developer.work.weixin.qq.com/document/path/90236`）需要 `access_token`、`agentid` 与 `touser/toparty/totag`，支持重复消息检查；频率按应用和成员限制，适合定向成员通知，不适合作为当前项目的低成本群 webhook 首版。

## 方案边界

- 一期只接入企业微信“消息推送/群机器人 webhook”，不接企业自建应用、通讯录同步、成员选择器和回执查询。
- 一期按项目配置一个企微 webhook，告警引擎按项目聚合一条 Markdown 告警摘要，避免按告警项逐条发送而撞上 20 条/分钟限制。
- 企业微信 webhook 密文沿用飞书/SMTP 的项目级密文模式：新增 `project.wecom_webhook_enc`，AAD 绑定项目 slug；页面、日志、审计和普通导出包不出现明文。
- 企微发送失败只影响通知结果，不影响告警记录、巡检轮次或页面；失败原因进入已有 `notify_error`/日志，绝不记录 URL、key 或请求密文。

## 方案决策

- 一期只做群机器人 webhook + 项目详情页配置/测试；应用消息、通讯录、成员 @ 和模板卡片放到 P1。
- 告警引擎先落库再发送企微批次，保留现有邮件重试和告警抑制；企微不自动重试，避免超时重发造成重复消息。
- 新增迁移编号使用 0039，沿用项目密文 AAD、审计动作和配置包语义。

