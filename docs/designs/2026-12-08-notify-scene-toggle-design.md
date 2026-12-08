# 项目级消息推送场景开关（巡检异常 / 运维待办 / 数据对账）设计（已实现）

- 日期：2026-12-08
- 状态：**已实现**（迁移 0048，随 `local/iims:2.0.1` 本地部署）
- 影响面：`iims_server/migrations.py`（迁移 0048）、`iims_server/models.py`（`Project`）、
  `iims_server/dao/projects.py`（`create` / `update_metadata`）、
  `iims_server/notify_policy.py`（新建）、`iims_server/notify.py`、
  `iims_server/ops_todo_notify.py`、`iims_server/sync_check.py`、
  `iims_server/web/routes_projects.py`（`update_project`）、
  `iims_server/web/templates/project_detail.html`、
  `tests/test_server_notify_scenes.py`（新建）、`tests/test_server_audit_secrets.py`
- 关联设计：`docs/designs/2026-12-07-feishu-inspection-notify-design.md`（三条链路的通知口径）、
  `docs/designs/2026-12-08-feishu-card-design.md`（卡片构建层）

## 1. 目标（一句话）

让项目管理员按项目分别开关「巡检异常 / 运维待办 / 数据对账」三条消息推送链路，
关掉的场景**不再发送**任何飞书消息，但报告、待办行、告警记录**照常生成与落库**。

## 2. 不做什么（边界）

1. **不控制生成，只控制推送**：开关不改变巡检是否执行、报告是否产出、待办是否落库、
   告警是否入库。关闭只影响"要不要发出去"。
2. **不做通道级开关**：不按飞书 / 邮件 / 企微分别配置，也不按接收群配置。
   通道选择仍由既有 `webhook` / SMTP 配置决定。
3. **不做全局开关**：不引入环境变量级的"全站静默"。开关是**项目级**的
   （不同项目对不同消息的关心程度不同），默认全开保证升级行为不变。
4. **不做时间窗 / 静默期 / 频率限制**：这些属于告警策略议题，本需求不做。
5. **不改通知内容与格式**：卡片结构、文本摘要、streak 抑制逻辑一律不动。
6. **不新增能力/角色**：配置入口沿用 `EDIT_PROJECT`，与改名 / 启停 / 导航入口同门槛。

## 3. 验收标准（Given / When / Then）

1. **默认全开（向后兼容）**
   Given 存量库升级到迁移 0048，或新建一个项目，
   When 读取 `project.notify_scenes`，
   Then 等于 `["run_failure", "ops_todo", "sync_check"]`，三条链路行为与升级前完全一致。

2. **单场景关闭生效**
   Given 项目关闭「运维待办」（`notify_scenes=["run_failure","sync_check"]`），
   When 一轮巡检产生新的待办行，
   Then 待办行照常落库（`total` 增加），但 `notify_new_todos` 返回 `sent=False`、
   `reason` 含「运维待办」，且未调用任何 `send_feishu` / `send_feishu_card`。

3. **三个全关是合法配置**
   Given 管理员在详情页取消勾选全部三个场景并保存，
   When 提交表单，
   Then 303 回跳后 `project.notify_scenes == []`（**不被回落成全开**），
   重新 GET 详情页三个复选框均未勾选；此后三条链路均不发送。

4. **旧客户端不带字段时保留原值**
   Given 一个提交体里**没有** `notify_present` 哨兵的请求（旧客户端 / 其他测试），
   When POST `/projects/{slug}` 修改项目名，
   Then `notify_scenes` 保持不变，审计 `detail` 中**不出现** `notify_scenes` 键。

5. **非法值拒绝**
   Given 手工构造请求把场景键写成未知值，
   When POST，
   Then 200 原地重渲染 + 中文错误「未知的推送场景：xxx」，DB 不落改动。

6. **判定层 fail-open**
   Given 项目行不存在 / `notify_scenes_json` 是坏 JSON / 列缺失 / 场景码未知，
   When 调用 `notify_policy.scene_enabled(...)`，
   Then 一律返回 `True`（放行）并记 WARNING，不得因配置读取失败而静默告警。

## 4. 数据变更

### 4.1 迁移 0048（`_M0048_NOTIFY_SCENE_TOGGLE`，`SCHEMA_VERSION` 47 → 48）

```sql
ALTER TABLE project ADD COLUMN notify_scenes_json
    TEXT NOT NULL DEFAULT '["run_failure","ops_todo","sync_check"]';
```

- SQLite `ADD COLUMN ... NOT NULL DEFAULT`：存量行自动回填全开，向后兼容。
- 存 **JSON 数组**，与 `enabled_modules_json` 同款口径（未来加第 4 个场景只改默认值与闭集）。

### 4.2 `iims_server/models.py`

- 三个常量单源：`NOTIFY_SCENES`（闭集）、`NOTIFY_SCENE_LABELS`（中文标签）、
  `DEFAULT_NOTIFY_SCENES`；
- `_parse_notify_scenes(raw)`：`None` / 空串 / 坏 JSON / 非数组 → 回落全开；
  **空列表保持空**（这是合法值，见 §5.1）；
- `Project.notify_scenes: list[str]`，`from_row` 经 `_get("notify_scenes_json")` 装配。

### 4.3 `iims_server/dao/projects.py`

- 导出 `PROJECT_NOTIFY_SCENES = NOTIFY_SCENES`（与 `PROJECT_NAV_MODULES` 同款）；
- `create` / `update_metadata` 增 `notify_scenes: list[str] | None = None`；
- 校验：元素必须全在闭集内（否则 `ValueError`「未知的推送场景：xxx」），**允许全关**；
- `update_metadata` 的 UPDATE 改为**动态拼 SET 子句**：现在有两个独立可选块
  （导航入口 / 推送场景），手写四条分支易漏。

### 4.4 `iims_server/notify_policy.py`（新建）

```python
def scene_enabled(slug: str, scene: str, *, conn: sqlite3.Connection) -> bool
```

- 场景码不在闭集 → WARNING + `True`；
- `SELECT notify_scenes_json FROM project WHERE slug = ?` 抛 `sqlite3.Error` → WARNING + `True`；
- 查不到行 → `True`；解析抛 `IndexError` / `KeyError` → `True`；
- 只有"项目存在且场景确实不在列表里"才返回 `False`。

### 4.5 三条链路接入

| 链路 | 接入点 | 关闭时行为 |
| --- | --- | --- |
| 巡检异常 | `notify._run_completed`（算完 streak 抑制后） | 返回 `NotifyOutcome(sent=False, reason="该项目已关闭「巡检异常」消息推送", streak=...)` |
| 运维待办 | `ops_todo_notify.notify_new_todos`（`if not candidates` 之后） | `result["sent"]=False`、`result["reason"]` 带场景名，记 INFO |
| 数据对账 | `sync_check._notify_differences`（算 link 之前） | 记 INFO 后 `return` |

统一用**中文场景名**写 reason，便于日志与页面直接展示。

### 4.6 页面与路由

- `routes_projects.update_project` 新增三个 `notify_*` Form 字段 + **`notify_present` 隐藏哨兵**
  （浏览器全不勾选时不发字段，与老客户端字节相同，只能靠哨兵区分）；
- 审计 `detail["notify_scenes"]` **仅在带哨兵时写入**；`DETAIL_KEYS["update_project"]` 同步登记；
- `project_detail.html` 元数据表单内新增「消息推送」fieldset（跨整行，三个 checkbox），
  说明文案写明「关闭后不再推送消息，报告与待办仍正常生成」。

## 5. 实现要点

1. **空列表是合法值**：DAO 判空必须 `is not None`，不能 `if notify_scenes`
   （否则用户关掉全部推送后刷新页面勾又回来了）。三态：未提供 / 空 / 有值。
2. **fail-open 而非 fail-closed**：漏发一条告警的代价远大于多发一条，
   配置读取的任何异常都放行。
3. **生成与推送解耦**：判定层放在"已经决定要发"之前、业务写入之后，
   保证关开关不影响落库。
4. **streak 抑制仍在开关之前**：关闭开关时不重置 streak，恢复开关后按既有逻辑继续抑制，
   不会因为关过一阵就突然补发。

## 6. 风险点

| 项 | 回答 |
| --- | --- |
| **权限** | 复用 `EDIT_PROJECT`，与改名/启停同门槛；无新增能力。 |
| **并发** | SQLite 单写事务列级原子，last-write-wins（与既有 name/enabled 一致）。 |
| **外部依赖** | 无。判定层只读本库一行，不引入网络调用。 |
| **数据迁移** | `ADD COLUMN ... DEFAULT` 自动回填全开；坏 JSON 由解析层回落全开，不 500。 |
| **误静默风险** | 由 fail-open + 页面显式勾选态 + 审计 detail 记录共同兜住；关闭动作在审计中可追溯。 |
| **哨兵遗漏** | 若新客户端漏带 `notify_present`，表现为"改了没生效"（不静默清空），方向安全。 |
