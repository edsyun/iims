# 运维待办增量：自动关闭 + 双通道通知 设计（规格）

- 状态：设计稿（随本提交实现）
- 版本：v1.3 候选
- 日期：2026-11-13
- 基线：[运维待办闭环设计](2026-11-13-ops-todo-closure-design.md)（已实现，`3ddaa2b4`）+
  [第二份设计稿的差异提案](2026-11-13-ops-todo-closed-loop-design.md)（文首注记的①②两项）
- 边界：**在现有 0029 表上加列，不换状态机**（pending/acknowledged/resolved 不变）；
  差异点 ③（item_result 数据源）与 ④（四元组键）**不采纳**——换数据源/键是重构不是增量，
  且现有五分区覆盖比 item_result（仅 http/db）更全。

## 1. 吸收什么、不改什么

| 差异点 | 处置 | 理由 |
| --- | --- | --- |
| ① 自动关闭 | **吸收** | "恢复"是巡检结论能机器判定的事实，人工代点只会让待办堆积 |
| ② 双通道通知 | **吸收**（模型适配后，见 §3） | 新问题唤起是待办闭环缺的最后一块 |
| ③ item_result 数据源 | 不采纳 | 内存对象挂钩已在位且覆盖五分区；换轨是重构 |
| ④ 四元组键 / occurrence | 不采纳 | 对象级键已承载"同对象唯一未结"语义；换键破坏存量数据 |

## 2. 自动关闭（零新列）

- **触发**：`sync_from_run` 扩展为收集五分区**全集**（`verdict` + 原因摘要）：
  本轮 `fail` 的键 → 既有 upsert 分支；本轮 `ok` 的键 → 同键**未结行**
  （pending/acknowledged）自动 `resolved`：`resolve_note='巡检已恢复'`、
  `resolved_by=''`（空 = 系统动作，页面可辨识）、**已 resolved 的行不动**。
- **本轮未出现的键不动**（照第二稿 §6.2）：检查项被禁用/删除 ≠ 问题恢复，
  由人工关闭——自动关闭未出现键会把配置变更误判成恢复。
- **审计**：新动作 `ops_todo_auto_closed`（`user_id`/`ip` 留空、
  `detail = {"todo_id", "run_id", "scheduled": True}`）——走**定时轮次同一例外口径**
  （`test_server_audit_secrets.py:111` 的 `scheduled` 标记放行），绝不伪造系统用户。
  `ACTION_LABELS` / `DETAIL_KEYS` 同步登记。自动生成（insert 事件）同样补审计
  `ops_todo_generated`（同键集形状）——此前"自动动作不写审计"的口径修正为：
  **状态变化可追溯，通知才分报忧**。
- 零新列：自动关闭可由 `resolved_by='' + resolve_note` 推导，不落冗余派生状态。

## 3. 双通道通知（迁移 0030 加一列）

### 3.1 时机（与第二稿的关键模型差异，如实声明）

第二稿是 **reopen 模型**（closed 行重开 + `occurrence+1`），12h 抑制存行上即可。
现有实现是**新行模型**（resolved 后再 fail 插新 pending 行）——新行天生没有
`notified_at` 历史，"恢复后立刻复现"的 flappy 场景（fail→ok→fail 每 10 分钟）
会在**自动关闭 + 新行通知叠加下每轮刷一条**。为此：

- **通知候选 = insert 事件**（新 pending 行；更新未结行绝不通知）——与第二稿同；
- **抑制跨行继承**：插入新行时，把**同键上一行**（任意状态、最新 `updated_at`）的
  `notified_at` 带过来作初始值——flappy 场景下 12h 内的新行继承旧抑制，只响一次；
- 判定照稿子 §8.1：`now - notified_at < 12h` 跳过；**双通道任一成功才写**
  `notified_at`（F-04 同款，两个都失败留给……**无重试**：待办在页面常驻可见，
  通知只是唤起，失败原因进日志——见 §3.4 的取舍声明）。

### 3.2 迁移 0030（单列）

```sql
ALTER TABLE ops_todo ADD COLUMN notified_at TEXT NOT NULL DEFAULT '';
```

抑制依据 + 页面可推导"是否已唤起"。通道明细（哪条成功/失败原因）只进日志，
不上列——`alert_records` 的三列是告警审计需要，待办的通知是尽力而为的旁路。

### 3.3 公共发送层（照第二稿 §8.3，分层原样吸收）

- **`iims_server/project_notify.py`（新）**：
  - `decrypt_webhook(slug, *, conn) -> tuple[str, str]`——把 `notify._webhook_for`
    的解密逻辑上移为公开 API；`notify.py` 改薄调用，**其策略逻辑一行不动**；
  - `send_project_notice(slug, *, conn, text, html_body, *,
    send_feishu=None, send_email=None) -> ProjectNoticeOutcome`
    （`{feishu_sent, email_sent, reasons}`）——飞书走
    `core.share.send_feishu_webhook`；SMTP 走 `email_notify.send_plain_notice`
    （新增公开包装，内部 `_send_via_smtp`，`retries=0` 不重试——**不复用**
    `send_alert_email`/`send_threshold_alert_email`，两者绑死告警格式与重试语义）。
    双通道独立失败、互不阻断、全兜底。
- **`iims_server/ops_todo_notify.py`（新）**：候选行 → 抑制判定 → 组装中文文案
  （`【运维待办】<项目名>：<对象> 巡检异常（摘要）` + 待办页直链，
  `IIMS_BASE_URL` 按调用时读环境变量）→ `send_project_notice` → 回写
  `notified_at`。不碰凭据解密与 SMTP 细节。
- **`email_notify.send_plain_notice`**：`load_smtp_config` 出 config 后的通用发送
  入口；SMTP 未配置返回结构化原因（与 `send_weekly_report_email` 同款降级）。

### 3.4 已知代价（照第二稿 D4 如实声明 + 本稿新增一条）

同一 fail 项可能惊动三条链路：轮次异常通知（24h 抑制）、主动告警邮件（12h）、
待办通知（仅 insert 事件）。缓解：①只在 insert 时发；②12h 跨行继承抑制
（本稿新增，覆盖 flappy 场景——第二稿靠 reopen 行保留 `notified_at` 达成同样效果）；
③文案前缀「运维待办」可区分；④三条链路抑制状态互不读写。
**取舍声明**：通知失败不重试（与第二稿"下一候选重试"不同）——待办是常驻页面状态，
重试的边际价值低，换取钩子路径零状态。

## 4. 执行器挂钩（扩展既有段）

`executor._worker` 的既有兜底段（`store_run_results` 之后）扩为三步，整体仍在一个
try/except 里：

1. `ops_todo.sync_from_run(...)`——签名扩展：内部收集 fail 集（upsert）+ ok 集
   （自动关闭）+ **insert 事件行清单**，返回 `(total, created_rows)`；
2. `ops_todo_notify.notify_new_todos(slug, conn, created_rows, run_id=run_id)`——
   抑制判定 + 双通道 + 回写（内部全兜底，不外抛）；
3. 各自动动作审计在 DAO 事务内落（`ops_todo_generated` / `ops_todo_auto_closed`）。

`stopped` / `skipped` 轮仍不挂钩。

## 5. 页面

- 列表行**不新增列**（通知状态不上 UI——尽力而为的旁路不上台面）；
- 自动关闭的行照常显示「已处理 + 处置：巡检已恢复」，`resolved_by` 空即系统动作
  （模板已按空值渲染，零改动）；
- 首页「未关闭待办」聚合区（第二稿 §9.4）**不在本增量**（正交小迭代，另行立项）。

## 6. 权限与审计汇总

| action | 触发 | user_id / ip | detail |
| --- | --- | --- | --- |
| `ops_todo_generated` | 执行器新插行 | 空 + `scheduled: True` | `todo_id, run_id, source_kind, source_key` |
| `ops_todo_auto_closed` | 执行器恢复关闭 | 空 + `scheduled: True` | `todo_id, run_id` |
| `claim_ops_todo` | 人工认领（已有） | 真实用户 + ip | 不变 |
| `resolve_ops_todo` | 人工关闭（已有） | 真实用户 + ip | 不变 |

`ACTION_LABELS` + `DETAIL_KEYS` 同步登记；自动动作的行由 `tests/test_server_ops_todo.py`
造（`audit_secrets` 守卫按 `scheduled` 标记放行，照 `start_manual_inspection` 先例）。

## 7. 验收标准（AC）

- **AC1** 自动关闭：fail 行 → 下一轮同对象 ok → 自动 resolved（note=「巡检已恢复」、
  resolved_by 空）+ 审计 `ops_todo_auto_closed`；已 resolved 的行不动。
- **AC2** 本轮未出现的键不动（pending 保持 pending）。
- **AC3** 通知：insert 事件触发双通道（假 send 捕获文案含「运维待办」前缀与对象名）；
  更新未结行不通知；任一通道成功写 `notified_at`；两通道独立失败互不阻断。
- **AC4** 跨行抑制：flappy 序列（fail → ok 自动关 → 12h 内再 fail 新行）第二行
  继承旧 `notified_at` → 不再通知；12h 后的新行照常通知。
- **AC5** `decrypt_webhook` 上移后 `test_server_notify` 全量回归绿（notify 策略零变化）。
- **AC6** `send_plain_notice`：SMTP 未配置降级、假 SMTP 捕获消息结构。
- **AC7** 审计三动作（generated/auto_closed/claim/resolve）键集与标签守卫绿。
- **AC8** 全量离线测试通过。

## 8. 模块改动清单

| # | 文件 | 改动 |
| --- | --- | --- |
| 1 | `migrations.py` | 0030：ops_todo 加 `notified_at` 一列 |
| 2 | `dao/ops_todo.py` | `sync_from_run` 扩展（ok 集 → 自动关闭 + 审计；insert 继承 notified_at；返回 created_rows）；`_upsert_one` 相应分支 |
| 3 | `project_notify.py`（新） | `decrypt_webhook` / `send_project_notice` |
| 4 | `notify.py` | `_webhook_for` 改薄调用（策略一行不动） |
| 5 | `email_notify.py` | `send_plain_notice` 公开包装 |
| 6 | `ops_todo_notify.py`（新） | 候选 → 抑制 → 文案 → 双通道 → 回写 |
| 7 | `executor.py` | 挂钩段扩为三步（§4） |
| 8 | `dao/audit.py` | `ACTION_LABELS` + 两自动动作 |
| 9 | `tests/test_server_audit_secrets.py` | `DETAIL_KEYS` 两键 |
| 10 | `tests/test_server_ops_todo.py` | 扩展用例（AC1-AC4、AC7） |
| 11 | `tests/test_server_project_notify.py`（新） | 公共层与 send_plain_notice（AC5/AC6） |

## 9. 刻意不做

- 不做首页「未关闭待办」聚合区（正交，另行小迭代）。
- 不做通知重试（§3.4 取舍：待办常驻可见，失败原因进日志）。
- 不做 reopen / occurrence（第二稿模型，与现有新行模型不兼容）。
- 不做批量关闭 / 删除接口（同基线设计 §3）。
