# iims_server/secretstore.py
"""检查项密码与项目 webhook 的密文存取（服务端）。

三条语义（与规格 §8.4 一致，Task 5/6/7/12 照此实现）：

1. **空串 ``""`` = 没有这个秘密**，不是错误：``encrypt_secret("")`` 原样返回 ``""``
   （不对空串加密），``decrypt_secret("")`` 原样返回 ``""``，``decrypt_or_reason("")``
   返回 ``(False, NOT_SET)``。库里 ``password_enc = ''`` 就是"未设置"。
   ``None`` 是 **DAO 层**的"不修改"语义（表单留空）：本层**不处理 None**，只管加解密——
   加密层替 DAO 猜 None 是"清空"还是"保持"，只会把 DAO 的 bug 伪装成用户的操作。
2. **加密只在这里发生，AAD 只有三个构造点**：
   - :func:`core.secrets.record_aad` —— **项目维度**（检查项密码、项目 webhook、主机凭据），
     ``project_id`` 一律是 **slug**（`project.slug`，**不是** `project.project_id` 那个 uuid）；
   - :func:`core.secrets.user_aad` —— **用户维度**（组合鉴别种子），无项目维度，
     AAD 形如 ``user:<用户id>:<用途>``（2026-12-01 起）；
   - :func:`core.secrets.system_aad` —— **系统级**（系统 SMTP 密码，2026-12-19 起），
     无项目无用户维度，AAD 形如 ``system:<用途>``。

   混用 slug 与整数主键/uuid 会让解密抛 `DecryptError`（文案是"密钥不匹配、密文被篡改…"），
   看上去像密钥坏了，极难排查（S2 计划 §0.2 第 13 条，事实清单头号陷阱）。三个调用约定：
   - 检查项密码：``record_aad(<行 id>, <slug>)``，行 id 是 ``uuid4().hex``；
   - 项目 webhook：``record_aad("feishu_webhook", <slug>)``；
   - MFA 种子：``user_aad(<user_id>, "totp")``，**绝不**把 user_id 塞进 ``record_aad``
     的 ``project_id`` 位置（那会让"用户"与"项目"两类秘密共用 AAD 形状）。
3. **解密失败绝不抛到页面上**：``decrypt_or_reason()`` 把密钥缺失/损坏、密文对不上
   全部收敛成 ``(False, 中文原因)``，页面只显示"已设置 / 未设置 / 密钥不可读"三态。
   需要"失败即抛"的地方（DAO 写入校验、导入等价性）用 ``decrypt_secret()``。

密钥路径不在这里固化：``load_master_key()`` 按**调用时**读
``iims_server.paths.secret_key_file()``（``IIMS_SECRET_KEY_PATH``），缺失或损坏都返回
``None``，交给页面降级。

只依赖 ``core.secrets``（**复用**，不在服务端重写 AES-GCM）、``iims_server.paths`` 与标准库
``logging``。日志是本包**首次**引入（`iims_server/` 其余模块还没有 logging）：`decrypt_or_reason`
的兜底分支必须可观测，否则将来 ``core`` API 漂移只会表现成"页面突然变成不可读"而无人知道。
日志**只打 token 的类型名**，绝不打 token 值（那可能含密文）。
"""

from __future__ import annotations

import logging

from iims_server.core import secrets as core_secrets
from iims_server import paths

#: 只打类型名与固定文案，**绝不打 token 值**（密文进日志等于把密文搬到另一处）。
_logger = logging.getLogger(__name__)

__all__ = [
    "NOT_SET",
    "KEY_UNREADABLE",
    "DECRYPT_FAILED",
    "encrypt_secret",
    "decrypt_secret",
    "decrypt_or_reason",
    "encrypt_user_secret",
    "decrypt_user_secret",
    "encrypt_system_secret",
    "decrypt_system_secret",
    "load_master_key",
]

#: 空串（没有这个秘密）给页面/调用方的中文原因。
NOT_SET = "未设置"
#: 密钥不可读（文件缺失、文件内容非法，或传进来的密钥本身长度/类型不对）的中文原因。
KEY_UNREADABLE = "密钥不可读"
#: 密钥没问题、但密文解不开（AAD 对不上、被篡改、格式坏）的中文原因。
DECRYPT_FAILED = "密文无法解密（密钥不匹配或数据被篡改）"


def encrypt_secret(plaintext: str, key: bytes, *, record_id: str, project_id: str) -> str:
    """加密一条秘密，返回 ``"v1.<base64url>"`` 文本；空串按"没有这个秘密"返回 ``""``。

    ``project_id`` 必须是 **slug**；``record_id`` 是检查项的 ``uuid4().hex``（或项目
    webhook 的字符串常量 ``"feishu_webhook"``）——**唯一**构造点是
    `core_secrets.record_aad(record_id, project_id)`，别在这里手拼 AAD 格式。
    """
    if plaintext == "":
        return ""
    return core_secrets.encrypt(
        plaintext, key, aad=core_secrets.record_aad(record_id, project_id)
    )


def decrypt_secret(token: str, key: bytes, *, record_id: str, project_id: str) -> str:
    """解密；能解就返回明文，**不能解一律抛 `DecryptError`**（调用方决定降级还是报错）。

    空串 ``""`` 不是密文而是"没有这个秘密"，原样返回 ``""``（不是异常）。
    密钥长度/类型不对仍抛 `KeyInvalidError`（那是配置错误，不是密文问题）——
    页面要走降级路径请用 `decrypt_or_reason()`。
    """
    if token == "":
        return ""
    return core_secrets.decrypt(
        token, key, aad=core_secrets.record_aad(record_id, project_id)
    )


def decrypt_or_reason(
    token: str, key: bytes | None, *, record_id: str, project_id: str
) -> tuple[bool, str]:
    """页面友好的读取：``(是否可读, 明文或不可读时的中文原因)``，**绝不抛异常**。

    - 空串 → ``(False, "未设置")``：没有秘密要读，轮不到密钥；
    - ``key is None``（`load_master_key()` 读不到）或密钥本身不合法 →
      ``(False, "密钥不可读")``；
    - 密钥没问题但解不开（AAD 对不上、被篡改、格式坏）→ ``(False, "密文无法解密…")``；
    - 能解开 → ``(True, 明文)``。

    页面拿这个函数的返回值就能渲染"已设置 / 未设置 / 密钥不可读"三态，不会 500。末尾的
    ``except Exception`` 是 core API 漂移的兜底（现实契约输入下 core 自己已把 token 类型/格式/
    空串归一成 `DecryptError`、key 问题归一成 `KeyInvalidError`，所以对 ``str|bytes|None``
    走不到）：命中时**先记一条 ERROR 日志再降级**（只打 token 类型名，绝不打值），
    免得"页面突然变成不可读"成为无人知道的静默故障。
    """
    try:
        # 空串判断也放进 try：`token == ""` 遇到 `__eq__` 抛异常的 token 会逃出去，
        # 而"绝不抛到页面"是硬契约，必须在**字面上**也成立。
        if token == "":
            return False, NOT_SET
        if key is None:
            return False, KEY_UNREADABLE
        return True, decrypt_secret(
            token, key, record_id=record_id, project_id=project_id
        )
    except core_secrets.DecryptError:
        # 密钥是对的，问题在密文/AAD：这是"数据对不上"，不是"密钥坏了"
        return False, DECRYPT_FAILED
    except core_secrets.SecretError:
        # KeyInvalidError（传进来的密钥长度/类型不对）：密钥层面的问题
        return False, KEY_UNREADABLE
    except Exception:
        # 硬契约是"绝不抛到页面"：意外异常也只降级，不把 500 带给用户。
        # 但**不删兜底也不静默**——留痕，将来 core API 漂移才有人知道。
        _logger.exception(
            "decrypt_or_reason 意外失败：token 类型 %s", type(token).__name__
        )
        return False, DECRYPT_FAILED


def encrypt_user_secret(plaintext: str, key: bytes, *, user_id: str, purpose: str) -> str:
    """加密一条**用户级**秘密（当前唯一使用者：MFA 种子），AAD 走 ``user_aad``。

    与 :func:`encrypt_secret` 的分工是 AAD 语义，不是算法：两者都复用
    ``core.secrets.encrypt``。空串仍按"没有这个秘密"返回 ``""``。
    """
    if plaintext == "":
        return ""
    return core_secrets.encrypt(
        plaintext, key, aad=core_secrets.user_aad(user_id, purpose)
    )


def decrypt_user_secret(
    token: str, key: bytes, *, user_id: str, purpose: str
) -> str:
    """解密用户级秘密；解不开一律抛 ``DecryptError``（调用方决定降级还是报错）。

    空串返回 ``""``（"没有这个秘密"），与 :func:`decrypt_secret` 同口径。
    """
    if token == "":
        return ""
    return core_secrets.decrypt(
        token, key, aad=core_secrets.user_aad(user_id, purpose)
    )


def encrypt_system_secret(plaintext: str, key: bytes, *, purpose: str) -> str:
    """加密一条**系统级**秘密（当前唯一使用者：系统 SMTP 密码），AAD 走 ``system_aad``。

    与 :func:`encrypt_secret` / :func:`encrypt_user_secret` 的分工是 AAD 语义，不是
    算法：三者都复用 ``core.secrets.encrypt``，只是归属维度不同（项目 / 用户 / 系统）。
    空串仍按"没有这个秘密"返回 ``""``。
    """
    if plaintext == "":
        return ""
    return core_secrets.encrypt(
        plaintext, key, aad=core_secrets.system_aad(purpose)
    )


def decrypt_system_secret(token: str, key: bytes, *, purpose: str) -> str:
    """解密系统级秘密；解不开一律抛 ``DecryptError``（调用方决定降级还是报错）。

    空串返回 ``""``（"没有这个秘密"），与 :func:`decrypt_secret` 同口径。
    """
    if token == "":
        return ""
    return core_secrets.decrypt(
        token, key, aad=core_secrets.system_aad(purpose)
    )


def load_master_key() -> bytes | None:
    """读 ``iims_server.paths.secret_key_file()``；缺失/损坏 → ``None``（页面降级用）。

    路径按**调用时**的环境变量算（AGENTS.md §2 第 5 条），测试用
    ``monkeypatch.setenv("IIMS_SECRET_KEY_PATH", ...)`` 重定向即可，不必 patch 本模块。

    刻意**只**把 `KeyMissingError` / `KeyInvalidError` 降级成 ``None``（`core.secrets.load_key`
    的既有口径：文件不存在/读不到 → Missing，内容非法/是个目录 → Invalid）。调用方见到
    ``None`` 要按"密文暂不可读"渲染，**不要**当成"从来没有设置过"——那是 ``""`` 的语义。
    """
    try:
        return core_secrets.load_key(paths.secret_key_file())
    except (core_secrets.KeyMissingError, core_secrets.KeyInvalidError):
        return None
