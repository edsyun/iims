# 巡检轮次明细进度（一键巡检实时逐项清单 + 阶段可见）——实现提示词（2026-11-22）

> **状态：已实现**（2026-11-22）。决策点 D1–D10 已拍板并落地；实现形态见 AGENTS.md 能力表
> 「S3 巡检执行器」条目。**与提示词的差异**：
> 1. S1 的 `_RunProgress` 并入既有 `_Progress`（本文允许"可合并也可组合"）：一个对象同时承担
>    "汇总写库"与"明细注册表"，`register_roster` 取代 `set_total`（连同无调用方的 `flush` 一并删除）；
> 2. `finalize` 段中文标签定为「生成报告与收尾」；
> 3. 其余（内存注册表 / enabled 口径 / 回调只用 `check` / status.json 旧键不动 / 终态从
>    `item_result` 渲染 / 项目页运行中提示）均按本文落地。
> 本文件是投给编码代理（或实现方 AI）的完整提示词，按「无人值守可执行」标准编写。
> 决策点 D1–D10 已在本文拍板（默认取舍已给出理由，实现者不必再问）。
> **不含任何凭据**；实现产物零数据库迁移、零新第三方依赖。

---

## 0. 一句话目标

一键巡检（`POST /projects/{id}/inspect/http` → 落到 `/runs/{run_id}` 详情页）运行期间，
在进度条**下方实时显示逐项明细**：每个应用检查项 / 数据库实例一行（待检灰 → 完成后出结论与耗时，
异常标红），并显示「当前阶段」（应用巡检 → 数据库巡检 → 主机采集 → Flink → RocketMQ → K8s → 收尾），
让"慢在哪一步、卡在哪个目标"一目了然；轮次结束后同一份明细从 `item_result` 落库数据服务端渲染、长期可查。

## 1. 为什么做 / 不做什么

**现状（已核实，勿重复探查）**

| 事实 | 位置 |
| --- | --- |
| 轮次表已有 `progress_done` / `progress_total` 两列；`update_progress` 只在行仍 `running` 时生效 | `iims_server/dao/inspection_runs.py` |
| `_Progress` 把引擎回调 `on_progress(done, total, check)` 的**第三个参数 `check` 丢弃**——`check` 就是刚完成的 `TargetCheck`（`.target.name/.verdict/.elapsed_ms`）或 `DbCheck`（`.instance.name/…`），逐项信息在回调时刻就能拿到 | `iims_server/executor.py` `_Progress.callback` |
| worker 只在**开始**写 `0/N`（`set_total`）、**结束**写 `N/N`（`finish`）；`_Progress.flush()` 全仓**零调用** ⇒ 整个 HTTP+DB 阶段页面进度条停在 0 不动，跑完瞬间跳满 | `iims_server/executor.py` `_worker` |
| 引擎回调的 `total` 只数 **enabled** 项；停用项不回调、不进报告 checks。而 `set_total` 传的 `total_items = len(http_items) + len(db_items)` **含停用** ⇒ 有停用项时 `0/N` 口径与真实应检数不符 | `iims/core/inspection_runner.py` `run_concurrent_inspection`（`enabled` 过滤）vs `executor._worker` |
| HTTP 与 DB 两个引擎先后共用同一个 `_Progress`：HTTP 回调 `(done, http_total)` 之后 DB 引擎从 `(1, db_total)` 重新计数 ⇒ 回调的 done/total 参数在合并场景**语义已断裂**，只有 `check` 可靠 | `executor._run_core` |
| 主机 / Flink / RocketMQ / K8s 采集与 AI 摘要在 HTTP+DB 之后、**完全不在进度口径里**；其中 agent 上报主机等待最长 90s（`AGENT_REPORT_WAIT_SECONDS`）、AI 摘要最长一个 gateway 超时（30s）——这两段正是"卡住"感的来源，却什么都不显示 | `executor._worker` |
| 轮询端点已存在：`GET /runs/{run_id}/status.json` 返回 `{status, done, total, kind}`，已走 `_visible_run`（scope 过滤 + `VIEW_REPORTS`）；`run_detail.html` 已有 3s 轮询 JS、终态整页刷新 | `iims_server/web/routes_inspection.py` / `templates/run_detail.html` |
| 终态逐项结果已有落库通道：`store_run_results` 把 HTTP/DB 每项一行写进 `item_result`（kind/name/verdict/elapsed_ms） | `executor.store_run_results` / `dao/item_results.py` |
| 单 worker + 进程内调度是硬约定（禁多 worker）；启动期孤儿 running 行由 `list_stuck` + `mark_orphan_fail` 收成 fail | `AGENTS.md §2` / `dao/inspection_runs.py` |

**缺口（本特性要补的）**
1. 运行中只有总数计数且中途不推进，看不到哪个目标完成了、哪个还没轮到。
2. 主机 / Flink / RocketMQ / K8s / AI 收尾阶段不可见，"正在等什么"无从知晓。
3. 轮次结束后详情页只有报告链接，没有一份"逐项结论"速览。

**明确不做**
- 不改采集并发、超时、分批等任何性能口径；不改 `verdict` / `warnings` / 阈值（本特性是纯展示层）。
- 不建新表、不做数据库迁移：运行中进度**不落库**（D1），终态明细复用既有 `item_result`。
- 不做 WebSocket / SSE：沿用既有 3s fetch 轮询先例（页面零框架 vanilla JS）。
- 不做逐项「进行中」状态：`ThreadPoolExecutor` 没有单项开始信号，**拿不到不冒充**（两态：待检 → 已完成）。
- 不做主机逐台、Flink/RocketMQ/K8s 逐集群的采集内粒度进度（那需要把回调埋进 `ssh_collector` /
  `*_collect.dispatch` 内部，收益低；阶段级标签已覆盖"卡在哪一段"）。记为未来增强，不在本期。
- 不做全局多项目巡检看板（哪个项目在跑、哪些被跳过）——与"全局并发 1、忙时跳过"的调度语义相关，
  应另立专题设计，本期不顺手做。
- 桌面端（`iims/ui`，v1.0 冻结）零改动。

## 2. 设计决策（已拍板）

- **D1 进度状态存内存，不落库**：`executor` 模块级注册表 `_RUN_PROGRESS: dict[int, _RunProgress]`，
  用既有的 `_META_LOCK` 保护（它与 `INSPECTION_LOCK` 是两码事，别混）。理由：① 单 worker 进程是硬约定，
  内存即权威；② worker 线程在引擎内部**无法中途写库**（回调在别的线程触发，本就只能记内存）；
  ③ 进程重启 ⇒ 孤儿行被 `mark_orphan_fail` 收成 fail，内存明细消失与终态天然一致，无需持久化。
  worker `finally` 里随 `_stop_events.pop` 一并清理注册表（泄漏守卫测试钉住）。
- **D2 逐项两态**：`待检` → `已完成`（带 `verdict` + `elapsed_ms`）。不做「进行中」。
- **D3 阶段七段、worker 现 set**：`http` / `db` / `host` / `flink` / `rocketmq` / `k8s` / `finalize`
  （finalize = 告警检测 / 时序 / 趋势 / AI 摘要 / 报告落盘）。中文标签表 `PHASE_LABELS` 只住
  `executor.py`（单一来源）；无工作的阶段直接跳过（如未登记 Flink 链路的项目不显示该段）。
  `host` 段文案如实注明「上报模式主机最长等待 90 秒」（引用常量，不手抄数字）。
- **D4 逐项数据只取回调的 `check`**，忽略回调的 `done/total`（跨引擎已断裂，见现状表第 5 条）。
  `TargetCheck` / `DbCheck` 用 duck typing 区分（`check.target` / `check.instance`），core 侧零改动。
- **D5 `status.json` 只加键不改键**：`{status, done, total, kind}` 保持原样；
  新增 `phase` / `phase_label` / `phase_elapsed_seconds`（服务端现算，避免客户端时钟偏差）/
  `run_elapsed_seconds` / `disabled_count` / `items: [{kind, name, verdict|null, elapsed_ms|null}]`
  （顺序 = 应用在前、数据库在后，与报告一致）。`done/total` 运行中优先取内存注册表，
  无注册表条目（极小窗口 / 重启边缘）回落 DB 行。
- **D6 明细区渲染一处形状两份数据**：运行中由 JS 用 `status.json` 增量重建（**必须 `createElement` /
  `textContent` 建 DOM——名称是用户可控字符串，`innerHTML` 拼接是存储型 XSS**）；终态由服务端从
  `item_result`（`results_dao.list_for_run`）渲染同一形状。分组头「应用巡检 N 项 / 数据库巡检 N 项」，
  行 = 名称 | 状态 pill（待检灰 / 正常青 `status-ok` / 异常红 `status-fail`）| 耗时。
  列表容器**定高滚动**（先例：首页 `.portal-cards .portal-items`），异常计数在分组头右侧标红。
- **D7 项目页运行中提示**：该项目存在 `running` 轮次时，「一键巡检」卡片显示
  「正在巡检（阶段标签）→ 查看明细进度」链接，替代可点击的巡检按钮（防重复点击得 skipped）。
  新增只读 DAO `runs_dao.latest_running(scope, slug, *, conn)`——**scope 第一位置参数无默认值**
  （`test_every_scoped_dao_function_puts_scope_first_without_default` 守卫会扫到它）。
  `inspect_all_card` 宏加可选关键字参数（默认 `None`），既有调用点零破坏。
- **D8 `set_total` 口径修正**：`total_items` 改为 **enabled 数**（与引擎回调 total 一致）；
  停用项数量单独文案「停用跳过 N 项」，不混进 total、也不进明细清单。
- **D9 权限 / CSRF / 审计零变化**：`status.json` 与 `run_detail` 已走 `_visible_run`（scope + `VIEW_REPORTS`）；
  本特性**无新写路由**（仅读查询），无新审计动作。
- **D10 兼容**：`_Progress()` 纯汇总模式（无 run_id）行为不变——假引擎测试桩不感知本特性；
  DB 的 `progress_done/progress_total` 照旧写 `0/N`（开始）与 `N/N`（结束），旧读侧不受影响。

## 3. 实施步骤

**S1 执行器：内存进度注册表**（`iims_server/executor.py`）
- 新增 `_RunProgress`（每 run 一个）：`register_roster(http_items, db_items)`（enabled 项建
  `{kind, name, state, verdict, elapsed_ms}` 清单并写 `0/N` 进 DB）、`record_item(check)`
  （回调线程只改内存，`_META_LOCK` 内）、`set_phase(key)`（worker 线程在阶段间调用）与
  `snapshot()`（路由轮询取只读快照 dict）。
- 模块级 `_RUN_PROGRESS` + 复用 `_META_LOCK`；`_worker`：load 完 items 后 `register_roster`
  （替换现 `set_total` 调用，口径改 enabled，见 D8）；各阶段前 `set_phase(...)`；
  `finally` 里 `pop` 注册表。
- `_Progress` 与 `_RunProgress` 的关系自定（可合并也可组合），约束只有两条：
  纯汇总模式（无 run_id）行为不变；回调线程绝不碰 sqlite 连接。
- `PHASE_LABELS` 中文表 + host 段的 90s 文案（引用 `AGENT_REPORT_WAIT_SECONDS`）。

**S2 路由：轮询载荷与终态明细**（`iims_server/web/routes_inspection.py`）
- `run_status_json`：按 D5 扩展 payload（`executor.live_progress(run_id)` 或直接快照函数；
  与 DB 行合并，旧键原样）。
- `run_detail`：运行中 → 传 `executor` 快照做初始渲染；终态 → 传 `results_dao.list_for_run`
  的 http/db 行（过滤 kind、按 ordinal 排序）；`skipped` → 无明细。
- 新增 `runs_dao.latest_running`（D7），`routes_projects` 项目详情传入一键巡检卡片。

**S3 模板**（`templates/run_detail.html` + `_run_status_macro.html`）
- 进度条下方加「巡检明细」区（D6 形状）；运行中保留既有 3s 轮询 JS，扩展为同时更新
  计数、阶段行与明细列表（DOM API 建 行，禁止把数据拼进 HTML/JS 字符串字面量——
  `test_no_template_interpolates_into_inline_js_strings` 形状守卫在）。
- `inspect_all_card` 加可选参数渲染运行中链接（D7）。

**S4 测试**（全部离线，`tests/test_server_inspection.py` 扩展 + 新增；不连真实目标）
- 假引擎 / monkeypatch `_run_core` 按项触发回调 → 注册表逐项更新、`status.json` 新形状正确、
  旧键不变。
- 中途推进：回调若干项后轮询应见 `done` 增长（修复「0/N 卡死」的回归钉）。
- enabled 口径：含停用项时 `total` = enabled 数、`disabled_count` 正确（回归钉 D8）。
- 清理：轮次终态（ok/fail/stopped）后注册表无残留条目（泄漏守卫）。
- 停止路径：stop 后快照 status=stopped、items 保留部分完成态到清理为止，页面 reload 到终态。
- XSS 守卫：名称含 `<script>` 的检查项，JS 渲染与终态服务端渲染均不产生可执行标签。
- `latest_running`：scope 过滤（越权项目不返回）、多轮并列取 id 最大。
- 既有执行器测试全部保持绿（`_Progress` 纯汇总模式不破坏）。

**S5 文档回写**
- `AGENTS.md`：能力表「S3 巡检执行器」条目补一句明细进度注册表与 `PHASE_LABELS` 单一来源；
  `docs/dev/architecture.md` 模块清单同步。
- 本文件顶部状态改「已实现」，与实现差异照惯例回写本文。

## 4. 验收标准（DoD）

1. 一键巡检后落在 `/runs/{id}`：进度计数**中途逐项推进**（不再 0/N 卡满全程），
   进度条下方逐项清单实时更新，完成行显示结论与耗时、异常红色、分组头有异常计数。
2. 「当前阶段」随实际推进切换（应用巡检 → … → 收尾）；含 agent 上报主机的项目，
   主机阶段文案如实说明最长等待 90 秒。
3. 轮次终态后详情页保留同一形状的明细（服务端渲染自 `item_result`），老轮次（无逐项行）优雅降级。
4. 项目页一键巡检卡片在该项目有 running 轮次时显示「正在巡检 → 查看明细进度」且按钮不可重复提交。
5. 零迁移、零新依赖、零桌面端改动；`.venv/bin/python -m pytest -q` 与
   `.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py` 全绿。

## 5. 红线与边界

- 不改 `INSPECTION_LOCK` 语义（注册表只配 `_META_LOCK`）；回调线程绝不写 sqlite。
- `status.json` 旧键形状逐字节兼容（现网页面在用）。
- 用户可控文本（检查项名称）渲染必须转义 / DOM API，服务端 Jinja 自动转义照旧。
- 快照只含本 run 自己的明细，越权访问仍由 `_visible_run` 的 scope 过滤挡（不变）。
- 停止 / 异常兜底路径必须清理注册表；`_Progress` 无 run_id 模式零行为变化。
- 全程中文文案、可操作；不新增任何阈值数字（本特性无阈值）。
