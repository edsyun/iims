# tests/test_k8s_fixture_inventory.py
"""判定必需冻结件的入库清单守卫（D17/B15，`TC-ENV-21` 的机器断言形态）。

判据一句话：**凡被判定/回归/负向/报告用例锚定为输入的文件，必须在仓库里**——
缺件 fail 并列名，不许 skip，更不许运行时从协作区拷贝（那会造出绕过守卫的
第二条路径）。与之成对的是反向半句：**弃用件不许被任何源码引用**
（`TC-ENV-20`），一个管"不许少件"，一个管"不许读弃用件"。

三条断言各自钉什么：

1. **存在 + git tracked**：清单按仓库实际路径写死，可被 CI 直接导出比对；
2. **守卫覆盖面 == 清单**：脱敏守卫的调用 glob 同时含 `*.json` 与 `*.md`
   （manifest 落 `tests/fixtures/` 正是为了让这条 glob 名实相符——它的入库理由
   不是"文档"，是 `TC-ENV-17` 来源分级断言的输入）；`selfsigned.*` 显式放行、
   列名说话，不许靠通配吃掉；
3. **弃用件引用扫描**：全仓源码里出现弃用文件名（本文件用拼接构造，不自我引爆）
   即红。

外加一条端到端：对全清单实际跑一遍脱敏守卫，rc 必须为 0；无参调用必须为 2
（"请勿顺手修成 0" 的三档语义在这里也有回执）。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"
GUARD = Path(__file__).parent / "support" / "fixture_mask_guard.py"
REPO_ROOT = Path(__file__).resolve().parent.parent

#: 判定必需冻结件 = 7 份样本 + 1 份 manifest（D17/B15 计数口径，路径即 CI 可导出口径）。
REQUIRED_FROZEN: frozenset[str] = frozenset({
    "k8s-inspection-fixture-endpointslices-verbatim.json",
    "k8s-inspection-fixture-endpointslices-synthetic-d3d4.json",
    "k8s-inspection-fixture-prometheus-k11-increase24h.json",
    "k8s-inspection-fixture-prometheus-k23-volume-stats.json",
    "k8s-inspection-fixture-redis-node0-crashstate.json",
    "k8s-inspection-fixture-redis-node0-postrebuild.json",
    "k8s-inspection-fixture-events-backoff-redis-node0.json",
    "k8s-inspection-fixture-manifest.md",
    "k8s-inspection-p0-items.json",
})

#: 与 K8s 巡检无关但合法在库的既有测试件——**显式列出**，不走通配豁免。
LEGACY_ALLOWED: frozenset[str] = frozenset({"selfsigned.crt", "selfsigned.key"})

#: 弃用件名的拼接构造：本文件也守引用扫描，避免自我引爆 `TC-ENV-20`。
DEPRECATED_MARKER = "k17" + "-forms"


def _scan_targets() -> set[str]:
    """守卫实际会扫的文件集合（glob 形态与 `TC-ENV-18` 第①条同构：json + md）。"""
    return {p.name for p in FIXTURES.glob("*.json")} | {p.name for p in FIXTURES.glob("*.md")}


def test_required_frozen_files_present_and_tracked():
    # D26 空集防线（seq=401 裁）：missing/untracked 由清单遍历算出，删空清单=双双假绿
    assert REQUIRED_FROZEN, "必需冻结件清单为空本身就是红灯（清单被删空 ≠ 覆盖完成）"
    missing = sorted(name for name in REQUIRED_FROZEN if not (FIXTURES / name).is_file())
    tracked = set(
        subprocess.run(["git", "ls-files", "tests/fixtures"], cwd=REPO_ROOT,
                       capture_output=True, text=True, check=True).stdout.splitlines()
    )
    untracked = sorted(
        f"tests/fixtures/{name}" for name in REQUIRED_FROZEN
        if f"tests/fixtures/{name}" not in tracked
    )
    assert not missing, f"判定必需冻结件缺文件（不许 skip，补齐才绿）：{missing}"
    assert not untracked, f"冻结件未纳入版本控制（运行时拷贝不算入库）：{untracked}"


def test_guard_scan_list_equals_inventory_plus_explicit_allowlist():
    scan = _scan_targets()
    assert scan, "守卫扫描清单为空本身就是红灯（glob 失效≠通过）"
    assert {p for p in scan if p.endswith(".md")}, "manifest 必须被 *.md glob 覆盖到"
    unexpected = sorted(scan - REQUIRED_FROZEN - LEGACY_ALLOWED)
    assert not unexpected, f"守卫面出现清单外文件：{unexpected}"
    uncovered = sorted(REQUIRED_FROZEN - scan)
    assert not uncovered, f"清单内文件不在守卫扫描面（glob 或命名漂移）：{uncovered}"


def test_deprecated_fixture_is_not_referenced_anywhere():
    """弃用件白名单反向断言（`TC-ENV-20`）：引用即红，包括注释里的"顺手参考"。"""
    hits: list[str] = []
    for root in (REPO_ROOT / "tests", REPO_ROOT / "iims_server"):
        for py in sorted(root.rglob("*.py")):
            if DEPRECATED_MARKER in py.read_text(encoding="utf-8"):
                hits.append(str(py.relative_to(REPO_ROOT)))
    assert not hits, f"源码引用了弃用样本（禁止取用，只留审计）：{hits}"


def test_mask_guard_over_full_inventory_and_no_arg_rc2():
    targets = sorted(FIXTURES / name for name in REQUIRED_FROZEN)
    ok = subprocess.run([sys.executable, str(GUARD), *map(str, targets)],
                        capture_output=True, text=True)
    assert ok.returncode == 0, f"脱敏守卫未过：\n{ok.stdout}{ok.stderr}"
    no_args = subprocess.run([sys.executable, str(GUARD)], capture_output=True, text=True)
    assert no_args.returncode == 2, (
        "无参调用必须 rc=2（调用方式错误），不许'顺手修成 0'——"
        "rc=0 会让'没扫任何文件'伪装成'全部通过'"
    )
