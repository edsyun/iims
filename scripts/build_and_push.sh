#!/usr/bin/env bash
# =============================================================================
# build_and_push.sh — 构建 IIMS Docker 镜像并推送到远程仓库
#
# 用法:
#   # 通过环境变量提供凭据（推荐，避免硬编码）:
#   DOCKER_USERNAME=jenkins DOCKER_PASSWORD='Fts-123456' \
#       ./scripts/build_and_push.sh 1.0.0-Beta
#
#   # 指定标签:
#   DOCKER_USERNAME=jenkins DOCKER_PASSWORD='Fts-123456' \
#       ./scripts/build_and_push.sh 1.0.0-Beta
#
#   # 只构建，不推送:
#   DOCKER_USERNAME=jenkins DOCKER_PASSWORD='Fts-123456' \
#       ./scripts/build_and_push.sh 1.0.0-Beta --no-push
# =============================================================================

set -euo pipefail

# --------------------------- 可配置变量 ---------------------------
REGISTRY="docker.tcc-cloud.com"
NAMESPACE="psp"
IMAGE_NAME="psp-iims"
# 默认标签（可从命令行覆盖）
IMAGE_TAG="${1:-1.0.0-Beta}"
FULL_IMAGE="${REGISTRY}/${NAMESPACE}/${IMAGE_NAME}:${IMAGE_TAG}"

# 仓库根目录（脚本所在目录的上一级）
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# 构建选项（可从命令行覆盖）
BUILD_NO_PUSH="no"
if [[ "${2:-}" == "--no-push" ]]; then
    BUILD_NO_PUSH="yes"
fi

# --------------------------- Docker Desktop socket 路径（macOS）---------------------------
DOCKER_SOCKET="${DOCKER_HOST:-}"
if [[ -z "$DOCKER_SOCKET" ]]; then
    # 尝试 Docker Desktop 默认 socket 路径
    if [[ -S "/Users/zhangxc/.docker/run/docker.sock" ]]; then
        DOCKER_SOCKET="unix:///Users/zhangxc/.docker/run/docker.sock"
    elif [[ -S "/var/run/docker.sock" ]]; then
        DOCKER_SOCKET="unix:///var/run/docker.sock"
    fi
fi

# 临时 Docker 配置目录（绕过 keychain 问题）
DOCKER_TMP_CONFIG="/tmp/docker-build-config"
mkdir -p "${DOCKER_TMP_CONFIG}"

# 认证信息（从环境变量读取，避免硬编码到脚本或 argv）
DOCKER_USERNAME="${DOCKER_USERNAME:-}"
DOCKER_PASSWORD="${DOCKER_PASSWORD:-}"

# --------------------------- 前置检查 ---------------------------
echo "============================================"
echo " IIMS Docker 镜像构建与推送"
echo "============================================"

# 检查 Docker 是否可用
if ! command -v docker &> /dev/null; then
    echo "❌ 错误: 未找到 docker 命令，请先安装 Docker。"
    exit 1
fi

# 检查 Docker socket
if [[ -n "$DOCKER_SOCKET" ]]; then
    export DOCKER_HOST="${DOCKER_SOCKET}"
    echo "  Docker socket : ${DOCKER_SOCKET}"
fi

# 检查仓库根目录是否存在 Dockerfile
if [[ ! -f "${REPO_ROOT}/Dockerfile" ]]; then
    echo "❌ 错误: 在 ${REPO_ROOT} 下未找到 Dockerfile。"
    exit 1
fi

echo ""
echo "  镜像标签 : ${FULL_IMAGE}"
echo "  仓库目录 : ${REPO_ROOT}"
echo "  推送镜像 : $( [[ "$BUILD_NO_PUSH" == "yes" ]] && echo '跳过' || echo '推送' )"
echo ""

# --------------------------- 构建镜像 ---------------------------
echo ">>> 开始构建镜像: ${FULL_IMAGE}"
echo "--------------------------------------------"

DOCKER_CONFIG="${DOCKER_TMP_CONFIG}" docker build \
    -t "${FULL_IMAGE}" \
    -f "${REPO_ROOT}/Dockerfile" \
    "${REPO_ROOT}"

echo ""
echo "✅ 镜像构建完成: ${FULL_IMAGE}"

# --------------------------- 推送镜像 ---------------------------
if [[ "$BUILD_NO_PUSH" == "yes" ]]; then
    echo ""
    echo "⏭️  已指定 --no-push，跳过推送。"
    exit 0
fi

# 如果提供了凭据，手动写入 auth（绕过 keychain）
if [[ -n "$DOCKER_USERNAME" && -n "$DOCKER_PASSWORD" ]]; then
    AUTH_KEY=$(echo -n "${DOCKER_USERNAME}:${DOCKER_PASSWORD}" | base64)
    cat > "${DOCKER_TMP_CONFIG}/config.json" <<EOF
{
  "auths": {
    "${REGISTRY}": {
      "auth": "${AUTH_KEY}"
    }
  }
}
EOF
    echo "  认证信息已配置（用户: ${DOCKER_USERNAME}）"
elif [[ -n "$DOCKER_USERNAME" ]]; then
    echo "⚠️  已指定 DOCKER_USERNAME 但未提供 DOCKER_PASSWORD，跳过认证配置。"
fi

echo ""
echo ">>> 开始推送镜像到 ${REGISTRY}"
echo "--------------------------------------------"

DOCKER_CONFIG="${DOCKER_TMP_CONFIG}" docker push "${FULL_IMAGE}"

echo ""
echo "✅ 镜像推送完成: ${FULL_IMAGE}"
echo ""
echo "============================================"
echo " 完成！镜像地址: ${FULL_IMAGE}"
echo "============================================"
