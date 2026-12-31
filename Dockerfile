# IIMS 服务端 Docker 镜像 · 远程 amd64（多阶段：装包 → 运行时）
# 本地 arm64 请用 Dockerfile-linuxarm64（仅 FROM 底座不同，详见 docs/dev/image-build-guide.md §2.3）
# 基础镜像：python:3.14.2-slim（amd64 构建机上解析为 linux/amd64，含 pip 25.3，不含 PySide6）
# 可用 `--build-arg PYTHON_BASE_IMAGE=…` 覆盖。
# 目标：< 300 MB
#
# 构建要点：
# - 只用常规 Docker 层缓存，不依赖 buildx 插件；shell runner / classic builder 也能构建
# - 多阶段：builder 校验依赖并安装自有 wheel，运行时只 COPY 装好的 prefix
# - 清理 `__pycache__` / `*.pyc` / `tests`（保留 `.dist-info/METADATA` 供 importlib.metadata）

# ===== 阶段 1：装包（builder）=====
ARG PYTHON_BASE_IMAGE=python:3.14.2-slim
FROM ${PYTHON_BASE_IMAGE} AS builder

# apt 源镜像站可覆盖：`docker build --build-arg APT_DEBIAN_MIRROR=…`
# 默认 Debian 官方源；值只写 host/path、不带协议头，security 仓自动拼 -security
ARG APT_DEBIAN_MIRROR=deb.debian.org/debian
RUN set -eux; \
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.sources /etc/apt/sources.list.d/*.list; do \
        if [ -f "$f" ]; then \
            sed -i -E "s|https?://deb.debian.org/debian|https://${APT_DEBIAN_MIRROR}|g; s|https?://deb.debian.org/debian-security|https://${APT_DEBIAN_MIRROR}-security|g" "$f"; \
        fi; \
    done; \
    apt-get update \
    && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# PyPI 镜像站可覆盖：`docker compose build --build-arg PYPI_INDEX_URL=…`
ARG PYPI_INDEX_URL=https://pypi.org/simple/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
# 不设 PIP_NO_CACHE_DIR（保留构建容器内的 pip 缓存）；不设 PIP_TRUSTED_HOST（候选镜像全 https）

WORKDIR /build

COPY requirements-server.lock ./

# 先验哈希再装第三方运行依赖。源码变更可以复用依赖层。
RUN python -m pip --isolated install --no-compile --ignore-installed \
    --index-url "$PYPI_INDEX_URL" \
    --retries 5 \
    --timeout 120 \
    --only-binary=:all: \
    --require-hashes \
    --prefix=/install \
    -r requirements-server.lock

COPY pyproject.toml README.md LICENSE NOTICE ./
COPY iims_server iims_server

# 自有 wheel 由 PEP 517 隔离环境构建，安装时不再从索引解析第三方依赖。
RUN python -m pip --isolated wheel --no-deps --index-url "$PYPI_INDEX_URL" \
    --retries 5 --timeout 120 --wheel-dir=/wheels . \
    && python -m pip install --no-index --no-deps --no-compile --prefix=/install /wheels/iims-*.whl

# 清理 __pycache__ / *.pyc / tests（保留 .dist-info/METADATA 供 importlib.metadata）
RUN find /install -type d -name __pycache__ -prune -exec rm -rf {} + \
    && find /install -type d \( -name tests -o -name test \) -prune -exec rm -rf {} + \
    && find /install -name "*.pyc" -delete \
    && rm -rf /root/.cache /tmp/*

# ===== 阶段 2：运行时（runtime）=====
FROM ${PYTHON_BASE_IMAGE}

# apt 源镜像站（与 builder 同口径；ARG 需在各阶段各自声明）
ARG APT_DEBIAN_MIRROR=deb.debian.org/debian
RUN set -eux; \
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.sources /etc/apt/sources.list.d/*.list; do \
        if [ -f "$f" ]; then \
            sed -i -E "s|https?://deb.debian.org/debian|https://${APT_DEBIAN_MIRROR}|g; s|https?://deb.debian.org/debian-security|https://${APT_DEBIAN_MIRROR}-security|g" "$f"; \
        fi; \
    done; \
    apt-get update \
    && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    LANG=C.UTF-8

# 从 builder 复制装好的 prefix，通过已安装的 wheel 加载服务端代码。
COPY --from=builder /install /usr/local
RUN python -m pip check

# 拷贝 entrypoint
COPY docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod +x /app/docker-entrypoint.sh

# 创建非 root 用户
RUN useradd --create-home --shell /bin/bash --uid 10001 iims

# 设置目录权限（运行时挂载目录需由宿主机提前 chown 10001:10001）
RUN chown -R iims:iims /app /usr/local

# 降权：以非 root 用户运行
USER iims

WORKDIR /app

EXPOSE 8642

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["serve"]
