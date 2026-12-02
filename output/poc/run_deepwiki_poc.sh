#!/usr/bin/env bash
# 方案 B 可复现脚本：DeepWiki-Open 接本地 omlx（OpenAI 兼容端点）
# 前置：本机已拉 ghcr.io/asyncfuncai/deepwiki-open:latest (arm64)
#       omlx 运行在 127.0.0.1:8000/v1，.env 内有 IIMS_LLM_API_KEY
#
# 【已废弃，仅留档】写死了当时的绝对路径，只有 PoC 当事人能跑。
# 日常请用 deploy/kb/scripts/up.sh（路径现算、密钥走 env_file、配置模板化）。
set -euo pipefail

ROOT="/Users/zhangxc/WorkBuddy/Worktrees/psp-iims/develop-87e6069c"
ENV_FILE="/Users/zhangxc/workspace/pspprj/psp-iims/.env"
CFG="$ROOT/deploy/kb/config"

# 从 .env 读密钥，不打印、不写文件
KEY=$(python3 -c "print([l.split('=',1)[1].strip().strip('\"').strip(\"'\") for l in open('$ENV_FILE') if l.startswith('IIMS_LLM_API_KEY=')][0])")

docker rm -f deepwiki-poc >/dev/null 2>&1 || true
docker run -d --name deepwiki-poc \
  -p 8001:8001 -p 3000:3000 \
  -e OPENAI_API_KEY="$KEY" \
  -e OPENAI_BASE_URL="http://host.docker.internal:8000/v1" \
  -e PORT=8001 \
  -v "$ROOT:/repos/psp-iims:ro" \
  -v "$CFG/embedder.json:/app/api/config/embedder.json:ro" \
  -v "$CFG/generator.json:/app/api/config/generator.json:ro" \
  -v "$HOME/.adalflow-poc:/root/.adalflow" \
  --add-host=host.docker.internal:host-gateway \
  ghcr.io/asyncfuncai/deepwiki-open:latest

echo "等待后端就绪（Python 加载 faiss 约需 30-60 秒）..."
for i in $(seq 1 30); do
  if [ "$(curl -s -m 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:8001/ 2>/dev/null || echo 0)" = "200" ]; then
    echo "API 就绪"; break
  fi
  sleep 3
done

echo "--- 模型配置 ---"
curl -s http://127.0.0.1:8001/models/config

echo; echo "--- 发一次 RAG 问答（首次会建索引） ---"
curl -s -N -X POST http://127.0.0.1:8001/chat/completions/stream \
  -H 'Content-Type: application/json' \
  --data-binary @- <<'JSON'
{
  "repo_url": "/repos/psp-iims/output/poc/deepwiki-mini-repo",
  "type": "local",
  "messages": [{"role": "user", "content": "告警抑制窗口是多久？判定条件是什么？"}],
  "provider": "openai",
  "model": "Qwen3.6-35B-A3B-4bit",
  "language": "zh"
}
JSON

echo; echo "前端页面：http://127.0.0.1:3000"
