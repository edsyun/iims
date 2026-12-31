# 运维待办闭环 设计（规格）

- 状态：设计稿（随本提交实现）
- 版本：v1.3 候选
- 日期：2026-11-13
- 来源：v1.2 路线图规划（`../_archive/2026-12-21-process/plans/2026-11-13-v1.2-roadmap-planning.md`） §3 提案 1（价值 ★★★）

## 1. 背景（现状事实）

- 首页工作台的「运维待办」是**派生只读**展示：`overview.py:6` 自述"服务端没有人工待办表，
  照抄就会变成一屏假数据"，`:327` 起「需要关注」从巡检结果现算（异常项目 / 超阈值主机 /
  从未巡检项目）——发现之后没有去处：无法认领、无法记录处置、无法闭环。
- 告警（`alert_records`）是**通知事件**：三态 pending/acknowledged/resolved、12h 抑制、
  无认领人概念——它是"告诉你出事了"，不是"这件事谁在处理、怎么收的尾"。

## 2. 目标

1. 巡检轮次里判 `fail` 的对象（HTTP 目标 / 数据库实例 / Flink 链路 / RocketMQ 集群 /
   K8s 集群）**自动生成一条待办**（同对象未结行唯一），持续 fail 只更新不刷屏。
2. 项目成员可在「运维待办」页**认领**（pending → acknowledged）与**关闭**
   （→ resolved，附处置说明），全程审计；同对象关闭后再次 fail 生成**新一轮**待办
   （历史行保留）。
3. 与各分区报告互链：待办行带 `first_run_id` / `last_run_id`，直接跳当轮报告预览。

## 3. 非目标

- **主机不生成待办**：host 采集失败不计入整轮 verdict（单向降级，AGENTS §4.4），
  超阈值主机已由工作台「需要关注」派生展示——两处口径对齐，不另造第三套。
- 不做自动关闭（连续 N 轮 ok 自动 resolved）：闭环语义是**人工确认**，机器代关会让
  "确认"失去意义；恢复与否由人在关闭说明里写。
- 不动工作台 `_watch`（派生总览与工作队列互补：前者一屏扫全局，后者进项目处理）。
- 不做待办详情页：列表行内已含全部字段（来源/对象/摘要/时间/报告反链/操作），
  照告警列表页的"行内即信息"模式。
- 不做 JSON API（页面表单先行；外部系统消费走未来的 OpenAPI Token 迭代）。

## 4. 数据模型（迁移 0029）

```sql
CREATE TABLE IF NOT EXISTS ops_todo (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id    TEXT NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    source_kind   TEXT NOT NULL CHECK(source_kind IN (
                      'http_target','db_instance','flink_link',
                      'rocketmq_cluster','k8s_cluster')),
    source_key    TEXT NOT NULL,          -- 目标名 / 实例名 / 链路名 / 集群名
    title         TEXT NOT NULL,          -- 「<对象> 巡检异常」
    detail        TEXT NOT NULL DEFAULT '',  -- 最近一次 fail 的原因摘要（messages 首条）
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK(status IN ('pending','acknowledged','resolved')),
    claimed_by    TEXT NOT NULL DEFAULT '',
    claimed_at    TEXT NOT NULL DEFAULT '',
    resolved_by   TEXT NOT NULL DEFAULT '',
    resolved_at   TEXT NOT NULL DEFAULT '',
    resolve_note  TEXT NOT NULL DEFAULT '',
    first_run_id  INTEGER,                -- 首次发现的轮次（报告反链）
    last_run_id   INTEGER,                -- 最近仍 fail 的轮次（刻意无外键：
                                            -- 轮次 180 天清理后待办仍在，反链 404 可接受，
                                            -- 与 flink_check / slow_sql_history 同款取舍）
    first_seen_at TEXT NOT NULL DEFAULT '',
    last_seen_at  TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX idx_ops_todo_project ON ops_todo(project_id, status, updated_at DESC);
-- 同对象**至多一行未结**（pending/acknowledged）：部分唯一索引，与 host_agent 的
-- 部分唯一索引同一手法。resolved 行不限——同对象关闭后再 fail = 新一轮问题，插入新行。
CREATE UNIQUE INDEX idx_ops_todo_open
    ON ops_todo(project_id, source_kind, source_key) WHERE status != 'resolved';
```

## 5. 自动生成（`ops_todo.sync_from_run`，executor 挂钩）

数据流：`executor._worker` → `store_run_results`（终态已可见）之后、`_notify` 之前
（`executor.py:431-442` 之间）→ `ops_todo.sync_from_run(...)` → upsert。

- **输入**：本轮各分区的 fail 清单——HTTP（`TargetCheck.verdict=='fail'`，标识
  `target.name`，原因取 `messages` 首条）、DB（`DbCheck.verdict`，`instance.name`）、
  Flink / RocketMQ / K8s（`check.verdict=='fail'`，链路名 / 集群名）。host 不进（§3）。
- **upsert 语义**：
  - 同键**未结行**存在 → 只更新 `detail / last_run_id / last_seen_at`（不动 status、
    不动认领人——持续 fail 是同一件事，刷屏式重建会丢认领）；
  - 同键无未结行（含历史全 resolved）→ 插入新 `pending` 行；
  - 部分唯一索引兜底并发。
- **单向降级**：`sync_from_run` 整体 try/except（照 `timeseries` 先例），待办生成失败
  绝不拖垮巡检；`stopped` / `skipped` 轮不生成（`_finish_safely` 路径不挂钩）。
- 同步口径不落 verdict 派生状态进 `item_result`：待办是工作队列不是巡检结论，
  "落盘那份与重建那份分叉"的约束不受影响。

## 6. 状态流转与权限（对齐告警状态流转）

```
pending ──认领──▶ acknowledged ──关闭──▶ resolved
   └──────────────关闭──────────────▶
```

| 动作 | 路由 | 能力 | 审计 |
| --- | --- | --- | --- |
| 查看列表 | `GET /projects/{id}/todos` | `VIEW_REPORTS` | 无 |
| 认领 | `POST /projects/{id}/todos/{todo_id}/claim` | `RUN_INSPECTION` | `claim_ops_todo` |
| 关闭 | `POST /projects/{id}/todos/{todo_id}/resolve` | `RUN_INSPECTION` | `resolve_ops_todo` |

- 写操作 `check_csrf`（CSRF AST 守卫自动覆盖）；非法流转（重复认领 / 关已关闭）DAO 层
  返回 no-op，页面 flash「状态已变化，请刷新」**不报错**。
- 关闭需填 `resolve_note`（处置说明，一行文本）；认领人可再认领覆盖吗——**不允许**：
  acknowledged 行再点认领是 no-op（要换人先关闭重开，语义简单）。
- 标签登记：`ACTION_LABELS` 补「认领运维待办 / 关闭运维待办」。

## 7. 页面与导航

- 入口：项目二级导航**第 12 入口**「运维待办」（`_project_nav_macro.html` entries 一行 +
  `tests/test_server_web_project_entries.py` 守卫同步）。
- 列表页（服务端渲染，照 `routes_alert_pages` 模式）：状态筛选闭集合 + 分页
  （`_PAGE_SIZE=20`）；行 = 状态徽标 / 来源中文 / 对象 / 摘要 / last_seen / 报告反链
  （`/runs/{last_run_id}/report/preview`）/ 认领与关闭按钮（`can_manage = RUN_INSPECTION
  in capabilities` 控制，viewer 只读）。
- 顶部计数条：pending / acknowledged / resolved 三档计数（`counts`）。

## 8. 验收标准（AC）

- **AC1** upsert：同键两轮 fail → 仍一行未结，`last_run_id` / `last_seen_at` 前进、
  认领人不动；resolved 后再 fail → 新 pending 行（旧行不动）。
- **AC2** 部分唯一索引：手工并发插两条同键未结行被拒。
- **AC3** 状态机：pending→acknowledged→resolved 全程审计各一行（标签正确）；
  重复认领 / 关已关闭是 no-op。
- **AC4** executor 集成：一轮含 HTTP fail + DB fail 的巡检 → 待办自动生成两行、
  报告反链指向当轮 run。
- **AC5** 页面：viewer 只读无按钮；管理员认领/关闭成功并回 flash；关闭必填 resolve_note；
  缺 CSRF 400；状态筛选闭集合外值回默认。
- **AC6** 导航入口 12 个，守卫测试绿。
- **AC7** 全量离线测试通过（含 schema shape 守卫、写路由清单、audit labels）。

## 9. 测试策略（全部离线）

新增 `tests/test_server_ops_todo.py`：DAO upsert/状态机/部分唯一索引（AC1-AC3）、
`sync_from_run` 边界（空轮 / 各分区 fail / stopped 不挂）、页面路由（AC5，仿
`test_server_alert_rules_page.py` 的登录+CSRF 模式）；executor 集成（AC4，用现有
假引擎 worker 测试模式）。守卫同步：写路由清单 + `_form_for`、schema shape、
导航入口守卫。

## 10. 刻意不做

- 主机待办（§3，与整轮 verdict 口径一致）。
- 自动关闭 / 提醒升级（"过期未处理"的催办另行立项——先让闭环本身跑起来）。
- 待办编辑 / 重新指派（换人 = 关闭重开，语义简单）。
- 跨项目待办聚合页（项目级隔离是承重语义）。
