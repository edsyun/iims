# 缓存机制评估——评估提示词（2026-11-23）

> **状态：已评估**（2026-11-23 同日执行完毕）。评估稿：
> [`docs/plans/2026-11-23-cache-mechanism-assessment-planning.md`](../plans/2026-11-23-cache-mechanism-assessment-planning.md)
> （结论 = 预置档成立：不引入专业缓存组件；反例检查未发现正确性缺陷）。
> **用途**：投给编码代理的**评估类提示词**——只读盘点 + 结论 + 决策点，产出评估稿，
> **不是实现提示词**；决策点拍板后若需改动，另出实现提示词再开工。
> **预置结论**：现有缓存机制合适，**不引入** Redis / Memcached 等专业缓存组件（预置档）。
> 执行代理的职责是**验证这个结论并找反例**，不是翻案；要翻案先改本提示词对应条目。
> **本文件不含任何凭据**；评估产物（代码/日志/文档）中也不得出现。

---

# 任务：评估 IIMS 现有缓存机制是否合适、是否需要引入专业缓存组件

## 背景与问题

IIMS 服务端（FastAPI + SQLite + 单 worker 进程内调度）当前没有 Redis / Memcached 等外部缓存
组件，缓存散落在多处、形态各异（进程内 TTL / SQLite 物化表 / 预聚合落表 / 请求级去重）。
需要回答两个问题：

1. 现有缓存机制是否合适（正确性、容量、持久性、运维面）？
2. 是否值得引入专业缓存组件（Redis / Memcached / 进程外缓存层）？

## 已核实的事实（评估期直接依据，无需重探；行号以当前 develop 为准）

### 架构约束（决定性背景）

- **服务端硬性单 worker**：多 worker 会让定时任务重复触发（AGENTS.md §2.9）；调度器单副本靠
  数据目录 `scheduler.lock` 挡；`_RUN_PROGRESS`（executor 内存注册表）依赖单 worker。
  → **进程内缓存天然全局一致，不存在跨进程失效问题**。
- **部署形态**：docker compose 单容器 + nginx 反代（无 `proxy_cache` 配置）；SQLite WAL +
  `busy_timeout=5000` + `synchronous=NORMAL`（`iims_server/db.py:45-48`），每请求一连接、
  单 worker 无需连接池。
- **全仓唯一 `import redis` 是 `iims/core/db_checkers.py:247`**——那是把 Redis 当**被巡检对象**
  的驱动延迟导入，与缓存基础设施无关。全仓无 memcached / aioredis。

### A. 进程内易失缓存（重启即空，刻意接受）

1. **`log_query.QueryCache`**（`iims_server/log_query.py:719-796`，实例 `query_cache:796`）——
   全仓**唯一通用查询缓存**：线程安全（粗锁，workers=1 但同步路由跑多线程）、TTL + maxsize
   双限（`CACHE_MAXSIZE` = env `IIMS_QUERY_CACHE_MAXSIZE` 默认 **256**，`log_query.py:103`；
   驱逐 = 先清过期再丢最早到期，docstring 明说刻意不做 LRU）、`stats()` 命中率计数、
   `reset_cache()` 供测试 / 切换项目清空。覆盖：Doris 侧 10 条 ngx 聚合（`LOG_CACHE_TTL` 30s，
   env `IIMS_LOG_CACHE_TTL`）+ 3 条慢查询（`SLOW_CACHE_TTL` 300s）+ audit 开关
   （`AUDIT_FLAG_TTL` 60s）。类 docstring 原文：「单 worker 场景不需要 Redis，也不该引」。
   **失败不缓存**。
2. **`ngx_lite_source._cache`**（`iims_server/ngx_lite_source.py:329`）——入口看板 lite 数据源
   的 finalize 行集缓存：键 = (day, bounds)，TTL **复用** `log_query.LOG_CACHE_TTL`
   （刻意不新增第二个 env），失败不缓存（`LiteSourceError`），扫描跑常驻 daemon 线程隔离
   NFS hang。**无 maxsize**——已知小尾巴，键空间 = 天数（lite 保留 14 天）× 时间段组合，
   天然有限。
3. **`auth.py:66 lru_cache(1)`**——PBKDF2 参数懒加载（计算型 memoization，非数据缓存）。
4. **`flink_collect.py:489`**——单轮采集内 ZK quorum 探测去重（请求内 memoization，随轮消亡）。

### B. SQLite 持久缓存（带幂等键的物化结果表，重启不丢）

5. **`ai_interpretation`**（迁移 0034，`dao/ai_interpretation.py`）——AI 解读 24h 同键缓存
   （`ai_advisor.CACHE_FRESH_HOURS = 24`，`ai_advisor.py:53`），ok/unavailable 同样缓存；
   历史语料经 `list_same_key` 复用。`run:<id>` ref_key 刻意无外键，retention 两处登记。
6. **`ai_slow_sql_advice`**（0035，`dao/ai_advice.py`；原 0034 与 `ai_interpretation` 撞号，
   rebase 重编号顺延为 0035）——慢 SQL AI 建议，幂等键 scope+digest+input_hash，retention 90 天。
7. **`ai_slow_sql_diagnosis`**——告警慢 SQL AI 诊断，幂等键 scope+instance+digest+input_hash
   （**input_hash 含证据面摘要**），只缓存 ok 行，retention 90 天。
   → 共同形态：**幂等键物化结果表 + retention 清理 + 投影/审计既有体系**——本质是
   「重生成成本高的产物落库」，不是易失缓存。

### C. 预聚合 / 写时物化（比查询缓存更彻底的形态）

8. **`log_api_daily`**（0032）——接口调用分析**夜间跑批**（scheduler cron 03:10），
   页面**首屏零 Doris**。
9. **`metric_timeseries`**——趋势数据在巡检时写入（写时物化，`timeseries.collect_and_store_timeseries`）。
10. **按日报告 HTML 落盘** = 报告本身的物化；重建视图从 DB 还原。

### D. 请求级与配置读取（刻意不缓存）

11. `deps.py:176/228/253`——roles/capabilities 挂 `request.state`，**单请求内**去重，不跨请求。
12. 配置类读取**刻意直连不缓存**：`llm_settings.resolve_config` 每次四级装配现算、
    `alert_rules` 每次检测现读、`app_setting.slow_sql_window` executor 现读（core 绝不读
    app_setting）。正确性优先于速度，调用频率低，缓存反而引入失效问题。
13. **判定类数据一律现算，绝不缓存**（本项目的反缓存口径）：K8s 档位现算不入库、主机摘不再有
    `over_threshold` 落库列（「结论一律现算，落盘与重建不分叉」）、慢 SQL 分档唯一来源
    `slow_sql_thresholds`。**缓存只允许出现在 I/O 成本与生成成本上，绝不吞判定。**

### E. HTTP 层

14. `_StaticNoCacheMiddleware`（`web/app.py:69`）——静态资源 `Cache-Control: no-cache,
    must-revalidate`（仍走条件请求）；HTML 页面**刻意不发 Cache-Control**（登录态页面用
    浏览器启发式缓存）。

### F. 同域但不是缓存（TTL 生命周期，评估时别混入）

- `UPLOAD_TTL_SECONDS`（上传残留清扫，1h）、`AGENT_REQUEST_TTL_SECONDS`（agent 待采槽 6h）、
  retention 分级保留（90/180/365 天）——数据生命周期，不是缓存。

## 评估框架（逐类过，每类答四问）

| 维度 | 问题 |
| --- | --- |
| 失效正确性 | 过期/失效策略是否与数据变化语义匹配？失败是否会冒充成功？ |
| 容量上限 | 内存/磁盘是否有界？无界处的键空间是否天然有限？ |
| 持久性 | 重启丢失是否可接受？不可接受的是否已落库？ |
| 跨进程一致性 | 单 worker 下是否够用？引入多副本时哪类先破？ |

## 预置结论（执行代理验证并找反例）

**不引入 Redis / Memcached。** 五条理由：

1. **架构用不上**：Redis 的核心价值（跨进程共享、分布式失效、高并发热点挡流）在
   硬性单 worker + 单副本调度下全部无效；进程内缓存天然一致。
2. **规模用不上**：缓存对象是小体量聚合结果与文本；`QueryCache` 有 maxsize 驱逐兜底，
   lite 缓存键空间天然有限。
3. **该持久化的已落库**：需要重启不丢的（AI 解读/建议/诊断）已是 SQLite 幂等键物化表 +
   retention——形态比 Redis 更对（它们是物化结果，不是易失缓存）。
4. **读放大已用预聚合消解**：接口分析夜间跑批、趋势写时物化、首屏零 Doris/零扫描——
   比查询缓存更彻底。
5. **运维成本不对等**：引入 Redis = 第二个有状态组件（部署/备份/监控/安全面/self_check 盲区），
   违背项目刻意保持的「单容器 + SQLite + 进程内调度」最小运维面；收益≈0。

## 决策点（拍板后写入评估稿）

| # | 决策点 | 预置档 |
| --- | --- | --- |
| D1 | 是否引入专业缓存组件（Redis/Memcached/进程外缓存层） | **否**；重新评估仅由下方触发条件 T1-T3 启动 |
| D2 | `ngx_lite_source._cache`（无 maxsize）是否统一改用 `QueryCache` | **不动**（YAGNI，键空间有限）；若将来改，必须保留 daemon 线程隔离与「失败不缓存」语义 |
| D3 | 是否把 `QueryCache.stats()` 命中率暴露到 self_check / 页面 | **暂不做**；出现容量疑虑时再做（届时它是观察手段，不是缓存的替代品） |

## 重评触发条件（评估稿必须挂号「何时重新讨论」）

- **T1 多副本 / 多 worker 部署成为需求**——本质是水平扩展议题（先解决调度重复触发与
  `_RUN_PROGRESS` 内存态），进程内缓存失效只是其症状之一；届时 Redis 是选项之一而非答案本身。
- **T2 QueryCache 内存压力**——maxsize 256 有驱逐兜底；若 Doris 结果体量暴涨先暴露 stats 观察。
- **T3 NFS / 共享目录扫描耗时恶化**——现有 daemon 线程隔离 + TTL + lite 14 天保留；
  若仍恶化，先查日志量增长，再谈缓存加层。

## 红线（评估与将来任何实现都适用）

1. **评估期只读**：不改代码、不新增 env / 常量 / 迁移；结论落稿。
2. **缓存失效纪律两条承重口径不得破坏**：①**失败不缓存**（Doris 查询与 lite 扫描同款）；
   ②**TTL 唯一来源** `log_query.LOG_CACHE_TTL`，不新增第二个 env。
3. **判定类数据绝不进缓存**（事实清单 D13）：缓存只许出现在 I/O 成本（Doris 查询、目录扫描）
   与生成成本（AI 输出）上；verdict / 阈值定级 / 告警结论一律现算——这是本项目与
   「缓存一切」流派的根本分歧，评估稿要把它写成显式原则。
4. SQLite 物化表形态先例：**幂等键 + input_hash + retention 两处登记**；新缓存表照抄，
   不发明第三种持久缓存形态。
5. `QueryCache` docstring 的既有结论（「单 worker 场景不需要 Redis，也不该引」）是仓库内
   已存在的架构判断，翻案必须在评估稿里给出量化的反例证据，不接受「业界都用」式论证。

## 交付物

评估稿落 `docs/plans/2026-11-23-cache-mechanism-assessment-planning.md`（评估+规划类，
含决策点），结构：

1. 缓存清单表（形态 / 位置 / TTL / 容量上限 / 失效策略 / 持久性）
2. 逐类评估（按上方四维框架，给出「合适 / 有小尾巴但不值得动」的逐条判定）
3. 结论与 D1-D3 决策点表
4. 重评触发条件 T1-T3
5. 「缓存哲学」显式原则：判定现算、I/O 才缓存、生成物落库物化、读放大用预聚合

若评估推翻预置结论（发现真实反例：某缓存有正确性缺陷 / 某路径缓存缺失导致可量化的
性能问题），**先在本提示词追加反例证据与修订建议，再谈实现**。
