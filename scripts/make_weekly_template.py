# scripts/make_weekly_template.py
"""把需求原件清理成**随包分发**的周报模板（一次性脚本，产物入库）。

用法：`.venv311/bin/python scripts/make_weekly_template.py`

清理规则：每张动态表只留**一行空样式样板行**（渲染器靠"克隆样板行"铺数据，留着样例数据会
让"哪些是模板、哪些是渲染结果"分不清，也容易把样例值漏进真实报告）。
合并区按删除后的坐标**逐条写死重建**——`openpyxl` 不会自动平移 `merged_cells`
（已知限制），不重建就会让合并区错位，输出在 Excel 里看着像被撕开。

改完**必须**复核：`.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q -k template`
"""

from __future__ import annotations

from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs" / "req" / "零售终端平台巡检报告模板.xlsx"
TARGET = ROOT / "iims_server" / "reporter" / "templates" / "weekly_report_template.xlsx"

#: 每张表要保留的行（其余全部删除）。`报告摘要` 保留的是"标题 + 表头 + 一行样板 + 空行"，
#: 空行（3 / 11 / 19）是版式分隔，一并保留。
_KEEP = {
    "报告摘要": {1, 2, 3, 4, 5, 6, 11, 12, 13, 14, 19, 20, 21},
    "巡检详情": {1, 2, 3},
    "风险预判与建议": {1, 2, 3},
    "本周处置跟踪": {1, 2, 3},
}

#: 清理后每张表的合并区（由 `_KEEP` 唯一确定，写死是为了**可复核**）。
_MERGES_AFTER = {
    "报告摘要": [
        "A1:H1", "A2:H2", "A4:H4", "C5:H5", "C6:H6",
        "A8:H8", "F9:H9", "F10:H10", "A12:H12", "A13:H13",
    ],
    "巡检详情": ["A1:N1"],
    "风险预判与建议": ["A1:E1"],
    "本周处置跟踪": ["A1:G1"],
}

#: 每张表里**要清空内容**的数据样板行（行号是删除后的坐标）。
#: 标题行 / 表头行**不清**——清掉它们，报告就没有标题和列名了（`_KEEP` 的注释也是这个意思）。
_SAMPLE_ROWS = {
    "报告摘要": (6, 10, 13),   # 资产样板 / 异常样板 / 结论
    "巡检详情": (3,),
    "风险预判与建议": (3,),
    "本周处置跟踪": (3,),
}


def main() -> None:
    workbook = load_workbook(SOURCE)
    for name, keep in _KEEP.items():
        sheet = workbook[name]
        # ⚠️ 顺序是承重的：`delete_rows` **不平移** `merged_cells`，而 openpyxl 3.1.5 的
        # `unmerge_cells` 会**无条件** `del sheet._cells[坐标]`——先删行、再解合并就会对着
        # 已被删掉的坐标抛 `KeyError`（计划原文的先后顺序在 3.1.5 上跑不通）。
        for merged in list(sheet.merged_cells.ranges):
            sheet.unmerge_cells(str(merged))
        for row in range(sheet.max_row, 0, -1):      # 从下往上删，否则行号会串
            if row not in keep:
                sheet.delete_rows(row, 1)
        # 放在"解合并之后、重建合并之前"：此时样板行里已无 MergedCell（它们被
        # `unmerge_cells` 删掉了），清内容不会撞上 MergedCell 只读的 `value`。
        for row in _SAMPLE_ROWS[name]:               # 样板行清空**内容**、保留样式
            for cell in sheet[row]:
                cell.value = None
        for coord in _MERGES_AFTER[name]:
            sheet.merge_cells(coord)
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(TARGET)
    print(f"已写出 {TARGET.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
