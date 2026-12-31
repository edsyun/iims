# OpenResty `edge_json` 日志基线上线手册（nginx 侧，两台入口机）

- 日期：2026-11-14 ｜ 状态：**实施手册（变更窗口操作版，先备后主）**
- 设计依据：日志规划稿 §3.7（docs/_archive/2026-12-21-process/plans/2026-11-13-openresty-iims-observability-planning.md[1:]）
  （方案 D8-A 推荐基线；**改口径只能改规划稿，再同步本手册**——两处不一致时以规划稿为准）
- 配套手册：[Vector Doris Sink 采集手册](ngx-vector-doris.md)（本手册完成后执行）
- 产出：全局 `edge_json` 格式 + `/data/openresty/logs/` 三文件 + 一份 logrotate，
  一次变更窗口完成；旧 994 M `logs/access.log` 原地封存（不搬不删不纳入新轮转）
- ⚠️ **上线后所有数字口径 = 「仅经入口流量」**（直连 `:8642` 不在表内，R9）

---

## 1. 开工前核对（三项确认，缺一不开窗）

| # | 确认项 | 核对动作 | 责任方 |
| --- | --- | --- | --- |
| 1 | **A13 口径**：整套入口（3 个 server）未上线，还是仅 IIMS 未上线？ | 一句话确认 | 决策人 |
| 2 | **D0 验收输出**（备机 `/iims` 归属修复的原始证据） | `curl -sk --resolve demo-offline.example.com:443:192.0.2.112 https://demo-offline.example.com/iims/` 返回 IIMS 页面（与 `.111` 一致）+ 两台 `openresty -T` 存档 `diff -u` | 运维 |
| 3 | **人工消费者排查**（生产机侧 ①–④，§5） | cron/自建脚本、`tail -f` 常驻、awk 列号、logrotate 双份规则——两台各跑一次留痕 | 运维 |

> A13 = 「仅 IIMS 未上线」时走 **§8 降级路径 B**，不要按本文主方案（A）实施。

## 2. 现场配置基线与归属警示（2026-11-14 按现场 `nginx.conf` 核对）

- 三 server 结构：80（`demo-test` + `demo-app` + IP）/ 443 demo-app（生产）/ 443 demo-test（压测）；
  `log_format main` 与 `access_log` 均被注释 → 默认 combined 写 `logs/access.log`（注释 ≠ 关闭）；
  无 `conf.d` include；`error_log logs/error.log warn` 在 main——与日志规划稿 F4/F6/F16 一致。
- ⚠️ **`/iims` 归属疑点（必须先核，见核对项 2）**：2026-11-14 拿到的配置文件中
  `location /iims` 在 **443 demo-test server** 下、**443 demo-app server 没有 `/iims`**——
  与 F5「IIMS = 443/demo-app」及 F28 的主机形态不一致，恰为 D0 缺陷原始形态（或修复方式与规划不同）。
  **本手册的改动不受它影响**（`route` 由 `map $uri` 推导，`/iims` 在哪个 server 都正确识别；
  `edge-iims.conf` 放进 `/iims` 实际所在的 location），但**两台 `diff -u` 与 D0 验收必须先做**，
  否则主备上线后行为不对称。
- 本文行号均以该现场文件为准（`nginx-2.conf`，409 行版）；两台如版本有差，按内容定位而非行号。

## 3. 新增文件（两台一致，内容可整块复制）

### 3.1 `/usr/local/openresty/nginx/conf/conf.d/edge-logging.conf`

```nginx
# OpenResty 入口 JSON 日志基线（2026-11-14，方案 D8-A）。由 nginx.conf 的 http{} 内 include 一次。
# 依据：docs/_archive/2026-12-21-process/plans/2026-11-13-openresty-iims-observability-planning.md §3.7
# 业务路由用 map 从 $uri 推导（不依赖可伪造的 Host 头）；消费方：看板 demo_db.log_ngx_access。
map $uri $edge_route {
    default   "other";
    /iims     "iims";
    ~^/iims/  "iims";
}

# 一行一 JSON 对象。escape=json 自 1.11.8；现场 nginx 核心 1.31.1 支持。
# 数值型只放确定单值字段；$upstream_* 重试/跨组时是多值字符串，一律存字符串由消费端解析
# （取最后有效值的口径单源：IIMS iims_server/core/log_view.last_upstream_segment）。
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

### 3.2 `/usr/local/openresty/nginx/conf/conf.d/edge-iims.conf`

```nginx
# 由 location /iims 内 include（放在既有 proxy_set_header 之后）。
# 固化「请求进入入口」的时刻：$msec 在 log 阶段求值是写日志时刻，直接用会与上游头错位。
set $iims_queue_start $msec;

# 与日志 queue_start 严格同源：替换本 location 原有的 X-Queue-Start 行（见 §4 改动 ⑥）。
proxy_set_header X-Queue-Start "t=${iims_queue_start}000";
proxy_set_header X-Request-ID  $request_id;
add_header      X-Request-ID  $request_id always;   # 4xx/5xx 也回显，便于报障拿 ID

# 按 location 拆错误日志（server 级会误收 /、/adm、/wss/、/img 的错误）。
# SSL 握手 / 请求行解析等发生在 location 确定之前的错误仍落全局 error.log。
error_log /data/openresty/logs/iims_error.log warn;
```

### 3.3 现有 `nginx.conf` 的 6 处改动

| # | 位置（按现场文件行号） | 改动 |
| --- | --- | --- |
| ① | 第 7 行 `error_log  logs/error.log warn;` | → `error_log  /data/openresty/logs/error.log warn;`（级别保持 warn，§3.5 结论） |
| ② | 第 20 行 `include       mime.types;` 之后 | 加一行 `include       conf.d/edge-logging.conf;` |
| ③ | `map $http_upgrade` 块（47–50 行）之后 | 加一行全局默认（三个 server 全部继承）：`access_log    /data/openresty/logs/access.jsonl edge_json;` |
| ④ | **三个 server 块**开头（`server_name` 行后，约 117 / 200 / 295 行） | 各加一行 `set $iims_queue_start "-";`——非 IIMS 请求兜底；**`set` 不能写在 `http{}`**，漏写会在 `openresty -t` 报 `unknown "iims_queue_start" variable` |
| ⑤ | `location /iims`（第 388 行）内、既有 `proxy_set_header` 组之后 | 加一行 `include conf.d/edge-iims.conf;` |
| ⑥ | 同一 `location /iims` 内（第 392 行） | **删除**原 `proxy_set_header  X-Queue-Start "t=${msec}000";`——已被 3.2 的同源版本替换，保留两行 = 同名头重复且时刻口径不一致 |

其余 location（/、/adm、/wss/、/img）的 `X-Queue-Start` **保持不动**：其 `queue_start` 落日志为
`"-"`，上游头行为与今天完全一致。

### 3.4 `/etc/logrotate.d/openresty-iims`（新建，两台一致）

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
    create 0644 demo demo
    su root root
    postrotate
        /usr/local/openresty/bin/openresty -s reopen >/dev/null 2>&1 || \
        /bin/kill -USR1 "$(cat /usr/local/openresty/nginx/logs/nginx.pid 2>/dev/null)" 2>/dev/null || true
    endscript
}
```

- 不设 `olddir`（日志与归档同处 `/data` 一个文件系统，无跨设备问题）；
- 无 `delaycompress`（无采集端耦合历史遗留，可去；保留也无害）；
- **旧 `logs/access.log`（994 M）不纳入本清单**——原地封存：不搬不删，它是改造前唯一历史取证来源。

## 4. 目录准备（两台，窗口内先做）

```bash
sudo install -d -o demo -g demo -m 0755 /data/openresty/logs
sudo mkdir -p /usr/local/openresty/nginx/conf/conf.d          # F16：当前无该目录
sudo cp /usr/local/openresty/nginx/conf/nginx.conf /data/nginx.conf.$(date +%Y%m%d%H%M).bak
sudo touch /data/openresty/logs/access.jsonl /data/openresty/logs/error.log \
           /data/openresty/logs/iims_error.log
sudo chown demo:demo /data/openresty/logs/*.log /data/openresty/logs/*.jsonl
```

## 5. 人工消费者排查（窗口前跑，全部只读；判读规则见日志规划稿 §3.7.8）

```bash
# ① cron/自建脚本引用日志路径；② tail -f 常驻（命中必须先停再切换）；
# ③ awk 列号硬编码；④ logrotate 双份规则
sudo grep -rlE 'access\.log|nginx/logs|openresty' /etc/cron* /etc/systemd/system /usr/local/bin /usr/local/sbin /opt 2>/dev/null
ps -eo pid,user,args | grep -E 'tail .*-f|goaccess|awstats|filebeat|fluent|vector' | grep -v grep
sudo grep -rnE 'awk[^|]*\$[0-9]' /usr/local/bin /usr/local/sbin /etc/cron* 2>/dev/null
sudo grep -rn 'openresty\|nginx' /etc/logrotate.d/ /etc/logrotate.conf 2>/dev/null
# ⑤ 仓库侧已核（2026-11-14）：.py/.sh/.yml/.yaml 对 access.log/combined 引用 0 命中（F57）
```

## 6. 上线顺序（先备后主，一次窗口完成）

1. **备机 `demo-nginx2`**：§4 目录 → §3 三个文件 → `sudo openresty -t` → `logrotate -d` 干跑 →
   `sudo openresty -s reload`。**不切 VIP**。
2. **备机即时验证**（`--resolve` 指定备机 IP，SNI/Host 都正确）：

   ```bash
   sudo tail -1 /data/openresty/logs/access.jsonl | python3 -m json.tool     # 必须合法 JSON
   sudo grep -cE '\?|Cookie|Authorization|password|token' /data/openresty/logs/access.jsonl  # 期望 0（命中人工复核，不得直接判 PASS）
   sudo ls -l /data/openresty/logs/                                          # 属主 demo、0644
   sudo tail -3 /usr/local/openresty/nginx/logs/access.log                   # 旧文件停止增长 = 切换成功
   curl -sk --resolve demo-offline.example.com:443:192.0.2.112 https://demo-offline.example.com/iims/
   ```

3. **观察 24 h，方案 A 判据**：`route="other"` 的行**也出现在 `access.jsonl`**（三 server 共写
   一份全量）；`route=iims` 行有非空 `queue_start` 且与上游收到的 `X-Queue-Start` 同源；
   其它行 `queue_start="-"`；`iims_error.log` 正常落盘。
4. **主机 `demo-nginx1`** 同法实施并 reload → 24 h 观察。
5. **两台 `diff -u`**（`nginx.conf` + `conf.d/`）确认字节一致——**同时是 D0 的新基线验收**
   （F28 消失；F27 已由 F39 消除）。

## 7. 回滚（随时可退，规划稿 §7.4）

```bash
# 恢复窗口前的 nginx.conf 备份 + 移走两个 edge-* 片段（方案 A 文件名）+ reload
sudo cp /data/nginx.conf.<时间戳>.bak /usr/local/openresty/nginx/conf/nginx.conf
sudo mv /usr/local/openresty/nginx/conf/conf.d/edge-logging.conf /tmp/
sudo mv /usr/local/openresty/nginx/conf/conf.d/edge-iims.conf /tmp/
sudo openresty -t && sudo openresty -s reload
```

- 已产生的 `/data/openresty/logs/*` 与 logrotate 配置保留无害（确认无引用后再清理）；
- 封存的旧 `logs/access.log` **不删**；logrotate 编号文件与新规则不要混管。

## 8. 降级路径 B（仅当 A13 = 「仅 IIMS 未上线」；与方案 A 互斥）

全局 `access_log`（改动 ③）与 `error_log` 路径（改动 ①）**都不可动**——其余两个 server
继续写默认 combined 的 `logs/access.log`。差异清单：

- `edge-logging.conf` 只保留 `log_format`，命名 **`iims_json`**、`route` 用字面量 `"iims"`；
- `location /iims` 内加 `access_log /data/openresty/logs/iims_access.log iims_json;`
  （独立文件、独立格式名），`error_log` 拆 location 级不变；
- logrotate 清单**同时纳管默认 `logs/access.log`**（容量大头仍在），轮转计划仍需独立上线（D6）；
- 完整配置 = 日志规划稿 §3.3 / §3.7.7，其验收判据与方案 A **相反**（新文件只含 `/iims`，
  出现非 IIMS 请求即为配置错误）。

## 9. 完成后的衔接

1. **采集**：执行 [Filebeat Doris 插件手册](ngx-filebeat-doris.md)（主选，2026-11-15 起；
   `access.jsonl` 即其数据源）；[Vector Doris Sink 手册](ngx-vector-doris.md) 为备选存档
   （两条路线绝不可同时跑——两套水位互不感知，双跑即翻倍）；
2. **看板**：`demo_db.log_ngx_access` 建表 + 入仓后，`/projects/{id}/ngx?live=1` 出数；
3. **口径**：看板/报告所有数字注明「仅经入口流量」——直连 `:8642` 不在表内（R9）；
4. **字段变更纪律**：`edge_json` 字段增删 = 三处同步（本手册 3.1 → Doris 表 → IIMS
   `log_view`/`ngx.*` SQL），并过变更窗口。
