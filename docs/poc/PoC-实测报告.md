# 代码知识索引 / 代码转业务流程说明 —— PoC 实测报告

日期：2026-12-02（13:38 更新）· 对象：`psp-iims` 仓库（`workbuddy/develop-87e6069c`）· 规模：184 个 Python 文件 / 77,421 行 / 160 份 Markdown 文档

---

## 0. 重要更正（13:38）

首版报告写"无 Ollama、无 LLM API key，现成工具跑不起来"——**这是不准确的环境探查结论**。实际情况：

- 用户本地跑的是 **omlx**（非 Ollama），OpenAI 兼容端点 `http://127.0.0.1:8000/v1`。
- 配置在 `/Users/zhangxc/workspace/pspprj/psp-iims/.env`（**不在当前工作树**，首版只查了当前目录和常见环境变量名，故漏掉）。
- 实测：端点 HTTP 200，8 个模型可用（`Qwen3.6-35B-A3B-4bit`、`Qwen3.8-27B-4bit`、`Qwen3-Embedding-8B-4bit-DWQ`、`bge-m3-mlx-4bit` 等），对话生成 3.8 秒响应。
- **结论修正：本地 LLM 可用，且足以承担代码→业务说明的生成任务。§5 的方案需要据此改写。**

---

## 1. PoC 目标与最终结论

**目标**：验证"代码建索引 + 结合文档回答业务问题 + 代码转人类可读业务流程说明及图"的可行性。

**结论**：

1. **技术路径完全可行**。本地 LLM（Qwen3.6-35B-A3B-4bit）读代码片段后能生成带 Mermaid 图、规则表、易误解点的业务说明，约 80% 内容准确可用。
2. **产出必须人工核实**。实测发现本地模型有两处幻觉（漏邮件渠道、脑补"恢复后才重新触发"），细节不可盲信。
3. **纯静态工具不够**。code2flow 实跑只有 14 节点/19 边，跨模块调用全丢。
4. **代码+文档联合问答价值明确**。能纠正"看起来有、实际没接入"的功能（见 §3）。

---

## 2. 实测矩阵

| 项目 | 方式 | 结果 |
|---|---|---|
| 环境探查 | Docker/Python/Node/uv/.env | Docker ✅ Python 3.13 ✅ Node 22 ✅ uv ✅；**本地 omlx LLM ✅（首版漏查，已更正）** |
| 静态调用图 | code2flow 2.5.1 实跑告警流程 | ✅ 0.05s 生成 DOT；❌ 14 节点/19 边，跨模块调用全丢 |
| 本地 LLM 对话 | `POST /v1/chat/completions` | ✅ HTTP 200，3.8s，8 个模型可用 |
| LLM 生成业务说明 | 喂 276 行真实代码片段给 Qwen3.6 | ✅ 生成 3700 字符说明 + Mermaid 图，token：prompt 5110 / completion 1564 |
| 事实准确性 | 人工抽查代码 + 对比人工样例 | ⚠️ 约 80% 准确，2 处幻觉（详见 §4） |

---

## 3. 最有价值的发现：文档会说谎，代码不会

PoC 问题："MySQL 连接数使用率超过阈值会触发主动告警吗？"

- 只读设计文档：看到 `DB_CONN_WARN_RATIO = 0.8`，容易以为"会"。
- 结合代码：`alert_engine.py:10` 明确"db_connections 是存量档位，引擎未接入"；实际只做报告展示 + 黄标 warning，**不会**进 `alert_records`、不会发邮件。
- 同样地，代码里**没有**"持续 N 分钟"判据，12h 是抑制窗口不是持续时间。

这是"代码+文档联合问答"相对纯文档检索的核心价值：**揪出文档与实现的偏差**。

---

## 4. 本地 LLM 产出质量评估（关键）

产物：`本地LLM生成-告警流程说明.md`

**✅ 准确的部分**：12h 抑制窗口、只认 notified=1、缺档跳过、critical 优先、无自动恢复、分级阈值——都与代码一致。

**❌ 幻觉/遗漏（2 处，已人工识别）**：
1. **漏了邮件渠道**：生成内容只写"企业微信"，实际代码还有 `send_threshold_alert_email` 每问题一封邮件（原因：喂给模型的片段未包含 email 相关代码——**输入覆盖度直接决定输出准确度**）。
2. **脑补恢复逻辑**：写"指标恢复正常后下次超标才重新触发"，但代码是 12h 窗口到期即触发，与是否恢复无关。

**经验**：LLM 生成业务说明是好的**草稿生成器**，但必须：①喂全相关代码；②输出带 `文件:行号` 溯源；③人工抽查后才能作为正式文档。

---

## 5. 落地方案（基于本地 LLM 可用，重新排序）

### 方案 A（推荐，成本最低）——本地 LLM + 自建轻量索引
利用现有 omlx 端点，写一个脚本：代码切片 → 向量化（用已有的 `Qwen3-Embedding-8B` 或 `bge-m3`）→ 存入本地向量库 → 问答时检索相关片段喂给 Qwen3.6。
- 优点：代码不出内网、零额外采购、复用现有模型。
- 代价：需写中等复杂度脚本（约 200-400 行），本 PoC 脚本已验证核心调用可行。

### 方案 B——DeepWiki-Open 接本地端点
DeepWiki-Open 支持 OpenAI 兼容 base_url，可把 `OPENAI_BASE_URL` 指向 `http://host.docker.internal:8000/v1`（Docker 内），`OPENAI_API_KEY` 用 `.env` 里的 key。
```bash
docker run -p 8001:8001 -p 3000:3000 \
  -e OPENAI_BASE_URL=http://host.docker.internal:8000/v1 \
  -e OPENAI_API_KEY=<从 .env 读取> \
  -v ~/.adalflow:/root/.adalflow \
  ghcr.io/asyncfuncai/deepwiki-open:latest
```
- 优点：现成 Web UI + Wiki + Mermaid 图 + RAG 问答，不用自己写。
- 风险：DeepWiki 的 embedder 配置需切到兼容端点（README 有 `embedder_openai_compatible.json` 方案）；7.7 万行首次索引耗时长；本地模型产出质量低于云端大模型，需按 §4 做核实。

### 方案 C——Graphify skill 接 Claude Code
图谱方式（本地 AST、每条边有解释），问答质量最高，但需确认 skill 能否配置到自定义 OpenAI 兼容端点。

---

## 6. 交付物清单

| 文件 | 说明 |
|---|---|
| `主动告警-业务流程说明样例.md` | 人工核实版（代码事实 + Mermaid 图 + 文档对照） |
| `本地LLM生成-告警流程说明.md` | 本地 Qwen3.6 真实生成版（含 2 处已标注幻觉） |
| `DeepWiki问答样本.txt` | 方案 B 真实 RAG 问答的回答原文 |
| `run_local_llm_poc.py` | 可复用生成脚本（从 .env 读配置，密钥不落盘） |
| `run_deepwiki_poc.sh` | 方案 B 一键复现脚本（写死绝对路径，仅留档） |
| `deepwiki-mini-repo/`（已移至 `$HOME/.iims-poc/`） | 5 个告警文件 + 精简 README 的验证用迷你仓库 |
| `PoC-实测报告.md` | 本报告 |

`output/` 目录当前 untracked，未提交。

> 2026-12-02 晚更新：两处配置已迁至 [`deploy/kb/config/`](../../deploy/kb/config/)，一键脚本改为参数化的
> [`deploy/kb/scripts/up.sh`](../../deploy/kb/scripts/up.sh)；本目录只留报告与问答原文作 PoC 证据。

---

## 7. 方案 B 实测结果（13:56，已完成 ✅）

**结论：DeepWiki-Open 接本地 omlx 全链路跑通，可直接采用。**

### 7.1 部署要点（3 个关键适配）
1. **平台限制绕开**：DeepWiki 官方只认 GitHub/GitLab/Bitbucket，**不认 Forgejo**（本地 Git 在 `127.0.0.1:3001/zhangxc/psp-iims`，私有仓库）。但 `RAG.prepare_retriever(repo_url_or_path)` 明确支持**本地路径**，且 `RepoInfo` 有 `localPath` 字段、`GET /local_repo/structure` 可用——因此把仓库目录以只读方式挂载进容器，`repo_url` 直接传容器内路径，代码完全不出本机，也无需 Git 认证。
2. **两个配置文件覆盖**（挂在 `/app/api/config/`）：
   - `embedder.json`：`client_class=OpenAIClient` + `initialize_kwargs.{api_key,base_url}` 走 `${OPENAI_API_KEY}` / `${OPENAI_BASE_URL}`，模型改 `bge-m3-mlx-4bit`（1024 维、0.1s/批，比 Qwen3-Embedding-8B 的 11.4s 快两个数量级）。
   - `generator.json`：`default_provider=openai`，模型写本地 `Qwen3.6-35B-A3B-4bit`（`supportsCustomModel: true` 生效）。
3. **容器网络**：`-e OPENAI_BASE_URL=http://host.docker.internal:8000/v1` + `--add-host=host.docker.internal:host-gateway`；端口 8001(API)/3000(前端)。

> 镜像里 README 提到的 `embedder_openai_compatible.json` 实际文件名是 `embedder.openai_compatible.json.bak`，且命名与文档不符；直接改 `embedder.json` 更可靠。

### 7.2 实测证据
| 检查项 | 结果 |
|---|---|
| `GET /models/config` | ✅ 返回 `Qwen3.6-35B-A3B-4bit` / `Qwen3.8-27B-4bit` |
| `GET /local_repo/structure` | ✅ 读到挂载仓库文件树 |
| 本地 embedding 真实调用 | ✅ 日志确认 **11 次** `POST http://host.docker.internal:8000/v1/embeddings` 全部 `200 OK`，模型 `bge-m3-mlx-4bit` |
| 本地 LLM 生成调用 | ✅ `POST .../v1/chat/completions` `200 OK` |
| `POST /chat/completions/stream` | ✅ **HTTP 200，42.7 秒**（含首次索引），流式返回 2128 字节中文回答 |

### 7.3 回答质量（对比 §4 的纯 LLM 版）
用 5 个告警文件 + 精简 README 建的小型索引（3561 行），问"告警流程判断 / 抑制窗口 / 邮件失败"：

- ✅ **全部准确并带文件依据**：12h 抑制、`suppressed=0 AND notified=1`、F-04 设计意图、SMTP 3 次重试/间隔 300s、不回滚落库。
- ✅ **比纯 LLM 版更完整**：这次没有漏邮件渠道（RAG 把 `email_notify.py` 检索进来了），也没有脑补恢复逻辑。
- 结论：**RAG 检索补足上下文后，本地 35B 模型的幻觉显著减少**，"喂全代码"这一条由索引自动解决。

### 7.4 已知问题与注意事项
1. **密钥会进容器日志**：镜像 `start.sh` 用 `export $(grep ...)`，日志里出现 `declare -x OPENAI_API_KEY=...`。生产使用需改用 `--env-file` 或重建 entrypoint，并清理日志。本次为 PoC 容器，验证后已重建。
2. **后端启动慢**：Python 加载 faiss 需约 30-60 秒，启动后过早探活会误判为失败（首轮我就踩过）。
3. **架构匹配**：本机 arm64，本地镜像是 arm64；强加 `--platform linux/amd64` 会触发重新拉取（曾中断，已纠正）。
4. **索引用时**：本次 3561 行约 40 秒；全仓库 7.7 万行 + 160 份文档预计显著更久，需实测。
5. **Forgejo 未被直接验证**：走的是本地路径方案，未测试 DeepWiki 能否克隆 Forgejo URL。若后续要用 Git URL 方式，需另做平台适配。

### 7.5 复现方式
```bash
bash docs/poc/run_deepwiki_poc.sh
```
脚本从 `.env` 读密钥（不打印、不落盘），自动起容器 + 等待就绪 + 发一次 RAG 问答。前端打开 `http://127.0.0.1:3000` 可交互式使用 Wiki / Ask / Deep Research。

---

## 9. 方案 C 实测结果（14:21，已完成 ✅）

Graphify 0.9.124（uv 安装 `graphifyy[openai]`）对**告警相关 6 个代码文件 + 3 份设计文档**（约 5200 行）建图，LLM 走**方式 ②**：OpenAI 兼容端点接 `.env` 中的 DeepSeek 云配置（`api.deepseek.com/v1`，模型 `deepseek-flash`）。

### 实测证据

| 检查项 | 结果 |
|---|---|
| `graphify extract`（AST + 语义提取） | ✅ **300 节点 / 515 边 / 11 社区**，1m40s |
| token 成本 | 语义一遍仅 **19,788 in / 21,910 out，约 $0.043**（代码部分零 token，纯本地 AST） |
| `cluster-only`（Leiden 聚类 + LLM 命名社区） | ✅ 8s，生成 `GRAPH_REPORT.md` + `graph.html` |
| `export callflow-html --lang zh-CN` | ✅ 10 章节 / **8 张中文 Mermaid 流程图** / 7 张调用表 |
| `export wiki` | ✅ 21 篇 Wiki 文章（11 个社区各一篇 + 逐节点条目） |
| `graphify query "告警触发后邮件通知怎么发出？失败重试如何处理？"` | ✅ BFS 遍历返回 100 个相关节点，**代码节点带文件+行号、文档节点来自设计稿**，两者同图交织 |

### 与方案 B 的对比（同样的小型告警语料）

| 维度 | 方案 B（DeepWiki-Open） | 方案 C（Graphify + DeepSeek） |
|---|---|---|
| LLM 用途 | 全量索引 embedding + 回答生成 | **仅文档语义提取 + 社区命名**（代码零 LLM） |
| 产出形态 | Wiki 页 + RAG 问答（交互式） | 静态知识图谱 JSON + 交互 HTML + Wiki + CLI 查询 |
| 首次建图耗时 | ~43s（含索引） | ~1m40s（AST+语义） |
| 问答能力 | LLM 生成完整回答，42.7s | 图遍历秒回，答案=节点+边（带溯源），非 LLM 生成 |
| 代码出网 | 不出（本地挂载） | 代码不出网；**文档内容出网到 DeepSeek 云** |
| 增量更新 | 需重新索引 | `graphify update .` **零 API 成本**（仅代码变更时） |
| 额外能力 | Deep Research | 导入环检测、god-nodes、受影响分析、路径查询、git hook 自动更新 |

### 踩坑记录（3 个，都已解决）

1. `graphifyy` 裸包**不含 openai 依赖**，需装 `graphifyy[openai]`（报错信息里写明了装法）。
2. `.env` 中 `DEEPSEEK_LLM_API_KEY` 的值**带字面双引号**（`"sk-..."`），原样读取会 401——提取配置时必须 `strip('"')`。首次失败即为该原因，非密钥失效。
3. `export wiki` 等"图相对路径"命令**必须在仓库目录内运行**，否则报 "graph not found"。

### 产出位置

`$HOME/.iims-poc/graphify-input/graphify-out/` 下：`告警业务流程-中文.html`（推荐先看）、`graph.html`（交互式图谱）、`GRAPH_REPORT.md`（11 社区 + god nodes + 意外连接 + 无导入环）、`wiki/`（21 篇文章，入口 `index.md`）、`graph.json`（267K，可查询图）。

---

## 11. 方案 C 全本地化实测（16:50，已完成 ✅ 零出网）

把 `--backend openai` 指向本地 omlx（`OPENAI_BASE_URL=http://127.0.0.1:8000/v1`，模型 `Qwen3.6-35B-A3B-4bit`），前置做了 omlx 配置调优。

### 11.1 omlx 配置调整（已生效）

原配置 `max_context_window=262144`，但 64GB 机器上 35B-4bit 权重已占 19.27GB，**256k 全量 KV cache 约需 25GB，物理上放不下**，内存守卫（`memory_guard_tier=aggressive`）因此反复压制 prefill，表现为请求极慢甚至超时。

| 项 | 调整前 | 调整后 | 理由 |
|---|---|---|---|
| `max_context_window` | 262144 | **131072** | 覆盖 graphify 单 chunk 60k 输入 + 22k 输出仍有余量，KV 内存减半 |
| `turboquant_kv_enabled` | false | **true**（4-bit，跳过最后一层） | KV cache 再压约 4 倍，长上下文可稳定驻留 |

配置文件 `~/.omlx/model_settings.json`（已备份 `model_settings.json.bak-20261202-context`）；重启 oMLX.app 后 `/v1/models` 返回 `max_model_len: 131072`，`/v1/models` 与本机 `settings.json` 一致。

**实测速度（关键）**：短 prompt 43.6 tok/s；冷启动首个长上下文请求仅 8.6 tok/s（784s 出 6750 tokens）；**预热后稳定 68–105 tok/s**。因此"第一次跑特别慢"是冷启动，不是配置错误——不要像本次一样在 20 分钟处误判杀进程。

### 11.2 本地跑通的关键参数

```bash
export OPENAI_BASE_URL=http://127.0.0.1:8000/v1
export OPENAI_API_KEY=<IIMS_LLM_API_KEY，注意 .env 值带引号需 strip>
export GRAPHIFY_DISABLE_THINKING=1          # 关键：否则输出夹带推理，频繁 hollow/超长
graphify extract <dir> --backend openai --model Qwen3.6-35B-A3B-4bit \
  --force --allow-partial --max-concurrency 3 \
  --token-budget 5000 --api-timeout 3600
```

三个参数都是踩坑换来的：

1. **`GRAPHIFY_DISABLE_THINKING=1`**：不加时本地模型会输出大量推理文本，出现「hollow response（9738 tokens 却零节点）」。
2. **`--token-budget 5000`**：默认 60000 会让单次 JSON 输出超过 16k 上限被截断，graphify 只能递归二分（本次最深到 depth 2），耗时翻倍。细粒度分块后一次成型。
3. **`--api-timeout 3600`**：默认 600s 对本地长生成不够，会静默超时重试（本次前两次失败的主因）。
4. **`--allow-partial`**：graphify 有"防回归守卫"，本地模型对文档节点的命名与 DeepSeek 不同，会被判为"节点缺失"而拒绝写入，必须显式允许。

### 11.3 本地版 vs DeepSeek 版（同一语料）

| 维度 | DeepSeek 云（§9） | 本地 omlx（本节） |
|---|---|---|
| 节点 / 边 / 社区 | 300 / 515 / 11 | **379 / 623 / 41** |
| 耗时 | 1m40s | **21m20s**（冷启动另计） |
| token | 19.8k in / 21.9k out | 29.0k in / **56.4k out**（本地模型啰嗦 2.6 倍） |
| 出网 | 文档内容出网 | **零出网**（仅 127.0.0.1） |
| 图细度 | 社区 11 个，粗 | 社区 41 个，细（含 slow SQL、配置常量等专项簇） |
| 中文流程 HTML | 10 章节 / 8 图 | **18 章节 / 16 图 / 15 张调用表** |
| Wiki | 21 篇 | **51 篇** |
| 查询实测 | 100 节点命中 | 77 节点命中，代码/文档交织，带行号 |

**结论**：本地版产出更细（因为模型把文档拆得更碎、节点更多），但代价是 13 倍耗时 + 2.6 倍输出 token。**质量可用，速度不划算**——适合"文档涉密、只能本地"的场景，或夜间批处理；日常迭代用 DeepSeek 更现实。

### 11.4 零出网验证

- 全程仅设置 `OPENAI_BASE_URL=http://127.0.0.1:8000/v1`，未导出 `DEEPSEEK_LLM_API_KEY`；
- omlx 服务日志逐条记录了本次全部 `Chat completion`（prompt 2161–10579 tokens，68–110 tok/s），无任何外发请求；
- 先前 DeepSeek 版图已自动备份到 `graphify-out/2026-12-02/`，两版可对比。

### 11.5 本地版产出位置

`$HOME/.iims-poc/graphify-input/graphify-out/`：`告警业务流程-本地模型版.html`（18 章节 / 16 张 Mermaid 图）、`graph.html`、`GRAPH_REPORT.md`（41 社区）、`wiki/`（51 篇，入口 `index.md`）、`graph.json`。

---

## 13. 方案 B 全量实测（17:13，已完成 ✅ 零出网）

对**整个仓库**（184 个 py 文件 / 7.7 万行 + 160 份设计文档）跑 DeepWiki-Open 全量 RAG 索引，LLM 与 embedding 全走本地 omlx。

### 13.1 实测数据

| 环节 | 结果 |
|---|---|
| 切块与 embedding | **537 个文档块**，全部走本地 `bge-m3-mlx-4bit`，10m49s（约 1.0 it/s） |
| 索引缓存体积 | **68 MB**（`~/.adalflow-poc`，可复用） |
| 首次问答（含建索引） | HTTP 200，**674.6s（11m14s）** |
| 二次问答（索引命中） | HTTP 200，**6.6s** —— 索引复用生效，交互体验与云服务相当 |
| 生成模型 | 本地 `Qwen3.6-35B-A3B-4bit`（host.docker.internal:8000） |
| 出网 | **零出网**：embedding 与 chat 全部打到 127.0.0.1 |

### 13.2 回答质量（人工抽样核实）

**第一问「一次巡检的完整业务流程」**（回答 6137 字符，四阶段：触发调度 → 并发执行 → 报告生成 → 告警通知）：

| 模型断言 | 核实结果 |
|---|---|
| `scheduler.py:675` = `_tick`、`:398` = `runs_due`、`:82` = `due_projects` | ✅ **三处行号完全命中** |
| `core/inspection_runner.py` 的 `run_concurrent_inspection` | ✅ 存在（第 36 行） |
| `web/routes_inspection.py:50/68` 为 HTTP/DB 巡检入口 | ✅ 命中两个 POST 路由 |
| `build_weekly_report` / `render_weekly_workbook` 在 `core/report.py` | ❌ **模块归属错误**：实际在 `weekly_report.py:202` 与 `reporter/xlsx_weekly.py:92` |

**第二问「db_connections 超 80% 会触发主动告警吗」——这是本次最有价值的负面样例**：

- 模型答"**会触发**"，引用 `alert_rules.py:108-109` 的 `"db_connections": {"warning": 60.0, "critical": 80.0}`；
- 核实：阈值内容真实存在，但在 **`alert_rules.py:80`**（行号错了 28 行）；
- **结论是错的**：`alert_engine.py:10` 明确写着「主机：disk_usage / memory_usage / cpu_usage（**db_connections 是存量档位，引擎未接入**）」。该阈值只用于报告展示与黄标定级，不会产生主动告警。

**这说明：「阈值已定义」≠「阈值已生效」。RAG 能召回定义处，却不会主动去验证调用链是否接线——全量索引也没解决这个问题。**

### 13.3 结论与用法

- **方案 B 全量可行**：11 分钟建一次索引（68MB 缓存），之后每问 6–7 秒。
- **但回答必须抽查**：行号级引用大体准确（抽样 4/5 命中），模块归属和"是否真的生效"这类**接线事实**仍会出错；凡涉及"会不会触发""是否已接入"的判断，必须回到 `alert_engine` / 调用方核对。
- **建议的提问方式**：把"定义在哪"和"是否被调用"拆成两问；或直接问"`process_alerts_for_run` 实际检查了哪些指标"，让检索锚定到引擎文件而非阈值常量。

产出：`DeepWiki全量问答样本.txt`（两问原文）。

---

## 14. 最终建议（定稿）

**B + C 组合，按"是否允许出网"分工**：

| 场景 | 推荐 |
|---|---|
| 文档可出网、追求速度 | 方案 C + DeepSeek（1m40s 建图，$0.04） |
| 文档涉密、必须零出网 | 方案 C + 本地 omlx（21 分钟，产出更细） |
| 要自然语言问答/深度研究 | 方案 B DeepWiki-Open + 本地 omlx：全量索引 11 分钟 / 68MB，之后每问 6–7 秒（§13） |

**运维要点**：本地跑必须带 §11.2 那四个参数；首次长请求慢属冷启动，勿中断；全仓库（160 份文档）本地跑预计数小时，建议只对变更文档增量跑（`graphify update` 代码部分零 API 成本）。

---

*标注"来自代码"的结论均经人工抽样核实；工具星标数来自 GitHub 实时检索（2026-12-02）；模型与端点信息来自用户 .env，密钥未写入任何产出文件。*
