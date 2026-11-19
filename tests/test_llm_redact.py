# tests/test_llm_redact.py
"""`llm_redact` 两档脱敏的逐键行为（纯函数，全部离线零 I/O）。

口径（规划稿 D3）：``public``（默认保守档）= 黑名单键剥除 + 自由文本键剥除 + 对象名
代称化；``internal``（内网档）= 只剥黑名单键。黑名单是第二道纵深——装配层本就不该
把凭据装进上下文，这里兜底。
"""

from __future__ import annotations

from iims_server.llm_redact import PROFILES, redact


def _context() -> dict:
    return {
        "verdict": "fail",
        "counts": {"应用巡检": {"total": 2, "ok": 1, "fail": 1}},
        "fail_items": [
            {
                "kind": "应用巡检",
                "name": "门户首页",
                "ip": "192.168.1.10",
                "messages": ["连接超时：https://portal.internal.example"],
            }
        ],
        "host_attention": [
            {"ip": "192.168.1.20", "state": "bad", "summary": {"disk_usage": 91.2}},
        ],
        "credential_like": {
            "password": "p@ss",
            "api_key": "sk-xxx",
            "webhook_url": "https://hooks.example/xxx",
        },
        "note": "采集失败说明",
    }


def test_profiles_closed_set():
    assert PROFILES == ("public", "internal")


def test_public_strips_free_text_and_aliases_names():
    redacted, aliases = redact(_context(), profile="public")
    # 自由文本整体剥除（messages / note）——遮不住就不给
    assert "messages" not in redacted["fail_items"][0]
    assert "note" not in redacted
    # 对象名代称化：原值不再出现，代称按「键型前缀 + 顺序编号」
    assert redacted["fail_items"][0]["name"] == "对象-01"
    # 代称编号**按前缀独立计数**：192.168.1.10 是第一个 ip → 主机-01
    assert redacted["fail_items"][0]["ip"] == "主机-01"
    assert redacted["host_attention"][0]["ip"] == "主机-02"
    assert "门户首页" not in str(redacted)
    assert "192.168.1." not in str(redacted)
    # 别名映射只在内存、含全部原值
    assert aliases == {
        "门户首页": "对象-01",
        "192.168.1.10": "主机-01",
        "192.168.1.20": "主机-02",
    }
    # 判定与数值原样保留（模型要靠它们说话）
    assert redacted["verdict"] == "fail"
    assert redacted["host_attention"][0]["summary"] == {"disk_usage": 91.2}


def test_public_repeats_same_alias_for_same_value():
    ctx = {"fail_items": [{"name": "门户首页"}, {"name": "门户首页"}]}
    redacted, aliases = redact(ctx, profile="public")
    assert redacted["fail_items"][0]["name"] == redacted["fail_items"][1]["name"]
    assert aliases == {"门户首页": "对象-01"}


def test_internal_keeps_free_text_and_names():
    redacted, aliases = redact(_context(), profile="internal")
    assert redacted["fail_items"][0]["messages"] == [
        "连接超时：https://portal.internal.example"
    ]
    assert redacted["fail_items"][0]["name"] == "门户首页"
    assert redacted["note"] == "采集失败说明"
    assert aliases == {}


def test_denylist_stripped_in_both_profiles():
    for profile in PROFILES:
        redacted, _ = redact(_context(), profile=profile)
        assert "credential_like" not in redacted or redacted.get("credential_like") == {}


def test_denylist_matches_substring_case_insensitive():
    ctx = {"Password": "x", "db_password_enc": "y", "AUTHORIZATION": "z", "keep_me": 1}
    for profile in PROFILES:
        redacted, _ = redact(ctx, profile=profile)
        assert redacted == {"keep_me": 1}


def test_public_scrubs_ipv4_in_leaf_string_values():
    """值级兜底（评审 2026-11-19）：metrics 值里藏地址也出不了网；版本号/端口不误伤。"""
    ctx = {
        "metrics": {
            "主FE": "10.0.0.1:9010",
            "版本": "8.4.6",           # 三段点分，不是 IPv4
            "内核": "5.15.0-88-generic",  # 三段，不匹配
        },
        "counts": {"fail": 2},
        "note_text": "联系 192.168.1.1 处理",
    }
    redacted, _ = redact(ctx, profile="public")
    assert redacted["metrics"]["主FE"] == "「IP已隐去」:9010"
    assert redacted["metrics"]["版本"] == "8.4.6"
    assert redacted["metrics"]["内核"] == "5.15.0-88-generic"
    assert "192.168." not in str(redacted)
    assert "10.0.0." not in str(redacted)
    # internal 档保留原值（内网数据不出网）
    internal_redacted, _ = redact(ctx, profile="internal")
    assert internal_redacted["metrics"]["主FE"] == "10.0.0.1:9010"


def test_input_not_mutated_and_unknown_profile_falls_back_public():
    ctx = _context()
    snapshot = str(ctx)
    redacted, _ = redact(ctx, profile="bogus")
    assert str(ctx) == snapshot, "入参被原地改动了"
    assert "门户首页" not in str(redacted), "未知档位必须回落保守档"
