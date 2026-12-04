# IIMS Docker 镜像构建与推送指南

> 本文档聚焦**镜像构建 → 推送远程仓库**的完整流程，面向 CI/CD 流水线与手动发布场景。
> 配套：[`docker-deploy.md`](docker-deploy.md)、[`server-ops.md`](server-ops.md)。

## 1. 快速开始

```bash
cd /Users/zhangxc/workspace/pspprj/psp-iims

# 构建并推送（仓库地址必须显式提供，避免误推到占位域名）
IIMS_REGISTRY='<镜像仓地址>' IIMS_IMAGE_NAMESPACE=psp IIMS_IMAGE_NAME=iims \
DOCKER_USERNAME='<镜像仓用户名>' DOCKER_PASSWORD='<镜像仓访问凭据>' \
    ./scripts/build_and_push.sh 2.0.0

# 只构建，不推送（调试用）
./scripts/build_and_push.sh 2.0.0 --no-push

# 自定义标签
DOCKER_USERNAME='<镜像仓用户名>' DOCKER_PASSWORD='<镜像仓访问凭据>' \
    ./scripts/build_and_push.sh 2.0.1
```

`--no-push` 默认生成本地标签 `local/psp/iims:<TAG>`；推送时由 `IIMS_REGISTRY`、
`IIMS_IMAGE_NAMESPACE`、`IIMS_IMAGE_NAME` 组成目标地址。

## 2. 前置条件

| 项目 | 要求 |
|------|------|
| Docker | 29+（Docker Desktop 4.77+ 已验证） |
| 网络 | 构建机能访问 Debian 官方源与 PyPI；企业环境可通过构建参数配置镜像 |
| 认证 | 远程仓库用户名 + 密码（通过环境变量传入） |

### 2.1 Docker Desktop socket 路径

macOS Docker Desktop 的 socket 不在 `/var/run/docker.sock`，而在：

```
/Users/zhangxc/.docker/run/docker.sock
```

脚本已内置此路径检测，无需手动指定 `DOCKER_HOST`。

### 2.2 凭据安全

**不要**在脚本中硬编码凭据。通过环境变量传入：

```bash
# ✅ 推荐：环境变量（不落 history、不进 argv）
DOCKER_USERNAME='<镜像仓用户名>' DOCKER_PASSWORD='<镜像仓访问凭据>' ./scripts/build_and_push.sh

# ❌ 不推荐：命令行参数（ps 可见）
docker login <registry-host> -u '<用户名>'
```

## 3. 构建流程详解

### 3.1 镜像结构

基于 [`Dockerfile`](../../Dockerfile) 的多阶段构建：

```
┌─────────────────────────────────────────────┐
│  阶段 1：builder (python:3.14.2-slim-linuxarm64)          │
│  · apt 使用 Debian 官方源                    │
│  · pip install --prefix=/install '.[server]' │
│  · 清理 __pycache__ / tests / *.pyc          │
└─────────────────────────────────────────────┘
                    ↓ COPY --from=builder
┌─────────────────────────────────────────────┐
│  阶段 2：runtime (python:3.14.2-slim-linuxarm64)          │
│  · 复制 /install → /usr/local               │
│  · 复制源码 → /app/iims_server              │
│  · 创建非 root 用户 (uid 10001)              │
│  · EXPOSE 8642                               │
└─────────────────────────────────────────────┘
```

### 3.2 构建时间参考

| 场景 | 耗时 |
|------|------|
| 首次构建（冷启动） | ~3 分钟 |
| 只改源码（缓存命中） | < 1 秒 |
| 改 `pyproject.toml` | ~30 秒 |
| 改 `Dockerfile` | ~1-2 分钟 |

### 3.3 镜像体积

| 组成部分 | 大小 |
|----------|------|
| `python:3.14.2-slim-linuxarm64` 基础层 | ~222 MB |
| 依赖 site-packages | ~40 MB |
| 业务源码 (iims / iims_server) | ~2 MB |
| 其他 (apt / entrypoint / locale) | ~10 MB |
| **总计** | **~286 MB**（目标 < 300 MB ✅） |

> 上表体积与 §3.2 耗时是 2026-09 在 `python:3.11-slim` 上的实测基线；
> 2026-12-04 底座统一为 `python:3.14.2-slim-linuxarm64` 后数字会漂，
> 以 `docker images` / 实际构建输出为准（口径与优化手段不变）。

## 4. 推送流程

### 4.1 认证配置

脚本自动处理 macOS keychain 兼容问题：

1. 从环境变量读取 `DOCKER_USERNAME` 和 `DOCKER_PASSWORD`
2. 生成 base64 编码的 auth key：`echo -n "user:pass" \| base64`
3. 写入临时 config 文件 `/tmp/docker-build-config/config.json`
4. 通过 `DOCKER_CONFIG` 环境变量传递给 `docker push`

### 4.2 推送命令

```bash
DOCKER_CONFIG=/tmp/docker-build-config docker push \
    <IIMS_REGISTRY>/<IIMS_IMAGE_NAMESPACE>/<IIMS_IMAGE_NAME>:1.0.0-Beta
```

## 5. 脚本源码

[`scripts/build_and_push.sh`](../../scripts/build_and_push.sh) 核心逻辑：

```bash
#!/usr/bin/env bash
set -euo pipefail

REGISTRY="${IIMS_REGISTRY:-local}"
NAMESPACE="${IIMS_IMAGE_NAMESPACE:-psp}"
IMAGE_NAME="${IIMS_IMAGE_NAME:-iims}"
IMAGE_TAG="${1:-1.0.0-Beta}"
FULL_IMAGE="${REGISTRY}/${NAMESPACE}/${IMAGE_NAME}:${IMAGE_TAG}"

# 自动检测 Docker Desktop socket
DOCKER_SOCKET="${DOCKER_HOST:-}"
if [[ -z "$DOCKER_SOCKET" && -S "/Users/zhangxc/.docker/run/docker.sock" ]]; then
    DOCKER_SOCKET="unix:///Users/zhangxc/.docker/run/docker.sock"
fi

# 临时配置目录（绕过 keychain）
DOCKER_TMP_CONFIG="/tmp/docker-build-config"
mkdir -p "${DOCKER_TMP_CONFIG}"

# 构建（Dockerfile 使用 BuildKit cache mount）
DOCKER_BUILDKIT=1 DOCKER_CONFIG="${DOCKER_TMP_CONFIG}" docker build \
    -t "${FULL_IMAGE}" \
    -f "${REPO_ROOT}/Dockerfile" \
    "${REPO_ROOT}"

# 推送（如需认证，手动写入 config.json；脚本收尾阶段统一执行）
if [[ -n "$DOCKER_USERNAME" && -n "$DOCKER_PASSWORD" ]]; then
    AUTH_KEY=$(echo -n "${DOCKER_USERNAME}:${DOCKER_PASSWORD}" | base64)
    cat > "${DOCKER_TMP_CONFIG}/config.json" <<EOF
{ "auths": { "${REGISTRY}": { "auth": "${AUTH_KEY}" } } }
EOF
fi

DOCKER_CONFIG="${DOCKER_TMP_CONFIG}" docker push "${FULL_IMAGE}"
```

## 6. 故障排查

| 现象 | 原因 | 解决 |
|------|------|------|
| `Keychain Error (100001)` | macOS keychain 不可用 | 脚本自动使用临时 config 目录绕过 |
| `context "desktop-linux": context not found` | Docker Desktop 上下文未初始化 | 检查 socket 路径是否正确 |
| `dial unix /var/run/docker.sock: no such file` | Docker 未运行 | 启动 Docker Desktop |
| `pip install` 超时 | 构建机无法访问 PyPI 或企业镜像 | 检查网络，Dockerfile 已带 `--retries 5 --timeout 120` |
| 推送失败：`unauthorized` | 认证信息错误或仓库权限不足 | 检查 `DOCKER_USERNAME` / `DOCKER_PASSWORD` |
| 镜像体积 > 300 MB | 异常（当前 286 MB） | 检查是否误 COPY 了构建产物到 runtime 阶段 |

## 7. 与现有部署文档的关系

| 文档 | 侧重 | 本文补充 |
|------|------|----------|
| [`docker-deploy.md`](docker-deploy.md) | 容器化部署操作手册 | 镜像构建与推送（部署的前置步骤） |
| [`server-ops.md`](server-ops.md) §7 | Docker 化部署（卷、环境变量、运维） | 镜像构建脚本与远程仓库推送 |

## 8. 版本管理

- **版本号唯一来源**：`iims_server/__init__.py` 的 `__version__`（格式 `x.x.x.buildid`）
- **标签命名**：`<IIMS_REGISTRY>/<IIMS_IMAGE_NAMESPACE>/<IIMS_IMAGE_NAME>:<TAG>`；推送前必须设置 `IIMS_REGISTRY`
- **构建号**：由 `scripts/stamp_build.py` 从 git 提交数派生，打包产物通过 `_buildinfo.py` 注入
