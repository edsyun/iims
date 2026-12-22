# deploy/kb —— 代码知识索引（DeepWiki-Open + 本地 omlx）

在浏览器里对**本仓库代码**提问：RAG 检索 → 本地模型作答，回答带文件依据和 Mermaid 图。
用来替代"翻设计文档猜实现"，专治文档与代码不一致（PoC 实证见
[`docs/_archive/2026-12-21-process/poc/PoC-实测报告.md`](../../docs/_archive/2026-12-21-process/poc/PoC-实测报告.md)）。

**这里共享的是配置，不是服务**：每人用自己的机器起一个容器、各自建一次索引。
真正的"一次部署全组用"需要一台常驻主机，演进路径见 [`docs/dev/kb-index.md`](../../docs/dev/kb-index.md)。

## 前置

- Docker（含 compose v2）；Apple Silicon 上镜像自带 arm64
- 宿主机有大模型端点（默认 `http://127.0.0.1:8000/v1`，当前是 omlx），且模型清单里有
  一个对话模型和一个 embedding 模型
- 有密钥：写在 `deploy/kb/.env` 的 `KB_LLM_API_KEY`，或复用仓库根 `.env` 的 `IIMS_LLM_API_KEY`
- **首次启动需能上外网一次**：镜像 import 期要下载 tiktoken 编码表，之后走本机缓存
  （`~/.kb-index/tiktoken/`，见排障表）

## 三步起服

```bash
cp deploy/kb/.env.example deploy/kb/.env   # 首次；确认模型名与端点
deploy/kb/scripts/up.sh                    # 生成运行时配置 → 起容器 → 等就绪
open http://127.0.0.1:3000                 # 首次提问触发建索引（全仓数分钟）
```

命令行验证（不进浏览器）：

```bash
deploy/kb/scripts/ask.sh "告警抑制窗口是多久？"
deploy/kb/scripts/ask.sh "邮件发送失败怎么处理？" iims_server
```

## 目录

| 路径 | 说明 | 入库 |
| --- | --- | --- |
| `docker-compose.yml` | 唯一入口：镜像、端口、挂载、env_file | ✅ |
| `.env.example` | 键名与默认值，**不含密钥** | ✅ |
| `config/embedder.json`、`config/generator.json` | 配置模板，模型名由脚本渲染 | ✅ |
| `scripts/up.sh` / `reindex.sh` / `ask.sh` | 起服 / 重建索引 / 问答 | ✅ |
| `.env` | 本机配置 | ❌ |
| `.kb-runtime/` | 渲染后的 JSON 与 `runtime.env`（600） | ❌ |
| 索引缓存（默认 `${HOME}/.kb-index/deepwiki`） | faiss 索引，删了重建 | ❌（在仓库外） |

## 三条不可改的约定

1. **容器内仓库路径恒为 `/repos/psp-iims`**。DeepWiki 用 `repo_url` 字符串做索引 key，
   路径一变就是另一套索引；宿主路径只从 `KB_REPO_HOST_DIR` 来（留空自动取 git 根）。
2. **密钥只走 `./.kb-runtime/runtime.env`**（由 up.sh 生成、600）。不要改成
   `environment: OPENAI_API_KEY: ...`——镜像 `start.sh` 的 `export $(grep …)` 会把值打进容器日志。
3. **新增任何 `KB_*` 变量都必须在 `docker-compose.yml` 里显式引用**，否则 `.env` 里写了也静默无效。

## 排障

| 现象 | 原因与处理 |
| --- | --- |
| `mounts denied` | Docker Desktop 未允许该宿主目录，Settings → Resources → File sharing 加上 |
| 问答答非所问 / 说找不到文件 | 索引 key 不是 `/repos/psp-iims`：确认没在 compose 里改挂载点，再 `reindex.sh` |
| `GET /models/config` 里没有目标模型 | omlx 上没这个模型，改 `.env` 的 `KB_LLM_MODEL` 后 `up.sh` |
| 首次提问卡很久 | 正常，全仓建索引需数分钟；看 `docker logs -f kb-deepwiki` |
| 容器反复重启 / OOM | 调大 `KB_MEM_LIMIT`（默认 4g），并给 Docker Desktop 更多内存 |
| 启动即崩，日志报 `openaipublic.blob.core.windows.net` 解析失败 | 镜像 import 期要下载 tiktoken 编码表（约 1.7MB）。在一台能上外网的机器起一次，把 `~/.kb-index/tiktoken/` 整个拷到同路径；之后离线也能起 |
| 日志里出现 `OPENAI_API_KEY=` | 镜像自身行为，`logging` 已限 20m×2；排查完 `docker compose down` 重建容器 |

## 与 `docs/poc/` 的关系（现 `docs/_archive/2026-12-21-process/poc/`）

`docs/poc/`（现 `docs/_archive/2026-12-21-process/poc/`）是 2026-12-02 的 PoC 现场证据（报告、问答原文、生成样例），**不再往里加东西**；
其中 `run_deepwiki_poc.sh` 写死了当时的绝对路径，仅作历史留档，日常用本目录的 `scripts/`。
两份 DeepWiki 配置已迁到本目录 `config/`。
