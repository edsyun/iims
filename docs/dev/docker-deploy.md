# IIMS 服务端 Docker 部署操作手册

> 把 IIMS 服务器版以 Docker 方式从源码到运行跑一遍的"复制粘贴即可"手册。
> 配套：[`AGENTS.md`](../../AGENTS.md)、[`docs/dev/server-ops.md`](server-ops.md) §7。v1.0 实施计划已归档至 `docs/_archive/v1.0/plans/`，不再作为现行部署依据。

## 1. 一次性准备

### 1.1 构建机能上网（默认访问公开 PyPI）

依赖由 builder 阶段在线安装（默认使用公开 PyPI，可用 `PYPI_INDEX_URL` 覆盖），
所以构建机必须能出去；装不动就是网络问题，不是镜像问题。

> 早先这里是"先 `pip download -d dist/wheels` 备本地 wheels，再用 `--find-links` 离线构建"，
> **该机制已移除**：那份目录 gitignore、别人 clone 不到，构建行为随机器而异；还要人工跟
> `pyproject.toml` 同步（实测漏过 `paramiko`，而 pip 找不到时**静默回退联网**，"离线"从未被
> 真正保证）。真正的离线诉求请交给 CI 缓存或内网 PyPI 镜像。

### 1.2 Docker 守护进程

```bash
docker --version          # 期望 Docker 29+，docker compose v2+
docker compose version
```

## 2. 构建镜像

> **本节是本地构建**：本地开发机为 **arm64**，必须显式 `-f Dockerfile-linuxarm64`；
> 根目录默认 `Dockerfile` 是给**远程 amd64** 构建 / 推仓库用的。两个文件只有基础镜像的
> `FROM` 行不同（arm: `python:3.14.2-slim-linuxarm64` / amd: `python:3.14.2-slim`），详见
> [`image-build-guide.md`](image-build-guide.md) §2.3。
>
> arm 底座若未取过，先打本地 tag：
> `docker tag swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/python:3.14.2-slim-linuxarm64 python:3.14.2-slim-linuxarm64`

```bash
cd /path/to/psp-iims

# 冷起（首次 / 改 Dockerfile / 改 pyproject.toml）：~3 min
docker build -t iims-server:dev -f Dockerfile-linuxarm64 .

# 温起（只改源码）：~0.4s 命中全部缓存
docker build -t iims-server:dev -f Dockerfile-linuxarm64 .

# 看体积（目标 < 300 MB）
docker images iims-server:dev --format "table {{.Repository}}:{{.Tag}}\t{{.Size}}"
```

远程（amd64）构建 / 推仓库改用 `./scripts/build_and_push.sh <TAG>`，它内部固定走 `Dockerfile`。

**预期输出**（2026-09 实测）：
```
REPOSITORY:TAG    SIZE
iims-server:dev   286MB
```

## 3. 启动容器

```bash
# 首次：自动 init + 建超管（IIMS_ADMIN_PASSWORD 必传，否则 init 报"未提供管理员密码"）
IIMS_ADMIN_PASSWORD='YourStrongPass' IIMS_ADMIN_USERNAME='root' \
  docker compose up -d

# 之后：不用传口令（库里已有用户）
docker compose up -d
```

**关键环境变量**（完整见 [`docker-compose.yml`](../../docker-compose.yml)）：

| 变量 | 作用 | 默认 |
| --- | --- | --- |
| `IIMS_IMAGE_REPOSITORY` | 完整镜像仓库路径；生产环境必须设置 | `local/iims` |
| `IIMS_VERSION` | 镜像 tag | `2.0.0` |
| `IIMS_ADMIN_PASSWORD` | 首次启动建超管的口令（**只在库里还没有用户时用**，之后可不设） | — |
| `IIMS_ADMIN_USERNAME` | 首个超管用户名 | `admin` |
| `IIMS_AUTO_INIT` | `1` = 首次启动自动 init；之后改 `0` 避免每次重启重跑 | `1` |
| `IIMS_COOKIE_SECURE` | 本机回环 HTTP 显式设 `"0"`，生产 HTTPS 保留默认 | `"1"` |
| `IIMS_TRUSTED_PROXY_IPS` | 应用实际看到的 nginx 对端 IP。容器桥接部署需核实 | `127.0.0.1,::1` |
| `IIMS_DATA_DIR` | 数据目录 | `/var/lib/iims` |
| `IIMS_SECRET_KEY_PATH` | 密钥文件路径 | `/etc/iims/secret.key` |
| `TZ` | 时区 | `Asia/Shanghai` |

**两个独立的持久化目录**：启动前从 `.env.example` 设置宿主目录，并确认容器 UID/GID `10001:10001` 可写。
仅 `/tmp` 使用 `tmpfs`。运行 `docker compose config --quiet` 校验后再启动。

| Volume | 容器内路径 | 内容 |
| --- | --- | --- |
| `IIMS_DATA_HOST_DIR` | `/var/lib/iims` | `iims.db` + `reports/` + `imports/` + `backups/` |
| `IIMS_SECRET_HOST_DIR` | `/etc/iims` | `secret.key`（加密密钥，**与数据分卷**，防"拷走数据就能解密"） |

**端口**：`127.0.0.1:8642:8642`（**只绑宿主回环**——必须经公司 nginx 同机反代）。

## 4. 验收

> 验收以本节探针与 [`docs/dev/v1.1-incremental-acceptance-checklist.md`](v1.1-incremental-acceptance-checklist.md) 为准；v1.0 验收清单已归档至 `docs/_archive/v1.0/acceptance/`。

```bash
# 4.1 探针
curl -s http://127.0.0.1:8642/healthz     # 期望: ok
curl -s http://127.0.0.1:8642/readyz      # 期望: ok

# 4.2 容器内自检（8 项全过）
docker compose exec iims python -m iims_server doctor
# 期望: 全部通过

# 4.3 容器化冒烟（23 项 HTTP 集成测试）
.venv311/bin/python scripts/smoke_docker.py
# 期望: 23 项通过，0 项失败

# 4.4 端到端业务流
# 登录 → 创建项目 → 主机监控入口 → 新增主机 → 详情页 → 采集页 → 报告导出
.venv311/bin/python -c "
import requests, re, time
s = requests.Session(); s.trust_env = False
B = 'http://127.0.0.1:8642'
r = s.get(f'{B}/login')
tok = re.search(r'name=\"csrf_token\" value=\"([^\"]+)\"', r.text).group(1)
s.post(f'{B}/login', data={'username':'root','password':'YourStrongPass','csrf_token':tok,'next':'/'}, allow_redirects=False)
print('登录 303 ✓')

# 创建项目
r = s.get(f'{B}/projects'); tok = re.search(r'name=\"csrf_token\" value=\"([^\"]+)\"', r.text).group(1)
n = f'测试-{int(time.time())}'
r = s.post(f'{B}/projects', data={'csrf_token':tok,'name':n,'customer':'','note':'','slug':''}, allow_redirects=False)
assert r.status_code == 303
r = s.get(f'{B}/projects'); slug = re.search(rf'/projects/(p-[\w-]+)\">{re.escape(n)}</a>', r.text).group(1)
print(f'项目 {slug} ✓')

# 主机监控
r = s.get(f'{B}/projects/{slug}/monitoring')
assert r.status_code == 200 and 'SSH 凭据' in r.text
print('主机监控列表 ✓')

# 新增主机
r = s.get(f'{B}/projects/{slug}/monitoring/hosts/new'); tok = re.search(r'name=\"csrf_token\" value=\"([^\"]+)\"', r.text).group(1)
r = s.post(f'{B}/projects/{slug}/monitoring/hosts', data={'csrf_token':tok,'ip':'192.0.2.1','type':'应用服务器','environment':'腾讯云','notes':''}, allow_redirects=False)
assert r.status_code == 303
print('新增主机 ✓')

# 详情 / 采集 / 报告
assert s.get(f'{B}/projects/{slug}/monitoring/hosts/192.0.2.1').status_code == 200
assert s.get(f'{B}/projects/{slug}/monitoring/collect').status_code == 200
r = s.get(f'{B}/projects/{slug}/monitoring/report')
assert r.status_code == 200 and len(r.text) > 1000
print('详情/采集/报告 ✓')
"

# 4.5 单元测试
.venv311/bin/python -m pytest -q
# 期望: 0 failed / 0 error（条数随提交增长，别把某个数字写死当判据；
#       写这份文档时是 1746 passed）
```

## 5. 日常运维

### 5.1 查看状态

```bash
docker compose ps                    # 容器状态（应 healthy）
docker compose logs -f iims          # 实时日志
docker compose top iims              # 进程列表
```

### 5.2 重启

```bash
# 不传口令：库里已有用户，init 自动跳过
docker compose restart iims

# 或先停后起
docker compose down
docker compose up -d
```

### 5.3 备份

```bash
# 数据（一致性快照，VACUUM INTO）
docker compose exec iims python -c "
import sqlite3, os
d = '/var/lib/iims/backups/' + __import__('datetime').date.today().isoformat()
os.makedirs(d, exist_ok=True)
sqlite3.connect('/var/lib/iims/iims.db').execute(f'VACUUM INTO \"{d}/iims.db\"')
print('备份成功：' + d + '/iims.db')
"

# 密钥（与数据卷分开；数据+密钥**成对备份**）
docker compose exec iims cat /etc/iims/secret.key > ./backups/secret.key
chmod 600 ./backups/secret.key

# 密钥指纹（核对备份里那把是不是同一把）
docker compose exec iims python -c "
from iims_server import paths
from iims.core import secrets as s
print('密钥指纹：' + s.key_fingerprint(s.load_key(paths.secret_key_file())))
"
```

### 5.4 升级

```bash
# 1) 拉新镜像（CI 推送到仓库后）
docker compose pull iims

# 2) 跑迁移（库版本升级时）
docker compose run --rm --no-deps --entrypoint python iims -m iims_server migrate

# 3) 重启
docker compose up -d
```

### 5.5 收摊

```bash
docker compose down                  # 停服 + 删容器（保留卷）
docker compose down -v               # ⚠️ 删卷（清掉 iims.db + secret.key，密文永久不可解）
```

## 6. 故障排查

| 现象 | 排查 | 修法 |
| --- | --- | --- |
| `docker compose up -d` 之后容器一直重启 | `docker compose logs iims --tail 50` | 常见：`KeyMissingError`（secret 卷被清空）、`schema too new`（库版本比程序新） |
| `/healthz` 200 但 `/readyz` 503 | `docker compose exec iims python -m iims_server doctor` | 看哪项 ✗：数据目录不可写 / 密钥权限不是 0600 / 库 schema 落后 |
| 登录后 303 回 `/login` | `docker compose exec iims grep IIMS_COOKIE_SECURE /proc/1/environ` | 内网 HTTP 必须设 `IIMS_COOKIE_SECURE=0` |
| 端口冲突 | `ss -tlnp | grep ':8642'` 或 `lsof -i :8642` | 改 `compose.yml` 的 `ports:` 前半段（**不要**改后半段，那是容器内端口） |
| `pip install` 失败：超时 | `docker build` 时仍走外网 | 构建机需能访问 PyPI，或用 `--build-arg PYPI_INDEX_URL=...` 指向企业镜像；`Dockerfile` 已带重试与超时 |
| 镜像 > 300 MB | `docker history iims-server:dev --no-trunc` | 当前 286 MB 已合规；超过即触发优化策略见 §7.8.4 |

## 7. 反代契约（公司 nginx 同机部署）

容器**只** listen 回环 `127.0.0.1:8642`；必须由公司 nginx 在同台宿主反代进入。
**最小配置片段**（与 `docs/dev/server-ops.md` §7.4 同源）：

```nginx
server {
    listen 443 ssl;
    server_name iims.example.com;

    ssl_certificate     /etc/nginx/certs/iims.example.com.crt;
    ssl_certificate_key /etc/nginx/certs/iims.example.com.key;

    # 必须 > project_bundle.MAX_FILE_BYTES（20 MB），20 MB 的合法包才不会先一步 413
    client_max_body_size 24m;

    location / {
        proxy_pass http://127.0.0.1:8642;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        # 追加而非覆盖：client_ip() 取最右那条非空（nginx 是追加，最左是客户端伪造的）
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_read_timeout 60s;
    }
}
```

**硬约束**：
- nginx **必须与 iims 同机**（否则 `client_ip()` 退回直连地址，审计拿不到真实客户端）
- nginx **不要**做 `X-Forwarded-For` 覆盖（`$remote_addr` 替换式赋值）——必须用 `$proxy_add_x_forwarded_for` 追加
- iims 容器**不要**挂证书 / **不要**配 nginx

## 8. 关键设计决策（追溯）

| 决策 | 来源 | 为什么 |
| --- | --- | --- |
| 单 service（无 nginx sidecar） | `docs/_archive/v1.0/plans/2026-09-16-docker-deployment-plan.md` §1.3 | 公司已有 nginx；sidecar 重复建设 |
| 多阶段构建 | `Dockerfile` 第 37、79 行 | 构建期产物不进最终镜像（实测 361MB → 286MB）；`pip` / `setuptools` **仍来自基础镜像**，没被删掉 |
| 双独立 volume | `docker-compose.yml` + `server-ops.md` §1 | 拷走数据无法解密；密钥与数据两条独立边界 |
| 端口 8642 | `server-ops.md` §7.3 | 2026-09-16 用户决议；宿主 8000 被占用 |
| 单 worker | `iims_server/cli.py` `serve` 子命令 | SQLite 单写者 + S4 进程内调度器 |
| 容器侧无 `sqlite3` CLI | 多阶段 + slim | 用 Python `sqlite3` module 替代；少 1 MB 镜像 + 减少攻击面 |
| `IIMS_COOKIE_SECURE=0` | `docker-compose.yml` | 内网 HTTP；否则 Secure cookie 不回传 |
| 数据 + 密钥指纹 | `iims-server doctor` | 备份必须成对；指纹核对密钥一致性 |

## 9. 一次性恢复（数据恢复示例）

```bash
# 1) 停服
docker compose down

# 2) 把备份拷回卷（Docker volume 是 mount bind；最直接是用临时容器）
docker volume create --name iims-data-restore
docker run --rm \
    -v iims-data-restore:/target \
    -v /path/to/backup:/backup:ro \
    alpine sh -c "cp /backup/iims.db /target/iims.db && \
                  cp /backup/reports /target/ -r 2>/dev/null || true"

# 3) 替换生产卷
docker compose down -v          # ⚠️ 删生产卷（数据没了才能换）
docker volume rm psp-iims_iims-data
# 用 cp 把 iims-data-restore 复制到 psp-iims_iims-data（最简的方式）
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
docker compose exec iims python -c "
from iims_server import paths
from iims.core import secrets as s
print('密钥指纹：' + s.key_fingerprint(s.load_key(paths.secret_key_file())))
"
# 期望：指纹与备份时输出一致；doctor 全部通过
```
