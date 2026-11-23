# CI/CD：Forgejo Actions 本机构建

> 2026-11-23 起，本仓库 CI 的**唯一可运行形态**是 Forgejo Actions + 本机 Forgejo Runner。
> 旧 `.github/workflows/` 已删除（Gitee / 公司 GitLab 均不执行 GitHub Actions 定义，留着只会误导）。
> 「暂不公开、按公开标准开发」期间，本文件所列门禁在内部 develop 上持续执行。

## 1. 工作流结构（`.forgejo/workflows/ci.yml`）

| Job | 触发 | 环境 | 内容 |
| --- | --- | --- | --- |
| `unit` | push develop / PR / tag v* | 容器 `python:3.11-bookworm` | 依赖安装 → ruff → Qt 禁用 grep → gitleaks（工作树）→ 文档链接 → 版本一致性 → 全量 pytest |
| `docker-smoke` | develop push / tag v* | runner 宿主（需 docker CLI） | compose 端口回环门禁 → build → 起服 → 29 项冒烟 |
| `release` | tag `v*` | 容器 `python:3.11-bookworm` | 全量测试 → `python -m build` 打包 sdist/wheel → 上传制品 |

## 2. Runner 注册（一次性）

1. Forgejo 管理界面 → 站点管理 → Actions → Runners → 创建注册令牌（或仓库设置页）。
2. 下载 act_runner（与 Forgejo 版本匹配），注册并常驻：

```bash
act_runner generate-config > config.yaml
act_runner register --instance http://127.0.0.1:3001 --token <令牌> --name mac-local \
    --labels docker:docker.io/library/python:3.11-bookworm,docker:hostsession
# 常驻（launcher 示例）：act_runner daemon --config config.yaml
```

3. 工作流 `runs-on: [docker]` 对应上面的 `docker:` 前缀标签；`docker-smoke` job 直接跑在
   runner 宿主（不用 container），因此宿主需要 `docker` CLI、`curl`、python3 与 gitleaks。

## 3. 门禁清单与本地复现

| 门禁 | 本地复现 | 说明 |
| --- | --- | --- |
| ruff lint | `ruff check .` | 规则集与豁免见 `pyproject.toml [tool.ruff]`；扩展规则待存量清零后单独立项 |
| 全量离线测试 | `python -m pytest -q` | 171+ 测试文件，绝不连真实库 / 发真实请求 |
| 文档链接 | `python3 scripts/check_doc_links.py` | README / AGENTS / docs 相对链接 |
| 版本一致性 | `python3 scripts/check_version_consistency.py` | `__version__` / CHANGELOG / compose 三处一致 |
| 密钥扫描 | `gitleaks detect --no-git --redact -c .gitleaks.toml` | 全历史扫描（`--no-git` 去掉）在本地跑一次 |
| Qt 禁用 | AGENTS.md §2 的 grep 规则 | core 绝不 import Qt |
| 开源就绪总门禁 | `bash scripts/check_opensource_gate.sh` | 汇总以上 + 许可证 + 敏感面（排除清单感知） |

**覆盖率基线（2026-11-23 实测，`pytest --cov=iims_server`）**：**行覆盖 90%**（25,500 语句 / 2,430 未覆盖）。
基线之上只升不降；百分比阈值门禁待覆盖率稳定运行一个迭代后设定。

## 4. tag 与发布规范

- 公开仓口径：**`vX.Y.Z`**（带 v 前缀；与 CI 的 `refs/tags/v*` 匹配）。内部历史 tag
  （`0.4.0` / `1.0.0` / `1.1.6`）不带 v，属历史遗留，新 tag 一律带 v。
- 首个公开版本建议 `v2.0.0`（与内部版本号对齐，体现 2.0.0 服务端唯一形态断代）。
- 内部生产镜像发布走 Jenkins 服务端配置（`Jenkinsfile` 已于 2026-11-23 移出版本库），
  与本仓 Forgejo CI 互不影响。

## 5. 分支保护建议（Gitee 公开仓建立后启用）

- `develop`（公开仓 `main`）禁直推；改动一律走 PR。
- PR 至少 1 人 review + CI 全绿才可合并。
- `v*` tag 仅维护者可打。

## 6. 已知豁免（不视为失败）

- `docker-compose.yml` 镜像地址仍为内网 registry → 提示词 3 生成公开仓时换 `<<REGISTRY>>` 占位。
- `docs/user-guide/user-manual/images/` 28 张截图未逐张核验 → 排除清单默认排除。
- ruff 扩展规则（I / UP / B…）未启用 → 存量 1762 条，清理单独立项后逐步放开。
