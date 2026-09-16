# IIMS 服务端 Docker 镜像
#
# 基础镜像：python:3.11-slim（~120 MB，不含 Qt）
# 目标：< 300 MB；不装 PySide6、不装 curl。
#
# 离线场景：若需走本地 wheel，把下面这行取消注释并 COPY dist/wheels /wheels：
#   RUN pip install --no-index --find-links=/wheels -e '.[server]'

FROM python:3.11-slim

# 时区 + 根证书（Asia/Shanghai 默认可用；ca-certificates 给 PyPI https）
RUN apt-get update && \
    apt-get install -y --no-install-recommends tzdata ca-certificates && \
    rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    LANG=C.UTF-8 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 分两次 COPY 利用构建缓存：改代码不必重装依赖
COPY pyproject.toml .
COPY iims iims
COPY iims_server iims_server

RUN pip install -e '.[server]'

# entrypoint 必须在镜像里。早期版本漏了这两行，compose 起容器直接报
# `exec: "/app/docker-entrypoint.sh": no such file or directory`。
# git 里它已是 100755；`chmod +x` 是给"从 Windows / zip 检出丢了权限位"的场景兜底。
COPY docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod +x /app/docker-entrypoint.sh

RUN useradd --create-home --shell /bin/bash --uid 10001 iims

EXPOSE 8642

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["serve"]
