# 开源脱敏执行报告（提示词 2 · 第一批）

> 日期：2026-11-23
> 指令范围：用户指定「20 个客户 DDL、生产清单、Fts# CI 门禁清理」——按提示词 2 的
> A 类删除清单 + D 类门禁替换 + B 类 `.py` 残留执行；其余项见 §3 延后清单。
> 归档位置：`~/iims-internal-archive/2026-11-23-desensitize/`（**先归档后删除**，45 个文件相对路径原样，可整体找回）。
> 当前状态：全部改动在**未提交的工作树**上（上一批开源准备改动同在），提交动作待用户确认。

---

## 1. 已完成动作

### 1.1 A 类：敏感文件归档出库（45 个文件，git 跟踪已移除）

| 目录 / 文件 | 数量 | 内容 |
| --- | --- | --- |
| `docs/exports/ddl/`（整目录消失） | 21 | 20 个 `dfrhn_*` 客户库 DDL + 1 个 `dfr_ddl_dev@20260920.sql`（侦察发现同属客户环境导出，一并出库） |
| `docs/reference/other/`（留墓碑 README） | 10 | `production-inventory.md`（29 台生产机 / vSphere / ESXi）、`prod-*.md` ×5（审计 / 上线检查）、`2026-11-18-possvc-*.md`（排障）、`vector-ngx-dfr-*.toml` ×2、`posstore-offline-win7-tls.conf` |
| `docs/reference/mysql/mysql_slow_report/`（父目录随之消失） | 3 | 真实生产慢 SQL 分析样例（含 SQL 原文与表名） |
| `docs/reference/doris/deployment/`（父目录随之消失） | 6 | 生产 Doris 部署参数与服务器信息（fe/be.conf、3 个 deployment yaml、生产服务器配置信息.md） |
| `docs/reference/starfish.yaml` | 1 | 客户系统配置 |
| `docs/workbench/`（整目录消失） | 4 | `dataset.json` / `data-sources.json` / `iims-workbench.html` / `README.md`——核验发现 **4 个文件全部含客户标识**（合规方案原只点名 3 个），整目录出库 |

### 1.2 D 类：`Fts#` 口令门禁 → gitleaks

- `.github/workflows/server.yml`：删除硬编码口令前缀 `Fts#[0-9]+` 的 grep 门禁
  （**反向泄露口令结构**），换为 `gitleaks/gitleaks-action@v2`（工作树 + 全历史，发现即失败）。
- 新增 `.gitleaks.toml`：`extend useDefault` + 飞书/钉钉 webhook 令牌规则；路径白名单仅
  `tests/` 与 `docs/prompts/`。**刻意不把任何口令模式写进本配置**——那等于换个地方泄露。
- 工作树中 `Fts#` 字面量的现存位置：仅内部提示词 / 合规方案文档（作为"需检索的模式"叙述）。
  提示词 3 生成公开仓时这些文档整体排除，公开分支上为零。

### 1.3 B 类：`.py` 客户标识清理（15 个文件，16 处）

替换映射：`dfrhn_* → demo_*`、`possvc-offline.cdf-hn.com → demo-offline.example.com`、
`cn.marmot.common.log.LogAspect → cn.example.log.LogAspect`。

- **源码 5 处，全部是文档字符串 / 注释**（已核验 `marmot` / `dfrhn` 不出现在任何 SQL 白名单
  或代码字面量里，无功能性影响）：`api_call_stats.py:7`、`log_query.py:358`、
  `web/routes_api_stats.py:7`、`dao/projects.py:763`、`db_tools/sqlgen.py:106`
- **测试 10 个文件，全部是假夹具值**：`test_db_tools_snapshot.py`（含 sed 漏网的 LIKE 转义
  模式 `"dfrhn!_%" → "demo!_%"`，已手工修）、`test_db_tools_diff.py`、
  `test_db_tools_artifacts.py`、`test_server_routes_api_stats.py`、`test_server_api_call_stats.py`、
  `test_server_routes_ngx.py`、`test_core_ngx_lite.py`、`test_server_ngx_lite_source.py`、
  `test_server_routes_logs.py`、`test_db_tools_snapshot.py`
- **刻意保留**：`tests/test_config.py:58` 的守护断言
  `assert all("cdf-hn.com" not in t.url for t in targets)`——
  它是「默认巡检清单不得含客户域名」的反向防线（`209cb0c6` 引入），提示词 2 明确要求保留并加强。

### 1.4 死链修复与墓碑

- `docs/designs/2026-11-09-rocketmq-inspection-design.md:15`、
  `docs/designs/2026-11-08-flink-cdc-monitoring-design.md:209`：
  对 `production-inventory.md` 的链接改为「生产环境部署清单（已归档出库，2026-11-23 开源脱敏）」。
- `docs/reference/other/README.md` 墓碑：说明归档位置与「这类文件永不进公开仓库」的口径。
- `docs/plans/2026-11-13-openresty-iims-*` 三份内部运维文档对归档文件的行级引用**未修**
  ——它们本身即提示词 3 的公开排除对象（内含大量真实 IP），见 §3。

---

## 2. 验证结果

| # | 验证 | 结果 |
| --- | --- | --- |
| 1 | `.py` 残留检索 `dfrhn\|cdf-hn\|marmot\|possvc` | 仅剩守护断言 1 处（刻意保留）✅ |
| 2 | `git ls-files` 敏感路径（DDL / 生产清单 / 慢SQL样例 / starfish / workbench / doris部署） | 零残留 ✅ |
| 3 | 设计稿死链 | 0 ✅ |
| 4 | 全量离线测试（干净 venv 真实安装） | **3874 passed / 120 skipped / 0 failed**（234s）✅ |
| 5 | gitleaks 全工作树扫描（v8.30.1 + 本仓 `.gitleaks.toml`） | **零发现，门禁通过** ✅（见下） |

### 2.1 gitleaks 首扫的 16 处命中分诊（全部假阳性，零真实凭据）

| 命中 | 真身 | 处置 |
| --- | --- | --- |
| `build/lib/...` ×2 | wheel 验证留下的构建副产物（gitignore 内、未跟踪） | 删除 `build/` |
| `scripts/smoke_*.py` ×2 | `SmokePass1234` 显式假口令（注释写明"满足默认口令策略的演示值"） | 豁免规则 |
| `deps.py` / `routes_auth.py` / v1.0 计划稿 ×10 | `max_age_seconds=ttl_hours` / `=_CSRF_MAX_AGE` 代码标识符、`BrandNew12345` 计划稿演示口令 | 豁免规则 |
| `server-ops.md` / host-agent 设计稿 ×2 | `iims_agent_xxxxxxxx` / `iims_agent_xxx` 文档占位令牌 | 豁免规则 |

豁免全部按**内容精确匹配**（`regex-target = "line"` + 四条字面量级正则），不做目录级放水；
`.gitleaks.toml` 内每条豁免都有注释说明缘由与日期，后续新增假阳性须照此格式登记。

---

## 3. 延后清单（不在本批，按提示词文件原计划推进）

| 项 | 原因 | 归属 |
| --- | --- | --- |
| compose 镜像地址占位 `<<REGISTRY>>/iims` | 现值 `docker.tcc-cloud.com/...` 是内部部署在用的 registry，现在改会破坏内部交付；在 orphan 公开分支上改 | 提示词 3 |
| CHANGELOG / user-guide / designs / AGENTS 的 `tcc-cloud` 与内网 IP 全量清洗 | 文档面大；其中无法通用化的稿件按「客户授权暂无 → 最严口径」直接排除出公开仓 | 提示词 2（下批） |
| 28 张用户手册截图逐张核验重拍 | 需逐张看图，人工参与 | 提示词 2 E |
| Jenkinsfile / RELEASE.md / prod-*.md / .aoci / 根目录验收脚本 | **留在内部仓**（内部 CI 与运维在用），只在 orphan 公开分支上排除——不从 develop 删除 | 提示词 3 |
| `openresty-iims-*` 三份内部运维文档的归档断链 | 内部运维记录，本身即公开排除对象 | 提示词 3 |
| gitleaks 首次接入 CI 的并行观察期 | 合规方案 §4.2 建议新门禁与旧习惯并行过渡一段时间 | 提示词 4 |

## 4. 回滚方式

- **归档副本**：`~/iims-internal-archive/2026-11-23-desensitize/`（45 文件，`rsync -R` 原样相对路径）。
- **git 层面**：删除与修改都在未提交的工作树上；提交前可 `git restore --staged . && git checkout -- <path>`
  整体找回；即便提交，45 个文件仍在内部仓历史中（orphan 公开分支才真正不带历史）。
- **`.py` 替换**：`git checkout -- <file>` 逐文件回退。

---

## 5. 第二批（2026-11-23 晚）：文档面脱敏

**范围**：排除清单 17 文件 + 根部 README / AGENTS / CHANGELOG + 宽口径复扫追加的 3 个
（`ngx-lite-dashboard-design`、`weekly-inspection-report-design`、`architecture.md`——首扫窄口径
漏网，宽口径补抓）。

**统一映射**：`docker.tcc-cloud.com→registry.example.com`；`psp.tcc-cloud.com→iims.example.com`；
`tcc-cloud.com→example.com`；`10.178.8.→192.0.2.`；`10.190.2. / 10.191.5.→198.51.100.`；
`10.196.104.→203.0.113.`；`10.233.→198.18.`；`cdf-hn→example`；`cdf-sa→demo`；`possvc→demo-app`；
`posstore→demo-test`；`dfrhn_ / dfr_db→demo_db / demo_`；`dfr-→demo-`；`三亚→示例站点`；
`中免→示例客户`；示例位 `10.0.0.→192.0.2.`。

**⚠ 发现并清除真实明文凭据**：`docs/dev/image-build-guide.md` 内 5 处
`DOCKER_PASSWORD='Fts-123456'` 与 `docker login -p 'Fts-123456'`（内网镜像仓 Jenkins 账号口令，
gitleaks 默认规则未覆盖该形态）→ 全部替换为占位符。**建议立即轮换该镜像仓口令**——它已长期
存在于内部仓历史与 Jenkins 配置中；公开仓走 orphan 方案不带历史，不受影响。

**其他**：AGENTS origin 行中性化（git.example.com → 「公司内网 GitLab，地址仅内网」）、
forgejo 用户名占位化；CHANGELOG 发布机制段镜像地址中性化、脱敏条目移除客户域名系列描述。

**验证**：宽口径（10/8 私网全段 + cdf-/dfr-/possvc/三亚/Fts-）复扫公开保留区 **0 残留**；
`check_doc_links.py` 75 文件零断链。

**截图**：`user-manual/images/` 28 张**默认保持排除**（最严口径，未逐张核验）；
重拍或逐张核验通过后再从排除清单移除。

**排除清单更新**：`exclude_files` 清空——20 个文件全部脱敏转公开保留；
公开仓排除面收敛为「plans/ prompts/ _archive/ 整目录 + 截图目录待核验」。
