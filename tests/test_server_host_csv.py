# tests/test_server_host_csv.py
"""主机清单 CSV 解析（`iims_server/host_csv.py`）。

**纯函数、不碰数据库、不 import fastapi**，所以它在桌面端 `.venv` 里也应当真跑。

解析与落库刻意分成两步（见 `host_monitor.import_assets`）：

1. 解析 + **逐行校验**（本模块）——把所有错误一次性收集齐，页面一次显示完；
2. 校验**全通过**才落库，且落库只在**一个事务**里做。

这个分工不是洁癖：`db.transaction` **不可嵌套**（一个 DAO 函数一层事务），所以
"外层开事务、里面循环调 `upsert_asset`"会直接 `OperationalError`；而"边解析边写"
又做不到"任一行失败全表回滚"。两件事必须分开。

行号一律用**文件里的真实行号**（从 1 起，含注释行与空行），这样用户能对着文件改。
"""

from __future__ import annotations

import pytest

from iims_server.host_csv import (
    CSV_COLUMNS,
    MAX_IMPORT_ROWS,
    parse_hosts_csv,
)

_HEADER = "ip,type,environment,notes"


# ---------- 正常路径 ----------

def test_parses_four_columns():
    rows, errors = parse_hosts_csv(
        "10.196.104.4,应用服务器,腾讯云,主站\n10.196.104.8,数据库服务器,腾讯云,主库\n"
    )

    assert errors == []
    assert rows == [
        ("10.196.104.4", "应用服务器", "腾讯云", "主站"),
        ("10.196.104.8", "数据库服务器", "腾讯云", "主库"),
    ]


def test_column_names_are_the_documented_four():
    assert CSV_COLUMNS == ("ip", "type", "environment", "notes")


def test_header_line_is_skipped():
    """首行是表头时跳过（用户多半会直接从 Excel 连表头一起导出）。"""
    rows, errors = parse_hosts_csv(f"{_HEADER}\n10.0.0.1,应用服务器,腾讯云,\n")

    assert errors == []
    assert rows == [("10.0.0.1", "应用服务器", "腾讯云", "")]


def test_blank_lines_and_comments_are_skipped():
    rows, errors = parse_hosts_csv(
        "# 这是注释\n\n10.0.0.1,应用服务器,腾讯云,备注\n\n# 又一条注释\n10.0.0.2,数据库服务器,,\n"
    )

    assert errors == []
    assert [r[0] for r in rows] == ["10.0.0.1", "10.0.0.2"]


def test_utf8_bom_is_stripped():
    """Excel 导出的 UTF-8 CSV 常带 BOM；不剥掉的话第一个 ip 会变成 ``\\ufeff10.0.0.1``。"""
    rows, errors = parse_hosts_csv("\ufeff10.0.0.1,应用服务器,腾讯云,\n")

    assert errors == []
    assert rows == [("10.0.0.1", "应用服务器", "腾讯云", "")]


def test_trailing_columns_may_be_omitted():
    """只写 ``ip,type`` 是允许的（环境/备注按空串补），少写比写错常见。"""
    rows, errors = parse_hosts_csv("10.0.0.1,应用服务器\n")

    assert errors == []
    assert rows == [("10.0.0.1", "应用服务器", "", "")]


def test_quoted_fields_with_commas_are_supported():
    """备注里带逗号（真实场景：`主库,只读`）必须能用标准 CSV 引号写法。"""
    rows, errors = parse_hosts_csv('10.0.0.1,数据库服务器,腾讯云,"主库,只读"\n')

    assert errors == []
    assert rows == [("10.0.0.1", "数据库服务器", "腾讯云", "主库,只读")]


def test_surrounding_whitespace_is_trimmed():
    rows, errors = parse_hosts_csv("  10.0.0.1 , 应用服务器 , 腾讯云 , 备注 \n")

    assert errors == []
    assert rows == [("10.0.0.1", "应用服务器", "腾讯云", "备注")]


# ---------- 错误路径（行号 + 中文原因）----------

def test_invalid_ip_is_reported_with_line_number():
    rows, errors = parse_hosts_csv(
        "10.0.0.1,应用服务器,腾讯云,\n10.0.0.999,应用服务器,腾讯云,\nnot-an-ip,应用服务器,,\n"
    )

    assert rows == []
    assert len(errors) == 2
    assert errors[0].startswith("第 2 行")
    assert "10.0.0.999" in errors[0]
    assert errors[1].startswith("第 3 行")
    assert "not-an-ip" in errors[1]


def test_ipv6_is_rejected_with_a_clear_reason():
    """只支持 IPv4（SSH 采集与资产主键都按点分四段用），IPv6 要明确拒绝而不是当合法值。"""
    _rows, errors = parse_hosts_csv("2001:db8::1,应用服务器,,\n")

    assert len(errors) == 1
    assert "IPv4" in errors[0]


def test_too_few_columns_is_reported():
    rows, errors = parse_hosts_csv("10.0.0.1\n")

    assert rows == []
    assert len(errors) == 1
    assert "列数" in errors[0]
    assert errors[0].startswith("第 1 行")


def test_too_many_columns_is_reported():
    rows, errors = parse_hosts_csv("10.0.0.1,应用服务器,腾讯云,备注,多余的一列\n")

    assert rows == []
    assert len(errors) == 1
    assert "列数" in errors[0]


def test_empty_type_is_reported():
    rows, errors = parse_hosts_csv("10.0.0.1,,腾讯云,\n")

    assert rows == []
    assert len(errors) == 1
    assert "类型" in errors[0]


def test_duplicate_ip_within_the_file_is_reported():
    """同一文件里重复的 ip 只留一条会让人以为"少导了几台"，必须报错。"""
    rows, errors = parse_hosts_csv(
        "10.0.0.1,应用服务器,,\n10.0.0.2,应用服务器,,\n10.0.0.1,数据库服务器,,\n"
    )

    assert rows == []
    assert len(errors) == 1
    assert errors[0].startswith("第 3 行")
    assert "第 1 行" in errors[0]


def test_all_errors_are_reported_not_just_the_first():
    """一次性列全（页面只重渲染一次，用户改一轮就能过）。"""
    _rows, errors = parse_hosts_csv(
        "bad-ip,应用服务器,,\n10.0.0.2,,,\n10.0.0.1,a,b,c,d\n"
    )

    assert len(errors) == 3
    assert [e.split("：")[0] for e in errors] == ["第 1 行", "第 2 行", "第 3 行"]


def test_empty_file_yields_no_rows_and_no_errors():
    """空文件不是"错误"，但也没有可导入的行——由调用方决定怎么提示。"""
    for text in ("", "\n\n", "# 只有注释\n"):
        rows, errors = parse_hosts_csv(text)
        assert (rows, errors) == ([], [])


def test_notes_column_may_contain_chinese_and_punctuation():
    rows, errors = parse_hosts_csv("10.0.0.1,应用服务器,腾讯云,主站（含 CDN）\n")

    assert errors == []
    assert rows[0][3] == "主站（含 CDN）"


# ---------- 行数上限 ----------

def test_row_limit_is_enforced():
    """行数上限：防止有人把几万行的清单一次贴进来（同步请求里会跑很久）。"""
    text = "".join(f"10.0.{i // 250}.{i % 250 + 1},应用服务器,,\n" for i in range(MAX_IMPORT_ROWS + 5))

    rows, errors = parse_hosts_csv(text)

    assert rows == []
    assert len(errors) == 1
    assert str(MAX_IMPORT_ROWS) in errors[0]


def test_row_limit_boundary_is_inclusive():
    text = "".join(f"10.0.{i // 250}.{i % 250 + 1},应用服务器,,\n" for i in range(MAX_IMPORT_ROWS))

    rows, errors = parse_hosts_csv(text)

    assert errors == []
    assert len(rows) == MAX_IMPORT_ROWS


def test_duplicate_ip_raises_with_line_numbers_referencing_the_file():
    """（回归）行号必须按**文件**算，不能按"有效行"算——否则让用户改错地方。"""
    _rows, errors = parse_hosts_csv("# 注释\n\n10.0.0.1,a,,\n10.0.0.1,b,,\n")

    assert len(errors) == 1
    assert errors[0].startswith("第 4 行")
    assert "第 3 行" in errors[0]


@pytest.mark.parametrize("text", ["10.0.0.1,应用服务器,,\r\n10.0.0.2,应用服务器,,\r\n"])
def test_crlf_line_endings_are_supported(text):
    """Windows/Excel 的 CRLF 换行必须能解析。"""
    rows, errors = parse_hosts_csv(text)

    assert errors == []
    assert [r[0] for r in rows] == ["10.0.0.1", "10.0.0.2"]
