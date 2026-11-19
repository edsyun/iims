# 数据对账页样式优化——实现提示词（2026-11-19）

> **状态：已实现**（2026-11-19 当日合入工作区，仅改 `sync_check.html`，零 CSS 改动）。
> 与本提示词的**一处差异（诊断补充，已随实现修正）**：诊断时漏了第二条表格根因——
> 本页表格用的是 `<table class="compact">`，**缺 `table` 主类**（全站表格样式挂在
> `.table`，`compact` 只是紧凑修饰，`app.css:682` 是组合选择器 `.table.compact`），
> 所以改造时三张表全部补成 `table table compact`——深蓝表头 / 斑马纹 / `col-actions`
> 操作列（`.table .col-actions`，`app.css:700`）由此生效。其余按本提示词原样落地。
> **用途**：投给编码代理的实现提示词，按「无人值守可执行」标准编写。
> **范围**：只改 `iims_server/web/templates/sync_check.html`（默认**零 CSS 改动**——所有
> 需要的样式类都已存在，本页只是没用上）；不改路由 / DAO / 判定 / 任何口径。
> **诊断已完成**（2026-11-19，离线渲染实证）：本页卡片 / 表格 / 徽标其实是**有**样式的
> （`.card plain` / `.tbl-wrap` / `.pill` 都正常生效），「没有样式」的真实来源是**表单区**
> ——三个表单的输入控件全是浏览器原生样式，与全站表单观感割裂。根因见 §2。
> **本文件不含任何凭据**；实现产物中也不得出现实例密码等敏感信息。

---

## 1. 需求

数据对账页（`/projects/{slug}/sync-check`，二级导航第 15 入口）与 2026-11 新做的几个页面
（接口调用分析 / 入口看板 / 表空间一览）放在一起看明显「糙」：输入框、下拉、textarea、
checkbox 全是浏览器默认控件，按钮排布随意，对账明细缺一眼可读的汇总。
目标：**参照全站既有页面，把本页对齐到同一观感**——只动模板结构与既有 class 的使用，
不发明新样式、不改任何口径与文案语义。

## 2. 根因（已实证，改前先读）

`app.css` 的表单控件样式是**挂在容器类上的**，裸控件套不上任何样式：

| 现状代码（sync_check.html） | 问题 | app.css 依据 |
| --- | --- | --- |
| `<label>链路名称 <input …></label>`（:64-87 整个链路表单） | 没有 `.field`，输入框/下拉/textarea 无样式 | `.field input/textarea/select` 在 `app.css:782` |
| `<label><input type="checkbox" …> 启用该链路…</label>`（:84、:45） | 没有 `.check`，checkbox 无样式 | `.check` / `.check input` 在 `app.css:794-795` |
| 调度表单 `class="toolbar"`（:43-49） | `.toolbar` 只给 `select` 定义了样式（`app.css:1274`），`input[type=time]` **没有** | `.toolbar` 定义在 `app.css:1260-1279` |
| 探测表单 `class="inline-form"`（:88-101） | 同上，控件裸奔 | 同上 |
| `class="grid-form"`（:64） | `.grid-form`（`app.css:804`）只管栅格布局，不管控件样式 | 必须配 `form grid-form` + `label.field` 才是完整表单 |

即：**样式类都存在，是模板没用它们**——所以本任务默认零 CSS 改动。

## 3. 参照页面（house style 唯一来源，照抄它们的 class 组合）

| 场景 | 参照文件 | 要抄的组合 |
| --- | --- | --- |
| 调度卡表单 | `templates/_schedule_macro.html`（`schedule_card` 宏体） | `form grid-form` + `label.check`（`grid-column: 1 / -1`）+ `label.field > span` + `input[type=time]` + `btn primary`；「上次执行」信息放卡底 `p.muted` |
| 多字段实体表单 | `templates/project_flink_form.html`（:11-69）、`project_rocketmq_form.html` | `form grid-form`，每个字段 `label.field > span + 控件`，宽字段加 `style="grid-column: 1 / -1"` |
| 汇总 KPI 瓦片 | `templates/api_stats.html`（:92-108）、`templates/ngx.html`（:102-119） | `div.gauto > div.kpi.c1..c6`，内部三行 `.t`（标题）/ `.v`（大数字）/ `.d`（副说明） |
| 文本色档（表格单元格内的布尔结果） | `app.css:727-729` | `.ok-text`（绿）/ `.fail-text`（红）/ `.warn-text`（黄）——已定义的既有档位，不算发明新样式 |
| 表格操作列 | `templates/project_instances.html`（:32 `th.col-actions`、:67-72） | 操作包进 `<div>` 排布；删除按钮 `class="linklike danger"` + `onsubmit confirm` |

## 4. 改造清单（逐卡片）

### 4.1 卡一「每日对账调度」（现 :35-54）

- 表单从 `toolbar` 改为 `form grid-form`，结构对齐 `_schedule_macro.html`：
  `label.check`（「每日到点自动对账」整行）→ `label.field > span 执行时刻` + `input[type=time]`
  → 提交按钮 `btn primary`（整行 div 内）。
- `can_edit` 为假时保留现在的只读 `p.muted`（这条分支已经 OK，只核对措辞不变）。
- 「最近一次跑批：…（执行失败：…）」挪到表单下方 `p.muted`（对齐宏体的「上次…」段），
  文案语义不变。

### 4.2 卡二「新增/编辑同步链路」+ 探测表单（现 :56-104）

- 链路表单：`grid-form` → `form grid-form`；9 个字段全部改成
  `label.field > span 字段名 + 控件`：
  - 整行字段（`grid-column: 1 / -1`）：链路名称、表清单 textarea；
  - textarea 加 `class="mono"`（表清单是 `表名,水位列,1,1` 格式，等宽更可读）；
  - checkbox「启用该链路」→ `label.check` 整行；
  - 「保存链路」→ `btn primary`；「取消编辑」链接保持，放按钮同一行 div 里。
- 探测表单：保持**独立 form**（POST `/probe`，不能并进链路表单），控件同样 `.field` 化
  （两个 `label.field` + 按钮），与链路表单在卡内上下排布即可。

### 4.3 卡三「同步链路」表（现 :106-149）

- 操作列：对齐 `project_instances.html` 先例——`th class="col-actions"`，
  三个操作包进一个 `<div>`；「编辑」保持链接，「删除」改 `linklike danger` 并加
  `onsubmit="return confirm('确定删除该同步链路？历史对账轮次会保留。')"`（house style；
  历史保留语义与后端 `test_delete_pair_keeps_history` 一致）。
- 每行「立即对账」的独立 form 保持（**绝不让 form 互相嵌套或嵌进表单**，
  `tests/test_server_web_nested_forms.py` 扫全部模板）。

### 4.4 卡四「对账明细」（现 :151-197）

- 卡体顶部加一块 KPI 瓦片（对齐 `api_stats.html`）：`div.gauto` 内 4 块
  `kpi c1..c4`——「总表数」（`current_run.table_total`）/「不一致」（`table_fail`，c3 橙）/
  「延迟·异常」（`table_warn`，c4 青）/「数据源」（`夜间跑批`/`手动触发` + 完成时间，文本值）。
  **数据全部来自已有 `current_run.*` 字段，零新查询**（首屏零源/目标库是钉死的测试）。
- 校验和列：「一致」包 `.ok-text`、「不一致」包 `.fail-text`（布尔结果，不涉阈值）。
- verdict 列维持 `verdict_pill` 宏不动（`.pill g/warn/err/muted`）。
- **水位差列不上色**：档位判定（warning）只能来自后端 `sync_check.table_verdict`
  （阈值唯一来源 `core/config.py` 的 `SYNC_CHECK_*`）；模板里若按数字比大小上色就是在
  模板复刻阈值，违反 AGENTS.md §4 第 4 条。verdict 列已经承载了档位，够了。
- 口径脚注（`p.muted` 整段）**逐字保留**，见 §5。

### 4.5 卡五「最近轮次」（现 :199-234）

- 无需结构改动；只核对表格 `compact` / pill 照旧。

## 5. 硬约束（钉死的测试，改完必须全绿）

1. **口径脚注逐字保留**（`tests/test_server_routes_sync_check.py:150-153`）：
   「尾部 5 分钟并入下一轮」「浮点列不参与校验和」「只做行数对账」「不代表数据丢失」
   四段文案一个字不动；「对账目标日 = 昨天 · 到点不补跑」等卡头 hint 同理。
2. **「拿不到」不显示 0**：NULL 单元格显示「—」的现状逻辑不动（模板头注释第 1 条）。
3. **verdict 徽标只走 `.pill` 档位**（模板头注释第 3 条），不发明新徽标样式。
4. **站内链接 = `context_path + base_path`**（模板头注释第 4 条）。
5. **首屏零源/目标库**：`test_first_screen_never_touches_db` monkeypatch 了 `check_pair`
   与 `probe_table_names`——页面渲染路径不得出现任何实时连库调用。
6. **viewer 权限形态**：`>立即对账</button>` 在 viewer 页面**不得**出现（:452 断言）；
   KPI 瓦片是只读信息，放在权限分支外所有角色可见。
7. **表单不嵌套**：`tests/test_server_web_nested_forms.py` 扫全部模板；
   每个 form 都要带非空 `csrf_token` hidden field（现状已有，改造时逐 form 保留）。
8. **app.css 零改动为默认**：所有需要的类都已存在（§2 表格）。若实现中确有不覆盖的场景，
   只允许**追加**新规则（不改名、不删名、不修改既有规则——`app.css` 头部「零破坏」约束），
   并在交付说明里单独立项说明理由。
9. **目标口令字段保持 `type="password"`**、占位语义（编辑时「留空 = 不修改」）不变；
   任何改动不得让口令出现在页面明文或 value 属性里。

## 6. 验收

```bash
# 定向：页面契约 + 嵌套表单守卫
.venv311/bin/python -m pytest tests/test_server_routes_sync_check.py tests/test_server_web_nested_forms.py -q
# 全量离线回归（提交前必跑）
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py
```

视觉验收（无头环境做法，诊断时已用同法实证现状）：
1. 用 `tests/test_server_routes_sync_check.py` 的夹具造数（admin 登录 + `_seed_run`），
   TestClient 取 `/projects/{slug}/sync-check` 的 HTML，落盘并把 CSS 链接改成相对路径；
2. Playwright 离线截全页图，浅色 + 深色（`localStorage["iims-theme"]="dark"`）各一张；
3. 目检标准：表单控件观感与 `project_flink_form.html` 一致；KPI 瓦片与 `api_stats.html`
   一致；校验和列色档与全站 `.ok-text/.fail-text` 一致；深色主题无违和。

## 7. 交付边界

- 改动文件：`iims_server/web/templates/sync_check.html`（默认唯一）。
- 不改：路由 / DAO / 编排 / 判定 / 阈值 / 迁移；口径脚注文案如确有调整需求，
  **先停下来向需求方确认**（测试逐字钉住，擅自改就是红）。
- AGENTS.md 与设计稿**不需要**动（无口径与结构变化）；若实现中对本提示词做出任何偏离
  （如补了 CSS），在本文件头部「状态」注记里回写差异，供下一个代理对齐。
