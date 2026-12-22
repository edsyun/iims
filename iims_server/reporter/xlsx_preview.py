# iims_server/reporter/xlsx_preview.py
"""把周报 xlsx 转成可交给 Jinja 的**预览表格结构**（纯函数、不碰 DB）。

为什么需要它：浏览器不能原生渲染 xlsx，而"在管理端预览"要求不下载也能看。这里**只还原结构**
（合并区、表头、列宽比例、空行），**不还原**颜色 / 数字格式 / 换行 —— 那是 Excel 的能力，
预览页会如实写明"近似预览"（`report_preview.html` 的 `note`）。

两处刻意的形状：

1. **`openpyxl` 延迟到函数内 import**：与 `xlsx_weekly.render_weekly_workbook` 同一条口径——
   顶层 import 会让"没装依赖"变成 import 期崩溃，而不是一句可操作的中文错误。
2. **表头靠数据判定**（整行非空格全为粗体），**不写死行号**：模板一改行号，写死的就会静静错位。
   实测清理后的模板里，"大标题 / 章节标题 / 表头"三类恰好都是粗体行，副标题（报告周期那行）不是。
"""

from __future__ import annotations

from io import BytesIO
from typing import Any

__all__ = ["MAX_PREVIEW_ROWS", "workbook_to_sheets"]

#: 单表渲染上限（超过就只渲染前 N 行并置 `truncated`）。当前最大 61 台 × 14 列，正常触发不了；
#: 写它是防御性的：将来数据量涨了，页面不会变成几万行的 DOM。
MAX_PREVIEW_ROWS = 500


def _column_widths(sheet) -> list[float]:  # noqa: ANN001
    """每列宽度的**百分比**（按该表总宽归一化；拿不到宽度就给均分）。"""
    from openpyxl.utils import get_column_letter

    raw: list[float] = []
    for index in range(1, sheet.max_column + 1):
        dimension = sheet.column_dimensions.get(get_column_letter(index))
        width = getattr(dimension, "width", None)
        raw.append(float(width) if width else 0.0)
    total = sum(raw)
    if total <= 0:
        even = round(100.0 / max(1, len(raw)), 2)
        return [even] * len(raw)
    return [round(width / total * 100, 2) for width in raw]


def _filled_cells(sheet, row: int) -> list[Any]:  # noqa: ANN001
    return [
        sheet.cell(row=row, column=column)
        for column in range(1, sheet.max_column + 1)
        if sheet.cell(row=row, column=column).value not in (None, "")
    ]


def workbook_to_sheets(content: bytes) -> list[dict[str, Any]]:
    """把 xlsx 字节转成 ``[{"name", "columns", "rows", "truncated"}]``。

    每格是 ``{"text", "colspan", "rowspan", "header", "skip"}``；被合并区覆盖的非左上格
    ``skip=True``（模板里**不输出**该 ``<td>``，否则表格会多出空格子）。空行不渲染；
    **不裁空列**（裁了会与表头错位）。
    """
    from openpyxl import load_workbook

    workbook = load_workbook(BytesIO(content))
    sheets: list[dict[str, Any]] = []

    for name in workbook.sheetnames:
        sheet = workbook[name]
        columns = _column_widths(sheet)

        spans: dict[tuple[int, int], tuple[int, int]] = {}
        covered: set[tuple[int, int]] = set()
        for merged in sheet.merged_cells.ranges:
            spans[(merged.min_row, merged.min_col)] = (
                merged.max_row - merged.min_row + 1,
                merged.max_col - merged.min_col + 1,
            )
            for row in range(merged.min_row, merged.max_row + 1):
                for column in range(merged.min_col, merged.max_col + 1):
                    if (row, column) != (merged.min_row, merged.min_col):
                        covered.add((row, column))

        rows: list[list[dict[str, Any]]] = []
        truncated = False
        for row in range(1, sheet.max_row + 1):
            filled = _filled_cells(sheet, row)
            if not filled:
                continue
            if len(rows) >= MAX_PREVIEW_ROWS:
                truncated = True
                break
            header = all(bool(getattr(cell.font, "bold", False)) for cell in filled)
            cells: list[dict[str, Any]] = []
            for column in range(1, sheet.max_column + 1):
                if (row, column) in covered:
                    cells.append({"skip": True})
                    continue
                rowspan, colspan = spans.get((row, column), (1, 1))
                value = sheet.cell(row=row, column=column).value
                cells.append(
                    {
                        "text": "" if value is None else str(value),
                        "colspan": colspan,
                        "rowspan": rowspan,
                        "header": header,
                        "skip": False,
                    }
                )
            rows.append(cells)

        sheets.append({"name": name, "columns": columns, "rows": rows, "truncated": truncated})

    return sheets
