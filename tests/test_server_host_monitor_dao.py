# tests/test_server_host_monitor_dao.py
"""主机监控 DAO（`host_assets` / `host_metrics` / `host_credential`）的直测。

**刻意不写 `pytest.importorskip("fastapi")`**：本模块只 import 标准库 sqlite3 +
`iims_server.db`/`dao`，不 import fastapi/TestClient，因此在桌面端 ``.venv`` 里应当**真跑**。

本文件的核心价值是**回归三条已发生的真缺陷**（见 `docs/req/主机监控Web界面-实施规划.md` §0）：

- ``upsert_asset`` / ``insert_metrics`` 曾执行 ``SELECT id FROM host_assets``，而该表**没有
  ``id`` 列**（PK 是 ``(scope, ip)``）⇒ 两个写函数 100% 抛 ``OperationalError``，而 1293 条
  测试全绿也没人发现（没有任何用例打到它们）；
- ``delete_asset`` 只删资产、不删指标（``host_metrics`` 没有指向 ``host_assets(scope, ip)``
  的外键）⇒ 删主机后指标成为永久孤儿；
- 时间戳曾用 ``datetime.utcnow()`` 拼 ``…Z``，与全仓 ``models.now_text()``（本地时区 + 偏移）
  是两套口径，而 ``list_metrics`` 的 ``collected_at >= cutoff`` 是**字符串比较**。

时间戳一律用显式 ``now`` 求期望值（``now_text(_NOW)``），不写死 "+08:00"：口径由
``iims_server.models.now_text()`` 定义，测试跟着它走。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from iims_server import secretstore
from iims_server.dao import host_monitor as host_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.projects import SecretKeyUnavailableError
from iims_server.dao.scope import all_scope, for_projects
from iims_server.models import now_text

#: 建行/写入时传的"当前时刻"
_NOW = datetime(2026, 9, 17, 10, 0, 0)
#: 更新时传的"当前时刻"（与 _NOW 不同，才能看出 updated_at 真的刷新了）
_LATER = datetime(2026, 9, 17, 11, 0, 0)

_IP = "10.196.104.4"
_OTHER_IP = "10.196.104.8"


def _asset_row(conn, slug, ip):
    """整行的字典；**刻意不**用读模型（读模型会把列差异抹平）。"""
    row = conn.execute(
        "SELECT scope, ip, type, environment, notes, updated_at, enabled FROM host_assets"
        " WHERE scope = ? AND ip = ?",
        (slug, ip),
    ).fetchone()
    return dict(row) if row is not None else None


def _metric_rows(conn, slug, ip):
    return [
        dict(row)
        for row in conn.execute(
            "SELECT metric, value, text_value, collected_at FROM host_metrics"
            " WHERE scope = ? AND ip = ? ORDER BY metric",
            (slug, ip),
        ).fetchall()
    ]


def _assets(conn, slug):
    return [
        dict(row)
        for row in conn.execute(
            "SELECT ip, type, environment, notes FROM host_assets"
            " WHERE scope = ? ORDER BY ip",
            (slug,),
        ).fetchall()
    ]


# ---------- upsert_asset ----------

def test_upsert_asset_creates_row(server_conn, server_project):
    """首次写入真的落库（回归：原实现的 ``SELECT id`` 会抛 ``OperationalError``）。"""
    asset = host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "备注",
        now=_NOW,
    )

    assert (asset.ip, asset.type, asset.environment, asset.notes) == (
        _IP, "应用服务器", "腾讯云", "备注",
    )
    assert asset.updated_at == now_text(_NOW)
    assert _asset_row(server_conn, server_project.slug, _IP) == {
        "scope": server_project.slug,
        "ip": _IP,
        "type": "应用服务器",
        "environment": "腾讯云",
        "notes": "备注",
        "updated_at": now_text(_NOW),
        # 新建的行必须是「启用」；列是 INTEGER 0/1，读模型才转 bool
        "enabled": 1,
    }


def test_upsert_asset_updates_in_place(server_conn, server_project):
    """同 (scope, ip) 再写一次是**更新**而不是插第二行，且 updated_at 刷新。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "旧",
        now=_NOW,
    )
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "数据库服务器", "阿里云", "新",
        now=_LATER,
    )

    assert _assets(server_conn, server_project.slug) == [
        {
            "ip": _IP,
            "type": "数据库服务器",
            "environment": "阿里云",
            "notes": "新",
        }
    ]
    assert _asset_row(server_conn, server_project.slug, _IP)["updated_at"] == now_text(_LATER)


def test_upsert_asset_is_idempotent_across_projects(server_conn, server_project):
    """同 ip 在**不同项目**下是两行（PK 是 (scope, ip)，不是单列 ip）。"""
    other = projects_dao.create(all_scope(), server_conn, name="另一个项目")
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    host_dao.upsert_asset(
        all_scope(), server_conn, other.slug, _IP, "数据库服务器", "自建机房", "", now=_NOW
    )

    assert len(_assets(server_conn, server_project.slug)) == 1
    assert _assets(server_conn, other.slug)[0]["type"] == "数据库服务器"


def test_upsert_asset_rejects_unknown_project(server_conn, server_project):
    """项目不存在 → ``PermissionError``（而不是裸的 FOREIGN KEY constraint failed）。"""
    with pytest.raises(PermissionError):
        host_dao.upsert_asset(
            all_scope(), server_conn, "p-not-exist", _IP, "应用服务器", "腾讯云", "", now=_NOW
        )


def test_upsert_asset_rejects_out_of_scope_project(server_conn, server_project):
    """scope 不含该项目 → ``PermissionError``，且**零副作用**。"""
    with pytest.raises(PermissionError):
        host_dao.upsert_asset(
            for_projects([]), server_conn, server_project.slug, _IP,
            "应用服务器", "腾讯云", "", now=_NOW,
        )

    assert _asset_row(server_conn, server_project.slug, _IP) is None


# ---------- insert_metrics ----------

def test_insert_metrics_stores_value_and_text(server_conn, server_project):
    """数值指标与文本指标各存各的列（回归：原实现同样死在 ``SELECT id``）。"""
    saved = host_dao.insert_metrics(
        all_scope(),
        server_conn,
        server_project.slug,
        _IP,
        [("cpu_usage", 23.5, None), ("system_type", None, "CentOS 7.9")],
        now=_NOW,
    )

    assert saved == 2
    assert _metric_rows(server_conn, server_project.slug, _IP) == [
        {
            "metric": "cpu_usage",
            "value": 23.5,
            "text_value": None,
            "collected_at": now_text(_NOW),
        },
        {
            "metric": "system_type",
            "value": None,
            "text_value": "CentOS 7.9",
            "collected_at": now_text(_NOW),
        },
    ]


def test_insert_metrics_autocreates_unknown_asset(server_conn, server_project):
    """采集一台还没登记的主机：自动补一行「未知」，不让指标成为孤儿。"""
    host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _IP, [("cpu_usage", 1.0, None)], now=_NOW
    )

    assert _assets(server_conn, server_project.slug) == [
        {"ip": _IP, "type": "未知", "environment": "未知", "notes": ""}
    ]


def test_insert_metrics_does_not_clobber_existing_asset(server_conn, server_project):
    """已有资产行时，自动补行的分支**不许**覆盖 type/environment/notes。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP,
        "数据库服务器", "自建机房", "别动我", now=_NOW,
    )
    host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _IP, [("cpu_usage", 1.0, None)], now=_LATER
    )

    assert _assets(server_conn, server_project.slug) == [
        {
            "ip": _IP,
            "type": "数据库服务器",
            "environment": "自建机房",
            "notes": "别动我",
        }
    ]
    # 自动补行也不该刷新已有资产的 updated_at
    assert _asset_row(server_conn, server_project.slug, _IP)["updated_at"] == now_text(_NOW)


def test_insert_metrics_accepts_empty_sequence(server_conn, server_project):
    """空序列是合法的"这一轮什么都没采到"，不报错、不插行。"""
    assert host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _IP, [], now=_NOW
    ) == 0
    assert _metric_rows(server_conn, server_project.slug, _IP) == []


def test_insert_metrics_rejects_out_of_scope_project(server_conn, server_project):
    with pytest.raises(PermissionError):
        host_dao.insert_metrics(
            for_projects([]), server_conn, server_project.slug, _IP,
            [("cpu_usage", 1.0, None)], now=_NOW,
        )


# ---------- delete_asset：必须连带删指标 ----------

def test_delete_asset_also_deletes_its_metrics(server_conn, server_project):
    """删主机要把它的指标一起删——两者之间**没有**外键，不能指望 CASCADE。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _IP,
        [("cpu_usage", 1.0, None), ("memory_usage", 2.0, None)], now=_NOW,
    )

    removed, metrics_removed = host_dao.delete_asset(
        all_scope(), server_conn, server_project.slug, _IP
    )

    assert (removed, metrics_removed) == (True, 2)
    assert _asset_row(server_conn, server_project.slug, _IP) is None
    assert _metric_rows(server_conn, server_project.slug, _IP) == []


def test_delete_asset_keeps_other_hosts_metrics(server_conn, server_project):
    """只删指定主机的指标，别的主机不受影响。"""
    for ip in (_IP, _OTHER_IP):
        host_dao.upsert_asset(
            all_scope(), server_conn, server_project.slug, ip, "应用服务器", "腾讯云", "",
            now=_NOW,
        )
        host_dao.insert_metrics(
            all_scope(), server_conn, server_project.slug, ip, [("cpu_usage", 1.0, None)],
            now=_NOW,
        )

    host_dao.delete_asset(all_scope(), server_conn, server_project.slug, _IP)

    assert _metric_rows(server_conn, server_project.slug, _IP) == []
    assert len(_metric_rows(server_conn, server_project.slug, _OTHER_IP)) == 1


def test_delete_asset_missing_returns_false_and_zero(server_conn, server_project):
    assert host_dao.delete_asset(
        all_scope(), server_conn, server_project.slug, _IP
    ) == (False, 0)


def test_delete_asset_rejects_out_of_scope_project(server_conn, server_project):
    """越权时抛 ``PermissionError``，而不是"返回 (False, 0)"——两者必须可区分。"""
    with pytest.raises(PermissionError):
        host_dao.delete_asset(for_projects([]), server_conn, server_project.slug, _IP)


# ---------- 时间戳口径 ----------

def test_timestamps_follow_models_now_text(server_conn, server_project):
    """资产与指标的时间戳都用 ``models.now_text()``（本地时区 + 偏移），不是 UTC 的 ``…Z``。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _IP, [("cpu_usage", 1.0, None)], now=_NOW
    )

    expected = now_text(_NOW)
    assert _asset_row(server_conn, server_project.slug, _IP)["updated_at"] == expected
    assert _metric_rows(server_conn, server_project.slug, _IP)[0]["collected_at"] == expected
    # 带偏移（``+08:00`` 之类）而不是 UTC 的 ``Z``：否则与全仓其它时间戳混在一起没法比
    assert expected.endswith("Z") is False
    assert _asset_row(server_conn, server_project.slug, _IP)["updated_at"].endswith("Z") is False


# ---------- 查询：days 边界 ----------

def test_list_metrics_window_excludes_old_rows(server_conn, server_project):
    """``days`` 是滑动窗口：窗口外的不返回，窗口内的返回。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "",
        now=_NOW - timedelta(days=10),
    )
    host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _IP, [("cpu_usage", 1.0, None)],
        now=_NOW - timedelta(days=10),
    )
    host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _IP, [("cpu_usage", 2.0, None)],
        now=_NOW - timedelta(days=2),
    )

    recent = host_dao.list_metrics(
        all_scope(), server_conn, server_project.slug, _IP, days=7, now=_NOW
    )

    assert [m.value for m in recent] == [2.0]


def test_get_metrics_summary_takes_latest_per_metric(server_conn, server_project):
    """每个 metric 取**最新**一条；文本指标走 text_value。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _IP,
        [("cpu_usage", 1.0, None), ("system_type", None, "CentOS 7.9")], now=_NOW,
    )
    host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _IP, [("cpu_usage", 9.5, None)],
        now=_LATER,
    )

    assert host_dao.get_metrics_summary(all_scope(), server_conn, server_project.slug, _IP) == {
        "cpu_usage": 9.5,
        "system_type": "CentOS 7.9",
    }


def test_same_second_writes_are_broken_by_insert_order(server_conn, server_project):
    """同一秒内写两次（``now_text`` 是秒精度）时，**后插入的**才算最新。

    ``ORDER BY collected_at DESC`` 在并列时顺序未定义，必须先按 ``id DESC`` 破并列——
    否则"同一秒内手工补采一次"会让摘要随机取到旧值（表现为"采集了但数字没变"）。
    """
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _IP, [("cpu_usage", 1.0, None)], now=_NOW
    )
    host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _IP, [("cpu_usage", 7.0, None)], now=_NOW
    )

    assert host_dao.get_metrics_summary(all_scope(), server_conn, server_project.slug, _IP) == {
        "cpu_usage": 7.0
    }
    assert [m.value for m in host_dao.list_metrics(
        all_scope(), server_conn, server_project.slug, _IP, days=7, now=_NOW
    )] == [7.0, 1.0]


# ---------- import_assets：单事务批量导入 ----------

def test_import_assets_inserts_new_rows(server_conn, server_project):
    added, updated = host_dao.import_assets(
        all_scope(),
        server_conn,
        server_project.slug,
        [(_IP, "应用服务器", "腾讯云", "主站"), (_OTHER_IP, "数据库服务器", "腾讯云", "主库")],
        now=_NOW,
    )

    assert (added, updated) == (2, 0)
    assert _assets(server_conn, server_project.slug) == [
        {"ip": _IP, "type": "应用服务器", "environment": "腾讯云", "notes": "主站"},
        {"ip": _OTHER_IP, "type": "数据库服务器", "environment": "腾讯云", "notes": "主库"},
    ]


def test_import_assets_updates_existing_rows_and_counts_them(server_conn, server_project):
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP,
        "未知", "未知", "旧备注", now=_NOW,
    )

    added, updated = host_dao.import_assets(
        all_scope(), server_conn, server_project.slug,
        [(_IP, "应用服务器", "腾讯云", "新备注")], now=_LATER,
    )

    assert (added, updated) == (0, 1)
    assert _assets(server_conn, server_project.slug) == [
        {"ip": _IP, "type": "应用服务器", "environment": "腾讯云", "notes": "新备注"}
    ]
    assert _asset_row(server_conn, server_project.slug, _IP)["updated_at"] == now_text(_LATER)


def test_import_assets_counts_mixed_rows(server_conn, server_project):
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "旧", "旧", "", now=_NOW
    )

    added, updated = host_dao.import_assets(
        all_scope(), server_conn, server_project.slug,
        [(_IP, "应用服务器", "腾讯云", ""), (_OTHER_IP, "数据库服务器", "腾讯云", "")],
        now=_LATER,
    )

    assert (added, updated) == (1, 1)


def test_import_assets_rolls_back_the_whole_batch_on_failure(server_conn, server_project):
    """任一行在 SQL 层失败 ⇒ **整批回滚**（这是"原子"的真实含义）。

    这里用 ``ip=None`` 触发 ``NOT NULL`` 约束；重点是**第一行那台合法的机器也不能留下**。
    """
    with pytest.raises(Exception):
        host_dao.import_assets(
            all_scope(),
            server_conn,
            server_project.slug,
            [(_IP, "应用服务器", "腾讯云", ""), (None, "应用服务器", "腾讯云", "")],
            now=_NOW,
        )

    assert _assets(server_conn, server_project.slug) == []


def test_import_assets_does_not_touch_hosts_absent_from_the_file(server_conn, server_project):
    """导入是"按行 upsert"，**不是**全量替换——没写进文件的主机必须原样保留。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _OTHER_IP,
        "数据库服务器", "腾讯云", "别动我", now=_NOW,
    )

    host_dao.import_assets(
        all_scope(), server_conn, server_project.slug, [(_IP, "应用服务器", "腾讯云", "")],
        now=_LATER,
    )

    assert len(_assets(server_conn, server_project.slug)) == 2
    assert _assets(server_conn, server_project.slug)[1]["notes"] == "别动我"


def test_import_assets_empty_batch_is_a_noop(server_conn, server_project):
    assert host_dao.import_assets(
        all_scope(), server_conn, server_project.slug, [], now=_NOW
    ) == (0, 0)
    assert _assets(server_conn, server_project.slug) == []


def test_import_assets_rejects_unknown_project(server_conn, server_project):
    with pytest.raises(PermissionError):
        host_dao.import_assets(
            all_scope(), server_conn, "p-not-exist", [(_IP, "应用服务器", "腾讯云", "")], now=_NOW
        )


def test_import_assets_rejects_out_of_scope_project(server_conn, server_project):
    with pytest.raises(PermissionError):
        host_dao.import_assets(
            for_projects([]), server_conn, server_project.slug,
            [(_IP, "应用服务器", "腾讯云", "")], now=_NOW,
        )
    assert _assets(server_conn, server_project.slug) == []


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
    assert host_dao.get_asset(all_scope(), server_conn, other.slug, _IP).enabled is True


def test_set_enabled_many_rejects_out_of_scope_project(server_conn, server_project):
    """越权一律 ``PermissionError``，且**零副作用**（与文件里其它按项目取数的函数一致）。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )

    with pytest.raises(PermissionError):
        host_dao.set_enabled_many(
            for_projects([]), server_conn, server_project.slug, [_IP], enabled=False
        )

    assert host_dao.get_asset(all_scope(), server_conn, server_project.slug, _IP).enabled is True


def test_set_enabled_many_counts_matched_rows_even_when_unchanged(server_conn, server_project):
    """幂等口径：再停用一次已停用的主机，返回值仍是命中数，而不是 0（页面按"现在的状态"反馈）。"""
    for ip in (_IP, _OTHER_IP):
        host_dao.upsert_asset(
            all_scope(), server_conn, server_project.slug, ip, "应用服务器", "腾讯云", "",
            now=_NOW,
        )
    assert host_dao.set_enabled_many(
        all_scope(), server_conn, server_project.slug, [_IP, _OTHER_IP], enabled=False
    ) == 2
    # 第二次停用：什么都没变，但仍然"命中 2 台"
    assert host_dao.set_enabled_many(
        all_scope(), server_conn, server_project.slug, [_IP, _OTHER_IP], enabled=False
    ) == 2


def test_set_enabled_many_handles_duplicate_ips_and_refreshes_updated_at(
    server_conn, server_project
):
    """重复 ip 只算一次（``IN`` 匹配一次）；真发生变化时 ``updated_at`` 要刷新。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    assert _asset_row(server_conn, server_project.slug, _IP)["updated_at"] == now_text(_NOW)

    hits = host_dao.set_enabled_many(
        all_scope(), server_conn, server_project.slug, [_IP, _IP], enabled=False, now=_LATER
    )

    assert hits == 1
    assert _asset_row(server_conn, server_project.slug, _IP)["updated_at"] == now_text(_LATER)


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


# ---------- 概览用：最近一次采集时刻 ----------

def test_latest_collected_at_is_none_without_metrics(server_conn, server_project):
    assert host_dao.latest_collected_at(all_scope(), server_conn, server_project.slug) is None


def test_latest_collected_at_returns_the_newest_across_hosts(server_conn, server_project):
    """概览卡上的"上次采集"要取**项目内**最新的一条，而不是某一台主机的。"""
    host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _IP, [("cpu_usage", 1.0, None)], now=_NOW
    )
    host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _OTHER_IP,
        [("cpu_usage", 2.0, None)], now=_LATER,
    )

    assert host_dao.latest_collected_at(
        all_scope(), server_conn, server_project.slug
    ) == now_text(_LATER)


def test_latest_collected_at_is_per_project(server_conn, server_project):
    other = projects_dao.create(all_scope(), server_conn, name="另一个项目")
    host_dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, _IP, [("cpu_usage", 1.0, None)], now=_NOW
    )
    host_dao.insert_metrics(
        all_scope(), server_conn, other.slug, _IP, [("cpu_usage", 2.0, None)], now=_LATER
    )

    assert host_dao.latest_collected_at(
        all_scope(), server_conn, server_project.slug
    ) == now_text(_NOW)


def test_latest_collected_at_rejects_out_of_scope_project(server_conn, server_project):
    with pytest.raises(PermissionError):
        host_dao.latest_collected_at(for_projects([]), server_conn, server_project.slug)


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
    from iims_server.core import secrets as core_secrets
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
        host_dao.get_credential_override(
            for_projects([]), server_conn, server_project.slug, _IP
        )
    with pytest.raises(PermissionError):
        host_dao.delete_credential_override(
            for_projects([]), server_conn, server_project.slug, _IP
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


def test_override_key_path_is_bound_to_its_own_record_id(server_conn, server_project, key):
    """私钥路径必须用 `override_key_record_id`（而不是密码那个）加解密 —— 否则两个字段的
    AAD 混淆不会被任何用例发现（现有用例的 key_path 全是 None）。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    path = "/home/ops/.ssh/id_ed25519"
    _save_override(server_conn, server_project.slug, key, _IP, password="", key_path=path)

    saved = host_dao.get_credential_override(
        all_scope(), server_conn, server_project.slug, _IP
    )
    assert secretstore.decrypt_or_reason(
        saved.key_path_enc, key,
        record_id=host_dao.override_key_record_id(_IP), project_id=server_project.slug,
    ) == (True, path)
    # 用密码的 record_id 解它 → 必须失败（字段 AAD 不乱用）
    assert secretstore.decrypt_or_reason(
        saved.key_path_enc, key,
        record_id=host_dao.override_password_record_id(_IP), project_id=server_project.slug,
    )[0] is False


def test_list_override_ips_ignores_a_both_empty_override_row(server_conn, server_project, key):
    """评审修正：两个密文列都为空串的覆盖行**不算**覆盖，列表页不能打「本机凭据」标记。

    否则列表页说"本机凭据"、详情页说"生效来源 = 项目默认"，同一个问题两个答案。
    """
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key, now=_NOW,
        username="ops", password="", key_path="",
    )

    assert host_dao.list_override_ips(
        all_scope(), server_conn, server_project.slug
    ) == frozenset()
    # 与 resolve_credential 的口径一致：两台"答案"必须相同
    assert host_dao.resolve_credential(
        all_scope(), server_conn, server_project.slug, _IP
    ).source == "none"


def test_list_override_ips_is_isolated_per_project(server_conn, server_project, key):
    """(a) 跨项目隔离：一个项目的列表里不能出现另一个项目的覆盖。"""
    other = projects_dao.create(all_scope(), server_conn, name="另一个项目")
    host_dao.upsert_asset(
        all_scope(), server_conn, other.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    _save_override(server_conn, other.slug, key, _IP)

    assert host_dao.list_override_ips(
        all_scope(), server_conn, server_project.slug
    ) == frozenset()
    assert host_dao.list_override_ips(all_scope(), server_conn, other.slug) == frozenset({_IP})


def test_resolve_credential_reports_none_when_project_default_is_both_empty(
    server_conn, server_project
):
    """(b) 项目级默认存在但两个密文列都是空串 ⇒ 仍视为"没配"（`""` = 没有秘密）。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    host_dao.upsert_credential(
        all_scope(), server_conn, server_project.slug, master_key=None, now=_NOW,
        username="root", password="", key_path="",
    )

    resolved = host_dao.resolve_credential(all_scope(), server_conn, server_project.slug, _IP)

    assert (resolved.source, resolved.credential) == ("none", None)


def test_resolve_credential_uses_an_override_with_only_a_key_path(server_conn, server_project, key):
    """(c) 只配了私钥路径（密码留空）也是"已配置"的覆盖——两个密文列至少一个非空即可。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    _save_override(
        server_conn, server_project.slug, key, _IP,
        password="", key_path="/home/ops/.ssh/id_ed25519",
    )

    resolved = host_dao.resolve_credential(all_scope(), server_conn, server_project.slug, _IP)

    assert resolved.source == "override"


def test_upsert_override_refreshes_username_and_updated_at(server_conn, server_project, key):
    """(d) 第二次 upsert 必须刷新 ``username`` 与 ``updated_at``（不是"只改秘密"）。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    _save_override(server_conn, server_project.slug, key, _IP)

    refreshed = host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key, now=_LATER,
        username="deploy", password=None, key_path=None,
    )

    assert refreshed.username == "deploy"
    assert refreshed.updated_at == now_text(_LATER)


def test_clearing_an_override_does_not_require_a_readable_key(server_conn, server_project, key):
    """(e) 纯清空不该因为密钥文件缺失而失败——"清空"根本不需要密钥。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    _save_override(server_conn, server_project.slug, key, _IP, password="P@ss1")

    cleared = host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP, master_key=None, now=_LATER,
        username="ops", password="", key_path=None,
    )

    assert cleared.password_enc == ""


def test_get_override_for_another_projects_host_returns_none(server_conn, server_project, key):
    """(f) 同一个 ip 在**另一个项目**里有覆盖，也不会串到本项目里来。"""
    other = projects_dao.create(all_scope(), server_conn, name="另一个项目")
    host_dao.upsert_asset(
        all_scope(), server_conn, other.slug, _IP, "应用服务器", "腾讯云", "", now=_NOW
    )
    _save_override(server_conn, other.slug, key, _IP)

    assert host_dao.get_credential_override(
        all_scope(), server_conn, server_project.slug, _IP
    ) is None


# ---------- v7：主机级 SSH 端口 ----------


def test_override_port_defaults_to_22_when_not_set(server_conn, server_project, key):
    """首次写覆盖行**不传** ``port`` → 落库 22（DDL 默认值），读回来也是 22。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "",
        now=_NOW,
    )
    _save_override(server_conn, server_project.slug, key, _IP)
    row = host_dao.get_credential_override(
        all_scope(), server_conn, server_project.slug, _IP
    )
    assert row is not None and row.port == 22


def test_override_port_can_be_set_explicitly(server_conn, server_project, key):
    """``port=2222`` → 落库 2222；二次写入其它字段不传 ``port`` → 2222 保留。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "",
        now=_NOW,
    )
    _save_override(server_conn, server_project.slug, key, _IP)
    host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP,
        master_key=key, now=_NOW,
        username="ops", password="OverrideP@ss", key_path=None, port=2222,
    )
    row = host_dao.get_credential_override(
        all_scope(), server_conn, server_project.slug, _IP
    )
    assert row is not None and row.port == 2222

    # 再次写入，**不传 port**（保留），其它字段也不变
    host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP,
        master_key=key, now=_LATER,
        username="ops", password=None, key_path=None, port=None,
    )
    row = host_dao.get_credential_override(
        all_scope(), server_conn, server_project.slug, _IP
    )
    assert row.port == 2222, "不传 port 应保留现有值"


def test_override_port_none_does_not_clear_existing(server_conn, server_project, key):
    """``port=None`` 显式留空（DAO 调用）→ 与"不传"等价，**不**会清成 22。"""
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "",
        now=_NOW,
    )
    _save_override(server_conn, server_project.slug, key, _IP)
    host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP,
        master_key=key, now=_NOW,
        username="ops", password="OverrideP@ss", key_path=None, port=2222,
    )
    # 再次写入，``port=None`` → 2222 保留
    host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP,
        master_key=key, now=_LATER,
        username="ops", password=None, key_path=None, port=None,
    )
    row = host_dao.get_credential_override(
        all_scope(), server_conn, server_project.slug, _IP
    )
    assert row.port == 2222


def test_project_credential_port_defaults_to_22(server_conn, server_project, key):
    """v8 起项目级默认行也有 ``port`` 列：首次写**不传** ``port`` → 落库 22（DDL 默认）。"""
    _save_project_credential(server_conn, server_project.slug, key, password="ProjectP@ss")
    row = host_dao.get_credential(all_scope(), server_conn, server_project.slug)
    assert row is not None
    assert row.port == 22, "项目级默认行的 port 默认 22"


def test_project_credential_port_can_be_set_and_preserved(server_conn, server_project, key):
    """``port=2222`` → 落库 2222；二次写入其它字段不传 ``port`` → 2222 保留。

    与主机级覆盖端口语义**完全对称**（`test_override_port_can_be_set_explicitly` 的同构用例）。
    """
    host_dao.upsert_credential(
        all_scope(), server_conn, server_project.slug,
        master_key=key, now=_NOW,
        username="root", password="ProjectP@ss", key_path=None, port=2222,
    )
    row = host_dao.get_credential(all_scope(), server_conn, server_project.slug)
    assert row is not None and row.port == 2222

    # 再次写入，**不传 port**（保留），其它字段也不变
    host_dao.upsert_credential(
        all_scope(), server_conn, server_project.slug,
        master_key=key, now=_LATER,
        username="root", password=None, key_path=None, port=None,
    )
    row = host_dao.get_credential(all_scope(), server_conn, server_project.slug)
    assert row.port == 2222, "不传 port 应保留现有值"


def test_resolve_credential_falls_back_to_default_when_override_has_no_secrets(
    server_conn, server_project, key
):
    """覆盖行存在但两个秘密字段都被清空，且 ``port`` 默认 22：``resolve_credential`` 仍判定为
    "无覆盖"→ 回退项目级默认；列表页"本机凭据"标记也不会被打上。
    """
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", "",
        now=_NOW,
    )
    _save_project_credential(server_conn, server_project.slug, key, password="ProjectP@ss")
    # 覆盖行存在，但秘密字段都空
    host_dao.upsert_credential_override(
        all_scope(), server_conn, server_project.slug, _IP,
        master_key=None, now=_NOW,
        username="ops", password="", key_path="",
    )
    resolved = host_dao.resolve_credential(
        all_scope(), server_conn, server_project.slug, _IP
    )
    assert resolved.source == "project", "两个秘密字段都空 → 回退项目级默认"
    assert _IP not in host_dao.list_override_ips(
        all_scope(), server_conn, server_project.slug
    )


# ---------- Task 3（主机主动上报）：读模型与 upsert 的 `collection_method` ----------

def test_asset_carries_collection_method_defaulting_to_ssh(server_conn, server_project):
    """`collection_method` 是**每台主机**的采集方式：默认 ssh（升级后零行为变化）。"""
    slug = server_project.slug
    host_dao.upsert_asset(all_scope(), server_conn, slug, "10.0.0.9", "应用服务器", "腾讯云", "")
    asset = host_dao.get_asset(all_scope(), server_conn, slug, "10.0.0.9")
    assert asset.collection_method == "ssh"

    host_dao.upsert_asset(
        all_scope(), server_conn, slug, "10.0.0.9", "应用服务器", "腾讯云", "",
        collection_method="agent",
    )
    assert host_dao.get_asset(all_scope(), server_conn, slug, "10.0.0.9").collection_method == "agent"

    # `None` = 不改（表单只改 type/environment/notes 时不能顺手把采集方式重置回 ssh）
    host_dao.upsert_asset(all_scope(), server_conn, slug, "10.0.0.9", "数据库服务器", "腾讯云", "")
    asset = host_dao.get_asset(all_scope(), server_conn, slug, "10.0.0.9")
    assert (asset.collection_method, asset.type) == ("agent", "数据库服务器")


# ---------- replace_assets：配置包导入用的整组写入（单事务） ----------


def _rows(*entries):
    """``(ip, type, env, notes, method, enabled)`` 的行列表。"""
    return [
        (ip, "linux", "production", "", "ssh", enabled)
        for ip, enabled in entries
    ]


def test_replace_assets_merge_only_upserts_and_never_deletes(server_conn, server_project):
    """``merge=True``：只 upsert 给定条目，包外的本地主机原样保留。"""
    slug = server_project.slug
    host_dao.replace_assets(
        all_scope(), server_conn, slug, _rows(("10.0.0.1", True)), merge=False,
    )
    host_dao.replace_assets(
        all_scope(), server_conn, slug, _rows(("10.0.0.2", True)), merge=True,
    )
    ips = sorted(a.ip for a in host_dao.list_assets(all_scope(), server_conn, slug))
    assert ips == ["10.0.0.1", "10.0.0.2"]


def test_replace_assets_replace_deletes_only_absent_hosts(server_conn, server_project):
    """``merge=False``：包内 upsert、包外删除（整组替换），且**不动指标历史**。"""
    slug = server_project.slug
    host_dao.replace_assets(
        all_scope(), server_conn, slug,
        _rows(("10.0.0.1", True), ("10.0.0.2", False)), merge=False,
    )
    # 给两台都写上指标（时间序列历史）
    host_dao.insert_metrics(all_scope(), server_conn, slug, "10.0.0.1", [("cpu_cores", 4.0, None)])
    host_dao.insert_metrics(all_scope(), server_conn, slug, "10.0.0.2", [("cpu_cores", 8.0, None)])

    host_dao.replace_assets(
        all_scope(), server_conn, slug, _rows(("10.0.0.1", False)), merge=False,
    )

    assets = {a.ip: a for a in host_dao.list_assets(all_scope(), server_conn, slug)}
    assert sorted(assets) == ["10.0.0.1"], "包外主机应被移除"
    assert assets["10.0.0.1"].enabled is False, "包内的 enabled 应被写入"

    # 指标历史**保留**（导入是配置操作，不该毁掉时序数据）——两台都还在
    kept = server_conn.execute(
        "SELECT ip, COUNT(*) AS n FROM host_metrics WHERE scope = ? GROUP BY ip", (slug,)
    ).fetchall()
    assert {row["ip"]: row["n"] for row in kept} == {"10.0.0.1": 1, "10.0.0.2": 1}


def test_replace_assets_with_empty_list_clears_assets_but_keeps_metrics(
    server_conn, server_project,
):
    """空列表（包权威且没有主机）⇒ 清空资产行，但指标历史保留。"""
    slug = server_project.slug
    host_dao.replace_assets(
        all_scope(), server_conn, slug, _rows(("10.0.0.1", True)), merge=False,
    )
    host_dao.insert_metrics(all_scope(), server_conn, slug, "10.0.0.1", [("cpu_cores", 4.0, None)])

    host_dao.replace_assets(all_scope(), server_conn, slug, [], merge=False)

    assert host_dao.list_assets(all_scope(), server_conn, slug) == []
    assert host_dao.list_metrics(all_scope(), server_conn, slug, "10.0.0.1"), "指标历史保留"


def test_replace_assets_handles_more_hosts_than_sqlite_variable_limit(
    server_conn, server_project,
):
    """主机数超过 SQLite 变量上限也不许炸。

    曾经的写法是 ``DELETE ... WHERE ip NOT IN (?, ?, …)``：占位符个数随主机数线性增长，
    大项目（包上限 5000 条）会撞 "too many SQL variables"。现在按"现存 ip 集合 − 包内 ip 集合"
    逐台删，占位符只有 2 个。
    """
    slug = server_project.slug
    count = 1200  # > SQLite 默认 SQLITE_MAX_VARIABLE_NUMBER
    rows = [(f"10.1.{i // 250}.{i % 250}", "linux", "production", "", "ssh", True)
            for i in range(count)]
    assert host_dao.replace_assets(all_scope(), server_conn, slug, rows, merge=False) == count

    # 再替换成只有前 3 台 ⇒ 其余全部删除，且不报"变量太多"
    kept_rows = rows[:3]
    host_dao.replace_assets(all_scope(), server_conn, slug, kept_rows, merge=False)
    ips = sorted(a.ip for a in host_dao.list_assets(all_scope(), server_conn, slug))
    assert ips == sorted(row[0] for row in kept_rows)


def test_replace_assets_requires_scope_and_existing_project(server_conn, server_project):
    """越权 / 项目不存在都抛 ``PermissionError``（与其它写函数一致，不可区分）。"""
    other = projects_dao.create(all_scope(), server_conn, name="另一个项目")
    with pytest.raises(PermissionError):
        host_dao.replace_assets(
            for_projects([server_project.slug]), server_conn, other.slug,
            _rows(("10.0.0.1", True)), merge=False,
        )
