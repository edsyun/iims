# 缓存机制评估——评估稿（2026-11-23）

> **状态：已评估**（2026-11-23）。结论 = 提示词预置档成立：**不引入** Redis / Memcached 等
> 专业缓存组件；D1-D3 沿预置档，拍板后生效。依据提示词：
> [`docs/prompts/2026-11-23-cache-mechanism-assessment-prompt.md`](../prompts/2026-11-23-cache-mechanism-assessment-prompt.md)。
> 本文是只读评估，**无代码改动、无迁移、无新增 env**；事实均以当前 develop 实测为准（行号为当时快照）。

## 1. 背景与问题

IIMS 服务端（FastAPI + SQLite + 单 worker 进程内调度）当前没有外部缓存组件，缓存散落多处、
形态各异。需回答两个问题：

1. 现有缓存机制是否合适（失效正确性 / 容量 / 持久性 / 跨进程一致性）？
2. 是否值得引入专业缓存组件（Redis / Memcached / 进程外缓存层）？

评估范围：`iims_server/` 与 `iims/core/` 全量盘点（`grep -i "cache|_ttl|lru_cache"` 全命中逐一核对）。
桌面端 `iims/ui` v1.0 冻结；`iims/core` 无任何缓存层（盘点零命中），不在评估范围。

## 2. 缓存清单

| # | 形态 | 位置 | 缓存对象 | TTL / 失效 | 容量上限 | 持久性 | 失败纪律 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 进程内 TTL | `log_query.QueryCache`（`log_query.py:719`） | Doris 侧 ngx 聚合 10 条（30s）/ 慢查询 3 条（300s）/ audit 开关（60s） | `LOG_CACHE_TTL`(env `IIMS_LOG_CACHE_TTL`) / `SLOW_CACHE_TTL` / `AUDIT_FLAG_TTL` | maxsize **256**（env `IIMS_QUERY_CACHE_MAXSIZE`），驱逐=先清过期再丢最早到期（刻意不做 LRU） | 易失（刻意） | **失败不缓存** |
| 2 | 进程内 TTL | `ngx_lite_source._cache`（`ngx_lite_source.py:329`） | lite 数据源 finalize 行集 | **复用** `LOG_CACHE_TTL`（不新增第二个 env）；键=(day, bounds) | 无 maxsize；键空间=天数（lite 保留 14 天）×时间段组合，天然有限 | 易失 | 失败不缓存 + 常驻 daemon 线程隔离 NFS hang |
| 3 | 计算型 memoization | `auth.py:66 lru_cache(1)` | PBKDF2 参数懒加载 | 进程生命周期 | 1 项 | 易失 | — |
| 4 | 轮内去重 | `flink_collect.py:489` | 单轮 ZK quorum 探测 | 单轮 | — | 随轮消亡 | — |
| 5 | SQLite 物化表 | `ai_interpretation`（迁移 0034） | AI 解读（告警/待办） | 24h 同键 fresh（`ai_advisor.CACHE_FRESH_HOURS=24`），ok/unavailable 同样缓存 | 追加型，retention **90 天** | 持久 | 生成失败当场返回，不留脏缓存 |
| 6 | SQLite 物化表 | `ai_slow_sql_advice`（迁移 0035） | 慢 SQL AI 建议 | 幂等键 scope+digest+input_hash | retention 90 天 | 持久 | 复用只取 ok 行 |
| 7 | SQLite 物化表 | `ai_slow_sql_diagnosis`（迁移 0037） | 告警慢 SQL AI 诊断 | 幂等键 scope+instance+digest+input_hash（**含证据面摘要**） | retention 90 天 | 持久 | **只缓存 ok 行** |
| 8 | 预聚合 | `log_api_daily`（迁移 0032） | 接口调用日聚合 | 夜间跑批 03:10，`replace_day` 先删后写幂等 | retention 90 天 | 持久 | 跑批失败写 `api_daily_last_error`，不重试 |
| 9 | 写时物化 | `metric_timeseries` | 趋势指标 | 巡检后写入（`timeseries.collect_and_store_timeseries`） | retention 90 天 | 持久 | 写入失败不拖垮巡检（单向降级） |
| 10 | 报告物化 | 按日报告 HTML + `item_result` | 报告本体 | 一次性生成；重建视图从 DB 还原 | 磁盘文件 + DB（`inspection_run` 180 天级联） | 持久 | — |
| 11 | 请求级 | `deps.py:176/228/253` | roles / capabilities | 单请求内 `request.state` | — | — | — |
| 12 | HTTP 层 | `_StaticNoCacheMiddleware`（`app.py:69`） | 静态资源 | `no-cache, must-revalidate`（仍走条件请求）；HTML 页面刻意启发式缓存 | — | — | — |
| 13 | 刻意不缓存 | `llm_settings.resolve_config` / `alert_rules` / `app_setting.slow_sql_window` | 配置读取 | 每次现算 | — | — | 正确性优先于速度 |

**同域但不是缓存**（数据生命周期 TTL，不进清单）：`UPLOAD_TTL_SECONDS`（上传残留清扫 1h）、
`AGENT_REQUEST_TTL_SECONDS`（agent 待采槽 6h）、retention 分级保留（90/180/365 天）。

**排除项**：全仓唯一 `import redis` 是 `core/db_checkers.py:247`——把 Redis 当**被巡检对象**的
驱动延迟导入，与缓存基础设施无关；全仓无 memcached / aioredis / nginx `proxy_cache`。

## 3. 逐类评估（四维框架）

### 3.1 进程内易失缓存（#1-#4）——合适

- **失效正确性**：TTL 与数据变化语义匹配。Doris 聚合结果分钟级变化，30s/300s 合理；lite 日志
  追加型，「纯 TTL 失效、过期重扫天然正确」是设计稿（2026-11-15）已定取舍；audit 开关变化最多
  延迟 60s 可见，可接受。缓存键含 pool 名 + 归一化参数（`_cache_key`），lite 键含时间段——
  **跨项目、跨筛选不串缓存**。
- **容量**：QueryCache maxsize 256 双 env 可调 + 驱逐兜底（docstring 载明不做 LRU 的理由：命中率
  对「最早到期」几乎无感，不值得多一份易错状态）；lite 无 maxsize 是唯一小尾巴，但键空间有限、
  最坏内存可推（见 D2）。
- **持久性**：重启即空可接受——冷启动重建成本 = 一次 Doris 查询 / 一次目录扫描，TTL 量级
  30s-300s，无回源风暴（查询方是用户点开页面，不是定时任务高频回源）。
- **跨进程一致性**：单 worker 硬性不变式下天然一致（`workers=1` 但同步路由跑多线程，缓存已用
  粗锁）。T1 触发前不存在跨进程需求。
- **反例检查（预置结论验证）**：未发现正确性缺陷。高风险点逐一排查——缓存对象不含凭据
  （Doris 聚合行 / 目录扫描行集）；`reset_cache()` 供测试与项目切换清空；两处「失败不缓存」
  纪律一致（Doris `fetch` 与 lite `_submit_scan` 异常路径都不写缓存）。

### 3.2 SQLite 持久物化表（#5-#7）——形态正确

AI 三表是「**重生成成本高的产物落库**」，不是易失缓存：幂等键 + input_hash（诊断的 input_hash
**含证据面摘要**——证据变了结论必须重算）+ retention 90 天统一清理 + 可按键查询历史语料
（`list_same_key` 供解读提示词复用）。若换成 Redis：丢掉键查询历史、retention 统一清理、
与审计/投影体系的一体性三项既有能力，换来的只有「重启不丢」——而 SQLite 本来就不丢。
**结论：保持现状，且这是新缓存表的标准形态先例**（红线 4）。

### 3.3 预聚合 / 写时物化（#8-#10）——比查询缓存更彻底

「首屏零 Doris / 零扫描」是 AGENTS.md 多处登记的既有口径（接口分析、ngx 看板首屏）。
与查询缓存的本质区别：批量预计算 + 幂等 `replace_day`，**冷启动无回源**；查询缓存挡的是
「同参数重复查询」，预聚合连第一次查询都省掉。趋势 `metric_timeseries` 同理（写时物化，
写入失败不拖垮巡检）。

### 3.4 请求级与配置读取（#11、#13）——刻意不缓存是对的

- 配置读取频率低（每次巡检/检测/点按一次），正确性优先：缓存会让「改了配置要等过期」，
  `resolve_config` 四级装配、告警阈值、慢 SQL 窗口都要求改完即生效。
- **判定类数据一律现算**是本仓库已存在的反缓存口径：主机摘删除了 `over_threshold` 落库列
  （「结论一律现算，落盘与重建不分叉」）、K8s 档位现算不入库、慢 SQL 分档唯一来源
  `slow_sql_thresholds`。缓存只允许出现在 I/O 成本与生成成本上，**绝不吞判定**（红线 3）。

### 3.5 HTTP 层（#12）——够用

静态资源 `no-cache` + ETag 条件请求（`web/app.py:207` 注释载明设计意图）；HTML 页面刻意不发
`Cache-Control`（登录态页面不该被浏览器缓存）。无 nginx `proxy_cache`：单容器内部工具流量，
无必要；引入反而多一层失效面。

## 4. 结论与决策点

**结论：现有缓存机制合适，不引入 Redis / Memcached 等专业缓存组件。**

1. **架构用不上**：Redis 的核心价值（跨进程共享、分布式失效、高并发热点挡流）在硬性单 worker
   + 单副本调度（AGENTS.md §2.9）下全部无效；进程内缓存天然全局一致。
2. **规模用不上**：缓存对象是小体量聚合结果与文本；QueryCache 有 maxsize 驱逐兜底，lite 键空间
   天然有限。
3. **该持久化的已落库**：AI 三表已是幂等键物化表 + retention——比 Redis 更对（它们是物化结果，
   不是易失缓存）。
4. **读放大已用预聚合消解**：夜间跑批、写时物化、首屏零 Doris/零扫描。
5. **运维成本不对等**：引入 Redis = 第二个有状态组件（部署/备份/监控/安全面/self_check 盲区），
   违背「单容器 + SQLite + 进程内调度」的最小运维面；收益≈0。`QueryCache` docstring 原文即
   「单 worker 场景不需要 Redis，也不该引」——翻案需量化反例，不接受「业界都用」式论证。

| # | 决策点 | 预置档（本文按此落稿） |
| --- | --- | --- |
| D1 | 是否引入专业缓存组件 | **否**；重新评估仅由 T1-T3 触发 |
| D2 | `ngx_lite_source._cache`（无 maxsize）是否统一改用 `QueryCache` | **不动**（YAGNI，键空间有限）；若将来改，必须保留 daemon 线程隔离与「失败不缓存」语义 |
| D3 | 是否把 `QueryCache.stats()` 命中率暴露到 self_check / 页面 | **暂不做**；出现容量疑虑时再做（届时它是观察手段） |

## 5. 重评触发条件（挂号「何时重新讨论」）

- **T1 多副本 / 多 worker 部署成为需求**——本质是水平扩展议题（先解决调度重复触发与
  `_RUN_PROGRESS` 内存态），进程内缓存失效只是症状之一；届时 Redis 是选项之一而非答案本身。
- **T2 QueryCache 内存压力**——maxsize 256 有驱逐兜底；若 Doris 结果体量暴涨，先暴露 stats
  观察（D3），再谈分层。
- **T3 NFS / 共享目录扫描耗时恶化**——现有 daemon 线程隔离 + TTL + lite 14 天保留；若仍恶化，
  先查日志量增长，再谈缓存加层。

## 6. 缓存哲学（显式原则，供后续功能沿用）

1. **判定现算，绝不缓存**：verdict / 阈值定级 / 告警结论一律现算，「落盘那份」与「重建那份」
   不可能分叉；缓存绝不吞判定。
2. **I/O 成本才 TTL 缓存**，且两条承重纪律不得破坏：**失败不缓存**；**TTL 唯一来源**
   `log_query.LOG_CACHE_TTL`，不新增第二个 env。
3. **生成成本高的产物落 SQLite 物化表**：幂等键 + input_hash + retention 两处登记——不发明
   第三种持久缓存形态。
4. **读放大用预聚合 / 写时物化**，不用查询缓存挡首屏。
5. **引入任何进程外缓存组件必须先过 T1**：单 worker 不变式不破，就没有跨进程缓存需求。
