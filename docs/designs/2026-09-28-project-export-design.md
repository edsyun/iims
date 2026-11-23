# 服务器版项目页面配置导出功能设计

> 日期：2026-09-28

## 1. 需求概述

在服务器版项目页面增加"配置导出"能力，让用户可以一键将项目配置（HTTP 检查项、数据库实例、SSH 主机、飞书 webhook 等）打包为加密配置文件并下载到本地。

支持三种场景：
- **单项目导出**：从项目详情页直接导出当前项目。
- **多项目批量导出**：从项目列表页可选多个项目打包。
- **口令选项**：导出时可选择"包含密码"或"剥离密码"。

交付方式为浏览器直接下载加密 `.iims.json` 文件，**不落服务端磁盘**。

## 2. 现有基础

- `iims/core/project_bundle.py` 已实现完整的配置包格式（加密导出 + 明文兼容 + 导入三种模式）。
- `iims_server/web/routes_bundle.py` 已实现服务端"配置包导入"功能（上传 → 预览 → 落库）。
- 桌面端 `iims/ui/bundle_dialogs.py` 已有导出配置包的模态框交互。

本功能**复用** `core.project_bundle.export_bundle()` 的加密逻辑，只是输出改为内存中的 JSON 字符串（供前端下载），而非写入文件。

## 3. 权限与审计

| 项目 | 说明 |
| --- | --- |
| **权限门槛** | `EDIT_PROJECT`（与修改项目配置、设置 webhook 同级） |
| **审计 action** | `export_bundle` |
| **审计 detail** | `{ "include_secrets": true/false, "project_count": N, "item_count": M }` |

## 4. 交互设计

### 4.1 项目详情页

在概览卡片底部添加"导出配置"按钮。点击后弹出模态框：

**模态框内容**：
- 口令输入框（必填，不进日志/不落盘）
- "包含密码"复选框（默认勾选）
- 项目摘要（当前项目名称、检查项数、数据库实例数）
- 确认导出 / 取消按钮

点击"确认导出"后：
1. 前端调用 `GET /projects/{slug}/export/bundle`（JSON API）。
2. 服务端调用 `core.project_bundle.build_payload()` + `_seal()` 生成加密信封，返回 `{ data, filename }`。
3. 前端将 `data` 解码为 Blob，构造下载链接触发浏览器下载。
4. 服务端写入审计记录。

### 4.2 项目列表页

- 顶部提供「批量导出配置包…」入口（`edit_project` 能力持有者可见）。
- 模态框内是**项目勾选清单**（含每项计数）+ 全选/全不选 + 实时"已选 N 个项目，共 M 项配置"摘要。
  （与初稿的"在列表行前加复选框、选中才显示顶部按钮"是**同一交互意图的两种实现**：勾选发生在
  模态框内，避免改动列表行的既有布局；计数摘要等价于初稿要求的"选中项目的数量和总检查项数"。）
- 调用 `POST /projects/export/bundle`（`slugs` 为逗号分隔，Form）。
- 勾选清单来自**可见**项目（含 viewer/operator 角色行），而无编辑权限的项目会被服务端静默跳过；
  因此响应回带**实际导出**的 `project_count` 与 `projects`，页面在下载后如实说明"跳过了 N 个"。

### 4.3 模态框通用规则

- 口令**不进日志、不落盘**（与导入页的口令处理一致）；每次打开模态框都清空输入框。
- 项目摘要仅显示计数，不暴露实际配置内容。单项目模态框显示"当前项目：<名称>（N 个 HTTP 检查项
  / M 个数据库实例 / K 台主机）"。
- 「包含数据库密码与飞书 webhook」复选框**默认勾选**（取消勾选则导出不含凭据的包）。
- 下载由浏览器触发（`Blob` + `URL.createObjectURL`），文件不经过服务端存储；下载后**不刷新页面**
  （成功/失败都在模态框内以状态行说明），`revokeObjectURL` 延后一拍释放。
- 模态框的 markup 与 JS **只有一份**（`iims_server/web/templates/_export_macro.html`），两个页面
  通过 `{% from %}` 导入；样式在 `static/app.css`。

## 5. 技术实现

### 5.1 服务端新增路由

**文件**：`iims_server/web/routes_projects.py`

#### `GET /projects/{slug}/export/bundle`

- **权限**：`EDIT_PROJECT`（项目级）。
- **入参**：`slug`（路径参数）、`passphrase`（Form，必填）、`include_secrets`（Form，"1"或空）。
- **处理**：
  1. 校验口令非空。
  2. 调用 `core.project_bundle.build_payload([project], include_secrets=...)`。
  3. 调用 `core.project_bundle._seal(payload, passphrase, contains_secrets=...)` 生成信封。
  4. 返回 JSON：`{ "data": base64_payload, "filename": f"{slug}_{timestamp}.iims.json" }`。
  5. 写入审计记录。

#### `GET /projects/export/bundle`

- **权限**：`EDIT_PROJECT`（项目级，每个 slug 都要校验）。
- **入参**：`slugs`（查询参数，逗号分隔）、`passphrase`（Form）、`include_secrets`（Form）。
- **处理**：同单项目，但 `selected` 为多个项目。

**注意**：两个路由都是 `GET`，但需要接收 Form 数据（口令）。FastAPI 中 GET 路由也可通过 `request.form()` 读取 multipart/form-data。或者改为 `POST` 更符合语义（口令是写操作）。

**修正**：两个路由都改为 **POST**，因为：
- 口令通过 Form 提交（GET 的查询参数在日志/代理中可见）。
- 导出是"有副作用"的操作（写审计记录）。
- 与现有服务端路由风格一致（所有带 Form 的写操作都是 POST）。

### 5.2 前端新增

**文件**：`iims_server/web/templates/project_detail.html`、`iims_server/web/templates/projects.html`

- 在 `project_detail.html` 的概览卡片底部添加"导出配置"按钮。
- 在 `projects.html` 的项目列表行添加复选框，顶部添加"导出选中项目"按钮（默认隐藏，选中时显示）。
- 模态框 HTML 内联在页面中（复用现有 CSS 类 `.card`、`.form`）。
- JavaScript：处理模态框的显示/隐藏、调用 API、构造 Blob 并触发下载。

### 5.3 复用说明

- **`core.project_bundle.build_payload()`**：读取项目数据，组装 payload。
- **`core.project_bundle._seal()`**：加密 payload 为信封（scrypt + AES-256-GCM）。
- 不再调用 `export_bundle()`（它写文件），而是直接返回信封的 JSON 字符串给前端。

## 6. 安全考量

- **口令不进日志/不落盘**：与导入页的口令处理一致。口令经 POST 提交给服务端用于加密（**不是**
  "只在浏览器内存中使用"），承诺是"不进日志、不落盘"。
- **文件不落服务端磁盘**：直接通过浏览器下载，避免服务端存储含密码的文件。
- **审计记录不含密码**：detail 只记录 `include_secrets` / `project_count` / `item_count` / `slugs`
  四个键，不记录配置内容。`slugs` 取自数据库返回的 `Project.slug`，不是用户提交的原始字符串。
- **权限校验**：单项目路由挂 `require_project(EDIT_PROJECT)`；批量路由没有 `{project_id}` 路径
  参数（挂 `require_project` 会在依赖解析期抛 `RuntimeError` → 500），改为"门外能力检查 +
  逐 slug `rbac.can()`"，两者都返回统一 404 / 静默跳过，不泄露存在性。
- **主密钥按调用时读取**：两条路由都用 `secretstore.load_master_key()`（不是
  `app.state.master_key` 那个启动期快照），与 `_webhook_state` 同一条约定——密钥轮换/删除后
  快照会与磁盘脱钩，把"解不开"伪装成"用户没设密码"。

## 6.1 失败响应的形状（客户端契约）

模态框用 `fetch` 提交，只能靠响应形状判成败，因此：

| 场景 | 普通表单 | 模态框（带 `X-Requested-With: XMLHttpRequest`） |
| --- | --- | --- |
| 成功 | `200` + `{"data", "filename", "project_count", "projects"}` | 同左 |
| 业务校验失败（空口令 / 未选项目 / 超上限 / 密钥不可读） | `200` + 重渲染的 HTML 页 | `400` + `{"error": "…"}` |
| CSRF 不匹配（`deps.check_csrf`） | `400` + `{"detail": "…"}`（FastAPI 默认处理器） | 同左 |

**前端必须同时看 `resp.ok` 与字段是否齐全**：JSON **不等于**成功——CSRF 的 400 也是 JSON。
只按 Content-Type 判断会把失败当成功，并下载一个名为 `undefined` 的文件（已验证过的真实缺陷）。

## 6.2 条目计数口径（`item_count`）

`item_count` = **HTTP 检查项 + 数据库实例 + 主机资产**，与 `BundleProject.item_count()` 同口径，
导出审计、导入审计、导入摘要三处必须一致（文案用"配置项"，不再写"检查项"）。

例外：`core.project_bundle.import_bundle()`（桌面端 / CLI 路径）**不写主机**，所以它的
`ImportReport.items` 只累计真正落盘的两类，不把被丢弃的主机算进"共写入 N 条"。

## 6.3 数量上限

批量导出最多 `core.project_bundle.MAX_PROJECTS`（200）个**不同**项目，超限回中文错误。
上限与导入端同一个常量：导出侧不设限可以产出一个**自己都读不回来**的包
（`read_bundle` 会抛"超过上限"）——"看起来成功的备份"是最坏的一类失败。重复 slug 先去重
（保序），否则同一个项目会被重复放进 payload。

## 6.4 主机资产的"存在性"语义（`host_assets` 键）

`host_assets` 出现在配置包里时，`[]` 与"键不存在"是**两件不同的事**：

| 包里的形态 | 含义 | 导入端行为 |
| --- | --- | --- |
| **有该键**（含空列表） | 导出端掌握主机清单 ⇒ **权威** | `overwrite` 整组替换（只删包外主机）；`merge` 只 upsert |
| **无该键** | 导出端不管主机（桌面端 / CLI 的包） | **不动**本地主机 |

服务端导出适配器**总是**写这个键（哪怕项目没有主机）；core 的 `build_payload` 在
`host_assets=None`（默认，桌面端 / CLI）时**不写**。读侧由
`BundleProject.hosts_known` 承载这个区别。

**为什么是硬要求**：把两者混为一谈，会让"用桌面端导出的包在服务端 overwrite 导入"变成
一次静默的数据丢失——本地已配好的主机、主机级 SSH 凭据覆盖、agent 令牌与指标历史被整组清空。

```mermaid
flowchart LR
  subgraph 旧实现（数据丢失）
    A1[overwrite 导入] --> B1[删光该项目全部 host_assets]
    B1 --> C1[级联删 host_credential_override]
    B1 --> D1[级联删 host_agent]
    B1 --> E1[显式删 host_metrics]
  end
  subgraph 现实现
    A2[overwrite 导入] --> B2{包里有 host_assets 键?}
    B2 -- 否 --> C2[不动本地主机]
    B2 -- 是 --> D2[只删包外主机\n保留指标历史\n包内主机凭据/令牌不受影响]
  end
```

配套两条：

1. 主机写入走 `host_dao.replace_assets()`（**单事务**：整组 upsert + 只删包外资产行），
   不再逐台 `delete_asset`（后者会顺手删 `host_metrics`，且每台各开一层事务，中途失败留半截）。
2. 导入备份（`bundle_import._snapshot_rows`）必须包含 `host_credential_override` 与 `host_agent`
   ——它们是**唯一**会被级联删掉、且无法从包里恢复的两张表；否则失败路径上那句
   "原数据已备份…可手工恢复"就是假话。

## 7. 与现有功能的关系

| 功能 | 方向 | 存储位置 |
| --- | --- | --- |
| 桌面端导出配置包 | 桌面 → 文件 | 本地文件 |
| **服务端导出配置包**（本功能） | 服务端 → 浏览器下载 | 不落盘 |
| 服务端导入配置包 | 文件 → 服务端 | 落库 |


三者共用同一配置包格式（`iims-project-bundle v1`），因此：
- 桌面端导出的包可以在服务端导入。
- 服务端导出的包可以在桌面端导入。
- 服务端导出的包可以在服务端再次导入（备份/迁移场景）。

## 8. 测试策略

- **单元测试**：复用 `core/project_bundle` 已有的加密/解密测试，验证服务端路由返回的 JSON 可被 `read_bundle()` 正确解析。
- **集成测试**：验证导出 → 导入的完整闭环（服务端导出 → 重新导入到新项目）。
- **权限测试**：无 `EDIT_PROJECT` 能力的用户访问导出 API 应返回 404。
- **安全测试**：口令不在审计记录中出现；文件名不含敏感信息。
