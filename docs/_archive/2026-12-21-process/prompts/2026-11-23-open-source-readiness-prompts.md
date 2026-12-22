# IIMS 开源就绪度评估与改造提示词集

> 生成日期：2026-11-23
> 评估对象：`psp-iims`（当前 HEAD `2e62c83e`，develop 分支）
> 用途：本文分两部分——第一部分是基于仓库真实现状的**开源就绪度评估**，第二部分是 8 条**可直接复制使用的提示词**，按依赖顺序覆盖开源前置改造的全部方向。

---

## 第一部分：开源就绪度评估

### 1. 结论

**当前不具备立即开源条件。** 阻断项不在工程能力，而在**法律合规与信息泄露面**：仓库无许可证，且 `docs/` 内含客户生产环境的完整资产清单与数据库 DDL。工程技术底子扎实（分层清晰、189 个离线测试文件、文档体系完整），完成 P0 合规整改后可进入开源准备期。

| 维度 | 评分 | 判断 |
| --- | --- | --- |
| 法律与合规 | 1 / 5 | **阻断项**：无 LICENSE；客户资产与 DDL 在库；git 历史含真实凭据提交 |
| 开放文档 | 3 / 5 | 内部文档极丰富，但面向内部读者；缺 Quickstart / API 参考 / 贡献指南 |
| CI/CD 规范 | 2.5 / 5 | 有工作流，但存在 4 处可验证缺陷；无 lint / formatter / 覆盖率 / 分支保护 |
| 发布规范 | 3 / 5 | 版本号单一来源是亮点；但 Jenkins 硬编码版本、tag 与触发条件不匹配 |
| 开发规范 | 4 / 5 | `AGENTS.md`（93 KB）质量很高，但定位是"给 AI 代理看"，非人头贡献指南 |
| 项目组织 | 3 / 5 | 分层清晰；但 `docs/` 混杂内部资料、根目录有临时脚本、工具私有目录入库 |
| 社区治理 | 1 / 5 | CONTRIBUTING / CODE_OF_CONDUCT / SECURITY / Issue 模板 / 公开路线图全部缺失 |

### 2. 关键事实证据（均可在本仓库核验）

**合规与泄露面（P0）**

- 根目录无 `LICENSE` / `COPYING` / `NOTICE`；`pyproject.toml` 无 `license` 字段与分类器。
- `docs/reference/other/production-inventory.md` 含 29 台生产机完整 IP（10.178.8.x / 10.190.x / 10.191.x）、vSphere 集群名、ESXi 宿主、存储池。
- `docs/exports/ddl/` 下 20+ 个 `dfrhn_*` 客户库表结构；`docs/reference/other/` 下 8+ 份生产审计与上线报告。
- git 历史中 `96d0c360` 提交说明为"清除真实凭据 + 端口常量化 + CI 门禁"——说明更早版本曾含真实凭据，开源前需处理历史。
- `pyproject.toml` 的 `desktop` extra 依赖 PySide6（LGPLv3 / GPLv3 / 商业授权），需在 NOTICE 中明确说明，且不建议将其纳入默认安装。
- 依赖声明全部只有下界（`requests>=2.31` 等），无上界与锁文件，SBOM 与可复现构建缺失。

**CI/CD 四处真实缺陷（P1）**

1. `.github/workflows/server.yml` 出现两个 `on.push` 键（第 3–7 行）；YAML 后者覆盖前者，push 到 `develop` 不会触发 CI。
2. 同一文件第 97–100 行门禁要求 `127.0.0.1:8642:8642`，而 `docker-compose.yml:65` 实际为 `0.0.0.0:8642:8642` —— 门禁必然失败。
3. 第 138 行 Release 附件指向 `docs/2026-09-16-docker-deployment-plan.md`，实际文件在 `docs/plans/` 下 —— 发布必然失败。
4. 第 122 行 release job 匹配 `refs/tags/v*`，但仓库 tag 为 `1.1.6`（无 `v` 前缀）—— 发布流程从未真正跑通。
5. 补充：`Jenkinsfile:8` 硬编码 `appVersion = "1.1.6"`，与"版本号唯一来源是 `iims/__init__.py`"的约定直接冲突。

**组织与文档（P1/P2）**

- README 第 309 行明确写"本仓库**没有**配置 linter / formatter"。
- `verify_alert_rules_acceptance.py` 为根目录临时验收脚本（12.6 KB），未归入 `scripts/`。
- `.aoci/baseline.json` 引用 `.venv311/` 与 `.trae/skills/` 路径，工具私有产物混入库。
- `AGENTS.md` 93 KB 单文件，事实信息密度高但无对外版本；`docs/reference/` 中 28 张用户手册截图可能含真实内网地址与主机名。

### 3. 整改依赖顺序

```
P0 合规（提示词 1）→ P1 组织整理（2）→ P1 CI/CD（3）→ P1 发布（4）
    → P2 开放文档（5）→ P2 开发规范（6）→ P2 社区治理（7）→ P2 长期管理（8）
```

P0 未完成前，不应在任何公开平台创建仓库。

---

## 第二部分：改造提示词集（可直接复制）

### 提示词 1 / P0：开源合规审查与脱敏

```text
你是开源合规与信息安全审查专家。仓库位于 /Users/zhangxc/WorkBuddy/Worktrees/psp-iims/develop-cda5cd3d，
这是一个企业内部的零售运维巡检系统，计划开源。请执行开源前置的合规审查与脱敏规划，不要直接删除任何文件。

已知事实（请逐项核验，不要仅凭描述下结论）：
- 根目录无 LICENSE / NOTICE，pyproject.toml 无 license 字段。
- docs/reference/other/production-inventory.md 含 29 台生产机 IP、vSphere 集群、ESXi 宿主。
- docs/exports/ddl/ 含 20+ 个 dfrhn_* 客户库表结构；docs/reference/other/ 含多份生产审计报告。
- git 历史中提交 96d0c360 的说明为"清除真实凭据"，此前版本可能仍含凭据。
- desktop extra 依赖 PySide6（LGPLv3/GPLv3/商业授权）。
- CI 门禁硬编码了某个口令前缀 'Fts#[0-9]+'，这本身泄露了口令模式。

请产出一份 docs/plans/2026-11-23-open-source-compliance-plan.md，包含：
1. 许可证选型建议：对比 MIT / Apache-2.0 / GPL-3.0 / AGPL-3.0 对本项目的适用性，
   特别说明 PySide6、cryptography、paramiko、fastapi 等依赖的许可证兼容性与 NOTICE 义务；
   给出明确推荐与理由，并说明商标（IIMS 名称）与客户授权的处理方式。
2. 敏感信息清单：用表格逐文件列出 {路径, 敏感类型, 风险等级 P0/P1/P2, 建议动作（删除/脱敏/保留私有分支）}。
   必须对 docs/、tests/、scripts/、.aoci/、.trae/、根目录临时脚本逐目录扫描，
   匹配关键词包括但不限于：内网 IP 段、客户名、dfrhn、tcc-cloud、webhook URL、口令模式、真实主机名。
3. git 历史处理方案：判断是否必须重写历史（filter-repo / BFG），列出需要重写的关键提交，
   并给出"保留内部完整仓库 + 新建脱敏公开仓库"的双仓库迁移步骤与验证方法。
4. 凭据门禁改造：把当前硬编码口令前缀的门禁换成通用密钥扫描（gitleaks 或 detect-secrets），
   给出具体配置与 CI 集成方式。
5. 开源发布前的验收清单：每项都必须可机器验证或有明确的人工签核人。

约束：只输出方案文档，不修改任何现有文件、不删除文件、不执行 git 历史重写。
所有结论必须给出核验命令或文件路径作为证据。
```

### 提示词 2 / P1：仓库结构整理与面向开源的文件分层

```text
你是项目结构治理专家。仓库路径：/Users/zhangxc/WorkBuddy/Worktrees/psp-iims/develop-cda5cd3d。
在完成合规脱敏（提示词 1）之后，请规划并实施仓库的物理结构整理，目标是让外部开发者
5 分钟内找到"怎么跑、怎么测、怎么看架构、怎么贡献"。

现状问题：
- docs/ 下 plans/ designs/ dev/ superpowers/ prompts/ reference/ ui/ user-guide/ 混杂，
  其中 reference/other/ 是内部生产资料，devops/ 是内部运维规范。
- 根目录有临时脚本 verify_alert_rules_acceptance.py（12.6 KB）。
- .aoci/baseline.json 含 .venv311/ 与 .trae/skills/ 路径，工具私有产物混入库。
- AGENTS.md 93 KB 单文件，是给 AI 代理看的，外部人无法消费。

请产出 docs/plans/2026-11-23-repo-structure-plan.md，包含：
1. 目标目录树：区分"公开必留 / 公开可选 / 仅内部"三类，给出每个目录的职责一句话说明。
2. 文件迁移映射表：{原路径, 目标路径, 理由, 是否需改内部链接}。
   特别注意 AGENTS.md 与 docs/dev/ 中大量相对链接，迁移后必须全部可用，
   请给出批量校验链接有效性的脚本方案。
3. 临时脚本与工具私有产物的处置：verify_alert_rules_acceptance.py 应归入 scripts/ 还是删除；
   .aoci/ 与 .trae/ 是否应从公开仓库排除，给出 .gitignore/.gitattributes 的改法。
4. AGENTS.md 的对外版本策略：建议保留内部版 + 生成精简的 CONTRIBUTING.md，
   说明哪些章节（如 §2 硬性边界、§7 版本控制）必须保留为对外规范。
5. 一个"新贡献者首次克隆后的 5 分钟路径"：从 README 到 Quickstart 到架构文档的点击链路。

约束：先只产出方案，不要执行大规模文件移动；方案中必须包含回滚步骤。
```

### 提示词 3 / P1：CI/CD 规范修复与质量门禁

```text
你是 CI/CD 工程师。仓库路径：/Users/zhangxc/WorkBuddy/Worktrees/psp-iims/develop-cda5cd3d。
请修复 .github/workflows/server.yml 的既有缺陷，并建立面向多贡献者的质量门禁。

已核实的四处缺陷（请先自行复核再动手）：
1. 文件出现两个 on.push 键：一个监听 branches:[develop]，一个监听 tags:['v*']。
   YAML 后者覆盖前者，导致 develop 的 push 不触发 CI。应合并为一个 on.push。
2. 第 97-100 行端口门禁要求 docker-compose.yml 中为 127.0.0.1:8642:8642，
   但实际配置是 0.0.0.0:8642:8642。请判断哪个是正确目标并让门禁与实际一致
   （注意：README 说服务端面向内网 nginx 反代，RELEASE.md 说"公司 nginx 反代且必须同机"）。
3. 第 138 行 Release 附件路径 docs/2026-09-16-docker-deployment-plan.md 不存在，
   实际在 docs/plans/2026-09-16-docker-deployment-plan.md。
4. release job 匹配 refs/tags/v*，但仓库现有 tag 是 1.1.6（无 v 前缀）。
   请统一 tag 命名规范（建议 v*），并同步 CHANGELOG.md 与 RELEASE.md 中的描述。
另外 Jenkinsfile:8 硬编码 appVersion = "1.1.6"，违反"版本号唯一来源是 iims/__init__.py"的约定，
请改为从项目元数据动态读取。

质量要求：
- README.md:309 明确写"本仓库没有配置 linter / formatter"。请选定并接入一套 Python 工具链
  （建议 ruff 同时承担 lint + format，理由：单工具、速度快、配置简单），
  给出 pyproject.toml 配置、CI 检查步骤、以及存量代码首次接入的过渡策略
  （先只检查新增文件的 pre-commit 模式，再逐步全量，避免一次产生上千条告警）。
- 增加 pytest 覆盖率采集与阈值门禁（覆盖率基线按当前实测值设定，不要凭空定 80%）。
- 增加依赖漏洞扫描（pip-audit）与密钥扫描（gitleaks）步骤。
- 配置分支保护建议：develop 禁止直推、至少 1 人 review、CI 全绿才允许合并。
- 保留现有 189 个离线测试全部通过的前提，不引入真实数据库或真实网络请求。

产出：直接修改 .github/workflows/server.yml、Jenkinsfile、pyproject.toml，
并新增 docs/dev/ci-cd.md 说明各门禁的目的与本地复现命令。
修改后逐项运行本地可验证的命令并贴出结果；无法在本地验证的步骤要明确标注。
```

### 提示词 4 / P1：发布规范统一

```text
你是发布工程负责人。仓库路径：/Users/zhangxc/WorkBuddy/Worktrees/psp-iims/develop-cda5cd3d。
请建立统一、可自动化、对外部贡献者透明的发布规范。

现状：
- 版本号唯一来源是 iims/__init__.py 的 __version__（x.x.x.buildid），pyproject.toml 用 dynamic 读取。
- 仓库 tag 为 1.1.6（无 v 前缀），但 GitHub Actions release job 匹配 v*。
- CHANGELOG.md 有完整的人工撰写版本说明，Jenkins 从 master 构建镜像，
  RELEASE.md 描述的是内部 tar 包 + docker compose 部署。
- 已有 docs/dev/prod-release-update.md（生产环境版本更新手册）。

请产出：
1. docs/dev/release-process.md：完整发布流程，覆盖版本号递增规则、semver 语义、
   buildid 由 scripts/stamp_build.py 从 git 提交数派生的机制、tag 创建、
   CHANGELOG 写法、制品清单、镜像 tag 策略、回滚条件与步骤。
2. 明确"内部生产发布"与"开源社区发布"两条链路的边界：
   哪些文档属于内部（prod-deploy / prod-release-update / Jenkins）不进入公开仓库，
   公开仓库应如何发布 pip 包与 Docker 镜像（建议 PyPI trusted publishing + GHCR）。
3. .github/workflows/release.yml 草案：打 v* tag 后自动跑全量测试 → 构建 sdist/wheel →
   生成 SBOM 与 provenance → 创建 GitHub Release → 发布 PyPI（受保护环境 + OIDC）。
   注意当前 server.yml 已有 release job，请说明是合并还是拆分，避免重复发布。
4. CHANGELOG.md 模板改造：向 Keep a Changelog 靠拢，但保留现有面向使用者的中文风格。
5. 版本一致性校验脚本：检查 iims/__init__.py、pyproject.toml、Jenkinsfile、
   docker-compose.yml 的 IIMS_VERSION、CHANGELOG.md 五处版本串是否一致，
   接入 CI 作为门禁。

约束：产出方案 + workflow 草案文件，不要实际打 tag 或触发发布。
```

### 提示词 5 / P2：面向开源社区的文档体系

```text
你是开发者关系与文档工程师。仓库路径：/Users/zhangxc/WorkBuddy/Worktrees/psp-iims/develop-cda5cd3d。
请在不破坏现有内部文档的前提下，建设面向外部开发者的开放文档体系。

现状资产：README.md（18 KB，功能罗列详尽）、docs/user-guide/（用户手册 + 28 张截图）、
docs/dev/（19 份开发文档）、docs/designs/（30+ 份设计稿）、docs/reference/（schema、数据字典、CLI、
内部生产配置）、docs/ui/（7 份静态视觉稿）。问题是这些文档全部面向内部读者，
缺少"陌生人如何上手"的路径。

请产出：
1. 开放文档信息架构：docs/public/ 下的目录树，包含
   quickstart / installation / configuration / architecture / api / faq / troubleshooting。
2. Quickstart（5 分钟可跑通）：从 git clone 到看到第一份巡检报告，
   必须给出可直接复制的命令，覆盖服务端（推荐）与 CLI 两条路径；
   明确说明无需真实数据库、无需 VPN、无需外部网络即可完成的最小验证闭环。
3. API 参考：基于 docs/designs/v1.1-api-spec.md 与现有 OpenAPI Token 实现，
   生成对外 API 文档（端点、鉴权、请求响应示例、限流与只读边界）。
4. 架构文档：从 AGENTS.md 与 docs/dev/architecture.md 提炼对外版本，
   包含分层图、模块清单、数据流、扩展新检查项的入口、不 import Qt 的硬约束。
5. 贡献者文档索引：把内部文档映射到对外文档，标注哪些可公开、哪些需重写、哪些禁止公开
   （特别是 docs/reference/other/ 与 docs/exports/ddl/）。
6. 文档可维护性：给出链接检查与示例命令可执行性校验的 CI 方案。

约束：先产出 docs/plans/2026-11-23-public-docs-plan.md 与 Quickstart 完整初稿，
其余文档给出逐篇大纲与负责人建议；不要修改现有内部文档。
```

### 提示词 6 / P2：开发规范定义

```text
你是工程效能负责人。仓库路径：/Users/zhangxc/WorkBuddy/Worktrees/psp-iims/develop-cda5cd3d。
请把项目已有的内部约定转化为可对外执行的开发规范。

现状：AGENTS.md（93 KB）已定义大量真实成立的约定，包括
- §2 硬性边界：core 与 iims_server 绝不 import Qt；测试不连真实数据库/不发真实网络请求；
  会落盘的测试必须先重定向数据目录；路径按现值计算不模块级固化；
  配置包只写加密、口令不进 argv；版本号只有一个来源；换存储目录只走 storage.apply(layout)。
- §7 版本控制：日常开发在 develop，master 历史遗留不动，origin 是公司 GitLab，
  forgejo 是本机备份镜像，双推用 git pushboth。
- docs/dev/testing.md / browser-testing.md 定义了假驱动模式、离屏冒烟、浏览器自动化车道四条硬约束。

请产出 CONTRIBUTING.md 与 docs/dev/coding-standards.md，包含：
1. 开发环境搭建（Python 3.11+、venv、extras 说明、offscreen 冒烟命令）。
2. 编码规范：命名、注释用中文、函数内延迟导入数据库驱动、路径按现值计算等，
   每条规则都要说明"为什么"并给出正例/反例，不要只列禁令。
3. 测试规范：新增功能必须带离线测试；假驱动注入模式；
   数据目录重定向清单（config.DATA_DIR / REPORTS_DIR / db_config.DATA_DIR 等）；
   browser 车道 opt-in 的规则。
4. 提交与 PR 规范：Conventional Commits（参考现有 git log 的 feat/fix/docs/test/chore 前缀）、
   PR 描述模板、变更影响面自查表、reviewer 关注点。
5. "如何新增一个巡检项/数据库类型/看板"的操作手册，给出涉及文件清单与回归测试清单。
6. 规范的执行机制：哪些靠 CI 强制、哪些靠 review、哪些靠自觉，明确标注。

约束：规范必须与现有代码真实一致，不得发明项目里不存在的 lint 命令或工具；
每条规则引用 AGENTS.md 或 docs/dev/ 的具体章节作为出处。
```

### 提示词 7 / P2：社区治理与贡献者体验

```text
你是开源社区运营负责人。仓库路径：/Users/zhangxc/WorkBuddy/Worktrees/psp-iims/develop-cda5cd3d。
该项目目前完全没有社区治理设施。请建立最小可用但可持续的社区治理体系。

请产出以下文件（全部放仓库根目录或 .github/ 下）：
1. CODE_OF_CONDUCT.md：采用 Contributor Covenant v2.1 中文版，明确举报渠道。
2. SECURITY.md：支持版本范围、漏洞报告渠道（禁用公开 Issue）、响应时间承诺、
   已知安全边界的诚实披露（本地密码哈希不是加密边界、db_instances.json 明文、
   AI 只做解读层不参与判定、只读 API 的能力边界）。
3. .github/ISSUE_TEMPLATE/：bug_report.yml、feature_request.yml、question.yml，
   字段要贴合本项目（形态：服务端/桌面端/CLI；版本；是否复现于离线最小环境）。
4. .github/PULL_REQUEST_TEMPLATE.md：变更摘要、关联 Issue、测试证据、 breaking change 自查、
   文档同步情况。
5. GOOD_FIRST_ISSUES.md：筛选 8-12 个适合新人的任务，标注难度与涉及文件；
   任务必须真实存在于当前代码库，不要虚构。
6. CONTRIBUTORS.md 与 MAINTAINERS.md：贡献者致谢机制、maintainer 的职责与晋升路径、
   决策机制（RFC / 简单多数 / maintainer 否决权）、版本发布签名权归属。
7. 社区响应 SLA 建议：Issue 首次响应、PR 首次 review、决策时限，
   并诚实说明单人维护阶段的可行承诺（不要承诺做不到的 24 小时响应）。

约束：所有承诺必须考虑项目当前主要由单人维护的事实，宁可保守也不要透支信誉；
文档中不得出现任何内部客户名、内网地址或生产环境细节。
```

### 提示词 8 / P2：项目长期管理与路线图公开化

```text
你是开源项目负责人顾问。仓库路径：/Users/zhangxc/WorkBuddy/Worktrees/psp-iims/develop-cda5cd3d。
请为该项目的长期开源治理设计管理机制，并公开化路线图。

现状：docs/plans/2026-11-13-v1.2-roadmap-planning.md 是内部路线图规划稿，
包含 D1-D5 待拍板决策点；docs/plans/2026-11-18-llm-aiops-planning.md 是调研规划；
docs/designs/ 下 30+ 设计稿记录了已实现与未实现的特性。

请产出：
1. docs/public/ROADMAP.md：对外路线图，区分"已发布 / 进行中 / 计划中 / 探索中"，
   每个条目给出价值说明与参与方式；明确不承诺具体日期，用季度粒度。
   从内部路线图中提炼时必须过滤客户特定需求与内部决策细节。
2. 决策机制文档：什么事情需要 RFC、什么事情 maintainer 可直接决定、
   什么事情必须社区讨论；给出 RFC 模板与归档位置。
3. 变更管理：breaking change 的定义、提前几个版本预告、deprecation 流程、
   CHANGELOG 与迁移指南的责任人。
4. 版本支持策略：当前维护哪几个版本线、安全修复的回溯范围、EOL 宣告流程。
5. 依赖治理：依赖升级节奏、Dependabot/Renovate 配置建议、
   许可证变更的审查责任（特别注意 PySide6 与 cryptography 的许可证变动）。
6. 项目健康度指标：用可自动采集的指标定义（Issue 响应时长、PR 合并时长、
   活跃贡献者数、测试覆盖率趋势、依赖漏洞数），给出采集方式与目标阈值。
7. 从内部项目到开源项目的 12 周推进计划：按周列出里程碑、负责人角色、验收标准，
   并标出与提示词 1-7 的依赖关系。

约束：路线图内容必须与现有设计稿/规划稿事实一致，不得虚构未被规划的功能；
明确标注哪些内部决策点（D1-D5）尚未拍板，对外不应提前承诺。
```

---

## 附：验收总表

| 提示词 | 优先级 | 关键交付物 | 完成判据 |
| --- | --- | --- | --- |
| 1 合规 | P0 | 合规方案 + 脱敏清单 | LICENSE 就位；敏感文件零残留；历史凭据处理完毕 |
| 2 组织 | P1 | 结构方案 + 迁移映射 | 目录分层清晰；所有内部链接校验通过 |
| 3 CI/CD | P1 | 修复后的 workflow + ci-cd.md | 四处缺陷修复；189 个测试全绿；门禁本地可复现 |
| 4 发布 | P1 | 发布流程 + release workflow | 五处版本串一致；tag 能触发完整发布链路 |
| 5 文档 | P2 | Quickstart + 文档架构 | 新用户 5 分钟跑通最小闭环 |
| 6 规范 | P2 | CONTRIBUTING + coding-standards | 规则与代码真实一致；有 CI 强制项 |
| 7 社区 | P2 | CoC / Security / 模板 / 新手任务 | 治理文件齐备；承诺可持续兑现 |
| 8 管理 | P2 | ROADMAP + 治理机制 + 12 周计划 | 对外路线图与内部事实一致 |
