"""项目配置包：把「项目信息 + 检查信息」封装成可一键导出/导入的单文件（v1.0）。

设计要点（详见 docs/_archive/v1.0/designs/2026-09-14-v0.4-implementation-design.md）：

- **一个文件装一个或多个项目**：`projects` 是数组，单项目就是长度 1，
  因此「导出当前项目」与「导出全部项目」共用一套格式。
- **写入只写加密**：口令 → scrypt 派生 32B 密钥 → AES-256-GCM 加密 payload；
  信封头（含 KDF 参数与随机 nonce）整体作为 AAD 参与认证，改一个字节就解不开。
  读取端同时支持明文包（`encrypted: false`），便于测试与手写。
- **明文导出这条路径不存在**：没有"忘了勾加密导致密码裸奔"的可能。
- **凭据可剥离**：剥离时 `password` / webhook 键**直接不出现**，
  让"没导出密码"在文件里一目了然。
- **slug 不复用**：包里的 slug 只写进 `source_slug` 作参考，导入一律走
  `projects.create_project()` 重新分配（复用 slug 会继承别人的报告目录）。
  **唯一例外在 `iims_server/` 侧**：服务端导入适配器在 `new` 且 `source_slug` 安全、未被
  "注册表 ∪ 项目目录 ∪ 报告目录"占用时会沿用它（为了对齐历史报告目录）。`core` 本身不实现、
  也不感知这个例外；边界见 AGENTS.md §2 第 6 条与服务端设计 §10.1。
- **导入三种模式**：新建 / 覆盖 / 合并，语义见 `classify()` 与 `import_bundle()`；
  覆盖与合并前自动备份。

core 层不依赖 Qt。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from iims_server import version_string

from . import config, db_config, projects
from .db_models import DbInstance, validate_instance
from .models import HostAsset, Target, validate_host_asset, validate_target

__all__ = [
    "FORMAT",
    "FORMAT_VERSION",
    "MAX_FILE_BYTES",
    "MAX_PROJECTS",
    "MAX_ITEMS_PER_PROJECT",
    "IMPORT_MODES",
    "MAX_PASSPHRASE_ATTEMPTS",
    "BundleError",
    "BundleFormatError",
    "BundlePassphraseRequired",
    "BundleDecryptError",
    "BundleProject",
    "Bundle",
    "ImportPlan",
    "ImportReport",
    "peek_header",
    "build_payload",
    "seal_envelope",
    "export_bundle",
    "read_bundle",
    "bundle_key",
    "classify",
    "import_bundle",
]

#: 包标识与格式版本（读写都认这一版；不认识的版本直接拒绝，不做"尽力解析"）
FORMAT = "iims-project-bundle"
FORMAT_VERSION = 1

#: 上限防御：畸形/恶意文件不能把程序拖死
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_PROJECTS = 200
MAX_ITEMS_PER_PROJECT = 5000

#: 支持的导入模式
IMPORT_MODES = ("new", "overwrite", "merge")

#: 导入时允许的口令尝试次数（界面层用；core 只做单次校验）
MAX_PASSPHRASE_ATTEMPTS = 3

#: scrypt 参数（写入口径；读取时按文件里记录的参数派生，并做范围校验）
SCRYPT_N = 2 ** 15
SCRYPT_R = 8
SCRYPT_P = 1
DK_LEN = 32
SALT_BYTES = 16
NONCE_BYTES = 12
#: 允许的 KDF 参数范围（防止恶意包让程序跑几 GB 内存）
KDF_MAX_MEMORY_BYTES = 256 * 1024 * 1024

#: 信封头里的明文字段（参与 AAD 认证）
_HEADER_KEYS = (
    "format", "format_version", "encrypted", "contains_secrets",
    "generated_at", "generated_by", "kdf", "cipher",
)


class BundleError(Exception):
    """配置包操作中的可预期错误（供界面直接展示中文文案）。"""


class BundleFormatError(BundleError):
    """文件不是本工具的配置包 / 版本不支持 / 结构非法 / 超出上限。"""


class BundlePassphraseRequired(BundleError):
    """包已加密，但没有提供口令。"""


class BundleDecryptError(BundleError):
    """口令错误或文件已损坏（GCM 无法区分，也不该区分）。"""


@dataclass(frozen=True)
class BundleProject:
    """包里的一个项目（已解析并通过字段校验）。"""

    name: str
    project_id: str = ""
    customer: str = ""
    note: str = ""
    created_at: str = ""
    source_slug: str = ""
    targets: tuple[Target, ...] = ()
    db_instances: tuple[DbInstance, ...] = ()
    share: Mapping[str, str] = field(default_factory=dict)
    host_assets: tuple[HostAsset, ...] = ()
    #: 包内「巡检执行」组启用模块（服务端导出写入；**键缺失 = 空元组**，桌面端 / CLI
    #: 导出的旧包不带该键，导入端据此走"保留本地 / 默认全启用"分支，不报错）。
    enabled_modules: tuple[str, ...] = ()
    #: 包内**是否带主机清单信息**（即 ``host_assets`` 键存在）。
    #:
    #: 这个布尔是承重的：``host_assets == ()`` 有**两种**互斥含义——
    #: "导出端管主机，而这个项目确实没有主机"（权威，导入时应当整组替换）与
    #: "导出端*根本不管*主机，所以没写这个键"（非权威，导入时**绝不能**动本地主机）。
    #: 两者混淆的后果是**静默数据丢失**：桌面端 / CLI 走 ``core`` 的 ``build_payload``
    #: （``host_assets=None``，不写该键），把这种包在服务端按 ``overwrite`` 导入时，
    #: 本地已配好的主机、主机级 SSH 凭据、agent 令牌与指标历史会被整组清空。
    #: 服务端适配器（``iims_server/bundle_export.py``）总是写这个键，所以服务端导出的包
    #: 永远是权威的。
    hosts_known: bool = False

    def item_count(self) -> int:
        """包内条目总数（应用巡检 + 数据库巡检 + 主机资产）。"""
        return len(self.targets) + len(self.db_instances) + len(self.host_assets)


@dataclass(frozen=True)
class Bundle:
    """解析后的配置包。"""

    projects: tuple[BundleProject, ...] = ()
    encrypted: bool = False
    contains_secrets: bool = False
    generated_at: str = ""
    generated_by: str = ""
    #: 生成端的应用版本（`x.x.x.buildid`），来自加密 payload；老包为空串
    app_version: str = ""
    #: 条目级非法被跳过的数量（项目本身或某个检查项）
    skipped: int = 0

    def item_count(self) -> int:
        return sum(project.item_count() for project in self.projects)


@dataclass(frozen=True)
class ImportPlan:
    """一个待导入项目的计划（供导入预览对话框逐行展示与选择模式）。"""

    key: str
    incoming: BundleProject
    matched: projects.Project | None = None
    match_kind: str = ""            # "id"（同一项目）| "name"（仅同名）| ""
    default_mode: str = "new"       # id 命中 → merge；仅同名 → new
    merge_added: int = 0
    merge_updated: int = 0
    merge_kept: int = 0
    overwrite_removed: int = 0

    def conflict(self) -> bool:
        return self.matched is not None


@dataclass
class ImportReport:
    """导入结果（用于界面提示与 CLI 输出）。"""

    created: list[projects.Project] = field(default_factory=list)
    overwritten: list[projects.Project] = field(default_factory=list)
    merged: list[projects.Project] = field(default_factory=list)
    items: int = 0
    skipped: int = 0
    backup_dir: Path | None = None
    #: 随包迁移的主机上报令牌哈希个数（只由服务端适配器累加；桌面端 / CLI 导入恒为 0——
    #: core 导入不写主机，自然也不写令牌）。
    agent_tokens_restored: int = 0
    #: 因唯一索引冲突（同一哈希已属于别的 (scope, ip)）被跳过的令牌个数。
    agent_tokens_conflicts: int = 0

    def summary(self) -> str:
        """中文摘要，UI 与 CLI 共用（数字要具体，别只说"成功"）。"""
        parts: list[str] = []
        if self.created:
            parts.append(f"新建 {len(self.created)} 个项目")
        if self.overwritten:
            parts.append(f"覆盖 {len(self.overwritten)} 个项目")
        if self.merged:
            parts.append(f"合并 {len(self.merged)} 个项目")
        if self.items:
            # 条目含主机资产（服务端导入会写），措辞不再用"检查项"（那个词只覆盖 应用巡检）
            parts.append(f"共写入 {self.items} 条配置项")
        if self.agent_tokens_restored:
            parts.append(f"迁移上报令牌 {self.agent_tokens_restored} 个（已装 agent 无需重装）")
        if self.agent_tokens_conflicts:
            parts.append(f"{self.agent_tokens_conflicts} 个上报令牌因已被其他主机占用而跳过")
        if self.skipped:
            parts.append(f"跳过 {self.skipped} 条非法项")
        if self.backup_dir is not None:
            parts.append(f"已备份到 {self.backup_dir}")
        return "；".join(parts) if parts else "没有可导入的内容"


# ============ 路径与读取助手（按显式 slug，不依赖"当前项目"作用域）============

def _read_targets(slug: str) -> list[Target]:
    """读取某项目的 HTTPS 检查项；文件缺失或损坏时按空列表处理。"""
    path = projects.project_dir(slug) / "targets.json"
    if not path.exists():
        return []
    try:
        return config.load_targets_from(path)
    except (OSError, ValueError):
        return []


def _read_instances(slug: str) -> list[DbInstance]:
    """读取某项目的数据库检查项；文件缺失或损坏时按空列表处理。"""
    path = projects.project_dir(slug) / db_config.INSTANCES_FILENAME
    if not path.exists():
        return []
    try:
        return db_config.load_instances_from(path)
    except (OSError, ValueError):
        return []


def _read_share(slug: str) -> dict[str, str]:
    """读取某项目的分享配置（只保留已配置的 webhook）。"""
    path = projects.project_dir(slug) / "share.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    result = {}
    for key in ("feishu_webhook", "wecom_webhook"):
        webhook = data.get(key)
        webhook = webhook.strip() if isinstance(webhook, str) else ""
        if webhook:
            result[key] = webhook
    return result


def _generator() -> str:
    """生成者标识（信封头，明文）：带上完整版本号，便于判断"包来自哪个版本"。"""
    return f"IIMS {version_string()}"


# ============ 加密（scrypt + AES-256-GCM，信封头作为 AAD）============

def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text, what: str) -> bytes:
    if not isinstance(text, str):
        raise BundleFormatError(f"{what} 必须是 base64 字符串")
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, TypeError) as exc:
        raise BundleFormatError(f"{what} 不是合法的 base64") from exc


def _header_of(envelope: Mapping) -> dict:
    return {key: envelope[key] for key in _HEADER_KEYS if key in envelope}


def _aad(envelope: Mapping) -> bytes:
    """把信封头规范化成 AAD 字节。

    头参与认证的意义：否则把 `format_version` 从 1 改成 99 就能让导入端走错分支，
    甚至伪造 `contains_secrets`。绑定之后，头被改一个字节就解密失败。
    """
    return json.dumps(
        _header_of(envelope), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _derive_key(passphrase: str, salt: bytes, *, n: int, r: int, p: int, dklen: int) -> bytes:
    """scrypt 派生密钥；maxmem 给到理论用量的 2 倍，避免 OpenSSL 默认上限报错。"""
    return hashlib.scrypt(
        passphrase.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=dklen,
        maxmem=128 * n * r * 2,
    )


def _kdf_params(envelope: Mapping) -> tuple[bytes, int, int, int, int]:
    """解析并校验 KDF 参数（防止畸形包让程序申请巨量内存）。"""
    kdf = envelope.get("kdf")
    if not isinstance(kdf, dict) or kdf.get("algorithm") != "scrypt":
        raise BundleFormatError("配置包的密钥派生算法不受支持")
    salt = _unb64(kdf.get("salt"), "kdf.salt")

    def _int(key: str, low: int, high: int) -> int:
        value = kdf.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or not (low <= value <= high):
            raise BundleFormatError(f"配置包的 kdf.{key} 非法")
        return value

    n = _int("n", 2 ** 12, 2 ** 20)
    r = _int("r", 1, 16)
    p = _int("p", 1, 8)
    dklen = _int("dklen", 16, 64)
    if n & (n - 1):
        raise BundleFormatError("配置包的 kdf.n 必须是 2 的幂")
    if 128 * n * r > KDF_MAX_MEMORY_BYTES:
        raise BundleFormatError("配置包的密钥派生参数超出安全上限")
    if len(salt) != SALT_BYTES:
        raise BundleFormatError("配置包的 kdf.salt 长度非法")
    return salt, n, r, p, dklen


def _nonce_of(envelope: Mapping) -> bytes:
    cipher = envelope.get("cipher")
    if not isinstance(cipher, dict) or cipher.get("algorithm") != "AES-256-GCM":
        raise BundleFormatError("配置包的加密算法不受支持")
    nonce = _unb64(cipher.get("nonce"), "cipher.nonce")
    if not 8 <= len(nonce) <= 32:
        raise BundleFormatError("配置包的 cipher.nonce 长度非法")
    return nonce


def _seal(payload: Mapping, passphrase: str, *, contains_secrets: bool) -> dict:
    """把 payload 封装成加密信封（导出的唯一形态）。"""
    salt = os.urandom(SALT_BYTES)
    nonce = os.urandom(NONCE_BYTES)
    envelope: dict = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "encrypted": True,
        "contains_secrets": bool(contains_secrets),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "generated_by": _generator(),
        "kdf": {
            "algorithm": "scrypt", "salt": _b64(salt),
            "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P, "dklen": DK_LEN,
        },
        "cipher": {"algorithm": "AES-256-GCM", "nonce": _b64(nonce)},
    }
    key = _derive_key(passphrase, salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=DK_LEN)
    plaintext = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    envelope["payload"] = _b64(AESGCM(key).encrypt(nonce, plaintext, _aad(envelope)))
    return envelope


def _open(envelope: Mapping, passphrase: str) -> dict:
    """解密信封；口令错/被篡改一律抛 BundleDecryptError（不区分，避免 oracle）。"""
    salt, n, r, p, dklen = _kdf_params(envelope)
    nonce = _nonce_of(envelope)
    ciphertext = _unb64(envelope.get("payload"), "payload")
    try:
        key = _derive_key(passphrase, salt, n=n, r=r, p=p, dklen=dklen)
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, _aad(envelope))
    except InvalidTag as exc:
        raise BundleDecryptError("口令错误或文件已损坏") from exc
    try:
        payload = json.loads(plaintext)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleFormatError("配置包内容不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise BundleFormatError("配置包内容顶层必须是 JSON 对象")
    return payload


# ============ 文件的读取与校验 ============

def _load_envelope(path: Path | str) -> dict:
    """读文件 + 校验格式/版本/大小；不做解密。"""
    target = Path(path)
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise BundleFormatError(f"无法读取配置文件：{target}（{exc}）") from exc
    if size > MAX_FILE_BYTES:
        raise BundleFormatError(
            f"配置文件过大（{size / 1024 / 1024:.1f} MB，上限 "
            f"{MAX_FILE_BYTES // 1024 // 1024} MB），已拒绝"
        )
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleFormatError(f"不是合法的 JSON 配置文件：{exc}") from exc
    if not isinstance(raw, dict):
        raise BundleFormatError("配置文件顶层必须是 JSON 对象")
    if raw.get("format") != FORMAT:
        raise BundleFormatError("不是 IIMS 项目配置包（format 不匹配）")
    version = raw.get("format_version")
    if version != FORMAT_VERSION:
        raise BundleFormatError(
            f"配置包版本 {version!r} 不受支持（本程序支持 {FORMAT_VERSION}）"
        )
    if not isinstance(raw.get("encrypted"), bool):
        raise BundleFormatError("配置包缺少 encrypted 标记")
    return raw


def peek_header(path: Path | str) -> dict:
    """只读信封头（不解密），供界面在索要口令前判断"是否加密 / 是否含凭据"。"""
    raw = _load_envelope(path)
    header = _header_of(raw)
    header["project_count"] = None if raw["encrypted"] else len(raw.get("projects") or [])
    return header


def is_encrypted(path: Path | str) -> bool:
    """文件是否为加密包。"""
    return bool(_load_envelope(path)["encrypted"])


# ============ 组装 payload（导出）============

def _instance_payload(instance: DbInstance, include_secrets: bool) -> dict:
    data = instance.to_dict()
    if not include_secrets:
        data.pop("password", None)      # 键直接不出现，而不是空串
    return data


def build_payload(
    selected: Sequence[projects.Project],
    *,
    include_secrets: bool = True,
    host_assets: Mapping[str, Sequence[HostAsset]] | None = None,
) -> dict:
    """把若干项目读成配置包 payload（纯数据，便于测试与复用）。

    ``host_assets`` 是按项目 slug 分组的主机资产列表（服务端注入；core 不读磁盘）。
    **``None``（默认）表示"本导出端不管主机"**：此时 payload 里**不写** ``host_assets``
    键，读回来的 ``BundleProject.hosts_known`` 是 ``False``，导入端据此**不动**本地主机。
    给了值（哪怕是空 dict）就代表"导出端掌握主机清单"，每个项目都会带上该键（可能是空列表），
    此时导入端按权威处理（``overwrite`` 会整组替换）。两者的区别见 ``BundleProject.hosts_known``。
    """
    entries = []
    for project in selected:
        entry = {
            "project_id": project.project_id,
            "name": project.name,
            "customer": project.customer,
            "note": project.note,
            "created_at": project.created_at,
            "source_slug": project.slug,
            "targets": [t.to_dict() for t in _read_targets(project.slug)],
            "db_instances": [
                _instance_payload(i, include_secrets) for i in _read_instances(project.slug)
            ],
            "share": _read_share(project.slug) if include_secrets else {},
        }
        if host_assets is not None:
            entry["host_assets"] = [
                h.to_dict() for h in (host_assets.get(project.slug) or ())
            ]
        entries.append(entry)
    # app_version 放加密 payload 里，**不要放信封头**：头整体参与 AAD 认证，
    # 往头里加字段会让 v0.4 的旧读者解密失败（还报成"口令错误"）。
    return {"app_version": version_string(), "projects": entries}


def _payload_has_secrets(payload: Mapping) -> bool:
    """payload 里是否真的含凭据（决定 contains_secrets 标记，不说假话）。"""
    for entry in payload.get("projects") or []:
        if any(item.get("password") for item in entry.get("db_instances") or []):
            return True
        share = entry.get("share") or {}
        if share.get("feishu_webhook") or share.get("wecom_webhook"):
            return True
    return False


def seal_envelope(
    payload: Mapping, passphrase: str, *, contains_secrets: bool | None = None
) -> dict:
    """把 payload 封成**加密**信封并返回（**不落盘**）。

    这是"内存里出一个加密包"的**唯一**公开入口，给不写文件的使用方（服务端导出路由：
    直接把信封作为 JSON 响应体交给浏览器下载）用。``contains_secrets=None``（默认）时
    按 payload 的**实际内容**判定（``_payload_has_secrets``），而不是听调用方的声明——
    这样包信封里的标记永远不说假话。

    Raises:
        BundleError: 口令为空（与 ``export_bundle`` 同一条口径）。
    """
    if not (passphrase or "").strip():
        raise BundleError("导出配置包必须设置口令")
    if contains_secrets is None:
        contains_secrets = _payload_has_secrets(payload)
    return _seal(payload, passphrase, contains_secrets=bool(contains_secrets))


def export_bundle(
    selected: Sequence[projects.Project],
    path: Path | str,
    *,
    passphrase: str,
    include_secrets: bool = True,
) -> Path:
    """把选中的项目导出为**加密**配置包，返回写入路径。"""
    if not selected:
        raise BundleError("没有可导出的项目")

    payload = build_payload(selected, include_secrets=include_secrets)
    envelope = seal_envelope(payload, passphrase)
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        config.write_json_atomic(target, envelope)
    except OSError as exc:
        raise BundleError(f"配置包写入失败：{exc}") from exc
    return target


# ============ 解析（导入）============

def _parse_target(raw) -> Target | None:
    """解析单条 HTTPS 检查项；非法返回 None（调用方计入 skipped）。"""
    if not isinstance(raw, dict):
        return None
    try:
        target = Target.from_dict(raw)
    except (TypeError, ValueError):
        return None
    if validate_target(target.name, target.url, target.expected_status, target.timeout_seconds):
        return None
    return target


def _parse_instance(raw) -> DbInstance | None:
    """解析单条数据库检查项；非法返回 None。"""
    if not isinstance(raw, dict):
        return None
    try:
        instance = DbInstance.from_dict(raw)
    except (TypeError, ValueError):
        return None
    if validate_instance(instance):
        return None
    return instance


def _parse_share(raw) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    result = {}
    for key in ("feishu_webhook", "wecom_webhook"):
        webhook = raw.get(key)
        webhook = webhook.strip() if isinstance(webhook, str) else ""
        if webhook:
            result[key] = webhook
    return result


def _parse_host_asset(raw) -> HostAsset | None:
    """解析单条主机资产；非法返回 None。"""
    if not isinstance(raw, dict):
        return None
    try:
        asset = HostAsset.from_dict(raw)
    except (TypeError, ValueError):
        return None
    if validate_host_asset(asset):
        return None
    return asset


def _parse_enabled_modules(raw) -> tuple[str, ...]:
    """解析包内 ``enabled_modules`` 键；缺失 / 非法 → 空元组（容错，不抛）。

    服务端导入端把空元组当"包不带该键"（旧包）→ new/overwrite 回退默认全启用、
    merge 保留本地；非空则按闭集校验交给 DAO 落库（DAO 是唯一权威校验点）。
    """
    if not isinstance(raw, list):
        return ()
    return tuple(str(item) for item in raw)


def _parse_bundle_project(raw) -> tuple[BundleProject | None, int]:
    """解析一个项目；返回 (项目, 被跳过的条目数)。项目本身非法时返回 (None, 1)。"""
    if not isinstance(raw, dict):
        return None, 1
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        return None, 1

    skipped = 0
    targets: list[Target] = []
    for item in raw.get("targets") or []:
        parsed = _parse_target(item)
        if parsed is None:
            skipped += 1
        else:
            targets.append(parsed)
    instances: list[DbInstance] = []
    for item in raw.get("db_instances") or []:
        parsed = _parse_instance(item)
        if parsed is None:
            skipped += 1
        else:
            instances.append(parsed)
    hosts: list[HostAsset] = []
    raw_hosts = raw.get("host_assets")
    # 键**存在且是列表**才算"这个包带了主机清单"（空列表也权威）。
    # 键缺失 = 导出端不管主机 ⇒ ``hosts_known=False``，导入端不动本地主机（见 ``BundleProject``）。
    hosts_known = isinstance(raw_hosts, list)
    for item in raw_hosts or []:
        parsed = _parse_host_asset(item)
        if parsed is None:
            skipped += 1
        else:
            hosts.append(parsed)

    return BundleProject(
        name=name.strip(),
        project_id=str(raw.get("project_id") or "").strip(),
        customer=str(raw.get("customer") or "").strip(),
        note=str(raw.get("note") or "").strip(),
        created_at=str(raw.get("created_at") or "").strip(),
        source_slug=str(raw.get("source_slug") or "").strip(),
        targets=tuple(targets),
        db_instances=tuple(instances),
        share=_parse_share(raw.get("share")),
        host_assets=tuple(hosts),
        hosts_known=hosts_known,
        enabled_modules=_parse_enabled_modules(raw.get("enabled_modules")),
    ), skipped


def read_bundle(path: Path | str, *, passphrase: str | None = None) -> Bundle:
    """读取配置包（加密或明文）；格式/版本/结构非法直接抛异常。"""
    raw = _load_envelope(path)
    if raw["encrypted"]:
        if passphrase is None:
            raise BundlePassphraseRequired("该配置包已加密，需要口令")
        payload = _open(raw, passphrase)
    else:
        payload = {"projects": raw.get("projects")}

    entries = payload.get("projects")
    if not isinstance(entries, list):
        raise BundleFormatError("配置包里没有有效的 projects 列表")
    if len(entries) > MAX_PROJECTS:
        raise BundleFormatError(f"配置包含 {len(entries)} 个项目，超过上限 {MAX_PROJECTS}")

    parsed: list[BundleProject] = []
    skipped = 0
    for item in entries:
        if isinstance(item, dict) and (
            len(item.get("targets") or []) > MAX_ITEMS_PER_PROJECT
            or len(item.get("db_instances") or []) > MAX_ITEMS_PER_PROJECT
            or len(item.get("host_assets") or []) > MAX_ITEMS_PER_PROJECT
        ):
            raise BundleFormatError(
                f"单个项目的条目数超过上限 {MAX_ITEMS_PER_PROJECT}"
                "（应用巡检 + 数据库巡检 + 主机资产各自计数）"
            )
        project, item_skipped = _parse_bundle_project(item)
        skipped += item_skipped
        if project is not None:
            parsed.append(project)

    return Bundle(
        projects=tuple(parsed),
        encrypted=bool(raw["encrypted"]),
        contains_secrets=bool(raw.get("contains_secrets")),
        generated_at=str(raw.get("generated_at") or ""),
        generated_by=str(raw.get("generated_by") or ""),
        app_version=str(payload.get("app_version") or ""),
        skipped=skipped,
    )


# ============ 导入：分类计划 ============

def bundle_key(incoming: BundleProject) -> str:
    """导入模式映射的键：优先 project_id，其次名称。"""
    return incoming.project_id or incoming.name


def _merge_counts(local: Sequence, incoming: Sequence) -> tuple[int, int, int]:
    """(新增, 更新, 保留) —— 按 name 匹配。"""
    local_names = {getattr(item, "name", "") for item in local}
    new_names = {getattr(item, "name", "") for item in incoming}
    return len(new_names - local_names), len(new_names & local_names), len(local_names - new_names)


def _plan_for(incoming: BundleProject, existing: Sequence[projects.Project]) -> ImportPlan:
    by_id = {p.project_id: p for p in existing if p.project_id}
    by_name: dict[str, projects.Project] = {}
    for project in existing:
        by_name.setdefault(project.name, project)

    matched: projects.Project | None = None
    match_kind = ""
    if incoming.project_id and incoming.project_id in by_id:
        matched, match_kind = by_id[incoming.project_id], "id"
    elif incoming.name in by_name:
        matched, match_kind = by_name[incoming.name], "name"

    plan = ImportPlan(
        key=bundle_key(incoming),
        incoming=incoming,
        matched=matched,
        match_kind=match_kind,
        # id 命中说明是"同一个项目"→ 预选合并；仅同名则预选最安全的新建
        default_mode="merge" if match_kind == "id" else "new",
    )
    if matched is None:
        return plan

    added = updated = kept = 0
    for local, new in (
        (_read_targets(matched.slug), incoming.targets),
        (_read_instances(matched.slug), incoming.db_instances),
    ):
        a, u, k = _merge_counts(local, new)
        added += a
        updated += u
        kept += k
    return replace(
        plan, merge_added=added, merge_updated=updated, merge_kept=kept,
        overwrite_removed=kept,
    )


def classify(
    bundle: Bundle, existing: Sequence[projects.Project] | None = None
) -> list[ImportPlan]:
    """为包内每个项目生成导入计划（含与现有项目的匹配情况与各模式的增减计数）。"""
    registry = list(existing) if existing is not None else projects.load_projects()
    return [_plan_for(incoming, registry) for incoming in bundle.projects]


# ============ 导入：落盘 ============

def _backup_projects(slugs: Iterable[str]) -> Path:
    """把注册表与被改动项目的配置目录复制到 <DATA_DIR>/backups/<时间戳>/。"""
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
    root = config.DATA_DIR / "backups" / stamp
    root.mkdir(parents=True, exist_ok=True)
    registry = config.DATA_DIR / projects.PROJECTS_FILENAME
    if registry.exists():
        shutil.copy2(registry, root / projects.PROJECTS_FILENAME)
    for slug in slugs:
        source = projects.project_dir(slug)
        if source.is_dir():
            shutil.copytree(source, root / config.PROJECTS_DIRNAME / slug, dirs_exist_ok=True)
    return root


def _merge_by_name(local: Sequence, incoming: Sequence) -> list:
    """按 name 合并：包有本地无→新增；两边都有→以包为准；本地有包里无→保留。

    返回顺序 = 本地顺序 + 新增项，保证界面里条目的相对次序稳定。
    """
    by_name = {getattr(item, "name", ""): item for item in local}
    order = [getattr(item, "name", "") for item in local]
    for item in incoming:
        name = getattr(item, "name", "")
        if name not in by_name:
            order.append(name)
        by_name[name] = item        # 同名以包为准
    return [by_name[name] for name in order]


def _merge_share(local: Mapping[str, str], incoming: Mapping[str, str]) -> dict[str, str]:
    """分享配置合并：包里**非空**字段覆盖本地，空值不覆盖。

    否则一个「不含凭据」的包会把本地已配置的 webhook 清空。
    """
    merged = dict(local)
    for key, value in (incoming or {}).items():
        if str(value or "").strip():
            merged[key] = value
    return merged


def _write_project_files(
    slug: str, incoming: BundleProject, *, merge: bool
) -> None:
    """把包里的检查项/分享配置写入项目目录（覆盖 = 整组替换；合并 = 按 name 增量）。"""
    directory = projects.ensure_project_dir(slug)
    targets: Sequence = incoming.targets
    instances: Sequence = incoming.db_instances
    share: Mapping[str, str] = incoming.share
    if merge:
        targets = _merge_by_name(_read_targets(slug), incoming.targets)
        instances = _merge_by_name(_read_instances(slug), incoming.db_instances)
        share = _merge_share(_read_share(slug), incoming.share)

    config.write_json_atomic(
        directory / "targets.json", [t.to_dict() for t in targets]
    )
    config.write_json_atomic(
        directory / db_config.INSTANCES_FILENAME, [i.to_dict() for i in instances]
    )
    config.write_json_atomic(directory / "share.json", dict(share))


def _index_of(registry: Sequence[projects.Project], slug: str) -> int:
    for index, project in enumerate(registry):
        if project.slug == slug:
            return index
    return -1


def _create_new(incoming: BundleProject, registry: Sequence[projects.Project]) -> projects.Project:
    """新建项目：slug 重新分配；沿用包里的 project_id 便于"重复导入"识别。

    只建项目（目录 + 注册表条目），**不写检查项**——调用方要先把目录登记进
    `created_dirs` 再写文件，否则中途失败时目录清理会漏掉它。
    """
    taken_ids = {p.project_id for p in registry if p.project_id}
    return projects.create_project(
        incoming.name,
        customer=incoming.customer,
        note=incoming.note,
        project_id=incoming.project_id if incoming.project_id not in taken_ids else None,
    )


def import_bundle(
    bundle: Bundle,
    *,
    modes: Mapping[str, str] | None = None,
    backup: bool = True,
) -> ImportReport:
    """把配置包导入本机。

    - ``modes``：键为 `bundle_key()`，值为 ``new``/``overwrite``/``merge``；
      未给出的项目用 `ImportPlan.default_mode`。
    - 覆盖与合并会先备份（`backup=True`）。
    - **`projects.json` 最后一步才写**；中途失败会清理本次新建的目录并还原注册表，
      被覆盖项目的备份路径会写进错误信息供手工恢复。
    """
    modes = dict(modes or {})
    registry = projects.load_projects()
    original_registry = list(registry)
    plans = classify(bundle, registry)
    report = ImportReport(skipped=bundle.skipped)

    resolved: list[tuple[ImportPlan, str]] = []
    for plan in plans:
        mode = modes.get(plan.key, plan.default_mode)
        if mode not in IMPORT_MODES:
            raise BundleError(f"未知的导入模式：{mode}")
        if plan.matched is None:
            mode = "new"      # 没有可覆盖/合并的对象，退回新建
        resolved.append((plan, mode))

    affected = [plan.matched.slug for plan, mode in resolved
                if mode in ("overwrite", "merge") and plan.matched is not None]
    if backup and affected:
        report.backup_dir = _backup_projects(affected)

    created_dirs: list[Path] = []
    try:
        for plan, mode in resolved:
            incoming = plan.incoming
            if mode == "new":
                project = _create_new(incoming, registry)
                registry.append(project)
                created_dirs.append(projects.project_dir(project.slug))
                _write_project_files(project.slug, incoming, merge=False)
                report.created.append(project)
            elif mode == "overwrite":
                matched = plan.matched
                _write_project_files(matched.slug, incoming, merge=False)
                updated = replace(
                    matched, name=incoming.name,
                    customer=incoming.customer, note=incoming.note,
                )
                registry[_index_of(registry, matched.slug)] = updated
                report.overwritten.append(updated)
            else:  # merge
                matched = plan.matched
                _write_project_files(matched.slug, incoming, merge=True)
                updated = replace(
                    matched,
                    # 合并保留本地项目名：用户可能有意改过名，不该被包改回去
                    customer=incoming.customer or matched.customer,
                    note=incoming.note or matched.note,
                )
                registry[_index_of(registry, matched.slug)] = updated
                report.merged.append(updated)
            # core 的导入**不写主机**（桌面端 / CLI 没有主机存储，``_write_project_files``
            # 只写 targets.json / db_instances.json / share.json），所以计数只算真正落盘的
            # 那两类——摘要文案是"共写入 N 条配置项"，把被丢弃的主机也算进去就是说假话。
            report.items += len(incoming.targets) + len(incoming.db_instances)

        projects.save_projects(registry)        # 最后一步
    except Exception as exc:
        for path in created_dirs:
            shutil.rmtree(path, ignore_errors=True)
        try:
            projects.save_projects(original_registry)
        except OSError:
            pass
        if report.backup_dir is not None:
            raise BundleError(
                f"导入失败：{exc}；已备份到 {report.backup_dir}，可手工恢复"
            ) from exc
        raise

    return report
