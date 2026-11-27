# tests/test_server_audit_secrets.py
"""Task 15：审计 ``detail_json`` 的**内容**边界（规格 §12 第 2 条 / AGENTS §2 第 6 条）。

``tests/test_server_audit_labels.py`` 守的是"**动作**有没有中文标签"（结构性）；本模块守的是
"**明细里装了什么**"（内容性）。两者正交，缺一个都留有盲区：标签全绿而 ``detail`` 里躺着一行
明文口令，页面与将来的导出/检索照样会把口令暴露给每一个能看审计页的人。

本模块用**一条走完全部写路径**的流程，把三类硬边界一次钉住：

1. **全表扫描** ``audit_log.detail_json``：任何一行都不许出现明文密码 / 明文 webhook；
   连**密文**也不许出现（密文进审计就是"密文进日志"，与页面上不回显是同一条边界的两面）。
   ``audit_log`` 是**只增不改**的表，所以这条扫描是"从建库到此刻的所有写动作"的全局性质，
   不是某一条路由的局部性质——新增一个"顺手把 payload 记进 detail"的路由会在这里响。
2. **项目作用域口径**：``project_id != ''`` 的审计行必须同时有非空 ``user_id`` 与 ``ip``。
   项目页的 ``ip`` 由 Task 10 评审单独补过断言，本模块把它升成**一次性全局检查**，
   覆盖 Task 11/12/13 的动作（实例/检查项/批量/导入）——单条页面的用例各断言各的，
   漏一条就漏一条；这里是"只要带 project_id 就必须凑齐"。
3. **反向**：``create_user`` / ``change_password`` / ``enable_user`` 这类**全局**动作
   （含 Task 13 的 ``import_bundle``——它是多项目动作，没有单一 ``project_id``）不得写
   ``project_id``，否则口径 2 会以为它们是项目动作，掩盖真正漏了 project_id 的那条。

**探针的空跑护栏（评审 Important-1 的修复）。** 初版把密文探针放在**流程结束后**采集，而流程
末尾删掉了唯一带口令的实例 ⇒ SQL ``WHERE password_enc <> ''`` 返回空集、``password_enc`` 探针
分支**恒为空**（只剩 webhook 一份）。于是"把口令密文写进 detail"这种真实的泄露**全绿通过**。
现在：

- **流程中途**在每条带口令的实例被删之前、以及 webhook 设置之后各采一次密文快照；
- 流程里**没有任何口令密文活到最后**（导入留下的那条实例也在采完快照后被删）——所以
  "把采集点改回流程结束后"会**立刻**被下面那条非空断言挡住，中途采集是**承重**的，
  不是"反正最后还有一份"的装饰；
- ``test_audit_details_never_contain_secrets`` 逐条断言**四类探针都非空**：明文、口令密文、
  webhook 明文、webhook 密文。少了任何一条，"库里没有密文所以扫描通过"的假绿就会被挡住。

**探针值是"定长且足够独特"的假值**（``FAKE_...`` 前缀 + 32 位随机串），并把它拼进
``db_instance`` 的 ``username``/``host`` 里当"陪跑诱饵"：字符串包含断言最怕"口令恰好是
一个常见子串"（例如 ``"root"`` 就在 ``username='root'`` 里）而变成恒真的假绿。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, executor, paths  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402
from tests.test_server_bundle_import import (  # noqa: E402
    PP,
    _build_bundle,
    _instance,
)

#: 超管口令（``server_admin`` 夹具建的 ``root``）。
ADMIN_PASSWORD = "RootSecret123"

#: 明文口令：前缀让它**不可能**是任何文件名/字段名/用户名的子串。
SECRET_1 = "FAKE-Pa55w0rd-1-8f3c1d9a4b6e2f70"
SECRET_2 = "FAKE-Pa55w0rd-2-1a2b3c4d5e6f7081"
#: ``/me`` 改密用的第三个口令。
SECRET_3 = "FAKE-Pa55w0rd-3-90fe12cd34ab56ef"
#: 明文 webhook：路径尾巴足够独特（真实 webhook 的 token 也是这个形状）。
SECRET_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/fake-3f9a1c7e5b2d4068"
SECRET_WECOM_WEBHOOK = (
    "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fake-wecom-3f9a1c7e5b2d4068"
)
#: 配置包导出用的口令：它会被 POST 到服务端并用于加密，**绝不能**落进审计/日志。
#: 带 SECRET_1 前缀是为了让"它没进 audit_log"这条断言真的有意义。
EXPORT_PASSWORD = f"{SECRET_1}-export-pw"

#: 导入包里的项目身份（= 预览页 ``mode:<key>`` 表单字段的后缀）。
BUNDLE_PROJECT_ID = "id-audit-bundle"
#: 导入包里的项目 slug（空闲时会被沿用）。
BUNDLE_SLUG = "p-audit-bundle"

#: S2 各写动作的 ``detail`` **键集合**（Task 15 的核心交付物：后续导出/检索按这张表取字段）。
#: 值也是"防手滑"的守卫：某个路由不小心把值（URL / 备注 / 口令）塞进 detail 时，
#: 键集合会多出来一个，这里立刻红。
DETAIL_KEYS = {
    "create_project": {"name", "slug", "customer"},
    "update_project": {"changed", "enabled"},
    "set_project_webhook": {"state"},
    "set_project_wecom_webhook": {"state"},
    "test_wecom_webhook": {"state"},
    "create_target": {"name", "system"},
    "update_target": {"changed"},
    "delete_target": {"name"},
    "batch_targets": {"op", "hits"},
    "create_instance": {"name", "system", "password_changed"},
    "update_instance": {"changed", "password_changed"},
    "delete_instance": {"name"},
    "batch_instances": {"op", "hits"},
    "delete_project": {"name", "delete_reports"},
    # Task 13 的多项目动作：明细在 detail（文件名、是否含凭据、逐项目 mode 与计数），
    # ``object_id`` / ``project_id`` 都是空串。`agent_tokens` 是随包迁移的上报令牌哈希
    # 个数（v1.1.4 起）——只计数，哈希本身绝不进审计。
    "import_bundle": {"filename", "contains_secrets", "items", "agent_tokens", "skipped",
                      "projects"},
    # 配置**导出**（单项目 / 批量共用同一个 action，detail 形状也**完全相同**）。
    # 口令绝不进 detail——这里只有"是否含凭据"与计数；`slugs` 取自 DB 返回的
    # Project.slug，**不是**用户提交的原始字符串（单项目就是一个元素的列表）。
    "export_bundle": {"include_secrets", "project_count", "item_count", "agent_tokens",
                      "slugs"},
    # 全局账户动作里有明细的两条。
    "create_user": {"username", "is_superadmin"},
    "delete_user": {"username"},
    "login_failed": {"reason"},
    # OpenAPI Token（迁移 0031，/me 自助）：全局动作、project_id 为空。`detail` 只记
    # 名称与前缀——明文与哈希绝不落审计（前 12 字符前缀非机密，是列表辨识用的设计字段）。
    "api_token_created": {"name", "prefix"},
    "api_token_revoked": {"token_id"},
    # S3 巡检执行器：启动一轮与下载报告。两条都带 project_id ⇒ 必须同时有 user_id 与 ip。
    # 定时触发的那一轮另带 `scheduled: True`，所以键集不同（见下面手工补的那条）。
    "start_manual_inspection": {"kind", "triggered_by", "scheduled"},
    # `rebuilt`：True = 从 DB 重建（v10 起的主路径），False = 回落到磁盘文件（老轮次）。
    # 两条路径的键集必须**一致**，否则审计契约会随分支漂移。
    "download_report": {"kind", "rebuilt"},
    # S6 数据库结构对比：对比 / 落盘 / 下载。三条都带 project_id ⇒ 必须同时有 user_id 与 ip。
    # `source_db` / `target_db` 是**用户可控**字符串，进了 detail 就必须过本模块的全表扫描
    # （所以 `_run_every_write` 里真的要走一遍这三条路由，否则键表无从核对）。
    "compare_db_schema": {"source_instance", "source_db", "target_instance", "target_db",
                          "ignore", "counts", "notes", "statements"},
    "save_db_schema_script": {"filename", "source_db", "target_db", "counts", "statements"},
    "download_db_schema_script": {"filename"},
    # v1.1.3 SMTP 邮件通知配置：`set_smtp_config` 记基础设施信息（host/port/use_tls）与
    # 密码状态（password_state）+ 收件人数量；`test_smtp` 记发送结果与是否覆盖收件人。
    # **绝不记**密码明文、密文或收件人地址明细（审计泄露 PII 硬边界）。
    "set_smtp_config": {"state", "host", "port", "use_tls", "recipients_count", "password_state"},
    "test_smtp": {"state", "recipients_count", "override"},
    # v1.1.4 Flink CDC 链路 / v1.1.5 RocketMQ 集群（`routes_flink` / `routes_rocketmq`）：
    # detail 只装名字与布尔；凭据动作的 `*_changed` 是**布尔**（三态语义的落库事实），
    # 密文与明文绝不进 detail。这两个家族（连同 SMTP 两动作）此前漏登记在本表——
    # 合并时的系统性漏项，与 retention._TABLES 同款；2026-11-11 补齐，且
    # `_run_every_write` 必须真的走一遍这十条路由（见流程里对应段落）。
    "create_flink_link": {"name"},
    "update_flink_link": {"name"},
    "delete_flink_link": {"name"},
    "toggle_flink_link": {"enabled"},
    "save_flink_credential": {"password_changed"},
    # 运维待办的**自动**动作（迁移 0029/0030，executor 挂钩；不经路由——
    # 行由 tests/test_server_ops_todo.py 造，`scheduled: True` 是定时轮次同款放行标记）。
    "ops_todo_generated": {"todo_id", "run_id", "source_kind", "source_key", "scheduled"},
    "ops_todo_auto_closed": {"todo_id", "run_id", "scheduled"},
    "create_rocketmq_cluster": {"name"},
    "update_rocketmq_cluster": {"name"},
    "delete_rocketmq_cluster": {"name"},
    "toggle_rocketmq_cluster": {"enabled"},
    "save_rocketmq_credential": {"ks_token_changed", "password_changed"},
    # CMDB 资产台账（`routes_cmdb.py`，2026-11-12 设计 §2.4）：同步只记计数与逐类型计数；
    # 改元数据只记**改动字段名**（`changed`，update_target/update_instance 同款）；
    # 关系只记三元组；删行记类型与键。**绝不记**元数据原文（owner/note 可能含敏感描述）。
    # `_run_every_write` 里真的要走一遍这五条路由（见流程里 CMDB 段）。
    "sync_cmdb": {"created", "by_type"},
    "update_cmdb_asset": {"changed"},
    "delete_cmdb_asset": {"asset_type", "asset_key"},
    "create_cmdb_relation": {"from", "to", "kind"},
    "delete_cmdb_relation": {"from", "to", "kind"},
    # 接口调用分析（`routes_api_stats.py`，迁移 0032）：手动补算只记日期与写入行数；
    # 调度跑批不走审计（与周报/保留清理同款，无操作者）。
    "recompute_api_stats": {"gen_day", "rows"},
    # 数据同步对账（`routes_sync_check.py`，迁移 0033）：链路三动作只记名称与
    # `password_changed` 布尔（密文与明文绝不进 detail，flink 同款）；
    # 探测记实例名/库名/计数；手动对账记链路名、目标日与表名（表名为用户可控串，
    # 进 detail 就必须过本模块的全表扫描——`_run_every_write` 里真的要走一遍）；
    # 调度配置记开关与时刻。**绝不记**口令明文/密文、探测到的表清单原文（可能很长）。
    "create_sync_pair": {"name"},
    "update_sync_pair": {"name", "password_changed"},
    "delete_sync_pair": {"name"},
    "probe_sync_tables": {"instance", "database", "count"},
    "run_sync_check": {"pair", "day", "table"},
    "set_sync_check_schedule": {"state", "time"},
    # 大模型供应商界面配置（`routes_llm_settings.py`，迁移 0038）：供应商 / 模型清单
    # 的页面管理 + 测试连接。detail 只记名称 / 改动字段名 / 布尔状态，
    # **绝不记** API Key 明文或密文（`api_key_state` 是三态布尔语义，与 SMTP 的
    # password_state 同款）；全部是全局动作、project_id 为空。
    "llm_provider_created": {"name"},
    "llm_provider_updated": {"changed", "api_key_state"},
    "llm_provider_deleted": {"name"},
    "llm_model_created": {"provider", "model"},
    "llm_model_updated": {"changed"},
    "llm_model_deleted": {"model"},
    "llm_default_model_set": {"model"},
    "test_llm": {"state"},
    # 项目级大模型选择（`routes_projects.py::set_project_llm_route`，迁移 0038）：
    # detail 只记选择状态（selected / cleared）与模型 ID 文本；带 project_id
    # ⇒ 必须同时有 user_id 与 ip。cleared 时 model 为空串，但键**恒在**
    # （同一动作的键集必须跨分支一致，download_report 的 rebuilt 同款）。
    "set_project_llm": {"state", "model"},
}
#: 这些动作的 ``detail`` 是**空对象**（没有可记的结构事实，或值本身就是硬边界）。
EMPTY_DETAIL_ACTIONS = {
    "login",
    "logout",
    "change_password",
    "enable_user",
    "disable_user",
    "reset_password",
}
#: 没有单一项目的作用域 ⇒ ``project_id`` 必须为空（多项目动作 + 账户/登录动作）。
GLOBAL_ACTIONS = {
    "create_user",
    "enable_user",
    "disable_user",
    "reset_password",
    "delete_user",
    "change_password",
    "login",
    "login_failed",
    "logout",
    "import_bundle",
    # 大模型供应商 / 模型清单（迁移 0038）是站点级事实，不属于任何项目。
    "llm_provider_created",
    "llm_provider_updated",
    "llm_provider_deleted",
    "llm_model_created",
    "llm_model_updated",
    "llm_model_deleted",
    "llm_default_model_set",
    "test_llm",
}


def _csrf(client, path: str) -> str:
    return extract_csrf(client.get(path).text)


def _rows() -> list[dict]:
    """``audit_log`` 全表的原始行（本模块的判据就是"全表"）。"""
    conn = db.connect(paths.db_file())
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()]
    finally:
        conn.close()


def _ciphertexts() -> tuple[list[str], list[str]]:
    """库里存着的两段**密文**（口令 / webhook），各自一份清单——它们也不许出现在审计里。

    返回 ``(口令密文清单, webhook 密文清单)``。**分开放**是刻意的：合成一个列表后，"口令那一条
    为空"会被 webhook 那一条掩盖，而评审实测的 Important-1 正是"口令分支恒为空"。
    """
    conn = db.connect(paths.db_file())
    try:
        password_enc = [
            row["password_enc"]
            for row in conn.execute(
                "SELECT password_enc FROM db_instance WHERE password_enc <> ''"
            ).fetchall()
        ]
        # Flink / RocketMQ 链路凭据密文（v1.1.4 / v1.1.5）并进口令清单：审计 detail
        # 同样绝不允许出现它们的密文——并进同一支清点，"哪一支为空掩盖另一支"的
        # 空跑护栏对它们同样成立。
        for sql in (
            "SELECT auth_password_enc AS enc FROM flink_link_credential"
            " WHERE auth_password_enc <> ''",
            "SELECT ks_token_enc AS enc FROM rocketmq_cluster_credential"
            " WHERE ks_token_enc <> ''",
            "SELECT dashboard_password_enc AS enc FROM rocketmq_cluster_credential"
            " WHERE dashboard_password_enc <> ''",
        ):
            password_enc.extend(row["enc"] for row in conn.execute(sql).fetchall())
        webhook_enc = []
        for column in ("feishu_webhook_enc", "wecom_webhook_enc"):
            webhook_enc.extend(
                row["enc"]
                for row in conn.execute(
                    f"SELECT {column} AS enc FROM project WHERE {column} <> ''"
                ).fetchall()
            )
        return [value for value in password_enc if value], [
            value for value in webhook_enc if value
        ]
    finally:
        conn.close()


class Secrets:
    """本次流程里出现过的**全部**敏感字符串（明文 + 两类密文，分类保存）。"""

    def __init__(
        self,
        plaintext: list[str],
        password_ciphertext: list[str],
        webhook_ciphertext: list[str],
    ) -> None:
        self.plaintext = plaintext
        self.password_ciphertext = password_ciphertext
        self.webhook_ciphertext = webhook_ciphertext

    @property
    def ciphertext(self) -> list[str]:
        return [*self.password_ciphertext, *self.webhook_ciphertext]

    @property
    def all(self) -> list[str]:
        return [*self.plaintext, *self.ciphertext]


@pytest.fixture
def world(server_app, server_admin):
    """一个项目；敏感串的密文在流程**中途**逐点采集（实例被删之前）。"""
    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.create(all_scope(), conn, name="审计项目")
    finally:
        conn.close()
    return {"project": project}


def _bundle_spec() -> dict:
    """给"导入路径"用的真实包：含一条**带明文口令**的实例（口令 = ``SECRET_2``）。

    这条实例让"导入"真的走一遍解密→加密入库（而不是一个空包），它的密文在采完快照后
    会被删掉，所以"流程结束后才采集"拿不到任何口令密文（见模块 docstring）。
    """
    return {
        "name": "导入项目-审计",
        "slug": BUNDLE_SLUG,
        "project_id": BUNDLE_PROJECT_ID,
        "customer": "",
        "note": "",
        "targets": [],
        "instances": [_instance("导入缓存-审计", "redis", "10.0.0.77", SECRET_2)],
        "share": {},
    }


def _upload_bundle(client, bundle: Path, *, filename: str = "审计包.iims.json"):
    """复用 Task 13 的上传路由（真 multipart；``filename`` 刻意不含任何秘密）。"""
    return client.post(
        "/projects/import",
        data={"csrf_token": _csrf(client, "/projects/import"), "passphrase": PP},
        files={"file": (filename, Path(bundle).read_bytes(), "application/json")},
        follow_redirects=False,
    )


def _seed_audit_row(
    *,
    action: str,
    project_id: str,
    user_id: str = "",
    ip: str = "",
    detail: dict | None = None,
) -> None:
    """直接补一条审计行（给"真实流程走不到、但守卫必须覆盖"的分支用）。

    走 `audit_dao.record` 而不是裸 SQL：与生产写入同一条口径（`detail_json` 的
    `ensure_ascii=False`、`ip` 截断等）。
    """
    conn = db.connect(paths.db_file())
    try:
        from iims_server.dao import audit as audit_dao

        audit_dao.record(
            conn, action=action, user_id=user_id, object_type="run", object_id="0",
            project_id=project_id, detail=detail or {}, ip=ip,
        )
    finally:
        conn.close()


def _run_every_write(
    client, world, bundle: Path, monkeypatch
) -> list[tuple[list[str], list[str]]]:
    """把 S2 起的全部写路径走一遍（项目 / 检查项 / 实例 / webhook / 批量 / 导入 /
    Flink 链路 / RocketMQ 集群 / 账户）。

    返回**流程中途**采集的密文快照列表（实例被删之前、webhook 写入之后、导入落库之后都在内）。

    顺序是刻意的：**改自己的密码与登出放最后**——改密会吊销并重签会话（后面每个请求都要
    重新登一次），登出会直接吊销会话；放在中间只会把"会话轮换"这个无关变量混进来。
    """
    slug = world["project"].slug
    token = _csrf(client, "/projects")
    snapshots: list[tuple[list[str], list[str]]] = []

    # ---------- 项目：新建一个一次性项目（拿 create_project 审计）→ 最后删掉它 ----------
    assert (
        client.post(
            "/projects",
            data={
                "csrf_token": token,
                "name": "一次性项目",
                "customer": "甲方",
                "note": f"备注：{SECRET_1}",
                "slug": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    throwaway = _latest_slug()

    # ---------- 项目：改名（含启停）+ webhook ----------
    assert (
        client.post(
            f"/projects/{slug}",
            data={
                "csrf_token": token,
                "name": "审计项目（改名）",
                "customer": "",
                "note": f"备注里也可以放口令：{SECRET_1}",
                "enabled": "1",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/webhook",
            data={"csrf_token": token, "webhook": SECRET_WEBHOOK},
            follow_redirects=False,
        ).status_code
        == 303
    )
    snapshots.append(_ciphertexts())     # webhook 密文已被持久化

    # ---------- 企业微信 webhook：保存 + 测试（两条审计动作） ----------
    import iims_server.wecom_notify as _wecom_mod
    monkeypatch.setattr(_wecom_mod, "send_wecom_webhook", lambda *a, **kw: None)
    assert (
        client.post(
            f"/projects/{slug}/wecom-webhook",
            data={"csrf_token": token, "webhook": SECRET_WECOM_WEBHOOK},
            follow_redirects=False,
        ).status_code
        == 303
    )
    snapshots.append(_ciphertexts())     # 企业微信 webhook 密文已被持久化
    assert (
        client.post(
            f"/projects/{slug}/wecom-webhook/test",
            data={"csrf_token": token},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- SMTP 邮件通知配置：保存 + 测试（set_smtp_config / test_smtp 审计） ----------
    # monkeypatch 掉真实 SMTP 发送：测试绝不连真实网络（AGENTS §2.2）
    import iims_server.email_notify as _email_mod
    _orig_send_via_smtp = _email_mod._send_via_smtp
    monkeypatch.setattr(
        _email_mod, "_send_via_smtp",
        lambda *a, **kw: None,  # 假发送：直接返回，不连真实 SMTP
    )
    assert (
        client.post(
            f"/projects/{slug}/smtp",
            data={
                "csrf_token": token,
                "host": "smtp.audit.example.com",
                "port": "465",
                "user": "alerts@audit.example.com",
                "password": SECRET_1,
                "from_addr": "alerts@audit.example.com",
                "use_tls": "1",
                "recipients": f"admin@audit.example.com, {SECRET_1}@audit.example.com",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    # 测试邮件（test_smtp 审计）
    assert (
        client.post(
            f"/projects/{slug}/smtp/test",
            data={"csrf_token": token, "test_recipients": "test@audit.example.com"},
            follow_redirects=False,
        ).status_code
        == 200
    )
    monkeypatch.setattr(_email_mod, "_send_via_smtp", _orig_send_via_smtp)

    # ---------- 检查项：增 / 改 / 批量 / 删 ----------
    created_target = client.post(
        f"/projects/{slug}/targets",
        data={
            "csrf_token": token,
            "name": "门户系统-审计",
            "url": f"https://audit.example.com/{SECRET_1}",
            "expected_status": "200",
            "timeout_seconds": "5",
            "skip_verify": "1",
            "enabled": "1",
            "note": f"口令也可能写在备注里：{SECRET_2}",
        },
        follow_redirects=False,
    )
    assert created_target.status_code == 303
    target_id = _first_id("http_target")
    assert (
        client.post(
            f"/projects/{slug}/targets/{target_id}/edit",
            data={
                "csrf_token": token,
                "name": "门户系统-审计改",
                "url": f"https://audit.example.com/{SECRET_2}",
                "expected_status": "204",
                "timeout_seconds": "9",
                "skip_verify": "1",
                "enabled": "1",
                "note": SECRET_WEBHOOK,
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/targets/batch",
            data={"csrf_token": token, "op": "disable", "target_id": [target_id]},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/targets/{target_id}/delete",
            data={"csrf_token": token},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- 数据库实例：新建（带口令）/ 改口令 / 批量 / 删 ----------
    created_instance = client.post(
        f"/projects/{slug}/instances",
        data={
            "csrf_token": token,
            "name": "缓存系统-审计",
            "kind": "mysql",
            "host": "10.0.0.9",
            "port": "",
            "username": f"root-{SECRET_1}",  # 陪跑诱饵：口令不是任何字段值的子串
            "password": SECRET_1,
            "database": "",
            "timeout_seconds": "",
            "enabled": "1",
            "note": f"备注：{SECRET_2}",
        },
        follow_redirects=False,
    )
    assert created_instance.status_code == 303
    instance_id = _first_id("db_instance")
    snapshots.append(_ciphertexts())     # SECRET_1 的密文（这条实例随后会被删！）

    # ---------- S6 数据库结构对比：对比（只读）/ 落盘 / 下载三条审计 ----------
    # 三条路由都只经 `snapshot` 的三个只读入口 ⇒ 全部打桩（绝不连真库，AGENTS §2 第 2 条）。
    # 这里顺带覆盖 `save_db_schema_script` / `download_db_schema_script` 的 detail 键集
    # （DETAIL_KEYS 里那两行）；它们带着**用户可控的 source_db / target_db**，
    # 必须真的落进 audit_log 才会被本模块的全表扫描看到。
    from iims_server.db_tools import models as db_tools_models
    from iims_server.db_tools import snapshot as snapshot_module

    monkeypatch.setattr(snapshot_module, "list_databases", lambda *a, **k: ["db1", "db2"])
    monkeypatch.setattr(
        snapshot_module,
        "read_snapshot",
        lambda instance, database, **k: db_tools_models.Snapshot(
            database=database, default_charset="utf8mb4",
            default_collation="utf8mb4_general_ci", tables=(), notes=(),
        ),
    )
    monkeypatch.setattr(snapshot_module, "read_create_table", lambda *a, **k: "")
    db_tools = f"/projects/{slug}/db-tools"
    assert client.get(
        f"{db_tools}/compare",
        params={"source_instance": instance_id, "source_db": "db1",
                "target_instance": instance_id, "target_db": "db2"},
    ).status_code == 200
    saved_script = client.post(
        f"{db_tools}/scripts",
        data={"source_instance": instance_id, "source_db": "db1",
              "target_instance": instance_id, "target_db": "db2",
              "csrf_token": _csrf(client, db_tools)},
        follow_redirects=False,
    )
    assert saved_script.status_code == 303, saved_script.text
    script_names = sorted(path.name for path in (paths.reports_dir() / slug).glob("*.sql"))
    assert len(script_names) == 1, script_names
    assert client.get(f"{db_tools}/scripts/{script_names[0]}").status_code == 200

    assert (
        client.post(
            f"/projects/{slug}/instances/{instance_id}/edit",
            data={
                "csrf_token": token,
                "name": "缓存系统-审计改",
                "kind": "mysql",
                "host": "10.0.0.10",
                "port": "",
                "username": "root",
                "password": SECRET_2,  # 改口令
                "database": "",
                "timeout_seconds": "",
                "enabled": "1",
                "note": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    snapshots.append(_ciphertexts())     # SECRET_2 的密文
    assert (
        client.post(
            f"/projects/{slug}/instances/batch",
            data={"csrf_token": token, "op": "disable", "instance_id": [instance_id]},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/instances/{instance_id}/delete",
            data={"csrf_token": token},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- 项目：删掉一次性项目（拿 delete_project 审计） ----------
    assert (
        client.post(
            f"/projects/{throwaway}/delete",
            data={"csrf_token": token, "delete_reports": "1"},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- 配置包导入（Task 13 的上传 + apply 路由）：多项目动作 ----------
    upload = _upload_bundle(client, bundle)
    assert upload.status_code == 303, upload.text
    location = upload.headers.get("location", "")
    assert location.startswith("/projects/import/"), location
    import_token = location.rsplit("/", 1)[-1]
    assert (
        client.post(
            f"/projects/import/{import_token}",
            data={
                "csrf_token": _csrf(client, f"/projects/import/{import_token}"),
                "passphrase": PP,
                "mode:" + BUNDLE_PROJECT_ID: "new",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    snapshots.append(_ciphertexts())     # 导入实例的口令密文
    # 采完就删：流程结束时库里**没有**任何口令密文 ⇒ "采集点写在流程结束后"会空跑。
    imported_instance = _instance_id_of(BUNDLE_SLUG)
    assert (
        client.post(
            f"/projects/{BUNDLE_SLUG}/instances/{imported_instance}/delete",
            data={"csrf_token": token},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- 配置**导出**（单项目 + 批量）：detail 只放计数，口令绝不进去 ----------
    # 两条路由都必须**真的走一遍**：DETAIL_KEYS 里 `export_bundle` 那行要靠这里的实际
    # 写入来核对（本模块没有"某条写路由没被覆盖"的兜底）。这两条都把口令 POST 上来，
    # 正是最该被全表扫描盯住的场景。
    export_password = EXPORT_PASSWORD
    exported = client.post(
        f"/projects/{slug}/export/bundle",
        data={
            "csrf_token": _csrf(client, f"/projects/{slug}"),
            "passphrase": export_password,
            "include_secrets": "1",
        },
    )
    assert exported.status_code == 200, exported.text
    batch_exported = client.post(
        "/projects/export/bundle",
        data={
            "csrf_token": _csrf(client, "/projects"),
            "slugs": slug,
            "passphrase": export_password,
            "include_secrets": "1",
        },
    )
    assert batch_exported.status_code == 200, batch_exported.text

    # ---------- Flink CDC 链路（v1.1.4 五动作）+ RocketMQ 集群（v1.1.5 五动作） ----------
    # detail 只装名字与布尔；凭据动作带 SECRET_1/SECRET_2 走一遍真实加密落库，
    # 密文快照跟着采——这两个家族的 audit 行此前没被本流程覆盖（DETAIL_KEYS 漏
    # 登记是合并时的系统性漏项，与 retention._TABLES 同款），补上后全表密文扫描
    # 才真正盯住它们的口令密文。
    flink_form = {
        "csrf_token": token,
        "name": "审计链路",
        "rest_urls": "http://10.0.0.8:8081",
        "cluster": "审计集群",
        "job_name": "audit-job",
        "zk_endpoints": "10.0.0.9:2181",
        "shared_storage": "/mnt/audit-flink",
        "enabled": "on",
    }
    assert (
        client.post(
            f"/projects/{slug}/flink/links/new",
            data=flink_form, follow_redirects=False,
        ).status_code
        == 303
    )
    link_id = _id_by_name("flink_link", "审计链路")
    flink_form["name"] = "审计链路（改名）"
    assert (
        client.post(
            f"/projects/{slug}/flink/links/{link_id}/update",
            data=flink_form, follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/flink/links/{link_id}/toggle",
            data={"csrf_token": token}, follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/flink/links/{link_id}/credential",
            data={
                "csrf_token": token,
                "auth_user": "audit-proxy",
                "auth_password": SECRET_1,
                "clear_password": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    snapshots.append(_ciphertexts())     # Flink 凭据密文已被持久化
    assert (
        client.post(
            f"/projects/{slug}/flink/links/{link_id}/delete",
            data={"csrf_token": token}, follow_redirects=False,
        ).status_code
        == 303
    )

    mq_form = {
        "csrf_token": token,
        "name": "审计集群",
        "ks_api_url": "http://ks.audit.example:30880",
        "dashboard_url": "",
        "nodeport_endpoints": "10.0.0.8:31028",
        "namespace": "rocketmq",
        "pv_paths_text": "",
        "expected_broker_groups": "0",
        "core_topics": "",
        "core_consumer_groups": "",
        "r20_business_impact": "",
        "enabled": "on",
    }
    assert (
        client.post(
            f"/projects/{slug}/rocketmq/clusters/new",
            data=mq_form, follow_redirects=False,
        ).status_code
        == 303
    )
    cluster_id = _id_by_name("rocketmq_cluster", "审计集群")
    mq_form["name"] = "审计集群（改名）"
    assert (
        client.post(
            f"/projects/{slug}/rocketmq/clusters/{cluster_id}/update",
            data=mq_form, follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/rocketmq/clusters/{cluster_id}/toggle",
            data={"csrf_token": token}, follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/rocketmq/clusters/{cluster_id}/credential",
            data={
                "csrf_token": token,
                "dashboard_user": "audit-dashboard",
                "ks_token": SECRET_1,
                "dashboard_password": SECRET_2,
                "clear_secrets": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    snapshots.append(_ciphertexts())     # RocketMQ 两支密文已被持久化
    assert (
        client.post(
            f"/projects/{slug}/rocketmq/clusters/{cluster_id}/delete",
            data={"csrf_token": token}, follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- CMDB 资产台账（routes_cmdb，2026-11-12 设计 §2.4）----------
    # 前文的检查项/实例早已删掉（直接同步会拿 0 行、后面没键可走），所以先补一条
    # 检查项 + 一条实例当源资产；这两个 create 的审计键与既有 DETAIL_KEYS 行完全同形
    # （多几行不影响 `seen` 的并集比对）。随后：同步补缺 → 建关系 → 改元数据 →
    # 删关系 → 删台账行，五条 CMDB 审计动作各落一行。
    assert (
        client.post(
            f"/projects/{slug}/targets",
            data={
                "csrf_token": token,
                "name": "台账源-审计",
                "url": "https://cmdb-audit.example.com/health",
                "expected_status": "200",
                "timeout_seconds": "5",
                "skip_verify": "1",
                "enabled": "1",
                "note": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/instances",
            data={
                "csrf_token": token,
                "name": "台账源库-审计",
                "kind": "mysql",
                "host": "10.0.0.31",
                "port": "",
                "username": "root",
                "password": "",
                "database": "",
                "timeout_seconds": "",
                "enabled": "1",
                "note": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/cmdb/sync",
            data={"csrf_token": token}, follow_redirects=False,
        ).status_code
        == 303
    )
    target_asset = _cmdb_asset_id(slug, "http_target")
    instance_asset = _cmdb_asset_id(slug, "db_instance")
    assert (
        client.post(
            f"/projects/{slug}/cmdb/relations",
            data={
                "csrf_token": token,
                "from_id": target_asset,
                "to_id": instance_asset,
                "rel_kind": "depends_on",
                "note": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/cmdb/assets/{target_asset}/update",
            data={
                "csrf_token": token,
                "environment": "audit-生产",
                "owner": "audit-owner",
                "department": "audit-dept",
                "criticality": "high",
                "note": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/cmdb/relations/delete",
            data={
                "csrf_token": token,
                "from_id": target_asset,
                "to_id": instance_asset,
                "rel_kind": "depends_on",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/cmdb/assets/{target_asset}/delete",
            data={"csrf_token": token}, follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- 接口调用分析（routes_api_stats，迁移 0032）----------
    # 手动补算：Doris 侧用 monkeypatch 换成固定结果（绝不连真库），路由本体照走——
    # 审计行 detail 只装 gen_day 与 rows（键表核对依赖它真的落一行）。
    from iims_server import api_call_stats as _api_call_stats

    monkeypatch.setattr(
        _api_call_stats, "collect_and_store",
        lambda scope, conn, slug_, *, gen_day, **kwargs: (3, ""),
    )
    assert (
        client.post(
            f"/projects/{slug}/api-stats/recompute",
            data={"csrf_token": token, "day": "2026-11-16"},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- 数据同步对账（routes_sync_check，迁移 0033）----------
    # 源实例用 DAO 造（口令 = SECRET_1，密文只入库、不进审计）；探测与对账的连库点
    # 全部 monkeypatch（绝不连真库），路由本体照走——键表核对依赖这些动作真的落审计行。
    # 链路三动作覆盖 create / update（password_changed 两态）/ delete；对账覆盖手动触发。
    from iims_server import secretstore as _secretstore
    from iims_server import sync_check as _sync_check
    from iims_server.dao import instances as _instances_dao

    _conn = db.connect(paths.db_file())
    try:
        _src = _instances_dao.create(
            all_scope(), _conn, slug, name="对账源实例", kind="mysql", host="10.0.0.31",
            port=3306, username="reader", password=SECRET_1, database="appdb",
            timeout_seconds=5, enabled=True, note="",
            master_key=_secretstore.load_master_key(),
        )
    finally:
        _conn.close()

    monkeypatch.setattr(_sync_check, "probe_table_names", lambda core: ["t_orders", "t_users"])
    assert (
        client.post(
            f"/projects/{slug}/sync-check/probe",
            data={"csrf_token": token, "source_instance": _src.id, "source_database": "appdb"},
            follow_redirects=False,
        ).status_code
        == 303
    )

    _tables_text = "t_orders,updated_at,1,1\nt_users,,1,0"
    assert (
        client.post(
            f"/projects/{slug}/sync-check/pairs",
            data={"csrf_token": token, "name": "主从对账", "source_instance": _src.id,
                  "source_database": "appdb", "target_host": "10.0.0.32",
                  "target_port": "3306", "target_user": "ro", "target_password": SECRET_2,
                  "target_database": "appdb", "tables": _tables_text, "enabled": "1"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    _conn = db.connect(paths.db_file())
    try:
        _pair_id = _conn.execute(
            "SELECT id FROM sync_pair WHERE scope=? AND name=?", (slug, "主从对账")
        ).fetchone()["id"]
    finally:
        _conn.close()
    # 更新：口令留空 = 不修改（password_changed=False 分支）
    assert (
        client.post(
            f"/projects/{slug}/sync-check/pairs",
            data={"csrf_token": token, "pair_id": _pair_id, "name": "主从对账(改名)",
                  "source_instance": _src.id, "source_database": "appdb",
                  "target_host": "10.0.0.32", "target_port": "3306", "target_user": "ro",
                  "target_password": "", "target_database": "appdb",
                  "tables": _tables_text, "enabled": "1"},
            follow_redirects=False,
        ).status_code
        == 303
    )

    monkeypatch.setattr(
        _sync_check, "check_pair",
        lambda scope_, conn_, project_id_, pair_, *, day, trigger_kind, **kwargs: {
            "run_id": 1, "day": day, "status": "ok", "table_total": 2, "table_fail": 0,
            "table_warn": 0, "error": "",
        },
    )
    assert (
        client.post(
            f"/projects/{slug}/sync-check/run",
            data={"csrf_token": token, "pair_id": _pair_id},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/sync-check/schedule",
            data={"csrf_token": token, "enabled": "1", "time": "03:30"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/sync-check/pairs/delete",
            data={"csrf_token": token, "pair_id": _pair_id},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- 账户：新建用户 + 停用/启用/重置密码/删除 + 失败登录 ----------
    assert (
        client.post(
            "/admin/users",
            data={
                "csrf_token": _csrf(client, "/admin/users"),
                "username": "bob",
                "display_name": "",
                "password": SECRET_2,
                "confirm_password": SECRET_2,
                "is_superadmin": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    bob_id = _user_id("bob")
    admin_token = _csrf(client, "/admin/users")
    assert (
        client.post(
            f"/admin/users/{bob_id}/disable",
            data={"csrf_token": admin_token},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/admin/users/{bob_id}/enable",
            data={"csrf_token": admin_token},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/admin/users/{bob_id}/reset-password",
            data={"csrf_token": admin_token, "password": SECRET_2},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/admin/users/{bob_id}/delete",
            data={"csrf_token": admin_token},
            follow_redirects=False,
        ).status_code
        == 303
    )
    # 失败登录的 detail 里带着 reason；口令（错误口令 = root 的真口令）绝不许进去
    assert (
        client.post(
            "/login",
            data={
                "username": "root",
                "password": f"wrong-{SECRET_1}",
                "csrf_token": _csrf(client, "/login"),
                "next": "/",
            },
            follow_redirects=False,
        ).status_code
        == 200
    )

    # ---------- S4：定时触发的巡检（**没有操作者**）----------
    # 直接写审计行：这里要覆盖的是"带 project_id 却 user_id/ip 皆空"这条**例外**分支，
    # 不需要真起一轮（scheduler.runs_due 本身有独立用例）。`_seed_audit_row` 见文件末尾。
    _seed_audit_row(
        action="start_manual_inspection",
        project_id=slug,
        user_id="",
        ip="",
        detail={"kind": "http", "triggered_by": "", "scheduled": True},
    )

    # ---------- 运维待办的自动动作（迁移 0029/0030，executor 挂钩）----------
    # 同一例外分支的另外两个动作：generated（新行）/ auto_closed（本轮 ok 恢复）。
    # 真实流程在 tests/test_server_ops_todo.py 覆盖；这里补行让键表可核对
    # （`scheduled: True` 是放行标记，见 DETAIL_KEYS 注释）。
    _seed_audit_row(
        action="ops_todo_generated",
        project_id=slug,
        user_id="",
        ip="",
        detail={"todo_id": 1, "run_id": 1, "source_kind": "http_target",
                "source_key": "10.0.0.9", "scheduled": True},
    )
    _seed_audit_row(
        action="ops_todo_auto_closed",
        project_id=slug,
        user_id="",
        ip="",
        detail={"todo_id": 1, "run_id": 2, "scheduled": True},
    )

    # ---------- OpenAPI Token（迁移 0031，全局动作）----------
    # 真实流程在 tests/test_server_api_token.py 覆盖；这里补行让键表可核对
    # （全局动作 project_id 为空；detail 只记名称/前缀，明文与哈希不落盘）。
    _seed_audit_row(
        action="api_token_created",
        project_id="",
        user_id="",
        detail={"name": "看板", "prefix": "iims_api_x"},
    )
    _seed_audit_row(
        action="api_token_revoked",
        project_id="",
        user_id="",
        detail={"token_id": 1},
    )

    # ---------- S3：启动一轮 HTTP 巡检（假引擎，不连真目标）+ 下载报告 ----------
    # 这一步同时覆盖两条审计动作：`start_manual_inspection` 与 `download_report`
    # （两者都带 project_id ⇒ 必须凑齐 user_id 与 ip，见 test_project_scoped_audit_rows_...）。
    # ⚠️ **不 monkeypatch `IIMS_DATA_DIR`**：`server_app` 已把它设成自己的数据目录，
    # worker 的 `paths.db_file()` 读的是同一个值（路径按现值读取）；另设一个目录会让
    # worker 写进另一个库、路由读不到。
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    started = client.post(
        f"/projects/{slug}/inspect/http",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert started.status_code == 303, started.text
    run_id = int(started.headers["location"].rsplit("/", 1)[-1])
    deadline = time.monotonic() + 3
    status = "running"
    while time.monotonic() < deadline:
        payload = client.get(f"/runs/{run_id}/status.json")
        assert payload.status_code == 200, payload.text
        status = payload.json()["status"]
        if status != "running":
            break
        time.sleep(0.05)
    assert status == "ok", status
    assert client.get(f"/runs/{run_id}/report").status_code == 200

    # 再走一次**回落路径**（没有逐项结果的老轮次）：两条路径的审计键集都要被覆盖到
    conn = db.connect(paths.db_file())
    try:
        legacy_id = conn.execute(
            "INSERT INTO inspection_run(project_slug, kind, triggered_by, started_at, status, "
            "report_path) VALUES (?, 'http', ?, "
            "strftime('%Y-%m-%dT%H:%M:%S','now','localtime'), 'ok', ?)",
            (slug, "root", "reports/legacy.html"),
        ).lastrowid
        conn.commit()
    finally:
        conn.close()
    assert client.get(f"/runs/{legacy_id}/report").status_code == 404

    # ---------- 大模型供应商界面配置（迁移 0038，全局动作） ----------
    # 供应商 / 模型的完整生命周期 + 测试连接。API Key 用 SECRET_1 当探针：它会被
    # POST 上去并加密落库（llm_provider.api_key_enc）——绝不能出现在审计 detail /
    # 任何 audit 列里（全表扫描盯着）。测试连接 monkeypatch 假传输
    # （AGENTS §2.2：测试与冒烟绝不连真实模型服务）。
    import iims_server.llm_gateway as _llm_mod

    class _FakeLlmResponse:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "OK"}}]}

    monkeypatch.setattr(
        _llm_mod, "_TRANSPORT", {"POST": lambda *a, **kw: _FakeLlmResponse()}
    )

    def _llm_model_row_id(text: str) -> str:
        conn = db.connect(paths.db_file())
        try:
            return str(conn.execute(
                "SELECT id FROM llm_model WHERE model_id = ? LIMIT 1", (text,)
            ).fetchone()["id"])
        finally:
            conn.close()

    llm_token = _csrf(client, "/settings/llm")
    assert (
        client.post(
            "/settings/llm/providers",
            data={"csrf_token": llm_token, "name": "审计供应商"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    provider_id = _id_by_name("llm_provider", "审计供应商")
    assert (
        client.post(
            f"/settings/llm/providers/{provider_id}",
            data={
                "csrf_token": llm_token,
                "name": "审计供应商",
                "base_url": "https://llm.audit.example.com/v1",
                "api_format": "openai",
                "api_key": SECRET_1,
                "enabled": "1",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/settings/llm/providers/{provider_id}/models",
            data={"csrf_token": llm_token, "model_id": "audit-model-a", "enabled": "1"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    model_a = _llm_model_row_id("audit-model-a")
    assert (
        client.post(
            f"/settings/llm/providers/{provider_id}/models",
            data={"csrf_token": llm_token, "model_id": "audit-model-b", "enabled": "1"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    model_b = _llm_model_row_id("audit-model-b")
    assert (
        client.post(
            f"/settings/llm/providers/{provider_id}/models/{model_a}",
            data={
                "csrf_token": llm_token,
                "model_id": "audit-model-a",
                "context_window": "8192",
                "max_output_tokens": "",
                "enabled": "1",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/settings/llm/providers/{provider_id}/models/{model_a}/default",
            data={"csrf_token": llm_token},
            follow_redirects=False,
        ).status_code
        == 303
    )
    # 测试连接（假传输）：test_llm 审计（ok 态）。
    assert (
        client.post(
            "/settings/llm/test",
            data={"csrf_token": llm_token, "provider_id": provider_id,
                  "model_row_id": model_a},
            follow_redirects=False,
        ).status_code
        == 303
    )
    # 项目级选择两态各走一次（selected / cleared），键集跨分支一致。
    assert (
        client.post(
            f"/projects/{slug}/llm",
            data={"csrf_token": _csrf(client, f"/projects/{slug}"),
                  "model_row_id": model_a},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/llm",
            data={"csrf_token": _csrf(client, f"/projects/{slug}"), "model_row_id": ""},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/settings/llm/providers/{provider_id}/models/{model_b}/delete",
            data={"csrf_token": llm_token},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/settings/llm/providers/{provider_id}/delete",
            data={"csrf_token": llm_token},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- 账户：改自己的密码（会话轮换）→ 登出（吊销会话） ----------
    assert (
        client.post(
            "/me",
            data={
                "csrf_token": _csrf(client, "/me"),
                "current_password": ADMIN_PASSWORD,
                "new_password": SECRET_3,
                "confirm_password": SECRET_3,
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            "/logout",
            data={"csrf_token": _csrf(client, "/me")},
            follow_redirects=False,
        ).status_code
        == 303
    )
    return snapshots


def _first_id(table: str) -> str:
    conn = db.connect(paths.db_file())
    try:
        return str(conn.execute(f"SELECT id FROM {table} ORDER BY id LIMIT 1").fetchone()["id"])
    finally:
        conn.close()


def _id_by_name(table: str, name: str) -> str:
    """按名字取 id（flink_link / rocketmq_cluster 的 id 是 uuid，`_first_id` 的
    `ORDER BY id` 取字典序第一个，同名多行时会拿错——这里按创建时用的唯一名字定位）。"""
    conn = db.connect(paths.db_file())
    try:
        return str(conn.execute(
            f"SELECT id FROM {table} WHERE name = ? ORDER BY id LIMIT 1", (name,)
        ).fetchone()["id"])
    finally:
        conn.close()


def _cmdb_asset_id(project_slug: str, asset_type: str) -> str:
    """按类型取台账行 id（`cmdb_asset` 没有 name 列，`_id_by_name` 用不上）。"""
    conn = db.connect(paths.db_file())
    try:
        return str(conn.execute(
            "SELECT id FROM cmdb_asset WHERE scope = ? AND asset_type = ?"
            " ORDER BY id LIMIT 1",
            (project_slug, asset_type),
        ).fetchone()["id"])
    finally:
        conn.close()


def _instance_id_of(project_slug: str) -> str:
    conn = db.connect(paths.db_file())
    try:
        return str(
            conn.execute(
                "SELECT id FROM db_instance WHERE project_id = ?", (project_slug,)
            ).fetchone()["id"]
        )
    finally:
        conn.close()


def _user_id(username: str) -> str:
    conn = db.connect(paths.db_file())
    try:
        return str(
            conn.execute("SELECT id FROM user WHERE username = ?", (username,)).fetchone()["id"]
        )
    finally:
        conn.close()


def _latest_slug() -> str:
    """项目表里最后创建的那个 slug（刚 POST 出来的"一次性项目"）。"""
    conn = db.connect(paths.db_file())
    try:
        return str(
            conn.execute("SELECT slug FROM project ORDER BY created_at DESC, slug DESC LIMIT 1")
            .fetchone()["slug"]
        )
    finally:
        conn.close()


@pytest.fixture
def written(server_client, server_admin, login, world, tmp_path, monkeypatch):
    """跑完所有写路径，返回 ``(audit 全表行, Secrets)``。

    密文探针 = **中途快照 ∪ 结束快照**；由于流程结束时库里已无口令密文，
    口令那一类完全来自中途快照（评审 Important-1 的修复点）。
    """
    admin, password = server_admin
    login(admin.username, password)
    bundle = _build_bundle(tmp_path, "audit-secrets", [_bundle_spec()])
    snapshots = _run_every_write(server_client, world, bundle, monkeypatch)

    all_snapshots = [*snapshots, _ciphertexts()]
    password_ciphertext = sorted({value for pw, _ in all_snapshots for value in pw})
    webhook_ciphertext = sorted({value for _, wh in all_snapshots for value in wh})
    secrets = Secrets(
        plaintext=[
            ADMIN_PASSWORD,
            SECRET_1,
            SECRET_2,
            SECRET_3,
            SECRET_WEBHOOK,
            SECRET_WECOM_WEBHOOK,
            # 导出配置包的口令：走的是同样的"POST 上来、服务端用一次"的路径，
            # 所以必须和其它明文口令一起被全表扫描盯着。
            EXPORT_PASSWORD,
            f"wrong-{SECRET_1}",
        ],
        password_ciphertext=password_ciphertext,
        webhook_ciphertext=webhook_ciphertext,
    )
    return _rows(), secrets


# ---------- 1. 全表扫描：detail_json 不含任何明文/密文敏感串 ----------


def test_audit_details_never_contain_secrets(written):
    """**全表**扫描：任何审计行的 ``detail_json`` 都不含明文口令 / webhook（也不含密文）。

    扫描的是 ``detail_json`` 这一个字段——它是唯一由调用点自由填写的审计字段；
    ``user_id`` / ``object_id`` 是 UUID、``ip`` 是地址、``action`` 是代码字面量，
    都不可能含用户输入的口令。

    **四类探针逐条非空**（Important-1 的空跑修复）：少了任何一条，扫描就会在"该类探针根本
    没采到"的假绿状态下通过——实测过：把口令密文写进 ``detail`` 时初版全绿。
    """
    rows, known = written
    assert rows, "一条审计都没有：写路径没跑起来，扫描是空跑"
    assert known.plaintext, "没有采集到任何明文探针"
    assert known.password_ciphertext, (
        "口令密文探针为空：库里没有带口令的实例（或采集点写在实例被删之后），"
        "这条扫描对 password_enc 分支是空跑"
    )
    assert known.webhook_ciphertext, "webhook 密文探针为空：webhook 没写进去，这条扫描是空跑"

    leaks = [
        (row["id"], row["action"], secret)
        for row in rows
        for secret in known.all
        if secret in row["detail_json"]
    ]
    assert not leaks, f"审计 detail_json 里出现敏感串：{leaks}"


def test_audit_secrets_are_absent_from_every_column(written):
    """更宽的扫描：敏感串不许出现在审计行的**任一列**（含 ``object_id`` / ``ip``）。

    比上一条严：``detail`` 之外还有 ``object_id`` 这类"随手塞 id 进去"的位置，将来若有人
    把 webhook 当 object_id 记进来，上一条查不到、这一条查得到。
    """
    rows, known = written
    # Minor-3：宽扫描自身也要防"空表真空通过"。
    assert rows, "一条审计都没有：写路径没跑起来，扫描是空跑"
    assert known.all, "没有任何敏感串探针：扫描是空跑"
    leaks = [
        (row["id"], row["action"], column, secret)
        for row in rows
        for column, value in row.items()
        if isinstance(value, str)
        for secret in known.all
        if secret in value
    ]
    assert not leaks, f"审计行里出现敏感串：{leaks}"


# ---------- 2. detail 键集合（核心交付物：后续导出/检索按这张表取字段） ----------


def test_every_action_detail_has_the_expected_keys(written):
    """**S2 各写动作**的 ``detail`` 键集合与 ``DETAIL_KEYS`` 逐字一致（Minor-4 的措辞订正）。

    这条既是"键表"的可执行文档，也是"值混进 detail"的守卫：把 URL / 备注 / 口令塞进
    detail 会多出一个键，这里立刻红（而不是等到有人肉眼看审计页才发现）。
    """
    rows, _ = written
    seen: dict[str, set[str]] = {}
    for row in rows:
        detail = json.loads(row["detail_json"])
        assert isinstance(detail, dict), row
        seen.setdefault(row["action"], set()).update(detail)

    missing = sorted(set(DETAIL_KEYS) - set(seen))
    assert not missing, f"这些动作在本次流程里没被触发，键表无从核对：{missing}"
    for action, expected in DETAIL_KEYS.items():
        assert seen[action] == expected, f"{action} 的 detail 键是 {seen[action]}，期望 {expected}"
    for action in EMPTY_DETAIL_ACTIONS:
        assert action in seen, f"{action} 没被触发"
        assert seen[action] == set(), f"{action} 的 detail 应当为空：{seen[action]}"


# ---------- 3. 项目作用域口径：带 project_id 的行必须凑齐 user_id 与 ip ----------


def test_project_scoped_audit_rows_carry_project_user_and_ip(written):
    """``project_id != ''`` ⇒ ``user_id != ''`` 且 ``ip != ''``（一次性全局检查）。

    覆盖 Task 10/11/12/13 的全部项目动作：单条页面的用例各断言各的动作，
    漏一条就是漏一条；这里把口径升成"**只要**带 project_id 就必须凑齐"。

    ``len(scoped) >= 8`` 这条下限**只防"一条项目动作都没跑"**（Minor-5）：
    它**不**定义"哪些动作必须有 project_id"——那是各页面模块逐动作覆盖的事
    （``test_server_web_projects/targets/instances/bundle_import`` 各断言各的）。
    当前流程实测 12 条项目作用域审计行（create/update/delete_project、webhook、
    4 条 targets、4 条 instances），下限 8 留了余量，故意不钉死数字：
    以后合并/拆分动作时不该因为"少了一条"而误红。
    """
    rows, _ = written
    scoped = [row for row in rows if row["project_id"]]
    assert len(scoped) >= 8, f"项目作用域审计行只有 {len(scoped)} 条，覆盖不足：{rows}"
    for row in scoped:
        # **唯一的例外**：定时任务触发的轮次没有操作者（`detail.scheduled` = True），
        # user_id / ip 如实留空。刻意按 detail 标记放行，而不是放宽整条断言——
        # 手工触发的轮次仍然必须凑齐 user_id + ip。
        if json.loads(row["detail_json"]).get("scheduled"):
            assert row["user_id"] == "" and row["ip"] == "", row
            continue
        assert row["user_id"], f"{row['action']} 带 project_id 却没有 user_id：{row}"
        assert row["ip"], f"{row['action']} 带 project_id 却没有 ip：{row}"

    # 反向：全局动作（建用户 / 停用启用 / 重置删除 / 登录登出 / 改自己密码 / 导入包）
    # 不得写 project_id，否则上面的口径会以为它们是项目动作。
    for row in rows:
        if row["action"] in GLOBAL_ACTIONS:
            assert row["project_id"] == "", f"{row['action']} 不该有 project_id：{row}"


def test_import_bundle_audit_row_is_global_and_scanned(written):
    """Task 13 的 ``import_bundle`` 是**多项目动作**：``project_id`` / ``object_id`` 都是空串。

    这条是评审 Important-2 的前向验收：初版的写流程**根本没有 import 步骤**，
    ``GLOBAL_ACTIONS`` 里的 ``import_bundle`` 一次都没触发，"它 project_id 为空"这句断言
    实际没跑。现在流程真的走上传 + apply 两条路由，这里再逐字钉一遍。
    """
    rows, known = written
    imported = [row for row in rows if row["action"] == "import_bundle"]
    assert len(imported) == 1, f"import_bundle 审计行应恰好 1 条：{imported}"
    row = imported[0]
    assert row["project_id"] == "", row
    assert row["object_id"] == "", row
    assert row["user_id"] and row["ip"], row
    # 该行同样要过全表全列扫描（与第一条口径一致，不是另写一套）
    for secret in known.all:
        assert secret not in row["detail_json"], f"import_bundle 的 detail 里出现敏感串：{secret}"


def test_audit_rows_are_ordered_by_autoincrement_id(written):
    """审计全表的 ``id`` 严格递增——本模块的"全表扫描"与审计页分页都按它定序。

    ``at`` 是本地时区字符串，同一秒内可能并列；``id`` 不会。这条钉住的是**扫描本身的前提**，
    不是页面行为（页面那条在 ``test_server_web_admin_grants.py``）。
    """
    rows, _ = written
    ids = [row["id"] for row in rows]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)
