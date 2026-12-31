# llm — 大模型解读

> 代码参考文档 · 依据 `llm` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`iims_server/llm` 是慢 SQL AI 建议与深度诊断的提示词构造、脱敏、模型调用编排及输出校验模块。包内分两条独立链路：

1. **AI 建议**（`client.py` + `generator.py`）：从已落库的 `item_result.detail_json` 取慢 SQL 文本，脱敏后调模型生成建议，幂等落库。
2. **AI 深度诊断**（`diagnosis.py`）：消费 `slow_sql_diagnostics` 代查的 EXPLAIN / DDL / 索引 / 数据规模证据，输出含 `explain_findings`、`data_scale` 字段的结构化诊断结果。

两条链路的提示词版本独立，变更互不影响。所有 HTTP 出口统一走 `llm_gateway`，本包不自带 HTTP 客户端。

## 关键文件（机械抽取）

`iims_server/llm` 共 5 个文件、773 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

| 文件 | 行数 | 模块说明 |
| --- | --- | --- |
| `iims_server/llm/__init__.py` | 17 | AI 慢 SQL 优化建议生成器（2026-11-19；2026-11-22 provider 配置统一走 `llm_gateway`）。  |
| `iims_server/llm/client.py` | 166 | 慢 SQL AI 建议的提示词构造 / 脱敏 / 输出校验 + 一次调用编排（只读文本进出，绝不连业务库）。  |
| `iims_server/llm/config.py` | 76 | AI 建议生成配置（2026-11-22 统一改造）。  |
| `iims_server/llm/diagnosis.py` | 291 | 慢 SQL 告警「AI 深度诊断」：提示词构造 / 输出校验 / 输入哈希（2026-11-22）。  |
| `iims_server/llm/generator.py` | 223 | C 形态编排：巡检轮次 → 取慢 SQL → 脱敏 → 调模型 → 校验 → 幂等落库。  |


## 对外接口

| 公开函数/类 | 所在文件 | 说明 |
|---|---|---|
| `LlmError` | `client.py` | 模型调用/校验失败异常；调用方捕获后降级，不外抛到巡检线程 |
| `redact` | `client.py` | 出网前脱敏：替换手机号/身份证/内网 IP/口令类赋值/引号内常量字面量；无副作用，可重复调用 |
| `build_prompt` | `client.py` | 把汇总行文本拼成分析提示词（紧凑版） |
| `validate_advice` | `client.py` | 校验模型输出：必须是 JSON 数组、元素结构合规、digest 属于本次输入 |
| `generate_advice` | `client.py` | 调用模型生成建议并校验；失败抛 `LlmError`，调用方负责降级 |
| `ai_advice_enabled` | `config.py` | C 形态总闸，按调用时读；仅 `"1/true/yes/on"` 开启，其余一律关 |
| `ai_advice_top_n` | `config.py` | 单次生成最多喂几条慢 SQL（展示条数，与 `SLOW_SQL_ATTRIBUTION_TOP_N` 对齐） |
| `ai_advice_status` | `config.py` | 给诊断/运维页看的配置状态，不含 key |
| `GenerationOutcome` | `generator.py` | 一次生成的结构化结果，便于单测断言 |
| `generate_for_run` | `generator.py` | 为一轮巡检的所有慢 SQL 生成 AI 建议；任何失败返回结构化结果、不外抛 |
| `build_diagnosis_prompt` | `diagnosis.py` | 组诊断提示词（提示词文档附录 A 的实现形态） |
| `validate_diagnosis` | `diagnosis.py` | 校验模型输出：JSON 数组、digest 归属、五分类闭集、字段截断 |

## 关键约束

1. **HTTP 出口唯一**：全仓 LLM HTTP 出口只走 `llm_gateway`，本包不自带 HTTP 客户端；`iims_server.core` 绝不 import 本包。
2. **只传文本，不连业务库**：入参是已格式化的慢 SQL 汇总文本，函数签名里没有 connection / cursor；`generator.py` 输入只来自 `item_result.detail_json`，不读凭据。
3. **脱敏前置于出网**：`redact()` 在发送前替换手机号/身份证/内网 IP/口令类赋值/引号内常量字面量，所有出网文本必须经脱敏处理。
4. **失败静默降级**：`generate_for_run` 任何失败都返回结构化结果、不外抛异常；巡检 `verdict` 在函数运行前已确定，绝不受影响。
5. **AI 建议默认关闭**：`IIMS_AI_ADVICE_ENABLED` 总闸默认关闭，仅 `"1/true/yes/on"` 开启。
6. **缓存键语义**：`diagnosis.py` 的 `diagnosis_input_hash` 与 `generator.py` 的 `_input_hash` 均以 digest + 参与字段为输入摘要，任一变化即重算。

## 依赖关系

- **上游依赖**：`dao`（数据访问层，用于幂等落库）、`slow_sql_diagnostics`（代查 EXPLAIN / DDL / 索引 / 数据规模证据，供 `diagnosis.py` 消费）。
- **被依赖**：`(root)` 包与 `web` 包调用本模块的公开函数/类。
- **供应商配置装配**：provider 配置统一走 `llm_settings.resolve_config`（页面优先、env 兜底；`IIMS_LLM_*` 五变量是 env 兜底路径）。

## 改动指引

- **新增脱敏规则**：修改 `client.py` 中的 `redact` 函数；该函数无副作用、可重复调用，改动后需确认 `diagnosis.py` 中 `_evidence_lines` 的调用路径同样覆盖新规则。
- **调整提示词**：建议链路与诊断链路的提示词版本独立——建议链路改 `client.py` 的 `build_prompt`，诊断链路改 `diagnosis.py` 的 `build_diagnosis_prompt`；两边变更互不影响。
- **修改输出校验逻辑**：建议链路改 `validate_advice`，诊断链路改 `validate_diagnosis`；两者均要求模型输出为 JSON 数组且 digest 属于本次输入。
- **调整配置闸门**：`config.py` 中 `ai_advice_enabled` 控制总闸，`ai_advice_top_n` 控制单次生成条数；`ai_advice_status` 仅展示配置状态，不含 key。
- **缓存策略变更**：`_input_hash`（`generator.py`）与 `diagnosis_input_hash`（`diagnosis.py`）是缓存键的语义核心，任一字段变化即触发重算。
