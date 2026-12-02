# llm — 大模型解读

> 代码参考文档 · 依据 `llm` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`iims_server/llm` 模块负责 AI 慢 SQL 优化建议与深度诊断的生成，是 IIMS 中唯一的 LLM HTTP 出口层。模块通过 `llm_gateway` 统一处理所有对外模型调用，严禁本包内置 HTTP 客户端或直连业务数据库。核心职责包括：将已格式化的慢 SQL 文本转化为模型输入、在出网前执行多规则脱敏（手机号/身份证/IP/口令等）、调用模型并严格校验 JSON 输出结构，最终将结果幂等落库。模块分为“建议生成”（`client.py`）与“深度诊断”（`diagnosis.py`）两条独立路径，前者侧重基础优化建议，后者消费 `slow_sql_diagnostics` 提供的 EXPLAIN/DDL/索引证据，输出包含 `explain_findings` 与 `data_scale` 的复杂结构。所有生成逻辑由 `generator.py` 中的 `generate_for_run` 统一编排，确保巡检线程不受异常阻塞。

## 关键文件（机械抽取）

`iims_server/llm` 共 5 个文件、764 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

| 文件 | 行数 | 模块说明 |
| --- | --- | --- |
| `iims_server/llm/__init__.py` | 17 | AI 慢 SQL 优化建议生成器（2026-11-19；2026-11-22 provider 配置统一走 `llm_gateway`）。  |
| `iims_server/llm/client.py` | 166 | 慢 SQL AI 建议的提示词构造 / 脱敏 / 输出校验 + 一次调用编排（只读文本进出，绝不连业务库）。  |
| `iims_server/llm/config.py` | 76 | AI 建议生成配置（2026-11-22 统一改造）。  |
| `iims_server/llm/diagnosis.py` | 291 | 慢 SQL 告警「AI 深度诊断」：提示词构造 / 输出校验 / 输入哈希（2026-11-22）。  |
| `iims_server/llm/generator.py` | 214 | C 形态编排：巡检轮次 → 取慢 SQL → 脱敏 → 调模型 → 校验 → 幂等落库。  |


## 对外接口

以下接口供 `web` 及 `(root)` 其他包调用，均无下划线前缀：

1. `iims_server.llm.client.LlmError`：模型调用或校验失败时抛出的异常类，调用方捕获后执行降级逻辑。
2. `iims_server.llm.client.redact(text)`：出网前脱敏函数，替换手机号、身份证、内网 IP 及引号内常量字面量，无副作用。
3. `iims_server.llm.client.build_prompt(summary_text)`：将汇总行文本拼接为分析提示词（基于附录 A 紧凑版）。
4. `iims_server.llm.client.validate_advice(json_output)`：校验模型输出是否为合规 JSON 数组，且 digest 属于本次输入。
5. `iims_server.llm.client.generate_advice(summary_text)`：调用模型生成建议并校验，失败抛 `LlmError`。
6. `iims_server.llm.config.ai_advice_enabled()`：C 形态总闸，仅当值为 "1/true/yes/on" 时开启，其余一律关闭。
7. `iims_server.llm.config.ai_advice_top_n()`：单次生成最大喂入的慢 SQL 条数，与 `SLOW_SQL_ATTRIBUTION_TOP_N` 对齐。
8. `iims_server.llm.config.ai_advice_status()`：返回诊断/运维页展示的配置状态，不含敏感 key。
9. `iims_server.llm.diagnosis.prompt_version()`：返回当前诊断提示词版本（留痕用，测试可 monkeypatch）。
10. `iims_server.llm.diagnosis.prompt_digest(sql_text)`：生成出网语句的关联键 digest，内部已执行脱敏。
11. `iims_server.llm.diagnosis.diagnosis_input_hash(...)`：计算输入摘要（语句字段+证据摘要+版本），作为缓存键语义核心。
12. `iims_server.llm.diagnosis.build_diagnosis_prompt(evidence_data)`：组装包含 EXPLAIN/DDL 证据的深度诊断提示词。
13. `iims_server.llm.diagnosis.validate_diagnosis(json_output)`：校验输出为 JSON 数组，包含五分类闭集及截断字段。
14. `iims_server.llm.generator.GenerationOutcome`：一次生成的结构化结果类，便于单测断言。
15. `iims_server.llm.generator.generate_for_run(run_id)`：C 形态编排入口，遍历巡检轮次慢 SQL，执行脱敏、调用、校验及幂等落库。

## 关键约束

1. **网络出口唯一性**：所有 LLM 请求必须且只能通过 `llm_gateway` 发出，本包不得包含任何 HTTP 客户端实现。
2. **数据隔离红线**：所有生成函数（`generate_advice`, `generate_for_run` 等）仅处理已落库的文本数据（如 `item_result.detail_json`），严禁在生成过程中连接业务数据库或读取凭据。
3. **异常不穿透**：`generator.py` 中的 `generate_for_run` 采用 fire-and-forget 模式，任何模型调用或校验失败必须返回结构化结果（`GenerationOutcome`）并记录日志，绝不允许向巡检线程抛出异常影响 `verdict`。
4. **脱敏前置性**：所有出网数据（包括 `prompt_digest` 生成的关联键）必须在调用模型前经过 `redact()` 处理，覆盖手机号、身份证、Token 及内网 IP。
5. **配置开关机制**：`ai_advice_enabled()` 为运行时动态读取的总闸，默认关闭（D10 拍板），仅识别 "1/true/yes/on" 开启指令，空值视为关闭。
6. **输入哈希幂等性**：`diagnosis_input_hash` 与 `_input_hash` 基于语句字段、证据摘要及提示词版本计算，任一要素变化即触发重算，确保缓存键语义准确。

## 依赖关系

模块 `iims_server.llm` 直接依赖 `dao` 与 `slow_sql_diagnostics`，用于获取慢 SQL 数据及诊断证据（EXPLAIN/DDL）。模块被 `(root)` 包及 `web` 包依赖，其中 `web` 通过配置装配点 `llm_settings.resolve_config` 获取 Provider 配置（页面优先，`IIMS_LLM_*` 五变量为 Env 兜底）。模块内部通过 `llm_gateway` 与外部 LLM 服务交互，严禁 `iims_server.core` 直接 Import 本包以维持分层隔离。

## 改动指引

1. **新增 Provider 支持**：若需支持新模型，仅在 `llm_gateway` 中扩展适配逻辑，严禁在 `llm` 包内新增 HTTP 客户端或连接池代码。
2. **调整脱敏规则**：修改 `client.py` 中的 `redact()` 函数，确保正则表达式覆盖新的敏感字段（如新的 Token 格式），并同步更新 `diagnosis.py` 中所有调用 `redact()` 的地方。
3. **提示词版本迭代**：修改 `diagnosis.py` 中的 `build_diagnosis_prompt` 或 `client.py` 中的 `build_prompt` 时，必须同步更新 `prompt_version()` 返回值，以触发缓存失效及日志留痕。
4. **配置项变更**：新增环境变量需同步更新 `config.py` 中的 `resolve_config` 逻辑及 `IIMS_LLM_*` 相关常量，并确保 `ai_advice_status()` 能正确反映新配置状态。
5. **输出 Schema 扩展**：若需增加诊断字段（如 `explain_findings` 的子结构），需同步修改 `validate_diagnosis()` 的校验逻辑，确保 JSON 解析与字段截断规则一致。

