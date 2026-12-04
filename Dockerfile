# IIMS 服务端 Docker 镜像（多阶段：装包阶段 → 运行时阶段）
#
# 【架构】本文件用于**远程构建**（amd64 / x86_64 构建机、生产与远程仓库）。
#   本地开发机为 arm64 时请用同目录的 Dockerfile-linuxarm64（底座 python:3.14.2-slim-linuxarm64）。
#   两个文件仅 FROM 底座那一行不同，详见 docs/dev/image-build-guide.md §2.3。
# 基础镜像：python:3.14.2-slim（官方多架构 tag，在 amd64 构建机上解析为 linux/amd64，
#          含 pip 25.3，不含 PySide6）
# 目标：< 300 MB（`docker images` 口径）
#
# 构建优化（**重新打包**时实测改进）：
# 1. pip 默认使用公开 PyPI，镜像站可由下方 `ARG PYPI_INDEX_URL` 覆盖
# 2. **pip 用 BuildKit 缓存挂载**（`RUN --mount=type=cache,target=/root/.cache/pip`）：
#    源码在装包**之前** COPY，改一行代码就会让装包层失效；有挂载后重装只从本地缓存取 wheel，
#    不再重下依赖（镜像大小不受影响，挂载点不进层）
# 3. **多阶段构建**：`builder` 阶段装完包后只把装好的 prefix 与 `iims_server` 源码 COPY 到运行时
#    镜像，构建期产物不落最终镜像——实测 `docker images` **361MB → 286MB（-75MB）**、
#    `docker inspect .Size` **91.7MB → 62.2MB（-28.2MiB）**。省下来的是这两块：
#      · pip 缓存层（旧 Dockerfile 用 `--cache-dir=/root/.cache/pip`，实测留了 ~16 MB）
#      · `.pyc`（旧镜像 225 个 `__pycache__` 目录，新镜像 `--no-compile` 不写）
#    ⚠️ 多阶段**省不掉 pip 自己**：运行时阶段是全新的 `python:3.14.2-slim`，
#    基础镜像自带 `pip 25.3` + setuptools，实测**仍在**最终镜像里且 `pip --version`
#    可用。网传"多阶段后镜像里就没有 pip 了"在本项目不成立。
# 4. 运行时镜像不再装 pip 包，所以没有 pip 缓存层、没有 egg-info 子目录
# 5. builder 里清理 `__pycache__` / `*.pyc` / `tests` 目录
#    （`.dist-info/METADATA` 要留给 `importlib.metadata`，所以**不删** `RECORD` 等元数据）
#
# **为什么不能靠"删 `pip`"瘦身**：基础镜像的 `pip` / `setuptools` 在
#  `/usr/local/lib/python3.14/site-packages` 下，删了 `pip` 之后 `python -m pip …` 就失败，
#  想 `pip check` / `pip list` 排查依赖也没了。多阶段的价值在"构建期产物不落最终镜像"
#  （见上面第 3 条），**不是**去掉 pip——pip 是基础镜像自带的，多阶段并不会删掉它。
#
# **依赖从 PyPI 在线安装**：镜像站由构建参数 `PYPI_INDEX_URL` 决定（见下方 ARG），
# 构建机必须能访问它（默认公开 PyPI）。曾经的做法是"先用
# `pip download -d dist/wheels` 备一份本地 wheels，再用 `--find-links` 离线安装"，**已移除**，
# 原因有两条：
#   · 那份 wheels 目录 gitignore、别人 clone 不到，构建行为随机器而异；还得人工跟
#     `pyproject.toml` 保持同步（实测漏过 `paramiko`，而 pip 找不到时**静默回退联网**，
#     "离线"从来没被真正保证过）。
#   · 真正的离线诉求属于 CI 缓存或内网 PyPI 镜像，不该让 Dockerfile 依赖一个仓库外的目录。
#
# 后续构建：**pip 缓存挂载**命中后无需重新下载（见装包那一步的说明），只重装源码，几秒完成。

# ===== 阶段 1：装包（builder）=====
FROM python:3.14.2-slim AS builder

# 使用 Debian 官方源；企业构建机可在基础镜像层统一配置代理或镜像。
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# PyPI 镜像站可覆盖：`docker compose build --build-arg PYPI_INDEX_URL=…`
ARG PYPI_INDEX_URL=https://pypi.org/simple/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_INDEX_URL=${PYPI_INDEX_URL}
# ⚠️ 刻意**不再设** `PIP_NO_CACHE_DIR=1`：它会让下面那个 pip 缓存挂载形同虚设。
# 也刻意不设 `PIP_TRUSTED_HOST`：候选镜像全是 https；要用 http 内网镜像时，
# 在构建参数/环境里自己补 `--trusted-host`。

WORKDIR /build

# 源码 + pyproject 一起 COPY 进来
COPY pyproject.toml ./
# 2.0.0 起 iims 包已并入 iims_server，仓库只有这一个 Python 包。
COPY iims_server iims_server

# 装包到独立 prefix（`/install`），便于复制到运行时镜像；`--no-compile` 不写 .pyc。
#
# **`--mount=type=cache,target=/root/.cache/pip` 是"后续构建几秒完成"的关键**：源码在
# `pip install` **之前** COPY 进来，所以**改任何一行代码都会让这一层失效、重装全部依赖**；
# 挂上 pip 的 HTTP 缓存后，重装只是从本地缓存取 wheel，不再重新下载（这才是"构建太慢"的主因，
# 镜像站慢只是把每次重下放大成几分钟）。
#
# ⚠️ 这与早期被删掉的 `--cache-dir=/root/.cache/pip` **不是**一回事，别据此删回来：
# 那个把缓存**写进镜像层**（实测多出 ~16 MB，所以当时删了）；`type=cache` 的挂载点
# **不进任何层**，镜像大小不受影响。也正因如此这里**不能**再带 `--no-cache-dir`（会绕过缓存）。
RUN --mount=type=cache,target=/root/.cache/pip,sharing=locked \
    pip install --no-compile \
    --retries 5 \
    --timeout 120 \
    --prefix=/install \
    '.[server]'

# 清理：删 `__pycache__` / `*.pyc` / `tests`
# （不动 `.so` 不动 `.dist-info/METADATA`——METADATA 还要给 `importlib.metadata` 用）
RUN find /install -type d -name __pycache__ -prune -exec rm -rf {} + \
    && find /install -type d \( -name tests -o -name test \) -prune -exec rm -rf {} + \
    && find /install -name "*.pyc" -delete \
    && rm -rf /root/.cache /tmp/*

# ===== 阶段 2：运行时（runtime）=====
FROM python:3.14.2-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    LANG=C.UTF-8

# 从 builder 阶段复制：装好的包 + 源码（iims_server 通过 `pip install --prefix` 已落到 site-packages）
# 这里只复制 `/install` 整个 prefix；依赖在 `/install` 里，而 `pip` / `setuptools` 是**基础
# 镜像自带**的（本阶段是全新的 `python:3.14.2-slim`），照样会出现在最终镜像里
COPY --from=builder /install /usr/local
COPY --from=builder /build/iims_server /app/iims_server

# 拷贝 entrypoint
COPY docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod +x /app/docker-entrypoint.sh

# 创建非 root 用户
RUN useradd --create-home --shell /bin/bash --uid 10001 iims

WORKDIR /app

EXPOSE 8642

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["serve"]
