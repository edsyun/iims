对比这份现场配置与规划稿假设后，先给一个**必须先核对的发现**，再给完整修改方案。

## ⚠️ 先核对：这份文件的 `/iims` 归属与口述矛盾

这份配置里 `location /iims` 在**第 295 行的 server 块**（`server_name posstore-offline.cdf-hn.com` 的 443）下，而 **443 的 possvc server（第 200 行）里没有 `/iims`**。这与日志规划稿 F5（`IIMS = 443 / possvc / location /iims`）和 F28 的主机形态**都不一致**，正是 D0 缺陷的原始形态（或说明修复方式与规划推荐不同）。请确认这份 `nginx-2.conf` 是哪台机器、是否当前生效版本：

- 若是**备机修复前形态** → F48「已解决」的口述未落地到文件，**上线前必须先跑 D0 验收**（`curl -sk --resolve possvc-offline.cdf-hn.com:443:10.178.8.112 https://possvc-offline.cdf-hn.com/iims/` 应返回 IIMS 页面）
- 若是**主机/修复后现状** → D0 的修复方向是「/iims 留在 posstore」？这需要与文档契约对齐（D5 台账更正范围），且两台 `diff -u` 必须核

**对 `edge_json` 改造本身无影响**——`route` 由 `map $uri` 推导（不依赖 server 归属），`/iims` 在哪个 server 里都正确识别；但三处 `set` 兜底与 edge-iims.conf 要放进 **`/iims` 实际所在的那个 location**。

---

## 方案 A 完整修改（D8-A：整套入口未上线，推荐基线）

### 新文件 ① `/usr/local/openresty/nginx/conf/conf.d/edge-logging.conf`

```nginx
# OpenResty 入口 JSON 日志基线（2026-11-14，方案 D8-A）。由 nginx.conf 的 http{} 内 include 一次。
# 依据：docs/plans/2026-11-13-openresty-iims-observability-planning.md §3.7
# 业务路由用 map 从 $uri 推导（不依赖可伪造的 Host 头）；消费方：看板 dfr_db.log_ngx_access。
map $uri $edge_route {
    default   "other";
    /iims     "iims";
    ~^/iims/  "iims";
}

# 一行一 JSON 对象。escape=json 自 1.11.8；现场 nginx 核心 1.31.1 支持。
# 数值型只放确定单值字段；$upstream_* 重试/跨组时是多值字符串，一律存字符串由消费端解析。
# 硬红线：不记 $request / $request_uri / $args / 任何请求头（查询串可能带凭据）。
log_format edge_json escape=json
    '{'
        '"time":"$time_iso8601",'
        '"request_id":"$request_id",'
        '"route":"$edge_route",'
        '"server":"$server_name",'
        '"host":"$host",'
        '"scheme":"$scheme",'
        '"remote_addr":"$remote_addr",'
        '"xff":"$http_x_forwarded_for",'
        '"method":"$request_method",'
        '"uri":"$uri",'
        '"status":$status,'
        '"bytes_sent":$bytes_sent,'
        '"request_length":$request_length,'
        '"request_time":$request_time,'
        '"upstream_addr":"$upstream_addr",'
        '"upstream_status":"$upstream_status",'
        '"upstream_connect_time":"$upstream_connect_time",'
        '"upstream_header_time":"$upstream_header_time",'
        '"upstream_response_time":"$upstream_response_time",'
        '"queue_start":"$iims_queue_start",'
        '"connection":$connection,'
        '"connection_requests":$connection_requests'
    '}';
```

### 新文件 ② `/usr/local/openresty/nginx/conf/conf.d/edge-iims.conf`

```nginx
# 由 location /iims 内 include（放在既有 proxy_set_header 之后）。
# 固化「请求进入入口」的时刻：$msec 在 log 阶段求值是写日志时刻，直接用会与上游头错位。
set $iims_queue_start $msec;

# 与日志 queue_start 严格同源：替换本 location 原有的 X-Queue-Start 行（见 nginx.conf 改动 ⑥）
proxy_set_header X-Queue-Start "t=${iims_queue_start}000";
proxy_set_header X-Request-ID  $request_id;
add_header      X-Request-ID  $request_id always;   # 4xx/5xx 也回显，便于报障拿 ID

# 按 location 拆错误日志（server 级会误收 /、/adm、/wss/、/img 的错误）
error_log /data/openresty/logs/iims_error.log warn;
```

### 现有 `nginx.conf` 的 6 处改动（按这份文件的行号）

| # | 位置 | 改动 |
| --- | --- | --- |
| ① | 第 7 行 `error_log  logs/error.log warn;` | 路径改为 `/data/openresty/logs/error.log warn;`（级别保持 warn） |
| ② | 第 20 行 `include       mime.types;` 之后 | 加一行 `include       conf.d/edge-logging.conf;` |
| ③ | `map $http_upgrade` 块（47–50 行）之后 | 加一行全局默认（三个 server 全部继承）：`access_log    /data/openresty/logs/access.jsonl edge_json;` |
| ④ | **三个 server 块**的开头（第 117 / 200 / 295 行附近，`server_name` 行后） | 各加一行：`set $iims_queue_start "-";`——非 IIMS 请求的 `queue_start` 兜底为 `"-"`（`set` 不能写在 `http{}`，必须每 server 一行；漏写会 `unknown "iims_queue_start" variable`） |
| ⑤ | server 3 的 `location /iims`（第 388 行）内、既有 `proxy_set_header` 组之后 | 加一行：`include conf.d/edge-iims.conf;` |
| ⑥ | 同一个 `location /iims` 内（第 392 行） | **删除**原有 `proxy_set_header        X-Queue-Start           "t=${msec}000";`——已被 edge-iims.conf 的同源版本替换，保留两行会出现同名头重复且时刻口径不一致 |

其余 location（/、/adm、/wss/、/img）的 `X-Queue-Start` **保持不动**——它们的 `queue_start` 落日志为 `"-"`，上游头行为与今天完全一致。

### 配套：目录准备 + logrotate（两台一致，先备后主）

```bash
# 目录准备（日志规划稿 §3.7.5）
sudo install -d -o cdf-sa -g cdf-sa -m 0755 /data/openresty/logs
sudo mkdir -p /usr/local/openresty/nginx/conf/conf.d
sudo cp /usr/local/openresty/nginx/conf/nginx.conf /data/nginx.conf.$(date +%Y%m%d%H%M).bak
sudo touch /data/openresty/logs/access.jsonl /data/openresty/logs/error.log \
           /data/openresty/logs/iims_error.log
sudo chown cdf-sa:cdf-sa /data/openresty/logs/*.log /data/openresty/logs/*.jsonl
```

**`/etc/logrotate.d/openresty-iims`**（规划稿 §3.7.4 原文，三文件清单）：

```
/data/openresty/logs/access.jsonl
/data/openresty/logs/error.log
/data/openresty/logs/iims_error.log {
    daily
    rotate 14
    maxage 14
    maxsize 1G
    missingok
    notifempty
    compress
    sharedscripts
    create 0644 cdf-sa cdf-sa
    su root root
    postrotate
        /usr/local/openresty/bin/openresty -s reopen >/dev/null 2>&1 || \
        /bin/kill -USR1 "$(cat /usr/local/openresty/nginx/logs/nginx.pid 2>/dev/null)" 2>/dev/null || true
    endscript
}
```

### 语法自检与验收（每台改完必做）

```bash
sudo openresty -t        # 任何 server 漏写 set 兜底会在这里报 unknown "iims_queue_start" variable
sudo logrotate -d /etc/logrotate.d/openresty-iims   # 轮转干跑
sudo openresty -s reload
# 验收：JSON 合法 + 脱敏为 0 + 旧文件停止增长（完整清单见日志规划稿 §3.7.5）
sudo tail -1 /data/openresty/logs/access.jsonl | python3 -m json.tool
sudo grep -cE '\?|Cookie|Authorization|password|token' /data/openresty/logs/access.jsonl   # 期望 0
sudo tail -3 /usr/local/openresty/nginx/logs/access.log             # 旧文件停止增长 = 切换成功
```

---

## 若 A13 实为「仅 IIMS 未上线」（降级路径 B，差异简述）

全局 `access_log`（改动 ③）与 `error_log` 路径（改动 ①）**都不可动**——其余两个 server 继续写默认 combined 的 `logs/access.log`；改为：`edge-logging.conf` 只放 `log_format`（命名为 `iims_json`、字段用 `route` 字面量 `"iims"`），`location /iims` 内加 `access_log /data/openresty/logs/iims_access.log iims_json;`；logrotate **必须同时纳管旧的 `logs/access.log`**（容量大头仍在）。完整配置 = 日志规划稿 §3.3 / §3.7.7。**这条口径需 A13 确认后才能定稿，不要在确认前按 A 实施。**

---

## 上线后与看板/采集的衔接

- `edge_json` 落盘后 **Vector Doris Sink**（已拍板）读 `/data/openresty/logs/access.jsonl`（`decoding.codec = "json"` 直读每行），`node` 列两台分别写 `dfr-nginx1/2`
- 看板页 `dfr_db.log_ngx_access` 的列与本格式的字段**一一对应**（代码已实现，等数据入仓即出数）
- 每个数字口径 = 「仅经入口流量」——直连 `:8642` 的流量不在表里（R9）

需要的话我可以把这份「按现场文件定制的实施版配置」整理成 `docs/plans/` 下的实施文档（含两台部署检查单），或先等您确认那份 `/iims` 归属疑点。

<!-- 以下为现场原始操作记录（保留） -->
sudo systemctl edit openresty

[Service]
LimitNOFILE=1000000

---

## 5000 POS 并发优化（2026-11-14 第二轮）

场景：dfr-nginx1/2（8C/16G/300G，Ubuntu 24.04，nginx + keepalived，VIP 10.178.8.110）承接 5000 台 POS。

**容量核算**：反向代理每请求占 2 个 fd / 2 个 worker_connections 槽位；keepalived 主备下单机可能扛全量——
客户端长连接 ≈5000（HTTP keepalive + `/wss/` 的 WS），上游侧 WS 1:1 钉住 + API 复用池同量级，
**并发 fd ≈ 1.0–1.5 万**。8 worker × 10240 槽位、65535 fd 上限（现场 systemd 记录为 1000000，
合法——需 `fs.nr_open` ≥ 该值，默认 1048576 刚好满足），余量 5–7 倍，配置面够用；
**风险全在「上限是否真的生效」**（见 P0）。两台（主/备）所有改动（conf + sysctl + limits）必须同步、
先备后主——备机随时接管全量 5000 台。

### P0：fd 上限核实（现场 SSH 会话 `ulimit -n` = 1024 的判读）

SSH 会话的 1024 是 systemd 用户会话默认软限，**不是 nginx worker 的生效值**：master 由 root 启动时
`worker_rlimit_nofile 65535` 在降权之前 setrlimit，SSH 会话限制管不到 worker——
所以「配置写了 65535 / 1000000」与「shell 里看到 1024」**可以同时为真**。真相两条命令：

```bash
for p in $(pgrep -f 'nginx: worker'); do grep 'open files' /proc/$p/limits; done
# 期望 soft / hard ≥ 65535（systemd drop-in 生效后应为 1000000）

grep -cE 'too many open files|worker_connections are not enough' /data/openresty/logs/error.log
# > 0 = 已经真实发生过 fd 耗尽，按下面修复后必须复查归零
```

修复（两台同步）：

- **systemd drop-in**（上文现场记录已写）：`LimitNOFILE` 修改必须 **restart** 才生效——reload 不会改
  master 的 limit；restart 有秒级断连、5000 台会自动重连，挑低峰做。改完用上面的 /proc 命令复查。
- **cdf-sa 用户会话顺手修**（防手工启动 nginx / 运维脚本受限）：`/etc/security/limits.d/cdf-sa-nofile.conf`
  写 `cdf-sa soft nofile 65535` 与 `cdf-sa hard nofile 65535`，重新登录生效（`ulimit -Hn` 应显示 65535）。
- 内核天花板核对：`sysctl fs.nr_open fs.file-max`（nr_open 默认 1048576 ≥ 1000000 即可；file-max 是
  自动值，远高于所需）。

### 本轮 nginx.conf 改动（已在 [nginx.conf](nginx.conf) 落好）

| # | 位置 | 改动 | 理由 |
| --- | --- | --- | --- |
| 1 | main | 新增 `worker_shutdown_timeout 60s;` | `/wss/` 的 WS 长连接（read_timeout 3600s）会把 reload 的旧 worker 拖住数小时，fd 双份占用；到点强制断流，POS 自动重连 |
| 2 | http | gzip 开启（JSON/文本，comp_level 4）+ `gzip_proxied any` | 门店弱网省带宽省耗时；默认不压带 Via 的代理请求，any 兜住链路中间层 |
| 3 | http | 新增 `reset_timedout_connection on;` | 读超时连接 RST 立即回收，弱网下 FIN_WAIT 不堆积 |
| 4 | http | access_log 加 `buffer=1m flush=1s` | 高并发下逐条 write 太重；reopen(USR1) 先刷后切，logrotate 安全，Vector 读文件至多延迟 1s |
| 5 | 两处 443 | `ssl_session_timeout 5m → 1h` | 提高会话复用率；惊群重连（keepalived 切换/断网恢复）时握手 CPU 大降 |
| 6 | us_dfr_api | 登记 keepalive 256→1024 的触发条件（注释） | 不盲调：看板里 upstream_connect_time 非 0.000 占比升高 / 上游 TIME_WAIT 偏高时再调 |

**刻意不改**：`worker_connections 10240`（余量足够）、上游 keepalive 256（先看数据）、`http2 on`（核心
1.31.1 支持，但 POS 客户端栈参差、弱网下 h2 队头阻塞可能反伤——建议单台灰度验证后再上）、upstream
`zone`（被动健康检查 per-worker 计数差异影响可忽略）。

### sysctl 配套（防 keepalived 切换惊群：5000 台数秒内同时重连）

```bash
# /etc/sysctl.d/99-nginx-pos.conf，两台一致；somaxconn=8192 已配，此处补其余
net.ipv4.tcp_max_syn_backlog = 8192
net.core.netdev_max_backlog = 16384
net.ipv4.ip_local_port_range = 10240 65535
net.ipv4.tcp_tw_reuse = 1
```
`sudo sysctl --system` 生效；`sysctl net.ipv4.tcp_syncookies` 确认为 1（默认开）。

### 验收

```bash
sudo openresty -t && sudo openresty -s reload
# gzip 生效（注意：响应体 > gzip_min_length 1k 的接口才会压缩，挑实际业务大响应验证）
curl -skI -H 'Accept-Encoding: gzip' --resolve possvc-offline.cdf-hn.com:443:127.0.0.1 \
  https://possvc-offline.cdf-hn.com/ | grep -i content-encoding
# 上游复用健康度：0.000（复用连接）占比应稳定在高位，显著下滑 = keepalive 池该调大了
grep -o '"upstream_connect_time":"[^"]*"' /data/openresty/logs/access.jsonl | sort | uniq -c | sort -rn | head
# 连接水位
ss -s
```

### 两条遗留口径（需现场确认，不阻塞本次改动）

1. `limit_req` 的 200r/s / burst=500 是**每源 IP**：若门店侧 NAT 出口收敛（多台 POS 共享出口 IP），
   限额按出口聚合计算——需按网络拓扑确认出口收敛比例，收敛严重时只能放宽 rate。
2. 客户端 `keepalive_timeout 65` 必须 ≥ POS 轮询间隔，否则每轮轮询重连一次（5000 × TLS 握手）；
   上游 `keepalive_timeout 60s` 必须 ≤ 后端 19000/19001 服务自身的 idle 超时，否则 nginx 会复用到
   对端已关闭的连接（upstream prematurely closed，靠 `proxy_next_upstream_tries 3` 兜底但会放大错误率）。




