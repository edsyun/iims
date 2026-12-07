"""配置包导出适配器：从 SQLite 表读项目数据 → 生成 ``core_bundle`` 兼容的 payload。

**为什么不直接复用 ``core.project_bundle.build_payload()``**

- 它从磁盘的 ``projects/<slug>/targets.json`` / ``db_instances.json`` / ``share.json`` 读数据，
  而服务端的检查项在 **表**里（表是唯一权威，服务端既不读也不写那两个文件——
  AGENTS.md §2 第 1 条 + S2 计划 §0.2 第 9 条）。
- 在服务端用 ``build_payload`` 会在用户配置好的项目上**静默导出空包**——磁盘文件不存在，
  `load_targets_from` / `load_instances_from` / `_read_share` 各自返回空列表/空 dict，
  收到的包只带项目元数据，应用巡检与数据库巡检**整组丢失**。
- Task 1 的"测试夹具手工把 SQLite 行物化成 JSON"是临时方案，它掩盖了上述真因；本模块
  把数据源换成 DAO，让那种物化操作彻底没机会发生。

本适配器读 SQLite 表（``http_target`` / ``db_instance`` / 项目 webhook 密文 /
``host_assets``），按 ``core_bundle`` 期望的格式组装 payload，字段名与 ``build_payload``
对齐（``tests/test_server_bundle_export.py`` 逐字段比对 key 集合与取值）。**一处刻意的差异**：
某条实例在库里本来就没有口令密文时，core 会写 ``password: ""``，本适配器**省略该键**——
导入端的 ``DbInstance.from_dict`` 对两种情况都得到空串，所以语义等价，但"键不存在"更贴近
``secretstore`` 的既有约定（``""`` = 没有这个秘密）。

**主机清单一定会写**：``host_assets`` 是"权威/非权威"的分水岭（见
``core.project_bundle.BundleProject.hosts_known``）。服务端**掌握**主机清单，所以哪怕一个
项目没有主机也要写空列表；桌面端 / CLI 走 core 的 ``build_payload``（不传 ``host_assets``）
则**不写**该键，导入端据此不动本地主机。

**口令 / webhook 处理**：实例密码 / 项目 webhook 都是 SQLite 里的密文。导出时若
``include_secrets=True``，先用 ``secretstore.decrypt_or_reason`` 解密；若解密失败（如
密钥不可读 / AAD 对不上 / 密文为空），则该字段**不出现**（与 ``core_bundle._instance_payload``
在 ``include_secrets=False`` 时的语义一致——**键直接不存在**，不是空串）。审计行由路由层负责，
适配器只返回 payload。

⚠️ **"密钥整体不可读"与"单条密文坏掉"要分开看**：前者由路由层**直接拒绝导出**（否则审计写着
"含凭据"而包里其实没有，是把加密失败伪装成用户没设）；后者无法在导出时修好，所以**记一条
warning**（只打实例名，绝不打明文/密文）——行级解密失败只体现为包里少一个键，不留痕就没人知道。

**对称性**：导入侧 ``iims_server/bundle_import.py`` 是"读磁盘 → 写表"，本模块是"读表 → 写
加密包"。两者都不直接写 ``targets.json`` / ``db_instances.json`` / ``share.json``，把"表是
唯一权威"这条不变量贯穿到导出端。
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Sequence

from iims_server import version_string
from iims_server.models import DbInstance, HttpTarget, Project

from . import secretstore
from .dao import host_agent as agent_dao
from .dao import host_monitor as host_dao
from .dao import instances as instances_dao
from .dao import projects as projects_dao
from .dao import targets as targets_dao
from .dao.host_agent import AgentState
from .dao.host_monitor import AssetInfo
from .dao.scope import Scope

__all__ = ["build_payload"]

#: 只打项目/实例名与条数，**绝不打明文口令或密文**（密文进日志等于把它搬到另一处）。
_logger = logging.getLogger(__name__)


# ---------- 行 → dict（core_bundle 期望的形态）----------


def _target_to_dict(row: HttpTarget) -> dict:
    """``http_target`` 表行（已是 ``HttpTarget`` dataclass）→ core_bundle 期望的 dict。

    字段名与 ``core.models.Target.to_dict()`` **逐字段一致**（`name / url /
    expected_status / timeout_seconds / enabled / note / skip_verify`），让
    ``core_bundle.read_bundle`` 的 ``_parse_target`` 能直接还原。
    """
    return {
        "name": row.name,
        "url": row.url,
        "expected_status": row.expected_status,
        "timeout_seconds": row.timeout_seconds,
        "skip_verify": bool(row.skip_verify),
        "enabled": bool(row.enabled),
        "note": row.note or "",
    }


def _instance_to_dict(row: DbInstance, *, password: str | None) -> dict:
    """``db_instance`` 表行（已是 ``DbInstance`` dataclass）→ core_bundle 期望的 dict。

    ``password`` 是已解密的值；``None`` 表示该字段**不出现**（与
    ``core_bundle._instance_payload`` 在 ``include_secrets=False`` 时一致——键直接不存在，
    不是空串）。字段名与 ``core.db_models.DbInstance.to_dict()`` 一致。
    """
    data = {
        "name": row.name,
        "kind": row.kind,
        "host": row.host,
        "port": row.port,
        "username": row.username,
        "database": row.database or "",
        "timeout_seconds": row.timeout_seconds,
        "enabled": bool(row.enabled),
        "note": row.note or "",
    }
    if password is not None:
        data["password"] = password
    return data


def _share_dict(project: Project, master_key: bytes, *, include_secrets: bool) -> dict[str, str]:
    """项目的 webhook → core_bundle 期望的 share 字典格式。

    仅 ``include_secrets=True`` 且密文可读时填入；否则空 dict（与
    ``core_bundle._read_share`` 在文件不存在或无 webhook 时的语义一致）。

    解密走 ``secretstore.decrypt_or_reason``：密钥不可读 / 密文对不上 / 密文为空都返回 ``{}``，
    不向调用方抛——导出动作**绝不应该**因为某一行密文解不开就整个失败。
    """
    if not include_secrets:
        return {}
    result: dict[str, str] = {}
    for field, record_id, key, label in (
        ("feishu_webhook_enc", projects_dao.WEBHOOK_RECORD_ID, "feishu_webhook", "飞书"),
        ("wecom_webhook_enc", projects_dao.WECOM_WEBHOOK_RECORD_ID, "wecom_webhook", "企业微信"),
    ):
        enc = getattr(project, field, "") or ""
        if not enc:
            continue
        ok, value = secretstore.decrypt_or_reason(
            enc, master_key, record_id=record_id, project_id=project.slug
        )
        if ok and value:
            result[key] = value
        else:
            _logger.warning("导出配置包：项目「%s」的%s webhook 密文无法解密（该包不含该 webhook）", project.slug, label)
    return result


def _host_to_dict(row: AssetInfo, agent: AgentState | None = None) -> dict:
    """``host_assets`` 表行 → core_bundle 期望的 dict。

    字段名与 ``core.models.HostAsset.to_dict()`` 一致；不含任何凭据（密码 / 私钥路径
    走 ``host_credential`` 表的密文，且 AAD 绑 ip——不能跨机器搬，所以导出不带）。

    **上报令牌哈希随包迁移**（v1.1.4 起）：``agent`` 是该主机的 ``host_agent`` 行，
    哈希非空才写 ``agent_token_hash`` / ``agent_token_created_at`` 两键（与
    ``HostAsset.to_dict`` 的"非空才写"约定一致）。导出的是 **sha256 而非明文**——
    服务端本来就不存明文；哈希是 192bit 高熵令牌的无盐摘要，不可逆，且包整体加密，
    所以这两个键**不受 ``include_secrets`` 控制**、也不计入 ``contains_secrets``。
    """
    data = {
        "ip": row.ip,
        "type": row.type,
        "environment": row.environment,
        "enabled": bool(row.enabled),
        "notes": row.notes or "",
        "collection_method": row.collection_method,
    }
    if agent is not None and agent.token_hash:
        data["agent_token_hash"] = agent.token_hash
        data["agent_token_created_at"] = agent.token_created_at
    return data


# ---------- 组装 payload ----------


def build_payload(
    selected: Sequence[Project],
    conn: sqlite3.Connection,
    scope: Scope,
    *,
    master_key: bytes,
    include_secrets: bool = True,
) -> dict:
    """从 SQLite 表组装 ``core_bundle._seal()`` 兼容的 payload dict。

    返回的 dict 结构与 ``core_bundle.build_payload`` **逐字段一致**：

    ``{"app_version": ..., "projects": [{project_id, name, customer, note, created_at,
    source_slug, targets: [dict], db_instances: [dict], share: {feishu_webhook}}]}``

    ``include_secrets=False`` 时 ``password`` / ``feishu_webhook`` 字段**不出现**（键直接
    不存在），与 ``core_bundle._instance_payload`` 的语义一致；解不开（密钥不可读 / 密文
    损坏）也按"键不存在"处理——**绝不为单条密文失败而抛**。

    ``scope`` 走 DAO 的 `scope.require()` 防线：本函数对所有被选的 ``Project.slug`` 一次性
    `scope.require()`（在 DAO 读之前），让"越权"与"项目不存在"对外行为一致。
    """
    entries = []
    for project in selected:
        # 先过权限闸门：越权抛 ``PermissionError``，与"项目不存在"不可区分（DAO 同款）。
        # 这里提前在选项目时就跑一次，避免后面 targets/instances 的两个 DAO 各自再过一遍。
        scope.require(project.slug)

        target_rows = targets_dao.list_for_project(scope, conn, project.slug)
        instance_rows = instances_dao.list_for_project(scope, conn, project.slug)
        # 主机资产：含**停用**的全部导出（与列表页口径一致，否则用户在另一台服务器上
        # 看不到被停用的那台；停用 = 不采集、不进报告，但仍属于项目资产清单）。
        host_rows = host_dao.list_assets(scope, conn, project.slug)
        # 上报令牌哈希：ip → host_agent 行（``list_agents`` 天然不含无令牌的主机；
        # 吊销后哈希为空串的行也会被 _host_to_dict 滤掉）。
        agent_rows = {
            row.ip: row for row in agent_dao.list_agents(scope, conn, project.slug)
        }
        targets_list = [_target_to_dict(row) for row in target_rows]

        instances_list = []
        for row in instance_rows:
            password = _decrypt_password(
                row, master_key=master_key, project_slug=project.slug, include_secrets=include_secrets,
            )
            instances_list.append(_instance_to_dict(row, password=password))

        entries.append({
            "project_id": project.project_id,
            "name": project.name,
            "customer": project.customer,
            "note": project.note,
            "created_at": project.created_at,
            "source_slug": project.slug,
            "targets": targets_list,
            "db_instances": instances_list,
            "share": _share_dict(project, master_key, include_secrets=include_secrets),
            # 导航模块开关：非密文、无条件写入（不受 include_secrets 影响）
            "enabled_modules": list(project.enabled_modules),
            "host_assets": [_host_to_dict(row, agent_rows.get(row.ip)) for row in host_rows],
        })

    # app_version 放加密 payload 里（与 ``core_bundle.build_payload`` 同款位置）：
    # 信封头整体参与 AAD 认证，往头里加字段会让旧版本读者解密失败。
    return {"app_version": version_string(), "projects": entries}


def _decrypt_password(
    row: DbInstance, *, master_key: bytes, project_slug: str, include_secrets: bool,
) -> str | None:
    """按行解密一条实例口令；返回 ``None`` 表示"不写入 password 键"。

    ``record_id`` 用**该行的主键**（``DbInstance.id``，``uuid4().hex``）——这是
    ``instances_dao._encrypt`` 在 ``INSERT`` 时算出来的同一个 AAD 来源（dao/instances.py
    第 187 行 + 第 203 行），换任何其他 record_id 都会让 ``DecryptError`` ，
    而我们**绝不要**让一次导出因为某一条口令解不开而整轮挂掉。

    行为表：

    - ``include_secrets=False`` → ``None``（与 ``_instance_payload`` 的 ``include_secrets=False`` 同）；
    - ``password_enc == ""`` → ``None``（"没有这个秘密" 走 secretstore 的既有约定）；
    - 密钥不可读 / 解密失败 → ``None``（降级；审计行由路由层按"包含/未包含"计）；
    - 成功 → 明文字符串。
    """
    if not include_secrets:
        return None
    if not row.password_enc:
        return None
    ok, value = secretstore.decrypt_or_reason(
        row.password_enc,
        master_key,
        record_id=row.id,
        project_id=project_slug,
    )
    if not ok or not value:
        # **留痕**：这里"少一条凭据"只体现为包里的 password 键不存在，而审计写的是
        # `include_secrets=True`（那是**用户的请求**，不等于每条密文都成功包含）。
        # 密钥整体不可读在路由层就已经拒绝导出了，所以走到这里只可能是**行级**问题
        # （密文被改坏 / AAD 对不上，例如把 A 行的密码搬到了 B 行）——不记日志就没人知道。
        _logger.warning(
            "导出配置包：实例「%s」的口令密文无法解密（该条不含口令）", row.name
        )
        return None
    return value
