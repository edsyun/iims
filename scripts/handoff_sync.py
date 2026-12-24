#!/usr/bin/env python3
"""提交后自动同步交接三件套中的 state.md 与 timeline.md。

由本地 .git/hooks/post-commit 调用（不入库）；也可手工执行：

    python3 scripts/handoff_sync.py

设计要点：
- 只做两件事：把最后一次提交追加到 `timeline.md` 的「自动同步记录」段，
  并把 `state.md` 的 HEAD / 最后更新 改成现值；不碰其它内容。
- 幂等：同一提交号只追加一次。
- 防递归：提交主题以 `chore(handoff):` 开头、或含 `[no-handoff-sync]` 时整体跳过。
- 改完自动 `git add` 这两个文件，让同步内容进入**下一次**提交；不自动 commit，
  避免 post-commit 里再提交造成递归。
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
STATE = ROOT / "state.md"
TIMELINE = ROOT / "timeline.md"
MARKER = "## 自动同步记录"


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, cwd=ROOT).strip()


def main() -> None:
    raw = git("log", "-1", "--date=format:%Y-%m-%d %H:%M",
              "--pretty=format:%H|%h|%ad|%s")
    full, short, when, subject = raw.split("|", 3)
    if subject.startswith("chore(handoff):") or "[no-handoff-sync]" in subject:
        return

    origin = git("rev-parse", "--short", "origin/develop")
    changed = []

    # 1) 时间线：同一提交号只记一次
    text = TIMELINE.read_text(encoding="utf-8")
    if short not in text:
        if MARKER not in text:
            text = text.rstrip() + f"\n\n---\n\n{MARKER}\n\n> 由 `scripts/handoff_sync.py` 在每次提交后自动追加。\n"
        text = text.rstrip() + f"\n- {when} · `{short}` {subject}\n"
        TIMELINE.write_text(text, encoding="utf-8")
        changed.append("timeline.md")

    # 2) state：HEAD 与更新时间
    text = STATE.read_text(encoding="utf-8")
    head_line = (
        f"- **HEAD / 远端**：`{short}`（`origin/develop` = `{origin}`；"
        f"自动同步于 {when}）"
    )
    text, n1 = re.subn(r"^- \*\*HEAD / 远端\*\*：.*$", head_line, text, count=1, flags=re.M)
    text, n2 = re.subn(r"^- \*\*最后更新\*\*：.*$", f"- **最后更新**：{when}（自动）",
                       text, count=1, flags=re.M)
    if n1 or n2:
        STATE.write_text(text, encoding="utf-8")
        changed.append("state.md")

    if changed:
        subprocess.run(["git", "add", *changed], cwd=ROOT, check=True)
        print(f"handoff_sync: 已暂存 {', '.join(changed)}（提交 {short}）")


if __name__ == "__main__":
    main()
