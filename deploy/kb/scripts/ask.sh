#!/usr/bin/env bash
# 命令行问一句（走 DeepWiki 的 RAG 问答接口），便于验证索引是否命中、以及不进浏览器时用。
#
# 用法：
#   deploy/kb/scripts/ask.sh "告警抑制窗口是多久？"
#   deploy/kb/scripts/ask.sh "邮件发送失败怎么处理？" iims_server     # 指定子目录
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./_common.sh
. "$HERE/_common.sh"

QUESTION="${1:-}"
if [ -z "$QUESTION" ]; then
  echo "用法：$0 \"问题\" [仓库内子目录]" >&2
  exit 2
fi
SUBPATH="${2:-}"
REPO="$CONTAINER_REPO_PATH${SUBPATH:+/$SUBPATH}"

payload="$(python3 - "$REPO" "$QUESTION" "${KB_LLM_MODEL:-Qwen3.6-35B-A3B-4bit}" <<'PY'
import json, sys
repo, question, model = sys.argv[1], sys.argv[2], sys.argv[3]
print(json.dumps({
    "repo_url": repo,
    "type": "local",
    "messages": [{"role": "user", "content": question}],
    "provider": "openai",
    "model": model,
    "language": "zh",
}, ensure_ascii=False))
PY
)"

# 首次提问会同步建索引：全仓 7.7 万行实测要十几分钟，所以默认给 30 分钟，
# 可用 KB_ASK_TIMEOUT 覆盖（单位秒）。
curl -sS -N --connect-timeout 10 --max-time "${KB_ASK_TIMEOUT:-1800}" \
  -X POST "http://127.0.0.1:$KB_API_PORT/chat/completions/stream" \
  -H 'Content-Type: application/json' \
  --data-binary "$payload"
echo
