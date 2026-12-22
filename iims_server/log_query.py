# iims_server/log_query.py
"""Doris 日志 / 慢 SQL 查询层：**白名单 SQL + 只读执行 + TTL 缓存**。

## 这一层存在的理由

页面要的数据就那么几条聚合，但每条都可能打到 71M 行的生产表。把 SQL 放在路由里写，
迟早会出现三种事故：漏 `GEN_DAY`（全分区扫）、`SELECT *`（拉 16MB 正文）、
拼接字符串（注入 + 计划抖动）。所以 SQL **只在本文档注册**，调用方只给参数。

## 三条铁律（违反即视为实现失败）

1. **必须带 `GEN_DAY`**：`log_record` 按 `GEN_DAY` RANGE 分区（34 个），漏了就从"扫 1 个分区"
   变成"扫 34 个"。`guard()` 对 `gen_day_required` 的查询做强制校验，缺了直接抛 `UnsafeSqlError`。
2. **只读**：只允许单条 `SELECT` / `WITH`。注释、字符串字面量先被剥掉再检查关键字，
   防止 `'; DROP TABLE'` 藏在字面量里绕过——也防止把 `REGEXP_REPLACE` 里的 `REPLACE`
   误判成写操作（`_` 是单词字符，`\\b` 不匹配）。
3. **不拼字符串**：参数一律走 DB-API 占位符 ``%(name)s``。注意 SQL 里若有字面量 `%`
   （如 `LIKE '%x%'`）必须写成 `%%`——pymysql 会对整条语句做一次 `%` 格式化。

页面筛选（应用 / 日内时间段）走 `_LOG_PAGE_FILTER_SQL` **静态过滤段**：参数恒在、条件恒有，
不按筛选是否设置拆成成对查询（keyword 因为要保 MATCH 倒排索引才单开 `log.search`，
普通谓词没这个问题）。`log.summary` / `log.reasons` 与快照采集共享 `log_view` 原文，
页面变体在注册时派生——共享文本不改，采集器不传新参数。

## 缓存：缓存什么、不缓存什么

| 类别 | TTL | 理由 |
| --- | --- | --- |
| 概览 / 趋势 / 原因 Top | 30s（日志）、300s（慢 SQL） | 同一屏会并发拉 4~5 条，30s 内几乎必然重复 |
| 明细（翻页） | **不缓存** | 翻页要看到新写入的行；缓存会让"下一页"重复上一页 |
| 失败 / 繁忙 | **不缓存** | 否则故障恢复后仍显示"暂不可用"，用户只能等 TTL 过期 |

缓存 key = `(数据源, 查询名, 规范化参数)`。**必须含数据源**，否则多项目接同一套代码时
会出现"项目 A 看到项目 B 的错误数"——这类串数据比查得慢难查得多。

实测（2026-11-13，生产）：Doris **没有结果缓存**，同一 SQL 连查 10 次仍是 65~70ms。
所以这里的 TTL 缓存省的是真金白银的 65ms，而不是"等一个本来就会命中的缓存"。

## 错误语义（对应页面的三态）

``QueryOutcome.state``：

- ``ok`` / ``empty``：查询成功。**空结果不是错误**，页面显示"当天 0 条"。
- ``busy``：池满（`PoolBusyError`）。页面显示"当前查询繁忙"。
- ``unavailable``：超时或其它错误。页面显示"数据暂不可用"，**不得显示 0**。

超时单独识别：Doris 的 `query_timeout` 回 **1105 + "get result timeout"**，而**连接仍然可用**
（实测：超时后同连接 `SELECT 1` 正常）。所以超时既不能重试、也不能丢弃连接——
见 `doris_pool.is_disconnect` 对 1105 的按消息区分。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from iims_server.core import log_view

from . import doris_pool

__all__ = [
    "Query",
    "QueryOutcome",
    "QueryCache",
    "LOG_QUERIES",
    "SLOW_QUERIES",
    "get_query",
    "fetch",
    "audit_enabled",
    "build_factory",
    "pool_key",
    "pool_for",
    "shutdown",
    "reset_cache",
    "query_cache",
    "guard",
    "UnsafeSqlError",
    "UnknownQueryError",
    "LogQueryError",
    "QUERY_TIMEOUT_SECONDS",
    "DETAIL_LIMIT",
]

_logger = logging.getLogger(__name__)

#: Doris session 级查询超时（秒）。建连时 `SET query_timeout`，不是 socket 超时：
#: socket 超时（read_timeout）必须**大于**它，否则看不到 Doris 的 1105 而是底层断链。
QUERY_TIMEOUT_SECONDS = max(1, int(os.environ.get("IIMS_DORIS_QUERY_TIMEOUT", "3")))

#: 聚合结果缓存时长。实测一次聚合 65~85ms，30s 足够挡掉同一屏的重复请求。
LOG_CACHE_TTL = float(os.environ.get("IIMS_LOG_CACHE_TTL", "30"))
SLOW_CACHE_TTL = float(os.environ.get("IIMS_SLOW_CACHE_TTL", "300"))
#: 审计开关变化很少，但"刚打开还没生效"要能很快看到，所以 60s。
AUDIT_FLAG_TTL = 60.0

#: 缓存条目上限。单 worker、key 空间 = 项目 × 日期 × 过滤组合，256 足够；
#: 设上限是为了多项目长跑时不无限增长（不是 LRU 优化，是防泄漏）。
CACHE_MAXSIZE = max(16, int(os.environ.get("IIMS_QUERY_CACHE_MAXSIZE", "256")))

#: 明细单次最多返回行数。超过这个数前端也展示不了，且正文列会把响应撑爆。
DETAIL_LIMIT = 200

#: 正文 / 语句出库前的截断长度。`content` 平均 184B，但长栈能到几十 KB。
BRIEF_CHARS = 500


class LogQueryError(RuntimeError):
    """查询层错误基类。"""


class UnknownQueryError(LogQueryError):
    """查询名不在白名单里。说明调用方写错了，属于编码错误，不是运行错误。"""


class UnsafeSqlError(LogQueryError):
    """SQL 未通过只读 / 分区校验。**不应在生产触发**——触发即意味着白名单被改坏了。"""


# ---------------------------------------------------------------- 白名单


@dataclass(frozen=True)
class Query:
    """一条注册在案的查询。"""

    name: str
    sql: str
    ttl: float = 0.0
    #: 是否强制要求 SQL 里出现 `GEN_DAY`。`log_record` 必须 True；`audit_log` 没有这一列。
    gen_day_required: bool = True
    description: str = ""

    @property
    def cacheable(self) -> bool:
        return self.ttl > 0


#: 注意：所有正则里的反斜杠都要写成**两份，且字符串必须是 raw（r""")**。
#:
#: 这里有两层反转义，少算一层就会静默出错：
#: 1. Python 非 raw 字符串里 `\\` 已经是**一个**反斜杠——所以既要 raw 又要写两份；
#: 2. Doris 再按 MySQL 规则处理字符串字面量，`\\` → `\`，正则引擎才拿到单份。
#:
#: 踩过的两个真实后果：单份 `\[` 让 Doris 报 ``Could not compile regexp pattern``；
#: 单份 `\s` 被折叠成 ``s``，于是 `System` 变成 `Sy tem`——**这条错得更隐蔽**，
#: 原因模板看起来仍然像模像样，只是全被悄悄改写了。

# —— 页面筛选的静态过滤段（应用 SOURCE / 日内时间段，2026-11-20）——
# 白名单铁律是"条件要么恒有、要么恒无"，所以这里**参数恒在、条件恒有**，不成对翻倍查询：
# - source 传空串时 `'' = ''` 常量折叠为真 = 不筛选（SOURCE 等值是普通谓词，
#   不像 MATCH_ANY 那样必须写成静态才能走倒排索引——keyword 为此单开了 log.search）；
# - from_time/to_time 由 `routes_logs.collect` 用 `log_view.day_time_bounds` 算好，
#   默认"当天 00:00:00 / 次日 00:00:00"的全天边界（左闭右开），GEN_DAY 等值的分区裁剪不受影响。
_LOG_PAGE_FILTER_SQL = """
  AND (%(source)s = '' OR SOURCE = %(source)s)
  AND GEN_TIME >= %(from_time)s AND GEN_TIME < %(to_time)s"""
#: 近 7 天空态提示是**跨天**查询，只带应用、不带日内时间（口径是"该应用近 7 天有 N 条"）。
_LOG_PAGE_SOURCE_FILTER_SQL = """
  AND (%(source)s = '' OR SOURCE = %(source)s)"""

#: 概览与快照采集共享 `log_view.LOG_SUMMARY_SQL` 原文（口径单源，采集器不传新参数）；
#: 页面变体在注册时追加过滤段——共享文本不变，两边的 KPI 口径仍出自同一条 SELECT。
_LOG_SUMMARY_SQL = log_view.LOG_SUMMARY_SQL + _LOG_PAGE_FILTER_SQL

#: 原因 Top 的共享文本以 `LIMIT` 结尾，过滤段只能插在 `GROUP BY reason` 之前；
#: 锚点是我们自己维护的常量文本，导入期下方校验 + `guard()` 双重兜底。
_LOG_REASONS_SQL = log_view.LOG_REASONS_TOP_SQL.replace(
    "GROUP BY reason", _LOG_PAGE_FILTER_SQL + "\nGROUP BY reason"
)
if "%(source)s" not in _LOG_REASONS_SQL or "GEN_TIME" not in _LOG_REASONS_SQL:
    # 锚点没命中 → 过滤段静默丢失 → 筛选不生效。宁可启动时炸，不让页面悄悄查错数据。
    raise UnsafeSqlError("log.reasons：共享 SQL 形状变化，过滤段插入锚点失效")

_LOG_HOURLY_SQL = """
SELECT HOUR(GEN_TIME) AS hour_no, SOURCE, COUNT(*) AS cnt
FROM log_record
WHERE GEN_DAY = %(gen_day)s AND TENANT_ID = %(tenant_id)s AND LOG_LEVEL = %(level)s
""" + _LOG_PAGE_FILTER_SQL + """
GROUP BY hour_no, SOURCE
ORDER BY hour_no, cnt DESC
"""

#: 归一化模板：UUID → `<UUID>`、数字 → `<N>`、连续空白压成一个空格。
#: 正文来自 `log_view.LOG_REASONS_TOP_SQL`（口径单源：巡检采集器用的是同一条文本）。
#: 页面用的这份在共享文本上插入了应用/时间段过滤段（见上方 `_LOG_REASONS_SQL`）。

#: 先用倒排索引 `MATCH_PHRASE 'Call API failure'` 把候选压到"真的含这个前缀"的行，
#: 再跑正则取路径。不做这步会把 5 万条 ERROR 全送进正则，且结果里混进一堆空字符串。
_LOG_APIS_SQL = r"""
SELECT REGEXP_EXTRACT(CONTENT, 'Call API failure:\\[([^\\]]+)\\]', 1) AS api, COUNT(*) AS cnt
FROM log_record
WHERE GEN_DAY = %(gen_day)s AND TENANT_ID = %(tenant_id)s AND LOG_LEVEL = %(level)s
  AND CONTENT MATCH_PHRASE 'Call API failure'
""" + _LOG_PAGE_FILTER_SQL + """
GROUP BY api
ORDER BY cnt DESC
LIMIT %(limit)s
"""

#: keyset 分页：无 `OFFSET`。`OFFSET N` 会把 `limit: N+100` 下推到每个 tablet，
#: 随 N 线性放大；而且实时写入下会重复 / 漏行（实测 OFFSET 50000 已退化到 0.41s 且结果不稳）。
_LOG_DETAIL_SQL = """
SELECT ID, GEN_TIME, SOURCE, LOGGER_CLASS,
       LEFT(CONTENT, %(brief)s) AS content_brief,
       LEFT(EXCEPTION_INFO, %(brief)s) AS exception_brief,
       REQUEST_ID
FROM log_record
WHERE GEN_DAY = %(gen_day)s AND TENANT_ID = %(tenant_id)s AND LOG_LEVEL = %(level)s
""" + _LOG_PAGE_FILTER_SQL + """
  AND (GEN_TIME < %(cursor_time)s OR (GEN_TIME = %(cursor_time)s AND ID < %(cursor_id)s))
ORDER BY GEN_TIME DESC, ID DESC
LIMIT %(limit)s
"""

#: 关键词检索：`MATCH_ANY` 走倒排索引（`MATCH_PHRASE` 更精确但要求整句相邻，用户随手输的词
#: 多半搜不到）。中文分词下 `MATCH_ANY` 是"任一词元命中"，会有误召回——页面文案里明说这一点，
#: 不假装它是精确匹配。
#:
#: 为什么单开一条查询而不是给 `log.detail` 加可选条件：白名单是**静态**的，条件要么恒有、
#: 要么恒无。写成 `AND (%(kw)s IS NULL OR ...)` 会让优化器拿不到 `MATCH` 谓词，索引直接失效。
_LOG_SEARCH_SQL = """
SELECT ID, GEN_TIME, SOURCE, LOGGER_CLASS,
       LEFT(CONTENT, %(brief)s) AS content_brief,
       LEFT(EXCEPTION_INFO, %(brief)s) AS exception_brief,
       REQUEST_ID
FROM log_record
WHERE GEN_DAY = %(gen_day)s AND TENANT_ID = %(tenant_id)s AND LOG_LEVEL = %(level)s
  AND CONTENT MATCH_ANY %(keyword)s
""" + _LOG_PAGE_FILTER_SQL + """
  AND (GEN_TIME < %(cursor_time)s OR (GEN_TIME = %(cursor_time)s AND ID < %(cursor_id)s))
ORDER BY GEN_TIME DESC, ID DESC
LIMIT %(limit)s
"""

#: 应用（SOURCE）分布——**应用筛选下拉的唯一数据源**。刻意不带 level / source 过滤：
#: 下拉要稳定列出当天全部应用，筛选生效后用户仍能换选别的应用（带过滤会把下拉缩成
#: "只剩当前选中项"）；当天 0 条时自然是空列表，与空态语义一致。
_LOG_SOURCES_SQL = """
SELECT SOURCE AS source, COUNT(*) AS cnt
FROM log_record
WHERE GEN_DAY = %(gen_day)s AND TENANT_ID = %(tenant_id)s
GROUP BY source
ORDER BY cnt DESC
LIMIT %(limit)s
"""

#: 近 N 天按天分布——**只为空态服务**（"当天 0 条"时告诉用户"近 7 天有 132 条可切"）。
#: 实测带 `GEN_DAY >= .. AND GEN_DAY <= ..` 时分区裁剪成 `partitions=8/34`、115ms，
#: 不会退化成全表。用范围而不是 `IN (...)`：天数可配，拼 `IN` 就要拼字符串。
#: 只带应用谓词不带日内时间：跨天分布的口径是"该应用近 7 天有 N 条"。
_LOG_RECENT_SQL = """
SELECT GEN_DAY AS gen_day, COUNT(*) AS total,
       SUM(IF(LOG_LEVEL = 'ERROR', 1, 0)) AS error_cnt
FROM log_record
WHERE GEN_DAY >= %(from_day)s AND GEN_DAY <= %(to_day)s AND TENANT_ID = %(tenant_id)s
""" + _LOG_PAGE_SOURCE_FILTER_SQL + """
GROUP BY gen_day
ORDER BY gen_day DESC
LIMIT %(limit)s
"""

# ---------------------------------------------------------------- nginx 入口看板
#
# 2026-11-14 新增：`log_ngx_access`（OpenResty 入口访问日志，动态分区表，列见
# docs/_archive/2026-12-21-process/plans/2026-11-14-openresty-access-dashboard-planning.md §4）。
# 三条硬口径，与 core.log_view 的 ngx 装配段一致：
# 1. 每条查询都带 `gen_day = %(gen_day)s`（单分区裁剪，guard 的 gen_day_required 默认开）
#    + 时间段静态过滤段 `_NGX_TIME_FILTER_SQL`（2026-11-20，参数恒在、默认全天边界）；
# 2. 表里是**「仅经入口流量」**——直连 :8642 不经过入口机（R9），页面脚注固定写明；
# 3. `upstream_*` 多值串**原样入仓、SQL 不拆**——取最后有效值统一在 core.log_view
#    （`last_upstream_segment`，组内逗号/跨组 " : " 的官方语义），保持"一份原始事实、
#    多种消费口径"。

# —— 入口看板时间段静态过滤段（2026-11-20）——
# 与日志页 `_LOG_PAGE_FILTER_SQL` 同款思路：参数恒在、条件恒有，不按筛选是否设置拆查询。
# `from_time/to_time` 由 routes_ngx 用 `log_view.day_time_bounds` 算好，默认"当天
# 00:00:00 / 次日 00:00:00"的全天边界（左闭右开），gen_day 等值的分区裁剪不受影响。
_NGX_TIME_FILTER_SQL = "\n  AND time >= %(from_time)s AND time < %(to_time)s"

_NGX_SUMMARY_SQL = """
SELECT COUNT(*) AS pv,
       COUNT(DISTINCT remote_addr) AS uv,
       SUM(IF(status >= 500, 1, 0)) AS err_cnt,
       SUM(IF(upstream_addr LIKE '%%,%%', 1, 0)) AS retry_cnt,
       SUM(bytes_sent) AS bytes_out,
       AVG(request_time) AS avg_rt
FROM log_ngx_access
WHERE gen_day = %(gen_day)s""" + _NGX_TIME_FILTER_SQL

# 注意：DATE_FORMAT 的格式串里的 % 必须写成 %%——pymysql 会对整条语句做一次 % 格式化，
# 单 % 会抛 `ValueError: unsupported format character`（2026-11-20 实锤：'%H' 让
# 小时曲线 / 峰值分钟在 Doris 路径静默失败了一个星期，fetch 把异常折成"暂不可用"）。
_NGX_HOURLY_SQL = (
    """
SELECT DATE_FORMAT(time, '%%H') AS hour_bucket,
       COUNT(*) AS pv,
       SUM(IF(status >= 500, 1, 0)) AS err_cnt
FROM log_ngx_access
WHERE gen_day = %(gen_day)s"""
    + _NGX_TIME_FILTER_SQL
    + """
GROUP BY hour_bucket
ORDER BY hour_bucket
"""
)

_NGX_ROUTES_SQL = """
SELECT route, server, COUNT(*) AS pv,
       SUM(IF(status >= 500, 1, 0)) AS err_cnt
FROM log_ngx_access
WHERE gen_day = %(gen_day)s""" + _NGX_TIME_FILTER_SQL + """
GROUP BY route, server
ORDER BY pv DESC
"""

_NGX_TOP_URIS_SQL = """
SELECT uri, COUNT(*) AS cnt,
       percentile_approx(request_time, 0.95) AS p95,
       SUM(IF(status >= 500, 1, 0)) AS err_cnt
FROM log_ngx_access
WHERE gen_day = %(gen_day)s""" + _NGX_TIME_FILTER_SQL + """
GROUP BY uri
ORDER BY cnt DESC
LIMIT %(limit)s
"""

_NGX_STATUS_SQL = """
SELECT status, COUNT(*) AS cnt
FROM log_ngx_access
WHERE gen_day = %(gen_day)s""" + _NGX_TIME_FILTER_SQL + """
GROUP BY status
ORDER BY cnt DESC
LIMIT 20
"""

#: 当日峰值分钟（事后口径）。分钟粒度 1440 组对聚合无害（约十几万行/天，F23/规划稿 §3.3）。
_NGX_PEAK_SQL = (
    """
SELECT DATE_FORMAT(time, '%%H:%%i') AS minute_bucket, COUNT(*) AS cnt
FROM log_ngx_access
WHERE gen_day = %(gen_day)s"""
    + _NGX_TIME_FILTER_SQL
    + """
GROUP BY minute_bucket
ORDER BY cnt DESC
LIMIT 1
"""
)

# —— 接口调用分析（2026-11-17）：log_record 的 Call API 行聚合，夜间跑批入库用（不缓存）。
#    口径与正则已用生产 GEN_DAY=20261116 全天数据验证（docs/_archive/2026-12-21-process/prompts/2026-11-17-api-call-stats-prompt.md）。
#    日志模板：[--<trace>--]-Call API:[<路径>]-[<方法>]-[{参数JSON}]-[<N>ms]-[{响应JSON}]
#    （LOGGER_CLASS=cn.example.log.LogAspect，全 INFO 级）。
#    接口路径 / 耗时 / 响应码都没有独立列，全部从 CONTENT 正则提取；正则必须 raw string +
#    双反斜杠（SQL 字面量再解一层，同 _LOG_APIS_SQL 的说明），LIKE 的 % 要写 %%（pymysql 整句
#    % 格式化）。err 口径：响应码**锚定在 ms 段之后**（]\\-[Nms]-[{"code":"…"}）——不锚会吃到
#    参数 JSON 里的业务 code（生产实测会误吃 8.7 万行）；「响应码不可得」的行不计入 err。
#    **刻意不按 api != '' 过滤**：空路径行（`Call API:[]`，业务侧切面未记录）的
#    REGEXP_EXTRACT 无匹配 → 返回空串 → 天然聚成 api='' 组照存——它是数据质量事实，
#    看板拿它做「未记录路径」汇总提示；排名在页面侧过滤（rank_rows），不在查询侧丢数据。
_API_CALL_STATS_SQL = r"""
SELECT REGEXP_EXTRACT(CONTENT, 'Call API:\\[([^\\]]+)\\]', 1) AS api,
       SOURCE,
       COUNT(*) AS cnt,
       ROUND(AVG(CAST(REGEXP_EXTRACT(CONTENT, '\\]\\-\\[(\\d+)ms\\]\\-\\[', 1) AS DOUBLE)), 1) AS avg_ms,
       ROUND(percentile_approx(CAST(REGEXP_EXTRACT(CONTENT, '\\]\\-\\[(\\d+)ms\\]\\-\\[', 1) AS DOUBLE), 0.95), 1) AS p95_ms,
       SUM(IF(REGEXP_EXTRACT(CONTENT, '\\]\\-\\[(\\d+)ms\\]\\-\\[\\{\"code\":\"([^\"]+)\"', 2) != ''
                AND REGEXP_EXTRACT(CONTENT, '\\]\\-\\[(\\d+)ms\\]\\-\\[\\{\"code\":\"([^\"]+)\"', 2) != 'ok',
              1, 0)) AS err_cnt
FROM log_record
WHERE GEN_DAY = %(gen_day)s AND TENANT_ID = %(tenant_id)s
  AND CONTENT LIKE '%%-Call API:%%'
GROUP BY api, SOURCE
ORDER BY cnt DESC
LIMIT %(max_rows)s
"""

#: 调用失败是**独立模板**（无 ms 段、无响应 JSON）：`-Call API failure:[<路径>]-…`。
#: 它与 err 口径互补（实测 prop/getByCode 失败 631 次只走这条模板、响应码提取不到；
#: hxInvoice/qrcode 失败 530 次只走响应码 0001）——两类信号都不丢，页面分别展示。
_API_FAILURE_STATS_SQL = r"""
SELECT REGEXP_EXTRACT(CONTENT, 'Call API failure:\\[([^\\]]+)\\]', 1) AS api,
       SOURCE,
       COUNT(*) AS cnt
FROM log_record
WHERE GEN_DAY = %(gen_day)s AND TENANT_ID = %(tenant_id)s
  AND CONTENT LIKE '%%-Call API failure:%%'
  AND REGEXP_EXTRACT(CONTENT, 'Call API failure:\\[([^\\]]+)\\]', 1) != ''
GROUP BY api, SOURCE
ORDER BY cnt DESC
LIMIT %(max_rows)s
"""

_AUDIT_FROM = """
FROM __internal_schema.audit_log
WHERE is_query = 1 AND state IN ('EOF', 'OK') AND is_internal = 0
"""

#: `is_internal = 0` 少了，FE 的列统计任务会以稳定 5~6 秒霸榜——这条不是可选优化，是正确性。
_SLOW_SUMMARY_SQL = (
    """
SELECT COUNT(*) AS total,
       MAX(query_time) AS max_ms,
       ROUND(AVG(query_time)) AS avg_ms,
       SUM(scan_rows) AS scan_rows,
       COUNT(DISTINCT db) AS dbs,
       COUNT(DISTINCT client_ip) AS clients
"""
    + _AUDIT_FROM
    + """
  AND query_time >= %(min_ms)s AND time >= %(from_time)s AND time < %(to_time)s
"""
)

_SLOW_TOP_SQL = (
    """
SELECT COALESCE(NULLIF(sql_digest, ''), sql_hash) AS group_key,
       db,
       MAX_BY(LEFT(stmt, 300), query_time) AS sql_template,
       COUNT(*) AS exec_count,
       MAX(query_time) AS max_ms,
       ROUND(AVG(query_time)) AS avg_ms,
       SUM(scan_rows) AS scan_rows,
       MAX(client_ip) AS client_ip,
       MIN(time) AS first_seen,
       MAX(time) AS last_seen
"""
    + _AUDIT_FROM
    + """
  AND query_time >= %(min_ms)s AND time >= %(from_time)s AND time < %(to_time)s
GROUP BY group_key, db
ORDER BY max_ms DESC
LIMIT %(limit)s
"""
)

_SLOW_TREND_SQL = (
    """
SELECT DATE(time) AS day, COUNT(*) AS cnt
"""
    + _AUDIT_FROM
    + """
  AND query_time >= %(min_ms)s AND time >= %(from_time)s AND time < %(to_time)s
GROUP BY day
ORDER BY day
"""
)

#: audit_log 没有自增 ID，只能用 `time` 做游标。同一毫秒多条时跨页可能重复，
#: 明细页允许重复、不允许丢（用户关心"有没有这一条"，不关心"是否只出现一次"）。
_SLOW_DETAIL_SQL = (
    """
SELECT time, query_time, db, user, client_ip, LEFT(stmt, %(brief)s) AS stmt_brief
"""
    + _AUDIT_FROM
    + """
  AND query_time >= %(min_ms)s AND time >= %(from_time)s AND time < %(to_time)s
  AND time < %(cursor_time)s
ORDER BY time DESC
LIMIT %(limit)s
"""
)

#: 审计插件开关。用 `@@` 而不是 `SHOW VARIABLES`：`SHOW` 不是 SELECT，会被只读守卫拒掉，
#: 而给 `SHOW` 开口子等于给整套守卫开口子。实测 `SELECT @@enable_audit_plugin` 可用。
_AUDIT_FLAG_SQL = "SELECT @@enable_audit_plugin AS enabled"


LOG_QUERIES: dict[str, Query] = {
    q.name: q
    for q in (
        Query(
            "log.summary",
            _LOG_SUMMARY_SQL,
            ttl=LOG_CACHE_TTL,
            description="当天总条数 / 错误数 / 警告数 / 受影响应用数",
        ),
        Query(
            "log.hourly",
            _LOG_HOURLY_SQL,
            ttl=LOG_CACHE_TTL,
            description="错误按小时 + 应用分布（趋势图）",
        ),
        Query(
            "log.reasons",
            _LOG_REASONS_SQL,
            ttl=LOG_CACHE_TTL,
            description="错误原因 Top N（归一化模板）",
        ),
        Query(
            "log.apis",
            _LOG_APIS_SQL,
            ttl=LOG_CACHE_TTL,
            description="失败 API Top N",
        ),
        Query(
            "log.detail",
            _LOG_DETAIL_SQL,
            ttl=0.0,
            description="错误明细（keyset 分页，不缓存）",
        ),
        Query(
            "log.search",
            _LOG_SEARCH_SQL,
            ttl=0.0,
            description="错误明细 + 关键词（倒排索引 MATCH_ANY，keyset 分页，不缓存）",
        ),
        Query(
            "log.recent",
            _LOG_RECENT_SQL,
            ttl=60.0,
            description="近 N 天按天分布（空态提示用，只带应用过滤）",
        ),
        Query(
            "log.sources",
            _LOG_SOURCES_SQL,
            ttl=LOG_CACHE_TTL,
            description="应用（SOURCE）分布：应用筛选下拉的数据源（不带级别/应用过滤）",
        ),
        # —— nginx 入口看板（2026-11-14）：表 log_ngx_access，口径见 planning §2/§4 ——
        Query(
            "ngx.summary",
            _NGX_SUMMARY_SQL,
            ttl=LOG_CACHE_TTL,
            description="入口看板概览：PV / UV / 5xx / 重试请求 / 出口流量 / 平均耗时",
        ),
        Query(
            "ngx.hourly",
            _NGX_HOURLY_SQL,
            ttl=LOG_CACHE_TTL,
            description="入口看板按小时 PV + 5xx 曲线",
        ),
        Query(
            "ngx.routes",
            _NGX_ROUTES_SQL,
            ttl=LOG_CACHE_TTL,
            description="入口看板路由 / server 分布",
        ),
        Query(
            "ngx.top_uris",
            _NGX_TOP_URIS_SQL,
            ttl=LOG_CACHE_TTL,
            description="入口看板接口 Top N（访问量 + P95 + 5xx）",
        ),
        Query(
            "ngx.status",
            _NGX_STATUS_SQL,
            ttl=LOG_CACHE_TTL,
            description="入口看板状态码分布",
        ),
        Query(
            "ngx.peak",
            _NGX_PEAK_SQL,
            ttl=LOG_CACHE_TTL,
            description="入口看板当日峰值分钟（事后口径）",
        ),
        # —— 接口调用分析（2026-11-17）：log_record 的 Call API 行聚合，夜间跑批入库用——
        #    ttl=0：结果是**写库的中间产物**不是页面展示，缓存只会让手动补算拿到旧值。
        Query(
            "api.call_stats",
            _API_CALL_STATS_SQL,
            ttl=0.0,
            description="接口调用聚合：路径×服务 的调用量 / 平均耗时 / P95 / 错误数（跑批入库用）",
        ),
        Query(
            "api.failure_stats",
            _API_FAILURE_STATS_SQL,
            ttl=0.0,
            description="调用失败聚合：Call API failure 模板行按 路径×服务 计数（跑批入库用）",
        ),
    )
}

SLOW_QUERIES: dict[str, Query] = {
    q.name: q
    for q in (
        Query(
            "slow.summary",
            _SLOW_SUMMARY_SQL,
            ttl=SLOW_CACHE_TTL,
            gen_day_required=False,
            description="慢 SQL 概览",
        ),
        Query(
            "slow.top",
            _SLOW_TOP_SQL,
            ttl=SLOW_CACHE_TTL,
            gen_day_required=False,
            description="慢 SQL 模板 Top N",
        ),
        Query(
            "slow.trend",
            _SLOW_TREND_SQL,
            ttl=SLOW_CACHE_TTL,
            gen_day_required=False,
            description="慢 SQL 按天分布",
        ),
        Query(
            "slow.detail",
            _SLOW_DETAIL_SQL,
            ttl=0.0,
            gen_day_required=False,
            description="慢 SQL 明细（不缓存）",
        ),
        Query(
            "slow.audit_flag",
            _AUDIT_FLAG_SQL,
            ttl=AUDIT_FLAG_TTL,
            gen_day_required=False,
            description="审计插件是否开启（三态判定）",
        ),
    )
}


def get_query(name: str) -> Query:
    """按名取注册查询。"""
    query = LOG_QUERIES.get(name) or SLOW_QUERIES.get(name)
    if query is None:
        raise UnknownQueryError(f"未注册的查询：{name}")
    return query


# ---------------------------------------------------------------- 只读守卫

#: 出现即拒绝的关键字。用 ``\b`` 匹配，`REGEXP_REPLACE` 里的 `REPLACE` 不会被误伤
#: （`_` 属于单词字符，`\bREPLACE\b` 不成立）。
_FORBIDDEN = (
    "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "TRUNCATE",
    "GRANT", "REVOKE", "LOAD", "EXPORT", "SET", "KILL", "ADMIN",
    "BACKUP", "RESTORE", "INSTALL", "UNINSTALL", "RENAME", "REPLACE INTO",
)
_FORBIDDEN_RE = re.compile(r"\b(" + "|".join(_FORBIDDEN) + r")\b")
_LEADING_KEYWORD_RE = re.compile(r"^\s*(SELECT|WITH)\b", re.IGNORECASE)
_GEN_DAY_RE = re.compile(r"\bGEN_DAY\b")


def _blank_literals(sql: str) -> str:
    """把注释与字符串字面量的**内容**替换成空格，保留语句结构。

    为什么要做这一步：直接对原文 grep 关键字，`WHERE note = 'drop table'` 会被误杀；
    反过来，若只看原文就放过，`'; DROP TABLE x; --` 又能藏在字面量里。
    剥掉内容后两边都成立。
    """
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        # 行注释：-- 后面必须跟空白（或到行尾），否则 `--` 可能是减号连写
        if ch == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
            out.append(" ")
            continue
        # 块注释
        if ch == "/" and sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            while i < n:
                if sql[i] == "\\" and quote != "`":
                    i += 2           # 反斜杠转义：连同下一个字符一起跳过
                    continue
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        i += 2       # 连写两个引号表示一个字面量引号
                        continue
                    i += 1
                    break
                i += 1
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def guard(query: Query) -> None:
    """校验注册查询确实是"单条、只读、带 `GEN_DAY`"。不通过抛 `UnsafeSqlError`。"""
    sql = query.sql
    stripped = _blank_literals(sql)

    if not _LEADING_KEYWORD_RE.match(stripped):
        raise UnsafeSqlError(f"{query.name}：只允许 SELECT / WITH 开头")

    body = stripped.rstrip().rstrip(";")
    if ";" in body:
        raise UnsafeSqlError(f"{query.name}：不允许一次提交多条语句")

    hit = _FORBIDDEN_RE.search(body.upper())
    if hit:
        raise UnsafeSqlError(f"{query.name}：包含写操作关键字 {hit.group(1)}")

    if query.gen_day_required and not _GEN_DAY_RE.search(body.upper()):
        # 没有 GEN_DAY 就是 34 个分区全扫，这是本层最贵的一类错误，直接拦死。
        raise UnsafeSqlError(f"{query.name}：缺少 GEN_DAY 分区条件")


# 导入即校验：白名单写错要在**启动时**炸，而不是等用户点开页面。
for _q in (*LOG_QUERIES.values(), *SLOW_QUERIES.values()):
    guard(_q)


# ---------------------------------------------------------------- 缓存


@dataclass
class _Entry:
    expires_at: float
    value: Any


class QueryCache:
    """进程内 TTL 缓存。单 worker 场景不需要 Redis，也不该引。

    线程安全：`workers=1` 但 FastAPI 的同步路由跑在多线程里，读写都会并发。
    用一把粗锁足够——临界区只有字典操作，没有 IO。
    """

    def __init__(self, maxsize: int = CACHE_MAXSIZE, clock: Callable[[], float] = time.monotonic):
        self._maxsize = max(1, int(maxsize))
        self._clock = clock
        self._data: dict[Any, _Entry] = {}
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0
        self._expired = 0
        self._evicted = 0

    def get(self, key: Any) -> Any | None:
        """命中返回值；未命中 / 已过期返回 None。"""
        now = self._clock()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                self._misses += 1
                return None
            if entry.expires_at <= now:
                del self._data[key]
                self._expired += 1
                self._misses += 1
                return None
            self._hits += 1
            return entry.value

    def put(self, key: Any, value: Any, ttl: float) -> None:
        if ttl <= 0:
            return
        with self._lock:
            self._data[key] = _Entry(self._clock() + ttl, value)
            if len(self._data) > self._maxsize:
                self._evict_locked()

    def _evict_locked(self) -> None:
        """先清已过期，仍超限则丢最早到期的。

        不实现 LRU：命中率对"最早到期"几乎无感（TTL 都是同一个量级），
        而 LRU 需要维护访问顺序，多一份容易写错的状态不值得。
        """
        now = self._clock()
        for key in [k for k, e in self._data.items() if e.expires_at <= now]:
            del self._data[key]
            self._expired += 1
        overflow = len(self._data) - self._maxsize
        if overflow <= 0:
            return
        for key, _ in sorted(self._data.items(), key=lambda kv: kv[1].expires_at)[:overflow]:
            del self._data[key]
            self._evicted += 1

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._data),
                "maxsize": self._maxsize,
                "hits": self._hits,
                "misses": self._misses,
                "expired": self._expired,
                "evicted": self._evicted,
            }


query_cache = QueryCache()


def reset_cache() -> None:
    """清空缓存并重置计数器（测试 / 切换项目时用）。"""
    query_cache.clear()


# ---------------------------------------------------------------- 结果


@dataclass(frozen=True)
class QueryOutcome:
    """一次查询的结果 + 状态。**空结果与失败必须能区分**。"""

    #: ``ok`` | ``empty`` | ``busy`` | ``unavailable``
    state: str
    rows: tuple[dict[str, Any], ...] = ()
    columns: tuple[str, ...] = ()
    elapsed_ms: int = 0
    cached: bool = False
    #: 给页面直接显示的一句话（失败时非空）。
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.state in ("ok", "empty")

    @property
    def empty(self) -> bool:
        return self.state == "empty"

    def first(self) -> dict[str, Any] | None:
        return self.rows[0] if self.rows else None

    def scalar(self, column: str, default: Any = 0) -> Any:
        row = self.first()
        if row is None or row.get(column) is None:
            return default
        return row[column]


# ---------------------------------------------------------------- 执行


def _norm_params(params: Mapping[str, Any] | None) -> dict[str, Any]:
    """规范化参数：只允许标量，`limit` 强制夹到 `DETAIL_LIMIT`。

    夹 limit 放在这里而不是各处调用点：调用方只要漏一次，就能一次拉出几万行。
    """
    out: dict[str, Any] = {}
    for key, value in (params or {}).items():
        if isinstance(value, (list, tuple, set, dict)):
            raise LogQueryError(f"参数 {key} 必须是标量")
        out[str(key)] = value
    if "limit" in out:
        try:
            out["limit"] = max(1, min(int(out["limit"]), DETAIL_LIMIT))
        except (TypeError, ValueError) as exc:
            raise LogQueryError("limit 必须是整数") from exc
    return out


def _cache_key(pool_name: str, query: Query, params: Mapping[str, Any]) -> tuple[Any, ...]:
    return (pool_name, query.name, tuple(sorted(params.items())))


def _execute(conn: Any, sql: str, params: Mapping[str, Any]) -> tuple[tuple[str, ...], tuple[dict, ...]]:
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        raw = cur.fetchall()
        columns = tuple(desc[0] for desc in (cur.description or ()))
    finally:
        try:
            cur.close()
        except Exception:       # 关闭失败不应盖掉真正的查询异常
            pass
    rows: list[dict] = []
    for row in raw:
        if isinstance(row, Mapping):
            rows.append(dict(row))
        else:
            rows.append(dict(zip(columns, row)))
    return columns, tuple(rows)


def _is_timeout(exc: BaseException) -> bool:
    """Doris 查询超时：errno 1105 + `get result timeout`（连接仍可用）。"""
    args = getattr(exc, "args", ())
    if not args or args[0] != 1105:
        return False
    text = " ".join(str(a) for a in args).lower()
    return "timeout" in text or "timed out" in text


def fetch(
    name: str,
    *,
    pool: doris_pool.DorisPool,
    params: Mapping[str, Any] | None = None,
    cache: QueryCache | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> QueryOutcome:
    """执行一条注册查询。**任何异常都不往上抛**——统一折成 `QueryOutcome`。

    路由层因此不需要 try/except，也不可能"异常没接住 → 500 白屏"。
    """
    query = get_query(name)
    norm = _norm_params(params)
    store = query_cache if cache is None else cache
    key = _cache_key(pool.name, query, norm)

    if query.cacheable:
        hit = store.get(key)
        if hit is not None:
            return QueryOutcome(
                state=hit.state,
                rows=hit.rows,
                columns=hit.columns,
                elapsed_ms=0,
                cached=True,
                reason=hit.reason,
            )

    started = clock()
    try:
        columns, rows = pool.run(lambda conn: _execute(conn, query.sql, norm))
    except doris_pool.PoolBusyError as exc:
        _logger.info("log_query[%s] 池繁忙：%s", name, exc)
        return QueryOutcome("busy", reason="当前查询繁忙，请稍后重试")
    except doris_pool.PoolClosedError as exc:
        _logger.warning("log_query[%s] 连接池已关闭：%s", name, exc)
        return QueryOutcome("unavailable", reason="数据源已关闭，请稍后重试")
    except BaseException as exc:  # 含驱动异常、超时、被取消
        elapsed = int((clock() - started) * 1000)
        if _is_timeout(exc):
            _logger.warning("log_query[%s] 查询超时 %sms：%s", name, elapsed, exc)
            return QueryOutcome(
                "unavailable",
                elapsed_ms=elapsed,
                reason=f"查询超时（>{QUERY_TIMEOUT_SECONDS}s），请缩小时间范围后重试",
            )
        _logger.warning("log_query[%s] 查询失败 %sms：%s: %s", name, elapsed, type(exc).__name__, exc)
        return QueryOutcome("unavailable", elapsed_ms=elapsed, reason="数据暂不可用，请稍后重试")

    outcome = QueryOutcome(
        state="ok" if rows else "empty",
        rows=rows,
        columns=columns,
        elapsed_ms=int((clock() - started) * 1000),
    )
    if query.cacheable:
        # 只缓存成功结果（含"确实是空"）。失败绝不入缓存，否则故障恢复后还显示旧错误。
        store.put(key, outcome, query.ttl)
    return outcome


def audit_enabled(pool: doris_pool.DorisPool, *, cache: QueryCache | None = None) -> bool | None:
    """审计插件是否开启。查询失败返回 ``None``（未知），**不要当成 False**。

    三态里的"审计未开启"必须由 true/false 明确区分；把未知当 False 会把
    "连不上"误报成"审计没开"。
    """
    outcome = fetch("slow.audit_flag", pool=pool, cache=cache)
    if not outcome.ok:
        return None
    value = outcome.scalar("enabled", default=None)
    if value is None:
        return None
    return str(value).strip() in ("1", "true", "TRUE", "on", "ON")


# ---------------------------------------------------------------- 连接


#: 握手阶段可重试的 errno：2006/2013 都是"服务端把连接关了"，发生在认证之前。
#: 2026-11-13 实测：FE 会偶发成片地这样关连接（一批 6 次里 5 次失败），
#: 而同一时刻换一组参数又 8/8 成功——**与参数无关，是服务端抖动**。
_HANDSHAKE_CODES = frozenset({2006, 2013})

#: 建连尝试次数。只对上面两种 errno 生效，所以正常路径仍是一次。
CONNECT_ATTEMPTS = 2
CONNECT_BACKOFF = 0.2


def _is_handshake_flake(exc: BaseException) -> bool:
    """是否"握手被服务端掐断"（可安全重试一次）。

    刻意**不**包含 2003（连不上）：主机/端口不通时重试只是把失败时间翻倍，
    而 `connect_timeout` 本身已经要等满。也不包含查询超时（1105 timeout）。
    """
    args = getattr(exc, "args", ())
    if not args or args[0] not in _HANDSHAKE_CODES:
        return False
    return type(exc).__name__ in ("OperationalError", "InterfaceError")


def pool_key(instance: Any) -> str:
    """数据源标识，**不含密码**（它会进日志与 `stats()`）。"""
    return f"{instance.host}:{instance.port}/{instance.username or '-'}/{instance.database or '-'}"


def build_factory(
    instance: Any,
    *,
    timeout_seconds: int | None = None,
    attempts: int = CONNECT_ATTEMPTS,
    backoff: float = CONNECT_BACKOFF,
    sleep: Callable[[float], None] = time.sleep,
) -> Callable[[], Any]:
    """生成池用的建连闭包：走唯一连库实现 + 建连后设 session 超时。

    - 连库复用 `core.db_checkers.open_mysql_connection`（**唯一一份连库实现**），
      这里不重复拼 host/port/密码。
    - `SET query_timeout` 不能参数化（Doris 只接受字面量），所以用 `int` 格式化；
      `timeout_seconds` 已经过 `int()`，不存在注入面。
    - session 初始化失败必须**关闭并抛出**，否则池里会留一条没有超时保护、能跑 900 秒的连接。
    - 握手被掐断（2006/2013）时重试一次：池里的连接一活就是 30 分钟，建连本来极少，
      真撞上 FE 抖动的那几秒，重试比让用户看到"数据暂不可用"划算得多。
    """
    from iims_server.core import db_checkers

    seconds = int(timeout_seconds if timeout_seconds is not None else QUERY_TIMEOUT_SECONDS)
    tries = max(1, int(attempts))

    def _open() -> Any:
        for attempt in range(1, tries + 1):
            try:
                return db_checkers.open_mysql_connection(instance)
            except BaseException as exc:
                if attempt >= tries or not _is_handshake_flake(exc):
                    raise
                _logger.warning(
                    "log_query 建连握手失败（第 %s/%s 次），%.0fms 后重试：%s",
                    attempt, tries, backoff * 1000, exc,
                )
                sleep(backoff)
        raise AssertionError("unreachable")  # pragma: no cover

    def factory() -> Any:
        conn = _open()
        try:
            cur = conn.cursor()
            try:
                cur.execute("SET query_timeout = %d" % seconds)
            finally:
                try:
                    cur.close()
                except Exception:
                    pass
        except BaseException:
            try:
                conn.close()
            except Exception:
                pass
            raise
        return conn

    return factory


def pool_for(instance: Any, **kwargs: Any) -> doris_pool.DorisPool:
    """取（或首次创建）该实例的池。日志与慢 SQL 共用——同实例同凭据，分开建会让连接数翻倍。"""
    return doris_pool.get_pool(pool_key(instance), build_factory(instance), **kwargs)


def shutdown() -> None:
    """关闭全部池。进程退出（uvicorn shutdown）时调用。"""
    doris_pool.close_all()
