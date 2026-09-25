#!/usr/bin/env bash
# =============================================================================
# k8s-deploy.sh — IIMS Kubernetes 一键部署脚本
#
# 用法:
#   # 完整部署（推荐首次）:
#   ./scripts/k8s-deploy.sh deploy
#
#   # 仅更新配置（不改数据）:
#   ./scripts/k8s-deploy.sh update
#
#   # 回滚到上一版本:
#   ./scripts/k8s-deploy.sh rollback
#
#   # 查看部署状态:
#   ./scripts/k8s-deploy.sh status
#
#   # 清理所有资源:
#   ./scripts/k8s-deploy.sh destroy
#
# 环境变量:
#   K8S_NAMESPACE        — 命名空间（默认: iims）
#   K8S_IMAGE_TAG       — 镜像标签（默认: 1.0.0-Beta）
#   K8S_STORAGE_CLASS   — StorageClass（默认: 空字符串，使用集群默认）
#   K8S_ADMIN_PASSWORD  — 管理员密码（首次部署必需）
#   K8S_ADMIN_USERNAME  — 管理员用户名（默认: admin）
# =============================================================================

set -euo pipefail

# --------------------------- 配置 ---------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
K8S_DIR="${SCRIPT_DIR}/../k8s"
NAMESPACE="${K8S_NAMESPACE:-iims}"
IMAGE_TAG="${K8S_IMAGE_TAG:-1.0.0-Beta}"
IMAGE="docker.tcc-cloud.com/psp/psp-iims:${IMAGE_TAG}"
STORAGE_CLASS="${K8S_STORAGE_CLASS:-}"
ADMIN_PASSWORD="${K8S_ADMIN_PASSWORD:-}"
ADMIN_USERNAME="${K8S_ADMIN_USERNAME:-admin}"

# --------------------------- 工具函数 ---------------------------
info()  { echo -e "\033[36m[INFO]\033[m  $*"; }
warn()  { echo -e "\033[33m[WARN]\033[m  $*"; }
error() { echo -e "\033[31m[ERROR]\033[m  $*" >&2; }

check_kubectl() {
    if ! command -v kubectl &> /dev/null; then
        error "未找到 kubectl 命令，请先安装或配置 kubeconfig。"
        exit 1
    fi
    if ! kubectl cluster-info &> /dev/null 2>&1; then
        error "无法连接到 Kubernetes 集群，请检查 kubeconfig 配置。"
        exit 1
    fi
}

check_k8s_dir() {
    if [[ ! -d "$K8S_DIR" ]]; then
        error "k8s 目录不存在: ${K8S_DIR}"
        exit 1
    fi
}

# --------------------------- 部署流程 ---------------------------
cmd_deploy() {
    info "============================================"
    info " IIMS Kubernetes 部署"
    info " 命名空间 : ${NAMESPACE}"
    info " 镜像     : ${IMAGE}"
    info "============================================"

    # 1. 创建命名空间
    info ">>> 创建命名空间..."
    kubectl create namespace "${NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f -

    # 2. 创建镜像仓库凭据
    info ">>> 创建镜像仓库凭据..."
    kubectl create secret docker-registry iims-registry-secret \
        --docker-server=docker.tcc-cloud.com \
        --docker-username=jenkins \
        --docker-password="${K8S_PASSWORD:-Fts-123456}" \
        --docker-email=jenkins@example.com \
        -n "${NAMESPACE}" \
        --dry-run=client -o yaml | kubectl apply -f -

    # 3. 创建 ConfigMap
    info ">>> 应用配置..."
    kubectl apply -f "${K8S_DIR}/configmap.yaml" -n "${NAMESPACE}"

    # 4. 创建 Secret（管理员密码）
    if [[ -z "$ADMIN_PASSWORD" ]]; then
        warn "未提供 K8S_ADMIN_PASSWORD，跳过 Secret 创建。"
        warn "首次部署请设置: K8S_ADMIN_PASSWORD='YourPassword' ./scripts/k8s-deploy.sh deploy"
    else
        info ">>> 创建管理员密码 Secret..."
        kubectl create secret generic iims-secret-data \
            --from-literal=IIMS_ADMIN_PASSWORD="${ADMIN_PASSWORD}" \
            -n "${NAMESPACE}" \
            --dry-run=client -o yaml | kubectl apply -f -
    fi

    # 5. 创建 PVC（持久化存储）
    info ">>> 创建持久化存储..."
    if [[ -n "$STORAGE_CLASS" ]]; then
        sed "s/storageClassName: \"\"/storageClassName: \"${STORAGE_CLASS}\"/" \
            "${K8S_DIR}/pvc.yaml" | kubectl apply -f -
    else
        kubectl apply -f "${K8S_DIR}/pvc.yaml"
    fi

    # 6. 创建 Deployment
    info ">>> 部署应用..."
    # 动态替换镜像标签
    sed "s|image: docker.tcc-cloud.com/psp/psp-iims:[^\"]*|image: ${IMAGE}|" \
        "${K8S_DIR}/deployment.yaml" | kubectl apply -f -

    # 7. 创建 Service
    info ">>> 创建 Service..."
    kubectl apply -f "${K8S_DIR}/service.yaml" -n "${NAMESPACE}"

    # 8. 创建 Pod 中断预算（防止自愿中断导致停机）
    info ">>> 创建 Pod 中断预算..."
    kubectl apply -f "${K8S_DIR}/pdb.yaml" -n "${NAMESPACE}"

    # 9. 等待 Pod 就绪
    info ">>> 等待 Pod 就绪..."
    kubectl rollout status deployment/iims -n "${NAMESPACE}" --timeout=300s

    # 9. 显示部署信息
    info "============================================"
    info " 部署完成！"
    info " 服务地址（集群内）: http://iims.${NAMESPACE}.svc.cluster.local:8642"
    info " 查看日志:   kubectl logs -f deployment/iims -n ${NAMESPACE}"
    info " 查看状态:   kubectl get pods -n ${NAMESPACE}"
    info "============================================"
}

# --------------------------- 更新流程 ---------------------------
cmd_update() {
    info ">>> 更新配置（不重建 PVC）..."

    # 更新 ConfigMap 和 Secret
    kubectl apply -f "${K8S_DIR}/configmap.yaml" -n "${NAMESPACE}"

    # 更新 Deployment（触发滚动更新）
    info ">>> 更新 Deployment..."
    sed "s|image: docker.tcc-cloud.com/psp/psp-iims:[^\"]*|image: ${IMAGE}|" \
        "${K8S_DIR}/deployment.yaml" | kubectl apply -f -

    # 等待滚动更新完成
    info ">>> 等待滚动更新完成..."
    kubectl rollout status deployment/iims -n "${NAMESPACE}" --timeout=300s

    info "更新完成。"
}

# --------------------------- 回滚 ---------------------------
cmd_rollback() {
    info ">>> 回滚到上一版本..."
    kubectl rollout undo deployment/iims -n "${NAMESPACE}"
    kubectl rollout status deployment/iims -n "${NAMESPACE}" --timeout=300s
    info "回滚完成。"
}

# --------------------------- 状态查看 ---------------------------
cmd_status() {
    info "============================================"
    info " IIMS 部署状态"
    info "============================================"

    echo ""
    info "Pod 状态:"
    kubectl get pods -n "${NAMESPACE}" -l app.kubernetes.io/name=psp-iims

    echo ""
    info "Service:"
    kubectl get svc -n "${NAMESPACE}" -l app.kubernetes.io/name=psp-iims

    echo ""
    info "PVC:"
    kubectl get pvc -n "${NAMESPACE}" -l app.kubernetes.io/name=psp-iims

    echo ""
    info "Pod 中断预算:"
    kubectl get pdb -n "${NAMESPACE}" -l app.kubernetes.io/name=psp-iims

    echo ""
    info "Deployment:"
    kubectl get deployment iims -n "${NAMESPACE}" -o wide

    echo ""
    info "最近事件:"
    kubectl get events -n "${NAMESPACE}" --sort-by='.lastTimestamp' | tail -10

    info "============================================"
}

# --------------------------- 清理 ---------------------------
cmd_destroy() {
    warn "此操作将删除命名空间 ${NAMESPACE} 中的所有资源！"
    read -p "确认删除？(y/N) " -n 1 -r
    echo
    if [[ ! "$REPLY" =~ ^[Yy]$ ]]; then
        info "已取消。"
        exit 0
    fi

    info ">>> 删除命名空间 ${NAMESPACE}..."
    kubectl delete namespace "${NAMESPACE}"

    info "清理完成。"
}

# --------------------------- 主入口 ---------------------------
main() {
    local command="${1:-help}"

    case "$command" in
        deploy)
            check_kubectl
            check_k8s_dir
            cmd_deploy
            ;;
        update)
            check_kubectl
            check_k8s_dir
            cmd_update
            ;;
        rollback)
            check_kubectl
            cmd_rollback
            ;;
        status)
            check_kubectl
            cmd_status
            ;;
        destroy)
            check_kubectl
            cmd_destroy
            ;;
        help|*)
            echo "用法: $0 <command>"
            echo ""
            echo "命令:"
            echo "  deploy    完整部署（首次）"
            echo "  update    更新配置和镜像（滚动更新）"
            echo "  rollback  回滚到上一版本"
            echo "  status    查看部署状态"
            echo "  destroy   清理所有资源"
            echo ""
            echo "环境变量:"
            echo "  K8S_NAMESPACE        命名空间（默认: iims）"
            echo "  K8S_IMAGE_TAG       镜像标签（默认: 1.0.0-Beta）"
            echo "  K8S_STORAGE_CLASS   StorageClass（默认: 使用集群默认）"
            echo "  K8S_ADMIN_PASSWORD  管理员密码（首次部署必需）"
            echo "  K8S_ADMIN_USERNAME  管理员用户名（默认: admin）"
            ;;
    esac
}

main "$@"
