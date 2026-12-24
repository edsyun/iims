# HTTPS 证书到期接入主动告警与时序 设计（规格）

- 状态：**已实现**（2026-11-13 合入提交 `28919e51`；本稿保留为口径规格，实现清单见文末「实施记录」）
- 版本：v1.2 候选
- 日期：2026-11-13
- 来源：v1.2 路线图规划（`../_archive/2026-12-21-process/plans/2026-11-13-v1.2-roadmap-planning.md`） 近期档第一条

---

## 1. 背景（现状事实，均已核实）

**数据已在手**：
- 证书采集是 `check_target` 的第 5 步，**无条件执行**——`verify=False` 也解 notAfter
  （`iims/core/checkers.py:103-137`），链路通模式（`expected_status=0`）照样填充
  （`:320-328`；链路通下过期只记 messages 不改 verdict，`:329-336`）；
- 三字段落库：`TargetCheck.cert_not_after / cert_days_left / cert_expired`
  （`iims/core/models.py:156-158`）→ `executor._result_row` 写 `item_result.detail_json`
  （`executor.py:1131-1143`）→ 报告展示「证书到期日期/剩余天数」（`iims/core/report.py`）。

**差的最后一公里**：
- 告警引擎不接 HTTP：`process_alerts_for_run`（`iims_server/alert_engine.py:581-717`）
  入参只有 hosts / db_report / flink / rocketmq / k8s 五路内存对象，`item_result` 零引用——
  证书临期只在报告里被动可见，**没有人收到邮件**；
- `dao/alert_rules.DEFAULT_THRESHOLDS`（`:72-117`）与 `METRIC_LABELS`（`:120-143`）无证书条目；
- 时序侧 `timeseries.py` 只有五个 scope（host / db_instance / flink_link / rocketmq_cluster /
  k8s_cluster），无 HTTP 目标；
- core 侧已有展示口径：`CERT_WARN_DAYS = 7`（`iims/core/config.py:131`，报告 ≤7 天黄标、
  过期 fail）。

## 2. 目标

1. 每轮巡检后，对每个 HTTPS 检查项的 `cert_days_left` 做阈值检测：
   **≤30 天 warning、≤7 天 critical**（同指标只报最高级），复用既有
   「抑制判定 → 每 trigger 一封 A6 阈值邮件 → `alert_records` 落库」流水线，零新通知代码。
2. `cert_days_left` 写进 `metric_timeseries`（scope=`http_target`），从上线当天开始积累曲线历史。
3. 阈值默认档登记进**唯一来源** `dao/alert_rules.DEFAULT_THRESHOLDS`；
   critical 档**派生**自 `CERT_WARN_DAYS`，报告黄标线与告警红线共用同一个 7，字面量不写两遍。
4. 告警列表页 / 详情页 / 邮件文案自动获得中文展示（走 `METRIC_LABELS` 与 `_format_alert_value`
   两个既有登记点，模板零改动）。

## 3. 非目标

- **趋势页 UI 不动**：`http_target` 不进 `_SCOPE_METRICS`（`routes_alert_pages.py:119-125`）。
  本期只写数据（曲线历史从上线开始积累），展示另行小迭代。
- **规则设置页不展示证书档**：照 Flink/K8s/RocketMQ「登记但页面不展示」的既有先例；
  `_RULE_METRICS` 闭集合（`routes_alert_pages.py:271-274`）不变。
- 不改 core 采集逻辑（cert 采集已无条件执行）、不改链路通 verdict 口径、
  不改抑制窗口（12h）与邮件模板结构。
- 不新增「已过期」独立指标（≤0 天自然落 critical 档）。

## 4. 口径与阈值（唯一来源登记表）

| 项 | 值 | 唯一来源 / 先例 |
| --- | --- | --- |
| 指标名 | `cert_days_left` | 与 `TargetCheck` 字段同名（照 `slow_sql_count` 先例） |
| warning | `30.0` | `dao/alert_rules.DEFAULT_THRESHOLDS` 新档（新数字，仅此一处） |
| critical | `float(config.CERT_WARN_DAYS)`（=7） | **派生登记**，照 Flink/K8s/RocketMQ「派生、字面量只写一份」先例（`alert_rules.py:88-116`） |
| 方向 | lower-is-worse：`value <= threshold` 触发 | `alert_engine.py:197` `_FLINK_LOWER_IS_WORSE` / `:461-484` 的 `flink_binlog_days_left` 先例 |
| 缺档语义 | `get_threshold_or_none`，缺档整档跳过 | `alert_rules.py:412-429`。**不许用 `get_threshold`**：lower-is-worse 下 80.0 兜底 = 「80 天内全部 critical」，不是任何人的决定 |
| 校验上限 | `METRIC_MAX_THRESHOLDS["cert_days_left"] = 3650.0` | `alert_rules.py:147`（秒数类上限先例；防 `set_rules` 写入无意义值） |
| 邮件数值文案 | `f"{value:.1f} 天"` | `_format_alert_value`（`alert_engine.py:164-182`）加分支，与 `flink_binlog_days_left` 同款 |
| 中文名 | `METRIC_LABELS["cert_days_left"] = "证书剩余天数（天，低于阈值告警）"` | `alert_rules.py:120-143`；邮件（`_family_item_label`，`alert_engine.py:216`）与列表/详情模板都先查这里 |
| 负值文案 | `cert_days_left < 0` → 「已过期 N 天」（不是 "-3.0 天"） | `_format_alert_value` 分支（2026-11-13 评审 R3） |

## 5. 模块改动清单（数据流）

数据流：`check_target`（cert 已填充）→ `_worker` 内存 `TargetCheck`（`result.http.checks`，
`InspectionReport.checks` 见 `iims/core/models.py:167-173`）→ `check_http_cert_alerts` →
`AlertTrigger` → 抑制判定（project+ip+metric+level，12h）→ A6 邮件 + `alert_records`；
同时 → `timeseries._http_records` → `metric_timeseries`。

| # | 文件 | 改动 |
| --- | --- | --- |
| 1 | `iims_server/alert_engine.py` | 新增 `check_http_cert_alerts(scope, conn, project_id, http_results)`：遍历 `TargetCheck`——① **仅当「证书过期 ∧ verdict=fail」跳过**（2026-11-13 评审 R1 拍板的外科式跳过：非链路模式下过期必然置 fail，该现象轮次异常通知已负责——同一现象不双发，F-01；其余 fail 目标（如 HTTP 500）的证书**照常检测**——故障与临期是两个现象）；② `cert_days_left` 为 None 或非 float 跳过（拿不到不检测，§4 第 3 条）；③ `get_threshold_or_none` 读档，`value <= threshold` 先判 critical 再判 warning（只报最高级）；④ `AlertTrigger.ip = item.target.name`（照 Flink 链路名先例 `:436`）。`process_alerts_for_run` 签名加 `http_results: Sequence \| None = None`（`:581-590`）、`:614` 后归一 list、`checked` 计数加 `len(http_results)`（`:619-622`）、`:640` 后加一行 `extend` |
| 2 | `iims_server/executor.py` | 两处调用点各加一个实参（带 None 守卫，2026-11-13 评审 R4：假引擎可能不填 http）：`http_results=(result.http.checks if result.http is not None else None)`——告警 `:393-397` 与时序 `:408-412` 同 |
| 3 | `iims_server/timeseries.py` | 新增 `_http_records(http_results)`：scope=`http_target`、`scope_id=item.target.name`（对象标识取舍见 §6），只有 float 写入、None 跳过；`collect_and_store_timeseries` 签名加 `http_results: list \| None = None`（`:279-289`，`hosts`/`db_report` 必填参数不动） |
| 4 | `iims_server/dao/alert_rules.py` | `DEFAULT_THRESHOLDS` 加 `cert_days_left` 两档（critical 派生需模块顶部 `from iims.core import config`——server 复用 core 是既有方向，无 Qt 边界问题）；`METRIC_LABELS`、`METRIC_MAX_THRESHOLDS` 各加一条 |
| 5 | `iims_server/email_notify.py` | **无改动**（`send_threshold_alert_email:614` 全参数通用，标签经 `_family_item_label` 解析） |
| 6 | `migrations.py` | **零迁移**：不新增表/列，`metric_timeseries` 与 `alert_records` 现有结构直接承载；顺手把 `:475` 过时的 scope 注释补全（现状只列前两个 scope） |

**改动量**：四个文件小改 + 一个新测试文件，无迁移、无新表——规模 S~M。

## 6. 对象标识与抑制键

- `alert_records` 的 `scope` 列实际存 **project slug**、对象标识进 `ip` 列
  （`dao/alert_records.py:144-145` 的 INSERT 是权威事实）；证书告警 `ip` = 目标名。
- 抑制键 = (project, ip, metric, level)：同一目标同档 12h 只通知一次；
  `is_suppressed` 只认 `notified=1` 的记录（`alert_records.py:217-258`，F-04）——流水线照搬，不新增逻辑。
- 时序 `scope_id` 用 `target.name` 的取舍：项目内 `UNIQUE(project_id, name)`
  （`migrations.py:146`）保证稳定，与 `db_instance` 用实例名（`timeseries.py:171,177`）同一先例；
  目标改名 = 新对象（现状口径，不新增处理）。刻意不用 `http_target.id`：
  core `Target` 不携带 id（`iims_server/models.py:419-433` 注释明说是服务端簿记字段），
  传 id 要把 id 塞进 core 模型，破坏分层。

## 7. 与 verdict / 链路通口径的关系（互补不互替）

- **告警与展示定级互补不互替**（AGENTS §4.5）：非链路模式下证书过期已把整轮判 fail
  （`checkers.py:334-336`），走**轮次异常通知**链路；本设计的阈值告警按 30/7 独立触发，两者不互相替代。
- **外科式跳过（2026-11-13 评审拍板 R1）**：只跳「证书过期 ∧ verdict=fail」——非链路模式下
  过期必然置 fail（`checkers.py:334-336`），该现象已由轮次异常通知负责，再发阈值邮件就是
  同一现象双发（F-01）。其余 fail 目标（如 HTTP 500）的证书**照常检测**——故障与临期是
  两个现象；全跳过会让「非证书原因故障 ∧ 证书临期」的目标静默数周（轮次异常通知是项目级
  聚合文案，`notify.py:287-302`，只有计数与报告链接，不点名目标、不提证书）。分工汇总：
  - 非链路模式：过期 → 整轮 fail → 轮次异常通知；临期（1~7 天）→ verdict 仍 ok → 本告警 critical；
    8~30 天 → warning；
  - 非链路模式 + 其它原因 fail：证书照常检测（warning / critical 照发）；
  - 链路通模式：过期/临期都不改 verdict → **本告警是唯一主动信号**，全部照发。
  用户选链路通只表达「可用性判定口径」，不表达「放弃证书到期提醒」——告警不改变 verdict，口径不冲突。
- 桌面端 / CLI（core 直接跑）不经服务端告警引擎，行为零变化。

## 8. 界面影响

| 页面 | 影响 |
| --- | --- |
| 告警列表 / 详情 | 自动生效：`metric_labels.get(...)`（`templates/alerts.html:82`、`alert_detail.html:31`）→ 加了 `METRIC_LABELS` 即中文化；对象列显示目标名 |
| 规则设置页 | 不变（§3 非目标） |
| 趋势页 | 不变（§3 非目标） |

## 9. 验收标准（AC）

- **AC1** 剩余 45 天：无告警、无记录。
- **AC2** 剩余 20 天：warning 记录 + 一封 A6 邮件（指标名「证书剩余天数」、数值「20.0 天」）。
- **AC3** 剩余 5 天：只报 critical，不双发 warning。
- **AC4** 已过期（负值）：链路通模式下 critical 触发、value 原样落库。
- **AC5** 非链路模式下「过期 ∧ verdict=fail」：**不**触发证书阈值告警（轮次异常通知负责该现象）；
  「其它原因 fail（如 HTTP 500）∧ 证书 20 天」：warning 照发；
  同一目标在链路通模式下过期触发 critical（AC4）。
- **AC6** `cert_days_left=None`（证书取不到）：跳过，不写 `alert_records`、不写时序。
- **AC7** 抑制：同目标同档 12h 内第二轮落抑制记录（`notified=0, suppressed=1`），不再发邮件。
- **AC8** 时序：scope=`http_target`、`scope_id`=目标名、仅 float 写入；
  保留清理自动覆盖（行在 `metric_timeseries` 表内，`retention._TABLES` 已按表登记，无需新增）。
- **AC9** 阈值联动：项目经 `set_rules` 覆盖 `cert_days_left` 后下一轮按新值判定（自定义优先）。
- **AC10** `checked` 计数包含 HTTP 目标数；全量离线 `pytest -q` 通过。

## 10. 测试策略（全部离线，假对象注入）

- 新增 `tests/test_cert_alerts.py`（仿 `test_flink_alerts.py`：构造假 `TargetCheck`、
  monkeypatch `alert_engine.email_notify.send_threshold_alert_email`）覆盖 AC1-AC7、AC9、AC10。
- `tests/test_server_timeseries_retention.py` 增 `http_target` scope 用例（AC8）。
- 单一来源守卫：断言 `DEFAULT_THRESHOLDS["cert_days_left"]["critical"] == float(config.CERT_WARN_DAYS)`
  （照 `tests/test_k8s_threshold_single_source.py` 的精神做等值断言）。
- `_format_alert_value` / `METRIC_LABELS` 断言并入 `test_cert_alerts.py`。
- 抑制语义不新增用例：`test_server_alert_fixes.py` F-01~F-04 已钉住流水线，cert 只是同一条流水线的新调用方。

## 11. 文档同步（交付物的一部分）

- `AGENTS.md` §4.5 告警检测范围句补 `cert_days_left`（挂号：新增告警档唯一来源
  `dao/alert_rules`，critical 派生 `CERT_WARN_DAYS`）。
- 已应用的迁移 SQL **不回改**（0018 的行内 scope 注释只列了前两个 scope，改注释文本有
  对账风险）；scope 全集的权威注释落在 `timeseries` 模块 docstring（本次同步补全）。
- `docs/designs/v1.1-api-spec.md`：B9 趋势契约若列举 scope 取值集合则同步（实现时核对）。

## 12. 风险与应对

| 风险 | 应对 |
| --- | --- |
| 假阳性：`skip_verify` / 证书解析失败的噪声 | cert 取不到 → None → 不检测（checkers 既有行为），本设计不新增「采集失败告警」 |
| 邮件刷屏 | 12h 抑制 + 同指标只报最高级 + fail 目标跳过，三道闸都是既有流水线 |
| `process_alerts_for_run` 签名变化 | 新参数带默认 None，旧调用零改动；唯一生产调用点 `executor.py:393` 同步 |
| 目标改名致时序断点 | 与 `db_instance` 同一取舍（名字即标识），文档写明，不新增处理 |
| 「为什么非链路模式收不到过期证书的 critical 邮件」的困惑 | §7 分工写进 AGENTS 与本稿；轮次异常通知在该场景已先行触达 |

## 13. 刻意不做

- 不新增 `cert_expired` 告警指标（≤0 天自然落 critical，重复登记会双发）。
- 不把证书检查接进轮次 verdict（core `checkers` 既有口径，链路通模式刻意不改）。
- 不做「按项目关闭证书告警」的开关（YAGNI）——确需静默时经 `set_rules` 把两档阈值都设为
  `0`，语义即「仅过期才报」，无需新增 enabled 语义。
- 不在趋势页 / 规则页加证书 UI（见 §3，另行小迭代）。

---

## 14. 评审记录（2026-11-13）

| # | 议题 | 结论 | 依据 |
| --- | --- | --- | --- |
| R1 | fail 目标的证书告警（原稿：verdict=fail 全跳过） | **外科式跳过**：仅跳「过期 ∧ fail」 | 轮次异常通知是项目级聚合文案（`notify.py:287-302`），不点名目标不提证书；全跳过会让「非证书原因故障 ∧ 证书临期」静默数周 |
| R2 | 默认阈值（D5） | **warning 30 / critical ≤7（派生 `CERT_WARN_DAYS`）** | 7 天是行动线（报告刚变黄就该动手续期），与报告黄标线同源不漂移；项目可经 `set_rules` 覆盖 |
| R3 | 负值天数邮件文案 | 「已过期 N 天」替代 "-3.0 天" | `_format_alert_value` 分支 |
| R4 | `result.http` 空守卫 | 调用点带 None 守卫 | 测试假引擎可能不填 http 字段 |

---

## 15. 实施记录（2026-11-13）

合入提交 `28919e51`（`develop`，仅本地提交，未 push）：9 个文件、+570 / -8，
按 §5 改动清单逐项落地：

| # | 文件 | 实际改动 |
| --- | --- | --- |
| 1 | `iims_server/alert_engine.py` | `check_http_cert_alerts()` + `process_alerts_for_run(http_results=…)`；`_format_alert_value` 加「N 天 / 已过期 N 天」分支 |
| 2 | `iims_server/executor.py` | 告警与时序两个调用点各加 `http_results=`（带 `result.http is None` 守卫） |
| 3 | `iims_server/timeseries.py` | `_http_records()` + `collect_and_store_timeseries(http_results=…)`；模块 docstring 补 scope 全集权威注释 |
| 4 | `iims_server/dao/alert_rules.py` | `DEFAULT_THRESHOLDS` 两档（critical 派生 `config.CERT_WARN_DAYS`）、`METRIC_LABELS`、`METRIC_MAX_THRESHOLDS` 各一条 |
| 5 | `email_notify.py` / `migrations.py` | **零改动**（与 §5 预计一致） |

测试：`tests/test_cert_alerts.py`（新建 211 行，AC1-AC7 / AC9 / AC10 + 阈值单一来源等值守卫）、
`tests/test_server_timeseries_retention.py`（`http_target` scope，AC8）、
`tests/test_k8s_threshold_single_source.py`（阈值登记表口径守卫扩展）。全量离线 `pytest -q` 通过。

§11 文档同步的落地情况：`AGENTS.md` §4 第 4 条与 §4.5 告警检测范围已由合入提交挂号；
`timeseries` 模块 docstring 已补全为 scope 全集的权威注释，0018 已应用迁移 SQL 未回改；
`docs/designs/v1.1-api-spec.md` 的 B9 契约经核对**未改口径**——该接口的 `scope` 合法值仍是
`host` / `db_instance`，本次只补了「B9 入参集合 ≠ 时序表 scope 全集」的边界说明，
`http_target` 按 §3 非目标只写数据、不进趋势页与本接口。
