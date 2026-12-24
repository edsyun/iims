# OpenResty 入口日志采集手册：Vector Doris Sink（edge_json → demo_db.log_ngx_access）

- 日期：2026-11-14 ｜ 状态：**实施手册（部署件，两台入口机各一份）｜2026-11-15 起转为备选存档**
  （采集器改用 Filebeat Doris 插件路线，主手册见 [ngx-filebeat-doris.md](ngx-filebeat-doris.md)；
  本手册的 Doris 侧准备 §2、网络面 §6 与故障表 §9 对两条路线**通用**，§5 配置全文留作回滚/备选）
- 数据链路：`.111/.112` 的 `/data/openresty/logs/access.jsonl`（`edge_json`，日志规划稿 §3.7）
  → **Vector Doris Sink**（入口机独立进程，Stream Load 直推 FE）
  → **Doris `demo_db.log_ngx_access`**（动态分区）→ IIMS 入口看板（`/projects/{id}/ngx`，已实现）
- 上游文档：
  看板规划（docs/_archive/2026-12-21-process/plans/2026-11-14-openresty-access-dashboard-planning.md[1:]） §3（链路与配置草案）、
  日志规划稿（docs/_archive/2026-12-21-process/plans/2026-11-13-openresty-iims-observability-planning.md[1:]） §3.7（edge_json 基线与 logrotate）
- **适用前提（缺一不可，见 §1）**：`edge_json` 已上线（D8-A）且 `openresty -t` 通过、
  Doris 表已建、D14 凭据三件套已落地、变更窗口已批准
- ⚠️ **口径提醒（写进任何看板/报告）**：表内每一个数字都是**「仅经入口流量」**——
  直连 `:8642` 的流量不经过入口机（R9，日志规划稿 F52/F58）。

---

## 1. 前置条件核对（部署窗口开工前逐项打勾）

| # | 前置 | 核对方式 | 责任方 |
| --- | --- | --- | --- |
| 1 | `edge_json` 已上线 | `sudo tail -1 /data/openresty/logs/access.jsonl \| python3 -m json.tool` 合法（日志规划稿 §3.7.5） | 运维（D8 窗口完成） |
| 2 | Doris 表已建 | `DESC demo_db.log_ngx_access;` 列与 §3 对齐（DDL 见 看板规划（docs/_archive/2026-12-21-process/plans/2026-11-14-openresty-access-dashboard-planning.md[1:]） §4） | 数据平台/DBA |
| 3 | `ngx_writer` 账号已建（§2） | `SHOW GRANTS FOR ngx_writer;` 仅本表 INSERT | 数据平台 |
| 4 | 网络：入口机 → FE 8030 可达 | 入口机 `curl -sS -o /dev/null -w '%{http_code}' http://<fe>:8030/api/health`；ufw 仅对 FE 地址放行 | 运维 + 网络 |
| 5 | Vector 安装介质（内网离线包或 apt 源） | §4 两种方式二选一 | 运维 |
| 6 | 变更窗口 | 生产入口机上装组件属变更 | 决策人 |

---

## 2. Doris 侧准备（数据平台/DBA 执行，一次性）

```sql
-- ① 建表：DDL 全文见看板规划 §4（DUPLICATE KEY + gen_day 动态分区 + 倒排索引草案）。
--    此处不重复；保留期（dynamic_partition.start，默认 -30 天）随 D11 拍板。

-- ② 最小权限采集账号（D14 强制项：只能装库不读数据）。
--    ⚠️ host 用 '%' 而非任何精确 IP/网段（2026-11-15 实踩两次）：FE 走 K8s NodePort，
--    流量被 SNAT 改写源地址，且在 **Node IP（192.0.2.135）与 Pod CIDR（198.18.94.0）之间漂**
--    ——按入口机 IP 甚至 192.0.2.% 授权都会漏。host 收口的活交给网络面（FE 防火墙只放行
--    入口机网段），账号收口靠「仅 demo_db 的 LOAD_PRIV」+ env 0600。
CREATE USER 'u_dfr'@'%' IDENTIFIED BY '<随机强口令>';

GRANT LOAD_PRIV ON demo_db TO 'u_dfr'@'%';

-- 口令生成：openssl rand -base64 24；**口令只进入口机的 env 文件（§5），不进任何文档/commit**。
```

- Stream Load 走 FE HTTP（默认 8030），需要该账号对本表 INSERT——最小权限即够。
- **不要**给 SELECT/ALL：采集端凭据泄露时的爆炸半径 = 只能向一张日志表写垃圾行，
  可快速 `TRUNCATE`（DBA 权限）止血并重放日志文件（Vector checkpoint 可重置）。

---

## 3. Vector 版本与 beta 复核（部署日执行，一次）

- 采集端是**项目组自建的独立进程**——与「监控团队的 OTel Collector 不可用」（F47）无关，不冲突。
- doris sink 在 vector.dev 官方文档内为 **beta**（需 Doris ≥ 1.0；投递语义 **at-least-once**，
  unique label `{label_prefix}_{db}_{table}_{ts}_{uuid}` 使 Doris 拒绝重复 Stream Load 请求）。
- 部署日核对两件事：
  1. `vector --version` 与 [vector.dev doris sink 文档](https://vector.dev/原 docs/reference/（2026-11-23 已撤销）configuration/sinks/doris/) 的
     自本版起支持状态、已知 issue；
     **已复核（2026-11-15）**：demo-nginx2 装的是 `vector 0.61.0`（2026-10-29 构建），两台锁同一版本。
  2. Doris 版本 ≥ 1.0（现场集群版本问数据平台）。
- 体量参考：约 60–100 MB/天、12–17 万行/天（日志规划稿 F23 + §3.7.3 估算，V6 后精确化）
  ——单实例 Vector 远超需求，无 Kafka 必要。

---

## 4. 安装 Vector（两台各一份）

Ubuntu 24.04，二选一：

```bash
# 方式 A：官方 apt 仓库（机器可出网时）——setup 脚本添加源与签名 key，再从源安装
curl -1sLf 'https://repositories.timber.io/public/vector/cfg/setup/bash.deb.sh' | sudo -E bash -
apt-cache policy vector                          # 看可用版本，选定与 §3 复核结论一致的版本
sudo apt-get install vector=0.61.0-1             # **锁版本安装**，避免 apt upgrade 意外升级
sudo apt-mark hold vector                        # 固定版本；升级走 §9 的低峰逐台流程，先 unhold

# 方式 B：离线 deb（内网；版本与 §3 复核结论一致）
wget https://packages.timber.io/vector/0.61.0/vector-amd64.deb   # 外网机下载后拷入
sudo dpkg -i vector_0.61.0_amd64.deb
```

安装后确认：

```bash
vector --version                                 # 必须与 §3 复核的版本一致
# apt 包自带默认单元 vector.service（读 /etc/vector/vector.toml）——**装完立即停用**：
sudo systemctl disable --now vector              # 该单元无配置必然启动失败，留着每次开机报错
systemctl is-enabled vector                      # 应输出 disabled
```

> **踩坑记录（2026-11-15，demo-nginx1）**：误执行 `systemctl enable --now vector` 会报
> `Job for vector.service failed`——那是默认单元找不到 `/etc/vector/vector.toml`，属预期；
> disable 掉、改用本手册的自建单元 `vector-ngx.service`（§5.2）即可，不是安装坏了。

```bash
vector --version
vector validate --no-environment /etc/vector-ngx/vector.toml   # 配置写好后跑（§5）；
# ⚠️ 0.61.0 起 validate 子命令不再收 --config 长参数，配置文件走**位置参数**（主命令 vector --config 不受影响）
```

**运行用户：直接用既有 `demo`（2026-11-15 现场决定：入口机不允许新建用户）**——
不新建 vector 用户，也不用 root 跑采集进程：

```bash
sudo mkdir -p /etc/vector-ngx /var/lib/vector-ngx
sudo chown demo:demo /var/lib/vector-ngx          # checkpoint 目录
# 日志读权限：确认 demo 能读 access.jsonl（demo 本就是 openresty 日志目录的属主运维账号）
head -1 /data/openresty/logs/access.jsonl > /dev/null && echo readable
```

---

## 5. 配置文件（核心交付）

### 5.1 `/etc/vector-ngx/vector.toml`【草案；两台唯一差异 = `node`】

```toml
# OpenResty 入口访问日志 → Doris（看板链路 A，2026-11-14）。
# 口径：表内全部为「仅经入口流量」（R9）。配置依据：docs/_archive/2026-12-21-process/plans/2026-11-14-openresty-access-dashboard-planning.md §3.2。

data_dir = "/var/lib/vector-ngx"                       # checkpoint 持久化（轮转后水位凭它续读）

[sources.ngx_access]
type = "file"
include = ["/data/openresty/logs/access.jsonl"]        # 只匹配主文件，不含 .1 等轮转件
read_from = "beginning"                                # 首次启动从文件头读（见下方「补读策略」）
fingerprint.strategy = "checksum"

[transforms.parse_json]                                # ⚠️ 0.61.0 的 file source 不做 JSON 解码
type = "remap"                                         #   （encoding 只收 charset），每行进 .message 纯文本，
inputs = ["ngx_access"]                                #   ⚠️ 该版本 remap 的 inputs 必填（直连 source 也要显式写）
source = '''                                           #   JSON 展开必须自己做；新版可用 decoding.codec = "json" 替代本 transform
. = parse_json!(.message)
'''

[transforms.enrich]
type = "remap"
inputs = ["parse_json"]                                # 链路：ngx_access → parse_json → enrich → doris
source = '''
.node = "demo-nginx1"                                   # ← .112 上改为 "demo-nginx2"（唯一差异）
.gen_day = format_timestamp!(parse_timestamp!(.time, "%Y-%m-%dT%H:%M:%S%z"), "%Y%m%d")
'''

[sinks.doris]
type = "doris"
inputs = ["enrich"]
endpoints = ["http://192.0.2.134:30080", "http://192.0.2.135:30080", "http://192.0.2.136:30080"]
# FE HTTP（http_port 8030 → K8s NodePort 30080，2026-11-15 现场确认；MySQL 查询端口 9030 → 30030 是另一条线，采集端不用）
database = "demo_db"
table = "log_ngx_access"
label_prefix = "ngxlog"                                # 防重 label：{prefix}_{db}_{table}_{ts}_{uuid}
encoding.codec = "json"
batch.max_events = 1000
batch.timeout_secs = 15                                # 刷新频率（D12 待拍板，15s 为草案默认）
auth.strategy = "basic"                                # **必填**（官方 enum：aws/basic/bearer/custom）
auth.user = "ngx_writer"
auth.password = "${VECTOR_DORIS_PASSWORD}"             # 环境变量注入（§6），绝不写进本文件
```

**设计要点**：
- **轮转配合**：日志规划稿 §3.7.4 的 logrotate 对 `access.jsonl` 做 rename + `openresty -s reopen`；
  Vector 持有旧 fd 读到 EOF 后经 glob 转向新 inode，水位凭 `data_dir` 的 checkpoint 续读——
  **`include` 不写 `*.jsonl*`，否则轮转件会被重复读取**。
- **补读策略**：`read_from = "beginning"` 会在首次启动补读文件全部历史。推荐**与 D8 上线同一窗口
  部署 Vector**（新文件近零流量，补读无害）；若部署晚于上线且不想补历史，把
  `read_from` 改为 `"end"`，差额由看板注明「自 Vector 部署时刻起算」。
- **非 IIMS 请求**（`route = "other"`）同样入仓——看板按 `route` 分列，全量视图不留盲区。
- **健康检查**：doris sink 的健康检查失败**默认不阻止 Vector 运行**（Doris 重启期间保持采集，
  缓冲重试）；`--require-healthy` 是可选项，默认不用。

### 5.2 systemd 单元 `/etc/systemd/system/vector-ngx.service`

```ini
[Unit]
Description=Vector: OpenResty access log -> Doris (log_ngx_access)
After=network-online.target
Wants=network-online.target

[Service]
Type=exec
User=demo
Group=demo
EnvironmentFile=/etc/vector-ngx/env
ExecStart=/usr/local/bin/vector --config /etc/vector-ngx/vector.toml
Restart=on-failure
RestartSec=5
# 凭据与文件系统保护：采集端只读日志、只写自己的 checkpoint
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/var/lib/vector-ngx

[Install]
WantedBy=multi-user.target
```

> `ExecStart` 的 vector 路径按安装方式核对（`command -v vector`）。

### 5.3 凭据文件 `/etc/vector-ngx/env`（D14 强制项）

```bash
# root 属主 0600；口令与 §2 的 ngx_writer 一致；换口令只改这里 + Doris 侧 ALTER USER
VECTOR_DORIS_PASSWORD='<随机强口令>'
```

> **文件名必须与 §5.2 unit 里的 `EnvironmentFile=` 路径一字不差**（`/etc/vector-ngx/env`）。
> 别按惯例写成 `.env`——systemd 不做任何约定式查找，找不到即启动失败
> `Failed with result 'resources'`（§9 故障表首行）。格式是纯 `KEY=VALUE`：
> 不加 `export`、不执行 shell 语法，值含空格才需双引号。

```bash
sudo chown root:root /etc/vector-ngx/env && sudo chmod 0600 /etc/vector-ngx/env
```

---

## 6. 防火墙与网络（ufw 已 active，F26 是现成管控面）

```bash
# 入口机只放行「到 Doris FE 8030」的出站方向即可（出站默认策略若为 deny）：
sudo ufw allow out proto tcp from any to <doris-fe-ip> port 8030 comment 'ngx vector stream load'
# FE 侧（数据平台）：如 FE 前有防火墙，仅对 192.0.2.111/112 放行 8030。
```

**凭据面边界（D14）**：Doris 口令落在两台公网边缘机上，因此 ① 账号最小权限（§2）、
② env 0600（§5.3）、③ 网络面最小放行（本节）三者缺一不可；换口令流程 = Doris `ALTER USER`
→ 改两台 env → `systemctl restart vector-ngx`。

---

## 7. 启动与验证（两台各自执行，先备后主）

```bash
# ① 配置校验（不启动；0.61.0 起 validate 用位置参数，不用 --config）
vector validate --no-environment /etc/vector-ngx/vector.toml

# ② 手动前台试跑一次（demo 自己跑，观察解析与连接，Ctrl-C 退出）
VECTOR_DORIS_PASSWORD="$(sudo grep -oP '(?<==).*' /etc/vector-ngx/env)" vector --config /etc/vector-ngx/vector.toml

# ③ 正式启动
sudo systemctl daemon-reload
sudo systemctl enable --now vector-ngx
systemctl status vector-ngx
journalctl -u vector-ngx -n 50
```

**数据面验证**（触发几笔请求后）：

```bash
# Doris 侧：两台各自有数、node 正确、gen_day 与当天一致
SELECT node, COUNT(*) AS rows, MIN(time), MAX(time)
FROM demo_db.log_ngx_access WHERE gen_day = '<今天 YYYYMMDD>' GROUP BY node;
# 抽一行核对 JSON 字段完整（22 列对齐 edge_json 字段集）
SELECT * FROM demo_db.log_ngx_access WHERE gen_day = '<今天>' LIMIT 1;
```

- Vector 日志里**不应出现**持续的 `label already exist` / ` Too many token` 类报错；
  偶发 label 冲突 = 重试边界，Doris 侧拒重即防重生效。
- IIMS 看板页：`/projects/{id}/ngx?live=1` 出数即全链路贯通。

---

## 8. 轮转配合专项验收（P看-0 出口判据，必做一次）

```bash
# 轮转前 Doris 行数
SELECT COUNT(*) FROM demo_db.log_ngx_access WHERE gen_day = '<今天>';
sudo logrotate -f /etc/logrotate.d/openresty-iims          # 强制轮转（rename + USR1 reopen）
sleep 30                                                    # 等 Vector 读尽旧 fd 余额并切新文件
# 轮转后：新 access.jsonl 持续增长（nginx 在写）且 Doris 行数持续增加、无重复暴涨
sudo ls -l /data/openresty/logs/                            # access.jsonl.1 已归档、新主文件 0644 demo
journalctl -u vector-ngx -n 30                              # 无 parse/连接错误
```

**判读**：Doris 行数 ≈ 两台 access.jsonl 累计行数（label 防重后无重复）；轮转瞬间不重不漏；
若出现重复暴涨 → 检查 `include` 是否误配通配、checkpoint 目录是否可写。

---

## 9. 日常运维与常见故障

| 症状 | 排查 | 处置 |
| --- | --- | --- |
| `vector-ngx` 启动失败，`journalctl` 见 **`Failed to load environment files: No such file or directory`**、结果 `Failed with result 'resources'` | `ls -l /etc/vector-ngx/` 看 env 文件实际叫什么——systemd 不认 `.env` 惯例，只认 unit 里写的路径 | 文件名与 unit 的 `EnvironmentFile=` 路径二选一对齐（`mv` 改名或改 unit），改 unit 后 `daemon-reload`；验证跑通后再 `enable`（2026-11-15 demo-nginx1 实踩：按 `.env` 建文件而 unit 写 `env`） |
| Doris 行数停止增长 | `journalctl -u vector-ngx`；`curl http://<fe>:8030/api/health` | FE 不可达 → 查网络/FE；账号被锁 → 数据平台 |
| 页面「数据暂不可用」但 Vector 正常 | IIMS 侧 Doris 实例配置（看板走项目实例凭据，与 Vector 的 `ngx_writer` 是两条凭据） | 分开排查，不混 |
| 启动即退 `status=78`（EX_CONFIG，配置校验失败） | `vector validate --no-environment /etc/vector-ngx/vector.toml` 看具体行 | 常见：`auth.strategy` 漏写（必填 enum，2026-11-15 demo-nginx1 实踩）；选项名与版本不符——对照 [doris sink 文档](https://vector.dev/原 docs/reference/（2026-11-23 已撤销）configuration/sinks/doris/) |
| Stream Load 报 `Access denied for user '<账号>@<莫名IP>'`（401，healthcheck 却是通的） | 错误里 `@` 后的 IP 不是入口机而是 **K8s Node IP 甚至 Pod CIDR**（实测两者会漂：192.0.2.135 / 198.18.94.0）——NodePort SNAT 改写源地址，精确网段授权必然漏 | DBA 把账号 host 放开为 `'%'`，收口靠 LOAD_PRIV + env 0600 + FE 防火墙（2026-11-15 实踩两次，见 §2）；仍 401 则核对口令两处一致 |
| FE HTTP 端口连不上/`invalid HTTP version parsed` | `telnet <fe> <port>` 看握手——返回 `5.7.99…mysql_native_password` 说明那是 **MySQL 查询端口（9030→NodePort 30030）**，不是 HTTP | Stream Load 必须走 FE **http_port（8030→NodePort 30080）**；两条线端口信息分别找数据平台确认，别混用（2026-11-15 实踩） |
| 大量 parse 报错 | `edge_json` 格式是否被动过（字段增删要同步 §4 表 + 看板 `ngx.*` SQL） | 格式变更走变更窗口，三处同步 |
| 换表/换库 | `vector.toml` 的 `database`/`table` + label_prefix | 同步看板 SQL 白名单的表名 |
| checkpoint 损坏（水位错乱） | 停服务 → 清 `/var/lib/vector-ngx` → 重启（**会重读当日文件**——label 只防同批次重试，不防重新采集，重读即重复入仓） | 最后手段；执行前先 DELETE 当日行或通知看板侧口径 |
| 升级 Vector | 先查 doris sink beta 状态变化 → 测试机验证 → 低峰逐台升级 | 两台间隔操作，留回滚 deb |

---

## 10. 回滚（不影响 nginx 与 IIMS 主链路）

```bash
sudo systemctl disable --now vector-ngx
sudo mv /etc/vector-ngx /etc/vector-ngx.bak.$(date +%Y%m%d)
```

- Vector 是**纯旁路只读**：停掉它 nginx 写日志、IIMS 全部功能不受任何影响；
  已入仓数据保留在 Doris（保留期内看板仍可查历史）。
- 如需连表一起退（罕见）：DBA 对 `log_ngx_access` 停动态分区/归档，看板页保留
  「数据暂不可用」空态（不显示 0，口径红线）。

---

## 11. 与代码库的对应关系（实施已完成，等待数据）

- 看板页：`iims_server/web/routes_ngx.py` + `templates/ngx.html`（commit `844a8b5e`）；
- 查询白名单：`iims_server/log_query.py` 的 `ngx.summary/hourly/routes/top_uris/status/peak`；
- 字段装配口径单源：`iims_server/core/log_view.py` 的 `last_upstream_segment` / `mask_ip` / `build_ngx_*`；
- **表结构或 `edge_json` 字段变更时三处同步**：本手册 §5.1 → Doris 表 → 上述代码与 SQL。
