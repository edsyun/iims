# iims_server/host_csv.py
"""主机清单 CSV 的解析与逐行校验（**纯函数**：不碰数据库、不 import fastapi）。

为什么单独一个模块、而不是塞进路由或 DAO：

- **路由**只该做 HTTP 的事（取表单、决定 303 还是重渲染）；
- **DAO** 只该做"一个函数一层事务"的落库（``db.transaction`` 不可嵌套，见 ``iims_server/db.py``
  的说明）——所以"边解析边写"这条路根本走不通，而"外层开事务、里面循环调 upsert" 会直接
  ``OperationalError``；
- 解析与校验因此独立成一层：把**全部**错误一次收齐，校验全过了才交给
  :func:`iims_server.dao.host_monitor.import_assets` 在**单个事务**里落库。

错误一律是"第 N 行：中文原因"，``N`` 是**文件里的真实行号**（含注释行与空行）——
按"有效行"计数会让用户去改错行。
"""

from __future__ import annotations

import csv
import io
from ipaddress import IPv4Address

__all__ = ["CSV_COLUMNS", "MAX_IMPORT_ROWS", "parse_hosts_csv"]

#: CSV 的列顺序（表头行与文档都按这个）。
CSV_COLUMNS = ("ip", "type", "environment", "notes")

#: 单次导入的行数上限。同步 HTTP 请求里跑，贴几万行进来会把请求挂死。
MAX_IMPORT_ROWS = 2000

#: 允许省略的列：只写 ``ip,type`` 是常见的（环境/备注留空）。
_MIN_COLUMNS = 2


def _is_header(row: list[str]) -> bool:
    """首行是表头吗（大小写不敏感；只認列名，不認"看起来像"）。"""
    return len(row) >= _MIN_COLUMNS and [c.strip().lower() for c in row[: len(CSV_COLUMNS)]] == [
        c.lower() for c in CSV_COLUMNS
    ]


def parse_hosts_csv(text: str) -> tuple[list[tuple[str, str, str, str]], list[str]]:
    """解析主机清单 CSV。

    接受的形态（刻意宽松——用户是从 Excel 里复制粘贴出来的）：

    - UTF-8（含 BOM，Excel 的默认导出）、CRLF 或 LF；
    - 首行是 ``ip,type,environment,notes`` 表头时跳过；
    - ``#`` 开头的注释行与空行跳过；
    - 2–4 列：``ip,type`` 必填，环境/备注省略即空串；带逗号的备注用标准 CSV 引号；
    - 字段两侧空白会被去掉。

    Args:
        text: 整个 CSV 文件的内容。

    Returns:
        ``(rows, errors)``：``rows`` 是 ``[(ip, type, environment, notes), ...]``；
        ``errors`` 是"第 N 行：原因"的中文列表。**只要 ``errors`` 非空，``rows`` 必为空**——
        调用方据此决定是"落库"还是"重渲染显示错误"，不存在"部分可用"的中间态。
    """
    rows: list[tuple[str, str, str, str]] = []
    errors: list[str] = []
    seen: dict[str, int] = {}

    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    for lineno, raw in enumerate(reader, start=1):
        if not raw or all(not cell.strip() for cell in raw):
            continue
        if raw[0].lstrip().startswith("#"):
            continue
        if lineno == 1 and _is_header(raw):
            continue

        cells = [cell.strip() for cell in raw]
        if len(cells) < _MIN_COLUMNS:
            errors.append(f"第 {lineno} 行：列数不足（至少需要 ip,type 两列）")
            continue
        if len(cells) > len(CSV_COLUMNS):
            errors.append(
                f"第 {lineno} 行：列数过多（最多 {len(CSV_COLUMNS)} 列："
                f"{','.join(CSV_COLUMNS)}）"
            )
            continue

        ip, host_type = cells[0], cells[1]
        environment = cells[2] if len(cells) > 2 else ""
        notes = cells[3] if len(cells) > 3 else ""

        if not ip:
            errors.append(f"第 {lineno} 行：ip 不能为空")
            continue
        try:
            IPv4Address(ip)
        except ValueError:
            # 明确说"只支持 IPv4"：把 IPv6 当成"格式错"会让人反复检查写法
            errors.append(f"第 {lineno} 行：ip 格式不合法（只支持 IPv4）：{ip}")
            continue
        if not host_type:
            errors.append(f"第 {lineno} 行：type（主机类型）不能为空")
            continue
        if ip in seen:
            errors.append(f"第 {lineno} 行：ip 与第 {seen[ip]} 行重复：{ip}")
            continue

        seen[ip] = lineno
        rows.append((ip, host_type, environment, notes))

        if len(rows) > MAX_IMPORT_ROWS:
            return [], [f"一次最多导入 {MAX_IMPORT_ROWS} 行，请拆分后再试"]

    if errors:
        return [], errors
    return rows, []
