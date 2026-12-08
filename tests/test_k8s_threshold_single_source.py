# tests/test_k8s_threshold_single_source.py
"""单一字面量来源扫描守卫（管理员 B9 裁决：基线白名单式，首跑不得因存量变红）。

**守的是什么**：同一个 `k8s_*` / `flink_*` 指标的**默认告警阈值表**
（`{metric: {"warning"|"critical": 数字}}` 形态）在全仓生产源码里只允许有一处字面量
来源——各判定层模块（`k8s_verdict.py` / `flink_verdict.py`）。`dao/alert_rules.py`
的登记必须是**派生**（`dict(_…_THRESHOLDS[...])` 是 Call 不是 Dict），否则"同一数字
写两遍"的漂移通道就开了（D-3 裁决的机制化，反向加强版）。

**为什么不是宽松的行级 metric+数字扫描**：那会把两类**合法**形态误判成重复——
`METRIC_MAX_THRESHOLDS` 的第二张登记表（值域上限，设计上就住在 alert_rules，且
`k8s_node_pods_pct` 的上限恰好等于 critical 默认 100），以及 tests 里作为断言基线
的夹具字面量。默认阈值的"唯一来源"用 AST 的**表形态**判定才语义精确。

**基线白名单机制**（B9 原话的三点落地）：
1. 只允许列**已确认的存量**重复项（当前扫描结果：Flink 在表形态语义下本就干净，
   基线为空）；
2. 基线外不得新增——任何新重复直接红；
3. 基线条目数是**可观测项**（钉死等值断言），后续清理发生时这里必须同步变小，
   白名单不许变成永久藏污处。
基线**必须**保持为空来钉住"没有新增"。曾挂在 seq=118 下的两件事：
`read_run_report()` 缺 `flink_report` / `rocketmq_report` 的重建缺陷已于 2026-11-11
修复（`executor._*_report_payload_from_run` 按 run_id 现取）；Flink 字面量清理仍待做。

**本守卫已知不覆盖的逃逸面（管理员 seq=160 要求明写，别让人以为它拦一切）**：
* 元组/列表形态的阈值表（`{"k8s_x": (85.0, 100.0)}`）；
* 模块常量间接引用（`MEM_W = 85.0` 后在表里用变量）；
* level 键改拼写（`{"warn": …}`）——那已经不是本表形态，但也躲过扫描；
* 运行时动态拼 key。
它是**回归网**（挡住"顺手复制一份表"这一类最常见漂移），不是形式化证明；
判定正确性靠 `test_k8s_verdict_contract.py` / `test_k8s_verdict_rules.py` 的用例。
"""

from __future__ import annotations

import ast
import pathlib
import shutil
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCAN_DIRS = ("iims_server",)
PREFIXES = ("k8s_", "flink_", "rocketmq_")
LEVELS = ("warning", "critical")

#: 已确认的存量重复基线，元素 = `"<指标名>"`。只允许 flink_ 前缀（K8s 是本期新代码，
#: 零容忍）；清理完成后条目必须同步删除（见模块说明第 3 点）。
KNOWN_DUPLICATE_BASELINE: frozenset[str] = frozenset()

#: 每个前缀唯一的合法字面量来源文件（相对仓库根的 POSIX 路径）。
CANONICAL_SOURCE = {
    "k8s_": "iims_server/k8s_verdict.py",
    "flink_": "iims_server/flink_verdict.py",
    "rocketmq_": "iims_server/rocketmq_verdict.py",
}


def _iter_source_files():
    for base in SCAN_DIRS:
        for path in (REPO_ROOT / base).rglob("*.py"):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if "/.venv" not in rel and "site-packages" not in rel:
                yield rel, path


def _threshold_table_entries(tree: ast.Module):
    """AST 里所有 `{metric: {"warning"|"critical": 数字}}` 形态的**字面量**条目。

    `dict(_X[...])` 这类派生写法是 `ast.Call`，天然不会被算成字面量来源。
    """
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values):
            if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                continue
            metric = key.value
            if not metric.startswith(PREFIXES) or not isinstance(value, ast.Dict):
                continue
            level_numbers = [
                lk.value for lk, lv in zip(value.keys, value.values)
                if isinstance(lk, ast.Constant) and lk.value in LEVELS
                and isinstance(lv, ast.Constant) and isinstance(lv.value, (int, float))
                and not isinstance(lv.value, bool)
            ]
            if level_numbers:
                yield metric


def _scan() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for rel, path in _iter_source_files():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:          # 非本守卫关心的语法问题：跳过而不是炸守卫
            continue
        for metric in _threshold_table_entries(tree):
            found.setdefault(metric, set()).add(rel)
    return found


def test_every_managed_metric_has_exactly_one_literal_source():
    found = _scan()
    assert found, "扫描器一个受管指标都没抓到——是守卫坏了，不是代码好了"
    for metric, files in sorted(found.items()):
        assert len(files) == 1, (
            f"{metric} 的默认阈值字面量出现在 {sorted(files)} 两处——"
            "第二处必须改成派生登记（dict(_…_THRESHOLDS[...])）"
        )
        canonical = CANONICAL_SOURCE[metric[: metric.index("_") + 1]]
        assert files == {canonical}, (
            f"{metric} 的字面量来源应在 {canonical}，实际在 {sorted(files)}"
        )


def test_baseline_whitelist_only_hides_flink_legacy_and_is_observable():
    found = _scan()
    duplicates = {metric for metric, files in found.items() if len(files) > 1}
    new_violations = duplicates - KNOWN_DUPLICATE_BASELINE
    assert not new_violations, f"基线外新增重复字面量来源：{sorted(new_violations)}"
    for metric in KNOWN_DUPLICATE_BASELINE:
        assert metric.startswith("flink_"), f"基线只允许 Flink 存量项：{metric}"
    # 可观测项：基线大小变了（无论增减）都必须被看见。当前 Flink 在表形态语义下
    # 本就干净（测试工程师宽松行扫描报的"重复"是 max 上限表与 tests 夹具字面量，
    # 不是默认阈值重写），所以基线为空；哪天有人复刻默认值，前一条断言先红。
    assert len(KNOWN_DUPLICATE_BASELINE) == 0, (
        "基线内容与本用例断言不符：新增要按 B9 流程审批，清理掉要同步删条目"
    )


def test_scanner_itself_detects_a_duplicate_table(tmp_path, monkeypatch):
    """守卫必须**有牙**（B9 附加条件 1）：喂一张合成重复表，扫描器必须点名。

    探针写在 tmp_path 副本里，不碰源码树——否则探针本身污染工作区。
    这防的是守卫自身因表形态判断被重构而静默失效（扫描器哑掉比基线红更危险）。
    """
    pkg = tmp_path / "iims_server"
    pkg.mkdir(parents=True)
    (pkg / "core").mkdir()
    shutil.copy(REPO_ROOT / "iims_server" / "k8s_verdict.py", pkg / "k8s_verdict.py")
    (pkg / "core" / "dup_probe.py").write_text(
        'X = {"k8s_node_pods_pct": {"warning": 90.0, "critical": 100.0}}\n', encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "REPO_ROOT", tmp_path)
    found = _scan()
    assert len(found["k8s_node_pods_pct"]) == 2, "扫描器对重复表哑掉了——守卫本身坏了"


def test_alert_rules_defaults_are_derived_not_recopied():
    """`dao/alert_rules.DEFAULT_THRESHOLDS` 的受管前缀条目必须与判定层等值。"""
    from iims_server import flink_verdict, k8s_verdict, rocketmq_verdict
    from iims_server.dao import alert_rules

    for metric, levels in alert_rules.DEFAULT_THRESHOLDS.items():
        if metric.startswith("k8s_"):
            source = k8s_verdict.DEFAULT_K8S_THRESHOLDS
        elif metric.startswith("flink_"):
            source = flink_verdict.DEFAULT_FLINK_THRESHOLDS
        elif metric.startswith("rocketmq_"):
            source = rocketmq_verdict.DEFAULT_ROCKETMQ_THRESHOLDS
        else:
            continue
        src_key = "flink_backpressure" if metric == "flink_backpressure_ms_per_sec" else metric
        assert levels == source[src_key], f"{metric} 登记值与判定层唯一来源不一致"


def test_alert_rules_max_thresholds_registered_for_every_managed_metric():
    """每个受管告警指标都要显式登记值域（8.4 适配踩过"默认 100 卡死合法档位"）。"""
    from iims_server.dao import alert_rules

    for metric in alert_rules.DEFAULT_THRESHOLDS:
        if metric.startswith(("k8s_", "flink_")):
            upper = alert_rules.max_threshold(metric)
            for threshold in alert_rules.DEFAULT_THRESHOLDS[metric].values():
                assert 0 <= threshold <= upper, f"{metric} 默认值 {threshold} 超出值域 {upper}"
    # 整字典等值断言（测试 D25 的一般化，管理员 seq=371 裁决）：逐键 spot assert 这个
    # **形态本身就是漏钉的成因**——清单可以静默少一员，上面的循环也只核"默认值落在
    # 登记区间内"，管不住登记值本身。期望表逐键写出 K8s 7 键 + db_replication_lag +
    # slow_sql_count + Flink 5 键 + RocketMQ 5 键，与被测字典 `==`：少键、多键、改值，
    # 全都当场红。
    # **值域按语义分组、不按名字里的 `pct` 分组**（测试 D25 的出处）：
    # - 超配率/工作空间汇总（承诺量可 > 可分配量，实测 202%/217–242%）→ 1000；
    # - 用量百分比（容器组占比、卷水位天然 ≤100）→ 100——虽然同叫 `_pct`，语义相反；
    # - 计数型（24h 重启窗口增量）→ 10000；
    # - 秒数指标（同 db_replication_lag 先例放宽到一天）→ 86400；
    # - binlog 剩余天数 → 30；ms/s 比率 → 1000。
    assert alert_rules.METRIC_MAX_THRESHOLDS == {
        "db_replication_lag": 86400.0,
        "slow_sql_count": 100.0,
        # 慢 SQL 三维（2026-12-08 方案 C）：严重度是**毫秒**档位，上限 1 小时
        # ——不许吃默认 100（5s 红档都存不进去）；突增是计数档，与条数同上限。
        "slow_sql_max_ms": 3600000.0,
        "slow_sql_spike_digests": 100.0,
        # 速率是「次/小时」，上限同样按 1000 次/秒的天花板给。
        "slow_sql_exec_per_hour": 3600000.0,
        "flink_lag_seconds": 86400.0,
        "flink_binlog_days_left": 30.0,
        "flink_backpressure_ms_per_sec": 1000.0,
        "flink_gc_time_ms_per_sec": 1000.0,
        "flink_shared_storage_used_pct": 100.0,
        "k8s_node_limits_mem_pct": 1000.0,
        "k8s_node_limits_cpu_pct": 1000.0,
        "k8s_workspace_limits_pct": 1000.0,
        "k8s_node_pods_pct": 100.0,
        "k8s_pvc_used_pct": 100.0,
        "k8s_container_restarts_24h": 10000.0,
        "k8s_pending_seconds": 86400.0,
        # RocketMQ 集群（2026-11-09 设计 §4.1 / §6）：次数 / 事件数 / 个数，
        # 单位各异逐项登记，不许吃默认 100。与 alert_rules 的登记表 == 对齐。
        # （pv_partition_used_pct / broker_heap_ratio 是 warning_only，不进告警侧，
        # 也就没有值域登记——见 alert_engine._ROCKETMQ_METRIC_SOURCES 的注释。）
        "rocketmq_pod_restarts_delta": 100.0,
        "rocketmq_warning_events_1h": 1000.0,
        "rocketmq_nodeport_unreachable": 10.0,
        # HTTPS 证书剩余天数（2026-11-13 证书告警设计）：天数档位，上限 10 年
        # ——不许吃默认 100（flink_binlog_days_left 同款理由）。
        "cert_days_left": 3650.0,
    }, "值域登记表漂移：新增/删除/改值都必须是有意识的同步（测试 TH-04/05 的另一面）"


def test_every_managed_metric_has_a_registered_value_range():
    """`TC-TH-07` 键集包含守卫（管理员 seq=387 裁）：**必须 ⊆，不许写成两集合 `==`**。

    实测：登记表比受管键集多出**唯一一键 `db_replication_lag`**（它的默认值不靠前缀
    派生登记）——写 `==` 上线当天就红，且红的是正确行为。

    本文件三条守卫各管一头，**谁都不许并进谁**（测试 seq=385 红线）：
    - 区间循环核「默认值落在登记区间内」；
    - 整字典等值核「登记表自身有没有被改」；
    - 本条 ⊆ 核「**谁该进表却没进**」。
    本条防的精确场景：将来新加一个**超配语义**指标（承诺量可 > 可分配量、合法档位
    >100），但其默认档位 ≤100——前两条都不会红（登记表没被改、默认值也没越界），
    它会**静默继承兜底 100.0**，用户在规则页填 150 被拒且没有任何测试变红。
    这正是 8.4 适配「默认 100 卡死合法档位」那族后门的重演路径。
    """
    from iims_server.dao import alert_rules

    managed = {m for m in alert_rules.DEFAULT_THRESHOLDS if m.startswith(PREFIXES)}
    assert managed, "受管键集为空——是前缀常量或登记表坏了，不是代码好了"
    missing = managed - set(alert_rules.METRIC_MAX_THRESHOLDS)
    assert not missing, (
        f"受管指标未登记值域、将静默吃兜底上限 100.0：{sorted(missing)}"
        "（超配/秒数/计数语义的合法档位会被规则页静默挡掉）"
    )


def test_workspace_limits_has_no_warning_level():
    """产品定稿"只设红线"：warning 档一旦被人'顺手补上'，展示与告警就会分叉。"""
    from iims_server.k8s_verdict import DEFAULT_K8S_THRESHOLDS

    assert "warning" not in DEFAULT_K8S_THRESHOLDS["k8s_workspace_limits_pct"]


@pytest.mark.parametrize("metric", ["k8s_node_limits_mem_pct", "k8s_pvc_used_pct"])
def test_k8s_metric_labels_registered(metric):
    from iims_server.dao import alert_rules

    assert metric in alert_rules.METRIC_LABELS
    assert alert_rules.METRIC_LABELS[metric].startswith("K8s")
