# 服务端自监控（谁来巡检巡检系统）设计（规格）

- 状态：设计稿（随本提交实现）
- 版本：v1.2 候选
- 日期：2026-11-13
- 来源：[v1.2 路线图规划](../_archive/2026-12-21-process/plans/2026-11-13-v1.2-roadmap-planning.md) §2.3（决策 D1 本稿拍板）

## 1. 背景（现状事实）

- 调度 / 执行异常只进运行日志（`docs/designs/2026-11-08-logging-design.md`）；Docker
  healthcheck 只探 HTTP 进程存活（`docker-compose.yml` healthcheck → `/healthz`）。
- 一批**运维事实已经落在库里、只在页面被动可见，没有人主动收通知**：
  - 定时采集失败：`project.schedule_last_ok=0` + `schedule_last_error`（采集设计既有列）；
  - 定时巡检失败：`project.inspect_last_error`；
  - 周报发送失败：`project.weekly_report_last_error`（迁移 0026）；
  - 保留清理失败：`retention.py:171` 单表失败只 `logger.exception`（`_retention_tick` 整体兜底）；
  - 告警邮件投递失败：`alert_records.notify_error`（`alert_engine.py:698` 已落库）。

## 2. 目标

1. 每项「库里已有、无人消费」的系统级异常事实 → **主动推一条飞书消息**（复用
   `core.share.send_feishu_webhook`），同问题抑制窗口 12h 内只报一次。
2. 保留清理失败从"只进日志"升级为"落库可见 + 主动推送"（成功清空）。
3. CLI `iims-server self-check`：打印全部检查项状态 + 退出码（0 健康 / 1 有异常），
   供部署脚本 / cron 做外部监督的补充门禁。

## 3. 结构性盲区（如实声明，非本期范围）

**APScheduler 线程整体死亡时，自检 job 与采集 job 一起停**——本设计不解决"调度器死了"
本身（那是外部监督的事：Docker healthcheck 只能证明 HTTP 活着，调度器活性监督需要
进程外看门狗，另行立项）。本期自检覆盖的是**调度器活着但子系统异常**的场景。
"tick 心跳超期"检查因此刻意不做：它的通知者（自检 job）与被检者（tick）同生共死，
是永远叫不醒自己的闹钟。

## 4. D1 拍板：通知通道 = 环境变量先行

`IIMS_SELF_NOTIFY_WEBHOOK`（飞书群自定义机器人 webhook，复用项目 webhook 同一发送实现）。

- **为什么不先做 admin 全局配置页**：webhook/SMTP 密文都是**项目级**（AAD 绑 slug），
  全局凭据需要先解决"系统级密钥的存储与 AAD 语义"——值得单独设计（v1.3）。环境变量
  零迁移、compose 一行、运维已习惯（`IIMS_BASE_URL` 同款模式）。
- **未配置时**：`run_self_check` 只把 findings 写进 `system_health`（状态可查、CLI 可见），
  不通知——降级为纯记录，绝不抛错。

## 5. 数据模型（迁移 0028）

```sql
CREATE TABLE IF NOT EXISTS system_health (
    key         TEXT PRIMARY KEY,     -- 检查项键（collect_fail:<slug> / retention_error / …）
    value_text  TEXT NOT NULL DEFAULT '',   -- 最近一次的异常摘要（中文，供页面/CLI 展示）
    value_at    TEXT NOT NULL DEFAULT '',   -- 最近一次该状态被观察到的时间
    notified_at TEXT NOT NULL DEFAULT ''    -- 最近一次该键通知实际发出的时间（抑制窗口依据）
);
```

**非追加型**（每键一行 upsert）：**不登记** `retention._TABLES`；与 `cmdb_asset` 同一理由
（状态表不是历史表，历史诉求由运行日志与 `audit_log` 承载）。

## 6. 检查项（唯一登记表 = `self_check._CHECKS` 的语义，实现即文档）

| 键前缀 | 数据源 | 触发条件 | 窗口 |
| --- | --- | --- | --- |
| `collect_fail:<slug>` | `project.schedule_last_ok / schedule_last_run_at` | 项目启用调度 ∧ 最近一轮采集 ok=0 | last_run 在 25h 内 |
| `inspect_fail:<slug>` | `project.inspect_last_error / inspect_last_run_at` | `inspect_last_error` 非空 | last_run 在 25h 内 |
| `weekly_fail:<slug>` | `project.weekly_report_last_error / weekly_report_last_run_at` | error 非空（D2：不重试，所以要可见） | last_run 在 7d 内 |
| `retention_error` | `system_health['retention_error']`（`_retention_tick` 写入，成功清空） | value_text 非空 | — |
| `alert_email_error` | `alert_records.notify_error` | 近 24h 投递失败计数 > 0 | 24h |

25h = 采集是每日任务，跨过一天的最大间隔 + 1h 余量。

## 7. 模块改动与数据流

数据流：`scheduler self-check-tick`（interval 300s）→ `self_check.run_self_check`（worker
自开连接，`internal_scope()` 读全部项目）→ `collect_findings`（纯读）→ 抑制检查
（`notified_at` 12h）→ `send_feishu_webhook(env webhook, 中文摘要)` → upsert `system_health`。

| # | 文件 | 改动 |
| --- | --- | --- |
| 1 | `migrations.py` | 迁移 0028（§5） |
| 2 | `iims_server/self_check.py`（新） | `SelfCheckFinding`（dataclass：key/message）+ `collect_findings`（纯函数，只读）+ `run_self_check`（组装 + 抑制 + 通知 + 落库，全兜底不抛） |
| 3 | `scheduler.py` | `_retention_tick` 失败写 `system_health['retention_error']` / 成功清空；新增第 4 个 job `self-check-tick`（interval 300s，幂等注册） |
| 4 | `iims_server/cli.py` | `self-check` 子命令（打印 findings + 退出码；`--notify` 发一条测试消息验证 webhook） |
| 5 | `tests/test_server_scope.py` | `INTERNAL_ALLOWED` 增补 `iims_server/self_check.py`（调度器路径，无"当前用户"） |
| 6 | `tests/test_server_scheduler.py` | job 数量守卫 3 → 4 |
| 7 | `AGENTS.md` | §4.4 自监控行挂号 |

## 8. 口径

- **只报忧**：findings 为空零消息、零落库噪音；与轮次异常通知同一条口径哲学。
- **抑制**：per key 12h（与告警引擎 `DEFAULT_SUPPRESS_HOURS` 同默认），依据
  `notified_at`——发送失败**不写** `notified_at`（与 `alert_records` 的 F-04 同款：
  持续故障 + 一次发送失败不该导致长时间静默）。
- **消息文案**：中文、可操作（含项目名与下一步入口，如「监控页 → 定时任务卡」）。
- **自监控不写审计**：无操作者（定时轮次同一例外口径）。

## 9. 验收标准（AC）

- **AC1** `collect_findings` 边界表：采集失败/成功、窗口外、巡检 error、周报 error、
  retention_error、告警邮件失败计数——各自正确产出 / 不产出 finding。
- **AC2** 抑制：同 key 12h 内第二轮不重发（`notified_at` 更新）；发送失败不写
  `notified_at`（下一轮重试）。
- **AC3** webhook 未配置：只落库不通知，不抛错。
- **AC4** `_retention_tick` 失败 → `retention_error` 落库；成功 → 清空。
- **AC5** CLI：健康时退出 0、打印"全部检查项正常"；异常时退出 1、逐行中文；
  `--notify` 发送测试消息（假 send 捕获）。
- **AC6** job 守卫 4 个；INTERNAL 白名单测试绿。
- **AC7** 全量离线测试通过。

## 10. 测试策略（全部离线）

新增 `tests/test_server_self_check.py`：findings 纯函数边界表（AC1）、`run_self_check`
抑制与未配置降级（AC2/AC3，假 send 捕获）、retention 写入/清空（AC4）、CLI（AC5，
capsys + 假 send）；`test_server_scheduler.py` job 守卫同步（AC6）。

## 11. 刻意不做

- 不做调度器活性心跳检查（§3 盲区：闹钟叫不醒自己）。
- 不做 SMTP 主动探活（发真邮件吵；C5 已从投递结果侧覆盖"SMTP 失效"）。
- 不做 admin 全局通知配置页（§4，v1.3 单独设计）。
- `system_health` 不进趋势、不上 `/site`、不做历史曲线（状态表，不是历史表）。
