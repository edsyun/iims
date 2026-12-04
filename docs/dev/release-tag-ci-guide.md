# 发布 Tag 与 CI 双仓库镜像推送指南

> 面向：需要发布 IIMS 服务端版本的同事
> 触发链路：打 tag `vX.Y.Z` → CI 自动构建并推送两个仓库的镜像
> 最后更新：2026-12-05

## 1. 背景：一份代码，两个仓库，两个架构

| 仓库 | 架构 | 用途 | 构建位置 |
|---|---|---|---|
| `127.0.0.1:3001/psp/iims`（本地 Forgejo） | arm64 | 本机 / Apple Silicon 开发机部署 | 本机 runner 原生构建 |
| `docker.tcc-cloud.com/psp/iims` | amd64 | 生产 / 远程 amd64 服务器部署 | 远程机 `47.115.49.104` 原生构建 |

两个仓库路径同构：`<registry>/psp/iims:<tag>`，tag 一律 `vX.Y.Z`（带 v 前缀）。

CI（Forgejo Actions，`.forgejo/workflows/ci.yml`）在 tag 推送时依次执行：

1. `unit` —— lint / 密钥扫描 / 全量离线测试 / 覆盖率门禁
2. `docker-smoke` —— arm64 镜像构建 + 起服 29 项冒烟
3. `docker-build-push` —— **双仓库推送**（本指南主角）

## 2. 发布一条新版本（三步）

### 第 1 步：更新版本号

三处必须一致（CI 有版本一致性门禁，不一致直接失败）：

- `iims_server/__init__.py` 的 `__version__`
- `CHANGELOG.md` 顶部新增条目
- `docker-compose.yml` 的 `IIMS_VERSION` 默认值

### 第 2 步：提交并合入 develop

```bash
git add -A && git commit -m "release: v2.0.2 版本号与变更记录"
git push origin develop    # 或走 PR 合入
```

### 第 3 步：打 tag 触发 CI

```bash
# 版本号自动从 __version__ 派生（2.0.2 → v2.0.2）
./scripts/tag_and_trigger_ci.sh

# 或显式指定
./scripts/tag_and_trigger_ci.sh 2.0.3
```

脚本内置前置门禁（任何一条不过都会中止，不会误打 tag）：

- tag 查重：本地或远端已存在同 tag 即拒绝
- 版本一致性检查（复用 CI 门禁脚本）
- 工作区未提交改动提醒（交互终端才询问）
- HEAD 领先 origin/develop 时提醒（避免发布内容缺提交）

只想预演不推送：`--dry-run`（只打本地 tag）。

## 3. CI 跑完怎么验证

Forgejo Actions 页面：`http://127.0.0.1:3001/zhangxc/psp-iims/actions`，看 `docker-build-push` job 两个 step 全绿。

两个仓库各拉一次验证架构（本机是 arm64，amd64 验证找一台 amd 机器或用远程机）：

```bash
# arm64（本机）
docker pull 127.0.0.1:3001/psp/iims:v2.0.2

# amd64（amd 机器或远程机构建机）
docker pull docker.tcc-cloud.com/psp/iims:v2.0.2
```

部署时 compose 引用镜像：

```yaml
environment:
  - IIMS_VERSION=v2.0.2    # 或直接改 image tag
```

## 4. 环境依赖（已配置，仅供排查参考）

**CI secrets**（Forgejo 仓库设置 → Secrets，7 个）：

| Secret | 值 | 用途 |
|---|---|---|
| `REMOTE_HOST` | `iims-build`（mac SSH 别名 → 47.115.49.104:10022, tccai） | amd64 远程构建 |
| `REGISTRY_TOKEN` | write:package access token | arm64 推 Forgejo |
| `DOCKER_USERNAME` / `DOCKER_PASSWORD` | `jenkins` / 仓库密码 | amd64 推 tcc-cloud.com |
| `IIMS_*` 三个 | 旧值，已不被 workflow 引用 | 保留无害 |

⚠️ **secret 名不能以 `_TOKEN` 结尾**（Forgejo 保留给 runner 自带 token，`FORGEJO_TOKEN`/`GITEA_TOKEN` 均被拒），所以用 `REGISTRY_TOKEN`。

**其他配置**：
- Docker Desktop `insecure-registries` 已含 `127.0.0.1:3001`（Forgejo 走 HTTP）
- mac `~/.ssh/config` 别名 `Host iims-build`（免密密钥已装入远程机）
- 远程机 registry-mirrors 已配（Docker Hub 直连不通，靠镜像源拉底座）

## 5. 常见故障速查

| 症状 | 原因 / 处理 |
|---|---|
| push Forgejo 报 "server gave HTTP response to HTTPS client" | `127.0.0.1:3001` 没进 `insecure-registries`，重启 Docker Desktop |
| CI 里 amd64 step 报 unauthorized | `DOCKER_*` secret 过期或密码错（先在远程机 `docker login` 复现） |
| CI 里 amd64 step 走 QEMU 模拟很慢 | `REMOTE_HOST` secret 缺失会回退 buildx 模拟（10-25 分钟）；配了 secret 即远程原生构建 |
| 打 tag 报"本地已存在 tag" | tag 查重拦截，换版本号或先确认是否误操作 |
| `manifest inspect` 报 no such manifest（Forgejo） | Forgejo registry 实现怪异，pull 路径正常，以 pull 验证为准 |
| 远程构建报缺 docker-entrypoint.sh | 脚本已修（git archive 导出上下文）；若手工传上下文，记得带上 Dockerfile `COPY` 的全部文件 |

## 6. 相关文档

- CI 全貌与门禁清单：[`ci-cd.md`](ci-cd.md)
- 镜像构建双 Dockerfile 分工：[`image-build-guide.md`](image-build-guide.md)
- 踩坑全表：[`pitfalls.md`](pitfalls.md) 第 15/16/17 条（跨架构底座、secret 命名、远程上下文）
