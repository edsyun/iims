# IIMS 服务端 Docker 镜像
#
# 基础镜像：python:3.11-slim（~120 MB，不含 Qt）
# 目标：< 300 MB；不装 PySide6。
#
# 构建优化：
# 1. apt 源改为阿里云，避免网络超时
# 2. pip 用本地 wheels（dist/wheels）离线安装，避免每次都下载
# 3. 代码与依赖分层，CACHE 命中率高
#
# 首次构建：先在主机执行
#      `python -m pip download -d dist/wheels fastapi uvicorn jinja2 'apscheduler>=3.10,<4' \
#          itsdangerous python-multipart requests certifi PyMySQL redis 'cryptography>=45' \
#          paramiko bcrypt pynacl`
#   把依赖预下载好，之后构建完全离线。（`paramiko` 是主机监控 SSH 采集用的；
#   `bcrypt`/`pynacl` 是它的运行时依赖，`cryptography` 已在基础依赖里。）
#
# 后续构建：缓存命中后只需几秒即可构建完成。

FROM python:3.11-slim

# 1. apt 源换阿里云（避免默认源在某些网络下超时）
RUN sed -i 's|deb.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources \
    && sed -i 's|security.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources

# 2. 安装基础包
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_CACHE_DIR=/root/.cache/pip \
    TZ=Asia/Shanghai \
    LANG=C.UTF-8 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ \
    PIP_TRUSTED_HOST=mirrors.aliyun.com

WORKDIR /app

# 3. 先 COPY 源代码（`iims.__version__` 是版本号唯一来源，构建期就要能读到）
#    ⚠️ **不要**引入 setup.py 之类的"静态版本号兜底"：那会造出第二个版本号来源
#    （AGENTS.md §2 第 7 条）。实测没有 setup.py 时 `pip wheel` 也能正确读出版本号。
COPY pyproject.toml ./
COPY iims iims
COPY iims_server iims_server

# 4. 拷贝离线 wheels 目录
COPY dist/wheels /wheels

# 5. 安装依赖：先用本地 wheels，缺包时回退到阿里云镜像
RUN pip install --cache-dir=/root/.cache/pip \
    --retries 5 \
    --timeout 120 \
    --find-links=/wheels \
    '.[server]'

# 6. 拷贝 entrypoint
COPY docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod +x /app/docker-entrypoint.sh

# 7. 创建非 root 用户
RUN useradd --create-home --shell /bin/bash --uid 10001 iims

EXPOSE 8642

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["serve"]