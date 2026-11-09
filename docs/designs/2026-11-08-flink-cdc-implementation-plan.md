# Flink CDC 日常巡检功能 —— 实施计划

- 日期：2026-11-08
- 前置文档：[监控方案与手册](2026-11-08-flink-cdc-monitoring-design.md)
- 状态：**实施中**——T0 已完成（`flink_verdict.py` + 50 条单测），并于 2026-11-09 按
  修订版现场事实与车道 a 决策做过一次 reconciliation；T1 已解锁待开工
- 覆盖范围：方案 §11 的 **P0 + P1**（能自动出报告卡片、能提前发现位点被 purge）；
  P2（一致性抽检、字段漂移）与 P3 不在本期内，但数据模型与接口预留位置

> ⚠️ **版本对齐提示（2026-11-08 深夜补记）**：本计划与 T0 的判定层是照**评审修订前**的
> 方案版本写的。随后仓库 `develop` 上的 `4f2764c` 把
> [监控方案](2026-11-08-flink-cdc-monitoring-design.md) 大幅修订并落了现场事实
> （Flink 1.20.5 / Standalone / 3 台 ZK / 2 台 JM / RocksDB / REST 无认证 /
> `fixed-delay` 3 次终身额度 / `tolerable-failed-checkpoints=0` / 当晚零运行作业），
> 新增 §4.3 ZK 巡检、§6.0 车道分工、§6.2 阈值来源声明，并在 §12.3 留了 11 项待拍板。
> **2026-11-09 决策与对齐已落地**：§12.3 第 10 项**采纳车道 a**、第 11 项**采纳展示不漂移**；
> T0 的 `flink_verdict.py` 已按 §6.1 / §6.2 与现场事实重写（IIMS 二值 verdict + `severity`、
> `alerts`、fixed-delay 重启预算、checkpoint 0 容忍、GC 替代瞬时堆%、TM OOM 信号、
> P0 集群/JM/ZK 判据），50/50 单测通过。**下面 §0 第 1 条、§3 数据流、§4 DDL、
> §7 接口签名、§8 阈值表仍是修订前的旧稿，已用「§0.1 对齐后口径」逐条覆盖，以该节为准。**
> 已知冲突与解决状态见文末「附录 A」。第 1、2、7、8、9 项仍待拍板，其中
> 第 1 项（结论映射）已参数化为 `FAIL_HIT_KEYS`，换一组常量即可，不阻塞 T1。

---

## 0. 先纠正方案里三处与现代码不符的假设

写计划前把代码翻了一遍，方案是「通用视角」写的，落到这个仓库有三处要改。
**这三条不先定，会直接写出跑不起来或违反硬边界的实现。**

| # | 方案原话 | 代码事实 | 本计划采用 |
| --- | --- | --- | --- |
| 1 | §5.4「并入现有定时采集（1 min 轻量 / 15 min 一致性）」 | `scheduler.start()` 只有一个 `interval` job（**`TICK_SECONDS = 60`**），每 tick 调 `due_projects()` 判断**哪些项目到期**；采集频率是**项目级配置**，不是全局 1 min。另起一个每 1 分钟遍历全项目的 job 会绕开项目级频率，也会和 `COLLECTION_LOCK` 的窗口语义打架 | **不新增 APScheduler job**。轻量检查挂到既有「项目到期采集 / 每日巡检轮次」链路里，频率跟随项目；一致性抽检这类重活只走每日轮次。真要分钟级实时告警，属于外部 Prometheus 的职责，本期不做 |
| 2 | §8「时序 metric 前缀 `flink_`」 | `metric_timeseries` 是 `(project_id, scope, scope_id, metric_name, metric_value)` 五元组，`scope` 注释写 `'host' \| 'db_instance'`（DDL **没有** CHECK 约束），趋势查询按 `scope_type` 过滤 | 新增 **`scope = 'flink_link'`**、`scope_id = link.id`，指标名保持裸名（`lag_seconds` 等），**不加前缀**。`timeseries.py` 的 `_host_records` / `_db_records` 之外新增 `_flink_records` |
| 3 | §8「`alert_engine` 新增 `flink_binlog_purged`」 | `process_alerts_for_run(conn, project_id, run_id, hosts_data, db_report)` 是**按巡检轮次**跑的，阈值来自 `alert_rules.DEFAULT_THRESHOLDS` / `METRIC_LABELS` / `METRIC_MAX_THRESHOLDS` 三处；抑制键是 `(scope, ip, metric, level)`，其中 `alert_records.ip` 是 **TEXT 列** | 走同一条流水线，新增 `check_flink_alerts()` 并给 `process_alerts_for_run` 加可选参数。`ip` 字段直接存 `link.id`（**不改表结构**，只在 DAO 注释里写明「该列是对象标识，主机场景才是 IP」）。`flink_binlog_purged` 是**布尔事件不是阈值指标**，不进 `DEFAULT_THRESHOLDS`，直接构造一条 critical trigger |

补充一条容易漏的：`core/report.py` 是**桌面端与服务端共用**的渲染器，桌面端 v1.0 起冻结但不代表可以改坏它。
新增参数必须**可选 + 默认 `None`**，且要保证「不传时输出逐字节不变」——`tests/test_report.py`
有兼容性断言。

## 0.1 对齐后口径（2026-11-09，覆盖下面 §3 / §4 / §7 / §8 的旧稿）

**决策**：§12.3 第 10 项采纳**车道 a**，第 11 项采纳**展示定级不漂移**。四条推论：

| # | 旧稿 | 对齐后（以此为准） |
| --- | --- | --- |
| 1 | §3 数据流里「定时采集 → 判定 → 落 `flink_check` → 告警」 | **判级与通知只在巡检轮次**。定时车道只调 `numeric_metrics()` 拿裸值，写 `flink_metrics` / `zk_metrics` / `metric_timeseries`；**不调用 `verdict()`、不写 `flink_check`、不写 `alert_records`、不发通知**。`scheduler` 不新增检测点、`alert_engine` 不新增调用点 |
| 2 | §7 `FlinkCheck.verdict` 三值 `ok/warn/fail`；`verdict(thresholds=...)` 可覆盖 | **IIMS 二值** `verdict='ok' \| 'fail'`；卡片三色走 `severity='ok' \| 'warning' \| 'critical'`；`warnings`（黄标）/ `alerts`（红色预警）/ `fail_reasons` / `actions` / `state` 分开承载。`verdict()` **不收 `thresholds`**，只收 `prior` / `now` / `fail_keys`（第 1 项结论映射拍板用，默认 `FAIL_HIT_KEYS`） |
| 3 | §4 `flink_check.run_id` 可空、`verdict CHECK(ok,warn,fail)`、不建指标表 | **`flink_check` 只由轮次写**：`run_id INTEGER NOT NULL`、`verdict CHECK('ok','fail')`，新增 `severity` / `alerts_json` / `fail_reasons_json` / `state_json`。另建 `flink_metrics` / `zk_metrics`（定时车道裸指标）与 `zk_node`（3 台 ZK 清单），`flink_link.rest_urls` 存**两个**地址逐个探测。完整 DDL 在 T1 按 §12.3 第 2/7/8 项定稿 |
| 4 | §8 阈值表 `flink_restarts 3/5`、`flink_checkpoint_failed 1/3`、位点 purge 直发 critical | 现场 `fixed-delay` attempts=3 **终身不回血**：`numRestarts ≥ 1` 黄（剩 N/3）、`≥ attempts−1` 红；3/5 只在会回血的策略下用。`tolerable=0` 时 checkpoint **1 次 FAILED 即红**且文案写明「已触发 failover、吃掉一次重启预算」；1/3 只在 tolerable>0 时用。删 `heap_usage_pct` 与 `oomkilled`，改 `gc_time_ms_per_sec` 200/500 + `old_gc_delta` + `tm_oom_signal`（TM id 变化 / heap dump）。展示定级常量与 `alert_rules.DEFAULT_THRESHOLDS` **两处各自唯一来源、默认值相同、不许复刻** |

**仍待拍板（不阻塞 T1）**：第 1 项结论映射（已参数化 `FAIL_HIT_KEYS`）、第 2 项部署形态 /
算子名常量表、第 7 项作业清单与 `job_name`、第 8 项 ZK 采集路径（决定 Z3–Z8 能否采）、
第 9 项重启策略是否刻意（只影响处置文案）。第 2/7/8 项会决定 T2 采集器范围，T1 的
表结构为它们预留字段即可。

## 1. 目标与交付判据

一句话目标：**在项目现有的每日巡检里，多出一块「数据同步巡检」分区，一条 Flink CDC 链路
一张卡片，红灯自带可执行处置建议，位点被 purge 能提前一天预警。**

Definition of Done（全部满足才算完成）：

1. 在 Web 上能为一个项目登记 / 编辑 / 停用 Flink CDC 链路（REST 地址 + 凭据 + 关键表清单）；
2. 每日巡检自动采集该链路，报告里出现卡片；**没有登记链路的项目，报告与旧版逐字节一致**；
3. 「位点早于最早 binlog 文件」判红并在报告里写明「只能重跑全量」；
4. 延迟超阈值走项目级告警规则，能复用现有飞书 / 邮件通知与抑制窗口；
5. `pytest -q` 全绿，测试**不连真实 Flink / 数据库**（AGENTS.md §2 第 2 条）；
6. 新增 DAO 通过 `test_every_scoped_dao_function_puts_scope_first_without_default` 扫描。

## 2. 代码事实清单（实现的地基）

| 约束 | 位置 | 对实现的影响 |
| --- | --- | --- |
| 迁移只在末尾追加，`SCHEMA_VERSION = MIGRATIONS[-1].version` | `migrations.py`（当前最高 **21**） | 新增 `Migration(22, "flink_cdc", ...)`，不许改 1–21 |
| `scope` 必须是 DAO 按项目取数的**第一个位置参数且无默认值** | `dao/scope.py`；守卫 `tests/test_server_memberships.py` 用 `pkgutil.iter_modules` 扫 `dao/` 全部模块 | 新文件 `dao/flink_links.py` 里**每个**带项目参数的函数都照做；扫描是自动的，不用登记 |
| `internal_scope()` 只许 `executor` / `scheduler` 引用 | `tests/test_server_scope.py` 源码扫描 | 编排层 `flink_collect.py` **不许自己造 scope**，由调用方传入 |
| 项目外键列叫 `scope`，值是 `project.slug`（不是 uuid 的 `project_id`） | `host_assets` DDL；`dao/host_monitor.py` 模块说明 | 新表沿用 `scope TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE` |
| 时间戳统一 `models.now_text()`（本地时区 + 偏移） | `dao/host_monitor.py` 注释 | 禁止 `datetime.utcnow()` 拼 `…Z`（窗口是字符串比较） |
| 密文走 `secretstore`，AAD = `record_aad(record_id, project_id=slug)` | `secretstore.py` | 新凭据表的 `record_id` 绑到 `link.id`；搬密文到别的链路要响亮失败 |
| 采集串行锁 `host_collect.COLLECTION_LOCK` | `host_collect.py` / `scheduler._run_one` | Flink 采集**不共用这把锁**（它是 SSH/主机表专用），另设 `FLINK_COLLECT_LOCK`；定时路径非阻塞获取、抢不到跳过且不写 last-run |
| 单 worker + 进程内调度 | AGENTS.md §2 第 9 条 | 不新增进程、不新增 worker、不加第二个调度器实例 |
| 报告文件名带类型后缀且后缀在日期**之前** | `executor._write_report` docstring | Flink 不单独出报告，只作为每日报告的一个分区 → 无文件名问题 |
| 路由注册有顺序 | `web/app.py` 的 `include_router` 段 | 新 router 插在 monitoring 三段之后、alerts 之前 |
| `conftest.py` 的 autouse 夹具已隔离数据目录与路径全局 | `tests/conftest.py` | 新用例不必自己重定向，但也不要写死回真实目录 |

## 3. 架构与数据流

```
Web 配置 ──> flink_link / flink_link_credential（表为唯一权威，不写项目 JSON）
                    │
   collector/flink_collector.py  纯 HTTP（requests），check_link(link, _client=None)
        │  /overview、/jobs/{id}/checkpoints、/jobs/{id}/exceptions、vertices metrics
        │  + 源库 binlog 四连查 + 两机共享存储探针 + ZK srvr
        ▼
   FlinkRaw（裸指标 + messages，无任何结论）
        │
        ├──【车道 A：定时采集，scheduler 到期】──────────────────────────┐
        │    numeric_metrics(raw) → flink_metrics / zk_metrics          │ 只记数据
        │                        → metric_timeseries(scope='flink_link')│ 不判级
        │    ✗ 不调用 verdict()  ✗ 不写 flink_check  ✗ 不发通知         │ 不通知
        └───────────────────────────────────────────────────────────────┘
        │
        └──【车道 B：巡检轮次，executor._worker】────────────────────────┐
             flink_collect.dispatch(scope, conn, project_id, run_id)    │ 唯一判级点
                 │  ① 解密凭据 ② 跳过 enabled=0 ③ 并发 4                 │
                 ▼  FLINK_COLLECT_LOCK（非阻塞，抢不到跳过）              │
             flink_verdict.verdict(raw, prior=...)  ← 纯函数，零 I/O     │
                 │  verdict ok/fail + severity + warnings/alerts/actions│
                 ├──> flink_check 表（run_id NOT NULL，每轮结果）         │
                 ├──> fail → 飞书 + 邮件轮次异常通知                     │
                 ├──> alerts → alert_engine.check_flink_alerts() 邮件    │
                 └──> core.report.render_html(..., flink_report=...)     │
                      「数据同步巡检」卡片（红预警显示「需关注」）        │
             └──────────────────────────────────────────────────────────┘
```

**车道 a 是硬边界**：两条车道共用采集器，但只有轮次车道能构造 `FlinkCheck`。
`scheduler` 不新增检测点、`alert_engine` 不新增调用点，因此不存在双发抑制问题。
分层边界与 `host_collect` 完全同构：**collector 纯采集、dao 纯 SQL、编排层管凭据与落库、
判定层纯函数**。判定层独立于采集是刻意的——四类误报抑制必须有自己的单测，不能靠伪造 HTTP
响应来覆盖。

## 4. 数据模型（Migration 22）

> ⚠️ 本节 SQL 是修订前旧稿，`flink_check` 块已在下方按车道 a 更新，但 `flink_link`
> 仍是单 `rest_url` 且缺 `flink_metrics` / `zk_metrics` / `zk_node`。
> **T1 落地以 §0.1 第 3 条为准**：双地址 `rest_urls`、`run_id NOT NULL`、定时车道裸指标表。
> 完整 SQL 在 §12.3 第 2/7/8 项拍板后一次定稿，避免按未确认的作业/ZK 形态定型。

```sql
-- 22: flink_cdc（只在 MIGRATIONS 末尾追加）
CREATE TABLE IF NOT EXISTS flink_link (
    scope              TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    id                 TEXT NOT NULL,                 -- uuid4().hex
    name               TEXT NOT NULL,                 -- 「订单库→Doris」
    rest_url           TEXT NOT NULL,                 -- http://host:8081
    job_name           TEXT NOT NULL DEFAULT '',      -- 空 = 按 name 在 /jobs/overview 里匹配
    source_kind        TEXT NOT NULL DEFAULT 'mysql',
    target_kind        TEXT NOT NULL DEFAULT 'doris',
    db_instance_id     TEXT NOT NULL DEFAULT '',      -- 指向已登记的 DB 实例，binlog 检查复用其连接
    consistency_tables TEXT NOT NULL DEFAULT '[]',    -- JSON 数组，P2 才用；本期只存不用
    enabled            INTEGER NOT NULL DEFAULT 1,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (scope, id),
    UNIQUE (scope, name)
);

CREATE TABLE IF NOT EXISTS flink_link_credential (
    scope        TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    link_id      TEXT NOT NULL,
    token_enc    TEXT NOT NULL DEFAULT '',            -- 空串 = 未设置（secretstore 语义）
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (scope, link_id)
);

-- 车道 a：本表只由巡检轮次写，定时车道一行都不写
CREATE TABLE IF NOT EXISTS flink_check (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    scope              TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    link_id            TEXT NOT NULL,
    run_id             INTEGER NOT NULL,        -- 判级只发生在轮次，无轮次不落库
    collected_at       TEXT NOT NULL,
    verdict            TEXT NOT NULL CHECK(verdict IN ('ok','fail')),   -- IIMS 二值
    severity           TEXT NOT NULL CHECK(severity IN ('ok','warning','critical')),
    metrics_json       TEXT NOT NULL DEFAULT '{}',  -- 中文展示名 → 已格式化值（保序）
    warnings_json      TEXT NOT NULL DEFAULT '[]',  -- 黄标
    alerts_json        TEXT NOT NULL DEFAULT '[]',  -- 红色预警（critical 但 verdict=ok）
    fail_reasons_json  TEXT NOT NULL DEFAULT '[]',  -- 真正触发 fail 的命中项
    messages_json      TEXT NOT NULL DEFAULT '[]',
    actions_json       TEXT NOT NULL DEFAULT '[]',  -- 红灯处置建议
    state_json         TEXT NOT NULL DEFAULT '{}'   -- 下一轮判级的跨轮快照
);
CREATE INDEX IF NOT EXISTS idx_flink_check_query
    ON flink_check(scope, link_id, collected_at);
```

**修订后要建的表（车道 a 使然，§0.1 第 3 条）**：原稿「不建 `flink_metrics`」作废——
定时车道需要自己的裸指标落点，否则「只记数据」无处可写。新增：

- `flink_metrics(scope, link_id, collected_at, metrics_json)`：定时车道每条链路一轮的
  裸指标，**不含 verdict / severity / warnings / alerts 任何结论字段**；
- `zk_metrics(scope, node_id, collected_at, metrics_json)`：3 台 ZK 的 `srvr` / `mntr` 结果
  （第 8 项拍板前只保证 Z1/Z2 字段）；
- `zk_node(scope, id, host, port, myid, enabled)`：ZK 节点清单，集群级配置。

**仍然不建**告警表（进 `alert_records`）与阈值表（进 `alert_rules`）。趋势继续进
`metric_timeseries`（`scope='flink_link'`），与 `flink_metrics` 不是重复：前者是聚合时序，
后者是单轮原始快照，供排障回看。

`flink_link_credential.token_enc` 的 `record_id` 用 `link_id` 本身，
AAD = `record_aad(link_id, scope)`——把 A 链路的密文搬给 B 链路会解密失败，而不是
「某条链路忽然用别人的 token 登录」。

## 5. 模块清单

| 文件 | 动作 | 职责 |
| --- | --- | --- |
| `iims_server/migrations.py` | 改 | 追加 `Migration(22, "flink_cdc", ...)` |
| `iims_server/dao/flink_links.py` | 新增 | 链路 CRUD + `flink_check` 读写 + 凭据密文；所有按项目函数 `scope` 首位无默认 |
| `iims_server/collector/flink_collector.py` | 新增 | 纯 HTTP 采集，`check_link(link, _client=None)`；不碰 DB、不碰日志凭据 |
| `iims_server/flink_collect.py` | 新增 | 编排：凭据 → 采集 → 判定 → 落库；`FLINK_COLLECT_LOCK`、`FlinkCollectOutcome` |
| `iims_server/flink_verdict.py` | 新增 | 纯函数：三色判定、四类抑制、处置文案；零 I/O（可整组单测） |
| `iims_server/dao/alert_rules.py` | 改 | `DEFAULT_THRESHOLDS` / `METRIC_LABELS` / `METRIC_MAX_THRESHOLDS` 三处新增 4 档 |
| `iims_server/alert_engine.py` | 改 | `check_flink_alerts()`；`process_alerts_for_run` 加可选 `flink_checks` |
| `iims_server/timeseries.py` | 改 | `_flink_records()` 并接进 `collect_and_store_timeseries` |
| `iims_server/executor.py` | 改 | `_worker` 里采 Flink、写时序、`_write_report` 传 `flink_report=` |
| `iims/core/report.py` | 改 | `render_html` / `write_html_report` 加**可选** `flink_report=None` 与分区渲染 |
| `iims_server/scheduler.py` | 改 | 到期采集链路里调 `flink_collect.dispatch`（非阻塞锁） |
| `iims_server/web/routes_flink.py` | 新增 | 页面 / 写操作 / API 三段 router（遵守 `split-routes-monitoring.md`） |
| `iims_server/web/app.py` | 改 | 注册三个 router |
| `iims_server/web/templates/flink_*.html` | 新增 | 链路列表、编辑表单 |
| `tests/test_flink_*.py` | 新增 | 6 组用例，见 §9 |
| `AGENTS.md` / `docs/dev/architecture.md` | 改 | 模块清单与分层登记（**最后一步**再写，避免描述未落地的事实） |

## 6. 任务拆解与依赖

| 任务 | 内容 | 产出 / 验收 | 依赖 | 人日 |
| --- | --- | --- | --- | --- |
| **T0** ✅ | `flink_verdict.py` 纯函数：判据表、**IIMS 二值 verdict + 卡片三色**、四类抑制、处置文案；2026-11-09 按修订版现场事实与车道 a 做了 reconciliation | **已完成**：50/50 单测全绿、`py_compile` 通过、Qt 边界自检为空；零 I/O、零 DB | — | 1.0 |
| **T1** | Migration 22 + `dao/flink_links.py` | `pytest tests/test_server_memberships.py` 扫描通过；越权用例「A 项目看不到 B 项目链路」 | — | 1.0 |
| **T2** | `collector/flink_collector.py`：REST 六端点 + binlog 四连查 + 指标缺失语义 | 假 `_client` 覆盖：正常 / 401 / 超时 / 算子名匹配不到 / 多子任务取最差 | T0 | 2.0 |
| **T3** | `flink_collect.py` 编排层：凭据解密、停用过滤、并发 4、锁、结果收敛 | 部分失败照写；`CredentialUnavailable` 中文原因；凭据不进日志 | T1,T2 | 1.5 |
| **T4** | `alert_rules` 三处 + `check_flink_alerts` + `executor` 挂接 | 延迟超阈值产生 `alert_records` 并通知；位点 purge 直发 critical | T3 | 1.0 |
| **T5** | `timeseries.py` 接入 `scope='flink_link'` | 趋势接口能查到 lag 的 7 日曲线；写入失败不拖垮巡检（单向降级） | T3 | 0.5 |
| **T6** | `core/report.py` 新增可选分区 + 自动铺排卡片 | **不传参数时输出逐字节不变**；卡片红灯带处置文案；无链路不渲染分区 | T0 | 1.5 |
| **T7** | `routes_flink.py` 三段 + 模板 + `app.py` 注册 | 管理员可增删改查、viewer 只读、表单不回显 token | T1,T3 | 1.5 |
| **T8** | **车道 a 双车道挂接**：`scheduler` 到期只写裸指标（`flink_metrics` / `zk_metrics` / 时序）；`executor._worker` 轮次判级 + 报告 + 通知 | `test_flink_lane_split.py`：定时车道落库记录不含任何结论字段、不写 `flink_check`、不写 `alert_records`；轮次 `fail` 才触发轮次异常通知；抢不到锁跳过且不写 last-run | T3,T6 | 1.0 |
| **T9** | 测试矩阵补齐 + 文档登记 + 冒烟 | `pytest -q` 全绿；`qt` 冒烟不受影响；AGENTS.md 更新 | 全部 | 1.0 |

合计约 **12 人日**，关键路径 T0→T2→T3→T8。T6 与 T7 可并行。
**T4 按车道 a 分流**：`alert_engine.process_alerts_for_run` 只在轮次被调用；
`fail` 项（`FAIL_HIT_KEYS`）由轮次异常通知负责，已判 `fail` 的不再进告警引擎；
`alerts`（红色预警）走 critical 邮件并复用抑制窗口；`warnings` 走 warning。
`flink_binlog_purged` 之类布尔事件不进阈值表，直发 critical。

## 7. 关键接口签名

```python
# collector/flink_collector.py —— 纯采集，不碰 DB
@dataclass(frozen=True)
class FlinkRaw:
    link_id: str
    metrics: dict[str, str]          # 中文展示名 → 已格式化值（保序）
    numeric: dict[str, float]        # 供判定/时序用的裸值；缺 key = 没采到（不是 0）
    messages: list[str]              # 「未找到 source 算子，延迟指标不可得」
    flags: frozenset[str]            # snapshot / restarting / consistency_reconfirmed ...
    elapsed_ms: float

def check_link(link: FlinkLink, *, creds: FlinkCredentials,
               _client=None, _sql=None) -> FlinkRaw: ...
# _client / _sql 是唯一注入点：测试不连真实 Flink 与数据库（AGENTS.md §2 第 2 条）

# flink_verdict.py —— 纯判定（已落地，以源码为准）
@dataclass(frozen=True)
class FlinkCheck:
    verdict: str                     # 'ok' | 'fail'（IIMS 契约）
    severity: str                    # 'ok' | 'warning' | 'critical'（卡片三色）
    warnings: list[str]              # 黄标
    alerts: list[str]                # 红色预警，给 alert_engine
    messages: list[str]
    actions: list[str]               # 红灯处置建议
    fail_reasons: list[str]
    state: dict[str, float]          # 跨轮快照

def verdict(raw: FlinkRaw, *, prior: FlinkCheck | None = None,
            now: datetime | None = None,
            fail_keys: Iterable[str] | None = None) -> FlinkCheck: ...
# 没有 thresholds 参数：展示定级固定，不随项目告警配置漂移
# prior 用于「重启宽限窗 / 延迟斜率 / checkpoint 连续失败」三类跨轮状态
def numeric_metrics(raw: FlinkRaw) -> dict[str, float]: ...
# 定时车道唯一出口：裸值副本，不含任何结论字段

# flink_collect.py —— 编排
FLINK_COLLECT_LOCK = threading.Lock()
def dispatch(scope: Scope, conn: sqlite3.Connection, project_id: str, *,
             run_id: int | None = None) -> list[FlinkCollectOutcome]: ...
# scope 由 executor / scheduler 传入；本模块不许引用 internal_scope()

# core/report.py —— 可选参数，默认 None 保持兼容
def render_html(report, db_report=None, ..., *, flink_report=None) -> str: ...
```

## 8. 阈值与告警落点

**告警侧登记范围（§0.1 第 4 条为准；展示侧的定级常量在 `flink_verdict.py`）**。
两处默认值刻意相同但各自唯一来源，T4 从这里**派生登记**，不要复刻数字：

| metric | 告警默认 (warning/critical) | `METRIC_MAX_THRESHOLDS` | 抑制 / 备注 |
| --- | --- | --- | --- |
| `flink_lag_seconds` | 60 / 600 | 86400 | 全量阶段跳过（`snapshot` 标记）；斜率另判（30 / 90 s/min，需 `prior`） |
| `flink_binlog_days_left` | 1 / 0.25（天 = 24h / 6h） | 30 | 作业非 RUNNING 时取停止态保守余量（§4.2 #10） |
| `flink_restarts` | 3 / 5（1h 增量） | 100 | **仅 `failure-rate` / `exponential-delay`**；`RESTARTING` 30 min 宽限窗 |
| `flink_restart_budget` | `numRestarts ≥ 1` 黄 / `≥ attempts−1` 红 | 3 | **现场 `fixed-delay`，终身不回血**；预算用尽不再给宽限 |
| `flink_checkpoint_failed` | 1 / 3（近 10 次） | 10 | **仅 tolerable > 0**；`IN_PROGRESS` 不计分母 |
| `flink_checkpoint_failed_0tol` | 1 次 `FAILED` 即 critical | — | 现场 tolerable=0，每次失败都吃一次重启预算，文案写明因果 |
| `flink_backpressure_ms_per_sec` | 500 / 900 | 1000 | 无 |
| `flink_gc_time_ms_per_sec` | 200 / 500 | 1000 | 取代「瞬时堆%」；`old_gc_delta ≥ 1` 另给黄标 |
| `flink_shared_storage_used_pct` | 70 / 80 | 100 | 两机文件系统类型不一致 / 不可写属布尔事件，不走阈值 |
| `flink_binlog_purged` / `flink_zk_quorum_lost` / `flink_cluster_unreachable` | **不进阈值表**（布尔事件 / `fail` 档） | — | `fail` 项由轮次异常通知负责，**不进告警引擎**，避免双发 |

`METRIC_LABELS` 同步加中文名。`METRIC_MAX_THRESHOLDS` 必须逐项写，否则默认上限 100
会把「延迟 600 秒」「余量 1 天」这类档位卡住（8.4 适配设计 §5.2 踩过同一个坑）。
**`FAIL_HIT_KEYS` 中的项不进 `alert_engine`**：沿用 `alert_engine.py` 头注释的分工
（已判 `fail` 的不再进告警引擎，两条链路不重复报警）。

## 9. 测试矩阵

| 文件 | 覆盖要点 |
| --- | --- |
| `test_flink_verdict.py` | 20 项分档边界；三类静默失效都能判红；四类抑制逐条；「取不到 ≠ 正常」；红灯必有 actions |
| `test_flink_collector.py` | 假 client：六端点正常 / 401 / 超时 / 算子名匹配不到 / 多子任务取最差 / binlog 位点早于最早文件 |
| `test_flink_dao.py` | CRUD 往返、`scope` 首位无默认（元用例自动扫）、项目隔离、密文搬链路解密失败 |
| `test_flink_collect.py` | 停用过滤、部分失败照写、锁抢占跳过、凭据不进日志 |
| `test_flink_alerts.py` | 阈值触发 / 抑制窗口 / purge 直接 critical / 通知文案含处置建议 |
| `test_report_flink.py` | `flink_report=None` **逐字节兼容**、卡片自动铺排、无链路不渲染分区 |
| `test_flink_routes.py` | viewer 不能改配置、跨项目 404、表单不回显 token |

命令：

```bash
.venv/bin/python -m pytest -q
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py   # 桌面端不应受影响
```

## 10. 硬边界对照（逐条自查）

| AGENTS.md §2 | 本计划怎么守 |
| --- | --- |
| 1 `core` / `iims_server` 不 import Qt | 新模块只用标准库 + `requests`；`secretstore` 走 `core.secrets` |
| 2 测试不连真实 DB / 不发真实请求 | 唯一注入点 `_client` / `_sql`；用例全部 monkeypatch |
| 3 落盘测试重定向数据目录 | 依赖 `conftest.py` autouse 夹具，不写死真实路径 |
| 4 精简不堆重复实现 | 复用 `metric_timeseries` / `alert_records` / `alert_rules` / `secretstore`，只建 3 张新表 |
| 5 路径按现值算 | 新模块不持有任何路径全局，报告路径仍由 `paths.reports_dir()` 现算 |
| 6 配置包 / 覆盖备份 | 链路配置只在表内；若后续要进导出包，另开设计（本期不碰 `bundle_*`） |
| 7 版本号单一来源 | 不新增版本号 |
| 8 换存储目录唯一入口 | 不新增路径持有者，`coreenv.bind_core_paths` 不必改 |
| 9 行级过滤在 DAO / 单 worker | 新 DAO 守 scope 首位；不新增 job 实例、不新增 worker |

## 11. 风险与规避

1. **算子名匹配脆弱**（方案 §12.1）：P0 先按 `job_name` 精确匹配 + 按算子名模糊匹配；
   匹配不到就记 `messages`「延迟指标不可得」，**绝不判红也绝不填 0**。若现场已有
   Prometheus，改走 reporter 是配置变更，不用改架构。
2. **binlog 检查依赖已登记的 DB 实例**：`db_instance_id` 必填；没登记就跳过 binlog
   项并在卡片上写「未关联源库，位点不可校验」——**不能让这一项悄悄消失**，否则用户
   会以为校验过了。
3. **`core/report.py` 是共用渲染器**：新增分区的 CSS 必须复用 `.db-card` / `.badge`，
   不引入 flex/grid（Qt 富文本预览兼容）。
4. **误报抑制需要跨轮状态**：`prior` 从 `flink_check` 最近一条取；表被清理/首次运行
   时 `prior=None`，此时只判绝对值，不判斜率（宁可少报一次，不制造假红灯）。
5. **待确认（开工前问清）**：现场是否已有 Prometheus、目标端是否含 StarRocks、
   `db_instance` 表里是否已有可复用的源库账号。这三点影响 T2 的实现分支，
   但不影响 T0 / T1 开工。

## 12. 明确不做

- 不做实时秒级监控与独立的 Flink 大屏（交给外部 Prometheus + Grafana）；
- 不做数据修复、不代用户重启作业、不自动重跑全量；
- 不接桌面端（v1.0 冻结），但保证共用报告渲染器向后兼容；
- 不把链路配置塞进 `targets.json` / `db_instances.json`（表为唯一权威）；
- 不做 P2 的一致性抽检与字段漂移比对（表字段已预留，接口留给下一期）。

## 附录 A：与评审修订版方案的冲突清单（2026-11-08 深夜补记）

| 本计划 / T0 现状 | 修订版方案 | 影响 |
| --- | --- | --- |
| `flink_restarts` 3/5（近 1h） | §6.2：现场 `fixed-delay` attempts=3 **终身不回血**；`numRestarts ≥ 1` 黄（文案「剩 N/3」）、`≥ attempts−1` 红；3/5 只在 `failure-rate` / `exponential-delay` 下用 | T0 的重启规则在该现场**永远触发不了**，必须改 |
| `oomkilled` 事件 | §12.2：`OOMKilled` 是容器状态，Standalone 拿不到；改用 heap dump 文件 + 进程 uptime + 日志 `OutOfMemoryError` + TM id 变化（#20） | T0 事件项换成 `tm_oom_signal` |
| `heap_usage_pct` 85/95 规则 | §6.2：G1 锯齿形，**不看瞬时堆%**；改看相邻两轮 Old GC 次数增量与 `GarbageCollector.All.TimeMsPerSecond` 200/500 | T0 规则删除，换成 GC 口径 |
| checkpoint 失败 1 黄 / 3 红 | §6.2：现场 `tolerable-failed-checkpoints=0`，窗口内 1 次 `FAILED` 即红（每次都吃一次重启预算）；tolerable>0 才回落到 1/3 | T0 需读容忍度分两种模式 |
| `verdict(thresholds=...)` 允许覆盖展示定级 | §6.2 声明表：展示定级**固定、不可按项目覆盖**；只有主动告警走 `alert_rules` 项目级覆盖；§12.3 第 11 项待拍板 | T0 的 override 参数可能要撤（取决于第 11 项） |
| 模块 docstring 写「阈值只有本模块一个来源，T4 从这里派生」 | §6.2：展示定级常量模块与 `dao/alert_rules.DEFAULT_THRESHOLDS` **两处、不许复刻**，默认值刻意相同 | 文案与实现都要改 |
| §8 只列 4 个告警 metric | 修订版新增 ZK quorum / JM 冗余 / 共享存储 / 安全基线 / checkpoint 保留等大量判据 | T4 阈值登记范围扩大 |
| §4 只有 `flink_link` / 凭据 / 结果三表 | 修订版要 `flink_metrics` / `zk_metrics`、两地址 `rest_url`、ZK 节点清单 | DDL 需重画 |
| T8 未区分车道 | §6.0：方案 a（轮次判级 + 定时车道只记数据）vs 方案 b；**§12.3 第 10 项实现前必须拍板** | T8 落地位置未定 |
| 凭据走 `secretstore` | §5.0：现场 **Flink REST 无认证**；凭据表可能只服务源库账号 | 可保留但不必为 Flink REST 加密 |
| 未覆盖 ZK / HA | §4.3 + §5.5 新增 Z1–Z8；§12.3 第 8 项决定 P0 能否采到 Z3–Z8 | 采集器 T2 范围扩大 |
| 报告卡片 5 项指标 | 修订版卡片含集群/ZK 区、停止态余量公式（#10）、`ErrorURL` 口径改为 sink 栈（#19） | T6 卡片规格要重写 |

## 附录 B：2026-11-09 决策与 T0 reconciliation 结果

**拍板**：§12.3 第 10 项 → **车道 a**；第 11 项 → **展示定级不漂移**（按修订版默认执行）。
决策已写回监控方案 §6.0 与 §12.3；本文件 §0.1、§3、§4、§6、§7、§8 已按决策更新。

| 附录 A 冲突 | 状态 |
| --- | --- |
| `flink_restarts` 3/5 在现场永远触发不了 | ✅ 已改：`restarts_total` + `restart_attempts` + `restart_policy_fixed_delay`；1 次黄（剩 N/3）、`≥ attempts−1` 红、预算用尽取消宽限；3/5 只在会回血的策略下用 |
| `oomkilled` 在 Standalone 拿不到 | ✅ 已改：`tm_oom_signal`（TM id 变化 / heap dump / 日志命中由采集器算好上报）；旧键不再被识别，有单测钉住 |
| 瞬时堆% 85/95 误报 | ✅ 已删：`gc_time_ms_per_sec` 200/500 + `old_gc_delta ≥ 1` 黄；`heap_usage_pct` 只展示不判级 |
| checkpoint 1 黄 / 3 红 | ✅ 已改：`checkpoint_tolerable_failed=0` 时 1 次 FAILED 即红且写明「已触发 failover、吃掉一次重启预算」；tolerable>0 才用 1/3 与连续 3 轮 |
| `verdict(thresholds=...)` 可覆盖展示定级 | ✅ 已撤参数；`DEFAULT_FLINK_THRESHOLDS` 固定，T4 派生登记到 `alert_rules`（两处来源，默认值相同） |
| 阈值来源文案说「只有本模块一个来源」 | ✅ 已改 docstring：展示侧 / 告警侧两处各自唯一来源、不许复刻 |
| §8 阈值登记范围过小 | ✅ 已按 §0.1 第 4 条与修订后 §8 表重写；`FAIL_HIT_KEYS` 项明确不进告警引擎 |
| DDL 缺 `flink_metrics` / `zk_metrics` / 双地址 | ✅ 规格已定（§0.1 第 3 条 + §4）；**完整 SQL 待 T1 落**，依赖第 2/7/8 项定稿 |
| T8 未区分车道 | ✅ 已定为车道 a：`scheduler` 只写裸指标、`executor._worker` 唯一判级点；`test_flink_lane_split.py` 钉住 |
| 未覆盖 ZK / HA | ◐ 判定层已补 P0 项（`zk_quorum_lost` → fail、`zk_node_down` → 红色预警、单台 JM 不可达 → 红色预警、集群全不可达 → fail、TM/slot 低于基线、共享存储水位/不可写/假 HA）；**Z3–Z8 待第 8 项拍板后补进同一纯函数** |
| 报告卡片 5 项指标 | ⬜ T6 待做，规格按修订版 §7 重写 |
| 凭据走 `secretstore` | ⬜ T1 决定：现场 REST 无认证，凭据表可保留但只服务源库账号 |
| 结论映射（§12.3 第 1 项） | ◐ 已参数化为 `FAIL_HIT_KEYS`，默认按 §6.1 建议表；换一组常量即可，不阻塞 |

**T0 交付**：`iims_server/flink_verdict.py`（613 行）、`tests/test_flink_verdict.py`（495 行，
50 条裸断言用例）。验证：50/50 通过、`python3 -m py_compile` 通过、Qt 边界自检为空；
本机未装 pytest，用内联 runner 直接执行，未改动任何现有代码/测试。
**T1 已解锁**；仍待第 2/7/8 项给方向（影响 T2 采集器范围，不影响 T1 基础表）。
