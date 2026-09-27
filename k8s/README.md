# IIMS Kubernetes 部署清单

> **简化版**：去掉了 PDB、initContainer 等单副本场景下不必要的配置。
> 完整设计说明见下方"关键设计决策"表。

## 文件结构

```
k8s/
├── README.md                 # 本文件
├── namespace.yaml            # 命名空间 (iims)
├── configmap.yaml            # 非敏感配置（环境变量）
├── secret.yaml               # 敏感配置（管理员密码）
├── pvc.yaml                  # 持久化存储（数据 + 密钥）
├── deployment.yaml           # 主部署（单副本，含健康检查、安全上下文）
├── service.yaml              # ClusterIP Service（集群内访问）
├── ingress.yaml              # Ingress（默认注释，公司 nginx 反代已够用）
└── registry-secret.yaml      # 私有镜像仓库拉取凭据
```

> **已删除**：`pdb.yaml`（单副本 PodDisruptionBudget 无意义，已移除）。

## 快速开始

### 1. 前置准备

```bash
# 确保 kubectl 已配置并连接到目标集群
kubectl cluster-info

# 切换到目标命名空间（可选）
kubectl config set-context --current --namespace=iims
```

### 2. 一键部署

```bash
# 首次完整部署（含管理员密码）
K8S_ADMIN_PASSWORD='YourStrongPassword' \
    ./scripts/k8s-deploy.sh deploy

# 查看状态
./scripts/k8s-deploy.sh status
```

### 3. 手动部署（逐步）

```bash
# 创建命名空间
kubectl apply -f k8s/namespace.yaml

# 创建镜像仓库凭据（替换为你的密码）
kubectl create secret docker-registry iims-registry-secret \
    --docker-server=docker.tcc-cloud.com \
    --docker-username=jenkins \
    --docker-password='Fts-123456' \
    --dry-run=client -o yaml | kubectl apply -f -

# 创建配置
kubectl apply -f k8s/configmap.yaml
kubectl apply -f k8s/secret.yaml

# 创建存储
kubectl apply -f k8s/pvc.yaml

# 部署应用
kubectl apply -f k8s/deployment.yaml

# 创建 Service
kubectl apply -f k8s/service.yaml

# 等待就绪
kubectl rollout status deployment/iims -n iims --timeout=300s
```

## 配置说明

### ConfigMap（非敏感）

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `IIMS_DATA_DIR` | `/var/lib/iims` | 数据库 + 报告目录 |
| `IIMS_SECRET_KEY_PATH` | `/etc/iims/secret.key` | 加密密钥路径 |
| `TZ` | `Asia/Shanghai` | 时区 |
| `IIMS_COOKIE_SECURE` | `"0"` | 内网 HTTP 禁用 Secure cookie |
| `IIMS_LISTEN_HOST` | `"0.0.0.0"` | 容器监听地址 |
| `IIMS_LISTEN_PORT` | `"8642"` | 容器监听端口 |
| `IIMS_ADMIN_USERNAME` | `admin` | 管理员用户名 |
| `IIMS_AUTO_INIT` | `"1"` | 首次自动初始化 |

### Secret（敏感）

| 键 | 说明 |
|----|------|
| `IIMS_ADMIN_PASSWORD` | 首次 init 的管理员密码 |

### PVC（持久化存储）

| PVC 名称 | 挂载路径 | 容量 | 说明 |
|----------|----------|------|------|
| `iims-data-pvc` | `/var/lib/iims` | 20Gi | SQLite 数据库 + 报告 |
| `iims-secret-pvc` | `/etc/iims` | 1Mi | 加密密钥文件（0600） |

## 运维命令

```bash
# 查看状态
./scripts/k8s-deploy.sh status

# 更新镜像/配置（滚动更新）
K8S_IMAGE_TAG=1.0.1-RC1 ./scripts/k8s-deploy.sh update

# 回滚
./scripts/k8s-deploy.sh rollback

# 查看日志
kubectl logs -f deployment/iims -n iims

# 进入容器调试
kubectl exec -it deployment/iims -n iims -- bash

# 健康检查
kubectl exec -it deployment/iims -n iims -- \
    python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8642/healthz').read())"

# 清理所有资源
./scripts/k8s-deploy.sh destroy
```

## 与 Docker Compose 的对应关系

| Docker Compose | Kubernetes | 说明 |
|----------------|------------|------|
| `services.iims` | `Deployment/iims` | 主服务 |
| `volumes: iims-data` | `PVC/iims-data-pvc` | 数据持久化 |
| `volumes: iims-secret` | `PVC/iims-secret-pvc` | 密钥持久化 |
| `ports: 127.0.0.1:8642:8642` | `Service/iims (ClusterIP)` | 集群内访问 |
| `healthcheck` | `readinessProbe` + `livenessProbe` | 健康检查 |
| `IIMS_ADMIN_PASSWORD` | `Secret/iims-secret-data` | 敏感配置 |

## 关键设计决策

| 决策 | 原因 |
|------|------|
| 单副本 (replicas: 1) | SQLite 单写者 + 进程内调度器，多副本会串台 |
| ReadWriteOnce PVC | 同一时间只能被一个 Pod 挂载，天然防并发写 |
| strategy: RollingUpdate (maxSurge: 0) | 零并发，确保始终有一个旧 Pod 在运行 |
| ClusterIP Service | 集群内访问；外部通过 Ingress 或公司 nginx 反代 |
| 双独立 PVC | 数据 + 密钥分卷，拷走数据无法解密 |
| readinessProbe | `/readyz` 503 = 未就绪，不接收流量 |
| livenessProbe | `/healthz` 持续失败则重启 |
| securityContext.fsGroup | 自动处理挂载卷权限（密钥文件 0600），不再需要 initContainer |
| fsGroupChangePolicy: OnRootMismatch | 部分存储驱动需要此选项来正确处理权限切换 |

## 简化说明（与原始版本的区别）

| 变更 | 原因 |
|------|------|
| **删除 PDB**（PodDisruptionBudget） | 单副本场景下 minAvailable: 1 等同于"禁止任何自愿中断"，但 PDB 本身不防止节点宕机，且增加了配置复杂度。单副本的可用性保障靠"只跑一个 Pod"本身即可。 |
| **删除 initContainer** | 原版本用 Alpine initContainer 复制密钥文件并设置 0600 权限。简化后使用 `securityContext.fsGroup: 10001` + `fsGroupChangePolicy: OnRootMismatch`，Kubernetes 在挂载卷后自动处理权限，无需额外容器。 |
| **删除 emptyDir 卷** | 原版本用 emptyDir 暂存密钥文件（initContainer 写入 → 主容器读取）。简化后密钥直接挂载到 `/etc/iims`，由 fsGroup 统一处理权限。 |
| **Ingress 保持注释** | 公司已有 nginx 反代到集群内 ClusterIP Service，不需要 Ingress Controller。如需使用，取消注释并调整 host/annotations 即可。 |

## SQLite 在 K8s 中的注意事项

### 为什么 ReadWriteOnce PVC 足够

| 场景 | 行为 | 影响 |
|------|------|------|
| 正常运行 | 单个 Pod 挂载 PVC，读写 `iims.db` | 无问题 |
| Pod 重启 | 同一 PVC 重新挂载到同一（或新）节点 | WAL 模式保证数据一致性 |
| 滚动更新 | `maxSurge: 0`，旧 Pod 退出后才启动新 Pod | 无并发写 |
| 节点宕机 | PVC 迁移到新节点，新 Pod 启动 | 短暂停机（秒级），数据不丢失 |

### SQLite WAL 模式的关键配置

`db.py` 中已设置以下 PRAGMA：

```python
PRAGMA journal_mode=WAL          # 写时复制，读写不阻塞
PRAGMA foreign_keys=ON           # 外键约束
PRAGMA busy_timeout=5000         # 忙等待 5 秒（多连接竞争时）
PRAGMA synchronous=NORMAL        # 平衡性能与安全
```

### 备份建议

虽然 SQLite 单文件部署简单，但**必须定期备份**：

```bash
# 方法 1：容器内 VACUUM INTO（一致性快照）
kubectl exec -it deployment/iims -n iims -- \
    python -c "
import sqlite3, os, datetime
d = '/var/lib/iims/backups/' + datetime.date.today().isoformat()
os.makedirs(d, exist_ok=True)
sqlite3.connect('/var/lib/iims/iims.db').execute(
    f'VACUUM INTO \"{d}/iims.db\"')
print('备份成功：' + d + '/iims.db')
"

# 方法 2：从 PVC 直接拷贝文件
kubectl exec -it deployment/iims -n iims -- \
    cp /var/lib/iims/iims.db /tmp/iims-backup-$(date +%Y%m%d).db

# 方法 3：使用云厂商 PVC 快照（推荐，如果集群支持）
# kubectl create snapshot <pvc-snapshot> --source psp-iims/iims-data-pvc
# 快照可一次性备份数据卷 + 密钥卷，恢复时挂载到任意 Pod。
```

**备份必须成对**：数据（`iims.db`）+ 密钥（`secret.key`），缺密钥 = 密文不可解。

## Ingress 配置（可选）

如果集群使用 Kubernetes Ingress Controller（如 nginx-ingress），取消 `ingress.yaml` 的注释并修改：

```yaml
# spec.rules[0].host: iims.example.com → 你的域名
# metadata.annotations: 根据 Ingress Controller 调整
```

如果集群外已有公司 nginx，可直接反代到 ClusterIP Service：

```nginx
location / {
    proxy_pass http://iims.iims.svc.cluster.local:8642;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-ForwardedProto https;
    client_max_body_size 24m;
}
```
