"""巡检报告：渲染与落盘自包含的 HTML 报告（唯一报告格式）。"""

from __future__ import annotations

import re
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any

from iims_server import version_string

from .config import REPORTS_DIR
from .db_models import KIND_LABELS, DbInspectionReport
from .host_overview import overview_row, sort_rows
from .host_thresholds import (
    KIND_BAD,
    KIND_UNKNOWN,
    KIND_WATCH,
    HostVerdict,
    host_verdict,
    parse_partition_lines,
)
from .models import InspectionReport, app_of, system_of
from .table_stats_format import (
    format_mb as _format_mb,
    format_table_rows as _table_rows_text,
    total_bytes as _total_bytes,
)
from .slow_sql_format import (
    format_millis,
    slow_sql_unavailable_note,
)
from .trend_chart import render_trend_section as _render_trend_chart

__all__ = [
    "render_html",
    "write_html_report",
    "report_filename",
    "report_date_of",
    "safe_name_component",
    "HOST_TREND_METRICS",
]

#: 文件名里不能出现的字符（Windows 禁用集合 + 路径分隔符）
_UNSAFE_FILENAME_CHARS = '<>:"/\\|?*'
#: 项目名在文件名里的最大长度（给「_日期.html」留余量，也避开各平台路径长度上限）
MAX_NAME_COMPONENT = 60
#: 报告文件名里的日期段：必须是零填充的 YYYY-MM-DD（我们自己只写这种）
_DATE_TEXT_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def safe_name_component(text: str) -> str:
    """把项目名转成可安全用作文件名片段的字符串。

    把 Windows 禁用字符（`<>:"/\\|?*`）与控制字符替换为下划线，压缩空白，
    去掉首尾空白与结尾的点，并限制长度。结果为空时返回空串（调用方回退成不带项目名的文件名）。

    注意：中文等普通字符原样保留（各平台文件系统都支持 UTF-8 名称），只清洗真正危险的字符。
    """
    cleaned = "".join(
        "_" if (char in _UNSAFE_FILENAME_CHARS or ord(char) < 32) else char
        for char in (text or "")
    )
    cleaned = " ".join(cleaned.split())      # 压缩空白（含换行/制表符）
    cleaned = cleaned.strip().strip(".").strip()
    return cleaned[:MAX_NAME_COMPONENT].strip()


def report_filename(started_at: datetime, project_name: str = "") -> str:
    """报告文件名：有项目名时为 ``<项目名>_<YYYY-MM-DD>.html``，否则 ``<YYYY-MM-DD>.html``。

    日期取本地时区的自然日（与「同日重跑覆盖同一份报告」的语义一致）。
    不带项目名的分支用于旧布局 / 未选项目 / CLI 显式指定输出目录的场景，保持向后兼容。
    """
    date = f"{started_at.astimezone():%Y-%m-%d}"
    label = safe_name_component(project_name)
    return f"{label}_{date}.html" if label else f"{date}.html"


def report_date_of(filename: str | Path) -> datetime | None:
    """从报告文件名解析日期；解析不出来返回 None（调用方忽略该文件）。

    同时支持两种命名：
    - 新：``<项目名>_<YYYY-MM-DD>.html``（取最后一个 ``_`` 之后的部分）
    - 旧：``<YYYY-MM-DD>.html``
    """
    stem = Path(filename).stem
    if _is_report_date(stem):
        return datetime.strptime(stem, "%Y-%m-%d")
    _prefix, sep, tail = stem.rpartition("_")
    if sep and _is_report_date(tail):
        return datetime.strptime(tail, "%Y-%m-%d")
    return None


def _is_report_date(text: str) -> bool:
    """是否是本工具写出的日期段（零填充 YYYY-MM-DD 且真实存在）。

    刻意比 `strptime` 更严：`2026-9-14` 这类非零填充写法会被忽略，
    避免把 `backup_2026-1-1.html` 之类的无关文件当成本工具的报告列出来。
    """
    if not _DATE_TEXT_RE.fullmatch(text):
        return False
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return False
    return True

# 自包含内联样式：单文件离线可看（无外部字体/资源）。
# 说明：浏览器渲染为精致排版；Qt 内置富文本仅支持 CSS 子集（忽略 CSS 变量、
# flex/grid、渐变、阴影、圆角与伪元素），故关键结构用表格布局保证预览一致。
_HTML_STYLE = """
:root {
  --r-page-bg: #ffffff;
  --r-panel: #ffffff;
  --r-sheet: #ffffff;
  --r-panel-2: #f8f9fa;
  --r-panel-3: #f1f3f5;
  --r-masthead-bg: #1a4d8f;
  --r-masthead-fg: #ffffff;
  --r-masthead-meta: #c9d6e8;
  --r-accent: #1a4d8f;
  --r-accent-2: #1a4d8f;
  --r-ink: #1a1d20;
  --r-ink-soft: #4a5158;
  --r-ink-mute: #868d94;
  --r-ink-faint: #b4bac0;
  --r-border: #e3e6e8;
  --r-border-strong: #d0d4d8;
  --r-zebra: #f8f9fa;
  --r-ok: #1a7a3e;
  --r-ok-bg: #e8f5ec;
  --r-ok-border: #1a7a3e;
  --r-fail: #c4281e;
  --r-fail-bg: #fcebe9;
  --r-fail-deep: #a3261d;
  --r-warn: #9a6b0f;
  --r-warn-bg: #fdf5e3;
  --r-cyan: #0f766e;
  --r-shadow: rgba(27,36,48,.15);
}
html[data-theme="dark"] {
  --r-page-bg: #0d1117;
  --r-panel: #0d1117;
  --r-sheet: #161b22;
  --r-panel-2: #161b22;
  --r-panel-3: #21262d;
  --r-masthead-bg: #161b22;
  --r-masthead-fg: #e6edf3;
  --r-masthead-meta: #8b949e;
  --r-accent: #d29922;
  --r-accent-2: #d29922;
  --r-ink: #e6edf3;
  --r-ink-soft: #c9d1d9;
  --r-ink-mute: #8b949e;
  --r-ink-faint: #6e7681;
  --r-border: #30363d;
  --r-border-strong: #484f58;
  --r-zebra: #161b22;
  --r-ok: #3fb950;
  --r-ok-bg: rgba(63,185,80,.12);
  --r-ok-border: #238636;
  --r-fail: #f85149;
  --r-fail-bg: rgba(248,81,73,.12);
  --r-fail-deep: #f85149;
  --r-warn: #d29922;
  --r-warn-bg: rgba(210,153,34,.12);
  --r-cyan: #39c5cf;
  --r-shadow: rgba(0,0,0,.5);
}

* { box-sizing: border-box; }
body {
  /* 全宽布局（2026-12-09）：大屏充分利用宽度，左右用弹性边距，窄屏自动收紧。 */
  margin: 0; padding: 32px clamp(16px, 3.2vw, 56px) 60px; background: var(--r-page-bg); color: var(--r-ink);
  font-family: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Segoe UI", system-ui, -apple-system, sans-serif;
  font-size: 14px; line-height: 1.6; -webkit-font-smoothing: antialiased;
}
main {
  max-width: none; width: 100%; margin: 0 auto; background: var(--r-sheet);
  border: 1px solid var(--r-border); border-radius: 10px; overflow: hidden;
  box-shadow: 0 22px 48px -26px var(--r-shadow);
}

/* —— 报头 —— */
.masthead { background: var(--r-masthead-bg); color: var(--r-masthead-fg); border-bottom: 3px solid var(--r-accent); padding: 26px 40px 24px; }
.eyebrow { color: var(--r-accent); font-size: 11px; letter-spacing: 2.6px; text-transform: uppercase; margin-bottom: 9px; }
.masthead h1 { margin: 0; color: var(--r-masthead-fg); font-size: 26px; font-weight: 700; letter-spacing: 1px; }
.mast-meta { margin-top: 9px; color: var(--r-masthead-meta); font-size: 13px; font-family: "SF Mono", Menlo, Consolas, monospace; }

.body { padding: 26px 40px 40px; }

/* —— 元信息 —— */
.meta { width: 100%; border-collapse: collapse; margin: 0 0 4px; }
.meta td { padding: 8px 0; border-bottom: 1px dashed var(--r-border); vertical-align: top; }
.meta td.k { width: 110px; color: var(--r-ink-mute); font-size: 13px; }
.meta td.v { color: var(--r-ink); font-family: "SF Mono", Menlo, Consolas, monospace; font-size: 13px; }
.meta tr.stopped td { color: var(--r-warn); font-weight: 700; background: var(--r-warn-bg); }

/* —— 分区标题 —— */
h2 { margin: 36px 0 14px; padding-left: 13px; border-left: 4px solid var(--r-ink); font-size: 18px; font-weight: 700; letter-spacing: 1px; color: var(--r-ink); }

/* —— 分区之间的细分割线（顶部概览区与下文明细区之间） —— */
.section-divider { border: none; height: 1px; background: var(--r-border); margin: 24px 0; }

/* —— 系统分组小标题（巡检明细按系统分组） —— */
.sys-title { margin: 24px 0 10px; padding-left: 11px; border-left: 3px solid var(--r-accent-2); font-size: 16px; font-weight: 700; letter-spacing: .5px; color: var(--r-ink); }
.sys-title .sys-stats { margin-left: 10px; font-size: 12px; font-weight: 600; color: var(--r-ink-mute); letter-spacing: .5px; }

/* —— 数据表格 —— */
.grid { width: 100%; border-collapse: collapse; font-size: 13.5px; }
.summary { width: auto; min-width: 320px; }
.grid th {
  background: var(--r-panel-2); color: var(--r-ink-soft); font-weight: 600; font-size: 12.5px; letter-spacing: .5px;
  text-align: left; padding: 10px 12px; border-bottom: 2px solid var(--r-ink); white-space: nowrap;
}
.grid td { padding: 10px 12px; border-bottom: 1px solid var(--r-border); vertical-align: top; color: var(--r-ink); }
.grid tbody tr:nth-child(even) td { background: var(--r-zebra); }
.grid tbody tr.row-fail td { background: var(--r-fail-bg); }
.grid tbody tr.row-warn td { background: var(--r-warn-bg); }
.row-ok td:first-child { border-left: 4px solid var(--r-ok); }
.row-fail td:first-child { border-left: 4px solid var(--r-fail); }
.row-warn td:first-child { border-left: 4px solid var(--r-warn); }
.grid tbody tr.row-total td { background: var(--r-panel-3); font-weight: 700; color: var(--r-ink); border-top: 2px solid var(--r-ink); }
td.url { font-family: "SF Mono", Menlo, Consolas, monospace; font-size: 12.5px; color: var(--r-ink-soft); word-break: break-all; }
td.mono { font-family: "SF Mono", Menlo, Consolas, monospace; }

/* —— 状态徽标 —— */
.badge { display: inline-block; padding: 2px 10px; border-radius: 20px; font-size: 12px; font-weight: 600; letter-spacing: .5px; white-space: nowrap; }
.badge-ok { background: var(--r-ok-bg); color: var(--r-ok); }
.badge-fail { background: var(--r-fail-bg); color: var(--r-fail); }
.badge-warn { background: var(--r-warn-bg); color: var(--r-warn); }
/* 慢 SQL 单独徽标：与容量预警不同的色调（更偏橙红），让"有慢 SQL"这件事在卡头就被看见——
   容量预警"容量"语义，慢 SQL 是"性能"语义，混在一起会让运维找不到问题入口。 */
.badge-slow { background: var(--r-fail-bg); color: var(--r-fail-deep); }
/* 多个徽标并排：第二个开始要左间距，避免挤成一团 */
.db-head .badge + .badge { margin-left: 6px; }

/* —— 卡片（主机 / 数据库共用同一套骨架，选择器并列，不复制规则） ——
   主机卡片为什么不做宽表：14 个指标 + 主机/环境/结论共 17 列，实测 1670px，而正文只有
   960px 且 `main{overflow:hidden}` 会把右半边**直接裁掉**；多行清单还会把单行撑到 900px 以上。
   数据库卡片同理：7 列表格里「关键指标」一栏要塞 8~12 个指标，挤成一段没结构的散文。
   卡片把宽度锁在容器内（`table-layout: fixed` 的 14% + 36% 两列组），长清单/长文本在渲染层
   就折行或独占整行，行高因此**有界**。 */
.host-cards, .db-cards { margin: 0 0 6px; }
.host-card, .db-card {
  border: 1px solid var(--r-border); border-left: 4px solid var(--r-border-strong); border-radius: 10px;
  background: var(--r-panel-2); padding: 12px 16px 8px; margin: 0 0 12px;
}
.host-card.host-ok, .db-card.db-ok { border-left-color: var(--r-ok); }
.host-card.host-warn, .db-card.db-warn { border-left-color: var(--r-warn); background: var(--r-warn-bg); }
.host-card.host-fail, .db-card.db-fail { border-left-color: var(--r-fail); background: var(--r-fail-bg); }
.host-head, .db-head { padding-bottom: 8px; margin-bottom: 6px; border-bottom: 1px solid var(--r-border); }
.host-ip, .db-name { margin-right: 12px; font-family: "SF Mono", Menlo, Consolas, monospace; font-size: 15px; font-weight: 700; color: var(--r-ink); }
.host-env, .db-kind, .db-version, .db-elapsed { margin-right: 10px; font-size: 12.5px; color: var(--r-ink-mute); }
/* 容量命中说明：直接写清"为什么是预警"（结论仍是现算，不落库） */
.host-note { margin: 6px 0 8px; font-size: 12.5px; color: var(--r-warn); }
.host-card.host-fail .host-note { color: var(--r-fail); }
/* 数据库卡片的说明区（容量预警 / 异常原因，逐条列出） */
.db-notes { margin: 8px 0 0; padding-left: 20px; font-size: 12.5px; color: var(--r-ink-soft); }
.db-notes li { margin: 3px 0; }
.host-metrics, .db-metrics { width: 100%; table-layout: fixed; border-collapse: collapse; }
.host-metrics th, .db-metrics th {
  width: 14%; padding: 5px 8px 5px 0; border: 0; text-align: left; vertical-align: top;
  font-size: 12.5px; font-weight: 600; letter-spacing: .5px; color: var(--r-ink-mute); white-space: nowrap;
}
.host-metrics td, .db-metrics td {
  width: 36%; padding: 5px 14px 5px 0; border: 0; vertical-align: top;
  font-size: 13px; color: var(--r-ink); word-break: break-word;
}
.host-metrics tr.hm-wide td, .db-metrics tr.dm-wide td { width: 86%; }
/* 宽行的标签仍只占 14%：长标签（如「慢查询5分钟增量」）必须允许换行，否则会压进值那一列 */
.host-metrics tr.hm-wide th, .db-metrics tr.dm-wide th { white-space: normal; }
.host-metrics .hm-more { color: var(--r-ink-mute); font-size: 12px; }
.host-metrics .hm-empty, .db-metrics .dm-empty { color: var(--r-ink-faint); }

/* —— 主机资源监控一览表（8 列宽表，``_host_overview_block``）——
   合并类型+环境、CPU+RAM+DISK 为规格，合计约 944px（与 _HOST_OVERVIEW_COL_WIDTHS 等宽）；
   行装配与上色走 ``host_overview`` / ``host_thresholds.metric_level``，
   与监控页同一套 class（cell-bad / cell-watch / cell-na / cell-none）。 */
.ho-block { margin: 6px 8px 22px; }
.ho-title {
  margin: 18px 0 4px; padding-left: 11px; border-left: 3px solid var(--r-accent-2);
  font-size: 16px; font-weight: 700; letter-spacing: .5px; color: var(--r-ink);
}
.ho-title .ho-permalink {
  margin-left: 8px; font-size: 12px; font-weight: 400; color: var(--r-accent);
  text-decoration: none; letter-spacing: 0;
}
.ho-title .ho-meta { margin-left: 10px; font-size: 12px; font-weight: 600; color: var(--r-ink-mute); letter-spacing: .5px; }
.ho-hint { margin: 0 0 8px; color: var(--r-ink-mute); font-size: 12px; letter-spacing: .5px; }
.ho-scroll {
  overflow-x: auto; overflow-y: hidden; -webkit-overflow-scrolling: touch;
  border: 1px solid var(--r-border); border-radius: 8px; background: var(--r-panel);
  scrollbar-width: thin;
}
.ho-scroll:focus-visible { outline: 2px solid var(--r-accent); outline-offset: 1px; }
.ho-table {
  width: 100%; min-width: 944px; table-layout: fixed;
  border-collapse: collapse; font-size: 13px;
}
.ho-table thead th {
  position: static; background: var(--r-panel-2); color: var(--r-ink-soft);
  font-weight: 600; font-size: 12.5px; letter-spacing: .5px;
  text-align: left; vertical-align: bottom;
  padding: 10px 10px; border-bottom: 2px solid var(--r-ink); white-space: nowrap;
}
.ho-table thead th .ho-th-sub {
  display: block; margin-top: 2px;
  font-size: 11px; font-weight: 400; color: var(--r-ink-mute); letter-spacing: 0;
  /* 只在 / 处换行：「根分区」不许被拆成「根」+「分区」 */
  word-break: keep-all;
  /* 规格列收窄后副标签会超宽：允许换行，别顶到邻列 */
  white-space: normal;
}
.ho-table tbody td {
  padding: 9px 10px; border-bottom: 1px solid var(--r-border);
  vertical-align: top; color: var(--r-ink); line-height: 1.5;
}
.ho-table tbody tr:nth-child(even) td { background: var(--r-zebra); }
.ho-table .num { text-align: right; }
.ho-table .ctr { text-align: center; }
.ho-table td.num, .ho-table td.ctr { font-family: "SF Mono", Menlo, Consolas, monospace; font-size: 12.5px; }
.ho-ip { font-family: "SF Mono", Menlo, Consolas, monospace; font-size: 12.5px; font-weight: 700; color: var(--r-ink); }
.ho-table tbody td.cell-bad { background: var(--r-fail-bg); color: var(--r-fail); font-weight: 700; }
.ho-table tbody td.cell-watch { background: var(--r-warn-bg); color: var(--r-warn); font-weight: 700; }
.ho-table tbody td.cell-na { color: var(--r-ink-faint); font-weight: 400; }
.ho-table tbody td.cell-none { color: var(--r-ink-mute); font-weight: 400; }
.ho-table tbody tr.ho-row-bad td:first-child { border-left: 4px solid var(--r-fail); }
.ho-table tbody tr.ho-row-watch td:first-child { border-left: 4px solid var(--r-warn); }
.ho-table td.ho-empty-cell {
  padding: 22px 12px; text-align: center; color: var(--r-ink-mute);
  font-size: 13px; background: var(--r-panel-2);
}
.ho-foot {
  margin: 10px 0 0; padding: 10px 12px 10px 30px;
  border: 1px solid var(--r-border); border-left: 3px solid var(--r-accent-2); border-radius: 6px;
  background: var(--r-panel-2); color: var(--r-ink-soft); font-size: 12px; line-height: 1.65;
}
.ho-foot li { margin: 2px 0; }
.ho-foot b { color: var(--r-ink-soft); }

/* —— 明细 / 空态 —— */
.detail { margin: 10px 0; padding: 14px 18px; background: var(--r-panel-2); border: 1px solid var(--r-border); border-left: 4px solid var(--r-fail); border-radius: 6px; }
.detail.warn-block { border-left-color: var(--r-warn); }
.detail h3 { margin: 0 0 8px; font-size: 14.5px; color: var(--r-ink); word-break: break-all; }
.detail ul { margin: 0; padding-left: 20px; }
.detail li { margin: 3px 0; color: var(--r-ink-soft); }
.section-empty { margin: 10px 0; padding: 14px 18px; background: var(--r-ok-bg); border: 1px dashed var(--r-ok-border); border-radius: 6px; color: var(--r-ok); }

/* —— 页脚 —— */
.footer { margin-top: 38px; padding-top: 16px; border-top: 1px solid var(--r-border); color: var(--r-ink-mute); font-size: 12px; text-align: center; letter-spacing: .5px; }

/* —— 响应式 / 打印（浏览器生效，Qt 忽略） —— */
@media (max-width: 720px) {
  body { padding: 18px 0 40px; }
  main { border-radius: 0; border-left: 0; border-right: 0; }
  .masthead, .body { padding-left: 20px; padding-right: 20px; }
  /* 窄屏把「标签 + 值」竖排成一组，免得两列组挤成一行**（仅浏览器生效，Qt 忽略） */
  .host-metrics, .host-metrics tbody, .host-metrics tr, .host-metrics th, .host-metrics td,
  .db-metrics, .db-metrics tbody, .db-metrics tr, .db-metrics th, .db-metrics td { display: block; width: auto; }
  .host-metrics tr.hm-wide td, .db-metrics tr.dm-wide td { width: auto; }
  .host-metrics th, .db-metrics th { padding: 5px 0 0; }
  .host-metrics td, .db-metrics td { padding: 0 0 6px; }
}
@media print {
  body { background: var(--r-panel); padding: 0; }
  main { max-width: none; border: 0; box-shadow: none; }
  h2 { break-after: avoid; }
  /* 一览表打印：横滚容器展开、宽表退化成紧凑自动布局（竖版会硬切列） */
  .ho-hint { display: none; }
  .ho-scroll { overflow: visible; border: 0; border-radius: 0; }
  .ho-table { width: 100%; min-width: 0; table-layout: auto; font-size: 9.5px; }
  .ho-table thead th { padding: 4px 5px; font-size: 9.5px; }
  .ho-table tbody td { padding: 4px 5px; font-size: 9.5px; }
  .ho-table thead th .ho-th-sub { font-size: 8.5px; }
  .ho-table tbody tr { break-inside: avoid; }
  .ho-block { break-inside: auto; }
}

/* 慢 SQL 分档：青/黄/红（阈值唯一来源 iims_server/core/slow_sql_thresholds.py） */
.grid tbody tr.slow-fine td:first-child { border-left: 4px solid var(--r-cyan); }
.grid tbody tr.slow-notice td { background: var(--r-warn-bg); }
.grid tbody tr.slow-notice td:first-child { border-left: 4px solid var(--r-warn); }
.grid tbody tr.slow-severe td { background: var(--r-fail-bg); }
.grid tbody tr.slow-severe td:first-child { border-left: 4px solid var(--r-fail); }
.slow-summary { margin: 8px 0 12px; font-size: 13.5px; color: var(--r-ink-soft); }
.slow-summary b { color: var(--r-ink); }
.slow-tier-severe { color: var(--r-fail); font-weight: 700; }
.slow-tier-notice { color: var(--r-warn); font-weight: 700; }
.slow-tier-fine   { color: var(--r-cyan); }
/* 平铺后的余量小标题 / 说明（2026-12-09）：慢 SQL 与表统计的「还有 N 条/张」
   不再是折叠块，直接铺成小标题 + 说明段落。 */
.rest-title { margin: 14px 0 6px; font-size: 13.5px; font-weight: 700; color: var(--r-ink-soft); }
.rest-note { margin: 8px 0 0; padding: 8px 12px; font-size: 12px; line-height: 1.6;
  color: var(--r-ink-mute); background: var(--r-panel-2);
  border: 1px solid var(--r-border); border-radius: 6px; }
details.slow-sql { margin: 0; }
details.slow-sql > summary { cursor: pointer; color: var(--r-ink-soft); font-size: 13px; }
details.slow-sql > pre { margin: 4px 0 0; padding: 8px 10px; background: var(--r-panel-2);
  border: 1px solid var(--r-border); border-radius: 4px; font-size: 12.5px; color: var(--r-ink);
  white-space: pre-wrap; word-break: break-all; max-height: 240px; overflow-y: auto; }
details.slow-sql > .copy-btn {
  float: right; margin-top: -24px; margin-right: 4px;
  background: none; border: 1px solid var(--r-border); border-radius: 4px;
  cursor: pointer; font-size: 13px; padding: 2px 8px; color: var(--r-ink-mute);
  transition: color .15s, border-color .15s;
}
details.slow-sql > .copy-btn:hover { color: var(--r-ink); border-color: var(--r-accent-2); }
details.slow-sql > .copy-btn:disabled { opacity: .45; cursor: default; }

/* —— 顶部三栏概览卡片 —— */
/* 间距用 `border-spacing`（不是 td 的 padding）：卡片样式落在 `<td>` 上，单元格本身
   就是卡片，没法再靠 padding 做"卡片外"的间隙。左右各 -12px 的负边距把
   border-spacing 多出来的 24px 抵回去，首/末卡片仍与正文缩进对齐。 */
.overview-cards { width: 100%; border-collapse: separate; border-spacing: 24px 0; margin: 20px -12px 6px; }
/* 三张卡片**等高**：同一 `<tr>` 里的 `<td>` 天然等高，卡片是 td 就自动齐平。
   （试过把卡片放内层 div + `height:100%`：td 等高但 div 撑不满，实测无效。） */
.overview-card {
  vertical-align: top;
  border: 1px solid var(--r-border); border-radius: 10px;
  background: var(--r-panel-2); padding: 18px 20px;
}
.overview-card.panel-ok { border-top-color: var(--r-ok); }
.overview-card.panel-warn { border-top-color: var(--r-warn); }
.overview-card.panel-fail { border-top-color: var(--r-fail); background: var(--r-fail-bg); }
.overview-name { font-size: 13px; font-weight: 600; letter-spacing: 1px; color: var(--r-ink-mute); margin-bottom: 10px; }
.overview-num { font-size: 32px; font-weight: 700; line-height: 1.15; font-family: "SF Mono", Menlo, Consolas, monospace; }
.overview-num.ok { color: var(--r-ok); }
.overview-num.fail { color: var(--r-fail); }
.overview-num.warn { color: var(--r-warn); }
.overview-label { margin-top: 2px; font-size: 12px; letter-spacing: 1px; color: var(--r-ink-mute); }
@media (max-width: 720px) {
  /* 窄屏三栏竖排：表格布局让位给块级，卡片各自占满一行并留出上下间距
     （`border-spacing` 在 display:block 后不再生效，改用 margin）。 */
  .overview-cards, .overview-cards tbody, .overview-cards tr {
    display: block; width: 100%;
  }
  .overview-cards { margin-left: 0; margin-right: 0; }
  .overview-card { display: block; width: auto; margin-bottom: 12px; }
}

/* —— 健康评分徽章 —— */
.health-score-row { width: 100%; border-collapse: collapse; margin: 14px 0 6px; }
.health-badge-cell { width: 120px; padding: 0 16px 0 0; vertical-align: middle; }
.health-badge {
  width: 96px; height: 96px; border-radius: 50%;
  display: flex; flex-direction: column; justify-content: center; align-items: center;
  color: #fff;
}
.health-num { font-size: 36px; font-weight: 700; line-height: 1.1; font-family: "SF Mono", Menlo, Consolas, monospace; }
.health-grade { font-size: 12px; letter-spacing: 1px; margin-top: 4px; }
.health-summary-cell { vertical-align: middle; padding: 0; }
.health-summary { font-size: 14px; color: var(--r-ink); line-height: 1.6; }
@media (max-width: 720px) {
  .health-score-row, .health-score-row tr, .health-score-row td { display: block; width: 100%; }
  .health-badge-cell { margin-bottom: 12px; }
}
/* —— 趋势对比区 —— */
.trend-section { margin: 24px 0; padding: 14px 18px; background: var(--r-panel-2);
  border: 1px solid var(--r-border); border-left: 4px solid var(--r-accent-2); border-radius: 6px; }
.trend-title { margin: 0 0 8px; font-size: 14.5px; color: var(--r-ink); font-weight: 700; }
.trend-list { margin: 0; padding-left: 20px; }
.trend-list li { margin: 4px 0; font-size: 13.5px; color: var(--r-ink-soft); }
.trend-change { color: var(--r-fail); }
.trend-no-change { font-size: 13.5px; color: var(--r-ok); }

/* —— 趋势图（inline SVG，与首页 .chart 同源） —— */
.trend-chart { display: block; width: 100%; height: auto; margin: 8px 0; }
.trend-chart text { font-family: "SF Mono", Menlo, Consolas, monospace; }
.trend-summary { display: flex; align-items: center; gap: 6px; margin-top: 6px; font-size: 13px; color: var(--r-ink-soft); }
.trend-arrow { font-weight: 700; font-size: 14px; }
.trend-arrow.up { color: var(--r-fail); }
.trend-arrow.down { color: var(--r-ok); }
.trend-arrow.flat { color: var(--r-ink-mute); }
.trend-delta { font-weight: 700; font-family: "SF Mono", Menlo, Consolas, monospace; }
.trend-desc { color: var(--r-ink-mute); font-size: 12px; }
.host-trends-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 16px; margin: 16px 0; }
.host-trend-item { background: var(--r-panel-2); border: 1px solid var(--r-border); border-radius: 8px; padding: 12px; }
.host-trend-item .trend-title { font-size: 13px; margin: 0 0 6px; color: var(--r-ink); }

/* —— 板块标题条（2026-12-09 全平铺：主板块不再用 details 折叠） —— */
.panel-summary {
  cursor: default;
  padding: 10px 14px;
  margin: 24px 8px 8px;
  font-size: 15px;
  font-weight: 700;
  letter-spacing: .5px;
  color: var(--r-ink);
  background: var(--r-panel-2);
  border: 1px solid var(--r-border);
  border-radius: 8px;
  list-style: none;
}
.panel-summary::-webkit-details-marker { display: none; }
details[open] > .panel-summary {
  background: var(--r-ok-bg);
  border-bottom-left-radius: 0;
  border-bottom-right-radius: 0;
}
@media print {
  details { display: block; }
  details[open] > .panel-summary { background: transparent; }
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


#: 主机指标的展示顺序与中文表头（唯一权威是采集侧，don't 在这里重写一套规则）。
#: key 必须与 ``iims_server/collector/ssh_collector.COLLECTION_COMMANDS`` 的 ``name`` 一致；
#: 采集侧新增/改名时这里会**缺列**而不是渲染出错（`_host_value` 找不到就显示 "-"）。
_HOST_COLUMNS: tuple[tuple[str, str], ...] = (
    ("system_type", "操作系统"),
    ("kernel_version", "内核版本"),
    ("cpu_cores", "CPU 核数"),
    ("memory_capacity_gb", "内存(GB)"),
    ("disk_capacity_tb", "磁盘(TB)"),
    ("cpu_usage", "CPU 使用率(%)"),
    ("memory_usage", "内存使用率(%)"),
    ("disk_usage", "磁盘使用率(%)"),
    ("inode_usage", "Inode 使用率(%)"),
    ("cpu_loadavg", "平均负载"),
    ("cpu_loadavg_5", "平均负载(5 分钟)"),
    ("cpu_loadavg_15", "平均负载(15 分钟)"),
    ("partition_usage", "各分区使用率"),
    ("over_80_partitions", "超 80% 分区"),
    ("autostart_missing", "未设开机自启"),
    ("deployed_apps", "已部署应用"),
)
#: 数值指标的展示小数位（容量类要多给一位；其余用 `%g`）。
_HOST_CAPACITY_DECIMALS = {"memory_capacity_gb": 1, "disk_capacity_tb": 2}
#: 指标 key → 中文表头（从 `_HOST_COLUMNS` 派生，标签只有一处定义）。
_HOST_LABEL = {name: label for name, label in _HOST_COLUMNS}

#: 卡片里「短指标」的排布：每行 **2 组「标签 + 值」**（对应 CSS 的 14% + 36% 两列组）。
#: 与 `_HOST_CARD_WIDE` 一起必须**恰好覆盖** `_HOST_COLUMNS` 的全部 key（有守卫用例），
#: 顺序即卡片里的阅读顺序（先短指标、后整行的长清单）。
_HOST_CARD_ROWS: tuple[tuple[str, ...], ...] = (
    ("system_type", "kernel_version"),
    ("cpu_cores", "cpu_loadavg"),
    ("cpu_loadavg_5", "cpu_loadavg_15"),
    ("memory_capacity_gb", "memory_usage"),
    ("disk_capacity_tb", "disk_usage"),
    ("cpu_usage", "inode_usage"),
)
#: 单独占整行的长文本指标（分区清单 / 应用清单 / 未开机自启）。
_HOST_CARD_WIDE: tuple[str, ...] = (
    "partition_usage",
    "over_80_partitions",
    "autostart_missing",
    "deployed_apps",
)
#: 长清单在卡片里最多展示几项，其余折成「等 N 项」——**全文永远在 `title` 里**。
_HOST_LIST_PREVIEW = 5
#: `df` 行清单（按「分区 使用率」展示，不再是 df 整行）。
_HOST_PARTITION_KEYS = frozenset({"partition_usage", "over_80_partitions"})
#: systemd 单元名的后缀：逐个列出来是纯噪声，展示时去掉（`title` 里保留原文）。
_SERVICE_SUFFIX = ".service"
#: 拿不到指标时的占位（绝不用 0 / 假值冒充，AGENTS.md §4 第 3 条）。
_HOST_EMPTY = '<span class="hm-empty">-</span>'
#: 结论 kind → 徽标文案。
_HOST_CONCLUSION = {"ok": "正常", "warn": "预警", "fail": "未采集"}


def _host_kind_class(kind: str) -> str:
    """结论 kind → 样式类：容量命中（watch/bad）→ warn；没采到 → fail；否则 ok。

    **与 HTTP/DB 同一条口径**：容量预警不改变"这台主机活着"的事实，只是黄色标记
    （AGENTS.md §4 第 1 条）。红只留给"压根没采到"。
    """
    if kind == KIND_UNKNOWN:
        return "fail"
    return "warn" if kind in (KIND_WATCH, KIND_BAD) else "ok"


def _host_row_class(host: dict) -> str:
    """主机结论样式类；判据来自 `host_thresholds.host_verdict`——**现算**，不读落库派生字段。"""
    return _host_kind_class(host_verdict(host.get("summary")).kind)


def _host_value(host: dict, key: str) -> str:
    """一个**单值**主机指标的展示文本；拿不到显示 ``-``（绝不用 0 冒充，AGENTS.md §4 第 3 条）。"""
    value = (host.get("summary") or {}).get(key)
    if value is None or value == "":
        return _HOST_EMPTY
    if key in _HOST_CAPACITY_DECIMALS and isinstance(value, (int, float)):
        # 容量去掉无意义的尾零：`0.20 TB` → `0.2 TB`（精度上限仍是 1/2 位）。
        text = f"{value:.{_HOST_CAPACITY_DECIMALS[key]}f}".rstrip("0").rstrip(".")
        return escape(text or "0")
    if isinstance(value, (int, float)):
        return escape(f"{value:g}")
    return escape(" ".join(str(value).split())) or _HOST_EMPTY


def _host_list_text(value: Any, *, strip_service: bool = False) -> tuple[str, str]:
    """多行清单 → ``(展示片段, 悬停全文)``：最多 ``_HOST_LIST_PREVIEW`` 项 + 「等 N 项」。

    长清单是**行高被撑爆**的根因（35 个 running 服务 = 35 行），所以折叠发生在渲染层，
    且折叠**不丢信息**——全文进 `title`（原生属性，沙箱 iframe 里也无需脚本）。
    """
    items = [line.strip() for line in str(value or "").splitlines() if line.strip()]
    if not items:
        return _HOST_EMPTY, ""
    display = items
    if strip_service:
        display = [
            item[: -len(_SERVICE_SUFFIX)] if item.endswith(_SERVICE_SUFFIX) else item
            for item in items
        ]
    shown = "、".join(escape(item) for item in display[:_HOST_LIST_PREVIEW])
    if len(items) > _HOST_LIST_PREVIEW:
        shown += f'<span class="hm-more"> 等 {len(items)} 项</span>'
    # 悬停全文用**原始**单元名（正文去后缀只是省地方，原文不丢）
    return shown, "\n".join(items)


def _host_partition_text(value: Any) -> tuple[str, str]:
    """``df`` 行清单 → ``(展示片段, 悬停全文)``：只留「分区 使用率」。

    解析走 ``host_thresholds.parse_partition_lines``——**与结论层同一份实现**；
    读不懂的行**如实计数**、绝不猜值。悬停全文也是**规范化后的**清单（`df` 整行里的
    容量列是纯噪声）；只有真有读不懂的行时才把原始输出附在全文末尾。
    """
    raw = str(value or "").strip()
    usages, malformed = parse_partition_lines(raw)
    shown = " · ".join(
        f"{escape(usage.partition)} {usage.percent:g}%" for usage in usages[:_HOST_LIST_PREVIEW]
    )
    if len(usages) > _HOST_LIST_PREVIEW:
        shown += f'<span class="hm-more"> 等 {len(usages)} 个分区</span>'
    if malformed:
        shown += f'<span class="hm-more">（另有 {malformed} 行无法解析）</span>'
    # 悬停全文用**规范化后的**分区清单（`df` 整行里的容量列是纯噪声）；
    # 只有在真有读不懂的行时才把原始输出附上——计数进正文，原文不丢。
    full = "\n".join(f"{usage.partition} {usage.percent:g}%" for usage in usages)
    if malformed:
        full = f"{full}\n\n原始输出：\n{raw}" if full else raw
    return (shown or _HOST_EMPTY), full


def _host_metric_cells(host: dict, key: str) -> str:
    """短指标的一组「标签 + 值」。"""
    return f"<th>{escape(_HOST_LABEL[key])}</th><td>{_host_value(host, key)}</td>"


def _host_wide_value(host: dict, key: str) -> str:
    """整行长清单的单元格内容：折叠后的片段 + 全文 `title`。"""
    value = (host.get("summary") or {}).get(key)
    if key in _HOST_PARTITION_KEYS:
        shown, full = _host_partition_text(value)
    else:
        shown, full = _host_list_text(value, strip_service=True)
    if not full:
        return shown
    return f'<span title="{escape(full, quote=True)}">{shown}</span>'


def _host_card(host: dict, verdict: HostVerdict) -> str:
    """一台主机的卡片：卡头（IP / 环境 / 结论徽标）+ 容量命中说明 + 指标网格。"""
    cls = _host_kind_class(verdict.kind)
    detail = verdict.detail.strip()
    if detail:
        note = f'<div class="host-note">{escape(detail)}</div>'
    elif cls == "fail":
        note = '<div class="host-note">本轮未采集到指标</div>'
    else:
        note = ""
    cells = [
        "<tr>" + "".join(_host_metric_cells(host, key) for key in keys) + "</tr>"
        for keys in _HOST_CARD_ROWS
    ]
    cells += [
        f'<tr class="hm-wide"><th>{escape(_HOST_LABEL[key])}</th>'
        f'<td colspan="3">{_host_wide_value(host, key)}</td></tr>'
        for key in _HOST_CARD_WIDE
    ]
    return (
        f'<section class="host-card host-{cls}">'
        '<div class="host-head">'
        f'<span class="host-ip">{escape(str(host.get("ip") or "-"))}</span>'
        f'<span class="host-env">{escape(str(host.get("environment") or "-"))}</span>'
        f'<span class="badge badge-{cls}">{_HOST_CONCLUSION[cls]}</span>'
        "</div>"
        f"{note}"
        f'<table class="host-metrics"><tbody>{"".join(cells)}</tbody></table>'
        "</section>"
    )


def _host_counts(members: list[tuple[dict, HostVerdict]]) -> tuple[int, int, int]:
    """一组主机的 ``(正常, 异常, 预警)`` 台数。"""
    counts = {"ok": 0, "warn": 0, "fail": 0}
    for _host, verdict in members:
        counts[_host_kind_class(verdict.kind)] += 1
    return counts["ok"], counts["fail"], counts["warn"]


def _host_summary_row(
    label: str, members: list[tuple[dict, HostVerdict]], *, total_row: bool = False
) -> str:
    """汇总表的一行（合计行用 `row-total`，其余按该组最重结论配色）。"""
    ok, fail, warn = _host_counts(members)
    if total_row:
        row_cls = "row-total"
    else:
        row_cls = "row-fail" if fail else ("row-warn" if warn else "row-ok")
    return (
        f'<tr class="{row_cls}"><td>{escape(label)}</td>'
        f"<td>{len(members)}</td><td>{ok}</td><td>{fail}</td><td>{warn}</td></tr>"
    )


#: 一览表 8 列的固定列宽（CPU+RAM+DISK 合并为规格，合计约 944px）。
#: 规格列 100px：单元格已压缩成 ``8C/61/96``（无 G、容量取整），再窄一行放不下。
_HOST_OVERVIEW_COL_WIDTHS = (130, 110, 100, 140, 92, 92, 130, 150)

#: 一览表表头： ``(data-col, 标签, 副标签, 对齐类)``。副标签把口径写在表头上
#: （规格三段=CPU/RAM/根分区、负载=1/5/15、分区=采集线 80%），不靠人记得。
_HOST_OVERVIEW_HEAD = (
    ("ip", "IP", "", ""),
    ("system_type", "系统", "", ""),
    ("specs", "规格", "CPU/RAM/根分区", "num"),
    ("cpu_loadavg", "CPU 负载", "1/5/15 分钟", "ctr"),
    ("memory_usage", "内存使用率", "", "num"),
    ("disk_usage", "磁盘使用率", "", "num"),
    ("over_80_partitions", "使用率 &gt; 80% 的分区", "采集线 80%", ""),
    ("notes", "备注", "", ""),
)


def _title_attr(title: str) -> str:
    """非空 ``title`` → `` title="…"`` 片段（转义引号）；空串 → 空片段。"""
    return f' title="{escape(title, quote=True)}"' if title else ""


def _host_overview_td(cell: dict, *, align: str = "", title: str = "") -> str:
    """一览表的一个 ``<td>``：对齐类 + 上色 class + 可选 ``title``。

    ``cell`` 是 ``host_overview.overview_row`` 的单元格形状（``text/cls/title``）；
    ``title`` 参数优先（列表格的 ``full`` / 分区的原因说明长在别处）。
    """
    classes = " ".join(part for part in (align, cell["cls"]) if part)
    cls_attr = f' class="{classes}"' if classes else ""
    tooltip = title or cell["title"]
    return f"<td{cls_attr}{_title_attr(tooltip)}>{escape(cell['text'])}</td>"


def _host_overview_row_html(row: dict) -> str:
    """一览表的一行（``data-host-ip`` 是测试钩子；``row_cls`` 与卡片结论同源）。"""
    row_cls = f' class="{row["row_cls"]}"' if row["row_cls"] else ""
    cells: list[str] = [
        f'<td><span class="ho-ip">{escape(row["ip"])}</span></td>',
        _host_overview_td(row["system"]),
        _host_overview_td(row["specs"], align="num"),
        _host_overview_td(row["load"], align="ctr"),
        _host_overview_td(row["mem_use"], align="num"),
        _host_overview_td(row["disk_use"], align="num"),
    ]
    parts = row["over80"]
    if parts["compact_text"]:
        cells.append(f'<td class="{parts["cls"]}"{_title_attr(parts["title"])}>{escape(parts["compact_text"])}</td>')
    else:
        cells.append(_host_overview_td(parts))
    cells.append(_host_overview_td(row["notes"]))
    return f'<tr{row_cls} data-host-ip="{escape(row["ip"], quote=True)}">{"".join(cells)}</tr>'


def _host_overview_block(rows: list[dict], collected_at: str = "") -> list[str]:
    """「主机资源监控一览表」区块：平铺面板的**第一块**，类型汇总与卡片之前。

    数据与卡片**同源**（同一份 ``hosts["hosts"]``），行装配与上色走
    ``host_overview.overview_row`` / ``host_thresholds.metric_level``——监控页、周报、
    报告三处口径一致，不另写一套 80/70。0 台已启用主机时空态行保表头，结构不塌。
    """
    overview_rows = sort_rows(
        [
            overview_row(
                ip=str(host.get("ip") or ""),
                type_=str(host.get("type") or ""),
                environment=str(host.get("environment") or ""),
                summary=host.get("summary"),
                notes=str(host.get("notes") or ""),
            )
            for host in rows
        ]
    )
    meta_time = escape(collected_at) if collected_at else "—"
    meta = f"本轮采集时间：{meta_time} · {len(rows)} 台已启用"
    colgroup = "".join(f'<col style="width:{width}px">' for width in _HOST_OVERVIEW_COL_WIDTHS)
    head_cells = []
    for key, label, sub, align in _HOST_OVERVIEW_HEAD:
        classes = [part for part in (align,) if part]
        cls_attr = f' class="{classes[0]}"' if classes else ""
        sub_html = f'<span class="ho-th-sub">{sub}</span>' if sub else ""
        head_cells.append(f'<th scope="col" data-col="{key}"{cls_attr}>{label}{sub_html}</th>')
    parts = [
        '<section class="ho-block" id="host-resource-overview">',
        '<h3 class="ho-title">主机资源监控一览表'
        '<a class="ho-permalink" href="#host-resource-overview" aria-label="主机资源监控一览表（锚点）">#</a>'
        f'<span class="ho-meta">{meta}</span></h3>',
        '<p class="ho-hint">← 表格可左右滚动，查看全部 8 列 →</p>',
        '<div class="ho-scroll" role="region" aria-label="主机资源监控一览表（可左右滚动）" tabindex="0">',
        '<table class="ho-table" aria-label="主机资源监控一览表">',
        f"<colgroup>{colgroup}</colgroup>",
        f"<thead><tr>{''.join(head_cells)}</tr></thead>",
        "<tbody>",
    ]
    if not overview_rows:
        parts.append(
            '<tr><td class="ho-empty-cell" colspan="8">'
            "当前项目无已启用主机 · 启用主机并完成一次采集后，这里会显示资源一览</td></tr>"
        )
    else:
        parts.extend(_host_overview_row_html(row) for row in overview_rows)
    parts += [
        "</tbody></table></div>",
        '<ul class="ho-foot">'
        "<li><b>规格</b>列三段依次是 <b>CPU 核数 / 内存容量 / 根分区容量</b>，容量单位为 GB、"
        "已四舍五入取整并省略 G（悬停可看原始精确值）；根分区容量 = disk_capacity_tb × 1024，"
        "不是整机全部磁盘之和。</li>"
        "<li><b>使用率 &gt; 80% 的分区</b>是<b>采集层固定 80% 线</b>筛出的分区清单，与结论层的告警线<b>不同</b>："
        "根分区容量 &gt; 1TB 的主机，磁盘告警线是 <b>85%</b>，其余 80%；70% 起算警戒档。</li>"
        "<li><b>CPU 负载</b>是 1 / 5 / 15 分钟平均负载（/proc/loadavg），缺失时显示「未采集」，不补 0。</li>"
        "<li>三档配色与页面、主机卡片同源（host_thresholds）：红 = 告警（bad），琥珀 = 警戒（watch），灰 = 未采集 / 无。</li>"
        "</ul>",
        "</section>",
    ]
    return parts


def _host_section(hosts: dict, collected_at: str = "") -> list[str]:
    """报告的主机分区：**按主机类型分组** + 每台一张**卡片**（指标网格 + 徽标结论）。

    为什么不是宽表：14 个指标 + 主机/环境/结论共 17 列，实测 1670px 宽，而正文容器只有
    960px——`main{overflow:hidden}` 会把右半边（分区 / 未自启 / 应用）**直接裁掉**；
    多行清单又把单行撑到 900px 以上。卡片把宽度锁在容器内、长清单折叠，行高因此有界。

    数据形状见 ``iims_server/executor.collect_hosts_for_report``：主机是**已启用的全量**
    （停用主机不纳入巡检范围），没采到指标的台照实显示"未采集"。

    ``collected_at`` 是本轮采集时间文本（"YYYY-MM-DD HH:MM"），只用于一览表的 meta 展示。
    """
    parts: list[str] = []
    rows = list(hosts.get("hosts") or [])
    note = (hosts.get("note") or "").strip()
    if note:
        parts.append(f'<p class="section-empty">{escape(note)}</p>')
    # 一览表是面板的**第一块**（设计稿确认的位置）；0 台已启用主机时由它给出空态行
    # （colspan=8 保表头），替代早年那句孤立的「没有已启用的主机」段落——避免两条空态并排。
    parts.extend(_host_overview_block(rows, collected_at))
    if not rows:
        return parts

    # 结论**只算一次**（`host_verdict` 是纯函数）：汇总表、卡片配色与卡片里的命中说明共用。
    judged: list[tuple[dict, HostVerdict]] = [
        (host, host_verdict(host.get("summary"))) for host in rows
    ]
    groups: dict[str, list[tuple[dict, HostVerdict]]] = {}
    for host, verdict in judged:
        groups.setdefault(str(host.get("type") or "未知"), []).append((host, verdict))

    parts.append(
        '<table class="grid summary"><thead><tr>'
        "<th>主机类型</th><th>台数</th><th>正常</th><th>异常</th><th>预警</th>"
        "</tr></thead><tbody>"
    )
    for type_name, members in groups.items():
        parts.append(_host_summary_row(type_name, members))
    if len(groups) > 1:
        parts.append(_host_summary_row("合计", judged, total_row=True))
    parts.append("</tbody></table>")

    for type_name, members in groups.items():
        t_ok, t_fail, t_warn = _host_counts(members)
        parts.append(
            f'<h3 class="sys-title">{escape(type_name)}'
            f'<span class="sys-stats">共 {len(members)} 台 · 正常 {t_ok} · '
            f"异常 {t_fail} · 预警 {t_warn}</span></h3>"
        )
        parts.append('<div class="host-cards">')
        parts.extend(_host_card(host, verdict) for host, verdict in members)
        parts.append("</div>")
    return parts


#: 主机趋势图展示的核心指标（与 `_HOST_COLUMNS` 的展示顺序一致，只取 3 个核心资源指标）。
#: **公开常量**：Web 端趋势分析页（routes_alerts）复用同一份清单——阈值带口径只此一处，
#: 日报与页面不许各写一套（AGENTS.md §4.2「不要在任何地方再写一套阈值」）。
HOST_TREND_METRICS: tuple[tuple[str, str, float | None, float | None], ...] = (
    # (metric_key, 中文标签, 警戒阈值, 告警阈值)
    ("cpu_usage", "CPU 使用率", 70.0, 85.0),
    ("memory_usage", "内存使用率", 80.0, 90.0),
    ("disk_usage", "磁盘使用率", 80.0, 90.0),
)


def _host_trends_section(host_trends: dict | None, hosts: dict) -> list[str]:
    """主机趋势图分区：为每台主机渲染 3 个核心指标的 7 天趋势图。

    Args:
        host_trends: ``{ip: {metric: [{"date": ..., "value": ...}, ...], ...}, ...}``
            由执行器从 ``list_metrics_daily()`` 取数后传入。None 或空则不渲染。
        hosts: 当前轮次的主机数据（用于获取主机列表和类型）。

    Returns:
        HTML 片段列表。
    """
    if not host_trends:
        return []

    parts: list[str] = []
    rows = list(hosts.get("hosts") or [])
    if not rows:
        return []

    # 按主机类型分组（与 `_host_section` 同源）
    groups: dict[str, list[dict]] = {}
    for host in rows:
        groups.setdefault(str(host.get("type") or "未知"), []).append(host)

    parts.append('<h3 class="sys-title">主机趋势（近 7 天）</h3>')
    parts.append('<p class="section-empty" style="font-size:12px;">'
                 '折线 = 每日均值 · 虚线 = 历史均值 · 阈值带：黄 = 警戒 · 红 = 告警</p>')

    for type_name, type_hosts in groups.items():
        parts.append(f'<h4 class="sys-title" style="font-size:14px;">{escape(type_name)}</h4>')
        parts.append('<div class="host-trends-grid">')

        for host in type_hosts:
            ip = host.get("ip", "")
            trends = host_trends.get(ip)
            if not trends:
                continue

            parts.append('<div class="host-trend-item">')
            parts.append(f'<div class="trend-title">{escape(ip)}</div>')

            for metric_key, metric_label, threshold_warn, threshold_fail in HOST_TREND_METRICS:
                metric_data = trends.get(metric_key)
                if not metric_data:
                    continue

                # 从数据中计算均值（如果后端没传）
                values = [d.get("value") for d in metric_data if d.get("value") is not None]
                avg_value = sum(values) / len(values) if values else None

                chart_html = _render_trend_chart(
                    title=metric_label,
                    data=metric_data,
                    avg_value=avg_value,
                    unit="%",
                    threshold_warn=threshold_warn,
                    threshold_fail=threshold_fail,
                    show_summary=True,
                )
                parts.append(chart_html)

            parts.append('</div>')

        parts.append('</div>')

    return parts


def _db_kind_label(kind: str) -> str:
    """数据库类型的中文展示名，未知类型原样返回。"""
    return KIND_LABELS.get(kind, kind)


#: 数据库卡片的铺排参数：标签超过这个字数、或值超过这个长度，该指标就独占整行。
#: 为什么是**自动**铺排而不是像主机那样写死清单：`DbCheck.metrics` 是各 kind 自由拼的中文
#: key（AGENTS.md §3：新增一种数据库不该改报告层），写死清单会让新指标从报告里静默消失。
_DB_CARD_WIDE_LABEL = 7
_DB_CARD_WIDE_VALUE = 24
#: 结论样式类 → 徽标文案。表格时代「容量预警」只在汇总表里，卡片没有表头可依赖，必须写明。
_DB_CONCLUSION = {"ok": "正常", "warn": "容量预警", "fail": "异常"}
#: 一点指标都没有时的占位（连不上就是连不上，绝不用 0 冒充，AGENTS.md §4 第 3 条）。
_DB_EMPTY = '<span class="dm-empty">未采集到指标</span>'


def _db_cell_wide(label: str, value: str) -> bool:
    """该指标是否独占一行：标签太长或值太长（说明型长文本挤进半格必然折成三行）。"""
    return len(label) > _DB_CARD_WIDE_LABEL or len(value) > _DB_CARD_WIDE_VALUE


def _db_card_rows(metrics: dict) -> list[str]:
    """把 `metrics` 铺成两列组网格：长指标独占整行，短指标贪心两两并排。

    两格一行正好对上 CSS 的 14% + 36% 两列组；行尾不足两组就留空，不补占位单元格
    （`table-layout: fixed` 的列宽由 CSS 给定，不靠单元格数量）。

    ``metrics`` 不是 dict（`detail_json` 往返可能带来坏形状）时按"没有指标"处理：
    报告页绝不能因为一个形状坏掉的字段 500。
    """
    if not metrics or not isinstance(metrics, dict):
        return [f'<tr><td colspan="4">{_DB_EMPTY}</td></tr>']
    rows: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            rows.append(f"<tr>{''.join(pending)}</tr>")
            pending.clear()

    for name, value in metrics.items():
        # None（JSON null）不能渲染成字面量 "None"：不可得就按既有约定显示「-」
        label = str(name)
        text = "-" if value is None else str(value)
        if _db_cell_wide(label, text):
            flush()
            rows.append(
                f'<tr class="dm-wide"><th>{escape(label)}</th>'
                f'<td colspan="3">{escape(text)}</td></tr>'
            )
            continue
        pending.append(f"<th>{escape(label)}</th><td>{escape(text)}</td>")
        if len(pending) == 2:  # 两组「标签 + 值」= 一行
            flush()
    flush()
    return rows


def _db_card_badges(check) -> str:
    """实例卡头的徽标串。主徽标按 ``_db_row_class``（verdict + 容量预警），**额外追加**：
    - 「慢 SQL」标签：有 ``slow_queries`` 且 verdict 不是 fail（fail 的实例按先确定原因落到
      ``messages`` 里，且 fail 已经盖过一切，再加黄色会喧宾夺主）。
    历史上主徽标会把「容量预警」与「慢 SQL」混在一起（fail > warn > ok 三选一），但这是两件
    不同的事：容量预警偏运维，慢 SQL 偏性能——合并会让"有慢 SQL"的运维入口被吞掉。
    """
    cls = _db_row_class(check)
    parts = [f'<span class="badge badge-{cls}">{_DB_CONCLUSION[cls]}</span>']
    if cls != "fail" and check.has_slow_queries():
        # 「N 条」比光写「慢 SQL」更有信息量（一眼看到体量），又不喧宾夺主
        n = len(check.slow_queries)
        parts.append(f'<span class="badge badge-slow">慢 SQL · {n} 条</span>')
    return "".join(parts)


def _db_card(check) -> str:
    """一个数据库巡检的卡片：卡头（实例 / 类型 / 耗时 / 结论徽标）+ 指标网格 + 说明。

    说明沿用 `_db_notes` 的既有口径（容量预警始终保留、异常时追加 messages），只是从
    一格里的 `<br>` 拼接改成逐条列表——多行文字挤在一格同样读不动。
    """
    cls = _db_row_class(check)
    elapsed = f"{check.elapsed_ms:.0f}ms" if check.elapsed_ms is not None else "-"
    # 版本优先留在指标网格里（三种库的采集侧都会写 `metrics["版本"]`）；只有网格里没有它
    # 时候（旧数据 / 自造数据）才在卡头补一段——同一事实不显示两遍，但也绝不静默丢掉。
    version = (
        f'<span class="db-version">{escape(str(check.version))}</span>'
        if check.version and "版本" not in (check.metrics or {})
        else ""
    )
    grid = "".join(_db_card_rows(check.metrics))
    notes = _db_notes(check)
    notes_html = (
        f'<ul class="db-notes">{"".join(f"<li>{escape(n)}</li>" for n in notes)}</ul>'
        if notes
        else ""
    )
    return (
        f'<section class="db-card db-{cls}">'
        '<div class="db-head">'
        f'<span class="db-name">{escape(app_of(check.instance.name))}</span>'
        f'<span class="db-kind">{escape(_db_kind_label(check.instance.kind))}</span>'
        f"{version}"
        f'<span class="db-elapsed">{elapsed}</span>'
        f"{_db_card_badges(check)}"
        "</div>"
        f'<table class="db-metrics"><tbody>{grid}</tbody></table>'
        f"{notes_html}"
        "</section>"
    )


# ---------------------------------------------------------------------------
# 数据同步巡检（Flink CDC 链路）分区：2026-11-08 设计 §7。
# 刻意复用 `.db-card` 骨架与配色（不新增 flex/grid，保持 Qt 富文本预览兼容）；
# 指标网格直接走 `_db_card_rows` 的自动铺排（短指标两两并排、长值独占整行）——
# 卡片上的指标清单是**动态**的（本轮命中几项画几项），新增检查项不会从报告里静默消失。
# ---------------------------------------------------------------------------

#: 链路卡片的结论文案。红色预警（severity=critical 且 verdict=ok）显示「需关注」
#: 而非「异常」——可用但在恶化，与 `fail` 徽标必须可区分（设计 §6.1）。
_FLINK_CONCLUSIONS = {
    "fail": "异常",
    "critical": "需关注",
    "warning": "预警",
    "ok": "正常",
}


def _flink_row_class(link: dict) -> str:
    """链路卡片的三色 class（复用 `.db-card` 的 db-ok / db-warn / db-fail）。"""
    if link.get("verdict") == "fail":
        return "fail"
    if link.get("severity") in ("critical", "warning"):
        return "warn"
    return "ok"


def _flink_card(link: dict) -> str:
    """一条链路的卡片：卡头（名称 / 采集耗时 / 结论徽标）+ 指标网格 + 说明与处置。"""
    cls = _flink_row_class(link)
    if link.get("verdict") == "fail":
        conclusion = _FLINK_CONCLUSIONS["fail"]
    else:
        conclusion = _FLINK_CONCLUSIONS.get(str(link.get("severity") or "ok"), "正常")
    n_items = len(link.get("metrics") or {})  # 本轮实际命中的检查项数（动态，不写死）
    elapsed = link.get("elapsed_ms")
    elapsed_text = (
        f"{elapsed / 1000:.1f} s"
        if isinstance(elapsed, (int, float)) and elapsed > 0
        else "-"
    )
    grid = "".join(_db_card_rows(link.get("metrics")))

    notes: list[str] = []
    for text in link.get("fail_reasons") or []:
        notes.append(f"【异常】{text}")
    for text in link.get("alerts") or []:
        notes.append(f"【需关注】{text}")
    for text in link.get("warnings") or []:
        notes.append(f"【预警】{text}")
    for text in link.get("messages") or []:
        if text not in notes:
            notes.append(text)
    notes_html = (
        f'<ul class="db-notes">{"".join(f"<li>{escape(n)}</li>" for n in notes)}</ul>'
        if notes
        else ""
    )
    # 红灯必须带**可执行**的处置建议（设计 §7）：fail 或需关注时 actions 必非空
    actions = link.get("actions") or []
    actions_html = (
        '<ul class="db-notes">'
        + "".join(f"<li><strong>处置：</strong>{escape(a)}</li>" for a in actions)
        + "</ul>"
        if actions
        else ""
    )
    return (
        f'<section class="db-card db-{cls}">'
        '<div class="db-head">'
        f'<span class="db-name">{escape(str(link.get("name") or ""))}</span>'
        f'<span class="db-kind">数据同步链路</span>'
        f'<span class="db-elapsed">{escape(elapsed_text)} · {n_items} 项检查</span>'
        f'<span class="badge badge-{cls}">{escape(conclusion)}</span>'
        "</div>"
        f'<table class="db-metrics"><tbody>{grid}</tbody></table>'
        f"{notes_html}"
        f"{actions_html}"
        "</section>"
    )


def _flink_section(flink_report: dict) -> str:
    """「数据同步巡检」整个分区（2026-12-09 起平铺，无折叠）。"""
    links = flink_report.get("links") or []
    body: list[str] = []
    note = str(flink_report.get("note") or "").strip()
    if note:
        body.append(f'<p class="section-empty">{escape(note)}</p>')
    if links:
        fail_n = sum(1 for link in links if link.get("verdict") == "fail")
        attention_n = sum(
            1 for link in links
            if link.get("severity") == "critical" and link.get("verdict") != "fail"
        )
        warn_n = sum(
            1 for link in links
            if link.get("severity") == "warning" and link.get("verdict") != "fail"
        )
        body.append('<div class="db-cards">')
        body.extend(_flink_card(link) for link in links)
        body.append("</div>")
        summary = (
            f"数据同步巡检详情 共 {len(links)} 条链路"
            + (f" · {fail_n} 条异常" if fail_n else "")
            + (f" · {attention_n} 条需关注" if attention_n else "")
            + (f" · {warn_n} 条预警" if warn_n else "")
        )
        icon = "🔴" if fail_n else ("🟡" if attention_n or warn_n else "✅")
        return _wrap_details(f"{icon} {summary}", bool(fail_n or attention_n), "".join(body))
    # 只有 note（链路采集编排层失败）也要出声，不许静默消失
    return _wrap_details("🟡 数据同步巡检详情（本轮未采集到链路）", False, "".join(body))


# ---------------------------------------------------------------------------
# RocketMQ 巡检分区：2026-11-09 设计 §8。
# 刻意复用 `.db-card` 骨架 / `_db_card_rows` 自动铺排与 `_flink_section` 的分区结构
# （零新增 CSS，保持 Qt 富文本预览兼容）；卡片上的指标清单是**动态**的
# （本轮命中几项画几项），新增检查项不会从报告里静默消失。
# ---------------------------------------------------------------------------

_ROCKETMQ_CONCLUSIONS = {
    "fail": "异常",
    "critical": "需关注",
    "warning": "预警",
    "ok": "正常",
}


def _mq_row_class(cluster: dict) -> str:
    """集群卡片的三色 class（复用 `.db-card` 的 db-ok / db-warn / db-fail）。"""
    if cluster.get("verdict") == "fail":
        return "fail"
    if cluster.get("severity") in ("critical", "warning"):
        return "warn"
    return "ok"


def _mq_card(cluster: dict) -> str:
    """一个集群的卡片：卡头（名称 / 采集耗时 / 结论徽标）+ 指标网格 + 说明与处置。"""
    cls = _mq_row_class(cluster)
    if cluster.get("verdict") == "fail":
        conclusion = _ROCKETMQ_CONCLUSIONS["fail"]
    else:
        conclusion = _ROCKETMQ_CONCLUSIONS.get(str(cluster.get("severity") or "ok"), "正常")
    n_items = len(cluster.get("metrics") or {})  # 本轮实际命中的检查项数（动态，不写死）
    elapsed = cluster.get("elapsed_ms")
    elapsed_text = (
        f"{elapsed / 1000:.1f} s"
        if isinstance(elapsed, (int, float)) and elapsed > 0
        else "-"
    )
    grid = "".join(_db_card_rows(cluster.get("metrics")))

    notes: list[str] = []
    for text in cluster.get("fail_reasons") or []:
        notes.append(f"【异常】{text}")
    for text in cluster.get("alerts") or []:
        notes.append(f"【需关注】{text}")
    for text in cluster.get("warnings") or []:
        notes.append(f"【预警】{text}")
    for text in cluster.get("messages") or []:
        if text not in notes:
            notes.append(text)
    notes_html = (
        f'<ul class="db-notes">{"".join(f"<li>{escape(n)}</li>" for n in notes)}</ul>'
        if notes
        else ""
    )
    # 红灯必须带**可执行**的处置建议（设计 §8 值班红线）：fail 或需关注时 actions 必非空
    actions = cluster.get("actions") or []
    actions_html = (
        '<ul class="db-notes">'
        + "".join(f"<li><strong>处置：</strong>{escape(a)}</li>" for a in actions)
        + "</ul>"
        if actions
        else ""
    )
    return (
        f'<section class="db-card db-{cls}">'
        '<div class="db-head">'
        f'<span class="db-name">{escape(str(cluster.get("name") or ""))}</span>'
        f'<span class="db-kind">消息队列集群</span>'
        f'<span class="db-elapsed">{escape(elapsed_text)} · {n_items} 项检查</span>'
        f'<span class="badge badge-{cls}">{escape(conclusion)}</span>'
        "</div>"
        f'<table class="db-metrics"><tbody>{grid}</tbody></table>'
        f"{notes_html}"
        f"{actions_html}"
        "</section>"
    )


def _rocketmq_section(rocketmq_report: dict) -> str:
    """「RocketMQ 巡检」整个分区（2026-12-09 起平铺，无折叠）。"""
    clusters = rocketmq_report.get("clusters") or []
    body: list[str] = []
    note = str(rocketmq_report.get("note") or "").strip()
    if note:
        body.append(f'<p class="section-empty">{escape(note)}</p>')
    if clusters:
        fail_n = sum(1 for item in clusters if item.get("verdict") == "fail")
        attention_n = sum(
            1 for item in clusters
            if item.get("severity") == "critical" and item.get("verdict") != "fail"
        )
        warn_n = sum(
            1 for item in clusters
            if item.get("severity") == "warning" and item.get("verdict") != "fail"
        )
        body.append('<div class="db-cards">')
        body.extend(_mq_card(item) for item in clusters)
        body.append("</div>")
        summary = (
            f"RocketMQ 巡检详情 共 {len(clusters)} 个集群"
            + (f" · {fail_n} 个异常" if fail_n else "")
            + (f" · {attention_n} 个需关注" if attention_n else "")
            + (f" · {warn_n} 个预警" if warn_n else "")
        )
        icon = "🔴" if fail_n else ("🟡" if attention_n or warn_n else "✅")
        return _wrap_details(f"{icon} {summary}", bool(fail_n or attention_n), "".join(body))
    # 只有 note（集群采集编排层失败）也要出声，不许静默消失
    return _wrap_details("🟡 RocketMQ 巡检详情（本轮未采集到集群）", False, "".join(body))


# ---------------------------------------------------------------------------
# K8s 集群巡检分区：0024 迁移 / k8s_verdict 表契约（S2 Web 层）。
# 刻意复用 `_rocketmq_section` 的分区结构与 `.db-card` 骨架（零新增 CSS）；
# 与 RocketMQ 的唯一差异是 K19b「待人工确认」**独立成区块**（k8s_verdict K8sCheck
# 的字段约定：报告与 Web 都不许把它塞进处置建议小字）。
# ---------------------------------------------------------------------------

def _k8s_card(cluster: dict) -> str:
    """一个 K8s 集群的卡片：卡头 + 指标网格 + 说明 + 待人工确认 + 处置。"""
    cls = _mq_row_class(cluster)
    if cluster.get("verdict") == "fail":
        conclusion = _ROCKETMQ_CONCLUSIONS["fail"]
    else:
        conclusion = _ROCKETMQ_CONCLUSIONS.get(str(cluster.get("severity") or "ok"), "正常")
    n_items = len(cluster.get("metrics") or {})  # 本轮实际命中的检查项数（动态，不写死）
    elapsed = cluster.get("elapsed_ms")
    elapsed_text = (
        f"{elapsed / 1000:.1f} s"
        if isinstance(elapsed, (int, float)) and elapsed > 0
        else "-"
    )
    grid = "".join(_db_card_rows(cluster.get("metrics")))

    notes: list[str] = []
    for text in cluster.get("fail_reasons") or []:
        notes.append(f"【异常】{text}")
    for text in cluster.get("alerts") or []:
        notes.append(f"【需关注】{text}")
    for text in cluster.get("warnings") or []:
        notes.append(f"【预警】{text}")
    for text in cluster.get("messages") or []:
        if text not in notes:
            notes.append(text)
    notes_html = (
        f'<ul class="db-notes">{"".join(f"<li>{escape(n)}</li>" for n in notes)}</ul>'
        if notes
        else ""
    )
    # K19b 待人工确认：首期唯一无法机器闭环的环节，独立成区块（D-13）。
    pending_manual: list[str] = cluster.get("pending_manual") or []
    pending_html = (
        '<ul class="db-notes">'
        + "".join(f"<li><strong>待人工确认：</strong>{escape(t)}</li>" for t in pending_manual)
        + "</ul>"
        if pending_manual
        else ""
    )
    actions = cluster.get("actions") or []
    actions_html = (
        '<ul class="db-notes">'
        + "".join(f"<li><strong>处置：</strong>{escape(a)}</li>" for a in actions)
        + "</ul>"
        if actions
        else ""
    )
    return (
        f'<section class="db-card db-{cls}">'
        '<div class="db-head">'
        f'<span class="db-name">{escape(str(cluster.get("name") or ""))}</span>'
        f'<span class="db-kind">K8s 集群</span>'
        f'<span class="db-elapsed">{escape(elapsed_text)} · {n_items} 项检查</span>'
        f'<span class="badge badge-{cls}">{escape(conclusion)}</span>'
        "</div>"
        f'<table class="db-metrics"><tbody>{grid}</tbody></table>'
        f"{notes_html}"
        f"{pending_html}"
        f"{actions_html}"
        "</section>"
    )


def _k8s_section(k8s_report: dict) -> str:
    """「K8s 集群巡检」整个分区（2026-12-09 起平铺，无折叠）。"""
    clusters = k8s_report.get("clusters") or []
    body: list[str] = []
    note = str(k8s_report.get("note") or "").strip()
    if note:
        body.append(f'<p class="section-empty">{escape(note)}</p>')
    if clusters:
        fail_n = sum(1 for item in clusters if item.get("verdict") == "fail")
        attention_n = sum(
            1 for item in clusters
            if item.get("severity") == "critical" and item.get("verdict") != "fail"
        )
        warn_n = sum(
            1 for item in clusters
            if item.get("severity") == "warning" and item.get("verdict") != "fail"
        )
        body.append('<div class="db-cards">')
        body.extend(_k8s_card(item) for item in clusters)
        body.append("</div>")
        summary = (
            f"K8s 集群巡检详情 共 {len(clusters)} 个集群"
            + (f" · {fail_n} 个异常" if fail_n else "")
            + (f" · {attention_n} 个需关注" if attention_n else "")
            + (f" · {warn_n} 个预警" if warn_n else "")
        )
        icon = "🔴" if fail_n else ("🟡" if attention_n or warn_n else "✅")
        return _wrap_details(f"{icon} {summary}", bool(fail_n or attention_n), "".join(body))
    # 只有 note（集群采集编排层失败）也要出声，不许静默消失
    return _wrap_details("🟡 K8s 集群巡检详情（本轮未采集到集群）", False, "".join(body))


def _db_slow_sql_note(check) -> str:
    """慢 SQL 提示行（仅当有明细时）。从 `slow_queries` 现生成，不再读 warnings。

    历史上慢 SQL 描述是直接写进 ``warnings`` 的，结果会让 ``has_warning()=True`` → 徽标
    显示「容量预警」（语义错配：慢 SQL 是性能问题，不是容量）。改由这里现生成，既保留卡片
    底部的说明文本，又让"容量预警"徽标口径回到真正的资源紧张（连接数 / 内存 / BE 可用率）。
    """
    entries = getattr(check, "slow_queries", None) or []
    if not entries:
        return ""
    worst = max(entries, key=lambda e: e.max_ms)
    # 与原 warnings 文本格式保持一致（避免卡片底部的文案突变）：
    # "存在 N 条慢 SQL，最慢 X 秒[，单次最多扫描 N 行][: 模板]"
    worst_text = _format_seconds(worst.max_ms / 1000.0)
    extra = f"，单次最多扫描 {worst.rows_examined} 行" if getattr(worst, "rows_examined", 0) else ""
    detail = f":{_shorten(worst.sql_template)}" if getattr(worst, "sql_template", "") else ""
    return f"存在 {len(entries)} 条慢 SQL，最慢 {worst_text}{extra}{detail}"


def _format_seconds(seconds) -> str:
    """`_db_slow_sql_note` 的辅助：紧凑格式化秒数（与 ``db_checkers._format_seconds`` 同源）。"""
    value = float(seconds)
    if value >= 1.0:
        text = f"{value:.1f}"
        if text.endswith(".0"):
            text = text[:-2]
        return f"{text}s"
    milliseconds = value * 1000.0
    if milliseconds >= 1.0:
        return f"{milliseconds:.0f}ms"
    return f"{value * 1e6:.0f}us"


def _shorten(text: str, limit: int = 60) -> str:
    """`_db_slow_sql_note` 的辅助：压缩空白 + 截断（与 ``db_checkers._shorten`` 同源）。"""
    compact = " ".join(str(text).split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


def _db_notes(check) -> list[str]:
    """说明列内容：容量预警始终保留，异常时追加 messages。

    慢 SQL 提示**不混入容量预警说明列**：徽标已独立显示「慢 SQL · N 条」，
    明细已在独立的慢 SQL 表格中展示，无需在容量预警说明中重复。
    这样 `has_warning()` 真实反映容量/资源紧张，不会被慢 SQL 干扰。
    """
    notes = list(check.warnings)
    if not check.is_ok():
        notes.extend(check.messages)
    return notes


def _db_has_slow_sql(checks) -> bool:
    """本轮是否存在可展示的慢 SQL 明细。"""
    return any(
        getattr(check, "slow_queries", None) for check in checks
    )


def _slow_sql_unavailable_note(check) -> str:
    """实例**拿不到慢 SQL 明细**时的说明文案（能拿到或确实没有时返回空串）。

    唯一来源是 `metrics["慢SQL"]`：采集侧对「不可得」写成
    「明细不可得（digest 表已满，已折叠 2616 条）」（见 `db_checkers`），而**确实没有**
    慢 SQL 时才写「无」。报告据此决定要不要渲染说明——不这样做，digest 表已满的实例会在
    报告里对慢 SQL **完全沉默**（TopN 分区整段消失），读者会误以为"没有慢 SQL"。
    判定本身在 `slow_sql_format.slow_sql_unavailable_note`（桌面端面板共用同一处）。
    """
    metrics = getattr(check, "metrics", None)
    value = metrics.get("慢SQL") if isinstance(metrics, dict) else None
    return slow_sql_unavailable_note(value)


def _db_has_slow_sql_note(checks) -> bool:
    """本轮是否有实例**拿不到**慢 SQL 明细（需要渲染说明而不是整段跳过）。"""
    return any(_slow_sql_unavailable_note(check) for check in checks)


def _slow_sql_summary_bar(summary) -> str:
    """段内汇总条：红/黄/青条数与最慢耗时（一眼看轻重）。"""
    return (
        '<p class="slow-summary">本轮：'
        f'<span class="slow-tier-severe">红 {summary["severe"]}</span> · '
        f'<span class="slow-tier-notice">黄 {summary["notice"]}</span> · '
        f'<span class="slow-tier-fine">青 {summary["fine"]}</span> · '
        f'共 {summary["total"]} 条'
        f' · 最慢 <b>{escape(format_millis(summary["worst_ms"]))}</b></p>'
    )


def _slow_sql_table(rows) -> str:
    """慢 SQL 明细表：阶梯色 + 合并列 + SQL 全文进 title（离线报告含 JS 复制）。"""
    out = [
        '<table class="grid"><thead><tr>'
        "<th>SQL 模板</th><th>归因</th><th>库</th><th>执行次数</th><th>平均耗时</th>"
        "<th>最大耗时</th><th>扫描 / 返回</th><th>首次 → 最近</th><th>趋势</th>"
        "</tr></thead><tbody>"
    ]
    for row in rows:
        out.append(f'<tr class="slow-{escape(row["tier"])}">')
        out.append(
            f'<td title="{escape(row["sql_full"])}">'
            f'<details class="slow-sql" open>'
            f'<summary>{escape(row["sql_short"])}</summary>'
            f'<pre>{escape(row["sql_full"])}</pre>'
            f'<button class="copy-btn" title="选中复制">📋</button>'
            f'</details></td>'
        )
        attr_text = "、".join(row.get("attributions") or []) or "-"
        out.append(f'<td title="{escape(attr_text)}">{escape(attr_text)}</td>')
        out.append(f'<td>{escape(row["schema"])}</td>')
        out.append(f'<td>{escape(row["count_text"])}</td>')
        out.append(f'<td>{escape(row["avg_text"])}</td>')
        out.append(f'<td>{escape(row["max_text"])}</td>')
        out.append(f'<td>{escape(row["rows_text"])}</td>')
        out.append(f'<td>{escape(row["seen_text"])}</td>')
        out.append(f'<td>{escape(_slow_sql_trend_text(row["trend"]))}</td>')
        out.append("</tr>")
    out.append("</tbody></table>")
    return "".join(out)


def _slow_sql_trend_text(trend) -> str:
    """趋势三态：▲ 上升 N% / ▼ 下降 N% / · 首次出现（无历史）。

    跨轮次数突增（``spike``，判定在 ``slow_sql_view``，逻辑单源）只在此追加说明文案——
    与 ``status`` 独立：status 是「耗时」涨跌，spike 是「次数」突增，两者可同时出现。
    """
    status = trend.get("status")
    if status == "new":
        text = "· 首次出现"
    else:
        delta = trend.get("delta_pct")
        if status == "up":
            text = f"▲ 上升 {delta:.0f}%"
        elif status == "down":
            text = f"▼ 下降 {abs(delta):.0f}%"
        else:
            text = "· 持平"
    if trend.get("spike"):
        text += (
            f"；⚠ 次数突增（上轮 {trend.get('prev_count')} → "
            f"本轮 {trend.get('count')} 条）"
        )
    return text


def _slow_sql_rest_block(rows) -> str:
    """其余条目：2026-12-09 全平铺——标题 + 表格直接铺开，不折叠。

    （旧版用 ``<details>`` 折叠；设计稿要求报告内容全部平铺，故改为常显小标题
    + 明细表，SQL 全文仍由单元格内 ``<details open>`` 承载，避免撑爆行高。）"""
    return (
        '<h4 class="rest-title">其余 '
        f"{len(rows)} 条</h4>"
        f"{_slow_sql_table(rows)}"
    )


# ---------------------------------------------------------------------------
# 表空间明细（2026-11-19）：汇总行已随 metrics 进实例卡片网格（自动铺排，零改动），
# 这里只渲染表级 TopN——与慢 SQL 区块同构（分组 <h4> + 表格 + CSS-only 折叠块），
# 复用 .grid / .slow-sql 既有 CSS，零新增样式。
# ---------------------------------------------------------------------------


def _db_has_table_stats(checks) -> bool:
    """本轮是否存在可展示的表空间明细（采集侧已按 TopN 截断，此处不再切分）。"""
    return any(getattr(check, "table_stats", None) for check in checks)


#: 报告层表空间明细最多铺多少行（2026-12-09：节省报告篇幅）。采集侧 TopN=20
#: 不变，报告只展示前 10 行；余量在 `_table_stats_rest_block` 里给条数说明。
REPORT_TABLE_STATS_TOP_N = 10


def _table_stats_table(entries) -> str:
    """表空间明细表：列集**动态**——本实例有任一表的碎片空间（DATA_FREE）才渲染
    碎片列（Doris 无此口径 → 五列）；按总占用降序由采集侧 SQL 保证，这里不再排序。
    值 → 文本单源 `iims_server/core/table_stats_format`（与 Web 一览页共用，不许另写一份）。

    2026-12-09 起报告层只铺前 `REPORT_TABLE_STATS_TOP_N` 行，与 Web 一览页
    （仍按采集侧 TopN 全列）口径不同——报告追求精简，一览页追求完整。"""
    entries = list(entries)[:REPORT_TABLE_STATS_TOP_N]
    show_free = any(entry.data_free_bytes is not None for entry in entries)
    out = [
        '<table class="grid"><thead><tr>'
        "<th>表名</th><th>记录数(估算)</th><th>数据空间(MB)</th><th>索引空间(MB)</th>"
        "<th>总空间(MB)</th>"
    ]
    if show_free:
        out.append("<th>碎片空间(MB)</th>")
    out.append("</tr></thead><tbody>")
    for entry in entries:
        cells = [
            f"<td>{escape(entry.table_name)}</td>",
            f"<td>{_table_rows_text(entry.table_rows)}</td>",
            f"<td>{_format_mb(entry.data_bytes)}</td>",
            f"<td>{_format_mb(entry.index_bytes)}</td>",
            f"<td>{_format_mb(_total_bytes(entry.data_bytes, entry.index_bytes))}</td>",
        ]
        if show_free:
            cells.append(f"<td>{_format_mb(entry.data_free_bytes)}</td>")
        out.append("<tr>" + "".join(cells) + "</tr>")
    out.append("</tbody></table>")
    return "".join(out)


def _table_stats_rest_block(check) -> str:
    """报告只铺前 `REPORT_TABLE_STATS_TOP_N` 行，其余表给条数说明（2026-12-09
    全平铺：不再是「点击展开」折叠块，余下均为更小的表，逐张列出没有信息量）。
    ``table_stats_total`` 缺失或坏形状时不渲染。"""
    total = getattr(check, "table_stats_total", None)
    if not isinstance(total, int) or isinstance(total, bool):
        return ""
    shown = min(len(check.table_stats), REPORT_TABLE_STATS_TOP_N)
    rest = total - shown
    if rest <= 0:
        return ""
    return (
        '<p class="rest-note">仅展示总占用最大的前 '
        f"{shown} 张表；其余 {rest} 张的占用已计入实例卡片「表统计」"
        "的汇总值，均为更小的表。</p>"
    )


#: 顶部三栏概览卡片的展示顺序与语义类：(panel 钩子类, 中文标题)。
_OVERVIEW_PANELS = (
    ("panel-app", "应用巡检"),
    ("panel-db", "数据库巡检"),
    ("panel-host", "主机巡检"),
)


def _overview_panel_state(report_section, db_section, host_section) -> dict:
    """统计三个板块各自的 ok/fail/warn 数。

    Args:
        report_section: InspectionReport 或 None
        db_section: DbInspectionReport 或 None
        host_section: 主机字典（含 'hosts'）或 None

    Returns:
        {板块名: {"ok": N, "fail": N, "warn": N}, ...}

    只有「实际有数据」的板块才会进入概览——``db_section`` 没采集到任何实例、
    ``host_section`` 里没有主机，都不出卡片（与「不渲染数据库分区」的口径一致）。
    """
    states = {}
    if report_section is not None and report_section.checks:
        states["应用巡检"] = {
            "ok": report_section.ok_count(),
            "fail": report_section.fail_count(),
            "warn": report_section.warn_count(),
        }
    if db_section is not None and db_section.checks:
        states["数据库巡检"] = {
            "ok": db_section.ok_count(),
            "fail": db_section.fail_count(),
            "warn": db_section.warn_count(),
        }
    if host_section is not None:
        rows = host_section.get("hosts") or []
        if rows:
            ok, fail, warn = 0, 0, 0
            for host in rows:
                kind = host_verdict(host.get("summary")).kind
                if kind == KIND_UNKNOWN:
                    fail += 1
                elif kind in (KIND_WATCH, KIND_BAD):
                    warn += 1
                else:
                    ok += 1
            states["主机巡检"] = {"ok": ok, "fail": fail, "warn": warn}
    return states


def _trend_current(report, db_report, hosts) -> dict:
    """趋势对比用的"本次"统计：字段名与历史条目一致（http_*/db_*/host_*）。

    ok/fail/warn 从 `_overview_panel_state` 派生——**绝不**另写一份板块计数逻辑，
    否则顶部概览卡片与趋势对比会对同一轮给出两个数字。

    `*_total` 是**清单规模**，从各自的对象直数（`report.total()` /
    `len(db_report.checks)` / `len(hosts["hosts"])`），**不是** ok+fail+warn：
    http/db 的 `warn` 是"ok 之上的黄标"、与 `ok` **重叠**，求和会把 2 个实例算成 3 个
    （趋势区于是凭空写出「数据库巡检新增 1 个目标」）。
    """
    states = _overview_panel_state(report, db_report, hosts)
    empty = {"ok": 0, "fail": 0, "warn": 0}
    app = states.get("应用巡检", empty)
    db = states.get("数据库巡检", empty)
    host = states.get("主机巡检", empty)
    # 与 `_render_health_score` 的"目标数"同源：即使某个板块没进概览（没有数据），
    # 这里也照实给 0，不靠"板块是否存在"来推断规模。
    http_total = report.total() if report else 0
    db_total = len(db_report.checks) if db_report else 0
    host_total = len(hosts.get("hosts") or []) if hosts else 0
    return {
        "http_ok": app["ok"], "http_fail": app["fail"], "http_warn": app["warn"],
        "http_total": http_total,
        "db_ok": db["ok"], "db_fail": db["fail"], "db_warn": db["warn"],
        "db_total": db_total,
        "host_ok": host["ok"], "host_fail": host["fail"], "host_warn": host["warn"],
        "host_total": host_total,
    }


def _overview_card(panel_key: str, name: str, stats: dict) -> str:
    """单个板块的概览卡片 HTML。

    配色按"最重的结论"决定：fail → 红色顶边；warn → 黄色；否则绿色。
    ``panel_key`` 是该板块的语义类（``panel-app`` / ``panel-db`` / ``panel-host``），
    供外层 CSS 钩子和断言使用。
    """
    ok, fail, warn = stats["ok"], stats["fail"], stats["warn"]
    if fail:
        accent = "#b4232a"
        severity_cls = "panel-fail"
    elif warn:
        accent = "#a8761b"
        severity_cls = "panel-warn"
    else:
        accent = "#1f7a4d"
        severity_cls = "panel-ok"
    return (
        # 卡片就是 `<td>` 本身：同一 `<tr>` 里的单元格**天然等高**，三张卡因此自动齐平。
        # 早先把卡片做成单元格里的 `<div>`、再给 div `height:100%` —— 实测无效
        # （td 确实等高，但 div 撑不满），只有两行指标的数据库/主机卡会比三行的应用卡矮一截。
        f'<td class="overview-card {panel_key} {severity_cls}" '
        f'style="border-top: 3px solid {accent};">'
        f'<div class="overview-name">{escape(name)}</div>'
        f'<div class="overview-num ok">{ok}</div>'
        f'<div class="overview-label">正常</div>'
        + (f'<div class="overview-num fail">{fail}</div>'
           f'<div class="overview-label">异常</div>' if fail else "")
        + (f'<div class="overview-num warn">{warn}</div>'
           f'<div class="overview-label">预警</div>' if warn else "")
        + "</td>"
    )


def _render_overview_cards(report, db_report, hosts) -> str:
    """顶部概览卡片：应用/数据库/主机。"""
    states = _overview_panel_state(report, db_report, hosts)
    if not states:
        return ""
    cells = "".join(
        _overview_card(panel_key, name, states[name])
        for panel_key, name in _OVERVIEW_PANELS
        if name in states
    )
    return f'<table class="overview-cards"><tr>{cells}</tr></table>'


#: 健康评分的扣分权重：异常/失败按板块加权（spec §3.2）。
#: 数据库每个异常扣 10 分（影响最大），主机每个异常扣 3 分（影响最小），应用居中。
_HEALTH_WEIGHTS = {"应用巡检": 5, "数据库巡检": 10, "主机巡检": 3}


def _compute_health_score(states: dict) -> int:
    """根据各板块 ok/fail/warn 统计计算 0~100 健康评分。

    公式：100 - sum(板块异常数 * 权重)；下限 0。
    """
    score = 100
    for name, stats in states.items():
        weight = _HEALTH_WEIGHTS.get(name, 5)
        score -= stats["fail"] * weight
    return max(0, score)


def _health_grade(score: int) -> tuple[str, str]:
    """评分等级→(等级名, 颜色)；spec §3.2：≥95 优秀/绿，80-94 良好/青，60-79 一般/黄，<60 较差/红。"""
    if score >= 95:
        return ("优秀", "#1f7a4d")
    if score >= 80:
        return ("良好", "#2f8f8f")
    if score >= 60:
        return ("一般", "#a8761b")
    return ("较差", "#b4232a")


def _health_summary(states: dict, total_targets: int) -> str:
    """根据板块状态生成一句话总结（spec §3.2 风格）。"""
    failed_panels = [name for name, s in states.items() if s["fail"] > 0]
    warn_panels = [name for name, s in states.items() if s["warn"] > 0 and s["fail"] == 0]

    if not failed_panels and not warn_panels:
        return f"所有系统运行正常，本次巡检共检查 {total_targets} 个目标。"
    if failed_panels:
        names = "、".join(failed_panels)
        return f"{names}存在异常，请及时处理。本次巡检共检查 {total_targets} 个目标。"
    names = "、".join(warn_panels)
    return f"{names}存在预警，建议关注。本次巡检共检查 {total_targets} 个目标。"


def _render_health_score(report, db_report, hosts) -> str:
    """健康评分徽章 + 一句话总结（spec §3.2）。"""
    states = _overview_panel_state(report, db_report, hosts)
    if not states:
        return ""
    total = (
        (report.total() if report else 0)
        + (len(db_report.checks) if db_report else 0)
        + (len(hosts.get("hosts") or []) if hosts else 0)
    )
    score = _compute_health_score(states)
    grade, color = _health_grade(score)
    summary = _health_summary(states, total)
    return f'''<table class="health-score-row"><tr>
<td class="health-badge-cell">
<div class="health-badge" style="background: {color};">
<div class="health-num">{score}</div>
<div class="health-grade">{escape(grade)}</div>
</div>
</td>
<td class="health-summary-cell"><div class="health-summary">{escape(summary)}</div></td>
</tr></table>'''


#: 趋势对比中各板块对应"当前/历史"的字段映射
#: （应用→http_*, 数据库→db_*, 主机→host_*；第 4 项是**清单规模** `*_total`）。
_TREND_PANEL_KEYS = (
    ("应用巡检", ("http_ok", "http_fail", "http_warn", "http_total")),
    ("数据库巡检", ("db_ok", "db_fail", "db_warn", "db_total")),
    ("主机巡检", ("host_ok", "host_fail", "host_warn", "host_total")),
)


def _compute_trend_diff(current: dict, history: list) -> list[tuple[str, str, str]]:
    """计算本次 vs 历史最近一次的差异。

    三条比较互相独立：

    - 异常 / 预警条数：直接比 ok/fail/warn；
    - **清单规模**：比 `*_total`（**绝不**比 ``ok+fail+warn``——http/db 的 warn 与 ok
      重叠，求和会把"2 个实例里有 1 个带预警"算成 3，凭空写出"新增 1 个目标"）。
      规模变了是**范围**变化（加了目标 / 删了目标），不是结论变差。
      历史条目**没有** `*_total` 时不写这一行：拿不到"上次几个"就无从谈新增/减少。

    Returns: [(板块名, 变化描述, 颜色类), ...]
    """
    if not history:
        return [("无历史巡检数据", "history-missing", "muted")]
    last = history[0]  # history 已按倒序，最新的在最前
    diffs = []
    for panel, keys in _TREND_PANEL_KEYS:
        fail_now = current.get(keys[1], 0)
        warn_now = current.get(keys[2], 0)
        fail_prev = last.get(keys[1], 0)
        warn_prev = last.get(keys[2], 0)
        # `.get(..., 0)` 是防御：老响应 / 手工拼的历史 dict 可能没有 `*_total`
        # （真实历史由 DAO 的 `recent_completed_runs` 给，恒有这个键）。
        total_now = current.get(keys[3], 0)
        total_prev = last.get(keys[3], 0)
        parts = []
        if fail_now != fail_prev:
            if fail_now > fail_prev:
                parts.append(f"▲ {panel}新增 {fail_now - fail_prev} 项异常（上次 {fail_prev} → 本次 {fail_now}）")
            else:
                parts.append(f"▼ {panel}减少 {fail_prev - fail_now} 项异常（上次 {fail_prev} → 本次 {fail_now}）")
        if warn_now != warn_prev:
            if warn_now > warn_prev:
                parts.append(f"▲ {panel}新增 {warn_now - warn_prev} 项预警（上次 {warn_prev} → 本次 {warn_now}）")
            else:
                parts.append(f"▼ {panel}减少 {warn_prev - warn_now} 项预警（上次 {warn_prev} → 本次 {warn_now}）")
        # 清单规模**两边都给得出**才敢下结论：历史缺 `*_total` 时"上次几个"是未知的，
        # 把它当成 0 就会写出「上次 0 → 本次 4」这种凭空造出来的假话（正是这次要修的毛病）。
        if keys[3] in current and keys[3] in last and total_now != total_prev:
            if total_now > total_prev:
                parts.append(f"▲ {panel}新增 {total_now - total_prev} 个目标（上次 {total_prev} → 本次 {total_now}）")
            else:
                parts.append(f"▼ {panel}减少 {total_prev - total_now} 个目标（上次 {total_prev} → 本次 {total_now}）")
        if parts:
            diffs.extend((panel, p, "trend-change") for p in parts)
    return diffs


def _render_trend_section(trend_history: list | None, report, db_report, hosts) -> str:
    """趋势对比区：本次（现算）vs 历史最近一次（`trend_history[0]`）。"""
    if not trend_history:
        return ""
    current = _trend_current(report, db_report, hosts)
    diffs = _compute_trend_diff(current, trend_history)
    if not diffs:
        body = '<div class="trend-no-change">所有板块与上次巡检结果一致，本次无变化。</div>'
    elif len(diffs) == 1 and diffs[0][1] == "无历史巡检数据":
        body = f'<div class="trend-no-change">{diffs[0][0]}，无法对比趋势。</div>'
    else:
        items = "".join(
            f'<li class="{cls}">{escape(text)}</li>'
            for _panel, text, cls in diffs
        )
        body = f'<ul class="trend-list">{items}</ul>'
    return f'<div class="trend-section"><h3 class="trend-title">趋势对比（与最近一次巡检）</h3>{body}</div>'


# ---------------------------------------------------------------------------
# 「AI 摘要」区块（2026-11-19 规划稿 S1）：大模型生成的管理层摘要，keyword-only
# ``ai_summary`` 参数，照 flink/k8s 分区的「None 则整段不出现」模式——未启用 AI
# 的项目输出与旧版**逐字节一致**。AI 是解读层：区块只展示文本与不可得原因，
# 绝不携带任何判定口径（verdict / 阈值仍由 core 现算，规划稿 §5 不建议清单第 2 条）。
# ---------------------------------------------------------------------------

#: 区块样式独立成常量、拼在 `_HTML_STYLE` 之后：避免往巨型样式字符串里插段。
# AI 摘要配色同样双主题：浅色保留原紫色系（品牌 AI 色），深色下换成柔和蓝紫保证对比度。
# 用独立的 --r-ai-* 令牌，与正文 --r-* 令牌分开，两主题各自成档。
_AI_SUMMARY_TOKENS = (
    ":root{--r-ai-border:#d9d2f0;--r-ai-bar:#7c5cd6;--r-ai-bg:#faf8ff;"
    "--r-ai-ink:#4c3a99;--r-ai-badge:#5b43b8;--r-ai-badge-bd:#c9bdf0;--r-ai-note:#8a8598;}"
    "html[data-theme=\"dark\"]{--r-ai-border:#30363d;--r-ai-bar:#a371f7;--r-ai-bg:#161b22;"
    "--r-ai-ink:#d2a8ff;--r-ai-badge:#bc8cff;--r-ai-badge-bd:#6e4ea8;--r-ai-note:#8b949e;}"
)
_AI_SUMMARY_STYLE = (
    _AI_SUMMARY_TOKENS +
    ".ai-summary{border:1px solid var(--r-ai-border);border-left:4px solid var(--r-ai-bar);"
    "border-radius:8px;padding:12px 18px;margin:16px 0;background:var(--r-ai-bg);}"
    ".ai-summary-head{display:flex;align-items:center;gap:10px;margin:2px 0 8px;}"
    ".ai-summary-head h2{margin:0;font-size:16px;color:var(--r-ai-ink);}"
    ".ai-badge{font-size:12px;color:var(--r-ai-badge);border:1px solid var(--r-ai-badge-bd);"
    "border-radius:10px;padding:1px 9px;white-space:nowrap;}"
    ".ai-summary p{margin:4px 0;line-height:1.7;}"
    ".ai-summary-note{color:var(--r-ai-note);font-size:12px;margin-top:8px;}"
    ".ai-summary-unavailable{color:var(--r-ai-note);}"
)


def _render_ai_summary(ai_summary: dict | None) -> str:
    """「AI 摘要」区块 HTML；``None`` / 空载荷返回空串（整段不出现）。

    ``ai_summary`` 形状（`iims_server.ai_advisor` 装配，重建路径从缓存行还原）::

        {"status": "ok"|"unavailable", "content": str, "reason": str,
         "model": str, "generated_at": str}

    - ``status='ok'`` → 正文逐行成段；
    - ``status='unavailable'`` → 「AI 解读不可得：原因」（配置了模型但调用失败时的
      如实降级，规划稿 §4.5；"拿不到的不造假" 同款口径）；
    - 拿不到 status/content/reason 任一有效值 → 空串（整段消失，绝不渲染空壳）。
    """
    if not ai_summary:
        return ""
    status = str(ai_summary.get("status") or "")
    content = str(ai_summary.get("content") or "").strip()
    reason = str(ai_summary.get("reason") or "").strip()
    if status == "ok" and content:
        body = "".join(
            f"<p>{escape(line.strip())}</p>"
            for line in content.splitlines()
            if line.strip()
        )
    elif reason:
        body = f'<p class="ai-summary-unavailable">AI 解读不可得：{escape(reason)}</p>'
    else:
        return ""
    model = str(ai_summary.get("model") or "").strip()
    model_note = f" · {escape(model)}" if model else ""
    return (
        '<section class="ai-summary">'
        '<div class="ai-summary-head"><h2>AI 摘要</h2>'
        f'<span class="ai-badge">AI 生成{model_note}</span>'
        "</div>"
        f"{body}"
        '<p class="ai-summary-note">以上内容由大模型根据本轮巡检数据自动生成，'
        "仅供参考；结论与口径以本报告数据为准。</p>"
        "</section>"
    )


def _panel_should_open(panel_states: dict, panel_name: str) -> bool:
    """某个板块是否有异常或预警——是则 details 自动展开。"""
    s = panel_states.get(panel_name, {})
    return bool(s.get("fail", 0)) or bool(s.get("warn", 0))


def _panel_summary_badge(panel_states: dict, panel_name: str) -> str:
    """板块的 summary 标识：返回显示文字（含图标）。

    例如：'🔴 应用巡检详情 2 项异常' 或 '✅ 主机巡检详情'
    """
    s = panel_states.get(panel_name, {"ok": 0, "fail": 0, "warn": 0})
    if s.get("fail", 0):
        icon = "🔴"
        desc = f" {s['fail']} 项异常"
    elif s.get("warn", 0):
        icon = "🟡"
        desc = f" {s['warn']} 项预警"
    else:
        icon = "✅"
        desc = ""
    return f"{icon} {panel_name}详情{desc}"


def _wrap_details(title: str, open_attr: bool, body_html: str) -> str:
    """把板块内容平铺成一个带标题条的 ``<section>``（2026-12-09 全平铺）。

    旧版用 ``<details>`` + ``<summary>`` 折叠、异常时自动 open；设计稿确认报告
    应「全部内容平铺、不折叠」，故改为 ``<section>`` + 常显标题条，正文直接铺开。

    ``open_attr`` 形参保留以兼容既有调用点（异常/正常的徽标语义仍由 title 里的
    🔴/🟡 承担），平铺模式下不再有折叠含义，故忽略。
    """
    return (
        '<section class="panel-flat">'
        f'<div class="panel-summary">{escape(title)}</div>'
        f"{body_html}</section>"
    )


def render_html(
    report: InspectionReport,
    db_report: DbInspectionReport | None = None,
    project_name: str = "",
    hosts: dict | None = None,
    slow_sql_trend: dict | None = None,
    trend_history: list | None = None,
    host_trends: dict | None = None,
    *,
    flink_report: dict | None = None,
    rocketmq_report: dict | None = None,
    k8s_report: dict | None = None,
    ai_summary: dict | None = None,
    theme: str = "light",
) -> str:
    """把巡检结果渲染为自包含的中文 HTML（内联 CSS，可直接离线查看/发送）。

    project_name 非空时在标题、所属项目行与页脚标注项目名；
    为空时输出与"单项目/无项目"时代逐字一致（向后兼容）。

    ``slow_sql_trend`` 的形状：``{实例名: {sql_template: {"prev_max_ms": float}}}``；
    `None` 或某一条查询失败时该条退化为「首次出现」，不影响整份报告。

    ``trend_history`` 是最近几次**已完成**轮次的统计摘要（最新在最前，字段
    ``http_*/db_*/host_*`` 与清单规模 ``*_total``）；非空时渲染趋势对比区。"本次"由
    core 用 ``report`` / ``db_report`` / ``hosts`` 现算（:func:`_trend_current`），
    **调用方只给历史**。``*_total`` 比的是清单规模，别拿 ``ok+fail+warn`` 顶替
    （warn 与 ok 重叠，会把 2 个实例算成 3 个）。

    ``flink_report`` 是数据同步巡检分区（Flink CDC 链路卡片，2026-11-08 设计 §7）；
    ``None`` / 空（没登记链路的项目）时**整个分区不出现**——输出与旧版逐字节一致
    （keyword-only：桌面端既有的位置调用不受影响）。

    ``rocketmq_report`` 是 RocketMQ 巡检分区（消息队列集群卡片，2026-11-09 设计 §8）；
    同样 keyword-only、空时整个分区不出现（设计 §9 P0 DoD 第 ⑥ 条：逐字节一致）。

    ``k8s_report`` 是 K8s 集群巡检分区（K8s 集群卡片，0024 迁移）；同样 keyword-only、
    空时整个分区不出现。

    ``ai_summary`` 是「AI 摘要」区块载荷（2026-11-19 规划稿 S1，形状见
    `_render_ai_summary`）；``None`` = 未启用 AI，区块整段不出现、与旧版逐字节一致。

    ``theme`` 是报告配色（2026-12-09 双主题）：``"light"``（默认）= 极简数据风，
    输出与主题化之前逐字节一致（`<html>` 不带属性、守卫 `test_report` 钉着）；
    ``"dark"`` = 运维指挥中心风，仅给 `<html>` 加 `data-theme="dark"`——两份主题共用
    同一份内联 CSS（结构不变），配色全走 `--r-*` / `--r-ai-*` 令牌，数据/指标口径零改动。
    """
    esc = escape
    # 不再预先算 `total`：V2 撤掉了报头徽标、页脚「共 N 个目标」与元信息表「目标数」三处，
    # 全篇唯一还需要"总数"的地方是趋势对比（由 `_trend_current` 自己按板块现算）。
    ok_count = report.ok_count()
    fail_count = report.fail_count()
    warn_count = report.warn_count()
    started_local = report.started_at.astimezone()
    project_label = (project_name or "").strip()

    parts: list[str] = []
    parts.append("<!DOCTYPE html>")
    # 浅色（默认）保持 `<html lang="zh-CN">` 逐字节不变；深色才挂 data-theme 属性。
    parts.append('<html lang="zh-CN" data-theme="dark">' if theme == "dark" else '<html lang="zh-CN">')
    parts.append("<head>")
    parts.append('<meta charset="utf-8">')
    parts.append('<meta name="viewport" content="width=device-width, initial-scale=1">')
    if project_label:
        parts.append(
            f"<title>IIMS 智能巡检系统报告 · {esc(project_label)} - "
            f"{started_local:%Y-%m-%d}</title>"
        )
    else:
        parts.append(f"<title>IIMS 智能巡检系统报告 - {started_local:%Y-%m-%d}</title>")
    # 样式随区块**条件拼接**：未启用 AI 的项目连 .ai-summary 样式都不进内联 CSS——
    # 否则输出与旧版不再逐字节一致（flink P0 DoD ⑥ 同款守卫）。
    ai_html = _render_ai_summary(ai_summary)
    parts.append(f"<style>{_HTML_STYLE}{_AI_SUMMARY_STYLE if ai_html else ''}</style>")
    parts.append("</head>")
    parts.append("<body>")
    parts.append("<main>")

    # —— 报头 ——
    # 右上角的「目标数」徽标已去掉：V2 顶部三栏概览卡片分别给出应用/数据库/主机的结论，
    # 一个笼统的"目标数"（既不含实例也不含主机，与三块的数字对不上）只会让人误读。
    parts.append('<section class="masthead">')
    parts.append('<div class="eyebrow">Daily HTTPS Inspection</div>')
    parts.append("<h1>IIMS 智能巡检系统报告</h1>")
    parts.append(
        f'<div class="mast-meta">{started_local:%Y-%m-%d} · 巡检开始 '
        f"{started_local:%H:%M:%S}</div>"
    )
    parts.append("</section>")

    # —— 顶部三栏概览卡片（报头下方、元信息上方，见 spec §3.1）——
    overview_html = _render_overview_cards(report, db_report, hosts)
    if overview_html:
        parts.append(overview_html)

    # —— 健康评分 + 一句话总结（spec §3.2）——
    health_html = _render_health_score(report, db_report, hosts)
    if health_html:
        parts.append(health_html)

    # —— AI 摘要（S1，2026-11-19 规划稿）：None = 未启用 AI，整段不出现——
    # 与旧版输出逐字节一致（keyword-only 参数，桌面端既有位置调用不受影响）。
    if ai_html:
        parts.append(ai_html)

    # —— 趋势对比区（spec §3.3）——
    trend_html = _render_trend_section(trend_history, report, db_report, hosts)
    if trend_html:
        parts.append(trend_html)

    parts.append('<div class="body">')

    # —— 元信息 ——
    parts.append('<table class="meta"><tbody>')
    if project_label:
        parts.append(
            f'<tr><td class="k">所属项目</td>'
            f'<td class="v">{esc(project_label)}</td></tr>'
        )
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
    # 「目标数」一行已去掉（与顶部三栏概览卡片重复，且只数 应用巡检、与三块对不上；
    # 分系统的目标数在下方「各系统汇总」里仍按系统给出，那里是有意义的）。
    if report.stopped:
        parts.append(
            '<tr class="stopped"><td class="k">巡检状态</td>'
            "<td class=\"v\">已手动停止（仅完成部分目标）</td></tr>"
        )
    parts.append("</tbody></table>")

    # 汇总卡片 + 汇总表格两块已删除：它们的数字与顶部三栏概览卡片重复，用户要"简洁"。
    # 保留元信息表（所属项目/起止时间/巡检状态 不在别处）与「各系统汇总」（按系统拆分）。

    # —— 各系统汇总（按系统给出目标数/正常/异常/预警） ——
    grouped = _group_by_system(report.checks)
    parts.append('<hr class="section-divider">')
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

    # —— 应用巡检明细（按系统分组，平铺在 section 标题条下） ——
    panel_states = _overview_panel_state(report, db_report, hosts)
    http_open = _panel_should_open(panel_states, "应用巡检")
    http_title = _panel_summary_badge(panel_states, "应用巡检")
    http_body_parts: list[str] = []
    if not grouped:
        http_body_parts.append('<p class="section-empty">本次巡检无可展示的目标。</p>')
    for system, sys_checks in grouped:
        sys_total, sys_ok, sys_fail, sys_warn = _sys_counts(sys_checks)
        http_body_parts.append(
            f'<h3 class="sys-title">{esc(system)}'
            f'<span class="sys-stats">共 {sys_total} 项 · 正常 {sys_ok} · '
            f"异常 {sys_fail} · 预警 {sys_warn}</span></h3>"
        )
        http_body_parts.append(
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
            http_body_parts.append(f'<tr class="row-{cls}">')
            http_body_parts.append(f"<td>{esc(app_of(check.target.name))}</td>")
            http_body_parts.append(f'<td class="url">{esc(check.target.url)}</td>')
            http_body_parts.append(
                f'<td><span class="badge badge-{cls}">{conclusion}</span></td>'
            )
            http_body_parts.append(
                f"<td>{status}</td><td>{elapsed}</td><td>{dns}</td><td>{cert}</td><td>{note}</td>"
            )
            http_body_parts.append("</tr>")
        http_body_parts.append("</tbody></table>")

    parts.append(_wrap_details(http_title, http_open, "".join(http_body_parts)))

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

    # —— 数据库巡检（可选分区：与 HTTP 部分独立汇总，平铺在 section 标题条下） ——
    db_checks = db_report.checks if db_report is not None else []
    if db_checks:
        db_grouped = _db_group_by_system(db_checks)
        db_body_parts: list[str] = []
        db_body_parts.append(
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
            db_body_parts.append(
                f'<tr class="{row_cls}"><td>{esc(system)}</td>'
                f"<td>{sys_total}</td><td>{sys_ok}</td>"
                f"<td>{sys_fail}</td><td>{sys_warn}</td></tr>"
            )
        if len(db_grouped) > 1:
            db_total, db_ok, db_fail, db_warn = _db_sys_counts(db_checks)
            db_body_parts.append(
                '<tr class="row-total"><td>合计</td>'
                f"<td>{db_total}</td><td>{db_ok}</td>"
                f"<td>{db_fail}</td><td>{db_warn}</td></tr>"
            )
        db_body_parts.append("</tbody></table>")
        for system, sys_checks in db_grouped:
            sys_total, sys_ok, sys_fail, sys_warn = _db_sys_counts(sys_checks)
            db_body_parts.append(
                f'<h3 class="sys-title">{esc(system)}'
                f'<span class="sys-stats">共 {sys_total} 实例 · 正常 {sys_ok} · '
                f"异常 {sys_fail} · 容量预警 {sys_warn}</span></h3>"
            )
            # 明细 = 每实例一张卡片（指标网格自动铺排），不再是 7 列宽表：
            # 「关键指标」一栏要塞 8~12 个指标，挤成一段没结构的散文（见 _db_card 注释）。
            db_body_parts.append(
                '<div class="db-cards">'
                + "".join(_db_card(check) for check in sys_checks)
                + "</div>"
            )

        # 资源指标口径说明：避免把「数据库自带口径」误读成主机级指标
        db_body_parts.append(
            '<p class="section-empty">资源指标说明：磁盘/内存/CPU 一律取数据库自带口径'
            "——Doris 来自 SHOW BACKENDS（BE 数据盘余量与 BE 进程内存，非整机）；"
            "Redis 的内存为 used_memory、CPU 为累计秒数（非占用率）；"
            "MySQL 只能给出缓冲池占用率。主机级 CPU/内存/磁盘需 OS 侧采集，"
            "本报告不提供；未列出的指标即表示该数据库拿不到。"
            "表空间统计的记录数为存储引擎<strong>估算值</strong>（information_schema"
            " 统计含缓存延迟，可能与真实行数有偏差），表级总占用与「数据容量」同口径"
            "（DATA_LENGTH + INDEX_LENGTH）。</p>"
        )

        # —— 慢 SQL TopN 明细（按实例分块；有明细或**明细不可得**时都要渲染） ——
        if _db_has_slow_sql(db_checks) or _db_has_slow_sql_note(db_checks):
            from .slow_sql_view import build_slow_sql_view

            db_body_parts.append("<h3>慢 SQL TopN</h3>")
            db_body_parts.append(
                '<p class="section-empty">数据源：MySQL 取 performance_schema，'
                "只采集「分析窗口」内仍在执行的慢 SQL（存留行的次数/平均/最慢仍为"
                "实例启动以来累计）；Doris 取 __internal_schema.audit_log"
                "（分析窗口，自然日对齐，需开启审计日志）。"
                "窗口全局可配（今天 / 近 7 天 / 近 30 天，默认近 7 天），"
                "在「数据库巡检」页设置；本轮实际窗口见各实例的「慢SQL」指标值。"
                "SQL 已归一为模板（不含参数值）；「-」表示该数据库不提供该项指标。"
                "<br>分档（按最慢耗时）：青 &lt;1s · 黄 1–5s · 红 ≥5s。"
                "注意 MySQL 的「最慢」是<strong>实例启动以来</strong>的最慢一次，"
                "仍在执行的语句其历史尖峰会保留——已不在窗口内执行的语句不再采集，"
                "请结合趋势判断。"
                "<br>MySQL 的明细来自 performance_schema 的 digest 表；"
                "该表容量（performance_schema_digests_size）用尽后新语句会被折叠，"
                "此时只给得出「不可得」的说明，不会拿 0 冒充「没有慢 SQL」。</p>"
            )
            for system, sys_checks in db_grouped:
                for check in sys_checks:
                    entries = getattr(check, "slow_queries", None) or []
                    if not entries:
                        # 拿不到明细也要出声：否则读者会把「采不到」读成「没有」
                        note = _slow_sql_unavailable_note(check)
                        if not note:
                            continue
                        db_body_parts.append(
                            f'<h4 class="sys-title">'
                            f"{esc(app_of(check.instance.name))}</h4>"
                        )
                        # 处置办法必须写在**报告里**：这类实例的 verdict 是 ok，
                        # 而 `_db_notes` 对 ok 实例不渲染 messages——只写 messages 等于没写。
                        db_body_parts.append(
                            f'<p class="section-empty">慢 SQL {esc(note)}。'
                            "处置（手工）：由 DBA 清理该表"
                            "（TRUNCATE performance_schema.events_statements_summary_by_digest）"
                            "或调大 performance_schema_digests_size（需重启）；"
                            "本系统只读，不会自动改库</p>"
                        )
                        continue
                    per_instance = (slow_sql_trend or {}).get(
                        getattr(check.instance, "name", "")
                    ) or {}
                    view = build_slow_sql_view(entries, per_instance)
                    db_body_parts.append(
                        f'<h4 class="sys-title">'
                        f"{esc(app_of(check.instance.name))}</h4>"
                    )
                    db_body_parts.append(_slow_sql_summary_bar(view["summary"]))
                    db_body_parts.append(_slow_sql_table(view["top_n"]))
                    if view["rest"]:
                        db_body_parts.append(_slow_sql_rest_block(view["rest"]))

        # —— 表空间明细（2026-11-19）：汇总已随 metrics 进实例卡片，此处渲染表级 TopN。
        # 失败实例的「明细不可得」说明已在卡片指标网格可见（ok 实例不渲染 messages），
        # 故本区只对有明细的实例出块——「分区不静默消失」由卡片汇总行承担。
        if _db_has_table_stats(db_checks):
            db_body_parts.append("<h3>表空间明细</h3>")
            db_body_parts.append(
                '<p class="section-empty">数据源：information_schema.TABLES'
                "（仅 BASE TABLE，视图不参与统计），按总占用（数据 + 索引）降序；"
                "「-」表示拿不到，不冒充 0。</p>"
            )
            for system, sys_checks in db_grouped:
                for check in sys_checks:
                    entries = getattr(check, "table_stats", None) or []
                    if not entries:
                        continue
                    db_body_parts.append(
                        f'<h4 class="sys-title">'
                        f"{esc(app_of(check.instance.name))}</h4>"
                    )
                    db_body_parts.append(_table_stats_table(entries))
                    rest = _table_stats_rest_block(check)
                    if rest:
                        db_body_parts.append(rest)

        db_open = _panel_should_open(panel_states, "数据库巡检")
        db_title = _panel_summary_badge(panel_states, "数据库巡检")
        parts.append(_wrap_details(db_title, db_open, "".join(db_body_parts)))

    # —— 主机巡检（可选分区：与 HTTP / 数据库两块独立汇总，平铺在 section 标题条下） ——
    if hosts:
        host_body_parts = _host_section(hosts, collected_at=f"{started_local:%Y-%m-%d %H:%M}")
        # 主机趋势图（如果有历史数据）
        trend_parts = _host_trends_section(host_trends, hosts)
        if trend_parts:
            host_body_parts.append('<hr class="section-divider">')
            host_body_parts.extend(trend_parts)
        host_open = _panel_should_open(panel_states, "主机巡检")
        host_title = _panel_summary_badge(panel_states, "主机巡检")
        parts.append(
            _wrap_details(host_title, host_open, "".join(host_body_parts))
        )

    # —— 数据同步巡检（可选分区：Flink CDC 链路卡片，2026-11-08 设计 §7）——
    # 只统计本分区、不并入 HTTP 总览（口径与 DB 分区一致）；没链路时整个分区不出现。
    # 空 dict / 空 links + 空 note 都视为「没登记链路的项目」，不渲染分区
    # （DoD 第 2 条：没有登记链路的项目，报告与旧版逐字节一致）。
    _flink_links = (flink_report or {}).get("links") or []
    _flink_note = str((flink_report or {}).get("note") or "").strip()
    if _flink_links or _flink_note:
        parts.append('<hr class="section-divider">')
        parts.append("<h2>数据同步巡检</h2>")
        parts.append(_flink_section(flink_report))

    # —— RocketMQ 巡检（可选分区：消息队列集群卡片，2026-11-09 设计 §8）——
    # 只统计本分区、不并入 HTTP 总览（口径与 Flink 分区一致）；没集群时整个分区不出现
    # （设计 §9 P0 DoD 第 ⑥ 条：没有登记集群的项目，报告与旧版逐字节一致）。
    _mq_clusters = (rocketmq_report or {}).get("clusters") or []
    _mq_note = str((rocketmq_report or {}).get("note") or "").strip()
    if _mq_clusters or _mq_note:
        parts.append('<hr class="section-divider">')
        parts.append("<h2>RocketMQ 巡检</h2>")
        parts.append(_rocketmq_section(rocketmq_report))

    # —— K8s 集群巡检（可选分区：K8s 集群卡片，0024 / k8s_verdict 表契约）——
    # 只统计本分区、不并入 HTTP 总览（口径与 Flink/RocketMQ 分区一致）；
    # 没集群时整个分区不出现（没有登记集群的项目，报告与旧版逐字节一致）。
    _k8s_clusters = (k8s_report or {}).get("clusters") or []
    _k8s_note = str((k8s_report or {}).get("note") or "").strip()
    if _k8s_clusters or _k8s_note:
        parts.append('<hr class="section-divider">')
        parts.append("<h2>K8s 集群巡检</h2>")
        parts.append(_k8s_section(k8s_report))

    # —— 页脚 ——
    # 版本号**追加在末尾**：share.py 用两条子串正则从页脚抠「正常/异常/预警」与日期，
    # 插在中间会破坏它们的假设（见 docs/_archive/v1.0/plans/2026-09-14-v0.5-version-display-planning.md §6）。
    # V2 起**不再写「共 N 个目标」**：V2 报告里的"目标"已不止 应用巡检（还有数据库巡检
    # 与主机），页脚那个数只数 HTTP、与顶部三栏概览卡片对不上。share.py 改由
    # 「正常 + 异常」反推总数（应用巡检只有这两态：`total() == ok_count() + fail_count()`）。
    tail = (
        f"正常 {ok_count} · 异常 {fail_count} · 预警 {warn_count}"
        f" · IIMS v{esc(version_string())}"
    )
    if project_label:
        parts.append(
            f'<footer class="footer">巡检报告 · {esc(project_label)} · '
            f"{started_local:%Y-%m-%d %H:%M} · {tail}"
            "</footer>"
        )
    else:
        parts.append(
            f'<footer class="footer">巡检报告 · {started_local:%Y-%m-%d %H:%M} · {tail}'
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
    project_name: str = "",
    hosts: dict | None = None,
    trend_history: list | None = None,
    host_trends: dict | None = None,
    flink_report: dict | None = None,
    rocketmq_report: dict | None = None,
    k8s_report: dict | None = None,
    ai_summary: dict | None = None,
) -> Path:
    """把 HTML 报告写入 reports_dir（缺省 REPORTS_DIR）。

    文件名由 `report_filename()` 决定：有 project_name 时为
    ``<项目名>_<YYYY-MM-DD>.html``，否则 ``<YYYY-MM-DD>.html``。
    日期取 report.started_at.astimezone() 的本地自然日，故**当天重跑即覆盖**；
    目录自动 makedirs(parents=True, exist_ok=True)，UTF-8 写入并返回 Path。
    目录创建失败抛 OSError（交由 UI 层提示）。

    项目化：由调用方传入该项目的报告目录（如 config.reports_dir()）与 project_name；
    report 模块本身不认识"项目"数据模型，只把它当作展示标签与文件名来源。

    ``trend_history`` 是最近几次**已完成**轮次的统计摘要列表（最新的在最前），
    只有它非空时才渲染趋势对比区（``None`` / 空列表 = 向后兼容桌面端 / CLI）——
    "本次"的那一半由 :func:`_trend_current` 现算，调用方不必自己数。

    ``host_trends`` 是主机指标时序数据（``{ip: {metric: [daily_points]}}``），
    非空时在主机分区末尾渲染 7 天趋势图。
    """
    if reports_dir is None:
        reports_dir = Path(REPORTS_DIR)
    else:
        reports_dir = Path(reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = reports_dir / report_filename(report.started_at, project_name)
    path.write_text(
        render_html(
            report, db_report,
            project_name=project_name,
            hosts=hosts,
            trend_history=trend_history,
            host_trends=host_trends,
            flink_report=flink_report,
            rocketmq_report=rocketmq_report,
            k8s_report=k8s_report,
            ai_summary=ai_summary,
        ),
        encoding="utf-8",
    )
    return path
