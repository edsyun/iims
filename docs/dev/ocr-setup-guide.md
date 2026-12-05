# ocr（Open Code Review）安装与本地 omlx 接入验证

> 工具：阿里开源 AI 代码审查 CLI（`@alibaba-group/open-code-review`）
> 验证日期：2026-12-05
> 状态：✅ 安装、配置、端到端审查全部通过

## 1. 安装

```bash
npm install -g @alibaba-group/open-code-review
```

- 版本：v1.14.9（darwin/arm64）
- 命令：`ocr`（managed node 22.23.4，全局 bin）
- 前置：node ≥ 18、git ≥ 2.41（本机均满足）

## 2. LLM 配置（本地 omlx）

ocr 跑在 mac 本机（非容器），直接访问 `127.0.0.1:8000`，**不需要** `host.docker.internal`（那是给容器访问宿主用的）。

非交互配置（`ocr config set`，无需走交互 UI）：

```bash
ocr config set provider omlx
ocr config set custom_providers.omlx.url http://127.0.0.1:8000/v1
ocr config set custom_providers.omlx.protocol openai
ocr config set custom_providers.omlx.api_key "<.env 的 IIMS_LLM_API_KEY>"
ocr config set model Qwen3.6-35B-A3B-4bit
```

| 项 | 值 | 来源 |
|---|---|---|
| provider | `omlx`（自定义，OpenAI 协议） | — |
| url | `http://127.0.0.1:8000/v1` | `.env` 的 `LOCAL_LLM_BASE_URL`（注意：不是 `IIMS_LLM_BASE_URL`，后者是容器视角） |
| model | `Qwen3.6-35B-A3B-4bit` | `.env` 的 `IIMS_LLM_MODEL` |
| api_key | `.env` 的 `IIMS_LLM_API_KEY` | 与 `~/.omlx/settings.json` 的 `auth.api_key` 同值 |

## 3. 验证结果（三层全过）

| 层 | 命令 | 结果 |
|---|---|---|
| ① omlx 服务 + key | `curl /v1/models`（带 Bearer key） | ✅ 模型列表返回（bge-reranker / DeepSeek-OCR / Qwen3.6…） |
| ① 真实模型调用 | `curl /v1/chat/completions`（"ping" → "pong"） | ✅ 20 tokens 正常响应 |
| ② ocr 配置读取 | `ocr review --from HEAD~3 --to HEAD` | ✅ provider/model 正确加载 |
| ③ 端到端审查 | `ocr scan --path iims_server/web/nav.py` | ✅ 真实消耗 input 5629 + output 663 tokens，11s，结论 "Looks good to me" |

## 4. 排查记录：一个假警报

首次测试时 omlx 报 `Invalid API key`，一度怀疑 key 失效。实际排查：

- `.env` 的 key 与 `~/.omlx/settings.json` 的 `auth.api_key` 完全一致
- 服务重启后**同一 key 直接通过**——首次失败是服务异常态（进程中途挂掉、端口残留）的误拒
- 教训：omlx 报认证错误时，先确认服务进程健康（`lsof -iTCP:8000 -sTCP:LISTEN`），再怀疑 key

## 5. 安全行为（实测）

`ocr review` 自动跳过以下文件，**不会送进 LLM**：

- `.env.dfr`（内置敏感路径规则）
- `.md` 文档（路径/扩展名过滤规则）

与仓库"凭据绝不进日志/不外发"红线一致，无需额外配置。

## 6. 日常用法

```bash
ocr review                    # 审工作区变更（暂存+未暂存+未跟踪，自动过滤敏感/非代码文件）
ocr review --from develop     # 审分支差异
ocr review --commit <sha>     # 审单个 commit
ocr scan --path iims_server/  # 全量扫目录（无需 git 历史）
ocr review --format json --output result.json   # 结构化结果
```

## 7. 备注

- **Delegation Mode**（`ocr delegate`）：复用宿主 Agent 自身模型，无需单独配 LLM——与本机 omlx 配置二选一即可
- omlx 重启后模型加载约 20 分钟；服务长时间空闲可能自动停（idle_timeout），审查前先确认端口在听
- 若后续要接进 pre-commit / CI：审查范围建议限定 `iims_server/` + `scripts/` + `tests/`，文档与交接文件由内置规则自动排除
