# 项目二级导航模块启用/关闭（按项目过滤全部 4 组 16 入口）设计（方案，待人类确认）

- 日期：2026-12-07
- 状态：**方案，待闸门 1 人类确认**（未经确认不得进入实现阶段）
- 变更记录：2026-12-07 人类需求变更：开关范围从「巡检执行」组 6 个入口扩至
  **全部 4 组 16 个入口**；空组整块不渲染；至少保留 1 个入口；闭集扩为 16 键；
  迁移 0047 默认值扩为全 16 项。原已拍板决策保持不变（禁用入口直接敲 URL 仍 200、
  merge 有键覆盖/缺键保留、审计 detail 记录完整启用列表、不引入 JS、默认全启用）。
- 影响面：`iims_server/migrations.py`（迁移 0047）、`iims_server/models.py`（`Project`）、
  `iims_server/dao/projects.py`（`create` / `update_metadata`）、
  `iims_server/web/routes_projects.py`（`update_project` 路由）、
  `iims_server/web/templates/_project_nav_macro.html`（宏签名 + 过滤逻辑）、
  `iims_server/web/templates/project_detail.html`（元数据表单）、
  `iims_server/bundle_export.py` / `iims_server/bundle_import.py` /
  `iims_server/core/project_bundle.py`（配置包进出）、
  `tests/test_server_web_project_entries.py`（守卫语义调整，见 §4.8）
- 关联设计：`docs/designs/2026-11-20-project-nav-grouping-design.md`（4 组 16 入口的权威归属）

## 1. 目标（一句话）

让项目管理员按项目勾选**全部 4 组 16 个导航入口**（巡检执行 6 + 监控看板 4 + 资产容量 2 +
运营闭环 4）的启用/关闭，未启用的入口在该项目的二级导航中不再渲染；某组的全部入口都被
关闭时，该组整块不渲染（组名行 + tab 行都不出现）。

## 2. 不做什么（边界）

1. **开关覆盖全部 4 组 16 个入口**（组归属沿用 2026-11-20 设计稿 §3）：巡检执行
   （targets / instances / monitoring / flink / rocketmq / k8s）、监控看板
   （logs / ngx / api-stats / sync-check）、资产容量（table-stats / cmdb）、
   运营闭环（alerts / todos / trend / reports），**没有恒显组**。但不允许 16 个
   全关：至少保留 1 个入口（写入侧校验拒绝，见 §4.3）。
2. **不控制单条巡检项的 enabled**（`http_target.enabled` / `db_instance.enabled` /
   `host_assets.enabled`）——那是"停用某项不纳入巡检范围"，与"这个项目根本不用这类巡检"是两件事。
3. **不做访问控制**（人类已拍板）：禁用的模块只是导航里不渲染，直接敲 URL 仍按现有
   `VIEW_REPORTS` 权限正常打开（本需求是消除视觉噪音，不是隔离；隔离属 RBAC 议题）。
4. **不改任何入口路径、tab 文案、组结构**（`_CAPABILITY_PATHS` 的 16 个路径一字不动，
   分组归属沿用 2026-11-20 设计稿 §3；空组不渲染只影响组块的显隐，不删组定义）。
5. **不动 core 桌面端/CLI 的行为**：core 不渲染此导航，`enabled_modules` 在 core 侧只是
   配置包里的一个可选字段，core 导入路径不写它。
6. **不引入 JS**（人类已拍板）：纯服务端渲染过滤，与既有"零 JS"哲学一致。
7. **不新增能力/角色**：配置入口沿用 `EDIT_PROJECT`，与改名/启停同门槛。

## 3. 验收标准（Given / When / Then）

> 每条均可被自动化测试判定（离线 pytest，TestClient + 真实 DB）。

1. **导航过滤生效（含空组不渲染）**
   Given 一个项目，其 `enabled_modules` 为 `["targets", "instances"]`
   （其余 14 个入口未启用），
   When GET 该项目的任意子页面（如 `/projects/{slug}/targets`）或详情页，
   Then `<nav class="project-nav">` 块内**只包含** targets、instances 两个 href
   （其余 14 个入口的 href 一概不渲染），
   且「监控看板 / 资产容量 / 运营闭环」3 个组的组名行与 tab 行均不出现
   （空组整块不渲染，与侧栏一级导航「空组不渲染」既有规则同向）；
   「巡检执行」组名行正常渲染，组内仅 targets / instances 两个 tab。

2. **新建项目默认全启用（向后兼容）**
   Given 空库，When `projects_dao.create(...)` 新建一个项目，
   Then 该项目 `enabled_modules_json` 为 16 个模块全选，
   其详情页导航渲染产物含全部 16 个 href、4 个组名全部渲染
   （守卫测试的默认项目行为不变）。

3. **配置保存闭环**
   Given 具有 `EDIT_PROJECT` 的项目管理员在详情页元数据表单取消勾选「数据同步」，
   When 提交表单（POST `/projects/{slug}`）且校验通过，
   Then 303 回跳后，`project.enabled_modules_json` 不再含 `"flink"`，
   重新 GET 详情页导航不含 flink href；重新勾选保存后恢复。

4. **非法值与全关拒绝（不静默吞掉）**
   Given 提交表单时 `enabled_modules` 含未知键（如 `enabled_modules=["flink","evil"]`，
   手工构造请求），或为空列表（16 个全关），When POST，
   Then 200 原地重渲染 + 中文错误（前者如「未知的导航模块：evil」，
   后者如「至少保留 1 个导航入口」），DB 不落任何改动。

5. **配置包含导出 → 导入还原**
   Given 项目 A 仅启用 targets/instances，When 导出其加密配置包并解密信封，
   Then payload 中该项目条目含 `"enabled_modules": ["targets", "instances"]`；
   When 将该包以 new 模式导入到另一实例，
   Then 新建项目的 `enabled_modules_json` 等于包内值，
   其导航只含 targets / instances 两个入口的 href
   （其余 14 个入口与 3 个空组的组名均不渲染）。

6. **旧包兼容**
   Given 一个不含 `enabled_modules` 键的旧配置包，When 以 new 模式导入，
   Then 新建项目 `enabled_modules_json` 为默认全 16 项（导航 16 个 href 全在）；
   When 以 merge 模式导入到已有项目，
   Then 该项目本地 `enabled_modules_json` 保持不变。

7. **权限与只读视角**
   Given viewer 角色（无 `EDIT_PROJECT`）访问 flink 未启用的项目详情页，
   When GET，
   Then 导航不含 flink href，且页面不渲染模块勾选表单（`can_edit` 门槛）；
   Given 同一项目，When 直接 GET `/projects/{slug}/flink`，
   Then 仍返回 200（导航过滤 ≠ 访问控制，见 §2.3）。

## 4. 数据变更

### 4.1 迁移 0047（`_M0047_NAV_MODULE_TOGGLE`，注册进 `MIGRATIONS`，`SCHEMA_VERSION` 46 → 47）

```sql
ALTER TABLE project ADD COLUMN enabled_modules_json
    TEXT NOT NULL DEFAULT '["targets","instances","monitoring","flink","rocketmq","k8s","logs","ngx","api-stats","sync-check","table-stats","cmdb","alerts","todos","trend","reports"]';
```

- SQLite `ADD COLUMN` 带 `DEFAULT`：存量行自动回填为全 16 项，向后兼容，无需数据迁移脚本。
- 列存 **JSON 数组**（与 `audit_log.detail_json` / user `password_json` 的 TEXT-JSON 口径一致），
  不拆 16 个布尔列（未来加第 17 个入口时只改默认值与闭集，不用再迁移）。

### 4.2 `iims_server/models.py` — `Project` dataclass

- 新增字段 `enabled_modules: list[str]`（追加在末尾，保持既有字段位置顺序）；
- `from_row` 经 `_get("enabled_modules_json")` 读取，`json.loads` 解析；
  解析失败（手改坏数据）**不抛异常**，回落默认全 16 项（与 `AuditEntry.from_row`
  容忍坏 `detail_json` 同款哲学：脏数据只影响它自己，不 500）。

### 4.3 `iims_server/dao/projects.py`

- **闭集常量单源**（如 `PROJECT_NAV_MODULES`，16 键 = `("targets", "instances",
  "monitoring", "flink", "rocketmq", "k8s", "logs", "ngx", "api-stats", "sync-check",
  "table-stats", "cmdb", "alerts", "todos", "trend", "reports")`），
  校验、宏默认值、测试共用一份，杜绝三处各写一遍；
- `create`：INSERT 显式带上 `enabled_modules_json`（默认值由迁移常量生成）。
- `update_metadata`：新增 `enabled_modules: list[str] | None = None` 参数：
  - 校验：元素必须全在闭集内（否则 `ValueError`，中文文案），且**非空**——
    16 个全关直接拒绝（「至少保留 1 个导航入口」，§3.4）；顺序不敏感，比较用集合；
  - 写入只刷表列（`UPDATE project SET enabled_modules_json=?, updated_at=? ...`）。
    该字段**表是唯一权威**，不进 `projects.json`，`reconcile`（json→表方向）不得覆盖它。
- 校验失败方向：路由层 200 重渲染 + 中文 error（与 `enabled` 复选框同口径）。

### 4.4 `iims_server/web/routes_projects.py` — `update_project` 路由

- 表单新增 16 个复选框字段（`module_targets` / `module_instances` / ... /
  `module_reports`，勾选送 `value="1"`，按 §4.5 的 4 个 fieldset 分组排布），
  用既有 `_checked` 收集成列表后传 DAO；
- 审计 `detail` 增加 `"enabled_modules": [...]`（列表，非密文，无泄露面）；
- 校验失败 → `_detail_page` 200 重渲染 + 中文 error。

### 4.5 `iims_server/web/templates/project_detail.html` — 元数据卡片

- 「元数据」表单（`can_edit` 内）按 4 个分组渲染 **4 个 fieldset**（组名即 legend：
  巡检执行 / 监控看板 / 资产容量 / 运营闭环），每组内一组复选框（6 / 4 / 2 / 4 个），
  标签即 tab 文案，勾选态回显 `project.enabled_modules`；说明文案写明「未勾选的入口
  在该项目导航中隐藏，整组未勾选时该组整块隐藏，已配置的数据仍保留」。

### 4.6 `iims_server/web/templates/_project_nav_macro.html`

- 宏签名新增第 5 个参数 `enabled_modules`（**带默认值 = 全 16 项**，40+ 个既有调用点不传即
  向后兼容；实现仍须把所有调用点改为显式传入项目真实值，见 §5.1）；
- 渲染前按 `enabled_modules` 过滤**全部 4 组**的 entries，过滤后为空的组**整块不渲染**
  （组名行 + tab 行都不出现，与侧栏一级导航「空组不渲染」既有规则同向）；
  再对幸存组走既有的 active 组推导 / 组行链接 / hidden 行逻辑；
  **组行链接取过滤后 entries 的第一个**（如 targets 未启用但 instances 启用，
  巡检执行组名链接落 `instances`）；
- 头部注释同步：权威清单改为「4 组 16 入口均按项目启用配置过滤，空组不渲染」，
  「加入口三处同步」规矩追加本字段。

### 4.7 配置包导出/导入（`bundle_export.py` / `bundle_import.py` / `core/project_bundle.py`）

- `bundle_export.build_payload`：每个项目条目加 `"enabled_modules": project.enabled_modules`
  （非密文，无条件写入，不受 `include_secrets` 影响）；
- core `BundleProject` dataclass 加可选字段 `enabled_modules: tuple[str, ...] = ()`，
  `_parse_bundle_project` 解析该键（缺失 = 空元组，容错）；
- 服务端 `bundle_import`：`new` / `overwrite` 模式以包内值写入
  （`projects_dao.create` / `update_metadata` 传 `enabled_modules`）；
  `merge` 模式：包内键存在 → 覆盖本地，键缺失（旧包）→ 保留本地值；
- core 自身的 `import_bundle`（桌面/CLI 路径）不写该字段，core 侧仅"读得懂、不报错"。

### 4.8 守卫测试 `tests/test_server_web_project_entries.py`

- `_CAPABILITY_PATHS` 保持 16 项权威清单不动；
- `test_every_capability_has_an_entry_link` 调整为：fixture 项目新建后读取其
  `enabled_modules`（默认全启用 → 断言不变），断言集合 = 启用模块并集
  （默认 = 全部 16 项，含 4 个组名全部渲染）；
- 新增负向用例：fixture 项目把 flink/rocketmq/k8s 关掉（直接 UPDATE 或经
  `update_metadata`），断言导航**不含**这 3 个 href，且含其余 13 个；
  新增空组用例：把「资产容量」组 2 个入口全关，断言 nav 产物中
  `table-stats` / `cmdb` href 与「资产容量」组名行均不出现，其余组不受影响；
- `test_every_entry_link_resolves` 语义不变（渲染产物里每个 href GET 均 200）。
  **守卫语义变化说明**：原红线"16 个 href 全在"的前提是"未启用 = hidden 但仍在 HTML"；
  本需求产品行为变为"未启用 = 不渲染"，守卫按需求方技术约束 4 同步调整，
  属于**随产品行为变更的守卫更新**（人类已确认需求），不是为让测试变绿而降级。

## 5. 实现要点

1. **宏调用点全量更新**：约 40 个模板各改一行（`project_nav(...)` 追加
   `enabled_modules=project.enabled_modules`）；`run_detail.html` 只有 slug 无 Project 对象，
   其路由需先按 slug 取项目行再传值。默认值兜底保证漏改的页面"fail-open 全显"
   （仅显示层放宽，无权限后果）。
2. **组行链接与空组推导**：先过滤 entries 再推导，组行链接取过滤后首项；
   某组过滤后为空时该组**整块不渲染**（宏侧统一处理，不再依赖写入侧兜底）；
   §4.3 的非空校验只兜「16 个全关」这一种极端，单组清空属合法配置。
3. **reconcile 不动该列**：`reconcile` 只对齐 name/customer/note（json→表），
   `enabled_modules_json` 是表独有字段，核对实现时确认其 UPDATE 清单不含该列。
4. **审计 detail 只放模块键列表**（闭集 16 值之一，人类已拍板记录完整启用列表），
   无敏感面。

## 6. 风险点（逐项）

| 项 | 回答 |
| --- | --- |
| **权限** | 配置入口复用 `EDIT_PROJECT`（与改名/启停同门槛，路由依赖每请求重校验，页面隐藏不是安全措施）；viewer/operator 只读过滤后的导航；被禁用模块的直接 URL 仍按 `VIEW_REPORTS` 放行（§2.3 边界）。无新增能力、无越权面。 |
| **并发** | 两个管理员同时改元数据：SQLite 单写事务保证列级原子，last-write-wins（与既有 name/enabled 并发语义一致，无新风险）；表单提交走既有 CSRF + 303 PRG。 |
| **外部依赖** | 无。纯服务端渲染 + SQLite 列，无网络/第三方调用；配置包加密体系（scrypt + AES-256-GCM）不变，仅 payload 多一个非密文键。 |
| **金额** | 无金额字段/计算；`enabled_modules` 与计费无关。 |
| **库存** | 无库存语义；不触碰任何检查项表，仅 `project` 表一列 + 导航渲染。 |
| **离线** | 桌面端/CLI（core）不渲染此导航，行为零变化；core 导入旧包不报错（键可选）。服务端导航为服务端渲染，离线场景不涉及。 |
| **时间** | 无时间相关行为（无定时/过期语义）；迁移回填用常量默认值，不依赖当前时刻；`updated_at` 刷列沿用既有口径。 |
| **数据迁移** | 存量项目经 `ADD COLUMN ... DEFAULT` 自动回填全启用，向后兼容；坏 JSON 由 `from_row` 回落默认，不 500。 |
| **守卫测试** | 守卫语义随产品行为调整（§4.8），需人类确认这是需求变更驱动的更新而非降级；负向用例钉住「禁用即不渲染」，空组用例钉住「组清空即组隐藏」。 |
| **空组渲染** | 某组入口全关时组名行 + tab 行必须一并消失（§3.1），与侧栏一级导航「空组不渲染」既有规则同向，无新交互模式；宏侧统一处理 + §4.8 空组用例钉住；写入侧非空校验只兜 16 个全关的极端。 |
| **宏调用点遗漏** | 40+ 处机械编辑，漏改 = 该页 fail-open 全显（仅显示层）；以"每个项目子页面导航一致"为验收补充项。 |

## 7. 待人类澄清的问题清单（闸门 1）

> 2026-12-07 更新：原 4 个待澄清问题已全部由本次人类需求变更拍板收敛，
> 答案已并入上文相应章节，不再悬置。剩余的闸门 1 事项只有一件：
> **确认本修订版方案整体**（范围扩至 16 入口 + 空组不渲染 + 至少保留 1 个）。

1. ~~允许全部模块都禁用吗？~~ → 已定：**不允许**，至少保留 1 个入口
   （16 个全关在写入侧拒绝，§3.4 / §4.3）；单组清空合法，触发空组不渲染（§4.6）。
2. ~~禁用的模块直接敲 URL 是否仍可访问？~~ → 已拍板：**仍 200**，只过滤导航，
   不做访问控制（§2.3）。
3. ~~merge 导入时 `enabled_modules` 的语义？~~ → 已拍板：**包内有键则覆盖本地，
   键缺失保留本地**（§4.7）。
4. ~~审计 detail 是否记录完整启用列表？~~ → 已拍板：**记录**（闭集 16 键名，
   无敏感面，§4.4；若审计页有 detail 键表守卫，需同步登记新键）。
