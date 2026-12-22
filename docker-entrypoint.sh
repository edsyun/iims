#!/bin/bash
# IIMS 服务端容器启动脚本
#
# 两段式：init（仅 IIMS_AUTO_INIT=1 时）→ exec uvicorn 起服
#
# **就绪探测不在这里做**：早期版本在起服**之前**用 `python -c urlopen(/healthz)` 等就绪，
# 而那时还没有服务在监听 → 循环必然跑满 30 次后 exit 1，容器**永远起不来**。
# 就绪是部署层的职责：compose 的 `healthcheck` 会探 `/healthz`。
# `init` 本身是同步的（建库 + 迁移 + 密钥 + 首个超管），返回即代表数据库可用。
#
# 环境变量：
#   IIMS_AUTO_INIT=1        首次启动自动初始化（建库 + 密钥 + 超管）
#   IIMS_ADMIN_USERNAME     管理员用户名（默认 admin）
#   IIMS_ADMIN_PASSWORD     管理员密码（仅环境变量，不进 argv）
#   IIMS_DATA_DIR           数据目录（默认 /var/lib/iims）
#   IIMS_SECRET_KEY_PATH    密钥路径（默认 /etc/iims/secret.key）
#   IIMS_CONTEXT_PATH     应用 context path（默认空 = 根路径；如 `/iims`）
#   IIMS_COOKIE_SECURE="0"  内网 HTTP 必须设 0（否则 Secure cookie 不回传）

set -euo pipefail

# ========== 第一段：条件初始化 ==========
if [ "${IIMS_AUTO_INIT:-0}" = "1" ]; then
    echo "执行初始化（IIMS_AUTO_INIT=1）..."

    # **刻意不在这里预检 `IIMS_ADMIN_PASSWORD`**：`iims-server init` 只在"库里还没有用户"
    # 时才需要口令（iims_server/cli.py 的 `_cmd_init`：已有用户 → 打印跳过并返回 0），
    # 而它自己在非 TTY 且无口令时会抛出可读的中文错误并以非零码退出。
    # 早期版本在这里无条件预检，后果是：**已经有用户之后每次重启都要求口令**
    # ——配合 compose 的 `restart: unless-stopped` 就是永久崩溃循环。
    export IIMS_ADMIN_USERNAME="${IIMS_ADMIN_USERNAME:-admin}"

    # 调用 iims-server init（不传 --password，遵守 AGENTS.md 口令规则）
    python -m iims_server init --username "${IIMS_ADMIN_USERNAME}"

    echo "初始化完成。"
fi

# ========== 第二段：启动 uvicorn ==========
# 容器必须 listen 0.0.0.0 让公司 nginx（同机部署）从回环 127.0.0.1:8642 进来。
# 端口 8642 是 2026-09-16 用户决议（宿主 8000 被占用；裸机与容器统一默认 8642）。
# 容器侧没有 nginx sidecar、没有 client_max_body_size、没有 proxy_set_header——
# 这些反代配置全部在公司 nginx 上落地（server-ops.md §5）。
#
# ⚠️ **赋值必须写在 `exec` 之前**：`exec VAR=val cmd` 在 bash 里会把 `VAR=val` 当成命令名，
# 报 `exec: IIMS_LISTEN_HOST=0.0.0.0: not found` 并以退出码 127 退出（早期版本就是这样，
# 配合 `restart: unless-stopped` 变成永久崩溃循环，容器从未真正起来过）。
export IIMS_LISTEN_HOST=0.0.0.0
export IIMS_LISTEN_PORT=8642
exec python -m iims_server serve --workers 1
