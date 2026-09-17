# IIMS 服务端 Docker 镜像（多阶段：装包阶段 → 运行时阶段）
#
# 基础镜像：python:3.11-slim（压缩约 48 MB / 展开 222 MB，不含 Qt）
# 目标：< 300 MB（`docker images` 口径）；不装 PySide6。
#
# 构建优化（**重新打包**时实测改进）：
# 1. apt 源改为阿里云，避免网络超时
# 2. pip 用本地 wheels（dist/wheels）离线安装，避免每次都下载
# 3. **多阶段构建**：`builder` 阶段装完包后只把装好的 prefix 与 `iims*` 源码 COPY 到运行时
#    镜像，构建期产物不落最终镜像——实测 `docker images` **361MB → 286MB（-75MB）**、
#    `docker inspect .Size` **91.7MB → 62.2MB（-28.2MiB）**。省下来的是这三块：
#      · pip 缓存层（旧 Dockerfile 用 `--cache-dir=/root/.cache/pip`，实测留了 ~16 MB）
#      · `.pyc`（旧镜像 225 个 `__pycache__` 目录，新镜像 `--no-compile` 不写）
#      · `/wheels` 离线 wheels 目录（8.6 MB）不再留在最终镜像里
#    ⚠️ 多阶段**省不掉 pip 自己**：运行时阶段是全新的 `python:3.11-slim`，基础镜像自带
#    `pip 24.0` + `setuptools 65.5.1`（约 11.7 MB），实测**仍在**最终镜像里且 `pip --version`
#    可用。网传"多阶段后镜像里就没有 pip 了"在本项目不成立。
# 4. 运行时镜像不再装 pip 包，所以没有 pip 缓存层、没有 egg-info 子目录
# 5. builder 里清理 `__pycache__` / `*.pyc` / `tests` 目录、`/wheels` 与 pip 缓存
#    （`.dist-info/METADATA` 要留给 `importlib.metadata`，所以**不删** `RECORD` 等元数据）
#
# **为什么不能靠"删 `pip`"瘦身**：基础镜像的 `pip` / `setuptools` 在
#  `/usr/local/lib/python3.11/site-packages` 下，删了 `pip` 之后 `python -m pip …` 就失败，
#  想 `pip check` / `pip list` 排查依赖也没了。多阶段的价值在"构建期产物不落最终镜像"
#  （见上面第 3 条），**不是**去掉 pip——pip 是基础镜像自带的，多阶段并不会删掉它。
#
# 首次构建：先在主机执行
#      `python -m pip download -d dist/wheels fastapi uvicorn jinja2 'apscheduler>=3.10,<4' \
#          itsdangerous python-multipart requests certifi PyMySQL redis 'cryptography>=45' \
#          paramiko bcrypt pynacl`
#   把依赖预下载好，之后构建完全离线。（`paramiko` 是主机监控 SSH 采集用的；
#   `bcrypt`/`pynacl` 是它的运行时依赖，`cryptography` 已在基础依赖里。）
#
# 后续构建：缓存命中后只需几秒即可构建完成。

# ===== 阶段 1：装包（builder）=====
FROM python:3.11-slim AS builder

# apt 源换阿里云（避免默认源在某些网络下超时）
RUN sed -i 's|deb.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources \
    && sed -i 's|security.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ \
    PIP_TRUSTED_HOST=mirrors.aliyun.com

WORKDIR /build

# 源码 + wheels 一起 COPY 进来；顺序按"先 pyproject、再源码、再 wheels"，最大化缓存命中
COPY pyproject.toml ./
COPY iims iims
COPY iims_server iims_server
COPY dist/wheels /wheels

# 装包到独立 prefix（`/install`），便于复制到运行时镜像
# `--no-cache-dir` 关键：旧 Dockerfile 用 `--cache-dir=/root/.cache/pip`，实测在镜像里留了
# ~16 MB 缓存；`--no-compile` 不写 .pyc
RUN pip install --no-cache-dir --no-compile \
    --retries 5 \
    --timeout 120 \
    --find-links=/wheels \
    --prefix=/install \
    '.[server]'

# 清理：删 `__pycache__` / `*.pyc` / `tests` / wheel 临时目录
# （不动 `.so` 不动 `.dist-info/METADATA`——METADATA 还要给 `importlib.metadata` 用）
RUN find /install -type d -name __pycache__ -prune -exec rm -rf {} + \
    && find /install -type d \( -name tests -o -name test \) -prune -exec rm -rf {} + \
    && find /install -name "*.pyc" -delete \
    && rm -rf /wheels /root/.cache /tmp/*

# ===== 阶段 2：运行时（runtime）=====
FROM python:3.11-slim

# apt 源换阿里云（避免默认源在某些网络下超时）
RUN sed -i 's|deb.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources \
    && sed -i 's|security.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    LANG=C.UTF-8

# 从 builder 阶段复制：装好的包 + 源码（iims 包通过 `pip install --prefix` 已经落到 site-packages）
# 这里只复制 `/install` 整个 prefix；依赖在 `/install` 里，而 `pip` / `setuptools` 是**基础
# 镜像自带**的（本阶段是全新的 `python:3.11-slim`），照样会出现在最终镜像里
COPY --from=builder /install /usr/local
COPY --from=builder /build/iims /app/iims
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
