# IIMS Apache-2.0 开源执行提示词集（基于 2.0.0 现状核验）

> 生成日期：2026-11-23
> 核验对象：HEAD `82f24851`（develop，2.0.0 起仅服务端形态）
> 前置方案：[`docs/plans/2026-11-23-open-source-compliance-plan.md`](../plans/2026-11-23-open-source-compliance-plan.md)
> **许可证已拍板：Apache-2.0**（合规方案 §1.3 的推荐被采纳，选型不再是未决事项）。
>
> 与 [`docs/prompts/2026-11-23-open-source-readiness-prompts.md`](2026-11-23-open-source-readiness-prompts.md)
> 的关系：那份 8 条提示词基于 HEAD `2e62c83e`，其中部分事实已被两次提交推翻——
> 2.0.0 单包化（`aad2f379`：`iims/core` 并入 `iims_server`、桌面端 / CLI / PySide6 整体移除）与
> 默认巡检清单脱敏（`209cb0c6`：46 项真实客户生产目标 → 6 项 RFC 2606 示例）。
> **执行时以本文件核验过的现状为准**；旧文件保留作评估存档。
>
> **2026-11-23 拍板补记**：① 版权主体 = **个人**（`xingchang.zhang`）；② 公开平台 = **Gitee**；
> ③ 公开仓项目名 = **`iims`**；④ 客户书面授权**暂无**——按「未授权即最严」口径执行；
> ⑤ PyPI 发布未拍板（默认首版不发，只发 Gitee Release + 镜像）；⑥ 历史取舍按
> **orphan 单一初始提交**执行（如需保留历史请在生成公开仓前提出）。
> 提示词 1 与提示词 5 的主体产出已于当日执行完成（见 §0.1 与附 A）。

---

## 0. 现状核验（执行前必读，全部于 2026-11-23 在 HEAD `82f24851` 逐项验证）

### 0.1 已完成，不要再做

| 事项 | 证据 |
| --- | --- |
| 默认巡检清单脱敏（原 P0 最高优先级） | `209cb0c6`：`_DEFAULT_TARGETS_SPEC` 46 项真实客户目标 → 6 项示例；`tests/test_config.py:58` 现有反断言 `cdf-hn.com not in t.url`（**这条守护断言必须保留**） |
| PySide6 / Nuitka / desktop extra 授权障碍 | 2.0.0 已整体移除桌面端与独立 CLI；`pyproject.toml` 无 desktop extra；NOTICE 不再需要单列 PySide6 |
| README 已按服务端形态改写 | `README.md:8-9` 明确 2.0.0 只保留服务端 |
| Dockerfile 对已删除包的引用 | `82f24851` 已修 |
| **提示词 1：许可证三件套（2026-11-23 已执行）** | `LICENSE`（Apache-2.0 全文，版权行 `Copyright 2026 xingchang.zhang`）、`NOTICE`（运行时依赖清单 + certifi MPL-2.0 / paramiko LGPL-2.1 义务说明）、`pyproject.toml`（license + classifiers + license-files） |
| **提示词 5：社区治理文件（2026-11-23 已执行）** | `CONTRIBUTING.md` / `CODE_OF_CONDUCT.md` / `SECURITY.md` / `ROADMAP.md` / `.gitee/ISSUE_TEMPLATE.md` / `.gitee/PULL_REQUEST_TEMPLATE.md` 就位；README「使用」节改为「快速开始（5 分钟）」（修正陈旧的 `run` / 8000 端口写法 → `serve` / 127.0.0.1:8642，与 cli.py 实际一致）并新增「许可证与社区」节；`AGENTS.md` §1 增加许可证声明。**剩余**：28 张截图核验重拍；README 仍链接的内部专用文档（`RELEASE.md` / `docs/dev/prod-deploy.md` / `server-ops.md`）在公开仓需替换或去链 |
| **提示词 2 核心：脱敏出库 + gitleaks 门禁（2026-11-23 已执行）** | 45 个敏感文件归档出库（`~/iims-internal-archive/2026-11-23-desensitize/`）；`Fts#` 门禁删除、`.gitleaks.toml` 就位；`.py` 内 24 处客户标识 → 示例值（守护断言保留）；详见 `docs/plans/2026-11-23-desensitize-execution-report.md` |

### 0.2 仍缺失（本提示词集的目标）

| # | 事项 | 核验命令 / 证据 |
| --- | --- | --- |
| 1 | 无 `LICENSE` / `NOTICE`；`pyproject.toml` 无 license 字段 | `ls LICENSE NOTICE`（均不存在）；`grep -n license pyproject.toml`（空输出） |
| 2 | 客户库 DDL 仍被跟踪（20 个 `dfrhn_*.sql`） | `git ls-files \| grep dfrhn` |
| 3 | 生产资产与审计文档仍被跟踪 | `git ls-files docs/reference/other/`：`production-inventory.md`（29 台生产机）、`prod-*.md` ×5、`2026-11-18-possvc-*.md`、`vector-ngx-dfr-*.toml` ×2、`posstore-offline-win7-tls.conf` |
| 4 | 真实慢 SQL 样例仍被跟踪 | `git ls-files docs/reference/mysql/mysql_slow_report/`（3 个文件，含 SQL 原文） |
| 5 | 生产部署参数仍被跟踪 | `git ls-files docs/reference/doris/deployment/`（5 个文件）；另 `docs/reference/starfish.yaml` |
| 6 | workbench 数据含客户标识 | `git ls-files docs/workbench/`（`dataset.json` / `data-sources.json` 等 4 个） |
| 7 | `.py` 内残留客户标识 24 处 | `grep -rn "cdf-hn\|dfrhn" --include="*.py" iims_server/ tests/`：`iims_server/api_call_stats.py:7`、`web/routes_api_stats.py:7`、`dao/projects.py:763`、`db_tools/sqlgen.py:106`（文档字符串示例），`tests/` 下 20 处（`possvc-offline.cdf-hn.com`、`dfrhn_pos_test`、`dfrhn_db` 等假值但用真名） |
| 8 | CI 硬编码口令模式门禁 | `.github/workflows/server.yml:40-46`：`grep -rnE 'Fts#[0-9]+'`——反向泄露口令结构 |
| 9 | git 历史污染 | `git log --all --oneline -S 'Fts#'`（8 个提交）；`git log --all --oneline -S '10.178.8.'`（22 个提交） |
| 10 | 内网域名 `tcc-cloud` 散布 | `git grep -l "tcc-cloud"`：`AGENTS.md`、`CHANGELOG.md:6`（内网镜像地址 + Jenkins/master 描述）、`Jenkinsfile`（整个文件是内部 CI）、`RELEASE.md:97`（内网仓库地址）、`docker-compose.yml:4`（`docker.tcc-cloud.com/psp/iims` 镜像）、`docs/dev/image-build-guide.md`、`docs/dev/prod-*.md`、`docs/plans/2026-09-16-docker-deployment-plan.md`、`docs/user-guide/*.html/md`、`docs/reference/doris/deployment/*` |
| 11 | CI 四处既有缺陷 | `server.yml` 第 4、6 行两个 `on.push` 键（后者覆盖前者）；第 99-100 行端口门禁要求 `127.0.0.1:8642:8642` 而 `docker-compose.yml:65` 实为 `0.0.0.0:8642:8642`；release job 匹配 `refs/tags/v*` 而现有 tag 为 `0.4.0 / 1.0.0 / 1.1.6`（无 v 前缀）；release 附件指向 `docs/2026-09-16-docker-deployment-plan.md`（实际在 `docs/plans/` 下） |
| 12 | `Jenkinsfile:8` 硬编码 `appVersion = "1.1.6"` | 违反「版本号唯一来源是 `iims_server/__init__.py`」；但 Jenkinsfile 本身是内部 CI，见提示词 2 的处置 |
| 13 | 无 lint / formatter | `README.md:257` 与 `AGENTS.md` §6 均明写「没有配置 linter / formatter」 |
| 14 | 社区治理文件全缺 | `CONTRIBUTING.md` / `CODE_OF_CONDUCT.md` / `SECURITY.md` / `.github/ISSUE_TEMPLATE/` / PR 模板均不存在 |
| 15 | 工具私有产物入库 | `.aoci/` 4 个文件被跟踪；根目录临时脚本 `verify_alert_rules_acceptance.py` |
| 16 | 用户手册 28 张截图未核验 | `ls docs/user-guide/user-manual/images/ \| wc -l` → 28 |

### 0.3 相对旧提示词文档的关键差异（执行者必读）

1. **路径全部变更**：`iims/core/config.py` → `iims_server/core/config.py`；版本号唯一来源是
   `iims_server/__init__.py`（`pyproject.toml` 用 `dynamic = ["version"]` 读取，dist 包名仍为 `iims`）。
2. **测试规模**：171 个 `tests/test_*.py`（桌面端移除后从 189 降下来），全离线，不得连真实库 / 发真实请求。
3. **形态只有服务端**：社区文档、Issue 模板里不再出现「桌面端 / CLI」选项。
4. **Jenkins 链路是内部资产**：`Jenkinsfile`、`RELEASE.md`、`docs/dev/prod-deploy.md`、
   `docs/dev/prod-release-update.md` 默认不进公开仓库；公开仓库的发布链路走 GitHub Actions（或所选平台的 CI）。

---

## 提示词 1 / P0：Apache-2.0 许可证落地（✅ 已于 2026-11-23 执行，留档备查）

```text
你是开源合规工程师。仓库路径：/Users/zhangxc/.zcode/worktrees/fcea/psp-iims（develop 分支）。
许可证已拍板 Apache-2.0，请完成许可证三件套落地，不要做任何其他重构。

已核验现状：
- 根目录无 LICENSE / NOTICE；pyproject.toml 无 license 字段。
- dist 包名 "iims"，dynamic version 读自 iims_server/__init__.py——不要动版本机制。
- 运行时依赖（pyproject [project] dependencies + server extra）：requests(Apache-2.0)、
  certifi(MPL-2.0)、PyMySQL(MIT)、redis(MIT)、cryptography(Apache-2.0 OR BSD-3-Clause 双许可)、
  fastapi(MIT)、uvicorn(BSD-3-Clause)、jinja2(BSD)、APScheduler(MIT)、itsdangerous(BSD)、
  python-multipart(Apache-2.0)、paramiko(LGPL-2.1)、openpyxl(MIT)、bcrypt/pynacl(Apache-2.0)。
  2.0.0 起无 PySide6 / Nuitka，不涉及桌面授权。
- test / browser extra（pytest、httpx、playwright、pytest-playwright）不在运行时闭包内。

请产出：
1. 根目录 LICENSE：Apache-2.0 全文（canonical 英文文本，逐字复制，不改写）。
   版权行已拍板为个人：`Copyright 2026 xingchang.zhang`（如需改署名形式，
   直接同步改 LICENSE 与 NOTICE 中的同名行即可）。
2. 根目录 NOTICE：项目名与版权占位 + 依赖许可证清单表（依赖名 / 版本范围 / 许可证 / 主页），
   对 certifi（MPL-2.0，文件级 copyleft）写明「未修改其源码，仅作为依赖分发，保留其许可证文本」；
   对 paramiko（LGPL-2.1）写明「以动态链接方式使用、未修改其源码，可通过 pip 替换该依赖」。
3. pyproject.toml：`license = "Apache-2.0"`、`license-files = ["LICENSE", "NOTICE"]`
   （按当前 setuptools 支持的字段名实测调整）、license classifier、
   `Programming Language :: Python :: 3.11` 等分类器。
4. README.md 顶部加一行许可证徽标说明（纯文本或 shields 徽标均可），并写明
   「第三方依赖各自的许可证见 NOTICE」。
5. 同步更新 AGENTS.md：在合适位置补一行「许可证 Apache-2.0，LICENSE/NOTICE 是唯一权威」。

约束：
- Apache-2.0 文本绝不能手抄改写，必须从 https://www.apache.org/licenses/LICENSE-2.0.txt 原样获取。
- 不修改任何业务代码；`python -m pytest -q` 必须保持全绿（171 个测试文件）。
- 交付说明无待拍板项（版权主体已拍板为个人，见附 A）。
```

---

## 提示词 2 / P0：全量脱敏（🔶 核心已于 2026-11-23 执行，剩余见执行进度注记）

> **执行进度（2026-11-23 晚）**：已完成 = A 类 45 文件归档出库（`~/iims-internal-archive/2026-11-23-desensitize/`，
> 含 21 个 DDL、生产清单与审计报告、慢 SQL 样例、Doris 部署参数、starfish.yaml、workbench 数据）、
> D 类 `Fts#` 门禁替换为 gitleaks（`.gitleaks.toml` 就位）、B 类 `.py` 残留 24 处清理
> （`dfrhn_*→demo_*`、`possvc-offline.cdf-hn.com→demo-offline.example.com`、marmot→example；
> `tests/test_config.py:58` 守护断言保留）、设计稿 2 处死链修复、`docs/reference/other/` 墓碑 README。
> 执行报告：`docs/plans/2026-11-23-desensitize-execution-report.md`。
> **剩余**：B 类文档面全量清洗（CHANGELOG / user-guide / designs / AGENTS 的 tcc-cloud 与内网 IP）、
> compose 镜像地址占位（顺延至提示词 3，避免影响内部部署）、E 类 28 张截图核验；
> C 类内部专用文件（Jenkinsfile / RELEASE.md / prod-\* 文档 / .aoci）**留在内部仓**，只在
> 提示词 3 的 orphan 公开分支上排除——不要从 develop 删除。

```text
你是信息安全与合规脱敏工程师。仓库路径：/Users/zhangxc/.zcode/worktrees/fcea/psp-iims。
目标：让工作树（HEAD 快照）达到「可拷出公开」状态。默认巡检清单已脱敏（209cb0c6），不要重复做。

已核验的残留清单（动手前先逐项复核一遍，以实际 grep 结果为准）：
A. 必须从 git 跟踪中移除（git rm，文件移入仓库外的内部目录归档，绝不直接 rm 丢数据）：
   - docs/exports/ddl/ 下 20 个 dfrhn_*.sql（客户全库 DDL）
   - docs/reference/other/production-inventory.md（29 台生产机 IP / vSphere / ESXi / 存储池）
   - docs/reference/other/prod-*.md ×5、2026-11-18-possvc-*.md（生产审计 / 上线检查 / 排障）
   - docs/reference/other/vector-ngx-dfr-*.toml ×2、posstore-offline-win7-tls.conf（生产配置）
   - docs/reference/mysql/mysql_slow_report/ 全部 3 个文件（真实慢 SQL 原文）
   - docs/reference/doris/deployment/ 全部 5 个文件（生产 Doris 部署参数）
   - docs/reference/starfish.yaml（客户系统配置）
   - docs/workbench/ 下 dataset.json / data-sources.json（客户标识数据源）
B. 必须脱敏替换（保留文件与结构，换成 RFC 2606 / RFC 5737 示例值）：
   - iims_server/ 下 4 处文档字符串：api_call_stats.py:7、web/routes_api_stats.py:7 的
     「dfrhn_db.log_record」→「示例库 log_record」等中性描述；dao/projects.py:763、
     db_tools/sqlgen.py:106 的示例文字同步改。
   - tests/ 下约 20 处：possvc-offline.cdf-hn.com → demo.example.com；
     dfrhn_pos_test / dfrhn_member_test / dfrhn_db → demo_pos / demo_member / demo_db 等假名。
     tests/test_config.py:58 的反断言（cdf-hn.com not in t.url）保留并加强。
   - docker-compose.yml:4 的 image 行 docker.tcc-cloud.com/psp/iims → 占位符
     `<<REGISTRY>>/iims:${IIMS_VERSION:-2.0.0}`（平台已拍板 Gitee，但 Gitee 无自带镜像仓，
     候选阿里云 ACR 个人版或 Docker Hub，`<<REGISTRY>>` 待拍板后替换）。
   - CHANGELOG.md:6 开头的发布机制段（Jenkins / master / 内网镜像地址）→ 改为中性描述
     或删除，历史版本条目逐条检查。
   - docs/user-guide/ 的 .md 与 .html 中内网域名/客户名 → 示例值。
   - docs/designs/、docs/dev/、docs/plans/、docs/prompts/ 中 grep 命中的内网 IP、
     客户名、tcc-cloud 域名 → 示例值（设计稿里的拓扑逻辑保留，只换地址）。
   - AGENTS.md 中的 tcc-cloud / forgejo 内网地址 → 「公司内网 GitLab」「本机备份镜像」等
     中性表述（这份文档对外是贡献者规范蓝本，不能带内网地址）。
C. 必须整体不进公开仓库（从工作树移除并在提示词 3 中排除出公开仓）：
   - Jenkinsfile（内部 CI，硬编码内网 registry 与 credentialsId）
   - RELEASE.md、docs/dev/prod-deploy.md、docs/dev/prod-release-update.md、
     docs/dev/image-build-guide.md、docs/plans/2026-09-16-docker-deployment-plan.md（内部运维）
   - .aoci/ 全部 4 个跟踪文件（加入 .gitignore）
   - 根目录 verify_alert_rules_acceptance.py（移入 scripts/ 或归档出库）
   - docs/reference/other/、docs/exports/ddl/ 整目录清空后保留 README 占位说明
     「内部生产资料不出库」
D. CI 口令门禁替换：.github/workflows/server.yml 第 40-46 行的 `grep -rnE 'Fts#[0-9]+' …`
   门禁整体删除，换成 gitleaks：CI 步骤用 gitleaks/gitleaks-action（或直接跑
   gitleaks detect --no-git），并新增 .gitleaks.toml（extend useDefault + 自定义
   飞书/钉钉 webhook token 规则 + tests/ 白名单）；同步删除全仓所有 `Fts#` 字面量。
   （注意：该口令模式在 git 历史中仍有 8 个提交，历史处理归提示词 3，本条只管工作树。）
E. 逐张核验 docs/user-guide/user-manual/images/ 下 28 张 PNG：用 Read 工具逐张查看，
   凡截图里出现真实域名 / IP / 主机名 / 客户系统名的，登记到交付清单标注「需重拍」，
   不要试图用图像处理抹除。

约束：
- 客户书面授权**暂无**（2026-11-23 拍板）：删除类清单必须全部执行；B 类中无法通用化的
  含真实拓扑稿件（按真实客户环境写的部署 / 排障记录）宁可整体移入内部归档，
  也不保留"脱敏版"——未授权默认禁止公开（合规方案 §1.3 边界说明）。
- 只动敏感内容，绝不顺手重构、不改任何阈值 / 口径 / verdict 逻辑（AGENTS.md §4）。
- 删除与移动必须先归档到仓库外的指定目录（如 ~/iims-internal-archive/，在交付说明里给出路径）。
- 每完成一类跑一遍 `.venv311/bin/python -m pytest -q`，保持全绿；测试断言的改动
  仅限假值替换，不得删除测试用例。
- 交付一份 docs/plans/2026-11-23-desensitize-execution-report.md：逐文件动作表
  （删除 / 脱敏 / 保留）、替换前后对照、剩余风险、pytest 结果。
- 完成后用以下命令自检，输出必须为空：
  git grep -nE 'cdf-hn\.com|dfrhn|中免|10\.178\.|tcc-cloud|Fts#' -- . ':!docs/plans/2026-11-23-open-source-compliance-plan.md' ':!docs/prompts/2026-11-23-*' ':!docs/plans/2026-11-23-desensitize-execution-report.md'
  （合规方案与提示词文档本身含检索关键词，公开仓生成时一并排除或替换，见提示词 3。）
```

---

## 提示词 3 / P0：git 历史处理与公开仓库生成

```text
你是版本控制与发布安全工程师。仓库路径：/Users/zhangxc/.zcode/worktrees/fcea/psp-iims。
前置：提示词 1（许可证）、提示词 2（脱敏）已完成并通过自检。

已核验事实：
- 内部完整仓库必须保留：origin（公司内网 GitLab）与 forgejo（本机备份）都不动。
- 公开仓历史含污染：git log --all -S 'Fts#' 命中 8 个提交、-S '10.178.8.' 命中 22 个提交。
- 现有 tag：0.4.0 / 1.0.0 / 1.1.6（无 v 前缀），其中历史提交含敏感内容。
- 首次开源，方案已拍板为「orphan 单一初始提交」（合规方案 §3.3 替代方案）：不重写、
  不携带任何历史，从脱敏后的工作树新建无父提交。

请产出并执行（每一步前先给出将执行的命令清单供核对，涉及 push 的步骤必须停下等人工确认）：
1. 在内部仓库新建归档分支保存执行前快照：git branch internal/archive-pre-opensource。
2. 用 git checkout --orphan public-main 建无历史分支；对照提示词 2 的 C 类清单
   确认内部专用文件（Jenkinsfile / RELEASE.md / docs/dev/prod-* / .aoci / 敏感文档等）
   不在工作树；补齐公开仓需要的文件（LICENSE / NOTICE / CONTRIBUTING 等若尚未生成则标注 TODO）。
   同时生成公开仓专用 .gitignore 追加段与 docs/prompts/、docs/plans/ 中含检索关键词
   （cdf-hn / dfrhn / 10.178. / Fts# / tcc-cloud）的存量方案文档的处置：
   默认整体排除出公开仓（它们是内部决策记录），公开仓只保留面向社区的文档。
3. 在 orphan 分支上 git add -A && git commit 生成单一初始提交，提交信息注明
   「基于内部版本 2.0.0 脱敏开源初始提交（不含历史）」。
4. 验证（公开分支范围内全部必须为空）：
   git grep -nE 'cdf-hn\.com|dfrhn|中免|10\.178\.|tcc-cloud|Fts#|jenkins-git' public-main
   gitleaks detect --no-git（在公开分支工作树上）
5. 产出公开仓生成手册 docs/plans/2026-11-23-public-repo-runbook.md：
   - 建公开远端：**Gitee（已拍板）**，仓库路径 `https://gitee.com/<GITEE_USER>/iims`
     （账号待定）；注意 Gitee 公开仓库需实名认证、新建公开仓要经平台人工审核，
     手册里写明「审核通过前仓库对外不可见」的预期；git remote add public <URL>、
     git push public public-main:main 的步骤；
   - tag 策略：公开仓按 vX.Y.Z 重新打轻量 tag 指向初始提交（首个公开版本建议 v2.0.0，
     与内部版本号对齐并体现不兼容断代）；
   - 「内部完整仓库 / 公开脱敏仓库」的双仓日常同步流程：内部 develop 每次发版时，
     按同样的 orphan 快照流程刷新公开 main（给出一页纸操作序列）；
   - 验证与回滚步骤。
6. 不执行任何 push；不修改 origin / forgejo 的任何分支与 tag；不动内部历史。

约束：操作前 git stash list 与工作树必须干净；每一步先备份（git branch 快照）；
涉及删除已跟踪文件的步骤必须与提示词 2 的归档目录对得上，公开分支上不存在的文件
在内部 develop 上必须仍然存在。
```

---

## 提示词 4 / P1：CI 修复与质量门禁（面向社区协作）

```text
你是 CI/CD 工程师。仓库路径：/Users/zhangxc/.zcode/worktrees/fcea/psp-iims。
前置：提示词 2 已完成（Fts# 门禁已换成 gitleaks）。以下四处缺陷已在 2026-11-23 核验，
动手前先复核行号（文件可能已被提示词 2 修改）。

缺陷清单（.github/workflows/server.yml）：
1. 第 4、6 行出现两个 on.push 键：一个 branches:[develop]，一个 tags:['v*']。
   YAML 后键覆盖前键，push 到 develop 不触发 CI。合并为一个 on 块：
   push: branches:[develop], tags:['v*'] + pull_request。
2. 第 99-100 行门禁要求 docker-compose.yml 为 127.0.0.1:8642:8642，实际是 0.0.0.0:8642:8642。
   判断哪个是正确目标并统一（建议：公开部署默认绑 127.0.0.1 更安全，通过 compose 注释说明
   反代同机部署时如何改绑定；若维持 0.0.0.0 则改门禁并说明理由）。
3. release 附件指向 docs/2026-09-16-docker-deployment-plan.md，实际文件在 docs/plans/ 下
   （且该文档按提示词 2 属内部文档不出库）——改指向公开仓真实存在的部署文档或删除该附件。
4. release job 匹配 refs/tags/v*，现有 tag 无 v 前缀且不进公开仓。统一公开仓 tag 规范为
   vX.Y.Z（首版 v2.0.0），同步 CHANGELOG.md 与 release workflow 的描述。

质量门禁建设：
5. 接入 ruff 同时承担 lint + format（README.md:257 与 AGENTS.md §6 现写「没有配置
   linter / formatter」，接入后两处同步改写，避免文档教人错误事实）。存量代码首次接入用
   过渡策略：先 ruff check 仅对新增/改动文件生效（pre-commit + CI diff 模式），全量清理
   单独立项，避免一次上千条告警。
6. pytest 覆盖率采集（pytest-cov + 覆盖率报告上传），门禁阈值按当前实测基线设定，
   不要凭空定 80%。
7. pip-audit 依赖漏洞扫描 + gitleaks 密钥扫描（提示词 2 已加，这里确认在 PR 与 push 双触发）。
8. 版本一致性校验脚本 scripts/check_version_consistency.py：核对
   iims_server/__init__.py 的 __version__、pyproject dynamic 读取、CHANGELOG 最新条目、
   docker-compose.yml 的 IIMS_VERSION 默认值四处一致（Jenkinsfile 属内部资产不校验），
   接入 CI 门禁。
9. 分支保护建议写进 docs/dev/ci-cd.md（公开仓 main 禁直推、至少 1 人 review、CI 全绿可合并）；
   该文档同时给出每条门禁的本地复现命令。

约束：171 个离线测试必须全绿；不引入真实数据库 / 真实网络请求；不发明项目里不存在的工具；
内部 Jenkins 链路不进公开仓，公开发布链路（tag → 测试 → 构建 sdist/wheel → Release）
在本仓 workflow 内完成即可，PyPI 发布是否开放留 TODO 给人工拍板；
**公开平台已拍板 Gitee**（不跑 GitHub Actions）：门禁以 `scripts/check_opensource_gate.sh`
本地脚本 + gitleaks 为准，Gitee Go 流水线（`.workflow/`）可选接入；
`.github/workflows/` 保留作可移植定义（未来镜像到其他平台仍可用），并在文档标注该前提。
```

---

## 提示词 5 / P2：对外文档与社区治理（✅ 主体已于 2026-11-23 执行）

> 已完成：六份治理文件（CONTRIBUTING / CODE_OF_CONDUCT / SECURITY / ROADMAP /
> `.gitee/` 两份模板）+ README「快速开始（5 分钟）」与「许可证与社区」节。
> 剩余：28 张截图核验重拍；README 对内部专用文档（RELEASE.md / prod-deploy.md /
> server-ops.md）的链接在公开仓的替换或去链；CoC / SECURITY 举报邮箱占位符填写。

```text
你是开发者关系与文档工程师。仓库路径：/Users/zhangxc/.zcode/worktrees/fcea/psp-iims。
前置：提示词 1-4 已完成。项目 2.0.0 起只有服务端形态（无桌面端 / CLI / PySide6），
所有对外文档不得再出现这两个选项。文案一律中文。

现状资产与问题：
- README.md（约 18KB）功能罗列详尽且已按服务端形态改写，但没有「陌生人 5 分钟跑通」路径；
- AGENTS.md 约 93KB，事实密度高但面向 AI 代理，外部人无法直接消费；
- docs/user-guide/ 有用户手册与 28 张截图（截图按提示词 2 的核验结论处理）；
- docs/designs/v1.1-api-spec.md 是现成的 REST 契约；OpenAPI Token 已实现（Bearer + cookie 双认证）。

请产出：
1. README 改造：顶部一句话定位 + 功能亮点（服务端巡检 HTTPS/MySQL/Redis/Doris/主机/
   Flink CDC/RocketMQ/K8s + 趋势告警 + SMTP + AI 解读）+ 5 分钟 Quickstart：
   git clone → pip install -e '.[server]' → iims-server init-admin → 启动 → 登录建项目 →
   把第一个检查目标指向 https://example.com 跑一次巡检看到报告。全程不得要求 VPN、
   真实数据库、真实中间件。保留既有详细功能说明作为下半篇。
2. CONTRIBUTING.md：从 AGENTS.md 提炼对外版本——环境搭建（Python 3.11+、extras 说明）、
   硬性边界（core 绝不 import Qt；测试绝不连真实库 / 发真实请求；会落盘的测试先重定向数据目录；
   路径按现值计算；阈值每类只有一个来源）、提交与 PR 规范（Conventional Commits，参照现有
   git log 前缀风格）、「如何新增一个巡检项」操作手册。每条规则说明「为什么」并引用
   AGENTS.md 具体章节作为出处。注意：内部 GitLab / forgejo / pushboth 等内网信息替换为
   通用的 fork + PR 流程描述。
3. CODE_OF_CONDUCT.md：Contributor Covenant v2.1 中文版 + 举报渠道占位（<<CONTACT>>）。
4. SECURITY.md：支持的版本线、漏洞报告渠道（禁用公开 Issue，留占位邮箱）、响应时间承诺
   （单人维护阶段承诺保守值）、已知安全边界诚实披露（本地密码哈希不是加密边界、
   SQLite 明文落盘的口径、AI 只做解读层不参与判定、OpenAPI Token 只挂只读 GET 路由、
   /api/agent/* 令牌体系独立）。
5. .github/ISSUE_TEMPLATE/：bug_report.yml / feature_request.yml / question.yml，
   字段贴合服务端形态（版本号、部署方式 docker/pip、是否可在离线最小环境复现、相关日志）。
6. .github/PULL_REQUEST_TEMPLATE.md：变更摘要、关联 Issue、测试证据（贴 pytest 输出）、
   是否触碰阈值口径 / 迁移 / 权限边界的自查表、文档同步情况。
7. docs/public/ROADMAP.md：从 docs/plans/2026-11-13-v1.2-roadmap-planning.md 提炼对外路线图，
   区分已发布 / 进行中 / 计划中 / 探索中，季度粒度、不承诺日期；内部尚未拍板的决策点
   （D1-D5）不得对外承诺，标注为「探索中」。过滤所有客户特定需求与内部决策细节。
8. 文档一致性守卫：新增 CI 步骤或脚本校验 README/CONTRIBUTING 中出现的命令可执行
   （至少做路径与入口名拼写检查），防止文档与代码漂移。

约束：所有承诺按「当前主要由单人维护」的事实给保守值；不得出现任何内部客户名、
内网地址、生产环境细节；每份文档写完后用「第一次来的贡献者」视角自检一遍点击链路。
```

---

## 提示词 6 / P0 出口：开源发布验收门禁

```text
你是发布门禁审计员。仓库路径：/Users/zhangxc/.zcode/worktrees/fcea/psp-iims（orphan 公开分支）。
前置：提示词 1-5 全部完成。请产出 docs/plans/2026-11-23-opensource-release-gate.md，
把下列检查做成可重复执行的脚本 scripts/check_opensource_gate.sh（机器项）+ 签核表（人工项），
并实际运行一次，逐项贴出结果。任何机器项不通过都算门禁失败，不得放行。

机器项（全部必须通过）：
1. test -f LICENSE && test -f NOTICE
2. pyproject.toml 含 license = "Apache-2.0" 与 license-files
3. 公开分支全量文本检索为空：git grep -nE 'cdf-hn\.com|dfrhn|中免|10\.178\.|tcc-cloud|Fts#|jenkins-git|forgejo'
   （白名单：docs/prompts/ 与 docs/plans/ 下的本提示词集与合规方案若被保留，必须逐一确认
   其中关键词仅为检索模式而非真实资产，否则排除出公开分支）
4. git ls-files 中不含：dfrhn_*.sql、production-inventory、mysql_slow_report、
   docs/reference/other/、docs/workbench/dataset.json、Jenkinsfile、RELEASE.md、.aoci/
5. gitleaks detect --no-git 零发现
6. .venv311/bin/python -m pytest -q 全绿（171 个测试文件）
7. 现有 Qt/包边界门禁（AGENTS.md §2 的 grep 规则 + tests/test_server_package.py）通过
8. 默认巡检目标为示例值：python -c "from iims_server.core.config import default_targets; …"
   断言不含任何非 RFC 2606 域名
9. CI workflow 语法有效（actionlint 或 yaml 解析）；on.push 只出现一次
10. 版本一致性脚本通过（iims_server/__init__.py / pyproject / CHANGELOG / compose 四处）

人工签核表（每项留 签核人 / 日期 两列，AI 只能列清单不能代签）：
1. 客户书面授权：允许以示例形式披露系统拓扑与指标口径（客户成功 / 法务）
2. 公司法务确认 Apache-2.0 选型、LICENSE 版权主体名称、NOTICE 内容（法务）
3. 28 张用户手册截图逐张核验或重拍完成（文档负责人）
4. 公开仓库平台与仓库命名拍板；公开后 48 小时内无人举报历史镜像 / fork 泄露（仓库管理员）
5. CHANGELOG / README 无内部仓库地址与 Jenkins 地址（发布负责人）
6. PyPI 发布与 GitHub Release 权限归属拍板（项目负责人）

约束：脚本必须幂等、退出码 0/1 可当 CI 门禁；输出用中文；对无法机器验证的项
明确标注「人工」而不是静默跳过。
```

---

## 附 A：拍板结果与剩余未决（2026-11-23 更新）

| # | 事项 | 结果 |
| --- | --- | --- |
| 1 | 版权主体名称 | ✅ 已拍板：**个人**——LICENSE / NOTICE 署 `Copyright 2026 xingchang.zhang` |
| 2 | 公开托管平台 | ✅ 已拍板：**Gitee**——实名认证 + 公开仓人工审核；CI 用本地门禁脚本（Gitee Go 可选） |
| 3 | 公开仓项目名 | ✅ 已拍板：**`iims`**（dist 名不变；公开前在 Gitee 核验重名） |
| 4 | 客户授权范围 | ⚠️ **暂无授权**——最严口径：删除清单全执行；无法通用化的真实拓扑稿件不入公开仓 |
| 5 | PyPI 是否发布 | ⏳ 未拍板——默认首版不发，只发 Gitee Release + 镜像 |
| 6 | 历史取舍确认 | ✅ 按 **orphan 单一初始提交**执行（公开仓无 blame / 历史，内部仓完整保留） |
| 7 | 镜像仓（compose 的 `<<REGISTRY>>`） | ⏳ 未拍板——候选阿里云 ACR 个人版 / Docker Hub |
| 8 | CoC / SECURITY 举报邮箱 | ⏳ 未拍板——两处 `TODO` 占位，**公开前必填** |

## 附 B：依赖许可证清单（NOTICE 素材，实测于本环境 importlib.metadata，2026-11-23）

| 依赖 | 许可证 | 类别 | NOTICE 义务 |
| --- | --- | --- | --- |
| requests | Apache-2.0 | 宽松 | 保留 NOTICE |
| certifi | MPL-2.0 | 弱 copyleft（文件级） | 未修改源码则保留其许可证文本；建议单列说明 |
| PyMySQL | MIT | 宽松 | 保留版权声明 |
| redis | MIT | 宽松 | 保留版权声明 |
| cryptography | Apache-2.0 OR BSD-3-Clause | 宽松（双许可） | 任选其一保留声明 |
| fastapi | MIT | 宽松 | 保留版权声明 |
| uvicorn | BSD-3-Clause | 宽松 | 保留版权声明 |
| jinja2 | BSD | 宽松 | 保留版权声明 |
| APScheduler | MIT | 宽松 | 保留版权声明 |
| itsdangerous | BSD | 宽松 | 保留版权声明 |
| python-multipart | Apache-2.0 | 宽松 | 保留 NOTICE |
| paramiko | LGPL-2.1 | 弱 copyleft | 动态链接 + 未修改源码 + 提供可替换说明 |
| openpyxl | MIT | 宽松 | 保留版权声明 |
| bcrypt / pynacl | Apache-2.0 | 宽松 | 保留 NOTICE |
| pytest / httpx / playwright（test、browser extra） | 执行时按 importlib.metadata 复核 | 非运行时闭包 | 建议列明但不强制 |

> 2.0.0 起 PySide6（LGPLv3 / GPLv3 / 商业）已随桌面端移除，不再是 NOTICE 事项。
