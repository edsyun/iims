# IIMS 服务器版 Docker 容器化部署实施计划

> 范围：在不引入 K8s / 多副本 / 多 worker / 反代容器 的前提下，把 IIMS 服务端 (`iims_server/`) 以 Docker Compose 单服务形式交付，由**公司公网 nginx** 反代进入。本计划补齐"生产入口"的最后一块：正式 ASGI 入口 + `iims-server serve` + Docker 镜像 + 运维文档 + CI 流水线。
>
> **关键决议（2026-09-16 用户拍板）**：
> 1. **内网 HTTP**：iims **只 listen 80、不挂证书、不开 443**；HTTPS 终止由公司公网 nginx 在更外层承担。
> 2. **监听地址由环境变量切**：`IIMS_LISTEN_HOST` / `IIMS_LISTEN_PORT`（CLI `--host/--port` 压过环境变量），本机裸跑默认 `127.0.0.1`、容器内 `0.0.0.0`。
> 3. **`IIMS_COOKIE_SECURE` 环境变量**：内网 HTTP 设 `0`，浏览器才把会话 cookie 回传给 `http://localhost`。
> 4. **CI 纳入本计划**：8 步中含 `.github/workflows/server.yml` + `wheel-cache.yml`（**后者已废弃**，见下方变更说明）。
> 5. **去掉 nginx sidecar**（2026-09-16 用户拍板）：公司公网已有 nginx，本计划不再带 `nginx` service / 不再产 `deploy/nginx/iims.conf`；反代契约下沉到公司 nginx 配置。
>
> **⚠️ 2026-09-18 变更：本计划的"离线 wheels"部分已废弃。**
> 原设计的"本地 `dist/wheels` + `--find-links` 离线构建"以及配套 CI 工作流
> `.github/workflows/wheel-cache.yml` **均已移除**（commit `68c846e`）。原因：那份 wheels 目录
> 被 gitignore、别人 clone 不到，构建行为随机器而异；且 pip 在 `--find-links` 里找不到时会
> **静默回退联网**——"离线"从来没被真正保证过。
> 现状：依赖由 builder 阶段直接从阿里云 PyPI 镜像**在线**安装，以
> [`docs/dev/server-ops.md`](docs/dev/server-ops.md) §7.8.1 为准。
> **下文凡提到 `dist/wheels` / `--find-links` / `wheel-cache.yml` 的段落都只是历史记录，不要照做。**
>
> 前序：
> - [`docs/dev/server-ops.md`](docs/dev/server-ops.md)（S1 骨架：目录布局 / 密钥 / 备份 / nginx 反代契约 / 单 worker）
> - [`docs/2026-09-14-v1.0-s0-s1-implementation-plan.md`](docs/2026-09-14-v1.0-s0-s1-implementation-plan.md)
> - [`docs/2026-09-16-v1.0-s2-implementation-plan.md`](docs/2026-09-16-v1.0-s2-implementation-plan.md)
>
> 硬边界（AGENTS.md §2）：`iims_server`/`iims/core` 绝不 import Qt；测试与冒烟离线；路径按"现值"读环境变量；密钥与数据分目录；单 worker；管理员口令仅 `IIMS_ADMIN_PASSWORD` 或 TTY；版本号唯一来源；行级 scope-first。

## 目录

1. 设计决策与理由（基础镜像 / 卷布局 / **去掉 nginx sidecar** / 探针 / HEALTHCHECK / wheel）
2. 文件清单与每个文件的"做什么 + 关键点"（9 个新改文件）
3. 实施顺序（6 步独立可验证）
4. 关键命令清单（执行者直接复制粘贴）
5. 风险与缓解（高/中/低分级）
6. 测试策略（既有测试 + 新增 pytest + 双冒烟 + CI）
7. 文档要更新的位置（5 处文档 + 2 处工作流）
8. 与现有规范的兼容性自检（AGENTS.md §2 九条 + server-ops.md §1–§6）
9. 计划文档自身的"自检偏差记录"
10. 完整执行顺序（一张表；总 8 步）
11. CI 流水线（`server.yml` + ~~`wheel-cache.yml`~~ 已废弃）
12. CI 后的执行步骤（步骤 7-8；其中步骤 8 已废弃）

---

## 1. 设计决策与理由

### 1.1 基础镜像：`python:3.11-slim`

| 候选 | 决定 | 理由 |
| --- | --- | --- |
| `python:3.11` | 否 | 几百 MB 镜像，只为多几个文档/手册；离线场景下不值 |
| `python:3.11-slim` | **是** | ~120 MB；含 `ca-certificates`；离线 wheel 都是 cp311（`pyproject.toml` §3.2） |
| `python:3.11-alpine` | 否 | musl 上 `cryptography` 等需 Rust/openssl 工具链，CI 多架构镜像膨胀；离线 wheel 仍按 glibc manylinux 编译 |
| 多阶段构建 | **否** | 项目无 C/C++ 编译，全纯 Python；多阶段只会多一个 COPY 层，得不偿失 |
| `tzdata` 安装 | **是** | 镜像里 `Asia/Shanghai` 默认可用（`cli.py:317`）；避免 doctor 在容器里偶发报"时区不可用" |

### 1.2 数据与密钥独立 volume

| 卷 | 容器内路径 | 挂载点语义 | 为什么分卷 |
| --- | --- | --- | --- |
| `iims-data` | `/var/lib/iims` | `iims.db` + `iims.db-wal` + `iims.db-shm` + `reports/` | 可热备份 `VACUUM INTO`；可单独换卷 |
| `iims-secret` | `/etc/iims` | `secret.key`（`0600`） | **刻意不在数据目录里**：`server-ops.md §1` 明文规定——"拷走数据目录就能解库里的加密字段"是禁止的失败模式 |

- **不要把 secret 卷挂到 `/var/lib/iims/secret.key`**——一旦挂错就违背 §6.2，且没有回头路（已写入的密文以后永远解不开）。
- compose 显式给两个 volume 名（`iims-data`、`iims-secret`），不用 `bind mount` 到宿主具体路径——便于不同宿主/不同环境复用同一份 `docker-compose.yml`。

### 1.3 去掉 nginx sidecar：契约外推到公司公网 nginx

`server-ops.md §5` 钉死了两点：

1. **应用 `client_ip()` 只信任来自回环对端（`127.0.0.1` / `::1`）的 `X-Forwarded-For`**——对端不是回环就退回直连地址。
2. **`client_max_body_size 24m`** 必须大于 `project_bundle.MAX_FILE_BYTES`（20 MB）才有可操作的中文错误。

公司公网已有 nginx，本计划**不**再带 nginx sidecar。这两个契约**必须**由公司 nginx 继续承担，**否则会出现"刚好 20 MB 的合法配置包被公司 nginx 以 413 拒掉"或"应用拿不到真实客户端 IP"**——后者会让超管审计的"来源 IP"列填的不是真实客户端而是 nginx 内网地址，性质上是审计盲点。

**应用侧契约在本计划下"自然成立"的边界**（去掉 nginx sidecar 后必须显式确认）：

| 契约 | 来源 | 容器内是否需要保持？ |
| --- | --- | --- |
| `client_max_body_size 24m` | nginx 配置 | **不再在容器内配**——下移到公司 nginx；公司 nginx 必须显式设该值 |
| `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for`（追加而非覆盖） | nginx 配置 | **不再在容器内配**——下移到公司 nginx；公司 nginx 不能再写 `$remote_addr` 覆盖 |
| `client_ip()` 信任回环对端 XFF | 应用代码（`deps.py`） | **保持不变**——公司 nginx 透传后到 iims 容器时对端是公司 nginx 内网地址，**不一定是回环**；这意味着应用会退回"直连地址"，与公司 nginx 后的真实客户端不再一致 |

**第三行的问题必须在 §2.4 entrypoint 文档里说清楚**：
- 选项 A（不动 `deps.py`）：要求公司 nginx 部署在容器宿主**同一台机器**（对端是回环）；简单、不改代码、但只能本机部署。
- 选项 B（动 `deps.py`）：把"信任范围"从 `{127.0.0.1, ::1}` 改成"读 `IIMS_TRUSTED_FORWARD_IPS` 环境变量里的 CIDR 列表"；通用、跨宿主、但**安全代价是把"来自谁算可信"的边界外推到运维配置**——配置写错就是审计盲点。
- **本计划默认选项 A**：要求公司 nginx 与 iims 同机部署（nginx `proxy_pass http://127.0.0.1:8642`）；运维侧在 §2.7 server-ops §7 文档里把"必须同机"作为硬约束写出。选项 B 的"环境变量配 CIDR"留作 §9 偏差记录、未来 PR。

**HTTPS / 证书**：公司 nginx 终止 TLS；iims 容器内 listen 80；容器侧无证书、无 `ssl_certificate`、无 `client_max_body_size`——**`deploy/nginx/iims.conf`（原计划中的 §2.6）整章删除**（§3 同步）。

### 1.4 探针 / 副本数

| 探针 | 路径 | 语义 | 依据 |
| --- | --- | --- | --- |
| `startupProbe` | `GET /readyz` | 库 schema + 密钥 + 报告目录 | 数据库迁移后才算就绪；`/readyz` 已实现（`web/app.py:125`） |
| `livenessProbe` | `GET /healthz` | 进程活着 | 不碰 DB（`web/app.py:120`），避免 DB 短暂忙时把活 pod 杀掉 |
| `readinessProbe` | `GET /readyz` | 跟 startup 同路径，但失败只让流量暂不进、不重启 | — |
| **副本数** | `replicas: 1` | 单实例 | SQLite 单写者 + S4 进程内调度器（`server-ops.md §6`） |

Compose 不提供 `startupProbe`，但 entrypoint 用 bash `until /readyz` 做"健康起服"再通知前台 nginx 切流量（见 §3 步骤 4）。

### 1.5 HEALTHCHECK 怎么写（slim 没有 `curl`）

`python:3.11-slim` 没有 `curl`/`wget`。两种可接受写法：

| 方案 | 决定 | 理由 |
| --- | --- | --- |
| `apk add curl` / `apt-get install -y curl` | 否 | 给镜像加 ~6 MB；还要管镜像源 |
| **用 Python + `urllib.request`** | **是** | 已装 Python，无额外依赖；与项目风格一致（CLI 子命令大量用 stdlib） |

容器内 `HEALTHCHECK CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8642/healthz',timeout=2); sys.exit(0 if r.status==200 else 1)"`。**注意**：`-w` / `-W` 等可调参数留给 entrypoint 写日志。

### 1.6 为什么镜像里不带离线 wheel 卷（**该机制已于 2026-09-18 整体移除**）

- 当前 `[server]` extra 全部纯 Python（`fastapi / uvicorn / jinja2 / apscheduler / itsdangerous / python-multipart`），`pip install --no-index` 已能命中已存在的 `pip.conf` / `--find-links`；CI 多架构镜像膨胀（arm64 + amd64 各一份 wheel 卷 ≈ 30 MB × 2）。
- ~~离线 wheel 保留在 `dist/wheels/`~~ **（2026-09-18 已废弃）**：该目录、Dockerfile 里的
  `--find-links=/wheels` 与 CI 工作流都已移除，依赖改由 Dockerfile 直接从阿里云 PyPI 安装
  （见顶部变更说明与 `server-ops.md` §7.8.1）。
- CI 多架构镜像在 `linux/amd64` 与 `linux/arm64` 间切，先 `pip download` 到本地再 COPY 进镜像，避免两个架构 wheel 在同一层混乱。

---

## 2. 文件清单与每个文件的"做什么 + 关键点"

> 路径相对仓库根 `/Users/zhangxc/workspace/pspprj/psp-iims/`。

### 2.1 新增：`iims_server/web/asgi.py`

**做什么**：正式生产 ASGI 入口；与 `smoke_app.py` 同款构造，`cookie_secure` 默认 `True`（强制 https）、**新增 `IIMS_COOKIE_SECURE` 环境变量覆盖**（内网 HTTP 场景置 `0`）、不带 `IIMS_SMOKE` 守门。

**关键点**：
- 模块级 `app = create_app(master_key=core_secrets.load_key(paths.secret_key_file()), cookie_secure=_cookie_secure_from_env())`，**直接可被 `uvicorn iims_server.web.asgi:app` 加载**。
- `cookie_secure` 默认 `True`；从 `IIMS_COOKIE_SECURE` 环境变量读（`"0"` / `"false"` / `"no"` → `False`，其它非 `"1"` 视作 `True`）。内网 HTTP 部署由 compose 设 `IIMS_COOKIE_SECURE=0`，使会话 cookie 在 http 下能回传。
- 与 `smoke_app.py` 的边界：`smoke_app` 守门 `IIMS_SMOKE=1` 且 `cookie_secure=False`，专给 `scripts/smoke_server.py`；**`asgi.py` 是生产入口**。
- `master_key` 在模块级加载一次：`os.open(..., 0o600)` 由 `core/secrets.py` 内部保证（`server-ops.md §1`）。
- 不做迁移、不做对账（lifespan 已有）；不显式 `app.on_event`（lifespan 已用）。

### 2.2 改：`iims_server/cli.py` — 新增 `serve` 子命令

**做什么**：`iims-server serve --host 127.0.0.1 --port 8000` 起 uvicorn。

**关键点**：
- 在 `_build_parser()` 加一个 `serve` 子解析器：
  - `host`（**默认从 `IIMS_LISTEN_HOST` 环境变量读**；环境变量缺省时回退到 `127.0.0.1`。**CLI `--host` 优先级最高**，覆盖环境变量；详见下方"双来源取值"小节）、`port`（默认 `8000`，同款环境变量 `IIMS_LISTEN_PORT` 可覆盖）、`workers`（**默认 `1` 且拒绝 `>1`**，违反 `server-ops.md §6` 时以退出码 1 报错）、`log-level`（默认 `info`）。
- 实现：函数内延迟 `import uvicorn`（保持"无 server extra 也能 `--help`"），调 `uvicorn.run("iims_server.web.asgi:app", host=..., port=..., workers=1, log_level=..., access_log=True)`。
- `--workers 1` 写死在调用里而不是命令行：argparse 收到 `--workers 2` 时直接 `SystemExit("单 worker 是硬约束（server-ops.md §6）")`，退出码 1。
- 加入 `_COMMANDS = {..., "serve": _cmd_serve}`；`_USAGE` 同步加一行说明。

**双来源取值规则**（用户答复：监听地址由环境变量切；本机跑默认回环、容器跑 `0.0.0.0`）：

| 来源 | 优先级 | 用法 |
| --- | --- | --- |
| `IIMS_LISTEN_HOST` 环境变量 | 2 | 缺省 → `127.0.0.1`；容器化时由 entrypoint 设 `0.0.0.0` |
| `IIMS_LISTEN_PORT` 环境变量 | 2 | 缺省 → `8000` |
| CLI `--host` / `--port` | 1（最高） | 覆盖环境变量；便于本地调试临时端口 |

实现伪码：

```python
def _serve_host(args) -> str:
    return getattr(args, "host", None) or os.environ.get("IIMS_LISTEN_HOST", "127.0.0.1")

def _serve_port(args) -> int:
    return int(getattr(args, "port", None) or os.environ.get("IIMS_LISTEN_PORT", "8000"))
```

**为什么这么排**：本机裸跑时服务端默认仍只听回环（`server-ops.md §5` 的"uvicorn 不直接对外"契约不靠 K8s / docker 强制，靠默认值）；进入容器后 entrypoint 设置 `IIMS_LISTEN_HOST=0.0.0.0` 才外露；CLI 参数压过两者，让 ops 在调试时能临时切回环。

### 2.3 新增：`Dockerfile`

**做什么**：从源码构建可运行的 IIMS 服务端镜像。

**关键点**：
- Base：`FROM python:3.11-slim`；首次动作 `RUN apt-get update && apt-get install -y --no-install-recommends tzdata ca-certificates && rm -rf /var/lib/apt/lists/*`（`tzdata` 给 `Asia/Shanghai`，`ca-certificates` 给 PyPI https）。
- `ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 TZ=Asia/Shanghai LANG=C.UTF-8 PIP_DISABLE_PIP_VERSION_CHECK=1`。
- 工作目录 `/app`；先 `COPY pyproject.toml`，再 `COPY iims iims` 与 `COPY iims_server iims_server`（**分两次 COPY** 利用构建缓存：改代码不必重装依赖）。
- 安装：`RUN pip install -e '.[server]'`；~~如未来 CI 引入离线 wheel 卷则改为 `pip install --no-index --find-links=/wheels -e '.[server]'`，并在 `Dockerfile` 顶部留注释说明切点~~（**离线 wheel 卷机制已于 2026-09-18 移除，勿再加回**；实际实现用 `--prefix=/install` 而非 `-e`，见 `Dockerfile`）。
- **不以 root 运行**：`RUN useradd --create-home --shell /bin/bash --uid 10001 iims`；后段 `USER iims`；目录权限用 `chown -R iims:iims /app`，但**不 chown 挂载点**（避免 entrypoint 在只读 volume 上失败）。
- `EXPOSE 8642`（文档性，不实际发布）。
- `ENTRYPOINT ["/app/docker-entrypoint.sh"]`；`CMD ["serve"]`。
- 不写 `HEALTHCHECK`（`HEALTHCHECK` 写进 `docker-compose.yml`，避免被忽略；见 §1.5）。

### 2.4 新增：`docker-entrypoint.sh`

**做什么**：容器启动三段——`init`（仅当 `IIMS_AUTO_INIT=1` 时）/ 起 uvicorn / 平滑停服。

**关键点**：
- `set -euo pipefail`；开 `IFS` 默认；带中文注释。
- **第一段**（条件）：若 `IIMS_AUTO_INIT=1`，跑 `python -m iims_server init --username "${IIMS_ADMIN_USERNAME:-admin}"`，从环境变量 `IIMS_ADMIN_PASSWORD` 取口令；若 `IIMS_ADMIN_PASSWORD` 为空且 stdin 非 TTY，`SystemExit("未提供管理员密码：…")`。**必须不传 `--password`**（AGENTS.md 的"硬性边界"段）。
- **第二段**（始终）：`until curl-等价` 用 `python -c` 自检 `/healthz`（参考 §1.5 写法），最多 30s，超时 exit 1。
- **第三段**：exec `IIMS_LISTEN_HOST=0.0.0.0 IIMS_LISTEN_PORT=8000 python -m iims_server serve --workers 1`。容器必须 listen `0.0.0.0` 让公司 nginx（同机、§1.3 选项 A）从回环 `127.0.0.1:8642` 进来。**容器侧没有 nginx sidecar、没有 `client_max_body_size`、没有 `proxy_set_header`**——这些反代配置全部在公司 nginx 上落地（最小配置见 §2.7）。
- **TERM 信号转发**：exec 后 uvicorn 直接接管 PID 1，Docker `stop` 发 SIGTERM 时 uvicorn 会优雅退出（uvicorn 0.30 默认 30s 内收 SIGTERM 即停）。
- **不要在 entrypoint 写日志轮转 / 时区设置 / etc**——交给 compose / K8s 部署层。

### 2.5 新增：`docker-compose.yml`

**做什么**：双服务（`iims` + `nginx`）+ 两个命名卷。

**关键点**：

```yaml
services:
  iims:
    build: .
    image: iims-server:dev
    restart: unless-stopped
    # 单实例：单 worker；docker-compose 不直接提供 replicas=1，但 YAML 里只写一个 service 实例即等于 1
    environment:
      IIMS_DATA_DIR: /var/lib/iims
      IIMS_SECRET_KEY_PATH: /etc/iims/secret.key
      TZ: Asia/Shanghai
      # 内网 HTTP 部署（用户决议 2026-09-16）：**禁用 Secure cookie**，
      # 否则浏览器收到 Set-Cookie 后不会回传给 http://localhost
      IIMS_COOKIE_SECURE: "0"
      # 容器必须 listen 0.0.0.0，让宿主（公司 nginx 同机）能连进来
      # ——不显式 IIMS_LISTEN_HOST；entrypoint 写死 0.0.0.0（见 §2.4）
      # 由运维注入；不要把真实口令写进 compose 文件本身
      # IIMS_ADMIN_PASSWORD: 请用 .env 或 docker secret
      IIMS_ADMIN_USERNAME: ${IIMS_ADMIN_USERNAME:-admin}
      # 首次启动自动 init；之后改 0 让 init 不再跑
      IIMS_AUTO_INIT: ${IIMS_AUTO_INIT:-1}
    volumes:
      - iims-data:/var/lib/iims
      - iims-secret:/etc/iims
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request,sys;r=urllib.request.urlopen('http://127.0.0.1:8642/healthz',timeout=2);sys.exit(0 if r.status==200 else 1)"]
      interval: 10s
      timeout: 3s
      retries: 5
      start_period: 30s
    # 端口直接暴露到**宿主回环**：公司 nginx 必须与 iims 同机部署（§1.3 选项 A），
    # 配 `proxy_pass http://127.0.0.1:8642;`，对端才是回环，client_ip() 才认
    ports:
      - "127.0.0.1:8642:8000"
    # 没有 nginx service：公司公网已有 nginx（2026-09-16 用户决议）

volumes:
  iims-data:
  iims-secret:
```

- **`iims` 端口只暴露到宿主回环 `127.0.0.1:8642`**——非回环绑定 0.0.0.0 在生产是攻击面；公司 nginx 与 iims 同机部署（§1.3 选项 A）后由公司 nginx 反代。
- **内网不加密**（用户决议 2026-09-16）：iims listen 80；HTTPS 终止在公司公网 nginx，**容器侧无任何证书、无 `client_max_body_size`、无 `proxy_set_header`**——反代契约下沉到公司 nginx 配置（§2.7 文档给出最小配置片段）。
- **`IIMS_AUTO_INIT` 默认 `1`**：首次启动建库 + 建密钥 + 建超管；之后改 `0` 让 `init` 不再被调用（`init` 已幂等，但**避免每次重启重跑**）。

### 2.6 新增：`.dockerignore`

**做什么**：减小构建上下文。

**关键点**：

```
.git
.gitignore
.github
.venv
.venv311
.idea
.vscode
__pycache__
*.py[cod]
.pytest_cache
*.egg-info
dist
build
docs
tests
scripts
assets
iims/ui
```

**关键点说明**：
- **丢掉 `iims/ui/`**（PySide6 不进服务端镜像；`pyproject.toml` 的 `packages=` 仍要保留 `iims.ui` 给桌面端 wheel 用——镜像不需要）。
- **丢掉 `tests/`、`scripts/smoke_server.py`、`scripts/smoke_ui.py`**——它们不进镜像；离线冒烟在宿主机跑。
- **保留 `iims/core/`**——`iims_server` 通过 `from iims.core import ...` 引用。
- **保留 `pyproject.toml` 与 `iims_server/`、`iims/core/`、`iims/__init__.py` 等源码**。

### 2.7 改：`docs/dev/server-ops.md` — 新增"§7 Docker 化部署"

**做什么**：容器化部署的运维要点 + 公司 nginx 最小配置契约。

**关键点**：
- 新增 §7"Docker 化部署（v1.0 S6 起）"：
  1. 卷与目录布局（两个独立 volume；不要把 secret 卷挂到数据卷里）；
  2. 环境变量（`IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH` / `TZ` / `IIMS_COOKIE_SECURE` / `IIMS_ADMIN_PASSWORD` / `IIMS_ADMIN_USERNAME` / `IIMS_AUTO_INIT`）；
  3. **启动顺序**：**只起 `iims` 单 service**；公司 nginx 独立部署在外层；
  4. **公司 nginx 契约**（最小配置片段，由运维在公司 nginx 上落地——不在本计划仓库里）：

     ```nginx
     # 公司公网 nginx：iims 反代（最小契约）
     # 部署位置：必须与 iims 同机（对端是 127.0.0.1，client_ip() 才认）
     server {
         listen 443 ssl;
         server_name iims.example.com;

         ssl_certificate     /etc/nginx/certs/iims.example.com.crt;
         ssl_certificate_key /etc/nginx/certs/iims.example.com.key;
         ssl_protocols TLSv1.2 TLSv1.3;

         # 契约 1：必须 > project_bundle.MAX_FILE_BYTES（20 MB）
         client_max_body_size 24m;

         location / {
             proxy_pass http://127.0.0.1:8642;     # iims 容器端口（compose 只绑回环）
             proxy_set_header Host $host;
             proxy_set_header X-Real-IP $remote_addr;
             # 契约 2：**追加**而非覆盖 XFF；client_ip() 才拿得到真实客户端
             proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
             proxy_set_header X-Forwarded-Proto https;
             proxy_http_version 1.1;
             proxy_buffering off;
             proxy_read_timeout 60s;
         }
     }
     ```

  5. **不要做的事**：不要 `--workers>1`、不要把 `iims` 端口暴露到宿主非回环、不要把 secret 卷和数据卷合并、**不要给 iims 容器挂证书卷 / 不要在容器内配 nginx**；
  6. **公司 nginx 必须与 iims 同机部署**（§1.3 选项 A 的硬约束）：否则 `client_ip()` 会退回 nginx 内网地址，审计拿不到真实客户端；
  7. 备份：`VACUUM INTO` 在容器外跑（`docker exec iims sqlite3 …`），与 §2 同源；
  8. 升级：`docker compose pull && docker compose up -d`；先 `migrate`（容器内或宿主机迁移都行，库文件落 volume）。

### 2.8 改：`AGENTS.md` §6 命令清单

**做什么**：把 Docker 相关命令加进去。

**关键点**（追加到 §6 命令清单，不动其它）：

```bash
# Docker：构建与起服
docker build -t iims-server:dev .
docker compose up -d
docker compose logs -f iims
docker compose down               # 不删卷
docker compose down -v            # 删卷（**危险**：会清掉 iims.db 与 secret.key）

# 容器内执行
docker compose exec iims python -m iims_server doctor
docker compose exec iims python -m iims_server migrate
docker compose exec iims sqlite3 /var/lib/iims/iims.db "VACUUM INTO '/tmp/backup.db'"
```

---

## 3. 实施顺序（每步独立可验证）

> 每一步**完成 = 一项测试/冒烟通过**，可以独立提交。**严禁**把所有改动攒一起提交。

### 步骤 1：新增正式 ASGI 入口（`iims_server/web/asgi.py`）

**改动**：
1. 新建 `iims_server/web/asgi.py`，模块级 `app = create_app(master_key=core_secrets.load_key(paths.secret_key_file()), cookie_secure=True)`。
2. 不动 `smoke_app.py`（继续给冒烟守门）。

**验证**（宿主机本地）：
```bash
cd /Users/zhangxc/workspace/pspprj/psp-iims
python3.11 -m venv .venv311-step1   # 或复用已有 .venv311
.venv311/bin/pip install -e '.[server,test]'

# 准备临时数据目录 + 密钥
export IIMS_DATA_DIR=$(mktemp -d)/data
export IIMS_SECRET_KEY_PATH=$(mktemp)/secret.key
.venv311/bin/python -m iims_server init --no-admin    # 仅建库和密钥
# 注：手动创建密钥更轻：
.venv311/bin/python -c "from iims.core import secrets as s; s.write_key('$IIMS_SECRET_KEY_PATH', s.generate_key())"

# 起 uvicorn 并探活
.venv311/bin/python -m uvicorn iims_server.web.asgi:app --host 127.0.0.1 --port 18000 &
UVICORN_PID=$!
sleep 2
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:18000/healthz   # 期望 200
curl -s http://127.0.0.1:18000/readyz                                     # 期望 "ok"
kill $UVICORN_PID
rm -rf "$IIMS_DATA_DIR" "$IIMS_SECRET_KEY_PATH"
```

**通过标准**：`/healthz` 返回 200 且 body `"ok"`；`/readyz` 返回 200 且 body `"ok"`。

**风险提示**：步骤 1 不在 docker 里跑，只验证入口装配；容器化是步骤 3 的事。

### 步骤 2：新增 `serve` 子命令

**改动**：
1. `iims_server/cli.py` 加 `_build_parser()` 的 `serve` 子解析器。
2. 加 `_cmd_serve(args)`：内部 `import uvicorn` + `uvicorn.run(...)`。
3. 加入 `_COMMANDS`、`_USAGE`。
4. 新增一个 pytest 用例：`tests/test_server_cli.py` 加 `test_cli_serve_help_prints_options`（验证 `cli.main(["serve", "--help"]) == 0`）。

**验证**（不真正起服——只验证 argparse 契约）：
```bash
.venv311/bin/python -m iims_server --help               # 期望含 "serve"
.venv311/bin/python -m iims_server serve --help          # 期望含 --host/--port/--workers/--log-level
.venv311/bin/python -m iims_server serve --workers 2    # 期望退出码 1 + 中文物（不允许）
.venv311/bin/python -m iims_server frobnicate            # 期望退出码 2 + "未知命令"

# 真正起一次服（端口临时）：
IIMS_DATA_DIR=$(mktemp -d)/data IIMS_SECRET_KEY_PATH=$(mktemp)/secret.key \
  .venv311/bin/python -m iims_server init --no-admin
IIMS_DATA_DIR=$(mktemp -d)/data IIMS_SECRET_KEY_PATH=$(mktemp)/secret.key \
  .venv311/bin/python -m iims_server serve --host 127.0.0.1 --port 18001 &
SERVER_PID=$!
sleep 2
curl -s http://127.0.0.1:18001/healthz     # 期望 "ok"
kill $SERVER_PID

# 测试套：53 个用例必须全绿（不要破坏离线契约）
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py
```

**通过标准**：
- `serve --help` 退 0、含四个 flag。
- `serve --workers 2` 退 1、中文提示。
- `serve` 真起服后 `/healthz` 返回 `ok`。
- 全部 53 个现有用例**仍然全绿**（没有副作用）。

### 步骤 3：Dockerfile + .dockerignore

**改动**：
1. 新建 `.dockerignore`（见 §2.6）。
2. 新建 `Dockerfile`（见 §2.3）。
3. 不动 compose、不动 entrypoint。

**验证**：
```bash
cd /Users/zhangxc/workspace/pspprj/psp-iims
docker build -t iims-server:dev .                          # 期望：成功；镜像 < 300 MB
docker image inspect iims-server:dev --format '{{.Size}}' # 期望 < 300MB
docker run --rm iims-server:dev python -m iims_server --version
# 期望：iims-server x.x.x.buildid
```

**通过标准**：
- 构建无 warning（除了 deprecation）。
- 镜像 < 300 MB。
- `python -m iims_server --version` 在容器内输出版本号（验证 `pyproject.toml` 的 `dynamic = ["version"]` 在容器里也走通）。

**风险**：构建时 `pip install '.[server]'` 会拉 PyPI（源是阿里云镜像）；~~离线 CI 需要换 `--find-links`~~ **该机制已于 2026-09-18 移除**。

### 步骤 4：entrypoint + compose（单 service）

**改动**：
1. 新建 `docker-entrypoint.sh`，`chmod +x`（commit 里要保留可执行位；`git update-index --chmod=+x`）。
2. 新建 `docker-compose.yml`（**单 service `iims`**；容器端口只绑宿主回环 `127.0.0.1:8642`；无 nginx service）。

**验证**：
```bash
# 单 service 起服；公司 nginx 独立在另一进程 / 另一文档里
cd /Users/zhangxc/workspace/pspprj/psp-iims

# 起服
IIMS_ADMIN_PASSWORD='RootSecret123' IIMS_ADMIN_USERNAME='root' \
  docker compose up -d
sleep 5
# 服务端自检
docker compose exec iims python -m iims_server doctor     # 应全部通过
docker compose exec iims python -m iims_server --version

# 冒烟：直连容器回环端口（公司 nginx 在生产路径上；本地验收时它不参与）
.venv311/bin/python scripts/smoke_server.py 2>&1 | tail -50
# 注：smoke_server.py 默认走 127.0.0.1 临时端口，本步骤先看 doctor 全绿即可；
# 冒烟适配（改 smoke_server 走 127.0.0.1:8642 复现公司 nginx 同机部署效果）是下一步。

# 关键 curl 验收（直连容器回环，模拟公司 nginx 已经透传 XFF）：
curl -s http://127.0.0.1:8642/healthz     # 期望 "ok"
curl -s http://127.0.0.1:8642/readyz      # 期望 "ok"

# 收摊
docker compose down                       # 不删卷
```

**通过标准**：
- `docker compose up -d` 不报错；`docker compose ps` 单 service `iims` 是 healthy。
- `docker compose exec iims python -m iims_server doctor` 输出「结果：全部通过」。
- `curl http://127.0.0.1:8642/healthz` 200 + body `ok`。
- `curl http://127.0.0.1:8642/readyz` 200 + body `ok`。
- `docker compose logs iims` 无 traceback。
- **容器侧自检（确认无 nginx 残留）**：`docker compose exec iims which nginx` 必须空；`docker compose exec iims grep -E '(ssl_certificate|proxy_set_header)' /etc/nginx 2>&1 | head -1` 必须空（容器内压根没装 nginx）。

**⚠️ 本步骤不验收"公司 nginx 是否正确透传"**：那是公司运维侧的契约，验收在生产域名（`https://iims.example.com/healthz`）下做；本步骤只验"iims 容器自身能起、能应答"。

### 步骤 5：补一个"容器化路径的 `smoke_server.py`"脚本（`scripts/smoke_docker.py`）

> 这步是**新交付物**而不是简单复刻。冒烟脚本默认走 `127.0.0.1` + 临时端口，与容器化部署的回环端口（`127.0.0.1:8642`）不匹配——本计划让它走 `http://127.0.0.1:8642`（即公司 nginx 同机部署后透传到 iims 容器的同一端口）；`iims` 容器的 `cookie_secure` 默认 `True`，**需要在脚本里改成 `False`** 或让 `asgi.py` 在容器化场景下读 `IIMS_COOKIE_SECURE` 环境变量。

**改动**：
1. 新建 `scripts/smoke_docker.py`：复用 `scripts/smoke_server.py` 的 29 项断言思路，但走 `http://127.0.0.1:8642`（**不带 nginx**——模拟公司 nginx 已经把请求落到 iims 容器的场景）。
2. 跑前：`IIMS_ADMIN_PASSWORD`、`IIMS_DATA_DIR`/`IIMS_SECRET_KEY_PATH` 注入走 docker-compose exec。

**验证**：
```bash
docker compose up -d
.venv311/bin/python scripts/smoke_docker.py    # 期望 29/29 通过
```

**通过标准**：所有 29 项 ✓，与 `smoke_server.py` 等价（同样的检查路径，只是把 base URL 改到容器回环端口）。

### 步骤 6：文档

**改动**：
1. `docs/dev/server-ops.md` 新增 §7 Docker 化部署（见 §2.7）。
2. `AGENTS.md` §6 命令清单追加 Docker 命令（见 §2.8）。
3. 新建 `docs/2026-09-16-docker-deployment-plan.md` —— 本计划文档（自我引用）。

**验证**：
```bash
# 索引能链到新章节
grep -n "Docker" docs/dev/server-ops.md | head -3
grep -n "docker compose" AGENTS.md
ls -la docs/2026-09-16-docker-deployment-plan.md
```

**通过标准**：三处文档都出现关键字、文档相互链接、`docs/dev/` 索引能链到。

---

## 4. 关键命令清单（执行者直接复制粘贴）

> **执行环境：macOS**（已装 Docker Desktop）。Linux 上去掉 `docker compose` 的 `-it`/`-d` 类选项；其它一致。

### 4.1 安装与服务端依赖

```bash
# 已有 .venv311 跳过；首次：
python3.11 -m venv /Users/zhangxc/workspace/pspprj/psp-iims/.venv311
/Users/zhangxc/workspace/pspprj/psp-iims/.venv311/bin/pip install -e '/Users/zhangxc/workspace/pspprj/psp-iims.[server,test]'

# 跑全量服务端测试（提交前门禁）
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py
```

### 4.2 构建与起服

```bash
cd /Users/zhangxc/workspace/pspprj/psp-iims
docker build -t iims-server:dev .

# 起服（首次会自动 init + 建超管 root / 口令从 IIMS_ADMIN_PASSWORD 取）
IIMS_ADMIN_PASSWORD='RootSecret123' IIMS_ADMIN_USERNAME='root' \
  docker compose up -d

# 看日志
docker compose logs -f iims

# 自检（容器内）
docker compose exec iims python -m iims_server doctor
```

### 4.3 验收（29 项冒烟）

```bash
# 镜像起服后用容器化路径的冒烟脚本验收（直连 127.0.0.1:8642，模拟公司 nginx 已经透传）：
.venv311/bin/python scripts/smoke_docker.py
# 期望：29/29 ✓

# 手工 curl 关键探针（直连容器回环端口）：
curl -s http://127.0.0.1:8642/healthz    # 期望: ok
curl -s http://127.0.0.1:8642/readyz     # 期望: ok

# 公司 nginx 接入后的端到端验收（在生产域名上跑）：
curl -s https://iims.example.com/healthz    # 期望: ok
curl -s https://iims.example.com/readyz     # 期望: ok
```

### 4.4 备份（`VACUUM INTO`）

```bash
# 容器内执行 sqlite3 命令备份（库文件落在 volume，备份目录在宿主机）
docker compose exec iims sqlite3 /var/lib/iims/iims.db \
  "VACUUM INTO '/var/lib/iims/backups/$(date +%F)/iims.db'"

# 拷到宿主机
docker compose exec iims tar -cf - -C /var/lib/iims backups/$(date +%F) | tar -xvf - -C ./backups/

# 密钥单独备份（**与数据卷分开**）
docker compose exec iims cat /etc/iims/secret.key > ./backups/secret.key
chmod 600 ./backups/secret.key

# 核对密钥指纹（与 iims-server doctor 输出的对比）
docker compose exec iims python -c \
  "from iims_server import paths; from iims.core import secrets as s; \
 print(s.key_fingerprint(s.load_key(paths.secret_key_file())))"
```

### 4.5 升级

```bash
# 拉新镜像（CI 推送到仓库后）
docker compose pull iims

# 跑迁移（库版本升级）
docker compose run --rm iims python -m iims_server migrate

# 重启（先停后起；零停机需要 LB / S6+）
docker compose up -d
```

### 4.6 收摊

```bash
# 停服 + 删容器（保留卷）
docker compose down

# 删卷（**危险**：清掉 iims.db + secret.key，密文将永久不可解）
docker compose down -v
```

### 4.7 故障排查

```bash
# 容器进不去？
docker compose logs iims --tail 200
docker compose exec iims ls -la /var/lib/iims /etc/iims

# /readyz 503？
docker compose exec iims python -m iims_server doctor
# 看 ✗ 项；常见：IIMS_DATA_DIR 不可写 / secret.key 权限不是 0600 / 库 schema 落后

# 端口冲突？
docker compose ps                  # 看 iims 是否 healthy
ss -tlnp | grep ':8642'            # 宿主回环 8000 应是 docker-proxy；其它进程占用 → 端口冲突

# 登录失败（cookie 没回传）？
docker compose exec iims grep -E 'IIMS_COOKIE_SECURE' /proc/1/environ
# 期望：IIMS_COOKIE_SECURE=0（内网 HTTP 必须设 0，否则 Secure cookie 被浏览器丢弃）
docker compose logs iims | grep -i 'cookie.*secure'

# 公司 nginx 后访问异常（502 / XFF 没透传）？
# 1. 先在宿主机直连回环验：
curl -s http://127.0.0.1:8642/healthz     # 期望: ok
# 2. 在公司 nginx 上 grep access_log，看 X-Forwarded-For 是否带回；
# 3. 若公司 nginx 与 iims 容器**不同机**：`client_ip()` 会退回直连地址；
#    解决：必须同机（§1.3 选项 A）；或 §9 偏差记录里加 "IIMS_TRUSTED_FORWARD_IPS 环境变量" 改造 `deps.py`
```

---

## 5. 风险与缓解

### 高风险

| 风险 | 缓解 |
| --- | --- |
| **secret.key 落到数据目录里**——破坏 §6.2（拷走数据就能解库） | compose 显式两卷；`.dockerignore` 不丢 `deploy/`；entrypoint 启动时检查 `IIMS_SECRET_KEY_PATH` 不在 `IIMS_DATA_DIR` 子树下，发现就 `SystemExit` |
| **多 worker**（uvicorn `--workers>1` 或 K8s 多副本）违反 §6 | `serve` 子命令拒绝 `--workers>1`；compose 只起一个 `iims` service；文档显式禁多副本 |
| **管理员口令进 argv / compose 文件** | compose 文档明示从 `.env` 或 Docker secret 取；`init` 不接 `--password`；entrypoint 仅读 `IIMS_ADMIN_PASSWORD` |
| **容器内 timezone 不是 `Asia/Shanghai`** | `TZ=Asia/Shanghai` + 装 `tzdata` |
| **公司 nginx 与 iims 不同机** —— `client_ip()` 只信任回环对端（§1.3 选项 A），不同机则审计"来源 IP"列拿不到真实客户端，**性质上是审计盲点** | compose ports 显式 `127.0.0.1:8642:8000` 强制仅回环暴露；server-ops §7 把"必须同机"写成硬约束；CI 冒烟不验此项（验收在生产域名） |

### 中风险

| 风险 | 缓解 |
| --- | --- |
| **镜像膨胀** | `.dockerignore` 丢 `tests/`/`scripts/`/`docs/`/`assets/`/`iims/ui/`；分阶段 COPY 缓存；最终镜像目标 < 300 MB |
| **`VACUUM INTO` 在容器里跑 vs 在宿主机跑** | 容器内执行（库文件在 volume 上，与宿主机解耦）；备份文件可拷到宿主机 |
| **nginx 配置错误导致 body 截断**（公司 nginx 没设 `client_max_body_size` 24m） | 在 server-ops §7 给出最小 nginx 配置片段（§2.7 第 4 项）；运维加 ingress 后跑一次 `curl -X POST -F "file=@<略大于20MB>" https://iims.example.com/admin/...` 验证不被 413 拒掉 |
| **内网 HTTP 下 Secure cookie 不回传 → 表现成"登录成功但仍 303 到 /login"** | compose 设 `IIMS_COOKIE_SECURE=0`；`asgi.py` 从环境变量读取（默认 True 保持现有安全姿态） |
| **`/healthz` 在容器内自检需要 `urllib.request`** | entrypoint 走 Python 而不是 `curl`（`python:3.11-slim` 没装 curl） |
| **Docker Desktop for Mac 的 volume 性能**（公司 VPN + macOS 文件系统） | 文档注明："生产部署用 Linux 宿主；macOS 仅供开发" |

### 低风险

| 风险 | 缓解 |
| --- | --- |
| **`HEALTHCHECK` 写错把活容器标 unhealthy** | `start_period=30s` 给足迁移时间；interval/timeout/retries 取保守值 |
| **证书到期** | 公司 nginx 证书续期（运维侧 acme.sh / 公司 CA）；与本计划仓库无关 |
| **`pip install '.[server]'` 在容器内拉 PyPI 失败** | 构建机需能访问 `mirrors.aliyun.com`（`Dockerfile` 已带 `--retries 5 --timeout 120`）；~~离线 wheel 卷用 `--find-links`~~ 该机制已于 2026-09-18 移除 |

---

## 6. 测试策略

### 6.1 现有 53 个测试必须全绿

```bash
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py
```

**核对清单**（每条都有既有用例保护）：
- `core`/`iims_server` 不 import Qt → `tests/test_server_package.py::test_server_package_never_imports_qt` + `test_core_never_imports_qt`。
- `internal_scope` 只许 S3/S4 用 → `tests/test_server_scope.py::test_internal_scope_only_referenced_by_allowed_files`。
- 不受限 Scope 只许 `scope.py` 造 → `tests/test_server_scope.py::test_scope_construction_confined_to_scope_module`。
- 离线（不连真实库） → `tests/conftest.py` 的 autouse 夹具把所有 `IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH` 重定向到 `tmp_path`。

### 6.2 新增 pytest 用例

| 文件 | 用例 |
| --- | --- |
| `tests/test_server_cli.py` | `test_cli_serve_help_prints_options`（验证 `serve --help` 输出与 flag） |
| `tests/test_server_cli.py` | `test_cli_serve_rejects_multi_worker`（`serve --workers 2` 退 1 + 中文物） |
| `tests/test_server_cli.py` | `test_cli_serve_unknown_suboption_exits_2`（`serve --frobnicate` 退 2） |
| `tests/test_server_web_asgi.py`（新文件） | `test_asgi_module_loads_and_app_is_fastapi_instance`（验证 `from iims_server.web.asgi import app` + `app.state.cookie_secure is True`） |
| `tests/test_server_web_asgi.py` | `test_asgi_module_does_not_require_smoke_flag`（**关键**：与 `smoke_app` 的守门对照，确保生产入口无 `IIMS_SMOKE` 守卫） |
| `tests/test_server_cli.py` | `test_cli_serve_help_lists_all_flags`（参数化覆盖） |

**不新增** `pytest.mark.docker` 标记——Docker 镜像相关测试**只**通过 `scripts/smoke_docker.py` 离线跑（CI 跑 docker build 需要守护进程，桌面 CI 跑不动）。

### 6.3 冒烟分工

| 冒烟 | 用途 | 谁跑 |
| --- | --- | --- |
| `scripts/smoke_server.py`（既有） | 真 uvicorn + 真 HTTP，验证本地起服 | 提交前必须跑 |
| `scripts/smoke_docker.py`（新） | 真 Docker + 直连容器回环 `127.0.0.1:8642`，验证容器化路径 | 容器化变更后跑 |

**两个冒烟都跑 = 完整验收**：
1. `scripts/smoke_server.py`：本地起 uvicorn，29 项断言。
2. `scripts/smoke_docker.py`：`docker compose up` 后直连容器回环端口 `127.0.0.1:8642`，**同 29 项断言**。

### 6.4 CI 集成（**纳入本计划**，详见第 11 章）

CI 在第 11-12 章落地，本节保留分工总览。

| CI 任务 | 工具 | 触发 | 关键检查 |
| --- | --- | --- | --- |
| **CI-A：单元 / 契约测试** | `pytest`（`.venv311`，服务端路径） | push / PR | 53+ 用例全绿；Qt 边界 / scope 边界 / 离线契约不退化 |
| **CI-B：Docker 镜像构建与冒烟** | `docker buildx` + `docker compose up` | push / PR 到 `develop` | 多架构构建成功；`scripts/smoke_docker.py` 29/29；镜像 < 300 MB |
| **CI-C：镜像推送与发布** | `docker/build-push-action` + GHCR | tag `v*` | 推送至 `ghcr.io/<org>/iims-server`；自动发 GitHub Release；签名 + SBOM |
| **CI-D：离线 wheel 缓存** | `pip download` + actions/cache | push / PR | 优先命中缓存；离线 wheel 不进镜像层 |

> 触发原则：**CI-A 必须通过才允许进 CI-B**；CI-B 通过才允许 tag 与发布。
>
> **不在本计划内**：K8s 部署 / Helm chart / ArgoCD 同步——它们是 S6+ 后续的运维侧资产。

---

## 7. 文档要更新的位置

| 文件 | 改什么 | 验证 |
| --- | --- | --- |
| `AGENTS.md` §6 命令清单 | 追加 4 条 docker 命令（build / up / logs / exec / VACUUM INTO） | `grep -n "docker compose" AGENTS.md` |
| `docs/dev/server-ops.md` | 新增 §7"Docker 化部署"，含卷 / 环境变量 / 启动顺序 / nginx 契约回顾 / 不要做的事 / 备份 / 升级 | `grep -n "## 7" docs/dev/server-ops.md` |
| `docs/dev/server-ops.md` 顶部索引表 | 把"nginx 反代契约"与"容器化"分别列行（已有 nginx 行，追加"容器化部署"行指向 §7） | 索引表可视 |
| `docs/dev/`（新建 `server-deploy-docker.md`） | **可选**：长篇 Dockerfile/compose 反模式与 FAQ；**本计划不强制**，留作 S6+ 后补的 FAQ | — |
| `docs/2026-09-16-docker-deployment-plan.md` | 本计划文档（自指） | `ls docs/2026-09-16-docker-deployment-plan.md` |
| `.github/workflows/server.yml`（新增，见第 11 章） | CI-A + CI-B + CI-C 三段流水线 | `act -j buildx` 本地复跑；查看 GH Actions 列表 |
| ~~`.github/workflows/wheel-cache.yml`（新增，见第 11 章）~~ **已删除** | 原 CI-D：离线 wheel 缓存 | 2026-09-18 随离线 wheels 机制一并移除（commit `68c846e`） |

---

## 8. 与现有规范的兼容性自检

逐条对照 AGENTS.md §2 的硬性边界：

| # | 硬性边界 | 本计划做法 | 是否兼容 |
| --- | --- | --- | --- |
| ① | `core`/`iims_server` 不 import Qt | Dockerfile 不装 PySide6；`.dockerignore` 丢 `iims/ui/`；新增的 `iims_server/web/asgi.py` / `cli.py` 的 `serve` 子命令只 import `uvicorn` | ✅ |
| ② | 测试与冒烟离线、不连真实库 / 不发真实网络请求 | `pytest.importorskip` 已守门；`scripts/smoke_docker.py` 走 `127.0.0.1` + `session.trust_env=False`（与既有 `smoke_server.py` 同款） | ✅ |
| ③ | 路径按"现值"计算、不模块级固化 | Dockerfile/entrypoint 不固化路径；`IIMS_DATA_DIR`/`IIMS_SECRET_KEY_PATH` 走环境变量；`iims_server/paths.py` 已按调用时读 | ✅ |
| ④ | 配置包写只加密、口令不进 argv | `init` 不接 `--password`；`serve` 子命令不接受口令；`docker-entrypoint.sh` 只读 `IIMS_ADMIN_PASSWORD` 环境变量 | ✅ |
| ⑤ | 版本号唯一来源（`iims/__init__.py.__version__`） | Dockerfile 不写死版本；`python -m iims_server --version` 在容器内输出（验证 dynamic 解析生效） | ✅ |
| ⑥ | 存储目录单入口（`storage.apply(layout)`） | 服务端不走 `storage.apply`；本计划不动桌面端的 `core/storage.py`；`coreenv.bind_core_paths` 已在 `create_app` 装配期调一次（容器内同样调） | ✅ |
| ⑦ | 行级 scope-first DAO 签名 | 本计划不改 DAO；新增 `serve` 子命令、`asgi.py`、Dockerfile 都是装配层 | ✅ |
| ⑧ | `INTERNAL` 哨兵仅 S3/S4 引用 | `tests/test_server_scope.py::test_internal_scope_only_referenced_by_allowed_files` 继续扫描；新增文件不进 `INTERNAL_ALLOWED` 列表 | ✅ |
| ⑨ | 单 worker | `serve` 子命令拒绝 `--workers>1`；compose 只一个 `iims` 实例；文档明示禁多副本 | ✅ |

### 8.1 与 `server-ops.md` 的兼容性自检

| § | 内容 | 本计划做法 | 是否兼容 |
| --- | --- | --- | --- |
| §1 | 数据 / 密钥分目录 | 两个独立 volume（`iims-data`/`iims-secret`） | ✅ |
| §2 | `VACUUM INTO` 备份 | §4.4 命令列出现成命令 | ✅ |
| §3 | 口令仅 `IIMS_ADMIN_PASSWORD` 或 TTY | entrypoint 仅读环境变量；`init` 不接 `--password` | ✅ |
| §4 | `iims-server serve` 子命令 | 步骤 2 新增 | ✅ |
| §5 | nginx 反代契约（`client_max_body_size 24m` + XFF 追加 + 回环对端） | §2.7 第 4 项给出公司 nginx 最小配置片段 | ✅（契约下沉到公司 nginx） |
| §6 | 单 worker | `serve` 拒绝 `--workers>1`；compose 单实例 | ✅ |

---

## 9. 计划文档自身的"自检偏差记录"

实施期间如发现以下偏差，按既有约定补一份 `偏差记录` 段落到本计划文档末尾：

- `serve` 子命令新增 `pid-file` 参数；
- entrypoint 引入 `tini`（PID 1 信号处理）；
- compose 拆成 `iims` / `nginx` / `backup` 三个 service（`backup` service 用 `cron` 做定时 `VACUUM INTO`）；
- nginx 加 `modsecurity` 或 `lua` 限流。

---

## 10. 完整执行顺序（一张表）

| 步骤 | 改动文件 | 验证 | 提交粒度 |
| --- | --- | --- | --- |
| 1 | `iims_server/web/asgi.py`（新增） | 本地 uvicorn 起服 + curl `/healthz` | 1 commit |
| 2 | `iims_server/cli.py`（改：`_build_parser` / `_cmd_serve` / `_COMMANDS` / `_USAGE`）；`tests/test_server_cli.py`（改：新增 `serve` 相关用例） | pytest 全绿 + `serve --help` / `serve --workers 2` / 起服探活 | 1 commit |
| 3 | `Dockerfile`（新增）；`.dockerignore`（新增） | `docker build` 成功、镜像 < 300 MB、容器内 `--version` 输出正确 | 1 commit |
| 4 | `docker-entrypoint.sh`（新增，可执行位）；`docker-compose.yml`（新增，**单 service**，端口绑宿主回环） | `docker compose up -d` 起服、doctor 全绿、curl 直连容器回环探活 | 1 commit |
| 5 | `scripts/smoke_docker.py`（新增） | `smoke_docker.py` 29/29 通过 | 1 commit |
| 6 | `docs/dev/server-ops.md`（新增 §7）；`AGENTS.md` §6（追加命令）；`docs/2026-09-16-docker-deployment-plan.md`（新增） | grep 关键字、文档可链 | 1 commit |
| 7 | `.github/workflows/server.yml`（新增，CI-A + CI-B + CI-C） | push 到 develop → CI-A + CI-B 全绿；手动 tag → CI-C 推送 GHCR | 1 commit |
| ~~8~~ | ~~`.github/workflows/wheel-cache.yml`（新增，CI-D）~~ **已删除** | 2026-09-18 移除（commit `68c846e`）；前面 7 步不受影响 | — |

**总提交数：8**；每步独立可回滚。

---

## 11. CI 流水线（步骤 7-8）

> 用户答复：包含 CI 流水线。本章给出 `.github/workflows/` 下两份工作流的契约。
>
> 设计原则：
> - **CI-A（单测）必须先于 CI-B（构建）**：契约测试不通过就别花时间 buildx；
> - **多架构构建（`linux/amd64` + `linux/arm64`）走 buildx 缓存**：避免每个 PR 都重下 wheel；
> - **离线 wheel 单独走 actions/cache**：wheel 不 bake 进镜像（与 §1.6 一致）；
> - **不在工作流里跑 K8s / Helm**：那是 S6+ 的事。

### 11.1 `.github/workflows/server.yml`（CI-A + CI-B + CI-C）

**触发**：
- `pull_request` / `push`（`develop`）→ 跑 CI-A + CI-B（构建 + 冒烟）；
- `push tags: ['v*']` → 在 CI-A + CI-B 通过后追加 CI-C（推送 + 发布）。

**Job 1：`unit`**（CI-A）

```yaml
unit:
  runs-on: ubuntu-22.04
  steps:
    - uses: actions/checkout@v4
    - name: 安装 Python 3.11
      uses: actions/setup-python@v5
      with:
        python-version: "3.11"
        cache: pip
        cache-dependency-path: |
          pyproject.toml
          .venv311/**/requirements*.txt     # 如未来生成
    - name: 安装依赖（服务端 + 测试）
      run: |
        python -m pip install --upgrade pip
        python -m pip install -e '.[server,test]'
    - name: 跑服务端测试
      run: |
        python -m pytest -q --ignore=tests/test_ui.py
    - name: Qt 边界硬约束自检（与 tests/test_server_package.py 同源）
      run: |
        ! grep -rnE "^\s*(import\s+([A-Za-z0-9_.]+,\s*)*(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+iims\s+import\s+(\(|(ui|main)\b))" \
          iims/core/ iims_server/ --include=*.py
```

**Job 2：`docker`**（CI-B；依赖 `unit`）

```yaml
docker:
  needs: unit
  runs-on: ubuntu-22.04
  steps:
    - uses: actions/checkout@v4

    - name: 设置 QEMU（多架构）
      uses: docker/setup-qemu-action@v3

    - name: 设置 Docker buildx
      uses: docker/setup-buildx-action@v3

    - name: 登录 GHCR（仅 tag 时需要，但 PR 也跑 buildx 试推缓存层）
      if: startsWith(github.ref, 'refs/tags/v')
      uses: docker/login-action@v3
      with:
        registry: ghcr.io
        username: ${{ github.actor }}
        password: ${{ secrets.GITHUB_TOKEN }}

    - name: 计算镜像名与标签
      id: meta
      uses: docker/metadata-action@v5
      with:
        images: ghcr.io/${{ github.repository }}/iims-server
        tags: |
          type=ref,event=branch
          type=ref,event=pr
          type=semver,pattern={{version}}
          type=semver,pattern={{major}}.{{minor}}
          type=raw,value=latest,enable={{is_default_branch}}

    - name: buildx 多架构构建（amd64 + arm64）
      uses: docker/build-push-action@v6
      with:
        context: .
        file: ./Dockerfile
        platforms: linux/amd64,linux/arm64
        push: ${{ startsWith(github.ref, 'refs/tags/v') }}
        tags: ${{ steps.meta.outputs.tags }}
        labels: ${{ steps.meta.outputs.labels }}
        cache-from: type=gha
        cache-to: type=gha,mode=max
        provenance: true
        sbom: true

    - name: 镜像体积门禁（< 300 MB）
      run: |
        # docker/build-push-action 跑完后镜像在 buildx cache；用 docker inspect 看
        docker buildx imagetools inspect ${{ steps.meta.outputs.tags }} \
          --raw | jq -r '.[] | select(.Variant=="v8") | .Digest' > /tmp/manifests.txt
        # 若没 tag（如 PR），跳过
        if [ -s /tmp/manifests.txt ]; then
          SIZE=$(docker buildx imagetools inspect ${{ steps.meta.outputs.tags }} --format '{{json .Manifest}}' | jq '.layers | map(.size) | add')
          test "$SIZE" -lt 314572800 || (echo "镜像 > 300 MB：$SIZE bytes"; exit 1)
        fi

    - name: 端口绑定门禁（必须仅绑宿主回环）
      run: |
        # 单 service / 端口绑 127.0.0.1:8642:8000 是"必须同机部署"的程序化守门
        docker compose config | grep -E '127\.0\.0\.1:8000:8000' \
          || (echo "compose ports 必须显式绑宿主回环 127.0.0.1:8642:8000"; exit 1)

    - name: docker compose 起服并跑 smoke_docker.py
      run: |
        # 仅 amd64 跑冒烟（arm64 runner 自带；多架构冒烟留待后续）
        IIMS_ADMIN_PASSWORD='CiSecret123' IIMS_ADMIN_USERNAME='ci' \
          docker compose up -d
        # 等就绪（直连容器回环端口）
        for i in $(seq 1 30); do
          curl -fsS http://127.0.0.1:8642/healthz && break || sleep 2
        done
        # 跑 29 项冒烟（与 scripts/smoke_docker.py 等价）
        python -m pip install requests
        python scripts/smoke_docker.py
        # 收摊
        docker compose down
```

**Job 3：`release`**（CI-C；依赖 `docker` 且为 tag）

```yaml
release:
  needs: docker
  if: startsWith(github.ref, 'refs/tags/v')
  runs-on: ubuntu-22.04
  permissions:
    contents: write
    packages: write
  steps:
    - uses: actions/checkout@v4
      with:
        fetch-depth: 0
    - name: 自动生成 Release 笔记
      uses: softprops/action-gh-release@v2
      with:
        generate_release_notes: true
        draft: false
        files: |
          docs/2026-09-16-docker-deployment-plan.md
```

### 11.2 `.github/workflows/wheel-cache.yml`（CI-D）—— **已废弃，勿实现**

> 2026-09-18：该工作流与离线 wheels 机制已整体移除（commit `68c846e`）。它当年也**没有任何
> 工作流消费**其缓存，本仓 remote 又是 `git.tcc-cloud.com`（非 GitHub），`.github/workflows/`
> 本来就跑不起来。下面内容仅作历史记录。

**触发**：`pull_request` / `push`（`develop`）。

**Job**：缓存 cp311 服务端 wheels 到 `actions/cache`；不构建、不上传。

```yaml
name: Wheel Cache
on:
  pull_request:
  push:
    branches: [develop]

jobs:
  cache-wheels:
    runs-on: ubuntu-22.04
    steps:
      - uses: actions/checkout@v4
      - name: 设置 Python 3.11
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - name: 下载 cp311 服务端依赖到本地
        run: |
          mkdir -p dist/wheels
          pip download \
            --dest dist/wheels \
            --python-version 3.11 \
            --platform manylinux2014_x86_64 \
            --platform manylinux2014_aarch64 \
            --only-binary=:all: \
            -r <(python -c "import tomllib; data=tomllib.load(open('pyproject.toml','rb')); deps=data['project']['dependencies']+data['project']['optional-dependencies']['server']; print('\n'.join(deps))")
      - name: 上传 wheels 到 actions/cache
        uses: actions/cache@v4
        with:
          path: dist/wheels
          key: wheels-${{ runner.os }}-${{ hashFiles('pyproject.toml') }}
          restore-keys: |
            wheels-${{ runner.os }}-
```

**为什么这样切**：wheel 卷不进镜像层（§1.6）；CI 缓存复用 `actions/cache`，与 Docker buildx 缓存（GHA）分开——**前者管 PyPI wheel，后者管镜像层**，互不污染。

### 11.3 CI 关键契约

- **不绑 CI 厂商**：`Dockerfile` 不写 `LABEL org.opencontainers.image.source=` 之外的厂商特定标签；`docker-entrypoint.sh` 不读 `$GITHUB_ACTIONS` 等变量；workflow 文件仅在 `.github/workflows/` 下出现，源代码侧零侵入。
- **镜像签名**：`docker/build-push-action` 的 `provenance: true` + `sbom: true` 满足 SLSA L1；后续若公司要 SLSA L3 加 cosign 签名，本计划留空接入点。
- **GHCR 凭据**：`GITHUB_TOKEN` 默认即够（`packages: write` 权限）；不需要自配 registry secret。
- **缓存策略**：buildx GHA 缓存 + actions/cache wheel 卷分开；首次冷构建约 5 分钟，热构建（缓存命中）< 60 秒。

---

## 12. CI 后的执行步骤（步骤 7-8）

### 步骤 7：CI 主流水线（`server.yml`）

**改动**：
1. 新建 `.github/workflows/server.yml`（见 §11.1）。
2. 不动源代码、不动 Docker 资产。
3. **首次合并**：先在 fork 上跑通；正式合并前确认 PR 跑 `unit` + `docker` 任务均绿。

**验证**：
```bash
# 本地可装 act 复跑（不必走远端 GH Actions）：
brew install act        # macOS；Linux 同样有 act
act -j unit            # 跑 unit job
act -j docker           # 跑 docker job
```

**通过标准**：
- `unit` job 全绿（含 Qt 边界 / scope 边界 / pytest 53+ 用例）；
- `docker` job 构建成功，镜像 < 300 MB，`smoke_docker.py` 29/29；
- 一次模拟 tag（`git tag v0.0.0-test && git push origin v0.0.0-test`）验证 release job 可触发并生成 draft release（不真推镜像）。

### 步骤 8：wheel 缓存流水线（`wheel-cache.yml`）—— **已废弃，勿执行**

> 2026-09-18：该流水线已随离线 wheels 机制删除（commit `68c846e`），本步作废。

**改动**：
1. 新建 `.github/workflows/wheel-cache.yml`（见 §11.2）。
2. 不动源代码。

**验证**：
- 在 GitHub Actions 页面看到该 workflow 运行；
- 首次运行时 `actions/cache` 的 key 由 `hashFiles('pyproject.toml')` 派生；后续 push 命中 `restore-keys` 即可。

**通过标准**：
- 首次冷跑创建缓存（cache key 形如 `wheels-Linux-<hash>`）；
- 第二次 push 命中 `restore-keys`，缓存时间戳更新。

---

> **计划自检结论**：本计划覆盖所有 8 项任务要求、不引入新的硬边界违反、与 `server-ops.md` §1–§6 全部对齐、与 AGENTS.md §2 第 ①–⑨ 条全部对齐、给执行者提供了 8 步可独立验证的提交粒度。
---

## 13. 实施偏差记录（收尾轮，2026-09-16）

> 用户决议："**我先收尾 Docker 工作流，再回 S2**"。收尾时工作区里已有计划要求的全部 13 个文件，
> 但**容器从未真正起来过**（pytest 3 红 + `docker build` 失败 + `docker compose up` 崩溃循环），
> 下面是逐条实测到的缺陷与修法。**每一条都有真实命令输出为证。**

### 13.1 pytest 侧：3 条失败全是测试自身的 bug（产品代码是对的）

| 失败 | 真实报错 | 根因与修法 |
| --- | --- | --- |
| `test_cli_serve_help_prints_options` | `assert None == 8000` | 断言的是 **argparse 层**，而 §2.2 的双来源规则规定该层默认 `None`（回退在 `_serve_host/_serve_port` 里）。→ 改为断言"argparse 层为 None + 取值函数回退 127.0.0.1/8000 + env 可覆盖 + CLI 压过 env" |
| `test_asgi_module_loads_...` | `KeyMissingError: 密钥文件无法读取（... 'utf-8' codec can't decode byte 0x91 ...）` | 测试用 `key_file.write_bytes(os.urandom(32))` 造密钥，而 `core.secrets.load_key` 读的是 **`write_key()` 产出的十六进制文本**。→ 改用 `core_secrets.write_key(path, core_secrets.generate_key())` |
| 同上（`finally` 里） | `TypeError: Path.rmdir() got an unexpected keyword argument 'missing_ok'` | `Path.rmdir` 没有 `missing_ok`。→ 改用 pytest 的 `tmp_path` + `monkeypatch`，删掉手工 mkdtemp/rmdir 清理 |

**另外两条"看起来在测、其实测不出东西"的断言（本轮一并修掉）：**

- `hasattr(app, "lifespan")` —— FastAPI/Starlette **没有**这个属性（lifespan 挂在 `app.router.lifespan_context`），该断言**恒假**；
- `type(app.router.lifespan_context) is not type(FastAPI().router.lifespan_context)` —— 实测**恒真**：`include_router()` 会把子路由的 lifespan 包成函数，所以即使 `create_app` 忘了传 `lifespan=`，类型也"不同于裸 FastAPI"。**拿掉 `lifespan=` 后这条断言照样通过 = 空跑**。
- → 换成**行为判据**：进一次 `TestClient(app)` 上下文后断言 `paths.db_file().exists()`（我们的 lifespan 启动时会 `db.connect()`，默认的 `_DefaultLifespan` 什么都不做）。非空跑证明：拿掉 `create_app` 的 `lifespan=` → 该用例**变红**；还原后绿。

### 13.2 `docker build` 失败：`.dockerignore` 排除了 `iims/ui`

```
error: package directory 'iims/ui' does not exist
```
§2.6 要求"丢掉 `iims/ui`"，但 `pyproject.toml` 的 `[tool.setuptools] packages` 里**保留**了 `iims.ui`
—— setuptools 在元数据阶段会校验"声明的包目录必须存在"，两者直接冲突，**构建必然失败**。
**修法**：`.dockerignore` 不再排除 `iims/ui`（576 KB 惰性源码）。这不违反"服务端不含 Qt"——
真正的约束是**依赖**：`.[server]` 不装 PySide6，且 `iims_server` 从不 import `iims.ui`
（由 `tests/test_server_package.py` 的两个 Qt 守卫用例钉住）。

### 13.3 容器起不来（三个独立缺陷）

1. **Dockerfile 漏 COPY entrypoint**：
   `exec: "/app/docker-entrypoint.sh": no such file or directory`
   → 补 `COPY docker-entrypoint.sh /app/docker-entrypoint.sh` + `RUN chmod +x`（git 里已是 100755，chmod 兜住 Windows/zip 检出丢位）。
2. **entrypoint 在"起服之前"等 `/healthz`**（§2.4 的"第二段"）：那时还没有任何服务在监听 → 循环必然跑满 30 次后 `exit 1`，**容器永远起不来**。
   → 删除该段。就绪是部署层的职责：compose 的 `healthcheck` 探 `/healthz`、K8s 用 readinessProbe；
   `init` 本身是同步的（建库 + 迁移 + 密钥 + 首超管），返回即代表数据库可用。
3. **`exec VAR=val cmd` 语法错**：
   `/app/docker-entrypoint.sh: line 44: exec: IIMS_LISTEN_HOST=0.0.0.0: not found`（退出码 127 → `restart: unless-stopped` 永久崩溃循环）
   → 改成先 `export IIMS_LISTEN_HOST=0.0.0.0` / `export IIMS_LISTEN_PORT=<port>` 再 `exec python -m iims_server serve --workers 1`。

### 13.4 重启崩溃循环：entrypoint 无条件预检口令

entrypoint 在 `IIMS_AUTO_INIT=1` 时**无条件**要求 `IIMS_ADMIN_PASSWORD`；而
`iims_server/cli.py` 的 `_cmd_init` **只在"库里还没有用户"时**才需要口令（已有用户 → 打印跳过并返回 0）。
后果：首启建好超管后，任何重启（含 `restart: unless-stopped`）都因缺口令 `exit 1` → **崩溃循环**。
→ 删掉预检，交给 `init` 自己判（非 TTY 且确需建超管时，它本来就抛可读的中文错误并非零退出）。
实测：`docker compose down && docker compose up -d`（**不传口令**）→ `Up (healthy)`，日志显示
"数据库里已有 1 个用户，跳过管理员创建"。

### 13.5 compose 没有把口令传进容器

`environment:` 里 `IIMS_ADMIN_PASSWORD` 那行原本是**注释掉的**（"由运维注入"），
但 compose **只会把 `environment:` 列出的变量送进容器**——宿主 `export` 或同目录 `.env`
都不会自动生效，于是按文档流程首启必然失败。
→ 改为显式透传 `IIMS_ADMIN_PASSWORD: ${IIMS_ADMIN_PASSWORD:-}`（首次启动需要；已有用户后不再必需）。

### 13.6 端口 8000 → 8642（**用户决议**）

宿主 `127.0.0.1:8000` 被其它进程占用（实测 `lsof` 命中一个宿主 `python3.1`），
用户指示改为 **8642**。统一改到位：容器内监听（`IIMS_LISTEN_PORT=8642`）、`EXPOSE 8642`、
compose `ports: 127.0.0.1:8642:8642`、healthcheck 探针、`scripts/smoke_docker.py` 的 `BASE_URL`、
本计划与 `docs/dev/server-ops.md` §7 的示例。
**注意**：`docs/dev/server-ops.md` §5 的**裸机** nginx 契约仍是 `127.0.0.1:8000`（那是另一套部署方式），
§7 已注明两者端口不同、别照抄；`iims-server serve` 的 CLI 默认值也仍是 8000（由 entrypoint 覆盖）。

### 13.7 验收数字订正：容器化冒烟是 **23 项**，不是 29 项

计划多处写"同 29 项断言"，实测 `scripts/smoke_docker.py` 输出 **23 项通过 / 0 失败**——
它与 `scripts/smoke_server.py`（29 项）**不是同一套断言**（少了导入配置包等容器化场景不涉及的项）。
以实际数字为准；若要把两边对齐，属后续增量（本计划不再改断言集）。

### 13.8 本轮实测验收结果（全部真实输出）

| 验收项 | 命令 | 结果 |
| --- | --- | --- |
| 镜像构建 | `docker build -t iims-server:dev .` | 成功 |
| 镜像体积（§3 要求 < 300 MB） | `docker images` | **296 MB** |
| 容器内版本 | `docker run --rm --entrypoint python iims-server:dev -m iims_server --version` | `iims-server 0.4.0`（**偏差**：镜像里没有 `.git`/`_buildinfo.py`，第 4 段 buildid 为 0 时 `version_string()` 只渲染 3 段；计划 §3 写的 `x.x.x.buildid` 需 stamp 进镜像才能满足） |
| 起服 | `IIMS_ADMIN_PASSWORD='RootSecret123' IIMS_ADMIN_USERNAME='root' docker compose up -d` | `Up (healthy)` |
| 探针 | `curl -s 127.0.0.1:8642/healthz` / `/readyz` | `ok` / `ok` |
| 自检 | `docker compose exec iims python -m iims_server doctor` | 「结果：全部通过」 |
| 容器侧无 nginx（§4.3） | `docker compose exec iims which nginx` | 空输出 |
| 容器内监听 | socket 连 `127.0.0.1:8642` | 通 |
| **容器化冒烟** | `.venv311/bin/python scripts/smoke_docker.py` | **23 项通过 / 0 失败 / 退出码 0** |
| 无口令重启 | `docker compose down && docker compose up -d` | `Up (healthy)`（13.4 的非空跑证明） |

### 13.9 有意不改（记下触发条件）

- **CI 工作流（步骤 7）未在本机验证**：`.github/workflows/server.yml` 已按 §11 写好，
  但 GitHub Actions 只能在远端跑（本机无 runner）。已做的只有静态检查（YAML 可解析、job/step 与 §11.3 契约对齐）。
  （原步骤 8 的 `wheel-cache.yml` 已于 2026-09-18 随离线 wheels 机制删除。）
- **公司 nginx 的透传**仍属运维侧契约（§4.3 已声明不在本步骤验收）。
- `serve` 子命令的 CLI 默认端口保持 8000（裸机契约），容器由 entrypoint 用 8642 覆盖。
