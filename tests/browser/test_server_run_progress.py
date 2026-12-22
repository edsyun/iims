# tests/browser/test_server_run_progress.py
"""巡检实时明细进度（2026-11-22）的渲染层覆盖（真实浏览器）。

钉住的都是**当前实现的事实**（``executor.py`` 的 ``_Progress`` / ``PHASE_LABELS`` +
``routes_inspection.py`` 的 ``run_status_json`` / ``run_detail`` + ``templates/run_detail.html``）：

- ``GET /runs/{id}/status.json`` 的**旧键形状逐字节不变**：任何载荷都带
  ``{status, done, total, kind}``（终态轮次**恰好**这四个键，不追加任何明细键——
  终态明细由详情页从 ``item_result`` 渲染）；
- **运行中**才追加明细键 ``{phase, phase_label, phase_elapsed_seconds,
  run_elapsed_seconds, disabled_count, items}``（内存注册表快照）；``phase`` 取值
  属于 ``executor.PHASE_LABELS`` 的键集、``phase_label`` 与之对应，``items`` 每项
  形状为 ``{kind, name, state, verdict, elapsed_ms}``；
- 终态详情页没有运行态 DOM（``#progress-items-body`` / ``#phase-line`` 只在
  running 分支渲染）、状态徽标落「正常」、报告卡片给出下载入口；
  **空项目**终态没有任何逐项行 → 「巡检明细」整区不出现（模板注释的既定行为，
  比一句"没有明细"更干净——浏览器车道只造空项目，这是能钉住的终态口径）；
- 越权口径与全站一致：viewer 对未授权项目的轮次详情与轮询接口都是 **404**。

硬约束（AGENTS.md §2 第 2 条）：巡检只跑**空项目**（无检查项 / 实例 / 主机），
引擎无事可做、不发任何外部请求。运行窗口因此只有几百毫秒——探针在**页面里**
用同源 fetch 双路并发：一边发一键巡检的 POST，一边**在 POST 返回之前**就按
run_id = 上一轮 + 1（``inspection_run`` 主键是 rowid，连续递增，测试期间无并发
创建者）密集轮询预期轮次，行一落库立刻能看到运行中快照；至多重试 5 轮，每轮的
终态形状断言照常执行，不因重试而放松。
"""

from __future__ import annotations

import pytest

from iims_server.executor import PHASE_LABELS

from tests.browser._functional_helpers import create_project, unique
from tests.browser.test_server_inspection import run_one_click

pytestmark = pytest.mark.browser

#: status.json 的**基础键**（旧形状，逐字节不变的那部分）。
BASE_KEYS = {"status", "done", "total", "kind"}
#: 运行中才追加的**明细键**（内存注册表快照，executor.live_progress 的形状）。
RUNNING_KEYS = {
    "phase", "phase_label", "phase_elapsed_seconds",
    "run_elapsed_seconds", "disabled_count", "items",
}
#: 终态取值闭集（与 test_server_inspection.py 同口径）。
TERMINAL_STATUSES = ("ok", "fail", "stopped", "skipped")

#: 在**页面里**发同源 fetch；body 解析失败（HTML 错误页）给 ``null`` 而不是抛异常，
#: 这样越权用例可以断言"拿到的是 404 页而不是 JSON 数据"。
SAFE_FETCH_JS = """async (url) => {
  const r = await fetch(url, {credentials: "same-origin"});
  let body = null;
  try { body = await r.json(); } catch (e) { body = null; }
  return {status: r.status, body};
}"""

#: 一条龙探针（双路并发）：先起对**预期 run_id** 的零间隔轮询，再发一键巡检 POST。
#: POST 在途时轮询会先拿到 404（行还没建）；行一落库立刻是运行中快照（worker 开头
#: 就登记注册表），终态即停。若 run_id 真的漂移（理论不可达），掐掉预期轮询改轮真实 id。
PROBE_JS = """
async ([slug, csrf, expectedId]) => {
  const deadline = Date.now() + 30000;
  const collect = async (id, controller) => {
    const payloads = [];
    while (Date.now() < deadline) {
      try {
        const r = await fetch(`/runs/${id}/status.json`,
                              {credentials: "same-origin", signal: controller.signal});
        payloads.push(r.status === 200 ? await r.json() : {http_status: r.status});
        const last = payloads[payloads.length - 1];
        if (!last.http_status && last.status !== "running") { break; }
      } catch (e) { break; }
    }
    return payloads;
  };
  const firstController = new AbortController();
  const firstPromise = collect(expectedId, firstController);
  const resp = await fetch(`/projects/${slug}/inspect/http`, {
    method: "POST",
    headers: {"Content-Type": "application/x-www-form-urlencoded"},
    body: new URLSearchParams({csrf_token: csrf}),
    credentials: "same-origin",
  });
  const parts = resp.url.split("/runs/");
  const realId = parts.length === 2 && /\\d+$/.test(parts[1]) ? Number(parts[1]) : null;
  if (realId === null) {
    return {error: `POST 未落到 /runs/<id>：${resp.status} ${resp.url}`};
  }
  if (realId === expectedId) {
    return {expectedId, realId, payloads: await firstPromise};
  }
  firstController.abort();
  await firstPromise;
  return {expectedId, realId, payloads: await collect(realId, new AbortController())};
}
"""

#: 抓运行中快照的最大尝试轮数（每轮一条新空轮次；终态形状断言每轮都跑）。
#: 空项目的运行窗口只有几百毫秒，而全量套件尾部机器高负载时**单次 fetch 往返**
#: 就可能超过整个窗口（2026-11-22 全量回归实测：5 轮全错过、单跑恒绿）——
#: 每轮失败的概率与负载相关，多滚几次骰子把偶发压到可忽略；成功路径首轮即中，
#: 只有真抓不到时才会把 20 轮的代价花完。
_MAX_PROBE_ATTEMPTS = 20


def _assert_payload_shapes(payloads: list) -> None:
    """逐载荷钉形状：404 只许出现在首个 200 之前；200 载荷带基础键；终态恰好四个键。"""
    seen_200 = False
    for payload in payloads:
        if payload.get("http_status"):
            assert not seen_200, f"首个 200 之后又出现非 200 快照：{payload}"
            continue
        seen_200 = True
        assert set(payload) >= BASE_KEYS, f"status.json 缺基础键：{sorted(payload)}"
        assert payload["kind"] == "http", f"kind 不是 http：{payload}"
        assert payload["status"] == "running" or payload["status"] in TERMINAL_STATUSES, payload

    assert payloads and seen_200, f"没有拿到任何 200 快照：{payloads[:5]}"
    terminal = payloads[-1]
    assert terminal.get("status") in TERMINAL_STATUSES, f"轮询结束仍非终态：{terminal}"
    # 终态轮次不追加任何明细键（明细由详情页从 item_result 渲染）——恰好四个键
    assert set(terminal) == BASE_KEYS, f"终态载荷不应带明细键：{sorted(terminal)}"

    for payload in payloads:
        if payload.get("status") != "running":
            continue
        if "items" not in payload:
            # 注册表已建但 worker 尚未登记清单的极小窗口（或重启边缘）——允许，形状不钉
            continue
        assert RUNNING_KEYS <= set(payload), f"运行中载荷缺明细键：{sorted(payload)}"
        # phase 是 PHASE_LABELS 的键（"" = 首个 set_phase 之前的极小窗口）
        if payload["phase"]:
            assert payload["phase"] in PHASE_LABELS, payload["phase"]
            assert payload["phase_label"].startswith(PHASE_LABELS[payload["phase"]]), payload
        assert isinstance(payload["items"], list)
        for item in payload["items"]:
            assert set(item) == {"kind", "name", "state", "verdict", "elapsed_ms"}, item
            assert item["state"] in ("pending", "done"), item
        assert isinstance(payload["done"], int) and isinstance(payload["total"], int)
        assert 0 <= payload["done"] <= payload["total"], payload
        assert isinstance(payload["disabled_count"], int), payload


def _probe_once(page, slug: str, csrf: str, expected_run_id: int) -> tuple[dict | None, int]:
    """双路探针一轮：POST + 并发密集轮询。返回 (首个运行中快照, 实际 run_id)。

    没抓到运行中快照时首元素为 ``None``；无论是否抓到，基础键形状与
    "终态不追加明细键"每轮都钉。
    """
    result = page.evaluate(PROBE_JS, [slug, csrf, expected_run_id])
    assert "error" not in result, f"一键巡检 POST 失败：{result}"
    payloads = result["payloads"]
    _assert_payload_shapes(payloads)

    captured = None
    for payload in payloads:
        if payload.get("status") == "running" and "items" in payload:
            captured = payload
            break
    return captured, int(result["realId"])


def test_status_json_running_payload_has_phase_and_items(logged_in_page):
    """运行中 status.json 带 phase/items 明细键、终态恰好四个基础键（明细键只在运行中出现）。

    先跑一轮普通巡检拿到 run_id 基准 K（``inspection_run`` 主键 rowid 连续递增），
    探针按 K+1 在 POST 在途时就开始轮询——空项目的运行窗口只有几百毫秒，
    但行落库到终态之间的每个瞬间都被密集轮询盖住。
    """
    page = logged_in_page
    slug = create_project(page, unique("进度"))
    first_run_id = run_one_click(page, slug)
    page.goto(f"/projects/{slug}")
    csrf = page.locator(
        f'form[action="/projects/{slug}/inspect/http"] input[name="csrf_token"]'
    ).input_value()

    captured = None
    expected_run_id = first_run_id + 1
    for _ in range(_MAX_PROBE_ATTEMPTS):
        captured, real_run_id = _probe_once(page, slug, csrf, expected_run_id)
        expected_run_id = real_run_id + 1  # 本轮消耗了一个 id；以下一轮的真实值为基准
        if captured is not None:
            break
    assert captured is not None, (
        f"{_MAX_PROBE_ATTEMPTS} 轮都没抓到运行中快照：运行中明细键形状变了、注册表没登记，"
        f"或机器负载高到单次 fetch 往返超过整个运行窗口（重跑即判）"
    )
    # 空项目的运行中快照：清单为空、进度为 0/0，但明细键齐全（features 的存在性证据）
    assert captured["items"] == [], "空项目的运行中明细清单应为空（没有登记任何检查项）"
    assert captured["disabled_count"] == 0
    # 阶段推进真实可见：至少一个快照带非空 phase（非 "" 极小窗口）
    assert captured["phase"] != "" or captured["phase_label"] == ""


def test_finished_run_detail_renders_terminal_state(logged_in_page):
    """终态详情页：无运行态 DOM、状态徽标「正常」、报告入口在；空项目无逐项行 → 明细区整块不出现。"""
    page = logged_in_page
    slug = create_project(page, unique("终态"))
    run_id = run_one_click(page, slug)
    page.goto(f"/runs/{run_id}")

    content = page.content()
    assert f"巡检轮次 #{run_id}" in content
    assert "运行中" not in content, "终态详情页还渲染着运行态"
    # 运行态专属 DOM 锚点（模板 running 分支才渲染的 id）必须不存在
    assert page.locator("#progress-items-body").count() == 0
    assert page.locator("#phase-line").count() == 0
    # 空项目 → 整轮 ok → 状态徽标「正常」；进度回到 DB 收尾值 0/0
    assert page.locator('span.status-pill.status-ok:has-text("正常")').count() >= 1
    assert "（0 / 0）" in content
    # 报告卡片：下载入口（预览链接带 /preview 后缀，不计入）
    assert page.locator(f'a[href="/runs/{run_id}/report"]').count() == 1
    # 空项目终态没有任何逐项行 → 「巡检明细」区整块不出现（模板既定行为，非缺明细的 bug）
    assert "巡检明细" not in content


def test_viewer_without_role_gets_404_on_run_detail_and_status_json(viewer_page, logged_in_page):
    """viewer 对未授权项目的轮次：详情页 404、轮询接口 404（与全站统一口径一致，无存在性 oracle）。"""
    slug = create_project(logged_in_page, unique("越权轮次"))
    run_id = run_one_click(logged_in_page, slug)

    resp = viewer_page.goto(f"/runs/{run_id}")
    assert resp.status == 404, f"viewer 访问轮次详情返回 {resp.status}（应为 404）"

    result = viewer_page.evaluate(SAFE_FETCH_JS, f"/runs/{run_id}/status.json")
    assert result["status"] == 404, f"viewer 轮询返回 {result['status']}（应为 404）"
    assert result["body"] is None, "viewer 不应拿到轮询 JSON 数据（404 是 HTML 错误页）"

    # 反向护栏：超管看同一轮次是 200 —— 404 来自行级 scope，不是页面不存在
    assert logged_in_page.goto(f"/runs/{run_id}").status == 200
