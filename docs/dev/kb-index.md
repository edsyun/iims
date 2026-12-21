# 代码知识索引（deploy/kb）

面向开发者：怎么起、共享到什么程度、为什么这么切。
PoC 结论与实测证据见 [`docs/_archive/2026-12-21-process/poc/PoC-实测报告.md`](../../docs/_archive/2026-12-21-process/poc/PoC-实测报告.md)；
用法速查见 [`deploy/kb/README.md`](../../deploy/kb/README.md)。

---

## 1. 它解决什么

对仓库代码提问（"告警抑制窗口多久""邮件失败怎么处理"），检索相关代码片段后交给本地大模型作答，
回答带文件依据。价值在**纠文档与实现的偏差**：PoC 实测过设计稿写着"连接数超阈值会告警"、
代码里其实只做展示不进告警记录。

它**不**做的事：不写代码、不改仓库、不做发布门禁。结论仍要人工核实（PoC 里本地模型约 80% 准确，
RAG 补足上下文后幻觉显著减少，但漏文件仍会发生）。

## 2. 当前档位：L1（配置共享）

| 级别 | 共享什么 | 每人还要做什么 |
| --- | --- | --- |
| **L1（现在）** | compose + 配置模板 + 脚本，入 `deploy/kb/` | 本机 `up.sh` 起一次容器，各自建索引 |
| L2 | L1 + 索引缓存导出 | 起容器，不重建索引 |
| L3 | 一台常驻主机跑端点 + 索引服务 | 只需打开 URL |

**为什么停在 L1**：2026-12-02 决议——暂无共享主机。L1 已经解决"每人自己摸一遍 `docker run`
和改 JSON"，剩下的成本是每人 5 分钟起服 + 一次建索引。升级到 L3 的**唯一前置**是找一台
能常驻、跑得动 35B 的内网机器（或已有团队共用的 LLM 网关），不是目录问题。

## 3. 目录与职责

```
deploy/kb/
├── docker-compose.yml     # 唯一入口；三条约定写在文件头注释里
├── .env.example           # 键名与默认值，不含密钥
├── config/                # DeepWiki 配置**模板**（模型名由脚本渲染，不手改）
├── scripts/
│   ├── _common.sh         # 公共解析：仓库根 / 仓库路径 / 索引目录 / 端口
│   ├── render_config.py   # 模板 + .env → .kb-runtime/*.json
│   ├── up.sh  reindex.sh  ask.sh
│   └── …
└── README.md
```

运行时产物（不入库）：`.env`、`.kb-runtime/`、索引缓存（默认 `${HOME}/.kb-index/deepwiki`）、
tiktoken 缓存（默认 `${HOME}/.kb-index/tiktoken`，与索引分开，`reindex` 不会误删）。

## 4. 硬边界

1. **容器内仓库路径恒为 `/repos/psp-iims`** —— 索引 key 就是这个字符串。compose 里不提供覆盖变量，
   改它等于让全组索引互相失效。
2. **路径一律运行时现算**：仓库根 `git rev-parse --show-toplevel`、宿主路径从 `KB_REPO_HOST_DIR`，
   禁止在脚本里写死 `/Users/...`（PoC 脚本的老毛病，见 `_common.sh` 头注释）。
3. **密钥不进 compose、不进 argv**：由 `up.sh` 写 `./.kb-runtime/runtime.env`（600）供 `env_file` 读，
   并优先复用仓库根 `.env` 的 `IIMS_LLM_API_KEY`，避免同一把钥匙存两份。镜像 `start.sh` 会把
   环境里的 key `export` 进日志，故日志轮转限 20m×2 且排查完应重建容器。
4. **仓库只读挂载**（`:ro`）：索引服务绝不写回工作树。
5. **新增 `KB_*` 必须在 compose 里显式引用**，否则 `.env` 静默无效（与根 compose 同一个坑）。
6. **tiktoken 缓存必须持久化**：镜像在 import 期就拉 `cl100k_base`，默认落在容器 `/tmp`，容器一重建就没了；
   内网/离线机器会直接崩在 import。故单独挂 `${HOME}/.kb-index/tiktoken` 并设 `TIKTOKEN_CACHE_DIR`
   ——**不要**把它塞进索引目录，否则 `reindex.sh` 清索引时会连编码表一起删（2026-12-02 实机踩到）。

## 5. 验收（改完这套东西怎么证明没坏）

不连真实模型也能验的部分：

```bash
python3 -m json.tool deploy/kb/config/embedder.json  >/dev/null   # 模板是合法 JSON
KB_LLM_MODEL=x KB_EMBED_MODEL=y python3 deploy/kb/scripts/render_config.py
grep -c '"model": "y"' deploy/kb/.kb-runtime/embedder.json        # 渲染确实改到模型名
docker compose -f deploy/kb/docker-compose.yml config >/dev/null  # 变量都能解析（需 .env）
```

真机验收到"能问一句并给出代码依据"为止：

```bash
deploy/kb/scripts/up.sh && deploy/kb/scripts/ask.sh "告警抑制窗口是多久？"
```

只想确认"配置被正确读到"（不必等建索引）：

```bash
curl -s http://127.0.0.1:8001/models/config        # 模型清单应与 .env 的 KB_LLM_MODEL 一致
curl -s "http://127.0.0.1:8001/local_repo/structure?path=/repos/psp-iims" | head -c 120
docker compose -f deploy/kb/docker-compose.yml ps  # 应为 Up (healthy)
```

## 6. 升级到 L3 时要动的地方

- `docker-compose.yml` 加部署目标（常驻主机用的 compose 或 `restart: always` + 反代）；
- 索引缓存改到主机持久盘，做一个 `reindex` 的定时或钩子（代码变更后重建）；
- 端点从 `host.docker.internal:8000` 换成团队共享的 LLM 网关地址；
- 加访问控制（现在是 `127.0.0.1` 直连，无鉴权，**不要直接暴露到办公网**）。

前三项都只动 `deploy/kb/` 内部，脚本参数化已经为此留好口子。
