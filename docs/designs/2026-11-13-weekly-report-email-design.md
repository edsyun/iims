# 周报定时邮件（自动生成 + SMTP 附件发送）设计（规格）

- 状态：设计稿（随本提交实现）
- 版本：v1.2 候选
- 日期：2026-11-13
- 来源：v1.2 路线图规划（`../_archive/2026-12-21-process/plans/2026-11-13-v1.2-roadmap-planning.md`） §2.2（决策 D2 已按推荐拍板）

## 1. 背景（现状事实）

- 周报只有页面手动入口：导出 / 预览（`web/routes_monitoring_reports.py:462,521`），
  调度器只有采集 tick 与保留清理两个 job（`scheduler.py:614,628`），`scheduler.py` /
  `notify.py` / `email_notify.py` grep `weekly` 零命中。
- 装配与渲染已是纯函数：`weekly_report.build_weekly_report(scope, conn, project, *, window)`
  （`weekly_report.py:202`，窗口缺省 = **上一个完整自然周**，`resolve_week` `:63-82`）+
  `reporter/xlsx_weekly.render_weekly_workbook(report) -> bytes`（`xlsx_weekly.py:92`，
  模板随包分发，缺失抛中文 `WeeklyReportUnavailable`）。
- SMTP 已有项目级配置与解密：`email_notify.load_smtp_config(slug, *, conn,
  require_recipients=True) -> (config|None, reason)`（`email_notify.py:75`，不抛异常）；
  `_send_via_smtp`（`:233`）当前 `MIMEMultipart("alternative")` 纯文本，**无附件能力**。
- `project` 表已有 schedule / inspect / smtp 三组列，**无 weekly 列**（migrations grep 零命中）。

## 2. 目标

1. 项目可配置「每周 X 上午 HH:MM 自动把上一个完整自然周的 Excel 周报发到 SMTP 收件人」。
2. 发送失败**只记 `weekly_report_last_error`，不重试**（D2：周报是订阅类，不适用
   「只报忧」；失败原因在监控页可见，下周再试）——且**绝不影响巡检**（tick 全兜底）。
3. 附件直接复用既有装配/渲染纯函数；收件人复用项目 SMTP 配置（同一份收件人清单）。

## 3. 非目标

- 不做全局（admin 级）周报配置；不做逐项目多份周报计划（一个项目一份）。
- 不新增收件人字段——周报收件人 = SMTP 配置的收件人（`smtp_recipients`，ADR：两份
  收件人清单必然漂移，先共用；确需分流再立项）。
- 不做周报 Web 页面/趋势区展示（导出/预览页已有）。
- 桌面端不动（周报是服务端能力）。

## 4. 数据模型（迁移 0026，纯 ALTER，无数据回填）

```sql
ALTER TABLE project ADD COLUMN weekly_report_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN weekly_report_day INTEGER NOT NULL DEFAULT 1;   -- ISO weekday，1=周一
ALTER TABLE project ADD COLUMN weekly_report_time TEXT NOT NULL DEFAULT '08:00';
ALTER TABLE project ADD COLUMN weekly_report_last_run_at TEXT NOT NULL DEFAULT '';
ALTER TABLE project ADD COLUMN weekly_report_last_error TEXT NOT NULL DEFAULT '';
```

**last-run 刻意独立**（AGENTS §4.4 教训：共用一列会串台——采集/巡检/周报三份 last-run
互不覆盖）。`day` 用 ISO weekday（1-7），不用 cron 的 0-6（0/7 双义是经典误配源）。

## 5. 模块改动与数据流

数据流：`scheduler._weekly_report_tick`（60s tick）→ `due_weekly_reports(rows, now)`
纯函数（ISO weekday + HH:MM 窗口 + 同日判重）→ 逐项目：worker 自开连接（照
`run_due` 的 `conn_factory` 模式）→ `resolve_week(None)` → `build_weekly_report` →
`render_weekly_workbook` → `send_weekly_report_email`（附件）→
`projects_dao.set_weekly_report_state(run_at, error)`。

| # | 文件 | 改动 |
| --- | --- | --- |
| 1 | `migrations.py` | 迁移 0026（§4 五列） |
| 2 | `dao/projects.py` | `set_weekly_report_config`（day 1-7 / time `SCHEDULE_TIME_RE` 校验，坏值中文 `ValueError`）、`list_weekly_report_schedules`（只返回项目启用 ∧ 周报启用的行）、`set_weekly_report_state(run_at, error)`、`weekly_report_view`（页面展示 dict） |
| 3 | `scheduler.py` | 第三个 job `weekly-report-tick`（interval `TICK_SECONDS`，`max_instances=1, coalesce=True`，幂等注册照既有两例）；`due_weekly_reports` 纯函数（**窗口 `(scheduled-GRACE, scheduled]`** 与 `due_projects` 同款，GRACE 10 分钟）；`run_weekly_reports` 逐项目 try/except 全兜底，**成功也写 `run_at`、失败写 `error`**（set_inspect_state 口径） |
| 4 | `email_notify.py` | `_send_via_smtp` 加 `attachment: tuple[str, bytes] \| None = None`：有附件时外层 `MIMEMultipart("mixed")` 包住原 alternative 部件 + `MIMEApplication`（RFC 2231 编码中文文件名）——**无附件路径逐字节不变**；新增 `send_weekly_report_email(slug, *, conn, filename, content, window_label) -> EmailNotifyOutcome`（复用 `load_smtp_config`，失败返回 outcome 绝不抛出） |
| 5 | `web/routes_monitoring_forms.py` | `POST /projects/{project_id}/weekly-report/schedule`（`EDIT_PROJECT` + `check_csrf`）：day/time 路由层先校验（坏值 `_list_page(error=中文)` 不落库，照 `save_schedule` 模板），成功审计 `set_weekly_report_schedule`（只记结构事实）+ 回跳 `?weekly=ok` |
| 6 | `web/routes_monitoring_views.py` | 监控页上下文加 `weekly=weekly_report_view(...)` |
| 7 | `web/templates/project_monitoring.html` | 「周巡检报告」卡片内加配置表单（启用 / 星期 select / 时刻 input，顶层表单、`csrf_token` 从上下文直取）+ 上次发送行（时间 / 失败原因） |

## 6. 口径

- **窗口**：周一 08:00 发送时 `resolve_week(None)` 恰好解析为「刚结束的完整自然周」
  （周一 00:00 → 下周一 00:00，左闭右开）——发送时刻与窗口口径天然对齐，不传自定义窗口。
- **判重**：`weekly_report_last_run_at` 的**日期部分 == 今天**则跳过（同一时刻窗口内
  tick 多次只发一封；服务器停机错过窗口 → 本周不发，下周恢复，**不补发**——与
  「定时任务跳过不补跑」的既有口径一致）。
- **失败语义**（D2）：`run_at` 在尝试后**总是写入**（含失败），`error` 只在失败时非空；
  失败不重试、不补发——订阅类邮件静默丢一周可接受，错误在监控页可见。
- **审计**：配置修改写 `audit_log`（`set_weekly_report_schedule`，detail 只含 enabled/day/time）。
  自动发送**不写审计**（与定时轮次同理：没有操作者；发送结果在 `weekly_report_last_*` 可查）。

## 7. 权限

| 动作 | 能力 |
| --- | --- |
| 查看（监控页表单 + 上次发送行） | 页面本身 `VIEW_REPORTS` |
| 保存配置 | `EDIT_PROJECT`（`_REQUIRE_EDIT` + `check_csrf`） |

## 8. 验收标准（AC）

- **AC1** DAO 往返：保存 1/08:30 → 读取一致；day=0/day=8/坏时刻 → 中文 ValueError，库不变。
- **AC2** `due_weekly_reports` 纯函数：对的日子 + 窗口内 → due；同日已跑不 due；
  日子不对不 due；窗口外（过早/过晚 >GRACE）不 due。
- **AC3** tick 集成（monkeypatch 发送）：到期项目发送一次，`last_run` 写入、`error` 空；
  第二次 tick 同日**不再发送**。
- **AC4** 发送失败：`last_run` 仍写入、`error` 含中文原因；不抛出、不影响其它项目。
- **AC5** 附件：捕获 SMTP 消息为 `multipart/mixed`，含 alternative 正文 +
  附件部件（文件名 RFC 2231 编码可还原）；**无附件路径**（告警邮件）消息结构不变。
- **AC6** `send_weekly_report_email`：无 SMTP 配置 → `(sent=False, reason)` 中文；
  SMTP 异常 → outcome 不抛。
- **AC7** 路由：viewer POST → 404；admin 非法输入 → 200 渲染中文错误 + 库不变；
  合法保存 → 审计一行 + 回跳监控页；缺 CSRF → 400。
- **AC8** 监控页：can_edit 渲染表单（csrf 非空）+ 上次发送行；viewer 只读。
- **AC9** 全量离线测试通过；零新阈值（本功能不涉及 `DEFAULT_THRESHOLDS`）。

## 9. 测试策略（全部离线）

新增 `tests/test_server_weekly_email.py`：DAO 往返与校验（AC1）、`due_weekly_reports`
边界表（AC2）、`run_weekly_reports` 集成（AC3/AC4，monkeypatch
`email_notify.send_weekly_report_email`）、`_send_via_smtp` 附件结构（AC5，假 `smtplib`
捕获 `as_string()`）、`send_weekly_report_email` 失败分支（AC6）、路由/页面（AC7/AC8，
复用 `server_project` / `server_conn` 夹具）。

## 10. 风险与应对

| 风险 | 应对 |
| --- | --- |
| SMTP 密码解不开 / 收件人空 | `load_smtp_config` 的既有失败分支原样进 `error`，监控页可见 |
| 模板缺失 / openpyxl 未装 | `WeeklyReportUnavailable` 被 `_send_one` 兜底进 `error`，中文文案 |
| tick 频率（60s）白跑 | 判重先查 `last_run` 日期 + 窗口判等，白跑成本 = 一次轻量 SELECT |
| 服务器时钟漂移 | 窗口 10 分钟 + 同日判重双保险；与既有调度同一时区口径（本地时区） |

## 11. 刻意不做

- 不补发错过的窗口（与「服务器在预定时刻没运行就跳过那一次」同口径）。
- 不给周报单独的收件人清单（§3 ADR）。
- 不把周报发送接进 `notify.py` 的轮次异常链路（两条独立通道，互不知晓）。
