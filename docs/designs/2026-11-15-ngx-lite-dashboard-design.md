# 入口看板 lite 版（共享日志目录直读聚合）设计

- 日期：2026-11-15 ｜ 状态：**已实现（S1–S3，2026-11-15；实现回写见 §12）**
- 上游文档：
  看板规划 §2/§3/§4（`../_archive/2026-12-21-process/plans/2026-11-14-openresty-access-dashboard-planning.md`）
  （Doris 主链路定稿）、
  [edge_json 上线手册](../dev/ngx-edge-json-rollout.md)（22 字段格式唯一权威）、
  [Vector Doris Sink 手册](../dev/ngx-vector-doris.md)（主链路部署）
- 立项依据（2026-11-15 评估结论）：直接读 `edge_json` 日志做聚合在解析与算力上无障碍
  （样例 258 行全合法；全入口 12–17 万行/天，Python 单趟扫描 < 10 秒），
  但**不替代 Vector→Doris 主链路**——本特性定位为无 Doris 环境的兜底形态
  与两版口径互核基准。

---

## 1. 定位与非目标

| 维度 | Doris 主链路（已实现） | **lite 版（本设计）** |
| --- | --- | --- |
| 数据源 | Vector → Doris `demo_db.log_ngx_access`（原始行 30 天） | 共享目录里的 `access.jsonl`（logrotate 保留 14 天） |
| 明细/取证 | 原始行可回查（request_id） | **只有聚合，无明细**（扫描式，零状态） |
| 依赖 | Doris 实例 + Vector 常驻 | 无中间件（一个只读目录） |
| 页面 | `/projects/{id}/ngx` | **同一页，`source=lite` 数据源切换** |

**非目标（v1 明确不做，防止范围蔓延）**：

1. 不做水位采集/明细落库——无 checkpoint、无偏移量、零 SQLite 迁移（无 0032）；
2. 不做明细/取证卡（request_id 查询）、Top 访客卡（两版统一后按规划 §2.1 一起加）；
3. 不接 `alert_engine`——lite 指标不进告警规则，避免出现两套检测源分叉
   （§4 第 4 条：每类阈值只有一个来源；告警数据源口径不变）;
4. 不做实时并发 stub_status（D12 后事项，两版同步）；
5. 不改 `edge_json` 格式、不碰入口机 nginx 配置（格式以 edge_json 手册为唯一权威）。

## 2. 分层（仿 `db_tools` 先例：纯函数与 I/O 物理隔离）

```
iims/core/ngx_lite.py          纯函数层（零 I/O）：行解析 + 单趟日聚合器 + finalize
iims_server/ngx_lite_source.py I/O 层：目录发现 / 文件选择 / 读取吐行 / 进程内 TTL 缓存
iims_server/web/routes_ngx.py  集成层：source 参数 + lite collect + 脚注差异
templates/ngx.html             数据源 chip + lite 脚注
```

**核心契约：lite 扫描器产出的聚合行，键名与 Doris SQL 完全一致**——
`summary` 行 = `pv/uv/err_cnt/retry_cnt/bytes_out/avg_rt`，`hourly` 行 = `hour_bucket/pv/err_cnt`，
`routes` 行 = `route/server/pv/err_cnt`，`top_uris` 行 = `uri/cnt/p95/err_cnt`，
`status` 行 = `status/cnt`，`peak` 行 = `minute_bucket/cnt`。
因此 `log_view.build_ngx_*`（装配单源）、`_empty_payload` 五状态、模板渲染**全量复用，一行不改**。
lite 的 `collect` 与 Doris 的 `collect` 在路由层汇合于同一套装配调用。

## 3. 数据通道（决策点 D-L1）

通道层与扫描层解耦：**通道只负责把文件放进 `<base_dir>/<node>/` 结构**，
扫描层只认这个结构，不关心文件怎么来的。

| 方案 | 形态 | 取舍 |
| --- | --- | --- |
| **A 共享目录挂载（推荐）** | 入口机 `/data/openresty/logs/` 以 NFS/SMB **只读**导出 → IIMS 宿主机挂载 → compose volumes bind 进容器，**每台一个子目录**（`base_dir/demo-nginx1/`、`base_dir/demo-nginx2/`） | 与立项原意一致；实现最薄。安全收口：导出 `ro` + 仅对 IIMS 服务器 IP 放行 + 入口机 ufw 只加一条；**nginx 绝不直接写 NFS**（本地写 + logrotate 后共享出来，edge_json 手册 §3.4 现状已满足——共享的是 `/data/openresty/logs/` 整目录） |
| B SSH 拉取 | IIMS 定时 `scp/rsync` 拉入口机日志到本地同样目录结构 | 免 NFS 攻击面，但要解决凭据（复用 S5 主机凭据先例）与调度时机，多一个状态面 |

> 方案 A 的 `node` 维度 = 子目录名——这是 `edge_json` 格式**没有 `node` 字段**的补法
> （Doris 版由 Vector enrich 注入 `.node`）。**扫描器按目录枚举节点、不写死节点名**。
> 现场实况（2026-11-16 部署定稿）：宿主目录经 compose `APP_LOG_DIR`（默认
> `/mnt/disk1/work/psp/iims/app-log`）以 `:ro` 挂到容器 `/app/log`，其下子目录为
> `web01/`、`web02/`，与 Vector 手册节点名（`demo-nginx1` / `demo-nginx2`）不同名——
> v1 lite 不展示节点维度、跨节点聚合不受影响；将来若需两版**逐节点**对比，
> 再做子目录改名 / 映射，两版数字才可比。
> 目录不存在/为空 = lite 不可用，页面走失败态，**绝不显示 0**。

**配置唯一入口：环境变量 `IIMS_NGX_LITE_DIR`**（部署事实走 env，同 `IIMS_BASE_URL` /
`IIMS_SELF_NOTIFY_WEBHOOK` 先例，不建表）。空/未设 = lite 数据源不存在，页面照旧只有 Doris。

## 4. 扫描式聚合（零状态，替代水位采集）

### 4.1 为什么不做水位

水位采集（offset + checkpoint + 轮转追踪 + 不重不漏）是重新实现一遍 Vector（评估结论 §三.2）。
扫描式**天然幂等**：同一批文件扫两遍结果一致，没有"不重不漏"问题可言；
代价是每次载入重扫（有 TTL 缓存兜住），收益是零状态、零迁移、代码量约 200–300 行。

### 4.2 目标日的文件选择

logrotate 对 `access.jsonl` 做 daily + `compress` + **无 `delaycompress`**（edge_json 手册 §3.4）——
轮转件**立即压成 `access.jsonl.N.gz`**。目标日 D 的扫描集合：

1. 每节点目录：主文件 `access.jsonl` + 全部轮转件 `access.jsonl.*[.gz]`；
2. **首行探测**：读每个文件首行取起始日，配合文件 mtime 推终止日；
   起始日 ≤ D ≤ mtime 日才纳入扫描（典型情况 = 主文件 + `.1.gz` 两个文件，不扫 14 天全量）；
3. **行级日期过滤**：edge_json 字段顺序固定（`time` 第一字段，手册 §3.1），
   先做 `"time":"<D>T` 前缀匹配快速跳过；解析层对首行做一次「`time` 是否第一字段」断言，
   不满足则该文件退化为逐行全解析——前缀优化失效时正确性不受影响；
4. `gzip.open` 支持压缩件（文本模式，编码 utf-8）。

主文件中途被轮走（`maxsize 1G` 触发非整点轮转）也覆盖：昨天数据在 `.1.gz` 里，
今天数据在新主文件里，两者都按第 2 步规则纳入。

### 4.3 行解析口径（与 Doris 版 SQL 语义逐条对齐）

| 字段 | 口径 |
| --- | --- |
| `time` | ISO8601 带偏移（`2026-11-15T11:03:23+08:00`），`datetime.fromisoformat` 解析；**行所属日 = time 原文前 10 位**（+08:00 原文日，见 §7 对齐项 A-1） |
| `status` / `bytes_sent` / `request_length` / `request_time` | JSON 数值；**解析失败/缺失则该指标不计入分子分母，但行仍计 PV**——「拿不到的不冒充 0」（AGENTS §4 第 3 条） |
| `-` 占位 | `request_time` 为 `-` → 不计入 avg/p95 样本；`upstream_*` 为 `-` → 照常算行、不算重试 |
| `err_cnt` | `status >= 500`（与 `SUM(IF(status>=500,1,0))` 同语义；499 照常计入 PV，不算 err——样例已实测出现 499） |
| `retry_cnt` | `upstream_addr` **含 `,`**（与 `LIKE '%,%'` 同语义：组内重试） |
| `uv` | `remote_addr` 去重集合（跨节点合并 = 并集）；展示层打码走既有 `mask_ip` |
| `avg_rt` | Σ request_time / 计数（跨节点合并 = 加权重算，不是各节点均值再平均） |
| `p95` | **样本内精确分位**（per-uri 收集 request_time 列表、排序取位）；Doris 版是 `percentile_approx` 近似——口径差异写进 lite 脚注（AGENTS §4 第 6 条：差异必须写进报告，不抹平）。内存上界：15 万行/天 × 8B ≈ 1.2MB，安全 |
| 坏行 | 非法 JSON / 缺 `time`：跳过并计入 `parsed_errors`；> 0 时折进 payload `warnings`（「解析失败 N 行已跳过」），不改其他数字 |

### 4.4 节点合并语义（= Doris 表语义）

Doris 表里两台行混在一张表、六条 SQL 均无 node 过滤——lite 合并必须同语义：
**计数相加、UV 并集、avg_rt 加权、peak/hourly 同桶相加后取 max**。
VIP active-backup 下同一请求只到一台（漂移瞬间两台都没记录 = 免费 ARP 秒级黑洞，
规划稿 §7.2——是数据完整性脚注事项，不是合并语义问题），不存在双记相加错误。
「不得相加」口径只适用于 D12 后的实时并发 stub_status（整机全局指标），与本特性无关。

### 4.5 日内时间段过滤（2026-11-20 增补）

页面筛选新增「时间从 / 到」（`HH:MM`，留空 = 查全天；`log_view.parse_hhmm` 校验、
非法当没填），lite 与 Doris 同语义、两版互核不破：

- **过滤点在 source 层**（`_scan_file` 喂聚合器前）：行已按日匹配后，用行时间原串
  与 `log_view.day_time_bounds` 边界（空格换 `T` 成 ISO）做字典序比较——edge_json
  的 `+08:00` 后缀只影响同前缀行的排序（更长串更大），恰好实现**首秒（`>=`）含、
  上界秒（`<`）不含**，与 Doris `time >= ? AND time < ?` 逐秒一致；前缀快速通道
  不受影响（日级前缀先筛，时间段过滤在解析后）；
- **`core/ngx_lite.py` 零改动**：DayAgg / finalize 契约不动，与 Doris SQL 的行键
  对齐测试照旧成立（过滤是扫描范围问题，不是聚合口径问题）；
- 「平均每分钟请求」分母随筛选窗口走（`window_minutes`，全天默认 1440）——
  不然筛选后 PV/1440 会系统性低估。

## 5. 缓存（进程内 TTL，**不引入 Redis**）

- **结论（2026-11-15 评审）**：服务端单 worker 单进程（AGENTS §2 第 9 条禁多副本），
  进程内缓存与 Redis 效果等同；缓存重建 = 一次几秒扫描；为 KB 级 payload 引入常驻中间件
  是负资产，且 lite（轻量兜底）不能比 Doris 主链路多依赖。**Redis 只在出现多实例/跨进程
  共享需求时重评**（目前全部与仓库架构决策方向相反）。
- 形态：`ngx_lite_source` 模块级 TTL 缓存，**缓存对象 = 六个聚合的原始行集**
  （与 `log_query.fetch` 返回的 rows 同构），`collect` 每次从行集走 `build_ngx_*`
  ——与 Doris 路径共用同一段装配代码，缓存不缓存 `elapsed_ms` 等每次真实量。
- TTL：复用 `LOG_CACHE_TTL`（30s，`IIMS_LOG_CACHE_TTL` 已有环境变量），
  **不新增第二个 env**；纯 TTL 失效即可（日志追加型，过期重扫天然正确）。
- 缓存 key（2026-11-20 增补）：`(day, bounds)`——日内时间段不同则行集不同，
  必须分键；同一天的全天默认边界天然共享一条。key 空间仍有界（day 被 30 天夹紧 ×
  用户筛选的有限组合）。
- 并发扫描：接受（只读纯计算、幂等，重复浪费上限 = 一次扫描，不引入锁复杂度）。

## 6. 页面集成（同一页，数据源切换）

- `GET /projects/{id}/ngx?source=lite|doris`（默认：项目有已启用 Doris 实例 → doris；
  否则 `IIMS_NGX_LITE_DIR` 可用 → lite；都无 → 原样 `no_instance` 态文案不变）。
- `live=1` 纪律照旧：**首屏不扫描**，点「载入」才扫（单进程下重 I/O 只应由用户触发，
  与 routes_ngx 现行注释同款理由）。
- 模板：顶部加数据源 chip（Doris / 共享目录）；lite 态隐藏实例下拉，
  脚注换 lite 版：「**仅经入口流量**（R9）· 共享日志目录直读 · 保留 14 天（logrotate）
  · p95 为样本精确分位」；Doris 态脚注不变（30 天 / percentile_approx）。
- 日期夹紧复用 `parse_gen_day`（30 天）不动；**请求日期超出 logrotate 14 天窗口**
  → 扫描结果空 → `STATE_EMPTY`，reason「该日期日志文件已轮转清理（共享目录保留 14 天）」。
- JSON 端点 `/projects/{id}/ngx/live` 同步支持 `source` 参数，payload 形状不变。
- 扫描异常（目录不可读 / gzip 损坏 / NFS hang 断连 IO error）→ `STATE_FAILED`
  带中文可操作 reason（如「共享日志目录不可读：<路径>，请检查挂载」），**路由层不 500**
  （与 Doris collect「任何异常都折成状态」同纪律）。

## 7. 两版对齐项与核对项

| # | 事项 | 说明 |
| --- | --- | --- |
| A-1 | **`gen_day` 时区口径核对（给 Vector 侧）** | Vector transform 用 `format_timestamp!(parse_timestamp!(…%z…), "%Y%m%d")` 推 `gen_day`——VRL 时间戳内部按 UTC 格式化，**跨 0 点的 00:00–07:59（+08:00）行可能落错 UTC 前一日分区**。部署验收时用一行 08:00 前的日志核对 Doris 侧 `gen_day`；若确按 UTC 折算，两版同日 PV 会差 8 小时的量，届时以「行原文日」为唯一口径修 Vector enrich（lite 以行原文日为准） |
| A-2 | UV 可信度 | 两版同源同口径：V8（链路 SNAT）未关闭前 UV 卡照旧显示「待口径确认」 |
| A-3 | 漂移缺口 | 两版同样存在「漂移瞬间两台都没记录」，脚注口径与规划稿 §7.2 一致，v1 都不做缺口标注 |

## 8. 安全与红线对照

| 红线 | 本设计的落实 |
| --- | --- |
| §2.1 不 import Qt | 纯函数层在 `core`，标准库 only（`json`/`gzip`/`datetime`/`pathlib`） |
| §2.2 测试不连真实服务 | 通道层测试 monkeypatch env + `tmp_path` 造文件，绝不真挂 NFS/连入口机 |
| §2.3 落盘重定向 | 扫描零落盘（聚合只在内存），无需重定向 |
| §2.9 scope 第一参数 | 不适用——lite 与 Doris 版同样**无项目维度**（全局数据、项目级页面承载），`routes_ngx` 现行注释已论证；不新增项目作用域查询 |
| 凭据红线 | 无凭据（只读目录）；URI 不含查询串（edge_json 硬红线）；聚合不含 IP 明细（UV 只出计数，`mask_ip` 供未来访客卡） |
| 只读纪律 | 代码只 `open(…, "r")` / `gzip.open` 只读；部署手册强制挂载 `ro`；绝不写共享目录 |
| 路径安全 | 文件路径 = `base_dir + <node>/固定模式`，node 来自目录列举（非用户输入）、day 经 `parse_gen_day` 夹紧——无路径注入面 |

## 9. 测试策略（全部离线）

1. **core 纯函数**：`tmp_path` 造样例 jsonl / `.1.gz`（覆盖：499、304、`-` 占位、
   多值 `upstream_addr`、坏行、跨 0 点两日行、`request_time` 缺失、`time` 非首字段退化路径），
   手算期望断言六聚合；
2. **对齐测试**：同一数据集，lite 聚合行与手写的「Doris SQL 应产出的行 dict」逐键相等
   ——这是两版可比性的机器保证；
3. **I/O 层**：文件发现（首行探测 / mtime 边界 / 中途轮转碎片 / gzip）、
   缓存 TTL（monkeypatch 时钟）、目录缺失 → 失败态文案；
4. **路由层**：`tests/test_server_routes_ngx.py` 追加 source=lite 用例
   （默认源选择、chip 渲染、live 端点、空目录态）；
5. **样例回归**：仓库收录脱敏样例（或按 22 字段格式生成器造数）钉住解析兼容性。

## 10. 实施分批

| 批 | 内容 | 出口 |
| --- | --- | --- |
| S1 | `iims/core/ngx_lite.py` 纯函数层 + 单测（§9.1/9.2） | 对齐测试全绿 |
| S2 | `iims_server/ngx_lite_source.py` I/O 层 + 缓存 + 单测（§9.3） | 文件发现/缓存用例全绿 |
| S3 | `routes_ngx.py` 集成 + 模板 chip/脚注 + 路由测试（§9.4） | `pytest -q tests/test_server_routes_ngx.py` 全绿；页面双源可切 |
| S4 | 通道部署手册 `docs/dev/ngx-lite-dir-rollout.md`（挂载 ro / 子目录命名 / ufw / 容器 volumes / 验收判据，风格对齐 edge_json 手册） | 手册可执行 |

> S1–S3 **零 SQLite 迁移、零新依赖、零 nginx 改动**；上线前提 = D8-A（edge_json）已上线
> 且共享目录通道就绪。主链路（Vector→Doris）验收照常推进，互不阻塞。

## 11. 决策点汇总（2026-11-15 随 S1–S3 实施落定）

| # | 决策 | 落定 |
| --- | --- | --- |
| D-L1 | 通道形态：A 挂载 / B SSH 拉取 | **A 挂载**（已就绪：每台入口机一个子目录 `web01/`、`web02/`，见 §3 现场实况） |
| D-L2 | 默认源：有 Doris 用 Doris、无则自动回退 lite，chip 可手切 | **自动回退 + 手切**（手切 lite 但目录未配置 → failed 态，不静默回落） |
| D-L3 | p95：精确分位（lite）vs percentile_approx（Doris），差异进脚注 | **精确分位**（lite 脚注与接口卡 P95 提示各自写明，不抹平） |
| D-L4 | A-1 `gen_day` 时区核对是否阻塞上线 | **不阻塞 lite**（lite 以行原文日 `time[:10]` 为准；核对仍是 Vector 侧验收项） |

## 12. 实现回写（2026-11-15，S1–S3 完成）

| 项 | 落地 |
| --- | --- |
| 分层 | `iims/core/ngx_lite.py`（纯函数：`parse_line` / `DayAgg` / `finalize`）+ `iims_server/ngx_lite_source.py`（目录发现 / 文件圈定 / 扫描 / TTL 缓存）+ `web/routes_ngx.py`（`source` 参数 + `collect_lite`）+ `templates/ngx.html`（chip / 脚注 / 实例下拉条件渲染） |
| 行键契约 | finalize 六组行与 `log_query._NGX_*` SQL 逐键一致；对齐测试（`tests/test_core_ngx_lite.py::test_alignment_with_doris_sql_semantics`）是两版可比性的机器保证 |
| 文件圈定 | 主文件 + `access.jsonl.*`（gzip 魔数嗅探决定打开方式）；首行起始日 + mtime 终止日；行级 `"time":"<D>T` 前缀快速跳过，首行断言失败退化为逐行全解析（正确性不受影响） |
| 扫描隔离 | 常驻 **daemon** 扫描线程 + `SCAN_TIMEOUT_SECONDS=60`：NFS hard mount 断连（`read` 永不返回）时调用方按超时拿到 failed 态，滞留线程不拖死请求、也不拖死进程退出（§五.5「隔离读取 + 严格超时 + 失败降级」的落实） |
| 失败语义 | 目录未配置 / 不可读 / 无节点子目录 → `LiteUnavailable`；gzip / 解码损坏 → `LiteScanFailed`；超时 → `LiteScanTimeout`——路由层统一折成 failed 态中文文案，**路由层不 500**；行级坏行只计 `parsed_errors` 折进 warnings；**失败不缓存**（与 `log_query.fetch` 同纪律） |
| 缓存 | 模块级 TTL，key = 日期（`parse_gen_day` 夹紧 30 天天然封顶）；TTL 复用 `log_query.LOG_CACHE_TTL`（同 env `IIMS_LOG_CACHE_TTL`，无第二个 env）；命中 `elapsed_ms=0`、`cached=True`（不冒充扫描耗时） |
| 部署参数（2026-11-16 定稿） | **容器内** env `IIMS_NGX_LITE_DIR`（compose 默认 `/app/log`，`${VAR-default}` 语义：`.env` 写 `IIMS_NGX_LITE_DIR=`（空）= 关闭 lite 源）+ **宿主侧** `.env` 键 `APP_LOG_DIR`（默认 `/mnt/disk1/work/psp/iims/app-log`，以 app11 实际挂载点为准）+ compose volumes **`:ro`** bind；`APP_LOG_DIR` 只进 volumes、**不灌进容器 env**（代码零消费）；导出侧收口照 §3（ro + 仅对 IIMS 服务器 IP 放行 + ufw 一条） |
| 测试 | `tests/test_core_ngx_lite.py`（纯函数 + 行键契约 + 对齐）、`tests/test_server_ngx_lite_source.py`（文件圈定 / 扫描 / 缓存 / 失败分类）、`tests/test_server_routes_ngx.py`（双源页面 / JSON / 首屏不扫描红线）——全部离线 |
