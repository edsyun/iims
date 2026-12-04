#!/usr/bin/env bash
# =============================================================================
# tag_and_trigger_ci.sh — 打 tag 并推送，自动触发 Forgejo CI 双仓库推送
#
# 用法:
#   # 从 iims_server.__version__ 派生 tag（2.0.2 → v2.0.2）:
#   ./scripts/tag_and_trigger_ci.sh
#
#   # 显式指定版本:
#   ./scripts/tag_and_trigger_ci.sh 2.0.3
#
#   # 只本地打 tag 不推送（预演）:
#   ./scripts/tag_and_trigger_ci.sh --dry-run
#   # 或显式版本 + 预演:
#   ./scripts/tag_and_trigger_ci.sh 2.0.3 --dry-run
#
# 触发链路: push tag v* → unit + docker-smoke + docker-build-push
# （arm64 推 Forgejo 127.0.0.1:3001/psp/iims，amd64 远程构建推 docker.tcc-cloud.com）
# =============================================================================

set -euo pipefail

DRY_RUN="no"
VERSION=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run) DRY_RUN="yes"; shift ;;
        *)        VERSION="$1"; shift ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

# --------------------------- 前置检查 ---------------------------
echo "============================================"
echo " IIMS 发布 tag 触发 CI"
echo "============================================"

if ! git rev-parse --git-dir >/dev/null 2>&1; then
    echo "❌ 错误: 当前目录不是 git 仓库。"
    exit 1
fi

# 版本号：显式参数优先，否则从唯一来源 iims_server.__version__ 派生
if [[ -z "$VERSION" ]]; then
    if ! VERSION="$(python3 -c 'from iims_server import __version__; print(__version__)' 2>/dev/null)"; then
        echo "❌ 错误: 无法从 iims_server.__version__ 派生版本号，请显式传参。"
        exit 1
    fi
fi
TAG="v${VERSION}"
FULL_IMAGE_AMD="docker.tcc-cloud.com/psp/iims:${TAG}"
FULL_IMAGE_ARM="127.0.0.1:3001/psp/iims:${TAG}"

# tag 不得重复（本地或远端任一存在即拒绝，避免误覆盖发布历史）
if git rev-parse -q --verify "refs/tags/${TAG}" >/dev/null 2>&1; then
    echo "❌ 错误: 本地已存在 tag ${TAG}（对应 $(git rev-parse --short "refs/tags/${TAG}")）。"
    exit 1
fi
if git ls-remote --tags origin "refs/tags/${TAG}" 2>/dev/null | grep -q .; then
    echo "❌ 错误: 远端 origin 已存在 tag ${TAG}。"
    exit 1
fi

# 版本一致性门禁（__version__ / CHANGELOG / compose 三处对齐）先跑一遍
echo "→ 版本一致性门禁"
if ! python3 scripts/check_version_consistency.py; then
    echo "❌ 错误: 版本一致性未过，tag 中止（先修 CHANGELOG / compose 的版本号）。"
    exit 1
fi

# 工作区未提交内容提醒（交互终端才询问；非交互如 CI/管道直接继续）
if [[ -n "$(git status --porcelain)" ]]; then
    echo "⚠️  工作区有未提交改动（tag 指向 HEAD，这些改动不在发布内容里）:"
    git status --porcelain | head -5
    if [[ -t 0 ]]; then
        echo "   继续请按回车，中止 Ctrl-C..."
        read -r _
    fi
fi

# HEAD 必须已在 origin（tag push 会把提交一起推上去，避免发布内容缺提交）
if ! git fetch origin --quiet 2>/dev/null; then
    echo "⚠️  fetch origin 失败（非致命，继续）"
fi
LOCAL_HEAD="$(git rev-parse HEAD)"
REMOTE_HEADS="$(git ls-remote origin develop 2>/dev/null | awk '{print $1}')"
if [[ -n "$REMOTE_HEADS" && "$LOCAL_HEAD" != "$REMOTE_HEADS" ]]; then
    echo "⚠️  本地 HEAD（${LOCAL_HEAD:0:8}）领先 origin/develop（${REMOTE_HEADS:0:8}）。"
    echo "   tag push 会把本地提交一起推上去；若这些提交还没评审，考虑先合 develop。"
fi

# --------------------------- 打 tag 并推送 ---------------------------
echo ""
echo "  发布 tag : ${TAG}"
echo "  镜像     : ${FULL_IMAGE_ARM}"
echo "            ${FULL_IMAGE_AMD}"

if [[ "$DRY_RUN" == "yes" ]]; then
    git tag "${TAG}" HEAD
    echo ""
    echo "⏭️  --dry-run：tag ${TAG} 已打到本地，未推送。"
    exit 0
fi

git tag "${TAG}" HEAD
echo "→ 推送 tag 到 origin（触发 CI）..."
git push origin "refs/tags/${TAG}"

echo ""
echo "✅ tag ${TAG} 已推送，CI 已触发："
echo "   1. unit（全量测试 + 门禁）"
echo "   2. docker-smoke（arm64 构建 + 29 项冒烟）"
echo "   3. docker-build-push（arm64 → Forgejo / amd64 → tcc-cloud.com）"
echo ""
echo "   Forgejo Actions：http://127.0.0.1:3001/zhangxc/psp-iims/actions"
echo "   推送后约 10-20 分钟看结果；两个仓库各验证一次："
echo "     docker pull ${FULL_IMAGE_ARM}  # 本机 arm64"
echo "     docker pull ${FULL_IMAGE_AMD}  # amd64 机器"
