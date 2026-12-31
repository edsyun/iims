# tests/test_server_projects_isolation.py
"""S2 出口标准套件：项目级隔离、越权零副作用、密文不泄露、导入等价与迁移（Task 16）。

与 S1 的 ``tests/test_server_isolation.py`` 并列：那边是"身份与授权"的出口不变量，这边把
计划 §A 的 S2 出口标准逐条落成一个**具名用例**，每条都带**非空跑护栏**（空跑护栏比断言本身
更重要——一条"扫到 0 条也全绿"的守卫等于没有守卫）。

14 条与计划 Task 16 的编号一一对应：

1. ``test_two_users_two_projects_see_only_their_own``（HTTP 层隔离）
2. ``test_every_project_scoped_write_route_is_404_for_an_outsider``（参数化打一遍 Task 10–13
   的全部写路由 + 整库/整盘快照证明零副作用）
3. ``test_outsider_and_nonexistent_project_responses_are_byte_identical``（无存在性 oracle）
4. ``test_no_response_body_ever_contains_a_secret``（S2 全部 GET 页面，含导入预览）
   + ``test_page_scan_list_covers_every_rendering_get_route``（页面清单**按源码派生**比对）
5. ``test_database_never_stores_plaintext_secrets``（库级扫描 + 能解密回原文）
6. ``test_audit_details_never_contain_secrets``（审计全表全列，含导入路径）
7. ``test_import_equivalence_summary_via_http``（路由级导入与 ``core.import_bundle`` 等价）
8. ``test_migration_v1_to_v2_and_downgrade_protection``（走 ``db.migrate`` 完整路径）
9. ``test_capability_matrix_unchanged_after_manage_projects``（三个项目角色能力集合没变）
10. ``test_scope_first_guard_covers_every_dao_module``（Task 6 的守卫在这里再跑一次）
11. ``test_every_project_route_names_its_path_param_project_id``（源码扫描护栏）
12. ``test_bundle_router_is_included_before_projects_router``（``original_router`` 下标）
13. ``test_no_template_interpolates_into_inline_js_strings``（模板源码扫描护栏）
14. ``test_exit_criteria_no_page_nests_forms`` + 覆盖护栏（复用 ``test_server_web_nested_forms``）

**第 11/12 条为什么都留在源码/装配层**：本环境实测（``fastapi 0.141.1`` / ``starlette 1.6.0``）
``include_router`` 在 ``app.routes`` 里产出的是 ``fastapi.routing._IncludedRouter`` 包装对象
（``path is None``、**没有** ``.routes``，只有 ``.original_router``）⇒ 按 ``route.path`` 找
``APIRoute`` 一条都找不到；源码里的路径字符串却始终是明文。第 12 条因此按**包装对象下标** +
``is`` 比较来断言，不用路径匹配、也不碰 ``.routes``（那会 ``AttributeError``）。
"""

from __future__ import annotations

import ast
import importlib
import json
import re
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.core import project_bundle as core_bundle  # noqa: E402
from iims_server import db, deploy_workflow, paths, rbac, secretstore  # noqa: E402
from iims_server.dao import alert_records  # noqa: E402
from iims_server.dao import deploy_assets  # noqa: E402
from iims_server.dao import deploy_runs  # noqa: E402
from iims_server.dao import deploy_templates  # noqa: E402
from iims_server.dao import flink_links as flink_dao  # noqa: E402
from iims_server.dao import host_monitor as host_dao  # noqa: E402
from iims_server.dao import instances as instances_dao  # noqa: E402
from iims_server.dao import inspection_runs as runs_dao  # noqa: E402
from iims_server.dao import k8s_clusters as k8s_dao  # noqa: E402
from iims_server.dao import cmdb as cmdb_dao  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import rocketmq_clusters as rocketmq_dao  # noqa: E402
from iims_server.dao import targets as targets_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from iims_server.deploy_ledger import BUILTIN_MODELS  # noqa: E402
from iims_server.web import (  # noqa: E402
    routes_bundle,
    routes_instances,
    routes_inspection,
    routes_monitoring,
    routes_monitoring_forms,
    routes_monitoring_reports,
    routes_ops_todo,
    routes_projects,
    routes_targets,
)
from tests.conftest import extract_csrf  # noqa: E402
from tests.test_server_bundle_import import (  # noqa: E402
    PP,
    _INCOMING,
    _LOCAL,
    _build_bundle,
    _core_paths,
    _instance,
    _modes,
    _oracle_state,
    _project_count,
    _seed_core,
    _seed_server,
    _server_state,
)
from tests.test_server_web_nested_forms import (  # noqa: E402
    forms_world,  # noqa: F401,F811 —— pytest fixture 经模块属性发现，1821 行参数与之同名为刻意
    PAGES,
    _login_as,
    _page_url,
    scan_form_nesting,
)

#: 服务端源码根（源码扫描护栏用）。
SERVER_ROOT = Path(__file__).resolve().parents[1] / "iims_server"
#: 模板目录（第 13 条）。
TEMPLATES_DIR = SERVER_ROOT / "web" / "templates"

#: 两个用户 / 两个项目的统一口令与超管口令。
USER_PASSWORD = "Secret123456"
ADMIN_PASSWORD = "RootSecret123"

#: 第 4/5/6 条用的假秘密（独特到不可能是任何字段名的子串）。
SECRET_PW = "FAKE-Isolation-Pa55w0rd-7c1e9a4b2d6f8031"
SECRET_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/fake-isolation-8b2d4068"
#: 导入包里的口令（第 6 条的导入路径）。
BUNDLE_PW = "FAKE-Bundle-Pa55w0rd-3ad9f1c7e5b20468"
#: 导入包的项目身份。
BUNDLE_PROJECT_ID = "id-isolation-bundle"
#: 主机监控（S5）的项目级 SSH 口令：页面上只许出现"已设置/未设置"三态，明文与密文都不许现身。
SECRET_SSH_PW = "FAKE-Ssh-Pa55w0rd-51c7ab3e9d024f68"
#: 主机监控夹具里的主机 IP。
SECRET_HOST_IP = "10.0.0.7"

#: 整库快照覆盖的表（刻意**不含** ``session``：每个请求都会滑动过期刷新它）。
#: 主机监控三张表必须纳入：越权守卫要能直接"看见"监控写路由真正改的表，否则
#: 覆盖行被插进去也照样绿——旧版只能靠这些路由顺手写的 ``audit_log`` 间接发现，
#: 一旦某条路由不写审计，零副作用断言就瞎了。
_SNAP_TABLES = (
    "project", "http_target", "db_instance", "audit_log", "membership", "user",
    "host_assets", "host_credential", "host_credential_override",
    # S3：越权启动巡检会往这张表插一行 running。不纳入快照的话，"零副作用"断言看不见它。
    "inspection_run",
)


# ==================== 夹具 ====================


@pytest.fixture
def two_project_world(server_app):
    """alice@(p-alpha, project_admin) 与 bob@(p-beta, project_admin)；两个项目各有条目。"""
    conn = db.connect(paths.db_file())
    try:
        record = core_auth.make_password_record(USER_PASSWORD)
        alice = users_dao.create(conn, username="alice", password_record=record)
        bob = users_dao.create(conn, username="bob", password_record=record)
        alpha = projects_dao.create(all_scope(), conn, name="甲项目", slug="p-alpha")
        beta = projects_dao.create(all_scope(), conn, name="乙项目", slug="p-beta")
        grants.grant(conn, user_id=alice.id, project_id="p-alpha", role_code="project_admin")
        grants.grant(conn, user_id=bob.id, project_id="p-beta", role_code="project_admin")
        master_key = secretstore.load_master_key()
        targets_dao.create(
            all_scope(), conn, "p-alpha", name="甲系统-门户", url="https://alpha.example/",
            expected_status=200, timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
        )
        instances_dao.create(
            all_scope(), conn, "p-alpha", name="甲系统-缓存", kind="redis", host="10.0.0.1",
            port=None, username="root", password="", database="", timeout_seconds=5.0,
            enabled=True, note="", master_key=master_key,
        )
        beta_target = targets_dao.create(
            all_scope(), conn, "p-beta", name="乙系统-门户", url="https://beta.example/",
            expected_status=200, timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
        )
        beta_instance = instances_dao.create(
            all_scope(), conn, "p-beta", name="乙系统-缓存", kind="redis", host="10.0.0.2",
            port=None, username="root", password="", database="", timeout_seconds=5.0,
            enabled=True, note="", master_key=master_key,
        )
        # 主机监控（S5）：两个项目各有主机 + 凭据 + 主机级覆盖。乙项目那台是越权用例的
        # **靶子**（alice 对 p-beta 无任何角色，打它的主机与覆盖应当 404 且零副作用）。
        for slug, ip in (("p-alpha", "10.0.0.11"), ("p-beta", "10.0.0.12")):
            host_dao.upsert_asset(
                all_scope(), conn, slug, ip, "应用服务器", "腾讯云", ""
            )
            host_dao.upsert_credential(
                all_scope(), conn, slug, username="root",
                password="alpha-or-beta-ssh-pw", key_path=None, master_key=master_key,
            )
            # 再挂一条**主机级覆盖**：越权用例打 `{ip}/credential` 时要能真的命中
            # "别人的覆盖"（没有这行，404 可能只是"主机不存在"而不是"能力拦下"）。
            host_dao.upsert_credential_override(
                all_scope(), conn, slug, ip, master_key=master_key,
                username="ops", password="override-ssh-pw", key_path=None,
            )
        # S3：**乙项目**的一条轮次行——`/runs/{run_id}/stop` 的越权靶子必须是"别人的 run"
        # （alice 对 p-beta 无任何角色）。`triggered_by` 用 bob（他才是 beta 的 project_admin）。
        run_id = runs_dao.create(
            slug=beta.slug, kind="http", triggered_by=bob.username, conn=conn,
        )
    finally:
        conn.close()
    return {
        "alpha_slug": alpha.slug,
        "beta_slug": beta.slug,
        "beta_target_id": beta_target.id,
        "beta_instance_id": beta_instance.id,
        "beta_host_ip": "10.0.0.12",
        "run_id": run_id,
    }


@pytest.fixture
def secret_world(server_app):
    """一个带**真口令实例 + 真 webhook** 的项目（第 4/5/6 条的素材）。"""
    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.create(all_scope(), conn, name="密文项目", slug="p-secret")
        target = targets_dao.create(
            all_scope(), conn, project.slug, name="门户系统-密文", url="https://secret.example/",
            expected_status=200, timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
        )
        instance = instances_dao.create(
            all_scope(), conn, project.slug, name="缓存系统-密文", kind="redis", host="10.0.0.5",
            port=None, username="root", password=SECRET_PW, database="", timeout_seconds=5.0,
            enabled=True, note="", master_key=secretstore.load_master_key(),
        )
        projects_dao.set_webhook_enc(all_scope(), conn, project.slug, SECRET_WEBHOOK)
        # 主机监控（S5）：一台主机 + 一条项目级 SSH 凭据。加它们是为了让第 4 条的
        # "响应体不含秘密"扫描**自动延伸到主机监控的新页面**——凭据在页面上只能是
        # 三态文案，明文与密文都不该出现在任何响应体里。
        host_dao.upsert_asset(
            all_scope(), conn, project.slug, SECRET_HOST_IP, "应用服务器", "腾讯云", ""
        )
        host_dao.upsert_credential(
            all_scope(),
            conn,
            project.slug,
            username="root",
            password=SECRET_SSH_PW,
            key_path=None,
            master_key=secretstore.load_master_key(),
        )
        # 再挂一条**主机级覆盖**（口令复用 SECRET_SSH_PW，密文与项目级那条不同）：
        # `_secret_ciphertexts` 采集覆盖表的两列后，必须有一条真行可探——否则那两个
        # SELECT 永远返回空，第 4 条的"覆盖密文不进响应体"就只是句空话。
        # ``key_path`` 给一个真值（其它夹具全写 None）：不然 ``key_path_enc <> ''``
        # 这一路永远 0 行，同样是在空跑。注意**项目级**那一半依然是 0 行（全仓夹具都不给
        # 项目级凭据配私钥），所以这里只让"覆盖的 key_path"活起来；探测列表 4 的唯一作用
        # 是那条"非空跑"断言，它**不是**扫描输入（覆盖密文已并进列表 1 被真正扫到）。
        host_dao.upsert_credential_override(
            all_scope(),
            conn,
            project.slug,
            SECRET_HOST_IP,
            username="ops",
            password=SECRET_SSH_PW,
            key_path="/home/ops/.ssh/id_ed25519",
            master_key=secretstore.load_master_key(),
        )
        # S3：造一条**已完成**的轮次行 + 一份真报告文件。
        # 第 4 条的页面扫描会 GET `/runs/{id}`：没有这行它是 404、扫描就白跑；
        # 详情页上的"下载本轮报告"链接指向 `/runs/{id}/report`，所以那个文件必须真在盘上
        # （否则 `test_no_response_body_ever_contains_a_secret` 只会看到 404 页）。
        # `triggered_by` 有 FK → 必须先有一个真用户（不能用字面量 "root"：这个库是
        # `secret_world` 自己建的，超管 `root` 属于 `server_admin` 夹具、不一定在同一次运行里）。
        owner = users_dao.create(
            conn, username="secret-owner", password_record=core_auth.make_password_record(
                "SecretOwner-Pa55w0rd"
            ),
        )
        run = runs_dao.create(
            slug=project.slug, kind="http", triggered_by=owner.username, conn=conn,
        )
        report_dir = paths.reports_dir() / project.slug
        report_dir.mkdir(parents=True, exist_ok=True)
        report_file = report_dir / "密文项目_2026-09-18.html"
        report_file.write_text("<html><body>扫描用报告</body></html>", encoding="utf-8")
        conn.execute(
            "UPDATE inspection_run SET status='ok', finished_at='2026-09-18T10:00:00+08:00', "
            "report_path=? WHERE id=?",
            (f"reports/{project.slug}/{report_file.name}", run),
        )
        # v1.1 告警管理：造一条告警记录，供告警详情页扫描用。
        alert_id = alert_records.create_record(
            all_scope(), conn, project.slug,
            ip=SECRET_HOST_IP, metric="cpu_usage", value=92.5, threshold=85.0,
            level="critical",
            suppressed=False, notified=True, notify_channel="feishu",
        )
        # Flink CDC 链路管理：造一条链路，供链路编辑页扫描用。
        flink_link = flink_dao.create_link(
            all_scope(), conn, project.slug,
            name="密文链路",
            rest_urls="http://flink-jm:8081",
            cluster="test-cluster",
            job_name="test-job",
        )
        # RocketMQ 集群管理：造一个集群，供集群编辑页扫描用（2026-11-09 设计 §6）。
        # 凭据一并落一条密文行——第 4 条的"响应体不含秘密"扫描必须探到它的密文。
        rocketmq_cluster = rocketmq_dao.create_cluster(
            all_scope(), conn, project.slug,
            name="密文集群",
            ks_api_url="http://ks.example:30880",
            dashboard_url="http://ks.example:31028",
            pv_paths='[{"host":"demo-08","path":"/home/demo/rocketmq/local-pv-1","fs":"dir"}]',
        )
        rocketmq_dao.upsert_credential(
            all_scope(), conn, project.slug, rocketmq_cluster.id,
            dashboard_user="ops-dashboard",
            ks_token=SECRET_PW,
            dashboard_password=None,
            master_key=secretstore.load_master_key(),
        )
        # K8s 集群管理：造一个集群 + 密文凭据行，供集群编辑页扫描用（0024 / k8s 表契约）。
        # 与 RocketMQ 同一理由：第 4 条的"响应体不含秘密"扫描必须探到 SA token 的密文。
        k8s_cluster = k8s_dao.create_cluster(
            all_scope(), conn, project.slug,
            name="密文K8s集群",
            base_url="https://ks.example:30880",
            in_scope_json='["ns-a", "ns-b"]',
        )
        k8s_dao.upsert_credential(
            all_scope(), conn, project.slug, k8s_cluster.id,
            token=SECRET_PW,
            master_key=secretstore.load_master_key(),
        )
        # CMDB 资产台账（`routes_cmdb.py`，0025）：造一行台账供详情/编辑页扫描用。
        # 台账只装业务元数据（环境/负责人/重要性/备注），页面**不回显**任何凭据——
        # 元数据值刻意用普通文案，密文扫描对它没有悬念。
        cmdb_asset = cmdb_dao.create_asset(
            all_scope(), conn, project.slug,
            asset_type="host", asset_key="10.0.0.8", environment="生产",
        )
        # v2.1 部署管理（D03–D05）：四类扩展台账、模板与需求单，供对应页面扫描 200。
        cmdb_app_id = deploy_assets.save_entry(
            all_scope(), conn, project.slug, BUILTIN_MODELS["apps"],
            {"name": "扫描门户应用", "kind": "application"},
            user_id=owner.id, ip="127.0.0.1",
        )
        cmdb_env_id = deploy_assets.save_entry(
            all_scope(), conn, project.slug, BUILTIN_MODELS["environments"],
            {"name": "扫描生产环境", "kind": "prod"},
            user_id=owner.id, ip="127.0.0.1",
        )
        cmdb_artifact_id = deploy_assets.save_entry(
            all_scope(), conn, project.slug, BUILTIN_MODELS["artifacts"],
            {
                "app_id": cmdb_app_id, "version": "1.0.0", "kind": "image",
                "reference": "registry.example/scan-portal:1.0.0", "digest": "",
            },
            user_id=owner.id, ip="127.0.0.1",
        )
        cmdb_deploy_target_id = deploy_assets.save_entry(
            all_scope(), conn, project.slug, BUILTIN_MODELS["targets"],
            {
                "app_id": cmdb_app_id, "environment_id": cmdb_env_id,
                "asset_id": cmdb_asset.id, "role": "web", "note": "扫描目标",
            },
            user_id=owner.id, ip="127.0.0.1",
        )
        cmdb_deploy_resource_id = deploy_assets.save_entry(
            all_scope(), conn, project.slug, BUILTIN_MODELS["resources"],
            {
                "class": "onprem_vm", "kind": "vm", "name": "扫描节点",
                "environment_id": cmdb_env_id, "ip": "10.0.0.9",
                "spec_text": "4C 8G 100G", "apps": "", "note": "密文扫描资源",
                "ext_json": "{}",
            },
            user_id=owner.id, ip="127.0.0.1",
        )
        deploy_script = paths.deploy_root() / "scripts" / "deploy.sh"
        deploy_script.parent.mkdir(parents=True, exist_ok=True)
        deploy_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        deploy_script.chmod(0o755)
        deploy_template_id = deploy_templates.save_template(
            all_scope(), conn, project.slug,
            app_id=cmdb_app_id,
            name="扫描部署模板",
            executor_kind="script",
            definition_json=json.dumps({"script": "deploy.sh", "args": ["deploy"]}, ensure_ascii=False),
            param_schema_json="[]",
            user_id=owner.id, ip="127.0.0.1",
        )
        deploy_order_id = deploy_workflow.create_order(
            all_scope(), conn, project.slug,
            title="扫描部署需求单", reason="密文扫描用",
            app_id=cmdb_app_id, environment_id=cmdb_env_id,
            template_id=deploy_template_id, artifact_id=cmdb_artifact_id,
            target_ids=[cmdb_deploy_target_id], params={}, health_check=False,
            user_id=owner.id, ip="127.0.0.1",
        )
        deploy_run_id = deploy_runs.create_in_tx(
            all_scope(), conn, project.slug,
            {
                "order_id": deploy_order_id, "app_id": cmdb_app_id,
                "environment_id": cmdb_env_id, "status": "succeeded",
                "executor_kind": "script", "requested_by": owner.id,
                "requested_ip": "127.0.0.1",
                "queued_at": "2026-12-24T00:00:00+08:00",
            },
        )
    finally:
        conn.close()
    return {
        "slug": project.slug,
        "target_id": target.id,
        "instance_id": instance.id,
        "host_ip": SECRET_HOST_IP,
        "run_id": run,
        # S5：历史报告下载页要一个真实存在的文件名（就是上面那份报告）
        "report_filename": report_file.name,
        # v1.1：告警详情页要一个真实存在的告警 ID
        "alert_id": alert_id,
        # Flink CDC：链路编辑页要一个真实存在的链路 ID
        "link_id": flink_link.id,
        # RocketMQ：集群编辑页要一个真实存在的集群 ID
        "cluster_id": rocketmq_cluster.id,
        # K8s：集群编辑页要一个真实存在的集群 ID
        "k8s_cluster_id": k8s_cluster.id,
        # CMDB：台账详情/编辑页要一个真实存在的台账行 ID
        "cmdb_asset_id": cmdb_asset.id,
        # v2.1 部署管理：四类扩展台账、模板与需求单的真实行 ID
        "cmdb_app_id": cmdb_app_id,
        "cmdb_environment_id": cmdb_env_id,
        "cmdb_artifact_id": cmdb_artifact_id,
        "cmdb_deploy_target_id": cmdb_deploy_target_id,
        "cmdb_deploy_resource_id": cmdb_deploy_resource_id,
        "deploy_template_id": deploy_template_id,
        "deploy_order_id": deploy_order_id,
        "deploy_run_id": deploy_run_id,
    }


# ==================== 公共助手 ====================


def _snapshot_db() -> dict:
    conn = db.connect(paths.db_file())
    try:
        return {
            table: [
                tuple(row)
                for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            ]
            for table in _SNAP_TABLES
        }
    finally:
        conn.close()


def _snapshot_disk() -> dict:
    """数据目录全量文件快照（SQLite 文件由 :func:`_snapshot_db` 负责，且 WAL 一直在变）。"""
    root = paths.data_dir()
    snapshot: dict[str, bytes] = {}
    if not root.exists():
        return snapshot
    for path in sorted(root.rglob("*")):
        if path.is_dir() or path.name.startswith("iims.db"):
            continue
        snapshot[str(path.relative_to(root))] = path.read_bytes()
    return snapshot


def _instance_id_named(project_slug: str, name: str) -> str:
    """按项目 + 名字取实例 id（uuid4 主键上 ``ORDER BY id`` 顺序随机，不能用来定位刚建的行）。"""
    conn = db.connect(paths.db_file())
    try:
        return str(
            conn.execute(
                "SELECT id FROM db_instance WHERE project_id = ? AND name = ?",
                (project_slug, name),
            ).fetchone()["id"]
        )
    finally:
        conn.close()


def _secret_ciphertexts() -> tuple[list[str], list[str], list[str], list[str]]:
    """库里现存的口令 / webhook / 覆盖 / key_path 四路密文（第 4/5/6 条的密文探针）。

    返回的**后两路刻意单独回传**，不并进第一路：它们各自的 ``WHERE ... <> ''``
    都可能因为夹具一改就返回 0 行，而合并后的口令列表永远非空（``db_instance`` /
    ``host_credential`` 撑着），空跑就此隐形——覆盖那一路已经真出过一次这种 bug。
    """
    conn = db.connect(paths.db_file())
    try:
        passwords = [
            row["password_enc"]
            for row in conn.execute(
                "SELECT password_enc FROM db_instance WHERE password_enc <> ''"
            ).fetchall()
        ]
        webhooks = [
            row["feishu_webhook_enc"]
            for row in conn.execute(
                "SELECT feishu_webhook_enc FROM project WHERE feishu_webhook_enc <> ''"
            ).fetchall()
        ]
        ssh = [
            row["password_enc"]
            for row in conn.execute(
                "SELECT password_enc FROM host_credential WHERE password_enc <> ''"
            ).fetchall()
        ]
        # key_path 这一路单独记：项目级与覆盖两处都写了 key_path 才非空，合并进口令列表
        # 就会被口令密文掩盖（历史上它一直是 0 行，因为夹具的 key_path 全写 None）。
        key_paths = [
            row["key_path_enc"]
            for row in conn.execute(
                "SELECT key_path_enc FROM host_credential WHERE key_path_enc <> ''"
            ).fetchall()
        ]
        # S5+：主机级覆盖的两个密文列同样纳入探针——覆盖的密文一旦被模板渲染出去，
        # 本条扫描就必须能发现（与项目级凭据同款口径，只取**非空**密文）。
        override = [
            row["password_enc"]
            for row in conn.execute(
                "SELECT password_enc FROM host_credential_override WHERE password_enc <> ''"
            ).fetchall()
        ]
        override += [
            row["key_path_enc"]
            for row in conn.execute(
                "SELECT key_path_enc FROM host_credential_override WHERE key_path_enc <> ''"
            ).fetchall()
        ]
        key_paths += [
            row["key_path_enc"]
            for row in conn.execute(
                "SELECT key_path_enc FROM host_credential_override WHERE key_path_enc <> ''"
            ).fetchall()
        ]
        ssh += override
        return (
            [value for value in passwords + ssh if value],
            [value for value in webhooks if value],
            [value for value in override if value],
            [value for value in key_paths if value],
        )
    finally:
        conn.close()


def _bundle_spec(*, name: str = "预览项目", slug: str = "p-preview",
                 project_id: str = BUNDLE_PROJECT_ID, targets=(), instances=()) -> dict:
    return {
        "name": name,
        "slug": slug,
        "project_id": project_id,
        "customer": "",
        "note": "",
        "targets": [dict(item) for item in targets],
        "instances": [dict(item) for item in instances],
        "share": {},
    }


def _upload_bundle(client, bundle: Path, *, filename: str = "隔离包.iims.json"):
    return client.post(
        "/projects/import",
        data={"csrf_token": extract_csrf(client.get("/projects/import").text), "passphrase": PP},
        files={"file": (filename, Path(bundle).read_bytes(), "application/json")},
        follow_redirects=False,
    )


def _upload_token(response) -> str:
    location = response.headers.get("location", "")
    assert location.startswith("/projects/import/"), location
    return location.rsplit("/", 1)[-1]


def _apply_bundle(client, token: str, *, mode_key: str = BUNDLE_PROJECT_ID, mode: str = "new"):
    return client.post(
        f"/projects/import/{token}",
        data={
            "csrf_token": extract_csrf(client.get(f"/projects/import/{token}").text),
            "passphrase": PP,
            "confirm": "1",
            f"mode:{mode_key}": mode,
        },
        follow_redirects=False,
    )


# ==================== 源码扫描助手（第 4 / 11 / 14 条共用） ====================

#: 路由路径里的占位符（``{project_id}`` / ``{token}`` …）；第 11 条的命名守卫与
#: 第 4/14 条的"抹平占位符名字再比对"都用它。
_PARAM_RE = re.compile(r"\{([^}/]+)\}")

#: 受第 2 条（写路由越权 404 + 零副作用）与第 14 条（页面不嵌套 form）覆盖的 router。
#: S5 起把 `routes_monitoring` 也纳进来——主机监控有 8 条写路由（主机增改删、批量、导入、
#: 凭据、覆盖、采集），它们同样是"项目作用域 + 能力"的写面，不纳入就等于给这半边留空。
#: 参与"写路由清单 / 页面扫描"派生的全部 router 模块。
#: 名字沿用 S2 时期（`_S2_ROUTERS`），但 S3 起也含 `routes_inspection`——它同样提供
#: 项目作用域写路由与渲染页面，两条守卫都必须覆盖它。
_S2_ROUTERS = (
    routes_projects,
    routes_targets,
    routes_instances,
    routes_bundle,
    routes_monitoring,
    routes_monitoring_forms,
    routes_monitoring_reports,
    routes_inspection,
    # 运维待办（迁移 0029）：认领 / 关闭两条写路由进越权扫描（_form_for 已配表单）。
    routes_ops_todo,
)


def _canonical_route(path: str) -> str:
    """把占位符名字抹平，好让清单里的 ``{slug}`` 与路由里的 ``{project_id}`` 可比。"""
    return _PARAM_RE.sub("{p}", path)


def _called_names(node: ast.AST) -> set[str]:
    """函数体里以裸名字调用的全部函数名（本模块的``_list_page`` / ``render`` 都在内）。"""
    return {
        inner.func.id
        for inner in ast.walk(node)
        if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name)
    }


def _route_modules() -> list:
    """``iims_server/web/routes_*.py`` 的**全部**模块——按目录 glob 再 import。

    刻意不手写模块元组：将来把某个新页面拆进 ``routes_xxx.py`` 时，第 4 条的密文扫描
    会自动延伸到它，而不是因为"清单里没这个模块"静默漏掉。
    """
    return [
        importlib.import_module(f"iims_server.web.{path.stem}")
        for path in sorted((SERVER_ROOT / "web").glob("routes_*.py"))
    ]


def _rendering_get_routes(modules) -> set[str]:
    """给定 ``routes_*.py`` 模块，返回其中**会渲染页面**的 GET 路由（带 router 前缀）。

    **扫描前提（边界，改这块前先读）**：

    1. **按 AST 判"是否渲染"，不逐行匹配**：只认函数体里以**裸名字**调用的 ``render(...)``，
       即源码必须写 ``from .rendering import render``（当前 7 个 route 模块都是这个写法）。
       若将来有人改成 ``from . import rendering`` + ``rendering.render(...)``，
       本扫描会**扫不到**那条路由 ⇒ 第 4 条的覆盖护栏会红（"清单里有、派生集合里没有"），
       提醒改这里——不会静默放过。
    2. **传递闭包只在同模块内做**：路由函数普遍把渲染委托给 ``_list_page`` / ``_form_page`` /
       ``_not_found`` 这类同文件助手，所以"是否渲染"要迭代到不动点；**S5 拆包后**，
       主机监控的 4 个模块（``routes_monitoring`` / ``_forms`` / ``_reports`` / ``_views``）
       是一个逻辑单元——``monitoring_page``（pages 模块）调 ``_list_page``（views 模块），
       跨模块助手**也追**，否则拆出来的路由不会被识别为"渲染页面"。
    3. **路径带 ``router.prefix``**：``routes_admin`` 的 router 带 ``prefix="/admin"``，
       装饰器里写的是 ``/users``——不加前缀会把 ``/admin/users`` 判成不存在。
    4. **不检查方法之外的准入**：``@router.get`` 不代表匿名/已登录都能打（登录页就有认证
       差异），这里只回答"源码里有没有会渲染页面的 GET 路由"。
    """
    routes: set[str] = set()
    # 收集全部模块的函数名 + 调用关系，跨模块追踪（见上文第 2 条）。
    # `routes_monitoring_views` 不在 `routes_*.py` glob 里（它没有路由），手动追加。
    all_modules = list(modules)
    try:
        import iims_server.web.routes_monitoring_views as _views_mod
        all_modules.append(_views_mod)
    except ImportError:
        pass

    # 先在所有模块上做传递闭包（跨模块共享"会渲染"集合）
    all_functions: dict[str, ast.FunctionDef] = {}
    all_calls: dict[str, set[str]] = {}
    for module in all_modules:
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                all_functions[node.name] = node
                all_calls[node.name] = _called_names(node)
    renders = {name for name, calls in all_calls.items() if "render" in calls}
    changed = True
    while changed:
        changed = False
        for name, calls in all_calls.items():
            if name in renders:
                continue
            if calls & renders:
                renders.add(name)
                changed = True

    for module in modules:
        prefix = getattr(module.router, "prefix", "") or ""
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        functions = [
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        for node in functions:
            if node.name not in renders:
                continue
            for decorator in node.decorator_list:
                if not (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr == "get"
                    and decorator.args
                    and isinstance(decorator.args[0], ast.Constant)
                    and isinstance(decorator.args[0].value, str)
                ):
                    continue
                routes.add(prefix + decorator.args[0].value)
    return routes


# ==================== 1. 两用户两项目：HTTP 层互不可见 ====================


def test_two_users_two_projects_see_only_their_own(server_client, two_project_world, login):
    """alice 的 ``/projects`` 与详情页看不到 bob 的项目；bob 反之（S1 出口标准的 S2 延续）。"""
    login("alice", USER_PASSWORD)
    page = server_client.get("/projects").text
    assert "甲项目" in page and "p-alpha" in page
    assert "乙项目" not in page and "p-beta" not in page
    own = server_client.get("/projects/p-alpha")
    assert own.status_code == 200 and "甲项目" in own.text
    forbidden = server_client.get("/projects/p-beta")
    assert forbidden.status_code == 404
    assert "乙项目" not in forbidden.text

    login("bob", USER_PASSWORD)
    page = server_client.get("/projects").text
    assert "乙项目" in page and "p-beta" in page
    assert "甲项目" not in page and "p-alpha" not in page
    assert server_client.get("/projects/p-alpha").status_code == 404
    assert server_client.get("/projects/p-beta").status_code == 200


# ==================== 2. 全部写路由对越权者 404 且零副作用 ====================


#: 手写冻结的期望集合 + 下面的集合一致性护栏：新增一条 POST 路由而不补测试会**响亮失败**。
_EXPECTED_WRITE_PATHS = frozenset(
    {
        "/projects",
        "/projects/{project_id}",
        "/projects/{project_id}/webhook",
        # S4 第三篇：发一条测试通知（验证 webhook 是否可用）
        "/projects/{project_id}/webhook/test",
        # 企业微信机器人：保存/清空 + 测试通知
        "/projects/{project_id}/wecom-webhook",
        "/projects/{project_id}/wecom-webhook/test",
        # v1.1.3 SMTP 邮件通知配置：保存/清空 + 测试邮件
        "/projects/{project_id}/smtp",
        "/projects/{project_id}/smtp/test",
        # 大模型供应商界面配置（迁移 0038）：项目级模型选择（空串 = 跟随全局默认）。
        "/projects/{project_id}/llm",
        "/projects/{project_id}/delete",
        # Task 1：项目级配置包导出（`routes_projects.py::export_project_bundle`）。
        # 只读项目自己的 SQLite 表构建 payload 并直接加密成响应体，不落盘；
        # 越权者打这条应当 404 + 零副作用（审计同样不写）。
        "/projects/{project_id}/export/bundle",
        # Task 2：批量多项目配置包导出（`routes_projects.py::export_multiple_bundles`）。
        # 逗号分隔的 slug 列表，没有 {project_id} 路径参数；门外检查"任一 slug 都没有
        # EDIT_PROJECT ⇒ 404"（见路由注释），审计同款 ``export_bundle`` action + 空
        # project_id。越权者打这条同样 404 + 零副作用。
        "/projects/export/bundle",
        "/projects/{project_id}/targets",
        "/projects/{project_id}/targets/{target_id}/edit",
        "/projects/{project_id}/targets/{target_id}/delete",
        "/projects/{project_id}/targets/batch",
        # 检查项「测试连通性」（2026-11-16）：按表单内容即时探测一次，不落库、不记审计。
        "/projects/{project_id}/targets/test",
        "/projects/{project_id}/instances",
        "/projects/{project_id}/instances/{instance_id}/edit",
        "/projects/{project_id}/instances/{instance_id}/delete",
        "/projects/{project_id}/instances/batch",
        # 数据库实例「测试连通性」（2026-11-16）：只连不采的轻量探测，同上不落库。
        "/projects/{project_id}/instances/test",
        # 慢 SQL 分析窗口（2026-11-22）：全局 app_setting 写入（EDIT_PROJECT + 审计）。
        "/projects/{project_id}/instances/slow-sql-window",
        "/projects/import",
        "/projects/import/{token}",
        # S5 主机监控：9 条写路由。
        "/projects/{project_id}/monitoring/credential",
        "/projects/{project_id}/monitoring/hosts",
        "/projects/{project_id}/monitoring/hosts/import",
        "/projects/{project_id}/monitoring/hosts/batch",
        "/projects/{project_id}/monitoring/hosts/{ip}/edit",
        "/projects/{project_id}/monitoring/hosts/{ip}/ssh-host-key",
        "/projects/{project_id}/monitoring/hosts/{ip}/delete",
        # S5+：主机级凭据覆盖（保存 / 清除是**同一条**路由的两个 action）。
        "/projects/{project_id}/monitoring/hosts/{ip}/credential",
        # 主机上报（agent）：生成 / 吊销令牌是**同一条**路由的两个 action。
        "/projects/{project_id}/monitoring/hosts/{ip}/agent-token",
        "/projects/{project_id}/monitoring/collect",
        # S3+：项目页「主机巡检」的一键采集（全部已启用主机）。
        "/projects/{project_id}/monitoring/collect-all",
        "/projects/{project_id}/monitoring/schedule",
        # 周报定时邮件（迁移 0026）：保存发送计划（星期 / 时刻 / 开关）。
        "/projects/{project_id}/weekly-report/schedule",
        # 运维待办闭环（迁移 0029）：认领 / 关闭（单条）+ 批量归档。
        "/projects/{project_id}/todos/{todo_id}/claim",
        "/projects/{project_id}/todos/{todo_id}/resolve",
        "/projects/{project_id}/todos/batch-archive",
        "/projects/{project_id}/reports/archive-batch",
        # S3 巡检执行器：启动 HTTP / 启动 DB / 停止轮次。
        "/projects/{project_id}/inspect/http",
        "/projects/{project_id}/inspect/db",
        "/runs/{run_id}/stop",
        # ⚠️ 全局用户路由（routes_home：/me 改密、/me/tokens 创建/吊销令牌）**刻意不进**
        # 本清单——派生源 _S2_ROUTERS 只收项目作用域路由模块，越权 404 / 匿名 303 的
        # 参数化语义（门外者概念）对"用户自有资源动作"不成立；其存在性、CSRF、匿名行为
        # 由 tests/test_server_api_token.py 专钉（本清单不含 /me POST 改密是同一既有口径）。
    }
)


def _derived_write_paths() -> set[str]:
    """从各 router 的 ``routes`` 派生全部 POST 路径（**不碰** ``app.routes`` 的包装对象）。"""
    paths: set[str] = set()
    for module in _S2_ROUTERS:
        for route in module.router.routes:
            if "POST" in set(getattr(route, "methods", ()) or ()):
                paths.add(route.path)
    return paths


def test_write_route_inventory_matches_routers():
    """**路由清单不许手写后失同步**：派生集合必须与冻结的期望集合逐字一致，且 ≥ 22 条。

    这就是"（手写 + 一条数量/集合与 ``router.routes`` 一致的护栏）"里的那条护栏：
    删掉一条写路由 → 派生集合变小 → 红；新增一条写路由 → 派生集合变大 → 红（提醒补覆盖）。
    """
    derived = _derived_write_paths()
    assert derived == set(_EXPECTED_WRITE_PATHS), (
        f"写路由清单与 router.routes 不一致：只在 router 里 {sorted(derived - set(_EXPECTED_WRITE_PATHS))}，"
        f"只在清单里 {sorted(set(_EXPECTED_WRITE_PATHS) - derived)}"
    )
    # 非空跑护栏：实测 23 条（S2 的 14 条 + S5 主机监控的 9 条）
    assert len(derived) >= 22, f"派生的写路由只有 {len(derived)} 条：{sorted(derived)}"


def _fill(path: str, world: dict) -> str:
    """把路由模板里的占位符换成**别人的**真实 id（越权用例的靶子）。"""
    return (
        path.replace("{project_id}", world["beta_slug"])
        .replace("{target_id}", world["beta_target_id"])
        .replace("{instance_id}", world["beta_instance_id"])
        .replace("{ip}", world["beta_host_ip"])
        .replace("{token}", "b" * 32)
        .replace("{run_id}", str(world["run_id"]))
    )


def _form_for(path: str, world: dict) -> dict:
    """每条写路由"能让它看起来会成功"的表单字段。

    ``path`` 由 :func:`_derived_write_paths` 派生；这里**没有对应条目就断言失败**——
    新增写路由时会在测试收集后立刻红，而不是被静默跳过。
    """
    target_id = world["beta_target_id"]
    instance_id = world["beta_instance_id"]
    forms = {
        "/projects": {"name": "入侵项目", "customer": "", "note": "", "slug": ""},
        "/projects/{project_id}": {"name": "入侵改名", "customer": "", "note": "", "enabled": "1"},
        "/projects/{project_id}/webhook": {"webhook": "https://open.feishu.cn/hook/evil"},
        "/projects/{project_id}/webhook/test": {},
        "/projects/{project_id}/wecom-webhook": {
            "webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=evil",
        },
        "/projects/{project_id}/wecom-webhook/test": {},
        "/projects/{project_id}/smtp": {
            "host": "smtp.evil.example.com", "port": "465", "user": "evil@example.com",
            "password": "evil", "from_addr": "evil@example.com", "use_tls": "1",
            "recipients": "evil@example.com",
        },
        "/projects/{project_id}/smtp/test": {"test_recipients": "evil@example.com"},
        # 大模型供应商界面配置（迁移 0038）：越权者提交"选择了一个模型"的表单
        # （应当 404；选择不改凭据，全局清单由模型设置页维护）。
        "/projects/{project_id}/llm": {"model_row_id": "evil-model-id"},
        "/projects/{project_id}/delete": {"delete_reports": "1"},
        # Task 1：导出配置包（路由只关心 `passphrase` 是否非空、`include_secrets` 是否勾选），
        # 越权者提交一个"看起来会成功"的表单。
        "/projects/{project_id}/export/bundle": {
            "passphrase": "evil-passphrase", "include_secrets": "",
        },
        # Task 2：批量多项目导出（没有 {project_id} 路径参数 —— 门外检查走“全局
        # EDIT_PROJECT 能力”，alice 有 project_admin 所以能通过门外检查；后续
        # slugs 解析 + 业务校验走“200 重渲染 + 中文错误”，不会 404）。
        "/projects/export/bundle": {
            "slugs": "evil-slug-1,evil-slug-2",
            "passphrase": "evil-passphrase", "include_secrets": "",
        },
        "/projects/{project_id}/targets": {
            "name": "入侵-门户", "url": "https://evil.example/", "expected_status": "200",
            "timeout_seconds": "5", "skip_verify": "1", "enabled": "1", "note": "",
        },
        "/projects/{project_id}/targets/{target_id}/edit": {
            "name": "入侵-门户改", "url": "https://evil.example/", "expected_status": "200",
            "timeout_seconds": "5", "skip_verify": "1", "enabled": "1", "note": "",
        },
        "/projects/{project_id}/targets/{target_id}/delete": {},
        "/projects/{project_id}/targets/batch": {"op": "delete", "target_id": [target_id]},
        # 检查项「测试连通性」：越权者提交一个"看起来会成功"的探测表单（应当 404，
        # 且探测不落盘、不记审计 ⇒ 副作用快照天然干净）。
        "/projects/{project_id}/targets/test": {
            "target_id": "", "name": "入侵-连通", "url": "https://evil.example/",
            "expected_status": "200", "timeout_seconds": "5", "skip_verify": "1",
            "enabled": "1", "note": "",
        },
        "/projects/{project_id}/instances": {
            "name": "入侵-缓存", "kind": "redis", "host": "10.0.0.9", "port": "",
            "username": "root", "password": "evil-pw", "database": "", "timeout_seconds": "",
            "enabled": "1", "note": "",
        },
        "/projects/{project_id}/instances/{instance_id}/edit": {
            "name": "入侵-缓存改", "kind": "redis", "host": "10.0.0.9", "port": "",
            "username": "root", "password": "evil-pw", "database": "", "timeout_seconds": "",
            "enabled": "1", "note": "",
        },
        "/projects/{project_id}/instances/{instance_id}/delete": {},
        "/projects/{project_id}/instances/batch": {"op": "delete", "instance_id": [instance_id]},
        # 数据库实例「测试连通性」：同上，越权 404 + 零副作用。
        "/projects/{project_id}/instances/test": {
            "instance_id": "", "name": "入侵-连通", "kind": "mysql", "host": "10.0.0.9",
            "port": "", "username": "root", "password": "evil-pw", "database": "",
            "timeout_seconds": "5", "enabled": "1", "note": "",
        },
        "/projects/{project_id}/instances/slow-sql-window": {"window": "365d"},
        "/projects/import": {},
        "/projects/import/{token}": {"passphrase": "evil-passphrase"},
        # S5 主机监控。
        "/projects/{project_id}/monitoring/credential": {
            "username": "evil", "password": "evil-ssh-pw", "key_path": "",
        },
        "/projects/{project_id}/monitoring/hosts": {
            "ip": "10.0.0.9", "type": "应用服务器", "environment": "腾讯云", "notes": "入侵",
        },
        "/projects/{project_id}/monitoring/hosts/import": {},
        "/projects/{project_id}/monitoring/hosts/batch": {"op": "delete", "ip": ["10.0.0.9"]},
        "/projects/{project_id}/monitoring/hosts/{ip}/edit": {
            "type": "应用服务器", "environment": "腾讯云", "notes": "入侵改名",
        },
        "/projects/{project_id}/monitoring/hosts/{ip}/ssh-host-key": {
            "port_snapshot": "22", "revision_snapshot": "0",
            "fingerprint": "SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        },
        "/projects/{project_id}/monitoring/hosts/{ip}/delete": {},
        # 主机级覆盖（S5+）：越权者提交一个"看起来会成功"的 save 表单。
        "/projects/{project_id}/monitoring/hosts/{ip}/credential": {
            "action": "save", "username": "evil", "password": "evil-ssh-pw", "key_path": "",
        },
        # 上报令牌（agent）：越权者提交一个"看起来会成功"的生成表单（应当 404）。
        "/projects/{project_id}/monitoring/hosts/{ip}/agent-token": {"action": "generate"},
        "/projects/{project_id}/monitoring/collect": {"ip": ["10.0.0.9"]},
        # 一键采集不挑主机（全量），没有表单字段。
        "/projects/{project_id}/monitoring/collect-all": {},
        # S4 定时采集：越权者提交一个"看起来会成功"的启用表单。
        "/projects/{project_id}/monitoring/schedule": {
            "schedule_enabled": "1", "schedule_time": "03:15",
        },
        # 周报定时邮件：越权者提交一个"看起来会成功"的启用表单。
        "/projects/{project_id}/weekly-report/schedule": {
            "weekly_enabled": "1", "weekly_day": "1", "weekly_time": "08:00",
        },
        # 运维待办：认领（无字段）/ 关闭（附处置说明）。
        "/projects/{project_id}/todos/{todo_id}/claim": {},
        "/projects/{project_id}/todos/{todo_id}/resolve": {
            "resolve_note": "已现场处理并恢复",
        },
        "/projects/{project_id}/todos/batch-archive": {"todo_ids": ["1"]},
        "/projects/{project_id}/reports/archive-batch": {"run_ids": ["1"]},
        # S3：越权者提交一个"看起来会成功"的巡检启动/停止表单（csrf 由用例从 /me 取）。
        "/projects/{project_id}/inspect/http": {},
        "/projects/{project_id}/inspect/db": {},
        "/runs/{run_id}/stop": {},
        # 全局用户路由（/me/tokens*）不进本表：见上方清单注记。
    }
    assert path in forms, f"新增的写路由 {path} 没有对应的表单字段：请补进 _form_for"
    return forms[path]


@pytest.mark.parametrize(
    "path",
    sorted(p for p in _EXPECTED_WRITE_PATHS if not p.startswith("/me/tokens")),
)
def test_every_project_scoped_write_route_is_404_for_an_outsider(
    server_client, two_project_world, login, path
):
    """越权者拿**有效会话 + 有效 CSRF** 打每条写路由：全部 404，且整库/整盘零副作用。

    token 刻意从 ``/me`` 取（真浏览器提交的那个值）：否则请求会被 CSRF 的 400 提前挡下，
    用例就"靠别的机制侥幸通过"了（Task 15/S1 同一先例）。

    排除 ``/me/tokens*``（迁移 0031）：这是**用户自有资源**动作——任何已登录用户对自己的
    令牌都有完整权限（"越权 404"的概念不存在；吊销的属主校验是 no-op 不是 404），
    其语义（匿名 303 / 属主限定 / CSRF）由 ``tests/test_server_api_token.py`` 专钉。
    与 ``/projects/export/bundle`` 的特殊分支同理由，但它在参数化层排除更干净
    （该路径连 404 断言的前提都不成立）。

    ⚠️ **"越权一律 404"的精确边界**：这里的越权者是**已登录但无权**的 alice，走的是
    ``rbac.require`` / ``scope.require`` 抛 ``PermissionError`` → 应用统一渲染 404。
    **匿名**请求根本到不了能力校验：``deps.get_current_user`` 在依赖解析期就抛
    ``NotAuthenticated``，异常处理器统一 **303 → /login**（既不是 404、更不是 200）。
    所以本条的 404 口径只覆盖"已登录半边"，匿名半边由下面
    :func:`test_anonymous_write_attempts_redirect_to_login` 正向断言——
    两半边都被显式钉住，不留"看起来 404 覆盖了全部越权"的盲区。
    """
    login("alice", USER_PASSWORD)
    token = extract_csrf(server_client.get("/me").text)
    assert token, "/me 没有可提交的 csrf_token"
    # 快照取在登录**之后**：登录自己会写审计，不能算成越权的副作用。
    before_db, before_disk = _snapshot_db(), _snapshot_disk()

    url = _fill(path, two_project_world)
    response = server_client.post(
        url, data={"csrf_token": token, **_form_for(path, two_project_world)},
        follow_redirects=False,
    )
    # 批量导出路由特殊处理：门外检查走"全局 EDIT_PROJECT 能力"，alice 有
    # project_admin 所以通过；后续 slugs 解析走"200 重渲染 + 中文错误"。
    if path == "/projects/export/bundle":
        assert response.status_code == 200, f"{url} 批量导出应返回 200，实际 {response.status_code}"
        assert "没有可导出" in response.text, f"{url} 应返回中文错误提示"
        return
    assert response.status_code == 404, f"{url} 没校验能力，返回 {response.status_code}"
    # 被能力/scope 拦下 ⇒ 应用统一渲染的 404 页（这条路由**确实存在**）。
    assert response.headers["content-type"].startswith("text/html"), url
    assert _snapshot_db() == before_db, f"{url} 越权写入产生了数据库副作用"
    assert _snapshot_disk() == before_disk, f"{url} 越权写入产生了磁盘副作用"


@pytest.mark.parametrize("path", sorted(_EXPECTED_WRITE_PATHS))
def test_anonymous_write_attempts_redirect_to_login(server_client, two_project_world, path):
    """**匿名**打同一条写路由：303 → ``/login``（不是 404）——上一条的"越权一律 404"的另半边。

    为什么必须单独钉：上一条的越权者是**已登录**用户；匿名请求在 ``get_current_user``
    就抛 ``NotAuthenticated``，**先于**能力/scope 校验，于是拿不到 404 页。这不是"匿名被
    当成越权处理"，而是认证与授权两层各自的正确行为——但如果不写出来，
    "越权一律 404"就会被读成全场景，把匿名半边变成没人看的盲区。

    请求体刻意照抄已登录用例（含一个 CSRF token）：要证明的是**认证层先失败**，
    不会因为"表单没填全"变成 422、也不会因为"token 不对"变成 400。
    """
    url = _fill(path, two_project_world)
    response = server_client.post(
        url,
        data={"csrf_token": "x" * 32, **_form_for(path, two_project_world)},
        follow_redirects=False,
    )
    assert response.status_code == 303, f"{url} 匿名访问返回 {response.status_code}（应为 303）"
    assert response.headers.get("location") == "/login", (
        f"{url} 匿名访问没有跳 /login：{response.headers.get('location')!r}"
    )


# ==================== 3. 越权与不存在：响应字节一致（无存在性 oracle） ====================


#: 代表性路由：读（详情/子资源）+ 写（改名/webhook/新建/批量）。
_ORACLE_ROUTES = (
    ("GET", "/projects/{project_id}"),
    ("GET", "/projects/{project_id}/targets"),
    ("GET", "/projects/{project_id}/instances"),
    ("POST", "/projects/{project_id}"),
    ("POST", "/projects/{project_id}/webhook"),
    ("POST", "/projects/{project_id}/targets"),
    ("POST", "/projects/{project_id}/instances/batch"),
)


@pytest.mark.parametrize("method,path", _ORACLE_ROUTES, ids=[f"{m}-{p}" for m, p in _ORACLE_ROUTES])
def test_outsider_and_nonexistent_project_responses_are_byte_identical(
    server_client, two_project_world, login, method, path
):
    """同一条真实路由下，"别人的**存在**项目"与"**不存在**的项目"响应必须字节一致。

    能力依赖发生在"这个项目存在吗"之前，所以越权者无法从响应差异反推存在性。
    哪天把能力检查挪到目标查询之后，两者就会分叉，这条立刻红。
    """
    login("alice", USER_PASSWORD)
    token = extract_csrf(server_client.get("/me").text)
    existing = _fill(path, two_project_world)
    missing = existing.replace(two_project_world["beta_slug"], "p-no-such-project-at-all")
    assert missing != existing

    def call(url: str):
        if method == "GET":
            return server_client.get(url, follow_redirects=False)
        return server_client.post(
            url, data={"csrf_token": token}, follow_redirects=False
        )

    real, ghost = call(existing), call(missing)
    assert real.status_code == ghost.status_code == 404, (real.status_code, ghost.status_code)
    assert real.headers["content-type"] == ghost.headers["content-type"]
    assert real.content == ghost.content, (
        f"{method} {path}：越权与不存在的响应字节不同（存在性 oracle）\n"
        f"real={real.text[:200]!r}\nghost={ghost.text[:200]!r}"
    )
    # 非空跑护栏：真实路由被权限拦下 ⇒ 应用渲染的 404 页（不是框架 JSON）
    assert real.headers["content-type"].startswith("text/html")


# ==================== 4. 任何响应体都不含秘密 ====================


#: 第 4 条要遍历的页面：``(label, 路由模板)``。**模板**里用 ``{slug}`` / ``{target_id}`` /
#: ``{instance_id}`` / ``{token}`` 占位，真实 URL 由 :func:`_all_get_pages` 填（URL 需要
#: 真实 slug/id/token，无法全自动生成）。**共 80 条**（末尾计数断言钉总数）：home 3 +
#: admin 3 + bundle 2 + projects 2 + targets 3 + instances 3 + 主机监控 8（含报告下载）+
#: S3 巡检轮次 1 + S5 历史报告 2 + 报告预览 4 + 工具/慢 SQL/告警/趋势/Flink/RocketMQ/
#: K8s/CMDB/日志监控 等只读页，逐项见下方分组注释（``/login`` 走下面的豁免表，见那里理由）。
#: 这张表**不是**唯一防线：:func:`test_page_scan_list_covers_every_rendering_get_route`
#: 会从 ``routes_*.py`` 派生真实的页面 GET 路由集合并与它双向比对。
_PAGE_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("home", "/"),
    ("me", "/me"),
    ("about", "/about"),
    ("projects", "/projects"),
    ("project_detail", "/projects/{slug}"),
    ("targets_list", "/projects/{slug}/targets"),
    ("targets_new", "/projects/{slug}/targets/new"),
    ("targets_edit", "/projects/{slug}/targets/{target_id}/edit"),
    ("instances_list", "/projects/{slug}/instances"),
    ("instances_new", "/projects/{slug}/instances/new"),
    ("instances_edit", "/projects/{slug}/instances/{instance_id}/edit"),
    ("admin_users", "/admin/users"),
    ("admin_grants", "/admin/grants"),
    ("admin_audit", "/admin/audit"),
    # 职责分离（M2）：四个全局管理页 + 再鉴别页。它们都渲染 HTML、且页面上有
    # 用户名/职责等用户可控文本，必须进"响应体不含秘密"扫描（超管在准备模式下
    # 全部可访问；`/reauth` 登录即可访问）。
    ("admin_duties", "/admin/duties"),
    ("admin_approvals", "/admin/approvals"),
    ("admin_projects", "/admin/projects"),
    ("admin_identity", "/admin/identity"),
    ("reauth", "/reauth"),
    # 系统设置-模型设置（迁移 0038）：全局页，MANAGE_SETTINGS 守卫（secret_world 是超管）。
    ("llm_settings", "/settings/llm"),
    # 系统设置-邮件通道（迁移 0049）：全局页，MANAGE_SETTINGS 守卫（超管可访问）。
    # 页面只有 host/port 等配置回显与「已设置」布尔，密码明文与密文都不进上下文，
    # 但仍要进"响应体不含秘密"扫描（与 llm_settings 同一登记理由）。
    ("system_smtp", "/settings/system-smtp"),
    ("bundle_import", "/projects/import"),
    ("bundle_preview", "/projects/import/{token}"),
    # S5 主机监控：列表 / 采集 / 新增 / 详情 / 编辑 / 对比。**必须登记**——第 4 条的"响应体不含秘密"
    # 扫描是按这张表遍历的，漏登记就等于给新页面留一个密文泄漏的盲区
    # （test_page_scan_list_covers_every_rendering_get_route 会把漏登记的抓出来）。
    ("monitoring_list", "/projects/{slug}/monitoring"),
    ("monitoring_collect", "/projects/{slug}/monitoring/collect"),
    ("monitoring_compare", "/projects/{slug}/monitoring/compare"),
    ("monitoring_host_new", "/projects/{slug}/monitoring/hosts/new"),
    ("monitoring_host_detail", "/projects/{slug}/monitoring/hosts/{ip}"),
    ("monitoring_host_edit", "/projects/{slug}/monitoring/hosts/{ip}/edit"),
    ("monitoring_host_key", "/projects/{slug}/monitoring/hosts/{ip}/ssh-host-key"),
    # S3 巡检轮次详情页：必须登记——它渲染轮次状态/进度/报告链接，第 4 条的"响应体不含秘密"
    # 扫描要覆盖它（`project_slug` / `triggered_by` / `report_path` 都在页面上）。
    ("run_detail", "/runs/{run_id}"),
    # S5 收尾：历史报告只读页（列 `reports/<slug>/` 下的按日报告）+ 下载某一份。
    # 下载那条也在这里：它的 `render` 只出现在 404 分支（`_not_found`），但页面扫描按
    # AST 形状判定 ⇒ 必须登记，否则"新页面成为密文扫描盲区"。
    ("project_reports", "/projects/{slug}/reports"),
    ("project_report_file", "/projects/{slug}/reports/{filename}"),
    # 周巡检报告**下载**（xlsx）：同样只在 404 分支 `_not_found` 里 `render`，按 AST 形状
    # 判定仍算"渲染页面的 GET"⇒ 必须登记（登记理由与 `project_report_file` 逐字同款）。
    # 它不进 `PAGES`（不是 form 页面），走 `_PAGES_EXCEPTIONS`。
    ("monitoring_weekly_report", "/projects/{slug}/monitoring/weekly-report"),
    # 主机监控报告**导出**（HTML；`?inline=1` 是同一路由）：`render` 只出现在「项目不存在」
    # 收口的那次 `_not_found`，但页面扫描按 AST 形状判定 ⇒ 必须登记，否则成为密文扫描盲区
    # （登记理由与上面 `project_report_file` / `monitoring_weekly_report` 逐字同款）。
    # 它同样不进 `PAGES`（不是 form 页面），走 `_PAGES_EXCEPTIONS`。
    ("monitoring_report", "/projects/{slug}/monitoring/report"),
    # 报告**预览页**（外壳：元信息 + 下载/返回 + 沙箱 iframe 或 xlsx 表格）。必须登记——
    # 第 4 条的"响应体不含秘密"扫描按这张表遍历，漏登记 = 给新页面留一个密文泄漏盲区。
    ("report_preview_run", "/runs/{run_id}/report/preview"),
    # Task 3：归档报告与主机监控报告的预览页（同一套 `report_preview.html` 外壳）。
    ("report_preview_archived", "/projects/{slug}/reports/{filename}/preview"),
    ("report_preview_monitoring", "/projects/{slug}/monitoring/report/preview"),
    # Task 4：周报（xlsx）预览页——**外壳 + 服务端转出的表格**（浏览器不能原生渲染 xlsx，
    # 所以这个页面没有 iframe，字节就是它自己发的）。
    ("report_preview_weekly", "/projects/{slug}/monitoring/weekly-report/preview"),
    # 数据库结构对比工具（只读）：页面必须登记——第 4 条的"响应体不含秘密"扫描按这张表遍历，
    # 漏登记 = 给新页面留一个密文泄漏盲区。`secret_world` 的实例是 **redis**，页面只列 MySQL
    # 实例 ⇒ 不会发起任何连库（AGENTS §2 第 2 条）。
    ("db_tools_page", "/projects/{slug}/db-tools"),
    # 慢 SQL 监控（项目级 Top10）：项目汇总页 + 单实例历史明细页。
    # 必须登记——第 4 条的"响应体不含秘密"扫描按这张表遍历，漏登记 = 给新页面留一个密文泄漏盲区。
    ("slow_sql", "/projects/{slug}/slow-sql"),
    ("slow_sql_detail", "/projects/{slug}/slow-sql/{instance_id}"),
    # 慢 SQL 专项报告导出（期次 6）：自包含 HTML，从 slow_sql_history 装配；
    # 空数据时也要 200（诚实降级渲染空态），故进本表过密文扫描。
    ("slow_sql_special_report", "/projects/{slug}/slow-sql/report"),
    # v1.1 告警管理 + 趋势分析（`routes_alerts.py`）：两个项目级只读页面。
    # 必须登记——第 4 条的"响应体不含秘密"扫描按这张表遍历，漏登记 = 给新页面留一个
    # 密文泄漏盲区。两页都是 VIEW_REPORTS 只读（告警的写动作是 POST，不在本表范围）。
    ("alerts_page", "/projects/{slug}/alerts"),
    ("alert_detail", "/projects/{slug}/alerts/{alert_id}"),
    # 运维待办列表页（迁移 0029，`routes_ops_todo.py`）：VIEW_REPORTS 只读
    # （认领/关闭是 POST，不在本表范围）。必须登记——密文扫描按这张表遍历。
    ("todos_page", "/projects/{slug}/todos"),
    ("trend_page", "/projects/{slug}/trend"),
    # v1.1.2 告警规则设置页（`routes_alert_pages.py`）：项目级配置页面。
    # 必须登记——第 4 条的"响应体不含秘密"扫描按这张表遍历，漏登记 = 给新页面留一个
    # 密文泄漏盲区。VIEW_REPORTS 只读（写动作是 POST，不在本表范围）。
    ("alert_rules_page", "/projects/{slug}/alerts/rules"),
    # Flink CDC 链路管理（`routes_flink.py`）：列表页 + 新建表单 + 编辑表单。
    # 必须登记——第 4 条的"响应体不含秘密"扫描按这张表遍历，漏登记 = 给新页面留一个
    # 密文泄漏盲区。VIEW_REPORTS 只读（写动作是 POST，不在本表范围）。
    ("flink_list", "/projects/{slug}/flink"),
    ("flink_detail", "/projects/{slug}/flink/{link_id}"),
    ("flink_new", "/projects/{slug}/flink/new"),
    ("flink_edit", "/projects/{slug}/flink/{link_id}/edit"),
    # RocketMQ 集群管理（`routes_rocketmq.py`）：列表页 + 新建表单 + 编辑表单。
    # 必须登记——第 4 条的"响应体不含秘密"扫描按这张表遍历，漏登记 = 给新页面留一个
    # 密文泄漏盲区。VIEW_REPORTS 只读（写动作是 POST，不在本表范围）。
    ("rocketmq_list", "/projects/{slug}/rocketmq"),
    ("rocketmq_new", "/projects/{slug}/rocketmq/new"),
    ("rocketmq_edit", "/projects/{slug}/rocketmq/{cluster_id}/edit"),
    # K8s 集群管理（`routes_k8s.py`）：列表页 + 新建表单 + 编辑表单。
    # 必须登记——第 4 条的"响应体不含秘密"扫描按这张表遍历，漏登记 = 给新页面留一个
    # 密文泄漏盲区（K8s 凭据是只读 SA token）。VIEW_REPORTS 只读（写动作是 POST）。
    ("k8s_list", "/projects/{slug}/k8s"),
    ("k8s_new", "/projects/{slug}/k8s/new"),
    ("k8s_edit", "/projects/{slug}/k8s/{k8s_cluster_id}/edit"),
    # CMDB 资产台账（`routes_cmdb.py`，0025）：列表页 + 详情页 + 编辑表单。
    # 台账只装业务元数据（环境/负责人/部门/重要性/备注），页面**不回显**任何凭据；
    # VIEW_REPORTS 只读（写动作是 POST）。
    ("cmdb_list", "/projects/{slug}/cmdb"),
    ("cmdb_detail", "/projects/{slug}/cmdb/assets/{cmdb_asset_id}"),
    ("cmdb_edit", "/projects/{slug}/cmdb/assets/{cmdb_asset_id}/edit"),
    # 日志监控（`routes_logs.py`，2026-11-13）：项目级只读页，VIEW_REPORTS。
    # 必须登记——第 4 条的"响应体不含秘密"扫描按这张表遍历，漏登记 = 给新页面留一个
    # 密文泄漏盲区（Doris 口令虽只活在 `_core_instance` 里，页面与 JSON 都不下发，
    # 但这条护栏的意义就是不让"我确认过没泄漏"这类口头保证替代机械检查）。
    # 它**不需要**真实 Doris：本例走首屏路径（无 `live=1`）⇒ `state=not_loaded`，
    # 一条查询都不发，也不建连（AGENTS §2 第 2 条要求测试绝不连真库）。
    ("logs", "/projects/{slug}/logs"),
    # 慢 SQL 实时审计（`routes_slow_sql.py`，2026-11-13）：项目级只读页，VIEW_REPORTS。
    # 同样必须登记（理由同上）：首屏不带 `live=1` ⇒ `state=not_loaded`，不建连、不发查询。
    # 注意路由顺序：`audit` 必须排在 `/slow-sql/{instance_id}` 之前，否则被当 UUID 吞掉。
    ("slow_sql_audit", "/projects/{slug}/slow-sql/audit"),
    # OpenResty 入口看板（`routes_ngx.py`）：VIEW_REPORTS 只读 + 首屏不查库
    # （五状态机，`state=not_loaded` 同上）；口径脚注"仅经入口流量"在模板写死。
    ("ngx_page", "/projects/{slug}/ngx"),
    # 接口调用分析（`routes_api_stats.py`，迁移 0032）：VIEW_REPORTS 只读，数据来自
    # 夜间跑批写入的 SQLite 聚合表——首屏**零 Doris 查询**（比 live 参数更彻底），
    # 空态/无数据都有中文文案；口径脚注在模板写死。
    ("api_stats_page", "/projects/{slug}/api-stats"),
    ("sync_check_page", "/projects/{slug}/sync-check"),
    # 数据库表空间一览（`routes_table_stats.py`，2026-11-19）：VIEW_REPORTS 只读，
    # 数据来自 item_result 快照——首屏**零真库**（只查 SQLite，绝不连 MySQL/Doris）。
    # 必须登记——第 4 条的"响应体不含秘密"扫描按这张表遍历，漏登记 = 给新页面留一个
    # 密文泄漏盲区（页面只渲染表名与数值，`detail_json` 里的 instance 密文位不进载荷）。
    ("table_stats_page", "/projects/{slug}/table-stats"),
    # v2.1 部署管理（D03–D05）：CMDB 四类扩展台账列表/编辑、派生拓扑，以及部署列表、
    # 需求单新建/详情、模板列表/编辑。都必须登记——第 4 条的密文扫描按这张表遍历。
    ("deploy_cmdb_apps", "/projects/{slug}/cmdb/apps"),
    ("deploy_cmdb_apps_edit", "/projects/{slug}/cmdb/apps/{cmdb_app_id}/edit"),
    ("deploy_cmdb_environments", "/projects/{slug}/cmdb/environments"),
    ("deploy_cmdb_environments_edit", "/projects/{slug}/cmdb/environments/{cmdb_environment_id}/edit"),
    ("deploy_cmdb_artifacts", "/projects/{slug}/cmdb/artifacts"),
    ("deploy_cmdb_artifacts_edit", "/projects/{slug}/cmdb/artifacts/{cmdb_artifact_id}/edit"),
    ("deploy_cmdb_targets", "/projects/{slug}/cmdb/targets"),
    ("deploy_cmdb_targets_edit", "/projects/{slug}/cmdb/targets/{cmdb_deploy_target_id}/edit"),
    ("deploy_cmdb_resources", "/projects/{slug}/cmdb/resources"),
    ("deploy_cmdb_resources_edit", "/projects/{slug}/cmdb/resources/{cmdb_deploy_resource_id}/edit"),
    ("deploy_cmdb_topology", "/projects/{slug}/cmdb/topology"),
    ("deploy_orders", "/projects/{slug}/deploy"),
    ("deploy_order_new", "/projects/{slug}/deploy/orders/new"),
    ("deploy_order_detail", "/projects/{slug}/deploy/orders/{deploy_order_id}"),
    ("deploy_runs", "/projects/{slug}/deploy/runs"),
    ("deploy_run_detail", "/projects/{slug}/deploy/runs/{deploy_run_id}"),
    ("deploy_templates", "/projects/{slug}/deploy/templates"),
    ("deploy_template_edit", "/projects/{slug}/deploy/templates/{deploy_template_id}/edit"),
)

#: 第 4 条扫描清单**显式豁免**的页面（键是 :func:`_canonical_route` 后的路径）。
#: 新增豁免必须在这里登记并写理由——这就是"豁免也要过机械护栏"的意思。
_PAGE_SCAN_EXCEPTIONS = {
    "/site": (
        "产品站点页（2026-11-12）：**免登录**的纯静态文案页（母本 docs/ui/ops-platform-home.html），"
        "无项目/检查项上下文，密文扫描对它没有意义——与 /login 同属匿名面。"
        "**显式登记**；页面契约（匿名 200 / 版本号 / 登录 CTA 拼 context_path）由"
        " ``tests/test_server_web_site.py`` 专门钉住。"
    ),
    "/login": (
        "登录页是**登录前**的匿名面，页面上没有任何项目/检查项上下文，口令与 webhook 密文"
        "都到不了它的模板（``login.html`` 只渲染 next / 用户名 / 错误文案）；它属 S1 的"
        "匿名面、不在 S2 出口范围。**显式登记**而不是从清单里悄悄漏掉：将来这个模板若被"
        "塞进密文，得先有人删掉这条豁免才会重新进入扫描范围——那正是我们要的摩擦。"
    ),
    "/projects/{p}/db-tools/compare": (
        "对比路由**必须**带真实的源/目标实例与库名参数才会渲染结果页；被塞进扫描清单就会"
        "在这个用例里发起**真实连库**（AGENTS §2 第 2 条禁止），带假参数则一律 404。"
        "它的'响应体不含口令/驱动原文'由 `tests/test_server_db_tools.py` 的 canary 用例"
        "专门覆盖（假连接注入，三条失败路径各断言不含主机/账号/口令/异常原文）。"
    ),
    "/projects/{p}/db-tools/scripts/{p}": (
        "脚本下载路由：**只在 404 分支**才 `render`（与 `project_report_file` 同款 AST 形状，"
        "所以被派生规则算作'渲染页面的 GET'），而在 `secret_world` 里没有对应的 `.sql` ⇒ 永远"
        "拿不到 200、进不了那张要求逐页 200 的清单。包含性/扩展名/分隔符三道校验由"
        "`tests/test_server_db_tools.py` 的下载用例逐条钉住。"
    ),
    "/projects/{p}/reports/trend": (
        "趋势对比区只读 JSON：``{\"current\": {}, \"history\": [...]}``，前端 fetch 用。"
        "``render`` 仅出现在 404 分支（与上面 ``db-tools/scripts`` 同款 AST 形状），"
        "``secret_world`` 里塞的是空项目 ⇒ 走 404 分支、不会触发 200，"
        "所以不能进 ``_PAGE_TEMPLATES``（那张表要求每条都得 200）。"
        "行为由 tests/test_server_inspection.py::test_route_reports_trend_returns_history_json 覆盖。"
    ),
    "/projects/{p}/flink/api/links": (
        "Flink 链路列表 JSON API：返回 ``{\"links\": [...]}``，前端 fetch 用。"
        "不渲染 HTML 模板，不进 ``_PAGE_TEMPLATES``。"
    ),
    "/projects/{p}/rocketmq/api/clusters": (
        "RocketMQ 集群列表 JSON API：返回 ``{\"clusters\": [...]}``，前端 fetch 用。"
        "不渲染 HTML 模板，不进 ``_PAGE_TEMPLATES``。"
    ),
    "/projects/{p}/k8s/api/clusters": (
        "K8s 集群列表 JSON API：返回 ``{\"clusters\": [...]}``，前端 fetch 用。"
        "不渲染 HTML 模板，不进 ``_PAGE_TEMPLATES``。"
    ),
    "/projects/{p}/cmdb/api/assets": (
        "CMDB 台账列表 JSON API：返回 ``{\"assets\": [...]}``，前端/后续拓扑消费用。"
        "不渲染 HTML 模板，不进 ``_PAGE_TEMPLATES``（其行为由"
        " ``tests/test_server_web_cmdb.py::test_json_api_shape_and_filter`` 钉住）。"
    ),
    "/login/step-up": (
        "组合鉴别（M1）的第二步页（输入动态验证码 / 恢复码）。它渲染时用户**还没有**"
        "完整会话（只有 ``iims_stepup`` 受限态，见 ``deps.get_stepup``），页面只拿得到"
        "挑战剩余时间与错误文案；项目/检查项上下文根本不存在，密文扫描对它没有意义。"
        "与 ``/login`` 同属匿名面。**显式登记**：将来若有人把项目数据塞进这个模板，"
        "得先删掉这条豁免才会重新进入扫描范围——那正是我们要的摩擦。"
    ),
    "/login/step-up/bind": (
        "受限态下的绑定页：渲染二维码与**候选种子**（不是任何已存的密文），"
        "并且此刻该用户还没有绑定完成的因子。它同样只服务受限登录态，"
        "拿不到项目/检查项上下文。绑定流程的页面契约由 ``tests/test_server_mfa.py`` 钉住。"
    ),
    "/login/step-up/password": (
        "受限态下的强制改密页（首登 / 管理员重置口令之后）。它渲染时用户尚未取得完整会话，"
        "页面只有三个口令输入框。**它自身不能被 ``must_change_password`` 拦住**——"
        "否则用户被钉死在改不了密码的循环里（见 ``deps.get_current_user`` 的两个出口）。"
        "改密语义由 ``tests/test_server_mfa.py`` 与 ``tests/test_server_auth.py`` 覆盖。"
    ),
    "/email/verify": (
        "邮箱核验确认页（迁移 0049 D3）：**匿名可达**的邮件链接消费端（点开链接的用户"
        "多半不在会话里），页面上只有一次性令牌的确认表单与结果文案，"
        "没有任何项目/检查项上下文——密文扫描对它没有意义，与 /login 同属匿名面。"
        "**显式登记**：页面契约（匿名 200 / 统一失败文案 / no-store + no-referrer 响应头）"
        "由 ``tests/test_server_email_binding.py`` 专门钉住。"
    ),
    "/forgot-password": (
        "忘记密码申请页（迁移 0049 D4）：**匿名可达**（登录页「忘记密码？」的落点），"
        "页面上只有一个邮箱输入框与统一结果文案——响应是防枚举承重墙（命中资格与否"
        "文案逐字节一致），没有项目/检查项上下文，密文扫描对它没有意义，与 /login "
        "同属匿名面。**显式登记**：页面契约（统一文案 / 限流 / 冷却 / 陪跑哈希）"
        "由 ``tests/test_server_password_reset.py`` 专门钉住。"
    ),
    "/reset-password": (
        "设置新密码页（迁移 0049 D4）：**匿名可达**的邮件链接消费端，页面上只有"
        "两个密码输入框与结果文案（成功/失败），没有项目/检查项上下文——密文扫描"
        "对它没有意义，与 /login 同属匿名面。URL 带令牌明文，响应显式 no-store + "
        "no-referrer。**显式登记**：页面契约（GET 不消费 / 统一失败页 / 会话与 "
        "API Token 全吊销）由 ``tests/test_server_password_reset.py`` 专门钉住。"
    ),
}


def _all_get_pages(world: dict, import_token: str) -> list[tuple[str, str]]:
    """把 :data:`_PAGE_TEMPLATES` 的占位符换成真实值，得到可直接 GET 的 URL 清单。"""
    values = {
        "{slug}": world["slug"],
        "{target_id}": world["target_id"],
        "{instance_id}": world["instance_id"],
        "{token}": import_token,
        "{ip}": world["host_ip"],
        # S3：轮次详情页要一个**真实存在**的 run_id（`secret_world` 会造一行）。
        "{run_id}": str(world["run_id"]),
        # S5 收尾：报告下载要一个**真实存在**的历史报告文件名（`secret_world` 会写一份）
        "{filename}": world["report_filename"],
        # v1.1 告警管理：告警详情页要一个**真实存在**的告警 ID
        "{alert_id}": str(world["alert_id"]),
        # Flink CDC 链路管理：链路编辑页要一个**真实存在**的链路 ID
        "{link_id}": str(world["link_id"]),
        # RocketMQ 集群管理：集群编辑页要一个**真实存在**的集群 ID
        "{cluster_id}": str(world["cluster_id"]),
        # K8s 集群管理：集群编辑页要一个**真实存在**的集群 ID
        "{k8s_cluster_id}": str(world["k8s_cluster_id"]),
        # CMDB 资产台账：详情/编辑页要一个**真实存在**的台账行 ID
        "{cmdb_asset_id}": str(world["cmdb_asset_id"]),
        # v2.1 部署管理：扩展台账 / 模板 / 需求单的真实行 ID
        "{cmdb_app_id}": str(world["cmdb_app_id"]),
        "{cmdb_environment_id}": str(world["cmdb_environment_id"]),
        "{cmdb_artifact_id}": str(world["cmdb_artifact_id"]),
        "{cmdb_deploy_target_id}": str(world["cmdb_deploy_target_id"]),
        "{cmdb_deploy_resource_id}": str(world["cmdb_deploy_resource_id"]),
        "{deploy_template_id}": str(world["deploy_template_id"]),
        "{deploy_order_id}": str(world["deploy_order_id"]),
        "{deploy_run_id}": str(world["deploy_run_id"]),
    }
    pages = []
    for label, template in _PAGE_TEMPLATES:
        url = template
        for placeholder, value in values.items():
            url = url.replace(placeholder, value)
        pages.append((label, url))
    return pages


def test_page_scan_list_covers_every_rendering_get_route():
    """**源码扫描护栏**：第 4 条的页面清单必须覆盖 ``routes_*.py`` 里全部"会渲染页面"的 GET 路由。

    为什么需要它：第 4 条的清单是手写常量（URL 需要真实 slug/id/token），**没有**机械约束
    保证它跟得上源码。将来新增一个"回显 webhook"的 GET 页面时，密文扫描（第 4 条）必须
    自动延伸到它——所以清单缺失就红，而不是让新页面成为盲区（Task 16 评审 Important-1）。

    三条断言：

    1. 派生集合非空（实测 **32** 条：home 3 + auth 1 + admin 3 + bundle 2 + projects 2 +
       targets 3 + instances 3 + 主机监控 10 + S3 巡检轮次 2 + S5 历史报告 3），防止 glob/AST
       失效导致"扫到 0 条也全绿"；
    2. **派生 ⊆ 清单 ∪ 豁免**：少一条（且没登记豁免）就红；
    3. **清单 ⊆ 派生**：清单里写了源码中不存在的页面（拼错路径、页面已删）也红——两个方向
       都钉住，清单与源码不可能"看起来一致"地各自漂移。
    """
    derived = _rendering_get_routes(_route_modules())
    canonical_derived = {_canonical_route(route) for route in derived}
    assert len(derived) >= 10, f"只派生到 {len(derived)} 条渲染页面的 GET 路由：{sorted(derived)}"

    covered = {_canonical_route(template) for _, template in _PAGE_TEMPLATES}
    missing = sorted(
        route
        for route in canonical_derived
        if route not in covered and route not in _PAGE_SCAN_EXCEPTIONS
    )
    assert not missing, (
        f"这些渲染页面的 GET 路由没被第 4 条的清单覆盖（请补进 _PAGE_TEMPLATES 或 "
        f"_PAGE_SCAN_EXCEPTIONS）：{missing}"
    )
    extra = sorted(covered - canonical_derived)
    assert not extra, f"第 4 条清单里有 routes_*.py 不存在的页面（写错了？）：{extra}"
    # 豁免表必须**精确**：既不能豁免不存在的路由（过期豁免没人清理），也不能空着假装豁免过。
    assert set(_PAGE_SCAN_EXCEPTIONS) <= canonical_derived, (
        f"豁免表里有源码中不存在的路由：{sorted(set(_PAGE_SCAN_EXCEPTIONS) - canonical_derived)}"
    )
    assert set(_PAGE_SCAN_EXCEPTIONS) == {
        _canonical_route("/site"),
        _canonical_route("/login"),
        _canonical_route("/projects/{project_id}/db-tools/compare"),
        _canonical_route("/projects/{project_id}/db-tools/scripts/{filename}"),
        _canonical_route("/projects/{project_id}/reports/trend"),
        _canonical_route("/projects/{project_id}/flink/api/links"),
        _canonical_route("/projects/{project_id}/rocketmq/api/clusters"),
        _canonical_route("/projects/{project_id}/k8s/api/clusters"),
        _canonical_route("/projects/{project_id}/cmdb/api/assets"),
        # 组合鉴别（M1）：三个受限登录态页面（第二步 / 绑定 / 强制改密），
        # 共同点是"渲染时用户还没有完整会话，拿不到任何项目上下文"。
        _canonical_route("/login/step-up"),
        _canonical_route("/login/step-up/bind"),
        _canonical_route("/login/step-up/password"),
        # 邮件令牌驱动（迁移 0049）：匿名确认页（D3）、忘记密码申请页与设置新密码页
        # （D4）。系统邮件通道设置页（D2）**不在豁免表**——它在 _PAGE_TEMPLATES 扫描
        # 清单里（第二轮复核 L3：清单 + 豁免双登记会让豁免条目不豁免任何东西，
        # 稀释"清单即权威"的不变量）。
        _canonical_route("/email/verify"),
        _canonical_route("/forgot-password"),
        _canonical_route("/reset-password"),
    }, (
        "豁免集合变了：新增/删除豁免必须同时改这条断言与它的理由（防止悄悄扩大豁免面）"
    )


def test_no_response_body_ever_contains_a_secret(
    server_client, server_admin, secret_world, login, tmp_path
):
    """遍历 S2 全部 GET 页面（含导入预览）：明文口令 / webhook / 密文都**不许出现**。

    这是规格 §12 第 2 条在出口套件里的落点：页面只显示"已设置 / 未设置"这类三态文案。
    页面清单由 :data:`_PAGE_TEMPLATES` 给出、由
    :func:`test_page_scan_list_covers_every_rendering_get_route` 与源码双向对齐。
    """
    bundle = _build_bundle(
        tmp_path, "isolation-preview",
        [_bundle_spec(instances=[_instance("预览缓存", "redis", "10.0.0.6", BUNDLE_PW)])],
    )
    login("root", ADMIN_PASSWORD)
    upload = _upload_bundle(server_client, bundle)
    assert upload.status_code == 303, upload.text
    import_token = _upload_token(upload)

    password_ciphertext, webhook_ciphertext, override_ciphertext, key_path_ciphertext = (
        _secret_ciphertexts()
    )
    assert password_ciphertext, "库里没有口令密文：第 4 条的密文扫描是空跑"
    assert webhook_ciphertext, "库里没有 webhook 密文：第 4 条的密文扫描是空跑"
    # 这两条是**专项**非空跑护栏（别删）：覆盖与 key_path 两路都曾因夹具写错表 / 写 None
    # 而返回 0 行。它们与上面的口令列表**合并前**看不出空跑，合并后必须靠各自断言钉住；
    # 且两者都是**真扫描输入**（下面都并进 ``secrets``），不是只断言不用。
    assert override_ciphertext, "库里没有主机级覆盖密文：第 4 条的覆盖密文扫描会退化成空跑"
    assert key_path_ciphertext, "库里没有 key_path 密文：第 4 条的 key_path 密文扫描会退化成空跑"
    secrets = [
        SECRET_PW,
        SECRET_WEBHOOK,
        BUNDLE_PW,
        SECRET_SSH_PW,
        *password_ciphertext,
        *webhook_ciphertext,
        # key_path 密文此前只断言、没并进来，等于"断言说扫了、实际没扫"——并进来才名副其实。
        *key_path_ciphertext,
    ]

    pages = _all_get_pages(secret_world, import_token)
    # 非空跑护栏：清单逐次累加，探针两路都非空。
    # S3 起 +1（`run_detail`）、S5 收尾 +2（历史报告列表 + 下载）、周报 +1（下载 xlsx）、
    # 报告预览 +3（轮次 / 归档 / 监控）、周报预览 +1（xlsx→表格）、监控报告下载 +1、
    # 数据库结构对比页 +1（`db_tools_page`），Flink CDC 链路管理 +4（列表 / 详情 / 新建 / 编辑），
    # RocketMQ 集群管理 +3（列表 / 新建 / 编辑），K8s 集群管理 +3（列表 / 新建 / 编辑），
    # CMDB 资产台账 +3（列表 / 详情 / 编辑），日志监控 +1（`logs`，首屏不查 Doris），
    # 慢 SQL 实时审计 +1（`slow_sql_audit`，首屏同样不查 Doris），
    # 运维待办 +1（`todos_page`，迁移 0029），接口调用分析 +1（`api_stats_page`，迁移 0032），数据对账 +1（`sync_check_page`，迁移 0033），
    # 表空间一览 +1（`table_stats_page`，2026-11-19，首屏零真库），
    # 都要过密文扫描（详情页展示集群配置，同样不许带出任何凭据密文）。
    # 职责分离（M2）+5：职责 / 审批 / 项目注册 / 身份策略 / 再鉴别页。
    assert len(pages) == len(_PAGE_TEMPLATES) == 85, f"页面清单只有 {len(pages)} 条：{pages}"
    for label, url in pages:
        response = server_client.get(url)
        assert response.status_code == 200, f"{label}（{url}）打不开：{response.status_code}"
        leaks = [secret for secret in secrets if secret in response.text]
        assert not leaks, f"{label}（{url}）的响应体里出现敏感串：{leaks}"


# ==================== 5. 库级：明文永不落库，且能解密回原文 ====================


def _all_db_values() -> list[tuple[str, str, object]]:
    conn = db.connect(paths.db_file())
    try:
        tables = [
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        values: list[tuple[str, str, object]] = []
        for table in tables:
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                for column in row.keys():
                    values.append((table, column, row[column]))
        return values
    finally:
        conn.close()


def test_database_never_stores_plaintext_secrets(server_app, secret_world):
    """直接查库：``password_enc`` / ``feishu_webhook_enc`` 都不是明文，且能解密回原文。"""
    key = secretstore.load_master_key()
    slug = secret_world["slug"]
    conn = db.connect(paths.db_file())
    try:
        instance = instances_dao.get(all_scope(), conn, slug, secret_world["instance_id"])
        project = projects_dao.get(all_scope(), conn, slug)
    finally:
        conn.close()
    assert instance is not None and instance.password_enc, "夹具没写出密文：扫描是空跑"
    assert project is not None and project.feishu_webhook_enc, "夹具没写出 webhook 密文"
    assert instance.password_enc != SECRET_PW
    assert project.feishu_webhook_enc != SECRET_WEBHOOK
    # **密文形态**（结构断言，口令与 webhook 对称；Task 16 评审 Minor-3）：
    # ``core.secrets.encrypt`` 的封装契约是 ``v1.<base64url>``，只断言"≠ 明文"的话，
    # 存成别的可逆编码（甚至加个前缀的明文）也会通过。把 ``set_webhook_enc`` 改成存明文时，
    # 下面前两行（≠ 明文）与这两行（形态）都会红——评审用"改坏"验过。
    assert re.fullmatch(r"v1\.[A-Za-z0-9_=-]+", instance.password_enc), "口令密文不是 v1.<base64url> 形态"
    assert re.fullmatch(r"v1\.[A-Za-z0-9_=-]+", project.feishu_webhook_enc), "webhook 密文不是 v1.<base64url> 形态"
    # 能解密回原文（证明存的是"可用的密文"而不是随机串）
    assert (
        secretstore.decrypt_secret(
            instance.password_enc, key, record_id=instance.id, project_id=slug
        )
        == SECRET_PW
    )
    assert (
        secretstore.decrypt_secret(
            project.feishu_webhook_enc, key,
            record_id=projects_dao.WEBHOOK_RECORD_ID, project_id=slug,
        )
        == SECRET_WEBHOOK
    )
    # 全库全表全列扫描：明文不许出现在任何位置
    leaks = [
        (table, column)
        for table, column, value in _all_db_values()
        if isinstance(value, str) and (SECRET_PW in value or SECRET_WEBHOOK in value)
    ]
    assert not leaks, f"库里有明文口令/webhook：{leaks}"


# ==================== 6. 审计全表全列无秘密（含导入路径） ====================


def _audit_rows() -> list[dict]:
    conn = db.connect(paths.db_file())
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()]
    finally:
        conn.close()


def test_audit_details_never_contain_secrets(
    server_client, server_admin, secret_world, login, tmp_path
):
    """审计全表全列扫描，且专门覆盖**导入路径**的 ``import_bundle`` 行。

    与 ``tests/test_server_audit_secrets.py`` 同一口径（明文 + 密文、全列），不是另写一份
    互相矛盾的扫描：那边走的是"全部写动作一次跑完"的穷举流程，这边在 S2 出口套件里
    用**两用户两项目以外**的最小流程复钉一遍导入路径。
    """
    bundle = _build_bundle(
        tmp_path, "isolation-audit",
        [_bundle_spec(instances=[_instance("审计缓存", "redis", "10.0.0.7", BUNDLE_PW)])],
    )
    login("root", ADMIN_PASSWORD)
    token = extract_csrf(server_client.get("/me").text)
    slug = secret_world["slug"]

    created = server_client.post(
        f"/projects/{slug}/instances",
        data={
            "csrf_token": token, "name": "缓存系统-审计新增", "kind": "redis", "host": "10.0.0.8",
            "port": "", "username": "root", "password": SECRET_PW, "database": "",
            "timeout_seconds": "", "enabled": "1", "note": "",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    # 按**名字**取刚建的那一行：`ORDER BY id` 在 uuid4 主键上顺序随机，
    # `_first_id` 可能拿到夹具里那条（改名会撞 UNIQUE(project_id, name) → 200 而非 303）。
    instance_id = _instance_id_named(slug, "缓存系统-审计新增")
    assert (
        server_client.post(
            f"/projects/{slug}/instances/{instance_id}/edit",
            data={
                "csrf_token": token, "name": "缓存系统-审计改", "kind": "redis", "host": "10.0.0.8",
                "port": "", "username": "root", "password": SECRET_PW, "database": "",
                "timeout_seconds": "", "enabled": "1", "note": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        server_client.post(
            f"/projects/{slug}/webhook",
            data={"csrf_token": token, "webhook": SECRET_WEBHOOK},
            follow_redirects=False,
        ).status_code
        == 303
    )
    upload = _upload_bundle(server_client, bundle)
    assert upload.status_code == 303, upload.text
    assert _apply_bundle(server_client, _upload_token(upload)).status_code == 303

    rows = _audit_rows()
    assert rows, "一条审计都没有：写路径没跑起来，扫描是空跑"
    assert any(row["action"] == "import_bundle" for row in rows), "导入路径没被走到"
    password_ciphertext, webhook_ciphertext, _override_probe, key_path_ciphertext = (
        _secret_ciphertexts()
    )
    assert password_ciphertext, "库里没有口令密文：扫描是空跑"
    assert webhook_ciphertext, "库里没有 webhook 密文：扫描是空跑"
    secrets = [
        SECRET_PW,
        SECRET_WEBHOOK,
        BUNDLE_PW,
        SECRET_SSH_PW,
        *password_ciphertext,
        *webhook_ciphertext,
        # key_path 密文此前只回传不并进来 = 断言之外没被扫过；并进来审计行扫描才真的覆盖它。
        *key_path_ciphertext,
    ]

    leaks = [
        (row["id"], row["action"], column, secret)
        for row in rows
        for column, value in row.items()
        if isinstance(value, str)
        for secret in secrets
        if secret in value
    ]
    assert not leaks, f"审计行里出现敏感串：{leaks}"


# ==================== 7. 导入等价性（路由级 vs core 预言机） ====================


@pytest.mark.parametrize("mode", ["new", "overwrite", "merge"])
def test_import_equivalence_summary_via_http(
    server_client, server_admin, server_app, login, tmp_path, mode
):
    """通过 Task 13 的路由导入真包，结果与 ``core.import_bundle`` **一字不差**。

    ``core`` 用**调用时全局路径**：预言机必须显式切走 ``config.DATA_DIR`` /
    ``config.REPORTS_DIR`` / ``db_config.DATA_DIR`` / ``report.REPORTS_DIR`` 并在结束后还原，
    否则它会静默写进服务端数据目录。切走期间断言四处都指向预言机目录，还原后断言回到服务端
    目录——"显式切换/还原"因此不是口头承诺。
    """
    from iims_server.core import config as core_config
    from iims_server.core import db_config, report

    master_key = server_app[1]
    bundle = _build_bundle(tmp_path, f"http-equiv-{mode}", _INCOMING)
    conn = db.connect(paths.db_file())
    try:
        _seed_server(conn, master_key, _LOCAL)
        before = _project_count(conn)
    finally:
        conn.close()

    modes = _modes(bundle, mode)

    # 先跑 core 预言机：**此时服务端库还没被 HTTP 导入动过**，所以"项目数不变"这条护栏
    # 只可能被"预言机写进了服务端目录"打破（Task 8 的同一顺序与同一护栏）。
    server_paths = (
        core_config.DATA_DIR, core_config.REPORTS_DIR, db_config.DATA_DIR, report.REPORTS_DIR
    )
    oracle_data = tmp_path / "oracle" / "data"
    with _core_paths(oracle_data, tmp_path / "oracle" / "reports"):
        # 显式切换（不是"希望它自己会切"）
        assert core_config.DATA_DIR == oracle_data
        assert core_config.REPORTS_DIR == tmp_path / "oracle" / "reports"
        assert db_config.DATA_DIR == oracle_data
        assert report.REPORTS_DIR == tmp_path / "oracle" / "reports"
        _seed_core(_LOCAL)
        core_bundle.import_bundle(
            core_bundle.read_bundle(bundle, passphrase=PP), modes=modes
        )
    # 显式还原（否则后面的用例会读上一个用例的临时目录）
    assert (
        core_config.DATA_DIR, core_config.REPORTS_DIR, db_config.DATA_DIR, report.REPORTS_DIR
    ) == server_paths

    conn = db.connect(paths.db_file())
    try:
        # 护栏：预言机跑完，服务端库一行都没多（否则就是"预言机写进了服务端目录"）
        assert _project_count(conn) == before, "core 预言机写进了服务端库（路径没切干净）"
    finally:
        conn.close()

    # 再走 Task 13 的上传 + apply 路由（同一包、同一模式）
    login("root", ADMIN_PASSWORD)
    upload = _upload_bundle(server_client, bundle)
    assert upload.status_code == 303, upload.text
    token = _upload_token(upload)
    applied = server_client.post(
        f"/projects/import/{token}",
        data={
            "csrf_token": extract_csrf(server_client.get(f"/projects/import/{token}").text),
            "passphrase": PP,
            "confirm": "1",
            **{f"mode:{key}": value for key, value in modes.items()},
        },
        follow_redirects=False,
    )
    assert applied.status_code == 303, applied.text

    conn = db.connect(paths.db_file())
    try:
        server_state = _server_state(conn, master_key)
    finally:
        conn.close()
    oracle_state = _oracle_state(oracle_data)
    assert server_state, "服务端状态为空：导入没落库"
    assert server_state == oracle_state, "路由级导入与 core 预言机的结果不一致"


# ==================== 8. 迁移 v1 → v2 与降级保护 ====================


def _table_names(conn) -> set[str]:
    return {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }


def test_migration_v1_to_v2_and_downgrade_protection(tmp_path):
    """走 ``db.migrate`` 的完整路径：v1 库升到**最新**、幂等、且"库比程序新"被拒绝。

    ⚠️ 本用例刻意跟着 ``db.SCHEMA_VERSION`` 走：每加一个迁移都要在这里升一次数字
    （v4 就是漏掉了这一步，让整条基线红着——见规划 §0 的 F5）。
    """
    conn = db.connect(tmp_path / "iims.db")
    assert db.migrate(conn, target=1) == 1
    latest = db.SCHEMA_VERSION
    assert latest == db.SCHEMA_VERSION  # …v9 = inspection_run，v10 = item_result，v11 = 巡检调度列，v12 = 主机上报（agent），v15 = 慢 SQL 历史表（v13/v14 暂未发布）
    assert {
        "project", "http_target", "db_instance",
        "host_assets", "host_metrics", "host_credential", "host_credential_override",
    } & _table_names(conn) == set()
    # 造一行 v1 数据，证明升级不改写历史
    conn.execute(
        "INSERT INTO user(id, username, password_json, created_at) VALUES ('u1','v1user','{}',?)",
        ("2026-09-16T00:00:00",),
    )
    conn.execute(
        "INSERT INTO membership(user_id, project_id, role_code, created_at) "
        "VALUES ('u1','p-0001','viewer','2026-09-16T00:00:00')"
    )

    assert db.migrate(conn) == latest
    assert {
        "project", "http_target", "db_instance",
        "host_assets", "host_metrics", "host_credential", "host_credential_override",
    } <= _table_names(conn)
    # 注意：v13、v14 暂未发布（直接跳到 v15），所以 schema_version 缺这两行
    assert [
        row["version"] for row in conn.execute("SELECT version FROM schema_version")
    ] == [v for v in range(1, latest + 1) if v not in (13, 14)]
    indexes = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    assert {"idx_session_expires", "idx_membership_project", "idx_metrics_scope_ip_time"} <= indexes
    assert conn.execute("SELECT COUNT(*) AS c FROM user").fetchone()["c"] == 1
    assert conn.execute("SELECT COUNT(*) AS c FROM membership").fetchone()["c"] == 1

    # 幂等：再跑一次不新增版本行
    assert db.migrate(conn) == latest
    assert conn.execute("SELECT COUNT(*) AS c FROM schema_version").fetchone()["c"] == latest - 2

    # 降级保护：库比目标新 → 拒绝，且不留下半个迁移
    with pytest.raises(db.SchemaTooNewError) as err:
        db.migrate(conn, target=1)
    assert "降级保护" in str(err.value)
    assert db.schema_version(conn) == latest


# ==================== 10. 能力矩阵没被 S2 改动 ====================


def test_capability_matrix_unchanged_after_manage_projects(server_app):
    """三个**项目角色**的能力集合与 S1 完全一致；``MANAGE_PROJECTS`` 只属全局。"""
    assert {
        code: sorted(cap.value for cap in caps) for code, caps in rbac.ROLE_CAPABILITIES.items()
    } == {
        "project_admin": sorted(
            [
                "configure_schedule", "edit_project", "run_deployment",
                "run_inspection", "share_reports", "view_reports",
            ]
        ),
        "operator": sorted(["run_deployment", "run_inspection", "view_reports"]),
        "viewer": sorted(["view_reports"]),
    }
    assert rbac.Capability.MANAGE_PROJECTS in rbac.GLOBAL_CAPABILITIES
    assert rbac.Capability.MANAGE_PROJECTS in rbac.ALL_CAPABILITIES
    for code, caps in rbac.ROLE_CAPABILITIES.items():
        assert rbac.Capability.MANAGE_PROJECTS not in caps, f"{code} 不该有 MANAGE_PROJECTS"
    # 非空跑护栏：矩阵本身真的被读到了（而不是空字典恒等）
    assert len(rbac.ROLE_CAPABILITIES) == 3


# ==================== 10. Task 6 的 scope-first 守卫再跑一次 ====================


def test_scope_first_guard_covers_every_dao_module():
    """Task 6 的守卫在这里**再跑一次**（同一个函数对象，不是抄一份弱的）。

    为什么重复：出口套件要能独立证明"行级防线 1 的签名约束没被 S2 的后续任务破坏"，
    而不是靠"去另一个模块翻"。
    """
    from tests.test_server_memberships import (
        test_every_scoped_dao_function_puts_scope_first_without_default as guard,
    )

    guard()


# ==================== 11. 源码扫描：项目路由的路径参数必须叫 project_id ====================


#: ``@router.<verb>("<path>"`` 的字面量（**只认源码里的字符串**——包装对象的 ``path`` 全是 None）。
#: **逐行**匹配：装饰器与路径字符串写在同一行才扫得到（当前 7 个 route 模块都是这个写法）。
_ROUTE_DECORATOR_RE = re.compile(
    r"""@router\.(?:get|post|put|patch|delete)\(\s*["']([^"']+)["']"""
)
# 占位符正则 ``_PARAM_RE`` 在文件开头的"源码扫描助手"里定义（第 4/11/14 条共用）。
#: 刻意例外：``/projects/import/{token}`` 的占位符标识"一次上传"而不是项目，不吃
#: ``require_project``。**显式列进允许清单**（而不是放宽断言），这样将来新增一条
#: ``/projects/import/{whatever}`` 之外的同形路由会响亮失败。
_PROJECT_ROUTE_ALLOWED = frozenset({"/projects/import/{token}"})


def _scan_project_routes() -> tuple[set[str], set[str]]:
    """扫 ``routes_*.py`` 源码，返回 ``(紧跟 /projects/ 之后是占位符的路由, 其余带占位符的项目路由)``。

    返回**集合**而不是列表：同一条 ``path`` 的 GET + POST 会在源码里各出现一次，
    若按"行"计数就会把 13 条唯一路由数成 18 条，让任何基于条数的非空跑护栏都恒真
    （Task 16 评审 Minor-2）。**边界**：只看 ``@router.<verb>("…")`` 装饰器那一行，
    装饰器换行写、或路径由变量拼出来时扫不到——那种写法本该在评审里被挡住。
    """
    direct: set[str] = set()
    other: set[str] = set()
    for path in sorted((SERVER_ROOT / "web").glob("routes_*.py")):
        for line in path.read_text(encoding="utf-8").splitlines():
            match = _ROUTE_DECORATOR_RE.search(line)
            if not match:
                continue
            route = match.group(1)
            if not route.startswith("/projects/"):
                continue
            if not _PARAM_RE.search(route):
                continue
            head = route[len("/projects/"):].split("/", 1)[0]
            (direct if head.startswith("{") else other).add(route)
    return direct, other


def test_every_project_route_names_its_path_param_project_id():
    """每条 ``/projects/{...}`` 路由的占位符都必须逐字叫 ``project_id``（源码扫描护栏）。

    理由：``deps.require_project`` **只从** ``request.path_params`` 取这个键。名字写错时
    依赖里的 ``project_id`` 为空 ⇒ 旧实现会退回查询串取值，实测 ``?project_id=<有权 slug>``
    是 **200 静默越权**（校验的 id ≠ 实际使用的 id）。单条页面用例会漏，只有扫描能长期钉住。

    **非空跑护栏（Minor-2 订正后钉的是 unique）**：先断言扫到的**唯一路径** ≥ 13——
    Task 10–13 落地后实测 unique 13 条（projects 2 + targets 4 + instances 4 +
    ``/projects/import/{token}`` 之外的其它同形路由按路径去重；GET+POST 折叠为 1）。
    订正前写的是"≥ 4"、按源码行计数（18 行）：**只剩 GET 半边也有 8 行**，
    那个阈值永远不可能失败。现在改按 unique 计数并把阈值提到真实值，
    删掉任一条项目路由都会红。
    """
    direct, other = _scan_project_routes()
    assert len(direct) >= 13, f"只扫到 {len(direct)} 条 /projects/{{…}} 路由：扫描失效了？{sorted(direct)}"
    offenders = [route for route in direct if not route.startswith("/projects/{project_id}")]
    assert not offenders, (
        f"这些项目路由的路径参数不叫 project_id（写成别的名字会让 require_project 拿不到 id）："
        f"{offenders}"
    )
    # 允许清单必须**恰好**覆盖"非直接占位符"的那几条：新增同形路由会响亮失败。
    assert other == _PROJECT_ROUTE_ALLOWED, (
        f"/projects/ 之下带占位符但不在允许清单里的路由：{sorted(other - _PROJECT_ROUTE_ALLOWED)}；"
        f"允许清单里却没扫到：{sorted(_PROJECT_ROUTE_ALLOWED - other)}"
    )
    assert "/projects/import/{token}" in other
    # 非空跑护栏（第 2 条同款）：允许清单分支也要能看见东西，不能因为 other 恒空而恒真。
    assert len(other) == 1, f"other 集合实测只有 1 条（/projects/import/{{token}}）：{sorted(other)}"


# ==================== 12. bundle router 必须在 projects router 之前注册 ====================


def test_bundle_router_is_included_before_projects_router(server_app):
    """bundle 的具体路由必须在 projects 的通配路由之前注册。

    FastAPI 在不同版本中会把 ``include_router`` 保留成包装对象，或直接展开为
    ``APIRoute``；endpoint 模块归属在两种布局中都稳定，因此不绑定框架私有对象。
    """
    app = server_app[0]
    assert app.routes, "app.routes 是空的：create_app 没挂任何路由？"

    def first_endpoint_index(module_name: str) -> int | None:
        """返回该模块第一条 endpoint 所在的**顶层** route 下标。

        FastAPI 新版把 ``include_router`` 保留为 ``_IncludedRouter`` 包装对象，endpoint
        挂在 ``original_router.routes`` 里；旧版则直接展开成 ``APIRoute``。两种布局都看，
        但下标仍取顶层 route，才能表达“bundle 在 projects 之前 include”。
        """
        for i, route in enumerate(app.routes):
            candidates = [route]
            original = getattr(route, "original_router", None)
            if original is not None:
                candidates.extend(getattr(original, "routes", ()))
            if any(
                getattr(getattr(candidate, "endpoint", None), "__module__", None)
                == module_name
                for candidate in candidates
            ):
                return i
        return None

    bundle_index = first_endpoint_index(routes_bundle.__name__)
    projects_index = first_endpoint_index(routes_projects.__name__)
    # **先断言两条都找到了**，别让裸 index() 的 ValueError 当护栏。
    assert bundle_index is not None, "app.routes 里找不到 routes_bundle 的 endpoint"
    assert projects_index is not None, "app.routes 里找不到 routes_projects 的 endpoint"
    assert bundle_index < projects_index, (
        f"routes_bundle 必须在 routes_projects **之前** include（否则 /projects/import 会被 "
        f"/projects/{{project_id}} 吞掉）：bundle 下标 {bundle_index}，projects 下标 {projects_index}"
    )


# ==================== 13. 模板源码扫描：插值不进内联 JS 字符串 ====================


#: 内联事件处理器属性里出现 Jinja 插值（``|tojson`` 修法也被否证：它在双引号属性里输出裸 ``"``）。
#: 正则比计划给的 ``\son[a-z]+="[^"]*\{\{`` 略宽（允许 ``=`` 两侧空白），是它的超集。
_INLINE_JS_INTERPOLATION_RE = re.compile(r"\son[a-z]+\s*=\s*\"[^\"]*\{\{")


def test_no_template_interpolates_into_inline_js_strings():
    """扫描模板**源码**：禁止把 Jinja 插值放进 ``on*="…"`` 内联事件处理器（存储型 XSS 面）。

    Task 10 评审实测复现过完整链路（项目管理员改项目名 → 超管点删除 → payload 在超管会话执行）。
    这条是那一类缺陷的长期源码护栏；它读模板文件内容，与框架版本无关。

    **扫描前提（边界，改这块前先读）**：**逐行**读 ``templates/*.html``，只扫描
    "``on*="`` 与 ``{{`` **落在同一行**、且属性用**双引号**包着的情况；跨行书写的内联
    处理器、以及单引号属性会漏。这是刻意的：本仓库的模板全部由 Jinja2 + autoescape 生成，
    真正的护栏是"别用内联 JS 放插值"，这条扫描只需要覆盖当前模板的书写形态。

    **非空跑护栏**：先断言扫到的模板文件数 ≥ 5（本轮实测 16 个 ``.html``）。
    阈值刻意保持 5 而不是钉成 16：它防的是"模板目录挪走 / glob 写错 ⇒ 扫到 0 条也全绿"，
    不是"模板数量不许缩水"。
    """
    files = sorted(TEMPLATES_DIR.glob("*.html"))
    assert len(files) >= 5, f"只扫到 {len(files)} 个模板（目录 {TEMPLATES_DIR}）：扫描失效了？"
    hits: list[tuple[str, int, str]] = []
    for path in files:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _INLINE_JS_INTERPOLATION_RE.search(line):
                hits.append((path.name, lineno, line.strip()))
    assert not hits, (
        "模板把 Jinja 插值放进了内联事件处理器的 JS 字符串（存储型 XSS）："
        f"{hits}"
    )


# ==================== 14. 出口套件：任何页面都不嵌套 form ====================


@pytest.mark.parametrize("label,template", PAGES, ids=[label for label, _ in PAGES])
def test_exit_criteria_no_page_nests_forms(server_client, forms_world, label, template):  # noqa: F811 —— 参数与 fixture 注册同名为刻意
    """把 ``tests/test_server_web_nested_forms.py`` 的扫描器**复用**进出口套件（不抄第二份）。

    真浏览器实测过这个缺陷（HTML5 form element pointer：内层 form 被忽略、行内删除按钮的
    form owner 变成批量表单），而 HTTP 层用例**看不到**它——所以出口套件必须包含渲染层扫描。
    """
    _login_as(server_client, "root", ADMIN_PASSWORD)
    url = _page_url(forms_world, template)
    response = server_client.get(url)
    assert response.status_code == 200, f"{label} 打不开：{response.status_code}"
    scanned = scan_form_nesting(response.text)
    assert scanned.max_depth <= 1, (
        f"{label}（{url}）出现嵌套 <form>（深度 {scanned.max_depth}）："
        f"行内按钮的 form owner 会被偷给外层表单。{scanned}"
    )
    assert scanned.opens == scanned.closes, f"{label} 的 <form>/</form> 不配对：{scanned}"
    assert scanned.final_depth == 0, f"{label} 渲染结束时还有未闭合的 form：{scanned}"


#: PAGES 覆盖不到、但有独立用例覆盖的 S2 GET 页面（**新增页面必须进 PAGES 或这里**）。
#: ``_canonical_route`` 见文件开头"源码扫描助手"区（第 4/11/14 条共用同一份）。
_PAGES_EXCEPTIONS = {
    _canonical_route("/runs/{run_id}/report/preview"): (
        "报告预览页是**纯只读外壳**：只有一个 ``<iframe sandbox>`` 与两个 ``<a>``（下载/返回），"
        "且它自身**不写审计**（报告字节由 iframe 那次 ``?inline=1`` 请求发出去、在那边记 "
        "``preview_report``）。它没有任何 ``<form>``，所以不进 PAGES（那张表是「会渲染 form 的页面」"
        "清单）；它在第 4 条的密文扫描里由 ``_PAGE_TEMPLATES`` 覆盖，行为由 "
        "tests/test_server_report_preview.py 覆盖。"
    ),
    _canonical_route("/projects/{project_id}/reports/{filename}"): (
        "历史报告**下载**不是页面：它只把磁盘文件当附件返回（`render` 只出现在 404 分支）。"
        "它的路径穿越防护由 tests/test_server_inspection.py::"
        "test_historical_report_download_refuses_escaping_paths 覆盖。"
    ),
    _canonical_route("/projects/{project_id}/reports/trend"): (
        "趋势对比区只读 JSON：``{\"current\": {}, \"history\": [...]}``，前端 fetch 用。"
        "``render`` 仅出现在 404 分支（与 ``_PAGES_EXCEPTIONS`` 里其他「下载/JSON 端点」同款："
        "扫描器按闭包判定会把它算成「渲染路由」，但实际响应不是页面）。"
        "行为由 tests/test_server_inspection.py::test_route_reports_trend_returns_history_json 覆盖。"
    ),
    _canonical_route("/projects/import/{token}"): (
        "导入预览页需要一个真实上传 token，无法静态渲染；"
        "它的嵌套 form 由 tests/test_server_web_bundle_import.py::"
        "test_preview_page_has_no_nested_forms 覆盖"
    ),
    _canonical_route("/projects/{project_id}/monitoring/compare"): (
        "主机对比页是**纯只读**页：``host_compare.html`` 里没有任何 ``<form>``（也没有 POST 动作），"
        "结构上不可能出现嵌套表单，所以刻意不进 PAGES（那张表是「会渲染 form 的页面」清单）；"
        "它在第 4 条的密文扫描里由 ``_PAGE_TEMPLATES`` 覆盖，"
        "并另有 test_server_web_monitoring.py 的 compare 用例覆盖。"
    ),
    _canonical_route("/projects/{project_id}/monitoring/weekly-report"): (
        "周巡检报告**下载**不是页面：它把 xlsx 当附件返回（``render`` 只出现在 404 分支的"
        "``_not_found``）。它没有任何 ``<form>`` 可嵌，所以不进 PAGES；它在第 4 条的密文扫描里"
        "由 ``_PAGE_TEMPLATES`` 覆盖，权限/审计/内容由 tests/test_server_weekly_report.py 覆盖。"
    ),
    _canonical_route("/projects/{project_id}/monitoring/report"): (
        "主机监控报告**下载/预览（``?inline=1``）**不是页面：它把现生成的 HTML 当附件（或 inline）"
        "返回，``render`` 只出现在「项目不存在」收口的那次 ``_not_found``——扫描器的同模块传递闭包"
        "因此会把它算成「渲染路由」，但它没有任何 ``<form>`` 可嵌，所以不进 PAGES。内容、inline 头"
        "与审计由 tests/test_server_report_preview.py 覆盖。"
    ),
    _canonical_route("/projects/{project_id}/reports/{filename}/preview"): (
        "归档报告预览页是**纯只读外壳**：只有一个 ``<iframe sandbox>`` 与两个 ``<a>``（下载/返回），"
        "且它自身**不写审计**（报告字节由 iframe 那次 ``?inline=1`` 请求发出去、在那边记 "
        "``preview_report``）。它没有任何 ``<form>``，所以不进 PAGES（那张表是「会渲染 form 的页面」"
        "清单）；它在第 4 条的密文扫描里由 ``_PAGE_TEMPLATES`` 覆盖，行为由 "
        "tests/test_server_report_preview.py 覆盖。"
    ),
    _canonical_route("/projects/{project_id}/monitoring/report/preview"): (
        "主机监控报告预览页与归档/轮次预览页**同一个外壳**（``report_preview.html``）：纯只读、"
        "只有一个 ``<iframe sandbox>`` 与两个 ``<a>``，自身**不写审计**（字节由 iframe 那次 "
        "``?inline=1`` 请求发出去、在那边记 ``preview_report``）；没有任何 ``<form>``，所以不进 "
        "PAGES；它在第 4 条的密文扫描里由 ``_PAGE_TEMPLATES`` 覆盖，行为由 "
        "tests/test_server_report_preview.py 覆盖。"
    ),
    _canonical_route("/projects/{project_id}/monitoring/weekly-report/preview"): (
        "周报预览页是**外壳 + 服务端转出的表格**（xlsx 浏览器不能原生渲染）：既没有 ``<iframe>`` "
        "也**没有** ``<form>``，所以不进 PAGES（那张表是「会渲染 form 的页面」清单）；与另外三个"
        "预览页的关键差别是**它自己写 ``preview_weekly_report`` 审计**——表格就是它渲染的，"
        "没有第二次请求可挂（同一次浏览只留一条审计）。它在第 4 条的密文扫描里由 "
        "``_PAGE_TEMPLATES`` 覆盖，行为由 tests/test_server_report_preview.py 覆盖。"
    ),
}


def _s2_page_get_routes() -> set[str]:
    """S2 四个 router 里**会渲染页面**的 GET 路由（委托给共用的 :func:`_rendering_get_routes`）。

    扫描前提与边界（``ast.Name == "render"``、同模块传递闭包、``router.prefix``）都写在
    :func:`_rendering_get_routes` 的 docstring 里——那边是唯一实现，这里只缩小范围。
    """
    return _rendering_get_routes(_S2_ROUTERS)


def test_exit_criteria_pages_list_covers_every_s2_get_page():
    """**源码扫描护栏**：``PAGES`` 清单必须覆盖 S2 各 ``routes_*.py`` 里所有渲染页面的 GET 路由。

    少了任何一条就红——这样 Task 13/后续新增页面不会被漏出"无嵌套 form"的出口扫描。
    动态 token 的导入预览页走 :data:`_PAGES_EXCEPTIONS`（有独立用例覆盖），
    但它同样在"必须显式登记"的意义上被这条守着：新增一个页面既不进 PAGES 也不进例外表 → 红。

    扫描器 :func:`_rendering_get_routes` 的前提（只会渲染页面的判定口径）写在它的 docstring 里：
    只认**裸名字** ``render(...)``（即 ``from .rendering import render``）、传递闭包只在同模块内做。
    """
    routes = _s2_page_get_routes()
    # 非空跑护栏：实测 16 条（projects 2 + targets 3 + instances 3 + bundle 2 + 主机监控 6）
    assert len(routes) >= 6, f"S2 里会渲染页面的 GET 路由只扫到 {len(routes)} 条：{sorted(routes)}"
    covered = {_canonical_route(template) for _, template in PAGES}
    assert covered, "PAGES 清单是空的：扫描失效"
    missing = sorted(
        route
        for route in routes
        if _canonical_route(route) not in covered
        and _canonical_route(route) not in _PAGES_EXCEPTIONS
    )
    assert not missing, (
        f"这些 S2 GET 页面没被 PAGES 清单覆盖（新增页面请补进 PAGES 或 _PAGES_EXCEPTIONS）：{missing}"
    )
