# IIMS 开源合规审查与脱敏规划

> 生成日期：2026-11-23
> 评估对象：HEAD `2e62c83e`（develop）
> 性质：**方案文档**。本次未修改任何既有文件、未删除文件、未执行 git 历史重写。
> 配套：`docs/prompts/2026-11-23-open-source-readiness-prompts.md` 中的提示词 1。

---

## 0. 结论摘要

开源合规的阻断项比上一轮评估更严重：**客户标识已进入生产代码**。`iims/core/config.py:234-289`
的内置默认巡检清单硬编码了 27+ 条客户生产域名与客户名，且该清单是 `default_targets()`
的默认工厂，`projects.py` 在新建项目时会把它写入配置——外部用户一旦运行，会向客户生产域名
发起真实 HTTPS 请求。这不是"删几个文档"能解决的，必须做代码级脱敏与历史重写。

三项必须完成的 P0 工作：

1. 选定许可证并补齐 LICENSE / NOTICE / pyproject 元数据（§1）。
2. 代码级 + 文档级 + 测试级全量脱敏，含默认巡检清单（§2）。
3. 重写 git 历史 + 建立"内部完整仓库 / 公开脱敏仓库"双仓模型（§3）。

此外，现有 CI 凭据门禁硬编码了某个真实口令的前缀模式，必须替换为通用密钥扫描（§4）。

---

## 1. 许可证选型

### 1.1 依赖许可证实测清单

数据来自本环境 `importlib.metadata` 的真实元数据（非推断）。核验命令见本节末尾。

| 依赖 | 许可证（元数据原文） | 类别 | 开源义务要点 |
| --- | --- | --- | --- |
| requests | Apache-2.0 | 宽松 | 保留 NOTICE，含专利授权 |
| certifi | MPL-2.0 | **弱 copyleft** | 文件级 copyleft；未修改源码则只需保留许可证文本 |
| PyMySQL | MIT | 宽松 | 保留版权声明 |
| redis | MIT | 宽松 | 保留版权声明 |
| cryptography | Apache-2.0 OR BSD-3-Clause | 宽松（双许可） | 任选其一，保留声明 |
| fastapi | MIT | 宽松 | 保留版权声明 |
| uvicorn | BSD-3-Clause | 宽松 | 保留版权声明 |
| jinja2 | BSD License | 宽松 | 保留版权声明 |
| APScheduler | MIT | 宽松 | 保留版权声明 |
| itsdangerous | BSD License | 宽松 | 保留版权声明 |
| python-multipart | Apache-2.0 | 宽松 | 保留 NOTICE |
| paramiko | **LGPL-2.1** | **弱 copyleft** | 动态链接使用可满足条款；需提供许可证文本与可替换路径，不得修改其源码后闭源 |
| openpyxl | MIT | 宽松 | 保留版权声明 |
| bcrypt / pynacl | Apache-2.0 | 宽松 | 保留 NOTICE |
| et-xmlfile | MIT | 宽松 | 保留版权声明 |
| PySide6 | 本环境未安装 | **LGPLv3 / GPLv3 / 商业授权** | 仅 `desktop` extra 依赖；必须在 NOTICE 单独说明，不得随开源默认安装捆绑 |
| nuitka / playwright | 本环境未安装 | 仅构建/测试期 | 不进入运行时闭包，仍建议在 NOTICE 列明 |

核验命令：

```bash
python3 - <<'PY'
import importlib.metadata as m
for n in ['requests','certifi','PyMySQL','redis','cryptography','fastapi','uvicorn',
          'jinja2','apscheduler','itsdangerous','python-multipart','paramiko','openpyxl']:
    md=m.metadata(n)
    print(n, md.get('License-Expression') or md.get('License'),
          [c for c in (md.get_all('Classifier') or []) if c.startswith('License')])
PY
```

### 1.2 四种主许可证对比

| 许可证 | 与现有依赖兼容性 | 对采用者的影响 | 对项目目标 |
| --- | --- | --- | --- |
| MIT | 好；可与 MPL/LGPL 依赖共存 | 最宽松，闭源衍生无限制；无显式专利授权 | 采用率最大化，但弱专利保护 |
| **Apache-2.0** | 好；全部运行时依赖兼容 | 宽松 + **显式专利授权**；需保留 NOTICE、说明变更 | 企业运维工具的最佳平衡点 |
| GPL-3.0 | 与 LGPL-2.1 依赖共存可行，但整体传染为 GPLv3 | 衍生作品必须同许可证开源；商业闭源集成受阻 | 与"让更多企业用起来"目标冲突 |
| AGPL-3.0 | 同 GPL-3.0 | **网络 copyleft**：提供 Web 服务即触发源码披露义务；本项目正是 Web 服务端形态 | 不适合，会直接劝退企业用户 |

### 1.3 推荐

**推荐 Apache-2.0**，次选 MIT。理由：

1. IIMS 是企业内部运维工具，显式专利授权对采用方（尤其是同类零售企业）有实质价值。
2. 运行时依赖全部为 MIT / BSD / Apache / MPL / LGPL，与 Apache-2.0 作为独立包共存无许可证冲突；
   MPL-2.0 与 LGPL-2.1 均不传染主项目，前提是**不修改这些依赖的源码**。
3. AGPL-3.0 必须排除：本项目核心形态是 Web 服务，网络 copyleft 与推广目标直接冲突。

必须同步完成：

- 新增根目录 `LICENSE`（Apache-2.0 全文）与 `NOTICE`（项目版权 + 所有依赖许可证清单及获取地址）。
- `pyproject.toml` 增加 `license = "Apache-2.0"`、`license-files = ["LICENSE", "NOTICE"]`
  与 `Programming Language :: Python :: 3.11` 等分类器。
- NOTICE 中单列 PySide6 的 LGPLv3/GPLv3/商业授权说明，并明确"开源默认安装不包含桌面端"。
- 依赖声明补上界或锁文件（当前全部只有下界），否则 SBOM 与可复现构建无法落地。

**边界说明**：许可证选型解决不了客户授权问题。客户名、生产域名、库表结构、资产清单的
披露需要独立的书面授权；在拿到法务与客户方签核前，默认按"禁止公开"处理。本方案不构成法律意见。

---

## 2. 敏感信息清单

### 2.1 全库扫描汇总

扫描覆盖 `.py/.md/.html/.yml/.json/.conf/.sql/.sh/.toml/.txt/.ini/.groovy/.css/.js/.csv/.xml/.properties`
等文本格式，排除 `.git/` 与虚拟环境。下列为**命中文件数 / 命中次数**：

| 模式 | 文件数 | 次数 | 风险判断 |
| --- | --- | --- | --- |
| 内网 IP（10./192.168./172.16-31） | 165 | 1463 | P0/P1：含生产资产文档与测试夹具 |
| 客户标识（客户名、dfrhn、dfr-、possvc） | 114 | 1435 | **P0：含生产代码** |
| webhook 关键词 | 122 | 1185 | 多数为代码字段名/测试假值，中风险 |
| 口令模式（password= 等） | 80 | 187 | 多数为代码标识符，需人工区分真假值 |
| 内网域名（tcc-cloud 等） | 30 | 73 | P1：含 Jenkinsfile、compose、AGENTS.md、生产代码 |
| 凭据字段后接长字符串 | 2 | 2 | 低：测试文件中的假值 |

### 2.2 逐项清单（按建议动作分组）

**A. 必须代码级改造（P0）**

| 路径 | 命中 | 敏感内容 | 建议动作 |
| --- | --- | --- | --- |
| `iims/core/config.py:234-289` | 119 | 内置默认巡检清单硬编码客户生产域名 + 客户名；`default_targets()` 用其作默认工厂，`projects.py:363/539/549/554` 会写入新项目 | 改为通用示例目标（`https://example.com/health` 等），客户字段改"示例"；**同步改测试** |
| `tests/test_config.py:39-41,146-148` | 33 | 断言默认目标包含真实客户名，改造后会红 | 与 config.py 同步改断言 |
| `iims_server/web/routes_agent.py` | 1 | 文档字符串中引用真实内网主机名作示例 | 改为 RFC 2606 保留域名 |

> 特别说明：`default_targets()` 是"外部用户开箱即用就会打客户生产域名"的直接路径，
> 这是全库最高优先级的一次改造。核验命令：
> ```bash
> sed -n '233,290p' iims/core/config.py
> grep -rn 'default_targets()' iims/ iims_server/ tests/ --include='*.py'
> ```

**B. 必须删除（公开仓库不留，P0）**

| 路径 | 内容 | 备注 |
| --- | --- | --- |
| `docs/reference/other/production-inventory.md` | 29 台生产机 IP / 配置 / vSphere / ESXi / 存储池 | 64 处 IP 命中 |
| `docs/exports/ddl/dfrhn_*.sql`（20 个文件） | 客户全库 DDL | 全部已被 git 跟踪，需 `git rm --cached` + 历史清除 |
| `docs/reference/mysql/mysql_slow_report/`（3 个文件，约 48 KB） | 真实生产慢 SQL 分析报告样例（含 SQL 原文与表名） | `.gitignore` 已列入但**文件已被跟踪，规则不生效** |
| `docs/reference/other/prod-*.md`（8+ 文件） | 生产审计、上线检查、排障报告 | 含客户系统名与内网信息 |
| `docs/reference/other/2026-11-18-possvc-*.md` | 客户生产系统排障报告 | 同上 |
| `docs/reference/doris/deployment/`（`生产服务器配置信息.md`、`fe.conf`、`be.conf`、3 个 deployment yaml） | 生产 Doris 部署参数与服务器信息 | 需重写为 anonymized 示例或删除 |

**C. 必须脱敏（P1）**

| 路径 | 命中 | 建议动作 |
| --- | --- | --- |
| `docs/reference/openresty/*.conf`、`*.yml` | nginx.conf 35 处、nginx1.conf 34 处等 | 用 RFC 5737 示例地址（`192.0.2.x` / `198.51.100.x` / `203.0.113.x`）替换；或整体移入仅内部文档 |
| `docs/reference/starfish.yaml`、`docs/reference/other/vector-*.toml` | 客户系统配置 | 同上 |
| `docs/ui/*.html`（7 个视觉稿） | 主机资源一览表 20 处 IP、日志看板 48 处客户标识 | 视觉稿改用示例数据 |
| `docs/designs/2026-11-08-flink-cdc-monitoring-design.md` 等设计稿 | 36 处 IP | 替换为示例地址；保留拓扑逻辑 |
| `docs/workbench/dataset.json`、`data-sources.json`、`iims-workbench.html` | 客户标识 + 内网域名 | 整体移入仅内部目录 |
| `docs/user-guide/user-manual/images/`（28 张 PNG） | 截图可能含真实项目名/内网地址/主机名 | 逐张人工核验；必要时重拍脱敏截图 |
| `tests/` 下 100+ 测试文件 | 测试夹具硬编码真实 IP（如 `test_server_ssh_collector.py` 59 处、`test_server_agent_collect.py` 50 处） | 批量替换为 RFC 5737 示例地址；**必须保证测试仍全绿** |

**D. 低风险/误报为主（P2，抽样确认即可）**

- `iims/ui/share_dialog.py:39` 的 webhook 是占位符 `.../hook/...`，非真实凭据。
- `tests/` 中大量 `https://open.feishu.cn/hook/xxx` 为测试假值，建议统一改为明显假值（如 `https://example.invalid/hook`）。
- `.aoci/baseline.json` 引用 `.venv311/` 与 `.trae/skills/` 私有路径，属工具产物，公开仓库排除。
- `verify_alert_rules_acceptance.py` 为根目录临时验收脚本，归入 `scripts/` 或不公开。
- 口令模式 80 文件中绝大多数是 `password=` 这类代码标识符；需通过通用密钥扫描（§4）做最终判定。

核验命令：

```bash
# 客户标识与域名
grep -rnE 'cdf-hn\.com|dfrhn|中免' --include='*.py' --include='*.md' --include='*.html' . | grep -v '^./.git/'
# 内网 IP 命中文件清单
grep -rlE '\b(10\.[0-9]+\.[0-9]+\.[0-9]+|192\.168\.[0-9]+\.[0-9]+)\b' --include='*.py' --include='*.md' . | grep -v '^./.git/'
# 已被 git 跟踪但应排除的文件
git ls-files | grep -E '(dfrhn|production-inventory|mysql_slow_report|starfish\.yaml)'
```

---

## 3. git 历史处理方案

### 3.1 历史污染事实

| 核验项 | 结果 |
| --- | --- |
| `git log --all --oneline -S 'Fts#'` | 7 个提交命中，其中 `96d0c360` 是"清除真实凭据"提交，另有 6 个后续提交重新引入该模式 |
| `git log --all --oneline -S '10.178.8.'` | 21 个提交命中，真实 IP 在历史中反复出现 |
| `git log --all -- '*.env' '.env*'` | **空**：`.env` 从未入库（正面事实） |
| `git ls-files` 命中 `dfrhn_*.sql` | 20 个客户库 DDL 当前被跟踪 |

### 3.2 判断：必须重写历史

仅删除当前 HEAD 中的敏感文件**不充分**。git 历史可被全文检索，客户域名与真实 IP 在 21+ 个提交中可见；
`git clone` 会拿到全部历史。因此必须重写公开仓库的历史，或从一个脱敏后的单一初始提交开始。

### 3.3 双仓库迁移步骤（建议方案）

保留 `origin`（公司内部 GitLab）完整不动，新建公开仓库 `psp-iims-public`：

```bash
# 1) 从当前 HEAD 建脱敏工作分支（内部仓库内）
git switch -c opensource/base develop

# 2) 先在当前工作树完成 §2 的全部脱敏，提交为单一提交
git add -A && git commit -m "chore(opensource): 脱敏客户信息与内网资产"

# 3) 清除敏感文件在历史中的痕迹（只删这些路径，保留其余提交历史）
git filter-repo --path docs/reference/other/ --path docs/exports/ddl/ \
  --path docs/reference/mysql/mysql_slow_report/ \
  --path docs/reference/doris/deployment/ \
  --path docs/workbench/dataset.json \
  --invert-paths

# 4) 全历史字符串替换（域名/IP/客户名 → 示例值）
git filter-repo --replace-text <(cat <<'EOF'
posapi.cdf-hn.com==>example.com
possvc.cdf-hn.com==>example.com
中免海南==>示例客户
10.178.8.==>192.0.2.
EOF
)

# 5) 推送到新的公开仓库（不覆盖内部 origin）
git remote add public <公开仓库 URL>
git push public opensource/base:main
```

**替代方案（更安全，推荐给首次开源）**：不保留历史，从脱敏后的工作树创建一个**单一初始提交**
（`git checkout --orphan main` → `git add -A` → `git commit`）。优点：零历史泄露风险、操作简单；
缺点：丢失提交历史与 blame。对首次开源的内部项目，这个代价通常可接受。

**必须同步处理**：git tag（`1.1.6` 等）若含敏感提交，也需在公开仓库重新打；GitHub/GitLab 的
fork、PR、issue 缓存中的旧对象不在重写范围内，公开前需确认无历史镜像。

### 3.4 验证方法

```bash
# 全历史关键词检索，均须为空
git log --all -S 'cdf-hn.com' --oneline
git log --all -S '10.178.8.' --oneline
git log --all -S 'dfrhn' --oneline
# 全工作树检索，均须为空
git grep -nE 'cdf-hn\.com|dfrhn|中免|10\.178\.' $(git rev-list --all) | head
# 敏感路径不得再被跟踪
git ls-files | grep -E '(dfrhn|production-inventory|mysql_slow_report)' || echo OK
```

---

## 4. 凭据门禁改造

### 4.1 现状问题

`.github/workflows/server.yml:37-48` 的门禁硬编码了某个真实口令的前缀正则 `Fts#[0-9]+`。
这有两个问题：

1. **反向泄露**：把口令模式写进公开 CI 配置，等于告诉攻击者口令的结构（尽管当前 HEAD 中无完整口令）。
2. **覆盖不足**：只匹配这一个模式，无法发现其他形式的密钥、令牌、私钥、webhook token。

同文件第 104 行硬编码 `IIMS_ADMIN_PASSWORD='CiSecret123'`，虽为测试假值，但应在文档中明确标注为假值。

### 4.2 目标方案

采用 **gitleaks（历史 + 工作树扫描）+ detect-secrets（pre-commit 增量拦截）** 双层：

| 层 | 工具 | 触发时机 | 作用 |
| --- | --- | --- | --- |
| 本地提交前 | detect-secrets + pre-commit | `git commit` | 拦新增密钥，基线外的命中才报错 |
| CI 每次 PR | gitleaks detect | pull_request / push | 全历史 + 工作树扫描，发现即失败 |
| 开源发布前 | gitleaks + 人工签核 | 发布门禁 | 一次性全量审计并归档报告 |

配置草案（不覆盖现有门禁，先并行运行一个过渡期）：

```toml
# .gitleaks.toml（草案）
title = "IIMS gitleaks config"
[extend]
useDefault = true
[[rules]]
id = "iims-webhook-token"
description = "飞书/钉钉机器人 webhook 中的令牌"
regex = '''(open\.feishu\.cn/open-apis/bot/v2/hook/|oapi\.dingtalk\.com/robot/send\?access_token=)[A-Za-z0-9_-]{20,}'''
[allowlist]
paths = [
  '''tests/.*''',          # 测试假值目录，仍需人工抽检
  '''docs/prompts/.*''',   # 提示词中的脱敏示例
]
```

CI 步骤草案：

```yaml
- name: 密钥扫描
  uses: gitleaks/gitleaks-action@v2
  env:
    GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
```

**关键约束**：移除硬编码口令模式后，必须确认 `Fts#[0-9]+` 这个字符串本身也从公开仓库的
CI 配置、文档与提交历史中消失（已识别 7 个历史提交含该模式，见 §3）。

---

## 5. 开源发布前验收清单

### 5.1 机器可验证（全部必须通过）

| # | 检查项 | 命令/方式 | 通过判据 |
| --- | --- | --- | --- |
| 1 | LICENSE 与 NOTICE 就位 | `test -f LICENSE && test -f NOTICE` | 退出码 0 |
| 2 | pyproject 许可证元数据 | `grep 'license = "Apache-2.0"' pyproject.toml` | 命中 |
| 3 | 客户域名零残留 | `git grep -n 'cdf-hn.com' $(git rev-list --all)` | 空输出 |
| 4 | 客户库 DDL 零残留 | `git ls-files \| grep dfrhn` | 空输出 |
| 5 | 生产资产清单零残留 | `git ls-files \| grep production-inventory` | 空输出 |
| 6 | 内网 IP 仅存于示例段 | `git grep -nE '\b10\.178\.' $(git rev-list --all)` | 空输出 |
| 7 | 密钥扫描 | `gitleaks detect --no-git` | 0 项发现 |
| 8 | 测试全绿 | `python -m pytest -q --ignore=tests/test_ui.py` | 189 个测试文件全部通过 |
| 9 | Qt 边界 | 现有 CI 的 grep 门禁 | 空输出 |
| 10 | 默认巡检目标为示例值 | `python -c "from iims.core.config import default_targets; print(default_targets()[0])"` | 不含客户域名/客户名 |

### 5.2 人工签核（必须有签核人与日期）

| # | 签核项 | 责任角色 |
| --- | --- | --- |
| 1 | 客户书面授权：允许以示例形式披露系统拓扑与指标口径 | 客户成功 / 法务 |
| 2 | 公司法务确认 Apache-2.0 选型与 NOTICE 内容 | 法务 |
| 3 | PySide6 授权路径确认（若未来公开分发桌面端二进制） | 法务 |
| 4 | 28 张用户手册截图逐张核验无内网信息 | 文档负责人 |
| 5 | 公开仓库无历史镜像、fork 或缓存泄露 | 仓库管理员 |
| 6 | CHANGELOG / README 中不含内部仓库地址与 Jenkins 地址 | 发布负责人 |

---

## 6. 未决事项

1. **许可证最终选型**尚未拍板（推荐 Apache-2.0，需法务确认）。
2. **历史重写 vs 单一初始提交**尚未选择（推荐后者用于首次开源）。
3. **客户授权范围**未知：若客户不允许披露任何拓扑信息，则 `docs/designs/` 中大量设计稿也需重写或移出。
4. **公开仓库托管平台**未定（GitHub / Gitee / 自建 Forgejo），影响 CI 与发布链路设计。
5. **项目名称**：`iims` 为通用缩写，需在目标平台核验同名包/仓库冲突，并考虑商标检索。

以上未决事项应在提示词 1 的执行评审会上明确，再进入提示词 2（仓库结构整理）。
