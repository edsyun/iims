"""部署后健康检查：登记、触发既有巡检与结果惰性同步（设计 §4.5 / §9）。

三件事，全部"复用既有巡检、不新建执行器"：

1. **登记**（:func:`register_after_run`）：部署运行进入终态后，把订单目标快照去重
   登记为 `deploy_run_health` 的 `pending` 行（幂等，重复调用不重复插）；
2. **触发**（:func:`trigger_inspection`）：唯一入口是既有 ``executor.start_run_with_status``
   （``kind='http'`` 与一键巡检同口径——一轮跑齐 HTTP/DB/主机/中间件，``kind`` 只决定
   报告主视图）；``RunStart.skipped`` 非空 = 执行器正忙，**绝不把 skipped 轮次 id
   写进健康行**（那轮行是执行器抢锁失败留下的，不是真跑的）；
3. **同步**（:func:`sync_for_deploy_run`）：页面读取时按健康行已关联的轮次读既有
   结论写回。幂等（已 ``ok``/``fail`` 的行不再覆盖），无结果绝不冒充 ``ok``
   ——只有 ``unknown`` + 中文 note。

两把锁的顺序（设计 §13.2）：本模块只在部署锁（``DEPLOY_LOCK``）已释放后被调用
（``deploy_executor._post_terminal`` 与路由的调用点契约），触发巡检内部自己抢
``INSPECTION_LOCK``——本模块不碰任何锁，也不嵌套获取两把锁。

结果映射的口径全部复用既有唯一来源（设计 §9.2，本模块不新增阈值/分档）：

- ``http_target`` / ``db_instance``：读该轮 ``item_result`` 的结论；
  DB 按 ``detail_json.instance.id`` 稳定匹配，HTTP 目标 ``to_dict`` 不含 id，
  以「下单快照的目标名 + 本轮同名项唯一」匹配（同名多义/缺失 → ``unknown``）；
- ``host``：读该轮 ``kind='hosts'`` 单行快照按 IP 取 ``summary``，
  **复用** ``core.host_thresholds.host_verdict`` 现算逐台结论；
- ``flink_link`` / ``rocketmq_cluster``：读各自 check 表该轮行的 verdict；
- ``k8s_cluster``：读该轮 ``hits_json``，结论唯一入口 ``k8s_verdict.derive_status``。
"""

from __future__ import annotations

import json
import logging
import sqlite3

from . import cmdb_ledger, db, executor
from .core.host_thresholds import KIND_UNKNOWN, host_verdict
from .dao import deploy_orders, deploy_runs, users as users_dao
from .dao import audit as audit_dao
from .dao.item_results import HOSTS_KIND
from .dao.scope import Scope, all_scope
from .k8s_verdict import K8S_FAIL_KEYS, derive_status

_logger = logging.getLogger(__name__)

#: 部署运行进入这些终态才登记健康行
_REGISTER_RUN_STATUSES = ("succeeded", "failed", "interrupted")
#: 健康行已解析出结论的状态（触发幂等与同步不覆盖的判据）
_RESOLVED_STATUSES = ("ok", "fail")
#: `inspection_run.status` 闭集：running/ok/fail/stopped/skipped；成功口径是 'ok'
_INSPECT_RUNNING = "running"
_INSPECT_SKIPPED = "skipped"
_INSPECT_FAILED = ("fail", "stopped")

#: 触发/同步的中文提示（页面 alert 与健康行 note 共用同一份文案）
MSG_HEALTH_DISABLED = "该需求单未开启部署后健康检查登记"
MSG_NO_TARGETS = "本运行未登记部署目标，无健康检查"
MSG_ALREADY_RESOLVED = "健康结论已生成，无需重复巡检"
MSG_INITIATOR_GONE = "发起人已不可用，请手动触发健康检查"
MSG_INSPECTOR_BUSY = "巡检执行器正忙，请稍后重试"
MSG_INTERRUPTED = "执行中断，待复核"


def _run_project(conn: sqlite3.Connection, run_id: int) -> str | None:
    """按运行 id 反查项目 slug（``sync``/``trigger`` 的签名不带 project_id）。"""
    row = conn.execute("SELECT scope FROM deploy_run WHERE id = ?", (run_id,)).fetchone()
    return None if row is None else row["scope"]


def register_after_run(scope: Scope, run_id: int, conn: sqlite3.Connection) -> dict:
    """终态收尾入口：登记 pending 健康行并尽力自动触发一轮巡检。

    幂等：健康行 ``INSERT OR IGNORE``；**只有本次真的新建了行才自动触发**
    （worker 与启动核对都会走到这里，重复调用不得连环起巡检轮次）。
    """
    project_id = _run_project(conn, run_id)
    if project_id is None:
        return {"registered": 0, "triggered": False, "reason": "运行不存在"}
    scope.require(project_id)
    run = deploy_runs.get_run(scope, conn, project_id, run_id)
    if run is None or run["status"] not in _REGISTER_RUN_STATUSES:
        return {"registered": 0, "triggered": False, "reason": "运行未终态"}
    if not run["order_health_check"]:
        return {"registered": 0, "triggered": False, "reason": MSG_HEALTH_DISABLED}

    targets = deploy_orders.list_targets(scope, conn, project_id, run["order_id"])
    keys = sorted({(target["asset_type"], target["asset_key"]) for target in targets})
    if not keys:
        # 空目标清单（helm/kubectl 可保存空目标）：登记 0 行，也不触发巡检——
        # 没有可映射对象，触发了也没有可写的健康行。
        return {"registered": 0, "triggered": False, "reason": MSG_NO_TARGETS}

    with db.transaction(conn):
        created = deploy_runs.register_health_rows_in_tx(scope, conn, project_id, run_id, keys)
        if run["status"] == "interrupted":
            deploy_runs.note_health_rows_in_tx(scope, conn, project_id, run_id, MSG_INTERRUPTED)
    if created == 0:
        return {"registered": 0, "triggered": False, "reason": "健康行已登记过"}

    # 自动触发：发起人必须仍是启用用户；停用/删除则只留 pending + 中文提示。
    user = users_dao.get(conn, run["requested_by"])
    if user is None or not user.enabled:
        with db.transaction(conn):
            deploy_runs.note_health_rows_in_tx(
                scope, conn, project_id, run_id, MSG_INITIATOR_GONE,
            )
        return {"registered": len(keys), "triggered": False, "reason": MSG_INITIATOR_GONE}

    triggered, message, inspection_run_id = _start_inspection(
        scope, conn, project_id, run_id, user=user, ip=run["requested_ip"],
    )
    return {
        "registered": len(keys), "triggered": triggered,
        "reason": message, "inspection_run_id": inspection_run_id,
    }


def trigger_inspection(
    scope: Scope, run_id: int, conn: sqlite3.Connection, *, user, ip: str = "",
) -> tuple[bool, str]:
    """运行详情页「请求巡检」入口；返回 ``(是否真的启动, 中文提示)``。

    重复触发幂等：健康行已全部解析（``ok``/``fail``）时直接提示，不再起新一轮；
    执行器忙（``RunStart.skipped`` 非空）保持 ``pending`` + note，**不写轮次 id**。
    """
    project_id = _run_project(conn, run_id)
    if project_id is None:
        raise PermissionError
    scope.require(project_id)
    run = deploy_runs.get_run(scope, conn, project_id, run_id)
    if run is None:
        raise PermissionError
    if not run["order_health_check"]:
        return False, MSG_HEALTH_DISABLED
    health = deploy_runs.list_health(scope, conn, project_id, run_id)
    if not health:
        return False, MSG_NO_TARGETS
    if all(row["status"] in _RESOLVED_STATUSES for row in health):
        return False, MSG_ALREADY_RESOLVED
    if user is None or not getattr(user, "enabled", False):
        with db.transaction(conn):
            deploy_runs.note_health_rows_in_tx(
                scope, conn, project_id, run_id, MSG_INITIATOR_GONE,
            )
        return False, MSG_INITIATOR_GONE
    triggered, message, _inspection_run_id = _start_inspection(
        scope, conn, project_id, run_id, user=user, ip=ip,
    )
    return triggered, message


def _start_inspection(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int, *, user, ip: str,
) -> tuple[bool, str, int | None]:
    """调既有巡检启动入口；真启动才把轮次 id 记到本运行全部健康行。

    请求本身写一条 ``deploy_health_requested`` 审计（自动与手动共用同一动作；
    ``inspection_run_id`` 为 null = 执行器忙未真启动）。"""
    health_rows = deploy_runs.list_health(scope, conn, project_id, run_id)
    target_count = len(health_rows)
    start = executor.start_run_with_status(
        project_id, "http", user, conn=conn, ip=ip, triggered_by="deployment",
    )
    linked: int | None
    if start.skipped:
        # 抢锁失败留下的 skipped 轮次不是真跑的：健康行保持 pending，只写提示。
        linked = None
        with db.transaction(conn):
            deploy_runs.note_health_rows_in_tx(
                scope, conn, project_id, run_id, MSG_INSPECTOR_BUSY,
            )
        message = MSG_INSPECTOR_BUSY
    else:
        linked = start.run_id
        message = ""
        with db.transaction(conn):
            deploy_runs.link_health_rows_in_tx(scope, conn, project_id, run_id, start.run_id)
    with db.transaction(conn):
        audit_dao.record_in_tx(
            conn, action="deploy_health_requested", project_id=project_id,
            user_id=user.id, ip=ip, object_type="deploy_run", object_id=str(run_id),
            detail={"inspection_run_id": linked, "target_count": target_count},
        )
    return message == "", message, linked


# ------------------------------------------------------------------ 惰性同步


class _RoundContext:
    """一轮巡检结果的装载缓存（sync 对同一轮只读一遍库）。"""

    def __init__(
        self, conn: sqlite3.Connection, project_id: str, inspection_run_id: int, run_row,
    ) -> None:
        self.conn = conn
        self.project_id = project_id
        self.inspection_run_id = inspection_run_id
        self.run_row = run_row
        self.http_by_name: dict[str, list[str]] = {}
        self.db_by_id: dict[str, str] = {}
        self.host_by_ip: dict[str, dict] = {}
        self.flink_by_link: dict[str, str] = {}
        self.rmq_by_cluster: dict[str, str] = {}
        self.k8s_hits: dict[str, list] = {}
        self.fail_keys_cache: dict[str, frozenset[str]] = {}
        has_items = False
        for row in conn.execute(
            "SELECT kind, name, verdict, detail_json FROM item_result WHERE run_id = ? ORDER BY id",
            (inspection_run_id,),
        ):
            if row["kind"] == HOSTS_KIND:
                self._load_hosts(row["detail_json"])
                continue
            has_items = True
            try:
                detail = json.loads(row["detail_json"] or "{}")
            except ValueError:
                detail = {}
            if not isinstance(detail, dict):
                detail = {}
            if row["kind"] == "http":
                target = detail.get("target")
                name = target.get("name") if isinstance(target, dict) else ""
                if isinstance(name, str) and name:
                    self.http_by_name.setdefault(name, []).append(row["verdict"] or "")
            elif row["kind"] == "db":
                instance = detail.get("instance")
                instance_id = instance.get("id") if isinstance(instance, dict) else None
                if instance_id:
                    self.db_by_id[str(instance_id)] = row["verdict"] or ""
        for row in conn.execute(
            "SELECT link_id, verdict FROM flink_check WHERE scope = ? AND run_id = ?",
            (project_id, inspection_run_id),
        ):
            self.flink_by_link[row["link_id"]] = row["verdict"] or ""
        for row in conn.execute(
            "SELECT cluster_id, verdict FROM rocketmq_check WHERE scope = ? AND run_id = ?",
            (project_id, inspection_run_id),
        ):
            self.rmq_by_cluster[row["cluster_id"]] = row["verdict"] or ""
        for row in conn.execute(
            "SELECT cluster_id, hits_json FROM k8s_check WHERE scope = ? AND run_id = ?",
            (project_id, inspection_run_id),
        ):
            try:
                hits = json.loads(row["hits_json"] or "[]")
            except ValueError:
                hits = []
            self.k8s_hits[row["cluster_id"]] = hits if isinstance(hits, list) else []
        #: 整轮没有任何可映射结果（执行器照常落轮但项目没启用巡检项）：
        #: 所有行归 unknown + 专用文案，绝不冒充 ok（设计 §4.5）。
        self.empty_round = not has_items and not self.host_by_ip

    def _load_hosts(self, raw: str | None) -> None:
        """还原主机快照（真实落库是 ``{"hosts": {"hosts": [...]}}`` 嵌套形状，
        测试手造行可能是简化形状——两种都认，与 ``inspection_runs._host_rows`` 同口径）。"""
        try:
            payload = json.loads(raw or "{}")
        except ValueError:
            return
        value = (payload or {}).get("hosts")
        if isinstance(value, dict):
            value = value.get("hosts")
        if not isinstance(value, list):
            return
        for host in value:
            if isinstance(host, dict) and host.get("ip"):
                self.host_by_ip[str(host["ip"])] = host

    @property
    def checked_at(self) -> str | None:
        if self.run_row is None:
            return None
        return self.run_row["finished_at"] or self.run_row["started_at"]

    def _fail_keys(self, cluster_id: str) -> frozenset[str]:
        """集群当前 fail 口径（与 ``dao/k8s_clusters._fail_keys_of`` 同形状；
        推导本身唯一入口是 `derive_status`，这里只读配置）。"""
        if cluster_id in self.fail_keys_cache:
            return self.fail_keys_cache[cluster_id]
        row = self.conn.execute(
            "SELECT fail_keys_json FROM k8s_cluster WHERE scope = ? AND id = ?",
            (self.project_id, cluster_id),
        ).fetchone()
        keys = K8S_FAIL_KEYS
        if row is not None:
            try:
                value = json.loads(row["fail_keys_json"] or "[]")
            except ValueError:
                value = []
            if isinstance(value, list) and value:
                keys = frozenset(str(item) for item in value)
        self.fail_keys_cache[cluster_id] = keys
        return keys

    def map_row(self, asset_type: str, asset_key: str) -> tuple[str, str, str]:
        """返回 ``(status, verdict, note)``。无结果一律 unknown，绝不 ok。"""
        if self.empty_round:
            return "unknown", "", "项目未启用巡检项"
        if asset_type == "http_target":
            return self._map_http(asset_key)
        if asset_type == "db_instance":
            return self._map_db(asset_key)
        if asset_type == "host":
            return self._map_host(asset_key)
        if asset_type == "flink_link":
            return self._map_two_state(self.flink_by_link.get(asset_key), "本轮无该链路巡检结果")
        if asset_type == "rocketmq_cluster":
            return self._map_two_state(self.rmq_by_cluster.get(asset_key), "本轮无该集群巡检结果")
        if asset_type == "k8s_cluster":
            return self._map_k8s(asset_key)
        return "unknown", "", "未知的目标类型"

    def _map_http(self, asset_key: str) -> tuple[str, str, str]:
        name = _resolve_name(self.conn, self.project_id, "http_target", asset_key)
        if not name:
            return "unknown", "", "目标已不存在，无法匹配巡检结果"
        verdicts = self.http_by_name.get(name, [])
        if not verdicts:
            return "unknown", "", "本轮无该目标巡检结果"
        if len(verdicts) > 1:
            return "unknown", "", "同名目标存在多个结果，无法唯一匹配"
        return _from_verdict(verdicts[0])

    def _map_db(self, asset_key: str) -> tuple[str, str, str]:
        verdict = self.db_by_id.get(asset_key)
        if verdict is None:
            return "unknown", "", "本轮无该实例巡检结果"
        return _from_verdict(verdict)

    def _map_host(self, asset_key: str) -> tuple[str, str, str]:
        host = self.host_by_ip.get(asset_key)
        if host is None:
            return "unknown", "", "本轮主机快照无该 IP"
        kind = host_verdict(host.get("summary")).kind
        if kind == KIND_UNKNOWN:
            return "unknown", "", "主机指标未采集，无法判定"
        if kind == "ok":
            return "ok", kind, ""
        return "fail", kind, ""

    def _map_k8s(self, asset_key: str) -> tuple[str, str, str]:
        if asset_key not in self.k8s_hits:
            return "unknown", "", "本轮无该集群巡检结果"
        verdict, _severity = derive_status(
            self.k8s_hits[asset_key], fail_keys=self._fail_keys(asset_key),
        )
        return ("fail", verdict, "") if verdict == "fail" else ("ok", verdict, "")

    def _map_two_state(self, verdict: str | None, missing_note: str) -> tuple[str, str, str]:
        if verdict is None:
            return "unknown", "", missing_note
        return _from_verdict(verdict)


def _from_verdict(verdict: str) -> tuple[str, str, str]:
    """既有两态结论（ok/fail）→ 健康状态；空结论不冒充 ok。"""
    if verdict == "ok":
        return "ok", verdict, ""
    if verdict == "fail":
        return "fail", verdict, ""
    return "unknown", "", "巡检结论为空，无法判定"


def _resolve_name(conn: sqlite3.Connection, project_id: str, asset_type: str, asset_key: str) -> str:
    """按 `cmdb_ledger.ASSET_SOURCES` 注册表现算目标名（台账不存名称）。

    名称解析与用户可见范围无关（读的是巡检配置源表），用 ``all_scope``。"""
    for source in cmdb_ledger.ASSET_SOURCES:
        if source.type_code != asset_type:
            continue
        for row in source.list_fn(all_scope(), conn, project_id):
            if source.key_fn(row) == asset_key:
                return source.name_fn(row)
        return ""
    return ""


def sync_for_deploy_run(scope: Scope, run_id: int, conn: sqlite3.Connection) -> int:
    """页面读取时惰性同步：按健康行已关联轮次读既有结论写回。

    幂等：已 ``ok``/``fail`` 的行不再覆盖；同一轮重复同步结果不变。
    返回本次写回的行数（0 = 没有待同步的行）。
    """
    project_id = _run_project(conn, run_id)
    if project_id is None:
        return 0
    scope.require(project_id)
    health = deploy_runs.list_health(scope, conn, project_id, run_id)
    pending_rows = [
        row for row in health
        if row["inspection_run_id"] is not None and row["status"] in ("pending", "unknown")
    ]
    if not pending_rows:
        return 0

    rounds: dict[int, _RoundContext] = {}
    updates: list[dict] = []
    for row in pending_rows:
        inspection_run_id = int(row["inspection_run_id"])
        context = rounds.get(inspection_run_id)
        if context is None:
            run_row = conn.execute(
                "SELECT * FROM inspection_run WHERE id = ?", (inspection_run_id,),
            ).fetchone()
            if run_row is None:
                updates.append(_row_update(row, "unknown", "", None, "巡检轮次已不存在"))
                continue
            if run_row["status"] == _INSPECT_RUNNING:
                # 轮次还在跑：保持 pending，等下次读取再同步。
                updates.append(_row_update(row, "pending", "", None, "巡检进行中"))
                continue
            if run_row["status"] == _INSPECT_SKIPPED:
                updates.append(_row_update(row, "unknown", "", None, "巡检轮次未执行（被跳过）"))
                continue
            if run_row["status"] in _INSPECT_FAILED:
                updates.append(_row_update(row, "unknown", "", None, "巡检轮次未正常完成，无法判定"))
                continue
            context = _RoundContext(conn, project_id, inspection_run_id, run_row)
            rounds[inspection_run_id] = context
        status, verdict, note = context.map_row(row["asset_type"], row["asset_key"])
        updates.append(_row_update(row, status, verdict, context.checked_at, note))
    with db.transaction(conn):
        return deploy_runs.apply_health_sync_in_tx(scope, conn, project_id, run_id, updates)


def _row_update(row, status: str, verdict: str, checked_at: str | None, note: str) -> dict:
    return {
        "asset_type": row["asset_type"], "asset_key": row["asset_key"],
        "status": status, "verdict": verdict, "checked_at": checked_at, "note": note,
    }


__all__ = [
    "register_after_run",
    "trigger_inspection",
    "sync_for_deploy_run",
    "MSG_HEALTH_DISABLED",
    "MSG_NO_TARGETS",
    "MSG_ALREADY_RESOLVED",
    "MSG_INITIATOR_GONE",
    "MSG_INSPECTOR_BUSY",
    "MSG_INTERRUPTED",
]
