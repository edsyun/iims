"""iims_server/agent_scripts/ —— **主机侧** agent 脚本（随包分发，服务端按主机渲染后下发）。

两个文件：

- ``iims-agent.sh`` ：主机上每分钟跑一次的 agent（心跳 → 采集 → 回传）；
- ``install.sh`` ：安装器**模板**（占位符由 :func:`render_install_script` 替换）。

⚠️ 新增这个子包**必须**同步 ``pyproject.toml`` 的 ``[tool.setuptools] packages`` 与
``package-data``：漏了不会报错，只在**非 editable 安装**（Docker 的 ``pip install '.[server]'``、
真实 wheel）静默缺文件，运行期才 ``FileNotFoundError``（AGENTS.md §6 已为此警告过一次）。
"""

from __future__ import annotations

import base64
from pathlib import Path

__all__ = [
    "AGENT_SCRIPT_NAME",
    "INSTALL_SCRIPT_NAME",
    "read_script",
    "render_install_script",
]

_DIR = Path(__file__).parent
AGENT_SCRIPT_NAME = "iims-agent.sh"
INSTALL_SCRIPT_NAME = "install.sh"

_PLACEHOLDER_SERVER = "__IIMS_SERVER__"
_PLACEHOLDER_TOKEN = "__IIMS_TOKEN__"
_PLACEHOLDER_BODY = "__IIMS_AGENT_B64__"


def read_script(name: str) -> str:
    """读包内脚本（UTF-8）。``name`` 只允许包内**文件名**：不接受路径分隔符。"""
    if "/" in name or "\\" in name or name.startswith("."):
        raise ValueError(f"脚本名必须是包内文件名（不含路径）：{name}")
    return (_DIR / name).read_text(encoding="utf-8")


def render_install_script(*, server_url: str, token: str) -> str:
    """渲染安装器：填入对外地址、明文令牌、agent 脚本正文的 base64。

    三个占位符**必须全部替换**：漏一个就会把 ``__IIMS_TOKEN__`` 这种字面量装到主机上，
    症状是"心跳永远 401 而看不出为什么"，所以这里残留占位符时直接抛异常（响亮失败）。
    """
    body = base64.b64encode(read_script(AGENT_SCRIPT_NAME).encode("utf-8")).decode("ascii")
    script = (
        read_script(INSTALL_SCRIPT_NAME)
        .replace(_PLACEHOLDER_SERVER, server_url.rstrip("/"))
        .replace(_PLACEHOLDER_TOKEN, token)
        .replace(_PLACEHOLDER_BODY, body)
    )
    for leftover in (_PLACEHOLDER_SERVER, _PLACEHOLDER_TOKEN, _PLACEHOLDER_BODY):
        if leftover in script:
            raise RuntimeError(f"安装器模板里还有未替换的占位符 {leftover}（模板与渲染器漂移了）")
    return script
