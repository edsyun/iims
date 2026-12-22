# IIMS 服务端生产发布包

| 项目 | 说明 |
| --- | --- |
| 产品名称 | IIMS（Intelligent Inspection Management System）—— 智能巡检系统 |
| 版本 | 见 `iims_server/__init__.py` 的 `__version__` |
| Python 要求 | ≥ 3.11 |
| 部署方式 | Docker Compose（单 service，公司 nginx 反代） |

---

## 包内容

| 文件/目录 | 说明 |
| --- | --- |
| `Dockerfile` | 多阶段构建：builder（装依赖）→ runtime（最小镜像，< 300 MB） |
| `docker-compose.yml` | 容器编排：双 volume（数据 + 密钥）、端口 8642、健康检查 |
| `docker-entrypoint.sh` | 启动脚本：条件 init → uvicorn serve（单 worker） |
| `pyproject.toml` | 项目元数据与依赖声明（FastAPI / uvicorn / paramiko 等） |
| `iims_server/core/` | 核心巡检引擎（纯 Python，巡检 HTTP / MySQL / Doris / Redis） |
| `iims_server/` 其余模块 | 服务端（FastAPI + SQLite + 模板渲染，多用户 4 角色） |

---

## 快速部署

```bash
# 1. 解压到服务器
sudo mkdir -p /opt/iims
sudo tar xzf iims-server-2.0.0.tar.gz -C /opt/iims/

# 2. 准备数据目录
sudo mkdir -p /etc/iims /var/lib/iims

# 3. 创建 .env 文件（首次启动必须设置密码）
cat > /opt/iims/.env << 'EOF'
IIMS_ADMIN_PASSWORD='你的强密码'
IIMS_AUTO_INIT=1
EOF

# 4. 启动服务
cd /opt/iims
docker compose up -d

# 5. 验证
curl -s http://127.0.0.1:8642/healthz    # 期望: ok
docker compose exec iims python -m iims_server doctor
```

详细部署步骤请参见 [docs/dev/prod-deploy.md](../docs/dev/prod-deploy.md)。

---

## 系统要求

| 项目 | 要求 |
| --- | --- |
| OS | Debian 12 / Ubuntu 22.04+ |
| Docker | 29+，docker compose v2+ |
| 磁盘 | ≥ 5 GB（推荐 20 GB+） |
| 内存 | ≥ 1 GB（推荐 2 GB+） |
| 端口 | 8642（确认宿主未被占用） |

---

## 关键配置

- **端口**：容器内 `8642`，通过公司 nginx 反代进入（必须同机）
- **数据卷**：`iims-data` → `/var/lib/iims`（数据库 + 报告）
- **密钥卷**：`iims-secret` → `/etc/iims`（加密密钥，0600）
- **Cookie**：内网 HTTP 必须设 `IIMS_COOKIE_SECURE=0`
- **Worker**：单 worker（SQLite 单写者 + 进程内调度器）

---

## 备份与恢复

- 使用 `VACUUM INTO` 做一致性快照（不可直接 `cp iims.db`）
- 备份必须**成对**：数据 + 密钥（缺密钥 = 所有密文不可解）
- 详见 [docs/dev/prod-deploy.md §5](../docs/dev/prod-deploy.md#5-备份必须成对数据--密钥)

---

## 故障排查

| 现象 | 排查 |
| --- | --- |
| 容器一直重启 | `docker compose logs iims --tail 50` |
| `/healthz` 200 但 `/readyz` 503 | `docker compose exec iims python -m iims_server doctor` |
| 登录后 303 回 `/login` | 检查 `IIMS_COOKIE_SECURE` 环境变量 |
| 端口冲突 | `ss -tlnp \| grep ':8642'` |

---

## 技术支持

- 仓库地址：以项目发布页配置为准，不在部署包中写死
- 镜像仓：通过 `.env` 的 `IIMS_IMAGE_REPOSITORY` 配置
- 分支：公开仓默认分支与日常开发分支以仓库设置为准
