# iims_server/collector/k8s_auth.py
"""认证 provider（设计 §3.2）：**通道 B 静态 token**；通道 A（console 登录）只留接口。

判定/采集层不认"登录"这件事——`k8s_snapshot` 只接 `authorization_header()` 回调。
Q14（SA token 经 console 透传）与 6443 回退两个结果**都不改判定层与 DAO**，
只改 `k8s_cluster.base_url` 与这里的 provider 选择。

token 的红线由结构保证（AGENTS.md §2 第 6 条同一口径）：

* 明文只在内存实参里存活，**不进 argv、不进日志、不进报告**；`repr` 恒打掩码；
* ①密文入库（DAO 解密后注入）是主通道；③挂载目录文件是兜底——`load_token_file`
  只认显式路径、**要求属主可读之外无权限位**，读失败给中文原因不吐内容；
* 异常文案永远不带 header 值。
"""

from __future__ import annotations

import os

__all__ = ["K8sTokenProvider", "ConsoleLoginProvider", "K8sCredentialUnavailable",
           "load_token_file"]


class K8sCredentialUnavailable(Exception):
    """凭据缺失/不可读；``str(err)`` 是可直接展示的中文原因，**绝不含 token 内容**。"""


class K8sTokenProvider:
    """通道 B：只读 ServiceAccount 静态 token（默认，已拍板）。"""

    def __init__(self, token: str) -> None:
        text = (token or "").strip()
        if not text:
            raise K8sCredentialUnavailable("K8s token 为空：请先在配置里录入只读 SA token")
        self._token = text

    def authorization_header(self) -> str:
        return f"Bearer {self._token}"

    def __repr__(self) -> str:
        return "K8sTokenProvider(<redacted>)"

    def __str__(self) -> str:                    # 防 f-string/format 泄明文
        return self.__repr__()


class ConsoleLoginProvider:
    """通道 A 回退（console 用户名口令换 session）：**首期不实现、不留 TODO 桩**。

    存在意义只有一个——§3.2 的抽象要求 A/B 同接口：Q14 若最终要求走登录态，
    新增本类的实现即可，DAO/判定/页面/报告零改动。误配 `auth_mode=console_login`
    时当场抛中文原因，绝不退化成匿名继续。
    """

    def __init__(self, *_args, **_kwargs) -> None:
        raise K8sCredentialUnavailable(
            "console 登录通道首期未启用：请改用静态 token（auth_mode=static_token）"
            "并录入只读 SA token（Q14 透传验证通过后另行开启）"
        )


def load_token_file(path: str) -> str:
    """兜底通道③：从挂载目录读 token 文件（设计 §8.2：只作①不可用时备份）。

    只认显式路径；权限位必须收紧到属主可读（0o77 掩码外一位都不许亮）——
    文件形态的"权限靠属主"本来就比密文表弱，这里是它唯一的守门动作。
    读失败给原因，**不回显文件内容**。
    """
    if not path:
        raise K8sCredentialUnavailable("未配置 token 文件路径")
    try:
        mode = os.stat(path).st_mode
    except OSError as exc:
        raise K8sCredentialUnavailable(f"token 文件不可读：{exc.strerror or path}") from exc
    if mode & 0o077:
        raise K8sCredentialUnavailable(
            "token 文件权限过宽（组/其他可读）：请 chmod 600 后重试"
        )
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read().strip()
    except OSError as exc:
        raise K8sCredentialUnavailable(f"token 文件读取失败：{exc.strerror or path}") from exc
    if not text:
        raise K8sCredentialUnavailable("token 文件为空")
    return text
