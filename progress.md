# 进度记录

## 2026-11-27

- 已创建规划文件。
- 已读取告警、通知、项目配置实现：现有飞书/SMTP 公共层、加密边界与告警引擎接入点已确认。
- 已核对企业微信官方消息推送与应用消息文档：群 webhook 支持 Markdown/模板卡片，Markdown 上限 4096 字节，单 webhook 20 条/分钟；应用消息需要 token、agentid 与接收人范围。
- 已完成产品和技术方案：一期选择企微群机器人 webhook，项目级密文配置，按项目/轮次聚合 Markdown，企微失败不阻断告警。
- 已创建设计文档 `docs/designs/2026-11-27-wecom-alert-notification-design.md`。
- 已创建可直接交给研发代理的执行提示词 `docs/prompts/2026-11-27-wecom-alert-notification-prompt.md`。
- 已实现 `iims_server/wecom_notify.py`：URL 白名单、Markdown 聚合/字节限制、HTTP/JSON/errcode 错误收敛。
- 已完成迁移 0039、项目模型/DAO/密文解密、项目详情页配置/清空/测试路由与审计动作。
- 已接入告警引擎：本轮未抑制告警聚合为一条企微消息，成功/失败结果写入 `alert_records`，不阻断巡检。
- 已让配置包导入导出支持 `wecom_webhook`，无凭据包不会清空本地配置。
- 兼容旧版配置包：缺少 `wecom_webhook` 键时覆盖导入保留本地企微配置；显式带键才按包内容处理。
- 验证：企微协议测试 6 passed；相关回归 75 passed, 2 skipped；全量服务端测试 2829 passed, 158 skipped。
