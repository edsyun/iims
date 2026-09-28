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

- 每个项目行前添加复选框。
- 当选中 ≥ 1 个项目时，列表顶部显示"导出选中项目"按钮。
- 点击后弹出模态框（内容与详情页相同，但摘要显示选中项目的数量和总检查项数）。
- 调用 `GET /projects/export/bundle?slugs=a,b,c`（JSON API）。

### 4.3 模态框通用规则

- 口令**不进日志、不落盘**（与导入页的口令处理一致）。
- 项目摘要仅显示计数，不暴露实际配置内容。
- 下载由浏览器触发（`<a download>` 或 `URL.createObjectURL`），文件不经过服务端存储。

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

- **口令不进日志/不落盘**：与导入页的口令处理一致。
- **文件不落服务端磁盘**：直接通过浏览器下载，避免服务端存储含密码的文件。
- **审计记录不含密码**：detail 只记录计数，不记录配置内容。
- **权限校验**：每个导出的项目都要通过 `require_project(EDIT_PROJECT)` 校验。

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
