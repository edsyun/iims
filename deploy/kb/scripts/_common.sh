#!/usr/bin/env bash
# 三个脚本（up / ask / reindex）的公共解析。只做"读现值"，不产生副作用。
#
# 铁律：所有路径都在**运行时**现算，绝不写死绝对路径——这是 PoC 脚本换台机器就挂的根因。
# shellcheck shell=bash
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PKG="$(cd "$HERE/.." && pwd)"
ROOT="$(git -C "$PKG" rev-parse --show-toplevel)"

# 索引 key 的承重约定：容器内路径恒为此值，全组统一，否则索引无法复用。
CONTAINER_REPO_PATH="/repos/psp-iims"

cd "$PKG"
if [ ! -f .env ]; then
  echo "缺少 deploy/kb/.env：先执行 scripts/up.sh，它会从 .env.example 生成。" >&2
  exit 1
fi

set -a
# shellcheck disable=SC1091
. ./.env
set +a

KB_REPO_HOST_DIR="${KB_REPO_HOST_DIR:-$ROOT}"
# 索引目录留空即取默认（仓库外，重新 clone 不丢）。这里直接展开 $HOME：
# 不要写成 .env 里放 ${HOME} 再由脚本替换——那层二次展开极易写错（曾把路径改成 //.kb-index/…）。
KB_INDEX_HOST_DIR="${KB_INDEX_HOST_DIR:-$HOME/.kb-index/deepwiki}"
# tiktoken 编码表缓存：镜像 import 期就要用，容器重建会丢，所以单独持久化。
# 与索引目录分开，reindex 清索引时不会连它一起删。
KB_TIKTOKEN_HOST_DIR="${KB_TIKTOKEN_HOST_DIR:-$HOME/.kb-index/tiktoken}"
KB_UI_PORT="${KB_UI_PORT:-3000}"
KB_API_PORT="${KB_API_PORT:-8001}"

export HERE PKG ROOT CONTAINER_REPO_PATH
export KB_REPO_HOST_DIR KB_INDEX_HOST_DIR KB_TIKTOKEN_HOST_DIR KB_UI_PORT KB_API_PORT
