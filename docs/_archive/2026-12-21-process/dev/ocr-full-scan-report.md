# ocr 全仓扫描结果汇总（2026-12-05）

- **工具**：alibaba/open-code-review v1.14.9，provider=omlx（`Qwen3.6-35B-A3B-4bit`，`127.0.0.1:8000/v1`）
- **范围**：全仓 772 个文件发现，322 个代码文件完成评审
- **耗时**：3h27m47s ｜ **Token**：31.5M（input 30.5M / output 1.08M，prefix cache 命中 25.3M）
- **工具调用**：1508 次（code_comment 862 / file_read 504 / code_search 122 / file_find 20），失败 61 次

## 总体数据

| 指标 | 数值 |
|---|---|
| 原始评论 | 2136 条 |
| 去重后（文件+内容前 100 字） | **1968 条** |
| 涉及文件 | 258 个 |
| critical / high / medium / low | 23 / 441 / 530 / 905 |
| 类别分布 | bug 731 · maintainability 480 · security 449 · performance 145 · other 121 |

评论最多的文件：`db_tools/artifacts.py`(39)、`llm_gateway.py`(31)、`k8s_models.py`(27)、`db_tools/sqlgen.py`(26)、`scheduler.py`(24)。

## 抽样核实结论（重点）

对 23 条 critical 逐条回查源码，**绝大多数为误报**，典型模式是"小模型编造不存在的代码细节"：

| ocr 指控 | 核实结果 |
|---|---|
| `api_call_stats.py:197` `cals.rows` 拼写错误会 NameError | ❌ 不存在该拼写 |
| `dao/memberships.py` `VALUES (?,?,?,)` 缺占位符 | ❌ 实际是正确的 `VALUES (?,?,?,?)` |
| `llm/generator.py` `list_for_run` 签名不匹配 | ❌ 调用与定义签名一致 |
| `k8s_collect.py` 锁获取竞态/未释放 | ❌ 标准 try/finally 模式 |
| `dao/metric_timeseries.py` SQL 注入 | ❌ 已用参数化占位符 `IN (?,...)` |
| `deploy/kb/scripts/reindex.sh` `rm -rf` 危险 | ❌ 有路径护栏（拒绝 `/`、`$HOME` 等） |
| 模板 `{{ row.x }}` 未转义 XSS | ❌ Jinja2 默认自动转义（整类误报） |
| `flink_collect.py` shell 命令注入 | ⚠️ 部分成立：`path`（来自 DB 配置）插值进 SSH 命令，但该值由管理员配置、非用户输入，实际风险低 |
| `docs/_archive/` 下 HTML 的安全声明 | ❌ 归档文档噪音，不建议处理 |

**真正的信号**：本地 35B 模型缺乏仓库上下文，会把"看起来像问题"的常规写法（参数化 SQL、Jinja2 模板、try/finally 锁）误判为漏洞，且编造具体行号/变量名。**不可直接当缺陷清单使用**。

## 遗留问题（数据质量）

- 61 次工具调用失败，其中 59 次是 `'comments' array is required`——模型偶发不按 ocr 的 JSON 工具格式输出，触发重试（这也是扫描耗时超预期的主因）
- 51 条 warnings；收尾阶段 project summary 因 prompt 超 131K context 失败（不影响评论数据）
- 个别文件（如 `deploy/kb/docker-compose.yml`）重试达上限被跳过，未产出评论

## 建议

1. **当"体检报告"看，不当工单看**：critical/high 大半误报，但 medium/low 里 maintainability（480 条）值得人工翻一遍——真实代码异味（过长函数、重复逻辑）在这类条目里命中率更高
2. 若要常态化：**按目录分批扫**（如每次只扫 `iims_server/`），单批 prompt 短、模型上下文足，误报率会显著下降
3. 可考虑接入 pre-commit（只扫 diff），比全量扫描更实用
