# 主机监控：主机主动上报采集（Agent 心跳）

- 日期：2026-09-25
- 状态：设计已确认（用户逐节确认），待写实施计划
- 主题：为**服务端 SSH 不到**的主机新增第二种采集方式——主机侧 agent 每分钟向服务端心跳，
  领到采集指令后自己跑命令并把**原始输出**回传，数据落进同一张 `host_metrics` 表。

> **范围**：新增一条采集通道；SSH 通道**一个字不改**（默认值即旧行为）。
> **不做**：Windows / 非 Linux 指标、主机自注册与审批、项目级共享令牌、主机侧离线缓存补报、
> 长轮询、agent 自动升级。

---

## 1. 现状（都是读码确认过的）

| 事实 | 位置 |
| --- | --- |
| 采集 = 服务端 **SSH 拉取**：`paramiko` 连上去跑 14 条命令 | `iims_server/collector/ssh_collector.py` |
| 14 个指标的**唯一定义处**是 `COLLECTION_COMMANDS`（`MetricSpec`: name/label/command/is_numeric/scale/allow_empty） | 同上 `:104-214` |
| 输出解析与成败判定集中在一个函数里（退出码为准；stderr 非空但退出码 0 ≠ 失败；单位换算在 Python 侧 `scale`） | 同上；原名 `_collect_one_metric`，**已按本设计 §6.1 公开为 `parse_metric_output` 并导出**（`collector/__init__.py`） |
| 编排层 `collect_hosts(scope, conn, project_id, ips, *, master_key, now, collector, **kw) -> list[HostCollectOutcome]` | `iims_server/host_collect.py:184` |
| 手动与定时采集**共用** `host_collect.COLLECTION_LOCK`（`host_metrics` 无唯一索引兜底） | `host_collect.py:62` |
| `collect_hosts` 的调用点 = **3 处（4 个位置）**：采集页两个写路由（一键采集 / 表单批量）、调度器 `run_due`、巡检 `collect_hosts_for_report` | `web/routes_monitoring.py:1526,1610`、`scheduler.py:155`、`executor.py:506` |
| 主机资产唯一权威 = `host_assets`（PK `(scope, ip)`），有 `enabled` 列（v5 加） | `migrations.py:_M0003/_M0005` |
| 凭据是**两级回退**：项目默认 `host_credential` + 主机级覆盖 `host_credential_override` | `migrations.py:_M0004/_M0005` |
| 当前 `SCHEMA_VERSION = 11`，最后一个迁移是 `11 "inspect_schedule"` | `migrations.py:434-467` |
| 会话认证只认 **cookie**；CSRF 是**逐路由显式调用** `deps.check_csrf`（无全局中间件） | `web/deps.py:146`；各写路由 |
| `Scope` 的**唯一构造点**是 `deps.py`；`internal_scope()` 白名单只有 executor / scheduler | `dao/scope.py`、`tests/test_server_scope.py` |
| 审计动作名与中文标签在 `audit.ACTION_LABELS`，由源码扫描守卫钉住 | `dao/audit.py:53+` |
| 部署是「公司公网 nginx 终止 TLS → 容器内 listen 80」；`IIMS_BASE_URL` 已是"对外地址"设置 | `docs/dev/docker-deploy.md:223`、`notify.py` |
| 新建 Python 子包**必须**同步 `pyproject.toml` 的 `packages`/`package-data`（漏了只在非 editable 安装炸） | `AGENTS.md` §6 |
| 页面守卫按 glob 扫 `iims_server/web/routes_*.py`；但"渲染页面的 GET"只认函数体里裸名 `render(...)` | `tests/test_server_projects_isolation.py:465-530` |

---

## 2. 已拍板的决策

1. **场景**：服务端 SSH 不到主机（网络单向可达）+ 安全策略不允许服务端持 SSH 凭据。
   ⇒ 只能**主机主动上报**。
2. **触发模型**：**服务端仍是调度唯一权威**。主机每分钟心跳问"现在采吗"，服务端按
   `project.schedule_*`（或页面上的"立即采集"）下发指令。主机侧**不写**自己的采集时刻表。
3. **主机侧形态**：**短命脚本 + cron / systemd timer 每分钟跑一次**，无常驻进程、不占内存。
4. **采集方式粒度**：`host_assets.collection_method`（`ssh` 默认 / `agent`），**每台一个字段**，
   同项目可混用。不做项目级默认、不做自动判定、**不做批量切换**。
5. **凭据建立**：管理员在主机详情页「生成上报令牌」——令牌 ↔ `(项目, ip)` 绑定，**明文只显示一次**，
   库里只存 **sha256**（不可逆，所以不用 `secretstore` 密文形态）；可「重新生成」（旧令牌立即失效）。
   生成动作在**同一事务**里把 `collection_method` 置为 `agent`（消除"装了 agent 却在走 SSH"的死状态）。
6. **命令来源**：**服务端下发**。agent 是**哑执行器**（跑命令 + 回原始 stdout/退出码），
   解析、单位换算、成败判定全部留在服务端 ⇒ `COLLECTION_COMMANDS` 仍是唯一权威，
   以后加第 15 个指标**不用碰任何主机**。
7. **安装**：页面给一行 `curl … | sudo sh`（令牌走 **`Authorization` 请求头**，不进 URL）。
8. **立即采集交互**：**异步下发**，页面显示「待上报」并自动刷新（SSH 主机仍同步采完）。
9. **幂等**：一次下发只受理一次（`request_id` 一次性消费）——`host_metrics` 没有唯一索引兜底。
10. **心跳周期**：**60 秒**（立即采集最迟 60 秒响应）。
11. **令牌不下发到报告/日志/审计**；审计只记「生成 / 吊销令牌」这类**用户动作**。
12. **逾期只是展示黄标**（`AGENT_STALE_HOURS = 26`），**不进** `core/host_thresholds.host_verdict`，
    不改变任何红黄牌定级。

### 被否定的替代方案

| 方案 | 为什么否掉 |
| --- | --- |
| 纯定时上报（主机自己决定时刻） | 服务端失去调度权威（改了 `schedule_time` 对这类主机无效）；「立即采集」永远点不动 |
| 常驻 agent + 长轮询 | 多一个要管 OOM/重启/日志轮转的守护进程，还要处理代理断连与 Nginx 超时；收益只是秒级延迟 |
| 项目级共享令牌 | 一台泄露 = 全项目可伪造数据；无法单台吊销 |
| 主机自注册 + 审批 | 现有场景主机清单已登记，多一个"待审批"状态与审批页，收益低 |
| 线协议用 JSON | POSIX sh 里对多行输出做 JSON 转义是经典 bug 源，且要依赖 `jq`（见 §4） |
| 主机侧离线缓存 + 补报 | 与仓库既有的"错过不补跑"口径冲突；网络是单向可达（主机→服务端）而不是断连 |
| 令牌可"再次查看" | 必须改密文存储，且"明文入响应体"从例外变常态 |

---

## 3. 数据模型：v12 迁移

`migrations.py` 追加 `_M0012_HOST_AGENT` + `Migration(12, "host_agent", ...)`（append-only，
`SCHEMA_VERSION` 自动跟到 12）：

```sql
-- 1) 每台主机的采集方式。默认 ssh ⇒ 升级后零行为变化。
ALTER TABLE host_assets ADD COLUMN collection_method TEXT NOT NULL DEFAULT 'ssh';

-- 2) 每台 agent 主机的令牌 + 最近状态（一行一机，稀疏：没生成过令牌就没有行）。
CREATE TABLE IF NOT EXISTS host_agent (
  scope              TEXT NOT NULL,
  ip                 TEXT NOT NULL,
  token_hash         TEXT NOT NULL DEFAULT '',   -- sha256(明文令牌) 的 hex；不可逆
  token_created_at   TEXT NOT NULL DEFAULT '',
  token_used_at      TEXT NOT NULL DEFAULT '',   -- 最近一次用该令牌成功通过鉴权
  agent_version      TEXT NOT NULL DEFAULT '',   -- 心跳自报，页面可诊断
  last_heartbeat_at  TEXT NOT NULL DEFAULT '',
  last_report_at     TEXT NOT NULL DEFAULT '',
  last_error         TEXT NOT NULL DEFAULT '',   -- 上报失败/部分失败的中文原因（截断 500）
  request_id         TEXT NOT NULL DEFAULT '',   -- 空 = 没有待采请求（单槽，新请求覆盖旧请求）
  request_kind       TEXT NOT NULL DEFAULT '',   -- manual | scheduled
  request_at         TEXT NOT NULL DEFAULT '',
  request_expires_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (scope, ip),
  FOREIGN KEY (scope, ip) REFERENCES host_assets(scope, ip) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_host_agent_token
  ON host_agent (token_hash) WHERE token_hash <> '';
```

设计说明：

- **`request_kind` 取值闭集 `{manual, scheduled}`，只在应用层校验**（新建表本可以写 `CHECK`，
  像 `item_result.kind` 那样；这里刻意不写，与 `collection_method` 同一条口径：闭集校验集中在
  DAO/路由层，新增 kind 时不必再开一次迁移）。
- **`collection_method` 取值闭集 `{ssh, agent}`**，由路由层校验（与 `enabled` 同样在应用层校验，
  不用 SQL CHECK；加列带 CHECK 在老 SQLite 上行为不一致）。取值不是闭集时**按 `ssh` 处理**并记一条
  WARNING（失败方向 = 退回旧通道，而不是"没有采集方式"）。
- **令牌只存哈希**：校验不需要还原明文。256 位随机（`secrets.token_urlsafe(32)`，前缀 `iims_agent_`），
  比对用 `hmac.compare_digest`。唯一索引是**写约束**（同一令牌不许绑两台机器）；查询侧只有在
  `WHERE token_hash = ? AND token_hash <> ''` 时才会被 SQLite 当作查找路径用——部分是部分索引的
  谓词让蕴含证明器认不出来（实测 `EXPLAIN QUERY PLAN`），所以那句 `AND token_hash <> ''` 不能省。
- **外键 CASCADE**（照 `host_credential_override` 的先例）：删主机即连带吊销令牌；agent 下次心跳 401。
- **单槽待采请求**：每台主机同时只有一个。`AGENT_REQUEST_TTL_SECONDS = 6 * 3600`
  ——主机断电/维护窗口错过当天时刻，开机后仍能补上；同一天的定时请求与手动请求互相覆盖，不排队。
- **`host_metrics` 不加唯一索引**：重复行的兜底靠 §4 的 `request_id` 幂等消费，
  而不是靠一张表的约束（改老表索引超出本次范围）。
- 新增守卫（镜像 `tests/test_server_db.py` 既有做法）：`PRAGMA table_info(host_assets)` 含
  `collection_method`（NOT NULL + 默认 `'ssh'`）、`PRAGMA table_info(host_agent)` 的列集合与
  NOT NULL 默认值、以及"唯一索引存在"。

---

## 4. 线协议（`text/plain` + 制表符 + 字段 base64）

**刻意不用 JSON**：主机侧要编码的字段里有**任意多行输出**（`systemctl list-units`、分区清单），
在 POSIX sh 里做 JSON 转义要么依赖 `jq`（不保证存在），要么手写转义（引号/反斜杠/换行三处都会错）。
制表符分隔 + 每字段 base64 让两端各一个十几行的解析器就够，且**任何字节都不会破坏格式**。

- 编码：`base64 | tr -d '\n'`（GNU/BSD 的 `base64` 都会按 76 列折行，**必须**去掉换行）；
  解码：`printf '%s' "$field" | base64 -d`。空内容 = 空字段（允许）。
- 所有请求/响应：`Content-Type: text/plain; charset=utf-8`（服务端响应）与
  `application/x-iims-agent` 不必要，统一 text/plain。
- 字段数不符、数值字段不是十进制整数 ⇒ **整批 400**，附中文原因。

### 4.1 `POST /api/agent/heartbeat`

请求体（`Authorization: Bearer <令牌>`）：

```
agent_version<TAB>1
hostname<TAB><b64 主机名>
host_time<TAB>2026-09-25T02:00:03+08:00
```

响应 200（要采，由 `encode_plan(request_id, expires_at, metrics)` 编码）：

```
COLLECT<TAB>yes
REQUEST_ID<TAB>9f2c…（uuid4().hex）
EXPIRES_AT<TAB>2026-09-25T08:00:03+08:00
INTERVAL<TAB>60
METRIC<TAB>system_type<TAB><b64 命令>
METRIC<TAB>kernel_version<TAB><b64 命令>
…（14 行，顺序同 COLLECTION_COMMANDS）
```

响应 200（不采，由 `encode_no_collect(reason, interval=60)` 编码）：

```
COLLECT<TAB>no
REASON<TAB>no_request|disabled|method_not_agent|agent_outdated
INTERVAL<TAB>60
```

副作用：更新 `last_heartbeat_at` / `agent_version` / `token_used_at`（**每次心跳都写**：
60 台主机 = 1 次写/秒，SQLite 单写者完全够用）。

### 4.2 `POST /api/agent/metrics`

请求体（同一令牌）：

```
REQUEST_ID<TAB>9f2c…
AGENT_VERSION<TAB>1
RESULT<TAB>system_type<TAB>0<TAB><b64 stdout><TAB><b64 stderr>
RESULT<TAB>cpu_cores<TAB>0<TAB><b64 stdout><TAB>
```

响应 200（`encode_report_ack(saved, failed, error)`）：

```
SAVED<TAB>14
FAILED<TAB>1
ERROR<TAB><b64 中文原因>
```

失败响应（`text/plain` 中文原因）：**401** 令牌无效/已吊销/主机已删；**409** 请求不存在/不匹配/已过期/已消费；
**400** 未知指标名、字段数不符；**413** body > `AGENT_MAX_BODY_BYTES = 1 MiB`。
状态码映射的唯一落点是编排层抛的 **`ReportRejected`**（带 `status` 属性）——
路由 `except ReportRejected as exc: return PlainTextResponse(str(exc), status_code=exc.status)`，
**不在路由里重判**（重判就是第二份口径）。
（`ERROR` 字段同样是 base64：主机侧**不强制解码**，直接把该行送进 syslog 即可。）

受理规则：

1. 令牌 → `(scope, ip)`；`host_assets.enabled = 0` ⇒ **403**（停用主机不接受数据）。
2. `request_id` 必须等于该行当前 `request_id` 且 `request_expires_at > now`；否则 409 且**不落库**。
3. 逐条解析：**复用服务端解析函数**（§6.1），未知指标名 ⇒ 400 整批拒绝（防脏数据）；
   `COLLECTION_COMMANDS` 里**缺失**的指标补 `MetricResult(error="主机未返回该指标")`。
4. 成功的指标照常 `host_dao.insert_metrics(...)`（**单向降级**：部分失败不整批回滚），
   `collected_at` = **服务端时间**（主机时间只进 `host_time` 日志，不入库）。
5. 消费请求：`request_id = ''`、`last_report_at = now`、`last_error` 写失败摘要（截断 500）。

### 4.3 `GET /api/agent/install.sh`

同一令牌鉴权，返回 `text/x-shellscript`：内嵌该主机的 `IIMS_SERVER`（取 `IIMS_BASE_URL`，空则用请求的
scheme+host）与 `IIMS_TOKEN`，内容 = 静态模板 `iims_server/agent_scripts/install.sh` 的三个占位符替换
（`__IIMS_SERVER__` / `__IIMS_TOKEN__` / `__IIMS_AGENT_B64__`——agent 正文用 base64 内嵌，
base64 字母表里没有引号/反斜杠/换行，塞进单引号对任何内容都安全）。
**令牌只从请求头回填**（URL 查询串会把令牌写进 nginx access log；服务端只存 sha256，
明文除了"请求方自己带的那份"无从取出）。

---

## 5. 主机侧 agent

### 5.1 安装（页面给的一行，运维拷到主机执行）

```
curl -fsSL https://iims.example.com/iims/api/agent/install.sh \
  -H 'Authorization: Bearer iims_agent_xxx' | sudo sh
```

`install.sh`（POSIX sh）做五件事：

1. 写 `/etc/iims-agent/agent.conf`（`IIMS_SERVER=…` / `IIMS_TOKEN=…`，**0600 root**，目录 0700）；
2. 落 `/usr/local/bin/iims-agent.sh`（正文来自包内静态文件，见 §6.4）并 `chmod 0755`；
3. 装定时：**优先 systemd timer**（`/etc/systemd/system/iims-agent.{service,timer}`，
   `OnCalendar=*:0/1` + `Persistent=false`），无 systemd（容器/老系统）回落 **`/etc/cron.d/iims-agent`**
   的 `* * * * * root /usr/local/bin/iims-agent.sh >/dev/null 2>&1`；
4. **立刻跑一次**（`iims-agent.sh`）并把结果打一行到终端：`已连接（等待采集指令）` /
   `令牌无效或主机已删除` / `服务端不可达` —— 让运维当场知道装对没装对；
5. 打印卸载命令（`sudo iims-agent.sh --uninstall`）。

**shell history 暴露面**：这条命令会留在主机 history 里（含令牌）。这是本方案**已知且接受**的取舍，
兜底是页面上的「重新生成」（旧令牌立即失效）。运维侧的替代做法（交互式 `read -s` 粘贴）写进
`server-ops.md`，不做成默认。

### 5.2 `iims-agent.sh`（每次运行的一次完整生命周期）

```sh
#!/bin/sh
# 1) 读配置：**非导出变量**（`sed` 提取，不 `export`、不 `source`）
#    ⇒ 后面被采集的命令看不到 $IIMS_TOKEN（子进程只继承已导出的变量）
CONF=/etc/iims-agent/agent.conf
IIMS_SERVER=$(sed -n 's/^IIMS_SERVER=//p' "$CONF" | head -n1)
IIMS_TOKEN=$(sed -n 's/^IIMS_TOKEN=//p' "$CONF" | head -n1)
# 2) 心跳（令牌走 -H，正文走 --data-binary @tmpfile ⇒ 都不进 argv）
# 3) COLLECT=no ⇒ 记一行日志后 exit 0
# 4) COLLECT=yes ⇒ 逐条跑命令：out=$(sh -c "$cmd" 2>err)（有 timeout 则套 timeout 10）
#                    base64 两个捕获文件，拼 RESULT 行（不含令牌）
# 5) 回传；按响应把 saved/failed 记进 syslog
# 6) 永远 exit 0（cron 不刷邮件）；日志走 `logger -t iims-agent`（无 logger 则打 stderr）
```

要点与理由：

- **只依赖** POSIX sh + `curl` + `base64` + `awk`/`sed` + `logger`；**不依赖 python/jq**。
  （**只依赖 curl**：`wget` 的 `--header` 只能进 argv，而"令牌不进 argv"是硬约束——
  所以刻意不做"curl 无则 wget"的降级；没装 curl 就在日志里给出 `yum install -y curl`。）
- **令牌与正文都不进 argv**（`ps` 可见）：令牌走请求头，正文 `--data-binary @<mktemp>`；
  配置 0600 且用 `sed` 读成非导出变量。
- 命令清单里的 base64 命令**先解码再 `sh -c`**；单条命令超时（`timeout` 存在时用 10 秒，
  与 `COLLECT_COMMAND_TIMEOUT` 同值）、单次 HTTP 超时 20 秒、脚本整体不重试。
- `agent_version=1` 固定在第一行；服务端 `AGENT_MIN_VERSION` 更高时回 `agent_outdated`。
- `--uninstall`：删 timer/cron 与 `/etc/iims-agent/`，保留脚本本身；幂等（重复执行无副作用）。

---

## 6. 服务端模块与接口

新增五个文件（**实现期最终命名**）：`iims_server/agent_protocol.py`（线协议编解码，纯函数，不碰 DB/HTTP）、
`iims_server/agent_collect.py`（编排）、`iims_server/dao/host_agent.py`（纯 SQL）、
`iims_server/web/routes_agent.py`（HTTP 层）、`iims_server/agent_scripts/`（主机侧脚本）。
分流本身不加新文件，只落在既有的 `iims_server/host_collect.py`（§6.6）。

### 6.1 复用解析（**口径唯一的落点**）

`collector/ssh_collector.py`：把 `_collect_one_metric` 改名为公开的
`parse_metric_output(ip, spec, stdout, stderr, exit_code) -> MetricResult`（函数体一字不改），
`collect_host_metrics` 改为调用它；`collector/__init__.py` 一并导出。
**两条路径共用同一个解析函数**是本设计的核心不变量（测试见 §9）。

### 6.2 `iims_server/dao/host_agent.py`（纯 SQL）

`__all__`：`get_agent` / `upsert_token` / `clear_token` / `set_heartbeat` / `set_request` /
`finish_report` / `list_agents` / `list_pending`（实现期把原计划的 `clear_request` / `mark_report`
合并成 **`finish_report`**：消费请求与写指标**必须同一个事务**，拆两个函数就等于允许调用方拆两个事务）。

- `set_heartbeat(scope, conn, project_id, ip, *, agent_version, now=None)` **一次写三个字段**
  （`last_heartbeat_at` / `agent_version` / `token_used_at`）：心跳是最高频调用，
  拆成多次 DAO 调用就是多个事务。

- `clear_token(...)` **同时把 `collection_method` 置回 `ssh`**（同一事务）：吊销令牌的语义就是
  "这台机器改回服务端主动采集"，只清哈希会让它停在"上报模式但没令牌"的悬空态。
- **唯一一个没有 `scope` 参数的函数是 `find_by_token_hash(conn, token_hash)`**：
  鉴权发生在"知道是哪个项目之前"，只能按令牌哈希全局查一行。其余**每个函数 `scope` 是第一个
  位置参数且无默认值**（AGENTS §2 第 9 条，守卫自动覆盖新模块）。
- 时间戳统一 `models.now_text()`（本地时区 + 偏移），**不新增时间口径**。
- `list_pending(scope, conn, project_id)` 返回 `list[AgentState]`（`AgentState.pending` =
  `request_id` 非空），供采集页与项目页渲染「待上报」。

### 6.3 `iims_server/agent_collect.py`（编排）

`__all__`：`AGENT_HEARTBEAT_SECONDS` / `AGENT_REQUEST_TTL_SECONDS` / `AGENT_STALE_HOURS` /
`AGENT_MIN_VERSION` / `AGENT_MAX_BODY_BYTES` / `AgentIdentity` / `TokenIssued` /
`generate_token` / `revoke_token` / `authenticate` / `heartbeat` / `accept_report` /
`issue_requests` / `agent_status`。

- `authenticate(conn, token) -> AgentIdentity | None`：**只读**——sha256 → 唯一索引查行 →
  返回 `(scope, project_slug, ip, 资产行, agent 行)`；所有写都留给 `heartbeat` / `accept_report`。
  **绝不打令牌**（日志只打 ip / 项目）。
- `generate_token(scope, conn, project_id, ip) -> TokenIssued(token, created_at)`：
  同一事务里写 `token_hash` + 把 `collection_method` 置 `agent`；返回**明文一次**。
- `heartbeat(conn, identity) -> HeartbeatPlan`：决定 `collect` 与 `reason`，**判定优先级是闭集**
  （先命中先返回）：`enabled = 0` → `disabled`；`collection_method != 'agent'` → `method_not_agent`；
  `agent_version` 认证为**过旧** → `agent_outdated`；有待采请求且未过期 → `collect=True`；
  其余 → `no_request`。要采时用 `COLLECTION_COMMANDS` 渲染 `[(name, command)]`。
  版本闸门口径：`agent_version` 必须是十进制整数，**空值、非数字、小于 `AGENT_MIN_VERSION` 一律
  视为过旧**（服务端不认识的新版本号按不过旧处理——升级 agent 不该被旧服务端拒收）。
- `accept_report(conn, identity, request_id, results) -> ReportOutcome`：§4.2 的规则；
  解析走 `parse_metric_output`，落库走 `host_dao.insert_metrics`。
- `issue_requests(scope, conn, project_id, ips, *, kind, now=None) -> list[str]`：
  为每台主机写入待采槽（生成新 `request_id`，**总是覆盖**旧槽——`manual` 覆盖 `scheduled`、
  同 kind 也覆盖，即"不排队，只保最新"），返回写入成功的 ip 列表。
  停用主机 / 非 agent 方式的主机**静默跳过**（分流层已拦过，这里再挡一次）。

### 6.4 `iims_server/agent_scripts/`（新子包：主机侧脚本）

> 实现期改名：原计划的 `iims_server/agent/` → **`iims_server/agent_scripts/`**
> （避免与 `agent_collect.py` / `agent_protocol.py` 混淆——前者是编排层，这里是**要装到主机上**的脚本）。

```
iims_server/agent_scripts/__init__.py     # read_script(name) / render_install_script(...)
iims_server/agent_scripts/iims-agent.sh   # 主机侧 agent（§5.2）
iims_server/agent_scripts/install.sh      # 安装器模板（三个占位符见 §4.3）
```

⚠️ **`pyproject.toml` 必须同步**：`[tool.setuptools] packages` 加 `iims_server.agent_scripts`，
`package-data` 加 `iims_server.agent_scripts = ["*.sh"]`。漏了在 Docker（非 editable 安装）下
`read_script` 直接 `FileNotFoundError`——AGENTS §6 已警告过同类事故。
`render_install_script` 在替换后会**检查三个占位符是否还有残留**，有就抛 `RuntimeError`
（漏替换的症状是"心跳永远 401 而看不出为什么"，所以这里宁可响亮失败）。

### 6.5 `iims_server/web/routes_agent.py`（HTTP 层）

三个路由（§4）。鉴权依赖写在 `deps.py`：`require_host_agent(request, conn) -> deps.HostAgentAuth`，
`HostAgentAuth` 是 `scope` + `identity`（`AgentIdentity`：`project_id` + `ip`，**不含令牌明文**）；
内部构造 `for_projects([slug])` 受限 `Scope`（**`Scope` 的构造仍只在 `deps.py`**；
**不用** `internal_scope()`，`test_server_scope.py` 白名单一个字不动）。
线协议编解码另立 `iims_server/agent_protocol.py`（**纯函数，不碰 DB/HTTP**）：
`b64_encode` / `b64_decode`、`decode_heartbeat_request` / `decode_report`、
`encode_plan` / `encode_no_collect`（附 `interval`）/ `encode_report_ack(saved, failed, error)`。

三条硬约束：

1. **不调用 `check_csrf`**：本路由不认 cookie 会话（带 cookie 打它一律当匿名），所以没有 CSRF 面。
   这是"每条写路由都必须 `check_csrf`"的**唯一例外**，理由写进模块 docstring。
2. 令牌/正文**不进日志、不进审计**；`last_error` 只写中文原因。
3. 路由**不是** `render(...)` 页面（返回 `PlainTextResponse`/`Response`），所以不进
   `PAGES` / `_PAGE_TEMPLATES`（但它在 `routes_*.py` glob 的密文扫描范围内，必须保持匿名探测安全）。

### 6.6 分流：`host_collect.dispatch_collection`（**唯一分流点**）

```python
@dataclass(frozen=True)
class DispatchResult:
    outcomes: list[HostCollectOutcome]   # 同步（SSH）结果 + 「已停用，跳过采集」
    pending: list[str]                   # 已下发、等待上报的 ip（不进 outcomes）

def dispatch_collection(scope, conn, project_id, ips, *, kind: str,
                        now=None, collector=None, issue=None, **collector_kwargs) -> DispatchResult
```

- 读 `list_assets` 一次，按 `collection_method` 分两拨（**停用主机两边都不进**，
  与现有"已停用，跳过采集"的 outcome 保持一字不差）。
- `ssh` 拨 ⇒ `collect_hosts(...)`（**原样**，`COLLECTION_LOCK` 仍由调用点持有）。
- `agent` 拨 ⇒ `agent_collect.issue_requests(...)`（**不写 `host_metrics`，所以不需要那把锁**）。
- 三个调用点全部改走它：

| 调用点 | `kind` | 页面/记录表现 |
| --- | --- | --- |
| `routes_monitoring` 的「一键采集全部已启用主机」与采集页表单 | `manual` | 上段同步结果、下段「待上报（异步）」；待上报时渲染 `<meta http-equiv="refresh" content="15">` |
| `scheduler.run_due` / `runs_due` | `scheduled` | `schedule_last_error` 写「N 台已下发，等待上报」；不认成失败 |
| `executor.collect_hosts_for_report` | `manual` | 下发后**用库里已有数据**装配报告；`note` 写「N 台为上报模式，已下发采集请求，等待主机上报；本轮报告不含其最新数据」 |

**报告层零改动**：agent 上报的数据与 SSH 采集同表同形状，今天已上报过的 agent 主机天然进一键巡检报告。

---

## 7. 页面改动（无 JS，沿用现有卡片 + 表格范式）

1. **主机列表页**（`project_monitoring.html`）：新增「采集方式」列（`SSH` / `上报`）；
   agent 主机多一列「最近上报」= 相对时间 / `待上报` / `从未上报` / `已逾期`（黄标，仅展示）。
2. **主机编辑页**（`host_form.html`）：采集方式单选（`ssh` / `agent`）；切回 ssh 的提示文案
   明说「令牌保留，不再下发采集请求」（切回来不必重装）。
3. **主机详情页**（`host_detail.html`）：令牌卡片 =
   未生成（按钮「生成上报令牌」） / 已生成（创建时间、最近使用、agent 版本、最近心跳、最近上报、
   最近错误 + 按钮「重新生成（会作废旧令牌）」+「吊销」）。
   **生成后当场 200 渲染**该页并在卡片里显示那一行安装命令（**不 303**，重定向会丢明文），
   `Cache-Control: no-store`；页面明说「刷新后不再显示，忘了就重新生成」——
   刷新触发重提交会生成**新**令牌并作废旧的，这是**已知且接受**的行为（按钮文案已提示）。
4. **采集页**（`host_collect.html`）：上段保留现有同步结果表；下段新增「待上报（异步）」表
   （ip / 方式 / 下发时间 / 最迟响应时间 / 说明）；仅当有待上报时渲染 meta refresh。
5. **项目页「主机巡检」卡片**（`project_detail.html`）：摘要多一行「待上报 M 台」（读 `list_pending`）。

---

## 8. 边界与错误处理

| 情形 | 行为 |
| --- | --- |
| 令牌空/坏/已吊销/主机已删 | 401 + 中文原因；agent 记一行日志后退出（cron 下分钟级重试，成本可忽略） |
| 主机已停用 | 心跳 200 + `collect:false, reason=disabled`；上报 403（停用状态不接受数据） |
| 采集方式已切回 ssh | 心跳 200 + `reason=method_not_agent`（切回去就不下发，避免两种方式同时采） |
| agent 版本过旧 | 心跳 200 + `reason=agent_outdated`；页面显示版本与提示 |
| 服务端在预定时刻没运行 | 那一次跳过、不补跑（与既有口径一致）；心跳照常 |
| 主机断电错过窗口 | 6h TTL 内开机即补上；超过则等下一轮（不补历史） |
| 重复上报 / 过期 / id 不匹配 / 已消费 | 409，**不落库**（幂等） |
| 上报里指标缺失 | 缺失项补 `"主机未返回该指标"` 的 error，其余照常落库；`last_error` 写明 |
| 未知指标名 / 字段数不符 / body 超限 | 400 / 400 / 413，整批拒绝 |
| 报告里 agent 主机暂无数据 | 沿用「未采集」如实说明；**整轮结论不受影响**（AGENTS §4 单向降级） |
| 令牌泄露 | 「重新生成」立即失效（旧哈希被覆盖）；风险与兜底写进 `server-ops.md` |
| `collection_method` 值非法（手工改库） | 按 `ssh` 处理 + WARNING（失败方向 = 退回旧通道） |

---

## 9. 测试（全部离线；本功能全程 HTTP，可真实走通，不碰真主机）

**新增用例**（建议文件：`tests/test_server_agent_collect.py`、`tests/test_server_web_agent.py`）：

1. **口径唯一（核心回归）**：同一份 `(stdout, stderr, exit_code)` 分别喂 SSH 路径（假 SSH 注入）
   与上报路径，断言两条路径产出的 `MetricResult` **逐字段相同**（含 `scale` 换算与空输出判定）。
2. 令牌：生成后库里只有 sha256（`SELECT token_hash` 与明文不等）；校验通过；**重新生成后旧令牌 401**；
   删主机后 CASCADE 掉行、令牌 401；`token_used_at` 被更新。
3. 心跳：无请求 → `COLLECT no / no_request`；下发后 → `METRIC` 行数 == `len(COLLECTION_COMMANDS)`
   且 `(name, command)` **一一对应**（命令清单从唯一权威派生）；停用 / 切回 ssh / 版本过旧三种 reason。
4. 上报：正常落库（`host_metrics` 行数 == 14）；**第二次同 `request_id` → 409 且不新增行**；
   过期 → 409；未知指标 → 400 且不落库；缺失指标 → 部分落库 + `last_error` 非空；
   body 超 1 MiB → 413；停用主机 → 403。
5. 分流：混合项目（1 台 ssh + 1 台 agent）⇒ SSH 只连 ssh 那台、`issue` 只对 agent 那台
   （两侧注入假实现，断言调用集合）；停用主机两边都不动。
6. 页面：生成令牌后响应体含安装命令、库里只有哈希、**再次 GET 详情页不含明文**；采集页待上报段与
   meta refresh 仅在有待上报时出现；项目页「待上报 M 台」。
7. 安装脚本：`GET /api/agent/install.sh` 返回 200 + `text/x-shellscript`，含令牌与 server URL；
   无令牌 401；**响应体不进审计、不进日志**（用日志捕获断言）。
8. 主机侧脚本的**静态**校验（不进 CI 真跑）：`sh -n` 语法检查；用 `grep` 断言三条硬约束
   ——脚本里**不出现** `export IIMS_TOKEN`、上报正文走 `--data-binary @`（不把正文塞进 argv）、
   令牌只出现在 `-H` 与配置文件写入处（不出现在任何 URL 查询串里）。

**必须同步的既有护栏**（漏一个就红）：

- `tests/test_server_db.py`：表集合 16 → 17（新增 `host_agent`）、索引集合加
  `idx_host_agent_token`、`host_assets` 列断言加 `collection_method`、`host_agent` 的列契约断言。
- `tests/test_server_projects_isolation.py`：`_EXPECTED_WRITE_PATHS` 补 routes_monitoring 的两个新写路由
  （生成/吊销令牌）；`PAGES` / `_PAGE_TEMPLATES` **不需要**新增页面（令牌卡片挂在既有详情页、
  待上报段挂在既有采集页）——若实现时新增了页面，两条都要补。
- `tests/test_server_audit_labels.py`：`ACTION_LABELS` 加 `generate_host_agent_token` /
  `revoke_host_agent_token`（无孤儿标签、无缺标签）。
- `tests/test_server_scope.py`：白名单**不动**（agent 路径不用 `internal_scope()`）。
- `tests/test_server_memberships.py`：新 DAO 模块自动纳入 scope-first 守卫。
- `test_no_response_body_ever_contains_a_secret`：`secret_world` 夹具**不新增** agent 令牌
  （令牌只在生成那一次出现，属 §9 第 6 条自己的用例范围；不要把它塞进通用密文探针）。

---

## 10. 文档与打包同步（实施时必须一起改）

| 文件 | 改什么 |
| --- | --- |
| `pyproject.toml` | `packages` 加 `iims_server.agent_scripts`；`package-data` 加 `iims_server.agent_scripts = ["*.sh"]` |
| `docs/dev/architecture.md` | 模块清单（5 个新文件，含 `agent_protocol.py`）、路由表（3 个 agent API + **1 条**令牌写路由，两个 action）、**分流铁律**、唯一例外（agent 路由不调 `check_csrf` 的理由） |
| `docs/dev/server-ops.md` | 新「主机上报（agent）」小节：安装/卸载、令牌轮换、`/etc/iims-agent/` 与日志位置、nginx 需允许 1 MiB 请求体、history 暴露面 |
| `docs/dev/pitfalls.md` | 新坑：`base64` 默认折行必须先 `tr -d '\n'`；`export` 令牌会让被采集命令看到它；令牌只在响应体出现一次（刷新即失效）；`host_metrics` 无唯一索引 ⇒ 幂等必须靠 `request_id` |
| `AGENTS.md` | §3 模块清单加一句（`agent_collect.py` / `agent_protocol.py` / `routes_agent.py` / `agent_scripts/`）、§4 加"两种采集方式"的边界（默认 ssh、分流唯一入口、令牌只存 sha256） |
| `scripts/smoke_server.py` | 加一条真 HTTP 往返：登录 → 生成令牌 → 心跳 → 上报假数据 → 采集页看到 14 个指标（不连真主机） |

版本号：**不动** `iims/__init__.py`（仍是唯一来源，随发布 stamp）。

---

## 11. 明确不做（YAGNI）

- Windows / 非 Linux 主机与指标（现有 14 条命令全是 Linux）。
- 主机自注册、注册码、管理员审批；项目级共享令牌；mTLS / 双向证书。
- 主机侧离线缓存与补报、心跳抖动（60 台 × 1 次/分 的量级不需要）。
- agent 自动升级（只做 `agent_outdated` 版本闸门，升级 = 重跑安装命令）。
- 批量切换采集方式（逐台在编辑页改；真实场景是"少数几台连不上"）。
- 采集方式的项目级默认 + 主机级覆盖（两级回退只留给 SSH 凭据）。
- **不改 SSH 路径的任何行为**：默认 `collection_method='ssh'`，升级后逐字不变。
- 不新增阈值进 `core/host_thresholds.py`（逾期是展示黄标，不参与 `host_verdict`）。

---

## 12. 实施顺序（细节由实施计划展开）

1. **迁移 v12 + DAO**（`migrations.py`、`dao/host_agent.py`、schema 守卫）。
2. **解析复用**：`parse_metric_output` 改名 + 导出 + §9 第 1 条口径回归用例。
3. **编排层**：`agent_collect.py`（令牌、心跳、受理、下发）+ 单测。
4. **HTTP 层**：`routes_agent.py` + `deps.require_host_agent` + 线协议解析与错误码 + 单测。
5. **主机侧脚本**：`iims_server/agent_scripts/`（两个 .sh）+ `pyproject.toml` 打包声明 + 静态校验用例。
6. **分流接线**：`dispatch_collection` + 三个调用点改造 + 混合项目用例。
7. **页面**：列表页列、编辑页单选、详情页令牌卡片、采集页待上报段、项目页摘要。
8. **文档与冒烟**：§10 的五份文档 + `smoke_server.py` 一条往返 + 全量离线测试。
