# OpenResty 入口日志采集手册：Filebeat Doris 插件（edge_json → demo_db.log_ngx_access）

- 日期：2026-11-15 ｜ 状态：**实施手册（部署件，两台入口机各一份）｜主选路线**
- 数据链路：`.111/.112` 的 `/data/openresty/logs/access.jsonl`（`edge_json`，日志规划稿 §3.7）
  → **Filebeat（apache/doris 官方 beats 插件二进制）**（入口机独立进程，Stream Load 直推 FE）
  → **Doris `demo_db.log_ngx_access`**（动态分区）→ IIMS 入口看板（`/projects/{id}/ngx`，已实现）
- 备选路线：[Vector Doris Sink 手册](ngx-vector-doris.md)（同表同账号同语义，转存档；其 §2 账号、
  §6 网络面、§9 故障表的 Doris 侧实踩对两条路线**通用**）
- 上游文档：
  看板规划（docs/_archive/2026-12-21-process/plans/2026-11-14-openresty-access-dashboard-planning.md[1:]） §3（链路与决策记录）、
  日志规划稿（docs/_archive/2026-12-21-process/plans/2026-11-13-openresty-iims-observability-planning.md[1:]） §3.7（edge_json 基线与 logrotate）
- ⚠️ **口径提醒（写进任何看板/报告）**：表内每一个数字都是**「仅经入口流量」**——
  直连 `:8642` 的流量不经过入口机（R9，日志规划稿 F52/F58）。

---

## 0. 路线对比（为什么是插件二进制；2026-11-15 查证记录）

**原生 Filebeat 没有 http output**——`filebeat` / `metricbeat` / `heartbeat` / `auditbeat` 四份官方
`filebeat.reference.yml` 里 output 仅六种（elasticsearch / logstash / kafka / redis / file / console），
「原版 Filebeat 直推 Stream Load」零插件路线**不存在**。可行路线三选一：

| 路线 | 形态 | 结论 |
| --- | --- | --- |
| **A. Doris 官方 beats 插件**（本手册） | 定制二进制 `filebeat-doris` 直推 Stream Load：多 FE、批量、无限重试、**label 防重**（源码已核：重试复用同一 label，Doris 拒重）——语义与 Vector doris sink 同构 | **主选**。代价：插件内核钉在 beats v7.17.5（2022），升级靠 Doris 侧跟进 |
| B. 原版 Filebeat + Logstash 中转 | Logstash 内置 http output（`format: json_batch`）→ Stream Load | 排除：多一个 JVM 中转（入口机不允许新建进程/用户，得另找机器）；且该 output **无 label 防重** |
| C. 原版 Filebeat + Kafka + Routine Load | 标准流式入仓 | 排除：现场无 Kafka（D9 无眉目），为 12–17 万行/天 引整套基础设施不成立 |

- 关于规划稿原排除理由「社区外部插件维护链劣势」的修正：查证后该插件是 **apache/doris 官方
  extension**（`extension/beats`，[Doris 官方文档收录](https://doris.apache.org/docs/3.x/ecosystem/observability/beats)），
  维护链比「社区插件」强一档；beats 7.17.5 钉版劣势是真实的，已计入选型代价。
- 插件源码要点（`extension/beats/doris/`，2026-11-15 核对）：
  `fenodes` 为配置键（新旧版本通用）、`label = {prefix}_{db}_{table}_{unixmilli}_{uuid}` 且重试复用、
  自动加 `Expect: 100-continue` 与 Basic 认证、`headers` map 透传、`max_retries=-1` 默认无限重试。
- 体量参考：约 60–100 MB/天、12–17 万行/天（日志规划稿 F23 + §3.7.3 估算）——单实例 Filebeat
  远超需求。

## 1. 前置条件核对

与 [Vector 手册 §1](ngx-vector-doris.md) 共用，逐项打勾后不开工：

| # | 前置 | 核对方式 | 与本手册的差异 |
| --- | --- | --- | --- |
| 1 | `edge_json` 已上线 | `sudo tail -1 /data/openresty/logs/access.jsonl \| python3 -m json.tool` 合法 | 相同 |
| 2 | Doris 表已建 | `DESC demo_db.log_ngx_access;` 列与 DDL 对齐（[建表 SQL](../assets/20261115log_ngx_access建表与授权.sql)） | 相同 |
| 3 | 采集账号已建 | `SHOW GRANTS FOR u_dfr;` 仅 demo_db 的 LOAD_PRIV | **复用同一个账号 `u_dfr`@`'%'`**（Vector 手册 §2 实踩结论：host 必须为 `%`，SNAT 漂移）；不要按建表 SQL 里的 `ngx_writer`@IP 旧草案建号 |
| 4 | 网络：入口机 → FE 30080 可达 | `curl http://<fe>:30080/api/health` | 相同（FE HTTP 8030 → NodePort 30080；9030→30030 是 MySQL 查询端口，别混） |
| 5 | **filebeat-doris 二进制介质** | 本手册 §2 | 新增项：内网需外网机下载后拷入 |
| 6 | 变更窗口 | 生产入口机上装组件属变更 | 相同 |

⚠️ **Vector 并行禁令**：Filebeat 与 Vector **绝不可同时跑**——两套水位（registry / checkpoint）互不
感知，同时读 `access.jsonl` = 数据翻倍入仓。切换流程见 §6。

## 2. 安装 filebeat-doris 二进制（两台各一份）

```bash
# 外网机下载（版本与 Doris 官方文档「Download from the Official Website」一致，随包钉死）
wget -O filebeat-doris https://apache-doris-releases.oss-accelerate.aliyuncs.com/extension/filebeat-doris-2.1.1
sha256sum filebeat-doris                        # **记录哈希**，两台装机后核对一致

# 拷入入口机后
sudo install -m 0755 filebeat-doris /usr/local/bin/filebeat-doris
/usr/local/bin/filebeat-doris version           # 应输出 filebeat 7.17.5（插件内核版本）
```

```bash
# 目录与权限（与 Vector 手册 §4 同款布局；运行用户直接用既有 demo——入口机不允许新建用户）
sudo mkdir -p /etc/filebeat-ngx /var/lib/filebeat-ngx
sudo chown demo:demo /var/lib/filebeat-ngx           # registry（水位）目录
head -1 /data/openresty/logs/access.jsonl > /dev/null && echo readable
```

> 7.17 内核**没有 `filestream` GA**，输入用 `type: log`（本手册配置按 7.17 语法写，
> 不要照抄 8.x 的 filestream 示例）。

## 3. 配置文件（核心交付）

### 3.1 `/etc/filebeat-ngx/filebeat.yml`【全文；两台唯一差异 = `node`】

```yaml
# OpenResty 入口访问日志 → Doris（Filebeat Doris 插件路线，2026-11-15）。
# 口径：表内全部为「仅经入口流量」（R9）。手册：docs/dev/ngx-filebeat-doris.md §3。
# 依据 beats 7.17.5 语法（插件内核版本，手册 §0/§2）。

path.data: /var/lib/filebeat-ngx                # registry 水位持久化（轮转后凭它续读）
path.logs: /var/lib/filebeat-ngx/logs

filebeat.inputs:
- type: log
  enabled: true
  paths:
    - /data/openresty/logs/access.jsonl        # 只匹配主文件，不含 .1 等轮转件
  json.keys_under_root: true                   # edge_json 每行展开为事件根字段
  json.add_error_key: true                     # 坏行打 json_error 标记（配下方 drop_event 防毒行）
  fields:
    node: "demo-nginx1"                         # ← .112 上改为 "demo-nginx2"（唯一差异）
  fields_under_root: true
  processors:
  - script:                                    # gen_day = time 前缀去横线（'YYYYMMDD'，
      lang: javascript                         #   对齐 log_record.GEN_DAY 先例，db_models.py:165）。
      source: >                                #   time 是入口机本地时区（CST），取前 10 字符
        function process(event) {              #   即自然日，零时区换算。
          var t = event.Get("time");
          if (t) { event.Put("gen_day", String(t).substring(0, 10).replace(/-/g, "")); }
        }
  - drop_event:                                # 毒行防护：time 缺失的行就地丢弃——否则该行进
      when:                                    #   Stream Load 后因 time NOT NULL 被过滤，
        not:                                   #   max_filter_ratio=0 下整批拒绝 + 无限重试 = 卡死
          has_fields: ["time"]
  - drop_fields:                               # 原始行与文件元数据不进 Doris（省近一半载荷；
      fields: ["message", "log"]               #   多余字段 Doris JSON 导入默认忽略）

queue.mem:
  events: 4096
  flush.min_events: 1000                       # 与 Vector batch.max_events=1000 同量级
  flush.timeout: 10s

output.doris:
  fenodes: ["http://192.0.2.134:30080", "http://192.0.2.135:30080", "http://192.0.2.136:30080"]
  # FE HTTP（8030 → NodePort 30080，2026-11-15 现场确认；9030→30030 是 MySQL 查询端口，采集端不用）
  user: "u_dfr"
  password: "${FILEBEAT_DORIS_PASSWORD}"       # 环境变量注入（§3.3），绝不写进本文件
  database: "demo_db"
  table: "log_ngx_access"
  label_prefix: "ngxlog"                       # {prefix}_{db}_{table}_{ts}_{uuid}；重试复用同一
                                               #   label → Doris 拒重（与 Vector 防重语义一致）
  headers:
    format: "json"
    read_json_by_line: "true"
  bulk_max_size: 1000
  max_retries: -1                              # 无限重试保证数据可靠（插件默认）
  worker: 1

logging:
  level: info                                  # -e 走 journald（§3.2）
```

**设计要点**：

- **`json.keys_under_root` 而不是 `codec_format_string: '%{[message]}'` 原行透传**：透传无法注入
  `node` / `gen_day`，而看板六条查询全部 `WHERE gen_day =` 强依赖（`log_query.py` 的 guard 还会
  拒绝缺 gen_day 的查询）。展开后由 libbeat JSON 编码器重新序列化——它按 JSON 规范转义字段值
  （uri 含引号也安全），**不是** printf 拼串；Doris 端按列名匹配，多余字段（`@timestamp` /
  `agent.*` 等）默认忽略。
- **`gen_day` 用字符串前缀法**（`substring(0,10)` 去横线），不做时区换算——`$time_iso8601`
  是入口机本地 CST 时间，前缀即自然日；与 Vector 手册 `format_timestamp` 的效果等价。
- **轮转配合**：logrotate（日志规划稿 §3.7.4）对 `access.jsonl` 做 rename + `openresty -s reopen`；
  log input 的 harvester 持有旧 fd 读到 EOF，`close_inactive`（默认 5m）后关闭，registry 按
  inode+偏移记水位——**`paths` 不写通配，否则轮转件会被重复读取**。
- **补读策略**：7.17 log input 对新发现的文件默认从头读。全新部署推荐与 D8 上线同窗口（补读无害）；
  从 Vector 切换见 §6 专项预案（先清当日已入仓行再从头补读）。
- **健康与重试**：FE 不可达时无限退避重试（1s→60s），水位不前进也不丢行；Doris 重启期间
  保持采集。

### 3.2 systemd 单元 `/etc/systemd/system/filebeat-ngx.service`

```ini
[Unit]
Description=Filebeat(doris): OpenResty access log -> Doris (log_ngx_access)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=demo
Group=demo
EnvironmentFile=/etc/filebeat-ngx/env
ExecStart=/usr/local/bin/filebeat-doris -e -c /etc/filebeat-ngx/filebeat.yml
Restart=on-failure
RestartSec=5
# 凭据与文件系统保护：采集端只读日志、只写自己的 registry
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/var/lib/filebeat-ngx

[Install]
WantedBy=multi-user.target
```

### 3.3 凭据文件 `/etc/filebeat-ngx/env`（D14 强制项）

```bash
# root 属主 0600；口令与 Vector 手册 §2 的 u_dfr 一致（同一账号，两路线不同时跑）；
# 换口令只改这里 + Doris 侧 ALTER USER。
FILEBEAT_DORIS_PASSWORD='<随机强口令>'
```

> **文件名必须与 unit 里 `EnvironmentFile=` 一字不差**（`/etc/filebeat-ngx/env`）——
> systemd 不认 `.env` 惯例，找不到即 `Failed with result 'resources'`
> （2026-11-15 demo-nginx1 实踩，见 [Vector 手册 §9](ngx-vector-doris.md) 首行）。

```bash
sudo chown root:root /etc/filebeat-ngx/env && sudo chmod 0600 /etc/filebeat-ngx/env
```

凭据面边界（D14）同 Vector 手册 §6：① `u_dfr` 仅 demo_db LOAD_PRIV、② env 0600、
③ ufw 仅放行到 FE 30080 的出站——三条缺一不可。

## 4. 启动与验证（两台各自执行，先备后主）

```bash
# ① 配置校验（不启动）
/usr/local/bin/filebeat-doris test config -c /etc/filebeat-ngx/filebeat.yml
# ⚠️ `test output` 对该插件无意义（插件的 Connect() 是 no-op，连不上也报成功）——连通性看 ②

# ② 手动前台试跑一次（demo 自己跑；log_request 默认 true，每批 Stream Load 响应打到 stdout，Ctrl-C 退出）
FILEBEAT_DORIS_PASSWORD="$(sudo grep -oP '(?<==).*' /etc/filebeat-ngx/env)" \
  /usr/local/bin/filebeat-doris -e -c /etc/filebeat-ngx/filebeat.yml
# 观察："doris stream load response" 里 Status: Success / NumberLoadedRows 持续 > 0

# ③ 正式启动
sudo systemctl daemon-reload
sudo systemctl enable --now filebeat-ngx
systemctl status filebeat-ngx
journalctl -u filebeat-ngx -n 50
```

**数据面验证**（触发几笔请求后；与 Vector 手册 §7 同款）：

```bash
# Doris 侧：两台各自有数、node 正确、gen_day 与当天一致
SELECT node, COUNT(*) AS rows, MIN(time), MAX(time)
FROM demo_db.log_ngx_access WHERE gen_day = '<今天 YYYYMMDD>' GROUP BY node;
SELECT * FROM demo_db.log_ngx_access WHERE gen_day = '<今天>' LIMIT 1;
```

- journal 里定期出现吞吐统计（`total N MB N ROWS, ... R/s`）属正常（`log_progress_interval` 10s）；
- 不应出现持续的 `Label already exist`（偶发 = 重试边界，Doris 拒重即防重生效）；
- IIMS 看板页 `/projects/{id}/ngx?live=1` 出数即全链路贯通。

## 5. 轮转配合专项验收（必做一次）

```bash
SELECT COUNT(*) FROM demo_db.log_ngx_access WHERE gen_day = '<今天>';
sudo logrotate -f /etc/logrotate.d/openresty-iims          # 强制轮转（rename + USR1 reopen）
sleep 60                                                    # 等 harvester 读尽旧 fd 并切新文件
sudo ls -l /data/openresty/logs/                            # access.jsonl.1 已归档、新主文件 0644 demo
journalctl -u filebeat-ngx -n 30                            # 无 parse/连接错误
SELECT COUNT(*) FROM demo_db.log_ngx_access WHERE gen_day = '<今天>';   # 持续增长、无重复暴涨
```

**判读**：Doris 行数 ≈ 两台 access.jsonl 累计行数；轮转瞬间不重不漏。
重复暴涨 → 检查 `paths` 是否误配通配、`/var/lib/filebeat-ngx` 是否可写。

## 6. 从 Vector 切换的专项预案（全新部署跳过本节）

```bash
# ① 停 Vector（配置目录留存，回滚见 Vector 手册 §10 反向操作）
sudo systemctl disable --now vector-ngx

# ② DBA 清当日已入仓行（12–17 万行，秒级）——两套水位互不感知，不清则当日数据重复入仓
DELETE FROM demo_db.log_ngx_access WHERE gen_day = '<切换日 YYYYMMDD>';

# ③ 起本手册采集器：log input 从头读当日文件全量补入，此后单一来源、无人工干预
sudo systemctl daemon-reload && sudo systemctl enable --now filebeat-ngx
```

- 若 DBA 不便执行 ②：接受当日一次性重复（看板当日数字翻倍，口径注明），次日起干净；
- **任何时候**都不要让 `vector-ngx` 与 `filebeat-ngx` 同时处于 running（§1 禁令）。

## 7. 日常运维与常见故障

Doris 侧通用故障（SNAT `%` 授权、30080/30030 端口混用、FE 不可达、换表换库）先查
[Vector 手册 §9](ngx-vector-doris.md)——两条路线共用同一 Doris 面。本手册特有：

| 症状 | 排查 | 处置 |
| --- | --- | --- |
| 启动即退 `unknown output type doris` | `filebeat-doris version`——装成了**原版** filebeat（没有插件） | 换回 §2 的 filebeat-doris 二进制；原版没有该 output |
| `test output` 报成功但 Doris 无数据 | 插件的 Connect() 是 no-op，test output 无意义 | 看前台试跑的 stream load 响应（§4 ②）；连通性问题查 FE 30080 |
| 密码报 401，env 文件里明明有值 | config 里写成了字面量 `${...}` 没展开，或 env 变量名与 yml 不一致 | 变量名 `FILEBEAT_DORIS_PASSWORD` 两处一字不差；`${VAR}` 是 beats 全局替换语法，直接写在 yml 里由进程环境展开 |
| Doris 行数停止增长但 journal 无报错 | `journalctl -u filebeat-ngx` 看是否持续 backoff 重试；`curl http://<fe>:30080/api/health` | FE 不可达 → 网络/FE；无限重试属预期，恢复后自动追平 |
| 大量 `json_error` / dropped 行 | `edge_json` 格式是否被动过（字段增删要同步 DDL + 看板 `ngx.*` SQL） | 格式变更走变更窗口，三处同步（§9）；坏行被 drop_event 挡住是预期行为，不进库 |
| Stream Load 响应 `Status: Fail`、`Message` 提某列 | 报错列名与 `edge_json` 字段集对不上；常见是 time 带 ISO8601 时区后缀被 FE 拒 | 两路线同一风险，找数据平台确认 FE 的 JSON 时间解析口径；不要在采集端改时间格式 |
| 当日数据翻倍 | 是否与 Vector 双跑（§1 禁令）；或 registry 重置导致重读 | 停掉多余采集器；重读窗口的数据由 DBA `DELETE ... WHERE gen_day='...'` 后让其重补——**label 只防同批次重试，不防重新采集** |
| registry 损坏（水位错乱） | `ls -l /var/lib/filebeat-ngx/registry/` | 停服 → 清 registry → 重启（**当日会重读重复入仓**，按上一行处置），最后手段 |
| 升级 filebeat-doris | 关注 apache/doris `extension/beats` 的 go.mod（beats 版本）与官方下载页 | 两台间隔操作，留回滚二进制；升级前先在测试机过一遍 §4/§5 |

## 8. 回滚（不影响 nginx 与 IIMS 主链路）

```bash
sudo systemctl disable --now filebeat-ngx
sudo mv /etc/filebeat-ngx /etc/filebeat-ngx.bak.$(date +%Y%m%d)
```

- Filebeat 是**纯旁路只读**：停掉它 nginx 写日志、IIMS 全部功能不受任何影响；
  已入仓数据保留在 Doris（保留期内看板仍可查历史）。
- 切回 Vector：先按 §6 ②清当日行（两套水位不互认），再按 Vector 手册 §7 启动。

## 9. 与代码库的对应关系

- 看板页：`iims_server/web/routes_ngx.py` + `templates/ngx.html`（commit `844a8b5e`）；
- 查询白名单：`iims_server/log_query.py` 的 `ngx.summary/hourly/routes/top_uris/status/peak`
  （六条全部 `WHERE gen_day =` 强依赖——`gen_day` 缺失的行看板看不见，这就是 §3.1
  必须注入 `gen_day` 的原因）；
- 字段装配口径单源：`iims_server/core/log_view.py` 的 `last_upstream_segment` / `mask_ip` / `build_ngx_*`；
- **表结构或 `edge_json` 字段变更时三处同步**：`edge-logging.conf` → Doris 表 → 上述代码与 SQL，
  并同步本手册 §3.1 与 [Vector 手册 §5.1](ngx-vector-doris.md)（若保留备选路线）。
