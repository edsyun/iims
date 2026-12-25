#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校验生成的文档：文件 / 符号 / 路由是否存在，是否残留过时表述与待核实标记。

用法：
    python3 scripts/docsgen/extract.py      # 先产出 facts.json
    python3 scripts/docsgen/verify.py       # 再校验 docs/dev/reference/**

退出码：0 = 无阻断问题；1 = 发现未知文件/符号/路由（需人工判断）。
"""
from __future__ import annotations

import ast
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FACTS_PATH = Path(os.environ.get("IIMS_DOCS_FACTS", Path(tempfile.gettempdir()) / "iims_docsgen" / "facts.json"))
DOCS = ROOT / "docs" / "dev" / "reference"

STALE = ["桌面端历史兼容", "PySide6 或 PyQt", "GUI 界面"]


def load_symbols() -> dict:
    symbols = {}
    for py in (ROOT / "iims_server").rglob("*.py"):
        if "__pycache__" in str(py):
            continue
        try:
            tree = ast.parse(py.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        mod = str(py.relative_to(ROOT)).replace("/", ".").removesuffix(".py").removesuffix(".__init__")
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Assign):
                names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        symbols[mod] = names
    return symbols


def norm_route(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{x}", path)


def check_file(md: Path, facts: dict, files: set[str], symbols: dict, sources_text: str = "") -> list[str]:
    text = md.read_text(encoding="utf-8")
    issues = []

    # 1. 反引号里的 .py 文件是否存在（允许只写文件名，按后缀匹配）
    for m in re.finditer(r"`([\w./]+\.py)`", text):
        p = m.group(1)
        if "/" not in p:            # 裸文件名是上下文引用（如 verify.py），不做路径校验
            continue
        ok = (p in files or f"iims_server/{p}" in files
              or any(f.endswith("/" + p) for f in files))
        if not ok and not p.startswith(("scripts/", "tests/")) and not p.startswith("xxx_"):
            issues.append(f"未知文件: {p}")

    # 2. 点分符号：模块存在但名字不存在 => 可能的编造
    for m in re.finditer(r"`((?:iims_server|core|dao|web|llm|reporter|collector|db_tools)\.[\w.]+)`", text):
        sym = m.group(1)
        parts = sym.split(".")
        mod, name = ".".join(parts[:-1]), parts[-1]
        key = mod if mod in symbols else f"iims_server.{mod}"
        if key in symbols and name not in symbols[key] and f"{key}.{name}" not in symbols:
            # 包限定名（如 dao.replace_day）按包内子模块联合解析：
            # 子包任意模块真有这个名字，就不算编造（包 __init__ 常以 from-import 再输出）。
            in_submod = any(
                k.startswith(f"{key}.") and name in names for k, names in symbols.items()
            )
            if not in_submod:
                issues.append(f"未知符号: {sym}")

    # 3. 路由是否存在（跳过通配与省略号示例；逐字出现在源码里的路径是引用常量，
    #    例如 k8s_prom 的 Prometheus 代理路径——不是对 IIMS 路由的声明）
    cands = {norm_route(r["path"]) for r in facts["routes"]}
    for m in re.finditer(r"`(/(?:projects|admin|api|alerts|k8s|flink|rocketmq|cmdb|logs|slow-sql|llm|governance|bundle)[^`\s]*)`", text):
        path = m.group(1)
        if any(t in path for t in ("*", "…", "...")) or path.rstrip("/") in ("/apis", "/api"):
            continue
        if path in sources_text:
            continue
        n = norm_route(path)
        if n not in cands and n.rstrip("/") not in {c.rstrip("/") for c in cands}:
            issues.append(f"未知路由: {path}")

    # 4. 过时表述与待核实标记
    for w in STALE:
        if w in text:
            issues.append(f"过时表述: {w}")
    if "[需核实" in text:
        issues.append(f"待核实标记 × {text.count('[需核实')}")
    return issues


def main() -> int:
    facts = json.loads(FACTS_PATH.read_text())
    files = {str(p.relative_to(ROOT)) for p in (ROOT / "iims_server").rglob("*.py")}
    symbols = load_symbols()
    docs = sorted(DOCS.rglob("*.md"))
    sources_text = "".join(
        (ROOT / f).read_text(encoding="utf-8", errors="replace") for f in sorted(files)
    )
    bad = []
    for md in docs:
        issues = check_file(md, facts, files, symbols, sources_text)
        if issues:
            bad.append((md.relative_to(ROOT), sorted(set(issues))))
    print(f"docs={len(docs)} 有问题={len(bad)}")
    for path, issues in bad:
        print(f"\n## {path}")
        for i in issues:
            print("  -", i)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
