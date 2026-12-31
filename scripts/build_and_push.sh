#!/usr/bin/env bash
# =============================================================================
# build_and_push.sh — 构建 IIMS 服务端 Docker 镜像并推送到远程仓库
#
# 用法:
#   # 通过环境变量提供凭据（推荐，避免硬编码）:
#   DOCKER_USERNAME=jenkins DOCKER_PASSWORD='<从密钥管理取>' \
#       ./scripts/build_and_push.sh
#
#   # 指定标签（不传则从 iims_server.__version__ 派生）:
#   ./scripts/build_and_push.sh 2.0.0
#
#   # 只构建，不推送:
#   ./scripts/build_and_push.sh "$(python3 -c 'from iims_server import __version__; print(__version__)')})" --no-push
#
#   # 指定 Dockerfile（默认根目录 Dockerfile=amd64；本地 arm64 用 Dockerfile-linuxarm64）:
#   ./scripts/build_and_push.sh v2.0.1 --dockerfile Dockerfile-linuxarm64
#
#   # 跨架构模拟构建（无远程机时的 amd64 回退，依赖 buildx + QEMU）:
#   ./scripts/build_and_push.sh v2.0.1 --platform linux/amd64
# =============================================================================

set -euo pipefail

# 仓库根目录（脚本所在目录的上一级）
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# --------------------------- 可配置变量 ---------------------------
# 公开仓库未拍板时不设置可推送的默认地址，避免误把镜像发到占位域名。
# `--no-push` 可使用 local 前缀；真正推送必须显式提供 IIMS_REGISTRY。
REGISTRY="${IIMS_REGISTRY:-local}"
NAMESPACE="${IIMS_IMAGE_NAMESPACE:-psp}"
IMAGE_NAME="${IIMS_IMAGE_NAME:-iims}"

# 命令行参数：TAG / --no-push / --dockerfile <path> / --platform <os/arch>
IMAGE_TAG="${IMAGE_TAG:-$(python3 -c 'from iims_server import __version__; print(__version__)')}"
BUILD_NO_PUSH="no"
DOCKERFILE="${REPO_ROOT}/Dockerfile"
PLATFORM=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --no-push)    BUILD_NO_PUSH="yes"; shift ;;
        --dockerfile) DOCKERFILE="$2"; shift 2 ;;
        --platform)   PLATFORM="$2"; shift 2 ;;
        *)            IMAGE_TAG="$1"; shift ;;
    esac
done
# 默认标签：从版本号唯一来源派生（iims_server/__init__.py），不再写死字面量。
FULL_IMAGE="${REGISTRY}/${NAMESPACE}/${IMAGE_NAME}:${IMAGE_TAG}"

if [[ "$BUILD_NO_PUSH" == "no" && ( -z "${IIMS_REGISTRY:-}" || "$REGISTRY" == "local" || "$REGISTRY" == *.example.com ) ]]; then
    echo "❌ 错误: 推送前必须设置有效的 IIMS_REGISTRY（不能使用占位域名）。"
    exit 1
fi

# 远程主机（可选，用于在目标服务器上构建，解决跨架构问题）
REMOTE_HOST="${REMOTE_HOST:-}"

# --------------------------- Docker Desktop socket 路径（macOS）---------------------------
DOCKER_SOCKET="${DOCKER_HOST:-}"
if [[ -z "$DOCKER_SOCKET" ]]; then
    # 尝试 Docker Desktop 默认 socket 路径
    if [[ -S "${HOME}/.docker/run/docker.sock" ]]; then
        DOCKER_SOCKET="unix://${HOME}/.docker/run/docker.sock"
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
if [[ ! -f "${DOCKERFILE}" ]]; then
    echo "❌ 错误: 在 ${REPO_ROOT} 下未找到 Dockerfile。"
    exit 1
fi

echo ""
echo "  镜像标签 : ${FULL_IMAGE}"
echo "  Dockerfile : ${DOCKERFILE#${REPO_ROOT}/}"
echo "  仓库目录 : ${REPO_ROOT}"
echo "  推送镜像 : $( [[ "$BUILD_NO_PUSH" == "yes" ]] && echo '跳过' || echo '推送' )"
if [[ -n "$PLATFORM" ]]; then
    echo "  目标平台 : ${PLATFORM}（跨架构模拟构建）"
fi
if [[ -n "$REMOTE_HOST" ]]; then
    echo "  远程构建 : ${REMOTE_HOST}"
else
    echo "  远程构建 : 本地"
fi
echo ""

# --------------------------- 认证配置（绕过 keychain）---------------------------
configure_auth() {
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
}

# --------------------------- 本地构建 ---------------------------
build_locally() {
    echo ">>> 开始构建镜像: ${FULL_IMAGE}"
    echo "--------------------------------------------"

    # 先构建到本地，统一由 push_image() 推送，避免构建阶段和收尾阶段重复 push。
    # --no-push 也复用同一条路径，镜像会保留在本地供调试。
    # --platform 走 buildx（跨架构模拟，如 amd64 回退）；DOCKERFILE 可指向 arm64 专用文件。
    # DOCKER_BUILDKIT=1 必须内联：act_runner 的 host job 不注入 step 级 env。
    # ⚠️ 跨架构必须 buildx + --pull：本机缓存的 python:3.14.2-slim 是 arm64 变体，
    # 普通 docker build --platform 会复用它，产出"标记 amd64、内容 arm64"的坏镜像
    # （实测 uname -m=aarch64）。--pull 强制按目标平台重拉底座，RUN 步在 qemu 下执行。
    if [[ -n "$PLATFORM" ]]; then
        DOCKER_BUILDKIT=1 DOCKER_CONFIG="${DOCKER_TMP_CONFIG}" docker buildx build \
            --platform "${PLATFORM}" --pull \
            -t "${FULL_IMAGE}" \
            -f "${DOCKERFILE}" \
            "${REPO_ROOT}"
    else
        DOCKER_BUILDKIT=1 DOCKER_CONFIG="${DOCKER_TMP_CONFIG}" docker build \
            -t "${FULL_IMAGE}" \
            -f "${DOCKERFILE}" \
            "${REPO_ROOT}"
    fi

    echo ""
    echo "✅ 镜像构建完成: ${FULL_IMAGE}"
}

# --------------------------- 远程构建（在目标服务器上构建）---------------------------
build_remotely() {
    if ! command -v ssh &> /dev/null; then
        echo "❌ 错误: 未找到 ssh 命令，无法远程构建。"
        exit 1
    fi

    echo ">>> 远程构建: ${REMOTE_HOST}"
    echo "--------------------------------------------"

    # 创建临时目录用于传输构建上下文
    TEMP_DIR=$(mktemp -d)
    trap "rm -rf '${TEMP_DIR}'" EXIT

    # 复制必要的构建文件到临时目录
    # iims_server 用 git archive 从 git 对象库导出快照（不读工作区文件，
    # 顺带排除 .pyc 等未跟踪杂物）；单文件 cp 不受影响。
    cp "${DOCKERFILE}" "${TEMP_DIR}/"
    if ! git archive HEAD requirements-server.lock pyproject.toml README.md LICENSE NOTICE \
        iims_server docker-entrypoint.sh \
        | tar -xz -C "${TEMP_DIR}"; then
        echo "❌ 错误: git archive 导出构建上下文失败（工作区可能无提交？）"
        exit 1
    fi

    # 通过 SSH 远程构建并推送
    echo "  正在传输构建上下文到 ${REMOTE_HOST} ..."
    ssh "${REMOTE_HOST}" "mkdir -p /tmp/iims-build" 2>/dev/null || true
    scp -r "${TEMP_DIR}"/* "${REMOTE_HOST}:/tmp/iims-build/" 2>/dev/null

    echo "  正在远程构建镜像 ..."
    REMOTE_IMAGE_Q=$(printf '%q' "${FULL_IMAGE}")
    REMOTE_DOCKERFILE_Q=$(printf '%q' "$(basename "${DOCKERFILE}")")
    ssh "${REMOTE_HOST}" "cd /tmp/iims-build && DOCKER_BUILDKIT=1 docker build \
        -t ${REMOTE_IMAGE_Q} \
        -f ${REMOTE_DOCKERFILE_Q} \
        ." 2>&1

    if [[ "$BUILD_NO_PUSH" == "no" ]]; then
        echo "  正在远程推送镜像到 ${REGISTRY} ..."
        if [[ -n "$DOCKER_USERNAME" && -n "$DOCKER_PASSWORD" ]]; then
            REMOTE_REGISTRY_Q=$(printf '%q' "${REGISTRY}")
            REMOTE_USER_Q=$(printf '%q' "${DOCKER_USERNAME}")
            printf '%s' "$DOCKER_PASSWORD" | ssh "${REMOTE_HOST}" \
                "docker login ${REMOTE_REGISTRY_Q} --username ${REMOTE_USER_Q} --password-stdin" 2>&1
        fi
        ssh "${REMOTE_HOST}" "docker push ${REMOTE_IMAGE_Q}" 2>&1
        ssh "${REMOTE_HOST}" "docker logout ${REGISTRY}" >/dev/null 2>&1 || true
    fi

    # 清理远程临时文件
    ssh "${REMOTE_HOST}" "rm -rf /tmp/iims-build" 2>/dev/null || true

    echo ""
    echo "✅ 远程镜像构建完成: ${FULL_IMAGE}"
}

# --------------------------- 推送镜像 ---------------------------
push_image() {
    if [[ "$BUILD_NO_PUSH" == "yes" ]]; then
        echo ""
        echo "⏭️  已指定 --no-push，跳过推送。"
        exit 0
    fi

    if [[ -z "${IIMS_REGISTRY:-}" || "${REGISTRY}" == "local" || "${REGISTRY}" == *.example.com ]]; then
        echo "❌ 错误: 推送前必须设置有效的 IIMS_REGISTRY（不能使用占位域名）。"
        exit 1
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
}

# --------------------------- 主流程 ---------------------------
configure_auth

if [[ -n "$REMOTE_HOST" ]]; then
    # 远程构建模式（解决跨架构问题）
    build_remotely
else
    # 本地构建模式
    build_locally
fi

# 本地构建的镜像由此处推送；远程构建已在目标机完成推送，避免重复。
if [[ "$BUILD_NO_PUSH" == "no" && -z "$REMOTE_HOST" ]]; then
    push_image
fi
