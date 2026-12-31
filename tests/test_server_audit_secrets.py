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
- ``_check_audit_details_never_contain_secrets`` 逐条断言**四类探针都非空**：明文、口令密文、
  webhook 明文、webhook 密文。少了任何一条，"库里没有密文所以扫描通过"的假绿就会被挡住。

**探针值是"定长且足够独特"的假值**（``FAKE_...`` 前缀 + 32 位随机串），并把它拼进
``db_instance`` 的 ``username``/``host`` 里当"陪跑诱饵"：字符串包含断言最怕"口令恰好是
一个常见子串"（例如 ``"root"`` 就在 ``username='root'`` 里）而变成恒真的假绿。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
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

try:  # 组合鉴别（M1）的依赖；缺失时整段跳过，不影响其余写路径
    import pyotp

    MFA_AVAILABLE = True
except ImportError:  # pragma: no cover
    MFA_AVAILABLE = False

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

#: 邮箱核验令牌的**明文**（`_run_every_write` 的邮箱段捕获）：令牌明文只出现在邮件里，
#: 库里只存哈希——它们也不许出现在审计的任何一列（fixture 把它们并进 Secrets 明文清单，
#: 让全表全列扫描顺带盯住"令牌不进审计"）。
_EMAIL_TOKEN_PLAINTEXTS: list[str] = []

#: 导入包里的项目身份（= 预览页 ``mode:<key>`` 表单字段的后缀）。
BUNDLE_PROJECT_ID = "id-audit-bundle"
#: 导入包里的项目 slug（空闲时会被沿用）。
BUNDLE_SLUG = "p-audit-bundle"

#: S2 各写动作的 ``detail`` **键集合**（Task 15 的核心交付物：后续导出/检索按这张表取字段）。
#: 值也是"防手滑"的守卫：某个路由不小心把值（URL / 备注 / 口令）塞进 detail 时，
#: 键集合会多出来一个，这里立刻红。
DETAIL_KEYS = {
    "create_project": {"name", "slug", "customer"},
    "update_project": {"changed", "enabled", "notify_scenes"},
    "set_project_webhook": {"state"},
    "set_ssh_host_key": {"port", "state"},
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
    # 组合鉴别（M1，2026-12-01）：detail 只放用途/方法/原因码/计数。
    # **验证码、恢复码、TOTP 种子、许可明文一律不登记**——登记了就说明有人把它们写进去了。
    "mfa_bound": {"purpose"},
    "mfa_bind_started": {"purpose", "self_service"},
    "mfa_bind_failed": {"reason"},
    "mfa_verified": {"method"},
    "mfa_verify_failed": {"reason", "locked"},
    "mfa_locked": {"minutes"},
    "mfa_unlocked": set(),
    "mfa_reset": {"target_username"},
    "mfa_permit_issued": {"purpose", "expires_at"},
    "mfa_recovery_regenerated": {"count", "method"},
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
    "change_deploy_app": {"op", "name"},
    "change_deploy_environment": {"op", "name"},
    "change_deploy_artifact": {"op", "app_id", "version"},
    "change_deploy_target": {"op", "app_id", "environment_id", "asset_id"},
    "change_deploy_template": {"op", "app_id", "name", "executor_kind"},
    # v2.1 部署需求单（`deploy_workflow.py`）：提交冻结只记引用与摘要；审批类动作只记
    # spec_hash 与说明是否非空（说明全文留在订单行），快照拒绝只记固定 reason 码。
    "deploy_order_created": {"app_id", "environment_id", "template_id", "artifact_id",
                             "executor_kind", "target_count", "spec_hash"},
    "deploy_order_approved": {"spec_hash"},
    "deploy_order_rejected": {"spec_hash", "reason"},
    "deploy_order_cancelled": {"spec_hash", "reason"},
    "deploy_order_expired": {"spec_hash"},
    "deploy_snapshot_refused": {"reason"},
    # v2.1 部署运行（D07，`deploy_executor.py` / `deploy_workflow.py`）：开始/结束/回滚新建。
    "deploy_run_started": {"order_id", "executor_kind", "spec_hash"},
    "deploy_run_finished": {"status", "exit_code"},
    "deploy_rollback_requested": {"source_run_id", "source_order_id", "new_order_id"},
    # v2.1 部署健康检查（D08/D09，`deploy_health.py`）：请求巡检（自动与手动共用）。
    # inspection_run_id 为 null = 执行器忙未真启动；目标数只计数。
    "deploy_health_requested": {"inspection_run_id", "target_count"},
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
    # 系统级 SMTP 邮件通道（`routes_system_smtp.py`，迁移 0049）：全局动作、
    # project_id 为空。`system_smtp_set` 记基础设施信息（host/port/use_tls/enabled）
    # 与密码状态（password_state）；`system_smtp_test` 记发送状态、归类码与收件人
    # 个数——**绝不记**密码明文、密文、收件人地址明细或异常原文（测试失败也写审计，
    # 只记归类码，见 routes_system_smtp 模块 docstring）。
    "system_smtp_set": {"state", "host", "port", "use_tls", "enabled", "password_state"},
    "system_smtp_test": {"state", "error_code", "recipients_count"},
    # 邮箱绑定与核验（`routes_home` / `routes_email`，迁移 0049 D3）：账号级动作、
    # project_id 为空。`email_bind_requested` 记用途（bind/rebind）、收件域名与
    # sent 布尔；`email_verified` 记核验后的域名与是否换绑（rebind）。
    # **绝不记**完整邮箱地址（PII）与令牌明文/哈希（凭据材料）——两者都在
    # `_run_every_write` 的邮箱段真实出现，本模块的全表全列扫描盯着。
    "email_bind_requested": {"purpose", "domain", "sent"},
    "email_verified": {"domain", "rebind"},
    # 自助密码重置（`routes_email`，迁移 0049 D4）：账号级动作、project_id 为空，
    # 申请者是匿名访客（`ip` 列是唯一归属信息）。`password_reset_requested` 记目标
    # 账号 user_id、收件域名与 sent 布尔；`password_reset_completed` 只记目标账号
    # user_id（成功才写）。完整邮箱（PII）、令牌明文/哈希与新旧密码都在
    # `_run_every_write` 的密码重置段真实出现，本模块的全表全列扫描盯着。
    "password_reset_requested": {"user_id", "domain", "sent"},
    "password_reset_completed": {"user_id"},
    # 拒绝类审计（审查 I，2026-12-20）：固定枚举 reason（token_invalid /
    # target_unavailable / token_race / account_unavailable / email_conflict），
    # 令牌明文/哈希与邮箱地址绝不进（被拒的尝试往往连令牌都不存在）。
    "password_reset_failed": {"reason"},
    "email_verify_failed": {"reason"},
    # 忘记密码申请资格未命中（第二轮复核 L4 收口，2026-12-20）：与 login_failed
    # 同粒度的拒绝类审计。reason 固定枚举（no_eligible_target，刻意不区分未命中
    # 原因——审计页不该比统一响应更能区分"不存在/停用/未核验/高权限"）；只记
    # 收件域名，完整邮箱（PII）绝不进。
    "password_reset_refused": {"reason", "domain"},
}
#: 这些动作的 ``detail`` 是**空对象**（没有可记的结构事实，或值本身就是硬边界）。
EMPTY_DETAIL_ACTIONS = {
    "login",
    "logout",
    "change_password",
    "enable_user",
    "disable_user",
    "reset_password",
    "mfa_unlocked",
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
    # 组合鉴别（M1）：全部是账号级动作，不属于任何项目
    "mfa_bound",
    "mfa_bind_started",
    "mfa_bind_failed",
    "mfa_verified",
    "mfa_verify_failed",
    "mfa_locked",
    "mfa_unlocked",
    "mfa_reset",
    "mfa_permit_issued",
    "mfa_recovery_regenerated",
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
    # 系统级 SMTP 邮件通道（迁移 0049）：系统级单例配置，不属于任何项目。
    "system_smtp_set",
    "system_smtp_test",
    # 邮箱绑定与核验（迁移 0049 D3）：账号级动作，不属于任何项目。
    "email_bind_requested",
    "email_verified",
    # 自助密码重置（迁移 0049 D4）：匿名访客发起的账号级动作，不属于任何项目。
    "password_reset_requested",
    "password_reset_completed",
    # 拒绝类审计（审查 I）：匿名访客发起，不属于任何项目。
    "password_reset_failed",
    "email_verify_failed",
    # 忘记密码申请资格未命中（第二轮复核 L4）：匿名访客发起，不属于任何项目。
    "password_reset_refused",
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
    # 组合鉴别（M1）的跨段状态：许可/种子/口令要在"切换策略前"与"切回后"两段之间传递。
    # 用一个字典而不是一串局部变量，是因为中间还夹着十几段无关的写路径。
    _mfa: dict[str, str] = {}
    # 每次跑流程都把"已消费时间步"记账清零：这是进程级状态，不复位的话第二次
    # 运行（同一 pytest 进程里的其它用例）会误以为窗口已被占满。
    _STEPS_USED.clear()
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
                # 新版表单的推送场景哨兵 + 三个场景全开（迁移 0048）：
                # detail 因此会多出 notify_scenes 键（闭集 key，无敏感面）
                "notify_present": "1",
                "notify_run_failure": "1",
                "notify_ops_todo": "1",
                "notify_sync_check": "1",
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

    # ---------- SSH 主机指纹：写入成功应只审计目标、端口和动作状态 ----------
    assert client.post(
        f"/projects/{slug}/monitoring/hosts",
        data={"csrf_token": token, "ip": "203.0.113.110", "type": "应用服务器"},
        follow_redirects=False,
    ).status_code == 303
    assert client.post(
        f"/projects/{slug}/monitoring/hosts/203.0.113.110/ssh-host-key",
        data={
            "csrf_token": token, "port_snapshot": "22", "revision_snapshot": "0",
            "fingerprint": "SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        },
        follow_redirects=False,
    ).status_code == 303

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

    # ---------- 系统级 SMTP 邮件通道（迁移 0049，routes_system_smtp）----------
    # 保存 + 测试发送两条审计动作（system_smtp_set / system_smtp_test）。发送走
    # monkeypatch 的假 SystemMailResult（绝不连真实 SMTP，AGENTS §2.2）；口令用
    # SECRET_1 —— 它若出现在审计任何一列，下面的宽扫描立刻红。位置在流程前段：
    # 这两条路由都要 5 分钟内再鉴别，放太晚会被会话时长误伤。
    import iims_server.web.routes_system_smtp as _system_smtp_routes
    from iims_server.system_mailer import SystemMailResult

    monkeypatch.setattr(
        _system_smtp_routes,
        "send_system_mail",
        lambda *a, **kw: SystemMailResult(
            sent=True, error_code="sent", message="邮件已发送到 1 个收件人"
        ),
    )
    assert (
        client.post(
            "/settings/system-smtp",
            data={
                "csrf_token": _csrf(client, "/settings/system-smtp"),
                "host": "smtp.audit.example.com",
                "port": "465",
                "user": "no-reply@audit.example.com",
                "password": SECRET_1,
                "from_addr": "no-reply@audit.example.com",
                "use_tls": "1",
                "enabled": "1",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            "/settings/system-smtp/test",
            data={"csrf_token": _csrf(client, "/settings/system-smtp"),
                  "test_recipients": f"{SECRET_1}@audit.example.com"},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- 邮箱绑定与核验（迁移 0049 D3，routes_home / routes_email）----------
    # 首绑（审查 M6 后与换绑同口径：root 刚完成再鉴别，窗口内照常通过）+ 核验消费 +
    # 换绑 + 换绑消费：四条动作各落一行审计（email_bind_requested ×2、
    # email_verified ×2），键集与 DETAIL_KEYS 核对。发信 monkeypatch 成捕获正文
    # 的假实现（绝不连真实 SMTP，AGENTS §2.2）；**令牌明文**经 _EMAIL_TOKEN_PLAINTEXTS
    # 交给 fixture 进 Secrets 明文清单——审计全表全列扫描因此盯住"令牌明文绝不进审计"。
    # 链接生成要求 IIMS_BASE_URL（缺失/非法时拒发），这里 monkeypatch 一个合法值。
    import re as _re

    import iims_server.web.routes_email as _email_routes
    import iims_server.web.routes_home as _home_routes
    from iims_server.system_mailer import SystemMailResult as _SMR

    _EMAIL_TOKEN_PLAINTEXTS.clear()

    def _fake_system_mail(subject, body, recipients, *, purpose, conn):
        match = _re.search(r"token=([A-Za-z0-9_\-]+)", body)
        if match:
            _EMAIL_TOKEN_PLAINTEXTS.append(match.group(1))
        return _SMR(sent=True, error_code="sent", message="邮件已发送到 1 个收件人")

    monkeypatch.setattr(_home_routes, "send_system_mail", _fake_system_mail)
    monkeypatch.setattr(_email_routes, "send_system_mail", _fake_system_mail)
    monkeypatch.setenv("IIMS_BASE_URL", "http://audit-mail.example")

    def _consume_latest_token() -> None:
        """GET 确认页取 CSRF（登录前双提交）→ POST 原子消费。"""
        token_plain = _EMAIL_TOKEN_PLAINTEXTS[-1]
        page = client.get("/email/verify", params={"token": token_plain})
        assert page.status_code == 200, page.text
        posted = client.post(
            "/email/verify",
            data={"csrf_token": extract_csrf(page.text), "token": token_plain},
        )
        assert posted.status_code == 200 and "邮箱验证成功" in posted.text, posted.text
        # 拒绝类审计（审查 I）：同一令牌重放消费 → email_verify_failed 落一行
        # （reason=token_invalid），键集与 DETAIL_KEYS 核对；detail 不含令牌与邮箱。
        replay = client.post(
            "/email/verify",
            data={"csrf_token": extract_csrf(page.text), "token": token_plain},
        )
        assert "链接无效或已失效" in replay.text, replay.text

    # 首绑：root@audit.example.com（303 → /me?email_sent=1）
    assert (
        client.post(
            "/me/email",
            data={"csrf_token": _csrf(client, "/me"), "email": "root@audit.example.com"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    _consume_latest_token()
    # 换绑：把冷却窗口拨过去（首绑令牌 5 分钟内），root 已绑定 → 走再鉴别闸门
    # （本会话刚登录、reauth_at = 登录时刻，窗口还开着，照 routes_admin 同一模式放行）。
    conn = db.connect(paths.db_file())
    try:
        conn.execute("UPDATE user_email_token SET created_at = ?", ("2000-01-01T00:00:00+08:00",))
        conn.commit()
    finally:
        conn.close()
    assert (
        client.post(
            "/me/email",
            data={"csrf_token": _csrf(client, "/me"), "email": "root2@audit.example.com"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    _consume_latest_token()

    # ---------- 自助密码重置（迁移 0049 D4，routes_email 的匿名闭环）----------
    # root 是超管、不走自助重置（任务拍板：高权限账号不发邮件），所以经 DAO 造一个
    # 已核验邮箱的普通账号，再走匿名申请 → 打开链接 → 提交新密码的完整闭环：
    # password_reset_requested / password_reset_completed 各落一行审计，键集与
    # DETAIL_KEYS 核对。新口令拼 SECRET_1 探针——改密后的密码串不该出现在审计任何
    # 一列。发信 monkeypatch 与 IIMS_BASE_URL 沿用上面邮箱段的两件套；令牌明文经
    # 同一个正则被 _EMAIL_TOKEN_PLAINTEXTS 捕获并进明文清单。匿名路由不要求会话，
    # 也不动 root 的登录态（改密吊销的是 resetuser 自己的会话）。限流账本已落库
    # （迁移 0050）且随本用例的临时库隔离，无需像进程内时代那样先复位。
    from iims_server.core import auth as _core_auth
    from iims_server.dao import users as _users_dao

    conn = db.connect(paths.db_file())
    try:
        _reset_user = _users_dao.create(
            conn,
            username="resetuser",
            password_record=_core_auth.make_password_record(f"Old-{SECRET_1}-a1"),
        )
        _users_dao.set_email(conn, _reset_user.id, "reset@audit.example.com")
        _users_dao.mark_email_verified(conn, _reset_user.id)
    finally:
        conn.close()
    assert (
        client.post(
            "/forgot-password",
            data={
                "csrf_token": _csrf(client, "/forgot-password"),
                "email": "reset@audit.example.com",
            },
        ).status_code
        == 200
    )
    # 拒绝类审计（第二轮复核 L4，2026-12-20）：资格未命中的申请也落
    # password_reset_refused（reason=no_eligible_target）——匿名凭据尝试被拒必须
    # 留痕。被探测的地址（nobody@audit.example.com）不该出现在审计任何一列，
    # 下面的全表全列扫描盯着。
    assert (
        client.post(
            "/forgot-password",
            data={
                "csrf_token": _csrf(client, "/forgot-password"),
                "email": "nobody@audit.example.com",
            },
        ).status_code
        == 200
    )
    _RESET_TOKEN = _EMAIL_TOKEN_PLAINTEXTS[-1]
    _reset_form = client.get("/reset-password", params={"token": _RESET_TOKEN})
    assert _reset_form.status_code == 200 and "重置密码" in _reset_form.text
    _reset_done = client.post(
        "/reset-password",
        data={
            "csrf_token": extract_csrf(_reset_form.text),
            "token": _RESET_TOKEN,
            "new_password": f"New-{SECRET_1}-a1",
            "confirm_password": f"New-{SECRET_1}-a1",
        },
    )
    assert _reset_done.status_code == 200 and "密码已重置" in _reset_done.text, _reset_done.text
    # 拒绝类审计（审查 I）：闭环后再提交一次（令牌已消费）→ password_reset_failed
    # 落一行（reason=token_invalid），键集与 DETAIL_KEYS 核对；detail 不含令牌与邮箱。
    _reset_replay = client.post(
        "/reset-password",
        data={
            "csrf_token": _csrf(client, "/forgot-password"),
            "token": _RESET_TOKEN,
            "new_password": f"Again-{SECRET_1}-a1",
            "confirm_password": f"Again-{SECRET_1}-a1",
        },
    )
    assert "链接无效或已过期" in _reset_replay.text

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

    # ---------- 部署台账（M0051）----------
    cmdb_url = f"/projects/{slug}/cmdb"
    assert client.post(
        f"{cmdb_url}/apps", data={"csrf_token": token, "name": "审计部署应用", "kind": "application"},
        follow_redirects=False,
    ).status_code == 303
    deploy_app_id = _id_by_name("deploy_app", "审计部署应用")
    manifests = paths.deploy_root() / "manifests"
    manifests.mkdir(parents=True)
    (manifests / "audit.yml").touch()
    assert client.post(
        f"/projects/{slug}/deploy/templates",
        data={"csrf_token": token, "app_id": deploy_app_id, "name": "审计部署模板",
              "executor_kind": "kubectl", "definition_json": '{"manifest":"audit.yml"}',
              "param_schema_json": "[]"},
        follow_redirects=False,
    ).status_code == 303
    assert client.post(
        f"{cmdb_url}/environments", data={"csrf_token": token, "name": "审计部署环境", "kind": "test"},
        follow_redirects=False,
    ).status_code == 303
    deploy_env_id = _id_by_name("deploy_environment", "审计部署环境")
    assert client.post(
        f"{cmdb_url}/artifacts",
        data={"csrf_token": token, "app_id": deploy_app_id, "version": "1.2.3",
              "kind": "image", "reference": "registry.example.test/web:1.2.3"},
        follow_redirects=False,
    ).status_code == 303
    assert client.post(
        f"{cmdb_url}/targets",
        data={"csrf_token": token, "app_id": deploy_app_id, "environment_id": deploy_env_id,
              "asset_id": instance_asset},
        follow_redirects=False,
    ).status_code == 303

    # 部署需求单（D05）：覆盖创建、批准、拒绝、取消、过期撞上落库和快照拒绝 6 个审计动作。
    from iims_server import deploy_workflow as _deploy_workflow
    from iims_server.core import auth as _core_auth
    from iims_server.dao import users as _users_dao

    _deploy_conn = db.connect(paths.db_file())
    try:
        _deploy_tpl = _deploy_conn.execute(
            "SELECT id FROM deploy_template WHERE scope = ? AND name = ?",
            (slug, "审计部署模板"),
        ).fetchone()["id"]
        _deploy_art = _deploy_conn.execute(
            "SELECT id FROM deploy_artifact WHERE scope = ? AND version = '1.2.3'",
            (slug,),
        ).fetchone()["id"]
        _deploy_tgt = _deploy_conn.execute(
            "SELECT id FROM deploy_target WHERE scope = ?", (slug,),
        ).fetchone()["id"]
        _deploy_requester = _user_id("root")
        _deploy_approver = _users_dao.create(
            _deploy_conn,
            username="deploy_audit_approver",
            password_record=_core_auth.make_password_record("DeployAudit123"),
        ).id

        def _audit_order() -> str:
            return _deploy_workflow.create_order(
                all_scope(), _deploy_conn, slug,
                title="审计部署需求单", reason="覆盖部署单审计动作",
                app_id=deploy_app_id, environment_id=deploy_env_id,
                template_id=_deploy_tpl, artifact_id=_deploy_art,
                target_ids=[_deploy_tgt], params={}, health_check=True,
                user_id=_deploy_requester, ip="127.0.0.1",
            )

        _approved_order = _audit_order()
        assert _deploy_workflow.change_order(
            all_scope(), _deploy_conn, slug, _approved_order,
            action="approve", note="", user_id=_deploy_approver,
            can_edit=True, can_run=True, reauthenticate=lambda: None, ip="127.0.0.1",
        ) == ""
        _rejected_order = _audit_order()
        assert _deploy_workflow.change_order(
            all_scope(), _deploy_conn, slug, _rejected_order,
            action="reject", note="审计拒绝说明", user_id=_deploy_approver,
            can_edit=True, can_run=True, reauthenticate=lambda: None, ip="127.0.0.1",
        ) == ""
        _cancelled_order = _audit_order()
        assert _deploy_workflow.change_order(
            all_scope(), _deploy_conn, slug, _cancelled_order,
            action="cancel", note="审计取消说明", user_id=_deploy_requester,
            can_edit=True, can_run=True, reauthenticate=lambda: None, ip="127.0.0.1",
        ) == ""
        _expired_order = _audit_order()
        _deploy_conn.execute(
            "UPDATE deploy_order SET expires_at = ? WHERE scope = ? AND id = ?",
            ("2000-01-01T00:00:00+08:00", slug, _expired_order),
        )
        _deploy_conn.commit()
        assert "已过期" in _deploy_workflow.change_order(
            all_scope(), _deploy_conn, slug, _expired_order,
            action="approve", note="", user_id=_deploy_approver,
            can_edit=True, can_run=True, reauthenticate=lambda: None, ip="127.0.0.1",
        )
        _refused_order = _audit_order()
        _deploy_conn.execute(
            "UPDATE deploy_order SET spec_json = '{}' WHERE scope = ? AND id = ?",
            (slug, _refused_order),
        )
        _deploy_conn.commit()
        assert _deploy_workflow.change_order(
            all_scope(), _deploy_conn, slug, _refused_order,
            action="approve", note="", user_id=_deploy_approver,
            can_edit=True, can_run=True, reauthenticate=lambda: None, ip="127.0.0.1",
        ) == _deploy_workflow.SNAPSHOT_MISMATCH

        # D07 部署执行/终态/回滚新建三动作：假进程直接成功，跑两轮拿回滚点再回滚建单。
        import io as _io

        from iims_server import deploy_executor as _deploy_executor

        class _AuditFakeProcess:
            def __init__(self) -> None:
                self.stdout = _io.StringIO("部署输出一行\n")
                self.stderr = _io.StringIO("")
                self.returncode = 0
                self.pid = None

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def terminate(self):
                pass

            def kill(self):
                pass

        _audit_kube = paths.deploy_root() / "config" / "kubeconfig"
        _audit_kube.parent.mkdir(parents=True, exist_ok=True)
        _audit_kube.write_text("apiVersion: v1\n", encoding="utf-8")
        _audit_kube.chmod(0o600)
        import sys as _sys

        monkeypatch.setenv("IIMS_DEPLOY_KUBECTL_BIN", _sys.executable)
        monkeypatch.setattr(
            _deploy_executor, "spawn_process",
            lambda argv, env, cwd: _AuditFakeProcess(),
        )
        # D08 起 `_post_terminal` 在运行终态后会自动登记并触发健康巡检——流程里把
        # 巡检启动换成假入口：`deploy_health_requested` 审计行照样落（键表核对依赖
        # 它），又不占用 `INSPECTION_LOCK`（后面的 S3 真巡检要抢锁，绝不能被 skipped）。
        # deploy 域收尾后再解除补丁（独立 MonkeyPatch 实例，作用域只在这段）。
        _fake_health_start = pytest.MonkeyPatch()
        _fake_health_start.setattr(
            executor, "start_run_with_status",
            lambda project, kind, user, *, conn, ip="", triggered_by="manual":
                executor.RunStart(999_001, ""),
        )

        def _wait_audit_run(run_id_value: int) -> str:
            for _ in range(300):
                state = _deploy_conn.execute(
                    "SELECT status FROM deploy_run WHERE scope = ? AND id = ?",
                    (slug, run_id_value),
                ).fetchone()["status"]
                if state in ("succeeded", "failed", "interrupted") and not _deploy_executor.DEPLOY_LOCK.locked():
                    return state
                time.sleep(0.01)
            return ""

        def _approved_audit_order() -> str:
            order_id = _audit_order()
            assert _deploy_workflow.change_order(
                all_scope(), _deploy_conn, slug, order_id,
                action="approve", note="", user_id=_deploy_approver,
                can_edit=True, can_run=True, reauthenticate=lambda: None, ip="127.0.0.1",
            ) == ""
            return order_id

        _exec_order_1 = _approved_audit_order()
        _exec_run_1 = _deploy_executor.start_deploy(
            all_scope(), _deploy_conn, slug, _exec_order_1,
            user_id=_deploy_requester, ip="127.0.0.1", reauthenticate=lambda: None,
        )
        assert _wait_audit_run(_exec_run_1) == "succeeded"
        _exec_order_2 = _approved_audit_order()
        _exec_run_2 = _deploy_executor.start_deploy(
            all_scope(), _deploy_conn, slug, _exec_order_2,
            user_id=_deploy_requester, ip="127.0.0.1", reauthenticate=lambda: None,
        )
        assert _wait_audit_run(_exec_run_2) == "succeeded"
        assert _deploy_workflow.create_rollback_order(
            all_scope(), _deploy_conn, slug, _exec_run_2,
            user_id=_deploy_requester, ip="127.0.0.1",
        )
        # deploy 域收尾：解除健康巡检假启动补丁，S3 真巡检照常抢锁。
        _fake_health_start.undo()
    finally:
        _deploy_conn.close()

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

    # ---------- 组合鉴别（M1）：九条登录期审计动作 ----------
    # 位置刻意排在 `disable/enable/reset-password` **之前**：
    #   * 自助动作（重发恢复码 / 更换验证器）要求"当前密码正确 + 当前因子 active"，
    #     而 `reset-password` 会把因子之外的账号口径也一起改（must_change_password），
    #     并让受限态改密重写口令——放在它之后会让自助段拿不到已知的当前口令；
    #   * `mfa_reset` 之后因子不再是 active，自助路径就再也走不通了（那是设计在拒绝）。
    # 所以这一段的**末尾**才做 reset，保证三条只在管理会话下走得通的动作都有位置。
    bob_password = SECRET_2
    if MFA_AVAILABLE:
        permit_resp = client.post(
            f"/admin/users/{bob_id}/mfa/permit",
            data={"csrf_token": admin_token, "purpose": "initial_bind"},
            follow_redirects=False,
        )
        assert permit_resp.status_code == 200, permit_resp.text
        _mfa["permit"] = _latest_permit(permit_resp.text)
        _mfa["secret"], _mfa["password"] = _walk_binding(
            client, _mfa["permit"], "bob", SECRET_2
        )
        bob_password = _mfa["password"]
        _walk_login_and_failures(client, "bob", bob_password, _mfa["secret"])

        # MFA 段把浏览器切成了 bob 的身份，且 bob 的登录过程轮换过会话；
        # 后面的写路径都要求管理员，所以这里把管理员会话拿回来。
        #
        # **先把策略放回 prepare**：MFA 段为了走到绑定页临时切成了 enforced，
        # 而 root 没有第二因子——留在 enforced 会让随后的管理员登录也卡在绑定页。
        # 恢复 prepare 也顺带保证后面的写路径与"升级当天"的真实状态一致。
        _conn = db.connect(paths.db_file())
        try:
            from iims_server.dao import settings as _settings

            _settings.set(_conn, "mfa_mode", "prepare")
        finally:
            _conn.close()
        # 内联而不复用 `login` 夹具：那是 fixture 注入的闭包，本函数拿不到。
        client.cookies.clear()
        resp = client.post(
            "/login",
            data={
                "username": "root",  # `server_admin` 夹具建的超管
                "password": ADMIN_PASSWORD,
                "csrf_token": _csrf(client, "/login"),
                "next": "/",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303, resp.text
        # 重新登录换了会话，旧会话的 CSRF 不再有效（这是会话固定的正常行为）。
        # `token` 是流程开头从 `/projects` 拿的，这里一并刷新——后面还有三条路由用它。
        admin_token = _csrf(client, "/admin/users")
        token = _csrf(client, "/projects")

        # ---------- 三条只在**已登录的 bob** 下才走得通的 MFA 动作 ----------
        # `mfa_recovery_regenerated`（/me 重发恢复码）、`mfa_bind_started`（自助换绑）。
        # 口令用 `bob_password`——受限态改密已经把它换成了 `SECRET_2 + "-rotated"`，
        # 而那次改密是本段自己造成的，必须跟着一起跟进来。
        client.cookies.clear()
        _r = client.post(
            "/login",
            data={
                "username": "bob",
                "password": bob_password,
                "csrf_token": _csrf(client, "/login"),
                "next": "/",
            },
            follow_redirects=False,
        )
        assert _r.status_code == 303, _r.text[:200]
        # 登录第二步：`_fresh_code` 会等过一个时间步边界再算码——前面两次验证
        # （绑定确认、`_walk_login_and_failures` 的成功登录）已经各消费了一格，
        # 而 `VALID_WINDOW=1` 的窗口里只有三步可用（MFA-04 的防重放就架在这上面）。
        _r = client.post(
            "/login/step-up",
            data={
                "csrf_token": extract_csrf(client.get("/login/step-up").text),
                "code": _fresh_code(_mfa["secret"]),
            },
            follow_redirects=False,
        )
        assert _r.status_code == 303, _r.text[:200]
        _walk_me_mfa(client, bob_password, _mfa["secret"])
        _walk_self_service_rebind(client, bob_password, _mfa["secret"])

        # ---------- `mfa_reset`：管理重置（自助动作之后再也没得做）----------
        client.cookies.clear()
        resp = client.post(
            "/login",
            data={
                "username": "root",
                "password": ADMIN_PASSWORD,
                "csrf_token": _csrf(client, "/login"),
                "next": "/",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303, resp.text
        admin_token = _csrf(client, "/admin/users")
        assert (
            client.post(
                f"/admin/users/{bob_id}/mfa/reset",
                data={"csrf_token": admin_token},
                follow_redirects=False,
            ).status_code
            == 303
        )
        token = _csrf(client, "/projects")

    # 自助段改过 bob 的口令：这里用**当前生效值**重置，重置后口令才回到 `SECRET_2`
    # （`reset-password` 同时把 `must_change_password` 置 1，下一段登录流程照常处理）。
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


def _latest_permit(html: str) -> str:
    """管理页刚签发的许可**明文**。

    库里只存 sha256，所以明文只能从响应里取。许可被渲染在
    ``<p class="mono" style="word-break: break-all;">…</p>`` 里——按这个结构取，
    而不是"页面里第一个 43 字符串"：CSRF token 也是同样长度同样字符集，
    取错了会表现为"许可不可用"，看起来像服务端 bug。
    """
    import re

    found = re.search(
        r'class="mono" style="word-break: break-all;">([A-Za-z0-9_-]{43})<', html
    )
    assert found, "管理页没有渲染许可明文"
    return found.group(1)


def _walk_binding(client, permit: str, username: str, password: str) -> tuple[str, str]:
    """走完 ``登录 → (首登改密) → 提交许可 → 确认验证码``，返回 ``(种子, 生效口令)``。

    返回**生效口令**：新建用户会被强制改密，调用方后续登录必须用新口令。
    种子则用于后续每个时间步算码。

    失败登录（``mfa_bind_failed``）刻意在这一段里制造：提交一个过期的假许可即可，
    不需要另起一条用户。

    **必须先把策略切到 enforced**：准备模式下未绑定用户仍是"密码即登录"，
    登录响应不会 303 到绑定页——那样这段流程一步都走不下去。
    """
    from iims_server import secretstore
    from iims_server.dao import mfa as mfa_dao
    from iims_server.dao import settings as settings_dao

    conn = db.connect(paths.db_file())
    try:
        settings_dao.set(conn, "mfa_mode", "enforced")
    finally:
        conn.close()

    csrf = _csrf(client, "/login")
    resp = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": csrf, "next": "/"},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    # 新建用户第一次登录：先改密（`must_change_password` + `next_step='bind'`），
    # 改完才回到绑定页。这条顺序是 PRD §4.1 定的，不是测试绕路。
    # **新口令必须与旧口令不同**——受限态改密沿用了 `/me` 的那条校验。
    if resp.headers["location"].endswith("/login/step-up/password"):
        page = client.get("/login/step-up/password")
        resp = client.post(
            "/login/step-up/password",
            data={
                "csrf_token": extract_csrf(page.text),
                "current_password": password,
                "new_password": password + "-rotated",
                "confirm_password": password + "-rotated",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303, resp.text
        password = password + "-rotated"
    assert resp.headers["location"].endswith("/login/step-up/bind"), resp.headers["location"]

    # 假许可 → `mfa_bind_failed`（reason=permit_invalid）。用真实的许可形状，
    # 避免"因格式不对被更早一层挡掉"而漏掉这条审计。
    bind_page = client.get("/login/step-up/bind")
    resp = client.post(
        "/login/step-up/bind",
        data={"csrf_token": extract_csrf(bind_page.text), "action": "permit",
              "permit": "A" * 43},
        follow_redirects=False,
    )
    assert resp.status_code == 200 and "许可" in resp.text

    resp = client.post(
        "/login/step-up/bind",
        data={"csrf_token": extract_csrf(client.get("/login/step-up/bind").text),
              "action": "permit", "permit": permit},
        follow_redirects=False,
    )
    assert resp.status_code == 200, resp.text
    import re as _re

    _err = _re.search(r'class="alert error">([^<]*)<', resp.text)
    assert "bind-qr" in resp.text, (
        f"绑定页停在许可输入（错误：{_err.group(1) if _err else '无'}）")
    # 页面级断言留给 `test_server_mfa.py`；这里只关心"候选种子是否落库"，
    # 因为它决定下面能不能算出一个可确认的验证码。
    _pending = db.connect(paths.db_file())
    try:
        rows = [dict(r) for r in _pending.execute("SELECT * FROM mfa_bind_permit").fetchall()]
        factors = [dict(r) for r in _pending.execute("SELECT * FROM user_mfa_factor").fetchall()]
        assert _pending.execute(
            "SELECT pending_secret_enc FROM user_mfa_factor WHERE pending_secret_enc <> ''"
        ).fetchone(), f"许可没有换取种子（许可行={rows!r} 因子行={factors!r} db={paths.db_file()}）"
    finally:
        _pending.close()

    # 绑定页展示的是**候选**种子，确认与后续登录都用它
    conn = db.connect(paths.db_file())
    try:
        user_id = str(
            conn.execute("SELECT id FROM user WHERE username = ?", (username,)).fetchone()["id"]
        )
        factor = mfa_dao.get_factor(conn, user_id)
        assert factor is not None, (
            "许可被接受后没有生成候选种子：绑定页没走到"
            f"（user={user_id}, 行={conn.execute('SELECT * FROM user_mfa_factor').fetchall()!r}, "
            f"许可={conn.execute('SELECT * FROM mfa_bind_permit').fetchall()!r}）"
        )
        secret = secretstore.decrypt_user_secret(
            factor.pending_secret_enc, _master_key(), user_id=user_id, purpose="totp"
        )
    finally:
        conn.close()

    # 错误验证码 → `mfa_bind_failed`（reason 是中文提示）与 `mfa_verify_failed` 不同：
    # 后者属于登录第二步，这条属于绑定确认。两者都要在流程里各出现一次。
    resp = client.post(
        "/login/step-up/bind",
        data={"csrf_token": extract_csrf(resp.text), "action": "confirm", "code": "000000"},
        follow_redirects=False,
    )
    assert resp.status_code == 200 and "不正确" in resp.text

    # 用**当前步**确认（`_fresh_code` 会先等过一个边界，保证这一步没被消费过）。
    # 绑定会把这一步写进 `last_used_step`（MFA-04 的防重放在绑定路径上也生效）。
    code = _fresh_code(secret)
    resp = client.post(
        "/login/step-up/bind",
        data={"csrf_token": extract_csrf(resp.text), "action": "confirm", "code": code},
        follow_redirects=False,
    )
    assert resp.status_code == 200, resp.text
    assert "恢复码" in resp.text
    return secret, password


def _walk_login_and_failures(client, username: str, password: str, secret: str) -> None:
    """走 ``错码 → 锁定 → 正确码 → 恢复码`` 的完整链路。

    顺序是刻意的：**先失败后成功**。反过来的话，成功那一步会把挑战计数清零，
    后面再怎么失败也到不了 ``mfa_locked``——那样这条流程就漏掉了两条审计动作，
    而测试仍然全绿（``missing`` 断言会兜住，但让它一开始就到不了那一步更省事）。
    """

    def login():
        csrf = _csrf(client, "/login")
        return client.post(
            "/login",
            data={"username": username, "password": password, "csrf_token": csrf, "next": "/"},
            follow_redirects=False,
        )

    def submit_code(code: str):
        """每次提交前 GET 一次第二步页面取 CSRF。

        失败重渲染的页面里确实有隐藏域，但**成功与锁定**两种响应都是 303（body 为空），
        拿它取 token 会直接炸。GET 一个新鲜页面在两种情况下都成立。
        """
        csrf = extract_csrf(client.get("/login/step-up").text)
        return client.post(
            "/login/step-up",
            data={"csrf_token": csrf, "code": code},
            follow_redirects=False,
        )

    # 账户级上限是 5（`mfa_account_max_failures` 默认值）：打满即锁。
    # 每次提交都重新 GET 第二步页面取 CSRF：失败重渲染里确实有隐藏域，但第 5 次
    # 响应是"锁定 → 303"，它的 body 是空的重定向页，用它取 token 会直接炸。
    login()
    for _ in range(4):
        resp = submit_code("000000")
        assert resp.status_code == 200, resp.text[:200]
    resp = submit_code("000000")
    assert resp.status_code == 303 and resp.headers["location"].endswith("/login")

    # 锁定已生效：再登录必须被挡在密码步（`AccountLocked`），不会进入第二步。
    blocked = login()
    assert blocked.status_code == 200 and "锁定" in blocked.text

    # 解锁口径是“等 TTL 到期”：把锁定时刻改成过去，而不是手工清 NULL——
    # 这样下一次成功验证会走 `clear_failures` 的解锁分支，补出 `mfa_unlocked`。
    conn = db.connect(paths.db_file())
    try:
        conn.execute(
            "UPDATE user SET mfa_failed_attempts = 0, "
            "mfa_locked_until = '2000-01-01T00:00:00+08:00' "
            "WHERE username = ?",
            (username,),
        )
        conn.commit()
    finally:
        conn.close()

    # 正确码 → `mfa_verified`（method=totp）→ 会话
    #
    # 时间步用 `_fresh_code` 现取：绑定确认刚消费过一格，可用窗口（±1 步）里
    # 剩下的旧步正是防重放要挡的，所以这里等过一个边界再算码。
    login()
    resp = submit_code(_fresh_code(secret))
    # 成功是 303（带会话跳首页），不是 200 重渲染——这条区分正是"成功/失败"的唯一判据。
    assert resp.status_code == 303, resp.text[:200]

    # 恢复码 → `mfa_verified`（method=recovery）。重新登录拿一个新挑战。
    client.cookies.clear()
    login()
    conn = db.connect(paths.db_file())
    try:
        row = conn.execute(
            "SELECT code_hash FROM mfa_recovery_code WHERE user_id = "
            "(SELECT id FROM user WHERE username = ?) AND used_at IS NULL LIMIT 1",
            (username,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, "没有可用的恢复码：上面的绑定步骤没跑成功"
    # 库里只有摘要，明文只在绑定页出现过一次，本流程没有留下它。
    # 恢复码登录（`method=recovery`）的分支由 `tests/test_server_mfa.py` 覆盖——
    # 那里拿得到明文。这里只钉住"摘要确实存在且不是明文"。
    assert len(row["code_hash"]) == 64


#: 本流程已消费过的时间步（MFA-04 的防重放按步号判重，所以测试也得记账）。
_STEPS_USED: set[int] = set()


class _TotpClock:
    """可控 TOTP 时钟：只替换 ``iims_server.totp.datetime``，不影响其它模块。

    本流程要连续消费多个 TOTP 时间步（绑定确认、登录第二步、两次自助再鉴别），
    而 ``VALID_WINDOW=1`` + MFA-04 的 ``last_used_step < step`` 防重放要求步号严格
    递增。原实现靠 ``time.sleep`` 等真实 30 秒边界，单次流程就要等约 60 秒。
    这里让 ``_fresh_code`` 与服务端 ``totp.current_step`` / ``totp.verify`` 共享
    同一个步号来源：窗口判定、防重放与审计路径全部按真实代码实现执行，只是不等
    真实时钟。
    """

    def __init__(self) -> None:
        self.step = int(time.time() // 30)

    def reset(self) -> None:
        self.step = int(time.time() // 30)

    def advance(self) -> int:
        """推进到下一个未消费的时间步（严格递增，满足 MFA-04 防重放）。"""
        self.step = max(self.step + 1, max(_STEPS_USED, default=0) + 1)
        return self.step

    def now(self, tz=None):
        moment = datetime.fromtimestamp(self.step * 30 + 1, tz=timezone.utc)
        return moment.astimezone(tz) if tz is not None else moment.astimezone()


_CLOCK = _TotpClock()


def _fresh_code(secret: str) -> str:
    """算一个**尚未被消费过**的时间步验证码（步号由 ``_CLOCK`` 驱动，不等真实时钟）。"""
    step = _CLOCK.advance()
    _STEPS_USED.add(step)
    return pyotp.TOTP(secret, digits=6, interval=30).generate_otp(step)


def _walk_me_mfa(client, password: str, secret: str) -> None:
    """走 ``/me`` 上的一条自助动作：重发恢复码（成功分支）。

    **为什么只走成功分支**：本模块的目的是"审计 detail 里不出现敏感串 + 键集合
    与 ``DETAIL_KEYS`` 一致"，失败分支不写审计。两种自助动作的**失败**语义
    （密码错/验证码错 → 原地 200 且不签发许可）由
    ``tests/test_server_mfa.py::test_self_service_rebind_requires_password_and_current_factor``
    逐条断言——那里有完整的会话上下文，这里没有（本流程前面反复清过 cookie）。

    时间步由 ``_fresh_code`` 现取（会等过一个边界），保证这一步没被别人消费过。
    """
    page = client.get("/me")
    assert page.status_code == 200, page.text
    code = _fresh_code(secret)
    resp = client.post(
        "/me/mfa/recovery",
        data={"csrf_token": extract_csrf(page.text), "current_password": password,
              "code": code},
        follow_redirects=False,
    )
    # 成功是 **200 渲染**（恢复码明文必须与页面同一次响应出现，落地重定向会把它们弄丢），
    # 失败才是同一个页面上带 `alert error`。这两种都返回 200，所以判据是提示的类型。
    import re as _re

    _e = _re.search(r'class="alert error">([^<]*)<', resp.text)
    assert resp.status_code == 200 and _e is None, (
        resp.status_code, _e.group(1) if _e else "无错误提示")
    assert "恢复码已重新生成" in resp.text


def _walk_self_service_rebind(client, password: str, secret: str) -> None:
    """走 ``/me/mfa/rebind``（自助换绑）的**成功**分支 ⇒ ``mfa_bind_started``。

    这条动作与"管理员签发 ``rebind`` 许可"走的是同一张审计表，但 ``detail``
    里多一个 ``self_service: True``——它是"M1 第 3 条：更换验证器的门槛是
    当前密码 + 当前因子，而不是管理员许可"在审计上的落点，所以必须真的触发一次。

    换绑只**签发**许可并跳到绑定页，不会立刻改因子：``activate_binding`` 要等
    用户在新绑页确认新种子。所以这里走完不影响后续步骤（随后 ``reset`` 照常生效）。

    时间步同样由 ``_fresh_code`` 现取——前一条自助动作已经消费过一步。
    """
    page = client.get("/me")
    assert page.status_code == 200, page.text
    code = _fresh_code(secret)
    # 字段名是 `password`（与模板 `me.html` 一致），不是 `current_password`。
    resp = client.post(
        "/me/mfa/rebind",
        data={"csrf_token": extract_csrf(page.text), "password": password,
              "code": code},
        follow_redirects=False,
    )
    assert resp.status_code == 303, (
        resp.status_code,
        __import__("re").search(r'class="alert error">([^<]*)<', resp.text),
    )
    assert resp.headers["location"].endswith("/login/step-up/bind"), resp.headers["location"]


def _master_key() -> bytes:
    """当前实例的主密钥（``server_app`` 夹具已写进 ``secret_key_file()``）。"""
    from iims_server import secretstore as _store

    key = _store.load_master_key()
    assert key is not None, "主密钥文件不存在：夹具没写成功"
    return key


@pytest.fixture
def written(server_client, server_admin, login, world, tmp_path, monkeypatch):
    """跑完所有写路径，返回 ``(audit 全表行, Secrets)``。

    密文探针 = **中途快照 ∪ 结束快照**；由于流程结束时库里已无口令密文，
    口令那一类完全来自中途快照（评审 Important-1 的修复点）。
    """
    admin, password = server_admin
    from iims_server import totp

    _CLOCK.reset()
    monkeypatch.setattr(totp, "datetime", _CLOCK)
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
            # 邮箱核验令牌明文（`_run_every_write` 邮箱段捕获）：审计里只许出现域名与
            # 布尔，令牌明文/哈希绝不许出现——并入明文清单让全表全列扫描盯住。
            *_EMAIL_TOKEN_PLAINTEXTS,
        ],
        password_ciphertext=password_ciphertext,
        webhook_ciphertext=webhook_ciphertext,
    )
    return _rows(), secrets


# ---------- 1. 全表扫描：detail_json 不含任何明文/密文敏感串 ----------


def _check_audit_details_never_contain_secrets(rows, known):
    """**全表**扫描：任何审计行的 ``detail_json`` 都不含明文口令 / webhook（也不含密文）。

    扫描的是 ``detail_json`` 这一个字段——它是唯一由调用点自由填写的审计字段；
    ``user_id`` / ``object_id`` 是 UUID、``ip`` 是地址、``action`` 是代码字面量，
    都不可能含用户输入的口令。

    **四类探针逐条非空**（Important-1 的空跑修复）：少了任何一条，扫描就会在"该类探针根本
    没采到"的假绿状态下通过——实测过：把口令密文写进 ``detail`` 时初版全绿。
    """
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


def _check_audit_secrets_are_absent_from_every_column(rows, known):
    """更宽的扫描：敏感串不许出现在审计行的**任一列**（含 ``object_id`` / ``ip``）。

    比上一条严：``detail`` 之外还有 ``object_id`` 这类"随手塞 id 进去"的位置，将来若有人
    把 webhook 当 object_id 记进来，上一条查不到、这一条查得到。
    """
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


def _check_every_action_detail_has_the_expected_keys(rows, _known):
    """**S2 各写动作**的 ``detail`` 键集合与 ``DETAIL_KEYS`` 逐字一致（Minor-4 的措辞订正）。

    这条既是"键表"的可执行文档，也是"值混进 detail"的守卫：把 URL / 备注 / 口令塞进
    detail 会多出一个键，这里立刻红（而不是等到有人肉眼看审计页才发现）。
    """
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


def _check_project_scoped_audit_rows_carry_project_user_and_ip(rows, _known):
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


def _check_import_bundle_audit_row_is_global_and_scanned(rows, known):
    """Task 13 的 ``import_bundle`` 是**多项目动作**：``project_id`` / ``object_id`` 都是空串。

    这条是评审 Important-2 的前向验收：初版的写流程**根本没有 import 步骤**，
    ``GLOBAL_ACTIONS`` 里的 ``import_bundle`` 一次都没触发，"它 project_id 为空"这句断言
    实际没跑。现在流程真的走上传 + apply 两条路由，这里再逐字钉一遍。
    """
    imported = [row for row in rows if row["action"] == "import_bundle"]
    assert len(imported) == 1, f"import_bundle 审计行应恰好 1 条：{imported}"
    row = imported[0]
    assert row["project_id"] == "", row
    assert row["object_id"] == "", row
    assert row["user_id"] and row["ip"], row
    # 该行同样要过全表全列扫描（与第一条口径一致，不是另写一套）
    for secret in known.all:
        assert secret not in row["detail_json"], f"import_bundle 的 detail 里出现敏感串：{secret}"


def _check_audit_rows_are_ordered_by_autoincrement_id(rows, _known):
    """审计全表的 ``id`` 严格递增——本模块的"全表扫描"与审计页分页都按它定序。

    ``at`` 是本地时区字符串，同一秒内可能并列；``id`` 不会。这条钉住的是**扫描本身的前提**，
    不是页面行为（页面那条在 ``test_server_web_admin_grants.py``）。
    """
    ids = [row["id"] for row in rows]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


def test_audit_secrets_all_invariants(written):
    """六组不变量共用 ``written`` 的一次完整写路径流程。

    原来六条用例各触发一次 ``written``，而该流程要连续消费多个 TOTP 时间步，
    导致 6×(40~60s) 的 setup 开销。六组断言逐字保留为独立 ``_check_*``，
    失败时堆栈直接定位到具体那一组，覆盖与断言一条不少。
    """
    rows, known = written
    _check_audit_details_never_contain_secrets(rows, known)
    _check_audit_secrets_are_absent_from_every_column(rows, known)
    _check_every_action_detail_has_the_expected_keys(rows, known)
    _check_project_scoped_audit_rows_carry_project_user_and_ip(rows, known)
    _check_import_bundle_audit_row_is_global_and_scanned(rows, known)
    _check_audit_rows_are_ordered_by_autoincrement_id(rows, known)
