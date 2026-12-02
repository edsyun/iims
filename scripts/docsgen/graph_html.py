#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 docs/dev/reference/graph/graph.html：自包含的代码图谱（离线可开，无 CDN）。

数据来源：
- 节点：`iims_server/**/*.py`（行数 / 函数数 / 路由数 / 模块首句）
- 边：AST 解析 `from iims_server.x import y` 与相对导入，解析到**文件级**依赖
输出单文件 HTML，数据内联，交互：缩放 / 拖拽 / 搜索 / 按包过滤 / 点击看邻居。
"""
from __future__ import annotations

import ast
import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PKG_ROOT = ROOT / "iims_server"
OUT = ROOT / "docs" / "dev" / "reference" / "graph" / "graph.html"

PKG_LABEL = {
    "core": "core 巡检内核",
    "dao": "dao 数据访问",
    "web": "web 路由页面",
    "collector": "collector 采集器",
    "db_tools": "db_tools 数据库工具",
    "reporter": "reporter 报表",
    "llm": "llm 大模型",
    "agent_scripts": "agent_scripts 主机脚本",
    "(root)": "(root) 顶层模块",
}


def module_name(rel: Path) -> str:
    parts = list(rel.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(["iims_server", *parts])


def resolve(mod: str, level: int, cur_pkg: list[str], name: str, modules: dict[str, str]) -> str | None:
    """把一个 import 解析成目标文件名。

    `from iims_server.core.db_models import DbInstance` 里 `DbInstance` 是符号不是模块，
    所以先试 `模块名.名字`（可能是子模块），再退到模块本身。
    """
    if level:  # 相对导入：level=1 当前包，level=2 上一级
        base = cur_pkg[: len(cur_pkg) - (level - 1)] if level > 1 else list(cur_pkg)
        prefix = ["iims_server", *base] + (mod.split(".") if mod else [])
    else:
        prefix = mod.split(".") if mod else []
    base_mod = ".".join(prefix)
    cands = [
        f"{base_mod}.{name}" if base_mod else name,
        f"{base_mod}.{name}.__init__" if base_mod else f"{name}.__init__",
        base_mod,
        f"{base_mod}.__init__" if base_mod else "",
    ]
    for cand in cands:
        if cand and cand in modules:
            return modules[cand]
    return None


def main() -> int:
    files = sorted(p for p in PKG_ROOT.rglob("*.py") if "__pycache__" not in str(p))
    modules = {}
    for p in files:
        rel = p.relative_to(ROOT)
        modules[module_name(p.relative_to(PKG_ROOT))] = str(rel)

    nodes, edges, missing = [], set(), Counter()
    for p in files:
        rel = p.relative_to(ROOT)
        code = p.read_text(encoding="utf-8", errors="replace")
        pkg = rel.parts[1] if len(rel.parts) > 2 else "(root)"
        try:
            tree = ast.parse(code)
        except SyntaxError:
            tree = None
        funcs = classes = routes = 0
        doc = ""
        if tree is not None:
            doc = (ast.get_docstring(tree) or "").strip().splitlines()
            doc = " ".join(doc[:2])[:120] if doc else ""
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    funcs += 1
                    if any("router." in ast.unparse(d) for d in node.decorator_list):
                        routes += 1
                elif isinstance(node, ast.ClassDef):
                    classes += 1
            cur_pkg = list(p.relative_to(PKG_ROOT).with_suffix("").parts[:-1])
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        tgt = resolve(node.module or "", node.level, cur_pkg, alias.name, modules)
                        if tgt and tgt != str(rel):
                            edges.add((str(rel), tgt))
                        elif not tgt and (node.module or "").startswith("iims_server"):
                            missing[f"{node.module}.{alias.name}"] += 1
        nodes.append({
            "id": str(rel),
            "pkg": pkg,
            "lines": code.count("\n") + 1,
            "funcs": funcs,
            "classes": classes,
            "routes": routes,
            "doc": doc,
        })

    data = {
        "nodes": nodes,
        "edges": sorted([list(e) for e in edges]),
        "labels": PKG_LABEL,
        "missing": missing.most_common(10),
    }
    template = TEMPLATE.replace("__DATA__", json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(template, encoding="utf-8")
    print(f"nodes={len(nodes)} edges={len(data['edges'])} pkg={dict(Counter(n['pkg'] for n in nodes))}")
    print(f"未解析的 iims_server 导入 Top: {data['missing']}")
    print(f"written {OUT.relative_to(ROOT)} ({OUT.stat().st_size // 1024} KB)")
    return 0


TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>IIMS 代码图谱</title>
<style>
  :root{
    --bg:#f7f8fa; --panel:#ffffff; --line:#e3e6ec; --ink:#1f2430; --muted:#6b7280;
    --accent:#2f6fed; --sel:#e8f0ff;
    --c-core:#3f8f4a; --c-dao:#3d6fb5; --c-web:#b5763d; --c-collector:#7a5ea8;
    --c-db_tools:#2f8f8f; --c-reporter:#b5524a; --c-llm:#5b7c1f; --c-agent_scripts:#8a6d3b;
    --c-root:#6b7280;
  }
  *{box-sizing:border-box}
  html,body{height:100%;margin:0}
  body{background:var(--bg);color:var(--ink);font:13px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif}
  #app{display:flex;height:100%}
  aside{width:288px;flex:0 0 288px;background:var(--panel);border-right:1px solid var(--line);display:flex;flex-direction:column;overflow:hidden}
  header{padding:16px 16px 12px;border-bottom:1px solid var(--line)}
  h1{margin:0 0 4px;font-size:15px;font-weight:650;letter-spacing:.2px}
  .sub{color:var(--muted);font-size:12px}
  .stats{display:flex;gap:6px;margin-top:12px}
  .stat{flex:1;background:#f2f4f8;border-radius:8px;padding:8px 6px;text-align:center}
  .stat b{display:block;font-size:15px;font-variant-numeric:tabular-nums}
  .stat span{font-size:11px;color:var(--muted)}
  .body{padding:12px 16px;overflow:auto;flex:1}
  .search{position:relative;margin-bottom:12px}
  .search input{width:100%;padding:8px 10px;border:1px solid var(--line);border-radius:8px;font-size:13px;outline:none;background:#fff}
  .search input:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(47,111,237,.12)}
  .sect{font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin:14px 0 8px}
  .legend label{display:flex;align-items:center;gap:8px;padding:4px 2px;cursor:pointer;border-radius:6px}
  .legend label:hover{background:#f5f7fa}
  .dot{width:9px;height:9px;border-radius:50%;flex:0 0 9px}
  .legend em{margin-left:auto;color:var(--muted);font-style:normal;font-size:11px;font-variant-numeric:tabular-nums}
  .hint{color:var(--muted);font-size:12px;line-height:1.7}
  .hint kbd{background:#eef1f5;border:1px solid var(--line);border-bottom-width:2px;border-radius:4px;padding:0 4px;font-size:11px}
  button{font:inherit;border:1px solid var(--line);background:#fff;border-radius:8px;padding:6px 10px;cursor:pointer}
  button:hover{border-color:#c9d0db}
  button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
  main{position:relative;flex:1;overflow:hidden}
  canvas{display:block;width:100%;height:100%;cursor:grab}
  canvas.dragging{cursor:grabbing}
  #tip{position:absolute;pointer-events:none;background:#fff;border:1px solid var(--line);border-radius:8px;padding:8px 10px;box-shadow:0 8px 24px rgba(20,30,50,.12);max-width:340px;display:none;z-index:5}
  #tip .t{font-weight:600;margin-bottom:2px;word-break:break-all}
  #tip .m{color:var(--muted);font-size:12px}
  #detail{position:absolute;right:16px;top:16px;width:320px;max-height:calc(100% - 32px);overflow:auto;background:#fff;border:1px solid var(--line);border-radius:12px;box-shadow:0 12px 32px rgba(20,30,50,.10);padding:14px;display:none;z-index:6}
  #detail h2{margin:0 0 2px;font-size:13px;word-break:break-all}
  #detail .p{color:var(--muted);font-size:12px;margin-bottom:8px}
  #detail dl{display:grid;grid-template-columns:64px 1fr;gap:4px 8px;margin:8px 0}
  #detail dt{color:var(--muted)}
  #detail dd{margin:0;font-variant-numeric:tabular-nums}
  #detail .close{position:absolute;right:10px;top:8px;border:0;background:none;font-size:16px;color:var(--muted);cursor:pointer;padding:2px 6px}
  #detail ul{margin:6px 0 0;padding-left:16px}
  #detail li{margin:2px 0;word-break:break-all;font-size:12px}
  .empty{padding:24px;text-align:center;color:var(--muted)}
  @media (max-width:820px){aside{width:220px;flex-basis:220px}#detail{width:calc(100% - 32px)}}
</style>
</head>
<body>
<div id="app">
  <aside>
    <header>
      <h1>IIMS 代码图谱</h1>
      <div class="sub">iims_server · 文件级依赖</div>
      <div class="stats">
        <div class="stat"><b id="s-files">–</b><span>文件</span></div>
        <div class="stat"><b id="s-edges">–</b><span>依赖</span></div>
        <div class="stat"><b id="s-lines">–</b><span>行</span></div>
      </div>
    </header>
    <div class="body">
      <div class="search"><input id="q" placeholder="搜索文件 / 模块名…" autocomplete="off"></div>
      <div class="sect">包（点击筛选）</div>
      <div class="legend" id="legend"></div>
      <div class="sect">操作</div>
      <div class="hint">
        滚轮缩放 · 拖空白平移 · 拖节点固定<br>
        单击节点看详情与邻居 · <kbd>Esc</kbd> 取消选择<br>
        节点大小 = 行数，边 = import 依赖
      </div>
      <div style="display:flex;gap:8px;margin-top:12px">
        <button id="reset" class="primary">重排</button>
        <button id="clear">清除筛选</button>
      </div>
    </div>
  </aside>
  <main>
    <canvas id="cv"></canvas>
    <div id="tip"></div>
    <div id="detail">
      <button class="close" id="dclose">×</button>
      <h2 id="d-title"></h2>
      <div class="p" id="d-pkg"></div>
      <div id="d-doc" style="font-size:12px;color:#374151"></div>
      <dl>
        <dt>行数</dt><dd id="d-lines"></dd>
        <dt>函数</dt><dd id="d-funcs"></dd>
        <dt>类</dt><dd id="d-classes"></dd>
        <dt>路由</dt><dd id="d-routes"></dd>
      </dl>
      <div class="sect" style="margin:6px 0 4px">被依赖（入）</div>
      <ul id="d-in"></ul>
      <div class="sect" style="margin:10px 0 4px">依赖（出）</div>
      <ul id="d-out"></ul>
    </div>
  </main>
</div>
<script>const DATA = __DATA__;</script>
<script>
(() => {
  const cv = document.getElementById('cv');
  const ctx = cv.getContext('2d');
  const tip = document.getElementById('tip');
  const detail = document.getElementById('detail');
  const qEl = document.getElementById('q');

  const nodes = DATA.nodes.map(n => ({...n}));
  const byId = new Map(nodes.map(n => [n.id, n]));
  const edges = DATA.edges.filter(([a, b]) => byId.has(a) && byId.has(b))
                          .map(([a, b]) => ({a, b}));
  const adjOut = new Map(nodes.map(n => [n.id, []]));
  const adjIn = new Map(nodes.map(n => [n.id, []]));
  for (const e of edges) { adjOut.get(e.a).push(e.b); adjIn.get(e.b).push(e.a); }

  const PKGS = Object.keys(DATA.labels);
  const visiblePkg = new Set(PKGS);

  // ---- 初始布局：按包分扇区 + 抖动，避免全挤在中心 ----
  const R = Math.min(window.innerWidth, window.innerHeight) * 0.32;
  const pkgIndex = new Map(PKGS.map((p, i) => [p, i]));
  nodes.forEach((n, i) => {
    const pi = pkgIndex.get(n.pkg) ?? 0;
    const ang = (pi / PKGS.length) * Math.PI * 2 + (i % 7) * 0.09;
    const rad = R * (0.35 + 0.65 * ((i * 37) % 100) / 100);
    n.x = Math.cos(ang) * rad + (Math.random() - .5) * 40;
    n.y = Math.sin(ang) * rad + (Math.random() - .5) * 40;
    n.vx = n.vy = 0;
    n.r = 3 + Math.sqrt(n.lines) / 3.4;
    n.fx = n.fy = null;
  });

  // ---- 视图变换 ----
  const view = {x: 0, y: 0, k: 1};
  let W = 0, H = 0, dpr = window.devicePixelRatio || 1, viewReady = false;
  function resize() {
    const r = cv.parentElement.getBoundingClientRect();
    W = r.width; H = r.height;
    cv.width = W * dpr; cv.height = H * dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (!viewReady) { view.x = W / 2; view.y = H / 2; viewReady = true; }  // 世界坐标原点放在画布中心
    draw();
  }
  window.addEventListener('resize', resize);

  const toWorld = (sx, sy) => ({x: (sx - view.x) / view.k, y: (sy - view.y) / view.k});

  // ---- 力导向（Fruchterman-Reingold 变体，184 节点 O(n²) 足够） ----
  let alpha = 1;
  function step() {
    if (alpha < 0.005) return;
    const k = 34;
    // 斥力
    for (let i = 0; i < nodes.length; i++) {
      const a = nodes[i];
      for (let j = i + 1; j < nodes.length; j++) {
        const b = nodes[j];
        let dx = a.x - b.x, dy = a.y - b.y;
        let d2 = dx * dx + dy * dy;
        if (d2 < 1) { dx = (Math.random() - .5); dy = (Math.random() - .5); d2 = 1; }
        if (d2 > 90000) continue;
        const d = Math.sqrt(d2);
        const f = (k * k) / d * alpha * 0.9;
        const ux = dx / d, uy = dy / d;
        a.vx += ux * f; a.vy += uy * f;
        b.vx -= ux * f; b.vy -= uy * f;
      }
    }
    // 引力（边）
    for (const e of edges) {
      const a = byId.get(e.a), b = byId.get(e.b);
      if (!a || !b) continue;
      const dx = b.x - a.x, dy = b.y - a.y;
      const d = Math.hypot(dx, dy) || 1;
      const f = (d * d) / (k * 8) * alpha * 0.5;
      const ux = dx / d, uy = dy / d;
      a.vx += ux * f; a.vy += uy * f;
      b.vx -= ux * f; b.vy -= uy * f;
    }
    // 向心力 + 阻尼
    for (const n of nodes) {
      n.vx -= n.x * 0.006 * alpha;
      n.vy -= n.y * 0.006 * alpha;
      n.vx *= 0.86; n.vy *= 0.86;
      if (n.fx !== null) { n.x = n.fx; n.y = n.fy; n.vx = n.vy = 0; continue; }
      n.x += Math.max(-24, Math.min(24, n.vx));
      n.y += Math.max(-24, Math.min(24, n.vy));
    }
    alpha *= 0.985;
  }

  // ---- 绘制 ----
  let fitted = false;
  function fitView(pad = 40) {
    let minX = 1e9, maxX = -1e9, minY = 1e9, maxY = -1e9;
    for (const n of nodes) {
      if (!visible(n)) continue;
      minX = Math.min(minX, n.x); maxX = Math.max(maxX, n.x);
      minY = Math.min(minY, n.y); maxY = Math.max(maxY, n.y);
    }
    const w = Math.max(maxX - minX, 1), h = Math.max(maxY - minY, 1);
    const k = Math.min((W - pad * 2) / w, (H - pad * 2) / h, 1.8);
    view.k = k;
    view.x = W / 2 - (minX + maxX) / 2 * k;
    view.y = H / 2 - (minY + maxY) / 2 * k;
  }

  let hover = null, selected = null;
  const highlight = new Set();
  function computeHighlight() {
    highlight.clear();
    if (!selected) return;
    highlight.add(selected.id);
    adjOut.get(selected.id).forEach(x => highlight.add(x));
    adjIn.get(selected.id).forEach(x => highlight.add(x));
  }

  function visible(n) { return visiblePkg.has(n.pkg); }

  function draw() {
    ctx.clearRect(0, 0, W, H);
    ctx.save();
    ctx.translate(view.x, view.y);
    ctx.scale(view.k, view.k);

    // 边
    for (const e of edges) {
      const a = byId.get(e.a), b = byId.get(e.b);
      if (!a || !b || !visible(a) || !visible(b)) continue;
      const lit = selected && (highlight.has(e.a) || highlight.has(e.b)) &&
                  (e.a === selected.id || e.b === selected.id);
      ctx.strokeStyle = lit ? 'rgba(47,111,237,.55)' : 'rgba(107,114,128,.13)';
      ctx.lineWidth = lit ? 1.4 : 0.7;
      ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
    }

    // 节点
    for (const n of nodes) {
      if (!visible(n)) continue;
      const isSel = selected && n.id === selected.id;
      const isHi = highlight.has(n.id);
      const dim = selected && !isHi;
      ctx.globalAlpha = dim ? 0.26 : 1;
      ctx.beginPath();
      ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
      ctx.fillStyle = colorOf(n.pkg);
      ctx.fill();
      if (isSel || (!selected && hover === n)) {
        ctx.lineWidth = 2.4; ctx.strokeStyle = '#fff'; ctx.stroke();
        ctx.lineWidth = 1; ctx.strokeStyle = 'rgba(31,36,48,.35)'; ctx.stroke();
      }
      ctx.globalAlpha = 1;
    }

    // 标签：缩放足够大或选中/悬停时显示
    ctx.font = '11px -apple-system, "PingFang SC", sans-serif';
    ctx.textAlign = 'center';
    for (const n of nodes) {
      if (!visible(n)) continue;
      const show = view.k > 1.6 || (selected && (n.id === selected.id || highlight.has(n.id))) || n === hover;
      if (!show) continue;
      const name = n.id.split('/').pop();
      const tw = ctx.measureText(name).width;
      ctx.fillStyle = 'rgba(247,248,250,.82)';
      ctx.fillRect(n.x - tw / 2 - 3, n.y + n.r + 3, tw + 6, 14);
      ctx.fillStyle = '#374151';
      ctx.fillText(name, n.x, n.y + n.r + 14);
    }
    ctx.restore();
  }

  function colorOf(pkg) {
    const v = getComputedStyle(document.documentElement).getPropertyValue('--c-' + pkg.replace('(root)', 'root')).trim();
    return v || '#6b7280';
  }

  // ---- 事件 ----
  let dragNode = null, panning = false, last = null, moved = false;

  function pick(sx, sy) {
    const p = toWorld(sx, sy);
    let best = null, bestD = 1e9;
    for (const n of nodes) {
      if (!visible(n)) continue;
      const d = Math.hypot(n.x - p.x, n.y - p.y);
      if (d < Math.max(n.r + 6, 10) && d < bestD) { best = n; bestD = d; }
    }
    return best;
  }

  cv.addEventListener('mousedown', e => {
    const n = pick(e.offsetX, e.offsetY);
    last = {x: e.offsetX, y: e.offsetY}; moved = false;
    if (n) { dragNode = n; n.fx = n.x; n.fy = n.y; }
    else { panning = true; cv.classList.add('dragging'); }
  });

  window.addEventListener('mousemove', e => {
    const r = cv.getBoundingClientRect();
    const sx = e.clientX - r.left, sy = e.clientY - r.top;
    if (dragNode) {
      const p = toWorld(sx, sy);
      dragNode.x = dragNode.fx = p.x; dragNode.y = dragNode.fy = p.y;
      moved = true; alpha = Math.max(alpha, 0.18); draw(); return;
    }
    if (panning && last) {
      view.x += sx - last.x; view.y += sy - last.y;
      last = {x: sx, y: sy}; moved = true; draw(); return;
    }
    if (sx < 0 || sy < 0 || sx > W || sy > H) { hideTip(); return; }
    const n = pick(sx, sy);
    if (n !== hover) { hover = n; draw(); }
    if (n) showTip(n, sx, sy); else hideTip();
  });

  window.addEventListener('mouseup', () => {
    if (dragNode && !moved) select(dragNode);
    if (dragNode) { dragNode.fx = dragNode.fy = null; }
    dragNode = null; panning = false; cv.classList.remove('dragging'); last = null;
  });

  cv.addEventListener('wheel', e => {
    e.preventDefault();
    const k0 = view.k;
    const k1 = Math.max(0.3, Math.min(4, k0 * (e.deltaY < 0 ? 1.12 : 0.89)));
    view.x = e.offsetX - (e.offsetX - view.x) * (k1 / k0);
    view.y = e.offsetY - (e.offsetY - view.y) * (k1 / k0);
    view.k = k1; draw();
  }, {passive: false});

  cv.addEventListener('dblclick', () => { fitView(); draw(); });

  window.addEventListener('keydown', e => { if (e.key === 'Escape') select(null); });

  function showTip(n, sx, sy) {
    tip.style.display = 'block';
    tip.innerHTML = `<div class="t">${esc(n.id)}</div>
      <div class="m">${esc(n.pkg)} · ${n.lines} 行 · ${n.funcs} 函数${n.routes ? ' · ' + n.routes + ' 路由' : ''}</div>`;
    const pad = 14;
    let x = sx + pad, y = sy + pad;
    if (x + tip.offsetWidth > W - 8) x = sx - tip.offsetWidth - pad;
    if (y + tip.offsetHeight > H - 8) y = sy - tip.offsetHeight - pad;
    tip.style.left = x + 'px'; tip.style.top = y + 'px';
  }
  function hideTip() { tip.style.display = 'none'; }

  function esc(s) { return String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

  function select(n) {
    selected = n;
    computeHighlight();
    if (!n) { detail.style.display = 'none'; draw(); return; }
    detail.style.display = 'block';
    document.getElementById('d-title').textContent = n.id.split('/').pop();
    document.getElementById('d-pkg').textContent = n.id;
    document.getElementById('d-doc').textContent = n.doc || '';
    document.getElementById('d-lines').textContent = n.lines;
    document.getElementById('d-funcs').textContent = n.funcs;
    document.getElementById('d-classes').textContent = n.classes;
    document.getElementById('d-routes').textContent = n.routes;
    fillList('d-in', adjIn.get(n.id));
    fillList('d-out', adjOut.get(n.id));
    draw();
  }
  function fillList(id, arr) {
    const el = document.getElementById(id);
    el.innerHTML = arr.length ? arr.slice(0, 40).map(x => `<li>${esc(x)}</li>`).join('') : '<li style="color:#9ca3af">—</li>';
    if (arr.length > 40) el.innerHTML += `<li style="color:#9ca3af">…共 ${arr.length} 条</li>`;
  }

  // ---- 侧栏 ----
  const legend = document.getElementById('legend');
  const counts = {};
  nodes.forEach(n => counts[n.pkg] = (counts[n.pkg] || 0) + 1);
  for (const p of PKGS) {
    if (!counts[p]) continue;
    const lab = document.createElement('label');
    lab.innerHTML = `<input type="checkbox" checked><span class="dot" style="background:${colorOf(p)}"></span>
      <span>${esc(DATA.labels[p] || p)}</span><em>${counts[p]}</em>`;
    lab.querySelector('input').addEventListener('change', ev => {
      ev.target.checked ? visiblePkg.add(p) : visiblePkg.delete(p);
      draw();
    });
    legend.appendChild(lab);
  }

  qEl.addEventListener('input', () => {
    const q = qEl.value.trim().toLowerCase();
    if (!q) { select(null); return; }
    const hit = nodes.find(n => n.id.toLowerCase().includes(q));
    if (hit) {
      // 命中即居中，不改变缩放
      view.x = W / 2 - hit.x * view.k;
      view.y = H / 2 - hit.y * view.k;
      hover = hit; select(hit);
    }
  });

  document.getElementById('reset').addEventListener('click', () => {
    nodes.forEach((n, i) => {
      const pi = pkgIndex.get(n.pkg) ?? 0;
      const ang = (pi / PKGS.length) * Math.PI * 2 + (i % 7) * 0.09;
      const rad = R * (0.35 + 0.65 * ((i * 37) % 100) / 100);
      n.x = Math.cos(ang) * rad; n.y = Math.sin(ang) * rad;
      n.vx = n.vy = 0; n.fx = n.fy = null;
    });
    alpha = 1; fitted = false; view.k = 1; view.x = W / 2; view.y = H / 2; select(null); loop();
  });
  document.getElementById('clear').addEventListener('click', () => {
    visiblePkg.clear(); PKGS.forEach(p => visiblePkg.add(p));
    legend.querySelectorAll('input').forEach(i => i.checked = true);
    qEl.value = ''; select(null); draw();
  });
  document.getElementById('dclose').addEventListener('click', () => select(null));

  // ---- 启动 ----
  document.getElementById('s-files').textContent = nodes.length;
  document.getElementById('s-edges').textContent = edges.length;
  document.getElementById('s-lines').textContent = (nodes.reduce((s, n) => s + n.lines, 0) / 1000).toFixed(1) + 'k';

  let running = true;
  function loop() {
    if (!running) return;
    step(); draw();
    if (!fitted && alpha < 0.03) { fitView(); fitted = true; draw(); }
    if (alpha > 0.005) requestAnimationFrame(loop);
  }
  resize(); loop();

  // 前 200 帧收得差不多后停止，交互时再小幅加热
  cv.addEventListener('mouseenter', () => { if (alpha < 0.05) { alpha = 0.12; loop(); } });
})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    raise SystemExit(main())
