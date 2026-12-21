# OpenResty 访问日志看板：用户访问统计 / 接口性能 / 并发监控 规划

- 日期：2026-11-14（初稿，四批一体产出）
- 状态：**规划稿（待拍板）**——只出规划，不改代码、不改生产配置、不连生产机器；
  页面 / 表结构 / Vector 配置均为【建议】或【草案】，实施须按 §7 分期与前置清单另行开窗
- 任务来源：[看板规划提示词](../prompts/2026-11-13-openresty-access-dashboard-prompt.md)（本文件按其四批结构产出）
- 上游规划：[OpenResty 入口监控与日志配置规划](2026-11-13-openresty-iims-observability-planning.md)
  （证据索引 F1–F58、§3.7 `edge_json` 基线、§7.5 分期、§8 汇总表——下文简称「日志规划稿」）
- 已拍板决策（2026-11-14 决策人口头选定，**口述 ≠ 定稿**，规划评审时复确认）：
  ① 数据链路 = **A：Doris 管道**；② 采集端 = **Vector Doris Sink**；
  ③ D14 凭据面升级为强制项（§3.5）

> 本文用四个标签区分结论性质：**【已核实】**＝有现场输出 / 代码行号 / 官方文档引证；
> **【建议】**＝本次给出的方案；**【待拍板】**＝需决策才能实施；**【草案】**＝可直接试用的配置 / DDL 初版。

---

## 0. 结论先行

1. **数据流定稿（D10 口头拍板）**：
   `.111/.112` 的 `/data/openresty/logs/access.jsonl`（`edge_json`，日志规划稿 §3.7）
   → **Vector Doris Sink**（两台各一个独立进程，Stream Load 直推，label 防重）
   → **Doris 表 `dfr_db.log_ngx_access`**（按天动态分区，对齐 `log_record` 先例）
   → **IIMS 只读看板页**（复用日志页「首屏不查库」模式，SQL 白名单）。
2. **口径红线（不可谈判）**：看板**每一个指标**的脚注都注明
   **「仅经入口流量 · 数据源 `log_ngx_access` · 节点 = 主备两台分别展示」**。
   依据：直连 `:8642` 通路存在（F52「直连 HTTP 必须」+ F58 compose `0.0.0.0:8642:8642`），
   直连流量不经过入口 → 入口日志不是 IIMS 全量（R9）。
3. **三类需求的覆盖与缺口**：访问统计 / 接口性能 / **事后**并发（QPS 分桶）由本链路完整覆盖；
   **实时并发**（此刻的 Active/Waiting 连接数）日志算不出来——链路 A 不覆盖，
   需补链路 C（`stub_status` 回环 8088，日志规划稿 P2），**是否补由 D12 拍板**（§6）。
4. **第一前置仍是 D8**：`edge_json` 未上线前没有干净数据源（combined 含查询串 R1，不入仓）。
   上线手册 = 日志规划稿 §3.7.5 / §7.1 / §7.4（备后主、一次窗口、验收与回滚齐全）。
5. **「用户」= IP 级访客**：`edge_json` 刻意不记 Cookie / 请求头（凭据红线），
   日志里没有登录用户身份；登录用户维度走应用侧 `audit_log`（D1 修复后 IP 才可信），另立卡不混入本看板。
6. **IIMS 单 worker 不参与采集**：Vector 是入口机上的独立进程；IIMS 只做只读查询页面，
   沿用日志页教训——**首屏不查 Doris、用户动作触发**（`routes_logs.py:4-10` 注释：同步查 Doris
   一条 1 秒的查询会让全站卡住）。

---

## 1. 需求与解读边界（沿用提示词 §1，评审通过后并入本稿）

用户原话（2026-11-13）：「未来通过监控 openresty 的访问日志，进行用户访问统计，
系统接口性能监控，系统访问并发监控等。」

三条解读边界：
1. **IP 级访客 ≠ 登录用户**（见 §0.5）；
2. **并发分两层**：实时（`stub_status`）与事后（日志分桶）——本稿默认只做事后层，
   实时层待 D12；
3. **全部指标 = 「仅经入口流量」口径**（见 §0.2）。

---

## 2. 指标字典（看板正式口径，第 3 批成果）

> 每个指标的「脚注列」内容将原样出现在看板页面上。类型列标明页面展示形态。

### 2.1 用户访问统计

| 指标 | 数据源字段 | 计算 | 口径脚注（页面原文） |
| --- | --- | --- | --- |
| PV 趋势（日/时） | `time` / `route` / `server` | 计数分桶 | 仅经入口流量；含全部 3 个 server，`route=iims` 单列 |
| UV（独立 IP 数） | `remote_addr`（回退 `xff` 最右） | 去重计数 | **⚠️ 可信度依赖 V8（链路有无 SNAT）**：V8 未关闭前一律显示「待口径确认」；若确认有 SNAT，UV 将聚合为少数设备 IP，口径需按「入口看到的对端」重写 |
| Top N 访客 | `remote_addr` | 聚合 + 展示层打码（`10.191.*.*`） | 明细 IP 只进 Doris 不进页面（D13 拍板打码规则） |
| 域名 / 路由分布 | `host` / `route` / `server` | 分组计数 | `route` 由 map 从 `$uri` 推导（§3.7.3），不依赖可伪造的 Host 单独判定 |
| 状态码分布 | `status` | 2xx/3xx/4xx/5xx 分组 | 5xx 率注明「仅经入口流量」 |
| 流量 | `bytes_sent` / `request_length` | 求和 | 配合 `100m` 上限排查大请求 |

### 2.2 系统接口性能监控

| 指标 | 数据源字段 | 计算 | 口径脚注 |
| --- | --- | --- | --- |
| P50 / P95 / P99 耗时 | `request_time` | 按 `uri` / `route` 分组百分位 | Doris SQL `percentile_approx` |
| 慢接口 Top N | `uri` + `request_time` | P95 排序 | 阈值线随 D11/D13 拍板；只展示不告警（告警另走 D3） |
| 耗时分解 | `upstream_response_time` −> 与 `request_time` | nginx 侧开销 = `request_time − upstream_response_time`；后端吐 body ≈ `response − header` | **`upstream_*` 是逗号/冒号多值字符串**（官方文档已核对），消费端取**最后一个有效值**——取值函数在 IIMS 侧统一实现并离线单测 |
| 重试率 | `upstream_addr` | 含逗号的行占比 | 含冒号 = 跨组内部重定向（`error_page`/`X-Accel-Redirect`） |
| 上游失败 | `upstream_status` | 含 502/503/504 计数 | 无法选服务器时上游状态是 502 |
| 4xx/5xx 率（按接口） | `status` / `uri` | 分组占比 | 与 `iims_error.log` 的限流/摘除信号互证（A9：上线后重新采样再定正则） |

### 2.3 系统访问并发监控

| 指标 | 数据源 | 计算 | 口径脚注 |
| --- | --- | --- | --- |
| 分钟级 QPS 峰值曲线 | `time` | 按分钟分桶计数，取峰值时段 | **事后口径**——不冒充实时并发 |
| QPS 按 route 分布 | `time` + `route` | 分桶分组 | iims vs other 分列 |
| keepalive 复用 | `connection_requests` | 分布直方图 | 复用率骤降通常 = 客户端行为变化 |
| （D12 后）实时并发 | `stub_status`（回环 8088） | Active / Reading / Writing / Waiting | **整机全局指标，不能算 IIMS QPS**；主备两台分别展示并标注节点，**不得相加**（日志规划稿 §7.2：VIP 漂移后主备角色互换） |
| （D12 后）VIP 漂移缺口标注 | 两台日志按 `time` 拼接 | 缺口区间标注 | 漂移瞬间两台都没记录 ≠ 没流量（免费 ARP 秒级黑洞，§7.2） |

---

## 3. 数据链路定稿（第 2 批成果；D10 口头拍板 + 实施设计）

### 3.1 拍板情况

| 项 | 状态 |
| --- | --- |
| 链路选型 | **A：Doris 管道**（2026-11-14 口头选定；B/C/D/E 备选与排除理由见提示词 §4 对比表） |
| 管道形态 | **① Vector Doris Sink**（同日口头选定；Filebeat 插件排除为主选——社区外部插件维护链劣势；Kafka+Routine Load 待 D9 有眉目；Stream Load 脚本为 D12 接受分钟级批次时的回退路径） |
| 管道形态（**2026-11-15 改定**） | **② Filebeat Doris 插件**（apache/doris 官方 extension 二进制，直推 Stream Load；查证修正：原生 Filebeat 无 http output，「零插件直连」不存在，三路线对比见[采集手册 §0](../dev/ngx-filebeat-doris.md)；原排除理由针对「社区外部插件」，查证后为 Doris 官方 extension，但 beats 7.17.5 钉版代价保留；Vector 手册转备选存档） |
| 定稿程序 | 两次均为口头拍板——本稿 §6 汇总后随规划评审一并复确认 |

### 3.2 Vector 部署设计【草案】

> **实施手册已单列**：[docs/dev/ngx-vector-doris.md](../dev/ngx-vector-doris.md)
> （前置核对、Doris 侧账号、安装、配置全文、凭据/防火墙、启动验证、轮转专项验收、
> 回滚与故障表——部署时以手册为准，本节保留设计依据）。

```toml
# /etc/vector-ngx/vector.toml —— .111 与 .112 各一份，仅 node 字段不同
data_dir = "/var/lib/vector-ngx"                 # checkpoint 持久化目录

[sources.ngx_access]
type = "file"
include = ["/data/openresty/logs/access.jsonl"]  # 不含 .1 等轮转件
read_from = "beginning"                          # 首次；checkpoint 后按水位续读
decoding.codec = "json"                          # edge_json 每行直接解析为 event 字段
fingerprint.strategy = "checksum"

[transforms.enrich]
type = "remap"
source = '''
.node = "dfr-nginx1"                              # .112 上写 dfr-nginx2
.gen_day = format_timestamp!(parse_timestamp!(.time, "%Y-%m-%dT%H:%M:%S%z"), "%Y%m%d")
'''

[sinks.doris]
type = "doris"
inputs = ["enrich"]
endpoints = ["http://<doris-fe-host>:8030"]      # FE HTTP；生产地址按 D14 细则提供
database = "dfr_db"
table = "log_ngx_access"
label_prefix = "ngxlog"                           # 防重 label：{prefix}_{db}_{table}_{ts}_{uuid}
encoding.codec = "json"
batch.max_events = 1000
batch.timeout_secs = 15                           # D12 拍板刷新频率
auth.user = "ngx_writer"                          # 最小权限账号（仅 INSERT 本表）
auth.password = "${VECTOR_DORIS_PASSWORD}"        # 环境变量注入，systemd EnvironmentFile 0600
```

**设计要点与依据**：
- **独立进程，与 IIMS 解耦**（提示词红线 4 / 单 worker）：Vector 挂在入口机，Doris 不可达时
  自带重试与磁盘缓冲，绝不影响 nginx 写日志、更不影响 IIMS。
- **轮转配合**：日志规划稿 §3.7.4 的 logrotate 对 `access.jsonl` 做 rename + USR1；Vector 的
  file source 持有旧 fd 读到 EOF 后经 glob 转向新 inode，checkpoint 记录的是文件指纹 +
  字节水位——**验收时专项测一轮 `logrotate -f` 后水位不重不漏**（§7 P看-0 出口判据）。
- **`decoding.codec = "json"`**：`edge_json` 每行即 JSON 对象，直接展开为 event 字段，
  与 §4 表列一一对应；`gen_day` 由 transform 从 `time` 推导（对齐 `log_record.GEN_DAY`
  的 `'YYYYMMDD'` 字符串先例，`iims/core/db_models.py:165`）。
- **beta 状态复核**：doris sink 在 vector.dev 官方文档内为 beta（需 Doris ≥ 1.0），
  at-least-once + label 防重——实施前按部署时点 Vector 版本复核状态与已知 issue。
- **凭据面（D14 强制项，2026-11-14 随拍板升级）**：Doris 凭据落在两台入口机（公网边缘）→
  ① 专用账号 `ngx_writer` 仅对 `log_ngx_access` INSERT；② 凭据经 systemd `EnvironmentFile`（0600）
  注入，不进 vector.toml、不进任何产物；③ Doris FE 8030 在入口机 ufw（已 active，F26）上
  仅对 FE 地址放行；④ Doris 侧网络面确认 FE 对入口机 IP 可达（数据平台配合项）。

### 3.3 现存体量【已核实 + 估算】

combined 34 MB/天（F23 实测）；`edge_json` 单行约 400–550 B → **约 60–100 MB/天、12–17 万行/天**
（日志规划稿 §3.7.3 估算，V6 的 `wc -l` 后精确化）。两台合计同量级——Vector 单实例吞吐
远超需求，Kafka 形态在本体量下属于过度设计（D9 未立项亦不阻塞本链路）。

---

## 4. Doris 表设计（第 3 批成果）【草案，字段对齐 edge_json】

```sql
CREATE DATABASE IF NOT EXISTS dfr_db;   -- 已存在（log_record 同库），仅示意

CREATE TABLE dfr_db.log_ngx_access (
    time          DATETIME     NOT NULL,          -- $time_iso8601
    gen_day       VARCHAR(8)   NOT NULL,          -- 'YYYYMMDD'，分区键（对齐 log_record.GEN_DAY 先例）
    node          VARCHAR(16),                    -- dfr-nginx1 / dfr-nginx2（Vector enrich 注入）
    server        VARCHAR(128),                   -- $server_name
    host          VARCHAR(128),                   -- 客户端 Host
    route         VARCHAR(16),                    -- map 推导：iims / other
    remote_addr   VARCHAR(64),
    xff           VARCHAR(256),
    method        VARCHAR(8),
    uri           VARCHAR(2048),
    status        INT,
    bytes_sent    BIGINT,
    request_length BIGINT,
    request_time  DOUBLE,
    upstream_addr VARCHAR(512),                   -- 多值字符串，原样入仓
    upstream_status VARCHAR(128),
    upstream_response_time VARCHAR(128),
    upstream_connect_time VARCHAR(128),
    upstream_header_time VARCHAR(128),
    request_id    VARCHAR(64),
    queue_start   VARCHAR(32),                    -- 非入口时刻为 '-'
    connection    BIGINT,
    connection_requests INT,
    INDEX idx_uri  (uri)  INVERTED,               -- 慢接口检索（D11/D13 拍板是否保留）
    INDEX idx_xff  (xff)  INVERTED
)
DUPLICATE KEY(time, gen_day, node)
PARTITION BY RANGE(gen_day) ()                     -- 分区键 gen_day
DISTRIBUTED BY HASH(node) BUCKETS 1                -- 小体量 1 bucket 足够
PROPERTIES (
    "dynamic_partition.enable" = "true",
    "dynamic_partition.time_unit" = "DAY",
    "dynamic_partition.start" = "-90",             -- 保留 30 天（D11 拍板，可改 -90）
    "dynamic_partition.end" = "3",
    "dynamic_partition.prefix" = "p",
    "replication_num" = "2"                        -- 按集群默认，数据平台确认
);
```

**设计要点**：
- **对齐先例**：`log_record` 的 `GEN_DAY` 分区风格（F11/F12）；Duplicate Key 模型适合
  追加型日志；动态分区自动过期替代手工 TTL——属性名经官方文档核对
  （`dynamic_partition.enable/time_unit/start/end/prefix`）。
- **多值字符串原样入仓**：`upstream_*` 在重试时是逗号/冒号多值（官方文档已核对），
  Doris 侧也保持字符串，取值逻辑统一在 IIMS 消费端（§2.2 脚注）——**不在入库层做拆分**，
  保持「一份原始事实，多种消费口径」。
- **`node` 列是主备拼图的钥匙**：两台日志按 `time` 拼接、分别展示（§2.3）、
  漂移缺口标注（§7.2 通用原则）都依赖它。
- **IIMS 本地不建日志表**：数据只在 Doris；IIMS 若需要日聚合缓存（日志页 `log_error_snapshot`
  先例），见 §5.3 的可选快照表——是否做待 D12 拍板。
- **建表执行人**：数据平台 / DBA（需 §7 前置清单里的配额确认），IIMS 只获只读账号。

---

## 5. IIMS 只读看板设计（第 3 批成果）

### 5.1 页面信息架构【建议】

单页三区块（新路由 `/ngx-dashboard`，全局运维入口维度），每卡片自带 §2 的口径脚注：

| 区块 | 卡片（初版） | 主查询形态 |
| --- | --- | --- |
| ① 访问统计 | PV 趋势（日/时切换）、UV 卡（V8 未关闭前显示「待口径确认」）、Top N 访客（打码）、域名/路由分布、状态码分布 | 按 `gen_day` 范围聚合 |
| ② 接口性能 | P50/P95/P99 按 uri 表格、慢接口 Top N、5xx/4xx 率、重试率、上游失败计数 | `percentile_approx` + 分组 |
| ③ 并发 | 分钟级 QPS 曲线 + 峰值标注、keepalive 直方图；（D12 后）实时并发卡（两台分列） | 分桶计数；（若补 C）SSH 拉取 stub_status |

**交互纪律（沿用日志页教训）**：首屏只渲染筛选器与「—」空态，点「载入」才发 Doris 查询
（`routes_logs.py:4-10`：同步查生产 Doris 会让单 worker 全站卡住）；查询超时与失败态给
「下一轮巡检 / 重试 / 采集检查」类下一步动作（慢 SQL 页先例）。

### 5.2 查询实现约束

- **SQL 白名单**：看板查询全部走 dao 层白名单函数（`log_query` 先例），不接受页面拼 SQL；
  `uri` / `xff` 的模糊检索只能命中倒排索引列，且默认打码输出。
- **§2.9 适用范围说明（设计注意项，评审时确认）**：入口日志是**全局基础设施维度**，
  不属于任何 IIMS 项目——查询函数不取 project `scope` 参数。这与 AGENTS §2.9
  「`scope` 必须是项目作用域查询的第一个位置参数」不冲突：该条约束的是**项目作用域查询**，
  本页查询不是项目作用域查询；规划评审时按此对齐并在代码注释写明。
- **Doris 连接复用**：沿日志页的独立缓存与连接池评估结论
  （`docs/designs/2026-11-13-log-query-cache-pool-assessment.md`——日志查询模式与巡检差异大），
  看板查询频率更低，优先复用该评估给出的连接池形态，不新建第二套。

### 5.3 可选本地快照表【建议，待 D12】

若看板首屏要秒开（避免每次现算 Doris 聚合），可建 IIMS 本地日聚合快照表
`ngx_access_daily_snapshot`（表为唯一权威；**登记 `retention._TABLES`**，保留 90 天），
由后台批次刷新——是否值得做由 D12（刷新频率）拍板；不做则首屏直查 Doris（可接受，
查询都有分区裁剪）。

### 5.4 测试策略（离线，不连真实 Doris / 网络）

- 固定 `edge_json` 夹具样本：合法行 / 多值 `upstream_*` 行 / 伪 XFF 行 / 4xx / 5xx /
  空字段（`-`）——多值取最后有效值的函数、`gen_day` 推导、打码函数全部离线单测；
- Doris 查询函数按仓库惯例注入假连接 / 夹具结果断言 SQL 形态；
- Vector 配置本身属部署件，在 §7 P看-0 窗口验证（`vector validate` + 试跑）。

---

## 6. 决策卡状态汇总（第 2 批成果；编号接续日志规划稿 D9）

| 卡 | 内容 | 状态 |
| --- | --- | --- |
| D10 | 数据链路与管道形态 | ◐ **口头拍板**：A + Vector Doris Sink（2026-11-14）——随本稿评审复确认后转「已定稿」 |
| D11 | Doris 表保留期（`dynamic_partition.start`，默认 −30 天）与倒排索引取舍 | 【待拍板】 |
| D12 | 刷新频率（`batch.timeout_secs`）；首屏是否建本地快照表（§5.3）；**是否补链路 C 实时并发** | 【待拍板】 |
| D13 | IP 展示打码规则、Top N 形态、倒排检索是否对页面开放 | 【待拍板】 |
| D14 | 采集端凭据细则 | ◐ 强制项已定（§3.2 ④）；具体账号/网络放行待运维/数据平台 |
| D15 | （如需）共享存储等备选设施 | 【休眠】——链路 A 已定，本卡仅在 A 推翻时复活 |

**前置依赖（未关闭，随日志规划稿 §8）**：D8（第一前提）、A13/D0（上线口径）、
V8（UV 口径）、V11/R9（直连面量化）、V6（体量精确化）。

---

## 7. 分期与验收（第 4 批成果）

| 期 | 内容 | 估工 | 出口判据 |
| --- | --- | --- | --- |
| P看-0 | **Doris 表创建 + Vector 两台部署 + 数据流验证**（需变更窗口 + 数据平台配额 + D14 凭据落地） | S~M | `log_ngx_access` 有两台数据且 `node` 正确；`logrotate -f` 后 Vector 水位不重不漏（专项验收）；Doris 侧 label 无重复拒绝告警；入口机 ufw 仅新放行 FE 8030 |
| P看-1 | **IIMS 只读看板页**（§5 三区块 + 口径脚注 + SQL 白名单）+ 离线测试全绿 | S~M | 页面三类卡片可出数；脚注齐全；单测覆盖多值取值 / `gen_day` / 打码；不连真实 Doris 的测试通过（AGENTS §2.2） |
| P看-2（可选） | stub_status 实时并发卡（D12 拍板后）+ 本地快照表（§5.3） | S | 实时卡两台分列、不相加；快照表已登记 `retention._TABLES` |

**上线前置清单**：① D8 已上线（`edge_json` 落盘，§3.7.5 验收通过）；② A13/D0 已关闭；
③ 数据平台确认 `dfr_db` 配额与 `replication_num`；④ D11/D12/D13 拍板；⑤ D14 凭据落地；
⑥ 变更窗口（两台装 Vector + 建表）。

---

## 8. 红线自检（提示词 §7 逐条）

- [x] 每个指标都标了口径（经入口 / 整机全局 / 事后 / 实时）与数据源字段（§2 三张表）。
- [x] UV 口径处引用了 V8 现状，未默认「无 SNAT」（§2.1 明示「待口径确认」）。
- [x] 看板与阈值告警/时序 scope 未混设计——慢接口只展示不告警，告警另走 D3（§2.2）。
- [x] IIMS 本地不建日志表；可选快照表已标注须登记 `retention._TABLES`（§4 / §5.3）。
- [x] 无 `$request` / 请求头 / 凭据落盘设计；IP 展示层打码、明细只进 Doris（§2.1 / D13）。
- [x] 两台日志拼接与 VIP 漂移口径符合 §7.2（`node` 列 + 不得相加，§2.3 / §4）。
- [x] 未 resurrect OTel Collector / 路径 D（F47 已否决）——Vector 是项目组自建独立进程。
- [x] 估工引用实测数据（F23 / §3.7.3 估算 / V6 待精确化）——§3.3。
