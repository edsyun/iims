#!/usr/bin/env python3
"""检查公开保留区是否残留内部地址、占位仓库或未完成的联系方式。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN = (
    "docker.tcc-cloud.com",
    "registry.example.com",
    "git.example.com",
    "mirrors.aliyun.com",
    "mirrors.cloud.tencent.com",
    "TODO: 开源前填写",
)
# 与 docs/assets/2026-11-23-public-exclusions.yml 的排除口径对齐：
# 公开分支生成时不携带的文件不参与公开保留区扫描。
SKIP_PARTS = {
    ".git", "docs/_archive", "tests",
    "scripts/tag_and_trigger_ci.sh",
    "docs/dev/ci-cd.md",
    "docs/dev/release-tag-ci-guide.md",
    "docs/dev/kb-index.md",
}
ROOT_FILES = {
    "README.md",
    "CHANGELOG.md",
    "RELEASE.md",
    "SECURITY.md",
    "CODE_OF_CONDUCT.md",
    "CONTRIBUTING.md",
    "Dockerfile",
    "docker-compose.yml",
    "pyproject.toml",
}


def _is_public(path: Path) -> bool:
    relative = path.relative_to(ROOT).as_posix()
    if relative == "scripts/check_public_placeholders.py":
        return False
    if any(relative == part or relative.startswith(part + "/") for part in SKIP_PARTS):
        return False
    return relative in ROOT_FILES or relative.startswith("docs/dev/") or relative.startswith("scripts/")


def main() -> int:
    hits: list[str] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or not _is_public(path):
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for line_no, line in enumerate(content.splitlines(), 1):
            for marker in FORBIDDEN:
                if marker in line:
                    hits.append(f"{path.relative_to(ROOT)}:{line_no}: {marker}")
    if hits:
        print("公开保留区发现未清理的内部地址或占位符：", file=sys.stderr)
        print("\n".join(hits), file=sys.stderr)
        return 1
    print("公开占位符检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
