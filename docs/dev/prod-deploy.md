# IIMS 服务端生产部署手册

> 本手册面向**生产环境部署**，基于 release workflow 已完成 Docker 镜像构建的场景。
> 从"拿到镜像"到"服务上线"的完整步骤，复制粘贴即可执行。

---

## 1. 发布包内容

从 release workflow 或镜像仓库获取以下文件：

| 文件 | 说明 |
| --- | --- |
| `Dockerfile` | 多阶段构建定义（builder → runtime） |
| `docker-compose.yml` | Docker Compose 编排配置 |
| `docker-entrypoint.sh` | 容器启动脚本（init + serve） |
| `pyproject.toml` | 项目元数据与依赖声明 |
| `iims_server/` | 服务端（FastAPI + SQLite + 模板） |

**压缩包命名规范**：`iims-server-{版本号}.tar.gz`（如 `iims-server-2.0.0.tar.gz`）

---

## 2. 前置条件

### 2.1 服务器要求

| 项目 | 最低要求 | 推荐 |
| --- | --- | --- |
| OS | Debian 12 / Ubuntu 22.04 | 同上 |
| Docker | 29+ | 最新稳定版 |
| docker compose | v2+ | 最新稳定版 |
| 磁盘 | 5 GB 可用空间 | 20 GB+（报告累积） |
| 内存 | 1 GB | 2 GB+ |
| 网络 | 能访问公开 PyPI 或配置的企业镜像（仅构建时） | — |

### 2.2 网络要求

- **容器端口**：`8642`（已确认宿主端口未被占用）
- **反代**：公司公网 nginx 必须与 IIMS **同机部署**，通过 `127.0.0.1:8642` 反代进入
- **HTTPS**：由公司 nginx 统一终止，IIMS 容器不挂证书

### 2.3 准备目录结构

```bash
# 在目标服务器上创建以下目录
sudo mkdir -p /etc/iims          # 密钥目录（0700）
sudo mkdir -p /var/lib/iims      # 数据目录（0755）
sudo chown -R $USER:$USER /etc/iims /var/lib/iims
```

---

## 3. 部署步骤

### 3.1 上传发布包到服务器

```bash
# 从构建机上传到目标服务器（替换实际路径）
scp iims-server-2.0.0.tar.gz user@server:/tmp/

# 登录服务器后解压
cd /opt
sudo mkdir -p iims
sudo tar xzf /tmp/iims-server-2.0.0.tar.gz -C /opt/iims/
sudo chown -R $USER:$USER /opt/iims
```

### 3.2 配置环境变量

在项目目录（`/opt/iims/`）下创建 `.env` 文件：

```bash
# 首次启动必须设置（已有用户后可不传）
IIMS_ADMIN_PASSWORD='你的强密码'
IIMS_ADMIN_USERNAME='admin'

# 首次启动自动 init（已有用户后改为 0）
IIMS_AUTO_INIT=1

# 其他可选配置（默认值已写在 compose 中，一般无需修改）
# IIMS_DATA_DIR=/var/lib/iims
# IIMS_SECRET_KEY_PATH=/etc/iims/secret.key
# IIMS_COOKIE_SECURE=0   # 内网 HTTP 必须设 0
# IIMS_CONTEXT_PATH=/iims  # 应用 context path（留空 = 根路径 /）
```

> **安全提醒**：`.env` 文件已加入 `.gitignore`，**切勿提交到版本库**。

### 3.3 启动服务

```bash
cd /opt/iims

# 首次启动（自动初始化 + 建超管）
docker compose up -d

# 查看容器状态（应 healthy）
docker compose ps

# 跟踪日志
docker compose logs -f iims
```

### 3.4 验证部署

```bash
# 健康检查：**两个探针都在根路径**，不跟 IIMS_CONTEXT_PATH 走
# （它们是给容器 healthcheck / 编排直连回环用的，不经 nginx 暴露）
curl -s http://127.0.0.1:8642/healthz    # 期望: ok
curl -s http://127.0.0.1:8642/readyz     # 期望: ok

# 容器内自检（8 项全过）
docker compose exec iims python -m iims_server doctor

# 查看密钥指纹（用于后续备份核对）
docker compose exec iims python -c "
from iims_server import paths
from iims.core import secrets as s
print('密钥指纹：' + s.key_fingerprint(s.load_key(paths.secret_key_file())))
"
```

---

## 4. nginx 反代配置

公司公网 nginx 必须与 IIMS **同机部署**。以下为最小配置片段：

```nginx
server {
    listen 443 ssl;
    server_name iims.example.com;

    ssl_certificate     /etc/nginx/certs/iims.example.com.crt;
    ssl_certificate_key /etc/nginx/certs/iims.example.com.key;

    # 必须 > project_bundle.MAX_FILE_BYTES（20 MB）
    client_max_body_size 24m;

    location /iims {
        # ⚠️ **不能**带尾部斜杠写成 `proxy_pass http://127.0.0.1:8642/;`：那种写法会把匹配到的
        # `/iims` 替换成 `/`，而上游应用的 context path 本身就是 `/iims`（`IIMS_CONTEXT_PATH`），
        # 前缀被剥掉后 `/iims/login` 到上游变成 `/login`，直接 404。必须原样透传。
        proxy_pass http://127.0.0.1:8642;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        # 追加而非覆盖：client_ip() 取最右非空
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_read_timeout 60s;
    }
}
```

**关键契约**：

部署登录 IP 限流前，将应用实际看到的 nginx 对端加入 `IIMS_TRUSTED_PROXY_IPS`，然后从不同来源核对登录审计。不同来源若共享代理的限流额度，先检查容器桥接后的对端地址。

| 规则 | 原因 |
| --- | --- |
| nginx 必须与 iims **同机** | 应用只解析来自 `IIMS_TRUSTED_PROXY_IPS` 中对端的转发头 |
| 使用 `$proxy_add_x_forwarded_for` | 覆盖式赋值会丢失真实客户端 IP |
| `client_max_body_size 24m` | 合法配置包最大 20 MB，nginx 需留余量 |
| 容器不挂证书 / 不配 nginx | HTTPS 终止在公司公网 nginx |
| `location` 的前缀与 `IIMS_CONTEXT_PATH` **必须一致** | 应用自己就带前缀（`/iims/login`）；反向代理再剥一次就直接 404 |
| `proxy_pass` **不带**尾部斜杠 | 带斜杠 = nginx 替换掉 `/iims` 前缀，等于把应用的前缀剥掉 |

---

## 5. 日常运维

### 5.1 常用命令

```bash
# 查看状态
docker compose ps                    # 容器状态（应 healthy）
docker compose logs -f iims          # 实时日志
docker compose top iims              # 进程列表

# 重启（不传口令：库里已有用户，init 自动跳过）
docker compose restart iims

# 进入容器调试
docker compose exec iims bash
docker compose exec iims python -m iims_server doctor
```

### 5.2 备份（必须成对：数据 + 密钥）

> **绝不能直接 `cp iims.db`**：WAL 模式下已提交的数据可能还在 `-wal` 里，
> `cp` 主库文件会丢数据。正确做法是 SQLite 的 `VACUUM INTO`。
>
> ⚠️ **`VACUUM INTO` 的目标路径是容器内路径，不是宿主机路径**：`docker compose exec` 里的
> Python 看到的是容器文件系统，宿主机的 `$BACKUP_DIR`（如 `/backup/iims/...`、`/tmp/iims-backup-...`）
> 在容器里根本不存在 → 直接失败（`unable to open database file`）。所以必须**两步**：
> 先在容器内快照到 `/tmp`，再 `docker compose cp` 拷到宿主机。
> 早先文档把宿主机路径直接写进 `VACUUM INTO`，导致「备份目录里只有 reports 和 secret.key、
> 没有 iims.db」的静默半备份（2026-11-06 v1.1.3 本地构建时真实发生）。

```bash
# 创建备份目录（宿主机）
BACKUP_DIR="/backup/iims/$(date +%Y-%m-%d)"
mkdir -p "$BACKUP_DIR"

# 数据备份第 1 步：容器内 VACUUM INTO 一致性快照（目标是容器内 /tmp）
docker compose exec iims python -c "
import sqlite3
sqlite3.connect('/var/lib/iims/iims.db').execute('VACUUM INTO \"/tmp/iims-snapshot.db\"')
print('容器内快照完成：/tmp/iims-snapshot.db')
"

# 数据备份第 2 步：拷回宿主机备份目录，并清掉容器内临时文件
docker compose cp iims:/tmp/iims-snapshot.db "$BACKUP_DIR/iims.db"
docker compose exec iims rm -f /tmp/iims-snapshot.db
ls -l "$BACKUP_DIR/iims.db"          # 必须看到非 0 字节，否则备份没成功

# 复制报告目录
docker compose cp iims:/var/lib/iims/reports "$BACKUP_DIR/"

# 密钥备份（与数据卷分开）
docker compose exec iims cat /etc/iims/secret.key > "$BACKUP_DIR/secret.key"
chmod 600 "$BACKUP_DIR/secret.key"

# 打印密钥指纹（核对备份一致性）
docker compose exec iims python -c "
from iims_server import paths
from iims.core import secrets as s
print('密钥指纹：' + s.key_fingerprint(s.load_key(paths.secret_key_file())))
"
```

> **本地开发（bind mount）捷径**：`docker-compose.yml` 默认把
> `${IIMS_DATA_HOST_DIR:-…}` 挂到 `/var/lib/iims`；本机 `.env` 里是 `./.devdata/data`。
> 这种情况下可以直接快照到挂载目录，文件立刻出现在宿主机：
> `docker compose exec iims python -c "import sqlite3; sqlite3.connect('/var/lib/iims/iims.db').execute('VACUUM INTO \"/var/lib/iims/backup-$(date +%Y%m%d-%H%M%S).db\"')"`。
> **生产用命名卷或独立数据盘时不要这样干**（快照会混进数据目录、被下次备份再拷一遍），
> 一律走上面的两步法。

### 5.3 升级

完整流程（路线选择 / 更新前备份 / 迁移 / 验证 / 回滚）见
[`prod-release-update.md`](prod-release-update.md)（生产环境发布更新手册）。
两条最容易踩错的先记住：

- 镜像 tag 由 `.env` 的 `IIMS_VERSION` 决定，升级必须显式 bump——否则新构建顶着旧 tag
  把旧镜像覆盖掉，回滚没凭据；
- **不要**用 `docker compose run --rm iims python -m iims_server migrate` 跑迁移——容器
  `ENTRYPOINT`（`docker-entrypoint.sh`）会忽略传入参数、写死把服务起起来，那条命令
  实际效果是前台起第二个服务、永不退出。正确写法是显式覆盖 entrypoint：
  `docker compose run --rm --entrypoint python iims -m iims_server migrate`（原因见
  prod-release-update.md §4.3）。

### 5.4 收摊（彻底移除）

```bash
cd /opt/iims
docker compose down                  # 停服 + 删容器（保留卷）
docker compose down -v               # ⚠️ 删卷（清掉 iims.db + secret.key，密文永久不可解）
```

---

## 6. 故障排查

| 现象 | 排查命令 | 修法 |
| --- | --- | --- |
| 容器一直重启 | `docker compose logs iims --tail 50` | 常见：`KeyMissingError`（secret 卷被清空）、`schema too new` |
| `/healthz` 200 但 `/readyz` 503 | `docker compose exec iims python -m iims_server doctor` | 看哪项 ✗：目录不可写 / 密钥权限不是 0600 / 库 schema 落后 |
| 登录后 303 回 `/login` | `docker compose exec iims grep IIMS_COOKIE_SECURE /proc/1/environ` | 内网 HTTP 必须设 `IIMS_COOKIE_SECURE=0` |
| 端口冲突 | `ss -tlnp \| grep ':8642'` | 改 `compose.yml` 的 `ports:` 前半段（**不要**改后半段） |
| 配置包上传失败 413 | 检查 nginx `client_max_body_size` | 必须 ≥ 24m（合法包最大 20 MB） |

---

## 7. 关键设计决策

| 决策 | 说明 |
| --- | --- |
| 单 service（无 nginx sidecar） | 公司已有 nginx，sidecar 重复建设 |
| 双独立 volume | `iims-data`（数据库 + 报告）与 `iims-secret`（密钥，0600）——拷走数据无法解密 |
| 端口 8642 | 宿主 8000 被占用，容器化与裸机统一默认 8642 |
| 单 worker | SQLite 单写者 + 进程内调度器，多 worker 会重复触发定时任务 |
| `IIMS_COOKIE_SECURE=0` | 内网 HTTP 场景，否则 Secure cookie 不回传 |
| 数据 + 密钥分卷 | 密钥不在数据目录里，防"拷走数据就能解密" |

---

## 8. 附录：环境变量速查表

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `IIMS_IMAGE_REPOSITORY` | `local/iims` | 完整镜像仓库路径；生产环境必须在 `.env` 中设置 |
| `IIMS_VERSION` | `2.0.0` | `docker-compose.yml` 中镜像 tag，格式 `${IIMS_VERSION:-2.0.0}`；升级时改 `.env` 或命令行 `IIMS_VERSION=x.y.z docker compose up -d` 拉新镜像 |
| `IIMS_ADMIN_PASSWORD` | — | 首次启动建超管的口令（**只在库里还没有用户时用**） |
| `IIMS_ADMIN_USERNAME` | `admin` | 首个超管用户名 |
| `IIMS_AUTO_INIT` | `1` | `1` = 首次启动自动 init；之后改 `0` 避免每次重启重跑 |
| `IIMS_COOKIE_SECURE` | `"0"`（compose 已设） | 内网 HTTP 必须设 `0`，否则浏览器不传 Secure cookie |
| `IIMS_DATA_DIR` | `/var/lib/iims` | 数据目录（db + 报告） |
| `IIMS_SECRET_KEY_PATH` | `/etc/iims/secret.key` | 密钥文件路径 |
| `IIMS_CONTEXT_PATH` | ``（空 = 根路径）` | 应用 context path，设为 `/iims` 后所有路由前缀、静态文件挂载点自动加上 `/iims` |
| `TZ` | `Asia/Shanghai` | 容器时区 |

> **镜像 tag 与源码版本的关系**：应用版本号唯一来源是 `iims_server/__init__.py` 的 `__version__`
> （`AGENTS.md` §2 第 7 条），`/about`、`/site` 徽标、报告页脚、配置包信封与打包产物都从它派生。
> `IIMS_VERSION` 只是**镜像 tag**，随发版一起 bump，不是第二处版本来源。升级前先确认
> release workflow 已产出对应 tag 的镜像；镜像尚未产出时，在 `.env` 里显式写
> `IIMS_VERSION=<已发布的 tag>`，否则 `docker compose up -d` 会去拉一个不存在的镜像。

---

## 9. 附录：数据恢复（一次性恢复示例）

```bash
# 1) 停服
docker compose down

# 2) 把备份拷回卷（用临时容器）
docker volume create --name iims-data-restore
docker run --rm \
    -v iims-data-restore:/target \
    -v /path/to/backup:/backup:ro \
    alpine sh -c "cp /backup/iims.db /target/iims.db && \
                  cp /backup/reports /target/ -r 2>/dev/null || true"

# 3) 替换生产卷
docker compose down -v          # ⚠️ 删生产卷（数据没了才能换）
docker volume rm psp-iims_iims-data
docker run --rm \
    -v psp-iims_iims-data:/target \
    -v iims-data-restore:/from:ro \
    alpine sh -c "cp -a /from/. /target/"

# 4) 密钥恢复（独立操作）
docker run --rm \
    -v psp-iims_iims-secret:/target \
    -v /path/to/backup:/backup:ro \
    alpine sh -c "cp /backup/secret.key /target/ && chmod 600 /target/secret.key"

# 5) 重启并验证
docker compose up -d
docker compose exec iims python -m iims_server doctor
# 期望：doctor 全部通过，密钥指纹与备份时输出一致
```
