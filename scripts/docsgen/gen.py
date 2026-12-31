#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文档生成驱动：本地 oMLX（35B）+ 机械事实 → docs/dev/reference/。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import ast
import brief as BR
from llm import chat

ROOT = Path(__file__).resolve().parents[2]
FACTS_PATH = Path(os.environ.get("IIMS_DOCS_FACTS", Path(tempfile.gettempdir()) / "iims_docsgen" / "facts.json"))
DOCS = ROOT / "docs" / "dev" / "reference"
FACTS = json.loads(FACTS_PATH.read_text())
MODEL = "Qwen4-35B-A3B-4bit"

SYSTEM = (
    "你是 IIMS（智能巡检系统）服务端的资深架构师。IIMS 是 FastAPI + SQLite + Jinja2 服务端渲染的运维巡检平台。"
    "你在为它写中文技术参考文档。铁律：只使用用户消息里给出的事实材料中的文件名、函数名、路由、表名和数字，绝不编造。"
    "路由路径必须逐字复制机械抽取清单给出的完整路径（含 /projects/{project_id} 等前缀），"
    "不得缩写、不得改写、不得杜撰清单之外的路由或符号；"
    "没把握的内容直接不写，不要留「[需核实: …]」或任何占位标记（后续校验会把占位与清单外路径当失败）。"
    "不要写空话套话，每句话都要携带信息。"
    "输出纯 Markdown 正文，不要 ``` 包裹整篇，不要一级标题，不要开场白。"
)

API_GROUPS = {
    "auth-admin": {
        "scope": "登录/会话/MFA、邮箱核验与密码重置、系统 SMTP、用户与角色管理、治理与审批、大模型供应商设置、配置包导入导出、API 调用统计",
        "files": ["routes_auth.py", "routes_admin.py", "routes_governance.py", "routes_llm_settings.py",
                  "routes_bundle.py", "routes_email.py", "routes_system_smtp.py"],
    },
    "projects-assets": {
        "scope": "首页与项目、应用巡检目标、数据库实例、主机与 agent、CMDB 资产台账",
        "files": ["routes_home.py", "routes_projects.py", "routes_targets.py", "routes_instances.py",
                  "routes_agent.py", "routes_cmdb.py"],
    },
    "monitoring-inspection": {
        "scope": "监控总览/表单/视图/报告、巡检执行、运行日志、NGX 日志看板",
        "files": ["routes_monitoring.py", "routes_monitoring_forms.py", "routes_monitoring_views.py",
                  "routes_monitoring_reports.py", "routes_inspection.py", "routes_logs.py", "routes_ngx.py"],
    },
    "alerts-ai": {
        "scope": "告警规则与告警记录、告警页面、大模型 AI 解读、运维待办、数据同步核对、表统计",
        "extra": "ops_todo 路由只有列表（GET /projects/{project_id}/todos）、认领（…/todos/{todo_id}/claim）、"
                 "办结（…/todos/{todo_id}/resolve）、批量归档（…/todos/batch-archive），没有详情页，不要写 todos/{todo_id} 的 GET；"
                 "dao 层没有 replace_day 符号，不要提及。",
        "files": ["routes_alerts.py", "routes_alert_pages.py", "routes_ai.py", "routes_ops_todo.py",
                  "routes_sync_check.py", "routes_table_stats.py", "routes_api_stats.py"],
    },
    "middleware": {
        "scope": "Flink CDC、RocketMQ、K8s 三类中间件巡检页面与接口",
        "extra": "叙述中提到任何路由时必须写完整路径（含 /projects/{project_id}/ 前缀），不要出现缺前缀写法。",
        "files": ["routes_flink.py", "routes_rocketmq.py", "routes_k8s.py"],
    },
    "db-tools": {
        "scope": "数据库工具箱与慢 SQL 分析",
        "extra": "叙述中提到任何路由时必须写完整路径，以 /projects/{project_id}/ 开头"
                 "（例如 /projects/{project_id}/slow-sql/ai-advice），不要出现缺前缀的 /slow-sql/... 写法。",
        "files": ["routes_db_tools.py", "routes_slow_sql.py"],
    },
    "deploy-cmdb": {
        "scope": "系统部署管理：部署台账/模板/需求单/执行/运行记录/回滚/健康检查页面与 CMDB 部署扩展页签",
        "files": ["routes_deploy.py", "routes_deploy_cmdb.py"],
    },
}

FLOWS = {
    "inspection-run": {
        "title": "巡检执行流程",
        "goal": "从触发（定时/手动）到每个检查项结果落库，再到报告可用的完整链路。",
        "pkg": "core",
        "files": ["iims_server/executor.py", "iims_server/scheduler.py", "iims_server/core/inspection_runner.py",
                  "iims_server/core/engine.py", "iims_server/core/checkers.py",
                  "iims_server/web/routes_inspection.py", "iims_server/dao/inspection_runs.py",
                  "iims_server/dao/item_results.py"],
        "extra": "说明触发方式、并发/超时边界、结果结构（item_results）、失败如何记录。",
    },
    "alerting": {
        "title": "主动告警流程",
        "goal": "指标写入时序后如何判定阈值、生成/恢复告警、抑制与通知。",
        "pkg": "dao",
        "files": ["iims_server/alert_engine.py", "iims_server/timeseries.py", "iims_server/dao/alert_rules.py",
                  "iims_server/dao/alert_records.py", "iims_server/dao/alert_snapshots.py",
                  "iims_server/dao/metric_timeseries.py", "iims_server/email_notify.py",
                  "iims_server/notify.py", "iims_server/retention.py"],
        "extra": "说明两级阈值、通知抑制、分级保留天数、告警恢复条件。",
    },
    "report-generation": {
        "title": "报告生成流程",
        "goal": "巡检结果如何渲染为自包含 HTML 日报与 Excel 周报、如何预览与分享。",
        "pkg": "reporter",
        "files": ["iims_server/core/report.py", "iims_server/reporter/html_report.py",
                  "iims_server/reporter/xlsx_weekly.py", "iims_server/reporter/xlsx_preview.py",
                  "iims_server/weekly_report.py", "iims_server/web/routes_monitoring_reports.py"],
        "extra": "说明报告目录结构、模板与静态资源内联、预览沙箱、周报邮件。",
    },
    "deploy-lifecycle": {
        "title": "部署执行流程",
        "goal": "从需求单提交冻结快照、审批、锁交接执行、日志落库、终态审计到健康检查登记与回滚的完整链路。",
        "pkg": "dao",
        "files": ["iims_server/deploy_workflow.py", "iims_server/deploy_executor.py",
                  "iims_server/deploy_health.py", "iims_server/deploy_adapters.py",
                  "iims_server/dao/deploy_orders.py", "iims_server/dao/deploy_runs.py",
                  "iims_server/web/routes_deploy.py", "iims_server/retention.py"],
        "extra": "说明全局部署锁交接、条件 UPDATE 状态机、日志上限与脱敏、重启核对、"
                 "健康行登记与 RunStart.skipped 判定、回滚点采集与 365 天保留清理。",
    },
    "auth-rbac": {
        "title": "鉴别与授权流程",
        "goal": "登录、MFA、会话、能力校验（RBAC/职责分离）、审计的完整链路。",
        "pkg": "web",
        "files": ["iims_server/auth.py", "iims_server/core/auth.py", "iims_server/mfa.py", "iims_server/totp.py",
                  "iims_server/rbac.py", "iims_server/global_roles.py", "iims_server/dao/users.py",
                  "iims_server/dao/sessions.py", "iims_server/web/routes_auth.py", "iims_server/web/deps.py"],
        "extra": "说明受限登录态、失败计数、会话与 CSRF、require_project 的能力口径、404 无存在性 oracle。",
    },
}

MODULES = [
    ("core", "core — 巡检内核层", "无 Qt 依赖的硬边界、驱动延迟导入、路径按现值计算、检查器注册与报告生成。"),
    ("dao", "dao — 数据访问层", "行级 scope 强制、各 DAO 职责、SQLite 事务与迁移关系。"),
    ("web", "web — HTTP 与页面层", "路由注册顺序、渲染管线、鉴权依赖、CSRF 与 404 口径。"),
    ("collector", "collector — 采集器", "主机/中间件采集入口、GET-only、结论现算。"),
    ("db_tools", "db_tools — 数据库工具箱", "表结构/变更脚本/对账工具的输入输出与安全边界。"),
    ("reporter", "reporter — 报表渲染", "HTML 日报/周报模板、自包含产物、预览沙箱。"),
    ("llm", "llm — 大模型解读", "gateway、两档脱敏、缓存、供应商配置装配。"),
    ("agent_scripts", "agent_scripts — 主机侧脚本", "脚本下发与执行边界。"),
]

SPECS = []


def _spec(id_, kind, title, **kw):
    s = {"id": id_, "kind": kind, "title": title}
    s.update(kw)
    SPECS.append(s)


for pkg, title, extra in MODULES:
    _spec(f"modules/{pkg}", "module", title, pkg=pkg, extra=extra)

for gid, g in API_GROUPS.items():
    _spec(f"api/{gid}", "api", f"{gid} — {g['scope']}", files=[f"iims_server/web/{f}" for f in g["files"]],
          scope=g["scope"], group=gid)

for fid, f in FLOWS.items():
    _spec(f"flows/{fid}", "flow", f["title"], pkg=f["pkg"], files=f["files"], goal=f["goal"], extra=f["extra"])

_spec("data/schema", "data", "数据库表结构", mode="schema")
_spec("data/migrations", "data", "迁移序列与演进", mode="migrations")


# ---------------- 机械部分 ----------------
def mechanical_routes(files: list[str]) -> str:
    rows = [r for r in FACTS["routes"] if r["file"] in files]
    out = ["## 路由清单（机械抽取）", "",
           f"以下 {len(rows)} 条由 AST 扫描 `@router.*` 装饰器得到，路径 = 路由前缀 + 装饰器路径；"
           "鉴权列取装饰器/签名里出现的 `require_*` 依赖。", ""]
    by_file = {}
    for r in rows:
        by_file.setdefault(r["file"], []).append(r)
    for f, items in by_file.items():
        out += [f"### `{f}`", "", "| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |", "| --- | --- | --- | --- | --- |"]
        for r in items:
            auth = ", ".join(r["auth"]) or "—"
            summary = r["summary"].replace("|", "\\|")[:60]
            out.append(f"| {r['method']} | `{r['path']}` | `{r['handler']}` | {auth} | {summary} |")
        out.append("")
    return "\n".join(out)


def mechanical_module_files(pkg: str) -> str:
    stat = FACTS["packages"][pkg]
    out = ["## 关键文件（机械抽取）", "",
           f"`iims_server/{pkg}` 共 {stat['files']} 个文件、{stat['lines']} 行；下表按文件名排序，"
           "「模块说明」取该文件模块级 docstring 首句。", "",
           "| 文件 | 行数 | 模块说明 |", "| --- | --- | --- |"]
    for f in stat["file_list"]:
        p = ROOT / f["path"]
        try:
            doc = (ast.get_docstring(ast.parse(p.read_text(encoding="utf-8", errors="replace"))) or "").strip()
        except SyntaxError:
            doc = ""
        first = " ".join(doc.splitlines()[:2])[:110].replace("|", "/") if doc else "—"
        out.append(f"| `{f['path']}` | {f['lines']} | {first} |")
    out.append("")
    return "\n".join(out)


def mechanical_schema() -> str:
    tables = FACTS["schema"]["tables"]
    out = ["## 表清单（机械抽取）", "",
           f"共 {len(tables)} 张业务表（不含 `schema_version`）：以内存库跑完 `MIGRATIONS` 后的最终形状为准，`alert_rules_new` / `slow_sql_history_v16` 这类重建中间表已随 `RENAME` 合并。", "",
           "| 表 | 引入迁移 | 列数 | 主要列 |", "| --- | --- | --- | --- |"]
    for name, t in sorted(tables.items()):
        cols = [c["name"] for c in t["columns"]]
        main = ", ".join(f"`{c}`" for c in cols[:6]) + (" …" if len(cols) > 6 else "")
        out.append(f"| `{name}` | {t.get('created_in', '?')} | {len(cols)} | {main} |")
    out.append("")
    out.append("### 完整列定义")
    out.append("")
    for name, t in sorted(tables.items()):
        out.append(f"#### `{name}`")
        out.append("")
        out.append("| 列 | 类型 |")
        out.append("| --- | --- |")
        for c in t["columns"]:
            out.append(f"| `{c['name']}` | {c['type'].replace('|', '/')} |")
        out.append("")
    return "\n".join(out)


def mechanical_migrations() -> str:
    migs = FACTS["schema"]["migrations"]
    out = ["## 迁移清单（机械抽取）", "", "| 版本 | 名称 | 说明 |", "| --- | --- | --- |"]
    for m in migs:
        out.append(f"| {m['id']} | `{m['name']}` | {m.get('comment', '')} |")
    out.append("")
    return "\n".join(out)


# ---------------- 事实与提示 ----------------
def facts_for(spec: dict) -> str:
    kind = spec["kind"]
    if kind == "module":
        pkg = spec["pkg"]
        stat = FACTS["packages"][pkg]
        deps = FACTS["package_deps"]
        users = [k for k, v in deps.items() if pkg in v]
        return (f"【包规模】{pkg}: {stat['files']} 文件 / {stat['lines']} 行\n"
                f"【依赖】{pkg} → {deps.get(pkg, [])}；被依赖：{users}\n"
                f"【附加要求】{spec['extra']}\n\n【源码摘要】\n{BR.package_brief(pkg)[:26000]}")
    if kind == "api":
        rows = [r for r in FACTS["routes"] if r["file"] in spec["files"]]
        compact = "\n".join(f"- {r['method']} {r['path']} {r['handler']}: {r['summary'][:50]}" for r in rows)
        return (f"【覆盖范围】{spec['scope']}\n【附加要求】{spec.get('extra', '')}\n\n"
                f"【路由模块完整说明】\n{BR.module_docstrings(spec['files'], width=1500)[:20000]}\n\n"
                f"【本组路由清单（方法 路径 处理函数: 摘要）】\n{compact[:12000]}")
    if kind == "data":
        if spec["mode"] == "schema":
            tables = FACTS["schema"]["tables"]
            lines = [f"共 {len(tables)} 张表，按引入迁移分组："]
            for name, t in sorted(tables.items(), key=lambda kv: kv[1].get("created_in", "")):
                lines.append(f"- {name}（{t.get('created_in')}）：列 {'、'.join(c['name'] for c in t['columns'])[:180]}")
            return "【表结构概览】\n" + "\n".join(lines)[:24000]
        migs = FACTS["schema"]["migrations"]
        return ("【迁移清单】\n" + "\n".join(f"- {m['id']} {m['name']}：{m.get('comment','')}" for m in migs)
                + "\n\n【表-迁移映射】\n" + "\n".join(
                    f"- {n}: {t.get('created_in')}" for n, t in sorted(FACTS['schema']['tables'].items())))[:20000]
    if kind == "flow":
        return (f"【流程目标】{spec['goal']}\n【附加要求】{spec['extra']}\n\n"
                f"【相关文件源码摘要】\n{BR.package_brief(spec['pkg'])[:20000]}\n\n"
                f"【相关文件说明】\n{BR.module_docstrings(spec['files'], width=900)[:14000]}")
    raise ValueError(kind)


def ask_for(spec: dict) -> str:
    kind = spec["kind"]
    extra_note = f"\n【本组特别约束】\n{spec['extra']}" if spec.get("extra") else ""
    if kind == "module":
        return (f"为 `iims_server/{spec['pkg']}` 写模块文档，小节标题逐字使用：\n"
                "## 职责\n## 对外接口\n## 关键约束\n## 依赖关系\n## 改动指引\n\n"
                "不要写「关键文件」小节——正文末尾会机械追加完整文件表，你的内容不要与它重复。\n"
                "「对外接口」只列其他包真正会调用的公开函数/类（不带下划线前缀），最多 12 条，名字必须出现在材料里；"
                "不要逐个罗列私有辅助函数。\n"
                "「关键约束」只写材料能支撑的边界，3-6 条。"
                + extra_note)
    if kind == "api":
        return (f"写接口参考文档，覆盖：{spec['scope']}。小节标题逐字使用：\n"
                "## 覆盖范围\n## 鉴权与状态码\n## 典型流程\n## 注意事项\n\n"
                "「覆盖范围」用表格：文件 | 主要页面/接口 | 用途（文件必须来自材料）。\n"
                "不要写路由清单——正文末尾会机械追加完整路由表，你的内容不要与它重复。\n"
                "「鉴权与状态码」只写材料里出现的 require_* 依赖、CSRF/303/404 等明确出现过的口径。\n"
                "「注意事项」写这组页面真实存在的硬约束（例如模板转义、参数名逐字 project_id、无存在性 oracle），必须有材料依据。"
                + extra_note)
    if kind == "data":
        if spec["mode"] == "schema":
            return ("写数据库表结构文档。小节标题逐字使用：\n## 概览\n## 关键关系\n## 改动指引\n\n"
                    "「概览」按业务域给表分组（身份与授权 / 项目与资产 / 巡检结果 / 指标与告警 / 中间件 / "
                    "日志与统计 / 大模型），每组一小段说明这些表解决什么问题。\n"
                    "「关键关系」写表之间的关联（project_id、user_id、instance_id、run_id 等），必须基于列名。\n"
                    "不要罗列表清单与列定义——正文末尾会机械追加，你的内容不要重复。\n"
                    "不要编造索引、触发器、外键约束（材料里没有就说明以逻辑关联为主）。")
        return ("写迁移演进文档。小节标题逐字使用：\n## 演进概览\n## 关键阶段\n## 兼容与回滚\n## 改动指引\n\n"
                "「关键阶段」按版本段（0001-0010 / 0011-0020 / 0021-0030 / 0031-0041）说明每段在补什么能力，"
                "只能引用材料里的迁移名与注释。\n"
                "「兼容与回滚」说明迁移只追加、schema_version 登记、备份后再升级这类能由材料支撑的口径。\n"
                "不要罗列迁移清单——正文末尾会机械追加。")
    return ("写流程文档。小节标题逐字使用：\n## 触发入口\n## 时序步骤\n## 关键判定\n## 失败与回退\n## 相关文件\n\n"
            "「时序步骤」用有序列表，每步注明涉及的文件/函数（必须来自材料）。\n"
            "「失败与回退」只写材料能支撑的降级与异常处理。")


def header(spec: dict) -> str:
    return (f"# {spec['title']}\n\n"
            f"> 代码参考文档 · 依据 `{spec.get('pkg') or spec['id']}` 的源码与迁移机械抽取\n"
            f"> 生成方式：graphify 结构抽取 + 本地 oMLX `{MODEL}` 撰写（{time.strftime('%Y-%m-%d')}）\n"
            f"> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核\n\n")


def build(spec: dict) -> str:
    user = f"{ask_for(spec)}\n\n===== 事实材料 =====\n{facts_for(spec)}"
    text, dt, usage = chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
                           model=MODEL, max_tokens=8000, timeout=2400)
    text = text.strip()
    if text.startswith("```"):
        text = "\n".join(line for line in text.splitlines() if not line.strip().startswith("```")).strip()

    mech = ""
    if spec["kind"] == "module":
        block = "\n\n" + mechanical_module_files(spec["pkg"])
        if "## 对外接口" in text:                      # 文件表紧跟「职责」，别甩到文末
            before, after = text.split("## 对外接口", 1)
            text = before.rstrip() + block + "\n\n## 对外接口" + after
        else:
            mech = block
    elif spec["kind"] == "api":
        mech = "\n\n" + mechanical_routes(spec["files"])
    elif spec["kind"] == "data":
        mech = "\n\n" + (mechanical_schema() if spec["mode"] == "schema" else mechanical_migrations())

    out = DOCS / f"{spec['id']}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(header(spec) + text + mech + "\n", encoding="utf-8")
    print(f"[ok] {spec['id']} {dt:.0f}s out≈{usage.get('completion_tokens')}tk in≈{usage.get('prompt_tokens')}tk", flush=True)
    return str(out)


def main():
    ids = [a for a in sys.argv[1:] if not a.startswith("-")]
    workers = 3
    for a in sys.argv[1:]:
        if a.startswith("--workers="):
            workers = int(a.split("=")[1])
    specs = [s for s in SPECS if not ids or s["id"] in ids or s["id"].split("/")[0] in ids]
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(build, s): s["id"] for s in specs}
        for f in as_completed(futs):
            try:
                f.result()
            except Exception as e:  # noqa: BLE001
                print(f"[fail] {futs[f]}: {type(e).__name__}: {e}", flush=True)
    print(f"done {len(specs)} docs in {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
