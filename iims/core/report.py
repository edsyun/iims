"""巡检报告：渲染与落盘自包含的 HTML 报告（唯一报告格式）。"""

from __future__ import annotations

from html import escape
from pathlib import Path

from .config import DB_DORIS_SLOW_SQL_LOOKBACK_DAYS, REPORTS_DIR
from .db_models import KIND_LABELS, DbInspectionReport
from .models import InspectionReport, app_of, system_of
from .slow_sql_format import (
    format_count,
    format_first_seen,
    format_millis,
    format_rows,
)

__all__ = ["render_html", "write_html_report"]

# 自包含内联样式：单文件离线可看（无外部字体/资源）。
# 说明：浏览器渲染为精致排版；Qt 内置富文本仅支持 CSS 子集（忽略 CSS 变量、
# flex/grid、渐变、阴影、圆角与伪元素），故关键结构用表格布局保证预览一致。
_HTML_STYLE = """
* { box-sizing: border-box; }
body {
  margin: 0; padding: 40px 18px 64px; background: #f1eee7; color: #1c2530;
  font-family: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Segoe UI", system-ui, -apple-system, sans-serif;
  font-size: 14px; line-height: 1.6; -webkit-font-smoothing: antialiased;
}
main {
  max-width: 1040px; margin: 0 auto; background: #ffffff;
  border: 1px solid #e4dfd4; border-radius: 10px; overflow: hidden;
  box-shadow: 0 22px 48px -26px rgba(27,36,48,.45);
}

/* —— 报头 —— */
.masthead { background: #1b2430; color: #f4f1e9; border-bottom: 3px solid #c2a15a; padding: 26px 40px 24px; }
.mast-grid { width: 100%; border-collapse: collapse; }
.mast-grid td { border: 0; padding: 0; vertical-align: middle; }
.mast-right { text-align: right; white-space: nowrap; }
.eyebrow { color: #c2a15a; font-size: 11px; letter-spacing: 2.6px; text-transform: uppercase; margin-bottom: 9px; }
.masthead h1 { margin: 0; color: #ffffff; font-size: 26px; font-weight: 700; letter-spacing: 1px; }
.mast-meta { margin-top: 9px; color: #9fb0c0; font-size: 13px; font-family: "SF Mono", Menlo, Consolas, monospace; }
.seal-box { display: inline-block; min-width: 96px; padding: 10px 18px; border: 1px solid #4a5563; border-radius: 8px; text-align: center; }
.seal-num { font-size: 24px; font-weight: 700; line-height: 1.1; font-family: "SF Mono", Menlo, Consolas, monospace; color: #ffffff; }
.seal-label { margin-top: 3px; font-size: 12px; letter-spacing: 1px; color: #9fb0c0; }
.seal-ok { border-color: #2f9e63; background: rgba(47,158,99,.12); }
.seal-ok .seal-num { color: #62dd9b; }
.seal-fail { border-color: #d04a44; background: rgba(208,74,68,.14); }
.seal-fail .seal-num { color: #ff847c; }
.seal-warn { border-color: #cda135; background: rgba(205,161,53,.14); }
.seal-warn .seal-num { color: #f0c65c; }

.body { padding: 26px 40px 40px; }

/* —— 元信息 —— */
.meta { width: 100%; border-collapse: collapse; margin: 0 0 4px; }
.meta td { padding: 8px 0; border-bottom: 1px dashed #e7e1d6; vertical-align: top; }
.meta td.k { width: 110px; color: #8b939c; font-size: 13px; }
.meta td.v { color: #1c2530; font-family: "SF Mono", Menlo, Consolas, monospace; font-size: 13px; }
.meta tr.stopped td { color: #8a6314; font-weight: 700; background: #fbf3df; }

/* —— 统计卡片（表格布局，Qt 预览同样并排） —— */
.stats { width: 100%; border-collapse: collapse; margin: 20px 0 6px; }
.stats td { width: 25%; padding: 0 6px; border: 0; vertical-align: top; }
.card { border: 1px solid #e4dfd4; border-top: 3px solid #cfc8b8; border-radius: 8px; background: #faf8f3; padding: 14px 16px; }
.card .num { font-size: 28px; font-weight: 700; line-height: 1.15; color: #1c2530; font-family: "SF Mono", Menlo, Consolas, monospace; }
.card .label { margin-top: 4px; font-size: 12px; letter-spacing: 1px; color: #8b939c; }
.card.ok { border-top-color: #1f7a4d; background: #f0f8f3; }
.card.ok .num { color: #1f7a4d; }
.card.fail { border-top-color: #b4232a; background: #fcf0ef; }
.card.fail .num { color: #b4232a; }
.card.warn { border-top-color: #a8761b; background: #fdf6e6; }
.card.warn .num { color: #a8761b; }

/* —— 分区标题 —— */
h2 { margin: 36px 0 14px; padding-left: 13px; border-left: 4px solid #1b2430; font-size: 17px; font-weight: 700; letter-spacing: 1px; color: #1c2530; }

/* —— 系统分组小标题（巡检明细按系统分组） —— */
.sys-title { margin: 24px 0 10px; padding-left: 11px; border-left: 3px solid #c2a15a; font-size: 15px; font-weight: 700; letter-spacing: .5px; color: #1b2430; }
.sys-title .sys-stats { margin-left: 10px; font-size: 12px; font-weight: 600; color: #8b939c; letter-spacing: .5px; }

/* —— 数据表格 —— */
.grid { width: 100%; border-collapse: collapse; font-size: 13.5px; }
.summary { width: auto; min-width: 320px; }
.grid th {
  background: #f7f3ea; color: #46505b; font-weight: 600; font-size: 12.5px; letter-spacing: .5px;
  text-align: left; padding: 10px 12px; border-bottom: 2px solid #1b2430; white-space: nowrap;
}
.grid td { padding: 10px 12px; border-bottom: 1px solid #ece7dd; vertical-align: top; color: #26303b; }
.grid tbody tr:nth-child(even) td { background: #fbf9f5; }
.grid tbody tr.row-fail td { background: #fcf1f0; }
.grid tbody tr.row-warn td { background: #fdf7e8; }
.row-ok td:first-child { border-left: 4px solid #1f7a4d; }
.row-fail td:first-child { border-left: 4px solid #b4232a; }
.row-warn td:first-child { border-left: 4px solid #a8761b; }
.grid tbody tr.row-total td { background: #f2efe7; font-weight: 700; color: #1b2430; border-top: 2px solid #1b2430; }
td.url { font-family: "SF Mono", Menlo, Consolas, monospace; font-size: 12.5px; color: #4b5560; word-break: break-all; }
td.mono { font-family: "SF Mono", Menlo, Consolas, monospace; }

/* —— 状态徽标 —— */
.badge { display: inline-block; padding: 2px 10px; border-radius: 20px; font-size: 12px; font-weight: 600; letter-spacing: .5px; white-space: nowrap; }
.badge-ok { background: #e4f4ea; color: #1f7a4d; }
.badge-fail { background: #fbe3e1; color: #b4232a; }
.badge-warn { background: #fbf0d3; color: #8a6314; }

/* —— 明细 / 空态 —— */
.detail { margin: 10px 0; padding: 14px 18px; background: #fcfaf6; border: 1px solid #ece7dd; border-left: 4px solid #b4232a; border-radius: 6px; }
.detail.warn-block { border-left-color: #a8761b; }
.detail h3 { margin: 0 0 8px; font-size: 14.5px; color: #1c2530; word-break: break-all; }
.detail ul { margin: 0; padding-left: 20px; }
.detail li { margin: 3px 0; color: #3a444f; }
.section-empty { margin: 10px 0; padding: 14px 18px; background: #f4f8f4; border: 1px dashed #cfe3d5; border-radius: 6px; color: #4b7d5f; }

/* —— 页脚 —— */
.footer { margin-top: 38px; padding-top: 16px; border-top: 1px solid #ece7dd; color: #9aa2ab; font-size: 12px; text-align: center; letter-spacing: .5px; }

/* —— 响应式 / 打印（浏览器生效，Qt 忽略） —— */
@media (max-width: 720px) {
  body { padding: 18px 0 40px; }
  main { border-radius: 0; border-left: 0; border-right: 0; }
  .masthead, .body { padding-left: 20px; padding-right: 20px; }
  .mast-right { text-align: left; }
  .seal-box { margin-top: 12px; }
}
@media print {
  body { background: #ffffff; padding: 0; }
  main { max-width: none; border: 0; box-shadow: none; }
  h2 { break-after: avoid; }
}
""".strip()


def _verdict_class(check) -> str:
    """行/徽标样式类：fail → fail；预警且正常 → warn；否则 ok。"""
    if not check.is_ok():
        return "fail"
    return "warn" if check.warning else "ok"


def _group_by_system(checks) -> list[tuple[str, list]]:
    """按系统归组巡检结果，保持各系统首次出现的顺序。

    系统名取自「系统名-应用名」（规则见 models.system_of），无法识别归入“未分组”。
    返回 [(系统名, [TargetCheck, ...]), ...]。
    """
    groups: dict[str, list] = {}
    for check in checks:
        groups.setdefault(system_of(check.target.name), []).append(check)
    return list(groups.items())


def _sys_counts(checks) -> tuple[int, int, int, int]:
    """返回某系统汇总值：(目标数, 正常, 异常, 证书预警)。"""
    total = len(checks)
    ok = sum(1 for c in checks if c.is_ok())
    warn = sum(1 for c in checks if c.warning and c.is_ok())
    return total, ok, total - ok, warn


def _db_group_by_system(checks) -> list[tuple[str, list]]:
    """按系统归组数据库巡检结果，保持各系统首次出现的顺序。"""
    groups: dict[str, list] = {}
    for check in checks:
        groups.setdefault(system_of(check.instance.name), []).append(check)
    return list(groups.items())


def _db_sys_counts(checks) -> tuple[int, int, int, int]:
    """返回某系统数据库汇总值：(实例数, 正常, 异常, 容量预警)。"""
    total = len(checks)
    ok = sum(1 for c in checks if c.is_ok())
    warn = sum(1 for c in checks if c.has_warning())
    return total, ok, total - ok, warn


def _db_row_class(check) -> str:
    """数据库行样式类：fail → fail；有容量预警 → warn；否则 ok。"""
    if not check.is_ok():
        return "fail"
    return "warn" if check.has_warning() else "ok"


def _db_kind_label(kind: str) -> str:
    """数据库类型的中文展示名，未知类型原样返回。"""
    return KIND_LABELS.get(kind, kind)


def _db_metrics_text(check) -> str:
    """把 metrics 紧凑拼接为「指标 值 · 指标 值」，无指标时以 '-' 占位。"""
    if not check.metrics:
        return "-"
    return " · ".join(f"{name} {value}" for name, value in check.metrics.items())


def _db_notes(check) -> list[str]:
    """说明列内容：容量预警始终保留，异常时追加 messages。"""
    notes = list(check.warnings)
    if not check.is_ok():
        notes.extend(check.messages)
    return notes


def _db_has_slow_sql(checks) -> bool:
    """本轮是否存在可展示的慢 SQL 明细。"""
    return any(
        getattr(check, "slow_queries", None) for check in checks
    )


def render_html(
    report: InspectionReport, db_report: DbInspectionReport | None = None
) -> str:
    """把巡检结果渲染为自包含的中文 HTML（内联 CSS，可直接离线查看/发送）。"""
    esc = escape
    total = report.total()
    ok_count = report.ok_count()
    fail_count = report.fail_count()
    warn_count = report.warn_count()
    started_local = report.started_at.astimezone()

    parts: list[str] = []
    parts.append("<!DOCTYPE html>")
    parts.append('<html lang="zh-CN">')
    parts.append("<head>")
    parts.append('<meta charset="utf-8">')
    parts.append('<meta name="viewport" content="width=device-width, initial-scale=1">')
    parts.append(f"<title>IIMS 智能巡检管理系统报告 - {started_local:%Y-%m-%d}</title>")
    parts.append(f"<style>{_HTML_STYLE}</style>")
    parts.append("</head>")
    parts.append("<body>")
    parts.append("<main>")

    # —— 报头 ——
    if fail_count:
        seal_cls = "seal-fail"
    elif warn_count:
        seal_cls = "seal-warn"
    else:
        seal_cls = "seal-ok"
    parts.append('<section class="masthead">')
    parts.append('<table class="mast-grid"><tr>')
    parts.append("<td>")
    parts.append('<div class="eyebrow">Daily HTTPS Inspection</div>')
    parts.append("<h1>IIMS 智能巡检管理系统报告</h1>")
    parts.append(
        f'<div class="mast-meta">{started_local:%Y-%m-%d} · 巡检开始 '
        f"{started_local:%H:%M:%S}</div>"
    )
    parts.append("</td>")
    parts.append('<td class="mast-right">')
    parts.append(
        f'<span class="seal-box {seal_cls}">'
        f'<span class="seal-num">{total}</span>'
        f'<span class="seal-label">目标数</span></span>'
    )
    parts.append("</td>")
    parts.append("</tr></table>")
    parts.append("</section>")

    parts.append('<div class="body">')

    # —— 元信息 ——
    parts.append('<table class="meta"><tbody>')
    parts.append(
        f'<tr><td class="k">巡检开始时间</td>'
        f'<td class="v">{started_local:%Y-%m-%d %H:%M:%S}</td></tr>'
    )
    if report.finished_at is not None:
        finished_local = report.finished_at.astimezone()
        parts.append(
            f'<tr><td class="k">巡检结束时间</td>'
            f'<td class="v">{finished_local:%Y-%m-%d %H:%M:%S}</td></tr>'
        )
    else:
        parts.append('<tr><td class="k">巡检结束时间</td><td class="v">-</td></tr>')
    parts.append(f'<tr><td class="k">目标数</td><td class="v">{total}</td></tr>')
    if report.stopped:
        parts.append(
            '<tr class="stopped"><td class="k">巡检状态</td>'
            "<td class=\"v\">已手动停止（仅完成部分目标）</td></tr>"
        )
    parts.append("</tbody></table>")

    # —— 汇总卡片 ——
    parts.append('<table class="stats"><tr>')
    for label, num, cls in (
        ("目标数", total, ""),
        ("正常", ok_count, "ok"),
        ("异常", fail_count, "fail"),
        ("证书预警", warn_count, "warn"),
    ):
        card_cls = f"card {cls}".strip()
        parts.append(
            f'<td><div class="{card_cls}"><div class="num">{num}</div>'
            f'<div class="label">{label}</div></div></td>'
        )
    parts.append("</tr></table>")

    # —— 汇总表格 ——
    parts.append("<h2>汇总表格</h2>")
    parts.append(
        '<table class="grid summary"><thead><tr><th>状态</th><th>数量</th></tr></thead><tbody>'
    )
    parts.append(f"<tr><td>正常</td><td>{ok_count}</td></tr>")
    parts.append(f"<tr><td>异常</td><td>{fail_count}</td></tr>")
    parts.append(f"<tr><td>证书预警</td><td>{warn_count}</td></tr>")
    parts.append("</tbody></table>")

    # —— 各系统汇总（按系统给出目标数/正常/异常/预警） ——
    grouped = _group_by_system(report.checks)
    parts.append("<h2>各系统汇总</h2>")
    if grouped:
        parts.append(
            '<table class="grid summary"><thead><tr>'
            "<th>系统</th><th>目标数</th><th>正常</th><th>异常</th><th>证书预警</th>"
            "</tr></thead><tbody>"
        )
        for system, sys_checks in grouped:
            sys_total, sys_ok, sys_fail, sys_warn = _sys_counts(sys_checks)
            if sys_fail:
                row_cls = "row-fail"
            elif sys_warn:
                row_cls = "row-warn"
            else:
                row_cls = "row-ok"
            parts.append(
                f'<tr class="{row_cls}"><td>{esc(system)}</td>'
                f"<td>{sys_total}</td><td>{sys_ok}</td>"
                f"<td>{sys_fail}</td><td>{sys_warn}</td></tr>"
            )
        if len(grouped) > 1:
            all_total, all_ok, all_fail, all_warn = _sys_counts(report.checks)
            parts.append(
                '<tr class="row-total"><td>合计</td>'
                f"<td>{all_total}</td><td>{all_ok}</td>"
                f"<td>{all_fail}</td><td>{all_warn}</td></tr>"
            )
        parts.append("</tbody></table>")
    else:
        parts.append('<p class="section-empty">本次巡检无可展示的目标。</p>')

    # —— 巡检明细（按系统分组，每组附汇总值） ——
    parts.append("<h2>巡检明细</h2>")
    if not grouped:
        parts.append('<p class="section-empty">本次巡检无可展示的目标。</p>')
    for system, sys_checks in grouped:
        sys_total, sys_ok, sys_fail, sys_warn = _sys_counts(sys_checks)
        parts.append(
            f'<h3 class="sys-title">{esc(system)}'
            f'<span class="sys-stats">共 {sys_total} 项 · 正常 {sys_ok} · '
            f"异常 {sys_fail} · 预警 {sys_warn}</span></h3>"
        )
        parts.append(
            '<table class="grid"><thead><tr>'
            "<th>应用</th><th>URL</th><th>结论</th><th>状态码</th>"
            "<th>耗时(ms)</th><th>DNS</th><th>证书到期</th><th>说明</th>"
            "</tr></thead><tbody>"
        )
        for check in sys_checks:
            cls = _verdict_class(check)
            conclusion = "正常" if check.is_ok() else "异常"
            status = str(check.http_status) if check.http_status is not None else "-"
            elapsed = f"{check.elapsed_ms:.0f}" if check.elapsed_ms is not None else "-"
            dns = "正常" if check.dns_ok else "失败"
            cert = esc(check.cert_not_after) if check.cert_not_after else "-"
            note = "<br>".join(esc(m) for m in check.messages) or "-"
            parts.append(f'<tr class="row-{cls}">')
            parts.append(f"<td>{esc(app_of(check.target.name))}</td>")
            parts.append(f'<td class="url">{esc(check.target.url)}</td>')
            parts.append(f'<td><span class="badge badge-{cls}">{conclusion}</span></td>')
            parts.append(
                f"<td>{status}</td><td>{elapsed}</td><td>{dns}</td><td>{cert}</td><td>{note}</td>"
            )
            parts.append("</tr>")
        parts.append("</tbody></table>")

    # —— 异常详情 ——
    parts.append("<h2>异常详情</h2>")
    failed = [c for c in report.checks if not c.is_ok()]
    if failed:
        for check in failed:
            parts.append('<div class="detail">')
            parts.append(
                f"<h3>{esc(app_of(check.target.name))}（{esc(check.target.url)}）</h3>"
            )
            parts.append("<ul>")
            if check.messages:
                for message in check.messages:
                    parts.append(f"<li>{esc(message)}</li>")
            else:
                parts.append("<li>无详细信息</li>")
            parts.append("</ul></div>")
    else:
        parts.append('<p class="section-empty">本次巡检无异常项。</p>')

    # —— 证书预警 ——
    parts.append("<h2>证书预警</h2>")
    warned = [c for c in report.checks if c.warning]
    if warned:
        for check in warned:
            parts.append('<div class="detail warn-block">')
            parts.append(
                f"<h3>{esc(app_of(check.target.name))}（{esc(check.target.url)}）</h3>"
            )
            parts.append("<ul>")
            cert_date = esc(check.cert_not_after) if check.cert_not_after else "-"
            parts.append(f"<li>证书到期日期：{cert_date}</li>")
            if check.cert_days_left is not None:
                parts.append(f"<li>剩余天数：{int(check.cert_days_left)} 天</li>")
            else:
                parts.append("<li>剩余天数：-</li>")
            parts.append("</ul></div>")
    else:
        parts.append('<p class="section-empty">无证书临期预警。</p>')

    # —— 数据库巡检（可选分区：与 HTTP 部分独立汇总） ——
    db_checks = db_report.checks if db_report is not None else []
    if db_checks:
        db_grouped = _db_group_by_system(db_checks)
        parts.append("<h2>数据库巡检</h2>")
        parts.append(
            '<table class="grid summary"><thead><tr>'
            "<th>系统</th><th>实例数</th><th>正常</th><th>异常</th><th>容量预警</th>"
            "</tr></thead><tbody>"
        )
        for system, sys_checks in db_grouped:
            sys_total, sys_ok, sys_fail, sys_warn = _db_sys_counts(sys_checks)
            if sys_fail:
                row_cls = "row-fail"
            elif sys_warn:
                row_cls = "row-warn"
            else:
                row_cls = "row-ok"
            parts.append(
                f'<tr class="{row_cls}"><td>{esc(system)}</td>'
                f"<td>{sys_total}</td><td>{sys_ok}</td>"
                f"<td>{sys_fail}</td><td>{sys_warn}</td></tr>"
            )
        if len(db_grouped) > 1:
            db_total, db_ok, db_fail, db_warn = _db_sys_counts(db_checks)
            parts.append(
                '<tr class="row-total"><td>合计</td>'
                f"<td>{db_total}</td><td>{db_ok}</td>"
                f"<td>{db_fail}</td><td>{db_warn}</td></tr>"
            )
        parts.append("</tbody></table>")
        for system, sys_checks in db_grouped:
            sys_total, sys_ok, sys_fail, sys_warn = _db_sys_counts(sys_checks)
            parts.append(
                f'<h3 class="sys-title">{esc(system)}'
                f'<span class="sys-stats">共 {sys_total} 实例 · 正常 {sys_ok} · '
                f"异常 {sys_fail} · 容量预警 {sys_warn}</span></h3>"
            )
            parts.append(
                '<table class="grid"><thead><tr>'
                "<th>实例</th><th>类型</th><th>版本</th><th>结论</th>"
                "<th>耗时(ms)</th><th>关键指标</th><th>说明</th>"
                "</tr></thead><tbody>"
            )
            for check in sys_checks:
                cls = _db_row_class(check)
                conclusion = "正常" if check.is_ok() else "异常"
                version = esc(check.version) if check.version else "-"
                elapsed = (
                    f"{check.elapsed_ms:.0f}" if check.elapsed_ms is not None else "-"
                )
                metrics = esc(_db_metrics_text(check))
                notes = _db_notes(check)
                note = "<br>".join(esc(n) for n in notes) if notes else "-"
                parts.append(f'<tr class="row-{cls}">')
                parts.append(f"<td>{esc(app_of(check.instance.name))}</td>")
                parts.append(f"<td>{esc(_db_kind_label(check.instance.kind))}</td>")
                parts.append(f"<td>{version}</td>")
                parts.append(
                    f'<td><span class="badge badge-{cls}">{conclusion}</span></td>'
                )
                parts.append(
                    f"<td>{elapsed}</td><td>{metrics}</td><td>{note}</td>"
                )
                parts.append("</tr>")
            parts.append("</tbody></table>")

        # 资源指标口径说明：避免把「数据库自带口径」误读成主机级指标
        parts.append(
            '<p class="section-empty">资源指标说明：磁盘/内存/CPU 一律取数据库自带口径'
            "——Doris 来自 SHOW BACKENDS（BE 数据盘余量与 BE 进程内存，非整机）；"
            "Redis 的内存为 used_memory、CPU 为累计秒数（非占用率）；"
            "MySQL 只能给出缓冲池占用率。主机级 CPU/内存/磁盘需 OS 侧采集，"
            "本报告不提供；未列出的指标即表示该数据库拿不到。</p>"
        )

        # —— 慢 SQL TopN 明细（按实例分块；仅当采集到明细时渲染） ——
        if _db_has_slow_sql(db_checks):
            parts.append("<h3>慢 SQL TopN</h3>")
            parts.append(
                '<p class="section-empty">数据源：MySQL 取 performance_schema 累计快照'
                "（自实例启动以来）；Doris 取 __internal_schema.audit_log 近 "
                f"{DB_DORIS_SLOW_SQL_LOOKBACK_DAYS} 天（需开启审计日志）。"
                "SQL 已归一为模板（不含参数值）；「-」表示该数据库不提供该项指标。</p>"
            )
            for system, sys_checks in db_grouped:
                for check in sys_checks:
                    entries = getattr(check, "slow_queries", None) or []
                    if not entries:
                        continue
                    parts.append(
                        f'<h4 class="sys-title">'
                        f"{esc(app_of(check.instance.name))}</h4>"
                    )
                    parts.append(
                        '<table class="grid"><thead><tr>'
                        "<th>SQL 模板</th><th>库</th><th>执行次数</th>"
                        "<th>平均耗时</th><th>最大耗时</th>"
                        "<th>扫描行数</th><th>返回行数</th>"
                        "<th>首次出现</th><th>最近出现</th>"
                        "</tr></thead><tbody>"
                    )
                    for entry in entries:
                        parts.append('<tr class="row-warn">')
                        parts.append(f"<td>{esc(entry.sql_template)}</td>")
                        parts.append(f"<td>{esc(entry.schema) or '-'}</td>")
                        parts.append(f"<td>{esc(format_count(entry.count))}</td>")
                        parts.append(
                            f"<td>{esc(format_millis(entry.avg_ms))}</td>"
                        )
                        parts.append(
                            f"<td>{esc(format_millis(entry.max_ms))}</td>"
                        )
                        parts.append(f"<td>{esc(format_rows(entry.rows_examined))}</td>")
                        parts.append(f"<td>{esc(format_rows(entry.rows_sent))}</td>")
                        parts.append(
                            f"<td>{esc(format_first_seen(entry.first_seen))}</td>"
                        )
                        parts.append(
                            f"<td>{esc(format_first_seen(entry.last_seen))}</td>"
                        )
                        parts.append("</tr>")
                    parts.append("</tbody></table>")

    # —— 页脚 ——
    parts.append(
        f'<footer class="footer">巡检报告 · {started_local:%Y-%m-%d %H:%M} · '
        f"共 {total} 个目标 · 正常 {ok_count} · 异常 {fail_count} · 预警 {warn_count}"
        "</footer>"
    )

    parts.append("</div>")
    parts.append("</main>")
    parts.append("</body>")
    parts.append("</html>")
    return "\n".join(parts)


def write_html_report(
    report: InspectionReport,
    db_report: DbInspectionReport | None = None,
    reports_dir: Path | str | None = None,
) -> Path:
    """把 HTML 报告写入 reports_dir（缺省 REPORTS_DIR），文件名 YYYY-MM-DD.html。

    目录自动 makedirs(parents=True, exist_ok=True)；文件名为
    report.started_at.astimezone() 的本地日期，故当天重跑即覆盖；UTF-8 写入并
    返回 Path。目录创建失败抛 OSError（交由 UI 层提示）。
    """
    if reports_dir is None:
        reports_dir = Path(REPORTS_DIR)
    else:
        reports_dir = Path(reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    local_date = report.started_at.astimezone()
    path = reports_dir / f"{local_date:%Y-%m-%d}.html"
    path.write_text(render_html(report, db_report), encoding="utf-8")
    return path
