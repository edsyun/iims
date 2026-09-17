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
> 完整计划见 [`docs/2026-09-16-docker-deployment-plan.md`](../../2026-09-16-docker-deployment-plan.md)。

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

---

## 8. 单 worker 补充说明（容器化场景）

Docker 化部署同样遵守"单 worker"硬约束：compose 只起一个 `iims` service，entrypoint 写死 `--workers 1`。
