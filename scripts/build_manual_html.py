#!/usr/bin/env python3
"""从 `docs/user-guide/user-manual.md` 生成单文件 `docs/user-guide/user-manual.html`。

用法:
    python scripts/build_manual_html.py

为什么要有这个脚本:
    `docs/user-manual.html` 曾经是**手工维护的第二份手册**，与 md 各自漂移
    （地址、角色名、字段名全都对不上）。现在 md 是**唯一事实来源**，
    HTML 只是它的一个渲染产物——改手册只改 md，然后重跑本脚本。

    样式放在 `docs/user-guide/assets/user-manual.css`（独立文件，便于直接改），
    构建时**内联**进 HTML，让产物保持单文件、可离线分享。

只支持本手册实际用到的那一撮 Markdown 子集：
    标题 / 段落 / 表格 / 有序与无序列表 / 围栏代码块 / 引用块 / 水平线 /
    图片 / 行内 `code`、**粗体**、[链接](url)。
    刻意不做完整的 CommonMark 实现——那是另一个依赖，而这里只需要够用。

锚点规则与 GitHub 一致（去标点、空格转连字符），
所以 md 目录里的 `#9-慢-sql-监控` 这类链接在 HTML 里同样能跳。
"""

from __future__ import annotations

import html
import re
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MD_PATH = ROOT / "docs" / "user-guide" / "user-manual.md"
CSS_PATH = ROOT / "docs" / "user-guide" / "assets" / "user-manual.css"
OUT_PATH = ROOT / "docs" / "user-guide" / "user-manual.html"

#: 这几节属于前置信息，正文照常渲染，但不进侧边栏
_SIDEBAR_SKIP = {"版本信息", "目录"}

_PAGE_TITLE = "IIMS 智能巡检系统 - 用户手册"


# ====================================================================
# 锚点
# ====================================================================

def slugify(text: str) -> str:
    """GitHub 风格锚点：去标点、转小写、空格转连字符（CJK 原样保留）。"""
    kept: list[str] = []
    for ch in text.strip().lower():
        if ch in (" ", "-", "_"):
            kept.append(ch)
            continue
        # 保留字母 / 数字 / 组合记号，丢掉标点与符号
        if unicodedata.category(ch)[0] in ("L", "N", "M"):
            kept.append(ch)
    return re.sub(r"\s+", "-", "".join(kept))


# ====================================================================
# 行内元素
# ====================================================================

def render_inline(text: str) -> str:
    """处理行内 `code`、**粗体**、[链接](url)，其余按 HTML 转义。"""
    # 先占位保护 code span，避免其中的 * 和 [ 被后续规则吃到
    spans: list[str] = []

    def stash(match: re.Match[str]) -> str:
        spans.append(match.group(1))
        return f"\x00{len(spans) - 1}\x00"

    text = re.sub(r"`([^`]+)`", stash, text)

    text = html.escape(text, quote=False)
    # 先粗体后斜体：粗体已被替换成 <strong>，斜体规则不会再吃到那两个 *
    text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', text)

    def restore(match: re.Match[str]) -> str:
        # code span 里的内容仍需转义，但不再解析其它行内语法
        return f"<code>{html.escape(spans[int(match.group(1))], quote=False)}</code>"

    return re.sub(r"\x00(\d+)\x00", restore, text)


# ====================================================================
# 块级元素
# ====================================================================

def split_row(line: str) -> list[str]:
    """拆一行表格：去掉首尾竖线后按未转义的 | 切分。"""
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|"):
        body = body[:-1]
    return [cell.strip() for cell in body.split("|")]


def is_separator_row(line: str) -> bool:
    """`| --- | :---: |` 这种表格分隔行。"""
    cells = split_row(line)
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c) for c in cells)


def align_of(separator: str) -> str:
    """从分隔行推对齐方式。"""
    cells = split_row(separator)
    if all(c.startswith(":") and c.endswith(":") for c in cells):
        return "center"
    if all(c.endswith(":") and not c.startswith(":") for c in cells):
        return "right"
    return "left"


#: 列表项：``<缩进><- 或 1.><正文>``
_LIST_ITEM_RE = re.compile(r"^(\s*)([-*]|\d+\.)\s+(.*)$")


def collect_list(lines: list[str], start: int) -> tuple[list[tuple[int, bool, str]], int]:
    """收集一个连续的列表块，返回 ``([(缩进, 是否有序, 正文)], 下一行下标)``。"""
    items: list[tuple[int, bool, str]] = []
    i = start
    while i < len(lines):
        match = _LIST_ITEM_RE.match(lines[i])
        if not match:
            break
        indent = len(match.group(1).expandtabs(4))
        items.append((indent, match.group(2)[0].isdigit(), match.group(3).strip()))
        i += 1
    return items, i


def render_list_level(items: list[tuple[int, bool, str]], base: int) -> str:
    """按缩进递归渲染列表。

    为什么要按缩进分层：md 里 ``3. 按需勾选忽略项：`` 下面挂着三条子项。
    如果只按"连续匹配列表行"切块，子项会把有序列表**截断**，
    后半段重新开一个 ``<ol>``，编号从 1 重来（实测踩到）。
    """
    parts: list[str] = []
    i = 0
    while i < len(items):
        indent, ordered, _ = items[i]
        if indent != base:
            break
        tag = "ol" if ordered else "ul"
        parts.append(f"<{tag}>")
        # 同一层里连续、且类型相同的项归入同一个列表
        while i < len(items) and items[i][0] == base and items[i][1] == ordered:
            _, _, text = items[i]
            # 紧随其后、缩进更深的行是这一项的子列表
            j = i + 1
            while j < len(items) and items[j][0] > base:
                j += 1
            parts.append(f"<li>{render_inline(text)}")
            if j > i + 1:
                parts.append(render_list_level(items[i + 1 : j], items[i + 1][0]))
            parts.append("</li>")
            i = j
        parts.append(f"</{tag}>")
    return "".join(parts)


def render(md: str) -> tuple[str, list[tuple[int, str, str]]]:
    """把 md 正文渲染成 HTML。

    返回 ``(html, headings)``；headings 是 ``[(级别, 标题, 锚点)]``，供侧边栏用。
    """
    out: list[str] = []
    headings: list[tuple[int, str, str]] = []

    lines = md.split("\n")
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]

        # ---- 围栏代码块 ----
        fence = re.match(r"^```(\w*)\s*$", line)
        if fence:
            i += 1
            buf: list[str] = []
            while i < n and not lines[i].startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1  # 跳过收尾的 ```
            code = html.escape("\n".join(buf), quote=False)
            out.append(f"<pre><code>{code}</code></pre>")
            continue

        # ---- 标题 ----
        heading = re.match(r"^(#{1,4})\s+(.*)$", line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2).strip()
            anchor = slugify(title)
            headings.append((level, title, anchor))
            out.append(f'<h{level} id="{anchor}">{render_inline(title)}</h{level}>')
            i += 1
            continue

        # ---- 水平线 ----
        if re.fullmatch(r"-{3,}", line.strip()):
            out.append("<hr>")
            i += 1
            continue

        # ---- 表格 ----
        if line.lstrip().startswith("|") and i + 1 < n and is_separator_row(lines[i + 1]):
            header = split_row(line)
            align = align_of(lines[i + 1])
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].lstrip().startswith("|"):
                rows.append(split_row(lines[i]))
                i += 1
            style = f' style="text-align: {align}"' if align != "left" else ""
            parts = ["<table>", "<thead><tr>"]
            parts += [f"<th{style}>{render_inline(c)}</th>" for c in header]
            parts.append("</tr></thead><tbody>")
            for row in rows:
                parts.append("<tr>")
                # 单元格数可能与表头不等（如跨列留空），按表头宽度补齐
                padded = row + [""] * (len(header) - len(row))
                parts += [f"<td{style}>{render_inline(c)}</td>" for c in padded[: len(header)]]
                parts.append("</tr>")
            parts.append("</tbody></table>")
            out.append("".join(parts))
            continue

        # ---- 引用块 ----
        if line.startswith(">"):
            buf = []
            while i < n and lines[i].startswith(">"):
                buf.append(lines[i].lstrip(">").strip())
                i += 1
            text = "<br>".join(render_inline(b) for b in buf if b)
            out.append(f"<blockquote><p>{text}</p></blockquote>")
            continue

        # ---- 列表（含嵌套）----
        if _LIST_ITEM_RE.match(line):
            items, i = collect_list(lines, i)
            out.append(render_list_level(items, items[0][0]))
            continue

        # ---- 图片（独占一行）----
        image = re.fullmatch(r"!\[([^\]]*)\]\(([^)]+)\)", line.strip())
        if image:
            alt, src = image.group(1), image.group(2)
            out.append(
                f'<img class="screenshot" src="{html.escape(src, quote=True)}" '
                f'alt="{html.escape(alt, quote=True)}">'
            )
            if alt:
                out.append(f'<p class="screenshot-caption">{render_inline(alt)}</p>')
            i += 1
            continue

        # ---- 空行 ----
        if not line.strip():
            i += 1
            continue

        # ---- 段落（连续非空行合并）----
        buf = []
        while i < n and lines[i].strip() and not re.match(r"^(#{1,4}\s|>|\s*[-*]\s|\s*\d+\.\s|```|\|)", lines[i]):
            if re.fullmatch(r"-{3,}", lines[i].strip()):
                break
            buf.append(lines[i].strip())
            i += 1
        if buf:
            out.append(f"<p>{render_inline(' '.join(buf))}</p>")
        else:
            i += 1

    return "\n".join(out), headings


# ====================================================================
# 页面装配
# ====================================================================

def build_sidebar(headings: list[tuple[int, str, str]]) -> str:
    """由 ``##`` / ``###`` 标题生成侧边栏。"""
    items: list[str] = []
    for level, title, anchor in headings:
        if level == 2:
            if title in _SIDEBAR_SKIP:
                continue
            items.append(f'<li><a href="#{anchor}">{html.escape(title)}</a></li>')
        elif level == 3:
            items.append(f'<li><a href="#{anchor}" class="sub-item">{html.escape(title)}</a></li>')
    return "\n".join(items)


def main() -> None:
    md = MD_PATH.read_text(encoding="utf-8")
    css = CSS_PATH.read_text(encoding="utf-8")
    body, headings = render(md)

    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(_PAGE_TITLE)}</title>
<!-- ⚠️ 本文件由 scripts/build_manual_html.py 从 user-manual.md 生成，请勿手改 -->
<style>
{css}
</style>
</head>
<body>

<aside class="sidebar">
    <div class="sidebar-logo">IIMS 用户手册</div>
    <nav>
        <ul class="sidebar-nav">
{build_sidebar(headings)}
        </ul>
    </nav>
</aside>

<main class="main">
{body}
</main>

</body>
</html>
"""

    OUT_PATH.write_text(page, encoding="utf-8")

    # ---- 自检：页内锚点必须都能跳 ----
    ids = set(re.findall(r'id="([^"]+)"', page))
    broken = sorted(
        {
            href[1:]
            for href in re.findall(r'href="(#[^"]+)"', page)
            if href[1:] not in ids
        }
    )
    if broken:
        print(f"⚠ 有 {len(broken)} 个页内链接找不到锚点：")
        for b in broken[:10]:
            print(f"    #{b}")

    # ---- 自检：引用的截图必须都存在 ----
    missing = [
        src
        for src in re.findall(r'<img class="screenshot" src="([^"]+)"', page)
        if not (OUT_PATH.parent / src).exists()
    ]
    if missing:
        print(f"⚠ 有 {len(missing)} 张截图找不到：")
        for m in missing[:10]:
            print(f"    {m}")

    if broken or missing:
        sys.exit(1)

    print(f"已生成 {OUT_PATH.relative_to(ROOT)}")
    print(f"  正文锚点   {len(ids)} 个")
    print(f"  侧边栏     {build_sidebar(headings).count('<li>')} 项")
    print(f"  截图       {len(re.findall(r'<img class=.screenshot.', page))} 张（全部存在）")


if __name__ == "__main__":
    main()
