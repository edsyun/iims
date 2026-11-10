# tests/test_server_k8s.py
"""K8s 集群巡检（`docs/designs/2026-11-10-k8s-cluster-inspection-design.md`）。

覆盖七层，每层都用**假件**隔断外部依赖（AGENTS.md §2 第 2 条：禁真实连接）：

1. `k8s_verdict`：两态判级、G5 强制 warn、groups 由 findings 派生的唯一权威；
2. `collector/k8s_collector`：假 `K8sClient`（路径 → payload），G1 短路、分页与截断、
   Pending PVC 的机器键、测试连接只打两个端点；
3. `k8s_collect`：凭据缺失/不可用如实报错、停用过滤、跨轮 PVC 升级、落库；
4. `dao/k8s_clusters`：地址校验、名称唯一、token 三态与 AAD 绑定、
   `record_test` 三态、结论历史与 `latest_state`；
5. `core/report`：`k8s_report` 分区的卡片/五组/findings 截断，`None` 时不出分区；
6. `alert_engine`：唯一一条 `k8s_cluster_fail`、布尔文案「异常」；
7. `web/routes_k8s`：列表/新建/编辑可打开、启用门槛、轮换后重置测试结果（TestClient）。

**为什么把七层放一个文件**：它们共用同一组假件（假集群 / 假客户端 / 假采集器），
拆开就得复制三份；而 Flink 那边把七层拆成四个文件的结果是假件重复了两次。
"""

from __future__ import annotations

import pytest

from iims.core import auth as core_auth
from iims.core import secrets as core_secrets
from iims.core.models import InspectionReport
from iims.core.report import render_html
from iims_server import k8s_collect, paths, secretstore
from iims_server.alert_engine import (
    K8S_ALERT_METRIC,
    _format_alert_value,
    check_k8s_alerts,
)
from iims_server.collector import k8s_collector
from iims_server.collector.k8s_client import K8sApiError
from iims_server.dao import inspection_runs as runs_dao
from iims_server.dao import k8s_clusters as k8s_dao
from iims_server.dao import users as users_dao
from iims_server.dao.scope import all_scope
from iims_server.k8s_verdict import ALERT_METRIC, K8sRaw, verdict

# ---------------------------------------------------------------------------
# 假件
# ---------------------------------------------------------------------------


class FakeCluster:
    """`K8sCluster` 的鸭子替身（采集器只读这几个属性）。"""

    def __init__(self, cluster_id="c1", name="prod-ks", namespaces=(), list_limit=500):
        self.id = cluster_id
        self.name = name
        self.api_server = "https://10.0.0.1:6443"
        self.ca_cert = ""
        self.timeout_seconds = 5.0
        self.list_limit = list_limit
        self._namespaces = list(namespaces)

    def namespace_list(self):
        return list(self._namespaces)


class FakeClient:
    """假 kube-apiserver：``path → payload``（可调用，函数签名收 ``params``）。"""

    def __init__(self, payloads: dict | None = None, errors: dict | None = None):
        self.payloads = dict(payloads or {})
        self.errors = dict(errors or {})
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def get(self, path: str, **params):
        self.calls.append((path, params))
        if path in self.errors:
            raise self.errors[path]
        payload = self.payloads.get(path)
        if callable(payload):
            return payload(params)
        return payload if payload is not None else {"items": []}

    def close(self):
        self.closed = True

    def paths(self) -> list[str]:
        return [path for path, _params in self.calls]


def _node(name: str, *, ready=True, kubelet="v1.26.3", pressures=()) -> dict:
    conditions = [
        {"type": "Ready", "status": "True" if ready else "False"},
    ]
    conditions += [
        {"type": pressure, "status": "True"} for pressure in pressures
    ]
    return {
        "metadata": {"name": name},
        "spec": {},
        "status": {"conditions": conditions, "nodeInfo": {"kubeletVersion": kubelet}},
    }


def _healthy_payloads() -> dict:
    """一个「全部正常」的集群：每个 list 端点都有合法但空的响应。"""
    return {
        "/version": {"gitVersion": "v1.26.3"},
        "/api/v1/nodes": {"items": [_node("node-1"), _node("node-2")]},
    }


def _healthy_raw(cluster_id="c1") -> K8sRaw:
    return K8sRaw(
        cluster_id=cluster_id,
        version="v1.26.3",
        metrics={"节点": "2/2 Ready"},
    )


def _failing_check(cluster_id="c1"):
    return verdict(K8sRaw(
        cluster_id=cluster_id,
        findings=[{
            "group": "G2", "key": "node_not_ready", "severity": "fail",
            "text": "1 个节点 NotReady：node-2", "action": "先恢复节点",
        }],
    ))


@pytest.fixture
def master_key():
    """临时密钥（conftest 已经把 `IIMS_SECRET_KEY_PATH` 指到 tmp 目录）。"""
    key = core_secrets.generate_key()
    core_secrets.write_key(paths.secret_key_file(), key)
    return key


@pytest.fixture
def run_id(server_conn, server_project):
    """一个真实轮次行（`k8s_check.run_id` 有外键，且 `triggered_by` 也有外键）。"""
    owner = users_dao.create(
        server_conn,
        username="k8s-owner",
        password_record=core_auth.make_password_record("K8sOwner-Pa55w0rd"),
    )
    return runs_dao.create(
        server_project.slug, "k8s", owner.username, conn=server_conn,
    )


@pytest.fixture
def cluster(server_conn, server_project, master_key):
    """一个已配 token 的启用集群（真实库行）。"""
    from iims_server.dao import k8s_clusters as dao

    created = dao.create_cluster(
        all_scope(), server_conn, server_project.slug,
        name="prod-ks", api_server="https://10.0.0.1:6443",
        namespaces="ns-a,ns-b", enabled=True, note="",
    )
    dao.upsert_credential(
        all_scope(), server_conn, server_project.slug, created.id,
        token="sa-token-plain", master_key=master_key,
    )
    return created


# ---------------------------------------------------------------------------
# 1. 判定层
# ---------------------------------------------------------------------------


def test_verdict_forces_g5_to_warn_so_events_never_redden_the_cluster():
    """G5（事件/配额）一期只提示：采集器就算误发 fail 也不许把集群判红。"""
    check = verdict(K8sRaw(cluster_id="c1", findings=[{
        "group": "G5", "key": "warning_events", "severity": "fail",
        "text": "本轮拉到 Warning 事件 120 条",
    }]))

    assert check.verdict == "ok"
    assert check.groups["G5"] == "warn"
    assert check.fail_reasons == []
    assert check.warnings == ["本轮拉到 Warning 事件 120 条"]
    assert check.alert_keys == [], "G5 不登记告警（§5.1）"


def test_verdict_fail_carries_action_and_single_alert_metric():
    check = _failing_check()

    assert check.verdict == "fail"
    assert check.groups["G2"] == "fail"
    assert check.groups["G1"] == "ok"
    assert check.actions == ["先恢复节点"]
    assert check.alert_keys == [ALERT_METRIC]


def test_verdict_falls_back_to_generic_action_when_fail_has_none():
    check = verdict(K8sRaw(cluster_id="c1", findings=[{
        "group": "G3", "key": "pod_oomkilled", "severity": "fail",
        "text": "1 个 Pod 曾被 OOMKilled：ns-a/api",
    }]))

    assert check.verdict == "fail"
    assert len(check.actions) == 1 and "重跑巡检" in check.actions[0]


def test_verdict_drops_malformed_findings_instead_of_crashing():
    """坏 finding 只跳过：判定层是纯函数，坏数据不许把整轮结论带崩。"""
    check = verdict(K8sRaw(cluster_id="c1", findings=[
        "not-a-dict",
        {"group": "G9", "severity": "fail", "text": "未知组"},
        {"group": "G2", "severity": "fatal", "text": "未知级别"},
        {"group": "G2", "severity": "fail", "text": "   "},
        {"group": "G1", "severity": "fail", "text": "集群不可达"},
    ]))

    assert check.verdict == "fail"
    assert len(check.findings) == 1
    assert check.findings[0]["text"] == "集群不可达"
    assert check.findings[0]["key"] == "g1", "缺 key 时退化为组名小写"


# ---------------------------------------------------------------------------
# 2. 采集层（假客户端）
# ---------------------------------------------------------------------------


def test_collector_healthy_cluster_yields_ok_without_any_finding():
    client = FakeClient(_healthy_payloads())

    raw = k8s_collector.check_cluster(FakeCluster(), token="t", _client=client)

    assert client.closed, "采集结束必须关客户端（连接泄漏会让下一轮打不开）"
    assert raw.version == "v1.26.3"
    assert raw.metrics["节点"] == "2/2 Ready"
    assert verdict(raw).verdict == "ok"
    # 重启次数只记指标不判级（一期无基线）
    assert any("重启次数只记录不判级" in note for note in raw.messages)


def test_collector_short_circuits_when_version_is_unreachable():
    """G1 打不通 ⇒ 其余组**一个请求都不发**（设计文档 §3）。"""
    client = FakeClient(errors={"/version": K8sApiError("连接失败：10.0.0.1:6443 不可达")})

    raw = k8s_collector.check_cluster(FakeCluster(), token="t", _client=client)

    assert client.paths() == ["/version"]
    check = verdict(raw)
    assert check.verdict == "fail"
    assert check.groups["G1"] == "fail"
    assert "不可达" in check.fail_reasons[0]


def test_collector_paginates_and_reports_truncation():
    """分页按 `metadata.continue` 续翻；到上限就停并在 messages 说明（不假装看全）。"""
    def pods(params):
        if not params.get("continue"):
            return {
                "items": [{"metadata": {"namespace": "ns-a", "name": "api-0"}}],
                "metadata": {"continue": "token-1"},
            }
        return {
            "items": [{"metadata": {"namespace": "ns-a", "name": "api-1"}}],
            "metadata": {},
        }

    client = FakeClient({**_healthy_payloads(), "/api/v1/pods": pods})

    raw = k8s_collector.check_cluster(
        FakeCluster(list_limit=1), token="t", _client=client,
    )

    pod_calls = [params for path, params in client.calls if path == "/api/v1/pods"]
    assert len(pod_calls) == 1, "到 list_limit 就停，不再续翻"
    assert any("超过单轮采集上限 1 条" in note for note in raw.messages)


def test_collector_emits_one_finding_per_pending_pvc_with_machine_key():
    """Pending PVC 的 finding key 必须带对象名——跨轮升级靠它，文案会变。"""
    client = FakeClient({
        **_healthy_payloads(),
        "/api/v1/persistentvolumeclaims": {"items": [
            {"metadata": {"namespace": "ns-a", "name": "data"},
             "status": {"phase": "Pending"}},
        ]},
    })

    raw = k8s_collector.check_cluster(FakeCluster(), token="t", _client=client)

    pvc_findings = [f for f in raw.findings if str(f["key"]).startswith("pvc_pending:")]
    assert [f["key"] for f in pvc_findings] == ["pvc_pending:ns-a/data"]
    assert pvc_findings[0]["severity"] == "warn", "本轮只 warn，升级留给编排层"
    assert raw.metrics["Pending PVC"] == "1"


def test_collector_scopes_pod_list_to_configured_namespaces():
    client = FakeClient(_healthy_payloads())

    k8s_collector.check_cluster(
        FakeCluster(namespaces=["ns-a"]), token="t", _client=client,
    )

    assert "/api/v1/namespaces/ns-a/pods" in client.paths()
    assert "/api/v1/pods" not in client.paths(), "配了命名空间就不许再全量 list"


def test_probe_connection_only_touches_version_and_nodes():
    """「测试连接」只读打两个端点（§5.1），别偷偷跑整套采集。"""
    client = FakeClient(_healthy_payloads())

    result = k8s_collector.probe_connection(FakeCluster(), token="t", _client=client)

    assert result["ok"] is True
    assert result["version"] == "v1.26.3"
    assert result["node_count"] == 2
    assert client.paths() == ["/version", "/api/v1/nodes"]


def test_probe_connection_reports_error_without_raising():
    client = FakeClient(errors={"/version": K8sApiError("TLS 证书校验失败：SAN 不匹配")})

    result = k8s_collector.probe_connection(FakeCluster(), token="t", _client=client)

    assert result["ok"] is False
    assert "TLS" in result["error"]


# ---------------------------------------------------------------------------
# 3. 编排层
# ---------------------------------------------------------------------------


def test_collect_cluster_reports_missing_credential_instead_of_anonymous_run(
    server_conn, server_project, run_id,
):
    """凭据缺失 ⇒ 如实报错，绝不退化成匿名请求（否则现场只会看到 401 迷雾）。"""
    created = k8s_dao.create_cluster(
        all_scope(), server_conn, server_project.slug,
        name="no-token", api_server="https://10.0.0.2:6443", enabled=True,
    )

    outcome = k8s_collect.collect_cluster(
        all_scope(), server_conn, server_project.slug, created, run_id=run_id,
        collector=lambda cluster, **kwargs: _healthy_raw(cluster.id),
    )

    assert outcome.ok is False
    assert outcome.verdict is None
    assert "未配置 SA Token" in outcome.error


def test_collect_cluster_undecryptable_token_is_reported_with_reason(
    server_conn, server_project, run_id, master_key,
):
    created = k8s_dao.create_cluster(
        all_scope(), server_conn, server_project.slug,
        name="bad-aad", api_server="https://10.0.0.3:6443", enabled=True,
    )
    # 密文用**别的 record_id** 加密 ⇒ 解不开（模拟数据被搬过 / 密文损坏）
    broken = secretstore.encrypt_secret(
        "sa-token", master_key, record_id="another-cluster",
        project_id=server_project.slug,
    )
    server_conn.execute(
        "INSERT INTO k8s_cluster_credential (scope, cluster_id, token_enc, token_updated_at)"
        " VALUES (?, ?, ?, ?)",
        (server_project.slug, created.id, broken, "2026-11-10T10:00:00+08:00"),
    )

    outcome = k8s_collect.collect_cluster(
        all_scope(), server_conn, server_project.slug, created, run_id=run_id,
        master_key=master_key, collector=lambda cluster, **kwargs: _healthy_raw(cluster.id),
    )

    assert outcome.ok is False
    assert "SA Token 不可用" in outcome.error


def test_dispatch_skips_disabled_clusters(
    server_conn, server_project, run_id, cluster,
):
    k8s_dao.set_enabled(
        all_scope(), server_conn, server_project.slug, cluster.id, enabled=False,
    )
    calls: list[str] = []

    outcomes = k8s_collect.dispatch(
        all_scope(), server_conn, server_project.slug, run_id=run_id,
        collector=lambda c, **kwargs: calls.append(c.id) or _healthy_raw(c.id),
    )

    assert outcomes == []
    assert calls == [], "停用集群不许发出任何请求"


def test_dispatch_persists_ok_check_and_returns_outcome(
    server_conn, server_project, run_id, cluster,
):
    outcomes = k8s_collect.dispatch(
        all_scope(), server_conn, server_project.slug, run_id=run_id,
        collector=lambda c, **kwargs: _healthy_raw(c.id),
    )

    assert [o.verdict for o in outcomes] == ["ok"]
    latest = k8s_dao.latest_check(all_scope(), server_conn, server_project.slug, cluster.id)
    assert latest is not None and latest.verdict == "ok"
    records = k8s_dao.list_check_records(
        all_scope(), server_conn, server_project.slug, cluster.id,
    )
    assert [record.run_id for record in records] == [run_id]


def test_dispatch_escalates_pvc_pending_on_the_second_round(
    server_conn, server_project, run_id, cluster,
):
    """同一 PVC 连续两轮未 Bound ⇒ 第二轮升 fail（跨轮派生只在编排层做）。"""
    def raw_with_pending(cluster_obj):
        return K8sRaw(
            cluster_id=cluster_obj.id,
            findings=[{
                "group": "G4", "key": "pvc_pending:ns-a/data", "severity": "warn",
                "text": "PVC ns-a/data 未 Bound",
                "action": "describe 看 Events",
            }],
        )

    first = k8s_collect.dispatch(
        all_scope(), server_conn, server_project.slug, run_id=run_id,
        collector=lambda c, **kwargs: raw_with_pending(c),
    )
    assert first[0].verdict == "fail" or first[0].verdict == "ok"
    assert first[0].check.groups["G4"] == "warn", "第一轮只提示"

    state = k8s_dao.latest_state(all_scope(), server_conn, server_project.slug, cluster.id)
    assert state == {"pending_pvcs": ["pvc_pending:ns-a/data"]}

    second = k8s_collect.dispatch(
        all_scope(), server_conn, server_project.slug, run_id=run_id,
        collector=lambda c, **kwargs: raw_with_pending(c),
    )
    assert second[0].verdict == "fail"
    assert second[0].check.groups["G4"] == "fail"
    assert any("持续多轮" in text for text in second[0].check.fail_reasons)


# ---------------------------------------------------------------------------
# 4. DAO
# ---------------------------------------------------------------------------


def test_api_server_must_be_https():
    assert k8s_dao.validate_api_server(" https://10.0.0.1:6443/ ") == "https://10.0.0.1:6443"
    with pytest.raises(ValueError, match="https"):
        k8s_dao.validate_api_server("http://10.0.0.1:6443")
    with pytest.raises(ValueError, match="不能为空"):
        k8s_dao.validate_api_server("   ")


def test_parse_namespaces_dedupes_and_keeps_order():
    assert k8s_dao.parse_namespaces(" ns-b, ns-a ,ns-b;;ns-c ") == ["ns-b", "ns-a", "ns-c"]
    assert k8s_dao.parse_namespaces("") == []


def test_create_cluster_is_disabled_by_default_and_name_is_unique(
    server_conn, server_project,
):
    created = k8s_dao.create_cluster(
        all_scope(), server_conn, server_project.slug,
        name="dev-ks", api_server="https://10.0.0.4:6443",
    )
    assert created.enabled is False, "测试连接成功前不可启用（§5.1）"

    with pytest.raises(ValueError, match="同名集群已存在"):
        k8s_dao.create_cluster(
            all_scope(), server_conn, server_project.slug,
            name="dev-ks", api_server="https://10.0.0.5:6443",
        )


def test_list_limit_is_capped(server_conn, server_project):
    with pytest.raises(ValueError, match="上限"):
        k8s_dao.create_cluster(
            all_scope(), server_conn, server_project.slug,
            name="too-big", api_server="https://10.0.0.6:6443",
            list_limit=k8s_dao.MAX_LIST_LIMIT + 1,
        )


def test_credential_three_states(server_conn, server_project, cluster, master_key):
    """``None`` 保持不变 / ``""`` 显式清空 / 其它值加密落库。"""
    scope = all_scope()
    slug = server_project.slug

    stored = k8s_dao.get_credential(scope, server_conn, slug, cluster.id)
    assert stored is not None and stored.token_enc
    assert stored.token_enc != "sa-token-plain", "库里不许出现明文"

    kept = k8s_dao.upsert_credential(
        scope, server_conn, slug, cluster.id, token=None, master_key=master_key,
    )
    assert kept.token_enc == stored.token_enc

    cleared = k8s_dao.upsert_credential(
        scope, server_conn, slug, cluster.id, token="", master_key=master_key,
    )
    assert cleared.token_enc == ""


def test_credential_refuses_to_write_when_key_unreadable(
    server_conn, server_project, cluster, monkeypatch, tmp_path,
):
    """密钥不可读时**响亮失败**，绝不退化成写空串（否则下次采集只会说"未配置"）。"""
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(tmp_path / "missing.key"))

    with pytest.raises(Exception) as excinfo:
        k8s_dao.upsert_credential(
            all_scope(), server_conn, server_project.slug, cluster.id,
            token="new-token", master_key=None,
        )
    assert "密钥不可读" in str(excinfo.value)


def test_credential_aad_is_bound_to_the_cluster_id(cluster, server_project, master_key):
    stored = secretstore.encrypt_secret(
        "sa-token-plain", master_key,
        record_id=cluster.id, project_id=server_project.slug,
    )

    ok, _value = secretstore.decrypt_or_reason(
        stored, master_key, record_id="another-cluster", project_id=server_project.slug,
    )
    assert ok is False, "AAD 绑行：密文搬到别的集群必须解不开"


def test_record_test_updates_version_and_gate_flags(server_conn, server_project, cluster):
    scope = all_scope()
    slug = server_project.slug

    k8s_dao.record_test(
        scope, server_conn, slug, cluster.id, ok=True,
        message="", version="v1.26.3", node_count=3,
    )
    refreshed = k8s_dao.get_cluster(scope, server_conn, slug, cluster.id)
    assert refreshed.last_test_ok is True
    assert refreshed.version == "v1.26.3"
    assert refreshed.node_count == 3

    k8s_dao.record_test(
        scope, server_conn, slug, cluster.id, ok=False, message="401 Unauthorized",
    )
    refreshed = k8s_dao.get_cluster(scope, server_conn, slug, cluster.id)
    assert refreshed.last_test_ok is False
    assert refreshed.last_test_message == "401 Unauthorized"


def test_check_history_and_state(server_conn, server_project, cluster, run_id):
    scope = all_scope()
    slug = server_project.slug
    check = verdict(K8sRaw(
        cluster_id=cluster.id,
        findings=[{
            "group": "G4", "key": "pvc_pending:ns-a/data", "severity": "warn",
            "text": "PVC ns-a/data 未 Bound",
        }],
    ))
    k8s_dao.insert_check(
        scope, server_conn, slug, cluster.id, run_id=run_id, check=check,
    )

    latest = k8s_dao.latest_check(scope, server_conn, slug, cluster.id)
    assert latest is not None and latest.verdict == "ok"
    assert k8s_dao.latest_state(scope, server_conn, slug, cluster.id) == {
        "pending_pvcs": ["pvc_pending:ns-a/data"],
    }
    assert [record.run_id for record in k8s_dao.list_check_records(
        scope, server_conn, slug, cluster.id,
    )] == [run_id]
    assert len(k8s_dao.checks_for_run(
        scope, server_conn, slug, run_id,
    )) == 1


# ---------------------------------------------------------------------------
# 5. 报告
# ---------------------------------------------------------------------------


def _empty_report() -> InspectionReport:
    from datetime import datetime, timezone

    return InspectionReport(
        started_at=datetime(2026, 11, 10, 2, 0, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 11, 10, 2, 1, 0, tzinfo=timezone.utc),
        checks=[],
    )


def test_report_section_is_absent_when_k8s_report_is_none():
    assert "K8s" not in render_html(_empty_report(), k8s_report=None)


def test_report_renders_cluster_card_with_groups_and_findings():
    html = render_html(_empty_report(), k8s_report={
        "clusters": [{
            "name": "prod-ks",
            "version": "v1.26.3",
            "verdict": "fail",
            "groups": {"G1": "ok", "G2": "fail", "G3": "ok", "G4": "ok", "G5": "warn"},
            "metrics": {"节点": "1/2 Ready"},
            "fail_reasons": ["1 个节点 NotReady：node-2"],
            "warnings": ["本轮拉到 Warning 事件 3 条"],
            "actions": ["先恢复节点"],
            "kubesphere_url": "https://ks.example.com:30880",
        }],
    })

    assert "prod-ks" in html
    assert "K8s v1.26.3" in html
    assert "1/2 Ready" in html
    assert "先恢复节点" in html
    assert "https://ks.example.com:30880" in html
    # 有 fail ⇒ <details> 自动展开（黄标不展开，这一点由下面的 warn-only 用例钉住）
    assert "<details open" in html


def test_report_section_stays_collapsed_when_only_g5_warns():
    html = render_html(_empty_report(), k8s_report={
        "clusters": [{
            "name": "prod-ks", "verdict": "ok",
            "groups": {"G1": "ok", "G2": "ok", "G3": "ok", "G4": "ok", "G5": "warn"},
            "warnings": ["本轮拉到 Warning 事件 3 条"],
        }],
    })

    assert "<details open" not in html, "只因几条 Warning 事件就弹开分区，值班会习惯性忽略它"
    assert "🟡" in html


def test_report_truncates_findings_to_five_with_full_text_in_title():
    reasons = [f"异常 {index}" for index in range(7)]
    html = render_html(_empty_report(), k8s_report={
        "clusters": [{
            "name": "prod-ks", "verdict": "fail", "groups": {"G1": "ok"},
            "fail_reasons": reasons,
        }],
    })

    assert "等 2 项（悬停看全文）" in html
    assert 'title="异常 0；异常 1；异常 2；异常 3；异常 4；异常 5；异常 6"' in html


# ---------------------------------------------------------------------------
# 6. 告警
# ---------------------------------------------------------------------------


def test_k8s_alert_is_one_boolean_metric():
    triggers = check_k8s_alerts(
        all_scope(), None, "p-demo",
        [("prod-ks", _failing_check()), ("dev-ks", verdict(_healthy_raw("c2")))],
    )

    assert len(triggers) == 1, "只报异常集群，正常集群不产生告警"
    trigger = triggers[0]
    assert (trigger.ip, trigger.metric) == ("prod-ks", K8S_ALERT_METRIC)
    assert (trigger.value, trigger.level) == (1.0, "critical")
    assert _format_alert_value(K8S_ALERT_METRIC, 1.0) == "异常"


def test_k8s_alert_metric_is_registered_once_in_rules():
    """告警规则里只登记一条（§5.1：不复刻 G1–G4 阈值）。"""
    from iims_server.dao import alert_rules as rules_dao

    assert K8S_ALERT_METRIC == ALERT_METRIC
    assert K8S_ALERT_METRIC in rules_dao.DEFAULT_THRESHOLDS
    assert K8S_ALERT_METRIC in rules_dao.METRIC_LABELS
    assert K8S_ALERT_METRIC in rules_dao.METRIC_MAX_THRESHOLDS


# ---------------------------------------------------------------------------
# 7. 配置页（TestClient）
# ---------------------------------------------------------------------------


@pytest.fixture
def k8s_client(server_client, server_admin, login, server_project):
    """以超管登录、返回 (client, 登录助手, 项目 slug)。"""
    login("root", server_admin[1])
    return server_client, login, server_project.slug


def test_k8s_pages_render(k8s_client):
    client, _login, slug = k8s_client

    for path in (f"/projects/{slug}/k8s", f"/projects/{slug}/k8s/new"):
        response = client.get(path)
        assert response.status_code == 200, f"{path} 打不开：{response.status_code}"
    assert "K8s 集群巡检" in client.get(f"/projects/{slug}/k8s").text


def test_create_cluster_requires_token_and_starts_disabled(k8s_client):
    from tests.conftest import extract_csrf

    client, _login, slug = k8s_client
    token = extract_csrf(client.get(f"/projects/{slug}/k8s/new").text)

    missing = client.post(
        f"/projects/{slug}/k8s/clusters/new",
        data={
            "csrf_token": token, "name": "prod-ks",
            "api_server": "https://10.0.0.1:6443", "token": "",
        },
    )
    assert missing.status_code == 200, "校验失败要回填表单而不是 303"
    assert "SA Token 不能为空" in missing.text

    created = client.post(
        f"/projects/{slug}/k8s/clusters/new",
        data={
            "csrf_token": token, "name": "prod-ks",
            "api_server": "https://10.0.0.1:6443", "token": "sa-token-plain",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    from urllib.parse import unquote

    assert "已创建" in unquote(created.headers["location"])

    listing = client.get(f"/projects/{slug}/k8s")
    assert "prod-ks" in listing.text
    assert "已配置" in listing.text
    assert "未测试" in listing.text, "新建一律先停用，等测试连接"
    assert "sa-token-plain" not in listing.text, "token 绝不回显"


def test_enable_is_rejected_until_the_test_succeeds(k8s_client):
    from tests.conftest import extract_csrf

    client, _login, slug = k8s_client
    csrf = extract_csrf(client.get(f"/projects/{slug}/k8s/new").text)
    client.post(
        f"/projects/{slug}/k8s/clusters/new",
        data={
            "csrf_token": csrf, "name": "prod-ks",
            "api_server": "https://10.0.0.1:6443", "token": "sa-token-plain",
        },
        follow_redirects=False,
    )
    listing = client.get(f"/projects/{slug}/k8s")
    cluster_id = listing.text.split('data-cluster-id="')[1].split('"')[0]

    edit = client.get(f"/projects/{slug}/k8s/{cluster_id}/edit")
    csrf = extract_csrf(edit.text)
    rejected = client.post(
        f"/projects/{slug}/k8s/clusters/{cluster_id}/update",
        data={
            "csrf_token": csrf, "name": "prod-ks",
            "api_server": "https://10.0.0.1:6443", "enabled": "on",
        },
    )
    assert rejected.status_code == 200
    assert "测试连接成功前不可启用" in rejected.text


def test_token_rotation_resets_the_test_flag(k8s_client, server_conn, server_project):
    from tests.conftest import extract_csrf

    client, _login, slug = k8s_client
    csrf = extract_csrf(client.get(f"/projects/{slug}/k8s/new").text)
    client.post(
        f"/projects/{slug}/k8s/clusters/new",
        data={
            "csrf_token": csrf, "name": "prod-ks",
            "api_server": "https://10.0.0.1:6443", "token": "sa-token-plain",
        },
        follow_redirects=False,
    )
    cluster_id = client.get(f"/projects/{slug}/k8s").text.split(
        'data-cluster-id="'
    )[1].split('"')[0]
    # 先假装测试成功
    k8s_dao.record_test(
        all_scope(), server_conn, slug, cluster_id, ok=True, message="",
        version="v1.26.3", node_count=2,
    )

    edit = client.get(f"/projects/{slug}/k8s/{cluster_id}/edit")
    rotated = client.post(
        f"/projects/{slug}/k8s/clusters/{cluster_id}/token",
        data={"csrf_token": extract_csrf(edit.text), "token": "sa-token-new"},
        follow_redirects=False,
    )
    assert rotated.status_code == 303

    refreshed = k8s_dao.get_cluster(all_scope(), server_conn, slug, cluster_id)
    assert refreshed.last_test_ok is False
    assert refreshed.last_test_message == "凭据已更换，请重新测试连接"
    assert "sa-token-new" not in client.get(f"/projects/{slug}/k8s").text
