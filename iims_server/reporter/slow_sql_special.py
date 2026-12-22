# iims_server/reporter/slow_sql_special.py
"""慢 SQL 专项报告：把 `slow_sql_history` 的汇总行装配成**自包含** HTML。

为什么不放 Jinja2 模板：专项报告要能脱离服务端单独打开 / 转发（飞书、微信、
邮件附件），必须内联 CSS、零外部依赖、零 JS 依赖。与日报 `core/report.py` 的关系
同 `core/slow_sql_view.py` 的注释——**共享逻辑，不共享 markup**：

- 分档一律走 `iims_server.core.slow_sql_thresholds.slow_query_tier`（全站唯一来源）；
- 展开条数一律走 `core.config.DB_SLOW_SQL_TOP_N`；
- 本模块只吃 DAO 汇总行的 dict，不碰 DB / 网络 / Qt。
"""

from __future__ import annotations

from datetime import datetime
from html import escape
from typing import Any, Iterable, Mapping

from iims_server.core.config import DB_SLOW_SQL_TOP_N, SLOW_SQL_ATTRIBUTION_TOP_N
from iims_server.core.slow_sql_attribution import (
    LABEL_DEEP_PAGE,
    LABEL_FULL_SCAN,
    LABEL_HIGH_SCAN_RATIO,
    LABEL_LIKE_PREFIX,
    LABEL_NO_LIMIT,
    LABEL_TEMP_SORT,
    LABEL_UNKNOWN,
    attribute_entries,
    label_distribution,
)
from iims_server.core.slow_sql_thresholds import KIND_SEVERE, KIND_NOTICE, slow_query_tier

__all__ = ["render_special_report"]

_CSS = """
:root{--bg:#f8fafc;--fg:#0f172a;--card:#fff;--muted:#f1f5f9;--muted-fg:#64748b;
--border:#e2e8f0;--red:#dc2626;--red-bg:#fee2e2;--amber:#d97706;--amber-bg:#fef3c7;
--green:#16a34a;--green-bg:#dcfce7;--blue:#2563eb;--blue-bg:#dbeafe;
--font:-apple-system,'PingFang SC','Noto Sans SC','Microsoft YaHei',system-ui,sans-serif;
--mono:'JetBrains Mono','SF Mono',Consolas,monospace}
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:var(--font);background:var(--bg);color:var(--fg);font-size:14px;line-height:1.6;-webkit-font-smoothing:antialiased}
.wrap{max-width:1080px;margin:0 auto;padding:24px 20px 60px}
.head{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:24px 28px;margin-bottom:18px;display:flex;justify-content:space-between;flex-wrap:wrap;gap:12px}
.head h1{font-size:21px;font-weight:700}
.head .sub{color:var(--muted-fg);font-size:13px;margin-top:4px}
.head .meta{font-size:12px;color:var(--muted-fg);text-align:right;line-height:1.9}
.head .meta b{color:var(--fg);font-weight:600}
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-bottom:18px}
@media(max-width:800px){.grid{grid-template-columns:repeat(2,1fr)}}
@media(max-width:480px){.grid{grid-template-columns:1fr}}
.kpi{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:18px 20px}
.kpi .label{font-size:11px;color:var(--muted-fg);text-transform:uppercase;letter-spacing:.05em}
.kpi .value{font-size:26px;font-weight:700;letter-spacing:-.02em;margin-top:4px}
.kpi .desc{font-size:12px;color:var(--muted-fg);margin-top:2px}
.kpi .red{color:var(--red)}.kpi .amber{color:var(--amber)}.kpi .blue{color:var(--blue)}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;margin-bottom:18px;overflow:hidden}
.card-h{padding:14px 20px;border-bottom:1px solid var(--border);font-size:14px;font-weight:600;display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
.tag{font-size:11px;color:var(--muted-fg);font-weight:400}
h2{font-size:16px;font-weight:700;margin:26px 0 12px}
table{width:100%;border-collapse:collapse}
th{background:var(--muted);color:var(--muted-fg);font-size:11px;text-transform:uppercase;letter-spacing:.04em;text-align:left;padding:9px 14px;white-space:nowrap;border-bottom:1px solid var(--border)}
td{padding:9px 14px;border-bottom:1px solid var(--border);font-size:13px;vertical-align:top}
tr:last-child td{border-bottom:none}
tr.severe{background:#fef2f2}tr.notice{background:#fffbeb}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
code{font-family:var(--mono);font-size:12px;word-break:break-all}
.badge{display:inline-block;border-radius:9999px;padding:1px 9px;font-size:11px;font-weight:600}
.b-red{background:var(--red-bg);color:var(--red)}.b-amber{background:var(--amber-bg);color:var(--amber)}.b-green{background:var(--green-bg);color:var(--green)}
.bars{padding:18px 20px}
.bar{display:flex;align-items:center;gap:12px;font-size:12px;margin-bottom:9px}
.bar .d{width:70px;text-align:right;color:var(--muted-fg);flex-shrink:0}
.bar .track{flex:1;height:22px;background:var(--muted);border-radius:4px;overflow:hidden}
.bar .fill{height:100%;border-radius:4px;display:flex;align-items:center;justify-content:flex-end;padding-right:8px;color:#fff;font-size:11px;font-weight:600;white-space:nowrap}
details{padding:0 20px 16px}summary{cursor:pointer;font-size:13px;color:var(--blue);padding:12px 0}
.note{background:var(--blue-bg);border:1px solid #93c5fd;border-radius:8px;padding:14px 16px;font-size:13px;line-height:1.8;color:#1e3a5f;margin:0 20px 18px}
.note b{font-weight:700}
.lbl{display:inline-block;border-radius:9999px;padding:1px 8px;font-size:11px;margin:1px 3px 1px 0;background:var(--muted);color:var(--muted-fg);white-space:nowrap}
.lbl.sev{background:var(--red-bg);color:var(--red)}
.lbl.warn{background:var(--amber-bg);color:var(--amber)}
.lbl.unknown{background:var(--muted);color:var(--muted-fg)}
.sugg{padding:12px 20px;border-bottom:1px solid var(--border)}
.sugg:last-child{border-bottom:none}
.sugg .t{font-weight:600;font-size:13px;word-break:break-all}
.sugg .m{font-size:12px;color:var(--muted-fg);margin:4px 0 6px}
.sugg ul{margin:4px 0 0 18px;font-size:12px;line-height:1.7}
.sugg .disc{font-size:11px;color:var(--muted-fg);margin-top:6px;font-style:italic}
.mini-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;padding:18px 20px}
@media(max-width:800px){.mini-grid{grid-template-columns:1fr}}
.mini .h{font-size:12px;color:var(--muted-fg);margin-bottom:8px}
.empty{padding:22px 20px;color:var(--muted-fg);font-size:13px}
footer{text-align:center;font-size:12px;color:var(--muted-fg);margin-top:24px}
"""


def _text(value) -> str:
    """None / 0 都按「不可得」展示为「-」，不拿 0 冒充真实值。"""
    if value is None or value == "":
        return "-"
    return str(value)


def _number(value) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _millis(value) -> str:
    ms = _number(value)
    if ms <= 0:
        return "-"
    if ms >= 1000:
        text = f"{ms / 1000:.1f}"
        return f"{text[:-2] if text.endswith('.0') else text}s"
    return f"{ms:.0f}ms"


def _day_of(item: Mapping[str, Any]) -> str:
    """按天分布的日期键：优先归档时刻，回退最近一次执行时刻。"""
    for key in ("collected_at", "last_seen", "first_seen"):
        raw = item.get(key)
        if raw:
            text = str(raw)[:10]
            if len(text) == 10 and text[4] == "-":
                return text
    return ""


def _tier_class(max_ms) -> str:
    tier = slow_query_tier(max_ms)
    if tier == KIND_SEVERE:
        return "severe"
    if tier == KIND_NOTICE:
        return "notice"
    return ""


def _table_rows(items: Iterable[Mapping[str, Any]]) -> str:
    out: list[str] = []
    for item in items:
        max_ms = _number(item.get("max_ms"))
        tier = slow_query_tier(max_ms)
        badge = (
            '<span class="badge b-red">红</span>' if tier == KIND_SEVERE
            else '<span class="badge b-amber">黄</span>' if tier == KIND_NOTICE
            else '<span class="badge b-green">青</span>'
        )
        sql = escape(_text(item.get("sql_template") or item.get("sql_digest")))
        schema = escape(_text(item.get("schema_name")))
        instance = escape(_text(item.get("instance_name")))
        count = _int(item.get("window_count", item.get("count")))
        examined = _int(item.get("window_rows_examined", item.get("rows_examined")))
        sent = _int(item.get("window_rows_sent", item.get("rows_sent")))
        tags = _tag_badges(list(item.get("attributions") or []))
        out.append(
            f'<tr class="{_tier_class(max_ms)}">'
            f'<td>{badge} <code title="{sql}">{sql[:160]}</code></td>'
            f'<td>{tags}</td>'
            f'<td>{schema}</td><td class="num">{_millis(max_ms)}</td>'
            f'<td class="num">{_millis(item.get("avg_ms"))}</td>'
            f'<td class="num">{count}</td>'
            f'<td class="num">{examined:,} / {sent:,}</td>'
            f'<td>{instance}</td></tr>'
        )
    return "\n".join(out)


def _day_bars(items: Iterable[Mapping[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for item in items:
        day = _day_of(item)
        if day:
            counts[day] = counts.get(day, 0) + 1
    if not counts:
        return '<p class="empty">本范围内没有可归集到具体日期的慢 SQL 记录。</p>'
    days = sorted(counts)[-14:]  # 只画最近 14 天，避免长历史把图拉爆
    peak = max(counts[d] for d in days) or 1
    out: list[str] = []
    for day in days:
        count = counts[day]
        width = max(4.0, count / peak * 100.0)
        color = "var(--red)" if count >= peak * 0.8 else "var(--blue)"
        out.append(
            f'<div class="bar"><div class="d">{escape(day[5:])}</div>'
            f'<div class="track"><div class="fill" style="width:{width:.1f}%;'
            f'background:{color}">{count} 条</div></div></div>'
        )
    return "\n".join(out)


def _tag_badges(labels: list[str]) -> str:
    """把归因标签渲染成徽标；证据不足用中性色，其余按严重度着色。"""
    out: list[str] = []
    for label in labels:
        if label == LABEL_UNKNOWN:
            cls = "unknown"
        elif "缺索引" in label or "全表" in label:
            cls = "sev"
        else:
            cls = "warn"
        out.append(f'<span class="lbl {cls}" title="{escape(label)}">{escape(label)}</span>')
    return "".join(out)


def _attribution_bars(items: list[Mapping[str, Any]]) -> str:
    dist = label_distribution(items, top=SLOW_SQL_ATTRIBUTION_TOP_N)
    if not dist:
        return '<p class="empty">本范围内没有可归因的慢 SQL。</p>'
    total = len(items) or 1
    peak = dist[0][1] or 1
    out: list[str] = []
    for label, count in dist:
        width = max(4.0, count / peak * 100.0)
        pct = count / total * 100.0
        color = "var(--red)" if ("缺索引" in label or "全表" in label) else "var(--blue)"
        out.append(
            f'<div class="bar"><div class="d" style="width:150px">{escape(label)}</div>'
            f'<div class="track"><div class="fill" style="width:{width:.1f}%;'
            f'background:{color}">{count} 条 · {pct:.0f}%</div></div></div>'
        )
    return "\n".join(out)


def _stat_grid(items: list[Mapping[str, Any]]) -> str:
    """按实例 / 库 / SQL 类型三个维度给模板数分布。"""
    by_instance: dict[str, int] = {}
    by_schema: dict[str, int] = {}
    by_type: dict[str, int] = {}
    for item in items:
        inst = (item.get("instance_name") or "").strip() or "未标注"
        schema = (item.get("schema_name") or "").strip() or "未标注"
        sql = _text(item.get("sql_template") or item.get("sql_digest")).lower().lstrip()
        verb = sql.split(" ", 1)[0].upper() if sql else "未知"
        verb = verb if verb in ("SELECT", "UPDATE", "INSERT", "DELETE") else "其他"
        by_instance[inst] = by_instance.get(inst, 0) + 1
        by_schema[schema] = by_schema.get(schema, 0) + 1
        by_type[verb] = by_type.get(verb, 0) + 1

    def cell(title: str, data: dict[str, int]) -> str:
        if not data:
            return f'<div class="mini"><div class="h">{escape(title)}</div><p class="empty">无数据</p></div>'
        top = sorted(data.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
        rows = "".join(
            f'<div class="bar"><div class="d" style="width:120px">{escape(k)}</div>'
            f'<div class="track"><div class="fill" style="width:{v / top[0][1] * 100:.0f}%;'
            f'background:var(--blue)">{v}</div></div></div>'
            for k, v in top
        )
        return f'<div class="mini"><div class="h">{escape(title)}</div>{rows}</div>'

    return (
        '<div class="mini-grid">'
        + cell("按实例", by_instance)
        + cell("按库", by_schema)
        + cell("按 SQL 类型", by_type)
        + "</div>"
    )


def _suggestion_blocks(items: list[Mapping[str, Any]]) -> str:
    """每条 TopN 给「证据 → 归因 → 可执行建议」；规则化建议，非 AI 生成。"""
    head = items[:SLOW_SQL_ATTRIBUTION_TOP_N]
    if not head:
        return '<p class="empty">本范围内没有需要建议的慢 SQL。</p>'
    out: list[str] = []
    for item in head:
        labels = list(item.get("attributions") or [])
        sql = escape(_text(item.get("sql_template") or item.get("sql_digest")))
        ev_parts: list[str] = []
        examined = _int(item.get("window_rows_examined", item.get("rows_examined")))
        sent = _int(item.get("window_rows_sent", item.get("rows_sent")))
        if examined or sent:
            ev_parts.append(f"扫描 / 返回 = {examined:,} / {sent:,}")
        for key, name in (
            ("no_index_used", "未用索引次数"),
            ("select_scan", "全表扫描次数"),
            ("sort_rows", "排序行数"),
            ("tmp_disk_tables", "磁盘临时表次数"),
        ):
            value = item.get(key)
            if value is not None:
                ev_parts.append(f"{name} = {_int(value):,}")
        evidence = "；".join(ev_parts) if ev_parts else "仅 SQL 文本，无采集信号（可能是 Doris 或老轮次）"
        tips: list[str] = []
        if any("索引" in x for x in labels):
            tips.append("核对 WHERE / JOIN 条件列是否有合适复合索引，注意最左前缀；用 EXPLAIN 确认 key 是否命中。")
        if LABEL_FULL_SCAN in labels:
            tips.append("确认能否增加过滤条件或覆盖索引，避免无 WHERE 的全表扫描。")
        if LABEL_HIGH_SCAN_RATIO in labels:
            tips.append("检查过滤条件选择性，减少扫描行数；考虑分页或限定时间范围。")
        if LABEL_LIKE_PREFIX in labels:
            tips.append("前导通配符 LIKE '%...%' 无法用 B-Tree 索引，考虑全文索引或倒排索引。")
        if LABEL_DEEP_PAGE in labels or LABEL_NO_LIMIT in labels:
            tips.append("深分页改为基于游标（keyset）的分页；无 LIMIT 的查询补充行数上限。")
        if LABEL_TEMP_SORT in labels:
            tips.append("检查 ORDER BY 字段是否有索引、能否避免磁盘临时表（tmp_table_size）。")
        if any("隐式" in x for x in labels):
            tips.append("避免对索引列使用函数或隐式类型转换，将计算移到常量侧；用 EXPLAIN 验证。")
        if not tips:
            tips.append("证据不足，先用 EXPLAIN FORMAT=JSON 查看 type / key / rows / Extra 再定优化方向。")
        tips_html = "".join(f"<li>{escape(t)}</li>" for t in tips)
        out.append(
            f'<div class="sugg"><div class="t">{sql[:160]}</div>'
            f'<div class="m">证据：{escape(evidence)}</div>'
            f'<div>{_tag_badges(labels)}</div>'
            f"<ul>{tips_html}</ul>"
            '<div class="disc">规则化建议基于只读快照推断，仅供参考；实施前请结合业务与执行计划评估，系统未执行任何变更。</div>'
            "</div>"
        )
    return "\n".join(out)


def render_special_report(
    *,
    project_name: str,
    project_slug: str,
    items: list[Mapping[str, Any]],
    range_label: str = "最近 30 天",
    generated_at: datetime | None = None,
) -> str:
    """装配自包含 HTML；调用方负责取数、鉴权与设置响应头。

    `items` 是 `dao/slow_sql_history.list_by_project()` 的 `items`（已按 max_ms
    降序、按 sql_digest 折叠）。所有动态文本一律 `escape`，SQL 全文进 `title`。
    """
    stamp = generated_at or datetime.now()
    attributed = attribute_entries(items)  # 每条带 attributions；不改入参
    total = len(attributed)
    severe = sum(1 for i in attributed if slow_query_tier(_number(i.get("max_ms"))) == KIND_SEVERE)
    notice = sum(1 for i in attributed if slow_query_tier(_number(i.get("max_ms"))) == KIND_NOTICE)
    worst = max((_number(i.get("max_ms")) for i in attributed), default=0.0)
    scanned = sum(_int(i.get("window_rows_examined", i.get("rows_examined"))) for i in attributed)

    head_rows = attributed[:DB_SLOW_SQL_TOP_N]
    rest_rows = attributed[DB_SLOW_SQL_TOP_N:]
    if total:
        table = (
            "<table><thead><tr><th>SQL 模板</th><th>归因</th><th>库</th><th>最慢</th>"
            "<th>平均</th><th>窗口次数</th><th>扫描 / 返回行</th><th>实例</th>"
            "</tr></thead><tbody>" + _table_rows(head_rows) + "</tbody></table>"
        )
        if rest_rows:
            table += (
                f"<details><summary>展开其余 {len(rest_rows)} 条</summary>"
                "<table><thead><tr><th>SQL 模板</th><th>归因</th><th>库</th><th>最慢</th>"
                "<th>平均</th><th>窗口次数</th><th>扫描 / 返回行</th><th>实例</th>"
                "</tr></thead><tbody>" + _table_rows(rest_rows) + "</tbody></table>"
                "</details>"
            )
    else:
        table = '<p class="empty">本范围内没有慢 SQL 记录。</p>'

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>慢 SQL 专项报告 - {escape(project_name)}</title>
<style>{_CSS}</style>
</head>
<body>
<div class="wrap">
  <div class="head">
    <div>
      <h1>慢 SQL 专项报告</h1>
      <div class="sub">{escape(project_name)} · 数据源：slow_sql_history（近期明细 + 历史归档）</div>
    </div>
    <div class="meta">
      <div>项目标识：<b>{escape(project_slug)}</b></div>
      <div>统计范围：<b>{escape(range_label)}</b></div>
      <div>生成时间：<b>{stamp.strftime('%Y-%m-%d %H:%M')}</b></div>
    </div>
  </div>

  <div class="grid">
    <div class="kpi"><div class="label">慢 SQL 模板数</div><div class="value blue">{total}</div><div class="desc">按 sql_digest 折叠后</div></div>
    <div class="kpi"><div class="label">红档 / 黄档</div><div class="value red">{severe} <span style="font-size:15px;color:var(--amber)">/ {notice}</span></div><div class="desc">分档来自 slow_sql_thresholds</div></div>
    <div class="kpi"><div class="label">最慢耗时</div><div class="value red">{_millis(worst)}</div><div class="desc">本范围内单次最慢</div></div>
    <div class="kpi"><div class="label">累计扫描行数</div><div class="value">{scanned:,}</div><div class="desc">窗口内扫描行数合计</div></div>
  </div>

  <h2>统计总览</h2>
  <div class="card"><div class="card-h">慢 SQL 模板分布<span class="tag">按实例 / 库 / SQL 类型 · 各取前 8</span></div>
    {_stat_grid(attributed)}
  </div>

  <h2>按天分布</h2>
  <div class="card"><div class="card-h">每日慢 SQL 模板数<span class="tag">最近 14 天有数据的日期</span></div>
    <div class="bars">{_day_bars(attributed)}</div>
  </div>

  <h2>归因分布</h2>
  <div class="card"><div class="card-h">按归因标签统计命中模板数<span class="tag">一条可多标签 · 证据不足标「其他」</span></div>
    <div class="bars">{_attribution_bars(attributed)}</div>
  </div>

  <h2>慢 SQL 明细</h2>
  <div class="card"><div class="card-h">按最慢耗时降序<span class="tag">红 &ge; 5s · 黄 &ge; 1s（阈值唯一来源 slow_sql_thresholds.py）</span></div>
    {table}
  </div>

  <h2>优化建议</h2>
  <div class="card"><div class="card-h">逐条诊断（规则化推断）<span class="tag">按最慢耗时 · 前 {SLOW_SQL_ATTRIBUTION_TOP_N} 条</span></div>
    {_suggestion_blocks(attributed)}
  </div>

  <div class="card"><div class="card-h">排查建议</div>
    <div class="note">
      <b>1. 优先处理红档与高频模板</b>：最慢耗时 &ge; 5s 或窗口次数异常集中的模板，
      应先确认是否缺少索引、是否对大字段做了 <code>LIKE '%...%'</code> 全表扫描。<br>
      <b>2. 关注按天突增</b>：单日条数明显高于此前的日期，通常对应新上线查询或批量任务，
      需结合发布记录排查。<br>
      <b>3. 口径说明</b>：MySQL 来自 <code>performance_schema</code>，只采集分析窗口
      （全局可配，默认近 7 天）内仍在执行的慢 SQL，存留行的次数/耗时仍为实例启动以来累计；
      Doris 来自 <code>__internal_schema.audit_log</code> 分析窗口（自然日对齐）；
      Doris 的 <code>sql_digest</code> 为空时按 <code>sql_hash</code> 分组，
      此时一行是「一条 SQL 原文」而非模板。<br>
      <b>4. 本报告为只读快照</b>：不执行任何变更语句，处置动作请在业务侧评估后另行实施。
    </div>
  </div>

  <footer>IIMS 慢 SQL 专项报告 · 自包含 HTML · 可离线打开与转发</footer>
</div>
</body>
</html>"""
