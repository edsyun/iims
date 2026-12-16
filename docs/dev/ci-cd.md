# CI/CD：Forgejo Actions 本机构建与 GitLab 镜像构建

> 2026-11-23 起，本仓库的离线测试、smoke 与 release 制品 CI 是 Forgejo Actions + 本机 Forgejo Runner。
> 2026-12-16 起，公司 GitLab Runner 负责生产 amd64 镜像构建推送，替代 Jenkins 构建；
> 旧 `.github/workflows/` 已删除（Gitee / 公司 GitLab 均不执行 GitHub Actions 定义，留着只会误导）。
> 「暂不公开、按公开标准开发」期间，本文件所列门禁在内部 develop 上持续执行。

## 1. 工作流结构（`.forgejo/workflows/ci.yml`）

| Job | 触发 | 环境 | 内容 |
| --- | --- | --- | --- |
| `unit` | push develop / PR / tag v* | 容器 `iims-ci:py314`（底座 `python:3.14.2-slim-linuxarm64`） | pyproject 指纹 + `pip check` → ruff → Qt 禁用 grep → gitleaks → 文档链接 → 版本一致性 → pip-audit → 覆盖率 pytest |
| `docker-smoke` | develop push / tag v* | runner 宿主（需 docker CLI） | compose 端口回环门禁 → build（`Dockerfile-linuxarm64`，arm64）→ 起服 → 29 项冒烟 |
| `release` | tag `v*` | 容器 `iims-ci:py314`（同上底座） | pyproject 指纹 + `pip check` + 全量测试 → `python -m build --no-isolation` → wheel 安装冒烟 → SHA256 → 上传制品 |
| `docker-build-push` | tag `v*` | runner 宿主（需 docker CLI） | 双仓库双架构：**arm64** → `Dockerfile-linuxarm64` 构建并推 Forgejo（`127.0.0.1:3001/psp/iims`，token secret）；**amd64** → `Dockerfile` 构建并推 `docker.tcc-cloud.com/psp/iims`（`REMOTE_HOST` 远程原生构建，无 secret 则 buildx QEMU 模拟） |

**为什么快**：原来每次 CI 都在容器里 `apt-get install python3-pip`（实测 1m9s）、
`pip install -e '.[server,test,security]'`（2m33s）、`curl` 下载 gitleaks（26s），合计 4m+。
现在这三件事在**构建 CI 镜像时做一次**，运行期只剩几秒的 editable 安装与各项检查。

## 2 GitLab iims 镜像打包（`.gitlab-ci.yml`）

| Job | 触发 | Runner | 内容 |
| --- | --- | --- | --- |
| `iims-docker-build-push` | `master` push、验证分支 `xingchang.zhang/feat-gitlab-ci-docker` push | 项目专用 shell Runner `iims-app008`，标签 `iims-app008`，amd64 Linux | 构建并推送 `docker.tcc-cloud.com/psp/iims` |

- PyPI 默认用清华 TUNA。可在 GitLab CI/CD Variables 将 `PYPI_INDEX_URL` 改为
  `https://mirrors.aliyun.com/pypi/simple/`。Python 底座用 Aityp 页面给出的国内地址
  `swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/python:3.14.2-slim`。
- `master` 推 `<__version__>`，验证分支只推 `<__version__>-<short_sha>`；版本号取自
  `iims_server/__init__.py`。
- 凭据用 GitLab variables `DOCKER_USERNAME` / `DOCKER_PASSWORD`，密码只经 stdin 登录。

## 3. Runner 注册（一次性）

1. Forgejo 管理界面 → 站点管理 → Actions → Runners → 创建注册令牌（或仓库设置页）。
2. 下载 act_runner（与 Forgejo 版本匹配），注册并常驻：

```bash
act_runner generate-config > config.yaml
act_runner register --instance http://127.0.0.1:3001 --token <令牌> --name mac-local \
    --labels docker:docker:python:3.14.2-slim-linuxarm64,docker:hostsession
# 常驻（launcher 示例）：act_runner daemon --config config.yaml
```

3. 工作流 `runs-on: [docker]` 对应上面的 `docker:` 前缀标签；标签里的默认镜像可以与
   CI 底座（arm64）一致，但工作流 `container.image` 显式指定 `iims-ci:py314`，所以**不重注册 runner 也能跑**。
   `docker-smoke` job 直接跑在 runner 宿主（不用 container），因此宿主需要 `docker` CLI、`curl`、
   python3 与 gitleaks。

### 3.1 CI 镜像构建（一次性 / 依赖变更后）

```bash
# CI 底座（本机 arm64 runner）：通过华为云同步镜像打本地 tag（换机器时按实际可达镜像源准备）
docker tag swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/python:3.14.2-slim-linuxarm64 \
         python:3.14.2-slim-linuxarm64

# 在仓库根构建：Python 3.14.2 + Node + git + 全量依赖 + gitleaks 一次烘进去
docker build -t iims-ci:py314 -f .forgejo/ci/Dockerfile .

# CI 派生镜像跑在本机 arm64 runner 上，底座保持 python:3.14.2-slim-linuxarm64（见上方 tag 命令）。
# 生产/远程镜像走根目录 Dockerfile，两阶段 FROM python:3.14.2-slim（amd64）；
# 本地 arm64 镜像另用 Dockerfile-linuxarm64，详见 image-build-guide.md §2.3。
DOCKER_BUILDKIT=1 docker compose build
```

`pyproject.toml` 的 `server` / `test` / `security` extras 变动后**必须重建 `iims-ci:py314`**：
构建时把 `pyproject.toml` 的 SHA256 存到 `/opt/ci-pyproject.sha256`，CI 第一步用
`sha256sum -c` 比对，不一致直接失败，不会静默用旧依赖跑测试。

镜像里**不保留 `iims` 本地发行包**（装完依赖即卸载）：源码由 checkout 的 cwd 提供，
既保证测试跑当前提交，也避免 `pip-audit --strict` 因"本地包不在 PyPI"误报。

## 4. 门禁清单与本地复现

| 门禁 | 本地复现 | 说明 |
| --- | --- | --- |
| ruff lint | `ruff check .` | 规则集与豁免见 `pyproject.toml [tool.ruff]`；扩展规则待存量清零后单独立项 |
| 全量离线测试 | `python -m pytest -q` | 171+ 测试文件，绝不连真实库 / 发真实请求 |
| 文档链接 | `python3 scripts/check_doc_links.py` | README / AGENTS / docs 相对链接 |
| 版本一致性 | `python3 scripts/check_version_consistency.py` | `__version__` / CHANGELOG / compose 三处一致 |
| 密钥扫描 | `gitleaks detect --no-git --redact -c .gitleaks.toml` | 二进制已烘进 CI 镜像；PR 扫工作树，发布前另跑一次全历史扫描 |
| 依赖完整性 | `sha256sum -c /opt/ci-pyproject.sha256` + `python3 -m pip check` | 镜像依赖与当前 `pyproject.toml` 一致；防「改了 extras 忘了重建镜像」 |
| 依赖漏洞 | `pip-audit --strict` | 运行时与服务端依赖无已知漏洞 |
| 覆盖率 | `pytest --cov=iims_server --cov-fail-under=90` | 行覆盖率基线 90%，只升不降 |
| Qt 禁用 | AGENTS.md §2 的 grep 规则 | core 绝不 import Qt |
| 开源就绪总门禁 | `bash scripts/check_opensource_gate.sh` | 汇总以上 + 许可证 + 敏感面（排除清单感知） |

**覆盖率门禁**：当前以行覆盖率 90% 为最低线；新增能力必须提供离线测试，覆盖率下降时 CI 失败。

## 5. tag 与发布规范

- 公开仓口径：**`vX.Y.Z`**（带 v 前缀；与 CI 的 `refs/tags/v*` 匹配）。内部历史 tag
  （`0.4.0` / `1.0.0` / `1.1.6`）不带 v，属历史遗留，新 tag 一律带 v。
- 首个公开版本为 `v2.0.0`（与内部版本号对齐，体现 2.0.0 服务端唯一形态断代）。
- 生产镜像与 Python 制品由 tag release job 统一生成；仓库地址和镜像地址通过环境变量配置，
  不依赖仓库外部的内部流水线配置。
- `docker-build-push` job 的 secrets：
  - **Forgejo（arm64）**：`REGISTRY_TOKEN`（access token，`write:package` 权限；registry 地址
    `127.0.0.1:3001` 与命名空间 `psp/iims` 已写死在 workflow，不走 secret）。
    ⚠️ secret 名不能以 `_TOKEN` 结尾（Forgejo 保留给 runner 自带 token，实测
    `FORGEJO_TOKEN` / `GITEA_TOKEN` 均被拒），故用 `REGISTRY_TOKEN`。
    Forgejo 走 HTTP，Docker Desktop 需把 `127.0.0.1:3001` 加入 `insecure-registries`
    （`~/.docker/daemon.json`），否则 push 报 "server gave HTTP response to HTTPS client"。
  - **tcc-cloud.com（amd64）**：`DOCKER_USERNAME`、`DOCKER_PASSWORD`；配了 `REMOTE_HOST`
    （远程 amd 构建机 SSH 地址）则远程原生构建，未配则 buildx QEMU 本地模拟构建。
  - 旧 secrets `IIMS_REGISTRY` / `IIMS_IMAGE_NAMESPACE` / `IIMS_IMAGE_NAME` 已不再被
    workflow 引用（registry 与命名空间写死），可保留无害。

## 6. 分支保护建议（Gitee 公开仓建立后启用）

- `develop`（公开仓 `main`）禁直推；改动一律走 PR。
- PR 至少 1 人 review + CI 全绿才可合并。
- `v*` tag 仅维护者可打。

## 7. 已知豁免（不视为失败）

- `docs/user-guide/assets/` 23 张截图未逐张核验 → 排除清单默认排除（2026-12-02 从 `user-manual/images/` 收敛；2026-12-04 按 v2.0.1 实机重摄 23 张，旧 22 张已归档至 `_archive/v1.0/user-guide-assets/`）。
- ruff 扩展规则（I / UP / B…）未启用 → 存量 1762 条，清理单独立项后逐步放开。
