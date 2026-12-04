#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""紧凑摘要：把包/文件压缩成可喂给本地模型的文本。"""
from __future__ import annotations

import ast
import json
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
#: 机械抽取产物（extract.py 写出）；``routes_brief`` 读它取路由清单。
#: 与 extract / verify 用同一套环境变量与默认位置，否则三者会读到不同的 facts.json。
FACTS_PATH = Path(
    os.environ.get("IIMS_DOCS_FACTS", Path(tempfile.gettempdir()) / "iims_docsgen" / "facts.json")
)


def _doc(node, n=3, width=200) -> str:
    doc = (ast.get_docstring(node) or "").strip()
    lines = [line.strip() for line in doc.splitlines() if line.strip()]
    return " ".join(lines[:n])[:width]


def file_brief(path: Path, max_funcs: int = 18, width: int = 110) -> str:
    code = path.read_text(encoding="utf-8", errors="replace")
    out = [f"- {path.relative_to(ROOT)}（{code.count(chr(10)) + 1} 行）"]
    try:
        tree = ast.parse(code)
    except SyntaxError:
        out.append("  [语法错误，跳过]")
        return "\n".join(out)
    top = _doc(tree, 4, 260)
    if top:
        out.append(f"  模块说明：{top}")
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef)]
    for c in classes[:6]:
        out.append(f"  类 {c.name}：{_doc(c, 1, 120)}")
    funcs = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for f in funcs[:max_funcs]:
        deco = [ast.unparse(d) for d in f.decorator_list if "router." in ast.unparse(d)]
        tag = " [路由]" if deco else ""
        out.append(f"  函数 {f.name}{tag}：{_doc(f, 1, width)}")
    if len(funcs) > max_funcs:
        out.append(f"  ……另有 {len(funcs) - max_funcs} 个函数")
    return "\n".join(out)


def package_brief(pkg: str, max_files: int = 40) -> str:
    d = ROOT / "iims_server" / pkg
    files = sorted(p for p in d.rglob("*.py") if "__pycache__" not in str(p))
    total = sum(p.read_text(encoding="utf-8", errors="replace").count("\n") + 1 for p in files)
    head = [f"包 iims_server/{pkg}：{len(files)} 个 .py，共 {total} 行。"]
    parts = [head[0], ""]
    for p in files[:max_files]:
        parts.append(file_brief(p))
    return "\n".join(parts)


def routes_brief(files: list[str]) -> str:
    facts = json.loads(FACTS_PATH.read_text())
    rows = [r for r in facts["routes"] if r["file"] in files]
    lines = [f"共 {len(rows)} 条路由（机械抽取，路径为 router 前缀 + 装饰器路径）：", ""]
    for r in rows:
        auth = ";".join(r["auth"]) if r["auth"] else "-"
        lines.append(f"- {r['method']} {r['path']} → {r['handler']}（{r['file']}:{r['line']}，鉴权 {auth}）{('：' + r['summary']) if r['summary'] else ''}")
    return "\n".join(lines)


def module_docstrings(files: list[str], width: int = 500) -> str:
    parts = []
    for rel in files:
        p = ROOT / rel
        if not p.exists():
            continue
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        d = _doc(tree, 6, width)
        if d:
            parts.append(f"### {rel}\n{d}")
    return "\n\n".join(parts)
