"""Task 8：配置包导入适配器（表口径）+ 与 `core.import_bundle` 的等价性。

本模块**不 import fastapi**（§C 第 7 条）：它只测纯逻辑（`server_conn` + 适配器），
所以桌面端 `.venv` 里也应当真跑，而不是被 `importorskip` 跳过。

头号验收是 `test_import_matches_core_oracle_for_all_three_modes`：同一个包分别喂给
`core.import_bundle()`（临时目录里跑，文件口径）与 `bundle_import.apply()`（表口径），
逐字段比对。预言机跑之前必须**显式切换 core 的路径全局**，否则它会静默写进服务端目录
（Task 8 事实清单已实测）；切换由一个上下文管理器收口，并配一条"服务端库项目数没变"的护栏。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from iims_server.core import config as core_config
from iims_server.core import models as core_models
from iims_server.core import project_bundle as core_bundle
from iims_server.core import projects as core_projects
from iims_server.core.config import DB_DEFAULT_PORTS
from iims_server import bundle_import, paths, secretstore
from iims_server.dao import instances as instances_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao import targets as targets_dao
from iims_server.dao.scope import all_scope
from iims_server.models import NewInstance, NewTarget

PP = "测试口令-123456"
WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/very-secret-token"

#: 供"逐字段比对"用的字段清单（与 core 的 `to_dict()` 一致）
_TARGET_FIELDS = ("name", "url", "expected_status", "timeout_seconds", "enabled", "note", "skip_verify")
_INSTANCE_FIELDS = (
    "name", "kind", "host", "port", "username",
    "password", "database", "timeout_seconds", "enabled", "note",
)


# ============ core 路径全局的显式切换（等价性测试的前提）============


@contextmanager
def _core_paths(data_dir: Path, reports_dir: Path):
    """把 core 的路径全局切到指定目录，退出时**逐项还原**。

    只切 `config.DATA_DIR` 是不够的：`db_config.DATA_DIR` / `report.REPORTS_DIR` 是
    import 期的**值拷贝**，`TARGETS_PATH` / `SHARE_PATH` 是旧布局别名，`ACTIVE_PROJECT`
    还可能是上一个用例留下的 slug。七项一起切、一起还，等价性测试才不会被"预言机
    静默写进服务端目录"污染。
    """
    from iims_server.core import db_config, report

    names = ("DATA_DIR", "REPORTS_DIR", "TARGETS_PATH", "SHARE_PATH", "ACTIVE_PROJECT")
    saved_config = {name: getattr(core_config, name) for name in names}
    saved_db = db_config.DATA_DIR
    saved_report = report.REPORTS_DIR
    core_config.DATA_DIR = data_dir
    core_config.REPORTS_DIR = reports_dir
    core_config.TARGETS_PATH = data_dir / "targets.json"
    core_config.SHARE_PATH = data_dir / "share.json"
    core_config.ACTIVE_PROJECT = None
    db_config.DATA_DIR = data_dir
    report.REPORTS_DIR = reports_dir
    try:
        yield
    finally:
        for name, value in saved_config.items():
            setattr(core_config, name, value)
        db_config.DATA_DIR = saved_db
        report.REPORTS_DIR = saved_report


# ============ 造数据 ============


def _target(name: str, url: str, **overrides) -> dict:
    data = {
        "name": name, "url": url, "expected_status": 200, "timeout_seconds": 5.0,
        "enabled": True, "note": "", "skip_verify": True,
    }
    data.update(overrides)
    return data


def _instance(name: str, kind: str, host: str, password: str, **overrides) -> dict:
    data = {
        "name": name, "kind": kind, "host": host, "port": DB_DEFAULT_PORTS[kind],
        "username": "u", "password": password, "database": "", "timeout_seconds": 5.0,
        "enabled": True, "note": "",
    }
    data.update(overrides)
    return data


def _seed_core(specs: list[dict]) -> None:
    """在**当前** core 路径下建项目并写三份配置文件（调用方负责切全局）。"""
    for spec in specs:
        core_projects.create_project(
            spec["name"],
            slug=spec["slug"],
            customer=spec.get("customer", ""),
            note=spec.get("note", ""),
            project_id=spec["project_id"],
        )
        directory = core_projects.ensure_project_dir(spec["slug"])
        core_config.write_json_atomic(directory / "targets.json", spec.get("targets", []))
        core_config.write_json_atomic(
            directory / "db_instances.json", spec.get("instances", [])
        )
        core_config.write_json_atomic(directory / "share.json", spec.get("share", {}))


def _seed_server(conn: sqlite3.Connection, master_key: bytes, specs: list[dict]) -> None:
    """在服务端库里按**同一份 spec** 建项目（表口径），供冲突模式有东西可作用。"""
    for spec in specs:
        project = projects_dao.create(
            all_scope(), conn,
            name=spec["name"], customer=spec.get("customer", ""), note=spec.get("note", ""),
            slug=spec["slug"], project_id=spec["project_id"],
        )
        targets_dao.replace_all(
            all_scope(), conn, project.slug, [_new_target(t) for t in spec.get("targets", [])]
        )
        instances_dao.replace_all(
            all_scope(), conn, project.slug,
            [_new_instance(i) for i in spec.get("instances", [])], master_key,
        )
        webhook = str((spec.get("share") or {}).get("feishu_webhook") or "")
        if webhook:
            projects_dao.set_webhook_enc(all_scope(), conn, project.slug, webhook)


def _new_target(data: dict) -> NewTarget:
    return NewTarget(
        name=data["name"], url=data["url"], expected_status=data.get("expected_status"),
        timeout_seconds=data["timeout_seconds"], skip_verify=data["skip_verify"],
        enabled=data["enabled"], note=data["note"],
    )


def _new_instance(data: dict) -> NewInstance:
    return NewInstance(
        name=data["name"], kind=data["kind"], host=data["host"], port=data["port"],
        username=data["username"], password=data["password"], database=data["database"],
        timeout_seconds=data["timeout_seconds"], enabled=data["enabled"], note=data["note"],
    )


def _write_plain_bundle(path: Path, projects: list[dict]) -> Path:
    """手写一个**明文包**（core 明确支持的读取形态），便于构造边界用例。"""
    core_config.write_json_atomic(path, {
        "format": core_bundle.FORMAT,
        "format_version": core_bundle.FORMAT_VERSION,
        "encrypted": False,
        "contains_secrets": False,
        "generated_at": "2026-01-01T00:00:00+08:00",
        "generated_by": "测试",
        "projects": projects,
    })
    return path


def _plain_project(name: str, *, project_id: str = "", source_slug: str = "",
                   targets=None, instances=None, share=None, customer="", note="") -> dict:
    return {
        "name": name, "project_id": project_id, "customer": customer, "note": note,
        "created_at": "2026-01-01T00:00:00+08:00", "source_slug": source_slug,
        "targets": targets or [], "db_instances": instances or [], "share": share or {},
    }


def _build_bundle(tmp_path: Path, tag: str, specs: list[dict], *,
                  include_secrets: bool = True) -> Path:
    """在一个与世隔绝的临时目录里用 `export_bundle` 造真包（加密，固定口令）。"""
    root = tmp_path / f"src-{tag}"
    path = root / "bundle.iims"
    with _core_paths(root / "data", root / "reports"):
        _seed_core(specs)
        core_bundle.export_bundle(
            core_projects.load_projects(), path, passphrase=PP, include_secrets=include_secrets
        )
    return path


@pytest.fixture
def master_key():
    """生成并落盘主密钥（`set_webhook_enc` 按调用时读 `IIMS_SECRET_KEY_PATH`）。"""
    from iims_server.core import secrets as core_secrets

    key = core_secrets.generate_key()
    core_secrets.write_key(paths.secret_key_file(), key)
    return key


# ============ 状态快照与比对 ============


def _scalar(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    return str(value)


def _target_rows(rows: list[dict]) -> list[tuple]:
    """两侧的行都折算成同一形状的可排序元组。

    **顺序不比**：表侧是 ``ORDER BY system, name``，文件侧是"本地顺序 + 新增追加"，
    Task 6/7 的偏差记录已说明这个顺序刻意不对齐（只对齐集合与字段）。
    """
    return sorted(
        tuple(
            _scalar(row[field])
            if field not in ("enabled", "skip_verify")
            else bool(row[field])
            for field in _TARGET_FIELDS
        )
        for row in rows
    )


def _instance_rows(rows: list[dict]) -> list[tuple]:
    return sorted(
        tuple(_scalar(row[field]) for field in _INSTANCE_FIELDS) for row in rows
    )


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return default


def _oracle_state(data_dir: Path) -> dict:
    """文件口径：按 project_id 索引，逐字段读出（targets/instances/share）。"""
    state: dict[str, dict] = {}
    for entry in _read_json(data_dir / "projects.json", []):
        directory = data_dir / "projects" / entry["slug"]
        share = _read_json(directory / "share.json", {})
        state[entry["project_id"]] = {
            "name": entry["name"],
            "customer": entry["customer"],
            "note": entry["note"],
            "targets": _target_rows(_read_json(directory / "targets.json", [])),
            "instances": _instance_rows(_read_json(directory / "db_instances.json", [])),
            "webhook": str(share.get("feishu_webhook") or ""),
        }
    return state


def _server_state(conn: sqlite3.Connection, master_key: bytes) -> dict:
    """表口径：同一形状（口令解密成明文再比，因为两侧 nonce 必然不同）。"""
    state: dict[str, dict] = {}
    for row in conn.execute("SELECT * FROM project ORDER BY slug").fetchall():
        slug = row["slug"]
        targets = [dict(r) for r in conn.execute(
            "SELECT * FROM http_target WHERE project_id = ? ORDER BY id", (slug,)
        ).fetchall()]
        instances = [dict(r) for r in conn.execute(
            "SELECT * FROM db_instance WHERE project_id = ? ORDER BY id", (slug,)
        ).fetchall()]
        for item in instances:
            item["password"] = secretstore.decrypt_secret(
                item["password_enc"] or "", master_key,
                record_id=item["id"], project_id=slug,
            )
        state[row["project_id"]] = {
            "name": row["name"],
            "customer": row["customer"] or "",
            "note": row["note"] or "",
            "targets": _target_rows(targets),
            "instances": _instance_rows(instances),
            "webhook": secretstore.decrypt_secret(
                row["feishu_webhook_enc"] or "", master_key,
                record_id=projects_dao.WEBHOOK_RECORD_ID, project_id=slug,
            ),
        }
    return state


def _project_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM project").fetchone()["n"])


def _item_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute(
        "SELECT (SELECT COUNT(*) FROM http_target) + (SELECT COUNT(*) FROM db_instance) AS n"
    ).fetchone()["n"])


def _slugs(conn: sqlite3.Connection) -> set[str]:
    return {row["slug"] for row in conn.execute("SELECT slug FROM project").fetchall()}


def _modes(bundle_path: Path, mode: str) -> dict[str, str]:
    bundle = core_bundle.read_bundle(bundle_path, passphrase=PP)
    return {core_bundle.bundle_key(project): mode for project in bundle.projects}


# ============ 素材：包（incoming）与本地既有项目（local）============

_INCOMING = [
    {
        "slug": "p-src1", "project_id": "id-in-1", "name": "海南-门户",
        "customer": "包客户", "note": "包备注",
        "targets": [
            _target("甲-门户", "https://incoming-a1.example/"),
            _target("乙-门户", "https://incoming-a2.example/"),
        ],
        "instances": [
            _instance("甲-数据库", "mysql", "in-host-1", "明文口令-甲"),
            _instance("乙-缓存", "redis", "in-host-2", "明文口令-乙"),
        ],
        # 空 share：merge 时**不能**覆盖本地已配置的 webhook
        "share": {},
    },
    {
        "slug": "p-src2", "project_id": "id-in-2", "name": "广东-门户",
        "customer": "包客户2", "note": "包备注2",
        "targets": [
            _target("乙-门户", "https://incoming-b2.example/"),
            _target("丁-门户", "https://incoming-b4.example/"),
        ],
        "instances": [_instance("丁-数据库", "doris", "in-host-4", "明文口令-丁")],
        # 非空 share：merge 时**要**覆盖本地（本地为空）
        "share": {"feishu_webhook": WEBHOOK},
    },
]

_LOCAL = [
    {
        "slug": "p-local1", "project_id": "id-local-1", "name": "海南-门户",
        "customer": "本地客户", "note": "本地备注",
        "targets": [
            _target("甲-门户", "https://local-a1.example/"),
            _target("丙-本地-门户", "https://local-a3.example/"),
        ],
        "instances": [
            _instance("甲-数据库", "mysql", "local-host-1", "本地明文-甲"),
            _instance("丙-本地-库", "mysql", "local-host-3", "本地明文-丙"),
        ],
        "share": {"feishu_webhook": "https://open.feishu.cn/local-webhook"},
    },
    {
        "slug": "p-local2", "project_id": "id-local-2", "name": "广东-门户",
        "customer": "本地客户2", "note": "本地备注2",
        "targets": [_target("乙-门户", "https://local-b2.example/")],
        "instances": [],
        "share": {},
    },
    {
        "slug": "p-local3", "project_id": "id-local-3", "name": "本地独有项目",
        "targets": [_target("独有-门户", "https://local-only.example/")],
        "instances": [],
        "share": {},
    },
]


# ============ ⭐ 头号验收：与 core 的等价性 ============


@pytest.mark.parametrize("mode", ["new", "overwrite", "merge"])
def test_import_matches_core_oracle_for_all_three_modes(
    tmp_path, server_conn, master_key, mode
):
    bundle_path = _build_bundle(tmp_path, "incoming", _INCOMING)
    _seed_server(server_conn, master_key, _LOCAL)
    modes = _modes(bundle_path, mode)
    before = _project_count(server_conn)

    oracle_data = tmp_path / "oracle" / "data"
    with _core_paths(oracle_data, tmp_path / "oracle" / "reports"):
        _seed_core(_LOCAL)
        core_bundle.import_bundle(
            core_bundle.read_bundle(bundle_path, passphrase=PP), modes=modes
        )

    # 护栏：预言机跑完，服务端库一行都没多（否则就是"预言机写进了服务端目录"）
    assert _project_count(server_conn) == before

    bundle_import.apply(
        bundle_path, passphrase=PP, modes=modes,
        scope=all_scope(), conn=server_conn, master_key=master_key,
    )

    assert _server_state(server_conn, master_key) == _oracle_state(oracle_data)


# ============ 其余用例 ============


def test_import_reuses_source_slug_when_free_and_falls_back_when_occupied(
    tmp_path, server_conn, master_key
):
    free = _build_bundle(tmp_path, "free", [{
        "slug": "p-src-free", "project_id": "id-free", "name": "项目A",
        "targets": [_target("甲-门户", "https://a.example/")],
    }])
    planned = bundle_import.preview(
        free, passphrase=PP, scope=all_scope(), conn=server_conn
    ).planned[0]
    assert planned.slug_to_use == "p-src-free"
    assert planned.slug_reused is True
    bundle_import.apply(
        free, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
        master_key=master_key,
    )
    assert _slugs(server_conn) == {"p-src-free"}

    # 把 source_slug 的目录占住 → 不能报错，改为按原规则重新分配；预览与落库一致
    occupied = _build_bundle(tmp_path, "occupied", [{
        "slug": "p-src-busy", "project_id": "id-busy", "name": "项目B",
        "targets": [_target("乙-门户", "https://b.example/")],
    }])
    (core_projects.projects_root() / "p-src-busy").mkdir(parents=True)
    planned = bundle_import.preview(
        occupied, passphrase=PP, scope=all_scope(), conn=server_conn
    ).planned[0]
    assert planned.slug_to_use and planned.slug_to_use != "p-src-busy"
    assert planned.slug_reused is False
    bundle_import.apply(
        occupied, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
        master_key=master_key,
    )
    assert "p-src-busy" not in _slugs(server_conn)
    assert planned.slug_to_use in _slugs(server_conn)

    # 只把**报告目录**占住（刻意不建 `projects/<slug>`）→ 同样不能沿用（评审 F2）。
    # `reports` 是 `_taken_slugs` 三处口径里最容易漏的一处：删项目保留报告时目录仍在，
    # 只看配置目录会让预览说"空闲"、而 core 的 `create_project` 随后用中文错误拒绝它。
    report_busy = _build_bundle(tmp_path, "report-busy", [{
        "slug": "p-src-report", "project_id": "id-report", "name": "项目C",
        "targets": [_target("丙-门户", "https://c.example/")],
    }])
    (Path(core_config.REPORTS_DIR) / "p-src-report").mkdir(parents=True, exist_ok=True)
    assert not (core_projects.projects_root() / "p-src-report").exists()
    planned = bundle_import.preview(
        report_busy, passphrase=PP, scope=all_scope(), conn=server_conn
    ).planned[0]
    assert planned.slug_to_use and planned.slug_to_use != "p-src-report"
    assert planned.slug_reused is False
    bundle_import.apply(
        report_busy, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
        master_key=master_key,
    )
    assert "p-src-report" not in _slugs(server_conn)
    assert planned.slug_to_use in _slugs(server_conn)


@pytest.mark.parametrize(
    "include_secrets, package_password, expected",
    [
        (False, "", 1),          # ① 剥离凭据的包 → 包里口令为空 → 清掉本地
        (True, "", 1),           # ② 含凭据的包，但这条本来就是空 → 同样清掉（谓词的关键行）
        (True, "包里口令-甲", 0),  # ③ 包里带口令 → 覆盖，不算清空
    ],
)
def test_merge_plan_reports_cleared_passwords(
    tmp_path, server_conn, master_key, include_secrets, package_password, expected
):
    """F1：预览要暴露"这次 merge 会清掉几条现有口令"，且判据是**行级**的。

    三行对应评审端到端实测的三种情形：

    1. 剥离凭据的包（``include_secrets=False``）→ 包内口令为空 → 会清掉本地口令；
    2. **含凭据**的包（``include_secrets=True``），但**这一条**同名实例的口令本来就是空 →
       同样会清掉。这正是"按 ``contains_secrets`` 提示"选错谓词的证据；
    3. 包里带口令 → 以包为准覆盖，不产生"清空"。

    断言分两层：预览里的计数（页面据此提示/二次确认），以及落库后该行**真的**被清空
    （证明这个计数不是一句空话）。
    """
    _seed_server(server_conn, master_key, [_LOCAL[0]])
    spec = {
        "slug": "p-src1", "project_id": "id-local-1", "name": "海南-门户",
        "instances": [
            _instance("甲-数据库", "mysql", "in-host-1", package_password),
            # 另一条非空口令：让 `include_secrets=True` 的行**真的**是"含凭据的包"
            _instance("乙-数据库", "mysql", "in-host-2", "包里另一条口令"),
        ],
    }
    bundle_path = _build_bundle(
        tmp_path, f"cleared-{include_secrets}-{expected}-{bool(package_password)}", [spec],
        include_secrets=include_secrets,
    )
    preview = bundle_import.preview(
        bundle_path, passphrase=PP, scope=all_scope(), conn=server_conn
    )
    planned = preview.planned[0]
    assert planned.mode == "merge" and planned.match_kind == "id"
    if include_secrets and not package_password:
        # 第 2 行：包"含凭据"也一样会清——`contains_secrets` 不能当判据
        assert preview.contains_secrets is True
    assert planned.passwords_cleared == expected

    bundle_import.apply(
        bundle_path, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
        master_key=master_key,
    )
    row = server_conn.execute(
        "SELECT id, password_enc FROM db_instance WHERE project_id = ? AND name = '甲-数据库'",
        ("p-local1",),
    ).fetchone()
    if expected:
        assert row["password_enc"] == ""
    else:
        assert secretstore.decrypt_secret(
            row["password_enc"], master_key, record_id=row["id"], project_id="p-local1"
        ) == package_password


def test_planned_project_exposes_match_kind(tmp_path, server_conn, master_key):
    """F4：预览要能分清"身份命中"与"仅同名命中"。

    "仅同名命中预选 merge"是本适配器与 core 的刻意差异（`project_id` 漂移的自愈路径），
    安全阀就是 `match_kind`——Task 13 据此提示"本地存在同名但身份不同的项目"。
    """
    _seed_server(server_conn, master_key, [_LOCAL[0], _LOCAL[2]])
    bundle_path = _write_plain_bundle(tmp_path / "match-kind.iims", [
        _plain_project("海南-门户", project_id="id-local-1"),    # 身份命中
        _plain_project("本地独有项目", project_id="漂移后的-id"),  # 仅同名
        _plain_project("全新项目", project_id="新-id"),           # 未命中
    ])
    planned = bundle_import.preview(
        bundle_path, passphrase=None, scope=all_scope(), conn=server_conn
    ).planned
    assert [p.match_kind for p in planned] == ["id", "name", ""]
    assert sum(1 for p in planned if p.match_kind == "id") == 1
    assert sum(1 for p in planned if p.match_kind == "name") == 1
    assert [p.mode for p in planned] == ["merge", "merge", "new"]


def test_apply_uses_its_master_key_for_webhook(
    tmp_path, server_conn, master_key, monkeypatch
):
    """F7：`apply(master_key=A)` 写 webhook 必须用 A，而不是回读环境里的另一把 B。

    S6 `rekey` 窗口内 `IIMS_SECRET_KEY_PATH` 可能已经是新 key，而本次装配传入的是旧 key
    （或反之）；不同源会让"实例解得开、webhook 解不开"。
    """
    from iims_server.core import secrets as core_secrets

    bundle_path = _build_bundle(tmp_path, "webhook-key", _INCOMING)
    other_key = core_secrets.generate_key()
    other_path = tmp_path / "other" / "secret.key"
    core_secrets.write_key(other_path, other_key)
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(other_path))     # 环境里换成 B

    bundle_import.apply(
        bundle_path, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
        master_key=master_key,
    )
    enc = server_conn.execute(
        "SELECT feishu_webhook_enc FROM project WHERE slug = ?", ("p-src2",)
    ).fetchone()["feishu_webhook_enc"]
    assert secretstore.decrypt_secret(
        enc, master_key, record_id=projects_dao.WEBHOOK_RECORD_ID, project_id="p-src2"
    ) == WEBHOOK
    with pytest.raises(core_secrets.DecryptError):
        secretstore.decrypt_secret(
            enc, other_key, record_id=projects_dao.WEBHOOK_RECORD_ID, project_id="p-src2"
        )


def test_import_fills_system_from_name(tmp_path, server_conn, master_key):
    bundle_path = _build_bundle(tmp_path, "incoming", _INCOMING)
    bundle_import.apply(
        bundle_path, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
        master_key=master_key,
    )
    for table in ("http_target", "db_instance"):
        rows = server_conn.execute(f"SELECT name, system FROM {table}").fetchall()
        assert rows, f"{table} 一行都没写"
        for row in rows:
            assert row["system"] == core_models.system_of(row["name"])
            assert row["system"]


def test_import_encrypts_secrets_and_never_leaks_plaintext(
    tmp_path, server_conn, master_key
):
    bundle_path = _build_bundle(tmp_path, "secrets", _INCOMING)
    preview = bundle_import.preview(
        bundle_path, passphrase=PP, scope=all_scope(), conn=server_conn
    )
    assert preview.contains_secrets is True
    # 预览结构里不放明文（`Bundle` 里那份内存明文已被剥离）
    assert "明文口令-甲" not in repr(preview)
    assert WEBHOOK not in repr(preview)
    assert preview.planned[0].targets == 2

    report = bundle_import.apply(
        bundle_path, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
        master_key=master_key,
    )
    row = server_conn.execute(
        "SELECT id, project_id, password_enc FROM db_instance WHERE name = '甲-数据库'"
    ).fetchone()
    assert row["password_enc"] and row["password_enc"] != "明文口令-甲"
    assert secretstore.decrypt_secret(
        row["password_enc"], master_key, record_id=row["id"], project_id=row["project_id"]
    ) == "明文口令-甲"
    webhook_enc = server_conn.execute(
        "SELECT feishu_webhook_enc FROM project WHERE slug = ?", ("p-src2",)
    ).fetchone()["feishu_webhook_enc"]
    assert secretstore.decrypt_secret(
        webhook_enc, master_key, record_id=projects_dao.WEBHOOK_RECORD_ID, project_id="p-src2"
    ) == WEBHOOK

    # 审计由路由层插（Task 5 的决定）：适配器一行都不写；返回值里也没有明文
    assert server_conn.execute("SELECT COUNT(*) AS n FROM audit_log").fetchone()["n"] == 0
    assert "明文口令-甲" not in repr(report)
    assert WEBHOOK not in repr(report)

    # 不含凭据的包：contains_secrets 为假、密码落库为空串（合并时以包为准）
    plain_bundle = _build_bundle(tmp_path, "nosecrets", _INCOMING, include_secrets=False)
    preview = bundle_import.preview(
        plain_bundle, passphrase=PP, scope=all_scope(), conn=server_conn
    )
    assert preview.contains_secrets is False
    assert all(p.mode == "merge" for p in preview.planned)      # 按 project_id 命中
    bundle_import.apply(
        plain_bundle, passphrase=PP, modes={}, scope=all_scope(),
        conn=server_conn, master_key=master_key,
    )
    fresh = server_conn.execute(
        "SELECT password_enc FROM db_instance WHERE project_id = ?", ("p-src1",)
    ).fetchall()
    assert fresh and all(r["password_enc"] == "" for r in fresh)


def test_reimport_same_bundle_is_idempotent(tmp_path, server_conn, master_key):
    bundle_path = _build_bundle(tmp_path, "idem", _INCOMING)
    # 两次都用**默认模式**（不显式指定）：这才是页面"点了导入"的真实路径
    bundle_import.apply(
        bundle_path, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
        master_key=master_key,
    )
    projects_after_first = _project_count(server_conn)
    items_after_first = _item_count(server_conn)

    planned = bundle_import.preview(
        bundle_path, passphrase=PP, scope=all_scope(), conn=server_conn
    ).planned
    assert all(p.mode == "merge" for p in planned)      # 按 project_id 命中 → 预选合并
    second = bundle_import.apply(
        bundle_path, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
        master_key=master_key,
    )

    assert _project_count(server_conn) == projects_after_first
    assert _item_count(server_conn) == items_after_first
    assert second.created == [] and second.merged
    assert [p.added for p in planned] == [0, 0]
    assert [p.updated for p in planned] == [4, 3]        # 包内条数：2+2 与 2+1

    # `kept` 只在"本地有包外条目"时上升（纯重复导入时本地集合 == 包集合）
    targets_dao.create(
        all_scope(), server_conn, "p-src1",
        name="本地新增-门户", url="https://added.example/", expected_status=200,
        timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
    )
    planned = bundle_import.preview(
        bundle_path, passphrase=PP, scope=all_scope(), conn=server_conn
    ).planned
    assert [p.kept for p in planned] == [1, 0]
    bundle_import.apply(
        bundle_path, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
        master_key=master_key,
    )
    assert _project_count(server_conn) == projects_after_first
    assert _item_count(server_conn) == items_after_first + 1
    assert server_conn.execute(
        "SELECT COUNT(*) AS n FROM http_target WHERE name = '本地新增-门户'"
    ).fetchone()["n"] == 1


def test_overwrite_and_merge_back_up_affected_rows(tmp_path, server_conn, master_key):
    bundle_path = _build_bundle(tmp_path, "backup", _INCOMING)
    _seed_server(server_conn, master_key, _LOCAL)

    report = bundle_import.apply(
        bundle_path, passphrase=PP, modes=_modes(bundle_path, "overwrite"),
        scope=all_scope(), conn=server_conn, master_key=master_key,
    )
    assert report.backup_dir is not None
    first = report.backup_dir
    assert first.parent == paths.data_dir() / "backups"
    # 只备份被覆盖/合并的项目；未命中的本地独有项目不备份
    assert {p.name for p in first.iterdir()} == {"p-local1.json", "p-local2.json"}
    snapshot = json.loads((first / "p-local1.json").read_text(encoding="utf-8"))
    assert snapshot["project"]["name"] == "海南-门户"
    assert snapshot["project"]["customer"] == "本地客户"
    assert {t["url"] for t in snapshot["http_targets"]} == {
        "https://local-a1.example/", "https://local-a3.example/",
    }
    assert {i["name"] for i in snapshot["db_instances"]} == {"甲-数据库", "丙-本地-库"}
    # 备份里只有密文，绝无明文
    text = (first / "p-local1.json").read_text(encoding="utf-8")
    assert "本地明文-甲" not in text
    assert snapshot["db_instances"][0]["password_enc"]

    merged = bundle_import.apply(
        bundle_path, passphrase=PP, modes=_modes(bundle_path, "merge"),
        scope=all_scope(), conn=server_conn, master_key=master_key,
    )
    assert merged.backup_dir is not None and merged.backup_dir != first
    snapshot = json.loads((merged.backup_dir / "p-local1.json").read_text(encoding="utf-8"))
    # 这一次快照的是**上一轮覆盖之后**的行（证明快照发生在替换之前）
    assert snapshot["project"]["customer"] == "包客户"
    assert "https://incoming-a1.example/" in {t["url"] for t in snapshot["http_targets"]}


def test_preview_never_writes(tmp_path, server_conn, master_key):
    bundle_path = _build_bundle(tmp_path, "readonly", _INCOMING)
    _seed_server(server_conn, master_key, _LOCAL)
    data_dir = paths.data_dir()
    db_before = _db_snapshot(server_conn)
    disk_before = _disk_snapshot(data_dir)
    globals_before = (core_config.DATA_DIR, core_config.REPORTS_DIR, core_config.ACTIVE_PROJECT)

    bundle_import.preview(bundle_path, passphrase=PP, scope=all_scope(), conn=server_conn)

    assert _db_snapshot(server_conn) == db_before
    assert _disk_snapshot(data_dir) == disk_before
    assert (core_config.DATA_DIR, core_config.REPORTS_DIR, core_config.ACTIVE_PROJECT) == globals_before


def test_unknown_mode_and_bad_passphrase_are_chinese_errors(
    tmp_path, server_conn, master_key
):
    bundle_path = _build_bundle(tmp_path, "errors", _INCOMING)

    with pytest.raises(core_bundle.BundleDecryptError) as exc:
        bundle_import.preview(bundle_path, passphrase="错误口令", scope=all_scope(), conn=server_conn)
    assert "口令错误" in str(exc.value)

    with pytest.raises(core_bundle.BundleError) as exc:
        bundle_import.apply(
            bundle_path, passphrase=PP, modes={"id-in-1": "删除"}, scope=all_scope(),
            conn=server_conn, master_key=master_key,
        )
    assert "未知的导入模式" in str(exc.value)
    assert _project_count(server_conn) == 0


def test_bundle_with_no_project_id_matches_by_name(
    tmp_path, server_conn, master_key
):
    _seed_server(server_conn, master_key, _LOCAL)
    bundle_path = _write_plain_bundle(tmp_path / "no-id.iims", [_plain_project(
        "海南-门户",
        targets=[_target("甲-门户", "https://no-id.example/")],
    )])
    preview = bundle_import.preview(
        bundle_path, passphrase=None, scope=all_scope(), conn=server_conn
    )
    planned = preview.planned[0]
    assert planned.key == "海南-门户"          # bundle_key = project_id or name
    assert planned.matched_slug == "p-local1"
    assert planned.mode == "merge"             # 命中即预选合并，不制造重复项目

    before = _project_count(server_conn)
    bundle_import.apply(
        bundle_path, passphrase=None, modes={}, scope=all_scope(), conn=server_conn,
        master_key=master_key,
    )
    assert _project_count(server_conn) == before


def test_import_matches_by_name_when_project_id_drifted(
    tmp_path, server_conn, master_key
):
    """Task 5 评审 F3-1 的前向验收：`project_id` 漂移时按 `name` 二次匹配。"""
    _seed_server(server_conn, master_key, _LOCAL)
    bundle_path = _write_plain_bundle(tmp_path / "drift.iims", [_plain_project(
        "海南-门户", project_id="漂移后的另一个-id", source_slug="p-drift",
        targets=[_target("甲-门户", "https://drift.example/")],
    )])
    before = _project_count(server_conn)
    report = bundle_import.apply(
        bundle_path, passphrase=None, modes={"漂移后的另一个-id": "merge"},
        scope=all_scope(), conn=server_conn, master_key=master_key,
    )
    assert _project_count(server_conn) == before          # 不新建第二个
    assert "p-drift" not in _slugs(server_conn)
    row = server_conn.execute(
        "SELECT url FROM http_target WHERE project_id = ? AND name = '甲-门户'", ("p-local1",)
    ).fetchone()
    assert row["url"] == "https://drift.example/"
    assert [p.slug for p in report.merged] == ["p-local1"]


def test_two_incoming_projects_hitting_one_local_project_is_chinese_error(
    tmp_path, server_conn, master_key
):
    """包内两个项目命中同一个本地项目 → 明确中文错误，不静默覆盖（Task 8 要求 11）。"""
    _seed_server(server_conn, master_key, _LOCAL)
    bundle_path = _write_plain_bundle(tmp_path / "twice.iims", [
        _plain_project("海南-门户", targets=[_target("甲-门户", "https://one.example/")]),
        _plain_project("海南-门户", targets=[_target("甲-门户", "https://two.example/")]),
    ])
    with pytest.raises(core_bundle.BundleError) as exc:
        bundle_import.preview(bundle_path, passphrase=None, scope=all_scope(), conn=server_conn)
    assert "命中同一个本地项目" in str(exc.value)
    assert "海南-门户" in str(exc.value)


def test_ambiguous_local_duplicate_names_are_chinese_error(
    tmp_path, server_conn, master_key
):
    """本地有多个同名项目时不猜（`core` 的 `by_name` 是"第一个赢"，这里刻意响亮失败）。"""
    _seed_server(server_conn, master_key, _LOCAL)
    projects_dao.create(all_scope(), server_conn, name="海南-门户", slug="p-local1-copy")
    bundle_path = _write_plain_bundle(tmp_path / "ambiguous.iims", [
        _plain_project("海南-门户", targets=[_target("甲-门户", "https://amb.example/")]),
    ])
    with pytest.raises(core_bundle.BundleError) as exc:
        bundle_import.preview(bundle_path, passphrase=None, scope=all_scope(), conn=server_conn)
    assert "同名项目" in str(exc.value)


def test_preview_and_apply_agree_on_slug(tmp_path, server_conn, master_key):
    """预览的 `slug_to_use` 就是落库结果——包括"source_slug 被占、顺序重新分配"的情形。

    刻意让本地**没有**同名项目：`slug_to_use` 是按**默认模式**算的，若显式把命中项目改成
    `new`，预览的 slug 就不再是落库结果（这条限制写在偏差记录里，Task 13 改模式后要重新预览）。
    """
    _seed_server(server_conn, master_key, [{
        "slug": "p-other", "project_id": "id-other", "name": "无关项目",
        "targets": [], "instances": [], "share": {},
    }])
    bundle_path = _build_bundle(tmp_path, "slugs", _INCOMING)
    for slug in ("p-src1", "p-src2"):               # 两个 source_slug 都被目录占住
        (core_projects.projects_root() / slug).mkdir(parents=True)
    planned = bundle_import.preview(
        bundle_path, passphrase=PP, scope=all_scope(), conn=server_conn
    ).planned
    assert all(p.mode == "new" and not p.slug_reused for p in planned)
    assert len({p.slug_to_use for p in planned}) == 2      # 顺序分配，不撞车
    assert not ({"p-src1", "p-src2"} & {p.slug_to_use for p in planned})

    report = bundle_import.apply(
        bundle_path, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
        master_key=master_key,
    )
    assert [p.slug for p in report.created] == [p.slug_to_use for p in planned]
    assert {p.slug for p in report.created} <= _slugs(server_conn)


def test_import_report_counts_match_database(tmp_path, server_conn, master_key):
    bundle_path = _build_bundle(tmp_path, "counts", _INCOMING)
    report = bundle_import.apply(
        bundle_path, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
        master_key=master_key,
    )
    assert len(report.created) == 2
    assert report.overwritten == [] and report.merged == []
    assert report.items == 7                                  # 4 + 3
    assert report.skipped == 0
    assert report.backup_dir is None                          # 全新导入不产生备份
    assert _project_count(server_conn) == len(report.created) == 2
    assert _item_count(server_conn) == report.items
    assert {p.slug for p in report.created} == _slugs(server_conn)


def test_import_translates_duplicate_name_conflict_into_chinese(
    tmp_path, server_conn, master_key
):
    duplicate = _write_plain_bundle(tmp_path / "dup.iims", [_plain_project(
        "重复项目",
        targets=[
            _target("重复-门户", "https://dup-1.example/"),
            _target("重复-门户", "https://dup-2.example/"),
        ],
    )])
    for call in (
        lambda: bundle_import.preview(duplicate, passphrase=None, scope=all_scope(), conn=server_conn),
        lambda: bundle_import.apply(
            duplicate, passphrase=None, modes={}, scope=all_scope(), conn=server_conn,
            master_key=master_key,
        ),
    ):
        with pytest.raises(core_bundle.BundleError) as exc:
            call()
        assert "重复-门户" in str(exc.value)
        assert "同名" in str(exc.value)
    assert _project_count(server_conn) == 0
    assert not (core_projects.projects_root() / "p-0001").exists()


def test_duplicate_name_from_dao_rolls_back_new_project(
    tmp_path, server_conn, master_key, monkeypatch
):
    """DAO 仍可能抛重名（竞态）：适配器要翻成中文并**删掉刚建的项目**，不留半个项目。"""
    bundle_path = _build_bundle(tmp_path, "rollback", _INCOMING[:1])

    def _boom(*args, **kwargs):
        raise instances_dao.DuplicateNameError("同名数据库实例已存在：甲-数据库")

    monkeypatch.setattr(instances_dao, "replace_all", _boom)
    with pytest.raises(core_bundle.BundleError) as exc:
        bundle_import.apply(
            bundle_path, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
            master_key=master_key,
        )
    assert "甲-数据库" in str(exc.value)
    assert _project_count(server_conn) == 0
    assert _item_count(server_conn) == 0
    assert _slugs(server_conn) == set()
    assert not (core_projects.projects_root() / "p-src1").exists()
    assert not (core_projects.project_dir("p-src1")).exists()
    assert _read_json(core_config.DATA_DIR / core_projects.PROJECTS_FILENAME, []) == []


@pytest.mark.parametrize("mode", ["overwrite", "merge"])
def test_existing_project_rollback_covers_all_tables_and_registry(
    tmp_path, server_conn, master_key, mode,
):
    """元数据最后刷表失败时，较早写入的配置和已更新的注册表条目一起回滚。"""
    from iims_server import agent_collect
    from iims_server.dao import host_monitor as host_dao

    _seed_server(server_conn, master_key, _LOCAL)
    slug = _LOCAL[0]["slug"]
    _seed_local_host(server_conn, slug, _PLAIN_TOKEN_IP_A)
    host_dao.upsert_credential_override(
        all_scope(), server_conn, slug, _PLAIN_TOKEN_IP_A,
        username="local-ssh", password="测试口令", key_path=None, master_key=master_key,
    )
    source = _INCOMING[0]
    bundle_path = _write_plain_bundle(tmp_path / "rollback-existing.iims.json", [{
        **_plain_project(
            source["name"], project_id=_LOCAL[0]["project_id"],
            targets=source["targets"], instances=source["instances"],
            customer=source["customer"], note=source["note"], share={"feishu_webhook": WEBHOOK},
        ),
        "host_assets": [
            _plain_host(_PLAIN_TOKEN_IP_B, token_hash=agent_collect.hash_token(_plain_token("imported"))),
        ],
    }])
    tracked = ("project", "http_target", "db_instance", "host_assets", "host_agent", "host_credential_override")

    def snapshot():
        return {
            table: [dict(row) for row in server_conn.execute(f"SELECT * FROM {table}")]
            for table in tracked
        }

    before = snapshot()
    registry = core_config.DATA_DIR / core_projects.PROJECTS_FILENAME
    original = registry.read_bytes()
    server_conn.executescript("""
        CREATE TRIGGER fail_import_metadata BEFORE UPDATE OF customer ON project
        BEGIN SELECT RAISE(ABORT, '模拟元数据刷表失败'); END;
    """)

    with pytest.raises(core_bundle.BundleError, match="模拟元数据刷表失败") as exc:
        bundle_import.apply(
            bundle_path, passphrase=None, modes={_LOCAL[0]["project_id"]: mode},
            scope=all_scope(), conn=server_conn, master_key=master_key,
        )
    assert "备份" in str(exc.value)
    assert snapshot() == before
    assert registry.read_bytes() == original
    assert not server_conn.in_transaction
    assert len(list((paths.data_dir() / "backups").glob("*/p-local1.json"))) == 1


def test_import_rejects_oversized_file(tmp_path, server_conn, master_key):
    path = tmp_path / "big.iims"
    with path.open("wb") as handle:
        handle.write(b"{")
        handle.truncate(core_bundle.MAX_FILE_BYTES + 1)
    for call in (
        lambda: bundle_import.preview(path, passphrase=PP, scope=all_scope(), conn=server_conn),
        lambda: bundle_import.apply(
            path, passphrase=PP, modes={}, scope=all_scope(), conn=server_conn,
            master_key=master_key,
        ),
    ):
        with pytest.raises(core_bundle.BundleFormatError) as exc:
            call()
        assert "过大" in str(exc.value)


# ============ 快照助手（`test_preview_never_writes` 用）============


def _db_snapshot(conn: sqlite3.Connection) -> dict:
    tables = ("project", "http_target", "db_instance", "audit_log")
    snapshot = {}
    for table in tables:
        rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
        snapshot[table] = [tuple(row) for row in rows]
    return snapshot


def _disk_snapshot(root: Path) -> dict:
    """数据目录的全量文件快照；SQLite 文件单独由 `_db_snapshot` 负责。"""
    snapshot = {}
    for path in sorted(root.rglob("*")):
        if path.is_dir() or path.name.startswith("iims.db"):
            continue
        snapshot[str(path.relative_to(root))] = path.read_bytes()
    return snapshot


# ============ 上报令牌哈希随包迁移（v1.1.4）============
#
# 语义（与 ``dao/host_agent.restore_token`` 一致）：
#   overwrite / new → 以包为准（本地哈希不同 = 轮换；相同 = no-op 保住运行时痕迹）；
#   merge           → 只填空，绝不覆盖本地已有令牌；
#   包内键缺失/为空  → 绝不动本地令牌；
#   哈希已被别的 (scope, ip) 占用 → 跳过 + 计数，导入不失败。

_PLAIN_TOKEN_IP_A = "10.0.0.40"
_PLAIN_TOKEN_IP_B = "10.0.0.41"


def _plain_host(ip: str, *, token_hash: str = "", token_created_at: str = "",
                collection_method: str = "agent", **overrides) -> dict:
    entry = {
        "ip": ip, "type": "linux", "environment": "production", "enabled": True,
        "notes": "", "collection_method": collection_method,
    }
    if token_hash:
        entry["agent_token_hash"] = token_hash
        entry["agent_token_created_at"] = token_created_at
    entry.update(overrides)
    return entry


def _plain_token(suffix: str) -> str:
    """合成的"明文令牌"（形状像真令牌即可；authenticate 只看 sha256）。"""
    return f"iims_agent_{suffix}{'x' * (43 - len(suffix))}"


def _seed_local_host(conn, slug: str, ip: str, *, with_token=True):
    """给本地项目建主机并（可选）生成令牌；返回 TokenIssued 或 None。"""
    from iims_server import agent_collect
    from iims_server.dao import host_monitor as host_dao

    host_dao.upsert_asset(all_scope(), conn, slug, ip, "linux", "production", "")
    if not with_token:
        return None
    return agent_collect.generate_token(all_scope(), conn, slug, ip)


def _apply_plain(tmp_path, server_conn, master_key, name, hosts, *, project_id="",
                 source_slug="", modes=None):
    """手写明文包（带主机清单）并 apply；返回 ImportReport。"""
    bundle_path = _write_plain_bundle(tmp_path / f"tok-{name}.json", [{
        **_plain_project(name, project_id=project_id, source_slug=source_slug),
        "host_assets": hosts,
    }])
    return bundle_import.apply(
        bundle_path, passphrase=None, modes=modes or {}, scope=all_scope(),
        conn=server_conn, master_key=master_key,
    )


def test_new_import_restores_agent_token_hash(tmp_path, server_conn, master_key):
    from iims_server import agent_collect
    from iims_server.dao import host_agent as agent_dao
    from iims_server.dao import host_monitor as host_dao

    plaintext = _plain_token("newimport")
    token_hash = agent_collect.hash_token(plaintext)
    report = _apply_plain(
        tmp_path, server_conn, master_key, "令牌迁移项目",
        [_plain_host(_PLAIN_TOKEN_IP_A, token_hash=token_hash,
                     token_created_at="2026-11-01T09:00:00+08:00")],
        source_slug="p-tok",
    )
    assert report.agent_tokens_restored == 1
    assert report.agent_tokens_conflicts == 0
    state = agent_dao.find_by_token_hash(server_conn, token_hash)
    assert (state.scope, state.ip) == ("p-tok", _PLAIN_TOKEN_IP_A)
    assert state.token_created_at == "2026-11-01T09:00:00+08:00"
    # **验收核心**：持有原明文的 agent 在"新服务器"上直接通过鉴权——这就是免重装
    identity = agent_collect.authenticate(server_conn, plaintext)
    assert (identity.project_id, identity.ip) == ("p-tok", _PLAIN_TOKEN_IP_A)
    # 采集方式仍由包内主机条目决定
    asset = host_dao.get_asset(all_scope(), server_conn, "p-tok", _PLAIN_TOKEN_IP_A)
    assert asset.collection_method == "agent"


def test_overwrite_rotates_a_different_local_token(tmp_path, server_conn, server_project, master_key):
    from iims_server import agent_collect

    slug = server_project.slug
    local = _seed_local_host(server_conn, slug, _PLAIN_TOKEN_IP_A)
    incoming = _plain_token("incoming")
    incoming_hash = agent_collect.hash_token(incoming)

    report = _apply_plain(
        tmp_path, server_conn, master_key, server_project.name,
        [_plain_host(_PLAIN_TOKEN_IP_A, token_hash=incoming_hash)],
        modes={server_project.name: "overwrite"},
    )
    assert report.agent_tokens_restored == 1
    # 包为准：本地旧令牌立即失效，包里的令牌生效（轮换语义）
    assert agent_collect.authenticate(server_conn, local.token) is None
    assert agent_collect.authenticate(server_conn, incoming) is not None


def test_overwrite_with_same_hash_is_noop_preserving_usage(
    tmp_path, server_conn, server_project, master_key
):
    from datetime import datetime

    from iims_server import agent_collect
    from iims_server.dao import host_agent as agent_dao

    slug = server_project.slug
    issued = _seed_local_host(server_conn, slug, _PLAIN_TOKEN_IP_A)
    agent_dao.set_heartbeat(
        all_scope(), server_conn, slug, _PLAIN_TOKEN_IP_A,
        agent_version="9.9", now=datetime(2026, 11, 8, 12, 0, 0),
    )
    token_hash = agent_collect.hash_token(issued.token)

    report = _apply_plain(
        tmp_path, server_conn, master_key, server_project.name,
        [_plain_host(_PLAIN_TOKEN_IP_A, token_hash=token_hash)],
        modes={server_project.name: "overwrite"},
    )
    assert report.agent_tokens_restored == 0, "同一个哈希不该算'写入'"
    state = agent_dao.get_agent(all_scope(), server_conn, slug, _PLAIN_TOKEN_IP_A)
    assert state.token_hash == token_hash
    assert state.token_used_at, "幂等重导必须保住 token_used_at，不能清成空"
    assert state.agent_version == "9.9"


def test_merge_fills_missing_token_but_never_overwrites(
    tmp_path, server_conn, server_project, master_key
):
    from iims_server import agent_collect
    from iims_server.dao import host_agent as agent_dao

    slug = server_project.slug
    _seed_local_host(server_conn, slug, _PLAIN_TOKEN_IP_A, with_token=False)   # 主机 A：没令牌
    local_b = _seed_local_host(server_conn, slug, _PLAIN_TOKEN_IP_B)           # 主机 B：有令牌

    hash_a = agent_collect.hash_token(_plain_token("fillme"))
    report = _apply_plain(
        tmp_path, server_conn, master_key, server_project.name,
        [
            _plain_host(_PLAIN_TOKEN_IP_A, token_hash=hash_a),
            _plain_host(_PLAIN_TOKEN_IP_B, token_hash=agent_collect.hash_token(_plain_token("other"))),
        ],
        modes={server_project.name: "merge"},
    )
    assert report.agent_tokens_restored == 1, "merge 只给没令牌的主机补"
    # A：补上了
    assert agent_dao.find_by_token_hash(server_conn, hash_a).ip == _PLAIN_TOKEN_IP_A
    # B：本地令牌原样保留，包里的哈希没有写入
    assert agent_collect.authenticate(server_conn, local_b.token) is not None
    assert agent_dao.find_by_token_hash(
        server_conn, agent_collect.hash_token(_plain_token("other"))
    ) is None


def test_legacy_host_entries_without_token_keys_leave_local_tokens(
    tmp_path, server_conn, server_project, master_key
):
    """老格式包（主机条目无 agent_token_hash 键）⇒ 本地令牌一根汗毛都不动。"""
    from iims_server import agent_collect

    slug = server_project.slug
    local = _seed_local_host(server_conn, slug, _PLAIN_TOKEN_IP_A)

    report = _apply_plain(
        tmp_path, server_conn, master_key, server_project.name,
        # 源主机走 SSH、条目里没有任何令牌键（老版本服务端导出的形态）
        [_plain_host(_PLAIN_TOKEN_IP_A, collection_method="ssh")],
        modes={server_project.name: "overwrite"},
    )
    assert report.agent_tokens_restored == 0
    assert agent_collect.authenticate(server_conn, local.token) is not None


def test_token_conflict_with_other_host_is_skipped_not_fatal(
    tmp_path, server_conn, server_project, master_key
):
    """同一包导两次成两个新项目：第二个撞唯一索引 ⇒ 跳过 + 计数，导入照常成功。"""
    from iims_server import agent_collect
    from iims_server.dao import host_agent as agent_dao
    from iims_server.dao import host_monitor as host_dao

    issued = _seed_local_host(server_conn, server_project.slug, _PLAIN_TOKEN_IP_A)
    token_hash = agent_collect.hash_token(issued.token)

    report = _apply_plain(
        tmp_path, server_conn, master_key, "冲突项目",
        [_plain_host("10.0.0.50", token_hash=token_hash)],
        source_slug="p-conflict",
    )
    assert report.created, "导入本身必须成功"
    assert report.agent_tokens_restored == 0
    assert report.agent_tokens_conflicts == 1
    # 哈希仍属于原 (scope, ip)；新项目的**资产行**在，只是没拿到令牌
    owner = agent_dao.find_by_token_hash(server_conn, token_hash)
    assert (owner.scope, owner.ip) == (server_project.slug, _PLAIN_TOKEN_IP_A)
    assert host_dao.get_asset(all_scope(), server_conn, "p-conflict", "10.0.0.50") is not None


def test_preview_counts_agent_tokens_and_strips_hashes(tmp_path, server_conn, master_key):
    from iims_server import agent_collect

    token_hash = agent_collect.hash_token(_plain_token("preview"))
    bundle_path = _write_plain_bundle(tmp_path / "tok-preview.json", [{
        **_plain_project("预览令牌项目"),
        "host_assets": [
            _plain_host(_PLAIN_TOKEN_IP_A, token_hash=token_hash),
            _plain_host(_PLAIN_TOKEN_IP_B),                      # 没令牌
        ],
    }])
    result = bundle_import.preview(
        bundle_path, passphrase=None, scope=all_scope(), conn=server_conn
    )
    assert result.planned[0].agent_tokens == 1
    assert result.planned[0].hosts == 2
    # 预览副本（去凭据）里令牌哈希一律为空串——预览结构零秘密形态
    hashes = {a.agent_token_hash for a in result.bundle.projects[0].host_assets}
    assert hashes == {""}
