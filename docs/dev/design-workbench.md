# 设计稿（`docs/ui/`）与重建设计工作台

> 本文是 [`AGENTS.md`](../../AGENTS.md) 的子文档。总纲见 AGENTS.md。

## 1. 现状

`docs/ui/` 下是 **7 个自包含 HTML** 视觉稿：

| 文件 | 内容 |
| --- | --- |
| `docs/ui/index.html` | 巡检管理 |
| `docs/ui/database.html` | 数据库巡检 |
| `docs/ui/database-slow-sql.html` | 慢 SQL 监控（Top10） |
| `docs/ui/host-resource-overview-web.html` | 主机资源监控一览表（Web 版） |
| `docs/ui/host-resource-overview-report.html` | 主机资源监控一览表（报告版） |
| `docs/ui/k8s-cluster-config.html` | K8s 集群巡检配置页（列表 / 表单 / 测试连接四态 / 凭据边界） |
| `docs/ui/k8s-cluster-report.html` | K8s 集群巡检报告版块（概览卡 / `<details>` / 单集群卡片） |

> 11 月这批（主机资源两版、K8s 两版）改用**内联 app.css 变量与组件副本 + 无脚本无外链**的写法，
> 不再引 Tailwind CDN / Lucide —— 浏览器直接打开即可看，与 §2 的「复制 head」原则一致但更轻。
> 设计依据见 [`docs/designs/2026-11-10-k8s-cluster-inspection-design.md`](../designs/2026-11-10-k8s-cluster-inspection-design.md) §5 / §5.1。

它们是**自包含**的（Tailwind CDN + Lucide + 内联 `theme-vars`），用浏览器直接打开即可看，
不依赖根目录任何 CSS，也不需要任何构建。

> **设计工作台已停用**：`.design` 与 `runtime-*.json` / `validation-report.json` 已按用户要求删除，
> 因此设计项目**当前无法被 `validate-design-workspace.mjs` 校验**。
> 只改 HTML 内容不需要工作台，用浏览器打开即可验证；确需恢复校验时按 §3 重建。

## 2. 改页面时的约定（与工作台是否启用无关）

- **新页的 `<head>` 直接从同项目已有页面整段复制，只改 `<title>`**——本仓库的 head 里已有
  Tailwind CDN、Lucide、`id="theme-vars"`、`@theme inline`、`semantic-token-fallback`，
  **不要手写**这些基础设施（缺了页面样式会崩）。
- **add-first**：改动默认产出派生页（如 `database.html` → `database-slow-sql.html`），
  源页保持不可变；派生页要保留源页的 shell / 头部 / 容器宽度 / 风格锚点。
- 禁止：硬编码色值（`#hex` / `rgb()`）、Tailwind 命名色（`bg-blue-500`）、外链或 base64 图片、
  `<link rel="stylesheet">` 引品牌 CSS。一律用 `rgb(var(--token))` 与既有组件类
  （`.card` / `.btn-*` / `.badge-*` / `.input` / `.table-header` / `.table-row` / `.icon-tile`）。
- 图标用 Lucide（`<i data-lucide="...">`），并在 `</body>` 前保留 `lucide.createIcons();`。

## 3. 若要恢复设计工作台校验

**需要时再做，不要擅自重建。** 顺序不能颠倒——没有前两步，校验脚本会直接拒绝执行。

1. 重建 `inspection-management.design`，每个 `docs/ui/*.html` 对应一个节点，
   `interactions` 先留 `[]`：

   ```json
   {"data":[{"id":"page-*","title":"...","type":"page","version":1,"createdAt":"...",
             "canvasData":{"x":0,"y":0,"group":0},
             "devMetadata":{"htmlSrc":"docs/ui/*.html","interactions":[]}}],
    "config":{"autoLayout":true,"deviceType":"desktop","projectName":"智能巡检系统"}}
   ```

2. 重建 `runtime-orchestration-summary.json`（含 `project.resolvedLane`、`validationRunDiscipline`、
   `pages[]` 的 `componentPlan` 等字段）——没有它，`build-page-dispatch-manifest.mjs` 会拒绝执行。
3. 之后才可跑脚本（`W` 为技能目录下的 `shared-runtime/deterministic-tooling`）：

```bash
W=/Users/zhangxc/.trae/builtin/ui/default/skills/solo-ui/shared-runtime/deterministic-tooling

# 页面完成后回填派发证据（todoWriteCalls 必须为 0：页面代理禁用 todoWrite）
node "$W/record-dispatch-completion.mjs" "$PWD" \
  --node-id='page-xxx' --html-src='docs/ui/xxx.html' --status=completed \
  --changed-files=docs/ui/xxx.html --trace-digest=<digest> \
  --tool-ledger-json='{"todoWriteCalls":0,"previewCalls":0,"validationScriptCalls":0,"helperScriptWrites":0}'

# 改了受控文件（如 .ui）后刷新基线，而不是事后手改 manifest
node "$W/build-page-dispatch-manifest.mjs" "$PWD" --mode=existing-edit

# 完整校验（必须带 --report-json；这是完成态证据）
node "$W/validate-design-workspace.mjs" "$PWD" --expected-pages=3 \
  --report-json="$PWD/validation-report.json"
```

## 4. 工作台启用后的纪律

- 校验失败时**不要**读校验器源码或全量 HTML 去猜，先读 `validation-report.json` 的
  `repairActionTable[]` / `repairPlanHints[]`。
- 生成中间态（HTML 未写完）**禁止**跑全量校验。
- **校验通过后不要再改任何项目文件**，否则完成态证据失效，需重跑校验。
- 手改 `runtime-orchestration-summary.json` 会报所有权错误——用脚本，不要手改。
