# iims_server/collector/flink_collector.py
"""Flink CDC 链路的**纯采集层**：REST + 源库 binlog 四连查 → `FlinkRaw`（裸指标，无结论）。

分层边界（与 `host_collect` / `flink_collect` 的分工一致）：

- 本模块**只采集**：不碰 SQLite、不解密凭据、不做判定（判定在 `flink_verdict`，
  编排在 `flink_collect`）。产出 `flink_verdict.FlinkRaw`，方向只能是
  collector → verdict，绝不反过来 import。
- **测试不连真集群**：`_client_factory` / `_sql` / `_sleep` / `_quorum` 是全部注入点
  （AGENTS.md §2 第 2 条）；本模块只 import 标准库 + `requests`（经 `flink_client`）。

**硬规则（方案 §5.1 / §5.0 实测，违反就是假绿）**：

1. **指标预热**：所有 ``…/metrics`` 端点走 Web 端异步缓存，首读可能是**任意旧的值**
   （FLINK-32173：实测拿到过作业取消之前的 ``numRunningJobs=2``）或空数组。因此
   状态与计数类事实只认 ``/overview`` / ``/jobs/overview`` / ``/jobs/{jid}``；
   指标端点先打一遍**丢弃**，等 `METRICS_WARMUP_WAIT_SECONDS`（12 s）后再正式读；
   正式读仍空/缺 key → 该项「不可得」，记 messages，**绝不按 0 判绿**。
2. **多地址全探**：``rest_urls`` 逗号分隔（现场两台 JM，返回同一份集群视图）——
   数据取第一个成功地址，但**每个地址都要探**：一台不通 = HA 冗余已失
   （``jm_unreachable_count``，红色预警）；全部不通 = 集群不可达
   （``cluster_unreachable``，``fail``）。不是"第一个通了就不管另一个"。
3. **算子名只按「前缀 + 关键字」匹配**（pipeline 形态拓扑由框架生成、不能自定义 uid）：
   source 名含 ``Source``、sink 名含 ``Sink``。匹配不到**不判红**，记 messages
   「未找到 source 算子，延迟指标不可得」。现场算子名常量表待 P0 对着运行中作业实测
   （§12.3 第 2 项），本模块不硬编码具体名字。
4. **多子任务取最大值**（最慢的那条决定链路时效），并行度 > 1 时在 messages 注明。
5. **只发 GET**：`FlinkRestClient` 只暴露 ``get()``；本模块不出现任何写动词
   （`test_flink_client_readonly.py` 扫描钉住）。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..flink_verdict import FlinkRaw
from .flink_client import FlinkRestClient, FlinkUnreachableError, METRICS_WARMUP_WAIT_SECONDS
from .zk_collector import ZkQuorumResult, check_quorum

__all__ = [
    "FlinkCredentials",
    "FlinkRaw",
    "check_link",
    "DEFAULT_TM_BASELINE",
    "DEFAULT_SLOT_BASELINE",
    "BINLOG_PURGED_MARK",
]

#: 现场基线（方案 §5.0 / §6.2）：2 TM / 12 slot。低于基线判红；满载不是故障。
DEFAULT_TM_BASELINE = 2.0
DEFAULT_SLOT_BASELINE = 12.0

#: 位点已被源库清除的根异常标记（Debezium 原文，方案 §4.2 #9；
#: 实现前须按目标版本复核——§12.3 第 3 项）。
BINLOG_PURGED_MARK = "no longer available on the server"


@dataclass(frozen=True)
class FlinkCredentials:
    """反向代理 Basic Auth（可选；现场 REST 无认证，两个空串 = 不带 Authorization）。"""

    auth_user: str = ""
    auth_password: str = ""

    def auth(self) -> tuple[str, str] | None:
        if self.auth_user and self.auth_password:
            return (self.auth_user, self.auth_password)
        return None


# ---------------------------------------------------------------------------
# 小工具：JSON 容错取值（字段名按 1.20 REST 文档写，但取不到一律 None 不抛）
# ---------------------------------------------------------------------------

def _num(value: Any) -> float | None:
    """宽松转 float：字符串数字也收（Flink 的 metrics 端点 value 是字符串）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _first_number(entries: Any, names: tuple[str, ...]) -> tuple[float | None, int]:
    """metrics 端点的 entries（``[{id, value}, …]``）→ 指定指标的**最大值**与子任务数。

    子任务指标的 ``id`` 形状随版本/端点变化（可能是 ``"<metric>"``、
    ``"<metric>.<subtask>"``、``"<vertex>.<subtask>.<metric>"``），匹配按
    「整段相等 / 剥首段纯数字 / 以 metric 名结尾」三种口径都试；
    匹配不到返回 ``(None, 0)``。
    """
    best: float | None = None
    subtasks = 0
    if not isinstance(entries, list):
        return None, 0
    wanted = tuple(name.lower() for name in names)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_id = str(entry.get("id") or "")
        lowered = raw_id.lower()
        head, _, tail = raw_id.partition(".")
        base = tail if head.isdigit() and tail else raw_id
        matched = lowered in wanted or base.lower() in wanted or any(
            lowered.endswith("." + name) for name in wanted
        )
        if not matched:
            continue
        value = _num(entry.get("value"))
        if value is None:
            continue
        subtasks += 1
        if best is None or value > best:
            best = value
    return best, subtasks


def _metric_entries(client: Any, path: str, names: tuple[str, ...]) -> list[dict]:
    """一次 ``metrics?get=`` 调用的原始 entries；失败返回 ``[]``（由调用方记不可得）。"""
    try:
        payload = client.get(path, get=",".join(names))
    except FlinkUnreachableError:
        return []
    return payload if isinstance(payload, list) else []


def _find(needle: str, names: list[str]) -> str | None:
    """算子名「前缀 + 关键字」匹配（§5.1：pipeline 拓扑不能自定义 uid）。"""
    for name in names:
        if needle.lower() in str(name).lower():
            return name
    return None


def _config_pairs(payload: Any) -> dict[str, str]:
    """/jobmanager/config 的 ``[{key, value}]`` → 字典。"""
    pairs: dict[str, str] = {}
    if isinstance(payload, list):
        for entry in payload:
            if isinstance(entry, dict) and entry.get("key"):
                pairs[str(entry["key"])] = str(entry.get("value") or "")
    return pairs


def _restart_policy(
    job_config: Any, jm_pairs: dict[str, str],
) -> tuple[float | None, float | None]:
    """重启策略 → ``(fixed_delay, attempts)``；取不到按现场缺省（verdict 层保守判）。

    预算上限先取作业级 ``/jobs/{jid}/config``（``executionConfig`` 里的 restart-strategy），
    取不到退回集群级 ``/jobmanager/config`` 的
    ``execution.restart-strategy[.fixed-delay.attempts]``（现场显式 fixed-delay / 3）。
    字段的具体形状随版本有差异（P0 实测项），所以整段用容错解析：把可拿到的一切
    序列化成文本，按关键词与数字抽取。
    """
    blob = ""
    if isinstance(job_config, dict):
        blob += str(job_config.get("executionConfig") or "")
        blob += str(job_config.get("execution-config") or "")
    if not blob:
        blob = jm_pairs.get("execution.restart-strategy", "")
    attempts: float | None = None
    match = re.search(r"fixed-delay.attempts[\"':= ]+(\d+)", blob)
    if match is None:
        match = re.search(r"attempts[\"':= ]+(\d+)", blob)
    if match is not None:
        attempts = float(match.group(1))
    jm_attempts = _num(jm_pairs.get("execution.restart-strategy.fixed-delay.attempts"))
    if attempts is None:
        attempts = jm_attempts
    fixed: float | None = None
    if "fixed-delay" in blob or "fixeddelay" in blob.lower() or jm_attempts is not None:
        fixed = 1.0
    elif blob:
        # 有策略文本但不是 fixed-delay（exponential-delay / failure-rate 会回血或按窗口计）
        fixed = 0.0
    elif jm_pairs.get("execution.restart-strategy"):
        fixed = 0.0 if jm_pairs["execution.restart-strategy"] != "fixed-delay" else 1.0
    return fixed, attempts


# ---------------------------------------------------------------------------
# 源端 binlog（§5.2）：版本分派复用 core 的公开解析，不另写一份
# ---------------------------------------------------------------------------

def _variable_value(rows: list[dict]) -> str:
    """``SHOW VARIABLES LIKE …`` 的单行结果 → Value（兼容 dict 的键大小写差异）。"""
    for row in rows:
        for key in ("Value", "value"):
            if key in row and row[key] is not None:
                return str(row[key]).strip()
    return ""


def _binlog_probe(sql: Callable[[str], list[dict]]) -> tuple[dict[str, float], list[str]]:
    """源库四连查 → ``(numeric 键, messages)``；每一步失败只记 messages（单向降级）。

    ``sql`` 由编排层注入（拿已解密口令的 pymysql 连接的 cursor 适配），本模块不碰
    DB 驱动、不持口令。产出：

    - ``log_bin_off``：``log_bin=OFF`` → 1（CDC 前置条件失效，fail 档）；
    - ``binlog_retention_days``：保留窗口（``binlog_expire_logs_seconds`` 8.0+ /
      ``expire_logs_days`` 5.7）；
    - ``binlog_days_left``：**两态余量**（§4.2 #10）在调用方合并——这里只交窗口。
    """
    numeric: dict[str, float] = {}
    messages: list[str] = []

    rows = _sql_rows(sql, "SELECT VERSION() AS v", messages, "源库版本")
    version = str(rows[0].get("v") or rows[0].get("VERSION()") or "") if rows else ""
    from iims_server.core.db_checkers import mysql_version_numbers

    numbers = mysql_version_numbers(version)
    if numbers is None:
        messages.append(f"源库版本解析失败（VERSION()={version!r}），保留窗口按 8.0+ 口径查")

    log_bin_rows = _sql_rows(
        sql, "SHOW VARIABLES LIKE 'log_bin'", messages, "log_bin 开关",
    )
    value = _variable_value(log_bin_rows)
    if value == "OFF":
        numeric["log_bin_off"] = 1.0
    elif log_bin_rows and value != "ON":
        # 有行但取值既不是 ON 也不是 OFF：如实按"未确认开启"处理并出声。
        # 查询失败/无行**不落 flag**（拿不到 ≠ log_bin=OFF，误判会把健康链路送进 fail）。
        messages.append(f"log_bin 取值异常（{value!r}），按未确认开启处理")
        numeric["log_bin_off"] = 1.0

    retention: float | None = None
    seconds = _num(_variable_value(_sql_rows(
        sql, "SHOW VARIABLES LIKE 'binlog_expire_logs_seconds'", messages, "binlog 保留秒数",
    )))
    if seconds is not None and seconds > 0:
        retention = seconds / 86400.0
    else:
        days = _num(_variable_value(_sql_rows(
            sql, "SHOW VARIABLES LIKE 'expire_logs_days'", messages, "binlog 保留天数",
        )))
        if days is not None and days > 0:
            retention = days
    if retention is None:
        messages.append("binlog 保留参数取不到（两个变量都没有），位点余量不可估算")
    else:
        numeric["binlog_retention_days"] = retention

    # 位点探测语句只验「能不能拿到」（§5.2：SHOW BINARY LOGS 没有时间戳，做不了保留窗口；
    # 位点丢失的事后判定走作业根异常 #9）。8.4 移除了 SHOW MASTER STATUS。
    if numbers is not None and numbers >= (8, 4):
        _sql_rows(sql, "SHOW BINARY LOG STATUS", messages, "binlog 位点（新语句）")
    else:
        _sql_rows(sql, "SHOW MASTER STATUS", messages, "binlog 位点（旧语句）")
    return numeric, messages


def _sql_rows(
    sql: Callable[[str], list[dict]], statement: str, messages: list[str], label: str,
) -> list[dict]:
    """跑一条只读语句；失败记 messages 返回 ``[]``（拿不到 ≠ 正常，但也不冒充 0）。"""
    try:
        rows = sql(statement)
        return rows if isinstance(rows, list) else []
    except Exception as exc:  # noqa: BLE001 —— 单向降级：binlog 检查失败不拖垮整条链路
        messages.append(f"{label}查询失败：{exc.__class__.__name__}")
        return []


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def check_link(
    link,
    *,
    creds: FlinkCredentials | None = None,
    _client_factory: Callable[[str], Any] | None = None,
    _sql: Callable[[str], list[dict]] | None = None,
    _sleep: Callable[[float], None] = time.sleep,
    _quorum: Callable[[list[str]], ZkQuorumResult] | None = None,
    _now: Callable[[], float] = time.time,
) -> FlinkRaw:
    """采集一条链路；返回 `FlinkRaw`（裸指标 + 中文展示行 + messages + flags）。

    Args:
        link: `dao.flink_links.FlinkLink`（鸭子类型：只需 name/rest_urls/job_name/
            zk_endpoints/schema_change_behavior 等属性）。
        creds: 反向代理 Basic Auth（可选）。
        _client_factory: ``base_url → 客户端``（默认 `FlinkRestClient`；测试注入假客户端）。
        _sql: 只读 SQL 适配 ``statement → [row dicts]``（源库 binlog 检查；``None`` =
            未关联源库，记 messages 不冒充健康）。
        _sleep: 预热等待（测试注入 ``lambda _s: None`` 免等 12 s）。
        _quorum: ZK quorum 探测（默认 `zk_collector.check_quorum`；测试注入假结果）。
        _now: 当前时刻（binlog 停止态余量用，测试要确定性）。
    """
    started = time.monotonic()
    client_factory = _client_factory or (
        lambda base: FlinkRestClient(base, auth=(creds or FlinkCredentials()).auth())
    )
    numeric: dict[str, float] = {}
    metrics: dict[str, str] = {}
    messages: list[str] = []
    flags: set[str] = set()

    rest_urls = [u for u in link.rest_url_list()] if hasattr(link, "rest_url_list") else []
    # ---- 1) 集群可达性（#21）：每个地址都探 -------------------------------
    overview: dict | None = None
    reachable, unreachable = [], []
    for base in rest_urls:
        client = client_factory(base)
        try:
            payload = client.get("/overview")
            overview = payload if isinstance(payload, dict) else overview
            reachable.append((base, client))
        except FlinkUnreachableError as exc:
            unreachable.append((base, str(exc)))

    jm_total = len(rest_urls)
    jm_ok = len(reachable)
    if jm_total and jm_ok == 0:
        numeric["cluster_unreachable"] = 1.0
        for base, reason in unreachable:
            messages.append(f"Flink REST {base} 不可达：{reason}")
        messages.append(
            "Flink 集群全部不可达（JM 可能已宕或正在切主）：先查 ZK quorum 再查 Flink 侧"
            "（方案 §9.3 决策树）"
        )
        # 连不上就没有状态可看：mandatory 缺 key 的 warn 由 verdict 层给；这里直接收束。
        return _finish(link, numeric, metrics, messages, flags, started, quorum=_run_quorum(link, _quorum))

    if jm_total > 1 and unreachable:
        numeric["jm_unreachable_count"] = float(len(unreachable))
        for base, reason in unreachable:
            messages.append(f"Flink REST {base} 不可达（HA 已失去冗余）：{reason}")
    numeric["jm_total"] = float(jm_total)
    numeric["jm_reachable"] = float(jm_ok)

    client = reachable[0][1]

    # ---- 2) 集群基线（#21）：TM 数与 slot 总数 ----------------------------
    if overview is not None:
        tm_count = _num(overview.get("taskmanagers"))
        slots_total = _num(overview.get("slots-total"))
        slots_available = _num(overview.get("slots-available"))
        if tm_count is not None:
            numeric["tm_count"] = tm_count
            if tm_count < DEFAULT_TM_BASELINE:
                numeric["tm_below_baseline"] = 1.0
        if slots_total is not None:
            numeric["slots_total"] = slots_total
            if slots_available is not None:
                numeric["slots_used"] = slots_total - slots_available
                metrics["slot（已用/总）"] = f"{slots_total - slots_available:g}/{slots_total:g}"
            if slots_total < DEFAULT_SLOT_BASELINE:
                numeric["slot_below_baseline"] = 1.0
    else:
        messages.append("/overview 拿不到，TM 与 slot 基线未判定")

    # ---- 3) 作业定位（按 job_name；session cluster 多作业共存） -----------
    job_name = (getattr(link, "job_name", "") or "").strip() or link.name
    jobs_overview = _safe_get(client, "/jobs/overview", messages)
    jobs = (jobs_overview or {}).get("jobs") if isinstance(jobs_overview, dict) else None
    candidates = [
        job for job in (jobs or [])
        if isinstance(job, dict) and str(job.get("name") or "").strip() == job_name
    ]
    if not candidates:
        numeric["job_running"] = 0.0
        metrics["作业状态"] = "未找到"
        messages.append(
            f"集群上找不到名为 {job_name!r} 的作业（可能已被删除、改名或尚未提交）："
            "链路失联按 fail 处理，请先在 Flink Web UI 确认作业名"
        )
        return _finish(link, numeric, metrics, messages, flags, started,
                       quorum=_run_quorum(link, _quorum))
    if len(candidates) > 1:
        messages.append(
            f"存在 {len(candidates)} 个同名作业（历史残留？），取 start-time 最新的一条并在本轮使用"
        )
    candidates.sort(key=lambda job: _num(job.get("start-time")) or 0.0, reverse=True)
    job = candidates[0]
    jid = str(job.get("jid") or "")

    state = str(job.get("state") or "")
    tasks = job.get("tasks") if isinstance(job.get("tasks"), dict) else {}
    running_tasks = _num(tasks.get("running"))
    total_tasks = _num(tasks.get("total"))
    numeric["job_running"] = 1.0 if state == "RUNNING" else 0.0
    metrics["作业状态"] = state or "未知"
    if state == "RESTARTING":
        flags.add("restarting")
    if running_tasks is not None and total_tasks is not None and total_tasks > 0:
        numeric["tasks_missing"] = 1.0 if running_tasks < total_tasks else 0.0

    # ---- 4) 重启策略（#3 的预算上限） -------------------------------------
    job_config = _safe_get(client, f"/jobs/{jid}/config", messages, label="作业配置")
    jm_pairs = _config_pairs(_safe_get(client, "/jobmanager/config", messages, label="集群配置"))
    fixed, attempts = _restart_policy(job_config, jm_pairs)
    if fixed is not None:
        numeric["restart_policy_fixed_delay"] = fixed
    if attempts is not None:
        numeric["restart_attempts"] = attempts

    # ---- 5) checkpoint（#14/#15/#25） -------------------------------------
    chk_config = _safe_get(
        client, f"/jobs/{jid}/checkpoints/config", messages, label="checkpoint 配置",
    )
    if isinstance(chk_config, dict):
        tolerable = _num(chk_config.get("tolerable_failed_checkpoints"))
        if tolerable is not None:
            numeric["checkpoint_tolerable_failed"] = tolerable
        timeout_ms = _num(chk_config.get("checkpoint_timeout")) or _num(chk_config.get("timeout"))
        interval_ms = _num(chk_config.get("checkpoint_interval")) or _num(chk_config.get("interval"))
        externalization = chk_config.get("externalization")
        if isinstance(externalization, dict) and externalization.get("enabled") is False:
            numeric["externalized_checkpoints_disabled"] = 1.0
        # 比对窗口的下限素材（§5.3）：P2 一致性抽检才消费，先放进 numeric 备用
        if interval_ms is not None:
            numeric["checkpoint_interval_ms"] = interval_ms
        if timeout_ms is not None:
            numeric["checkpoint_timeout_ms"] = timeout_ms

    checkpoints = _safe_get(client, f"/jobs/{jid}/checkpoints", messages, label="checkpoint 历史")
    latest_completed_ms: float | None = None
    if isinstance(checkpoints, dict):
        history = checkpoints.get("history")
        if isinstance(history, list):
            terminal = [
                entry for entry in history
                if str(entry.get("status") or "").upper() in ("COMPLETED", "FAILED")
            ][-10:]
            failed = sum(
                1 for entry in terminal if str(entry.get("status") or "").upper() == "FAILED"
            )
            numeric["checkpoint_failed_recent"] = float(failed)
            metrics["Checkpoint（近10次终态）"] = f"{len(terminal) - failed}/{len(terminal)} 成功"
            # IN_PROGRESS 不进分母，但要让报告知道它存在（§6.1 误报抑制）
            if any(str(entry.get("status") or "").upper() == "IN_PROGRESS" for entry in history):
                flags.add("checkpoint_in_progress")
            durations = [
                _num(entry.get("end_to_end_duration")) or 0.0
                for entry in terminal if str(entry.get("status") or "").upper() == "COMPLETED"
            ]
            timeout_ms = numeric.get("checkpoint_timeout_ms")
            if durations and timeout_ms:
                worst = max(durations)
                numeric["checkpoint_duration_ms"] = worst
                numeric["checkpoint_duration_ratio"] = worst / timeout_ms
            for entry in reversed(history):
                if str(entry.get("status") or "").upper() == "COMPLETED":
                    stamp = _num(entry.get("end_time")) or _num(entry.get("start_time"))
                    if stamp is not None:
                        latest_completed_ms = stamp
                        break
    counts = checkpoints.get("counts") if isinstance(checkpoints, dict) else None
    if isinstance(counts, dict):
        # counts 是累计值：只做展示，不参与判级（§4.2 #14）
        metrics["Checkpoint 累计"] = (
            f"完成 {_num(counts.get('completed')) or 0:g} · 失败 {_num(counts.get('failed')) or 0:g}"
        )

    # ---- 6) 指标预热：所有 metrics 端点先打一遍丢弃（§5.1 硬规则） --------
    tm_payload = _safe_get(client, "/taskmanagers", messages, label="taskmanagers")
    tm_ids = [
        str(entry.get("id") or "")
        for entry in (tm_payload or [])
        if isinstance(entry, dict) and entry.get("id")
    ]
    metric_reads: list[tuple[Any, str, tuple[str, ...]]] = []
    job_metrics_path = f"/jobs/{jid}/metrics"
    job_metric_names = ("numRestarts",)
    metric_reads.append((client, job_metrics_path, job_metric_names))
    job_detail = _safe_get(client, f"/jobs/{jid}", messages, label="作业详情")
    vertices = (job_detail or {}).get("vertices") if isinstance(job_detail, dict) else None
    vertex_paths: list[str] = []
    source_vertex = sink_vertex = None
    if isinstance(vertices, list):
        names = [str(vertex.get("name") or "") for vertex in vertices]
        source_vertex = _find("source", names)
        sink_vertex = _find("sink", names)
        for vertex in vertices:
            vid = vertex.get("id")
            if vid:
                vertex_paths.append(f"/jobs/{jid}/vertices/{vid}/metrics")
        if source_vertex is not None:
            metric_reads.append((client, vertex_paths[names.index(source_vertex)], (
                "currentFetchEventTimeLag", "currentEmitEventTimeLag", "isSnapshotting",
                "numSnapshotSplitsFinished", "numSnapshotSplitsRemaining",
                "numRecordsInErrors", "numRecordsInPerSecond",
            )))
        else:
            messages.append("未找到 source 算子，延迟/全量进度指标不可得（算子名匹配失败不判红）")
        if sink_vertex is not None:
            metric_reads.append((client, vertex_paths[names.index(sink_vertex)], (
                "numRecordsOutPerSecond",
            )))
        for vertex_path in vertex_paths:
            metric_reads.append((client, vertex_path, ("backPressuredTimeMsPerSecond",)))
    for tm_id in tm_ids:
        metric_reads.append((client, f"/taskmanagers/{tm_id}/metrics", (
            "Status.JVM.GarbageCollector.G1_Old_Generation.Count",
            "Status.JVM.GarbageCollector.All.TimeMsPerSecond",
        )))

    for entry_client, entry_path, entry_names in metric_reads:
        _metric_entries(entry_client, entry_path, entry_names)  # 预热：丢弃结果
    _sleep(METRICS_WARMUP_WAIT_SECONDS)

    # ---- 7) 正式读指标 -----------------------------------------------------
    restart_entries = _metric_entries(client, job_metrics_path, ("numRestarts",))
    restarts, _ = _first_number(restart_entries, ("numRestarts",))
    if restarts is not None:
        numeric["restarts_total"] = restarts
        metrics["重启次数（作业累计）"] = f"{restarts:g}"
    else:
        messages.append("numRestarts 未采集到（metrics 端点空响应），重启预算无法判定")

    if source_vertex is not None:
        source_path = vertex_paths[names.index(source_vertex)]
        entries = _metric_entries(client, source_path, (
            "currentFetchEventTimeLag", "currentEmitEventTimeLag",
        ))
        fetch, subtasks_a = _first_number(entries, ("currentFetchEventTimeLag",))
        emit, subtasks_b = _first_number(entries, ("currentEmitEventTimeLag",))
        best_ms = fetch if fetch is not None else emit
        parallelism = subtasks_a or subtasks_b
        if best_ms is not None:
            numeric["lag_seconds"] = best_ms / 1000.0
            metrics["消费延迟"] = _fmt_duration(best_ms / 1000.0)
            if parallelism > 1:
                messages.append(
                    f"source 并行度约 {parallelism:g}，延迟取全部子任务的最差值"
                )
        else:
            messages.append("延迟指标不可得（source 算子未返回 lag 类指标）")
        snapshot_entries = _metric_entries(client, source_path, ("isSnapshotting",))
        snapshotting, _ = _first_number(snapshot_entries, ("isSnapshotting",))
        if snapshotting is not None and snapshotting > 0:
            flags.add("snapshot")
            finished_entries = _metric_entries(client, source_path, (
                "numSnapshotSplitsFinished", "numSnapshotSplitsRemaining",
            ))
            finished, _ = _first_number(finished_entries, ("numSnapshotSplitsFinished",))
            remaining, _ = _first_number(finished_entries, ("numSnapshotSplitsRemaining",))
            if finished is not None and remaining is not None and finished + remaining > 0:
                progress = finished / (finished + remaining)
                numeric["snapshot_progress"] = progress
                numeric["snapshot_splits_total"] = finished + remaining
                metrics["全量进度"] = f"{progress * 100:.0f}%（{finished:g}/{finished + remaining:g} 分片）"
            else:
                metrics["全量进度"] = "全量阶段（分片进度不可得）"
        errors, _ = _first_number(
            _metric_entries(client, source_path, ("numRecordsInErrors",)),
            ("numRecordsInErrors",),
        )
        if errors is not None:
            numeric["num_records_in_errors"] = errors
        source_rate, _ = _first_number(
            _metric_entries(client, source_path, ("numRecordsInPerSecond",)),
            ("numRecordsInPerSecond",),
        )
        if source_rate is not None:
            numeric["source_in_per_sec"] = source_rate

    if sink_vertex is not None:
        sink_path = vertex_paths[names.index(sink_vertex)]
        sink_rate, _ = _first_number(
            _metric_entries(client, sink_path, ("numRecordsOutPerSecond",)),
            ("numRecordsOutPerSecond",),
        )
        if sink_rate is not None:
            numeric["sink_out_per_sec"] = sink_rate
        if sink_rate == 0.0 and numeric.get("source_in_per_sec", 0.0) > 0:
            numeric["sink_stalled"] = 1.0

    backpressure: float | None = None
    for vertex_path in vertex_paths:
        value, _ = _first_number(
            _metric_entries(client, vertex_path, ("backPressuredTimeMsPerSecond",)),
            ("backPressuredTimeMsPerSecond",),
        )
        if value is not None and (backpressure is None or value > backpressure):
            backpressure = value
    if backpressure is not None:
        numeric["backpressure_ms_per_sec"] = backpressure
        metrics["反压"] = f"{backpressure:g} ms/s"

    gc_best: float | None = None
    old_gc_best: float | None = None
    for tm_id in tm_ids:
        entries = _metric_entries(client, f"/taskmanagers/{tm_id}/metrics", (
            "Status.JVM.GarbageCollector.G1_Old_Generation.Count",
            "Status.JVM.GarbageCollector.All.TimeMsPerSecond",
        ))
        gc_time, _ = _first_number(entries, ("Status.JVM.GarbageCollector.All.TimeMsPerSecond",))
        old_count, _ = _first_number(
            entries, ("Status.JVM.GarbageCollector.G1_Old_Generation.Count",),
        )
        if gc_time is not None and (gc_best is None or gc_time > gc_best):
            gc_best = gc_time
        if old_count is not None and (old_gc_best is None or old_count > old_gc_best):
            old_gc_best = old_count
    if gc_best is not None:
        numeric["gc_time_ms_per_sec"] = gc_best
        metrics["TM GC 耗时"] = f"{gc_best:g} ms/s"
    if old_gc_best is not None:
        # 增量由编排层用 prior.state 计算（采集层没有上一轮）
        numeric["old_gc_count"] = old_gc_best

    if tm_ids:
        numeric["tm_id_set_hash"] = _stable_hash(tm_ids)

    config = _safe_get(client, "/config", messages, label="集群配置")
    if isinstance(config, dict):
        features = config.get("features")
        if isinstance(features, dict) and features.get("web-submit"):
            numeric["web_submit_enabled"] = 1.0

    # ---- 8) 根异常（#4/#9） -----------------------------------------------
    exceptions = _safe_get(client, f"/jobs/{jid}/exceptions", messages, label="作业异常")
    root = ""
    if isinstance(exceptions, dict):
        root = str(exceptions.get("rootException") or "")
    if not root and isinstance(exceptions, dict):
        entries = exceptions.get("exceptionHistory") or exceptions.get("entries") or []
        if isinstance(entries, list) and entries:
            first = entries[0]
            if isinstance(first, dict):
                root = str(first.get("exceptionMessage") or first.get("message") or "")
    if root:
        if BINLOG_PURGED_MARK in root:
            numeric["binlog_purged"] = 1.0
        metrics["最近根异常"] = root.splitlines()[0][:120]

    # ---- 9) 源端 binlog（§5.2）：未关联源库要出声，不许悄悄消失 ------------
    if _sql is None:
        if not getattr(link, "db_instance_id", ""):
            messages.append(
                "未关联源库（flink_link.db_instance_id 为空），binlog 位点不可校验"
            )
    else:
        binlog_numeric, binlog_messages = _binlog_probe(_sql)
        numeric.update(binlog_numeric)
        messages.extend(binlog_messages)
        retention = numeric.get("binlog_retention_days")
        lag_seconds = numeric.get("lag_seconds")
        if retention is not None:
            if state == "RUNNING" and lag_seconds is not None:
                margin = retention - lag_seconds / 86400.0
            elif latest_completed_ms is not None:
                stopped_for_hours = max(0.0, (_now() - latest_completed_ms / 1000.0) / 3600.0)
                margin = retention - stopped_for_hours / 24.0
            else:
                margin = None
                messages.append(
                    "作业非 RUNNING 且没有已完成的 checkpoint，停止态余量不可估算"
                )
            if margin is not None:
                numeric["binlog_days_left"] = round(margin, 3)
                metrics["Binlog 余量"] = f"{margin:.1f} 天"
        else:
            messages.append("保留窗口取不到，位点余量不可估算")

    # ---- 10) ZK quorum（Z1/Z2） -------------------------------------------
    zk_result = _run_quorum(link, _quorum)
    if zk_result is not None:
        numeric.update(zk_result.numeric)
        if zk_result.summary:
            metrics["ZK quorum"] = zk_result.summary
        messages.extend(zk_result.messages)

    return _finish(link, numeric, metrics, messages, flags, started)


def _run_quorum(link, _quorum) -> ZkQuorumResult | None:
    endpoints = link.zk_endpoint_list() if hasattr(link, "zk_endpoint_list") else []
    if not endpoints:
        return None
    return (_quorum or check_quorum)(endpoints)


def _safe_get(
    client: Any, path: str, messages: list[str], *, label: str = "",
) -> Any:
    """事实类 GET：失败记 messages 返回 ``None``（调用方按缺 key 降级，不冒充 0）。"""
    try:
        return client.get(path)
    except FlinkUnreachableError as exc:
        shown = label or path
        messages.append(f"{shown}不可得：{exc}")
        return None


def _stable_hash(items: list[str]) -> float:
    """字符串集合的**跨进程稳定**哈希（TM id 集合比对；``hash()`` 有随机盐不可用）。

    值域取 md5 前 8 位十六进制 → float，方便直接放进 `FlinkCheck.state`（纯 float 字典）。
    """
    import hashlib

    digest = hashlib.md5("\x1f".join(sorted(items)).encode("utf-8")).hexdigest()
    return float(int(digest[:8], 16))


def _fmt_duration(seconds: float) -> str:
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} h"
    if seconds >= 60:
        return f"{seconds / 60:.1f} min"
    return f"{seconds:.1f} s"


def _finish(
    link, numeric: dict, metrics: dict, messages: list, flags: set, started: float,
    *, quorum: ZkQuorumResult | None = None,
) -> FlinkRaw:
    """收束成 `FlinkRaw`；集群全盲路径也要带上 ZK 结果（quorum 是独立的 fail 项）。"""
    if quorum is not None:
        numeric.update(quorum.numeric)
        if quorum.summary:
            metrics.setdefault("ZK quorum", quorum.summary)
        for message in quorum.messages:
            if message not in messages:
                messages.append(message)
    # schema.change.behavior 是**录入配置**（§4.2 #12b：不解析集群上的 YAML），
    # 两种危险取值在这里翻成事件键，verdict 层按 FAIL_HIT_KEYS / warning 处理。
    behavior = str(getattr(link, "schema_change_behavior", "") or "").strip().lower()
    if behavior == "ignore":
        numeric["schema_change_ignore"] = 1.0
    elif behavior == "exception":
        numeric["schema_change_exception"] = 1.0
    elapsed_ms = (time.monotonic() - started) * 1000.0
    return FlinkRaw(
        link_id=getattr(link, "id", ""),
        numeric=numeric,
        metrics=metrics,
        messages=messages,
        flags=frozenset(flags),
        elapsed_ms=elapsed_ms,
    )
