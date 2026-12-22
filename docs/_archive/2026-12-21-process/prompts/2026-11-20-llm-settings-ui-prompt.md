# 大模型参数界面配置（系统设置页）——实现提示词（2026-11-20）

> **状态：已实现（2026-11-22，多供应商扩展版）**。最终语义见
> [`docs/designs/2026-11-22-llm-provider-settings-design.md`](../designs/2026-11-22-llm-provider-settings-design.md)
> （实现后回写，含与本提示稿的差异清单 §8）。与本文的关键差异：单供应商 `app_setting`
> 五键 → 多供应商两表（0038 迁移）；`llm_enabled` 键不设（供应商停用语义覆盖）；
> timeout / 脱敏档仍 env-only；`MANAGE_SETTINGS` 守卫落在 `/settings/llm` 专页；
> `GLOBAL_AAD_SCOPE = "__global__"` 拍板沿用。以下原文按历史状态保留。
>
> **不含任何凭据**；实现产物（代码 / 日志 / 报告 / 测试）中不得出现真实 API key 或真实服务地址。
> **设计前提**：大模型 AI 解读已实现（`llm_gateway` / `llm_redact` / `ai_advisor` / 0035 缓存），
> 本功能是它的**配置面增强**，严禁碰判定链路（verdict / 阈值 / 告警 / 通知一条都不动）。

---

## 0. 一句话目标

给「大模型 AI 解读」补上**界面配置**：新增超管专属的「系统设置」页（左导航新入口），
在页面上配置大模型服务地址 / API key / 模型名 / 超时 / 脱敏档位与启用开关，
替代此前只能改容器环境变量的配置方式；**页面优先、环境变量兜底、显式开关总关**。

## 1. 现状（已核实事实，勿重复探查；行号会漂移，以符号名为准）

### 1.1 配置读取链路

| 挂点 | 文件 | 事实 |
| --- | --- | --- |
| 环境变量读取 | `iims_server/llm_gateway.py` | `config()` **按调用时读** env（`IIMS_LLM_BASE_URL/_API_KEY/_MODEL/_TIMEOUT_SECONDS/_REDACT_PROFILE`），`BASE_URL` 空 = 返回 `None` = 全站 AI 关闭；`DEFAULT_TIMEOUT_SECONDS = 30.0`；`chat()` 返回 `(文本|None, 中文原因|None)` **绝不抛**；`_TRANSPORT` dict 是离线测试注入点（照 `k8s_client._TRANSPORT` 先例）；API key 只进请求头、日志只打类型名 |
| 三个调用点 | `iims_server/ai_advisor.py` | `generate_run_summary` / `interpret_alert` / `interpret_todo` 各自调 `llm_gateway.config()`——**三处调用点均有 `conn` 在手**（executor worker 自开连接 / 路由依赖注入），切到"页面配置"只需换配置来源函数 |
| 解读端点 | `iims_server/web/routes_ai.py` | `POST /projects/{id}/ai/interpret`，`VIEW_REPORTS`，不写审计（纯缓存写入） |
| 脱敏档位 | `iims_server/llm_redact.py` | `PROFILES = ("public", "internal")` 是**唯一来源**，页面下拉必须取它，不许另写清单 |

### 1.2 设置存储与权限（本功能的两个"现成地基"）

| 挂点 | 文件 | 事实 |
| --- | --- | --- |
| 全局键值表 | `iims_server/dao/settings.py` | `app_setting` 表 + `DEFAULTS` **严格键名注册表**（未知键 `KeyError`，拼错立刻爆）；`get / get_bool / set / all`；**目前没有任何页面写入端**（timezone / retention / 密码策略等键从无 UI）——本功能是第一个全局设置界面 |
| 权限能力 | `iims_server/rbac.py` | `Capability.MANAGE_SETTINGS` **已定义且在 `GLOBAL_CAPABILITIES` 里，但全仓无路由使用**（预留位）；`can()` 对全局能力只放行 `superadmin`（`user.is_superadmin`），项目管理员/操作者/访客一律 `False` |
| 路由守卫 | `iims_server/web/deps.py` | `deps.require(capability)`（全局能力专用，`Depends(deps.require(...))` 形状**结构性防忘调用**；权限不足统一 404 不暴露存在性）；写路由再调 `deps.check_csrf` |
| 管理页先例 | `iims_server/web/routes_admin.py` | `_REQUIRE_MANAGE_USERS = [Depends(deps.require(rbac.Capability.MANAGE_USERS))]`；表单 POST → 重定向 + flash / 错误页模式；`active == 'admin_users'` 高亮 |
| 导航显隐 | `iims_server/web/templates/base.html` | `{% if capabilities and 'manage_users' in capabilities %}` 包裹入口；新入口照此用 `'manage_settings' in capabilities` |
| CSRF 表单 | `templates/admin_users.html` / `me.html` | `<input type="hidden" name="csrf_token" value="{{ csrf_token }}">` |
| 密文存取 | `iims_server/secretstore.py` | `encrypt_secret / decrypt_secret / decrypt_or_reason`；AAD **唯一构造点** `core.secrets.record_aad(record_id, project_id)`（`iims/core/secrets.py:101`，两参均为 int|str）；空串 `""` = 未设置、`None` = 不修改（**DAO 层语义，加密层不猜**）；`decrypt_or_reason` 收敛成 `(False, 中文原因)` 三态；主密钥不可读时写非空密文要**中文报错**（`dao/projects.py` webhook 先例："密钥不可读，无法加密飞书 webhook"） |
| 表单校验先例 | `iims_server/smtp_settings.py` | `validate_smtp_form` / `classify_smtp_error` 纯函数，页面保存路由与 CLI 共用一份 |
| 审计 | `iims_server/dao/audit.py` | 全局动作先例 `api_token_created` / `api_token_revoked`（detail 只记名称与前缀）；**detail 键集要登记两处**：`audit.py` 的标签表 + `tests/test_server_audit_secrets.py::DETAIL_KEYS`，漏登记守卫会响 |
| 迁移 | `iims_server/migrations.py` | 最新 **0035**（`ai_slow_sql_advice`，曾与 0034 撞号 rebase 顺延）；本功能**无需新迁移**（`app_setting` 已存在） |
| 路由注册 | `iims_server/web/app.py` | `include_router` 顺序表；新 settings 路由注册在 `admin_router`（227 行）附近 |
| 既存测试 | `tests/` | `test_server_llm_gateway.py` / `test_llm_redact.py` / `test_server_ai_advisor.py` / `test_server_ai_routes.py` / `test_server_rbac.py` / `test_server_audit_secrets.py` |

## 2. 明确不做

- 不碰 `llm_gateway.chat()` 的传输语义（不重试、不改错误七分类的**类别**，只改文案措辞）。
- 不碰 AI 解读的判定边界：verdict / 阈值 / 告警 / 通知 / 缓存策略（24h）零改动。
- 不做其他全局设置项的编辑（timezone / retention_days / 密码策略等键**本期不做**——页面按分区卡片结构设计，后续往里加分区）。
- 不做 `iims-server llm-set` / `llm-test` CLI（D7，见 §3）。
- 不进配置包导出 / 导入（站点级事实，非项目级；D8）。
- 不新增数据库迁移、不登记 retention（`app_setting` 是 upsert 型键值表，非追加型）。
- `iims/core` 零改动（LLM 是服务端能力，core 不 import LLM，反向亦然）。

## 3. 决策点（建议拍板已内置；**改判请先改本表再开工**）

| # | 决策 | 拍板（内置值） | 理由 / 改判点 |
| --- | --- | --- | --- |
| D1 | API key 存储 | **加密入库**：`app_setting` 新键 `llm_api_key_enc`（`secretstore.encrypt_secret`，AAD = `record_aad("llm_api_key", GLOBAL_AAD_SCOPE)`）；全局 scope 常量 `GLOBAL_AAD_SCOPE = "__global__"`（slug 校验**永远不可能产生**的值）定义在 `llm_settings.py` 单点 | 与项目 webhook/SMTP 密码同一套 secretstore（库里已承载密文，不新增暴露面）；这是 self_check D1（2026-11-13）推迟的「全局凭据存储」**首个落地点**，v1.3 若做全局凭据体系以此为准扩。改判 B：key 仍走 env、页面只配非敏感参数——则删掉本表后续关于密文的三条需求 |
| D2 | env 与页面优先级 | **页面优先、env 兜底 + 显式开关 `llm_enabled`**（默认 `"1"`）；`llm_enabled=0` 时全站 AI 关闭，env 有值也不例外 | 开关是唯一不受兜底干扰的关闭手段（清空页面 base_url 会回落 env，语义见 §4.2）；`DEFAULTS` 默认 `"1"` 保证**存量 env 部署零行为变化**。改判「env 优先」则页面要显示生效来源且关闭语义反转 |
| D3 | 入口形态 | 左导航新增「**系统设置**」`/settings`，`MANAGE_SETTINGS` 守卫（仅超管可见可入），模板 `settings.html` 本期只有「大模型」一个分区 | `MANAGE_SETTINGS` 本就是预留位；分区结构给 timezone/密码策略等留扩展位。改判「只做 LLM 专页不进导航」则改成项目页卡片形态（但 LLM 是全站的，放项目页语义不对） |
| D4 | 生效装配点 | 新模块 `iims_server/llm_settings.py`：`effective_config(conn)` 是页面/env 合并的**唯一装配点**；`llm_gateway.config()` 保持 env-only 原语不动；`ai_advisor` 三处调用点改走 `effective_config` | 配置读取单源化（同 §4 第 4 条"唯一来源"精神）；gateway 保持纯传输层，不感知 SQLite |
| D5 | 测试连接 | `POST /settings/llm/test` 测**已保存**的生效配置（照 `smtp-test` 先例），极小 prompt（"只回复 OK"），走 `_TRANSPORT` 可离线测试；页面提示「先保存再测试」 | 与既有两个测试通知按钮口径一致、校验面最小。改判"测表单草稿"则端点要收全部字段含 key，验证面翻倍 |
| D6 | 审计 | 保存成功记全局动作 `llm_settings_updated`（中文标签"更新大模型设置"），detail 只记 `changed_keys`（键名数组）+ `api_key_changed`（布尔）——**绝不记任何值**；测试连接无状态变更不写审计（照 routes_ai 口径）；两处键集登记（audit.py 标签表 + `test_server_audit_secrets.py::DETAIL_KEYS`） | 照 `api_token_created` 先例；页面动作有操作者，user_id + ip 正常凑齐 |
| D7 | CLI | **不做** `llm-set` / `llm-test` | 页面 + env 兜底已覆盖所有场景；避免出现第二套配置写入端与页面漂移。改判条件：出现"只能 SSH 无浏览器"的真实运维诉求 |
| D8 | 配置包 | 不进 bundle 导出 / 导入 | 站点级事实不属于任何项目；`app_setting` 本就不在包格式里 |
| D9 | 校验界数字 | timeout 允许范围 **1–120 秒**（常量 `TIMEOUT_MIN_SECONDS` / `TIMEOUT_MAX_SECONDS` 只住 `llm_settings.py`，注释写明「表单校验界，非业务阈值」） | 遵守 §4 第 4 条挂号原则：数字要么进既有唯一来源，要么在自己的新模块单点定义并在 AGENTS.md 挂号；120 是校验上限不是告警阈值，不改 verdict 语义 |

## 4. 功能需求

### 4.1 `iims_server/llm_settings.py`（新模块，配置域唯一入口）

```
GLOBAL_AAD_SCOPE = "__global__"        # D1：全局密文的 AAD scope，永不与 slug 相撞
LLM_RECORD_ID = "llm_api_key"          # record_aad 第一参
TIMEOUT_MIN_SECONDS / TIMEOUT_MAX_SECONDS = 1 / 120   # D9 校验界

validate_llm_form(values: dict) -> dict[str, str]     # 照 smtp_settings.validate_smtp_form：错误键→中文文案，无错返回 {}
effective_config(conn) -> EffectiveLlmConfig          # 唯一装配点（语义见 4.2）
load_api_key(conn) -> tuple[str|None, str|None]       # decrypt_or_reason 三态：(明文|None, 原因|None)；未设置返回 (None, None)
save_llm_settings(conn, form: dict, *, api_key: str|None, clear_api_key: bool) -> None
                                                       # api_key=None 且 clear=False = 不修改（secretstore 的 None 语义）；
                                                       # clear_api_key=True = 写空串；有值 = 加密写入；
                                                       # 主密钥不可读且要写非空密文 → 中文 RuntimeError（照 webhook 先例，绝不静默写空）
```

`EffectiveLlmConfig`（dataclass）：`config: LlmConfig | None`、`source: str`（`"page"` / `"env"` / `"off"` / `"unset"`）、`reason: str | None`（`config` 为 `None` 时的可操作中文）。页面"生效状态区"与 `ai_advisor` 共用这一个函数。

### 4.2 生效语义（自上而下短路，实现必须与表逐条一致并按表写测试）

| # | 条件 | 生效 | source | reason（None 时） |
| --- | --- | --- | --- | --- |
| 1 | `llm_enabled = 0` | 无 | `off` | 「大模型功能已在系统设置页关闭」 |
| 2 | 页面 `llm_base_url` 非空 | 用页面五元组组装 `LlmConfig`（key 解密失败 → 无 + `KEY_UNREADABLE`/`DECRYPT_FAILED` 原因） | `page` | — |
| 3 | 页面 base_url 空（未配置过或清空） | 回落 `llm_gateway.config()`（env）；env 有 base_url → env 生效 | `env` | — |
| 4 | env 也没有 | 无 | `unset` | 「未配置大模型接口：可在系统设置页配置，或设置环境变量 IIMS_LLM_BASE_URL」 |

不变量：**改前所有 env 部署的行为零变化**（`llm_enabled` 默认 `"1"`、页面键默认空 → 走第 3/4 行，与今天完全一致）。这条必须有回归测试钉住。

### 4.3 表单与校验（`validate_llm_form`，全部中文可操作文案）

| 字段 | 校验 | 备注 |
| --- | --- | --- |
| 启用开关 `enabled` | `"1"`/`"0"` | checkbox；关=后续字段只存不校验 |
| 服务地址 `base_url` | 启用时必填；`http://` 或 `https://` 开头；**拒绝已带 `/chat/completions` 等路径尾**（文案：「只填到根地址，不要带 /chat/completions 路径」）；去尾斜杠（gateway 会 `rstrip("/")` 后拼路径） | 填错路径尾是最常见的接入失败原因 |
| 模型名 `model` | 启用且 base_url 有值时必填 | gateway 对空 model 已有兜底文案，这里提前拦 |
| 超时 `timeout_seconds` | 空 = 用网关默认 30；数字必须在 1–120（D9） | 空串语义 =「跟随默认」，不是 0 |
| 脱敏档位 `redact_profile` | 空 = `public` 默认；非空必须 ∈ `llm_redact.PROFILES`（**唯一来源**，下拉直接取它） | 不许在模板里硬编码两个选项 |
| API key | **不进 validate_llm_form**；路由层三态：表单留空 = 不修改、勾选「清除」= 写空串、填新值 = 加密写入 | 页面只显示「已设置 / 未设置」+ 密钥不可读时的红色三态提示（`decrypt_or_reason`），**明文与密文都不回显** |

### 4.4 路由（新文件 `iims_server/web/routes_settings.py`，注册进 `app.py` admin_router 附近）

- 守卫：三条路由全部 `dependencies=[Depends(deps.require(rbac.Capability.MANAGE_SETTINGS))]`（**只有超管能过**，非超管 404）。
- `GET /settings`：渲染 `settings.html`（active='settings'）；context **只许含非敏感投影**——base_url / model / timeout / profile / enabled / api_key 状态三态 / 生效来源；**绝不含 `llm_api_key_enc` 密文**（注意 `settings_dao.all()` 会带出全部键值，不许整包传给模板）。
- `POST /settings/llm`：`check_csrf`（照 routes_admin 表单模式）→ `validate_llm_form` → `save_llm_settings` → 审计（D6）→ 重定向回页面 + flash「已保存」；校验失败重定向 + 错误 flash，**不丢用户已填内容**（flash 回填或错误页带值，照既有模式）。
- `POST /settings/llm/test`：`check_csrf` → `effective_config` → `llm_gateway.chat(_SYSTEM_测试, "只回复 OK")` → JSON `{ok, reason?, model, elapsed_ms}`；**不重试**（gateway 既有语义）；不写审计（D6）；`ai_interpret` 的「异常折成 JSON 绝不 500」同款兜底。
- 不提供 GET 写形态、不留 `?op=` 兼容面；本页无 `/api/agent` 那种无 cookie 通道。

### 4.5 页面（新文件 `iims_server/web/templates/settings.html`）

- 复用全站 `.card` / 表单样式体系，**零新增 CSS**（照 2026-11-17 数据对账页「零 CSS 新增」改造先例）；分区卡片结构（本期一块「大模型」，后续可加）。
- 生效状态条：source 四态中文（页面配置生效 / 环境变量兜底生效 / 已关闭 / 未配置）+ 当前模型名 + 超时/档位。
- 表单照 admin 页模式：`csrf_token` 隐藏字段、提交后重定向 flash。
- API key 行：状态徽标（已设置/未设置）+ 密码输入框 + 「清除已存 key」独立勾选 + 帮助文案「留空表示不修改」。
- 未配置/关闭时页面给出可操作引导（配好 → 告警/待办页会出现「AI 解读」按钮，日报会出现 AI 摘要区块）。

### 4.6 文案改动（gateway 源中立化——cfg 现在可能来自页面）

`llm_gateway.chat()` 与相关文案把 env 名改成「两条配置路径」措辞（**类别不变，只改字**）：

| 现 | 改 |
| --- | --- |
| 「未配置大模型接口（IIMS_LLM_BASE_URL 为空）」 | 「未配置大模型接口：可在系统设置页配置，或设置环境变量 IIMS_LLM_BASE_URL」 |
| 「未配置模型名（IIMS_LLM_MODEL 为空）」 | 「未配置模型名：请在系统设置页填写，或设置环境变量 IIMS_LLM_MODEL」 |
| 「模型服务不可达（…），检查 IIMS_LLM_BASE_URL 指向」 | 「模型服务不可达（…），请检查服务地址」 |
| 「认证失败（401/403），检查 IIMS_LLM_API_KEY」 | 「认证失败（401/403），请检查 API Key」 |

`ai_advisor` 未配置分支改用 `effective_config` 返回的 reason（不再自拼 env 名）；相关测试断言同步改。

### 4.7 日志与凭据红线（违反即 bug）

- API key 明文只出现在：表单 POST、内存、gateway 请求头——**绝不**进日志 / 审计 detail / 模板 / HTML / 异常消息 / 测试断言字面量。
- 密文 `llm_api_key_enc` 绝不进任何页面渲染、flash、`settings.all()` 的外传路径。
- `llm_settings.py` 新增日志只记键名与操作类别，照 gateway「只打类型名」口径。

## 5. 实现顺序（建议）

1. `dao/settings.py` 的 `DEFAULTS` 追加 6 键：`llm_enabled="1"`、`llm_base_url=""`、`llm_model=""`、`llm_timeout_seconds=""`、`llm_redact_profile=""`、`llm_api_key_enc=""`（**必须先进注册表**，否则 `settings.set` 直接 KeyError）。
2. 新建 `iims_server/llm_settings.py`（§4.1 全部符号）+ 单测（validate 边界 / 四态矩阵 / AAD 隔离 / key 三态 / 主密钥缺失报错）。
3. `ai_advisor.py` 三处调用点切到 `effective_config(conn)`；`llm_gateway.py` 按 §4.6 改文案；既有测试同步。
4. `routes_settings.py` + `app.py` 注册 + `settings.html` + `base.html` 导航项（`manage_settings` 显隐）。
5. Web 测试（守卫 404 / CSRF / 密文不渲染 / 测试端点假传输 / audit 键集登记两处）。
6. 文档回写：新建 `docs/designs/2026-11-20-llm-settings-ui-design.md`（最终语义）；AGENTS.md 能力表加「大模型参数界面配置」行并在 §4 第 4 条挂号 D9 校验界；本提示词头部状态改「已实现」+ 差异清单（照 slow-sql 提示词格式）。

## 6. 验收清单

- [ ] 零迁移（未动 `migrations.py`）；若 D 系改判建表，迁移号取 0036 并核对撞号。
- [ ] 存量 env 部署**零行为变化**有回归测试钉住（页面键全默认 → 走 env 兜底路径）。
- [ ] `llm_enabled=0` 时全站 AI 关闭（报告区块不出现、解读按钮给出关闭原因），env 有值也不例外；`effective_config` 四态矩阵测试逐行对应 §4.2。
- [ ] API key 明文只进请求头；密文不进任何模板/日志/审计/`settings.all()` 外传；有守卫测试（HTML 响应不含 `v1.` 密文前缀）。
- [ ] AAD 走 `record_aad` 唯一构造点；`__global__` 与任意真实 slug 的密文互解必失败（隔离测试）。
- [ ] 主密钥不可读时保存给出中文报错，绝不静默写空密文。
- [ ] 三条路由全超管（非超管 404）、写路由全 `check_csrf`、GET 无副作用。
- [ ] 表单校验全中文可操作；profile 下拉取 `llm_redact.PROFILES`；timeout 界 1–120 且常量单点。
- [ ] 测试连接端点离线可测（`_TRANSPORT` 注入）、不重试、异常折 JSON 不 500。
- [ ] `llm_settings_updated` 审计只记 `changed_keys` + `api_key_changed` 布尔；audit.py 标签表与 `test_server_audit_secrets.py::DETAIL_KEYS` 两处登记齐全。
- [ ] 全部新增测试离线（假传输 / 临时数据目录），不连真模型服务、不发真网络请求。
- [ ] AGENTS.md 能力表 / 设计稿 / 本提示词状态已回写；版本号未在任何新代码写死。

## 7. 已知坑（照抄既有教训）

1. **AAD 三混陷阱**（secretstore 头号教训）：AAD 只能经 `record_aad(record_id, scope)` 构造；slug / uuid / 全局常量混用会让解密抛 `DecryptError`，页面上看着像"密钥坏了"，极难排查。全局 scope 常量一经上线**永不可改**（改了 = 已存密文全部解不开）——写进设计稿并加注释。
2. **表单留空 ≠ 清空**：`None` 是 DAO 层"不修改"，`""` 才是"没有这个秘密"；加密层不猜语义（secretstore 模块头写死了这条）。清除必须走显式勾选。
3. `settings._known` 对未知键抛 `KeyError`——新键先注册再读写；`settings.all()` 返回**全部**键值（含密文），调用方只许投影。
4. **测试绝不连真网**：`llm_gateway._TRANSPORT` dict 注入假 `post`；真端点连通性只靠页面「测试连接」人工验证（§2 硬边界）。
5. `deps.require` 只支持**全局能力**；非超管走 `can()` 直接 `False` → 404。别把 `require_project` 挂上来——本页不在项目作用域。
6. 写路由漏 `check_csrf` = CSRF 面回归；`/api/agent/*` 那个"唯一豁免"与本页无关。
7. 服务端**单 worker + 进程内调度**是硬约束；`effective_config` 每次现读库（照"路径按现值计算"同款纪律），不许模块级缓存配置。
8. `chat()` 失败返回 `(None, 原因)` 不抛异常——测试连接端点必须沿用"绝不满 500"（routes_ai 同款兜底）。
9. 校验界数字（1–120）不是业务阈值：不改 verdict、不进 `alert_rules`，但按 §4 第 4 条在 AGENTS.md 挂号单点来源。
10. 文案两条路径都要给（页面 / env），只提 env 会让页面用户以为没入口，只提页面会让容器运维找不到兜底。
11. 版本号唯一来源 `iims/__init__.py` 的 `__version__`——文档/代码里都不写死目标版本。
12. 日常提交在 `develop`；提交前至少跑一遍离线测试（§6 常用命令）。
