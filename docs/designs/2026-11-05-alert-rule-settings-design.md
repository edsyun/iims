# 告警规则设置（阈值可配置）设计（规格）

- 状态：已实现并合并至 `develop`（`5da730c`，验收 36/36 通过）
- 版本：v1.1.2
- 日期：2026-11-05
- 负责人：产品经理

## 1. 背景

当前 v1.1.1 的告警阈值全部写死在代码里：

- 主动告警（告警管理页 + 告警邮件）默认值在 `iims_server/dao/alert_rules.py` 的
  `DEFAULT_THRESHOLDS`：磁盘 70/90、内存 80/90、CPU 70/85、数据库连接数 60/80；
- `alert_engine.check_host_alerts()` 每轮巡检后只检查 `disk_usage` / `memory_usage` / `cpu_usage`；
- 代码层面已有 `alert_rules` 表与 `set_rule()`，但**没有任何路由或页面调用**，
  项目级自定义无法从界面完成，且表约束 `UNIQUE(scope, metric)` 导致同一指标只能自定义
  warning 或 critical 其中一档。

运维方无法按项目实际容量调整告警线（例如大内存机器仍按 80% 告警），只能改代码发版。

## 2. 目标

1. 项目管理员与超级管理员可在页面上按项目配置 `disk_usage` / `memory_usage` / `cpu_usage`
   的 **warning（警戒）** 与 **critical（严重）** 两档阈值。
2. 保存后**下一轮巡检**即按新阈值判定并发送邮件，历史告警记录不回填、不重算。
3. 支持按指标「恢复默认」，默认值仍以代码 `DEFAULT_THRESHOLDS` 为唯一来源。
4. 所有修改写审计，页面与接口遵循现有 RBAC、CSRF、行级作用域约定。

## 3. 非目标

- 不新增告警指标；`db_connections` 目前引擎未检查，**本期不展示、不生效**。
- 不做「按指标停用告警」开关（`enabled` 列保持默认 1；停用语义当前在 `get_threshold()`
  里会回落默认值，属既有缺陷，另立需求）。
- 不改通知渠道、抑制窗口、邮件模板。
- 不改巡检报告 / 首页趋势图的阈值带（仍来自 `iims/core/report.py` 的
  `HOST_TREND_METRICS`），也**不**把 `alert_rules` 数据喂给日报（core 不碰服务端库）。
  两套口径的差异在页面文案里说明，统一方案另行立项。
- 不做规则模板、跨项目批量应用、阈值导入导出（YAGNI）。

## 4. 用户与权限

| 动作 | 能力 | 角色 |
| --- | --- | --- |
| 查看规则页 | `VIEW_REPORTS` | 全部项目成员 |
| 保存 / 恢复默认 | `EDIT_PROJECT` | 项目管理员、超级管理员 |

- operator / viewer 可查看但页面不渲染保存表单与「恢复默认」按钮；
- 越权写请求走全局 `PermissionError` → 404（不泄露存在性）；
- 所有写路由必须 `check_csrf`。

## 5. 交互

入口：告警管理页（`/projects/{id}/alerts`）面包屑区域新增「告警规则设置」链接，
指向 `/projects/{id}/alerts/rules`。

页面结构：

| 指标 | 警戒阈值（warning） | 严重阈值（critical） | 操作 |
| --- | --- | --- | --- |
| 磁盘使用率 | 数字输入 + 来源标记（默认/自定义） | 数字输入 + 来源标记（默认/自定义） | 恢复默认 |
| 内存使用率 | 数字输入 + 来源标记（默认/自定义） | 数字输入 + 来源标记（默认/自定义） | 恢复默认 |
| CPU 使用率 | 数字输入 + 来源标记（默认/自定义） | 数字输入 + 来源标记（默认/自定义） | 恢复默认 |

**来源标记按「档」而不是按「指标」**：迁移后可能出现某一指标只有 critical 自定义、
warning 仍为默认的混合状态，此时两档必须各自显示「自定义」/「默认」，不能合并成一个指标级标记。

页面文案必须包含：

- 「阈值只影响之后触发的告警，历史告警记录不变。」
- 「巡检报告与趋势图使用另一套固定阈值带，本页不改变它们。」

校验规则：

- 数值范围 `0 <= 值 <= 100`，允许 1 位小数；
- 必须满足 `warning < critical`（严格小于）；
- 非法输入：页面回显已填值 + 一行中文错误，**不落库**，返回 200；
- 保存成功：302 回本页 `?saved=ok`，flash「告警阈值已保存，下一轮巡检生效」；
- 恢复默认成功：302 回本页 `?reset=ok`，flash「已恢复默认阈值」。

## 6. 数据模型与迁移

新增迁移 19 `alert_rules_two_levels`：

1. 新建 `alert_rules_new`，约束改为 `UNIQUE(scope, metric, level)`，其余列不变；
2. 复制旧表数据（旧行保留其 `level`，另一档自动回落默认值）；
3. 删除旧表、重命名新表、重建 `idx_alert_rules_scope`；
4. 全程单事务，失败回滚。

不 seed 默认行：默认值仍在代码 `DEFAULT_THRESHOLDS`，页面展示「生效值 = 自定义优先，
否则默认」，避免两份默认值漂移。

清理：`init_default_rules()` 无任何调用，随本次改造删除（避免留下与新模型冲突的死代码）。

## 7. 接口契约（服务端表单，不新增 JSON API）

### 7.1 查看

`GET /projects/{project_id}/alerts/rules`

- 权限：`VIEW_REPORTS`；未登录重定向登录页；项目不存在/不可见 → 404。
- 返回 HTML，展示三指标两档的**生效值**（自定义优先，否则默认）与来源标记。

### 7.2 保存

`POST /projects/{project_id}/alerts/rules`（`EDIT_PROJECT`）

表单字段：

- `csrf_token`
- `warn_disk_usage` / `crit_disk_usage`
- `warn_memory_usage` / `crit_memory_usage`
- `warn_cpu_usage` / `crit_cpu_usage`

行为：六个字段均为必填；校验通过后为每个指标写 warning 与 critical 两行
（`set_rule` UPSERT），然后写审计：

```
action="set_alert_rules"
object_type="project", object_id=project_id, project_id=project_id
detail={"disk_usage": {"warning": 70.0, "critical": 90.0}, ...}
```

### 7.3 恢复默认

`POST /projects/{project_id}/alerts/rules/reset`（`EDIT_PROJECT`）

表单字段：`csrf_token`、`metric`（闭集合三选一，未知值 400 或渲染错误，不落库）。

行为：删除该指标的**全部**自定义行（两档一起），写审计
`action="reset_alert_rules"`，`detail={"metric": metric}`。

### 7.4 DAO 契约（前后端并行实现的接口）

- `AlertRule` 保持现有字段；
- `get_rule(scope, conn, project_id, metric, level)`：**新增必填 `level`**；
- `set_rule(..., level=...)`：UPSERT 键改为 `(scope, metric, level)`；
- `list_rules(scope, conn, project_id)`：一个指标最多两行；
- `delete_metric_rules(scope, conn, project_id, metric) -> int`：新增，返回删除行数；
- `get_threshold(...)` 签名不变，按 level 取自定义行；无行或 `enabled=0` 时回落默认；
- 删除 `init_default_rules()`。

## 8. 验收标准

- **AC1** 告警管理页出现「告警规则设置」入口；未登录访问规则页跳登录。
- **AC2** 无自定义数据时，页面展示三指标两档的代码默认值，来源标记为「默认」。
- **AC3** 项目管理员保存合法值后：库中每指标两行、值正确；重载页面显示「自定义」；
  flash 正确；审计新增一条 `set_alert_rules`。
- **AC4** `warning >= critical`、超出 0–100、非数字三类非法输入均被拒绝：
  显示中文错误、库中数据不变、不产生审计。
- **AC5** 「恢复默认」只删除该指标的两行，其余指标自定义值不变；审计新增
  `reset_alert_rules`；重载后该指标显示默认值。
- **AC6** 阈值联动：把磁盘配成 80/95 后，下一轮巡检中磁盘 92% 触发 warning、
  96% 触发 critical，79% 不触发；邮件里的阈值取新值。
- **AC7** 历史 `alert_records` 不被回填或改写。
- **AC8** 权限：viewer / operator 能看页面但看不到保存表单，直接 POST 返回 404；
  项目管理员与超管可保存；跨项目不可见项目返回 404。
- **AC9** 迁移：用 v18 结构的库（含一条单档自定义规则）升级后，该规则保留且
  其档位不变；可再写入另一档；重复迁移不报错。
- **AC10** 全量离线测试通过（`pytest -q`，不连真实库、不发真实网络请求）。

## 9. 风险与应对

| 风险 | 应对 |
| --- | --- |
| SQLite 重建表导致数据丢失 | 单事务 + 迁移升级用例（AC9）覆盖旧数据 |
| 页面默认值与代码默认值漂移 | 页面直接读 `DEFAULT_THRESHOLDS`，模板不写死数字 |
| 用户误以为报告/趋势图阈值同时变了 | 页面固定文案说明 + 后续统一需求 |
| 每轮每指标每档多一次查询 | 量级极小（6 次/轮），本期不做缓存 |
| 保存部分成功 | 同一事务写六行；失败整体回滚并提示 |

## 10. 交付分工

| 角色 | 范围 |
| --- | --- |
| 后端工程师 | 迁移 19 + `dao/alert_rules.py` 改造 + `alert_engine` 回归 + DAO/迁移/引擎单测 |
| 前端工程师 | 规则页路由与模板 + 保存/恢复默认表单处理 + 入口链接 + 页面测试 |
| 测试工程师 | 独立验收（AC1–AC10）+ 全量回归 |
