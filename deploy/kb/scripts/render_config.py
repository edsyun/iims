#!/usr/bin/env python3
"""把 config/*.json 模板渲染成容器可直接挂载的配置。

为什么要有这一步：DeepWiki 的 generator.json / embedder.json 是**纯 JSON，不做环境变量插值**，
模型名又因机器而异（每人的 omlx 上模型清单不一定相同）。若直接把 .env 的模型名写死进 JSON，
换人就要手改两个文件——那正是"每人自己摸索一遍"的老问题。

渲染结果写进 .kb-runtime/（已被 .gitignore 排除），模板保持可入库、可 diff。

用法：
    KB_LLM_MODEL=... KB_EMBED_MODEL=... python3 scripts/render_config.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent  # deploy/kb


def load(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def dump(obj: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def main() -> int:
    model = os.environ.get("KB_LLM_MODEL", "").strip()
    embed_model = os.environ.get("KB_EMBED_MODEL", "").strip()
    if not model or not embed_model:
        print("render_config: KB_LLM_MODEL / KB_EMBED_MODEL 未设置", file=sys.stderr)
        return 2

    out_dir = PKG / ".kb-runtime"

    embedder = load(PKG / "config" / "embedder.json")
    embedder.setdefault("embedder", {}).setdefault("model_kwargs", {})["model"] = embed_model
    dump(embedder, out_dir / "embedder.json")

    generator = load(PKG / "config" / "generator.json")
    provider = generator.setdefault("providers", {}).setdefault("openai", {})
    # 只保留当前模型一条：多留几条会让前端下拉出现本机根本不存在的模型。
    provider["default_model"] = model
    provider["models"] = {model: {"temperature": 0.3}}
    generator["default_provider"] = "openai"
    dump(generator, out_dir / "generator.json")

    print(f"render_config: generator={model} embedder={embed_model} -> {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
