#!/usr/bin/env bash
# 起一个本机的代码知识索引实例（DeepWiki-Open + 本地 omlx）。
#
# 定位：**配置共享**，不是服务共享。每人仍在本机跑一个容器、自己建一次索引；
# 但不需要自己摸索改 JSON、不需要手写 docker run、不需要把绝对路径改成自己的。
#
# 用法：deploy/kb/scripts/up.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# .env 不存在时先生成再退出，后续步骤才有 KB_* 可读
if [ ! -f "$HERE/../.env" ]; then
  cp "$HERE/../.env.example" "$HERE/../.env"
  echo "已生成 deploy/kb/.env（来自 .env.example），确认模型与端点后重新执行本脚本。"
  exit 1
fi

# shellcheck source=./_common.sh
. "$HERE/_common.sh"

if [ ! -d "$KB_REPO_HOST_DIR/iims_server" ]; then
  echo "KB_REPO_HOST_DIR=$KB_REPO_HOST_DIR 不像本仓库根目录（缺 iims_server/）" >&2
  exit 1
fi

# 密钥：优先 KB_LLM_API_KEY；否则复用仓库根 .env 的 IIMS_LLM_API_KEY（同一把钥匙只存一份）
KEY="${KB_LLM_API_KEY:-}"
if [ -z "$KEY" ] && [ -f "$ROOT/.env" ]; then
  KEY="$(sed -n 's/^IIMS_LLM_API_KEY=//p' "$ROOT/.env" | head -1 | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")"
fi
if [ -z "$KEY" ]; then
  echo "未找到大模型密钥：请在 deploy/kb/.env 填 KB_LLM_API_KEY，或在仓库根 .env 配 IIMS_LLM_API_KEY。" >&2
  exit 1
fi

# 端点：KB_LLM_BASE_URL 优先；否则复用仓库根 IIMS_LLM_BASE_URL（容器内是 host.docker.internal 写法）
BASE_URL="${KB_LLM_BASE_URL:-}"
if [ -z "$BASE_URL" ] && [ -f "$ROOT/.env" ]; then
  BASE_URL="$(sed -n 's/^IIMS_LLM_BASE_URL=//p' "$ROOT/.env" | head -1 | sed -e 's/^"//' -e 's/"$//')"
fi
BASE_URL="${BASE_URL:-http://host.docker.internal:8000/v1}"
KB_LLM_MODEL="${KB_LLM_MODEL:-Qwen3.6-35B-A3B-4bit}"
KB_EMBED_MODEL="${KB_EMBED_MODEL:-bge-m3-mlx-4bit}"
export KB_LLM_BASE_URL="$BASE_URL" KB_LLM_MODEL KB_EMBED_MODEL

# 密钥只经 env_file 进容器：600、不入库、不出现在 argv 与 shell history
mkdir -p .kb-runtime
( umask 077; : > .kb-runtime/runtime.env )
{
  printf 'OPENAI_BASE_URL=%s\n' "$BASE_URL"
  printf 'OPENAI_API_KEY=%s\n' "$KEY"
} > .kb-runtime/runtime.env
chmod 600 .kb-runtime/runtime.env

python3 "$HERE/render_config.py"
mkdir -p "$KB_INDEX_HOST_DIR" "$KB_TIKTOKEN_HOST_DIR"
if [ -z "$(ls -A "$KB_TIKTOKEN_HOST_DIR" 2>/dev/null)" ]; then
  echo "提示：tiktoken 缓存为空，首次启动会在容器内下载编码表（约 1.7MB），需能访问外网。"
fi

docker compose up -d

echo "等待后端就绪（首次加载 faiss 约 30-60 秒）..."
for _ in $(seq 1 40); do
  if curl -fsS -m 3 -o /dev/null "http://127.0.0.1:$KB_API_PORT/" 2>/dev/null; then
    echo "后端就绪"
    break
  fi
  sleep 3
done

cat <<EOF

  前端页面  http://127.0.0.1:$KB_UI_PORT
  API       http://127.0.0.1:$KB_API_PORT

  仓库（索引 key，全组统一）  $CONTAINER_REPO_PATH
  索引缓存                    $KB_INDEX_HOST_DIR

  首次提问触发建索引（全仓数分钟），之后秒级返回。
  问答      deploy/kb/scripts/ask.sh "告警抑制窗口是多久？"
  重建索引  deploy/kb/scripts/reindex.sh
  停服      docker compose -f deploy/kb/docker-compose.yml down
EOF
