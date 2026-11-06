#!/usr/bin/env python3
"""
告警规则设置验收测试脚本
覆盖 AC3-AC7 的端到端验证
"""
import sys
import sqlite3
from pathlib import Path
from datetime import datetime

# 添加项目路径
sys.path.insert(0, str(Path(__file__).parent / ".worktrees/feat/alert-rules-page-20261105-182316-fe"))

from iims_server.dao import alert_rules, audit as audit_dao
from iims_server import db
from iims_server.dao.scope import all_scope


def setup_test_db():
    """创建测试数据库并迁移到最新版本"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    db.migrate(conn)
    return conn


def create_test_project(conn):
    """创建测试项目"""
    cursor = conn.cursor()
    cursor.execute(
        """INSERT INTO project (slug, project_id, name, customer, note, enabled, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        ("test-project", "test-project-id", "测试项目", "", "", 1, "2026-11-05T00:00:00", "2026-11-05T00:00:00")
    )
    conn.commit()
    return "test-project"


def test_ac3_save_valid_values(conn, project_id):
    """AC3: 保存合法值后数据库写入正确 + 审计日志"""
    print("\n=== AC3: 保存合法值 ===")
    scope = all_scope()
    
    # 准备保存数据
    rules = {
        "disk_usage": {"warning": 75.0, "critical": 92.0},
        "memory_usage": {"warning": 82.0, "critical": 95.0},
        "cpu_usage": {"warning": 70.0, "critical": 88.0},
    }
    
    # 调用 set_rules
    rows_written = alert_rules.set_rules(scope, conn, project_id, rules, enabled=True)
    
    # 验证写入行数
    assert rows_written == 6, f"期望写入 6 行，实际写入 {rows_written} 行"
    print(f"✓ 写入行数正确: {rows_written}")
    
    # 验证数据库内容
    cursor = conn.cursor()
    cursor.execute(
        "SELECT metric, level, threshold FROM alert_rules WHERE scope = ? ORDER BY metric, level",
        (project_id,)
    )
    db_rows = [(row["metric"], row["level"], row["threshold"]) for row in cursor.fetchall()]
    
    expected = [
        ("cpu_usage", "critical", 88.0),
        ("cpu_usage", "warning", 70.0),
        ("disk_usage", "critical", 92.0),
        ("disk_usage", "warning", 75.0),
        ("memory_usage", "critical", 95.0),
        ("memory_usage", "warning", 82.0),
    ]
    
    assert db_rows == expected, f"数据库内容不匹配:\n期望: {expected}\n实际: {db_rows}"
    print(f"✓ 数据库内容正确: {len(db_rows)} 行")
    
    # 验证审计日志
    cursor.execute(
        "SELECT action, object_type, object_id, project_id, detail_json FROM audit_log WHERE action = 'set_alert_rules' ORDER BY id DESC LIMIT 1"
    )
    audit_row = cursor.fetchone()
    assert audit_row is not None, "未找到 set_alert_rules 审计记录"
    assert audit_row["object_type"] == "project"
    assert audit_row["object_id"] == project_id
    assert audit_row["project_id"] == project_id
    
    import json
    detail = json.loads(audit_row["detail_json"])
    assert detail == rules, f"审计 detail 不匹配:\n期望: {rules}\n实际: {detail}"
    print(f"✓ 审计日志正确")
    
    return True


def test_ac4_invalid_inputs(conn, project_id):
    """AC4: 非法输入被拒绝，不落库，无审计"""
    print("\n=== AC4: 非法输入拒绝 ===")
    scope = all_scope()
    
    # 记录当前数据库状态
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) as cnt FROM alert_rules WHERE scope = ?", (project_id,))
    initial_count = cursor.fetchone()["cnt"]
    
    cursor.execute("SELECT COUNT(*) as cnt FROM audit_log WHERE action = 'set_alert_rules'")
    initial_audit_count = cursor.fetchone()["cnt"]
    
    # 测试 1: warning >= critical
    print("测试 1: warning >= critical")
    try:
        rules = {"disk_usage": {"warning": 90.0, "critical": 80.0}}
        alert_rules.set_rules(scope, conn, project_id, rules)
        print("✗ 应该抛出 ValueError")
        return False
    except ValueError as e:
        print(f"✓ 正确拒绝: {e}")
    
    # 测试 2: 超出 0-100 范围
    print("测试 2: 超出 0-100 范围")
    try:
        rules = {"disk_usage": {"warning": -5.0, "critical": 90.0}}
        alert_rules.set_rules(scope, conn, project_id, rules)
        print("✗ 应该抛出 ValueError")
        return False
    except ValueError as e:
        print(f"✓ 正确拒绝: {e}")
    
    # 测试 3: 非法 level
    print("测试 3: 非法 level")
    try:
        rules = {"disk_usage": {"invalid_level": 70.0, "critical": 90.0}}
        alert_rules.set_rules(scope, conn, project_id, rules)
        print("✗ 应该抛出 ValueError")
        return False
    except ValueError as e:
        print(f"✓ 正确拒绝: {e}")
    
    # 验证数据库未变化
    cursor.execute("SELECT COUNT(*) as cnt FROM alert_rules WHERE scope = ?", (project_id,))
    final_count = cursor.fetchone()["cnt"]
    assert final_count == initial_count, f"数据库行数变化: {initial_count} -> {final_count}"
    print(f"✓ 数据库未变化: {final_count} 行")
    
    # 验证无新审计记录
    cursor.execute("SELECT COUNT(*) as cnt FROM audit_log WHERE action = 'set_alert_rules'")
    final_audit_count = cursor.fetchone()["cnt"]
    assert final_audit_count == initial_audit_count, f"审计记录数变化: {initial_audit_count} -> {final_audit_count}"
    print(f"✓ 无新审计记录")
    
    return True


def test_ac5_reset_default(conn, project_id):
    """AC5: 恢复默认删除该指标两行 + 审计日志"""
    print("\n=== AC5: 恢复默认 ===")
    scope = all_scope()
    
    # 先确保有 disk_usage 的自定义规则
    cursor = conn.cursor()
    cursor.execute(
        "SELECT COUNT(*) as cnt FROM alert_rules WHERE scope = ? AND metric = 'disk_usage'",
        (project_id,)
    )
    initial_count = cursor.fetchone()["cnt"]
    assert initial_count == 2, f"期望 disk_usage 有 2 行，实际 {initial_count} 行"
    print(f"✓ 初始 disk_usage 规则数: {initial_count}")
    
    # 调用 delete_metric_rules
    deleted = alert_rules.delete_metric_rules(scope, conn, project_id, "disk_usage")
    assert deleted == 2, f"期望删除 2 行，实际删除 {deleted} 行"
    print(f"✓ 删除行数正确: {deleted}")
    
    # 验证 disk_usage 规则已删除
    cursor.execute(
        "SELECT COUNT(*) as cnt FROM alert_rules WHERE scope = ? AND metric = 'disk_usage'",
        (project_id,)
    )
    final_count = cursor.fetchone()["cnt"]
    assert final_count == 0, f"期望 disk_usage 0 行，实际 {final_count} 行"
    print(f"✓ disk_usage 规则已删除")
    
    # 验证其他指标未受影响
    cursor.execute(
        "SELECT COUNT(*) as cnt FROM alert_rules WHERE scope = ? AND metric != 'disk_usage'",
        (project_id,)
    )
    other_count = cursor.fetchone()["cnt"]
    assert other_count == 4, f"期望其他指标 4 行，实际 {other_count} 行"
    print(f"✓ 其他指标未受影响: {other_count} 行")
    
    # 验证审计日志
    cursor.execute(
        "SELECT action, detail_json FROM audit_log WHERE action = 'reset_alert_rules' ORDER BY id DESC LIMIT 1"
    )
    audit_row = cursor.fetchone()
    assert audit_row is not None, "未找到 reset_alert_rules 审计记录"
    
    import json
    detail = json.loads(audit_row["detail_json"])
    assert detail == {"metric": "disk_usage"}, f"审计 detail 不匹配: {detail}"
    print(f"✓ 审计日志正确")
    
    return True


def test_ac6_threshold_integration(conn, project_id):
    """AC6: 阈值联动 - alert_engine 使用自定义阈值"""
    print("\n=== AC6: 阈值联动 ===")
    from iims_server import alert_engine
    
    # 设置自定义阈值
    scope = all_scope()
    rules = {
        "disk_usage": {"warning": 80.0, "critical": 95.0},
        "memory_usage": {"warning": 82.0, "critical": 95.0},
        "cpu_usage": {"warning": 70.0, "critical": 88.0},
    }
    alert_rules.set_rules(scope, conn, project_id, rules)
    print(f"✓ 已设置自定义阈值")
    
    # 测试 1: 92% 触发 warning
    host_summary = {
        "summary": {
            "disk_usage": 92.0,
            "memory_usage": 50.0,
            "cpu_usage": 50.0,
        }
    }
    triggers = alert_engine.check_host_alerts(scope, conn, project_id, host_summary)
    assert len(triggers) == 1, f"期望 1 个触发，实际 {len(triggers)} 个"
    assert triggers[0].metric == "disk_usage"
    assert triggers[0].level == "warning"
    assert triggers[0].value == 92.0
    assert triggers[0].threshold == 80.0
    print(f"✓ 92% 触发 warning (阈值 80.0)")
    
    # 测试 2: 96% 触发 critical
    host_summary["summary"]["disk_usage"] = 96.0
    triggers = alert_engine.check_host_alerts(scope, conn, project_id, host_summary)
    assert len(triggers) == 1
    assert triggers[0].level == "critical"
    assert triggers[0].threshold == 95.0
    print(f"✓ 96% 触发 critical (阈值 95.0)")
    
    # 测试 3: 79% 不触发
    host_summary["summary"]["disk_usage"] = 79.0
    triggers = alert_engine.check_host_alerts(scope, conn, project_id, host_summary)
    disk_triggers = [t for t in triggers if t.metric == "disk_usage"]
    assert len(disk_triggers) == 0, f"期望 0 个 disk_usage 触发，实际 {len(disk_triggers)} 个"
    print(f"✓ 79% 不触发")
    
    return True


def test_ac7_historical_records_unchanged(conn, project_id):
    """AC7: 历史 alert_records 不被回填或改写"""
    print("\n=== AC7: 历史告警不变 ===")
    
    # 插入一条历史告警记录
    cursor = conn.cursor()
    cursor.execute(
        """INSERT INTO alert_records (scope, ip, metric, value, threshold, level, triggered_at, notified, suppressed, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (project_id, "192.168.1.1", "disk_usage", 85.0, 70.0, "warning", "2026-11-04T00:00:00", 0, 0, "pending")
    )
    conn.commit()
    
    # 记录原始 threshold
    cursor.execute(
        "SELECT threshold FROM alert_records WHERE scope = ? AND metric = 'disk_usage' AND ip = '192.168.1.1'",
        (project_id,)
    )
    original_threshold = cursor.fetchone()["threshold"]
    assert original_threshold == 70.0
    print(f"✓ 历史告警原始 threshold: {original_threshold}")
    
    # 修改自定义阈值
    scope = all_scope()
    rules = {"disk_usage": {"warning": 80.0, "critical": 95.0}}
    alert_rules.set_rules(scope, conn, project_id, rules)
    
    # 验证历史告警 threshold 未变
    cursor.execute(
        "SELECT threshold FROM alert_records WHERE scope = ? AND metric = 'disk_usage' AND ip = '192.168.1.1'",
        (project_id,)
    )
    final_threshold = cursor.fetchone()["threshold"]
    assert final_threshold == original_threshold, f"历史告警 threshold 被修改: {original_threshold} -> {final_threshold}"
    print(f"✓ 历史告警 threshold 未变: {final_threshold}")
    
    return True


def main():
    """主测试流程"""
    print("=" * 60)
    print("告警规则设置验收测试")
    print("=" * 60)
    
    conn = setup_test_db()
    project_id = create_test_project(conn)
    
    results = {}
    
    try:
        results["AC3"] = test_ac3_save_valid_values(conn, project_id)
    except Exception as e:
        print(f"✗ AC3 失败: {e}")
        results["AC3"] = False
    
    try:
        results["AC4"] = test_ac4_invalid_inputs(conn, project_id)
    except Exception as e:
        print(f"✗ AC4 失败: {e}")
        results["AC4"] = False
    
    try:
        results["AC5"] = test_ac5_reset_default(conn, project_id)
    except Exception as e:
        print(f"✗ AC5 失败: {e}")
        results["AC5"] = False
    
    try:
        results["AC6"] = test_ac6_threshold_integration(conn, project_id)
    except Exception as e:
        print(f"✗ AC6 失败: {e}")
        results["AC6"] = False
    
    try:
        results["AC7"] = test_ac7_historical_records_unchanged(conn, project_id)
    except Exception as e:
        print(f"✗ AC7 失败: {e}")
        results["AC7"] = False
    
    conn.close()
    
    print("\n" + "=" * 60)
    print("测试结果汇总")
    print("=" * 60)
    for ac, passed in results.items():
        status = "✓ 通过" if passed else "✗ 失败"
        print(f"{ac}: {status}")
    
    all_passed = all(results.values())
    print("=" * 60)
    if all_passed:
        print("全部通过!")
        return 0
    else:
        print("存在失败项")
        return 1


if __name__ == "__main__":
    sys.exit(main())
