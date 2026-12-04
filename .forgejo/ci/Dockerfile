# IIMS CI 专用镜像（本机 Forgejo Runner，一次构建、多次复用）
#
# 统一底座：python:3.14.2-slim-linuxarm64
# 构建（仓库根执行，约 1 分钟）：
#   docker build -t iims-ci:py314 -f .forgejo/ci/Dockerfile .
#
# 为什么需要这层薄派生：统一底座自带 Python 3.14.2 + pip，但不含
# actions/checkout@v4 所需的 Node、开源门禁所需的 git，也不含第三方依赖与 gitleaks。
# 把这些一次烘进镜像后，运行期不再 apt / 全量 pip 安装 / curl 下载（原来占 4m+）。
#
# 维护红线：`pyproject.toml` 的 server/test/security extras 变动后**必须重建本镜像**；
# CI 的 `pip check` 会在缺依赖时直接报错，不会静默通过。
FROM python:3.14.2-slim-linuxarm64

# 镜像站可由 `--build-arg PIP_INDEX_URL=…` 覆盖，默认用国内可达的腾讯云源。
ARG PIP_INDEX_URL=https://mirrors.cloud.tencent.com/pypi/simple/
# apt 源镜像站（国内可达；值只写 host/path、不带协议头，security 仓自动拼 -security）
ARG APT_DEBIAN_MIRROR=mirrors.aliyun.com/debian
ARG GITLEAKS_VERSION=v8.30.1
ENV PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

# nodejs：actions/checkout@v4 是 JS action，容器里必须有 node。
# git：checkout 与 scripts/check_opensource_gate.sh 的 `git ls-files` 都要用。
# curl：构建期下载 gitleaks（底座自带 pip 25.3，无需升级 pip）。
RUN set -eux; \
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.sources /etc/apt/sources.list.d/*.list; do \
        if [ -f "$f" ]; then \
            sed -i -E "s|https?://deb.debian.org/debian|https://${APT_DEBIAN_MIRROR}|g; s|https?://deb.debian.org/debian-security|https://${APT_DEBIAN_MIRROR}-security|g" "$f"; \
        fi; \
    done; \
    apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends git nodejs curl \
 && rm -rf /var/lib/apt/lists/* \
 && python -m pip install --no-cache-dir setuptools wheel

# gitleaks 官方二进制：按构建架构选包（本机 runner 为 linux/arm64），
# 下载重试放在构建期，运行期不碰网络。TARGETARCH 由 BuildKit 注入；
# 经典 builder 下为空时回退到 uname。
ARG TARGETARCH
RUN set -eu; \
    arch="${TARGETARCH:-$(uname -m | sed 's/aarch64/arm64/;s/x86_64/amd64/')}"; \
    curl -sSfL --retry 5 --retry-delay 2 --retry-all-errors \
      "https://github.com/gitleaks/gitleaks/releases/download/${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION#v}_linux_${arch}.tar.gz" \
      -o /tmp/gitleaks.tgz; \
    tar xzf /tmp/gitleaks.tgz -C /usr/local/bin gitleaks; \
    rm -f /tmp/gitleaks.tgz; \
    gitleaks version

# 第三方依赖装进系统 Python：这里的源码只用于让 pip 读到 pyproject 元数据。
# 装完立刻卸载项目本体：运行期代码直接来自 checkout（cwd 在 sys.path），
# 镜像里不留 iims 发行包，pip-audit --strict 才不会因"本地包不在 PyPI"误报。
WORKDIR /tmp/ci-deps
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY iims_server iims_server
RUN python -m pip install --no-cache-dir \
      '.[server,test,security]' \
 && python -m pip uninstall -y iims \
 && python -m pip install --no-cache-dir -U pip \
 && python -m pip check \
 # pyproject 指纹：CI 对比它，防止改了依赖却忘了重建镜像。
 && sha256sum pyproject.toml > /opt/ci-pyproject.sha256

# 与 act_runner 的 checkout 路径一致，避免相对路径脚本跑偏。
WORKDIR /github/workspace
