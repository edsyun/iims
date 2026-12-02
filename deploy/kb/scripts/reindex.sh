#!/usr/bin/env bash
# 重建索引：清掉本机索引缓存，再拉起容器（下次提问重新建）。
#
# 什么时候用：改了代码想立刻生效 / 换了 embedding 模型（维度变了，旧索引必须作废）/
#              怀疑索引与工作树不一致。
# 代价：全仓重建数分钟，期间问答会变慢。
#
# 用法：deploy/kb/scripts/reindex.sh [--yes]
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./_common.sh
. "$HERE/_common.sh"

TARGET="$KB_INDEX_HOST_DIR"

# ── 删除前的护栏：只允许清一个明确的、非仓库内的索引缓存目录 ──────────────
case "$TARGET" in
  ""|"/"|"$HOME"|"$HOME/"|"$ROOT"|"$ROOT/"|"$PKG")
    echo "拒绝执行：索引目录被解析为不安全路径（${TARGET}）。请检查 deploy/kb/.env 的 KB_INDEX_HOST_DIR。" >&2
    exit 1
    ;;
esac
case "$TARGET" in
  /*) ;;
  *) echo "拒绝执行：索引目录必须是绝对路径（当前 ${TARGET}）" >&2; exit 1 ;;
esac

echo "将清空索引缓存：$TARGET"
[ -d "$TARGET" ] && du -sh "$TARGET" 2>/dev/null || echo "（目录尚不存在，等同无需清理）"

if [ "${1:-}" != "--yes" ]; then
  printf '确认继续？输入 yes 回车：'
  read -r answer
  [ "$answer" = "yes" ] || { echo "已取消"; exit 1; }
fi

docker compose down
mkdir -p "$TARGET"
find "$TARGET" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
echo "缓存已清空，重新起服..."

exec "$HERE/up.sh"
