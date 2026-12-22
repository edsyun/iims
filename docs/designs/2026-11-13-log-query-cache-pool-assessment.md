# 日志分析的独立缓存与连接池可行性评估

> 日期：2026-11-13
> 对象：IIMS 待接入的「日志错误分析」（`demo_db.log_record`）与「慢 SQL 实时审计」（`__internal_schema.audit_log`）
> 触发：日志分析查询模式与现有巡检差异较大，评估是否值得为它单独引入缓存与连接池
> 凭据来源：仓库根目录 `.env` 的 `PROD_DORIS_*_TENCENT`（本文不记录明文）
> 测时环境：本机 macOS / `PyMySQL 2.2.8`（临时安装于 `/tmp/pylib`，未改项目依赖）/ 生产 Doris `203.0.113.x:9030`

---

## 0. 结论先行

**缓存可行、连接池可行，而且连接池不是"可选优化"——它是这个功能能不能用的前提。**

实测把原来的假设推翻了：**一条聚合查询本身只要 65ms，但"建连 + 查询"要 322ms**。
建连 243ms 里，TCP 握手只占 4.2ms，**238.8ms 全花在 Doris 的认证与会话初始化上**（占 98%），
且这个成本**无法通过连接参数优化**。

| 方案 | 结论 | 依据 |
| --- | --- | --- |
| **连接池** | **必须做** | 省 257ms/次（79.9%），322ms → 65ms |
| **进程内 TTL 缓存** | **推荐做** | Doris **没有**结果缓存（同 SQL 连查 10 次仍 65~70ms），自建可降到 <1ms |
| **Redis / Memcached** | **不做** | 单容器 + `workers=1`，无跨进程共享需求；引入新组件违反"离线包瘦身"与"精简优先" |
| **SQLite 持久缓存** | **可选** | 唯一价值是"生产库不可用时降级展示上次结果 + 时间戳"，不是提速 |
| **共用连接池（日志 + 慢 SQL）** | **推荐** | 两者连同一个 Doris 实例、用同一套凭据；各建一个池会让连接数凭空翻倍 |
| **共用缓存** | **不推荐** | TTL 策略不同（日志 30s、慢 SQL 5min），共用会互相污染；应分开但同库同前缀 |

**一句话**：池共用、缓存分开、都不引第三方组件。

---

## 1. 现状盘点：IIMS 里没有任何缓存与连接池（代码证据）

| 事实 | 位置 | 说明 |
| --- | --- | --- |
| 服务端单进程 | `iims_server/cli.py:489` | `workers=1` **写死**，注释明确"永远不用 args.workers" |
| SQLite 每请求一连接 | `iims_server/web/deps.py:85`、`db.py:4` | 注释原文："单 worker，不需要连接池：每个请求开一个连接，WAL 让读写不互相阻塞" |
| 全仓唯一的缓存 | `iims_server/auth.py:66` | `@lru_cache(maxsize=1)`，只为 PBKDF2（26 万次迭代）派生密钥，**不是业务缓存** |
| 唯一的连库实现 | `iims/core/db_checkers.py:100` `open_mysql_connection` | 每次调用新建连接，用完即关；`_connect` 参数是离线测试的假驱动注入口 |
| 无缓存/池依赖 | `pyproject.toml` | `server` extra 只有 fastapi/uvicorn/jinja2/apscheduler/itsdangerous/python-multipart/paramiko/openpyxl。

**含义**：本评估不是"改造现有缓存"，而是"首次为一个数据源引入缓存与池"。因此设计必须极简，
且不能破坏 `db.py` 那条"SQLite 不开池"的既有结论——两者是不同数据源，不冲突。

---

## 2. 生产实测（2026-11-13，全部为真库只读）

### 2.1 建连成本拆解

| 项目 | 中位 | 样本数 | 说明 |
| --- | --- | --- | --- |
| TCP 握手（`socket.create_connection`） | **4.2ms** | 6 | 网络本身没问题 |
| 完整建连（`pymysql.connect` → `close`） | **243.0ms** | 6 | |
| → 认证 + 会话初始化 | **238.8ms** | 6 | 占建连 **98%**，是主要矛盾 |

### 2.2 查询成本（同一聚合 SQL：`GROUP BY LOG_LEVEL`，`GEN_DAY=20261113`）

| 场景 | 中位 | 样本数 |
| --- | --- | --- |
| 建连 + `SELECT 1` | 301.5ms | 12 |
| 建连 + 真实聚合 | **321.6ms** | 6 |
| 建连 + `SET query_timeout` + 真实聚合 | 372.9ms | 6 |
| **复用连接 + 真实聚合** | **64.5ms** | 6 |
| 池化模拟（4 连接轮转 20 次） | **66.9ms** | 20 |

**池化收益：257.1ms/次，占 79.9%。**

### 2.3 Doris 自身有没有结果缓存

同一连接、同一 SQL 连查 10 次（ms）：

```
129  68  63  66  67  65  69  126  73  63     中位 67，两次抖动 126/129
```

**没有结果缓存**：第二次起稳定 65~70ms，不会掉到 1ms 量级。两次 126ms 是 Doris 内部调度抖动，
说明**自建缓存还能顺带抹平抖动**——这对"用户刷新两次看到不同数字"的体验问题同样有效。

### 2.4 预热开销

| 场景 | 中位 |
| --- | --- |
| 新建连接后第一次查询 | 70ms |
| 同一连接第二次查询 | 65ms |

**没有明显预热开销**（差 5ms，在噪声内）。含义：池不需要"启动时预热跑一遍查询"，
只要把连接建好放着即可。

### 2.5 探活成本

| 操作 | 中位 |
| --- | --- |
| `conn.ping(reconnect=False)` | 61.3ms |
| `SELECT 1` | 49.7ms |

**探活本身就是 60ms 往返**，和一次真实查询同量级。含义：**不能每次取连接都探活**，
只能按"闲置超过 N 秒"才探，否则池化省下的钱又被探活花掉。

### 2.6 并发与服务端限制

| 并发数 | 墙钟 | 单请求中位 | 最慢 |
| --- | --- | --- | --- |
| 4 | 428.0ms | 426.1ms | 426.9ms |
| 8 | 357.7ms | 318.2ms | 356.2ms |
| 12 | 428.8ms | 369.1ms | 426.9ms |

并发 4~12 无退化（都在 350~430ms，即"一次建连 + 一次查询"的成本），说明**Doris 侧不是瓶颈**，
瓶颈就是本机的建连次数。

服务端变量（实测）：

| 变量 | 值 | 含义 |
| --- | --- | --- |
| `wait_timeout` | 28800s（8h） | 服务端不会很快踢空闲连接 |
| `interactive_timeout` | 3600s（1h） | |
| `query_timeout` | 900s（15min） | **默认值太宽，必须按会话收紧** |
| 当前会话数 | 20 | 已有其他应用在连，池不能开太大 |

---

## 3. 缓存方案对比

| 方案 | 命中耗时 | 引入成本 | 跨重启 | 多进程共享 | 结论 |
| --- | --- | --- | --- | --- | --- |
| **A 进程内 TTL（dict + Lock）** | <1ms | ~40 行，零依赖 | 否 | 不需要（单 worker） | **推荐** |
| B SQLite 持久缓存 | ~2ms | ~60 行 + 迁移 | **是** | 是 | 可选，只为止损降级 |
| C Redis | ~1ms | 新容器 + 新依赖 + 运维 | 是 | 是 | 不做 |
| D `functools.lru_cache` | <1ms | 2 行 | 否 | 否 | **不可用**：不认 TTL，无法主动失效 |
| E Doris 物化视图 / 结果缓存 | — | 改生产库 schema | — | — | 不做：IIMS 只读，不改对方库 |

**为什么 B 仍然值得考虑**：不是为提速，是为"生产库挂了页面还能显示上次成功结果 + 采集时间"。
这与快照表（`log_error_snapshot`）的定位天然重合，所以**不做独立缓存表**，
直接复用最近一条快照做降级展示即可——省一张表。

---

## 4. 连接池方案对比

| 方案 | 依赖 | 代码量 | 结论 |
| --- | --- | --- | --- |
| **A 自建极简池（`queue.Queue` 存空闲连接）** | 零 | ~100 行 | **推荐** |
| B `DBUtils.PooledDB` | 新增 wheel | 20 行 | 不做：为一个数据源引依赖，破坏离线包瘦身（当前 28 wheel / 9.3 MB） |
| C `SQLAlchemy` 池 | 大依赖（+greenlet 等） | 30 行 | 不做：项目没有 ORM，为一个只读查询引整套 |
| D `mysql-connector-python` 自带池 | 换驱动 | — | 不做：换驱动 = 重测所有 Doris 兼容性 |

**池参数（基于实测，不是拍脑袋）**：

| 参数 | 取值 | 依据 |
| --- | --- | --- |
| `size` | **4**（可配 `DB_DORIS_POOL_SIZE`） | 单 worker；并发 4~12 已无退化；生产现有会话 20，留余量 |
| `acquire_timeout` | 2.0s | 拿不到连接应立刻回"繁忙"，而不是排队拖死请求 |
| `idle_ping_after` | 60s | 探活 61ms 不便宜，闲置 60s 内直接复用 |
| `query_timeout` | 3s（会话级） | 默认 900s 对 Web 请求无意义；建连时 `SET` 一次 |
| 连接寿命 | 30min 主动轮换 | 规避中间网络设备的长连接回收 |

---

## 5. 推荐设计（分层）

```
┌──────────────────────────────────────────────────────────┐
│ web/routes_logs.py  ← 只读 GET，不接收任何用户 SQL        │
├──────────────────────────────────────────────────────────┤
│ services/log_query.py                                    │
│   ├─ L1 进程内 TTL 缓存（30s，maxsize 256，LRU 淘汰）     │
│   └─ 未命中 → 从池取连接 → 执行白名单 SQL                 │
├──────────────────────────────────────────────────────────┤
│ doris_pool.py（日志 + 慢 SQL 共用，按 (host,port,user,db)  │
│                分池；同一实例的多个业务共用一个池）        │
├──────────────────────────────────────────────────────────┤
│ iims/core/db_checkers.py::open_mysql_connection          │
│   （唯一连库实现，池的 factory 复用它，不另写一份）        │
└──────────────────────────────────────────────────────────┘
```

**缓存 key**（必须含项目，否则跨项目串数据）：

```
(project_slug, instance_uuid, kind, gen_day, tenant_id, filters_hash)
```

**缓存什么、不缓存什么**：

| 内容 | 缓存 | 理由 |
| --- | --- | --- |
| 概览卡（总数 / 错误数 / 错误率 / WARN） | 是，30s | 重复访问率最高 |
| 原因 Top N、失败 API Top N | 是，30s | 聚合结果，天然稳定 |
| 趋势分桶（按小时） | 是，60s | 仅当天最后一桶会变 |
| **明细列表 / 单条正文** | **否** | 必须实时，否则翻页错乱、看不到刚发生的错误 |
| **失败结果（异常/超时）** | **否** | 绝不缓存错误，否则故障恢复后仍显示失败 |

---

## 6. 必须处理的坑（每条都有实测证据）

### 6.1 `pymysql 2.2.8` 的 `reconnect` 已废弃

```
DeprecationWarning: The 'reconnect' argument is deprecated.
Create a new connection if you want to reconnect.
```

**影响**：池**不能**依赖 `ping(reconnect=True)` 自愈。必须自己实现：
探活失败 → `close()` 丢弃 → 用 factory 新建 → **重设 `SET query_timeout`**。

### 6.2 握手偶发 `2013`：**与参数无关，是服务端抖动**

这一节被改过两次，把最终结论放前面：**建连失败与 `database` / `charset` 无关**，
是 Doris FE 偶发地在握手阶段关连接，唯一有效的对策是**建连能重试**。

三次实测（同一台 FE，同一天）：

| 批次 | 参数组合 | 结果 |
| --- | --- | --- |
| ① | 最简（`database` / `charset` 都不给） | ❌ 5/5 失败 |
| ② | `database` + `charset='utf8'` | ❌ 1/6 成功 |
| ② | 只给 `database` | ✅ 6/6 |
| ② | 只给 `charset` | ✅ 6/6 |
| ③ | `database` + `charset='utf8'`（间隔 1.5s） | ✅ 15/15 |
| ④ | 三种组合**各 8 次密集** | ✅ 全部 8/8 |

①②看似"某组合必挂"，③④立刻推翻了它。**决定性证据在报错位置**：pymysql 的 `connect()`
顺序是 `_connect()`（TCP）→ `_get_server_information()`（读握手包）→ `_request_authentication()`
（此时才发送 user / `database` / `charset`）。而失败栈停在 `_get_server_information`，
**参数还没被发出去**——它不可能影响这一步。

**结论**：
- `open_mysql_connection` 现有参数连 Doris **完全可用**（它一直传 `database`），不需要加 `charset` 参数；
- 但生产 factory 仍**显式** `charset`，理由不再是"否则连不上"，而是让客户端编码与 Doris 端一致、可预期；
- 真正要处理的是抖动：`log_query.build_factory` 对 **2006 / 2013** 重试一次（间隔 200ms），
  对 **2003（连不上）不重试**——重试只是把失败时间翻倍，`connect_timeout` 已经等满了。

### 6.3 pymysql 连接非线程安全

单 worker 下 FastAPI 的同步路由跑在**默认线程池（约 40 线程）**。同一个连接被两个线程用会串包。
**必须**"一连接一时刻只归一个线程"——`queue.Queue` 天然满足；不要用 `threading.local`
（线程池线程数 40 > 池大小 4，会建出 40 条连接）。

### 6.4 session 变量是连接级的

`SET query_timeout = 3` 生效于会话，实测 `SELECT @@query_timeout` 返回 3。
但一旦连接被重建（见 6.1），变量回到 900。**重设逻辑必须和建连绑在一起**，写在同一个 factory 里。

### 6.5 探活 61ms，不能每次做

见 §2.5。策略：记录 `last_used`，只有闲置 > 60s 才 `ping`；否则直接复用。

### 6.6 `1105` 一个码两种含义：KILL 与查询超时

实测同一台 FE 上，`1105` 至少有两种完全相反的含义：

| 场景 | 报错文本 | 连接还能用吗 |
| --- | --- | --- |
| 会话被 `KILL` | `errCode = 2, detailMessage = Unknown thread id: 31905` | ❌ 已废，必须丢弃 |
| 查询超时（`query_timeout=1` + `SLEEP(3)`） | `... Query xxx get result timeout, get result duration 985 ms` | ✅ **紧接着 `SELECT 1` 正常返回** |

所以不能把 `1105` 一刀切当成"断连"。一刀切的后果很隐蔽：每次查询超时都会丢掉一条
健康连接、再用新连接重试一次——把一次慢查询放大成两次，正是"超时不重试"要避免的事，
而日志里只会留下"连接失效，重试一次"的 WARNING，看不出根因。

`doris_pool.is_disconnect` 的处理：`1105` 时看消息，含 `Unknown thread id` / `Not connected` 等
才判为断连，其余（含 `timeout`）一律视为"连接可用，不重试"。

### 6.7 SQL 里的正则要写**两份反斜杠**

Doris 先把字符串字面量按 MySQL 规则反转义（`\[` → `[`），再交给正则引擎，所以：

- 期望正则拿到 `\[`，SQL 文本里必须写 `\\[`；
- 期望正则拿到 `\s`，SQL 文本里必须写 `\\s`。

踩过两次，第二次更危险：

| 写法 | 结果 |
| --- | --- |
| `'...\\['`（SQL 文本单份） | ❌ `Could not compile regexp pattern`，直接报错 |
| `'...\s+'`（SQL 文本单份） | ⚠️ 被折叠成 `s+`，**`System` 变成 `Sy tem`**——不报错，只是数据被悄悄改写 |

在 Python 源码里还要再算一层：非 raw 字符串中 `"\\["` 已经只剩一个反斜杠，
所以**必须用 raw 字符串并写两份**（`r"...\\[..."`）。`tests/test_server_log_query.py`
里有一条断言专门锁死这一点（`"\\\\[" in sql`）。

---

## 7. 对既有提示词的修正

`docs/_archive/2026-12-21-process/prompts/log-monitor-into-iims-prompt.md` 有四处需要按实测改：

| 位置 | 原文 | 应改为 | 原因 |
| --- | --- | --- | --- |
| §6 性能红线第 2 条 | 实时查询 P95 < 3s，硬超时 3s | **P95 < 1.2s，硬超时 1.5s** | 真实查询 65ms，3s 阈值会让"建连慢"被当成正常 |
| §3.2 闸门第 4 条 | `threading.Semaphore(2)` | **连接池（size=4）+ `acquire_timeout=2s`** | 信号量只限流不省时；池才能消掉 243ms 建连 |
| §3.2 实现 | "照 `db_tools/snapshot.py` 新建连接" | **走 `doris_pool` 取连接；`snapshot.py` 的路径保持不变**（它是一次性对比工具，不是高频页面） | 避免两套连库路径 |
| 附录 A 基线 | "查询 0.3~0.6s" | **"查询 65ms；建连 243ms；端到端（无池）322ms"** | 原基线的 0.36s 是 **mysql CLI 进程启动 + 建连 + 查询**，被误当成查询耗时 |

最后一条要特别强调：**之前所有用 `mysql -e` 命令行测出的"查询耗时"都高估了约 4 倍**，
因为它们把 CLI 进程启动和 243ms 建连都算进去了。这解释了为什么"优化 SQL"怎么都优化不动——
瓶颈根本不在 SQL。

---

## 8. 分期落地

| 阶段 | 内容 | 可验证的结果 |
| --- | --- | --- |
| **P1** | `iims_server/doris_pool.py`（自建池，~100 行）+ 单测（假连接注入，不连真库） | 池获取/归还/探活/重建/超时 5 条路径全绿 |
| **P2** | `services/log_query.py`：TTL 缓存 + 白名单 SQL + 只读执行 | 命中 <1ms；未命中 65~70ms；异常不缓存 |
| **P3** | 路由 + 模板接入，默认走快照通道，实时查询按钮触发 | 首屏无 Doris 查询；点刷新 P95 <1.2s |
| **P4** | 慢 SQL「实时审计」页签复用同一个池 | 两业务并发不互相拖慢 |

---

## 9. 验收建议

- [ ] 同一进程内连续 20 次实时查询，**建连总次数 ≤ 4**（用假驱动计数断言）
- [ ] 池满时请求 2s 内返回"繁忙"，不阻塞其他用户
- [ ] 手动 `KILL` 掉池中一条连接，下一次查询**自动恢复**，用户无感
- [ ] 缓存命中率可观测（日志或 metrics 打点：hit / miss / size）
- [ ] 生产库不可达时，页面显示"数据暂不可用"或"上次成功结果（时间）"，**不是 0**
- [ ] 进程退出时 `close_all()` 无残留连接（`SHOW PROCESSLIST` 会话数回落）
- [ ] 全流程无新增第三方依赖（`pyproject.toml` 的 `server` extra 零改动）

---

## 10. 实施记录（2026-11-13，P1 已完成）

**已落地**：`iims_server/doris_pool.py`（自建池，零第三方依赖）+ `tests/test_server_doris_pool.py`（19 个用例，全绿）。

真库冒烟（同一台机器、生产 Doris、池 size=4）：

| 项目 | 结果 |
| --- | --- |
| 冷启动（含首次建连） | 407.7ms |
| 热查询 20 次 | 中位 64.6ms，合计 **1363ms** |
| **实际建连次数** | **1**（无池时 20 次） |
| 对比无池 20 次 | 约 6440ms → **省 5.1s** |
| `SET query_timeout = 3` 是否保持 | ✅ 复用连接上仍是 3 |
| 手动 `KILL` 该连接后再查询 | ✅ 自动换新连接重试，320.5ms 返回（243 建连 + 65 查询） |

池统计（跑完 26 次查询后）：`creations=2`（第二次是 KILL 后重建）、`reuses=25`、`discarded=1`、`busy=0`。

**实施中发现的真 bug（已修，教训值得留）**：`run()` 最初写成
`with self.acquire() as conn: try: fn(conn) except: continue`——异常被 `run` 自己吃掉后，
`acquire` 的 `except` 永远收不到它，`broken` 恒为 `False`，**坏连接被当好连接还回池子**，
下一次请求继续用它失败。症状会是"每个请求都付 243ms 建连且随机报 2013"，极难归因。
修法：`run()` 内部直写 borrow/try/give_back，不套 `acquire()`。
用例 `test_disconnect_retried_only_once_then_raises` 断言 `discarded == 2` 卡住了这条。

**尚未做（P2 起）**：路由与模板。

---

## 11. 实施记录（2026-11-13，P2 已完成）

**已落地**：`iims_server/log_query.py`（白名单查询层）+ `tests/test_server_log_query.py`（42 个用例，全绿）。
`doris_pool.py` 同步改了三处：`is_disconnect` 公开、`1105` 按消息区分、`name` 属性。

### 11.1 白名单（9 条，全部真库验证）

| 查询 | 缓存 | 实测 |
| --- | --- | --- |
| `log.summary` | 30s | 68ms（冷启动含建连 305ms） |
| `log.hourly` | 30s | 62~71ms |
| `log.reasons` | 30s | 73~78ms |
| `log.apis` | 30s | 85~90ms |
| `log.detail` | **不缓存** | 66~76ms |
| `slow.audit_flag` | 60s | 43~48ms |
| `slow.summary` | 300s | 110~123ms |
| `slow.top` | 300s | 79~84ms |
| `slow.trend` | 300s | 70~78ms |
| `slow.detail` | **不缓存** | 84~132ms |

一次全量取数：**1 条连接、10 次查询、1.05s**（池 `creations=1 / reuses=9`）。
缓存第二轮命中：`cached=True`、`elapsed_ms=0`。

### 11.2 三条守卫在导入时就生效

`guard()` 在模块 import 时对全部注册查询跑一遍，白名单写错会**启动即炸**，而不是等用户点开页面。
它检查四件事：单条语句、`SELECT`/`WITH` 开头、无写操作关键字、`log_record` 必带 `GEN_DAY`。
关键字检查前会先把注释与字符串字面量的**内容**抹掉——既防 `'; DROP TABLE'` 藏在字面量里，
也防 `REGEXP_REPLACE` 里的 `REPLACE` 被误杀。

### 11.3 四个只在真库上才暴露的问题

1. **正则要两份反斜杠**（§6.7）。`log.apis` 直接报 `Could not compile regexp pattern`；
   更隐蔽的是 `log.reasons` 的 `\s+` 被折叠成 `s+`，`System` 悄悄变成 `Sy tem`——
   模板看起来仍然正常，只有对比原文才发现。已加断言锁死。
2. **`1105` 不能一刀切**（§6.6）。否则每次超时都丢一条好连接再重试，把慢查询放大成两次。
3. **`SELECT @@enable_audit_plugin` 可用**，不必给守卫开 `SHOW` 的口子。
4. **握手 `2013` 与参数无关**（§6.2），正确对策是建连重试而不是调参数。

### 11.4 与正文的差异

§6.2 的早期结论（"`database` 与 `charset` 至少给一个"）已被推翻并改写；
`open_mysql_connection` **不需要**新增 `charset` 参数——现有参数连 Doris 完全可用（8/8）。
factory 里显式 `charset` 仍然保留，但理由降级为"编码显式化"，不再是"否则连不上"。

---

## 附：本次评估使用的核心测时脚本

```python
import socket, statistics, time
import pymysql  # 临时安装，非项目依赖

BASE = dict(host=HOST, port=PORT, user=USER, password=PWD,
            database="demo_db", charset="utf8",   # 显式 utf8：仅编码显式化，见 §6.2
            connect_timeout=8, autocommit=True)

def t(fn, n=6):                      # 中位耗时（ms）
    xs = []
    for _ in range(n):
        t0 = time.perf_counter(); fn(); xs.append((time.perf_counter()-t0)*1000)
    return statistics.median(xs)

tcp   = t(lambda: socket.create_connection((HOST, PORT), timeout=5).close())
build = t(lambda: pymysql.connect(**BASE).close())
q_new = t(lambda: (lambda c: (c.cursor().execute(SQL), c.close()))(pymysql.connect(**BASE)))
c = pymysql.connect(**BASE)
q_reuse = t(lambda: c.cursor().execute(SQL))
print(f"TCP {tcp:.1f}  建连 {build:.1f}  建连+查询 {q_new:.1f}  复用+查询 {q_reuse:.1f}")
```

原始样本（本机 → 生产 Doris，2026-11-13）：

```
纯建连       254.8 225.4 323.2 ...            中位 243.0
建连+SELECT1  301.5（n=12）                    中位 301.5
建连+聚合                      中位 321.6
复用+聚合                      中位  64.5
池化4×20次                     中位  66.9  最大 128.9
同SQL连查10次   129 68 63 66 67 65 69 126 73 63
```
