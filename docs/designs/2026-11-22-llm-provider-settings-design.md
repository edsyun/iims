# 大模型供应商界面配置——设计（规格）

> 状态：**已实现**（2026-11-22，迁移 0038）。本文是「实现后回写」的最终语义；
> 规划前身是 `docs/_archive/2026-12-21-process/prompts/2026-11-20-llm-settings-ui-prompt.md`（`../_archive/2026-12-21-process/prompts/2026-11-20-llm-settings-ui-prompt.md`）
> （单供应商形态的提示稿，D1/D2/D4 等拍板沿用于本设计，差异见 §8）。

## 1. 一句话目标

把「大模型 AI 解读」的 provider 配置从纯环境变量升级为**界面配置**：
超管在「模型设置」页维护**供应商清单**（Base URL / API 格式 / API Key / 启用）与每个供应商的
**模型清单**（照模型设置截图字段全集），项目页的「AI 大模型」卡片从清单里**选一个模型**；
配置读取语义是**页面优先、环境变量兜底**——存量 env 部署零行为变化。

## 2. 决策点（拍板记录）

| # | 决策 | 拍板 | 理由 |
| --- | --- | --- | --- |
| D1 | 形态 | **多供应商**（照截图形态），不是提示稿的单供应商 `app_setting` 五键 | 用户明确按截图来；供应商 = 凭据 + 地址 + 格式的自然聚合 |
| D2 | API 格式 | **同时实现** OpenAI 兼容与 Anthropic Messages | gateway 加 `api_format` 分派分支即可，两种 payload/header/响应解析各自独立 |
| D3 | 项目级语义 | **只做选择**：项目从全局模型清单选一个（或跟随全局默认），不自建供应商 | 凭据全局只存一份；项目级零密文、配置面最小 |
| D4 | 模型字段 | **照截图全要**（上下文窗口 / 最大输出 Token / 输入类型 / 能力 / 推理等级 / 推理参数映射） | 其中只有「模型 ID」与「最大输出 Token」进行为，其余是展示型留痕（§5） |
| D5 | env 去留 | **页面优先、env 兜底**（照提示稿 D2） | 存量部署零迁移零行为变化；清空页面配置自动回落 env |

## 3. 数据模型（迁移 0038）

```
llm_provider(id PK, name, api_format CHECK IN ('openai','anthropic'),
             base_url, api_key_enc, enabled, sort, created_at, updated_at)
llm_model(id PK, provider_id FK→llm_provider ON DELETE CASCADE,
          model_id, context_window NULL, max_output_tokens NULL,
          input_kinds DEFAULT 'text', capabilities, reasoning_levels,
          reasoning_param_map, enabled, is_default, sort, created_at, updated_at)
CREATE UNIQUE INDEX idx_llm_model_default ON llm_model(is_default) WHERE is_default = 1;
ALTER TABLE project ADD COLUMN llm_model_id TEXT NOT NULL DEFAULT '';
```

- 两张配置表都是 **upsert 型**（非追加），**不登记** `retention._TABLES`。
- `project.llm_model_id` **刻意无外键**（与 `user.default_project` 同款）：模型被删时
  选择静默失效、`resolve_config` 每次现校验并回落；删供应商 / 删模型的 DAO 会在
  **同一事务**里清掉引用（`dao/llm_settings.delete_provider` / `delete_model`）。
- DAO 分层：`dao/llm_settings.py` 的供应商 / 模型函数**不接 scope**（全局表，与
  `dao/settings.py` 同款）；`project_model_id` / `set_project_model` 接 `scope`
  第一参数且无默认（守卫测试按参数名扫描）。

## 4. 配置装配语义（唯一装配点 `llm_settings.resolve_config`）

| # | 条件 | 生效 | source |
| --- | --- | --- | --- |
| 1 | `project.llm_model_id` 指向**启用**的模型、其供应商**启用**且有 Base URL、Key 可解 | 项目选择 | `project` |
| 2 | `llm_model.is_default = 1` 的行满足同样校验 | 全局默认 | `global` |
| 3 | env `IIMS_LLM_BASE_URL` 非空 | `llm_gateway.config()`（env-only 原语，行为与历史逐字节一致） | `env` |
| 4 | 都没有 | 未配置，`reason` 给出**两条**配置路径的可操作文案 | `unset` |

- **第 1/2 级不可用（停用 / 悬空引用 / 缺地址 / 密钥不可读）不是判死**：记下原因继续
  往下兜；最终 `config=None` 时，若某一级"配了但不可用"，`reason` 优先展示那一级的
  具体原因（比笼统的"未配置"更可操作）。
- 页面配置的超时 / 脱敏档**沿用 env 语义**（`IIMS_LLM_TIMEOUT_SECONDS` /
  `IIMS_LLM_REDACT_PROFILE`，经 `llm_gateway.env_timeout_seconds()` /
  `env_redact_profile()` 单点读取）——截图没有这两项，页面不提供。
- `resolve_config` **每次现读库**（照"路径按现值计算"纪律，绝不模块级缓存配置）。
- `model_config(conn, model_row_id)` 是单模型条目的装配（设置页「测试连接」用，
  照 `smtp-test` 口径测**已保存**配置而非表单草稿）。

## 5. API 格式与模型字段的行为语义

- `LlmConfig` 新增 `api_format: str = "openai"` 与 `max_output_tokens: int | None = None`
  （env 路径产出的实例保持默认值——零行为变化）。
- **OpenAI 兼容**：`{base_url}/chat/completions`，`max_tokens=None` = 请求里不带该字段
  （既有语义不变）。
- **Anthropic Messages**：`{base_url}/v1/messages`（Base URL 已填到 `/v1` 结尾时只拼
  `/messages`，两种填法都通）；`x-api-key` + `anthropic-version: 2023-06-01` 头；
  `system` 是顶层字段；**`max_tokens` 协议必填**——合成链 = 调用方显式值 >
  模型条目「最大输出 Token」> `ANTHROPIC_DEFAULT_MAX_TOKENS`（4096，协议缺口补齐值，
  不是业务阈值）；响应文本取 `content[].text` 拼接。
- **「最大输出 Token」跨格式生效**：模型条目配了它，任何调用方传 `max_tokens=None`
  （慢 SQL 建议与诊断链路的形态）时就用它作输出上限；没配则保持"不带字段、长度交给
  provider 默认"的既有语义。
- 模型条目的**其余字段全部是展示型留痕**（输入类型 / 能力 / 推理等级 / 推理参数映射 /
  上下文窗口）：不进任何判定、不改变请求 payload（IIMS 只发文本 prompt）；闭集归一
  在 `llm_settings`（`INPUT_KINDS` / `MODEL_CAPABILITIES` / 推理等级逗号串 / 参数映射
  必须是 JSON 对象）。

## 6. 界面

- **全局设置页** `/settings/llm`（`web/routes_llm_settings.py` + `templates/llm_settings.html`，
  侧栏「模型设置」入口，`manage_settings` 显隐）：左侧供应商清单（状态点 = 启用/停用）+
  右侧所选供应商详情（名称 / Base URL / API 格式 / API Key / 启用 / 删除）+ 模型列表
  （表格 + 添加/编辑模型表单 + 设为默认 + 删除）+ 测试连接。顶部生效状态条与
  `resolve_config` 同源。
- **路由**：页面 / 写操作两段（无独立 JSON 段）；全部挂 `MANAGE_SETTINGS`
  （v1.0 预留位的首个使用者，非超管 404）；写路由全 `check_csrf`；校验失败
  200 原地重渲染 + 提交值回显（Key 除外）。
- **项目卡片**「AI 大模型」（`project_detail.html`）：生效区**所有角色可见**
  （来源徽标 + 供应商/模型）；选择表单仅 `EDIT_PROJECT`（`POST /projects/{id}/llm`，
  `model_row_id=""` = 跟随全局默认）；选择失效（模型被删/停用）显式提示。

## 7. 安全红线（违反即 bug）

1. **API Key 明文**只出现在：表单 POST、装配层内存、gateway 请求头——**绝不**进
   日志 / 审计 detail / 模板上下文 / flash / 异常消息 / 测试断言字面量（测试用
   `FAKE-` 前缀探针 + 全表扫描盯）。
2. **密文** `api_key_enc` 绝不进任何页面渲染；页面只显示
   「已设置 / 未设置 / 不可读原因」三态（`llm_settings.provider_api_key_state`）。
3. **AAD** 走 `record_aad(record_id, scope)` 唯一构造点：`record_id = provider 行 id`、
   `scope = GLOBAL_AAD_SCOPE`（`"__global__"`，slug 校验永不可能产生的保留值）。
   **一经上线永不可改**——改了 = 已存密文全部解不开（secretstore 头号教训）。
   跨供应商搬密文响亮失败（AAD 不同）。
4. 主密钥不可读时保存给出中文报错（"密钥不可读，无法加密 API Key"），**绝不静默写空**。
5. 表单留空 ≠ 清空：`None` 是 DAO 层"不修改"，`""` 才是"清空"；清除走显式勾选。

## 8. 与提示稿（2026-11-20）的差异

| 提示稿 | 实现 | 缘由 |
| --- | --- | --- |
| 单供应商，`app_setting` 6 键（`llm_base_url` 等） | 多供应商两表（0038），`app_setting` **零新键** | 用户拍板截图形态；表比键值更合适承载一对多模型清单 |
| `llm_enabled` 全局开关键 | 不设；关闭 = 供应商停用 / 清空页面配置回落 env / env 也不配 | 停用语义已由 provider.enabled 覆盖；少一个全局键 |
| `llm_timeout_seconds` / `llm_redact_profile` 进页面 | 仍 env-only（`env_timeout_seconds` / `env_redact_profile` 单点） | 截图无此两项；脱敏档是安全参数，不宜随手改 |
| `GLOBAL_AAD_SCOPE = "__global__"` + `record_id="llm_api_key"` | 保留 `__global__`；`record_id = provider 行 id`（照检查项密码先例） | 多供应商下 per-row AAD 隔离更强 |
| `MANAGE_SETTINGS` 守卫 `/settings` 分区页 | 守卫 `/settings/llm` 专页 | 单分区不值得占「系统设置」名 |
| 校验界 `TIMEOUT_MIN/MAX_SECONDS`（1–120） | 未实现（timeout 不进页面） | D9 随 timeout 一起推迟 |

## 9. 测试

- `tests/test_llm_settings.py`：`resolve_config` 四级矩阵（含**存量 env 零行为变化**
  回归）、DAO CRUD 与密文三态、删供应商/模型清项目引用、默认至多一个换位、
  AAD 隔离（跨供应商 / 跨 slug）、表单校验纯函数、`project_selection` 形状。
- `tests/test_server_llm_gateway.py` 追加：Anthropic payload/header/URL 归一/响应解析、
  `max_tokens` 三级合成链、OpenAI 路径的 `max_output_tokens` 生效、错误分类复用。
- `tests/test_server_web_llm_settings.py`：RBAC 404、CSRF 400、供应商/模型生命周期、
  明文与密文不回显、校验失败回显、测试连接两态（假传输）、审计落库、项目卡片两态与
  `EDIT_PROJECT` 门槛。
- `tests/test_server_audit_secrets.py`：9 个新动作登记 `DETAIL_KEYS` / `GLOBAL_ACTIONS`
  两处 + `_run_every_write` 全生命周期走查（API Key 用 `SECRET_1` 探针盯审计）。
- 既有 AI 测试（advisor / advice / diagnosis）全部离线照旧通过（env 兜底路径不变）。
