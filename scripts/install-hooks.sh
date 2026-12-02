#!/usr/bin/env bash
# 幂等安装交接同步钩子：把 scripts/handoff-post-commit.sh 追加到 post-commit 末尾。
# 不覆盖已有钩子（如 Qoder AI tracker）；重复执行不会重复插入。
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
common_dir="$(git rev-parse --git-common-dir)"
case "$common_dir" in
  /*) hooks_dir="$common_dir/hooks" ;;
  *)  hooks_dir="$repo_root/$common_dir/hooks" ;;
esac
hook="$hooks_dir/post-commit"
template="$repo_root/scripts/handoff-post-commit.sh"

if [ ! -f "$template" ]; then
  echo "缺少钩子模板：$template" >&2
  exit 1
fi

if [ -f "$hook" ] && grep -q '# BEGIN handoff sync' "$hook"; then
  echo "post-commit 已含交接同步段，跳过（幂等）：$hook"
  exit 0
fi

mkdir -p "$hooks_dir"
if [ -f "$hook" ]; then
  cp "$hook" "$hook.bak.$(date +%Y%m%d%H%M%S)"
  printf '\n' >> "$hook"
fi
cat "$template" >> "$hook"
chmod +x "$hook"
echo "已追加交接同步段到 $hook（原钩子已备份）"
