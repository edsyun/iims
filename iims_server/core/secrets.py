# iims_server/core/secrets.py
"""敏感字段静态加密（服务端）：数据库密码、飞书 webhook 等。

威胁模型（规格 §6.1）——必须先说清，否则会被误读成"密码安全了"：

- 能防住：拷走 ``iims.db`` 或数据目录备份的人；
- 防不住：拿到服务器 **root** 的人（可读密钥文件与进程内存）。

与登录密码的关系（别混淆两者）：``core/auth.py`` 的登录密码哈希是**操作门槛**（删掉
``auth.json`` 即可重置），本模块才是**真正的静态加密边界**；但两者都不承诺
"服务器被攻破之后仍然安全"。

定时巡检必须无人值守 → 服务端必须能自动解密 → 密钥只能自动可得（本地文件）。
收益依然真实：明文密码从"散布在数据库文件与每份备份里"收敛到
"**一个 600 权限的密钥文件 + 进程内存**"。

**记录绑定（AAD）是必填项**：``encrypt`` / ``decrypt`` 的 ``aad`` 没有默认值，
想"不做跨行绑定"必须显式传 ``aad=""``——默认值会让漏传从编译期问题变成静默的安全缺口。
规范格式只有三个构造点，按秘密的**归属维度**选：``record_aad()``（项目维度）/
``user_aad()``（用户维度）/ ``system_aad()``（系统级，无项目无用户）。

异常口径（调用方按这个分类 ``except``，不要再各自拼接）：

- ``KeyMissingError``：那里什么都没有（文件不存在）；
- ``KeyExistsError``：路径被占用且拒绝覆盖（含"占用者已损坏、需要 overwrite=True 重建"）；
- ``KeyInvalidError``：读到的或传入的**内容**不合法（长度/类型/编码/是个目录）；
- ``DecryptError``：密文、密钥或 AAD 对不上（含密文不是字符串/为空）。

密钥轮换（``rekey``）协议——原子写让"先换文件再重加密"这种顺序不再必要：

1. 在新路径 ``secret.key.new`` 上写好新密钥（同密钥幂等重写也走同一条原子路径）；
2. 在一个 SQLite 事务里把所有密文用新密钥重加密（失败就整体回滚）；
3. 事务提交后 ``os.replace("secret.key.new", "secret.key")`` 落定。
   因此轮换**根本不需要** ``overwrite=True``；那个开关只是文件已损坏/丢失时的恢复逃生口。

**本模块刻意不读任何全局路径**：密钥路径由调用方传入（服务端读 ``/etc/iims/secret.key``，
测试传 tmp_path）——core 的路径约定是"按现值计算"，这里更进一步：它根本不知道路径。

只依赖标准库 + ``cryptography``（既有依赖，与 project_bundle.py 同款顶层 import）。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

__all__ = [
    "KEY_BYTES",
    "NONCE_BYTES",
    "VERSION",
    "FINGERPRINT_CHARS",
    "SecretError",
    "KeyMissingError",
    "KeyInvalidError",
    "KeyExistsError",
    "DecryptError",
    "record_aad",
    "user_aad",
    "system_aad",
    "generate_key",
    "write_key",
    "load_key",
    "key_fingerprint",
    "encrypt",
    "decrypt",
]

#: 密钥长度（AES-256）
KEY_BYTES = 32
#: GCM nonce 长度（96 bit 是 GCM 的推荐值）
NONCE_BYTES = 12
#: 密文格式版本（写进 token 前缀，便于将来换算法时并存）
VERSION = 1
#: ``key_fingerprint`` 展示的十六进制位数（``doctor`` 的显示宽度）
FINGERPRINT_CHARS = 16


class SecretError(Exception):
    """本模块所有错误的基类。"""


class KeyMissingError(SecretError):
    """密钥文件不存在或读不到（那里什么都没有）。"""


class KeyInvalidError(SecretError):
    """读到的或传入的内容非法：类型 / 长度不对、不是十六进制，或路径是个目录。"""


class KeyExistsError(SecretError):
    """密钥路径已被占用且拒绝覆盖：内容不同，或既有内容已损坏需 overwrite=True 重建。"""


class DecryptError(SecretError):
    """解密失败：密文为空/非字符串/版本不支持/格式坏/密钥不匹配/AAD 对不上/被篡改。"""


def record_aad(record_id: int | str, project_id: int | str) -> str:
    """记录绑定的 AAD，**唯一**构造点：``<记录id>:<项目id>``。

    跨行挪用防护全靠它：A 行的密文挪到 B 行时因为 AAD 不同而解密失败。
    多个调用点各自手拼格式，迟早会出现分隔符/顺序不一致，症状是"密钥没错却解密失败"——
    那正是最难查的一类故障。

    **参数必须是不含 ``:`` 的标识**：生产调用点传 SQLite 整数主键（`db_instance.id` /
    `project_id`），此时分隔符无歧义。签名允许 ``str`` 只为测试与日志可读性——
    如果将来真要用字符串 id，就得换成带长度前缀的编码（``f"{len(a)}:{a}:{b}"``），
    否则 ``("a:b", "c")`` 与 ``("a", "b:c")`` 会撞成同一个 AAD。
    """
    return f"{record_id}:{project_id}"


def user_aad(user_id: str, purpose: str) -> str:
    """**用户级**秘密的 AAD，唯一构造点：``user:<用户id>:<用途>``。

    为什么必须有它、且不能复用 :func:`record_aad`：MFA 种子是"某个用户的某个用途"的
    秘密，**没有项目维度**。若把 ``user_id`` 塞进 ``record_aad`` 的 ``project_id`` 位置，
    产出的 AAD 与项目秘密同形（``<id>:<slug>``），语义上是"把用户冒充成项目"——
    一旦将来真有一个 slug 等于某个 user_id，两类密文就会互相可解。
    更现实的问题是可读性：解密失败时看到 ``record_aad`` 调用会先怀疑密钥，而真正的原因是
    用途错配。前缀 ``user:`` 让两类 AAD 在字节上就不可能相撞。

    ``purpose`` 一经上线**不可修改**（改了已存密文全解不开），与 ``GLOBAL_AAD_SCOPE``
    同一口径。用户 id 是 ``uuid4().hex``，不含 ``:``，分隔符无歧义。
    """
    if not user_id or ":" in user_id:
        raise ValueError("user_id 必须是非空且不含冒号的标识")
    if not purpose or ":" in purpose:
        raise ValueError("purpose 必须是非空且不含冒号的标识")
    return f"user:{user_id}:{purpose}"


def system_aad(purpose: str) -> str:
    """**系统级**秘密的 AAD，唯一构造点：``system:<用途>``。

    为什么必须有它、且不能复用 :func:`record_aad`：系统级秘密（如系统 SMTP 密码）
    **没有项目维度**。若用 ``record_aad("system_smtp", "system")`` 凑数，产出的 AAD
    与项目秘密同形（``<记录id>:<slug>``）——与 :func:`user_aad` 头注释同一理由：
    形状相同的两类密文迟早会被人把"系统"误当项目挪用，症状是"密钥没错却解密失败"。
    前缀 ``system:`` 让三类 AAD（项目 / 用户 / 系统）在字节上就不可能相撞。

    ``purpose`` 一经上线**不可修改**（改了已存密文全解不开），与 ``user_aad`` /
    ``GLOBAL_AAD_SCOPE`` 同一口径。当前唯一取值：``"smtp"``（系统 SMTP 密码，
    见 ``iims_server/dao/system_smtp.py`` 的 ``AAD_PURPOSE``）。
    """
    if not purpose or ":" in purpose:
        raise ValueError("purpose 必须是非空且不含冒号的标识")
    return f"system:{purpose}"


def generate_key() -> bytes:
    """生成一个新的 32 字节随机密钥。"""
    return os.urandom(KEY_BYTES)


def _require_key(key: bytes) -> None:
    if not isinstance(key, bytes):
        raise KeyInvalidError(f"密钥必须是 bytes，实际类型：{type(key).__name__}")
    if len(key) != KEY_BYTES:
        raise KeyInvalidError(f"密钥必须是 {KEY_BYTES} 字节，实际 {len(key)} 字节")


def _remove_quietly(path: Path) -> None:
    """清理临时文件；清理失败不能盖掉真正的异常（那会让调用方看到误导性的错误）。"""
    with contextlib.suppress(OSError):
        os.unlink(path)


def _fsync_directory(path: Path) -> None:
    """把目录项本身刷盘，让 ``os.replace`` 的结果在掉电后仍然成立。

    只 fsync 文件是不够的：内容落了盘、但"文件名叫 secret.key"这个目录项可能还在页缓存里。
    对密钥文件这不是学术问题——**rekey 协议**是"先暂存新密钥 → 一个事务内重加密 → replace"，
    若 replace 没持久化，掉电后就是"密文已用新密钥、文件还是旧密钥"，全部密文永久解不开。

    **刻意吞掉所有 OSError**：走到这里时新密钥已经装上了，此时报错只会让调用方以为"写失败、
    该用旧密钥"，而磁盘上其实是新密钥——那比不报更危险。代价是目录级 fsync 的真失败
    （EIO/ENOSPC）不会浮出水面，我们接受这一点，改由运行期的 ``doctor`` 密钥指纹校验兜底。
    Windows 打不开目录（``EACCES``），也走同一条吞掉路径。
    """
    with contextlib.suppress(OSError):
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def _write_private(path: Path, text: str) -> None:
    """原子地以 0600 写入：同目录临时文件 → write/flush/fsync → ``os.replace`` → 目录 fsync。

    就地截断写在掉电/被杀时会留下半个文件，**旧密钥已丢**，因此所有密文永久解不开；
    连"同密钥幂等重写"这条配置管理每次都会走的路也一样。原子替换保证任何失败下
    ``path`` 要么是旧内容、要么是新内容，绝不会是中间态。
    """
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        # fd 的所有权只在 fdopen 成功那一刻才转移；失败时仍归调用方，必须自己关，否则泄漏
        os.close(fd)
        _remove_quietly(tmp)
        raise
    try:
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        # os.replace 让目标文件成为临时文件那个 inode，模式即临时文件的 0600 —— 这里**不需要**
        # 再 chmod。原先那句 chmod 既多余，又制造了一个"替换已生效、chmod 却失败"的窗口
        # （那会让调用方以为写失败，实际磁盘上已是新密钥）。文件权限由 os.open(..., 0o600) 保证，
        # umask 只能清位、不能加位。
        _fsync_directory(path)
    except BaseException:
        _remove_quietly(tmp)
        raise


def write_key(path: Path, key: bytes, *, overwrite: bool = False) -> None:
    """把密钥写成十六进制文本（便于备份与肉眼核对），**POSIX 权限 0600**。

    **默认拒绝覆盖内容不同的既有密钥**：换掉密钥，库里所有密文立刻永久解不开，
    静默截断等于无声的数据丢失。同一把密钥重复写入是幂等的（配置管理重跑无副作用）。

    轮换请走"暂存新密钥 → 一个事务内重加密 → ``os.replace`` 落定"的协议（见模块文档），
    那条路不需要这个开关；``overwrite=True`` 只是既有文件损坏/丢失时的**恢复逃生口**。

    已知并接受的局限：exists → compare → replace 三步之间对被占用路径的检查是 TOCTOU 的，
    两个配置管理进程在同一台机器上并发跑才会撞上；单机 provisioning 由运维串行执行，
    这里**刻意不加锁**（加锁的复杂度与故障模式都不值得）。
    """
    _require_key(key)
    path = Path(path)
    if path.exists() and not overwrite:
        try:
            existing = load_key(path)
        except SecretError as exc:
            # 占用者已损坏（含"路径是个目录"）：调用方只 except KeyExistsError 也应该被拦住
            raise KeyExistsError(
                f"密钥路径已被占用且内容已损坏：{path}（{exc}）；"
                "确认要重建请显式传 overwrite=True"
            ) from exc
        if existing != key:
            raise KeyExistsError(
                f"密钥文件已存在且内容不同：{path}；覆盖它会使既有密文永久无法解密，"
                "确认要换密钥请走 rekey 协议，或显式传 overwrite=True"
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_private(path, key.hex() + "\n")


def load_key(path: Path) -> bytes:
    """读取密钥；缺失抛 ``KeyMissingError``，内容非法抛 ``KeyInvalidError``。

    读文件用 ``utf-8-sig``：这份文件会被备份/恢复到另一台机器，途经 Windows 编辑器时
    可能带上 UTF-8 BOM——BOM 不该让一把完好的密钥变成"内容非法"。
    """
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError as exc:
        raise KeyMissingError(f"密钥文件不存在：{path}") from exc
    except IsADirectoryError as exc:
        # 路径其实存在，报 KeyMissingError 会误导调用方去"创建"它
        raise KeyInvalidError(f"这是一个目录，不是密钥文件：{path}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise KeyMissingError(f"密钥文件无法读取：{path}（{exc}）") from exc
    try:
        key = bytes.fromhex(text)
    except ValueError as exc:
        raise KeyInvalidError(f"密钥文件内容不是合法十六进制：{path}") from exc
    if len(key) != KEY_BYTES:
        raise KeyInvalidError(f"密钥长度应为 {KEY_BYTES} 字节，实际 {len(key)} 字节：{path}")
    return key


def key_fingerprint(key: bytes) -> str:
    """密钥指纹（``FINGERPRINT_CHARS`` 位十六进制）：``doctor`` 用来确认"备份里的密钥是不是这一把"。"""
    _require_key(key)
    return hashlib.sha256(key).hexdigest()[:FINGERPRINT_CHARS]


def _aad(text: str) -> bytes:
    if not isinstance(text, str):
        # aad 是必填参数，绝不能在这里把 None 悄悄变成""——那等于绕过了记录绑定
        raise TypeError(f"AAD 必须是字符串，实际类型：{type(text).__name__}")
    return text.encode("utf-8")


def encrypt(plaintext: str, key: bytes, *, aad: str) -> str:
    """加密为 ``v1.<base64url(nonce || 密文+tag)>``。

    ``aad``（附加认证数据）**不加密但参与认证**：把 A 行的密文挪到 B 行时，
    只要两行的 ``aad`` 不同，解密就会失败。服务端约定传 ``record_aad(记录id, 项目id)``。

    ``aad`` **必填、没有默认值**：不绑定记录就显式传 ``aad=""``，让这个选择在调用处可见。
    ``""`` 的语义是"不做跨记录绑定"。

    ``plaintext`` 必须是 ``str``：``None`` 会被拒绝（``TypeError``），
    因为"NULL 还是空串"是 DAO 的决策，加密层替它猜会把 None 的 bug 伪装成
    "有人故意设了个空密码"。空串 ``""`` 是合法值，照常往返。
    """
    if not isinstance(plaintext, str):
        raise TypeError(
            f"明文必须是字符串，实际类型：{type(plaintext).__name__}；"
            "NULL 与空串的取舍由调用方（DAO）决定"
        )
    _require_key(key)
    nonce = os.urandom(NONCE_BYTES)
    blob = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), _aad(aad))
    return f"v{VERSION}." + base64.urlsafe_b64encode(nonce + blob).decode("ascii")


def decrypt(token: str, key: bytes, *, aad: str) -> str:
    """解密 ``encrypt()`` 产出的 token；**token 层面的**任何失败一律变成 ``DecryptError``
    （密文为空/非字符串/版本不支持/格式坏/密钥不匹配/AAD 对不上/被篡改），且不泄露细节。

    密钥长度或类型不对仍抛 ``KeyInvalidError``（那是配置错误，不是密文问题）；
    ``aad`` 非字符串抛 ``TypeError``。``aad`` 必填，必须与加密时逐字节相同；
    不绑定记录就显式传 ``aad=""``。
    """
    _require_key(key)
    if token is None:
        raise DecryptError("密文为空（该字段未设置）")
    if not isinstance(token, str):
        raise DecryptError(f"密文必须是字符串，实际类型：{type(token).__name__}")
    prefix, _, body = token.partition(".")
    if prefix != f"v{VERSION}":
        raise DecryptError(f"不支持的密文版本：{prefix or '（空）'}")
    try:
        # 这里刻意保持宽容（接受 +/、杂散字符、多余 padding）：密文来自我们自己的库，
        # 宽松解码没有安全收益，却能让"被邮件/聊天工具折行过"的 token 仍然可用。
        # 代价是 token 字符串**不是规范形式**——同一段密文可能有多种写法，
        # 因此任何地方都不得用字符串相等来判断"是不是同一份密文"。
        raw = base64.urlsafe_b64decode(body.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise DecryptError("密文不是合法 base64") from exc
    if len(raw) <= NONCE_BYTES:
        raise DecryptError("密文长度不足")
    nonce, blob = raw[:NONCE_BYTES], raw[NONCE_BYTES:]
    try:
        return AESGCM(key).decrypt(nonce, blob, _aad(aad)).decode("utf-8")
    except InvalidTag as exc:
        raise DecryptError(
            "解密失败：密钥不匹配、密文被篡改，或该字段与当前记录不对应"
        ) from exc
    except UnicodeDecodeError as exc:
        raise DecryptError("解密结果不是合法 UTF-8") from exc
