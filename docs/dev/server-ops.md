# 服务端运维要点（v1.0）

> 本文是 [`AGENTS.md`](../../AGENTS.md) 的子文档。S1 只覆盖"目录布局 + 密钥 + 备份"等
> **必须提前说清**的事；`install.sh` / systemd / nginx 的完整落地在 S6 补齐。
>
> **范围如实说明**：S1/S2 覆盖身份与权限（登录 / 用户管理 / 项目授权 / 审计 / 项目级隔离）
> 以及 Web 上的**项目 / 检查项配置与配置包导入**，**Web 上还不能跑巡检**——巡检执行与报告是 S3。
> 别把本文当成"装完就能巡检"。分层与模块清单见 [architecture.md](architecture.md)、硬性边界见 AGENTS.md §2，测试与冒烟分工见 [testing.md](testing.md) §7。

## 1. 目录布局

| 路径 | 内容 | 环境变量 |
| --- | --- | --- |
| `/var/lib/iims/` | `iims.db`（WAL 模式下还有 `iims.db-wal` / `iims.db-shm`）与 `reports/` | `IIMS_DATA_DIR` |
| `/var/lib/iims/backups/<时间戳>/<slug>.json` | **配置包导入（覆盖/合并）前的行快照**：每项目一份，`bundle_import._backup_projects()` 写；快照里**只有密文列**，没有明文口令 / webhook | `IIMS_DATA_DIR` |
| `/var/lib/iims/imports/` | **配置包上传件的临时目录**（`routes_bundle.uploads_dir()`）：`<token>.iims.json`（上传原件）、`<token>.preview.json`（预览展示件）、`<token>.lock`（apply 互斥锁，`0600` 空文件）。新上传开始时会清掉 **1 小时**（`UPLOAD_TTL_SECONDS`）前的残留；apply 成功后本次三件即删 | `IIMS_DATA_DIR` |
| `/etc/iims/secret.key` | 敏感字段加密密钥（`0600`） | `IIMS_SECRET_KEY_PATH` |

- 两个变量都由 `iims_server/paths.py` 在**调用时**读取（AGENTS.md §2 第 5 条），
  所以测试与冒烟可以整体重定向到临时目录。
- **密钥刻意不在数据目录里**：这样"拷走数据目录"或"恢复一份数据备份"都拿不到密钥——
  数据与密钥是两条独立边界，丢一边不至于泄漏密文里的数据库密码与飞书 webhook。
- 目录与文件的权限由部署层保证（systemd `UMask=0077`，S6）；应用侧只保证
  `secret.key` 由 `os.open(..., 0o600)` 创建。
- **密文已落库**：检查项口令在 `db_instance.password_enc`、项目飞书 webhook 在
  `project.feishu_webhook_enc`（均为 `v1.<base64url>` 信封，AAD 里的项目身份是 **slug**）。
  所以备份必须连 `secret.key` 一起（见 §2）。**轮换密钥的工具 `rekey` / `reset-secrets`
  仍在 S6**——现在没有"换一把密钥并把旧密文重加密"的命令，别手改库里的密文列。

## 2. 密钥与备份（备份必须成对）

**绝不能直接 `cp iims.db`**：WAL 模式下已提交的数据可能还在 `-wal` 里，`cp` 主库文件会丢数据
（实测：写完未 checkpoint 时 `cp` 出来的副本打开报 `no such table`）。正确做法是 SQLite 的
一致性快照 `VACUUM INTO`：

```bash
# S6 会有：iims-server backup --to /backup/iims/<日期>   ← 该子命令目前**不存在**（S1 未实现）
# S1 先手动三步（先建目录；VACUUM INTO 要求目标文件不存在）：
mkdir -p /backup/iims/2026-09-14
sqlite3 /var/lib/iims/iims.db "VACUUM INTO '/backup/iims/2026-09-14/iims.db'"
cp -a /var/lib/iims/reports  /backup/iims/2026-09-14/
cp -a /etc/iims/secret.key   /backup/iims/2026-09-14/
```

- **缺密钥 = 库里已加密的敏感字段全部不可解**（AES-256-GCM，没有后门；S2 起落库的
  数据库密码与飞书 webhook 都靠它）。所以备份必须**成对**：数据 + 密钥。
- `iims-server doctor` 会打印**密钥指纹**（形如
  `[✓] 密钥可读：/etc/iims/secret.key（指纹 <16 位十六进制>）`），用它核对
  "备份里那把密钥是不是这一把"——指纹不同就别覆盖恢复。
- 恢复是逆过程：停服 → 把 `VACUUM INTO` 出的 `iims.db` 放回 `IIMS_DATA_DIR`、`secret.key`
  放回 `IIMS_SECRET_KEY_PATH` → `iims-server migrate` → `iims-server doctor`。

## 3. 口令规则

管理员初始密码只从环境变量 `IIMS_ADMIN_PASSWORD` 或**终端交互**读取，
**不接受命令行参数**——`ps` 里本机所有用户都看得到 argv。
这条与配置包口令（AGENTS.md §2 第 6 条）是同一条理由。

```bash
IIMS_ADMIN_PASSWORD='…' iims-server init        # 非交互（脚本 / 流水线）
iims-server init                                # 终端里会 getpass 提示两次
iims-server init-admin --password '…'           # ✗ 会被 argparse 拒绝（退出码 2）
```

## 4. 日常命令

```bash
iims-server init            # 初始化数据目录 / 库 / 密钥，并在库里还没有用户时建首个超管
iims-server init-admin      # 只建首个超管；**仅当库里还没有用户时可用**（已有用户 → 退出码 1）
iims-server migrate         # 升级 schema；库版本比程序新时按降级保护**拒绝**（退出码 1）
iims-server doctor          # 自检：Python(3.11) / 依赖 / 目录 / 库 schema / 密钥 / 时区
iims-server serve           # 起 uvicorn（单 worker；--host / --port / --log-level）
```

- 退出码：`0` 成功 / `1` 环境或自检未通过 / `2` 用法错误（S6 的 `install.sh` 会拿它当门禁）。
- `init-admin` 绕过所有权限检查，所以"**仅当用户表为空**"是它的安全属性：
  一旦库里已有任何用户就必须拒绝，免得被用来偷偷种一个超管。
- **起服**：`iims-server serve`（`--host` / `--port` / `--log-level`；`--workers` 只接受 `1`，
  >1 由 argparse 直接拒绝，见 §6）。systemd 单元 / `install.sh` 仍属 S6，尚未提供。
  端到端验证过的起服方式是冒烟脚本：`.venv311/bin/python scripts/smoke_server.py`
  （真 uvicorn + 真 HTTP，全程临时目录）。`iims_server/smoke_app.py` 是**冒烟专用**入口
  （`cookie_secure=False`，且要求 `IIMS_SMOKE=1` 才允许导入），**不要**拿它当生产入口。

## 5. nginx 反代契约（S6 落地，先记下）

- 443 + 内网证书；`/static/` 由 nginx **直发**；反代 `127.0.0.1:8000`——
  **uvicorn 不直接对外**。
- 透传真实客户端 IP：`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`
  应用侧 `client_ip()` **取最右那条非空条目**：nginx 是**追加**，最左那条是客户端自己写的、
  可以伪造；最右那条才是我们自己的 nginx 加上的。
- 应用**只信任来自回环对端（`127.0.0.1` / `::1`）的 `X-Forwarded-For`**；对端不是回环就退回
  直连地址。因此 nginx 必须与 uvicorn 同机、且 uvicorn 只监听回环。
- `client_max_body_size 24m`——**刻意大于** `project_bundle.MAX_FILE_BYTES`（20 MB）：
  multipart 信封与其它字段还有开销，卡在 20m 会让"刚好 20 MB 的合法包"被 nginx 先一步
  以 413 拒掉，而不是应用层那句可操作的中文提示。

## 6. 单 worker（硬约束）

uvicorn **只能单 worker**，因为：

- 调度器是**进程内**的（S4 落地），多 worker 会让定时任务**重复触发**；
- SQLite 是单写者，多进程写只会互相锁。

因此配置里不要出现 `--workers N`（N>1）或 `WEB_CONCURRENCY>1`。

## 7. Docker 化部署（v1.0 S6 起）

> 容器化部署以 Docker Compose **单 service** 形式交付，由**公司公网 nginx** 反代进入。
> 完整计划见 [`docs/2026-09-16-docker-deployment-plan.md`](../2026-09-16-docker-deployment-plan.md)。

### 7.1 卷与目录布局

| 卷 | 容器内路径 | 挂载点语义 |
| --- | --- | --- |
| `iims-data` | `/var/lib/iims` | `iims.db` + `reports/`（`VACUUM INTO` 热备份目标） |
| `iims-secret` | `/etc/iims` | `secret.key`（`0600`，**不在数据目录里**） |

- **不要把 secret 卷挂到 `/var/lib/iims/` 下**——一旦挂错就违背 §6.2，且没有回头路。
- compose 显式给两个 volume 名（`iims-data`、`iims-secret`），不用 `bind mount` 到宿主具体路径。

### 7.2 环境变量

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `IIMS_DATA_DIR` | `/var/lib/iims` | 数据目录（db + 报告） |
| `IIMS_SECRET_KEY_PATH` | `/etc/iims/secret.key` | 加密密钥路径 |
| `IIMS_COOKIE_SECURE` | `"1"` | 内网 HTTP 设 `"0"`，否则 Secure cookie 不回传 |
| `IIMS_ADMIN_USERNAME` | `"admin"` | 首次 init 的超管用户名 |
| `IIMS_ADMIN_PASSWORD` | — | 首次 init 的管理员口令（**从环境变量或 TTY 取，不进 compose 文件**） |
| `IIMS_AUTO_INIT` | `"1"` | 首次启动自动 init；之后改 `"0"` 避免每次重启重跑 |
| `TZ` | `Asia/Shanghai` | 容器时区 |

### 7.3 启动顺序

1. **只起 `iims` 单 service**；公司 nginx 独立部署在外层（§1.3 用户决议：去掉 nginx sidecar）。
2. entrypoint 三段式：`init`（条件）→ 健康起服（轮询 `/healthz`）→ `uvicorn serve --workers 1`。
3. 容器必须 listen `0.0.0.0`（由 entrypoint 写死），让公司 nginx（同机）从回环 `127.0.0.1:8642` 进来。
   **端口差异**：容器化部署发布在 **8642**（2026-09-16 用户决议，宿主 8000 常被占用）；
   上面 §5 的裸机契约仍是 **8000**，两种部署方式的 nginx `proxy_pass` 端口不同，别照抄错。

### 7.4 公司 nginx 契约（最小配置片段）

公司公网 nginx 必须与 iims **同机部署**（对端是 `127.0.0.1`，`client_ip()` 才认）：

```nginx
server {
    listen 443 ssl;
    server_name iims.example.com;

    ssl_certificate     /etc/nginx/certs/iims.example.com.crt;
    ssl_certificate_key /etc/nginx/certs/iims.example.com.key;

    client_max_body_size 24m;

    location / {
        proxy_pass http://127.0.0.1:8642;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_read_timeout 60s;
    }
}
```

**关键契约**：
- `client_max_body_size 24m` 必须大于 `project_bundle.MAX_FILE_BYTES`（20 MB）。
- **追加**而非覆盖 `X-Forwarded-For`；`client_ip()` 才拿得到真实客户端。
- 公司 nginx 必须与 iims **同机部署**（compose ports 显式 `127.0.0.1:8642:8642` 强制仅回环暴露）。

### 7.5 不要做的事

- **不要 `--workers>1`**（`serve` 子命令拒绝，compose 只一个实例）。
- **不要把 `iims` 端口暴露到宿主非回环**（攻击面）。
- **不要把 secret 卷和数据卷合并**（违背 §6.2）。
- **不要给 iims 容器挂证书卷 / 不要在容器内配 nginx**（HTTPS 终止在公司公网 nginx）。

### 7.6 备份与升级

- 备份：`docker exec iims sqlite3 /var/lib/iims/iims.db "VACUUM INTO '/tmp/backup.db'"`，再 `docker cp` 到宿主机。
- 升级：`docker compose pull && docker compose up -d`；先 `migrate`（容器内或宿主机都行）。

### 7.7 故障排查速查

```bash
docker compose logs iims --tail 200                    # 容器进不去？
docker compose exec iims python -m iims_server doctor  # /readyz 503？
docker compose ps                                      # 端口冲突？看是否 healthy
docker compose exec iims grep -E 'IIMS_COOKIE_SECURE' /proc/1/environ  # 登录失败（cookie 没回传）？
```

### 7.8 构建与启动（首装与日常）

> 容器化部署构建的核心矛盾：**依赖下载慢、网络不稳定**（PyPI 超时是真实痛点）。
> 解决思路——**离线 wheels + 阿里云镜像 + 分层缓存**，让首次构建稳定、再次构建秒级完成。

#### 7.8.1 首次构建（宿主机需做一次依赖预下载）

```bash
# 1) 在项目根目录预下载所有第三方依赖到本地 wheels 目录
#    （必须在主机已激活 .venv311 的 Python 3.11 环境里执行）
.venv311/bin/python -m pip download \
    --retries 5 --timeout 120 \
    -d dist/wheels \
    fastapi uvicorn jinja2 'apscheduler>=3.10,<4' \
    itsdangerous python-multipart requests certifi PyMySQL redis 'cryptography>=45' \
    paramiko bcrypt pynacl setuptools wheel
#    · paramiko 是主机监控（S5）的 SSH 采集依赖，就写在 pyproject 的 [server] 里；
#      bcrypt / pynacl / invoke 是它的传递依赖——漏了它们，构建会**静默联网**去补。
#    · setuptools / wheel 是**构建后端**：Dockerfile 装的是本地源码 `'.[server]'`，
#      pip 会先建隔离环境装构建后端；不预下载它们，`--no-index` 必然失败。
#    运行时闭包实测 **32 个 wheel / 约 9.8 MB**；本命令还额外下 setuptools / wheel（构建后端），
#    所以 `ls dist/wheels/*.whl | wc -l` 会比 32 多一些——**别背数字，跑下面第 2 步自检**。

# 2) 自检：wheels 够不够离线构建（**别背数量**，依赖一变数量就变）
.venv311/bin/python -m pip install --no-index --find-links=dist/wheels --dry-run \
    --no-build-isolation --ignore-installed '.[server]'
#    三个参数都不能省：--no-index 禁网；--no-build-isolation 免得卡在构建后端；
#    --ignore-installed 免得被"本机已经装好了"骗成假通过（少了它必然假通过）。
#    报 "Could not find a version that satisfies…" 就是还缺包，缺哪个补哪个。

# 3) 构建并启动（首次约 1-3 分钟）
docker compose up -d --build
#    是否真离线：看 build 日志里有没有 "Downloading"；有就是回退到阿里云了
```

**为什么需要 wheels**：
- `Dockerfile` 第 64-69 行用 `pip install --find-links=/wheels '.[server]'`，**优先查本地 wheels**，找不到才回退 PyPI
- wheels 不完整时**构建不会失败**：pip 会静默回退到 `PIP_INDEX_URL`（阿里云）下载。
  所以"到底离不离线"只能靠上面第 2 步自检，不能靠"构建成功"来判断
- 版本号唯一来源是 `iims/__init__.py` 的 `__version__`；`pyproject.toml` 用 `dynamic = ["version"]`
  + `attr = "iims.__version__"` 读它，所以 `iims` 包必须和 `pyproject.toml` 一起 COPY 进 builder。
  仓库里**没有 `setup.py`**，也别加——AGENTS.md §7 禁止出现第二个版本号来源

#### 7.8.2 日常构建（缓存命中，秒级完成）

```bash
# 修改代码后重新部署
docker compose up -d --build
# 预期：所有层 CACHED，总耗时 < 1 秒

# 仅修改代码（未改 pyproject.toml）：同上，全部命中缓存

# 修改依赖（增删 pyproject.toml 或 requirements）：
# 1) 先按 7.8.1 步骤 1 更新 wheels 目录
# 2) 再 docker compose up -d --build
```

#### 7.8.3 常用运维命令

```bash
docker compose ps                  # 查看容器状态（应显示 healthy）
docker compose logs -f iims        # 跟踪服务日志
docker compose restart iims        # 重启（不重建镜像）
docker compose down                # 停止并移除容器（保留数据卷）
docker compose down -v             # ⚠️ 同时删除数据卷（会丢数据！）

# 进入容器调试
docker compose exec iims bash
docker compose exec iims python -m iims_server doctor
docker compose exec iims sqlite3 /var/lib/iims/iims.db ".tables"

# 重置超级管理员（先 down 再清卷，或用 SQL）
docker compose down && docker volume rm psp-iims_iims-data
docker compose up -d
docker compose exec -e IIMS_ADMIN_PASSWORD='NewPass!' iims \
    iims-server init-admin --username admin
```

#### 7.8.4 构建优化要点（Dockerfile 关键策略）

| 策略 | 实现位置 | 效果 |
| --- | --- | --- |
| apt 源换阿里云 | Dockerfile 第 40-44 行 | 避开 `deb.debian.org` 超时 |
| pip 阿里云镜像 + 本地 wheels 双保险 | Dockerfile 第 46-51、64-69 行 | 网络抖动时仍可装 |
| 源代码与 pyproject.toml 同层 COPY | Dockerfile 第 56-59 行 | 避免 `iims.__version__` 解析失败 |
| 安装用 `--find-links` 优先本地 | Dockerfile 第 67 行 | 命中本地 wheel 即跳过网络 |
| `--no-cache-dir` + `--no-compile` | Dockerfile 第 64 行 | 不留 pip 缓存层（旧版 ~16 MB）、不写 `.pyc` |
| **多阶段构建**（builder → runtime） | Dockerfile 第 37、79 行 | 构建期产物不进最终镜像（实测 361MB → 286MB）；**pip / setuptools 仍来自基础镜像**（~11.7 MB、`pip --version` 可用），不是被多阶段删掉的 |
| 清理 `__pycache__` / `tests` / `*.pyc` | Dockerfile 第 73-76 行 | site-packages 69 MB → 51 MB；运行时压根用不到测试集 |
| 安装到独立 prefix `/install` 后再 COPY | Dockerfile 第 68、96 行 | 装包与运行解耦，运行时镜像白净 |

**再次构建时间对比**（2026-09 重新打包实测）：
- 首次构建：~3 分钟（含 apt 与 pip 安装；`dist/wheels` 里 32 个 wheel 共约 9.8 MB，装完展开约 40 MB）
- 改代码再次构建：~0.4 秒（全部 CACHED）
- 改 pyproject.toml 后再次构建：~30 秒（builder 阶段仅重装依赖，runtime 阶段全部命中缓存）
- 改 Dockerfile 后再次构建：~1-2 分钟（runtime 基础层失效）

**镜像体积**（2026-09 实测，**目标 < 300 MB，实测 286 MB**——`docker images` 口径）：
- 多阶段相对旧单阶段的 361 MB 省了 **75 MB**（`docker inspect .Size` 口径 91.7 MB → 62.2 MB）。
  省下的是 **pip 缓存层（旧版 `--cache-dir` 留了 ~16 MB）、`*.pyc`、以及不再留在镜像里的 `/wheels`（8.6 MB）**。
- `python:3.11-slim` 基础层：~222 MB（**已含**基础镜像自带的 `pip` ~8 MB + `setuptools` ~3.4 MB。
  多阶段**不会**删掉它们——实测最终镜像里 `pip --version` 可用，所以别按"多阶段就没有 pip"去估体积）
- 依赖 site-packages：~40 MB，其中 `cryptography/_rust.abi3.so` ~13 MB（Rust 编译产物，**不能删**）、
  `pydantic_core`（`.so`）~4.3 MB、`paramiko` + `bcrypt` + `pynacl` ~5 MB，其余（fastapi / starlette / jinja2 /
  apscheduler / itsdangerous / uvicorn / requests / redis / PyMySQL / certifi / typing-extensions / click /
  h11 / anyio / pydantic / markupsafe / tzlocal）：~18 MB
- 业务包 `iims` / `iims_server` 源码：~2 MB
- 其它（apt tzdata + ca-certificates、entrypoint、非 root 用户、locale）：~10 MB
- **不占最终镜像体积**（都在 builder 阶段，没被 COPY 过来）：pip 缓存层、各 wheel 的 `tests/` 子树、`*.pyc`

---

## 8. 主机监控运维（v1.0 S5）

### 8.1 SSH 凭据怎么配、存在哪

- 凭据是**项目级**的（一个项目一套），在「项目 → 主机监控」页底部配置：
  登录用户名 + 密码，**或**服务端上一个私钥文件路径。
- 库里 `host_credential.password_enc` / `key_path_enc` 都是**密文**
  （AES-256-GCM，AAD 绑 `record_id` + 项目 slug），与实例口令、飞书 webhook 共用同一把主密钥。
- **两个字段的 AAD 不同**（`host_credential` vs `host_credential_key`）：把密文从一列搬到另一列
  会**响亮地解密失败**，而不是"在私钥路径框里显示出一个密码"。所以**不要手工 UPDATE 这两列**。
- 页面只显示「已设置 / 未设置 / 密钥不可读」三态，**不回显**；采集时解出的明文只作为实参传给
  采集器，不写日志、不进 URL。

### 8.1.1 主机级覆盖（两级回退，表 `host_credential_override`）

- 项目级凭据仍是**默认**；个别机器需要不同账号时，在那台主机的**详情页**配"主机级覆盖"。
- 生效规则：**覆盖非空就用覆盖，否则回退项目默认**；两处都没有则采集前报错（**一个请求都不发**）。
- 覆盖**坏掉时不会回退**去用项目默认——那会以错误身份登录，比直接失败更难排查。
- 覆盖的密文 AAD 绑了该主机的 ip，所以**不能**把 A 机的密文拷到 B 机（会解不开）。
- 「本机覆盖」只有**一个**定义：覆盖里至少有一个非空密文（详情页的"生效来源"与列表页的
  「本机凭据」标记用的是同一条规则，不会出现"详情说已覆盖、列表却没标记"）。
- 停止巡检某台机器用列表页的**停用**（批量按钮勾一行即可）：停用后不采集、不进报告、
  不计入磁盘告警；历史指标保留，列表/详情仍可查。批量按钮的"已停用 N 台"是**命中数**
  （本来就停用的也计入），不是"这一次变化了几台"。

### 8.2 私钥必须放在服务端

`key_path_enc` 存的是**路径**，不是密钥内容。走密钥登录时：

- 私钥文件必须在**服务端**（容器里就是挂进 `/etc/iims/` 或数据卷）且 `iims` 进程可读；
- 容器内路径按 `docker-compose.yml` 的挂载写（见 §7.1 的卷布局）；
- 权限收紧到 600、属主给运行用户；**不要把私钥放进数据卷里跟库一起备份**。
- 本期**不做**浏览器上传私钥（那会引入"把私钥写进服务器"的额外权限面）。

### 8.3 采集：为什么是同步的、上限在哪

点「立即采集」是**同步**完成的，所以没有进度条、没有 SSE、也没有轮询端点。这依赖两条
"快失败"设置（`iims_server/collector/ssh_collector.py` 的常量）：

| 常量 | 默认 | 说明 |
| --- | --- | --- |
| `COLLECT_CONNECT_TIMEOUT` | 5 秒 | 连不上的主机 5 秒内出结果 |
| `COLLECT_COMMAND_TIMEOUT` | 10 秒 | 单条远程命令（`top -bn1` 最慢） |
| `COLLECT_BUDGET_SECONDS` | 120 秒 | 整轮总预算；用尽后**不再派发**新主机，未采集的以"超出本轮时间预算"上报 |
| `COLLECT_MAX_WORKERS` | 20 | 并发 SSH 连接数 |

典型值：60 台健康主机 ≈ 12–15 秒；60 台全不可达 ≈ 15 秒（5 秒超时 ÷ 20 并发 × 3 批）。
**超过几百台请分批采集**（一次勾选太多会撞时间预算，页面上会如实显示哪几台没采完）。

### 8.4 数据量与清理

- 每次采集每台主机写 **13 行** `host_metrics`（一天一次 → 一年约 4.7 万行/台，SQLite 毫无压力）。
- 查询走 `idx_metrics_scope_ip_time (scope, ip, collected_at)`，详情页默认只看最近 7 天。
- **删主机时它的全部历史指标会一并删除**（`delete_asset` 在同一事务里做的；两张表之间
  **没有**外键，别指望 CASCADE）。批量删除前页面会确认。
- 想只清历史、留主机：直接 `DELETE FROM host_metrics WHERE collected_at < '<cutoff>'`
  （先备份，见 §2）。
- `host_assets.scope` 与 `host_credential.scope` 都 FK 到 `project(slug)`，删项目时会自动清掉。

### 8.5 报告

「下载报告」产出**自包含 HTML**（无外部资源、无 `<script>`），可以直接发给别人或存进飞书。
文件名形如 `主机监控-<项目名>-<YYYYMMDD>.html`，项目名过 `core/report.py::safe_name_component`。

---

## 9. 单 worker 补充说明（容器化场景）

Docker 化部署同样遵守"单 worker"硬约束：compose 只起一个 `iims` service，entrypoint 写死 `--workers 1`。
