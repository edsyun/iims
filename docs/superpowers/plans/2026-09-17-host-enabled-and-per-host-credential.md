# 主机启用/停用 + 凭据下沉到单主机 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 给主机资产加 `enabled`（可停用、批量启停、停用者不进报告与告警统计），并在项目级默认 SSH 凭据之上加一层稀疏的主机级覆盖（两级回退）。

**Architecture:** 追加 v5 迁移（`ALTER TABLE host_assets ADD COLUMN enabled` + 新表 `host_credential_override`，后者带复合外键 `(scope, ip) → host_assets` 做级联）。回退解析收敛到 DAO 的 `resolve_credential()`（只返回密文 + 来源），解密仍留在 `host_collect`。采集层把"一套凭据给所有主机"改成"每台主机各自的凭据"，`CollectCredentials` 相应下移到采集层。

**Tech Stack:** Python 3.11 / FastAPI / Jinja2 / SQLite（stdlib `sqlite3`）/ pytest。**没有** linter、**没有**前端框架、**不引入**新依赖。

**设计依据：** `docs/superpowers/specs/2026-09-17-host-enabled-and-per-host-credential-design.md`

---

## ⚠️ 提交政策（先读这一条）

本仓库当前工作树里躺着**整套未提交的 S5 改动**（约 5000 行，含 `iims_server/collector/`、
`reporter/`、`dao/host_monitor.py`、`web/routes_monitoring.py`、四个模板、6 个测试模块）。
用户**没有授权提交**。

所以本计划的每个任务末尾都有一步"提交"，但它是**条件步骤**：

- 用户明确说"提交"之前，**跳过 git 步骤**，改用该步给出的验证命令作为收尾；
- 一旦授权，按任务顺序逐个提交（`git add` 只加该任务列出的文件，**绝不用 `git add -A`**，
  否则会把 5000 行 S5 改动一次性卷进一个语义不明的提交）。

## 通用命令

```bash
# 服务端测试（本计划全部命令都用这个解释器）
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py -p no:randomly

# 单文件 / 单条
.venv311/bin/python -m pytest tests/test_server_host_monitor_dao.py -q -p no:randomly
.venv311/bin/python -m pytest tests/test_server_host_monitor_dao.py::test_xxx -v -p no:randomly

# 冒烟（真 uvicorn + 真 HTTP，收尾必跑）
.venv311/bin/python scripts/smoke_server.py
```

**基线（动手前实测）：`1484 passed`，冒烟 `44 项通过，0 项失败`。**
任何时刻全量数低于 1484，说明新增用例没跑或被跳过。

---

## Task 1: v5 迁移（enabled 列 + 覆盖表）

**Files:**
- Modify: `iims_server/migrations.py`（在 `_M0004_HOST_CREDENTIAL` 之后追加，并加进 `MIGRATIONS`）
- Test: `tests/test_server_db.py`
- Test: `tests/test_server_projects_isolation.py`（`latest == 5`）

- [ ] **Step 1: 写失败测试 —— v4 带数据升 v5 不丢数据**

加进 `tests/test_server_db.py` 末尾（文件已有 `_migrated(tmp_path)` 与 `_insert_project(conn, slug)` 助手）：

```python
def test_migration_v4_to_v5_keeps_data_and_defaults_hosts_to_enabled(tmp_path):
    """v4 库升 v5：老主机行自动 `enabled=1`（= 升级前行为），指标与凭据一条不丢。

    ⚠️ `ALTER TABLE … ADD COLUMN` **只能加常量默认值**；用 `DEFAULT 1` 而不是 `DEFAULT 0`
    是刻意的：升级前没有"停用"概念，若默认 0，所有既有主机在升级瞬间集体变成"停用"，
    会静默停掉线上巡检。
    """
    conn = db.connect(tmp_path / "iims.db")
    assert db.migrate(conn, target=4) == 4
    _insert_project(conn, "p-0001")
    conn.execute(
        "INSERT INTO host_assets(scope, ip, type, environment, notes, updated_at)"
        " VALUES ('p-0001','10.0.0.1','应用服务器','腾讯云','备注','2026-09-17T10:00:00+08:00')"
    )
    conn.execute(
        "INSERT INTO host_metrics(scope, ip, metric, value, text_value, collected_at)"
        " VALUES ('p-0001','10.0.0.1','cpu_usage',1.5,NULL,'2026-09-17T10:00:00+08:00')"
    )
    conn.execute(
        "INSERT INTO host_credential(scope, username, password_enc, key_path_enc, updated_at)"
        " VALUES ('p-0001','root','v1.abc','','2026-09-17T10:00:00+08:00')"
    )

    assert db.migrate(conn) == 5

    row = conn.execute(
        "SELECT * FROM host_assets WHERE scope='p-0001' AND ip='10.0.0.1'"
    ).fetchone()
    assert row["enabled"] == 1
    assert (row["type"], row["notes"]) == ("应用服务器", "备注")   # 老数据没被改写
    assert conn.execute("SELECT COUNT(*) AS c FROM host_metrics").fetchone()["c"] == 1
    assert conn.execute(
        "SELECT password_enc FROM host_credential WHERE scope='p-0001'"
    ).fetchone()["password_enc"] == "v1.abc"
    # 幂等
    assert db.migrate(conn) == 5
    assert conn.execute("SELECT COUNT(*) AS c FROM schema_version").fetchone()["c"] == 5


def test_deleting_a_host_cascades_its_credential_override(tmp_path):
    """新表的复合外键真的会级联——删主机时覆盖行跟着走（不像 host_metrics 要靠 DAO 手删）。"""
    conn = _migrated(tmp_path)
    _insert_project(conn, "p-0001")
    conn.execute(
        "INSERT INTO host_assets(scope, ip, updated_at)"
        " VALUES ('p-0001','10.0.0.1','2026-09-17T10:00:00+08:00')"
    )
    conn.execute(
        "INSERT INTO host_credential_override(scope, ip, username, password_enc, key_path_enc,"
        " updated_at) VALUES ('p-0001','10.0.0.1','root','v1.x','','2026-09-17T10:00:00+08:00')"
    )

    conn.execute("DELETE FROM host_assets WHERE scope='p-0001' AND ip='10.0.0.1'")

    assert conn.execute(
        "SELECT COUNT(*) AS c FROM host_credential_override"
    ).fetchone()["c"] == 0


def test_credential_override_requires_an_existing_host(tmp_path):
    """覆盖不能挂在不存在的资产上（外键兜住，避免又一种孤儿行）。"""
    conn = _migrated(tmp_path)
    _insert_project(conn, "p-0001")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO host_credential_override(scope, ip, updated_at)"
            " VALUES ('p-0001','10.9.9.9','2026-09-17T10:00:00+08:00')"
        )
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_db.py -q -p no:randomly -k "v4_to_v5 or cascades_its_credential or override_requires"`
Expected: FAIL —— `assert db.migrate(conn) == 5` 得到 `4`；另两条报 `no such table: host_credential_override`

- [ ] **Step 3: 改 schema 形状测试的期望集合**

`tests/test_server_db.py` 里把 `test_schema_shape_is_exactly_expected_at_v4` **改名**为
`test_schema_shape_is_exactly_expected_at_v5`、docstring 补一句 v5，并改两处集合：

```python
    assert tables == {
        "user", "role", "membership", "session", "audit_log", "app_setting", "schema_version",
        "project", "http_target", "db_instance",
        "host_assets", "host_metrics", "host_credential", "host_credential_override",
    }
    assert indexes == {
        "idx_session_user", "idx_audit_at",
        "idx_http_target_project", "idx_db_instance_project",
        "idx_session_expires", "idx_membership_project",
        "idx_metrics_scope_ip_time",
    }
```

并在同一测试里加一条**列**断言（列集合比表集合更容易被漏掉）：

```python
    host_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(host_assets)")
    }
    assert host_columns == {
        "scope", "ip", "type", "environment", "notes", "updated_at", "enabled",
    }
```

- [ ] **Step 4: 写迁移**

`iims_server/migrations.py`：在 `_M0004_HOST_CREDENTIAL` 之后插入：

```python
# 0005：主机启用/停用 + 主机级 SSH 凭据覆盖（S5 后续）
#
# 说明：
# - `ALTER TABLE … ADD COLUMN` 只能加**常量默认值**的列。`DEFAULT 1` 是刻意的：升级前没有
#   "停用"概念，若默认 0，所有既有主机会在升级瞬间集体变"停用"，静默停掉线上巡检；
# - `host_credential_override` 是**新表**，所以能建复合外键指向 `host_assets(scope, ip)`：
#   删主机时覆盖行自动清掉。`host_metrics` 没这个待遇是因为它是 v3 老表（SQLite 事后补外键
#   要重建表），那边靠 DAO 显式删除——新表不该重复踩那个坑；
# - 稀疏语义：**有行 = 覆盖，无行 = 回退 `host_credential`（项目级默认）**；
# - 两个密文列的 AAD 由 DAO 按 `ip` 绑定（见 `dao/host_monitor.py` 的
#   `override_password_record_id`），所以跨主机的密文搬运会响亮地解密失败。
_M0005_HOST_ENABLED_AND_OVERRIDE = """
ALTER TABLE host_assets ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1;

CREATE TABLE IF NOT EXISTS host_credential_override (
  scope        TEXT NOT NULL,
  ip           TEXT NOT NULL,
  username     TEXT NOT NULL DEFAULT 'root',
  password_enc TEXT NOT NULL DEFAULT '',
  key_path_enc TEXT NOT NULL DEFAULT '',
  updated_at   TEXT NOT NULL,
  PRIMARY KEY (scope, ip),
  FOREIGN KEY (scope, ip) REFERENCES host_assets(scope, ip) ON DELETE CASCADE
);
"""
```

并把 `MIGRATIONS` 改成：

```python
MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "identity", _wrap(1, "identity", _M0001_IDENTITY)),
    Migration(2, "projects", _wrap(2, "projects", _M0002_PROJECTS)),
    Migration(3, "monitoring", _wrap(3, "monitoring", _M0003_MONITORING)),
    Migration(4, "host_credential", _wrap(4, "host_credential", _M0004_HOST_CREDENTIAL)),
    Migration(
        5,
        "host_enabled_and_override",
        _wrap(5, "host_enabled_and_override", _M0005_HOST_ENABLED_AND_OVERRIDE),
    ),
)
```

- [ ] **Step 5: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_db.py -q -p no:randomly`
Expected: PASS

- [ ] **Step 6: 修 `SCHEMA_VERSION` 的钉死点**

`tests/test_server_projects_isolation.py::test_migration_v1_to_v2_and_downgrade_protection`
里 `assert latest == 4` 改成 `5`，并把表集合断言补上 `host_credential_override`：

```python
    latest = db.SCHEMA_VERSION
    assert latest == 5  # v3/v4 = 主机监控与凭据，v5 = 主机启停 + 凭据覆盖
    assert {
        "project", "http_target", "db_instance",
        "host_assets", "host_metrics", "host_credential", "host_credential_override",
    } & _table_names(conn) == set()
```

（同测试下半段的 `<=` 断言也同样补上 `host_credential_override`。）

Run: `.venv311/bin/python -m pytest tests/test_server_projects_isolation.py -q -p no:randomly`
Expected: PASS

- [ ] **Step 7: 提交（条件步骤——见顶部提交政策）**

```bash
git add iims_server/migrations.py tests/test_server_db.py tests/test_server_projects_isolation.py
git commit -m "S5+: v5 迁移——主机 enabled 列与主机级 SSH 凭据覆盖表"
```

未获授权时改为：`.venv311/bin/python -m pytest tests/test_server_db.py tests/test_server_projects_isolation.py -q -p no:randomly`（应全绿）

---

## Task 2: DAO —— `enabled` 读取、过滤与批量启停

**Files:**
- Modify: `iims_server/dao/host_monitor.py`（`AssetInfo` / `list_assets` / 新增 `set_enabled_many` / `__all__`）
- Test: `tests/test_server_host_monitor_dao.py`

- [ ] **Step 1: 写失败测试**

加进 `tests/test_server_host_monitor_dao.py`（该文件已有 `_IP`、`_OTHER_IP`、`_assets()`、`_asset_row()` 助手）：

```python
# ---------- enabled：默认值、过滤、批量启停 ----------

def test_new_asset_is_enabled_by_default(server_conn, server_project):
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )

    assert host_dao.get_asset(all_scope(), server_conn, server_project.slug, _IP).enabled is True
    assert _asset_row(server_conn, server_project.slug, _IP)["enabled"] == 1


def test_set_enabled_many_toggles_and_returns_hits(server_conn, server_project):
    for ip in (_IP, _OTHER_IP):
        host_dao.upsert_asset(
            all_scope(), server_conn, server_project.slug, ip, "应用服务器", "腾讯云", "",
            now=_NOW,
        )

    assert host_dao.set_enabled_many(
        all_scope(), server_conn, server_project.slug, [_IP, _OTHER_IP], enabled=False
    ) == 2
    assert [a.enabled for a in host_dao.list_assets(all_scope(), server_conn, server_project.slug)] == [
        False, False,
    ]

    assert host_dao.set_enabled_many(
        all_scope(), server_conn, server_project.slug, [_IP], enabled=True
    ) == 1
    assert [a.enabled for a in host_dao.list_assets(all_scope(), server_conn, server_project.slug)] == [
        True, False,
    ]


def test_set_enabled_many_with_empty_list_returns_zero(server_conn, server_project):
    """空列表必须短路：``IN ()`` 在 SQLite 里是语法错误。"""
    assert host_dao.set_enabled_many(
        all_scope(), server_conn, server_project.slug, [], enabled=False
    ) == 0


def test_set_enabled_many_ignores_other_projects_and_unknown_ips(server_conn, server_project):
    """跨项目 / 不存在的 ip：既不命中也不报错（``WHERE scope=?`` 兜住），零副作用。"""
    other = projects_dao.create(all_scope(), server_conn, name="另一个项目")
    host_dao.upsert_asset(
        all_scope(), server_conn, other.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )

    hits = host_dao.set_enabled_many(
        all_scope(), server_conn, server_project.slug, [_IP, "10.9.9.9"], enabled=False
    )

    assert hits == 0
    assert host_dao.get_asset(all_scope(), other.slug, _IP).enabled is True


def test_list_assets_only_enabled_filters(server_conn, server_project):
    for ip in (_IP, _OTHER_IP):
        host_dao.upsert_asset(
            all_scope(), server_conn, server_project.slug, ip, "应用服务器", "腾讯云", "",
            now=_NOW,
        )
    host_dao.set_enabled_many(
        all_scope(), server_conn, server_project.slug, [_OTHER_IP], enabled=False
    )

    assert [a.ip for a in host_dao.list_assets(
        all_scope(), server_conn, server_project.slug
    )] == [_IP, _OTHER_IP]
    assert [a.ip for a in host_dao.list_assets(
        all_scope(), server_conn, server_project.slug, only_enabled=True
    )] == [_IP]


def test_upsert_asset_does_not_reenable_a_disabled_host(server_conn, server_project):
    """编辑元数据（类型/环境/备注）不该把一台刻意停用的主机重新启用。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    host_dao.set_enabled_many(
        all_scope(), server_conn, server_project.slug, [_IP], enabled=False
    )

    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "数据库服务器", "阿里云", "改过了",
        now=_LATER,
    )

    asset = host_dao.get_asset(all_scope(), server_conn, server_project.slug, _IP)
    assert (asset.type, asset.enabled) == ("数据库服务器", False)


def test_import_assets_does_not_reenable_a_disabled_host(server_conn, server_project):
    """CSV 导入是"更新清单里的元数据"，不是"把清单里出现过的机器全部启用"。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    host_dao.set_enabled_many(
        all_scope(), server_conn, server_project.slug, [_IP], enabled=False
    )

    host_dao.import_assets(
        all_scope(), server_conn, server_project.slug, [(_IP, "数据库服务器", "阿里云", "")],
        now=_LATER,
    )

    asset = host_dao.get_asset(all_scope(), server_conn, server_project.slug, _IP)
    assert (asset.type, asset.enabled) == ("数据库服务器", False)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_host_monitor_dao.py -q -p no:randomly -k "enabled"`
Expected: FAIL —— `AttributeError: 'AssetInfo' object has no attribute 'enabled'` / `AttributeError: module ... has no attribute 'set_enabled_many'`

- [ ] **Step 3: 实现**

`iims_server/dao/host_monitor.py`：

(a) `__all__` 里加 `"set_enabled_many"`（放在 `"import_assets"` 之后）。

(b) `AssetInfo` 加 `enabled` 槽位：

```python
class AssetInfo:
    """主机资产信息。"""

    __slots__ = ("ip", "type", "environment", "notes", "updated_at", "enabled")

    def __init__(
        self,
        ip: str,
        type: str,  # noqa: A002
        environment: str,
        notes: str,
        updated_at: str,
        enabled: bool = True,
    ) -> None:
        self.ip = ip
        self.type = type
        self.environment = environment
        self.notes = notes
        self.updated_at = updated_at
        self.enabled = enabled

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "AssetInfo":
        return cls(
            ip=row["ip"],
            type=row["type"],
            environment=row["environment"],
            notes=row["notes"] or "",
            updated_at=row["updated_at"],
            # 列是 INTEGER 0/1；读模型一律给 bool（页面直接判真假）
            enabled=bool(row["enabled"]),
        )
```

（`enabled: bool = True` 给默认值是刻意的：`upsert_asset` 返回的那一行是从库里读回来的，
永远带 `enabled`；但别的调用点若手工构造 `AssetInfo` 不会立刻炸。）

(c) `list_assets` 加过滤：

```python
def list_assets(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    only_enabled: bool = False,
) -> list[AssetInfo]:
    """项目的全部主机资产，**`ORDER BY ip`**。

    ``only_enabled=True`` 只返回启用主机——报告与采集用这个口径（停用 = 不纳入巡检范围）；
    列表页用默认（含停用），否则用户没法把一台停用的机器改回启用。
    """
    scope.require(project_id)
    sql = "SELECT * FROM host_assets WHERE scope = ?"
    if only_enabled:
        sql += " AND enabled = 1"
    rows = conn.execute(sql + " ORDER BY ip", (project_id,)).fetchall()
    return [AssetInfo.from_row(row) for row in rows]
```

(d) 在 `import_assets` 之后新增（"资产表操作"段落里）：

```python
def set_enabled_many(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ips: Sequence[str],
    *,
    enabled: bool,
    now: datetime | None = None,
) -> int:
    """批量启用/停用主机，返回命中的行数。

    空列表返回 0（``IN ()`` 是 SQLite 的语法错误，必须短路）。跨项目或不存在的 ip
    既不命中也不报错——``WHERE scope = ?`` 兜住，与 `instances.set_enabled_many` 同语义。
    """
    scope.require(project_id)
    if not ips:
        return 0
    placeholders = ",".join("?" * len(ips))
    with db.transaction(conn):
        cursor = conn.execute(
            f"UPDATE host_assets SET enabled = ?, updated_at = ?"
            f" WHERE scope = ? AND ip IN ({placeholders})",
            (int(bool(enabled)), _ts(now), project_id, *ips),
        )
    return cursor.rowcount
```

`upsert_asset` 与 `import_assets` 的 `ON CONFLICT … DO UPDATE SET` **保持原样**（不允许出现
`enabled = excluded.enabled`）——这正是上面两条用例钉住的不变量。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_host_monitor_dao.py -q -p no:randomly`
Expected: PASS（含既有的 30 条 + 新增 7 条）

- [ ] **Step 5: 确认没有踩到 scope 守卫**

Run: `.venv311/bin/python -m pytest tests/test_server_memberships.py -q -p no:randomly`
Expected: PASS（`set_enabled_many` 的 `scope` 是第一个位置参数且无默认值）

- [ ] **Step 6: 提交（条件步骤）**

```bash
git add iims_server/dao/host_monitor.py tests/test_server_host_monitor_dao.py
git commit -m "S5+: DAO 支持主机启停（enabled 列 + set_enabled_many + only_enabled 过滤）"
```

---

## Task 3: DAO —— 主机级覆盖 CRUD 与两级回退解析

**Files:**
- Modify: `iims_server/dao/host_monitor.py`
- Test: `tests/test_server_host_monitor_dao.py`

- [ ] **Step 1: 写失败测试**

```python
# ---------- 主机级凭据覆盖：AAD 绑定与两级回退 ----------

def _save_override(conn, slug, key, ip, *, password="OverrideP@ss", key_path=None, now=_NOW):
    return host_dao.upsert_credential_override(
        all_scope(), conn, slug, ip, master_key=key, now=now,
        username="ops", password=password, key_path=key_path,
    )


def _save_project_credential(conn, slug, key, *, password="ProjectP@ss"):
    return host_dao.upsert_credential(
        all_scope(), conn, slug, master_key=key, now=_NOW,
        username="root", password=password, key_path=None,
    )


@pytest.fixture
def key():
    from iims.core import secrets as core_secrets
    return core_secrets.generate_key()


def test_override_record_ids_are_bound_to_the_host():
    """AAD 的 record_id 必须随 ip 变，否则跨主机的密文搬运会静默成功。"""
    assert host_dao.override_password_record_id("10.0.0.1") == "10.0.0.1"
    assert host_dao.override_key_record_id("10.0.0.1") == "10.0.0.1#key"
    assert host_dao.override_password_record_id("10.0.0.1") != (
        host_dao.override_password_record_id("10.0.0.2")
    )
    # 两个字段之间也不同（互换要响亮失败）
    assert host_dao.override_password_record_id("10.0.0.1") != (
        host_dao.override_key_record_id("10.0.0.1")
    )
    # 与项目级哨兵串不撞：合法 IPv4 只含数字与点，结构上不可能等于它们
    assert host_dao.override_password_record_id("10.0.0.1") != host_dao.HOST_CREDENTIAL_RECORD_ID
    assert host_dao.override_key_record_id("10.0.0.1") != host_dao.HOST_KEY_RECORD_ID


def test_resolve_credential_falls_back_to_project_default(server_conn, server_project, key):
    _save_project_credential(server_conn, server_project.slug, key)
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )

    resolved = host_dao.resolve_credential(all_scope(), server_conn, server_project.slug, _IP)

    assert resolved.source == "project"
    assert resolved.credential.username == "root"


def test_resolve_credential_prefers_the_override(server_conn, server_project, key):
    _save_project_credential(server_conn, server_project.slug, key)
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    _save_override(server_conn, server_project.slug, key, _IP)

    resolved = host_dao.resolve_credential(all_scope(), server_conn, server_project.slug, _IP)

    assert resolved.source == "override"
    assert resolved.credential.username == "ops"


def test_resolve_credential_reports_none_when_nothing_is_configured(server_conn, server_project):
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )

    resolved = host_dao.resolve_credential(all_scope(), server_conn, server_project.slug, _IP)

    assert (resolved.source, resolved.credential) == ("none", None)


def test_resolve_credential_treats_empty_override_as_not_configured(
    server_conn, server_project, key
):
    """覆盖行存在但两个秘密列都是空串 ⇒ 视为"没配"，回退项目默认（`""` = 没有秘密）。"""
    _save_project_credential(server_conn, server_project.slug, key)
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key, now=_NOW,
        username="ops", password="", key_path="",
    )

    resolved = host_dao.resolve_credential(all_scope(), server_conn, server_project.slug, _IP)

    assert resolved.source == "project"


def test_list_override_ips_returns_only_hosts_with_overrides(server_conn, server_project, key):
    for ip in (_IP, _OTHER_IP):
        host_dao.upsert_asset(
            all_scope(), server_conn, server_project.slug, ip, "应用服务器", "腾讯云", "",
            now=_NOW,
        )
    _save_override(server_conn, server_project.slug, key, _IP)

    assert host_dao.list_override_ips(
        all_scope(), server_conn, server_project.slug
    ) == frozenset({_IP})


def test_override_three_state_semantics(server_conn, server_project, key):
    """与项目级 `upsert_credential` 完全同构：None=不改 / ""=清空 / 有值=写入。"""
    from iims_server import secretstore

    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    first = _save_override(server_conn, server_project.slug, key, _IP, password="P@ss1")
    assert secretstore.decrypt_or_reason(
        first.password_enc, key,
        record_id=host_dao.override_password_record_id(_IP), project_id=server_project.slug,
    ) == (True, "P@ss1")

    # None = 不修改
    kept = host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key, now=_LATER,
        username="ops", password=None, key_path=None,
    )
    assert kept.password_enc == first.password_enc
    # "" = 显式清空
    cleared = host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key, now=_LATER,
        username="ops", password="", key_path=None,
    )
    assert cleared.password_enc == ""


def test_override_ciphertext_cannot_be_moved_to_another_host(server_conn, server_project, key):
    """把 A 机的密码密文搬到 B 机的覆盖行：**必须解不开**（AAD 绑了 ip）。"""
    from iims_server import secretstore

    for ip in (_IP, _OTHER_IP):
        host_dao.upsert_asset(
            all_scope(), server_conn, server_project.slug, ip, "应用服务器", "腾讯云", "",
            now=_NOW,
        )
    _save_override(server_conn, server_project.slug, key, _IP, password="HostA-P@ss")
    _save_override(server_conn, server_project.slug, key, _OTHER_IP, password="HostB-P@ss")

    server_conn.execute(
        "UPDATE host_credential_override SET password_enc ="
        " (SELECT password_enc FROM host_credential_override WHERE ip = ?)"
        " WHERE scope = ? AND ip = ?",
        (_IP, server_project.slug, _OTHER_IP),
    )
    moved = host_dao.get_credential_override(
        all_scope(), server_conn, server_project.slug, _OTHER_IP
    )

    ok, _reason = secretstore.decrypt_or_reason(
        moved.password_enc, key,
        record_id=host_dao.override_password_record_id(_OTHER_IP), project_id=server_project.slug,
    )
    assert ok is False


def test_override_and_project_ciphertext_cannot_be_swapped(server_conn, server_project, key):
    """覆盖行的密文塞进项目级列（或反过来）也必须解不开。"""
    from iims_server import secretstore

    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    project_cred = _save_project_credential(server_conn, server_project.slug, key)
    override = _save_override(server_conn, server_project.slug, key, _IP)

    # 覆盖的密文放到项目级列 → 用项目级的 AAD 解不开
    ok, _ = secretstore.decrypt_or_reason(
        override.password_enc, key,
        record_id=host_dao.HOST_CREDENTIAL_RECORD_ID, project_id=server_project.slug,
    )
    assert ok is False
    # 项目级的密文放到覆盖行 → 用覆盖的 AAD 解不开
    ok, _ = secretstore.decrypt_or_reason(
        project_cred.password_enc, key,
        record_id=host_dao.override_password_record_id(_IP), project_id=server_project.slug,
    )
    assert ok is False


def test_override_requires_an_existing_host(server_conn, server_project, key):
    with pytest.raises(PermissionError):
        _save_override(server_conn, server_project.slug, key, "10.9.9.9")


def test_override_rejects_out_of_scope_project(server_conn, server_project, key):
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )

    with pytest.raises(PermissionError):
        host_dao.upsert_credential_override(
            for_projects([]), server_conn, server_project.slug, _IP, master_key=key,
            now=_NOW, username="ops", password="x", key_path=None,
        )
    with pytest.raises(PermissionError):
        host_dao.resolve_credential(for_projects([]), server_conn, server_project.slug, _IP)
    with pytest.raises(PermissionError):
        host_dao.list_override_ips(for_projects([]), server_conn, server_project.slug)


def test_delete_override_reports_whether_it_hit(server_conn, server_project, key):
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    assert host_dao.delete_credential_override(
        all_scope(), server_conn, server_project.slug, _IP
    ) is False

    _save_override(server_conn, server_project.slug, key, _IP)
    assert host_dao.delete_credential_override(
        all_scope(), server_conn, server_project.slug, _IP
    ) is True
    assert host_dao.get_credential_override(
        all_scope(), server_conn, server_project.slug, _IP
    ) is None


def test_missing_key_refuses_to_write_a_non_empty_override(server_conn, server_project):
    """密钥不可读 + 要写非空秘密 ⇒ 抛错且零副作用（绝不写空串冒充"没设置"）。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )

    with pytest.raises(SecretKeyUnavailableError):
        host_dao.upsert_credential_override(
            all_scope(), server_conn, server_project.slug, _IP, master_key=None,
            now=_NOW, username="ops", password="P@ss", key_path=None,
        )
    assert host_dao.get_credential_override(
        all_scope(), server_conn, server_project.slug, _IP
    ) is None
```

`tests/test_server_host_monitor_dao.py` 顶部补两个 import：

```python
from iims_server import secretstore
from iims_server.dao.projects import SecretKeyUnavailableError
```

> ⚠️ 最后那条用例里 `master_key=None` 会让 DAO 去读真实的密钥文件；`secret_key_file()` 由
> `tests/conftest.py` 的 autouse 夹具指向临时目录，那里**没有**密钥文件，所以 `load_master_key()`
> 返回 `None` → 正好是"密钥不可读"。这与 `test_server_host_credential.py` 的既有用例同一机理。

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_host_monitor_dao.py -q -p no:randomly -k "override or resolve or record_ids"`
Expected: FAIL —— `AttributeError: module 'iims_server.dao.host_monitor' has no attribute 'override_password_record_id'` 等

- [ ] **Step 3: 实现**

`iims_server/dao/host_monitor.py`：

(a) `__all__` 追加：`"resolve_credential"`、`"ResolvedCredential"`、`"list_override_ips"`、
`"get_credential_override"`、`"upsert_credential_override"`、`"delete_credential_override"`、
`"override_password_record_id"`、`"override_key_record_id"`。

(b) 常量区（`DEFAULT_CREDENTIAL_USERNAME` 之后）加两个函数与说明：

```python
def override_password_record_id(ip: str) -> str:
    """主机级覆盖的密码密文 AAD 记录标识 = **ip 本身**。

    为什么不复用项目级的 `HOST_CREDENTIAL_RECORD_ID`：那样把 A 机的密码密文复制到 B 机的
    覆盖行里**仍然解得开**，症状是"某台机器忽然用了别人的密码"→ 认证失败，而没人会想到
    是密文被搬运过。绑上 ip 之后这种搬运会响亮地解密失败。

    为什么不会撞上项目级哨兵串：`ip` 经 `ipaddress.IPv4Address` 校验（写入口与 CSV 导入
    共用同一条判定），只可能含数字与点，结构上不可能等于 `"host_credential"`。
    """
    return ip


def override_key_record_id(ip: str) -> str:
    """主机级覆盖的私钥路径密文 AAD 记录标识（`"{ip}#key"`）。

    与密码的**刻意不同**：两个字段的密文一旦被互换，AAD 对不上会响亮失败，而不是
    "密码框里显示了一条路径"。`#` 不可能出现在合法 IPv4 里，所以也不会与某个 ip 的
    密码记录标识相同。
    """
    return f"{ip}#key"
```

(c) 数据类（放在 `HostCredential` 之后）：

```python
@dataclass(frozen=True)
class ResolvedCredential:
    """一台主机**实际生效**的凭据（密文形态）与它的来源。

    ``source``：``"override"`` = 用了主机级覆盖；``"project"`` = 回退到项目级默认；
    ``"none"`` = 两处都没配（``credential is None``）。
    **只持有密文**——解密是 `host_collect` 的事（与 `dao/instances.py` 同一条边界）。
    """

    credential: HostCredential | None
    source: str
```

(d) 在 `delete_credential` 之后新增"主机级覆盖"段落：

```python
# ---------- 主机级凭据覆盖（稀疏：有行 = 覆盖，无行 = 回退项目级默认）----------


def list_override_ips(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> frozenset[str]:
    """有覆盖的主机 ip 集合。**一条查询**，供列表页打"本机凭据"标记用（避免逐台查一遍）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT ip FROM host_credential_override WHERE scope = ?", (project_id,)
    ).fetchall()
    return frozenset(row["ip"] for row in rows)


def get_credential_override(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> HostCredential | None:
    """取一台主机的主机级覆盖（密文形态）；没配过返回 ``None``。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM host_credential_override WHERE scope = ? AND ip = ?", (project_id, ip)
    ).fetchone()
    return HostCredential.from_row(row) if row is not None else None


def upsert_credential_override(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    *,
    username: str,
    password: str | None,
    key_path: str | None,
    master_key: bytes | None = None,
    now: datetime | None = None,
) -> HostCredential:
    """新增或更新主机级覆盖；返回写入后的密文行。

    三态语义与 :func:`upsert_credential` **完全同构**：

    - ``None`` = **不修改**，保留库里现有密文（表单留空）；
    - ``""`` = **显式清空**该字段（"清除"复选框）；
    - 其它 = 加密后落库。

    要写非空密文而密钥不可读时抛 `SecretKeyUnavailableError`——**绝不**退化成写空串。
    主机必须已登记（否则 `_require_project` 之外还要撞外键，这里先给出可操作的中文错误）。
    """
    scope.require(project_id)
    ts = _ts(now)

    existing = conn.execute(
        "SELECT * FROM host_credential_override WHERE scope = ? AND ip = ?", (project_id, ip)
    ).fetchone()
    current_password = existing["password_enc"] if existing is not None else ""
    current_key_path = existing["key_path_enc"] if existing is not None else ""

    key: bytes | None = None
    if password not in (None, "") or key_path not in (None, ""):
        key = secretstore.load_master_key() if master_key is None else master_key
        if key is None:
            raise SecretKeyUnavailableError(
                "密钥不可读，无法加密该主机的 SSH 凭据（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"
            )

    def _resolve(value: str | None, current: str, record_id: str) -> str:
        if value is None:
            return current
        if value == "":
            return ""
        return secretstore.encrypt_secret(
            value, key, record_id=record_id, project_id=project_id
        )

    new_password = _resolve(
        password, current_password, override_password_record_id(ip)
    )
    new_key_path = _resolve(key_path, current_key_path, override_key_record_id(ip))

    try:
        with db.transaction(conn):
            _require_project(conn, project_id)
            # 主机必须已登记：否则撞外键时的报错不可操作，先自己抛中文错
            if conn.execute(
                "SELECT 1 FROM host_assets WHERE scope = ? AND ip = ?", (project_id, ip)
            ).fetchone() is None:
                raise PermissionError(f"主机不存在：{ip}")
            if existing is None:
                conn.execute(
                    "INSERT INTO host_credential_override"
                    " (scope, ip, username, password_enc, key_path_enc, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (project_id, ip, username, new_password, new_key_path, ts),
                )
            else:
                conn.execute(
                    "UPDATE host_credential_override SET username=?, password_enc=?,"
                    " key_path_enc=?, updated_at=? WHERE scope=? AND ip=?",
                    (username, new_password, new_key_path, ts, project_id, ip),
                )
            row = conn.execute(
                "SELECT * FROM host_credential_override WHERE scope = ? AND ip = ?",
                (project_id, ip),
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        if "FOREIGN KEY" in str(exc):
            raise PermissionError(f"主机不存在：{ip}") from exc
        raise

    return HostCredential.from_row(row)


def delete_credential_override(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> bool:
    """删除主机级覆盖（= 回退项目级默认）；未命中返回 ``False``（越权仍 `PermissionError`）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM host_credential_override WHERE scope = ? AND ip = ?", (project_id, ip)
        )
    return cursor.rowcount > 0


def resolve_credential(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> ResolvedCredential:
    """解析一台主机**实际生效**的凭据（密文形态）与来源。

    回退规则只有这一处实现（才好单测）：主机级覆盖**非空**就用它，否则回退项目级默认，
    两处都没有 → ``("none", None)``。

    "非空"指两个秘密列里至少有一个非空串：覆盖行存在但两个字段都被清空，等于没配
    （`""` 在 `secretstore` 的语义就是"没有这个秘密"）。
    """
    scope.require(project_id)
    override = get_credential_override(scope, conn, project_id, ip)
    if override is not None and (override.password_enc or override.key_path_enc):
        return ResolvedCredential(credential=override, source="override")
    project_level = get_credential(scope, conn, project_id)
    if project_level is not None and (
        project_level.password_enc or project_level.key_path_enc
    ):
        return ResolvedCredential(credential=project_level, source="project")
    return ResolvedCredential(credential=None, source="none")
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_host_monitor_dao.py -q -p no:randomly`
Expected: PASS

- [ ] **Step 5: 提交（条件步骤）**

```bash
git add iims_server/dao/host_monitor.py tests/test_server_host_monitor_dao.py
git commit -m "S5+: DAO 支持主机级凭据覆盖（按 ip 绑定 AAD + 两级回退解析）"
```

> ⚠️ 实施期修正（评审发现）：`upsert_credential` / `upsert_credential_override` 读"现有行"必须在
> `db.transaction` **之内**（BEGIN IMMEDIATE 之后），否则并发下有三个后果：并发首写撞 PK 报 500、
> 并发删除导致 `from_row(None)` 报 500、以及**静默复活刚被清空的密码**。密钥读取则刻意留在事务外
> （文件 I/O 不占写锁）。`list_override_ips` 也必须与 `resolve_credential` 用同一个"是否算覆盖"
> 的定义（两个密文列至少一个非空）。

---

## Task 4: 采集层 —— `CollectCredentials` 下移 + 按台取凭据

**Files:**
- Modify: `iims_server/collector/ssh_collector.py`（新增 `CollectCredentials`；改 `collect_all_hosts`）
- Modify: `iims_server/collector/__init__.py`（导出它）
- Modify: `tests/test_server_ssh_collector.py`（4 条 `collect_all_hosts` 用例）

- [ ] **Step 1: 写失败测试**

把 `tests/test_server_ssh_collector.py` 里 4 条 `collect_all_hosts` 用例改成传凭据映射，
并新增两条。文件顶部 import 补 `CollectCredentials`：

```python
from iims_server.collector.ssh_collector import CollectCredentials
```

```python
def _creds_for(*ips: str, username: str = "root") -> dict[str, CollectCredentials]:
    return {
        ip: CollectCredentials(username=username, password="pw", key_path=None) for ip in ips
    }


def test_collect_all_hosts_covers_every_host(monkeypatch):
    """每台主机都要在结果里（旧实现会静默丢掉抛异常的那台）。"""
    client = _FakeSSHClient(_default_responses())
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))
    hosts = _hosts("10.0.0.1", "10.0.0.2", "10.0.0.3")

    results = sc.collect_all_hosts(hosts, _creds_for("10.0.0.1", "10.0.0.2", "10.0.0.3"))

    assert set(results) == {h.ip for h in hosts}


def test_collect_all_hosts_reports_hosts_that_raise(monkeypatch):
    """某台主机在采集期抛异常：它必须带着 13 条 error 结果出现在报表里。"""
    def _boom(host, *args, **kwargs):
        if host.ip == "10.0.0.2":
            raise RuntimeError("线程里炸了")
        return [sc.MetricResult(ip=host.ip, metric=m, value=1.0) for m in EXPECTED_METRICS]

    monkeypatch.setattr(sc, "collect_host_metrics", _boom)

    results = sc.collect_all_hosts(_hosts("10.0.0.1", "10.0.0.2"), _creds_for("10.0.0.1", "10.0.0.2"))

    assert len(results["10.0.0.2"]) == 13
    assert all("线程里炸了" in (r.error or "") for r in results["10.0.0.2"])
    assert all(r.error is None for r in results["10.0.0.1"])


def test_collect_all_hosts_respects_time_budget(monkeypatch):
    """预算用尽后**不再派发**，未采集的主机以明确原因上报（而不是静默缺失）。"""
    called: list[str] = []

    def _slow(host, *args, **kwargs):
        called.append(host.ip)
        return [sc.MetricResult(ip=host.ip, metric=m, value=1.0) for m in EXPECTED_METRICS]

    monkeypatch.setattr(sc, "collect_host_metrics", _slow)

    results = sc.collect_all_hosts(
        _hosts("10.0.0.1", "10.0.0.2"), _creds_for("10.0.0.1", "10.0.0.2"), budget_seconds=0
    )

    assert called == [], "预算为 0 时不该派发任何主机"
    assert set(results) == {"10.0.0.1", "10.0.0.2"}
    assert all("时间预算" in (r.error or "") for r in results["10.0.0.1"])
    assert len(results["10.0.0.1"]) == 13


def test_collect_all_hosts_returns_empty_for_no_hosts():
    assert sc.collect_all_hosts([], {}) == {}


def test_collect_all_hosts_uses_each_hosts_own_credentials(monkeypatch):
    """每台主机用**各自**的凭据（旧签名是"一套凭据给所有主机"）。"""
    clients: dict[str, list[_FakeSSHClient]] = {}

    def _open_for(ip: str):
        client = _FakeSSHClient(_default_responses())
        clients[ip] = client
        return client

    # 用 connect_kwargs 把 ip 记下来：_open_ssh_client 不带参数，所以按调用顺序分配
    opened: list[_FakeSSHClient] = []

    def _open():
        client = _FakeSSHClient(_default_responses())
        opened.append(client)
        return client

    monkeypatch.setattr(sc, "_open_ssh_client", _open)

    creds = {
        "10.0.0.1": CollectCredentials(username="alice", password="pw-a", key_path=None),
        "10.0.0.2": CollectCredentials(username="bob", password="pw-b", key_path=None),
    }
    sc.collect_all_hosts(_hosts("10.0.0.1", "10.0.0.2"), creds, max_workers=1)

    seen = {client.connect_kwargs["username"] for client in opened}
    assert seen == {"alice", "bob"}, f"每台主机该用各自的用户名，实际只见到 {seen}"


def test_collect_all_hosts_fails_hosts_without_credentials(monkeypatch):
    """映射里缺凭据的主机单独失败，**不影响**其它主机，也不去连它。"""
    client = _FakeSSHClient(_default_responses())
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = sc.collect_all_hosts(_hosts("10.0.0.1", "10.0.0.2"), _creds_for("10.0.0.1"))

    assert all(r.error is None for r in results["10.0.0.1"])
    assert len(results["10.0.0.2"]) == 13
    assert all("凭据" in (r.error or "") for r in results["10.0.0.2"])
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_ssh_collector.py -q -p no:randomly`
Expected: FAIL —— `ImportError: cannot import name 'CollectCredentials'`；其余用例 `TypeError: collect_all_hosts() got an unexpected keyword argument 'username'`

- [ ] **Step 3: 实现**

`iims_server/collector/ssh_collector.py`：

(a) `__all__` 加 `"CollectCredentials"`。

(b) 在 `HostInfo` 定义之后加：

```python
@dataclass(frozen=True)
class CollectCredentials:
    """一次采集要用的 SSH 凭据（**明文**，只在本次调用内存在）。

    两个秘密字段最多只有一个非 ``None``：配了私钥路径就用密钥登录（``password`` 置 ``None``），
    否则用密码。刻意不做"两个都传"——paramiko 会把 ``password`` 当成私钥的口令，
    症状是"密钥和密码都对却认证失败"。

    **刻意不放进 `HostInfo`**：那是个带默认 ``repr`` 的 dataclass，把口令塞进去意味着某天
    有人 ``logger.info(host)`` 就把明文打进日志。凭据单独走映射。
    """

    username: str
    password: str | None
    key_path: str | None
```

(c) `collect_all_hosts` 换成按台取凭据（保留其余逻辑与预算机制不变）：

```python
def collect_all_hosts(
    hosts: list[HostInfo],
    credentials_by_ip: Mapping[str, CollectCredentials],
    *,
    connect_timeout: int = COLLECT_CONNECT_TIMEOUT,
    command_timeout: int = COLLECT_COMMAND_TIMEOUT,
    budget_seconds: float = COLLECT_BUDGET_SECONDS,
    max_workers: int = COLLECT_MAX_WORKERS,
) -> dict[str, list[MetricResult]]:
    """批量并发采集；**每台主机都会出现在返回值里**。

    三条硬约定（都由 ``tests/test_server_ssh_collector.py`` 钉住）：

    1. 每台主机用**它自己**的凭据（``credentials_by_ip``）——同一个项目下不同机器可能用
       不同账号，甚至一部分用密码、一部分用私钥；
    2. 某台主机的采集**抛异常**时，它仍然带着 13 条 error 结果进结果表——旧实现只
       ``logger.error`` 就把它丢了，于是"采集了 60 台、只回来 58 台"没人知道；
    3. ``budget_seconds`` 用尽后**不再派发**新主机，未采集的以"超出本轮时间预算"上报。
       同步 HTTP 请求里跑采集必须有这个上限，否则 60 台不可达的主机会把请求挂到超时。

    Args:
        hosts: 主机列表。
        credentials_by_ip: ``{ip: CollectCredentials}``。**缺某台主机** → 那台以明确原因失败，
            不影响其它主机（失败隔离与"某台连不上"同一条原则）。
        connect_timeout / command_timeout: 见 :func:`collect_host_metrics`。
        budget_seconds: 本轮总时间预算（秒）；``<= 0`` 表示不派发任何主机。
        max_workers: 并发连接数。

    Returns:
        ``{ip: [MetricResult, ...]}``，键集合恒等于 ``{h.ip for h in hosts}``。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    results: dict[str, list[MetricResult]] = {}
    if not hosts:
        return results

    started = time.monotonic()

    def _collect_one(host: HostInfo) -> tuple[str, list[MetricResult]]:
        credentials = credentials_by_ip.get(host.ip)
        if credentials is None:
            return host.ip, _failed_results(
                host.ip, "未找到该主机的 SSH 凭据（主机级覆盖与项目级默认都没有）"
            )
        return host.ip, collect_host_metrics(
            host,
            username=credentials.username,
            password=credentials.password,
            key_filename=credentials.key_path,
            connect_timeout=connect_timeout,
            command_timeout=command_timeout,
        )

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        pending: dict[Any, str] = {}
        for host in hosts:
            if time.monotonic() - started >= budget_seconds:
                results[host.ip] = _failed_results(
                    host.ip, "未采集: 超出本轮时间预算，请分批重试"
                )
                continue
            pending[executor.submit(_collect_one, host)] = host.ip

        for future in as_completed(pending):
            ip = pending[future]
            try:
                _, metrics = future.result()
            except Exception as exc:  # noqa: BLE001 —— 抛异常的主机也必须上报
                logger.error("主机 %s 采集异常: %s", ip, exc)
                results[ip] = _failed_results(ip, f"采集异常: {exc}")
                continue
            results[ip] = metrics
            logger.info("主机 %s 采集完成，%d 个指标", ip, len(metrics))

    return results
```

并给 `typing` import 加 `Mapping`（文件顶部 `from typing import Any, Callable` 改成
`from typing import Any, Callable, Mapping`）。

`iims_server/collector/__init__.py`：import 与 `__all__` 各加 `CollectCredentials`。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_ssh_collector.py -q -p no:randomly`
Expected: PASS（既有的 21 条改过后 + 新增 2 条）

- [ ] **Step 5: 提交（条件步骤）**

```bash
git add iims_server/collector/ssh_collector.py iims_server/collector/__init__.py tests/test_server_ssh_collector.py
git commit -m "S5+: 采集层按主机取凭据（CollectCredentials 下移到 collector）"
```

---

## Task 5: 编排层 —— 按台解析凭据 + 停用拦截

**Files:**
- Modify: `iims_server/host_collect.py`
- Test: `tests/test_server_host_collect.py`

- [ ] **Step 1: 写失败测试**

`tests/test_server_host_collect.py` 里所有 `load_credentials(...)` 调用加一个 `_IP` 位置参数；
所有 `collect_hosts(...)` 的假采集器改成新签名。改动点：

```python
# _fake_collector 改成记录"每台主机拿到的凭据"
def _fake_collector(mapping, calls=None):
    def _collect(hosts, credentials_by_ip, **kwargs):
        if calls is not None:
            calls.append((hosts, credentials_by_ip, kwargs))
        return {host.ip: mapping.get(host.ip, _results(host.ip)) for host in hosts}
    return _collect
```

并新增：

```python
def test_load_credentials_uses_the_host_override_when_present(server_conn, server_project, key):
    _save_credential(server_conn, server_project.slug, key, password="ProjectP@ss")
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", ""
    )
    host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key,
        username="ops", password="HostP@ss", key_path=None,
    )

    creds = host_collect.load_credentials(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key
    )

    assert (creds.username, creds.password) == ("ops", "HostP@ss")


def test_load_credentials_falls_back_to_the_project_default(server_conn, server_project, key):
    _save_credential(server_conn, server_project.slug, key, password="ProjectP@ss")
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", ""
    )

    creds = host_collect.load_credentials(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key
    )

    assert (creds.username, creds.password) == ("root", "ProjectP@ss")


def test_broken_override_does_not_fall_back_to_the_project_default(
    server_conn, server_project, key
):
    """覆盖坏掉时**绝不**改用项目级默认去连——那会以错误身份登录，比失败更糟。"""
    _save_credential(server_conn, server_project.slug, key, password="ProjectP@ss")
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", ""
    )
    host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key,
        username="ops", password="HostP@ss", key_path=None,
    )

    with pytest.raises(host_collect.CredentialUnavailable) as err:
        host_collect.load_credentials(
            all_scope(), server_conn, server_project.slug, _IP,
            master_key=core_secrets.generate_key(),   # 换一把密钥 → 覆盖解不开
        )

    assert "覆盖" in str(err.value)


def test_collect_hosts_skips_disabled_hosts_without_connecting(
    server_conn, server_project, key
):
    """停用主机被**服务端**拦下（不能只靠页面上不勾），且一个请求都不发。"""
    _save_credential(server_conn, server_project.slug, key)
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", ""
    )
    host_dao.set_enabled_many(
        all_scope(), server_conn, server_project.slug, [_IP], enabled=False
    )
    calls: list = []

    outcomes = host_collect.collect_hosts(
        all_scope(), server_conn, server_project.slug, [_IP],
        master_key=key, collector=_fake_collector({_IP: _results(_IP)}, calls),
    )

    assert calls == [], "停用主机不该触发任何采集调用"
    assert len(outcomes) == 1
    assert outcomes[0].ok is False
    assert "停用" in outcomes[0].error
    assert host_dao.list_metrics(all_scope(), server_conn, server_project.slug, _IP) == []


def test_collect_hosts_passes_per_host_credentials(server_conn, server_project, key):
    """两台主机各自拿到自己的凭据（一台覆盖、一台回退）。"""
    _save_credential(server_conn, server_project.slug, key, password="ProjectP@ss")
    for ip in (_IP, _OTHER_IP):
        host_dao.upsert_asset(
            all_scope(), server_conn, server_project.slug, ip, "应用服务器", "腾讯云", ""
        )
    host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key,
        username="ops", password="HostP@ss", key_path=None,
    )
    calls: list = []

    host_collect.collect_hosts(
        all_scope(), server_conn, server_project.slug, [_IP, _OTHER_IP],
        master_key=key,
        collector=_fake_collector({_IP: _results(_IP), _OTHER_IP: _results(_OTHER_IP)}, calls),
    )

    _hosts, credentials_by_ip, _kwargs = calls[0]
    assert credentials_by_ip[_IP].username == "ops"
    assert credentials_by_ip[_OTHER_IP].username == "root"
```

> 既有的 `test_collect_covers_every_requested_host` 等用例里的 `_fake_collector(...)` 调用
> **不用改签名**（`_fake_collector` 内部适配了新签名），但断言 `calls[0]` 的两条要改成
> 解包三个元素（见上面 `test_collect_passes_decrypted_credentials_to_the_collector` 与
> `test_collect_passes_asset_type_and_environment_to_the_collector`——把 `_hosts, kwargs = calls[0]`
> 改成 `_hosts, _creds, kwargs = calls[0]`）。

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_host_collect.py -q -p no:randomly`
Expected: FAIL —— `load_credentials() missing 1 required positional argument: 'ip'`；`calls` 解包 `ValueError`

- [ ] **Step 3: 实现**

`iims_server/host_collect.py`：

(a) import 改成从采集层取 `CollectCredentials`（保持对外名字）：

```python
from .collector.ssh_collector import (
    COLLECTION_COMMANDS,
    CollectCredentials,
    HostInfo,
    MetricResult,
    collect_all_hosts,
)
```

并**删掉本模块里 `CollectCredentials` 的类定义**（已下移）。

(b) `load_credentials` 加 `ip` 并按来源解密：

```python
def load_credentials(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    master_key: bytes | None = None,
) -> CollectCredentials:
    """装载并解密**一台主机实际生效**的 SSH 凭据（主机级覆盖 → 项目级默认）。

    Args:
        scope: 项目作用域。
        conn: SQLite 连接。
        project_id: 项目 slug。
        ip: 主机 IP（决定用覆盖还是回退）。
        master_key: 主密钥；``None`` 时按**调用时**的 ``IIMS_SECRET_KEY_PATH`` 现读
            （AGENTS.md §2 第 5 条：路径不固化）。

    Returns:
        :class:`CollectCredentials`。

    Raises:
        PermissionError: 越权。
        CredentialUnavailable: 两处都没配、密钥读不出来，或密文解不开。文案会点明是
            **覆盖**还是**项目默认**坏掉了。
    """
    resolved = host_dao.resolve_credential(scope, conn, project_id, ip)
    if resolved.credential is None:
        raise CredentialUnavailable(
            f"尚未配置 SSH 凭据（{ip} 没有主机级覆盖，项目也没有默认凭据）："
            "请在主机监控页填写登录用户名与密码（或服务端私钥路径）"
        )

    record = resolved.credential
    if resolved.source == "override":
        password_record_id = host_dao.override_password_record_id(ip)
        key_record_id = host_dao.override_key_record_id(ip)
        where = f"{ip} 的主机级覆盖"
    else:
        password_record_id = host_dao.HOST_CREDENTIAL_RECORD_ID
        key_record_id = host_dao.HOST_KEY_RECORD_ID
        where = "项目级默认凭据"

    key = secretstore.load_master_key() if master_key is None else master_key

    password_ok, password = secretstore.decrypt_or_reason(
        record.password_enc, key, record_id=password_record_id, project_id=project_id
    )
    key_ok, key_path = secretstore.decrypt_or_reason(
        record.key_path_enc, key, record_id=key_record_id, project_id=project_id
    )

    if not password_ok and not key_ok:
        # ⚠️ 这里**绝不**回退到另一层：覆盖坏掉却改用项目级默认，会以错误身份登录，
        # 比直接失败更糟（"认证失败"会让人往密码错的方向查）。
        raise CredentialUnavailable(
            f"SSH 凭据不可用（{where}）：{key_path if record.key_path_enc else password}；"
            "请检查 IIMS_SECRET_KEY_PATH 与密钥文件是否完好，或重新保存一次凭据"
        )

    if key_ok:
        # 私钥优先：密码此时可能只是"没清掉的历史值"
        return CollectCredentials(username=record.username, password=None, key_path=key_path)
    return CollectCredentials(username=record.username, password=password, key_path=None)
```

(c) `collect_hosts` 加停用拦截与按台凭据：

```python
    requested = [ip.strip() for ip in ips if ip and ip.strip()]
    if not requested:
        # 空批次也要验越权，否则"越权 + 没选主机"会静默返回空
        scope.require(project_id)
        return []

    # 只有**启用**的主机才纳入采集范围。刻意在这里再挡一次（而不是只靠页面上不勾）：
    # 手工构造的 POST 也必须挡得住——停用是"不纳入巡检范围"的服务端事实。
    enabled = {
        asset.ip
        for asset in host_dao.list_assets(scope, conn, project_id, only_enabled=True)
    }
    skipped = [ip for ip in requested if ip not in enabled]

    assets = {asset.ip: asset for asset in host_dao.list_assets(scope, conn, project_id)}
    active = [ip for ip in requested if ip in enabled]

    # 先为每台启用主机解析凭据：任一环节不可用都要在**发出请求之前**失败
    credentials_by_ip = {
        ip: load_credentials(scope, conn, project_id, ip, master_key=master_key)
        for ip in active
    }

    hosts = [
        HostInfo(
            ip=ip,
            type=assets[ip].type if ip in assets else "未知",
            environment=assets[ip].environment if ip in assets else "未知",
            notes=assets[ip].notes if ip in assets else "",
        )
        for ip in active
    ]

    results = (collector or collect_all_hosts)(hosts, credentials_by_ip, **collector_kwargs) if hosts else {}

    outcomes: list[HostCollectOutcome] = [
        HostCollectOutcome(
            ip=ip,
            ok=False,
            metrics_saved=0,
            error="已停用，跳过采集（如需采集请先在列表页启用该主机）",
        )
        for ip in skipped
    ]
    for host in hosts:
        metrics = results.get(host.ip, [])
        outcome = _outcome(host.ip, metrics)
        saved = [(m.metric, m.value, m.text_value) for m in metrics if m.error is None]
        if saved:
            host_dao.insert_metrics(scope, conn, project_id, host.ip, saved, now=now)
        outcomes.append(outcome)
        logger.info(
            "主机 %s 采集落库：成功 %d / 共 %d", host.ip, outcome.metrics_saved, len(metrics)
        )

    return outcomes
```

> 注意：`load_credentials` 逐台调用只会做 2 次主键/唯一索引查询（覆盖 + 项目默认），
> 60 台约 120 次**本地** SQLite 点查，毫秒级。这里刻意不预先批量取出再逐台解密——
> 那会把"覆盖 vs 项目默认"的选择逻辑复制出第二份。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_host_collect.py -q -p no:randomly`
Expected: PASS（既有 20 条改过后 + 新增 5 条）

- [ ] **Step 5: 全量回归（这一改动了公共签名）**

Run: `.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py -p no:randomly`
Expected: PASS。**若有红**，先找谁还在用旧签名：`grep -rn "collect_all_hosts\|load_credentials" iims_server/ tests/`

- [ ] **Step 6: 提交（条件步骤）**

```bash
git add iims_server/host_collect.py tests/test_server_host_collect.py
git commit -m "S5+: 编排层按台解析凭据（覆盖→回退）并拦截停用主机"
```

---

## Task 6: 界面 —— 列表页批量启停、采集页只列启用、报告排除停用

**Files:**
- Modify: `iims_server/web/routes_monitoring.py`（`_BATCH_ACTIONS` / `_list_page` / `batch_hosts` / `_collect_page` / `export_report`）
- Modify: `iims_server/web/templates/project_monitoring.html`
- Modify: `iims_server/web/templates/host_collect.html`
- Modify: `iims_server/reporter/html_report.py`（口径说明）
- Test: `tests/test_server_web_monitoring.py`

- [ ] **Step 1: 写失败测试**

```python
# ==================== 启用 / 停用 ====================


def test_batch_disable_then_enable_hosts(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    disabled = server_client.post(
        f"/projects/{world['slug']}/monitoring/hosts/batch",
        data={"csrf_token": csrf, "op": "disable", "ip": [_IP]},
        follow_redirects=False,
    )

    assert disabled.status_code == 303
    assert "hits=1" in disabled.headers["location"]
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, world["slug"], _IP).enabled is False
    conn.close()

    enabled = server_client.post(
        f"/projects/{world['slug']}/monitoring/hosts/batch",
        data={"csrf_token": csrf, "op": "enable", "ip": [_IP]},
        follow_redirects=False,
    )
    assert enabled.status_code == 303
    conn = db.connect(paths.db_file())
    assert host_dao.get_asset(all_scope(), conn, world["slug"], _IP).enabled is True
    conn.close()


def test_list_page_marks_disabled_hosts(server_client, server_admin, world, login):
    conn = db.connect(paths.db_file())
    host_dao.set_enabled_many(all_scope(), conn, world["slug"], [_IP], enabled=False)
    conn.close()
    _login(server_client, login)

    page = server_client.get(f"/projects/{world['slug']}/monitoring")

    assert page.status_code == 200
    assert "已停用" in page.text
    assert _IP in page.text          # 停用的主机仍然列出来（否则没法改回启用）


def test_disabled_hosts_do_not_count_towards_disk_alerts(
    server_client, server_admin, world, login
):
    """停用主机即使有越线指标，也不计入「磁盘告警」——避免陈旧数据反复报警。"""
    from iims_server.collector.ssh_collector import HOST_DISK_WARN_PERCENT

    conn = db.connect(paths.db_file())
    host_dao.insert_metrics(
        all_scope(), conn, world["slug"], _IP,
        [("disk_usage", float(HOST_DISK_WARN_PERCENT) + 10, None)],
    )
    conn.close()
    _login(server_client, login)

    # 先确认启用时**是**计入的
    assert 'data-alerting="1"' in server_client.get(
        f"/projects/{world['slug']}/monitoring"
    ).text

    # 停用后不再计入
    conn = db.connect(paths.db_file())
    host_dao.set_enabled_many(all_scope(), conn, world["slug"], [_IP], enabled=False)
    conn.close()
    assert 'data-alerting="0"' in server_client.get(
        f"/projects/{world['slug']}/monitoring"
    ).text


def test_report_excludes_disabled_hosts(server_client, server_admin, world, login):
    conn = db.connect(paths.db_file())
    host_dao.set_enabled_many(all_scope(), conn, world["slug"], [_IP], enabled=False)
    conn.close()
    _login(server_client, login)

    body = server_client.get(f"/projects/{world['slug']}/monitoring/report").text

    assert _IP not in body
    assert "10.196.104.8" in body


def test_collect_page_lists_only_enabled_hosts(server_client, server_admin, world, login):
    conn = db.connect(paths.db_file())
    host_dao.set_enabled_many(all_scope(), conn, world["slug"], [_IP], enabled=False)
    conn.close()
    _login(server_client, login)

    page = server_client.get(f"/projects/{world['slug']}/monitoring/collect")

    assert page.status_code == 200
    assert _IP not in page.text
    assert "1 台已停用" in page.text


# ==================== 主机级凭据覆盖 ====================


def _save_override(client, slug, csrf, ip, *, action="save", password="HostP@ss", **extra):
    data = {"csrf_token": csrf, "action": action, "username": "ops", "password": password,
            "key_path": ""}
    data.update(extra)
    return client.post(
        f"/projects/{slug}/monitoring/hosts/{ip}/credential", data=data,
        follow_redirects=False,
    )


def test_saving_a_host_override_redirects_and_shows_source(
    server_client, server_admin, world, login
):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = _save_override(server_client, world["slug"], csrf, _IP)

    assert response.status_code == 303
    detail = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")
    assert "覆盖（本机）" in detail.text
    assert "HostP@ss" not in detail.text        # 明文绝不回显


def test_clearing_a_host_override_falls_back_to_project_default(
    server_client, server_admin, world, login
):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])
    _save_override(server_client, world["slug"], csrf, _IP)

    response = _save_override(
        server_client, world["slug"], csrf, _IP, action="clear"
    )

    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    assert host_dao.get_credential_override(all_scope(), conn, world["slug"], _IP) is None
    conn.close()
    detail = server_client.get(f"/projects/{world['slug']}/monitoring/hosts/{_IP}")
    assert "项目默认" in detail.text


def test_unknown_override_action_is_a_200_error(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = _save_override(server_client, world["slug"], csrf, _IP, action="oops")

    assert response.status_code == 200
    assert "凭据" in response.text


def test_override_requires_csrf(server_client, server_admin, world, login):
    _login(server_client, login)

    response = _save_override(server_client, world["slug"], "bad", _IP)

    assert response.status_code == 400


def test_override_404_for_unknown_host(server_client, server_admin, world, login):
    _login(server_client, login)
    csrf = _csrf(server_client, world["slug"])

    response = _save_override(server_client, world["slug"], csrf, "10.0.0.99")

    assert response.status_code == 404
```

**同时**：`project_monitoring.html` 要暴露告警计数供断言。在概览 `<ul class="stats">` 那一行加
`data-alerting="{{ alerting }}"`（列表页只在启用主机上统计，见 Step 3）。

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q -p no:randomly -k "disable or enabled or override or report_excludes"`
Expected: FAIL —— `"已停用" not in ...`；`404`（`/credential` 路由还不存在）；`data-alerting` 找不到

- [ ] **Step 3: 实现**

**(a) `routes_monitoring.py` 常量与批量动作**

```python
#: 批量操作的闭集合。主机没有单独的"单行切换"路由：批量按钮勾一行即可（设计 §1）。
_BATCH_ACTIONS = {"enable": "已启用", "disable": "已停用", "delete": "已删除"}
#: 主机级覆盖表单的闭集合动作。
_CREDENTIAL_ACTIONS = {"save", "clear"}
```

**(b) `batch_hosts` 支持启停**（把 `op` 的校验文案与分支改掉）：

```python
    if op not in _BATCH_ACTIONS:
        return _list_page(
            request, conn, scope, project,
            error="主机批量操作只支持「启用所选 / 停用所选 / 删除所选」",
        )

    targets = [value for value in ip if value]
    if op == "delete":
        hits = 0
        for value in targets:
            removed, _metrics = host_dao.delete_asset(scope, conn, project_id, value)
            hits += 1 if removed else 0
    else:
        hits = host_dao.set_enabled_many(
            scope, conn, project_id, targets, enabled=(op == "enable")
        )
```

（审计调用与 303 保持不变。）

**(c) `_list_page` 只在启用主机上统计告警，并带上覆盖标记与 `enabled`**

```python
    assets = host_dao.list_assets(scope, conn, project.slug)          # 含停用
    override_ips = host_dao.list_override_ips(scope, conn, project.slug)   # 一次查询

    rows: list[dict[str, Any]] = []
    for asset in assets:
        summary = host_dao.get_metrics_summary(scope, conn, project.slug, asset.ip)
        # 停用主机的健康状态没有意义：不评估、不计入告警（避免陈旧数据反复报警）
        status = _host_status(summary) if asset.enabled else {
            "kind": "disabled", "label": "已停用", "detail": "",
        }
        rows.append(
            {
                "ip": asset.ip,
                "type": asset.type,
                "environment": asset.environment,
                "notes": asset.notes,
                "updated_at": asset.updated_at,
                "enabled": asset.enabled,
                "has_override": asset.ip in override_ips,
                "status": status,
            }
        )
```

并把上下文里的 `alerting` 改成只数启用主机：

```python
        alerting=sum(
            1 for row in rows if row["enabled"] and row["status"]["kind"] == "bad"
        ),
```

**(d) `_collect_page` 只列启用主机 + 停用台数**

```python
    """采集页上下文（首次渲染与"提交后重渲染"共用）。"""
    assets = host_dao.list_assets(scope, conn, project.slug, only_enabled=True)
    # 停用台数只为页面上那句"已跳过"提示：让"少了几台"是**说出来的**，而不是让人去数
    skipped = len(host_dao.list_assets(scope, conn, project.slug)) - len(assets)
    rows = []
    for asset in assets:
        summary = host_dao.get_metrics_summary(scope, conn, project.slug, asset.ip)
        rows.append(
            {
                "ip": asset.ip,
                "type": asset.type,
                "environment": asset.environment,
                "status": _host_status(summary),
                "has_metrics": bool(summary),
            }
        )
    return render(
        request,
        "host_collect.html",
        active="projects",
        project=project,
        rows=rows,
        total=len(rows),
        skipped=skipped,
        credential=_credential_view(scope, conn, project.slug),
        outcomes=outcomes or [],
        selected=selected or [],
        can_edit=_can_edit(request, project.slug),
        error=error,
    )
```

**(e) `export_report` 只含启用主机 + 口径说明**

```python
    assets = host_dao.list_assets(scope, conn, project_id, only_enabled=True)
```

`iims_server/reporter/html_report.py` 的 `generate_monitoring_report` 里，
在概览段之后插一行口径说明（沿用该文件既有的 f-string 结构）：

```python
            <p class="muted">口径：本报告只含<b>启用</b>的主机；停用主机不纳入巡检范围。</p>
```

**(f) 模板 `project_monitoring.html`**

概览 `<ul class="stats">` 改成：

```html
  <ul class="stats" data-alerting="{{ alerting }}">
```

状态单元格（现有的 `{% if row.status.kind == 'bad' %}…` 链）加一支：

```html
          {% elif row.status.kind == 'disabled' %}<span class="muted">{{ row.status.label }}</span>
```

IP 单元格加覆盖标记：

```html
        <td class="mono host-ip"><a href="...">{{ row.ip }}</a>
          {% if row.has_override %}<span class="tag">本机凭据</span>{% endif %}</td>
```

批量按钮区（`{% if can_edit %}` 的 `.actions` 里）改成三个按钮：

```html
  <div class="actions" style="margin-top: 12px;">
    <button type="submit" form="batch-form" name="op" value="enable" class="btn">启用所选</button>
    <button type="submit" form="batch-form" name="op" value="disable" class="btn">停用所选</button>
    <button type="submit" form="batch-form" name="op" value="delete" class="btn"
            onclick="return confirm('确定删除所选主机？它们的历史指标会一并删除，且不可恢复。');">删除所选</button>
  </div>
```

**同时把批量表单里那个写死的 `<input type="hidden" name="op" value="delete">` 删掉**——
它现在会与提交按钮的 `name="op"` 冲突（勾选后点"启用所选"会同时送出 `op=delete` 和
`op=enable`，FastAPI 取列表的第一个，行为不可预测）。

**(g) 模板 `host_collect.html`**：在"选择主机（{{ total }}）"标题下加：

```html
  {% if skipped %}
  <p class="muted">{{ skipped }} 台已停用，已跳过（如需采集请先在
    <a href="/projects/{{ project.slug }}/monitoring">主机监控</a>启用）。</p>
  {% endif %}
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q -p no:randomly`
Expected: PASS（既有 53 条 + 新增 10 条左右）

- [ ] **Step 5: 嵌套表单护栏（批量表单改了，必跑）**

Run: `.venv311/bin/python -m pytest tests/test_server_web_nested_forms.py -q -p no:randomly`
Expected: PASS（`test_list_page_forms_match_rows_plus_batch` 会核对"3 行 + 1 个批量表单"）

- [ ] **Step 6: 提交（条件步骤）**

```bash
git add iims_server/web/routes_monitoring.py iims_server/web/templates/project_monitoring.html iims_server/web/templates/host_collect.html iims_server/reporter/html_report.py tests/test_server_web_monitoring.py
git commit -m "S5+: 列表页批量启停、采集页与报告排除停用主机"
```

---

## Task 7: 界面 —— 主机详情页的凭据覆盖卡片

**Files:**
- Modify: `iims_server/web/routes_monitoring.py`（`host_detail_page` 上下文 + 新增 POST 路由）
- Modify: `iims_server/web/templates/host_detail.html`
- Modify: `iims_server/dao/audit.py`（新审计动作标签）
- Test: `tests/test_server_web_monitoring.py`（Task 6 已写，这里补齐 `_credential_view` 复用）

- [ ] **Step 1: 写失败测试（审计标签漂移）**

`tests/test_server_audit_labels.py` 的守卫是**自动**的（AST 扫调用点 + 查孤儿），
所以**先**加调用点、跑它确认红：

- [ ] **Step 2: 加审计标签**

`iims_server/dao/audit.py` 的 `ACTION_LABELS` 里，在主机监控那组之后追加：

```python
    # S5+：主机级 SSH 凭据覆盖。`detail` 只放用户名与两个"是否变化"的布尔，
    # **绝不放**密码、密文、私钥路径。
    "set_host_credential_override": "设置主机级 SSH 凭据",
```

- [ ] **Step 3: 实现路由**

**(a) `host_detail_page` 的上下文补三样东西**（在现有 `render(...)` 里加）：

```python
        credential=_credential_view(scope, conn, project_id, ip=asset.ip),
```

并把 `_credential_view` 改成支持"主机级"：

```python
def _credential_view(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *, ip: str = ""
) -> dict[str, Any]:
    """凭据的三态 + **生效来源**视图。

    ⚠️ **先判能不能读，再判原因**（反过来的话，一个恰好等于原因文案的真口令会被显示成
    "未设置"）。返回值里**只有文案与布尔**，明文与密文都不出现。

    ``ip`` 为空时只看项目级默认（列表页的凭据卡）；给了 ip 就按两级回退解析，
    并额外给出 ``source``（override / project / none）与主机级覆盖自己的三态。
    """
    project_view = _record_view(
        host_dao.get_credential(scope, conn, project_id),
        project_id,
        host_dao.HOST_CREDENTIAL_RECORD_ID,
        host_dao.HOST_KEY_RECORD_ID,
        default_username=host_dao.DEFAULT_CREDENTIAL_USERNAME,
    )
    if not ip:
        project_view["source"] = "project" if project_view["configured"] else "none"
        project_view["override_configured"] = False
        return project_view

    override_record = host_dao.get_credential_override(scope, conn, project_id, ip)
    override_view = _record_view(
        override_record,
        project_id,
        host_dao.override_password_record_id(ip),
        host_dao.override_key_record_id(ip),
        default_username=host_dao.DEFAULT_CREDENTIAL_USERNAME,
    )
    resolved = host_dao.resolve_credential(scope, conn, project_id, ip)
    return {
        # 页面上"当前生效的凭据"用 resolved 的口径（覆盖非空才算覆盖）
        "configured": resolved.credential is not None,
        "readable": (override_view["readable"] if resolved.source == "override"
                     else project_view["readable"]),
        "label": (override_view["label"] if resolved.source == "override"
                  else project_view["label"]),
        "has_password": (override_view if resolved.source == "override"
                         else project_view)["has_password"],
        "has_key_path": (override_view if resolved.source == "override"
                         else project_view)["has_key_path"],
        "username": (override_view if resolved.source == "override"
                     else project_view)["username"],
        "updated_at": (override_view if resolved.source == "override"
                       else project_view)["updated_at"],
        "source": resolved.source,
        "override_configured": bool(override_record is not None),
        "override_label": override_view["label"],
        "override_readable": override_view["readable"],
    }
```

并把 `_credential_view` 现在那段"取 record → decrypt_or_reason → 组三态"的逻辑抽成
`_record_view(record, project_id, password_record_id, key_record_id, *, default_username)`，
返回 `{configured, readable, label, has_password, has_key_path, username, updated_at}`。
`_credential_view` 的**旧调用点**（`_list_page`）改传 `ip` 省略 → 行为与原来一致。

**(b) 新增 POST 路由**（放在 `update_host` 之后、`delete_host` 之前）：

```python
@router.post(
    "/projects/{project_id}/monitoring/hosts/{ip}/credential", dependencies=_REQUIRE_EDIT
)
def save_host_credential(
    request: Request,
    project_id: str,
    ip: str,
    action: str = Form("save"),
    username: str = Form(""),
    password: str = Form(""),
    key_path: str = Form(""),
    clear_password: str = Form(""),
    clear_key_path: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存 / 清除**主机级** SSH 凭据覆盖（``EDIT_PROJECT``）。

    两个动作合成一条路由（``action`` 闭集合）：

    - ``save``：走 `upsert_credential_override` 的三态（留空=不改 / 勾选=清空该字段 / 有值=写入）；
    - ``clear``：删除整行覆盖 → **回退项目级默认**（忽略同表单里的其它字段）。

    **回退**与**清空某一个字段**是两件事，混在一个动作里会让"我到底还用不用项目默认"变得
    不可推断，所以刻意分成两个 submit。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    asset = host_dao.get_asset(scope, conn, project_id, ip)
    if asset is None:
        return _not_found(request)
    if action not in _CREDENTIAL_ACTIONS:
        return _host_detail_response(
            request, conn, scope, project, asset,
            error="未知的凭据操作（只支持保存 / 清除本机覆盖）",
        )

    if action == "clear":
        host_dao.delete_credential_override(scope, conn, project_id, ip)
        audit_dao.record(
            conn, action="set_host_credential_override", user_id=user.id,
            object_type="host_credential", object_id=ip, project_id=project_id,
            detail={"ip": ip, "cleared": True},
            ip=deps.client_ip(request),
        )
        return _redirect(f"{_monitoring_of(project_id)}/hosts/{quote(ip)}")

    username = (username or "").strip()
    if not username:
        return _host_detail_response(
            request, conn, scope, project, asset, error="SSH 登录用户名不能为空"
        )

    password_arg: str | None = password or None
    key_arg: str | None = key_path or None
    if clear_password == "1":
        password_arg = ""
    if clear_key_path == "1":
        key_arg = ""

    needs_key = bool(password_arg) or bool(key_arg)
    master_key = secretstore.load_master_key() if needs_key else None
    if needs_key and master_key is None:
        return _host_detail_response(
            request, conn, scope, project, asset,
            error="密钥不可读，无法保存该主机的 SSH 凭据"
                  "（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）",
        )

    try:
        host_dao.upsert_credential_override(
            scope, conn, project_id, ip,
            username=username, password=password_arg, key_path=key_arg,
            master_key=master_key,
        )
    except projects_dao.SecretKeyUnavailableError:
        return _host_detail_response(
            request, conn, scope, project, asset,
            error="密钥不可读，无法保存该主机的 SSH 凭据"
                  "（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）",
        )

    audit_dao.record(
        conn, action="set_host_credential_override", user_id=user.id,
        object_type="host_credential", object_id=ip, project_id=project_id,
        # 只记结构事实：用户名 + 两个"是否变化"的布尔。**绝不放密码/密文/路径**
        detail={
            "ip": ip,
            "username": username,
            "password_changed": password_arg is not None,
            "key_path_changed": key_arg is not None,
        },
        ip=deps.client_ip(request),
    )
    return _redirect(f"{_monitoring_of(project_id)}/hosts/{quote(ip)}")
```

**(c) 把 `host_detail_page` 的渲染抽成 `_host_detail_response(...)`** 以便上面复用。
把现有的 `render(...)` 整段（`routes_monitoring.py` 约 :1016-1063）**原样**搬进新函数，
只多一个 `error` 参数与凭据上下文；`host_detail_page`（GET）改成算完 `window`/`current`
再调它。**`_parse_int` 的收口逻辑不要动**——`test_detail_page_tolerates_bad_query_params`
依赖它：

```python
def _host_detail_response(
    request: Request,
    conn: sqlite3.Connection,
    scope: Scope,
    project,
    asset,
    *,
    error: str = "",
    days: int = 7,
    page: int = 1,
):
    """详情页上下文的**唯一**构造点：GET 与"凭据表单校验失败 200 重渲染"共用。"""
    snapshots = _snapshots(scope, conn, project.slug, asset.ip, days)
    pages = max(1, -(-len(snapshots) // HISTORY_PAGE_SIZE))
    current = min(page, pages)
    start = (current - 1) * HISTORY_PAGE_SIZE

    summary = host_dao.get_metrics_summary(scope, conn, project.slug, asset.ip)

    return render(
        request,
        "host_detail.html",
        active="projects",
        project=project,
        asset={
            "ip": asset.ip,
            "type": asset.type,
            "environment": asset.environment,
            "notes": asset.notes,
            "updated_at": asset.updated_at,
        },
        has_metrics=bool(summary),
        metric_rows=_metric_rows(summary),
        trends=_trends(snapshots),
        days=days,
        page=current,
        pages=pages,
        total_snapshots=len(snapshots),
        snapshots=[
            {
                "at": at,
                "relative": _relative_time(at),
                # ⚠️ 键名不能叫 ``values``：Jinja 里 ``row.values`` 会解析到 dict 自带的
                # ``.values()`` 方法（而不是键），渲染时炸成
                # ``'builtin_function_or_method object' has no attribute 'items'``。
                "texts": {
                    spec.name: _display_value(spec, snapshot.get(spec.name))
                    for spec in COLLECTION_COMMANDS
                    if not spec.is_numeric
                },
                "numbers": [
                    _display_value(spec, snapshot.get(spec.name))
                    for spec in COLLECTION_COMMANDS
                    if spec.is_numeric
                ],
            }
            for at, snapshot in snapshots[start : start + HISTORY_PAGE_SIZE]
        ],
        numeric_columns=[
            {"name": spec.name, "label": spec.label}
            for spec in COLLECTION_COMMANDS
            if spec.is_numeric
        ],
        last_collected=_relative_time(
            host_dao.latest_collected_at(scope, conn, project.slug)
        ),
        threshold=HOST_DISK_WARN_PERCENT,
        can_edit=_can_edit(request, project.slug),
        credential=_credential_view(scope, conn, project.slug, ip=asset.ip),
        error=error,
    )


@router.get("/projects/{project_id}/monitoring/hosts/{ip}", dependencies=_REQUIRE_VIEW)
def host_detail_page(
    request: Request,
    project_id: str,
    ip: str,
    days: str = Query("7"),
    page: str = Query("1"),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """单机详情：当前 13 个指标 + 3 张趋势图 + 历史快照表（``VIEW_REPORTS``）。

    ``days`` / ``page`` 用 :func:`_parse_int` 收口：手工输入 ``?days=abc&page=-5`` 时
    应当照常渲染页面，而不是返回框架的 422 JSON。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    asset = host_dao.get_asset(scope, conn, project_id, ip)
    if asset is None:
        return _not_found(request)

    window = _parse_int(days, 7, low=_MIN_DAYS, high=_MAX_DAYS)
    # 先用 1 页算出总页数，再把页码夹进 [1, pages]（`_host_detail_response` 内部会再夹一次）
    return _host_detail_response(
        request, conn, scope, project, asset,
        days=window, page=_parse_int(page, 1, low=1, high=_MAX_DAYS),
    )
```

> ⚠️ `pytest` 里 `@router.get(...)` 的路由**顺序**：`_host_detail_response` 是普通函数、
> 不是路由；上面那个 `@router.get` 装饰器必须留在 `host_detail_page` 上，**不要**顺手
> 复制到 `_host_detail_response`（否则会出现两条同路径的 GET 路由，后注册的那条永远不命中，
> `test_every_monitoring_route_is_project_scoped` 与路由清单都会红）。

**(d) 模板 `host_detail.html`**：在"基本信息"卡片之后插一张凭据卡：

```html
<section class="card">
  <h2>SSH 凭据</h2>
  <p>
    生效来源：
    {% if credential.source == 'override' %}<span class="ok-text">覆盖（本机）</span>
    {% elif credential.source == 'project' %}<span class="muted">项目默认</span>
    {% else %}<span class="fail-text">未设置</span>{% endif %}
    {% if credential.source != 'none' %}
    · 用户名 <span class="mono">{{ credential.username }}</span>
    · 密码 {% if credential.has_password %}<span class="ok-text">有</span>{% else %}<span class="muted">无</span>{% endif %}
    · 私钥路径 {% if credential.has_key_path %}<span class="ok-text">有</span>{% else %}<span class="muted">无</span>{% endif %}
    {% endif %}
  </p>
  <p class="muted">
    本机覆盖：{% if credential.override_configured %}{{ credential.override_label }}{% else %}未覆盖（使用项目默认）{% endif %}
  </p>
  {% if can_edit %}
  <form method="post" action="/projects/{{ project.slug }}/monitoring/hosts/{{ asset.ip }}/credential" class="form grid-form">
    <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
    <label class="field"><span>SSH 用户名</span>
      <input name="username" value="{{ credential.username }}" autocomplete="off" required></label>
    <label class="field"><span>SSH 密码（留空 = 不修改）</span>
      <input type="password" name="password" value="" autocomplete="new-password"></label>
    <label class="field"><span>服务端私钥路径（留空 = 不修改）</span>
      <input type="password" name="key_path" value="" autocomplete="new-password"></label>
    <label class="check"><input type="checkbox" name="clear_password" value="1"> 清空本机覆盖里的密码</label>
    <label class="check"><input type="checkbox" name="clear_key_path" value="1"> 清空本机覆盖里的私钥路径</label>
    <div class="actions">
      <button type="submit" name="action" value="save" class="btn primary">保存本机覆盖</button>
      <button type="submit" name="action" value="clear" class="btn"
              onclick="return confirm('清除本机覆盖后将回退到项目默认凭据，确定吗？');">清除本机覆盖</button>
    </div>
  </form>
  <p class="muted">主机级覆盖优先于项目默认；只给需要不同账号的机器配覆盖即可。</p>
  {% endif %}
</section>
```

**注意**：`onsubmit`/`onclick` 里的文案**绝不插值**（存储型 XSS 护栏
`test_no_template_interpolates_into_inline_js_strings` 会扫到）。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py tests/test_server_audit_labels.py -q -p no:randomly`
Expected: PASS

- [ ] **Step 5: 内联 JS 与嵌套表单护栏**

Run: `.venv311/bin/python -m pytest tests/test_server_projects_isolation.py -q -p no:randomly -k "inline_js or nests_forms or secret"`
Expected: PASS（详情页新增的表单不能嵌套；确认文案不能带插值）

- [ ] **Step 6: 提交（条件步骤）**

```bash
git add iims_server/web/routes_monitoring.py iims_server/web/templates/host_detail.html iims_server/dao/audit.py tests/test_server_web_monitoring.py
git commit -m "S5+: 主机详情页的 SSH 凭据覆盖卡片（保存/清除本机覆盖）"
```

---

## Task 8: 守卫注册表、出口套件与冒烟

**Files:**
- Modify: `tests/test_server_projects_isolation.py`
- Modify: `scripts/smoke_server.py`

- [ ] **Step 1: 写路由清单（先跑，看它红）**

Run: `.venv311/bin/python -m pytest tests/test_server_projects_isolation.py -q -p no:randomly -k "write_route_inventory"`
Expected: FAIL —— 派生集合里多出 `/projects/{project_id}/monitoring/hosts/{ip}/credential`

- [ ] **Step 2: 补 `_EXPECTED_WRITE_PATHS` 与阈值**

```python
        "/projects/{project_id}/monitoring/hosts/{ip}/edit",
        "/projects/{project_id}/monitoring/hosts/{ip}/delete",
        # S5+：主机级凭据覆盖（保存 / 清除是**同一条**路由的两个 action）
        "/projects/{project_id}/monitoring/hosts/{ip}/credential",
        "/projects/{project_id}/monitoring/collect",
```

非空跑阈值 `assert len(derived) >= 21` 改成 `>= 22`，注释同步为"实测 22 条
（S2 的 14 条 + 主机监控的 8 条）"。

- [ ] **Step 3: 把覆盖密文纳入"响应体不含秘密"的探针**

`tests/test_server_projects_isolation.py` 的 `_secret_ciphertexts()` 里，
在现有的 `ssh` 列表之后再追加覆盖表的两列：

```python
        ssh += [
            row["password_enc"]
            for row in conn.execute(
                "SELECT password_enc FROM host_credential_override WHERE password_enc <> ''"
            ).fetchall()
        ]
        ssh += [
            row["key_path_enc"]
            for row in conn.execute(
                "SELECT key_path_enc FROM host_credential_override WHERE key_path_enc <> ''"
            ).fetchall()
        ]
```

- [ ] **Step 4: 让越权用例有真实的"别人的覆盖"靶子**

`two_project_world` 夹具里，乙项目那台主机补一条**覆盖**（甲项目的 alice 打它必须 404）：

```python
        for slug, ip in (("p-alpha", "10.0.0.11"), ("p-beta", "10.0.0.12")):
            host_dao.upsert_asset(all_scope(), conn, slug, ip, "应用服务器", "腾讯云", "")
            host_dao.upsert_credential(
                all_scope(), conn, slug, username="root",
                password="alpha-or-beta-ssh-pw", key_path=None, master_key=master_key,
            )
            # 乙项目这台再挂一条主机级覆盖：越权用例要能打得中"别人的覆盖"
            host_dao.upsert_credential_override(
                all_scope(), conn, slug, ip, master_key=master_key,
                username="ops", password="override-ssh-pw", key_path=None,
            )
```

`_form_for` 里给新路径加表单：

```python
        "/projects/{project_id}/monitoring/hosts/{ip}/credential": {
            "action": "save", "username": "evil", "password": "evil-ssh-pw", "key_path": "",
        },
```

`/monitoring/hosts/batch` 的表单同步补 `op` 的三种值都不是的"未知值"用例（既有断言已覆盖
"未知 op → 200"，无需新加）。

- [ ] **Step 5: 跑守卫套件**

Run: `.venv311/bin/python -m pytest tests/test_server_projects_isolation.py -q -p no:randomly`
Expected: PASS（含第 2 条越权 404 + 零副作用、第 4 条密文扫描、第 13 条内联 JS、第 14 条嵌套表单）

- [ ] **Step 6: 冒烟脚本加 4 项**

`scripts/smoke_server.py` 的主机监控段（`# ---------- 8) 主机监控（S5）----------`）末尾追加：

```python
    # 批量停用 → 报告排除 → 重新启用（覆盖"停用不进报告"这条口径）
    disable = session.post(
        f"{monitoring_url}/hosts/batch",
        data={"csrf_token": monitoring_token, "op": "disable", "ip": [SMOKE_HOST_IP]},
        allow_redirects=False, timeout=5,
    )
    report_after = session.get(f"{monitoring_url}/report", allow_redirects=False, timeout=5)
    check(
        "停用主机后：303 且报告不再包含该主机",
        disable.status_code == 303 and SMOKE_HOST_IP not in report_after.text,
        f"HTTP {disable.status_code}；报告仍含主机={SMOKE_HOST_IP in report_after.text}",
    )
    enable = session.post(
        f"{monitoring_url}/hosts/batch",
        data={"csrf_token": monitoring_token, "op": "enable", "ip": [SMOKE_HOST_IP]},
        allow_redirects=False, timeout=5,
    )
    check("重新启用主机 303", enable.status_code == 303, f"HTTP {enable.status_code}")

    # 主机级凭据覆盖：保存后在详情页显示"覆盖（本机）"，且明文不回显
    override_saved = session.post(
        f"{monitoring_url}/hosts/{SMOKE_HOST_IP}/credential",
        data={
            "csrf_token": monitoring_token, "action": "save",
            "username": "ops", "password": SMOKE_SSH_PASSWORD, "key_path": "",
        },
        allow_redirects=False, timeout=5,
    )
    detail_after = session.get(
        f"{monitoring_url}/hosts/{SMOKE_HOST_IP}", allow_redirects=False, timeout=5
    )
    check(
        "保存主机级覆盖 303、详情页显示「覆盖（本机）」且搜不到明文",
        override_saved.status_code == 303
        and "覆盖（本机）" in detail_after.text
        and SMOKE_SSH_PASSWORD not in detail_after.text,
        f"HTTP {override_saved.status_code}；明文泄露={SMOKE_SSH_PASSWORD in detail_after.text}",
    )
```

- [ ] **Step 7: 跑冒烟**

Run: `.venv311/bin/python scripts/smoke_server.py`
Expected: `冒烟结果：48 项通过，0 项失败`（44 + 4）

- [ ] **Step 8: 提交（条件步骤）**

```bash
git add tests/test_server_projects_isolation.py scripts/smoke_server.py
git commit -m "S5+: 守卫注册表与冒烟覆盖主机启停和凭据覆盖"
```

---

## Task 9: 文档同步

**Files:**
- Modify: `docs/dev/architecture.md`
- Modify: `docs/dev/server-ops.md`（§8 主机监控运维）
- Modify: `docs/dev/pitfalls.md`（§7.2 尾部）
- Modify: `AGENTS.md`（§4 第 6 条）
- Modify: `docs/req/主机监控Web界面-实施规划.md`（§14 勾掉两项）

- [ ] **Step 1: `architecture.md`**

- `dao/` 那段的表清单里，把 `host_monitor` 的括号补成
  ``（`host_assets` / `host_metrics` / `host_credential` / `host_credential_override`）``；
- 紧接的那条"⚠️ `host_assets` 的主键是 `(scope, ip)`"下面补一句：

```markdown
`host_credential_override` 是**稀疏**表（有行 = 主机级覆盖，无行 = 回退 `host_credential`）；
它的两个密文列 AAD 按 **ip** 绑定（`override_password_record_id` / `override_key_record_id`），
所以跨主机的密文搬运会响亮失败。删主机时它由**复合外键**级联清掉。
```

- [ ] **Step 2: `server-ops.md` §8**

在 §8.1 之后插一小节：

```markdown
### 8.1.1 主机级覆盖（两级回退）

- 项目级凭据仍是**默认**；个别机器需要不同账号时，在那台主机的**详情页**配"主机级覆盖"。
- 生效规则：**覆盖非空就用覆盖，否则回退项目默认**；两处都没有则采集前报错（不发请求）。
- 覆盖**坏掉时不会回退**去用项目默认——那会以错误身份登录，比直接失败更难排查。
- 覆盖的密文 AAD 绑了该主机的 ip，所以**不能**把 A 机的密文拷到 B 机（会解不开）。
- 停止巡检某台机器用列表页的**停用**（批量按钮勾一行即可）：停用后不采集、不进报告、
  不计入磁盘告警；历史指标保留，列表/详情仍可查。
```

- [ ] **Step 3: `pitfalls.md` §7.2 追加两条**

```markdown
| 以为"给 `ALTER TABLE` 加 `NOT NULL DEFAULT 0` 的新列"没关系 | 升级瞬间**所有**既有行变成 0：主机监控里就是"线上所有主机集体被停用"，静默停掉巡检 | 表达"默认开启"的新列一律 `DEFAULT 1`；能用常量默认值就别做数据回填 |
| 复用同一个 AAD `record_id` 给"同一类但不同行"的密文 | 逐行绑定的意义消失：A 行的密文搬到 B 行**仍然解得开**，症状是"某台机器用了别人的密码"→ 认证失败，排查方向完全被带偏 | AAD 的 `record_id` 必须带**行身份**：`db_instance` 用行 id，`host_credential_override` 用 ip（私钥路径再用 `"{ip}#key"` 区分字段）；并配"跨行搬运必失败"的用例 |
```

- [ ] **Step 4: `AGENTS.md` §4 第 6 条**

在讲主机指标口径的那段后面补一句：

```markdown
   主机的**启用/停用**是服务端事实（`host_assets.enabled`）：停用 = 不采集、不进报告、
   不计入磁盘告警，但历史数据保留。凭据是**两级回退**（`host_credential` 项目默认 +
   `host_credential_override` 主机级稀疏覆盖），覆盖坏掉时**不回退**——那会以错误身份登录。
```

- [ ] **Step 5: 规划文档勾掉两项**

`docs/req/主机监控Web界面-实施规划.md` 的 §14「后续（不在本期）」里，把第 4、5 项移到
一句已完成说明（其余三项保留），例如在 §14 顶部加：

```markdown
> **已完成（2026-09-17）**：第 4 项「批量启用/停用」（v5 迁移加 `host_assets.enabled`）
> 与第 5 项「SSH 凭据按主机独立」（`host_credential_override` + 两级回退）已实施，
> 设计见 [`docs/superpowers/specs/2026-09-17-host-enabled-and-per-host-credential-design.md`](../superpowers/specs/2026-09-17-host-enabled-and-per-host-credential-design.md)。
```

- [ ] **Step 6: 跑全量 + 冒烟（收尾验证）**

```bash
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py -p no:randomly
# 期望：`1484 + 新增条数` passed，0 failed（新增约 35 条 → 约 1519）
.venv311/bin/python scripts/smoke_server.py
# 期望：48 项通过，0 项失败
```

- [ ] **Step 7: 提交（条件步骤）**

```bash
git add docs/dev/architecture.md docs/dev/server-ops.md docs/dev/pitfalls.md AGENTS.md docs/req/主机监控Web界面-实施规划.md docs/superpowers/
git commit -m "S5+ 文档同步：主机启停与凭据两级回退"
```

---

## 自审记录

**Spec 覆盖**：设计 §3→Task 1；§4→Task 2、3；§5→Task 4；§6→Task 5；§7.1/7.2/7.4→Task 6；
§7.3/7.5/7.6→Task 7；§9.5→Task 8；§8 的降级行为分散在各任务的用例里；§10/§11 无独立任务（约束）。

**类型一致性**：`CollectCredentials`（采集层定义，`host_collect` 重新导出）、
`ResolvedCredential.credential/source`、`override_password_record_id` / `override_key_record_id`、
`set_enabled_many(scope, conn, project_id, ips, *, enabled)`、`list_assets(..., *, only_enabled)`、
`_CREDENTIAL_ACTIONS`、`_BATCH_ACTIONS` —— 全部在首次出现的任务里定义，后续任务只引用。

**显式留白（不是占位符）**：`_host_detail_response` 的 `render(...)` 参数依赖 Task 7 之前的
`host_detail_page` 现有上下文（`asset` / `metric_rows` / `trends` / `snapshots` / `numeric_columns`
等已在文件中）；被省略的是**原样搬移**的部分，Task 7 Step 3(c) 已说明"把现有渲染搬进来"。

**已知风险**：Task 5 改了 `collect_all_hosts` / `load_credentials` 的公共签名，Task 5 Step 5
强制跑全量回归；`grep -rn "collect_all_hosts\|load_credentials" iims_server/ tests/` 是定位残留的
第一条命令。
