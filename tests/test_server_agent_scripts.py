"""主机侧脚本：渲染正确性 + 三条硬约束的静态校验（**不进 CI 真跑主机**）。"""

from __future__ import annotations

import base64
import re
import shutil
import subprocess

import pytest

from iims_server import agent_scripts


def test_read_script_rejects_paths_outside_the_package():
    with pytest.raises(ValueError):
        agent_scripts.read_script("../secrets.txt")


def test_render_install_script_bakes_server_token_and_agent_body():
    script = agent_scripts.render_install_script(
        server_url="https://iims.example.com/", token="iims_agent_abc"
    )
    assert "__IIMS_SERVER__" not in script and "__IIMS_TOKEN__" not in script
    assert "__IIMS_AGENT_B64__" not in script
    assert "IIMS_SERVER=https://iims.example.com" in script or "'https://iims.example.com'" in script
    assert "iims_agent_abc" in script
    body = base64.b64encode(
        agent_scripts.read_script(agent_scripts.AGENT_SCRIPT_NAME).encode()
    ).decode()
    assert body in script


def test_agent_script_never_exports_the_token_and_never_puts_it_in_argv():
    """三条硬约束（改动 agent 脚本前先读，tests/test_server_agent_scripts.py 钉着前两条）：

    1. 令牌**不 export**（被采集的命令看不到它）；
    2. 令牌与正文**不进 argv**（否则 `ps` 能看到）——令牌只出现在 curl 的**配置文件**里；
    3. 脚本**永远 exit 0**（cron 下非 0 退出会天天发邮件）。
    """
    text = agent_scripts.read_script(agent_scripts.AGENT_SCRIPT_NAME)
    assert "export IIMS_TOKEN" not in text
    assert "--data-binary \"@" not in text  # 正文走 curl 配置文件，不挂在命令行上
    assert re.search(r"curl -K ", text), "令牌必须经 curl -K <0600 配置文件> 传递"
    assert text.rstrip().endswith("exit 0")


@pytest.mark.skipif(shutil.which("sh") is None, reason="需要 POSIX sh")
def test_both_scripts_are_syntactically_valid_posix_sh():
    for name in (agent_scripts.AGENT_SCRIPT_NAME, agent_scripts.INSTALL_SCRIPT_NAME):
        path = agent_scripts._DIR / name
        result = subprocess.run(["sh", "-n", str(path)], capture_output=True, text=True)
        assert result.returncode == 0, f"{name} 语法错误：{result.stderr}"
