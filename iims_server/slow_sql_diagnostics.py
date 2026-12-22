# iims_server/slow_sql_diagnostics.py
"""慢 SQL 告警诊断的只读证据采集器（2026-11-22 告警慢 SQL 增强提示词 §5.2）。

**核心架构口径**：「AI 连接数据库」在本仓库的正确形态是**系统代查证据、模型保持不连库**
（提示词 §3）。本模块只做前半段——用实例既有凭据连库、按**只读白名单**代查证据，
输出纯文本证据 dict；LLM 组包 / 调用 / 校验在 `llm/diagnosis.py`，本模块不 import 任何
LLM 代码（分层同 AGENTS §2：core 纯净、LLM 只在 `iims_server/llm/`）。

**只读白名单**（违反即 bug，提示词 §6 第 2 条）：
- MySQL：``EXPLAIN FORMAT=JSON <真实SQL>``（真实 SQL 取自
  ``events_statements_history_long`` / ``events_statements_current``，须以 SELECT 开头、
  不含分号）；``SHOW CREATE TABLE``；``SHOW INDEX FROM``；``information_schema.TABLES``
  规模行（估算口径，见 D4）。
- Doris：``EXPLAIN <stmt>``——audit_log 的 ``MAX_BY(stmt, query_time)`` 本身就是真实
  SQL（AGENTS §4.1），所以 Doris 的真实语句直接取快照条目原文，不再二次查询；
  SHOW / information_schema 走 FE 兼容层，缺列按「不可得」降级。
- **禁** ``EXPLAIN ANALYZE``（真实执行语句）、**禁** ``SELECT COUNT(*)``（业务表真查询）、
  **禁** 任何 DDL / DML。

超时唯一来源 `core.config.SLOW_SQL_DIAG_QUERY_TIMEOUT_SECONDS`（逐查询，经
``dataclasses.replace`` 换到连接参数上——``open_mysql_connection`` 的连接 / 读 / 写
超时都吃 ``instance.timeout_seconds``）与 `SLOW_SQL_DIAG_COLLECT_TIMEOUT_SECONDS`
（总预算，超预算的条目标「不可得」并继续——单向降级，同 AGENTS §4 第 2 条）。

行读取一律 ``core.db_checkers.cell``（PyMySQL 普通游标返回元组行，按名回退位置索引，
AGENTS §4 第 7 条）。测试注入：``_connect`` 连接工厂 + ``_clock`` 单调时钟，全部离线。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any

from iims_server.core.config import (
    SLOW_SQL_DIAG_COLLECT_TIMEOUT_SECONDS,
    SLOW_SQL_DIAG_QUERY_TIMEOUT_SECONDS,
)
from iims_server.core.db_checkers import cell, open_mysql_connection
from iims_server.core.db_models import DbInstance

__all__ = [
    "EvidenceOutcome",
    "RealSqlOutcome",
    "collect_evidence",
    "extract_tables",
    "fetch_real_sql",
    "ident_ok",
    "summarize_explain",
]

#: 表 / 列标识符白名单（`sync_check.quote_ident` 同款口径）：只允许字母数字、
#: 下划线、``$``。命中白名单才允许拼进 SHOW / information_schema 语句，
#: 其余一律跳过该表并记「不可得」——绝不引号转义兜底。
_IDENT_RE = re.compile(r"^[A-Za-z0-9_$]+$")

#: 单条语句最多代查的表数（证据面有界；展示条数非阈值）。
_MAX_TABLES_PER_ENTRY = 2

#: EXPLAIN 只允许的语句首词（只读视角：写语句的计划也不代查，宁缺毋滥）。
_EXPLAINABLE_PREFIXES = ("select",)

#: ``EXPLAIN FORMAT=JSON`` 输出里我们要提取的字段（其余丢弃，防整坨 JSON 进提示词）。
_EXPLAIN_ROW_KEYS = (
    "table_name", "access_type", "key", "possible_keys",
    "rows_examined_per_scan", "filtered",
)


@dataclass
class EvidenceOutcome:
    """一次采集的结构化结果（单测断言用，不依赖日志）。"""

    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: 采集过程说明（连接失败等整体性原因；单条失败收进各自 evidence["errors"]）
    note: str = ""


# —— 纯函数（全部可离线单测）——


def ident_ok(name: str) -> bool:
    """标识符白名单：字母数字 / 下划线 / ``$``，非空。"""
    return bool(name) and _IDENT_RE.match(name) is not None


def extract_tables(sql_template: str, default_schema: str = "") -> list[tuple[str, str]]:
    """从 SQL 模板提取 (schema, table) 目标表（去重保序；解析不出 → 空表）。

    只认 ``FROM / JOIN / UPDATE / INTO`` 后面的第一段标识符（含反引号与
    ``schema.table`` 限定形态）；子查询里的 FROM 也会命中——多表取前
    ``_MAX_TABLES_PER_ENTRY`` 个就够诊断证据用了。**解析是启发式**：
    lookahead 要求标识符后面紧跟边界（空白 / 逗号 / 括号 / 行尾），``bad-table``
    这类含特殊字符的反引号名宁可整段放弃，也绝不截断成错误表名去代查。
    """
    if not sql_template:
        return []
    # 反引号直接剥掉（`` `shop`.`orders` `` → `` shop.orders ``），去掉反引号后
    # 限定名相邻才能被正则整体命中。
    sql = sql_template.replace("`", "").replace("\n", " ")
    out: list[tuple[str, str]] = []
    for match in re.finditer(
        r"\b(?:from|join|update|into)\s+"
        r"([A-Za-z0-9_$]+(?:\.[A-Za-z0-9_$]+)?)"
        r"(?=[\s,);]|$)",
        sql,
        re.IGNORECASE,
    ):
        raw = match.group(1)
        if "." in raw:
            schema, table = raw.split(".", 1)
        else:
            schema, table = default_schema or "", raw
        pair = (schema, table)
        if pair not in out:
            out.append(pair)
    return out


def summarize_explain(raw: str) -> dict[str, Any] | None:
    """把 ``EXPLAIN FORMAT=JSON`` 输出收敛成关键证据摘要（解析失败 → ``None``）。

    MySQL 的 JSON 树里「表节点」是含 ``access_type`` 的 dict（嵌套在
    ``query_block`` / ``ordering_operate`` 等各处），递归收集；成本取顶层
    ``cost_info.query_cost``。Doris 的 EXPLAIN 是行集文本，不走本函数
    （调用方直接截断成行列表）。
    """
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None

    tables: list[dict[str, Any]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if "access_type" in node:
                row = {}
                for key in _EXPLAIN_ROW_KEYS:
                    if node.get(key) is not None:
                        row[key] = node[key]
                for flag in ("using_temporary_table", "using_filesort"):
                    if node.get(flag):
                        row[flag] = True
                tables.append(row)
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(data)
    if not tables:
        return None
    cost = None
    query_block = data.get("query_block") if isinstance(data, dict) else None
    if isinstance(query_block, dict):
        cost = (query_block.get("cost_info") or {}).get("query_cost")
    return {"query_cost": cost, "tables": tables}


def is_explainable(sql: str | None) -> bool:
    """真实 SQL 的只读守卫：必须以 SELECT 开头、不含分号（防多语句）。

    ``EXPLAIN ANALYZE`` 在这里结构性排除——它真实执行语句；我们连 EXPLAIN 的
    入参都限定 SELECT，写语句宁可不诊断。
    """
    if not sql:
        return False
    stripped = sql.strip()
    return (
        ";" not in stripped
        and stripped.lower().startswith(_EXPLAINABLE_PREFIXES)
    )


def evidence_fingerprint(evidence: dict[str, Any]) -> str:
    """证据摘要（``input_hash`` 的证据面）：紧凑 JSON，保证证据变了哈希就变。"""
    stable = {
        "tables": evidence.get("tables") or [],
        "real_sql": bool(evidence.get("real_sql")),
        "explain": evidence.get("explain") or evidence.get("explain_error") or "不可得",
        "indexes": sorted(evidence.get("indexes") or []),
        "ddl": (evidence.get("ddl") or "")[:2000],
        "scale": evidence.get("scale") or "不可得",
        "errors": evidence.get("errors") or [],
    }
    return json.dumps(stable, ensure_ascii=False, sort_keys=True, default=str)


# —— 编排层（唯一碰网络的部分）——


@dataclass
class RealSqlOutcome:
    """一条 digest 的「真实 SQL」取数结果（2026-12-09，告警详情页按需查看）。"""

    sql_text: str | None = None
    source: str = ""
    reason: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.sql_text)


def fetch_real_sql(instance: DbInstance, template: str, *, _connect=None) -> RealSqlOutcome:
    """按 digest 模板取一条**可执行的真实 SQL**（参数已替换、带字面量）。

    **为什么单独开一个入口**：采集侧存进快照的 ``sql_template`` 是 digest 归一模板
    （``WHERE id = ?``）或 ``_shorten(..., 200)`` 截断版，处理人拿到手不能直接 EXPLAIN /
    执行；``events_statements_history_long`` 里才有参数已替换的原文。诊断链路
    （``collect_evidence``）一直在用它，这里把同一条取数路径**公开**出来，供告警详情页
    「查看完整 SQL」按需调用——**同一份取数口径只此一处**（`_fetch_real_sql_mysql`），
    页面不另写 SQL。

    Args:
        instance: core 模型（口令已解密，明文只活在本函数生命周期内）。
        template: 快照里的 ``sql_template``（按 ``DIGEST_TEXT`` 精确匹配）。
        _connect: 测试注入的连接工厂（离线）。

    Returns:
        ``RealSqlOutcome``：成功给 ``sql_text`` + ``source``（取自哪张 P_S 表）；
        失败给中文 ``reason``（未开启 consumer / 无匹配 / 语句不可执行 / 连接失败）。
        **绝不抛异常**——这是页面上的辅助信息，失败不该让详情页报错。
    """
    if not template:
        return RealSqlOutcome(reason="该语句没有 digest 模板，无法回查原文")
    if str(instance.kind).lower() == "doris":
        # Doris 的 digest 缺失时快照里本来就是 audit_log 的 SQL 原文（AGENTS §4.1），
        # 没有 P_S 可比对；「原文」即快照内容，这里如实说明而不去编一条查询。
        return RealSqlOutcome(
            reason="Doris 无 performance_schema：快照里的语句即审计日志原文（digest 缺失时），"
                   "digest 存在时为归一模板，请直接使用页面上展示的 SQL"
        )

    diag_instance = replace(instance, timeout_seconds=SLOW_SQL_DIAG_QUERY_TIMEOUT_SECONDS)
    conn = None
    try:
        conn = open_mysql_connection(diag_instance) if _connect is None else _connect(diag_instance)
        cur = conn.cursor()
        text, reason = _fetch_real_sql_mysql(cur, template)
        if not text:
            return RealSqlOutcome(reason=reason)
        return RealSqlOutcome(
            sql_text=text,
            source="events_statements_history_long / events_statements_current",
        )
    except Exception as exc:  # noqa: BLE001 —— 辅助信息失败不外抛
        return RealSqlOutcome(reason=f"连接实例失败：{exc.__class__.__name__}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def _fetch_real_sql_mysql(cur, template: str) -> tuple[str | None, str]:
    """从 performance_schema 取代表性真实 SQL（digest 模板不能直接 EXPLAIN）。

    两级来源：``events_statements_history_long``（需对应 consumer 开启）→
    ``events_statements_current``（活的采样，窗口极小）；都没有 →
    ``(None, 原因)``。按 ``DIGEST_TEXT`` 精确匹配——模板来自同一张表的同名列，
    口径一致；匹配不到就是真的没有，不做模糊猜测。
    """
    reasons: list[str] = []
    for source in ("events_statements_history_long", "events_statements_current"):
        try:
            cur.execute(
                f"SELECT SQL_TEXT FROM performance_schema.{source} "
                "WHERE DIGEST_TEXT = %s AND SQL_TEXT IS NOT NULL LIMIT 1",
                (template,),
            )
            row = cur.fetchone()
            if row is not None:
                text = cell(row, 0, "SQL_TEXT")
                if is_explainable(text):
                    return text, ""
        except Exception as exc:  # noqa: BLE001 —— 单来源失败降级，试下一级
            reasons.append(f"{source} 查询失败：{exc.__class__.__name__}")
    return None, (
        "；".join(reasons)
        or "真实语句不可得（history_long / current 无匹配或未开启对应 consumer）"
    )


def _table_evidence(cur, schema: str, table: str) -> dict[str, Any]:
    """一张表的 SHOW CREATE TABLE / SHOW INDEX / information_schema 规模行。

    标识符已过白名单（调用方保证）；三类查询各自独立降级，失败只记该项原因。
    """
    qualified = f"{schema}.{table}" if schema else table
    out: dict[str, Any] = {"table": qualified}
    try:
        cur.execute(f"SHOW CREATE TABLE {qualified}")
        row = cur.fetchone()
        out["ddl"] = cell(row, 1, "Create Table")
    except Exception as exc:  # noqa: BLE001
        out["ddl_error"] = f"SHOW CREATE TABLE 失败：{exc.__class__.__name__}"
    try:
        cur.execute(f"SHOW INDEX FROM {qualified}")
        out["indexes"] = [
            {
                "name": cell(row, 2, "Key_name"),
                "columns": cell(row, 4, "Column_name"),
                "unique": not cell(row, 1, "Non_unique"),
            }
            for row in cur.fetchall()
        ]
    except Exception as exc:  # noqa: BLE001
        out["indexes_error"] = f"SHOW INDEX 失败：{exc.__class__.__name__}"
    try:
        cur.execute(
            "SELECT TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH "
            "FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
            (schema or None, table),
        )
        row = cur.fetchone()
        if row is not None:
            out["scale"] = {
                "rows_estimate": cell(row, 0, "TABLE_ROWS"),
                "data_bytes": cell(row, 1, "DATA_LENGTH"),
                "index_bytes": cell(row, 2, "INDEX_LENGTH"),
                "source": "information_schema.TABLES（估算值）",
            }
    except Exception as exc:  # noqa: BLE001
        out["scale_error"] = f"规模查询失败：{exc.__class__.__name__}"
    return out


def collect_evidence(
    instance: DbInstance,
    entries: list[dict[str, Any]],
    *,
    _connect=None,
) -> EvidenceOutcome:
    """为一批快照条目采集只读证据；任何失败都收敛进结果，绝不外抛。

    ``instance`` 是 core 模型（口令已解密，明文只活在本函数生命周期里）；
    ``entries`` 是告警快照的条目 dict（`SlowSqlEntry` 序列化形态，含 kind 提示）。
    返回 ``digest → 证据 dict``：每条含 ``real_sql``（可能 None + 原因）、``explain``
    （MySQL 摘要 / Doris 文本行，可能 None + 原因）、首表（最多
    ``_MAX_TABLES_PER_ENTRY`` 张）的 ddl / indexes / scale。
    """
    outcome = EvidenceOutcome()
    diag_instance = replace(
        instance, timeout_seconds=SLOW_SQL_DIAG_QUERY_TIMEOUT_SECONDS
    )
    deadline = time.monotonic() + SLOW_SQL_DIAG_COLLECT_TIMEOUT_SECONDS
    conn = None
    try:
        conn = open_mysql_connection(diag_instance) if _connect is None else _connect(diag_instance)
        cur = conn.cursor()
        for entry in entries:
            digest = entry.get("sql_template") or ""
            if not digest or digest in outcome.evidence:
                continue
            ev: dict[str, Any] = {
                # kind 一律取实例行（同一条告警的明细同属一个实例；快照条目的
                # SlowSqlEntry 没有 kind 字段，sources.类型 只是展示文案）。
                "kind": instance.kind,
                "schema": entry.get("schema") or "",
                "errors": [],
            }
            if time.monotonic() > deadline:
                ev["errors"].append("证据采集超预算（总时限已到），本条跳过")
                outcome.evidence[digest] = ev
                continue

            kind = str(ev["kind"]).lower()
            if kind == "doris":
                # audit_log 的 stmt 即真实 SQL（AGENTS §4.1）； digest 非空时它是
                # 模板形态的原句仍是真实语句——EXPLAIN 守卫在下面统一把关。
                real_sql = entry.get("sql_template") or None
                if not is_explainable(real_sql):
                    real_sql = None
                    ev["errors"].append("真实语句不可得（非 SELECT 形态，不代查计划）")
            else:
                real_sql, reason = _fetch_real_sql_mysql(cur, digest)
                if reason:
                    ev["errors"].append(reason)
            # 键恒存在：None 也是证据（「不可得」），下游不再做 KeyError 防御
            ev["real_sql"] = real_sql
            if real_sql is not None:
                try:
                    if kind == "doris":
                        cur.execute(f"EXPLAIN {real_sql}")
                        rows = cur.fetchall() or []
                        ev["explain"] = {
                            "text_rows": [
                                str(cell(row, 0, "EXPLAIN"))[:300] for row in rows[:12]
                            ],
                        }
                    else:
                        cur.execute(f"EXPLAIN FORMAT=JSON {real_sql}")
                        row = cur.fetchone()
                        ev["explain"] = summarize_explain(cell(row, 0, "EXPLAIN") or "")
                        if ev["explain"] is None:
                            ev["errors"].append("EXPLAIN 输出解析失败")
                except Exception as exc:  # noqa: BLE001
                    ev["explain"] = None
                    ev["explain_error"] = f"EXPLAIN 失败：{exc.__class__.__name__}"
            else:
                ev["explain"] = None

            tables = extract_tables(entry.get("sql_template") or "", ev["schema"])
            ev["tables"] = [f"{s}.{t}" if s else t for s, t in tables]
            ev["table_evidence"] = []
            for schema, table in tables[:_MAX_TABLES_PER_ENTRY]:
                if time.monotonic() > deadline:
                    ev["errors"].append("证据采集超预算（表结构/规模部分跳过）")
                    break
                if not ident_ok(schema or table) or not ident_ok(table):
                    ev["errors"].append(f"表名不在白名单，跳过：{table}")
                    continue
                if table.lower() in ("dual",):
                    continue
                ev["table_evidence"].append(_table_evidence(cur, schema, table))
            outcome.evidence[digest] = ev
        return outcome
    except Exception as exc:  # noqa: BLE001 —— 连接级失败：整体降级
        outcome.note = f"证据采集失败：{exc.__class__.__name__}"
        return outcome
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 —— 关闭失败不影响结果
                pass
