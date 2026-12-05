# 关键发现修复方案

**针对**：`review_full_report.md` 的"关键发现（Critical / High）"章节
**处置日期**：2026-12-05
**结论先行**：核查后，报告里标注为 Critical/High 的三项**没有一项真正需要改代码**；C1 还是一处事实误报。真正值得修的是被归到"中等问题"的 **M4（AI 建议缓存跨实例串味）**，本方案已完成修复并通过测试。

---

## 一、事实核查结论（更正报告）

动手前对报告"关键发现（Critical / High）"节逐条核实，结论如下：

| 条目 | 报告标注 | 核查结论 | 处置 |
|---|---|---|---|
| **C1** `except Exception` 过宽，可能吞掉 `KeyboardInterrupt`/`SystemExit` | Medium | **误报**。实测 `issubclass(KeyboardInterrupt, Exception) == False`、`issubclass(SystemExit, Exception) == False`——两者继承自 `BaseException`，`except Exception` 本来就捕获不到。代码里的 `noqa: BLE001` 是刻意的"页面异常折中文、不返回 500"设计，非缺陷。 | 撤销该发现，不改代码 |
| **C2** SSH 采集超时设置 | Low | 报告自身已写明"无改动需求"，设计合理（5s 连接 / 10s 命令 / 120s 总预算 / 20 并发）。 | 维持，不改代码 |
| **C3** 密钥文件权限检查 | Pass | 报告自身已写明"已正确实现"（0o600 + 原子写 + 目录 fsync）。 | 维持，不改代码 |

> 也就是说，原报告把 C1/C2/C3 放进"Critical / High"这个标题下，与它们自身的 Medium/Low/Pass 标注并不一致，标题用词偏重。真正需要动手的缺陷在"中等问题"一节。

---

## 二、真正要修的问题：M4（AI 建议缓存跨实例串味）

### 2.1 要解决什么 / 外部可见变化

- **改前**：同一项目里两个数据库实例，如果慢 SQL 模板文本与指标数值完全相同（例如两台机器都跑 `select * from t where a like '%x%'`、扫描行数也一样），后采集的那个实例会命中前一个实例留下的 AI 建议缓存，拿到**不属于自己实例的建议**。由于不同实例的表结构、索引、执行计划不同，建议可能不适用，属于结果正确性问题。
- **改后**：缓存键携带实例与库标识，每个实例的建议独立缓存、互不串味。用户看到的变化是——不同实例上的相同 SQL 会得到各自的建议，而不是复用同一条。

### 2.2 根因

AI 建议的缓存键是 `(scope, sql_digest, input_hash)`，其中 `input_hash` 由 `llm/generator.py::_input_hash()` 计算。原实现只把 SQL 文本和各项指标数值放进哈希，**不含 `instance_id` / `schema` / `kind`**。于是"相同 SQL + 相同指标"在不同实例上算出同一个 `input_hash`，`get_cached()` 直接命中。

同库的诊断功能（`ai_slow_sql_diagnosis` 表）已经把 `instance_id` 纳入 UNIQUE 键，说明"实例维度必须进缓存键"是该项目既有的正确口径——建议这条路径没跟上。

### 2.3 改法与范围

**只改一个函数**：`iims_server/llm/generator.py` 的 `_input_hash()`，把 `instance_id` / `schema` / `kind` 加进哈希 payload。

- 为什么改这里就够：这三个字段在调用前已经 merge 进 `entry`（`generate_for_run()` 里的 `merged`），哈希本身携带实例维度后，`get_cached()` 无需加参数、表 UNIQUE 约束也无需改——缓存键的隔离语义收敛在这一个函数里。
- 为什么不动表结构：哈希变了，`input_hash` 自然不同，`(scope, sql_digest, input_hash)` 这个唯一键依旧成立；不需要数据库迁移。
- 兼容性：旧缓存行的哈希是旧口径，改动后不会再命中，会重新生成一次建议（一次性、无害）；无数据迁移需求。

**本期明确不做**：
- 不改 `dao/ai_advice.py` 的查询签名与表结构
- 不改 AI 深度诊断路径（它本来就是对的）
- 不改提示词内容、不调整模型调用策略

### 2.4 验证标准（已执行）

**先复现，再修复，同一个用例转绿**：

1. 新增 `tests/test_ai_advice.py::test_input_hash_isolated_by_instance_and_schema`——断言相同 SQL+指标在 `inst-1`/`inst-2` 及不同 schema 下哈希不同。**修复前失败**（哈希相同），修复后通过。
2. 新增 `tests/test_ai_advice.py::test_two_instances_same_sql_do_not_share_cache`——两阶段时序：第 1 轮实例 1 建缓存，第 2 轮加入实例 2，断言实例 2 触发第 2 次模型调用而非命中实例 1 的缓存。**修复前失败**（只调用 1 次），修复后通过。

**实际运行结果**：

| 检查项 | 命令 | 结果 |
|---|---|---|
| 修复复现（修前） | `pytest tests/test_ai_advice.py -k "input_hash_isolated or two_instances"` | 2 failed（符合预期，问题证实） |
| 修复后局部快测 | `pytest tests/test_ai_advice.py` | **12 passed** |
| 相关回归 | `pytest tests/test_server_ai_advisor.py tests/test_server_ai_routes.py` | **18 passed, 1 skipped** |
| lint | `ruff check iims_server/llm/generator.py tests/test_ai_advice.py` | **All checks passed** |

（测试使用项目 `.venv/bin/python`；因沙箱限制，pytest 临时目录通过 `--basetemp` 重定向到项目内并在结束后清理，未触碰系统目录与真实用户数据。）

---

## 三、改动文件清单

| 文件 | 改动 |
|---|---|
| `iims_server/llm/generator.py` | `_input_hash()` 的哈希 payload 增加 `instance_id`/`schema`/`kind` 三个字段，并补中文说明注释 |
| `tests/test_ai_advice.py` | 新增 2 个复现/防回归测试（哈希隔离 + 跨实例缓存时序） |

未改动任何表结构、DAO 签名或其他业务路由。工作区原有的其他改动未被触碰。
