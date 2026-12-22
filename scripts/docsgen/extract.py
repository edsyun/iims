#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从仓库机械抽取事实：包规模、路由清单、表结构、包级依赖。"""
from __future__ import annotations

import ast
import json
import os
import re
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FACTS_PATH = Path(os.environ.get("IIMS_DOCS_FACTS", Path(tempfile.gettempdir()) / "iims_docsgen" / "facts.json"))
WEB = ROOT / "iims_server" / "web"
MIG = ROOT / "iims_server" / "migrations.py"
OUT = FACTS_PATH


def pkg_stats() -> dict:
    stats = {}
    for d in sorted(p for p in (ROOT / "iims_server").iterdir() if p.is_dir() and p.name != "__pycache__"):
        files = [p for p in d.rglob("*.py") if "__pycache__" not in str(p)]
        stats[d.name] = {
            "files": len(files),
            "lines": sum(f.read_text(encoding="utf-8", errors="replace").count("\n") + 1 for f in files),
            "file_list": [
                {"path": str(f.relative_to(ROOT)), "lines": f.read_text(encoding="utf-8", errors="replace").count("\n") + 1}
                for f in sorted(files)
            ],
        }
    return stats


def router_prefixes() -> dict:
    """抽取每个 web 模块的 APIRouter(prefix=...)。"""
    out = {}
    for f in sorted(WEB.glob("*.py")):
        text = f.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"(\w+)\s*=\s*APIRouter\(\s*(?:prefix\s*=\s*)?([\"'])(.*?)\2", text)
        out[f.name] = {"router_var": m.group(1) if m else "", "prefix": m.group(3) if m else ""}
    return out


def routes() -> list:
    items = []
    prefixes = router_prefixes()
    for f in sorted(WEB.glob("*.py")):
        text = f.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                src = ast.unparse(dec)
                m = re.match(r"router\.(get|post|put|delete|patch)\((.*)\)$", src, re.S)
                if not m:
                    continue
                method = m.group(1).upper()
                args = m.group(2)
                pm = re.match(r"\s*([\"'])(.*?)\1", args)
                path = pm.group(2) if pm else ""
                doc = (ast.get_docstring(node) or "").strip().splitlines()
                deps = [
                    p for p in re.findall(r"require_\w+\([^)]*\)|Depends\((\w+)\)", src)
                ]
                sig = ast.unparse(node.args)
                items.append({
                    "file": str(f.relative_to(ROOT)),
                    "line": node.lineno,
                    "method": method,
                    "path": prefixes.get(f.name, {}).get("prefix", "") + path,
                    "raw_path": path,
                    "handler": node.name,
                    "summary": (doc[0] if doc else "")[:160],
                    "auth": [d for d in deps if d],
                    "signature": sig[:300],
                })
    items.sort(key=lambda x: (x["file"], x["line"]))
    return items


def schema() -> dict:
    """表结构以「内存库跑完全部迁移」为准，DDL 只用来回溯引入版本。

    为什么不直接正则 CREATE TABLE：`alert_rules_new` / `slow_sql_history_v16` 这类
    重建用中间表会被误当成正式表，数量虚高；PRAGMA 拿到的才是最终形状。
    """
    import sqlite3

    text = MIG.read_text(encoding="utf-8")
    migs = []
    for m in re.finditer(r"^_(M\d{4})_(\w+)\s*=\s*(\"\"\"|''')(.*?)\3", text, re.S | re.M):
        migs.append({"id": m.group(1), "name": m.group(2), "body": m.group(4).lstrip("\\ \n\t")})

    # 1) 每个表名第一次出现的迁移 + 重建改名来源（ALTER TABLE old RENAME TO new）
    created_in, sources = {}, {}
    for mig in migs:
        for m in re.finditer(r"CREATE TABLE(?: IF NOT EXISTS)?\s+[`\"]?(\w+)[`\"]?", mig["body"]):
            created_in.setdefault(m.group(1), f"{mig['id']}:{mig['name']}")
        for m in re.finditer(r"ALTER TABLE\s+[`\"]?(\w+)[`\"]?\s+RENAME TO\s+[`\"]?(\w+)[`\"]?", mig["body"]):
            sources.setdefault(m.group(2), set()).add(m.group(1))

    def first_seen(name: str) -> str:
        """沿「被谁改名而来」回溯源表，取版本号最小的那次创建。"""
        seen, stack = set(), [name]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(sources.get(cur, ()))
        cands = [created_in[n] for n in seen if n in created_in]
        return min(cands, key=lambda s: int(s.split(":")[0][1:])) if cands else "?"

    # 2) 内存库执行迁移，拿最终表与列
    conn = sqlite3.connect(":memory:")
    for m in migs:
        conn.executescript(m["body"].strip())
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    tables = {}
    for name in names:
        if name == "schema_version":
            continue
        cols = [{"name": c[1], "type": c[2] or "TEXT"} for c in conn.execute(f"PRAGMA table_info({name})")]
        tables[name] = {"columns": cols, "created_in": first_seen(name)}
    conn.close()

    # 3) 迁移清单（版本号 / 名称 / 注释行）
    versions = {int(m.group(1)): m.group(2).strip()
                for m in re.finditer(r"^# (\d{4})：(.+)$", text, re.M)}
    for mig in migs:
        mig["comment"] = versions.get(int(mig["id"][1:]), "")
        del mig["body"]
    return {"tables": tables, "migrations": sorted(migs, key=lambda x: x["id"])}


def package_deps() -> dict:
    """按 AST 解析 `from iims_server.<pkg>` 与相对导入，得到包级依赖（含方向）。"""
    pkg_root = ROOT / "iims_server"
    edges = {}
    detail = {}
    for f in sorted(pkg_root.rglob("*.py")):
        if "__pycache__" in str(f):
            continue
        rel = f.relative_to(pkg_root)
        src_pkg = rel.parts[0] if len(rel.parts) > 1 else "(root)"
        try:
            tree = ast.parse(f.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            dst_pkg = None
            if isinstance(node, ast.ImportFrom):
                if node.module and node.module.startswith("iims_server."):
                    dst_pkg = node.module.split(".")[1]
                elif node.level and node.module:
                    # 相对导入：core/xxx.py 内 `from ..dao import a` -> level=2
                    base = list(rel.parts[:-1])
                    up = node.level - 1
                    base = base[: len(base) - up] if up else base
                    target = base + node.module.split(".")
                    dst_pkg = target[0] if target else None
                elif node.level and not node.module:
                    base = list(rel.parts[:-1])
                    up = node.level - 1
                    base = base[: len(base) - up] if up else base
                    dst_pkg = base[0] if base else None
            if dst_pkg and dst_pkg != src_pkg and dst_pkg != "__pycache__":
                edges.setdefault(src_pkg, set()).add(dst_pkg)
                detail.setdefault(f"{src_pkg}->{dst_pkg}", []).append(str(rel))
    return {k: sorted(v) for k, v in edges.items()}, {k: v[:6] for k, v in detail.items()}


if __name__ == "__main__":
    data = {
        "packages": pkg_stats(),
        "routes": routes(),
        "schema": schema(),
        "package_deps": package_deps()[0],
        "package_deps_detail": package_deps()[1],
        "generated_at": "2026-12-02",
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print("routes:", len(data["routes"]))
    print("tables:", len(data["schema"]["tables"]))
    print("migrations:", len(data["schema"]["migrations"]))
    print("deps:", json.dumps(data["package_deps"], ensure_ascii=False))
    print("packages:", {k: (v["files"], v["lines"]) for k, v in data["packages"].items()})
