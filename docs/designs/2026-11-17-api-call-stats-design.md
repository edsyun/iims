# 接口调用分析看板 设计（规格）

> 状态：**已实现**（2026-11-17）。需求与口径验证过程见
> [`docs/_archive/2026-12-21-process/prompts/2026-11-17-api-call-stats-prompt.md`](../_archive/2026-12-21-process/prompts/2026-11-17-api-call-stats-prompt.md)
> （含生产实测数据与验收锚点）；本稿回写**实现后的真实形态**。

## 1. 定位与目标

在服务端新增「接口调用分析」能力：解析 Doris 应用日志（`demo_db.log_record`）里的
接口调用行，按天聚合出每个接口的调用量 / 平均响应时间 / P95 / 失败信号，夜间跑批落
SQLite；Web 看板只读聚合表展示「每日接口调用排名」，用于定位高频接口与慢接口、
支撑性能调优。与 OpenResty 入口看板互补：那边看入口网关流量，这边看服务间 Call API 调用。

## 2. 数据源与提取口径（生产验证，勿改）

- 库表：**`demo_db.log_record`**（注意不是 `demo_db`；FE `SHOW DATABASES` 确认）。
  过滤维度 `GEN_DAY`（int YYYYMMDD 分区）+ `TENANT_ID`（与日志页 `DEFAULT_TENANT_ID`
  同源 env `IIMS_LOG_TENANT_ID`，单租户口径）。
- 接口调用日志模板（`LOGGER_CLASS=cn.marmot.common.log.LogAspect`，全 INFO 级）：

  ```
  [--<trace时间戳>--]-Call API:[<接口路径>]-[<方法名>]-[{参数JSON}]-[<N>ms]-[{响应JSON}]
  调用失败：-Call API failure:[<接口路径>]-…（独立模板，无 ms 段）
  ```

- 接口路径 / 耗时 / 响应码都没有独立列，全部从 `CONTENT` 正则提取（白名单
  `api.call_stats` / `api.failure_stats`）；正则必须 **raw string + 双反斜杠**
  （Python raw → SQL 字面量解一层 → 正则 `\[`），LIKE 的 `%` 写 `%%`。
- 体量（20261116 实测）：全表 153.2 万行/日，Call API 行 91.6 万；聚合 GROUP BY
  服务端 ~230ms。

### 三类数据质量口径（页面脚注是契约）

1. **空路径组占 40%+**：`Call API:[]` 业务侧切面未记录路径（集中在 demo-product /
   demo-starfish / demo-stats / demo-base），IIMS 侧无法补救。`REGEXP_EXTRACT` 无匹配
   返回空串 → 天然聚成 `api=''` 组**照存**；排名在页面侧过滤（`rank_rows`），
   查询侧不丢数据；汇总卡片呈现「未记录路径 N 次」。
2. **两类失败信号互补、不合并**：`err_cnt` = 响应码提取到且 ≠ `ok` 的行数
   （响应码正则**锚定在 ms 段之后**——不锚会误吃参数 JSON 里的业务 code，
   生产实测误吃 8.7 万行）；`failure_cnt` = 独立 `Call API failure:` 模板行数。
   生产实测两者不重合（prop/getByCode 失败 631 次只走 failure 模板、
   hxInvoice/qrcode 失败 530 次只走响应码 `0001`）。「响应码不可得」的行
   （≈0.18%）不计入 err。
3. **p95 为近似分位**（`percentile_approx`），页面展示 ROUND 后写明口径。

## 3. 架构

```
Doris demo_db.log_record
  → log_query 白名单 api.call_stats / api.failure_stats（ttl=0，跑批中间产物不缓存）
  → api_call_stats.merge_stats（纯函数：failure 行并入同 (source, api) 组）
  → SQLite log_api_daily（迁移 0032，dao/log_api_daily.replace_day 先删后写幂等）
  → 看板 /projects/{id}/api-stats 只读聚合表（首屏零 Doris）
```

| 部件 | 位置 | 要点 |
| --- | --- | --- |
| 白名单 SQL | `iims_server/log_query.py` | `api.call_stats` / `api.failure_stats`；`LIMIT %(max_rows)s` **刻意不叫 `limit`**（`_norm_params` 会把 `limit` 夹到 DETAIL_LIMIT=200，截断聚合结果） |
| 编排 + 纯函数 | `iims_server/api_call_stats.py` | `merge_stats` / `day_summary`（加权平均，None 不冒充 0）/ `rank_rows`（空路径过滤；默认 **P95 倒序**慢接口优先，可切平均耗时 / 调用次数，耗时拿不到的组排最后）/ `collect_and_store`（状态列尝试后总是写回）/ `run_daily`（逐项目隔离） |
| DAO | `iims_server/dao/log_api_daily.py` | `replace_day` 先删后写单事务（DELETE 范围带 instance_id）；scope 第一参数无默认值 |
| 调度 | `iims_server/scheduler.py` | cron `api-call-stats-tick` 每天 03:10 聚合上一天，错开 02:30 保留清理；misfire 1h 内补跑（幂等无害），错过不补跑；整轮崩溃写 `system_health['api_daily_error']` |
| 看板 | `iims_server/web/routes_api_stats.py` + `templates/api_stats.html` | 页面（GET）/ 写操作（POST recompute）两段；日期默认最近已聚合日；服务筛选 / 排序（默认按 P95 倒序）/ Top N 均闭集；手动补算 `EDIT_PROJECT` + CSRF + 审计 `recompute_api_stats`（detail 只装 gen_day/rows） |
| 自监控 | `iims_server/self_check.py` | C6 `api_daily_fail:{slug}`（项目列，25h 窗口）+ C7 `api_daily_error`（整轮失败全局键）；12h 抑制与 webhook 通道复用既有机制 |
| 保留清理 | `iims_server/retention.py` | `log_api_daily` 90 天（追加型表必须登记，时间列 `created_at`） |

## 4. 跑批目标与状态

- 候选项目 = 启用 ∧ 有至少一台**已启用 Doris 实例**（`projects_dao.list_api_daily_candidates`）；
  跑批目标 = **第一个已启用实例**（与日志页「留空 = 第一个已启用实例」同口径）。
- 状态列 `project.api_daily_last_run_at` / `api_daily_last_error`（迁移 0032，第四组
  独立调度状态，AGENTS §4.4 口径）：尝试后**总是**写 run_at，失败写 error，成功清空。
  手动补算与夜间跑批共用同一条状态路径。

## 5. 边界与刻意取舍

- **首版无阈值、不定级、不接主动告警**：排名看板只排序不定级；将来加「慢接口」分档
  必须登记唯一来源并按 AGENTS §4 第 4 条挂号。
- **不做实时查询**：当天数据要等次日凌晨（手动补算可提前）；页面无 `live` 参数——
  数据在本地聚合表，`ngx` 式的「载入」按钮不适用。
- **日志页/慢 SQL 页同一条凭据通道**：复用 `web/doris_target.py`（fastapi-free），
  不新增第二条解密路径；口令只活在 core 模型与连接池生命周期。
- `INTERNAL` 引用：`run_daily` 自取 `internal_scope()`（调度入口，后台路径），
  `tests/test_server_scope.py::INTERNAL_ALLOWED` 已登记；手动补算走路由请求 scope。
- 迁移 0032 建表 + project 两列；`api=''` 组与 NULL 耗时列是刻意保留的数据质量事实。

## 6. 测试

- `tests/test_server_api_call_stats.py`：正则镜像（生产样例钉住）/ 白名单对齐 /
  merge+summary+rank 纯函数 / 对账锚点穿 merge 不变形 / DAO 幂等与按实例隔离 /
  collect_and_store 三态 / run_daily 隔离 / 调度兜底 / 自监控 C6/C7。
- `tests/test_server_routes_api_stats.py`：首屏零 Doris / 默认最近聚合日 / 排名与
  脚注逐字 / 服务筛选 / 补算成功（303 + flash + 审计凑齐）/ 无 csrf 400 / 失败折
  flash / viewer 权限矩阵 / 404。
- 守卫同步：`INTERNAL_ALLOWED`、schema 表清单、页面清单（56→57）、
  `test_server_scheduler.py` job id 集合（+03:10 断言）、`_CAPABILITY_PATHS`（+1）、
  审计 `DETAIL_KEYS` + `ACTION_LABELS`。
- 对账锚点（验收）：对 20261116 补算，Top3 = updateStatus 114,371 /
  ofsSyncData/updateResult 105,292 / ofs/syncData 104,977；
  order/finish avg 166.6ms / p95 483.2ms；hxInvoice/qrcode err 530/795。
