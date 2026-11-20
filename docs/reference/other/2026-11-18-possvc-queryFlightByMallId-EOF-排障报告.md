# 生产故障排障报告：`queryFlightByMallId` 返回 unexpected EOF

> **报告日期**：2026-11-18
> **影响范围**：生产 POS 终端，域名 `possvc-offline.cdf-hn.com`
> **结论级别**：根因已确认（基于现场 `error.log` 取证）
> **关联文档**：[nginx.md](../openresty/nginx.md) · [nginx1.conf](../openresty/nginx1.conf) · [nginx.conf](../openresty/nginx.conf)

---

## 一、结论摘要

POS 终端调用航班查询接口时报 .NET `Received an unexpected EOF or 0 bytes from the transport stream.`。

**根因不是 nginx 的 buffering 策略、不是上游应用异常、不是 keepalive 竞态，而是入口机
`/usr/local/openresty/nginx/proxy_temp/` 目录的子目录权限错误**：worker 用户 `cdf-sa` 仅对 `1/` 子树可写，
对 `0/`、`2/`–`9/` 子树不可写。小响应全程内存缓冲、不落盘，因此不受影响；航班列表这类大响应超出内存
缓冲阈值后必须写临时文件，`open()` 失败导致 nginx 中断响应转发，客户端读到 EOF。

**修复方式**：`chown -R cdf-sa:cdf-sa /usr/local/openresty/nginx/proxy_temp`，并逐子目录验证可写。
本地参考配置的改动只是兜底，**不能替代权限修复**。

---

## 二、故障现象

| 项 | 首次 | 第二次 |
| --- | --- | --- |
| 请求时刻 | 2026-11-18 18:34:34.164 | 2026-11-18 19:33:36.262 |
| 报错时刻 | 18:34:34.959 | 19:33:36.833 |
| 耗时 | 795 ms | 571 ms |
| POS 终端 | `posNo=4666`, `posId=…5698560` | `posNo=4021`, `posId=…09428` |
| 共同参数 | `mallCode=6921`, `posUserCode=80037`, `saleMode=OUTLYING_ISLAND`, `skipCache=false` | 同左 |
| 异常 | .NET `HttpClient` 读取响应时连接被对端关闭 | 同左 |

异常栈固定为：
```
Pos.Common.Util.HttpUtil.PostJsonCore → PostJson
→ Pos.Services.PosService.DoPost[T] → QueryFlightByMallId
```

**关键判读**：不同 POS 终端、同一门店、相隔约 59 分钟各发生一次 → 排除单机/单网络问题。
Error 日志出现两行且时间戳相同，是客户端在 `HttpUtil` 与 `PosService` 各记一次，**不是两次请求**。

---

## 三、请求链路与初始假设

### 3.1 链路

```
POS (.NET HttpClient)
  │ HTTPS
  ▼
possvc-offline.cdf-hn.com:443   server_name = possvc-offline.cdf-hn.com
  │ location /  →  proxy_pass http://us_dfr_api
  ▼
us_dfr_api: 10.178.8.115–122 : 19000（8 台后端）
```

**该请求不经过 `/iims`**，与 [nginx.md](../openresty/nginx.md) 记录的 D0 缺陷（`/iims` 在主机/备机归属不一致）无关。

### 3.2 初始假设（已被证据推翻）

最初判断 795 ms 远小于任何已配置超时（`proxy_connect_timeout 5s`、`proxy_read_timeout 120s`、
`client_body_timeout 120s`），属于连接被 abrupt 关闭；怀疑全局 `proxy_buffering off` 使 nginx 把上游
中途断流的不完整响应流式甩给客户端。

**现场 `error.log` 取证后此假设被推翻**：日志中根本没有 `upstream prematurely closed`，
全部是 `proxy_temp` 的 `Permission denied`。保留该过程仅作排障记录。

---

## 四、取证与根因确认

### 4.1 决定性证据

现场 `error.log`（452 行 / 112 KB，时间跨度 00:02–19:43）中共有 **58 条**：
```
[crit] open() "/usr/local/openresty/nginx/proxy_temp/..." failed (13: Permission denied) while reading upstream
```
其中 **20+ 条**明确指向 `POST /member/posApi/itinerary/queryFlightByMallId`。

客户端两次 EOF 与服务端记录精确对应（误差 <1s，跨时区/时钟偏差在秒级内）：

| 客户端 EOF 时刻 | 服务端 `error.log` 记录 |
| --- | --- |
| 18:34:34.959 | `18:34:35 … proxy_temp/3/01/0000000013 … Permission denied`，`upstream: 10.178.8.121:19000` |
| 19:33:36.833 | `19:33:10–13` 连续 4 条（对应 `proxy_next_upstream_tries 3` 重试链），`19:33:37 … proxy_temp/7/00/0000000007 … Permission denied`，`upstream: 10.178.8.119:19000` |

首行另有一条佐证：
```
00:02:07 [emerg] chown("/mnt/pos-update/static/logs/dfr-prod/openresty/web01/access.jsonl", 1000)
failed (1: Operation not permitted)
```
说明该机器权限体系本身存在配置混乱。

### 4.2 根因链条

1. `queryFlightByMallId` 返回整个航班/门店列表，响应体较大；
2. nginx 内存缓冲（默认 `proxy_buffers` 约 8 × 4k/8k ≈ 32–64 KB）不足，超出部分需写入 `proxy_temp` 临时文件；
3. worker 用户（`user cdf-sa;`，见 `nginx.conf` 首行）对 `proxy_temp` 多数子目录无写权限 → `open()` 返回 `EACCES`；
4. nginx 无法完成响应缓冲与转发，断开客户端连接；
5. .NET `HttpClient` 在 `SslStream.ReadAsync` 读到 EOF，抛出 `Received an unexpected EOF or 0 bytes from the transport stream.`

### 4.3 为何只有大响应报错、小响应正常

nginx 响应缓冲分两级：**内存 `proxy_buffers` → 磁盘 `proxy_temp`**。分界线就是内存缓冲总容量。

- **小响应**（登录、签名、状态查询等，几百字节到几 KB）：全程在内存完成，从不触碰磁盘，
  因此 `proxy_temp` 的权限缺陷对它们完全不可见。
- **大响应**（航班/门店列表）：超出阈值触发落盘，才撞上权限错误。

### 4.4 落盘路径铁证：权限损坏是子目录级的

统计当天全部落盘记录，模式极其规整：

| 结果 | 次数 | 落盘路径 |
| --- | --- | --- |
| 成功 `[warn] buffered to…` | 13 | **全部** `proxy_temp/1/`（编号 `…01`、`…11`、`…21`） |
| 失败 `[crit] Permission denied` | 56 | **全部** `proxy_temp/0/`、`2/`–`9/`（编号 `…02`…`…20`） |

nginx 的 `proxy_temp_path` 采用两级哈希目录，文件编号末位决定一级子目录。每个 worker 启动后第一个
大响应恰好落到编号 `…01` → `1/` 可写而成功；后续落到 `…02`…`…20` → 其他子目录不可写而失败。

**这解释了故障的间歇性**（取决于该次查询返回的数据量是否越过阈值，以及文件编号落到哪个子目录），
也决定了修复必须递归覆盖**全部**子目录——只修根目录或只修 `1/` 均无效。

---

## 五、修复方案

### 5.1 现场必须执行（根因修复，两台机器，先备后主）

```bash
# 1. 核对 worker 用户与目录属主/权限
ps -eo user,comm | grep -i nginx | head
ls -ld /usr/local/openresty/nginx/proxy_temp

# 2. 递归修正属主（root 执行）—— 必须 -R，覆盖全部哈希子目录
sudo chown -R cdf-sa:cdf-sa /usr/local/openresty/nginx/proxy_temp
sudo chmod  750 /usr/local/openresty/nginx/proxy_temp

# 3. 逐子目录验证 worker 可写（模拟 worker 用户）
for d in 0 1 2 3 4 5 6 7 8 9; do
  sudo -u cdf-sa touch /usr/local/openresty/nginx/proxy_temp/$d/00/.write_test 2>/dev/null \
    && sudo rm -f /usr/local/openresty/nginx/proxy_temp/$d/00/.write_test \
    && echo "$d/ WRITABLE" || echo "$d/ FAILED"
done

# 4. 配置校验与 reload（权限改动本身无需 reload）
sudo openresty -t && sudo openresty -s reload

# 5. 复测后确认不再新增权限错误
tail -f /data/openresty/logs/error.log | grep 'proxy_temp'
```

### 5.2 验收标准

1. 步骤 3 中 10 个子目录全部输出 `WRITABLE`；
2. 复测 `queryFlightByMallId`（含大响应）不再出现客户端 EOF；
3. `error.log` 不再新增 `proxy_temp` 的 `Permission denied`。

### 5.3 本地参考配置改动清单

| 文件 | 改动 |
| --- | --- |
| [nginx1.conf](../openresty/nginx1.conf) | possvc 两个 `location /`（80 + 443）加 `proxy_buffering on`（覆盖全局 off）；`us_dfr_api` 加 `keepalive_timeout` 与后端 idle 对齐的风险注释；注释中写明 proxy_temp 硬前置条件 |
| [nginx.conf](../openresty/nginx.conf) | possvc `location /` 补齐 `proxy_next_upstream`/`tries 3`/`proxy_buffering on`/4 项超时（原缺全部重试与超时保护）；`access_log` flush `10s → 1s` 与文档口径统一；同类风险注释 |
| [nginx.md](../openresty/nginx.md) | 追加「2026-11-18 EOF 报错修复」章节：根因、证据表、大小响应解释、落盘统计、现场修复与验收命令 |

**这些改动是兜底与显式化，不能替代权限修复**：只要响应需要落盘，权限不对就必然断流；
buffering on/off 只改变是否需要临时文件。

---

## 六、附带发现（不在本次修复范围）

1. **`iims_queue_start` 未初始化**：`error.log` 14:06–14:09 多条
   `using uninitialized "iims_queue_start" variable while logging request`，
   来自 possvc / posstore 两个 server。对应 [nginx.md](../openresty/nginx.md) 改动④要求的 server 级
   `set $iims_queue_start "-";` 兜底未落全，`edge_json` 日志的 `queue_start` 字段会缺失。
   按该文档改动④补齐即可。

2. **TLS 握手失败**：15:26 起大量
   `SSL_do_handshake() failed (SSL: error:0A0000BF:SSL routines::no protocols available)`，
   来源均为 `10.178.8.x` 内网地址，`server: 0.0.0.0:443`。疑似巡检/扫描客户端使用 TLSv1.0/1.1
   与收紧后的 `ssl_protocols TLSv1.2 TLSv1.3` 不兼容。与本次 POS EOF 无关，但需确认来源。

3. **配置版本不一致（D0 同类问题）**：本地两份配置对 possvc `location /` 差异极大——
   `nginx1.conf` 有 `limit_req` 与全套超时且全局 `proxy_buffering off`；`nginx.conf` 优化版原缺全部
   重试与超时。现场实际生效版本始终未确认，需执行：
   ```bash
   sudo openresty -T 2>/dev/null > /tmp/ngx-effective-$(date +%Y%m%d%H%M).conf
   grep -n -B4 -A4 'proxy_buffering\|limit_req_zone\|proxy_next_upstream\|flush=' /tmp/ngx-effective-*.conf
   ```

---

## 七、经验教训

1. **先取证、再定因**：客户端的一行 EOF 只能说明"连接被提前关闭"，无法区分上游断流、进程退出、
   TLS 问题还是磁盘缓冲失败。服务端 `error.log` 的 `[crit]` 行才是决定性证据。
2. **时间戳交叉比对是定位手段**：客户端异常时刻与服务端 `error.log` 秒级对应，可把散落的单点事件串成因果链。
3. **统计模式比单条日志更有力**：13 次成功全在 `1/`、56 次失败全在 `0/2-9/` 的分布，
   直接把结论从"目录权限不对"细化到"子目录级权限损坏"，并决定了修复必须递归。
4. **本地文档副本 ≠ 线上生效配置**：本次所有配置改动都只落在 `docs/reference/`，
   未完成现场同步前对生产无任何影响。任何时候都应先 `openresty -T` 确认生效版本。
5. **修复要打在根因上**：最初围绕 buffering 策略的多项改动，在权限缺陷面前均无效；
   真正的修复是一条 `chown -R`。

---

## 附录 A：关键命令速查

```bash
# 定位 error.log 中的同类问题
grep -c 'Permission denied' /path/to/error.log
grep -n 'queryFlightByMallId' /path/to/error.log
grep 'buffered to a temporary file' /path/to/error.log \
  | grep -o 'proxy_temp/[^ ]*' | sort | uniq -c
grep 'Permission denied' /path/to/error.log \
  | grep -oE 'proxy_temp/[0-9a-f]+/' | sort | uniq -c

# 从入口日志捞取故障请求（注意 flush 延迟，时间窗放宽到 ±10s）
grep '2026-11-18T18:34:3' /data/openresty/logs/access.jsonl \
  | grep queryFlightByMallId | python3 -m json.tool

# 确认进程启动/reload 时间
ps -eo pid,ppid,lstart,cmd | grep -E 'nginx: (master|worker)' | grep -v grep
journalctl -u openresty --since '2026-11-18 18:00' --no-pager | grep -iE 'reload|signal|worker|start'
```
