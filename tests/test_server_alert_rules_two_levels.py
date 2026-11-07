# tests/test_server_alert_rules_two_levels.py
"""v1.1.2 告警规则设置：迁移 19 + DAO 改造 + 引擎阈值联动。

覆盖验收标准：
- AC6：阈值联动（自定义阈值影响 check_host_alerts）
- AC9：迁移（v18 库含单档自定义规则，升级后保留且可写另一档）
- AC10：全量离线测试通过

约束（AGENTS.md §2）：不连真实库、不发真实网络请求。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

import pytest

from iims_server import db
from iims_server.dao import alert_rules as rules_dao
from iims_server.dao.scope import all_scope, internal_scope


# ---------- 辅助函数 ----------


def _migrated(tmp_path) -> sqlite3.Connection:
    """创建并迁移到最新版本的数据库连接。"""
    conn = db.connect(tmp_path / "iims.db")
    db.migrate(conn)
    return conn


def _insert_project(conn, slug: str) -> None:
    """插入一个项目（走 SQL，不依赖 projects_dao）。"""
    stamp = "2026-11-05T10:00:00+08:00"
    conn.execute(
        "INSERT INTO project(slug, project_id, name, created_at, updated_at) VALUES (?,?,?,?,?)",
        (slug, f"pid-{slug}", slug, stamp, stamp),
    )


# ---------- AC9：迁移升级用例 ----------


class TestMigration19:
    """迁移 19：alert_rules 唯一约束从 (scope, metric) 改为 (scope, metric, level)。"""

    def test_upgrade_preserves_existing_rules(self, tmp_path):
        """v18 库含一条单档自定义规则，升级后该规则保留且档位不变。"""
        # 建库并迁移到 v18
        conn = db.connect(tmp_path / "iims.db")
        assert db.migrate(conn, target=18) == 18
        _insert_project(conn, "p-0001")

        # 插入一条旧格式的规则（v18 的约束是 UNIQUE(scope, metric)）
        stamp = "2026-11-05T10:00:00+08:00"
        conn.execute(
            """INSERT INTO alert_rules
               (scope, metric, threshold, level, enabled, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            ("p-0001", "disk_usage", 85.0, "critical", 1, stamp, stamp),
        )
        conn.commit()

        # 验证旧数据存在
        row = conn.execute(
            "SELECT threshold, level FROM alert_rules WHERE scope='p-0001' AND metric='disk_usage'"
        ).fetchone()
        assert row["threshold"] == 85.0
        assert row["level"] == "critical"

        # 升级到最新版本（v21，包含 schedule_frequency 和 notified_at 迁移）
        assert db.migrate(conn) == 21

        # 验证旧数据保留
        row = conn.execute(
            "SELECT threshold, level FROM alert_rules WHERE scope='p-0001' AND metric='disk_usage'"
        ).fetchone()
        assert row["threshold"] == 85.0
        assert row["level"] == "critical"

        conn.close()

    def test_upgrade_allows_second_level(self, tmp_path):
        """升级后可再写入另一档（warning），两档共存。"""
        conn = db.connect(tmp_path / "iims.db")
        assert db.migrate(conn, target=18) == 18
        _insert_project(conn, "p-0001")

        stamp = "2026-11-05T10:00:00+08:00"
        conn.execute(
            """INSERT INTO alert_rules
               (scope, metric, threshold, level, enabled, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            ("p-0001", "disk_usage", 85.0, "critical", 1, stamp, stamp),
        )
        conn.commit()

        # 升级到最新版本（v21，包含 schedule_frequency 和 notified_at 迁移）
        assert db.migrate(conn) == 21

        # 现在可以写入 warning 档
        conn.execute(
            """INSERT INTO alert_rules
               (scope, metric, threshold, level, enabled, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            ("p-0001", "disk_usage", 75.0, "warning", 1, stamp, stamp),
        )
        conn.commit()

        # 验证两档共存
        rows = conn.execute(
            "SELECT level, threshold FROM alert_rules WHERE scope='p-0001' AND metric='disk_usage'"
            " ORDER BY level"
        ).fetchall()
        assert len(rows) == 2
        assert rows[0]["level"] == "critical"
        assert rows[0]["threshold"] == 85.0
        assert rows[1]["level"] == "warning"
        assert rows[1]["threshold"] == 75.0

        conn.close()

    def test_upgrade_is_idempotent(self, tmp_path):
        """重复迁移不报错。"""
        conn = _migrated(tmp_path)
        assert db.migrate(conn) == db.SCHEMA_VERSION
        conn.close()


# ---------- DAO 函数用例 ----------


class TestAlertRulesDAO:
    """dao/alert_rules.py 新函数签名与行为。"""

    def test_get_rule_requires_level(self, server_conn, server_project):
        """get_rule 必须传 level 参数。"""
        # 无规则时返回 None
        rule = rules_dao.get_rule(
            all_scope(), server_conn, server_project.slug, "disk_usage", "critical"
        )
        assert rule is None

    def test_set_rule_with_level(self, server_conn, server_project):
        """set_rule 必须传 level 参数，写入后读取一致。"""
        rule = rules_dao.set_rule(
            all_scope(),
            server_conn,
            server_project.slug,
            "disk_usage",
            threshold=85.0,
            level="critical",
        )
        assert rule.threshold == 85.0
        assert rule.level == "critical"

        # 读取
        fetched = rules_dao.get_rule(
            all_scope(), server_conn, server_project.slug, "disk_usage", "critical"
        )
        assert fetched is not None
        assert fetched.threshold == 85.0

    def test_set_rule_upsert_same_level(self, server_conn, server_project):
        """同一指标同一档位 UPSERT：后写覆盖前写。"""
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=85.0, level="critical",
        )
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=88.0, level="critical",
        )
        rule = rules_dao.get_rule(
            all_scope(), server_conn, server_project.slug, "disk_usage", "critical"
        )
        assert rule.threshold == 88.0

    def test_set_rule_two_levels_coexist(self, server_conn, server_project):
        """同一指标两档共存：warning 和 critical 各一行。"""
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=75.0, level="warning",
        )
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=85.0, level="critical",
        )
        warn = rules_dao.get_rule(
            all_scope(), server_conn, server_project.slug, "disk_usage", "warning"
        )
        crit = rules_dao.get_rule(
            all_scope(), server_conn, server_project.slug, "disk_usage", "critical"
        )
        assert warn.threshold == 75.0
        assert crit.threshold == 85.0

    def test_list_rules_returns_both_levels(self, server_conn, server_project):
        """list_rules 返回按 metric + level 排序的列表，一个指标最多两行。"""
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=75.0, level="warning",
        )
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=85.0, level="critical",
        )
        rules = rules_dao.list_rules(all_scope(), server_conn, server_project.slug)
        assert len(rules) == 2
        assert rules[0].metric == "disk_usage"
        assert rules[0].level == "critical"  # 排序：critical < warning
        assert rules[1].metric == "disk_usage"
        assert rules[1].level == "warning"

    def test_delete_metric_rules_removes_both_levels(self, server_conn, server_project):
        """delete_metric_rules 删除指定指标的全部自定义规则（两档一起删）。"""
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=75.0, level="warning",
        )
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=85.0, level="critical",
        )
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "memory_usage", threshold=85.0, level="critical",
        )

        # 删除 disk_usage 的两档
        deleted = rules_dao.delete_metric_rules(
            all_scope(), server_conn, server_project.slug, "disk_usage"
        )
        assert deleted == 2

        # disk_usage 规则没了
        assert rules_dao.get_rule(
            all_scope(), server_conn, server_project.slug, "disk_usage", "warning"
        ) is None
        assert rules_dao.get_rule(
            all_scope(), server_conn, server_project.slug, "disk_usage", "critical"
        ) is None

        # memory_usage 规则还在
        assert rules_dao.get_rule(
            all_scope(), server_conn, server_project.slug, "memory_usage", "critical"
        ) is not None

    def test_get_threshold_custom_overrides_default(self, server_conn, server_project):
        """get_threshold：自定义优先，否则用默认值。"""
        # 无自定义时返回默认值
        assert rules_dao.get_threshold(
            all_scope(), server_conn, server_project.slug, "disk_usage", "critical"
        ) == 90.0
        assert rules_dao.get_threshold(
            all_scope(), server_conn, server_project.slug, "disk_usage", "warning"
        ) == 70.0

        # 写入自定义
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=85.0, level="critical",
        )
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=75.0, level="warning",
        )

        # 自定义优先
        assert rules_dao.get_threshold(
            all_scope(), server_conn, server_project.slug, "disk_usage", "critical"
        ) == 85.0
        assert rules_dao.get_threshold(
            all_scope(), server_conn, server_project.slug, "disk_usage", "warning"
        ) == 75.0

    def test_get_threshold_disabled_rule_falls_back_to_default(
        self, server_conn, server_project
    ):
        """enabled=0 的规则不生效，回落默认值。"""
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=85.0, level="critical", enabled=False,
        )
        # enabled=0 → 回落默认
        assert rules_dao.get_threshold(
            all_scope(), server_conn, server_project.slug, "disk_usage", "critical"
        ) == 90.0


# ---------- set_rules 批量写入用例 ----------


class TestSetRulesBatch:
    """set_rules：单事务批量 UPSERT，任一行非法则整体不落库。"""

    def test_set_rules_writes_six_rows_in_one_transaction(self, server_conn, server_project):
        """六行全写入（三指标 × 两档）。"""
        rules = {
            "disk_usage": {"warning": 75.0, "critical": 85.0},
            "memory_usage": {"warning": 80.0, "critical": 90.0},
            "cpu_usage": {"warning": 70.0, "critical": 85.0},
        }
        count = rules_dao.set_rules(
            all_scope(), server_conn, server_project.slug, rules
        )
        assert count == 6

        # 验证六行都写入
        all_rules = rules_dao.list_rules(all_scope(), server_conn, server_project.slug)
        assert len(all_rules) == 6

        # 验证具体值
        disk_warn = rules_dao.get_rule(
            all_scope(), server_conn, server_project.slug, "disk_usage", "warning"
        )
        assert disk_warn.threshold == 75.0
        disk_crit = rules_dao.get_rule(
            all_scope(), server_conn, server_project.slug, "disk_usage", "critical"
        )
        assert disk_crit.threshold == 85.0

    def test_set_rules_upsert_overwrites_existing(self, server_conn, server_project):
        """重复调用 set_rules 会覆盖已有值（UPSERT 语义）。"""
        rules = {"disk_usage": {"warning": 75.0, "critical": 85.0}}
        rules_dao.set_rules(all_scope(), server_conn, server_project.slug, rules)

        # 覆盖
        rules2 = {"disk_usage": {"warning": 78.0, "critical": 88.0}}
        count = rules_dao.set_rules(all_scope(), server_conn, server_project.slug, rules2)
        assert count == 2

        disk_warn = rules_dao.get_rule(
            all_scope(), server_conn, server_project.slug, "disk_usage", "warning"
        )
        assert disk_warn.threshold == 78.0

    def test_set_rules_invalid_level_raises_and_rolls_back(self, server_conn, server_project):
        """level 非法时抛 ValueError，整体不落库。"""
        # 先写入一条合法规则
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=80.0, level="critical",
        )

        # 尝试批量写入，其中一行 level 非法
        rules = {
            "disk_usage": {"warning": 75.0, "critical": 85.0},
            "memory_usage": {"warning": 80.0, "bad_level": 90.0},  # 非法
        }
        with pytest.raises(ValueError, match="告警级别必须是"):
            rules_dao.set_rules(all_scope(), server_conn, server_project.slug, rules)

        # 验证：批量写入失败后，之前的合法规则仍在，但新规则一行都没写入
        all_rules = rules_dao.list_rules(all_scope(), server_conn, server_project.slug)
        assert len(all_rules) == 1  # 只有之前 set_rule 写入的那条
        assert all_rules[0].metric == "disk_usage"
        assert all_rules[0].level == "critical"

    def test_set_rules_threshold_out_of_range_rolls_back(self, server_conn, server_project):
        """阈值超出 0–100 时抛 ValueError，整体不落库。"""
        rules = {
            "disk_usage": {"warning": 75.0, "critical": 85.0},
            "memory_usage": {"warning": 150.0, "critical": 90.0},  # 超出范围
        }
        with pytest.raises(ValueError, match="阈值必须在 0-100 之间"):
            rules_dao.set_rules(all_scope(), server_conn, server_project.slug, rules)

        # 验证：一行都没写入
        all_rules = rules_dao.list_rules(all_scope(), server_conn, server_project.slug)
        assert len(all_rules) == 0

    def test_set_rules_non_numeric_threshold_raises(self, server_conn, server_project):
        """阈值非数字时抛 ValueError。"""
        rules = {"disk_usage": {"warning": "abc", "critical": 85.0}}
        with pytest.raises(ValueError, match="阈值必须是数字"):
            rules_dao.set_rules(all_scope(), server_conn, server_project.slug, rules)


# ---------- AC6：告警引擎阈值联动 ----------


class TestAlertEngineThresholdIntegration:
    """alert_engine.check_host_alerts 使用新的 get_threshold 签名。"""

    def test_custom_threshold_affects_alert_trigger(self, server_conn, server_project):
        """把磁盘配成 80/95 后，磁盘 92% 触发 warning、96% 触发 critical、79% 不触发。"""
        from iims_server import alert_engine

        # 设置自定义阈值：warning=80, critical=95
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=80.0, level="warning",
        )
        rules_dao.set_rule(
            all_scope(), server_conn, server_project.slug,
            "disk_usage", threshold=95.0, level="critical",
        )

        # 79% 不触发
        triggers = alert_engine.check_host_alerts(
            internal_scope(),
            server_conn,
            server_project.slug,
            {"ip": "10.0.0.1", "summary": {"disk_usage": 79.0}},
        )
        assert len(triggers) == 0

        # 92% 触发 warning
        triggers = alert_engine.check_host_alerts(
            internal_scope(),
            server_conn,
            server_project.slug,
            {"ip": "10.0.0.1", "summary": {"disk_usage": 92.0}},
        )
        assert len(triggers) == 1
        assert triggers[0].level == "warning"
        assert triggers[0].threshold == 80.0

        # 96% 触发 critical
        triggers = alert_engine.check_host_alerts(
            internal_scope(),
            server_conn,
            server_project.slug,
            {"ip": "10.0.0.1", "summary": {"disk_usage": 96.0}},
        )
        assert len(triggers) == 1
        assert triggers[0].level == "critical"
        assert triggers[0].threshold == 95.0

    def test_default_threshold_when_no_custom(self, server_conn, server_project):
        """无自定义时使用代码默认值。"""
        from iims_server import alert_engine

        # 磁盘 69% 不触发（默认 warning=70, critical=90）
        triggers = alert_engine.check_host_alerts(
            internal_scope(),
            server_conn,
            server_project.slug,
            {"ip": "10.0.0.1", "summary": {"disk_usage": 69.0}},
        )
        assert len(triggers) == 0

        # 磁盘 70% 触发 warning（默认 warning=70）
        triggers = alert_engine.check_host_alerts(
            internal_scope(),
            server_conn,
            server_project.slug,
            {"ip": "10.0.0.1", "summary": {"disk_usage": 70.0}},
        )
        assert len(triggers) == 1
        assert triggers[0].level == "warning"
        assert triggers[0].threshold == 70.0

        # 磁盘 90% 触发 critical（默认 critical=90）
        triggers = alert_engine.check_host_alerts(
            internal_scope(),
            server_conn,
            server_project.slug,
            {"ip": "10.0.0.1", "summary": {"disk_usage": 90.0}},
        )
        assert len(triggers) == 1
        assert triggers[0].level == "critical"
        assert triggers[0].threshold == 90.0
