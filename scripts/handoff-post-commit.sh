# BEGIN handoff sync (state.md / timeline.md)
# post-commit 钩子片段模板：由 scripts/install-hooks.sh 追加到 .git/hooks/post-commit 末尾。
# 只追加、不覆盖既有钩子（例如 Qoder tracker）；防递归逻辑在 scripts/handoff_sync.py 内。
_sync_repo="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
if [ -f "$_sync_repo/scripts/handoff_sync.py" ]; then
  python3 "$_sync_repo/scripts/handoff_sync.py" >> /tmp/handoff-sync.log 2>&1 || true
fi
# END handoff sync
