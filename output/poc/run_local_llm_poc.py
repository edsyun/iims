#!/usr/bin/env python3
"""PoC：用本地 omlx (OpenAI 兼容端点) 把代码转成业务流程说明。

用法：python3 output/poc/run_local_llm_poc.py
配置从 /Users/zhangxc/workspace/pspprj/psp-iims/.env 读取（密钥不打印、不落盘）。
"""
import json
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = Path("/Users/zhangxc/workspace/pspprj/psp-iims/.env")
OUT = ROOT / "output/poc/本地LLM生成-告警流程说明.md"

# 1) 读取配置
cfg = {}
for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        cfg[k.strip()] = v.strip().strip('"').strip("'")

base = cfg["LOCAL_LLM_BASE_URL"].rstrip("/")
key = cfg["IIMS_LLM_API_KEY"]
model = cfg["IIMS_LLM_MODEL"]

# 2) 组装代码上下文：从真实文件抽取关键片段（不上传整个仓库）
def snippet(path, start, end, label):
    lines = (ROOT / path).read_text(encoding="utf-8").splitlines()
    body = "\n".join(f"{i+start}: {lines[i]}" for i in range(start - 1, min(end, len(lines))))
    return f"### {label} ({path}:{start}-{end})\n```python\n{body}\n```"

parts = [
    snippet("iims_server/alert_engine.py", 1, 30, "引擎职责与检测范围"),
    snippet("iims_server/alert_engine.py", 675, 735, "主入口 process_alerts_for_run"),
    snippet("iims_server/alert_engine.py", 104, 160, "主机阈值检查 check_host_alerts"),
    snippet("iims_server/alert_engine.py", 530, 567, "阈值判定 _threshold_triggers"),
    snippet("iims_server/dao/alert_records.py", 281, 322, "抑制判定 is_suppressed"),
    snippet("iims_server/dao/alert_rules.py", 76, 100, "默认阈值 DEFAULT_THRESHOLDS"),
]
code_context = "\n\n".join(parts)

system = (
    "你是资深产品经理兼架构师，擅长把后端代码翻译成业务人员能看懂的流程说明。"
    "要求：严格基于给定代码事实，不臆测；用中文；输出 Markdown。"
)
user = f"""下面是一套巡检系统「主动告警」模块的真实代码片段。请生成一份**给业务/运维人员看**的流程说明，包含：

1. 一句话概括这套告警机制的本质。
2. 用 Mermaid flowchart 画出从「一轮巡检结束」到「告警通知发出」的完整流程（节点用中文，标注关键判断）。
3. 用表格列出业务规则：阈值从哪来、如何判定、什么情况不通知（抑制）、发通知的渠道、有没有自动恢复。
4. 指出 2 个业务人员最容易误解的点（基于代码事实）。

代码片段：
{code_context}

注意：只根据代码事实回答。如果代码里看不到某项能力（例如持续 N 分钟判定、自动恢复），请明确写"代码中未发现"，不要脑补。
"""

payload = {
    "model": model,
    "messages": [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ],
    "temperature": 0.2,
    "max_tokens": 4096,
    "stream": False,
}
req = urllib.request.Request(
    base + "/chat/completions",
    data=json.dumps(payload).encode("utf-8"),
    headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
)
print(f"调用本地模型 {model} @ {base} ...")
with urllib.request.urlopen(req, timeout=600) as r:
    data = json.loads(r.read().decode("utf-8"))
answer = data["choices"][0]["message"]["content"]
usage = data.get("usage", {})

header = (
    "# 本地 LLM 生成的告警流程说明（PoC 实测）\n\n"
    f"> 模型：`{model}` · 端点：`{base}` · 生成时间：2026-12-02\n"
    f"> 输入：alert_engine.py / alert_records.py / alert_rules.py 关键片段（约 {len(code_context.splitlines())} 行）\n"
    f"> token 用量：prompt={usage.get('prompt_tokens')} completion={usage.get('completion_tokens')}\n\n---\n\n"
)
OUT.write_text(header + answer + "\n", encoding="utf-8")
print(f"已写入 {OUT} ({len(answer)} 字符)")
