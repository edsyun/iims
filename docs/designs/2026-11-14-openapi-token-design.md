# OpenAPI Token（机器凭据读 API）设计（规格）

- 状态：设计稿（随本提交实现）
- 版本：v1.3 候选
- 日期：2026-11-14
- 来源：v1.2 路线图规划（`../_archive/2026-12-21-process/plans/2026-11-13-v1.2-roadmap-planning.md`） §3 提案 4

## 1. 背景（现状事实）

- B8/B9 JSON API（`docs/designs/v1.1-api-spec.md`：`GET /api/projects/{id}/alerts`、
  `GET /api/projects/{id}/alerts/{alert_id}`、`GET /api/projects/{id}/metrics/trend`）
  的认证**只有 cookie 会话**一条链（`web/deps.py:93` `get_current_user`，纯 cookie 解析；
  `require_project` 依赖它），外部系统 / 大屏没有机器凭据。
- 令牌"只存 sha256、明文一次"是成熟先例（`dao/host_agent.py:10` + `agent_collect.py:100-112`，
  `TOKEN_PREFIX = "iims_agent_"`）。
- 红线（AGENTS §3）：`/api/agent/*` 是全仓唯一不调 `check_csrf` 的写路由——**绝不回退 cookie**。

## 2. 目标

1. 用户可在 `/me` 页自助创建 / 吊销 **API Token**（机器凭据）；明文只在创建响应里出现一次。
2. B8/B9 的 **3 条 GET 路由**接受 `Authorization: Bearer <token>`；权限 = 令牌属主的
   `VIEW_REPORTS`（经 rbac/scope 派生，行级防线不变）。**只读**：POST / PATCH 写路由不接令牌。
3. 全程审计（创建 / 吊销），`last_used_at` 记录使用痕迹。

## 3. 关键决策

### D-a 双认证模式：**头在场即切换，绝不混用**

`Authorization: Bearer` 头**在场** → 只走令牌路径（无效 = 认证失败，**绝不回落 cookie**）；
头**不在场** → 原 cookie 路径（浏览器行为零变化）。为什么这样不是"回退 cookie"红线：
该红线防的是「免 CSRF 的写路由回落 cookie = CSRF 面回归」；这里是**只读 GET** 且
头在场时禁用 cookie——失效/吊销的令牌不会静默继承浏览器会话，两条凭据互不污染。

### D-b 认证失败行为与现状一致

令牌无效/缺失（头在场但坏）与 cookie 无会话**同形态**：`NotAuthenticated` → 全局
303 到登录页（现状对未认证 API GET 就是这个行为，**契约零变化**）。不引入 401 JSON
信封——那是行为变更，机器客户端以「非 200 = 检查凭据」接入即可。

### D-c 令牌模型：属主制、只读、可吊销

- 令牌属于**用户**（owner）；能力经 owner 的 roles 走 `rbac.capabilities_for` /
  `scope_for_user` 派生——**owner 在某项目失去 `VIEW_REPORTS`，令牌随之失效**（行级防线复用）。
- **只读的结构性保证**：令牌 principal 只被接到 3 条 GET 路由；写路由（PATCH/POST）
  仍走 cookie + CSRF——令牌**在结构上**发不出写请求。
- 明文 `iims_api_` + `token_urlsafe(32)`；库中只存 sha256 + **`token_prefix`（前 12 字符）**
  供列表辨识；明文只在创建响应渲染一次。

### D-d 管理入口：`/me` 自助，不做 admin 发放

创建 / 吊销都是用户对自己的令牌操作（`/me` 页新卡片）；不实现"给他人发令牌"——
那需要 admin 选人 UI 与审批流，YAGNI。

### D-e 数量上限

每用户**至多 5 条未吊销**令牌（DAO 层校验，中文报错）——防无界增长；吊销后可再建。

## 4. 数据模型（迁移 0031）

```sql
CREATE TABLE IF NOT EXISTS api_token (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      TEXT NOT NULL REFERENCES user(id) ON DELETE CASCADE,
    name         TEXT NOT NULL DEFAULT '',
    token_hash   TEXT NOT NULL UNIQUE,
    token_prefix TEXT NOT NULL DEFAULT '',   -- 明文前 12 字符，列表辨识用（非机密）
    created_at   TEXT NOT NULL,
    last_used_at TEXT NOT NULL DEFAULT '',
    revoked_at   TEXT NOT NULL DEFAULT ''    -- 非空 = 已吊销（保留行供历史展示）
);
CREATE INDEX idx_api_token_user ON api_token(user_id, revoked_at);
```

## 5. 认证接线（deps 三件套，**零 blast radius**）

现有链的每一段都传递依赖 `get_current_user`（cookie），令牌路径不能复用——新增
**平行三件套**（不替换、不改既有函数，其它 ~40 条路由零影响）：

| 依赖 | 行为 |
| --- | --- |
| `get_principal` | Bearer 头在场 → `api_tokens.authenticate` → `app.state.get_user` → 启用校验；不在场 → `get_current_user`。两侧都把 `roles` / `capabilities` 缓存进 `request.state`（下游 `get_roles` / `get_capabilities` 的缓存读取自动复用） |
| `get_principal_roles` | `grants.roles_of(principal.id)`（读 request.state 缓存） |
| `get_principal_scope` | `rbac.scope_for_user(principal, roles)`（防线 2 同源） |
| `require_principal_project(cap)` | 镜像 `require_project`：路径参数 `project_id` → `rbac.require` + `scope.require`（双 404 口径不变），principal 版 |

B8/B9 的 **3 条 GET 路由**把 `_REQUIRE_VIEW` + `deps.get_scope` 换成 principal 版；
**PATCH / POST 两条写路由一字不动**（cookie + `check_csrf`）。

## 6. 模块改动清单

| # | 文件 | 改动 |
| --- | --- | --- |
| 1 | `migrations.py` | 0031（§4） |
| 2 | `dao/api_tokens.py`（新） | `hash_token` / `issue`（上限 5）/ `list_for_user` / `revoke` / `authenticate`（吊销行 → None）/ `touch`（last_used_at） |
| 3 | `web/deps.py` | §5 四件套 |
| 4 | `web/routes_alerts.py` | 3 条 GET 路由换 principal 依赖；**写路由不动** |
| 5 | `web/routes_home.py` | `POST /me/tokens`（创建，明文一次性渲染）+ `POST /me/tokens/{token_id}/revoke`；`me_page` 挂令牌清单 |
| 6 | `web/templates/me.html` | 「API Token」卡片：创建表单（名称）+ 清单（前缀 / 状态 / last_used）+ 吊销按钮 + 明文一次性展示框 |
| 7 | `dao/audit.py` | `api_token_created` / `api_token_revoked` 标签（全局动作，`project_id` 为空） |
| 8 | `docs/designs/v1.1-api-spec.md` | 认证节：双模式 + 失败行为 + 只读边界 |

## 7. 权限与审计

| 动作 | 能力 | 审计 |
| --- | --- | --- |
| 查看 /me 令牌卡片 | 登录（自身） | 无 |
| 创建 / 吊销 | 登录（自身）+ `check_csrf` | `api_token_created`（`{name, prefix}`）/ `api_token_revoked`（`{token_id, prefix}`）——全局动作，`project_id` 留空、带 `user_id` |
| Bearer 调 GET API | owner 的 `VIEW_REPORTS`（rbac 派生） | 不审计（读路径零噪音；`last_used_at` 即痕迹） |

## 8. 验收标准（AC）

- **AC1** DAO：issue 返回明文一次、库里只有哈希与前缀；authenticate 正确路径返回行、
  吊销后 None、上限 6 条中文报错；revoke 仅属主。
- **AC2** Bearer 调 B8 列表：project-admin 令牌 → 200 契约字段；无成员关系的用户令牌 → 404；
  吊销后 / 伪造令牌 → 303 登录页（与 cookie-less 同形态）。
- **AC3** Bearer 调 B9 trend：200；owner 令牌继承角色（viewer 令牌也能读）。
- **AC4** 头在场不回退 cookie：同一客户端带着**无效 Bearer** + **有效会话 cookie** 调 GET →
  仍认证失败（不静默切回 cookie）。
- **AC5** 写路由不接令牌：带有效 Bearer、无会话 PATCH 告警状态 → 未认证（303），**不是** 200。
- **AC6** /me 页：令牌卡片渲染、创建后明文只出现一次、清单只显示前缀、吊销后状态更新；
  CSRF 缺失 400；上限报错中文。
- **AC7** 审计：created / revoked 各一行，标签正确，detail 无明文。
- **AC8** 全量离线测试通过；现有 cookie 路径回归零变化（`test_server_web_alerts` 全绿）。

## 9. 测试策略（全部离线）

新增 `tests/test_server_api_token.py`：DAO（AC1）、Bearer 双模式（AC2-AC5，假引擎 world 照
`test_server_web_alerts.py`）、/me 页与审计（AC6-AC7）。守卫登记：写路由清单 + `_form_for`、
schema shape、审计标签 + `DETAIL_KEYS`（全局动作键集）。

## 10. 刻意不做

- 不做令牌过期时间（吊销机制足够，YAGNI）。
- 不做细粒度权限（令牌跟随 owner 角色；需要只读子集 = 建一个 viewer 账号再发令牌）。
- 不做令牌对写路由的授权（B8 写操作保持 cookie + CSRF）。
- 不做管理端发放 / 令牌使用日志（`last_used_at` 即痕迹；审计只记创建/吊销）。
- 不做 `/api/agent/*` 混通道（该通道有自己的令牌体系与免 CSRF 特例）。
- 不做速率限制（读接口量级小；需要时上反代层）。
