# `routes_monitoring.py` 拆分可行性报告

> 原始文件：`iims_server/web/routes_monitoring.py`（2401 行，58 函数，25 路由）
> 测试文件：`tests/test_server_web_monitoring.py`（2987 行，133 测试）

---

## 一、现状分析

### 1.1 函数调用拓扑

```
基础设施 (L1-158)
  └─ _validated_collection_method

渲染辅助 (L159-647)
  ├─ _redirect, _not_found, _can_edit, _monitoring_of, _parse_int, _relative_time
  ├─ _record_view → secretstore.decrypt_or_reason, secretstore.load_master_key
  ├─ _credential_view → host_dao.get_credential, get_credential_override,
  │                     override_key_record_id, override_password_record_id, resolve_credential
  ├─ _host_status, _display_value, _signed_delta
  ├─ _metric_rows → _display_value
  ├─ _snapshots → host_dao.list_metrics
  ├─ _sparkline, _trends → _sparkline → _numeric_points
  ├─ _growth, _growth_rows → _growth, _numeric_points, _display_value, _signed_delta
  ├─ schedule_view → projects_dao.schedule_view, scheduler.next_run_at  ← **跨模块导出**
  ├─ _agent_row_view, _agent_view → agent_collect.is_stale, agent_dao.get_agent

视图构建 (L648-723)
  └─ _list_page → _agent_row_view, _can_edit, _credential_view, _host_status,
                   schedule_view, agent_dao.list_agents, host_dao.get_metrics_summary,
                   host_dao.latest_collected_at, host_dao.list_assets, host_dao.list_override_ips

页面处理 (L724-1018)
  ├─ monitoring_page → _list_page, projects_dao.get
  ├─ compare_page → _compare_page, _compare_sort, projects_dao.get
  ├─ new_host_page → _form_page, projects_dao.get
  └─ create_host → _form_page, _validated_host_fields, audit_dao.record,
                    deps.check_csrf, deps.client_ip, host_dao.get_asset, upsert_asset

写操作 (L1019-1837)
  ├─ batch_hosts → _list_page, _monitoring_of, audit_dao.record, deps.check_csrf,
  │                  host_dao.delete_asset, set_enabled_many
  ├─ import_hosts → _list_page, _monitoring_of, audit_dao.record, deps.check_csrf,
  │                  host_csv.parse_hosts_csv, host_dao.import_assets
  ├─ edit_host_page → _form_page, host_dao.get_asset
  ├─ update_host → _form_page, _validated_collection_method, _validated_host_fields,
  │                  audit_dao.record, deps.check_csrf, host_dao.get_asset, upsert_asset
  ├─ save_host_credential → _host_detail_response, audit_dao.record, deps.check_csrf,
  │                          host_dao.delete_credential_override, upsert_credential_override
  ├─ manage_agent_token → _host_detail_response, audit_dao.record, deps.check_csrf,
  │                        agent_collect.generate_token, revoke_token
  ├─ delete_host → _monitoring_of, audit_dao.record, deps.check_csrf,
  │                 host_dao.delete_asset
  ├─ save_credential → _list_page, _monitoring_of, audit_dao.record, deps.check_csrf,
  │                     host_dao.upsert_credential
  ├─ _collect_page → _can_edit, _credential_view, _host_status,
  │                  agent_dao.list_pending, host_dao.get_metrics_summary, list_assets
  ├─ collect_all_hosts_now → audit_dao.record, deps.check_csfer, deps.client_ip,
  │                          host_collect.dispatch_collection, host_dao.list_assets
  ├─ collect_page → _collect_page, projects_dao.get
  └─ run_collect → _collect_page, audit_dao.record, deps.check_csfer, deps.client_ip,
                    host_collect.dispatch_collection

报告处理 (L1838-2401)
  ├─ save_schedule → _list_page, _monitoring_of, audit_dao.record, deps.check_csfer,
  │                    projects_dao.set_schedule_config
  ├─ _host_detail_response → _agent_view, _can_edit, _credential_view, _display_value,
  │                            _growth_rows, _metric_rows, _snapshots, _trends,
  │                            host_dao.get_metrics_summary, latest_collected_at
  ├─ host_detail_page → _host_detail_response, _parse_int, host_dao.get_asset
  ├─ list_assets_api → host_dao.list_assets
  ├─ get_asset_api → host_dao.get_asset
  ├─ list_metrics_api → host_dao.list_metrics
  ├─ get_metrics_summary_api → host_dao.get_metrics_summary
  ├─ export_report → _monitoring_of, _report_filename, deps.client_ip,
  │                    host_dao.get_metrics_summary, list_assets
  ├─ preview_monitoring_report → _not_found, host_dao.list_assets, projects_dao.get
  ├─ export_weekly_report → _not_found, audit_dao.record, deps.client_ip, projects_dao.get
  └─ preview_weekly_report → _not_found, audit_dao.record, deps.client_ip, projects_dao.get
```

### 1.2 跨模块引用

| 引用方 | 被引用 | 用途 |
|---|---|---|
| `routes_projects.py` | `schedule_view` (from routes_monitoring) | 项目页「定时巡检」卡片 |
| `routes_monitoring.py` | `audit_report_read`, `inline_report_headers` (from routes_inspection) | 报告沙箱 CSP 策略复用 |
| `routes_monitoring.py` | `_server_base_url` (from routes_agent) | 安装命令中的服务端地址口径 |

**关键约束**：`schedule_view` 是唯一跨模块导出（已在 `__all__` 中声明），
`routes_projects.py` 的 L50 有 `from .routes_monitoring import schedule_view`。

### 1.3 路由注册顺序（Starlette 线性首命中）

25 条路由按 L724-L2401 顺序注册，**静态段必须在动态段之前**：
- `/projects/{id}/monitoring/hosts/new`（静态）必须在 `/projects/{id}/monitoring/hosts/{ip}`（动态）之前
- `/projects/{id}/monitoring/hosts/batch` 同理

---

## 二、拆分策略评估

### 2.1 按功能域分组

| 功能域 | 行数 | 函数数 | 路由数 | 占比 |
|---|---|---|---|---|
| 基础设施 (L1-158) | ~8 | 1 | 0 | 0.4% |
| 渲染辅助 (L159-647) | ~487 | 21 | 0 | 21.4% |
| 视图构建 (L648-723) | ~74 | 1 | 0 | 3.2% |
| 页面处理 (L724-1018) | ~291 | 11 | 6 | 12.8% |
| 写操作 (L1019-1837) | ~816 | 12 | 12 | 35.8% |
| 报告处理 (L1838-2401) | ~564 | 12 | 7 | 24.8% |

### 2.2 策略 A：页面 vs API（按 URL 路径模式）

```
routes_monitoring.py (保留，~1295 行, 26 函数)
  - 页面路由：/monitoring, /compare, /hosts/new, /hosts/{ip}, /collect
  - 渲染辅助 + 视图构建 + 页面处理 + 写操作

routes_monitoring_api.py (新文件，~374 行, 9 函数)
  - API 路由：/monitoring/api/assets, /api/metrics, /api/metrics-summary
  - 报告路由：/monitoring/report, /monitoring/weekly-report (含 preview)
```

**优点**：
- 按 URL 路径自然分割，前端消费者（Web 页面、外部系统）能直接对应文件
- 报告路由（导出/预览）与 API 共享 `host_dao.list_assets` 和 `projects_dao.get`
- 页面模块保持完整，写操作（create/update/delete/save_credential）与页面渲染紧密耦合

**缺点**：
- 报告处理（L1838-2401）中的 `save_schedule` 和 `_host_detail_response` 不属于 API
- 需要决定 `save_schedule` 和 `host_detail_page` 归属

**评估**：中等可行性，需要处理边界函数的归属问题。

### 2.3 策略 B：主机管理 vs 报告（按业务域）

```
routes_monitoring.py (保留，~1678 行, 45 函数)
  - 基础设施 + 渲染辅助 + 视图构建
  - 页面处理：monitoring_page, compare_page, new_host_page, create_host
  - 写操作：batch_hosts, import_hosts, edit/update/delete/save_credential,
             manage_agent_token, collect_all_hosts_now, collect_page, run_collect, save_schedule

routes_monitoring_reports.py (新文件，~564 行, 12 函数)
  - _host_detail_response, host_detail_page
  - list_assets_api, get_asset_api, list_metrics_api, get_metrics_summary_api
  - export_report, preview_monitoring_report, export_weekly_report, preview_weekly_report
```

**优点**：
- 按业务域分割（主机管理 vs 报告），语义清晰
- 报告模块独立，未来可扩展更多报告类型（CSV、PDF）

**缺点**：
- `host_detail_page` 和 `_host_detail_response` 是主机管理的核心视图，拆到报告模块语义别扭
- `save_schedule` 属于主机管理但位于 L1838（报告处理域内）

**评估**：中等可行性，`host_detail_page` 归属有语义矛盾。

### 2.4 策略 C：三模块拆分（推荐）

```
routes_monitoring.py (保留，~294 行, 11 函数)
  - 页面处理：monitoring_page, compare_page, new_host_page, create_host

routes_monitoring_forms.py (新文件，~819 行, 12 函数)
  - 写操作：batch_hosts, import_hosts, edit/update/delete/save_credential,
             manage_agent_token, collect_all_hosts_now, collect_page, run_collect, save_schedule

routes_monitoring_reports.py (新文件，~564 行, 12 函数)
  - _host_detail_response, host_detail_page
  - list_assets_api, get_asset_api, list_metrics_api, get_metrics_summary_api
  - export_report, preview_monitoring_report, export_weekly_report, preview_weekly_report

routes_monitoring_views.py (新文件，~561 行, 22 函数)
  - 基础设施 + 渲染辅助 + 视图构建
  - _redirect, _not_found, _can_edit, _monitoring_of, _parse_int, _relative_time
  - _record_view, _credential_view, _host_status, _display_value, _signed_delta
  - _metric_rows, _snapshots, _sparkline, _trends, _numeric_points, _growth, _growth_rows
  - schedule_view (跨模块导出), _agent_row_view, _agent_view

routes_monitoring/__init__.py (新文件)
  - 重新导出 router 和 schedule_view（保持向后兼容）
```

**优点**：
- 每个文件 < 820 行，符合可读性标准
- 按职责分层：页面（展示）→ 表单（写操作）→ 报告（导出/API）→ 视图（渲染辅助）
- `schedule_view` 从 `routes_monitoring_views.py` 导出，通过 `__init__.py` 保持向后兼容

**缺点**：
- 引入 4 个新文件 + 1 个 `__init__.py`，需要更新 `app.py` 中的路由注册
- 需要确保跨文件引用不产生循环导入
- 测试文件 `test_server_web_monitoring.py` 需要更新内部引用

**评估**：**高可行性，推荐方案**。

---

## 三、风险与约束

### 3.1 路由注册顺序（最高优先级）

Starlette 按注册顺序线性匹配，**静态段必须在动态段之前**。当前文件内顺序就是注册顺序。

拆分后需要：
1. 在 `app.py` 中按**正确顺序**依次注册各模块的 `router`
2. 确保 `/hosts/new`、`/hosts/import`、`/hosts/batch`（静态段）在 `/hosts/{ip}`（动态段）之前注册

**风险等级**：高 — 顺序错误会导致"新增主机页 404"（历史发生过，见规划 §0 的 F2）。

### 3.2 跨模块引用

| 引用 | 方向 | 处理方式 |
|---|---|---|
| `schedule_view` → `routes_projects.py` | 被引用 | 通过 `__init__.py` 重新导出，保持 `from .routes_monitoring import schedule_view` |
| `audit_report_read`, `inline_report_headers` → routes_inspection | 被引用 | 各 split 文件各自 import，无变化 |
| `_server_base_url` → routes_agent | 被引用 | 各 split 文件各自 import，无变化 |

**风险等级**：低 — 所有引用都是单向的（routes_monitoring 被 routes_projects 引用，不是反向）。

### 3.3 共享常量

17 个模块级常量需要决定归属：
- `_REQUIRE_VIEW`, `_REQUIRE_EDIT` → 所有页面/写操作都需要 → `routes_monitoring_views.py`
- `HOST_TYPES`, `HOST_ENVIRONMENTS` → 表单页面需要 → `routes_monitoring_forms.py`
- `HISTORY_PAGE_SIZE`, `_MIN_DAYS`, `_MAX_DAYS` → 报告/API 需要 → `routes_monitoring_reports.py`
- `_BATCH_ACTIONS`, `_CREDENTIAL_ACTIONS`, `COLLECTION_METHODS`, `_AGENT_TOKEN_ACTIONS` → 写操作需要 → `routes_monitoring_forms.py`
- `_CAPACITY_DECIMALS`, `_TREND_METRICS`, `_COMPARE_METRICS`, `_DEFAULT_COMPARE_SORT`, `_COMPARE_LABELS` → 页面渲染需要 → `routes_monitoring_views.py`
- `_VERDICT_STATUS`, `XLSX_MIME`, `_WEEKLY_UNAVAILABLE_MESSAGE` → 报告需要 → `routes_monitoring_reports.py`

**风险等级**：低 — 常量按功能域分配，无跨域依赖。

### 3.4 测试覆盖度

133 个测试覆盖 2401 行（~18 行/测试），**覆盖度优秀**。

纯函数测试（14 个）已覆盖 `_growth`, `_host_status`, `_compare_cell_kind` 等，
这些函数拆分到 `routes_monitoring_views.py` 后测试无需修改（直接 import 新模块）。

集成测试（119 个）通过 `server_client` fixture 访问完整应用，拆分后只要路由注册不变即可。

**风险等级**：低 — 测试覆盖充分，拆分后只需更新 import 路径。

---

## 四、推荐方案：策略 C（三模块 + 视图层）

### 4.1 文件结构

```
iims_server/web/
├── routes_monitoring.py          (~294 行, 11 函数)
│   └── 页面处理（monitoring_page, compare_page, new_host_page, create_host）
├── routes_monitoring_forms.py    (~819 行, 12 函数)
│   └── 写操作（batch_hosts, import_hosts, edit/update/delete/save_credential,
│              manage_agent_token, collect_all_hosts_now, collect_page, run_collect, save_schedule）
├── routes_monitoring_reports.py  (~564 行, 12 函数)
│   └── 报告 + API（_host_detail_response, host_detail_page,
│              list_assets_api, get_asset_api, list_metrics_api, get_metrics_summary_api,
│              export_report, preview_monitoring_report, export_weekly_report, preview_weekly_report）
├── routes_monitoring_views.py    (~561 行, 22 函数)
│   └── 基础设施 + 渲染辅助 + 视图构建（_redirect, _not_found, _can_edit,
│              schedule_view, _list_page 等）
└── routes_monitoring/            (空目录，__init__.py)
    └── __init__.py               重新导出 router, schedule_view
```

### 4.2 app.py 修改

当前：
```python
from .routes_monitoring import router as monitoring_router
app.include_router(monitoring_router, tags=["monitoring"])
```

拆分后：
```python
from .routes_monitoring import router as monitoring_router
from .routes_monitoring_forms import router as monitoring_forms_router
from .routes_monitoring_reports import router as monitoring_reports_router
from .routes_monitoring_views import router as monitoring_views_router

# 按 URL 路径顺序注册（静态段在前，动态段在后）
app.include_router(monitoring_views_router, tags=["monitoring"])    # 基础设施 + 路由注册
app.include_router(monitoring_router, tags=["monitoring"])          # 页面处理
app.include_router(monitoring_forms_router, tags=["monitoring"])    # 写操作
app.include_router(monitoring_reports_router, tags=["monitoring"])  # 报告 + API
```

### 4.3 向后兼容

`routes_monitoring/__init__.py`：
```python
from .routes_monitoring_views import schedule_view, router

__all__ = ["router", "schedule_view"]
```

保持 `routes_projects.py` 的 `from .routes_monitoring import schedule_view` 不变。

### 4.4 测试文件修改

`test_server_web_monitoring.py` 中需要更新的 import：
```python
# 之前：from iims_server.web.routes_monitoring import _growth, _host_status, _compare_cell_kind
# 之后：from iims_server.web.routes_monitoring_views import _growth, _host_status, _compare_cell_kind
```

纯函数测试（14 个）需要更新 import 路径；集成测试（119 个）无需修改。

---

## 五、可行性结论

| 维度 | 评级 | 说明 |
|---|---|---|
| **技术可行性** | ✅ 高 | 函数依赖图清晰，无循环依赖，跨模块引用仅 3 处（其中 2 处单向） |
| **测试覆盖** | ✅ 高 | 133 测试覆盖 2401 行（~18 行/测试），纯函数测试可直接迁移 |
| **路由顺序** | ⚠️ 中 | 需确保拆分后 `app.py` 按正确顺序注册路由（静态段在前） |
| **向后兼容** | ✅ 高 | `schedule_view` 通过 `__init__.py` 重新导出，`routes_projects.py` 无需修改 |
| **工作量** | ⚠️ 中 | 4 个新文件 + 1 个 `__init__.py` + 更新 `app.py` + 更新测试 import ≈ 2-3 小时 |
| **风险** | ⚠️ 低 | 主要风险是路由注册顺序，有测试 `test_every_monitoring_route_is_project_scoped` 和 `test_no_monitoring_route_returns_5xx` 兜底 |

**结论：拆分可行，推荐策略 C（三模块 + 视图层），建议作为 P1 任务执行。**
