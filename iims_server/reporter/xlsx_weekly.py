# iims_server/reporter/xlsx_weekly.py
"""周巡检报告的 **xlsx 渲染**（纯函数：吃 `WeeklyReport`，吐 bytes）。

边界：**不碰 DB、不做业务判断**——与同包的 `html_report.generate_monitoring_report` 一致
（装配在 `iims_server/weekly_report.py`）。

模板是 `scripts/make_weekly_template.py` 由 `docs/req/零售终端平台巡检报告模板.xlsx` 清理出来的
**派生版**（每张动态表只留一行空样式样板行），随包分发。

两个 openpyxl 的已知限制决定了这里的形状：
1. `insert_rows()` **不复制样式** ⇒ 克隆行必须逐格 `copy(cell._style)` 并复制行高；
2. `insert_rows()` / `delete_rows()` **不平移 `merged_cells`** ⇒ 插入点之后的合并区要自己按
   行号偏移重建（`_fit_rows` 里的 `tail`）。
"""

from __future__ import annotations

from copy import copy
from io import BytesIO
from pathlib import Path

from openpyxl.utils import get_column_letter

__all__ = ["TEMPLATE_PATH", "WeeklyReportUnavailable", "render_weekly_workbook"]

TEMPLATE_PATH = Path(__file__).parent / "templates" / "weekly_report_template.xlsx"


class WeeklyReportUnavailable(RuntimeError):
    """生成周报的前提不满足（模板缺失 / 依赖没装）。**不返回坏文件**，由路由转 500 + 中文原因。"""


def _fit_rows(sheet, *, sample_row: int, count: int, span: tuple[int, int] | None = None):  # noqa: ANN001, ANN202
    """把样板行铺成 ``count`` 行（``count`` 必须 ≥1；空表由调用方给一行说明文字）。

    ``span`` 是样板行的合并列区间 ``(min_col, max_col)``；有它就**逐行重建**这一列的合并。
    返回铺好的行号列表（调用方据此写值，不写死行号）。
    """
    delta = count - 1

    tail: list[tuple[int, int, int, int]] = []
    for merged in list(sheet.merged_cells.ranges):
        if merged.min_row > sample_row:
            tail.append((merged.min_row, merged.min_col, merged.max_row, merged.max_col))
            sheet.unmerge_cells(str(merged))
        elif span and merged.min_row == sample_row == merged.max_row:
            sheet.unmerge_cells(str(merged))

    if delta > 0:
        sheet.insert_rows(sample_row + 1, delta)

    template_height = sheet.row_dimensions[sample_row].height
    rows = list(range(sample_row, sample_row + count))
    for row in rows:
        if row != sample_row:
            sheet.row_dimensions[row].height = template_height
            for column in range(1, sheet.max_column + 1):
                sheet.cell(row=row, column=column)._style = copy(
                    sheet.cell(row=sample_row, column=column)._style
                )
        if span:
            low, high = span
            sheet.merge_cells(f"{get_column_letter(low)}{row}:{get_column_letter(high)}{row}")

    for min_row, min_col, max_row, max_col in tail:
        sheet.merge_cells(
            f"{get_column_letter(min_col)}{min_row + delta}:{get_column_letter(max_col)}{max_row + delta}"
        )
    return rows


def _put(sheet, row: int, column: int, value) -> None:  # noqa: ANN001
    """写一个单元格；``None`` 一律写成空串（免得 Excel 里出现 "None"）。

    公式注入防护（与 CSV/Excel 公式注入同源，CSV 注入的单元格版）：字符串值以
    ``=`` ``+`` ``-`` ``@`` 开头时会被 Excel/LibreOffice 当**公式**执行（DDE /
    ``=cmd|' /C calc'`` 一类），而不是当文本展示。周报单元格的内容来自采集目标、
    主机资产与告警文本等**不可信输入**（运维随时可能把恶意串写进资产备注），
    一律加 ``'`` 前缀按文本呈现。数值（int/float）不受影响——负数的 ``-`` 是
    数字字面量的一部分，不会进这个分支。
    """
    if value is None:
        sheet.cell(row=row, column=column, value="")
        return
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        value = "'" + value
    sheet.cell(row=row, column=column, value=value)


def _detail_text(value) -> str:  # noqa: ANN001
    """多行文本（部署应用 / 超阈值分区）在单元格里用换行展示。"""
    if value is None or value == "":
        return "未采集"
    return str(value)


def _number_text(value, digits: int = 0) -> str:  # noqa: ANN001
    if value is None or value == "":
        return "未采集"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:.{digits}f}" if digits else f"{value:g}"
    return str(value)


def render_weekly_workbook(report) -> bytes:  # noqa: ANN001
    """把装配好的 `WeeklyReport` 渲染成 xlsx 字节。"""
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - 依赖漏装时的可操作提示
        raise WeeklyReportUnavailable(
            '未安装 openpyxl，请先安装：pip install "iims-server[server]"'
        ) from exc
    if not TEMPLATE_PATH.is_file():
        raise WeeklyReportUnavailable(
            f"周报模板缺失：{TEMPLATE_PATH}（打包时漏了 package-data 的 iims_server.reporter？）"
        )

    workbook = load_workbook(TEMPLATE_PATH)
    _fill_summary(workbook["报告摘要"], report)
    _fill_details(workbook["巡检详情"], report)
    _fill_risks(workbook["风险预判与建议"], report)
    _fill_followups(workbook["本周处置跟踪"], report)

    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _fill_summary(sheet, report) -> None:  # noqa: ANN001
    """「报告摘要」：副标题、资产总览、异常汇总、总体结论。

    行锚点来自**清理后的模板**（见 `scripts/make_weekly_template.py` 的 `_KEEP`）：
    资产表样板=行 6、异常表样板=行 10、结论=行 13。
    """
    _put(sheet, 2, 1, f"报告周期:{report.window.label} | 项目:{report.project_name}")

    assets = report.assets
    lines: list[tuple[str, int, str]] = [("服务器总数", assets["total"], "已启用并纳入巡检的全部主机")]
    for type_name, count in assets["by_type"].items():
        lines.append((type_name, count, ""))
    for environment, count in assets["by_environment"].items():
        lines.append((f"机房分布:{environment}", count, ""))
    asset_rows = _fit_rows(sheet, sample_row=6, count=max(1, len(lines)), span=(3, 8))
    for row, (name, count, note) in zip(asset_rows, lines or [("（没有已启用的主机）", 0, "")]):
        _put(sheet, row, 1, name)
        _put(sheet, row, 2, count)
        _put(sheet, row, 3, note)

    # 异常表固定五行；插行后结论行会跟着下移，所以用偏移量算它的新位置。
    # ⚠️ 资产表插过行后，异常表**整块**已经下移：锚点必须用位移后的行号，
    # 否则异常行会盖在资产表上（计划原文写死 10，只有资产表恰好一行时才成立）。
    anomaly_sample_row = 10 + (max(1, len(lines)) - 1)
    anomaly_rows = _fit_rows(sheet, sample_row=anomaly_sample_row, count=len(report.anomalies), span=(6, 8))
    for row, anomaly in zip(anomaly_rows, report.anomalies):
        _put(sheet, row, 1, anomaly["metric"])
        _put(sheet, row, 2, anomaly["threshold"])
        _put(sheet, row, 3, anomaly["count"])
        _put(sheet, row, 4, anomaly["examples"])
        _put(sheet, row, 5, anomaly["risk"])
        _put(sheet, row, 6, anomaly["advice"])

    conclusion_row = 13 + (max(1, len(lines)) - 1) + (max(1, len(report.anomalies)) - 1)
    _put(sheet, conclusion_row, 1, report.conclusion)


def _fill_details(sheet, report) -> None:  # noqa: ANN001
    """「巡检详情」：一行一台，列序与模板一致（A..P，16 列）。0 台时给一行说明。

    列序（D1 修正后）：A 序号 / B 类型 / C IP / D 环境 / E 系统 / F 部署应用
                    / G CPU(核) / H RAM(GB) / I DISK(GB) / J CPU 负载
                    / K 内存使用率 / L 磁盘使用率 / M >80%分区 / N 磁盘阈值
                    / O 风险等级 / P 本周建议
    """
    if report.hosts:
        rows = _fit_rows(sheet, sample_row=3, count=len(report.hosts))
    else:
        rows = _fit_rows(sheet, sample_row=3, count=1)

    if not report.hosts:
        _put(sheet, rows[0], 2, "本项目没有已启用的主机")
        return

    for row, host in zip(rows, report.hosts):
        _put(sheet, row, 1, host["index"])
        _put(sheet, row, 2, host["type"])
        _put(sheet, row, 3, host["ip"])
        _put(sheet, row, 4, host["environment"])
        _put(sheet, row, 5, _detail_text(host["system_type"]))
        _put(sheet, row, 6, _detail_text(host["deployed_apps"]))
        _put(sheet, row, 7, _number_text(host["cpu_cores"]))
        _put(sheet, row, 8, _number_text(host["memory_capacity_gb"], 1))
        _put(sheet, row, 9, _number_text((host["disk_capacity_tb"] or 0) * 1024 if host["disk_capacity_tb"] else None))
        _put(
            sheet,
            row,
            10,
            _load_text(
                host.get("cpu_loadavg"),
                host.get("cpu_loadavg_5"),
                host.get("cpu_loadavg_15"),
            ),
        )
        _put(sheet, row, 11, _percent_text(host["memory_usage"]))
        _put(sheet, row, 12, _percent_text(host["disk_usage"]))
        _put(sheet, row, 13, _detail_text(host["over_80_partitions"]))
        _put(sheet, row, 14, f"{host['disk_warn_percent']}%")
        _put(sheet, row, 15, host["risk"])
        _put(sheet, row, 16, host["suggestion"])


def _percent_text(value) -> str:  # noqa: ANN001
    if value is None or value == "":
        return "未采集"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:g}%"
    return str(value)


def _load_text(load_1, load_5, load_15) -> str:  # noqa: ANN001
    """三档负载拼成 ``0.64/0.97/0.96``（两位小数）；任一缺失给「未采集」。

    与 `_percent_text` 同口径：**不用 0 冒充**（AGENTS.md §4 第 3 条）。
    """
    if any(v is None or v == "" for v in (load_1, load_5, load_15)):
        return "未采集"
    try:
        return f"{float(load_1):.2f}/{float(load_5):.2f}/{float(load_15):.2f}"
    except (TypeError, ValueError):
        return "未采集"


def _fill_risks(sheet, report) -> None:  # noqa: ANN001
    """「风险预判与建议」：A 序号 / B 风险项 / C 描述 / D 建议 / E 优先级。"""
    risks = report.risks or [{"item": "本周无需要预判的风险", "description": "", "action": "", "priority": "—"}]
    rows = _fit_rows(sheet, sample_row=3, count=len(risks))
    for index, (row, risk) in enumerate(zip(rows, risks), 1):
        _put(sheet, row, 1, index)
        _put(sheet, row, 2, risk["item"])
        _put(sheet, row, 3, risk["description"])
        _put(sheet, row, 4, risk["action"])
        _put(sheet, row, 5, risk["priority"])


def _fill_followups(sheet, report) -> None:  # noqa: ANN001
    """「本周处置跟踪」：**只**填 主机/IP 与 处置事项，其余留空给人填。"""
    followups = report.followups or [
        {"ip": "", "item": "本周无需跟踪的处置事项", "start": "", "end": "", "owner": "", "status": ""}
    ]
    rows = _fit_rows(sheet, sample_row=3, count=len(followups))
    for index, (row, item) in enumerate(zip(rows, followups), 1):
        _put(sheet, row, 1, index)
        _put(sheet, row, 2, item["ip"])
        _put(sheet, row, 3, item["item"])
        _put(sheet, row, 4, item["start"])
        _put(sheet, row, 5, item["end"])
        _put(sheet, row, 6, item["owner"])
        _put(sheet, row, 7, item["status"])
