# iims_server/dao/audit.py
"""审计日志：多用户 + 项目隔离必须可追责（规格 §2.2 D9）。

最小版的范围就是"写操作处插一行"：登录/登出、用户增删改与重置密码、项目授权与收回、
全局设置修改、报告下载。**不记录密码、密文与任何凭据**（规格 §12 第 2 条）。

三条要守住的语义：

1. ``detail`` 只放"事后想得起来发生了什么"的结构化事实（角色、用户名、字段名……），
   **绝不放**密码、密文、token、cookie 值。本模块无法校验这一点——把关在调用点，
   所以新增审计调用时先问一句"这串东西进日志安全吗"；
   **每条动作的 ``detail`` 键集合是显式契约**，写在
   ``tests/test_server_audit_secrets.py`` 的 ``DETAIL_KEYS`` 里（新增/改键要同时改那张表）：
   它既给后续的导出/检索当字段清单，也在"某个值顺手混进 detail"时响亮失败；
2. ``detail`` 无法 JSON 序列化时**直接抛 TypeError**（``json.dumps`` 的原生行为），
   刻意不兜底、不 ``default=str``：审计宁可写不进去（调用点当场报错、被测出来），
   也不能把 ``datetime`` / ``set`` 悄悄转成字符串后落库——那会立刻变成"审计内容不可信"。
   传入的时间请先自己 ``now_text()`` / ``isoformat()``。
3. ``object_id`` 的语义**跟着 ``object_type`` 走**，每个 object_type 都必须同时定义它：

   - ``user`` → 用户 id（被操作的那个账号）；
   - ``membership`` → **被授权/收回的人**的用户 id（项目放在 ``project_id`` 列，**不**放
     object_id：审计页要能直接显示"谁的权限变了"，项目那一列本来就有）；
   - ``project`` → 项目 slug（= ``project_id`` 列的值）；**多项目动作**（``import_bundle``：
     一个包可能新建/覆盖/合并多个项目）没有单一对象 ⇒ ``object_id`` 空串、``project_id``
     也留空（它不是"某个项目内"的动作），明细在 ``detail``（文件名、``contains_secrets``、
     逐项目的 slug/mode/计数；**口令与包内凭据绝不进审计**）；
   - ``target`` → 检查项 id；``batch_targets`` 没有单一对象 ⇒ 空串，明细在 ``detail``
     （``{"op": "enable|disable|delete", "hits": N}``），单个动作的 ``detail`` 只记字段名/名称；
   - ``instance`` → 数据库巡检 id；``batch_instances`` 没有单一对象 ⇒ 空串，明细在 ``detail``
     （``{"op": ..., "hits": N}``）；单个动作的 ``detail`` **绝不放密码/密文**，只记名称、派生
     分组、改动的字段名与 ``password_changed: true/false``；
   - 其它类型 → 该对象自己的 id。
   - 部署台账（deploy_app、deploy_environment、deploy_artifact、deploy_target）
     的 object_id 为该台账行 id，变更类型记在 detail.op。
   - deploy_template 的 object_id 为模板 id，变更类型记在 detail.op。
   - deploy_order 的 object_id 为需求单 id；审批状态变化与快照拒绝审计指向同一 id。
   - deploy_run 的 object_id 为运行 id（整数转字符串）；开始/结束/回滚新建审计挂在对应需求单或运行上，
     deploy_rollback_requested 指向新建的需求单 id，detail 同时记源运行与源需求单。
   - deploy_health_requested 挂在运行 id 上（自动触发用运行发起人、手动用当前用户）；
     detail.inspection_run_id 为 null 表示执行器忙未真启动（skipped 轮次不关联健康行）。

   **新增 object_type 时必须同时定义它的 object_id 语义**（并给审计页补中文标签），
   否则同一张表里会出现"同一个 object_type 两种含义"，追责时对不上。

本模块不做时间比较（排序按自增 ``id``，不按 ``at`` 字符串），所以不受"跨偏移
字符串序 ≠ 时间序"那条已知边界的影响。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from .. import db
from ..models import AuditEntry, now_text

__all__ = [
    "record",
    "record_in_tx",
    "list_recent",
    "count",
    "query",
    "ACTION_LABELS",
    "action_label",
]

#: 全部审计动作 → 中文名（审计页直接显示中文，AGENTS §2：面向用户的文案一律中文）。
#: 中文名与领域枚举放在一起（照 ``rbac.ROLE_LABELS`` 的先例），但"放在一起"不等于自动同步，
#: 所以漂移由 ``tests/test_server_audit_labels.py`` 用 ``ast`` 扫全部
#: ``audit_dao.record(action=...)`` 调用点钉住：既查"每个动作都有标签"，也查"没有孤儿标签"。
#: 新增审计调用时在这里补一行。
ACTION_LABELS: dict[str, str] = {
    "login": "登录",
    "login_failed": "登录失败",
    "logout": "退出登录",
    # 组合鉴别（M1，2026-12-01）：`detail` 只记用途/方法/原因码与计数，
    # **绝不记**验证码、恢复码、种子、许可明文（`test_server_audit_secrets.py` 钉住）。
    "mfa_bound": "绑定第二因子",
    "mfa_bind_started": "开始绑定第二因子",
    "mfa_bind_failed": "绑定第二因子失败",
    "mfa_verified": "第二因子验证通过",
    "mfa_verify_failed": "第二因子验证失败",
    "mfa_locked": "第二因子连续失败锁定",
    "mfa_unlocked": "第二因子锁定解除",
    "mfa_reset": "重置第二因子",
    "mfa_permit_issued": "签发绑定许可",
    "mfa_recovery_regenerated": "重新生成恢复码",
    # 职责分离（M2，2026-12-01）：申请/决定/职责变更/近期再鉴别。
    # detail 只记类型、目标用户名、编号与角色码；**申请说明全文、策略值不逐条落库**。
    "approval_requested": "提交审批申请",
    "approval_approved": "批准并执行申请",
    "approval_rejected": "拒绝审批申请",
    "approval_expired": "审批申请过期",
    "global_role_granted": "授予全局职责",
    "global_role_revoked": "撤销全局职责",
    "identity_policy_changed": "修改组合鉴别策略",
    "reauth_success": "重新验证身份通过",
    "reauth_failed": "重新验证身份失败",
    "change_password": "修改密码",
    # 邮箱绑定与核验（迁移 0049 D3，`routes_home` / `routes_email`）。detail 只记
    # 用途/域名/结果布尔——**完整邮箱地址绝不进审计**（PII 硬边界，域名是拍板允许的
    # 最低限度排障信息），令牌明文与哈希同样绝不进（凭据材料）。
    "email_bind_requested": "申请邮箱验证",
    "email_verified": "邮箱核验完成",
    # 自助密码重置（迁移 0049 D4，`routes_email` 的匿名闭环）。申请者是匿名访客，
    # `ip` 列是唯一归属信息；detail 只记目标账号 user_id 与结果（requested 另记
    # 收件域名与 sent 布尔）——**完整邮箱绝不进审计**（PII），令牌明文/哈希与新旧
    # 密码同样绝不进（凭据材料，`test_server_audit_secrets` 全表扫描盯着）。
    "password_reset_requested": "申请自助重置密码",
    "password_reset_completed": "自助重置密码完成",
    # 匿名令牌消费失败的拒绝类审计（审查 I，2026-12-20）：与 login_failed 同一粒度
    # ——匿名凭据尝试被拒必须留痕。detail 只记固定枚举 reason，令牌/邮箱绝不进。
    "password_reset_failed": "自助重置密码被拒",
    "email_verify_failed": "邮箱核验被拒",
    # 忘记密码申请资格未命中（第二轮复核 L4 收口，2026-12-20）：与 login_failed 的
    # "用户不存在也留痕"同一粒度。reason 固定枚举（no_eligible_target）**不区分**
    # 未命中原因——审计页不该比统一响应更能区分"不存在/停用/未核验/高权限"；
    # detail 只记 reason 与收件域名（完整邮箱是 PII，绝不进审计）。
    "password_reset_refused": "自助重置申请未命中资格",
    "create_user": "新建用户",
    "enable_user": "启用用户",
    "disable_user": "停用用户",
    "reset_password": "重置密码",
    "delete_user": "删除用户",
    "grant_project": "授予项目角色",
    "revoke_project": "收回项目角色",
    # S2 Task 10：项目页面（`routes_projects.py`）的四个写动作。Task 15 会补检查项/实例/导入
    # 的动作；这里**只管这四个**（AST 守卫既查缺失也查孤儿，多写一条孤儿标签同样会红）。
    "create_project": "新建项目",
    "update_project": "修改项目",
    "delete_project": "删除项目",
    "set_project_webhook": "设置飞书回调",
    "set_project_wecom_webhook": "设置企业微信回调",
    # S4 第三篇：运维当场验证 webhook 是否可用（通知只在异常时才发，配错平时看不出来）。
    "test_webhook": "测试飞书通知",
    "test_wecom_webhook": "测试企业微信通知",
    # S2 Task 11：应用巡检页面（`routes_targets.py`）的四个写动作。标签**各任务自带**
    # （Task 10/11/12/13 各自补自己的），Task 15 的 Step 1 只做"核对标签双向一致 + 记 detail 键"。
    "create_target": "新建检查项",
    "update_target": "修改检查项",
    "delete_target": "删除检查项",
    "batch_targets": "批量操作检查项",
    # S2 Task 12：数据库巡检页面（`routes_instances.py`）的四个写动作。`detail` **绝不放密码**
    # （明文与密文都不放），只记 `password_changed: true/false`、改动的字段名、op/hits。
    "create_instance": "新建数据库巡检",
    "update_instance": "修改数据库巡检",
    "delete_instance": "删除数据库巡检",
    "batch_instances": "批量操作数据库巡检",
    "set_slow_sql_window": "设置慢 SQL 分析窗口",
    # S2 Task 13：导入页面（`routes_bundle.py`）。`detail` 只有文件名、contains_secrets 与逐项目的
    # slug/mode/计数，**口令与包内凭据一律不放**；它是多项目动作 ⇒ `object_id` / `project_id` 都是空串。
    "import_bundle": "导入配置包",
    # S5：主机巡检页面（`routes_monitoring.py`）。`detail` **绝不放 SSH 凭据**
    # （明文与密文都不放），只记 `password_changed` / `key_path_changed` 这类布尔与计数。
    "create_host": "新建主机",
    "update_host": "修改主机",
    "delete_host": "删除主机",
    "batch_hosts": "批量操作主机",
    "import_hosts": "导入主机清单",
    "set_host_credential": "设置 SSH 凭据",
    "collect_host_metrics": "采集主机指标",
    "set_collect_schedule": "设置定时任务（巡检 + 采集）",
    # 周报定时邮件（迁移 0026）。`detail` 只记 enabled/day/time 三个结构事实，
    # 收件人与 SMTP 凭据一律不进审计。
    "set_weekly_report_schedule": "设置周报定时邮件计划",
    # S5+：主机级 SSH 凭据覆盖。`detail` 只放用户名与两个"是否变化"的布尔，
    # **绝不放**密码、密文、私钥路径。
    "set_host_credential_override": "设置主机级 SSH 凭据",
    "set_ssh_host_key": "设置 SSH 主机指纹",
    # 主机主动上报（agent）通道的令牌管理（`routes_monitoring.py::manage_agent_token`）。
    # `detail` 只记 ip 与 `removed`：**明文与 sha256 都不放**——服务端本来就取不回明文，
    # 记哈希则等于把"哪个令牌是真的"写进审计，没有必要。
    "generate_host_agent_token": "生成主机上报令牌",
    "revoke_host_agent_token": "吊销主机上报令牌",
    # S3 巡检执行器（`iims_server/executor.py`）。两条都带 `project_id` ⇒ 必须同时有
    # `user_id` 与 `ip`（`test_server_audit_secrets.py` 的口径 2）。
    # ⚠️ `executor.py` 里的 `action=` 必须是**字面量**：`test_server_audit_labels.py`
    # 用 AST 扫调用点，写成变量会让这两个标签变成孤儿、那条守卫立刻红。
    "start_manual_inspection": "启动手动巡检",
    "stop_manual_inspection": "停止手动巡检",
    # S3：报告下载（`routes_inspection.py::download_run_report`），v1.0 设计 §8.1 要求可追溯。
    "download_report": "下载巡检报告",
    # 报告**预览**（`routes_inspection.py` 的三个 `?inline=1` 内容路由）。与下载分开记：
    # 下载/预览各自的审计只写一条（`audit_report_read` 的 if/else）。
    "preview_report": "预览报告",
    # 周报预览（`routes_monitoring.py::preview_weekly_report`）：xlsx 由**本页**转成表格，
    # 没有第二次请求可挂审计（另外三个 HTML 预览页的字节由 iframe 那次 `?inline=1` 发出、
    # 在那边记 `preview_report`），所以这条是唯一由预览页自己写的审计。
    "preview_weekly_report": "预览周报",
    # 周巡检报告下载（`routes_monitoring.py::export_weekly_report`）：`detail` 只记周区间与
    # 已启用主机台数，**不记 IP 明细**（`test_server_audit_secrets.py` 的口径）。
    "download_weekly_report": "下载周巡检报告",
    # 数据库结构对比工具（只读）：比对了哪两个库、保存/下载了哪份脚本。
    # `detail` 只放 instance_id / 库名 / 开关 / 计数，**绝不放口令或密文**。
    # ⚠️ `save_db_schema_script` / `download_db_schema_script` 两条标签**随 Task 14 的
    # 落盘/下载路由一起加**：本文件的 AST 守卫（`test_server_audit_labels.py`）两个方向都扫，
    # 先写标签而调用点还没落地会让它变成孤儿、守卫立刻红。标签与调用点必须同一步落地。
    "compare_db_schema": "对比数据库结构",
    # Task 14：落盘 / 下载。落盘的 `detail` = compare 那套 + `filename` + 语句条数；
    # 下载只有 `filename`——**不记 IP 明细**（下载者身份在 `user_id` / `ip` 两列上，
    # 与 `download_weekly_report` 同一口径，spec §7.3）。两条都带 `project_id`
    # ⇒ 必须同时有 `user_id` 与 `ip`（`test_server_audit_secrets.py` 的口径 2）。
    "save_db_schema_script": "保存变更脚本",
    "download_db_schema_script": "下载变更脚本",
    # Task 1：项目级配置包导出（`routes_projects.py::export_project_bundle`）。
    # `detail` 只放 `include_secrets` 布尔 + 计数（项目/检查项/实例），**绝不放**口令与密文。
    "export_bundle": "导出配置包",
    # B4 数据保留清理（`retention.py::run_retention_cleanup`）：定时任务没有操作者，
    # `user_id` / `ip` 留空（与 `inspection_run.triggered_by=NULL` 同一例外口径）。
    # `detail` 记每张表删除行数与保留天数，**不记任何业务数据内容**。
    "cleanup_retention": "数据保留清理",
    # v1.1 告警管理（`routes_alerts.py::alerts_batch_status`）：批量确认 / 批量已处理。
    # `detail` 只放目标状态与计数（ids 截到前 50 个），带 `project_id`
    # ⇒ 必须同时有 `user_id` 与 `ip`。
    "alerts_batch_status": "批量更新告警状态",
    # v1.1 G2 审计补漏（`routes_alerts.py::update_alert_status`）：单条告警状态更新。
    # `detail` 记原状态与新状态（`{"from": ..., "to": ...}`），带 `project_id`
    # ⇒ 必须同时有 `user_id` 与 `ip`。
    "alert_status": "更新告警状态",
    # v1.1.2 告警规则设置（`routes_alert_pages.py::set_alert_rules` / `reset_alert_rules`）：
    # 项目级阈值配置保存与恢复默认。`detail` 记指标与阈值（`set_alert_rules`）或指标名
    # （`reset_alert_rules`），带 `project_id` ⇒ 必须同时有 `user_id` 与 `ip`。
    "set_alert_rules": "设置告警规则",
    "reset_alert_rules": "恢复告警规则默认值",
    # 运维待办闭环（迁移 0029，`routes_ops_todo.py`）：认领 / 关闭 / 批量归档。
    # `detail` 只记 todo_id（`resolve` 另记 note_chars，说明文本本体不进审计——它是
    # 处置记录，已完整落在 ops_todo.resolve_note 里）；批量归档只记 updated 与 id
    # 前缀，带 `project_id` ⇒ 必须同时有 `user_id` 与 `ip`。
    "claim_ops_todo": "认领运维待办",
    "resolve_ops_todo": "关闭运维待办",
    "archive_ops_todo_batch": "批量归档运维待办",
    "archive_runs_batch": "批量归档巡检轮次",
    # OpenAPI Token（迁移 0031，`routes_home.py` /me 自助管理）：创建 / 吊销。
    # `detail` 只记名称与**前缀**（明文与哈希绝不落审计）；全局动作、project_id 为空，
    # 不要求 user_id + ip（但实现带 user_id——是谁的令牌）。
    "api_token_created": "创建 API Token",
    "api_token_revoked": "吊销 API Token",
    # 运维待办的**自动**动作（增量设计 §6，executor 挂钩）：新建行 / 恢复自动关闭。
    # 与定时轮次同一例外口径：`user_id` / `ip` 留空、`detail.scheduled=True` 放行
    # （绝不伪造系统用户）；键集已登记 `test_server_audit_secrets.py::DETAIL_KEYS`。
    "ops_todo_generated": "自动生成运维待办",
    "ops_todo_auto_closed": "巡检恢复自动关闭待办",
    # v1.1.3 SMTP 邮件通知配置（`routes_projects.py::set_smtp_config_route` / `test_smtp`）：
    # 项目级 SMTP 保存/清空与测试邮件。`detail` 只记基础设施信息（host/port/use_tls）与
    # 密码状态（password_state），**绝不记**密码明文、密文或收件人地址明细。
    "set_smtp_config": "设置邮件通知",
    "test_smtp": "测试邮件通知",
    # Flink CDC 链路管理（`routes_flink.py`）：增删改查 + 启停 + 凭据。
    # `detail` 只记链路名称与布尔状态，**绝不记**凭据明文或密文。
    "create_flink_link": "新建 Flink 链路",
    "update_flink_link": "修改 Flink 链路",
    "delete_flink_link": "删除 Flink 链路",
    "toggle_flink_link": "切换 Flink 链路启停",
    "save_flink_credential": "保存 Flink 链路凭据",
    # RocketMQ 集群管理（`routes_rocketmq.py`）：增删改查 + 启停 + 凭据。
    # `detail` 只记集群名称与布尔状态，**绝不记**凭据明文或密文。
    "create_rocketmq_cluster": "新建 RocketMQ 集群",
    "update_rocketmq_cluster": "修改 RocketMQ 集群",
    "delete_rocketmq_cluster": "删除 RocketMQ 集群",
    "toggle_rocketmq_cluster": "切换 RocketMQ 集群启停",
    "save_rocketmq_credential": "保存 RocketMQ 集群凭据",
    # K8s 集群管理（`routes_k8s.py`）：增删改 + 启停 + 凭据。
    # `detail` 只记集群名称与布尔状态，**绝不记**凭据明文或密文。
    "create_k8s_cluster": "新建 K8s 集群",
    "update_k8s_cluster": "修改 K8s 集群",
    "delete_k8s_cluster": "删除 K8s 集群",
    "toggle_k8s_cluster": "切换 K8s 集群启停",
    "save_k8s_credential": "保存 K8s 集群凭据",
    # CMDB 资产台账（`routes_cmdb.py`，2026-11-12 设计 §2.4）：同步 / 改元数据 / 删行 /
    # 关系增删。`detail` 只记计数、改动字段名与关系三元组，**绝不记**台账备注原文以外的
    # 业务内容——备注可能含敏感描述，但它是台账自己的字段、不是凭据；detail 里**不放**
    # note（键表契约见 `tests/test_server_audit_secrets.py` 的 DETAIL_KEYS）。
    # `sync_cmdb` 是多对象动作：object_type="cmdb"、object_id 空串（import_bundle 同款口径）。
    "sync_cmdb": "同步资产台账",
    # 接口调用分析（迁移 0032）：手动补算一天的聚合结果（object_id = gen_day）。
    "recompute_api_stats": "补算接口调用统计",
    # 数据同步对账（`routes_sync_check.py`，迁移 0033）：链路三动作 + 探测 + 手动对账 +
    # 调度配置。detail 只记名称/布尔/计数，**绝不记**目标库口令明文或密文。
    "create_sync_pair": "新建同步链路",
    "update_sync_pair": "修改同步链路",
    "delete_sync_pair": "删除同步链路",
    "probe_sync_tables": "探测对账源表清单",
    "run_sync_check": "手动执行数据对账",
    "set_sync_check_schedule": "配置数据对账调度",
    "update_cmdb_asset": "修改台账资产",
    "delete_cmdb_asset": "删除台账资产",
    "create_cmdb_relation": "新增资产关系",
    "delete_cmdb_relation": "删除资产关系",
    "change_deploy_app": "变更部署应用",
    "change_deploy_environment": "变更部署环境",
    "change_deploy_artifact": "变更产物版本",
    "change_deploy_target": "变更部署目标",
    "change_deploy_resource": "变更部署资源",
    "change_deploy_template": "变更部署模板",
    # v2.1 部署需求单（`deploy_workflow.py`）：提交即冻结快照；审批类动作只记
    # spec_hash 与说明是否非空，快照不一致只记固定 reason 码。
    "deploy_order_created": "提交部署需求单",
    "deploy_order_approved": "批准部署需求单",
    "deploy_order_rejected": "拒绝部署需求单",
    "deploy_order_cancelled": "取消部署需求单",
    "deploy_order_expired": "部署需求单过期",
    "deploy_snapshot_refused": "拒绝部署快照不一致操作",
    # v2.1 部署运行（`deploy_executor.py` / `deploy_workflow.py`）：开始/结束/回滚新建。
    # detail 只记执行器类型、快照摘要、状态、退出码与关联 id，不记日志原文或命令。
    "deploy_run_started": "开始部署执行",
    "deploy_run_finished": "部署执行结束",
    "deploy_rollback_requested": "基于回滚点新建需求单",
    # v2.1 部署健康检查（`deploy_health.py`）：请求巡检（自动与手动共用同一动作）。
    # detail 只记关联轮次 id（null = 执行器忙未真启动）与目标数，不记任何巡检内容。
    "deploy_health_requested": "请求部署健康检查",
    # 大模型供应商界面配置（`routes_llm_settings.py`，迁移 0038）：供应商 / 模型清单的
    # 页面管理 + 测试连接。`detail` 只记名称与改动字段名 / 布尔状态，**绝不记** API Key
    # 明文或密文（api_key_state 是三态布尔语义，与 SMTP 的 password_state 同款）；
    # 全局动作、project_id 为空。项目级选择（`set_project_llm`）带 project_id ⇒
    # 必须同时有 user_id 与 ip。
    "llm_provider_created": "创建大模型供应商",
    "llm_provider_updated": "修改大模型供应商",
    "llm_provider_deleted": "删除大模型供应商",
    "llm_model_created": "添加大模型条目",
    "llm_model_updated": "修改大模型条目",
    "llm_model_deleted": "删除大模型条目",
    "llm_default_model_set": "设全局默认模型",
    "test_llm": "测试大模型连接",
    # 项目级大模型选择（`routes_projects.py::set_project_llm_route`，迁移 0038）。
    "set_project_llm": "设置项目大模型",
    # 系统级 SMTP 邮件通道（`routes_system_smtp.py`，迁移 0049）：配置保存 + 测试发送。
    # `detail` 只记基础设施信息（host/port/use_tls/enabled）与密码状态（password_state）；
    # 测试发送**失败也写**（系统通道是密码重置的承重链路，"测过、没通"必须留痕——
    # 与项目级 test_smtp"失败不写审计"刻意不同），但只记归类码（error_code）与收件人
    # 个数，**绝不记**密码明文、密文、收件人地址明细或异常原文。
    "system_smtp_set": "设置系统邮件通道",
    "system_smtp_test": "测试系统邮件通道",
    # 系统消息批量操作（迁移 0042，`routes_home.py`）：批量标记已读 / 批量归档。
    # `detail` 只记计数与 keys 前 50 条；全局动作、project_id 为空。
    "system_messages_mark_read": "批量标记系统消息已读",
    "system_messages_archive": "批量归档系统消息",
}


def action_label(code: str) -> str:
    """审计动作的中文名；**未知码原样返回**——将来新增审计调用不会把页面打崩。"""
    return ACTION_LABELS.get(code, code)


#: ``ip`` 的落库上限，与 sessions.create 同一个理由：HTTP 头不能撑爆一行。
#: ``action`` 是代码里的字面量，**不截断**（拼错了要立刻看见，不是悄悄砍掉）。
_IP_MAX = 200


def record_in_tx(
    conn: sqlite3.Connection,
    *,
    action: str,
    user_id: str = "",
    object_type: str = "",
    object_id: str = "",
    project_id: str = "",
    detail: dict | None = None,
    ip: str = "",
    now: datetime | None = None,
) -> None:
    """在**调用方已打开的事务**里写一条审计。

    M2 的审批执行要求"申请状态 + 授权变更 + 审计"同一事务提交（设计 §6.4），而
    ``db.transaction`` 不可嵌套，所以把 INSERT 抽成这个版本；独立调用仍走 :func:`record`。
    """
    conn.execute(
        "INSERT INTO audit_log(at, user_id, action, object_type, object_id, "
        "project_id, detail_json, ip) VALUES (?,?,?,?,?,?,?,?)",
        (
            now_text(now),
            user_id,
            action,
            object_type,
            object_id,
            project_id,
            json.dumps(detail or {}, ensure_ascii=False),
            ip[:_IP_MAX],
        ),
    )


def record(
    conn: sqlite3.Connection,
    *,
    action: str,
    user_id: str = "",
    object_type: str = "",
    object_id: str = "",
    project_id: str = "",
    detail: dict | None = None,
    ip: str = "",
    now: datetime | None = None,
) -> None:
    """写一条审计。``detail`` 里**绝不能**放密码/密文（会被页面与导出看到）。"""
    with db.transaction(conn):
        record_in_tx(
            conn,
            action=action,
            user_id=user_id,
            object_type=object_type,
            object_id=object_id,
            project_id=project_id,
            detail=detail,
            ip=ip,
            now=now,
        )


def _audit_filter(
    *, range_start: str | None, action: str, actor: str, project: str, ip: str
) -> tuple[str, list[object]]:
    """审计页筛选条件的**唯一**来源（列表与计数共用，避免页数漂移）。"""
    where = "WHERE 1=1"
    params: list[object] = []
    if range_start:
        where += " AND at >= ?"
        params.append(range_start)
    if action:
        where += " AND action = ?"
        params.append(action)
    if actor:
        where += " AND user_id = ?"
        params.append(actor)
    if project:
        where += " AND project_id = ?"
        params.append(project)
    if ip:
        where += " AND ip LIKE ?"
        params.append(f"%{ip}%")
    return where, params


def query(
    conn: sqlite3.Connection, *, limit: int = 200, offset: int = 0,
    range_start: str | None = None, action: str = "", actor: str = "",
    project: str = "", ip: str = "",
) -> tuple[list[AuditEntry], int]:
    """筛选 + 分页查询，返回 `(本页行, 命中总数)`。

    `at` 是本地 ISO 文本（`now_text()`），同偏移下字典序 = 时间序；`range_start`
    传 ``YYYY-MM-DDTHH:MM:SS``（如今天 -7 天的零点）。排序按 `id DESC`——同一秒内
    顺序稳定，与既有口径一致。
    """
    where, params = _audit_filter(
        range_start=range_start, action=action, actor=actor, project=project, ip=ip
    )
    total = int(conn.execute(
        f"SELECT COUNT(*) AS c FROM audit_log {where}", params
    ).fetchone()["c"])
    offset = max(0, min(offset, total))
    rows = conn.execute(
        f"SELECT * FROM audit_log {where} ORDER BY id DESC LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()
    return [AuditEntry.from_row(row) for row in rows], total


def list_recent(
    conn: sqlite3.Connection, *, limit: int = 200, offset: int = 0,
    range_start: str | None = None, action: str = "", actor: str = "",
    project: str = "", ip: str = "",
) -> list[AuditEntry]:
    """按时间倒序（``id`` 倒序，避免同一秒内顺序不定）；无筛选时口径不变。"""
    rows, _total = query(
        conn, limit=limit, offset=offset, range_start=range_start,
        action=action, actor=actor, project=project, ip=ip,
    )
    return rows


def count(
    conn: sqlite3.Connection, *, range_start: str | None = None, action: str = "",
    actor: str = "", project: str = "", ip: str = "",
) -> int:
    """命中总数（分页用）；无筛选时口径不变。"""
    where, params = _audit_filter(
        range_start=range_start, action=action, actor=actor, project=project, ip=ip
    )
    return int(conn.execute(
        f"SELECT COUNT(*) AS c FROM audit_log {where}", params
    ).fetchone()["c"])
