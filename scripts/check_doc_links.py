#!/usr/bin/env python3
"""文档相对链接校验（2026-11-23 docs 重构配套，见 docs/plans/2026-11-23-docs-restructure-plan.md）。

扫描范围：README.md、AGENTS.md、docs/{designs,dev,user-guide} 下的 .md 与 docs/user-guide/*.html。
刻意不扫 docs/plans/、docs/prompts/、docs/_archive/——内部过程区与历史归档里存在指向
已出库内部资料的历史引用，属于已知状态（公开仓生成时这些目录整体排除）。

校验规则：
- markdown 链接 ``[text](target)`` 与 HTML 的 ``href=`` / ``src=`` 属性；
- 跳过 http(s)://、mailto:、data:、纯锚点（#…）；
- ``#fragment`` 剥离后只校验文件 / 目录存在，不校验小节存在；
- 相对目标按引用文件所在目录解析，``/`` 开头按仓库根解析。

退出码：0 = 全部通过；1 = 存在断链（打印 清单）。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)[^)]*\)")
HTML_ATTR_RE = re.compile(r'\b(?:href|src)="([^"]*)"')
SKIP_PREFIXES = ("http://", "https://", "mailto:", "data:", "#")


def scan_files() -> list[Path]:
    files: list[Path] = []
    files.append(ROOT / "README.md")
    files.append(ROOT / "AGENTS.md")
    for name in ("designs", "dev", "user-guide"):
        base = ROOT / "docs" / name
        if not base.is_dir():
            continue
        files.extend(p for p in base.rglob("*.md"))
        if name == "user-guide":
            files.extend(p for p in base.glob("*.html"))
    return [p for p in files if p.is_file()]


def check() -> list[str]:
    broken: list[str] = []
    for f in scan_files():
        text = f.read_text(encoding="utf-8", errors="ignore")
        targets = MD_LINK_RE.findall(text)
        if f.suffix == ".html":
            targets += HTML_ATTR_RE.findall(text)
        for raw in targets:
            target = raw.strip()
            if not target or target.startswith(SKIP_PREFIXES):
                continue
            path_part = target.split("#", 1)[0]
            if not path_part:
                continue  # 纯页内锚点
            if path_part.startswith("/"):
                resolved = ROOT / path_part.lstrip("/")
            else:
                resolved = (f.parent / path_part).resolve()
            if not resolved.exists():
                broken.append(f"{f.relative_to(ROOT)} -> {target}")
    return broken


def main() -> int:
    broken = check()
    if broken:
        print(f"❌ 发现 {len(broken)} 处断链：")
        for item in broken:
            print(f"  {item}")
        return 1
    scanned = len(scan_files())
    print(f"✅ 文档链接校验通过（扫描 {scanned} 个文件，零断链）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
