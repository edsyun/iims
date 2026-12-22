#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地 oMLX（OpenAI 兼容 /chat/completions）客户端。

配置优先级：环境变量 > ~/.omlx/settings.json > 报错。
    IIMS_OMLX_BASE   默认 http://127.0.0.1:8000/v1
    IIMS_OMLX_API_KEY  API key（不设则读 settings.json 的 auth.api_key）
    IIMS_OMLX_MODEL  默认 Qwen3.6-35B-A3B-4bit
凭据绝不写进仓库，也不打印。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from urllib import request


def _api_key() -> str:
    key = os.environ.get("IIMS_OMLX_API_KEY", "")
    if key:
        return key
    settings = Path(os.environ.get("IIMS_OMLX_SETTINGS", Path.home() / ".omlx" / "settings.json"))
    try:
        return json.loads(settings.read_text())["auth"]["api_key"]
    except (OSError, KeyError, ValueError) as exc:
        raise SystemExit("找不到 oMLX API key：请设 IIMS_OMLX_API_KEY 或检查 ~/.omlx/settings.json") from exc


BASE = os.environ.get("IIMS_OMLX_BASE", "http://127.0.0.1:8000/v1")
MODEL = os.environ.get("IIMS_OMLX_MODEL", "Qwen3.6-35B-A3B-4bit")


def chat(messages, model: str = "", temperature: float = 0.2, max_tokens: int = 4000, timeout: int = 2400):
    """返回 (文本, 耗时秒, usage 字典)。"""
    body = json.dumps({
        "model": model or MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }).encode("utf-8")
    req = request.Request(
        f"{BASE}/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {_api_key()}"},
    )
    t0 = time.time()
    with request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"], time.time() - t0, data.get("usage", {})


if __name__ == "__main__":
    text, dt, usage = chat([{"role": "user", "content": "用一句话说明 HTTP 404 的含义。"}], max_tokens=200)
    print(f"[{dt:.1f}s] {text.strip()}")
