# OpenResty 入口：IIMS 监控与日志配置规划

- 日期：2026-11-13（第 11 批「主备 `ip addr` / VIP 二次取证 / V8 判据推翻重写」21:23 回填）
- 状态：**规划稿（待拍板）**——只出规划，不改生产配置、不连生产机器、不改仓库代码；
  **第 6 批新增前提**：用户说明 nginx 目前生产未上线，允许修改日志路径与格式 →
  §3.7 给出「上线前一次性定基线」的推荐方案（全局 JSON + 数据盘路径），
  并改判 §3.4 的变更范围红线与 §4.3 的「不迁 /data」结论。**本规划仍不代为实施**
- 对象：`dfr-nginx1` / `dfr-nginx2` 上的 OpenResty 共享入口，以及 `location /iims` 对应的 IIMS 服务
- 依据：现场 `nginx.conf`、`openresty -v` / `-V` / **`-T`**、`ls -lh` / `df -h` /  
  `logrotate --version`、`ip addr show`、`ss -lntp`、`ps -ef`、`systemctl cat otelcol-contrib.service`、
  `config.yaml`、用户口述；仓库文档与代码（逐条给 `file:line`）；nginx / OTel 官方文档（逐条给 URL/章节）
- 取证批次：**第 1 批**（版本 / 编译参数 / 主配置）→ **第 2 批（17:38）**（全量生效配置、
  日志体积与轮转、磁盘、VIP、监听端口）→ **第 3 批（18:00）**（日志起始时间、`lsblk`、root 版 `ss`、
  服务单元清单、备机 `nginx.conf` 与 VIP；发现 D0、D7 与 V9 硬前置）→
  **第 4 批（18:17）**（备机 `otelcol-contrib.service` 单元全文）→
  **第 5 批（18:46）**（`.123` 上的 `ip addr` / `ss -lntp` / `ps -ef` / `curl`；两台 `user` 统一为 `cdf-sa`
  的用户口述；主机 `config.yaml` 全文）→
  **第 6 批（19:03）**（用户口述：**nginx 生产未上线、可修改日志路径及文件格式**；非现场命令取证）。
  第 6 批不新增 V 项，而是放宽实施前提 → 新增 **F42 / D8 / §3.7**，改判 §3.4 与 §4.3 →
  **第 7 批（19:23）**（`.123` 上 `docker ps` / `docker-compose.yml` 全文 / `curl /healthz`；
  三条用户口述：本机 OpenResty 无用、8642 直供 `.111`/`.112`、OTel Collector 属其它团队不可用、**D0 已解决**）。
  第 7 批新增 **F43–F48 / V13 / R6 / R7 / D9**，关闭 **V12**，否决 **§5.4 路径 D**，详见 §0 ⑩ →
  **第 8 批（21:13）**（`.123` 上 `.env` 的 `IIMS_DATA_HOST_DIR` / `IIMS_SECRET_HOST_DIR` / `IIMS_VERSION`
  与 `ls -ld ./logs/`）。第 8 批新增 **F49 / F50 / V14 / R8**，关闭 **V13**，详见 §0 ⑪。
  第 8 批**不新增决策、不改分期**：V13 只把「应用日志在哪」从推断变成实测 →
  **第 9 批（21:17）**（`.env` 关键五行**截图**）。第 9 批新增 **F51 / F52 / R9**，关闭 **V14**，
  **R7 口径反转**（`0` 是「直连 HTTP 必须」的硬需求，不能直接改 `1`），详见 §0 ⑫ →
  **第 10 批（21:19）**（`.123` 上 `cd .../logs && ls && du -sh`）。第 10 批新增 **F53**，
  **R8 收窄为「一条 `ls -l`」**（应用日志确实在写，868 K 实证），详见 §0 ⑬ →
  **第 11 批（21:23）**（**主备两台** `ip addr show`）。第 11 批新增 **F54 / F55**，
  **VIP 归属二次取证 + 拓扑收敛为单网卡**，并**推翻 V8 原判据**（改问「有无 SNAT」，本机可自证），
  详见 §0 ⑭。
- **第 5 批一次性关闭 4 个硬前置**：V9（**Collector 不采 nginx 日志，A10 证伪**）、V5 / D7 / A3
  （两台运行用户统一为 `cdf-sa`）、V10（**D1 坐实成立**）。因此 **P0-a 从「V9 + V5 双硬前置」
  降为只补一条属主原始输出**，R2 由「四重耦合」降级为「仅 P2 才相关」。
  **第 6 批（F42）放宽前提、第 7 批（F46/F47/F48）改判三条主线**：D0 口述已修待验收、
  路径 D 因组件归属被否决、V12 关闭；R2 / R4 / A11 / V9c 作废。
  **当前最高优先级是 D8 拍板 + V11 取证；D0 降为验收项。** 各批次对 V / A / D / R 的影响见 §2、§8。
- ⚠️ **脱敏声明（R5 / R6）**：第 5 批 `config.yaml` 含明文口令与 Basic 认证头；
  第 7 批 `docker-compose.yml` 含**硬编码的默认管理员口令**与密钥/数据卷路径。
  本文**只记录通道类型、结构、变量名与用途**，不落任何认证值、口令默认值、完整生产端点或凭据片段；
  已建议现场轮换/确认 `.env` 覆盖（§8 R5 / R6）。**第 8 批**只记录 `.env` 里的**目录路径与版本号**，
  未读取任何口令类键值，也未打开 `/data/work/iims/secret` 下的密钥文件。
- 关联：[v1.2 路线图规划稿](2026-11-13-v1.2-roadmap-planning.md)、[服务端运维要点](../dev/server-ops.md)、  
  [日志体系设计](../designs/2026-11-08-logging-design.md)、[生产环境部署清单](../reference/other/production-inventory.md)

> 本文用四个标签区分结论性质：**【已核实】**＝有现场输出或代码行号；**【建议】**＝本次给出的方案；  
> **【待拍板】**＝需决策才能实施；**【假设】**＝未经现场确认、不作为实施依据。

---

## 0. 结论先行

> **【第 3 批取证后的优先级重排 · 18:00】**
> ① **发现一个比日志改造更紧急的生产缺陷（D0）**：备机 `dfr-nginx2` 的 `location /iims`
> 挂在 `posstore-offline.cdf-hn.com`（压测域名）的 443 server 下，主机挂在
> `possvc-offline.cdf-hn.com`（生产域名）下。**VIP 一旦漂移到备机，生产域名 `/iims`
> 会落进 `location /` → 业务 API，IIMS 直接不可用**。当前 VIP 在主机，缺陷处于潜伏状态。
> **先修它，再谈日志改造。**
> ② **上一轮「994 M 日志是最紧急问题」的判断被实测数据推翻，此处更正**：
> `head -1` 显示首行是 `15/Oct/2026:18:29:26`，即 994 M 攒了约 **29 天 ≈ 34 MB/天**；
> 83 G 可用，即使完全不轮转一年也才 ~12 G。**这是可管理性 / 排障效率 / 采集器配合问题，
> 不是容量风险。** P0-a 仍建议做，但不再标「紧急」；
> **第 5 批后 V9 / V5 已关闭，只剩 D0 在前**（§7.5）。
> ③ **【第 3/4 批当时的判断，已被第 5 批更正】** 入口机已部署 `otelcol-contrib`（V7 坐实），
> 当时担心它**可能已在读 nginx 日志**，因此把 V9 列为 P0-a / P1 硬前置；又因其以非特权用户运行，
> 担心 R1 收紧权限会切断采集。**第 5 批读到 `config.yaml` 后，这两条都不成立**（见 ⑤）。
> ④ **【第 4 批，仍成立但已关闭】** 配置文件路径是「间接」的：单元只有
> `$OTELCOL_OPTIONS` + `EnvironmentFile`，没有硬编码 `--config=`。第 5 批的 `ps -ef` 显示展开后的
> 命令行确实带 `--config=/etc/otelcol-contrib/config.yaml` → **V9a 关闭，F31 的路径猜测被坐实**。

> **【第 5 批取证后的优先级重排 · 18:46】**
> ⑤ **V9 整体关闭，R2 大幅降级**：主机 `config.yaml` 的 `receivers` 只有 `journald`、
> `file_log/audit`（只读 `/var/log/audit/audit.log`）与 3 个 `host_metrics`；
> **没有任何读取 `access.log` / `error.log` 的 filelog receiver，`include` 也没有 `*.log` 通配**。
> → **A10 证伪**：轮转不会动它的文件句柄，P1 的 JSON 新格式不会让 combined 解析错位，
> 新建 `iims_access.log` 也不会被自动纳入。**P0-a 与 P1 不再受 V9 阻塞**，
> 「收紧日志权限切断采集」的冲突随之消失（V9c 降为 P2 可选前置）。
> ⑥ **V5 / D7 / A3 关闭**：用户口述 `.111` / `.112` 的 OpenResty 已统一切换为 `cdf-sa` 用户
> → 两台 `create 0644 cdf-sa cdf-sa` 口径一致，D7 的决策已落地，A3（worker = nobody）彻底证伪。
> **注意：D0（备机 `/iims` 挂错域名）没有随这次变更确认修复，仍独立开放、仍是最高优先级。**
>   **【第 7 批 F48 更正 · 夜批 1 留痕】D0 已由用户口述「已解决」，降为「口述已修、待验收」（见 ⑩ / §6 D0 / §8），
>   不再是最高优先级阻塞；本行为第 5 批当时判断，保留不改。**
> ⑦ **V10 完成，D1 坐实成立**：`.123` = `app11-prod-pos-sanya`，`ens192` = `10.178.8.123/24`；
> `0.0.0.0:8642` 由 **`docker-proxy`** 监听，容器内是 `python -m iims_server serve --workers 1`；
> `curl 127.0.0.1:8642/` 返回 **404**（服务在监听、根路径无路由）。
> **链路中不存在本机回环反代** → A5 成立、`client_ip()` 的回环信任前提失效，
> 审计 IP 会记成代理侧地址。**D1 由「可能」升级为「已核实缺陷」**，修复路径见 §6 D1。
> ⑧ **新增 R5（凭据）**：本批配置含明文认证值，已按红线不落盘并建议轮换；
> 另新增 **V11**（容器内实际对端 IP）与 **V12**（`.123` 上 80 端口 nginx 用途）两项只读取证。

> **【第 6 批 · 19:03 · 前提放宽，改判三处旧结论】**
> ⑨ 用户说明 **nginx 目前生产未上线，日志路径与文件格式都可以改**（F42，用户口述）。
> 这条输入直接推翻此前三条结论的**前提**（不是推翻结论本身）：
> - §3.4「不能动 `http{}` 的既有 `access_log` / 默认格式」——理由曾是「另外两个 server 在跑生产、改动会波及」；
>   若整套入口尚未上生产，**可以在上线前把全局默认一次性定为 JSON**，不再需要「只在 `location /iims` 覆盖、其余继续写 combined」的绕行。
> - §4.3「不迁到 `/data`」——三条理由中，②（跨设备 `olddir` 需 `copytruncate`）与
>   ③（改绝对路径要动 `http{}` 全局、撞红线）都因前提变化失效；
>   **直接在新路径开新文件 ≠ 搬移 994 M 存量**，归档与日志同处 `/data` 一个文件系统，无跨设备问题。
>   → **改判为：推荐新日志根目录 `/data/openresty/logs/`**，旧 `logs/access.log` 原地封存、不搬不删（D8）。
> - §7.5「P0-a 独立上线轮转 + P1 再改格式」两步走 —— 上线前可**合并为一次基线配置**，
>   不再需要为兼容 combined 分两次窗口。
>
> 完整推荐格式、字段表与可复制配置见 **§3.7**；D8 仍为【待拍板】。
> ⚠️ **F42 有一处待确认歧义**：「生产未上线」是指**整套共享入口（3 个 server）都未上线**，
> 还是**仅 IIMS 链路未上线、其余两个 server 已在跑生产**。本文主推方案按前者理解；
> 若是后者，全局默认格式与路径**仍不可动**，只能走 §3.7 末尾的「降级路径 B」。

> **【第 7 批 · 19:23 · 四条结构性结论】**
> ⑩ 用户贴回 `.123` 上的 `docker ps` / `docker-compose.yml` / `curl /healthz`，并给出四条口述结论：
> - **D0 已解决**（用户口述）。状态从「最高优先级阻塞」改为 **「口述已修、待现场验收」**：
>   口述**不等于验收原始输出**，§7.1 的 `--resolve ...10.178.8.112` 与主备 `diff -u` 仍须补跑；
>   在此之前 R3（主备配置漂移）不算完全关闭，但**不再是 P0-a / P1 / D8 的硬阻塞**（§6 D0 / §7.5）。
> - **`otelcol-contrib` 属监控团队、项目组不可使用**（用户口述）→ **§5.4 路径 D 否决**。
>   第 3–5 批围绕它建的一整条线（V9c、A11、R2 的 P2 分支、R4、§5.4 D、P2 的 OTel 对接）
>   全部转为「**外部组件不可用，非本方案依赖**」；它们不是「完成」，也不要夜间继续取证。
>   **首期 L3 只剩回环 `stub_status`**；集中日志需求转入 **D9**（需外部团队立项，暂不建卡）。
> - **`.123` 上本机 OpenResty（80 端口）无用**，8642 由容器直接暴露给 `.111`/`.112`（用户口述）
>   → **V12 关闭**；F38 的「用途待查」就此了结，链路确认为「入口 nginx → `.123:8642` docker-proxy → 容器」，
>   无中间反代。**D1 方案 A 彻底不可行**（原本设想借本机 80 反代，现确认无此组件）。
> - **`docker-compose.yml` 精确化了应用侧日志与部署事实**（F43–F45）：
>   容器 `iims-iims-1`，`0.0.0.0:8642->8642/tcp`；`IIMS_CONTEXT_PATH` 默认 `/iims` 与
>   nginx `location /iims` + 不带尾斜杠的 `proxy_pass` 一致；健康检查在**容器内**用
>   `127.0.0.1:8642/healthz`（宿主机同路径 `curl` 返回 `ok`）；应用日志是
>   **文件（应用内 10MB×5）+ stderr / Docker json-file（100m×3）双写**。
>   ⚠️ **V11 仍开放**：compose 与宿主机 `curl` 都看不到**容器内 TCP 连接的对端 IP**，
>   A12（网桥网关改写）未被证实也未被证伪，D1 白名单内容仍不能定。
> - **新增 R6（compose 内硬编码默认管理员口令，值不落盘）/ R7（`IIMS_COOKIE_SECURE=0`）**
>   与 **V13（`.env` 里 `IIMS_DATA_HOST_DIR` 实际值，决定应用日志宿主机落点）**。
>   详见 §1 F43–F48、§2.2、§8。

> **【第 8 批 · 21:13 · V13 闭环，仅一条新不确定项】**
> ⑪ 用户在 `.123` 上给出 `.env` 生效值：**`IIMS_DATA_HOST_DIR=/data/work/iims/data`、
> `IIMS_SECRET_HOST_DIR=/data/work/iims/secret`、`IIMS_VERSION=1.1.4`**，并说明
> `IIMS_CONTEXT_PATH=/iims`（F49）。→ **V13 关闭**，三条落地结论：
> - **应用文件日志宿主机落点确定 = `/data/work/iims/data/logs/`**（对应容器内
>   `/var/lib/iims/logs/iims-server.log`，F45）。**入口机的 logrotate 对它没有任何作用**，
>   `.123` 侧由应用内 `10MB×5` 自己轮转——两条链路互不接管，这是 §4.3「不要合并」的实证。
> - **compose 默认值不等于现场落点**：现场确已用 `.env` 覆盖。以后写排障手册 / 交接文档时
>   **引用 `.env` 值或 `docker inspect` 结果，不要引用 compose 里的 `${...}` 默认值**。
> - **目录实测 `root:root` / 0755**（F50，与入口机 `cdf-sa` 口径无关）。目录 `mtime` 停在
>   部署时刻 11-08 16:19，与「未触发轮转」自洽，但**不能证明「正在写」** → 新增 **R8**。
> - ⚠️ **当时登记的新不确定项（第 9 批已关闭，保留过程）**：F49 文本里 `IIMS_CONTEXT_PATH=/iims#`
>   尾随一个 `#`。按 Compose 规范「未加引号值的行内注释必须以空格开头」（官方示例
>   `VAR=VAL# not a comment` → `VAL# not a comment`），**若 `#` 紧贴则它属于值** → 前缀变 `/iims#`
>   → nginx 转发 `/iims/...` 全站 404。**第 9 批截图显示 `#` 前有空格**，故为注释、值就是 `/iims`
>   （F51）→ **V14 关闭**。教训见 ⑫。
> - 本批**不改任何结论、不动分期**：P0-b 仍卡 **V11**，D8 仍卡 **A13 + §3.7.8 排查**。

> **【第 9 批 · 21:17 · V14 关闭，但顺手挖出两条真结论】**
> ⑫ 用户提供 `.env` 关键五行**截图**（F51）：`#` 前均有空格，`IIMS_CONTEXT_PATH=/iims` 确认无误
> → **V14 关闭**，而且 nginx 契约由「默认值推断」升级为**已核实**（`location /iims` + 不带 URI 的
> `proxy_pass` 恰好对齐应用前缀，不会再出现前缀错位导致的 404）。
> - **教训（并入取证规范）**：上一批是**纯文字粘贴**，把 `#` 前的空格吞掉了，才导致「值可能含 `#`」
>   的误判。**贴配置一律用截图或保留原始空白的代码块**——空格、缩进、引号在这类文件里是语义，
>   不是排版。
> - **真结论一（R7 反转）**：同一行注释写着 `IIMS_COOKIE_SECURE=0  # 直连 HTTP 必须` →
>   现场把「HTTP 直连」当作**硬需求**，不是疏忽。因此 **R7 不能简单改成 `1`**：一改，所有经 HTTP
>   （入口机 80 端口或直连 `:8642`）的会话 Cookie 立刻不再发送、登录态直接失效。
>   正确顺序是**先把入口收敛为 HTTPS-only（并关掉 8642 的明文直连面），再改 `1`**——
>   这是「先收口、再加固」，不是「改个开关」。
> - **真结论二（新增 R9）**：既然存在直连路径，**入口 nginx 的访问日志就不是 IIMS 请求的全量**。
>   直连流量根本不经过 `.111`/`.112`，任何基于 `access.jsonl` 的 QPS / 错误率 / 耗时都只是
>   「经入口的那部分」。**本方案不解决这件事，只负责把它写清楚**，避免以后拿入口日志去解释全站指标。
>   附带好消息：**直连时应用看到的对端就是真实客户端**（无代理），**D1 只在经入口的链路成立**。
> - **两个新问题都可被 V11 顺带回答**：V11 取容器内 `ss -tnp` 的对端时，若出现 `.111`/`.112` 之外
>   的地址，那就是直连流量（R9 的证据）；若只有 `.111`/`.112` 或网关 `172.80.0.1`，说明直连面很少用。

> **【第 10 批 · 21:19 · 应用日志落盘实证，R8 收窄但未关闭】**
> ⑬ 用户在 `.123` 的 `/data/work/iims/data/logs/` 执行 `ls` 与 `du -sh`（F53）：
> **目录内只有 `iims-server.log` 一个文件，合计 868 K。**
> - **R8 的第 ③ 种可能被排除**：目录非空，说明 `IIMS_LOG_FILE`（F45 的
>   `/var/lib/iims/logs/iims-server.log` ↔ 宿主机 `/data/work/iims/data/logs/iims-server.log`）
>   **确实落过盘**。§4.3「应用日志在 `.123`、由应用内轮转自管，入口机 logrotate 零作用」这句
>   现在有了实体证据，不再只是路径推断。
> - **数量级交叉验证成立**：868 K ≪ 10 MB，**从未触发过轮转** → 与 F50「目录 `mtime` 停在
>   11-08 16:19」自洽（`RotatingFileHandler` 未轮转时不动父目录 `mtime`），两批证据互相印证。
> - ⚠️ **但 R8 不能关闭**：`ls` 未带 `-l`，**文件属主 / 权限 / 最后写入时间都没取到**。
>   「有 868 K」只证明**曾经写过**，不证明**此刻仍在写**——若文件 `mtime` 停在 11-08，
>   则应用文件日志只写过启动那一段，后续只剩 Docker `json-file`。**R8 由「三选一」收窄为
>   「一条 `ls -l`」**（`ls -l` 一条命令同时给出属主、权限、大小、`mtime`）。
> - **容量口径（重要限定）**：868 K 是在**生产未上线、近零真实流量**下累积的（F42），
>   **不能用来推算上线后的日志速率**；它只说明「当前对 `.123` 磁盘无任何压力」
>   （轮转上限 10 MB×5 = 50 MB，加上 Docker `100m×3` ≈ 300 MB，合计 ≈ 350 MB 封顶）。
>   上线后的速率必须**重新量**，方法与 §0 ⑨ 对入口日志的做法一致（取首行时间 + `wc -l`）。
> - 本批**不改任何结论、不动分期**：P0-b 仍卡 **V11**，D8 仍卡 **A13 + §3.7.8 排查**。

> **【第 11 批 · 21:23 · 两台 `ip addr` 取证：拓扑收敛，V8 判据被推翻重写】**
> ⑭ 用户提供**主备两台**的 `ip addr show`（F54 / F55），可确证的：
> - **VIP 归属第二次独立取证**：`.111` 的 `ens192` 上挂着
>   `10.178.8.110/24 secondary proto 0x12 label nginx:vip`，`.112` 上**没有** `.110`
>   → **`.111` = MASTER、`.112` = BACKUP**，与 F20/F29 一致。
> - **`proto 0x12` = 18 = `RTPROT_KEEPALIVED`**（Linux ≥5.8 定义该常量；地址级 `IFA_PROTO`
>   标记自 Linux 5.18 起由 keepalived 写入）→ **VIP 由 keepalived 安装，不是手工 `ip addr add`**，
>   因此重启 / reload 后会自动恢复，而且以后可以从这个字段区分「keepalived 加成」与「人手工加错」。
>   依据：[rtnetlink.h `RTPROT_KEEPALIVED 18`](https://codebrowser.dev/qt6/include/linux/rtnetlink.h.html)、
>   [keepalived 地址管理](https://deepwiki.com/acassen/keepalived/4.2-ip-address-management)。
> - **两台网络完全同构**：单网卡 `ens192`、`mtu 1500`、`qdisc mq`、同 `10.178.8.0/24`、
>   仅 MAC 不同（`…4a:74` / `…e4:76`，VMware OUI）。**无 bond、无 VLAN 子接口、无 tun/tap、
>   无第二块网卡**；IPv6 **只有链路本地，无全局地址**。
> - **由此排除三类以前没敢排除的失真来源**：① 多网卡 ARP flux（`arp_ignore` / `arp_announce`）
>   —— 单网卡不成立；② 隧道 / 覆盖网络改写地址 —— 无 tun/tap、MTU 1500 无封装；
>   ③ VIP 跨网段漂移 —— `.110` 与 `.111`/`.112` **同 /24 同二层**，属同段 secondary。
> - ⚠️ **本批最重要的不是新事实，而是旧判据错了**：V8 原来问「VIP 前有没有四层 LB」，
>   这个问法是错的 —— `$remote_addr` **只在做源地址转换（SNAT / full-NAT / 反向代理）时**
>   才变成设备地址；**DR/DSR、纯三层路由、TUN 都保留源 IP**。所以「有 LB」≠「地址失真」，
>   「没 LB」也≠「一定不失真」（网关 SNAT 一样改写）。**正确判据是「这条链路有没有 SNAT」**，
>   而它**在本机一条 `ss` 就能答**（§2.1 V8 专段已给出命令与判读），
>   **「网络组书面确认」从阻塞项降为交叉验证**。
> - **不改变任何日志结论**：`edge_json` 同时保留 `remote_addr` 与 `xff`（§3.7.2），
>   无论有无 SNAT 都能事后还原；`set_real_ip_from` 仍按「仅确认有 SNAT 且 `xff` 可信时才启用」。
> - 结论与分期**均未变**：P0-b 仍卡 **V11**，D8 仍卡 **A13 + §3.7.8 排查**。


> **【阅读口径声明】** 下面第 1–17 条是**第 1–5 批**的结论清单，按「保留纠错履历」原则不逐条改写。
> 其中三处已被后续批次覆盖：① **「只改两行 include / 其余 server 继续 combined」**
> → 第 6 批 F42 后见 **§3.7 推荐基线**（全局 `edge_json` + `/data` 路径，D8 待拍板）；
> ② **「D0 优先级最高、先于一切日志改造」** → 第 7 批 F48 降为**验收项**；
> ③ **「路径 D 成本 S、推荐中期方向」** → 第 7 批 F47 **否决**（组件属其它团队不可用）。
> 遇到冲突时**以 §0 ⑨⑩、§3.7、§5.4 的第 7 批改判、§8 汇总表为准**。

1. **【已核实】日志并没有被关掉，只是字段完全不够用。** `nginx.conf` 的 `log_format main` 与
   `access_log` 全被注释、三个 server 内也没有 `access_log`，按 nginx 默认仍以 **combined** 格式写
   `logs/access.log`。注释 ≠ 关闭；只有 `access_log off;` 才关闭。
   现场首行也印证了这一点，且**内置 combined 不含 XFF**（只有被注释的 `main` 才带
   `$http_x_forwarded_for`），所以当前连客户端 IP 链都没记。
   依据：现场 `nginx.conf` / `head -1 access.log`；[ngx_http_log_module](https://nginx.org/en/docs/http/ngx_http_log_module.html#access_log)
   默认值 `access_log logs/access.log combined;`。
2. **【已核实】`-V` 里没有 `--http-log-path` / `--error-log-path`**，`--prefix=/usr/local/openresty/nginx`
   → 默认日志绝对路径为 `/usr/local/openresty/nginx/logs/access.log` 与 `error.log`；
   `pid` 指令被注释 → 默认 `logs/nginx.pid`（[ngx_core_module#pid](https://nginx.org/en/docs/ngx_core_module.html#pid)），
   `openresty -s reopen` 正是读它。
3. **【建议】首期只做「让 nginx 产出可用的数据」**：独立 JSON 访问日志 + 按 location 拆 error_log +
   logrotate + 可选的回环 `stub_status`。**不建议**首期把 nginx 日志接进 IIMS 时序/告警——见 §5.5 红线判定。
4. **【建议】改动落在两行 `include` 上**：`http{}` 里加一行（只定义**命名** `log_format`），
   `location /iims` 里加一行（放 `set` / `access_log` / `error_log`）。**默认原有指令一行不删、一行不改**；
   仅当选择「上游头与日志共用同一时刻」这个可选项时，才替换 `X-Queue-Start` 一行（§3.3）。
   `log_format` 的合法上下文**只有 `http`**，所以「完全不碰 http{}」做不到，但新增一个带业务前缀的
   命名格式不会影响任何既有 server。
   依据：[ngx_http_log_module#log_format](https://nginx.org/en/docs/http/ngx_http_log_module.html#log_format) `Context: http`。
   ⚠️ 前置（第 7 批更新）：F48 已口述 D0 修复，但**补跑 `--resolve` + 主备 `diff -u` 验收后**
   才按同一份片段改两台；D8 选 A 时本条的「两行 include」口径由 §3.7 的全局基线取代。
5. **【已核实】`log_format ... escape=json` 可用（1.11.8 起）**，但 `$upstream_*` 在重试时是
   **逗号/冒号分隔的多值字符串**，绝不能当 JSON number 裸放，否则整行 JSON 会被破坏。
   依据：[ngx_http_upstream_module 变量](https://nginx.org/en/docs/http/ngx_http_upstream_module.html#variables)。
6. **【已核实】`$msec` 是「写日志时刻」，不是请求开始时刻**。现有 `X-Queue-Start "t=${msec}000"`
   在转发阶段求值，若在 `log_format` 里直接写 `$msec`，两者会错位。必须用 `set` 在 rewrite 阶段固化。
   依据：[ngx_http_log_module](https://nginx.org/en/docs/http/ngx_http_log_module.html#log_format)
   对 `$msec` 的定义 "at the time of the log write"。
7. **【第 7 批更新】D0：备机 `/iims` 挂错域名（F48 口述已修、待验收）**；
   **D1 `client_ip()` 跨机失效**仍是已核实缺陷（安全与审计正确性），且方案 A 已彻底否决、只剩 B。
   第 5 批时两者都要求先于日志改造；**现在 D0 降为验收项，D1 单独提单（卡 V11），
   均不再阻塞 D8 拍板与 P0-a / P1 的准备**。
8. **【已核实】`error_log` 支持 `server` / `location` 上下文**，可以按业务拆分；但
   **`error_log ... json` 是 1.29.8 起的商业订阅功能**，开源 OpenResty 不可用，不要照抄最新文档。
   依据：[ngx_core_module#error_log](https://nginx.org/en/docs/ngx_core_module.html#error_log)
   原文 "This parameter is available as part of our commercial subscription."。
9. **【已核实】`-T` 全量配置只有 `nginx.conf` 与 `mime.types` 两个文件**，无 `conf.d/` include、
   无任何隐藏的 `access_log` / `log_format` → V1 关闭，范围判断成立。同时说明
   `conf.d/` 目录当前**不存在**，实施时须先 `mkdir -p`（§3.3 ③）。
10. **【已核实】日志在 97 G 系统盘根分区（83 G 可用 / 11%）**，`logrotate 3.22.0` 支持 `maxsize`，
    VIP `.110` 当前在 `dfr-nginx1`、备机无 VIP，`ss -lntp` 未见 8088 → A1 关闭、V3 关闭、A6 端口部分关闭。
11. **【已核实 / 第 5 批关闭 V5、D7、A3】现有日志属主是 `cdf-sa:cdf-sa` 而非 `nobody`**；
    `error.log` 最后写入是 11-12 18:53（近 23 h 无 warn 级事件）。第 3 批曾发现主备 `user` 指令不同
    （主机 `#user nobody;` / 备机 `user cdf-sa;`，F27），**第 5 批用户口述两台已统一切换为 `cdf-sa`**
    → `create 0644 cdf-sa cdf-sa` 两台一致、V5 与 D7 关闭、A3 彻底证伪。
    仍建议补一条 `ps -o user=,group= -p <worker pid>` 原始输出坐实（不阻塞 P0-a 拍板）。
12. **【已核实 / 第 5 批关闭 V9】`127.0.0.1:8888` 与 `*:13133` 都是 `otelcol-contrib`**（主机 pid 1220775，
    备机单元 F30；`.123` 上还有第三个实例 pid 93937，F38）。**主机 `config.yaml` 已读**：
    采集范围是 OS 层（journald / audit.log / host_metrics），**不采 nginx 日志** → **A10 证伪、R2 降级**。
    ~~但出口是现成的（Loki 日志 + 外部 metrics/logs 后端），§5.4 路径 D 的成本从 S~M 下调为 S。~~
    **【第 7 批 F47 否决该结论】**：Collector 属其它团队、项目组不可使用，
    技术上「加一个 filelog receiver 即可」**不再构成可执行方案**；`memory_limiter` / `batch` /
    stream / HUP 窗口等评估全部作废。集中日志需求转 D9（外部阻塞，暂不建卡）。
    **F34「不采 nginx 日志」的事实判断仍成立**，只是从「对接机会」变成「无需协调的自主空间」。
13. **【风险 R1】默认 combined 记录 `"$request"`（含 URL 查询串）**。P1 之前 `/iims` 请求也带查询串落盘，
    脱敏红线并未真正生效；P1 后 `location /iims` 的 `access_log` 覆盖继承才生效。
    14 天保留会把历史含查询串日志留两周，需抽样确认并考虑单独缩短保留（§4.1 / §8 R1）。
14. **【已核实 / 本轮新增】实测日增约 34 MB/天、整机约 1.4–2 QPS**：`head -1` = 15/Oct/2026 18:29，
    到 11-13 约 29 天攒到 994 M（F23）。**A2 的「IIMS 5 QPS」估算明显偏高**，容量预算据此重写（§4.3）。
    首行 `$remote_addr = 10.191.2.241` 属客户端网段而非入口网段 → **A4 倾向成立**，
    `limit_req_zone $binary_remote_addr` 是按真实用户分桶的；仍建议 V6 抽样分布确认。
15. **【已核实 / 本轮新增】200 G 数据盘挂载点 = `/data`**（`/dev/sdb`，196 G / 186 G 可用 / 1%，F24）
    → A7 关闭。但**结论是「不必迁」而非「可以迁」**：实测日增 34 MB/天，14 天压缩后仅几十 MB；
    logrotate 的 `olddir` 要求同一物理设备，`/data` 与 `/` 分属 sdb / LVM，跨设备需 `copytruncate`
    （有丢日志窗口且与 `create` 互斥）。**P2 的日志目录迁移建议取消**，详见 §4.3。
16. **【风险 R2 / 第 5 批降级】已有 OTel Collector 与本次改造的耦合已基本解除**：
    ① 配置证实它**不读 nginx 日志**（F34/F35）→ P0-a 轮转、P1 JSON 格式、R1 权限收紧
    都**不受影响**；② F32 的非特权用户只对 `/var/log/audit/audit.log` 有意义，与 `logs/*.log` 无关；
    ③ 仅剩 **P2 路径 D 真正新增 filelog 时**才需要重新对齐 `file_storage` offset 与 HUP reload（F33）。
    **【第 7 批 F47 更正 · 夜批 1 留痕】P2 路径 D 已否决、R2 全数作废，本条不再有适用场景（§8 R2）。**
    **V9 不再是 P0-a / P1 的硬前置**，见 §2.2 / §4.1 / §8。
17. **【风险 R4 / 第 5 批部分缓解】两台入口都有 Collector**：配置的 `resource_detection`
    已启用 `detectors: [env, system]` + `hostname_sources: ["os"]` → **主机维度 `host.name` 已具备**；
    但**没有主备角色标签**，VIP 漂移后角色互换仍需动态 `node_role`（§7.2）。
18. **【已核实 / 第 5 批，D1 升级为已确认缺陷】V10 坐实 `client_ip()` 跨机失效**：
    `.123:8642` 由 `docker-proxy` 绑 `0.0.0.0`，容器内 `python -m iims_server serve --workers 1`
    （印证 AGENTS.md 单 worker 红线），**中间没有本机回环反代**（F36–F38）。
    入口 nginx 的 `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for` 会带真实 XFF，
    但 `client_ip()` 只信任回环对端（F9），因此**不会采信该 XFF**。
    受影响的是审计/会话 IP（`audit_log.ip`），不是可用性；修复优先级仍低于 D0、可高于日志改造。
    实际落盘值还需 **V11 在容器内验证对端地址**（docker-proxy 用户态转发可能把源改成网桥网关）。
19. **【风险 R5 / 第 5 批新增】取证输出含明文凭据**：本批 `config.yaml` 含静态 Basic 认证值。
    **本文与所有产物不记录其值、不记录完整生产端点**；建议现场轮换，并约定后续贴配置前先脱敏。
    另 `health_check` 绑 `0.0.0.0:13133`（非回环），虽不在本次范围，建议与网络组确认暴露面。

---
## 1. 现场事实与证据索引

| #   | 事实                                                                                                                                                                                        | 证据                                                                                                                                          |
| --- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| F1  | `dfr-nginx1` = 10.178.8.111，Ubuntu 24.04，8C16G，系统盘 100G / 数据盘 200G；`dfr-nginx2` = .112 备，VIP .110                                                                                         | `docs/reference/production-inventory.md:15-16`；现场 `nginx.conf` 的 `server_name 10.178.8.110`                                                 |
| F2  | OpenResty 1.31.1.1（nginx 核心 1.31.1 mainline，OpenSSL 3.5.6；running with 3.5.8）                                                                                                             | 现场 `openresty -v` / `-V`；[官方发布说明](https://openresty.org/cn/ann-1031001001.html)                                                             |
| F3  | 已编入 `http_stub_status_module`、`http_realip_module`、`http_v2/v3`、`ngx_lua-0.10.31rc5` + `ngx_lua_upstream-0.08` + `headers-more-0.39`；**无 `--with-debug`**；`-V` 无 `--user`                 | 现场 `openresty -V`                                                                                                                           |
| F4  | 共享入口：3 个 server（80 生产/压测、443 possvc 生产+IIMS、443 posstore 压测）、4 个 upstream                                                                                                                 | 现场 `nginx.conf`                                                                                                                             |
| F5  | IIMS = `443 / possvc-offline.cdf-hn.com / location /iims` → `dfr_iims = 10.178.8.123:8642`，`proxy_pass` 不带尾斜杠                                                                             | 现场 `nginx.conf`；`docs/dev/server-ops.md:269-272`                                                                                            |
| F6  | 全局 `error_log logs/error.log warn;`；`log_format` / `access_log` 全注释；无 `stub_status` location                                                                                              | 现场 `nginx.conf`                                                                                                                             |
| F7  | 现成信号：`X-Queue-Start "t=${msec}000"`、`limit_req 200r/s burst=500 nodelay`、`proxy_next_upstream`、`max_fails=3 fail_timeout=30s`                                                             | 现场 `nginx.conf`                                                                                                                             |
| F8  | `client_max_body_size 100m`（文档契约 24m）                                                                                                                                                     | 现场 `nginx.conf`；`docs/dev/server-ops.md:189-191`、`:267`、`:285`                                                                              |
| F9  | `client_ip()` 只信任回环对端 XFF，取最右非空条目                                                                                                                                                         | `iims_server/web/deps.py:283-320`；`docs/dev/server-ops.md:184-188`、`:286-287`                                                               |
| F10 | 应用运行日志：`logging_setup` 只配 `iims` / `iims_server` 两棵树，接线点唯一在 `_cmd_serve`；凭据绝不进日志；**刻意不做 request-id 中间件**                                                                                  | `docs/designs/2026-11-08-logging-design.md:51-62`、`:113-118`、`:142-150`、§2 非目标 2                                                            |
| F11 | IIMS 已有「日志错误」能力，但数据源是 **Doris 里的业务应用日志表** `dfr_db.log_record`，IIMS 只是只读消费者                                                                                                              | `iims_server/web/routes_logs.py:1-35`；`iims_server/dao/log_snapshot.py:1-19`；`docs/designs/2026-11-13-log-query-cache-pool-assessment.md:4` |
| F12 | 时序 scope 全集的权威是 `timeseries.py` 的 docstring；`metric_timeseries` 保留 90 天；新增追加型表必须登记 `retention._TABLES`                                                                                    | `iims_server/timeseries.py` 模块 docstring；`iims_server/retention.py` `RETENTION_DAYS` / `_TABLES`；`docs/dev/architecture.md` 模块清单            |
| F13 | 主动告警只吃内存对象，不读 `item_result`；默认阈值唯一来源是 `dao/alert_rules.DEFAULT_THRESHOLDS`                                                                                                                | `docs/plans/2026-11-13-v1.2-roadmap-planning.md` F1；`iims_server/dao/alert_rules.py` `DEFAULT_THRESHOLDS`；`AGENTS.md` §4.4                  |
| F14 | 红线：不自研 Prometheus/Zabbix 替代品（对接而非自研）；单 worker；表为唯一权威；§2.9 scope 第一参数无默认值                                                                                                                  | `docs/plans/2026-11-13-v1.2-roadmap-planning.md` §4；`AGENTS.md` §2.9                                                                        |
| F15 | 台账与现场不符：入口记为 "nginx, keepalived"，openresty 另记在 `dfr-12`；`.123` 记为构建服务器，用户确认实为 IIMS 后端服务                                                                                                   | `docs/reference/production-inventory.md:15-16`、`:27-28`、`:9`（维护约定）                                                                          |
| F16 | `openresty -T` 校验通过；全量生效配置**仅** `nginx.conf` + `mime.types` 两个文件，与 `cat nginx.conf` 内容一致；无 `conf.d/` include、无其它 `access_log` / `log_format`                                              | 现场 `sudo openresty -T`（17:38）                                                                                                               |
| F17 | `access.log` = **994 M**（11-13 17:36）、`error.log` = 560 K（11-12 18:53），两者属主 `cdf-sa:cdf-sa`、权限 0644                                                                                       | 现场 `ls -lh *.log`                                                                                                                           |
| F18 | 日志目录所在文件系统 `/dev/mapper/ubuntu--vg-ubuntu--lv` 97 G，已用 9.8 G、可用 83 G、使用率 11%，挂载点 `/`                                                                                                      | 现场 `df -h .`                                                                                                                                |
| F19 | `logrotate 3.22.0`；`/etc/logrotate.d/` 下 17 个条目中**无 nginx / openresty / iims** → 当前日志无轮转                                                                                                  | 现场 `sudo logrotate --version`、`ls -l /etc/logrotate.d/`                                                                                     |
| F20 | VIP `10.178.8.110/24` 以 secondary、`nginx:vip` 标签挂在 `ens192` 上 → **VIP 当前在 `dfr-nginx1`（主机）**；该机主地址 `10.178.8.111/24`                                                                      | 现场 `ip addr show`                                                                                                                           |
| F21 | `ss -lntp`：80 / 443 各 **8 个** LISTEN（`reuseport` + `worker_processes auto` = 8 worker）；`127.0.0.1:8888`、`*:13133` 已被占用；**8088 空闲**；Process 列为空（非 root 执行）                                 | 现场 `ss -lntp`                                                                                                                               |
| F22 | 相对 `include` 以 `nginx.conf` 所在目录为基准：`include mime.types;` 被 `-T` 展开为 `/usr/local/openresty/nginx/conf/mime.types` → 本方案 `include conf.d/...` 落在 `/usr/local/openresty/nginx/conf/conf.d/` | F16 的 `-T` 输出                                                                                                                               |
| F23 | `access.log` 首行 `10.191.2.241 - - [15/Oct/2026:18:29:26 +0800] "GET / HTTP/1.1" 200 128646 ...`；至 11-13 约 **29 天攒到 994 M ≈ 34 MB/天**；按 combined 单行 200–300 B 粗估整机约 **1.4–2 QPS**；该行结尾无 XFF 字段 → 内置 combined 不含 `$http_x_forwarded_for` | 现场 `sudo head -1 ../logs/access.log`（18:00） |
| F24 | `/dev/sdb`（ext4，LABEL `data0`，UUID `6e441eb5-...`）= 196 G，挂载 **`/data`**，186 G 可用 / 1% 使用；`/` 仍是 LVM 97 G / 83 G 可用 | 现场 `lsblk -f`、`df -h` |
| F25 | root 版 `ss -lntp`：nginx **master pid 1918458** + 8 个 worker（3603566–3603573）；`127.0.0.1:8888` 与 `*:13133` 均为 **`otelcol-contrib` pid 1220775**；8088 未出现 | 现场 `sudo ss -lntp`（18:00） |
| F26 | `systemctl list-units --type=service`：`openresty` / `otelcol-contrib` / `keepalived` / `ipvsadm` / `ufw` / `sysstat` 等 active；`audit-rules`、`upower` 为 failed（与本方案无关） | 现场服务单元清单 |
| F27 | **主备配置不一致①**：`dfr-nginx2` 首行是 `user cdf-sa;`（生效），`dfr-nginx1` 是 `#user  nobody;`（注释）→ 两台 `user` 指令不同，USR1 后的 chown 行为可能不同 | 现场备机 `cat nginx.conf` vs 主机 `nginx.conf` / `-T` |
| F28 | **主备配置不一致②（D0）**：主机 `location /iims` 在 `server_name possvc-offline.cdf-hn.com` 的 443 server 下；**备机 `location /iims` 在 `server_name posstore-offline.cdf-hn.com` 的 443 server 下**，possvc 那个 server 没有 `/iims` | 现场备机 `cat nginx.conf` vs 主机 `nginx.conf` |
| F29 | 备机 `ip addr show` 只有 `10.178.8.112/24`、**无 VIP `.110`** → V3 关闭、先备后主顺序成立；备机 `ss -lntp \| grep 8642` 无输出，但**该命令跑在入口机而非 `.123`**，不能回答 D1 | 现场备机 `ip addr show`、`sudo ss -lntp` |
| F30 | **第 4 批 / 备机 `dfr-nginx2` `systemctl cat otelcol-contrib.service`**：单元在 `/usr/lib/systemd/system/otelcol-contrib.service`，`EnvironmentFile=/etc/otelcol-contrib/otelcol-contrib.conf`，`ExecStart=/usr/bin/otelcol-contrib $OTELCOL_OPTIONS`，`ExecReload=/bin/kill -HUP $MAINPID`，`KillMode=mixed`，`Restart=on-failure`，`Type=simple`，`After=network.target`，`WantedBy=multi-user.target`。**主机 F25/F26 已证 active，备机此处只证明单元存在**（`systemctl cat` 不反映运行状态） | 现场备机 `systemctl cat otelcol-contrib.service`（18:17） |
| F31 | **配置文件路径是间接传入的**：单元里没有 `--config=`，只有 `$OTELCOL_OPTIONS` 来自 EnvironmentFile → `/etc/otelcol-contrib/config.yaml` 只是**打包默认猜测值**，实际路径必须以 EnvironmentFile 内容为准；该文件也可能含 exporter 的代理/凭据类环境变量 | F30 单元文本；见 §2.2 V9a |
| F32 | Collector 以专用非特权账号 **`User=otelcol-contrib` / `Group=otelcol-contrib`** 运行，**不是 root** → 它能否读 `logs/*.log` 取决于文件 `o+r` 与 `logs/` 目录 `o+x`；当前 `create 0644 cdf-sa cdf-sa`（F17）恰好满足，但 R1 若收紧到 `0640` 会切断采集 | F30 单元文本 + F17 属主/权限 |
| F33 | `ExecReload=/bin/kill -HUP $MAINPID`：OTel Collector 的 SIGHUP 支持**与版本相关**——2022 年有 PR #6000 提案、2023 年维护者仍称未实现，但 2025 年 v0.130.0 的运行日志已出现 `Received signal from OS {"signal":"hangup"}` 并走 `reloadConfiguration`（**关闭并重建整个 Service：extensions / pipelines / telemetry**），不是无感热更新。**必须以现场 `otelcol-contrib --version` 为准**；在支持 HUP 的版本上 `Restart=on-failure` 不触发（是内部重建，不是进程重启），不支持的版本则会被 HUP 终止后冷拉起 | F30 单元文本；[collector.go](https://github.com/open-telemetry/opentelemetry-collector/blob/main/otelcol/collector.go)、[SIGHUP PR #6000（2022）](https://github.com/open-telemetry/opentelemetry-collector/pull/6000)、[v0.130.0 HUP 运行日志 / PR #13432（2025）](https://github.com/open-telemetry/opentelemetry-collector/pull/13432) |
| F34 | **【第 5 批 / 主机 `config.yaml`，已脱敏】`receivers` 只有**：`journald`（`/var/log/journal`）、`file_log/audit`（`include: /var/log/audit/audit.log`，`storage: file_storage`，`start_at: end`）、`host_metrics` / `host_metrics/io_filesystem` / `host_metrics/uptime`（cpu / memory / load / disk / filesystem / network / uptime）。**没有任何读取 nginx `logs/access.log` 或 `error.log` 的 filelog receiver，`include` 也没有 `*.log` 通配** → **A10 证伪、V9b 关闭、R2 降级** | 主机 `cd /etc/otelcol-contrib && sudo cat config.yaml`（18:46） |
| F35 | **【第 5 批 / 采集管道结构，端点与认证值按 R5 不落盘】** `service.pipelines`：`metrics` → 外部 OTLP/gRPC 后端；`logs`（audit）→ Loki（otlp_http）；`logs/journald` → `routing` connector 按 `_SYSTEMD_UNIT` / `_COMM=sudo` / `PRIORITY<=4` 分流到 `logs/os_secure`（→ Loki）与 `logs/os_warn`（→ 外部日志后端）。`extensions` = `health_check` / `basicauth/loki` / `file_storage`；`processors` 含 `resource_detection`（`detectors: [env, system]`、`hostname_sources: ["os"]`）、`memory_limiter`、`batch`、`filter/remove_unwanted` 与 2 个 transform。**采集范围是 OS 层日志与主机指标，不是 nginx 访问日志** | F34 同一份配置 |
| F36 | **【第 5 批 / V10 在正确主机上执行】** `.123` = `app11-prod-pos-sanya`，`ip addr` 显示 `ens192` = `10.178.8.123/24`；`sudo ss -lntp` 显示 **`0.0.0.0:8642` 由 `docker-proxy`（pid 1197098）监听**，不是回环绑定、也不是本机 nginx 反代 | 现场 `ip addr`、`sudo ss -lntp`（18:41） |
| F37 | `ps -ef`：`python -m iims_server serve --workers 1`（pid 1197058，父 1197032 = `containerd-shim-runc-v2`）跑在容器内；`docker-proxy` pid 1197098 的父进程是 `dockerd`（154663）。`sudo curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8642/` = **404** → 8642 上有 HTTP 服务、根路径无路由（业务走 `/iims` context path，`/healthz` 留在根路径，见 §5.5），**404 不是故障证据**。单 worker 印证 AGENTS.md 红线 | 现场 `sudo ps -ef`、`curl`（18:41） |
| F38 | `.123` 上另有**本机 OpenResty**：master pid 92084（`/usr/local/openresty/nginx/sbin`）+ 2 worker + cache manager，监听 `0.0.0.0:80`；以及第三个 `otelcol-contrib` 实例（pid 93937，同样占 `127.0.0.1:8888` / `*:13133`），其子进程跑 `journalctl --utc --output=json --follow`。**入口 nginx 的 upstream 是 `.123:8642`，不经过本机 80** → 本机 80 那层不在 IIMS 链路上，用途待 V12 | F36/F37 的 `ss` 与 `ps` 输出 |
| F39 | **【用户口述 / 已核实】`.111` 与 `.112` 两台 OpenResty 已统一切换为 `cdf-sa` 用户** → F27 的 `user` 指令差异已消除，**V5 / D7 关闭、A3 彻底证伪**，两台 `create 0644 cdf-sa cdf-sa` 口径一致。⚠️ 该口述**未提及 F28 的 `/iims` server 归属**，D0 不得据此视为已修复 | 用户第 5 批说明（18:46） |
| F40 | `.123` 的 `ps -ef` 显示 `otelcol-contrib` 命令行展开后带 `--config=/etc/otelcol-contri...`，且主机在 `/etc/otelcol-contrib/` 下 `cat config.yaml` 成功 → **F31 的「路径由 EnvironmentFile 间接传入」成立，默认路径被坐实，V9a 关闭** | F37 `ps -ef` + F34 读取命令 |
| F41 | `.123` 网络：`docker0` = 172.17.0.1/16（NO-CARRIER）、自定义网桥 `br-dcf4c2eea64a` = 172.80.0.1/24（UP）+ `veth2c357f8@if2` 接入该网桥 → IIMS 容器走自定义 bridge。**docker-proxy 是用户态 TCP 代理，容器内的对端 IP 可能是网桥网关而非入口 nginx 真实 IP**【推断，待 V11】，直接决定 D1 的实际落盘值 | 现场 `ip addr`（18:41） |
| **F42** | **【第 6 批 / 用户口述，非命令取证】nginx 目前生产未上线，日志路径与文件格式均可修改** → 放宽 §3.4 变更范围红线与 §4.3「不迁 /data」的前提，新增推荐基线 §3.7 与决策 D8。⚠️ **口径待确认**：是整套共享入口未上线（主推方案成立），还是仅 IIMS 链路未上线（须走降级路径 B） | 用户第 6 批说明（19:03） |
| **F43** | **【第 7 批 / `.123`】`sudo docker ps --format '{{.Names}} {{.Ports}}'` 只有一行**：容器 `iims-iims-1`，端口映射 **`0.0.0.0:8642->8642/tcp`**（与 F36 的 docker-proxy 监听一致，明确是**全网卡发布**而非回环） | 现场 `sudo docker ps`（19:23） |
| **F44** | **【第 7 批 / `docker-compose.yml`，已脱敏】** 单 service `iims`，镜像来自内部仓库（地址按 R5 不落盘）、版本由 `${IIMS_VERSION}` 注入；`restart: unless-stopped`、`mem_limit: 4g`、`cpus: 2`。`IIMS_CONTEXT_PATH: ${IIMS_CONTEXT_PATH-/iims}`（用 `-` 而非 `:-`，空值表示「不加前缀」；注释说明早期硬编码导致 `.env` 静默无效）；`IIMS_LOG_LEVEL`、`TZ`、`IIMS_AUTO_INIT`、`IIMS_COOKIE_SECURE: "0"` 等由环境变量注入；`IIMS_ADMIN_PASSWORD` / 管理员账号**有 `${…:-…}` 默认值（值按 R6 不落盘）**。`IIMS_SECRET_KEY_PATH` 与 `IIMS_DATA_DIR` 指向两个挂载卷（宿主机目录由 `${IIMS_DATA_HOST_DIR}` / `${IIMS_SECRET_HOST_DIR}` 提供，默认值按 R5 不落盘）。`ports: "0.0.0.0:8642:8642"` | 现场 `cat docker-compose.yml`（19:23） |
| **F45** | **【第 7 批 / 日志与健康检查】** `logging.driver = json-file`，`max-size: 100m` × `max-file: 3`（≈300 MB 上限，Docker 侧管 stderr）；`IIMS_LOG_FILE: /var/lib/iims/logs/iims-server.log`（数据卷内，应用内 10MB×5 轮转，与 `docs/dev/server-ops.md §7.2` 一致），**stderr 与文件双写**。`healthcheck` 在**容器内**执行 `urllib.request.urlopen('http://127.0.0.1:8642/healthz')`，10s/3s/5 次/30s start_period；**宿主机** `curl 127.0.0.1:8642/healthz` 返回 `ok`。`/healthz` 在根路径、不受 `IIMS_CONTEXT_PATH` 影响 → 印证 F37「404 只是根路径无路由」 | F44 同一份 compose + 现场 `curl`（19:23） |
| **F46** | **【用户口述 / 第 7 批】`.123` 上监听 80 的本机 OpenResty「没有用」**（F38 的用途疑问就此关闭 → **V12 关闭**）；**`.123` 暴露 8642 就是给 `.111` / `.112` 两台入口访问的** → 链路确认为「入口 nginx → `.123:8642` docker-proxy → 容器应用」，**中间没有任何反代**。→ **D1 方案 A（借本机反代转回环）彻底不可行** | 用户第 7 批说明（19:23） |
| **F47** | **【用户口述 / 第 7 批】`otelcol-contrib` 只用于「监控机器信息」，属其它团队、不属于项目组，因此不能使用** → **§5.4 路径 D 否决**，V9c / A11 / R4 / P2 的 OTel 对接全部转为「外部组件不可用，非本方案依赖」。注意这不改变 F34 的事实判断（它本来就不采 nginx 日志），只是明确**无权改它的配置** | 用户第 7 批说明（19:23） |
| **F48** | **【用户口述 / 第 7 批】「D0 已解决」** → 备机 `/iims` 归属问题已由现场修复。**口述不等于验收原始输出**：§7.1 的 `--resolve ...:10.178.8.112` 与主备 `diff -u` 仍须补跑；状态记为 **「口述已修、待验收」**，不是「✅ 已完成」 | 用户第 7 批说明（19:23） |
| **F49** | **【第 8 批 / `.123` 的 `.env` 生效值】`IIMS_DATA_HOST_DIR=/data/work/iims/data`、`IIMS_SECRET_HOST_DIR=/data/work/iims/secret`、`IIMS_VERSION=1.1.4`**；用户标注 `IIMS_CONTEXT_PATH=/iims`「与决策一致（compose 默认即 /iims）」。→ **V13 关闭**：与 F44 的 `${IIMS_DATA_HOST_DIR}` / `${IIMS_SECRET_HOST_DIR}` 引用对得上，**现场已用 `.env` 覆盖 compose 默认值**（默认值不等于实际落点，照抄默认值会指错目录）。⚠️ 粘贴内容中 `IIMS_CONTEXT_PATH` 后带一个 `#`，**无法从这段文本判定它是行内注释还是值的一部分** → 功能层面另立 **V14** 一句话闭环 | 用户第 8 批说明（21:13） |
| **F50** | **【第 8 批 / `.123`】`ls -ld ./logs/` → `drwxr-xr-x 2 root root 4096 Nov 8 16:19 ./logs/`**：硬链接数 2 表示**无子目录**（应用日志平铺）；属主/属组为 **`root:root`**、权限 **0755**（不是 `cdf-sa`，与入口机日志口径不同，两台无关）；`mtime` 停在 **11-08 16:19**（部署时刻），说明此后**没有新建或改名过目录内文件** → 与应用内 `10MB×5` 的 `RotatingFileHandler`（F45）相符：尚未触发轮转即不会改父目录 `mtime`。**但该输出不证明「正在写」**——目录里有没有文件、多大，仍须 `ls -lh`（登记 R8，非阻塞）。**【第 10 批 F53 已补一半】** 目录内确有 `iims-server.log`（868 K），「目录为空」被排除；**属主与 `mtime` 仍缺**，R8 收窄为一条 `ls -l` | 用户第 8 批 `ls -ld` 输出（21:13） |
| **F51** | **【第 9 批 / `.env` 关键五行的截图，已核实】`#` 前有空格 → 属行内注释，值不含 `#`**：`IIMS_CONTEXT_PATH=/iims`、`IIMS_COOKIE_SECURE=0`（注释「直连 HTTP 必须」）、`IIMS_DATA_HOST_DIR=/data/work/iims/data`、`IIMS_SECRET_HOST_DIR=/data/work/iims/secret`、`IIMS_VERSION=1.1.4`。→ **V14 关闭**，nginx 契约**已核实**：`location /iims` + 不带 URI 的 `proxy_pass` 转发 `/iims/...`，与应用前缀完全对齐。**教训**：上一批的文字粘贴把 `#` 前的空格吞掉，导致一度判为「值可能含 `#`」——**贴配置必须用截图或保留原始空白的代码块，纯文字转述会丢失空格这类语义关键字符** | 用户第 9 批截图（21:17） |
| **F52** | **【第 9 批 / 由 F51 的注释直接得出】现场声明「`IIMS_COOKIE_SECURE=0` 是『直连 HTTP 必须』」** → 意味着**存在绕过 443 入口的 HTTP 直连路径**（至少 `http://10.178.8.123:8642/iims/`，也可能包含入口机 80 端口）。三条衍生结论：① **R7 不能简单改成 `1`**——一改，所有经 HTTP 的会话 Cookie 立刻不再发送、登录态失效；② **入口 nginx 的访问日志不是 IIMS 请求的全量**，直连流量根本不经过 `.111`/`.112`（新增 **R9**）；③ 直连时应用侧看到的就是真实客户端 IP（无代理），**只有经入口的那条链路才触发 D1** | F51 截图中的行内注释（21:17）+ F43/F44 的 `0.0.0.0:8642` 发布 |
| **F53** | **【第 10 批 / `.123`】`cd /data/work/iims/data/logs/ && ls` → 仅 `iims-server.log` 一个文件；`du -sh` → `868K .`** → **应用文件日志确实在落盘，R8 的第 ③ 种可能（目录为空 / `IIMS_LOG_FILE` 从未成功）被排除**；也印证 F50 的「无子目录、平铺」与 F45 的 `RotatingFileHandler` 单文件形态。**868 K ≪ 10 MB，尚未触发过轮转**，与 F50「目录 `mtime` 停在 11-08 16:19」完全自洽（未轮转就不改父目录 `mtime`）。⚠️ **仍未取到的是**：文件**属主/权限**与**最后写入时间**——`ls` 未带 `-l`，而「有 868 K」只能证明**曾经写过**，不能证明**此刻仍在写** | 用户第 10 批 `ls` + `du -sh` 输出（21:19） |
| **F54** | **【第 10/11 批 / `.111` `ip addr show`，已取证】网络接口只有两块：`lo` + `ens192`。`ens192` = `BROADCAST,MULTICAST,UP,LOWER_UP`、`mtu 1500`、`qdisc mq`、MAC `00:50:56:85:4a:74`（VMware OUI）；地址两个：**主 `10.178.8.111/24`** + **`10.178.8.110/24 secondary proto 0x12 label nginx:vip`**（均 `valid_lft forever`）；IPv6 **只有链路本地 `fe80::…`，无全局地址**。**无 bond / 无 VLAN 子接口 / 无 tun/tap / 无第二块网卡** | 用户第 11 批 `ip addr show`（21:23） |
| **F55** | **【第 11 批 / `.112` `ip addr show`，已取证】`ens192` 单网卡、`mtu 1500`、MAC `00:50:56:85:e4:76`；仅 `10.178.8.112/24`，**没有 `.110`**；IPv6 同样只有链路本地**。→ **VIP 归属第二次独立取证：`.111` = MASTER 持 VIP，`.112` = BACKUP 无 VIP**（与 F20/F29 一致），且两台**网卡型号、MTU、子网掩码完全同构**，唯 MAC 不同 | 用户第 11 批 `ip addr show`（21:23） |
| **F56** | **【第 12 批补遗 / 仓库内离线比对】部署契约与现场 compose 相反**：`docs/dev/server-ops.md:286-287` 要求 compose `ports` **显式 `127.0.0.1:8642:8642` 仅回环暴露**（「公司 nginx 必须与 iims 同机部署」）；现场 F44 实测为 **`ports: "0.0.0.0:8642:8642"` 全网卡发布**。→ 现场违背部署文档的安全基线：是 D1（回环信任前提失效）的**文档级佐证**、R9（直连通路存在）的**配置级佐证**；D5 台账更正时须一并核对 server-ops.md §7 与现场 compose 的差异。来源：仓库内文件比对（可离线复算，非现场取证） | 仓库 `docs/dev/server-ops.md:286-287` × F44（23:16 比对，HEAD `b25f1fe5`） |
| **F57** | **【第 12 批补遗 / §3.7.8 ⑤ 仓库侧排查】D8 恢复输入②「人工消费者排查」的仓库半边完成**：仓库内全部 `.py` / `.sh` / `.yml` / `.yaml` 对 `access.log` / `combined` 的引用扫描 **0 命中**（排除 `docs/plans/` 自身）→ **仓库内无依赖旧日志路径/格式的脚本**。⚠️ 生产机侧 ①–④（cron / `tail -f` 常驻 / awk 列号 / logrotate 双份规则）仍需人工在两台执行，D8 第 2 项**不能**仅凭本条勾销。来源：§3.7.8 ⑤ 原命令在本仓库执行 | 仓库根目录 `grep -rn --include='*.py' --include='*.sh' --include='*.yml' --include='*.yaml' -E 'access\.log\|combined' . \| grep -v '^\./docs/plans/'`（23:14，HEAD `b25f1fe5`，0 行输出） |
| **F58** | **【第 12 批补遗二 / 仓库内考古 · 实现缺陷，只登记不夜间修改】CI 端口门禁自 2026-09-29 起必然失败**：`.github/workflows/server.yml`「端口绑定门禁」硬性 `grep '127.0.0.1:8642:8642' docker-compose.yml \|\| exit 1`（`5e264f0d` 引入，对应**单机部署契约**），而根目录 `docker-compose.yml` 的 ports 在 **`84cc0501`（2026-09-29，提交名「fix: 修改镜像地址」）定型为 `0.0.0.0:8642:8642`**（中途曾为腾讯云 SLB 改 `8642:8642`，被删注释含「2026-09-16 用户决议：公司公网已有 nginx」；同提交把命名卷改为宿主机目录——与现场 F44 完全一致）→ 门禁 grep 必无命中、该 CI 步骤必红。**根源 = 单机契约（nginx 与应用同机 + 仅回环）未随跨机部署现实（`.111/.112` → `.123:8642`）更新**。**对 D1 修复单的范围影响**：P0-b 不能只改 `client_ip()` 白名单——CI 门禁、compose 绑定、server-ops.md §7 三方必须一起对齐跨机现实（绑内网地址 + 白名单收口，或显式 `0.0.0.0` + 门禁同步改写），否则 CI 永红、或改回回环即切断入口链路 | 仓库 `.github/workflows/server.yml:98-101` × `docker-compose.yml:47-48` × `git show 84cc0501`（23:24，HEAD `b25f1fe5`） |

---

## 2. 取证清单与第 7 批回填（只读，实施前完成）

> 以下命令都**不改配置、不发写请求**。七批取证已并入 §1；**V = 取证项，A = 假设**，汇总见 §8。
> **第 5 批后 P0-a 的硬前置已解除**：V9（Collector 不采 nginx 日志）、V5 / D7（两台统一 `cdf-sa`）
> 均已关闭。**第 7 批：D0 由「阻塞」降为「口述已修、待验收」（F48），V12 关闭（F46），
> 路径 D 否决（F47）→ V9c / A11 / R4 不再需要取证**；D1 由 V10 坐实，仍卡在 **V11**。
> 新增 **V13**（`.env` 的数据目录实际值），非阻塞。**第 8 批：V13 已由 F49 关闭**，
> 连带新增 **V14**（`IIMS_CONTEXT_PATH` 的 `#` 歧义）与 **R8**（应用日志目录属主 / 写入证据）。
> **第 9 批：V14 已由截图关闭（F51）**，R7 口径反转、新增 R9。**第 10 批：F53 补上应用日志落盘实证**
> （目录内 `iims-server.log` 868 K），**R8 从「三选一」收窄为一条 `ls -l`**（仍缺属主与 `mtime`）。

### 2.1 V1–V8 汇总状态

| # | 命令 | 结果 | 状态 |
| --- | --- | --- | --- |
| V1 | `sudo openresty -T` | 全量配置仅 `nginx.conf` + `mime.types`，无 `conf.d/` include、无其它 `access_log` / `log_format`（F16/F22） | ✅ 关闭 |
| V2 | `ls -lh *.log`、`df -h .`、`logrotate --version`、`ls -l /etc/logrotate.d/` | 994 M / 560 K，97 G 根分区 83 G 可用；`logrotate 3.22.0` 支持 `maxsize`；无 nginx 轮转规则（F17–F19） | ✅ 关闭 |
| V3 | 两台 `ip addr show`（看 `.110`）+ 配置 `diff -u` | 主机有 VIP、备机无 VIP（F20/F29）→ **VIP 归属关闭**；**[第 11 批] F54/F55 二次独立取证，结论一致**；配置 `diff` 曾发现两处重大差异：F27 已由 F39 消除、**F28 由 F48 口述已修** | ✅ 关闭（VIP，已二次取证）/ ◐ F28 待 `diff -u` 验收 |
| V4 | 在 `.123` 上 `ss -lntp` 看 8642；`ps` 看 worker 用户；~~VIP 前四层 LB~~ | **第 5 批 `.123` 部分已完成**（F36/F37，转 V10 关闭）；worker 用户由 F39 关闭；**「VIP 前四层 LB」一问第 11 批判为错误问法，已改写为 V8「链路有无 SNAT」** | ◐ 部分（仅剩 V8 的 `ss` 抽样） |
| V5 | 两台 `sudo systemctl cat openresty.service`；`ps -o user=,group= -p <master/worker pid>`；`id cdf-sa` | **✅ 关闭（用户口述，F39）**：两台已统一切换为 `cdf-sa`，F27 的 `user` 差异消除，两台 `create 0644 cdf-sa cdf-sa` 一致。原始 pid 属主输出仍建议补取，但**不阻塞 P0-a** | ✅ 关闭 / D7、A3 同闭 |
| V6 | `tail -1 access.log`、`wc -l`、`awk` 统计首列 IP 分布 | **◐ 已完成 `head -1` + `lsblk -f`**：29 天 ≈ 34 MB/天、`/data` 已定位（F23/F24）；`tail -1` / 行数 / IP 分布仍缺 | ◐ 部分 |
| V7 | `sudo ss -lntp` + 服务单元清单 | ✅ **坐实 `otelcol-contrib`**（8888 / 13133，pid 1220775，service active），8088 空闲（F25/F26） | ✅ 关闭，A8 关闭 |
| V8 | 主备配置 `diff -u`；**链路是否做源地址转换（SNAT / full-NAT）**（原问法「VIP 前有无四层 LB」已判为错误问法） | **【第 11 批改判】F54/F55 把拓扑收敛到「单网卡、无 bond/VLAN/隧道、MTU 1500、VIP 为同网段 secondary」** → **本机侧不存在任何会改写 `$remote_addr` 的本地原因**；剩下只可能是外部设备的 SNAT。而**这个判据能在本机一条只读命令自证**（见下方 V8 专段），网络组书面确认降为**交叉验证**，不再是阻塞项。配置 `diff -u` 仍必须重跑一次作为新基线验收 | ◐ **拓扑已收敛，待 `ss` 对端分布 + `diff -u`** |

> **V8 判据修正（第 11 批，重要）**
> 原判据问的是「VIP 前面有没有四层 LB」，**这个问题本身就是错的**：`$remote_addr` 只在
> **做了源地址转换**（SNAT / full-NAT / 反向代理）时才会变成设备地址；**DR/DSR、纯三层路由、
> TUN 模式都保留源 IP**。也就是说，「有 LB」不等于「`$remote_addr` 失真」，而「没有 LB」也不等于
> 一定不失真（网关 SNAT 一样会改写）。真正要回答的是：**这条链路上有没有 SNAT**。
> 而这个问题**不需要网络组，本机就能答**——nginx 看到的 `$remote_addr` 就等于 443 连接在
> 内核里的对端地址：
>
> ```bash
> # ① 本机是不是 LVS director（F26 显示 ipvsadm 服务 active，需自证有没有规则）
> sudo ipvsadm -L -n
> # ② 当前 443/80 上 established 连接的对端 IP 集合 = $remote_addr 的真实取值集合
> #    注意取「最后一列」而不是固定第 4 列：带 / 不带 State 列时列位会变，$NF 两种布局都对
> sudo ss -Htn state established '( sport = :443 or sport = :80 )' \
>   | awk '{print $NF}' | sed 's/:[0-9]*$//' | sort | uniq -c | sort -rn | head -20
> # ③ 抽样一个对端，看回程是否经网关（有 SNAT 时回程会指向设备而非客户端网段）
> ip route get <②里取到的一个对端IP>
> ```
>
> **`-H` 的作用是去掉表头**，省掉 `tail -n +2`；若该版本 iproute2 不支持 `-H`，
> 把 `-Htn` 换成 `-tn` 并把整条改成 `| tail -n +2 | awk '{print $NF}'` 即可，**不要固定用 `$4`**
> （`ss` 在带状态过滤与不带时列数不同，`$4` 会取到 Local 地址，导致统计全变成自己）。
> **判读**：② 若出现**多个不同网段、形态多样**的客户端地址 → 无 SNAT，A4 成立；
> 若**几乎全部来自一两个固定地址**（网关地址或某个设备 IP），且连接数与其承载量成正比 →
> 该设备在做 SNAT，`$remote_addr` 必然是它，A4 不成立、D1 白名单要按「入口看到的对端」重算。
> **注意 ② 的样本是「当前时刻」**：低峰或未上线期连接数可能很少，**样本不足时应结论记为
> 「不足以下结论」而不是「无 SNAT」**——这一点与 R9 的判断同源，可用 §7.3 的 `access.log`
> 首列分布（V6）做长周期交叉验证。
>
> **本条只影响 A4 / `set_real_ip_from` 是否启用 / `limit_req_zone` 分桶口径，
> 不影响日志格式与轮转方案本身**；即便将来确认有 SNAT，`edge_json` 里同时保留
> `remote_addr` 与 `xff` 两个字段也足以事后还原（§3.7.2 已如此设计）。

### 2.2 取证 V9–V14（第 5 批关闭 V9 / V10；第 7 批关闭 V12、作废 V9c / A11；第 8 批关闭 V13；第 9 批关闭 V14）

> **V9 整体 ✅ 关闭**：V9a 的配置路径由 F40 坐实；V9b 的 `config.yaml` 已读（F34/F35），
> 结论是 **Collector 不采 nginx 日志，A10 证伪**。
> **【第 7 批改判】F47：Collector 属其它团队、项目组不可使用** →
> **V9c（读取权限）、A11（版本号 / HUP 行为）、R4（双节点上报）、R2 的 P2 分支
> 全部作废**，不是「完成」也不是「待取证」：**不要再跑这些命令**。
> §5.4 路径 D 否决，集中日志采集另归 D9。
> **【第 8 批】V13 由 F49 关闭**（`.env` 生效值已取到，应用日志宿主机落点确定）；
> **【第 9 批】V14 由 F51 关闭**（截图证实 `#` 前有空格 → 注释而非值，`IIMS_CONTEXT_PATH=/iims` 已核实）；
> 同图暴露出「`IIMS_COOKIE_SECURE=0` 是直连 HTTP 的硬需求」（F52）→ R7 结论反转、新增 R9。
> **【第 11 批】V8 判据修正**：F54/F55 把入口拓扑收敛为「单网卡 / 无 bond·VLAN·隧道 / MTU 1500 /
> VIP 同网段 secondary」，本机侧已无改写 `$remote_addr` 的原因；剩下只需回答**链路是否做 SNAT**，
> 而这个问题在本机一条 `ss` 就能答（见 §2.1 V8 专段），**网络组确认降为交叉验证**。
> **仍开放且真正影响结论的只剩 V11（容器内对端 IP → D1 白名单）、V6 剩余、V8 的 `ss` 抽样。**

| # | 命令（只读） | 判读方式 | 状态 / 影响的结论 |
| --- | --- | --- | --- |
| **V9a** | `systemctl cat otelcol-contrib.service`；`sudo cat /etc/otelcol-contrib/otelcol-contrib.conf`；`otelcol-contrib --version` | F40 已坐实 `--config=/etc/otelcol-contrib/config.yaml`；版本号决定 SIGHUP 行为。**EnvironmentFile 含凭据，不得贴原文**（R5） | ✅ **关闭（路径）**；**第 7 批：A11 / 版本号作废**（F47 后不再取） |
| **V9b** | `sudo cat /etc/otelcol-contrib/config.yaml` | `receivers` 无 nginx filelog、`include` 无 `*.log` 通配（F34）；`resource_detection` 已带 `host.name`（F35） | ✅ **关闭 → A10 证伪、R2 降级、P0-a / P1 解除阻塞** |
| ~~**V9c**~~ | ~~Collector 用户读取权限~~ | F34 证明不采 nginx 日志 + **F47 证明项目组无权使用该组件** | ❌ **第 7 批作废**：路径 D 否决，无需再验证；R1 收紧权限按自身需求判断即可 |
| **V10** | **在 `.123` 上**：`ip addr`、`sudo ss -lntp`、`sudo ps -ef`、`curl 127.0.0.1:8642/` | F36–F38：`0.0.0.0:8642` = docker-proxy，容器内单 worker uvicorn，**无本机回环反代** | ✅ **关闭 → A5 成立、D1 坐实** |
| **V11** | **在 `.123` 上**：`sudo docker ps --format '{{.Names}} {{.Ports}}'`；`sudo docker inspect <iims 容器> --format '{{json .NetworkSettings.Networks}}'`；对容器 netns 执行 `ss -tnp` 看 8642 已建立连接的对端；`curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8642/healthz`；应用侧只读抽样一次登录后的 `audit_log.ip` 与请求 XFF | 判定 docker-proxy 用户态转发后**应用实际看到的对端 IP**（入口 `.111/.112`？网桥网关 172.80.0.1？回环？），从而确定 D1 的**实际落盘值**与修复方案（§6 D1）。`curl /healthz` 用于确认 404 只是根路径无路由 | ◐ **仍开放（第 7 批未关闭）**：F43 的 `docker ps`、F44 的 compose、F45 的宿主机 `curl /healthz` **都看不到容器内 TCP 连接的对端 IP**，不能回答 A12；必须进容器 netns 看 `ss -tnp`，或抽样 `audit_log.ip`。A12、D1 白名单内容依赖此卡 |
| ~~**V12**~~ | ~~`.123` 上 80 端口 OpenResty 的用途~~ | **F46 用户口述「没有用」**；F43/F44 的容器与端口映射进一步确认 IIMS 链路上只有 `.123:8642` 一层，无本机反代 | ✅ **第 7 批关闭（口述 + 拓扑自洽）**；**连带 D1 方案 A 彻底不可行** |
| **V13** | **在 `.123` 上**：`grep -E '^IIMS_[A-Z_]+=' .env`（关注 `DATA_HOST_DIR` / `CONTEXT_PATH` 等键；**只输出变量名与路径结构，口令类键值脱敏**）；`ls -ld <数据目录>/logs/` | F44 的卷默认值与现场工作目录不一致，说明 `.env` 有覆盖；确认**应用文件日志在宿主机的真实落点**与轮转是否生效。同时确认 `IIMS_CONTEXT_PATH` 是否仍为 `/iims`（若为「空 = 不加前缀」，nginx 的 `location /iims` 与 `proxy_pass` 契约会失效） | ✅ **第 8 批关闭（F49/F50）**：`IIMS_DATA_HOST_DIR=/data/work/iims/data`、`IIMS_SECRET_HOST_DIR=/data/work/iims/secret`、`IIMS_VERSION=1.1.4`；**应用文件日志宿主机落点 = `/data/work/iims/data/logs/`**（`root:root 0755`，与容器内 `/var/lib/iims/logs/iims-server.log` 对应）。**契约结论：`.env` 确实覆盖了 compose 默认值**（不要照抄默认路径）；`CONTEXT_PATH` 的 `#` 歧义转 V14。**不影响 nginx 侧配置** |
| **V14** | **在 `.123` 上（二选一即可，均只读）**：① `sudo docker inspect iims-iims-1 --format '{{range .Config.Env}}{{println .}}{{end}}' \| grep IIMS_CONTEXT_PATH`；② `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8642/iims/` | **【规范依据】** Compose 规定「未加引号值的行内注释**必须以空格开头**」，官方示例 `VAR=VAL# not a comment` → 值为 `VAL# not a comment`（[env-file 语法](https://docs.docker.com/compose/environment-variables/env-file/)）。`#` 前若有空格 → 属注释、值就是 `/iims`；紧贴则 `#` 进值 → 前缀变 `/iims#` → 全站 404。⚠️ `/healthz` 不受前缀影响（F45），**不能用它排除本项** | ✅ **第 9 批关闭（F51）**：截图显示 `IIMS_CONTEXT_PATH=/iims` 与 `#` 之间**有空格** → 是注释，值 = `/iims`。**nginx 契约由「默认值推断」升级为「已核实」**：`proxy_pass` 不带 URI 转发 `/iims/...` 恰好对齐应用前缀。① ② 两条命令仍建议在实施前跑一次留痕（非阻塞）。**上一批的「值可能含 `#`」判断作废**，原因是纯文字粘贴吞掉了空格 |

**第 5 批新增的「不得互相代替」**：
① `curl 127.0.0.1:8642/` 返回 404 **不能**证明 8642 只绑回环——`ss` 明确显示 `0.0.0.0:8642`；
② `.123` 本机 80 端口的 nginx **不能**当作 IIMS 链路上的「本机反代」，upstream 写的是 8642；
③ 用户口述「两台 `user` 已统一」**不能**推断 F28 的 `/iims` server 归属也修好了（**第 5 批当时的判断**；
   F48 已单独口述 D0 解决，仍需 `--resolve` 与 `diff -u` 验收）；
④ `config.yaml` 里存在 `file_log/audit` **不能**等价于「有 filelog 就会采 nginx 日志」，它的 `include` 只有 audit.log；
⑤ 主机 `config.yaml` **不能**外推到备机与 `.123` 上的另两个 Collector 实例（R4，**第 7 批后已作废**）。
**第 7 批新增的「不得互相代替」**：
⑥ **「D0 已解决」是口述，不是验收输出**——不能据此把 R3 记为关闭，也不能省掉主备 `diff -u`；
⑦ `docker ps` / `docker-compose.yml` / 宿主机 `curl /healthz` **不能**代替 V11 的容器内 `ss -tnp`，
   它们都看不到应用真实 TCP 对端；容器内 healthcheck 走的是 `127.0.0.1`，与业务请求链路不同；
⑧ **8642 端口由 Docker 发布 ≠ 应用可被信任为回环对端**，F43/F44 恰恰证明是 `0.0.0.0` 全网卡发布；
   `client_ip()` 的回环信任前提依然不成立（D1）；
⑨ **「Collector 已装在机器上」不能推出「项目组可以使用它」**（F47）；路径 D 不因技术可行而恢复。

**【假设】**（未关闭前不得作为实施依据）：A2（5 QPS，**已被 F23 大幅下修，见 §4.3**）、
A4（链路无 SNAT，**F23 倾向成立；F54/F55 已排除本机侧原因；只剩 §2.1 V8 专段的 `ss` 抽样 + V6 分布交叉验证，不再等网络组**）、
A6（`conf.d/` 需 `mkdir -p`；8088 空闲已核实）、A9（L2 信号有样本，**当前不成立**）、
**A12（docker-proxy 把源 IP 改写为网桥网关，待 V11）**、**A13（F42 口径＝整套入口未上线，待确认）**。
**已关闭**：A1（系统盘）、A3（worker=nobody，**F39 证伪**）、A5（`.123` 无二次反代，**V10 证实成立**）、
A7（`/data`）、A8（otelcol-contrib）、A10（已在采 nginx 日志，**V9b 证伪**）。
**❌ 已作废（第 7 批 F47，不是关闭）**：A11（Collector 的 SIGHUP 行为）——外部组件不可使用，版本号与
HUP 讨论不再有任何决策价值；V9c、R4、R2 的 P2 分支同此。完整状态见 §8。

---
## 3. 日志配置方案

### 3.1 三个必须先讲清的语义

| 语义 | 说明 | 依据 |
| --- | --- | --- |
| 注释 ≠ 关闭 | 默认 `access_log logs/access.log combined;`；当前其它两个 server 的所有请求仍按 combined 写 `access.log`。**新方案必须同时把默认 `access.log` 纳入轮转**，否则容量大头没人管 | [ngx_http_log_module#access_log](https://nginx.org/en/docs/http/ngx_http_log_module.html#access_log) |
| `log_format` 只能在 `http{}` | 指令 `Context: http`。所以 `http{}` 至少加一行 include；但只是**新增一个命名格式**，不修改/删除任何既有指令，`access_log` 仍写在 location 内 | [ngx_http_log_module#log_format](https://nginx.org/en/docs/http/ngx_http_log_module.html#log_format) |
| `$msec` 是写日志时刻 | "time in seconds with a milliseconds resolution **at the time of the log write**"。现有 `X-Queue-Start` 用的是转发阶段的 `$msec`；若日志直接写 `$msec`，两者错位 | 同上，log_format 变量表 |

另外两个容易踩的坑：

- **`escape=json`（1.11.8 起）**会把 JSON 字符串不允许的字符转义（`"`→`\"`、`\`→`\\`、控制字符→`\n`/`\u00XX`）。
  但 `$upstream_response_time` / `$upstream_connect_time` / `$upstream_header_time` / `$upstream_status` /
  `$upstream_addr` 在**联系了多个上游或重试时是逗号分隔的多值**（内部重定向跨组时还有冒号），
  裸放成 JSON number 会直接破坏语法。依据：
  [ngx_http_upstream_module 变量](https://nginx.org/en/docs/http/ngx_http_upstream_module.html#variables)
  原文 "Times of several responses are separated by commas and colons like addresses in the `$upstream_addr` variable"。
  **本方案把这类字段一律存字符串**，由消费端解析。
- **`error_log ... json` 不要抄**：1.29.8 起提供但属商业订阅，开源 OpenResty 不带；
  `debug` 级别同样不可用（现场无 `--with-debug`）。依据：[ngx_core_module#error_log](https://nginx.org/en/docs/ngx_core_module.html#error_log)。

### 3.2 字段设计

`log_format iims_json escape=json`，一行一 JSON 对象。**数值型**只留确定单值的 4 个，其余全部字符串化。

| JSON 字段 | 变量 / 来源 | 类型 | 回答哪个运维问题 |
| --- | --- | --- | --- |
| `time` | `$time_iso8601` | string | 时间轴对齐、跨层排障 |
| `queue_start` | `set $iims_queue_start $msec;`（rewrite 阶段固化） | string | 请求进入入口的真实时刻；与发给上游的 `X-Queue-Start` 同源，可算排队耗时 |
| `route` | 字面量 `iims` | string | 万一将来共用文件，仍能区分业务 |
| `request_id` | `$request_id`（1.11.0 起，16 随机字节十六进制） | string | 单请求定位；见下方透传说明 |
| `host` / `scheme` | `$host` / `$scheme` | string | 命中哪个域名、是否 HTTPS |
| `method` / `uri` | `$request_method` / `$uri` | string | 哪个接口被调用；**`$uri` 不含查询串**（[变量定义](https://nginx.org/en/docs/http/ngx_http_core_module.html#var_uri)） |
| `status` | `$status` | number | 5xx 率、4xx 分布 |
| `bytes_sent` | `$bytes_sent` | number | 流量与异常大响应 |
| `request_time` | `$request_time` | number | 端到端耗时（秒，毫秒精度）：从读到首字节到写完日志 |
| `connection_requests` | `$connection_requests` | number | keepalive 复用情况 |
| `remote_addr` | `$remote_addr` | string | 直连对端。F23 首行 `10.191.2.241` 属客户端网段、非入口 `10.178.8.x` → **A4 倾向成立，VIP 前无 SNAT/L4 LB**，`limit_req_zone $binary_remote_addr` 按真实用户分桶；仍须 V6 抽样首列分布确认 |
| `xff` | `$http_x_forwarded_for` | string | 真实客户端 IP 链；注意 `$proxy_add_x_forwarded_for` 是**追加**，最左可伪造，取最右 |
| `upstream_addr` | `$upstream_addr` | string | 实际打到哪个后端；**含逗号 = 发生过重试** |
| `upstream_status` | `$upstream_status` | string | 上游返回码序列；无法选服务器时是 502 |
| `upstream_response_time` | `$upstream_response_time` | string | 上游耗时（秒，毫秒精度，重试时多值） |
| `upstream_connect_time` | `$upstream_connect_time` | string | 建连耗时；SSL 时含握手 |
| `upstream_header_time` | `$upstream_header_time` | string | 首字节耗时；`response - header` ≈ 后端吐 body 的时间 |

**耗时口径**：`request_time - upstream_response_time` ≈ nginx 侧开销 + 客户端收包时间，用来区分
「后端慢」与「客户端慢/网络慢」。由于 `upstream_response_time` 是字符串，该计算在消费端做。

**脱敏（硬红线）**：只记 `$request_method $uri`，**不记 `$request` / `$request_uri` / `$args`**。
`$uri` 按官方定义是规范化后的当前 URI、不含 arguments；含参数的是 `$request_uri`。
URL 查询串可能携带 token / 一次性凭据 / 会话标识，一旦落盘就违反
`docs/designs/2026-11-08-logging-design.md:142-150` 的「密码、密钥、令牌、cookie 绝不进日志」。
同理**不记任何请求头**（`Cookie` / `Authorization` / `X-CSRF-Token`）。`xff` 只含 IP 链，可接受。

**`X-Queue-Start` 的正确记法（重要）**：`$http_x_queue_start` 是**客户端原始请求头**，
`proxy_set_header` 只改变发给上游的头、不改变 `$http_*` 变量，且客户端可伪造该头 —— 不能记进日志。
本方案用 `set` 固化 nginx 自己生成的起点，并让上游头与日志共用同一个值。

**`request_id` 透传的边界**：本方案加 `proxy_set_header X-Request-ID $request_id;` 作为预留，
但应用侧 `logging_setup` 刻意不做 request-id 中间件（F10），所以**首期不承诺跨层串联**。
要真正串联需另立改动（改应用 + 测试），不在本规划范围。

### 3.3 可直接复制的配置（三个文件）

**① `/usr/local/openresty/nginx/conf/conf.d/iims-logging.conf`**（新建；只定义格式，不写 `access_log`）

```nginx
# IIMS 入口访问日志格式。由 nginx.conf 的 http{} 内 include 一次。
# escape=json 自 nginx 1.11.8 起提供；现场 nginx 核心 1.31.1 支持。
# 说明：upstream_* 在重试/多上游时是逗号或冒号分隔的多值，一律存字符串；
#       数值型只放确定单值的 4 个字段，避免破坏 JSON。
log_format iims_json escape=json
    '{'
        '"time":"$time_iso8601",'
        '"queue_start":"$iims_queue_start",'
        '"route":"iims",'
        '"request_id":"$request_id",'
        '"host":"$host",'
        '"scheme":"$scheme",'
        '"method":"$request_method",'
        '"uri":"$uri",'
        '"status":$status,'
        '"bytes_sent":$bytes_sent,'
        '"request_time":$request_time,'
        '"connection_requests":$connection_requests,'
        '"remote_addr":"$remote_addr",'
        '"xff":"$http_x_forwarded_for",'
        '"upstream_addr":"$upstream_addr",'
        '"upstream_status":"$upstream_status",'
        '"upstream_response_time":"$upstream_response_time",'
        '"upstream_connect_time":"$upstream_connect_time",'
        '"upstream_header_time":"$upstream_header_time"'
    '}';
```

**② `/usr/local/openresty/nginx/conf/conf.d/iims-location.conf`**（新建；由 `location /iims` 内 include）

```nginx
# 固化「请求进入入口」的时刻：$msec 在 log 阶段求值是写日志时刻，
# 直接用会与发给上游的 X-Queue-Start 错位（依据：ngx_http_log_module 变量表）。
set $iims_queue_start $msec;

# 默认不改既有的 X-Queue-Start 行：上游头仍取「转发时刻」的 $msec，
# 日志里的 queue_start 取「进入入口时刻」，两者相差毫秒级，口径各自成立。
# 可选：若要求两者严格同源，把 location 内既有那行替换为下行（格式不变，需后端验证解析）：
# proxy_set_header X-Queue-Start "t=${iims_queue_start}000";

# 预留：应用侧目前没有 request-id 中间件，首期不承诺跨层串联。
proxy_set_header X-Request-ID $request_id;

# 只覆盖本 location 的继承，其余 location / 其余两个 server 继续写默认 combined。
access_log /usr/local/openresty/nginx/logs/iims_access.log iims_json;

# 按业务拆错误日志。放在 location 而非 server：本 server 还承载生产的
# /、/adm、/wss/、/img 四个 location，server 级会误收它们的错误。
# 注意：SSL 握手、请求行解析等发生在 location 确定之前的错误仍会落到上级日志。
# 保持 warn：限流、上游摘除、超时都是 warn 及以上，info 只增加噪音；debug 不可用（无 --with-debug）。
error_log  /usr/local/openresty/nginx/logs/iims_error.log warn;
```

**③ `nginx.conf` 只加两行**（用 `diff` 能一眼看完的改动）

```nginx
http {
    include       mime.types;
    include       conf.d/iims-logging.conf;   # 新增：仅定义 log_format，不动任何既有指令
    ...

    server {
        listen 443 ssl;
        server_name possvc-offline.cdf-hn.com;
        ...
        location /iims {
            ...                              # 既有 proxy_* / limit_req / timeout 等指令原样保留
            include conf.d/iims-location.conf;   # 新增：放在既有 proxy_set_header 之后
        }
    }
}
```

> 默认方案**不改任何既有指令行**（② 里的 `X-Queue-Start` 替换是注释掉的可选项）。
> 若启用该可选项，才需要把原 `proxy_set_header X-Queue-Start "t=${msec}000";` 注释掉，
> 否则同名头重复、且两处时刻口径不一致。
> 另外 `openresty -t` 会验证 `set` 注册的变量：若报 `unknown "iims_queue_start" variable`，
> 先确认 `include conf.d/iims-location.conf;` 确实被解析到（nginx 变量在 http 块解析结束时统一注册，
> 与 include 的前后顺序无关）。
>
> **实施前必须先建目录**：`sudo mkdir -p /usr/local/openresty/nginx/conf/conf.d`（两台）。
> F16 的 `-T` 全量配置里没有任何 `conf.d` include，说明该目录当前不存在；直接加 include 会让
> `openresty -t` 报 "No such file or directory"。相对 include 以 `nginx.conf` 所在目录为基准——
> `-T` 把 `include mime.types;` 展开成 `/usr/local/openresty/nginx/conf/mime.types`（F22），
> 所以 `conf.d/...` 会落在 `.../nginx/conf/conf.d/`，上面的路径写法正确。

**④ 可选：`stub_status`（模块已编入，见 F3）**

```nginx
# 独立回环 server，绝不挂到任何公网 server_name 上。
# 若采集端必须远程拉取，把 listen 改为内网地址并保留 allow/deny 白名单。
server {
    listen 127.0.0.1:8088;
    location = /nginx_status {
        stub_status;
        access_log off;
        allow 127.0.0.1;
        # allow 10.178.8.0/24;   # 仅当确实需要远程采集时启用
        deny all;
    }
}
```

> `stub_status` 是**整机全局**指标，不区分 vhost，**不能**用来算 IIMS 的 QPS。
> **【已核实】8088 空闲**（F21，现场 `ss -lntp` 未见该端口），A6 的端口部分关闭；
> 但 `127.0.0.1:8888` 与 `*:13133` 已被 **`otelcol-contrib`** 占用（F25），选端口时不要误用。
> 入口机 `ufw.service` 为 active（F26），所以**坚持用 `127.0.0.1:8088` 回环监听**；
> 若将来改成内网地址远程拉取，还需同步放行防火墙，不能只加 `allow/deny`。
> 启用 ④ 时，`http{}` 需再加一行 `include conf.d/iims-status.conf;`——这是第 3 行改动，
> 所以 §0 结论 4 的「两行 include」只适用于不含 ④ 的默认方案。

### 3.4 变更范围红线：为什么不能动 `http{}` 的既有内容

> **【第 6 批 · 前提放宽，保留本节作历史口径】** 以下结论成立于「另外两个 server 已在跑生产」。
> F42（生产未上线、路径与格式可改）使该前提消失：**可以**在上线前改 `http{}` 的全局默认格式与路径，
> 推荐做法见 **§3.7**。若 F42 实为「仅 IIMS 未上线」，本节与 §3.3 仍是有效方案（§3.7.7 降级路径 B）。

- 三个 server 共用一个 `http{}`：80（生产+压测域名）、443 possvc（生产 4 个 location + `/iims`）、
  443 posstore（压测）。任何对 `http{}` 里 `access_log` / 默认格式的**修改或删除**，都会同时改变
  另外两个 server 的日志行为，且当前另有业务依赖 `access.log` 排障（F1/F4）。
- 正确姿势：**新增一个命名格式 `iims_json`**（不与内置 `combined` 重名、不带通配 include），
  再在**唯一一个 location** 里用 `access_log ... iims_json;` 覆盖继承。
  依据：[access_log 的 Context 含 `location`](https://nginx.org/en/docs/http/ngx_http_log_module.html#access_log)，
  且 "Requests are logged in the context of a location where processing ends"。
  边界：日志写在「处理结束的那个 location」；若将来给 `/iims` 加 `error_page` 等内部重定向，
  请求可能落到别的 location 而不再写 `iims_access.log`，届时需重新核对变更范围。
- `error_log` 同理放在 `location /iims`，而不是 `server`。依据：
  [error_log 的 Context 含 `location`](https://nginx.org/en/docs/ngx_core_module.html#error_log)。
- **不要用** `access_log off;` 去「关掉默认日志」：官方语义是 "cancels all `access_log` directives
  on the current level"，写在 `http{}` 会取消该层及所有继承它的 location 的日志——在本配置下等于全站无访问日志。
- **不要用**带变量的 `access_log` 路径（如 `access_log logs/$host.log`）：官方明确此类日志
  每次写入都开闭文件、worker 用户需有建文件权限、且不支持缓冲，这里没有收益。
  依据：[ngx_http_log_module#access_log](https://nginx.org/en/docs/http/ngx_http_log_module.html#access_log)。

### 3.5 `error_log` 级别结论

**【建议】保持 `warn`，只做按 location 拆文件，不调级别。**

- 现场级别 `warn` 已覆盖本规划要采的三类信号（限流触发、上游摘除、连接/读超时）。
- 升到 `info` / `notice` 会增加客户端提前断连一类噪音，且无 `--with-debug` 时 `debug` 不可用（F3）。
- `error_log ... json` 是商业订阅功能，不能用（§3.1）。
- **【已核实 / 本轮新增】** `error.log` 仅 560 K 且最后写入是 11-12 18:53，近 23 h 无新增（F17），
  说明 `warn` 级别现场噪音极低——**支持保持 warn**；但也意味着**现有文件里没有足够的限流 / 摘除样本**
  可供 §5.2 校准匹配正则，上线后需在新拆出的 `iims_error.log` 上重新采样（A9）。
- 拆到 `iims_error.log` 后，L2 才能按业务采信号，否则全混在全局 `error.log` 里。

### 3.6 不要做的事（配置侧）

| 不要 | 原因 |
| --- | --- |
| 改 `http{}` 里注释掉的 `log_format main` / `access_log` | 会波及另外两个 server；且它们是注释，动它没有收益 |
| `error_log ... json;` | 1.29.8 商业订阅功能，开源 OpenResty 不支持 |
| `error_log ... debug;` | 无 `--with-debug` |
| `log_by_lua*` 做结构化/脱敏 | 模块虽齐全（F3），但 `log_format escape=json` 已够用；引入 Lua 增加维护面，**最小改动优先** |
| `ngx_lua_upstream` 取 peer 状态 | 需要写并维护 Lua 代码，列为可选增强，不进首期 |
| 日志里写 `$request` / `$request_uri` / `$args` / 任何请求头 | 凭据红线（F10） |
| 把 `access_log` 写到带变量的路径 | 每写一次开闭文件、权限与缓冲限制（官方原文） |

---

### 3.7 【第 6 批新增 / 推荐】生产未上线前提下的日志基线

> **【建议，待 D8 拍板】** F42 允许改路径与格式后，不再需要「只在 `location /iims` 覆盖、
> 其余继续写 combined」的绕行。推荐**上线前一次性定基线**：**一套 JSON 格式 + 一份全量文件 +
> 一个数据盘目录 + 一份轮转规则**。本节自包含，可替代 §3.3 / §4.1 的对应片段；
> §3.3 保留作为「若必须兼容既有生产」的备选，不删除、不改写（纠错履历）。

#### 3.7.1 为什么改成「一套格式、一份文件」

| 取舍 | 推荐 | 理由 |
| --- | --- | --- |
| 格式套数 | **一套 `edge_json`**，全局默认 | 下游只需一套解析规则；§3.3 的双格式会让同一目录出现两种 schema |
| 文件份数 | **一份 `access.jsonl`** 记全量 | 共享入口 3 个 server + `/iims` 共用，`route` / `server` 字段区分；不双写、不重复计数、不留「全量视图缺 IIMS」的坑 |
| 默认格式 | **彻底替换 combined** | 上线前无历史消费者；F34 已证实现有 Collector 不读 nginx 日志。唯一残留风险是**人工 grep/awk 脚本或运维习惯**，上线前排查一次 |
| 文件后缀 | `.jsonl` | 明确结构化，避免被按 combined 写的旧脚本 / 通配 `*.log` 的采集规则误读 |
| 目录 | `/data/openresty/logs/` | 见 §3.7.2，改判 §4.3 |

#### 3.7.2 路径：`/data/openresty/logs/`（改判 §4.3「不迁」）

**【已核实】** `/data` = `/dev/sdb` 196 G / 186 G 可用（F24）。第 3 批结论「不迁」的三条理由里，
② 跨设备 `olddir` 需 `copytruncate`、③ 改绝对路径要动 `http{}` 撞红线，**都因 F42 失效**：
这里是**在新目录直接开新文件，不是搬移 994 M 存量**；日志与轮转归档同处 `/data` 一个文件系统，
不设 `olddir` 即可，完全没有 `copytruncate` 的丢日志窗口。①「容量不需要」仍成立，但只是不构成反对理由。

- 旧 `/usr/local/openresty/nginx/logs/access.log`（994 M，F23）**原地封存**：不搬、不删、不纳入新轮转规则，
  改名加时间戳后按需归档。切换 `access_log` 路径并经 `openresty -s reopen` 后它自然停止增长。
- 目录 `0755 cdf-sa:cdf-sa`、文件 `0644`：worker 可写，权限口径与现有日志一致。
  **【第 7 批】不再为 Collector 预留可读性**（F47：它属其它团队、项目组不可使用，V9c 已作废）；
  权限按「最小改动 + 字段脱敏」自行判断即可，若将来收紧到 `0640` 也无需再与采集端协调。
- 文件清单：`access.jsonl`（全量）、`error.log`（全局错误）、`iims_error.log`（IIMS 专属错误，location 级）。

#### 3.7.3 建议的日志格式（可直接复制）

**① `conf.d/edge-logging.conf`** —— 由 `http{}` include；`log_format` 按官方要求只能写在 `http{}`
（[ngx_http_log_module#log_format](https://nginx.org/en/docs/http/ngx_http_log_module.html#log_format)）。

```nginx
# 业务路由标签用 map 从 $uri 推导：不依赖可被伪造的 Host 头，也不必给每个 server 写字面量。
map $uri $edge_route {
    default   "other";
    /iims     "iims";
    ~^/iims/  "iims";
}

# 一行一 JSON 对象。escape=json 自 1.11.8 起提供，现场 nginx 核心 1.31.1 支持（F3）。
# 数值型只放确定单值的内置变量；$upstream_* 在重试/多上游时是逗号或冒号分隔的多值，一律存字符串。
# 硬红线：不记 $request / $request_uri / $args / 任何请求头（Cookie / Authorization / token）。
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

**字段说明（相对 §3.3 的变化）**：

| 字段 | 作用 / 变化 |
| --- | --- |
| `route` / `server` / `host` | **新增**：一套格式覆盖 3 个 server，靠 `route`（map 推导）区分 IIMS，靠 `server`（配置里的 `server_name`，不受伪造 Host 影响）+ `host`（客户端 Host）定位命中哪个 vhost |
| `xff` | 保留原文。D1（F36–F38）已坐实应用侧 `client_ip()` 跨机失效，**nginx 侧这份 XFF 原文是审计比对的唯一可靠依据**；不要顺手加 `realip`（见 §3.7.6） |
| `request_id` | 内置 `$request_id`（1.11.0 起，16 随机字节十六进制）；本方案同时透传给上游与回显客户端，见 ③。应用侧仍无 request-id 中间件（F10），**不承诺跨层串联** |
| `request_length` / `connection` / `connection_requests` | **新增**：请求体积、连接号与 keepalive 复用，配合 `100m` 的 `client_max_body_size` 排查大请求 |
| `queue_start` | 由自定义变量提供，**非 IIMS 请求为 `"-"`**；IIMS 请求在 location 内固化为入口时刻 |
| `uri` | 只记规范化 URI，**不含查询串**（[变量定义](https://nginx.org/en/docs/http/ngx_core_module.html#var_uri)）；这是脱敏红线的关键 |
| 耗时口径 | `request_time - upstream_response_time` ≈ nginx 侧开销 + 客户端收包；后者是字符串，在消费端算 |

**【估算】** 单行约 400–550 B（比 combined 的 200–300 B 大约翻倍）。按 F23 的整机 1.4–2.1 QPS
粗估约 **60–100 MB/天**，14 天 gzip 后百 MB 量级，186 G 数据盘无压力；V6 的 `wc -l` 后可精确化。

**② `nginx.conf` 的 `http{}` / main 改动**

```nginx
# main 上下文：只把路径从 logs/error.log 改为数据盘，级别保持 warn（§3.5）
error_log  /data/openresty/logs/error.log warn;

http {
    include       mime.types;
    include       conf.d/edge-logging.conf;                 # 新增：map + log_format

    # 新增：全局默认，替换「注释掉的 combined 默认」。三个 server 全部继承。
    access_log    /data/openresty/logs/access.jsonl edge_json;

    server {
        ...                                              # 80（生产+压测域名）
        set $iims_queue_start "-";                        # 三处 server 各加一行：给 log_format 的变量兜底
    }
    server {
        listen 443 ssl;                                  # 生产域名
        ...
        set $iims_queue_start "-";
        location /iims {
            include conf.d/edge-iims.conf;                # 新增：见 ③
        }
    }
    server {
        ...                                              # 压测域名（D0 修复后 /iims 应已移出）
        set $iims_queue_start "-";
    }
}
```

> **为什么每个 server 都要 `set` 兜底**：`log_format` 引用的自定义变量必须先注册，否则
> `openresty -t` 报 `unknown "iims_queue_start" variable`。`set` 合法上下文是 `server` / `location` / `if`
> （不是 `http{}`），所以在三个 server 各写一行是最直白可靠的做法。
> **三处全漏写**会在 `openresty -t` 报 `unknown "iims_queue_start" variable`；
> 只有个别 server 漏写时，变量在别处已有定义、全局可用，该 server 的请求里展开为 `-`，
> JSON 仍合法但失去排队口径。**不要**试图用 `map` 定义同名变量再在 location 里 `set` 覆盖——
> 该行为依赖变量标志实现，不值得在基线里赌。

**③ `conf.d/edge-iims.conf`** —— 由 `location /iims` include，放在既有 `proxy_set_header` 之后。

```nginx
# 固化「请求进入入口」的时刻：$msec 在 log 阶段求值是写日志时刻，直接写会错位（§3.1）。
set $iims_queue_start $msec;

# 与日志 queue_start 严格同源：替换原有的 proxy_set_header X-Queue-Start "t=${msec}000";
# 表达式形态不变（仍是「$msec 值 + 000」），只是取值时点提前到 rewrite 阶段，后端解析无需改动。
proxy_set_header X-Queue-Start "t=${iims_queue_start}000";
proxy_set_header X-Request-ID  $request_id;
add_header      X-Request-ID  $request_id always;   # 4xx/5xx 也回显，便于报障时拿 ID

# 单套格式：本 location 不写 access_log，继续继承全局 access.jsonl。
# 只按业务拆错误日志：SSL 握手 / 请求行解析等发生在 location 确定之前的错误仍落全局 error.log。
error_log /data/openresty/logs/iims_error.log warn;
```

> 注意 ③ 里的 `add_header` 若在 `server` 级还有其它 `add_header`，本 location 会**覆盖**该层继承
> （同家族指令不向下拼接）；上线前用 `openresty -T` 核对一次最终生效的头。
> `X-Request-ID` 是随机值、不含敏感信息，是否对外回显仍列为 D8 的一个勾选项。

#### 3.7.4 配套 logrotate（替代 §4.1 的路径）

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

- **不设 `olddir`**：归档与日志同目录同文件系统，§4.3 的跨设备问题不复存在。
- **去掉 `delaycompress`**：该行原本是为「采集端把旧文件读完再压缩」保留的；F34 证明
  Collector 不读 nginx 日志，无需延迟（保留也无害）。
- `create 0644 cdf-sa cdf-sa` 两台一致（F39）；`su root root` 避开非 root 属主目录的安全检查。
- **一次上线**：格式、路径、轮转同批配置，不再分 P0-a / P1 两个窗口（D8）。

#### 3.7.5 目录准备与验收（两台，顺序先备后主）

> **实施手册已单列**：[docs/dev/ngx-edge-json-rollout.md](../dev/ngx-edge-json-rollout.md)
> （按 2026-11-14 现场 `nginx.conf` 定制的逐行改动、`/iims` 归属核对项、消费者排查、
> 先备后主顺序、回滚与降级路径 B——窗口操作以手册为准，本节保留设计依据与验收判据）。

```bash
sudo install -d -o cdf-sa -g cdf-sa -m 0755 /data/openresty/logs
sudo mkdir -p /usr/local/openresty/nginx/conf/conf.d          # F16：当前无该目录
sudo cp /usr/local/openresty/nginx/conf/nginx.conf /data/nginx.conf.$(date +%Y%m%d%H%M).bak
sudo touch /data/openresty/logs/access.jsonl /data/openresty/logs/error.log \
           /data/openresty/logs/iims_error.log
sudo chown cdf-sa:cdf-sa /data/openresty/logs/*.log /data/openresty/logs/*.jsonl
sudo openresty -t                                            # 变量注册 / include 路径 / 语法
sudo logrotate -d /etc/logrotate.d/openresty-iims            # 干跑
sudo openresty -s reload                                     # 未上线可直接 reload；两台间隔 ≥24h

# 验收
sudo tail -1 /data/openresty/logs/access.jsonl | python3 -m json.tool      # 必须是合法 JSON
sudo grep -cE '\?|Cookie|Authorization|password|token' /data/openresty/logs/access.jsonl  # 期望 0
sudo ls -l /data/openresty/logs/                            # 属主 cdf-sa、权限 0644
sudo tail -3 /usr/local/openresty/nginx/logs/access.log     # 旧文件停止增长（原地封存）
sudo logrotate -f /etc/logrotate.d/openresty-iims && sudo tail -1 /data/openresty/logs/access.jsonl
```

**出口判据**：三类 server 的请求都能在 `access.jsonl` 找到；`route=iims` 行有非空 `queue_start`
且数值与上游收到的 `X-Queue-Start` 同源；其它行 `queue_start="-"`；JSON 解析全通过；
脱敏 grep 为 0（命中需人工复核，不得直接判 PASS）；轮转后新文件持续写入、属主正确。

#### 3.7.6 明确「不要顺手加」的四项

| 不要 | 原因 |
| --- | --- |
| `set_real_ip_from` + `real_ip_header`（realip 已编译，F3） | **【第 11 批改判】判据已修正**：问题不是「有没有 LB」，而是**链路上有没有 SNAT**（DR/DSR、纯路由都保留源 IP）。F54/F55 已排除本机侧原因（单网卡、无 bond/VLAN/隧道），剩余判据用 §2.1 V8 专段的 `ss` 抽样即可，**不必等网络组**。一旦启用会改写 `$remote_addr`，**同时改变 `limit_req_zone $binary_remote_addr` 的分桶与 D1 白名单口径** → **仅在确认存在 SNAT 且 `$xff` 可信时才启用**；无 SNAT 时启用反而会把 `$remote_addr` 改坏 |
| `error_log ... json;` / `debug;` | 前者商业订阅、后者无 `--with-debug`（§3.1 / §3.5） |
| `log_by_lua*` 做结构化或脱敏 | `escape=json` + 字段白名单已够，引入 Lua 只增加维护面 |
| 恢复 `*.log` 后缀或保留一份 combined 副本 | 两份格式 / 双写会让采集端重复计数；确需兼容人工脚本时，用 §3.7.7 的降级路径，而不是双写 |

#### 3.7.7 降级路径 B（若 F42 实为「仅 IIMS 未上线」）

若另外两个 server **已在跑生产**，则全局 `access_log` 与 `error_log` 路径仍不可动，
回退到 §3.3 的做法：`http{}` 只 include `log_format`，在 `location /iims` 内用
`access_log <新路径> iims_json;` 覆盖继承，其余 server 继续写 combined；
`error_log` 也只拆 location 级。此时 §4.1 的轮转必须**同时纳管默认 `access.log`**（容量大头仍在），
且路径改判只对 IIMS 新文件生效。**该口径需用户确认后才能定稿**（D8 的第二个勾选项）。

#### 3.7.8 上线前必做：人工消费者排查（D8 第 2 项的唯一取证手段）

> **【建议】** §3.7.1 与 §6 D8 都把「排查依赖 combined 的人工脚本」列为拍板前置，但原文只给了要求、
> 没给动作。本节补上可执行、**全部只读**的排查步骤：两台各跑一次，输出留痕即可。
> **不替代 V8 / V11 等现场取证，也不改任何配置**。

```bash
# ① 定时任务 / 自建脚本里是否引用入口日志路径
sudo grep -rlE 'access\.log|nginx/logs|openresty' /etc/cron* /etc/systemd/system \
     /usr/local/bin /usr/local/sbin /opt 2>/dev/null

# ② 是否有跟随日志的常驻进程（tail -f / 分析器 / 采集 agent）
ps -eo pid,user,args | grep -E 'tail .*-f|goaccess|awstats|filebeat|fluent|vector' | grep -v grep

# ③ 是否有按列号解析 combined 的脚本（awk $7 / $9 一类硬编码）
sudo grep -rnE 'awk[^|]*\$[0-9]' /usr/local/bin /usr/local/sbin /etc/cron* 2>/dev/null

# ④ logrotate 是否已有另一份规则管着旧的 logs/*.log（会产生双份归档）
sudo grep -rn 'openresty\|nginx' /etc/logrotate.d/ /etc/logrotate.conf 2>/dev/null

# ⑤ 仓库侧：采集 / 分析 / 看板脚本对日志路径与格式的引用
grep -rn --include='*.py' --include='*.sh' --include='*.yml' --include='*.yaml' \
     -E 'access\.log|combined' . | grep -v '^./docs/plans/' | head -20
```

**判读规则（按命中类型定处理，不要合并成一句「无影响」）**：

| 命中 | 含义 | 处理 |
| --- | --- | --- |
| ① / ⑤ | 有脚本按旧路径或 combined 解析 | 上线前改为读 `access.jsonl`（`jq` 取字段），或书面确认该脚本停用并登记责任人 |
| ② 有 `tail -f` 类常驻进程 | 切换后它仍跟着**旧 inode**，旧文件封存后不再增长 → 输出静默停滞 | 最容易造成「切完没流量」的误判，**必须先停掉再切换**，不能等它自行发现 |
| ③ | 硬编码列号解析 | 列号在 JSON 下无意义，等价于脚本失效，同 ① 处理 |
| ④ | 旧 `logs/*.log` 已被另一份 logrotate 管 | 与 §3.7.4 并存会双份归档，合并为一份，旧文件只做一次性封存 |
| 全部无命中 | 无人工消费者 | 记录「无人工消费者」结论 + 保留本次命令输出，D8 第 2 项可勾 |

> **口径提醒**：F34 已证明**机器采集器**不读 nginx 日志（A10 证伪），但**不能**据此推出「无消费者」——
> 人工脚本与运维手册不在采集器配置里，只能靠本节排查。反之，本节全部无命中也不等于 §3.4 的红线可以放宽：
> 若 A13 最终判定为「仅 IIMS 未上线」，仍走 §3.7.7 降级路径。

---

## 4. 轮转与容量

### 4.1 `/etc/logrotate.d/openresty-iims`（新建，两台一致）

> **【第 6 批】** 本节是「保持既有路径」的口径。若采纳 D8 的 **§3.7 推荐基线**（日志根目录
> 改到 `/data/openresty/logs/`），请**整块替换**为 §3.7.4 的版本：路径、文件清单与
> `delaycompress` 都不同，且格式与轮转合并为一次上线，不再分 P0-a / P1。

```
/usr/local/openresty/nginx/logs/access.log
/usr/local/openresty/nginx/logs/error.log
/usr/local/openresty/nginx/logs/iims_access.log
/usr/local/openresty/nginx/logs/iims_error.log {
    daily
    rotate 14
    maxage 14
    maxsize 1G
    missingok
    notifempty
    compress
    delaycompress
    sharedscripts
    create 0644 cdf-sa cdf-sa
    su root root
    postrotate
        /usr/local/openresty/bin/openresty -s reopen >/dev/null 2>&1 || \
        /bin/kill -USR1 "$(cat /usr/local/openresty/nginx/logs/nginx.pid 2>/dev/null)" 2>/dev/null || true
    endscript
}
```

要点与依据：

- **必须包含默认 `access.log` / `error.log`**：其它两个 server 的全部业务流量仍写在这里，
  才是容量大头（§0 结论 1）。将来新增日志文件要同步登记进本清单。
- **【风险 R1】默认 combined 格式会记录 `"$request"`，即含查询串的完整请求行**。
  现有 994 M `access.log` 里，**P1 之前的 `/iims` 请求同样带 URL 查询串**，
  满足不了 `docs/designs/2026-11-08-logging-design.md:142-150` 的脱敏红线。
  P1 生效后 `location /iims` 内的 `access_log` 会覆盖继承，`/iims` 请求**不再写入 combined**，
  新链路才真正脱敏。但启用 14 天保留后，**历史含查询串日志会被留两周**：
  建议抽样确认 `/iims` 查询串是否携带凭据；若携带，给默认 `access.log` 单独拆一个
  logrotate 块、缩短 `rotate`（例如 7 天）并收紧权限。
  ✅ **第 5 批解除第 4 批的约束**：F34 证明 Collector 不读 `logs/*.log`，
  所以收紧权限**不会再切断任何现有采集**；V9c 降为 P2 可选。仍建议先抽样确认是否真有凭据，
  再决定是缩短保留还是改权限——理由变成「最小改动」，不再是采集端耦合。
- **【风险 R2 / 第 5 批降级，不再是 P0-a / P1 前置】入口机 `otelcol-contrib` 与本次改造已解耦**。
  F34/F35：`receivers` 只有 `journald`、`file_log/audit`（只读 audit.log）与 `host_metrics`，
  **没有 nginx 日志 filelog、`include` 无 `*.log` 通配** →
  ① 轮转改 inode 不影响它；② P1 的 JSON 新文件不会被自动纳入、不存在 combined 解析错位；
  ③ R1 收紧权限不冲突。**剩余耦合只在 P2 路径 D 真正新增 filelog 时才出现**：
  届时要对齐 `file_storage` offset / `start_at`、为 nginx 日志单独开 pipeline 与 stream
  （现有 `logs` pipeline 是 audit 专用、`logs/os_warn` 是 journald 分流，勿混写），
  并遵守 F33 的 HUP reload 口径（改配置单独排低峰窗口、勿用 `systemctl reload` 顺带触发）。
  **【第 7 批 F47 更正 · 夜批 1 留痕】P2 路径 D 已否决、R2 的 P2 分支作废，本段不再有适用场景（§8 R2）。**
- **这份配置可以在 P0-a 就整份上线**：清单里 `iims_*.log` 此时还不存在，`missingok` 会跳过，
  等 P1 生成文件后自动纳管，**不需要二次改 logrotate**。
  **第 5 批后前提已从「V5 + V9a/b/c 全通过」收缩为：D0 已排期/修复 + 两台 `create 0644 cdf-sa cdf-sa`
  口径一致（F39）+ 首次轮转在低峰并做属主验收**。V9 不再是硬前置。
- **`maxsize 1G` 而不是 `size 1G`**：`size` 会覆盖 `daily` 的时间条件；`maxsize` 与 `daily` 合用
  是**两者任一满足即轮转**。现场 `logrotate 3.22.0`（F19）≥ 3.8.1，支持该指令。
  实测日增约 34 MB/天（F23），所以实际由 `daily` 主导，`maxsize` 只是流量突增时的兜底。
- **`create 0644 cdf-sa cdf-sa`（不要写 `create 0640 nobody adm`）**：取值来自现场实测
  （F17：`-rw-r--r-- 1 cdf-sa cdf-sa`），不改变现状权限。原稿的 `nobody adm` 依据 A3 假设，
  但现场属主并非 `nobody`——若 master 以 `cdf-sa` 运行，`0640 nobody:adm` 的新文件 master 都打不开，
  日志会**静默丢失**。用显式三参数而非裸 `create`：logrotate 语法行只列
  `create mode owner group, create owner group`，正文虽写 "Any of the log file attributes may be omitted"，
  但裸写法不在语法表里，不必在生产配置上赌解析行为。
  ✅ **第 5 批关闭 F27 的分叉**：用户口述两台已统一为 `cdf-sa`（F39）→ 两台可用**同一份**
  logrotate 配置，`create 0644 cdf-sa cdf-sa` 一致。建议上线前顺手补一条
  `ps -o user=,group= -p <worker pid>` 原始输出作为实施留痕（非阻塞）。
- **首次启用轮转会一次性归档 994 M 存量**：这是约 29 天累积（F23）。`delaycompress` 会让
  `access.log.1` 在下一轮之前保持未压缩，短时间内目录里可能同时有 ~1 G 旧文件 + 新文件。
  选**业务低峰**执行，先 `logrotate -d` 干跑，再 `logrotate -f`；83 G 可用空间足够。
- **`sharedscripts`**：4 个文件一次轮转只发一次 USR1，避免 master 被连续重开。
- **`su root root`**：日志目录与文件属主是 `cdf-sa`（F17），显式声明轮转身份可避开 logrotate 对
  「非 root 拥有目录」的安全检查；两台保持一致。
- **`openresty -s reopen`** 等价于对 master 发 USR1（官方控制文档信号表）；
  读的默认 pid 路径是 `logs/nginx.pid`（§0 结论 2 / [pid 默认](https://nginx.org/en/docs/ngx_core_module.html#pid)）。
  保留 `kill -USR1` 作为兜底。
- `delaycompress` 让刚轮转的文件保留一个轮转周期再压缩，便于排障直接 `grep`（现有 Collector
  不读 nginx 日志，F34，所以这一条不再是「给采集端留时间」）；`notifempty` 避免备机空文件空转（§7.2）。
### 4.2 验证步骤

```bash
sudo logrotate -d /etc/logrotate.d/openresty-iims          # 干跑：只看计划，不执行 postrotate
sudo logrotate -f /etc/logrotate.d/openresty-iims          # 强制跑一次
sudo ls -l /usr/local/openresty/nginx/logs/*.log*
curl -sk -o /dev/null https://possvc-offline.cdf-hn.com/iims/
sudo tail -1 /usr/local/openresty/nginx/logs/iims_access.log | python3 -m json.tool   # 必须是合法 JSON
sudo tail -3 /usr/local/openresty/nginx/logs/access.log                              # 仍是 combined 格式
sudo grep -nEi 'password|token|cookie|authorization' /usr/local/openresty/nginx/logs/iims_access.log | head
```

最后一条是脱敏验收，**期望无输出**。

轮转属主专项验收（对应 V5 / §4.1 的 `create 0644 cdf-sa cdf-sa`，**P0-a 阶段就要做**）：

```bash
sudo ls -l /usr/local/openresty/nginx/logs/access.log*     # 新文件属主应与轮转前一致，或为 worker 用户
sudo tail -3 /usr/local/openresty/nginx/logs/access.log     # 轮转后仍有新行写入；无写入即属主/权限配错
sudo ls -lh /usr/local/openresty/nginx/logs/access.log.1    # 994 M 存量应已归档（delaycompress 下暂未压缩）
```

~~采集端可读性验证（对应 F32 / V9c）~~ —— **❌ 第 7 批整段作废（F47），保留仅为履历**：
`otelcol-contrib` 属其它团队、项目组不可使用，**§5.4 路径 D 已被否决**，V9c 与 A11 一并作废。
因此**没有任何采集端需要读这些日志**，以下命令**不要再执行、也不要据此放宽文件权限**
（原先「P2 新增 `filelog` 时再测」的触发条件已不存在，F47 之后不会再出现该场景）。

```bash
# 【已作废，勿执行】以下三条仅为记录当时的验证思路
sudo namei -l /usr/local/openresty/nginx/logs/access.log      # logs/ 要 o+x，文件要 o+r
sudo -u otelcol-contrib head -1 /usr/local/openresty/nginx/logs/iims_access.log  # P2 时须能读出一行
systemctl is-active otelcol-contrib                          # 备机是否真的在跑（F30 只证明单元存在）
```

> **【作废说明】** 若将来确有集中日志需求，按 **D9** 走外部团队立项，不要在本次改造里预留权限。
> 届时权限口径重新评估，**不要复用本段的历史结论**（尤其不要因为「可能有人要读」而保留 `0644` 以外的放宽）。

### 4.3 容量与水位建议

**【已核实 / 第 3 批实测，并更正第 2 批结论】** `head -1 access.log` 的首行时间是
`15/Oct/2026:18:29:26 +0800`，到 11-13 18:00 约 **29 天**，文件 994 M（F23）→
**日均增长约 34 MB**。按 combined 单行 200–300 B 粗估约 350–500 万行，
折合 **整机（3 个 server 合计）约 1.4–2.1 QPS**。根分区 83 G 可用 / 11%（F18），
按此速率即使完全不轮转，一年也只增加约 12 G。

> **因此第 2 批「994 M 是最紧急的容量风险」这一判断不成立，此处更正。**
> 994 M 是**近一个月累积**，不是日增。真实问题是：① 单文件近 1 G 让 `grep` / `awk` 处理慢；
> ② 无轮转就没有保留策略，历史含查询串日志无限留存（R1）；
> ③ ~~已有 otelcol-contrib，轮转契约缺失会带来采集重复/断读（R2）~~
> **【第 5 批更正】F34 证明 Collector 不读 nginx 日志，此项不成立，R2 已降级。**
> P0-a 仍建议做，但**理由是数据治理与可管理性，不是磁盘容量**；
> **第 5 批后 V9 / V5 已关闭，优先级只排在 D0 之后**。
>
> 口径边界：首行时间不一定等于文件创建时间（此前可能有手工清空或迁移），
> 且 1.4–2.1 QPS 是按行长的粗估。**V6 补 `tail -1` + `wc -l`** 后可精确化，但不影响上面量级结论。

**【A2 修正】** 原假设「IIMS 5 QPS / 单行 500 B → 216 MB/天」把**整个入口**的量级都高估了一个数量级以上；
IIMS 只是其中一个 location，实际更低。**新增的 `iims_access.log` 单行按 500 B 估算也只有几 MB/天**，
容量预算不再需要按 GB 计。

| 项 | 建议 | 说明 |
| --- | --- | --- |
| 保留 | 14 天（`rotate 14` + `maxage 14`） | 按 34 MB/天、gzip 5:1~10:1 估算，14 份压缩件合计约 **50–100 MB**；83 G 根分区毫无压力。若排障需要，放宽到 30/60 天也仍在同一文件系统内，无需跨盘 |
| 单文件上限 | `maxsize 1G` | 防御性保留。实测 34 MB/天，`daily` 会主导，`maxsize` 基本不会触发；首次上线时会因 994 M 存量触发一次 |
| 水位告警 | 日志目录总量 > 20 G 或根分区使用率 > 80% | 防御性；当前 11%，按实测速率长期不会触发。**看整个 logs 目录**，不是只看 `iims_access.log` |
| 目录位置 | **【第 6 批改判】推荐新日志根目录 `/data/openresty/logs/`**，旧文件原地封存、不搬不删 | 第 3 批判「不迁」的三条理由：① 容量不需要（仍成立，但不构成反对）；② `olddir` 跨设备需 `copytruncate`、③ 改绝对路径要动 `http{}` 撞 §3.4 红线 —— **②③ 都因 F42（生产未上线、路径可改）失效**。现在是「在新目录直接开新文件」而非「搬移 994 M 存量」，日志与归档同处 `/data` 一个文件系统、不设 `olddir` 即可。**完整配置见 §3.7.2 / §3.7.4；本行保留第 3 批原判作为纠错履历** |
| 与 IIMS 应用日志隔离 | **【第 8 批 F49/F50 落定】** 应用侧是**双写**：① `IIMS_LOG_FILE=/var/lib/iims/logs/iims-server.log`，走应用内 `RotatingFileHandler`（10 MB × 5），宿主机真实路径 **`/data/work/iims/data/logs/`**（`.env` 的 `IIMS_DATA_HOST_DIR=/data/work/iims/data`，已覆盖 compose 默认值）；② stderr 由 Docker `json-file` 驱动管（`100m` × `3`，约 300 MB 上限）。应用日志目录实测 **`root:root` / 0755**、**内含 `iims-server.log` 868 K（F53，落盘已证实）**，与入口机的 `cdf-sa` 口径不同机、不同类型，**不要统一、不要合并轮转** | `docs/designs/2026-11-08-logging-design.md:87-90`、`:105-107`、F44/F45/F49/F50/F53；**nginx 侧 logrotate 只管入口机文件**；`.123` 侧轮转由应用自身负责，入口机配置对它没有任何作用；**排障读日志前先看该文件的 `mtime`，陈旧即说明要改看 `docker logs`（R8）** |

---
## 5. 监控三层与接入 IIMS 的成本

### 5.1 L1 —— 访问日志能算出的指标

| 指标 | 口径 | 依赖字段 |
| --- | --- | --- |
| QPS | 单位时间行数（按 `time` 分桶） | `time` |
| 5xx 率 | `status >= 500` 占比 | `status` |
| P95 / P99 端到端耗时 | `request_time` 分位数 | `request_time` |
| 上游耗时 / 首字节耗时 | 字符串取**最后一个**有效值（重试时多值） | `upstream_response_time` / `upstream_header_time` |
| 重试率 | `upstream_addr` 含逗号的行占比 | `upstream_addr` |
| 上游失败 | `upstream_status` 含 502/503/504 | `upstream_status` |
| nginx 侧开销 | `request_time - upstream_response_time` | 两者 |
| 建连问题 | `upstream_connect_time` 偏高 / 无有效值 | `upstream_connect_time` |
| keepalive 复用 | `connection_requests` 分布 | `connection_requests` |

> 字段是「可算」不是「已算」：本规划不含采集端实现，见 §5.4。
>
> ⚠️ **【第 9 批 · 口径限定，必读】以上全部指标的隐含前提是「所有 IIMS 流量都经入口」——这个前提
> 现在不成立**。F52 证明现场把「HTTP 直连 `:8642`」当作硬需求（`.env` 注释「直连 HTTP 必须」），
> 直连流量不经过 `.111`/`.112`，**不会出现在 `access.jsonl` 里**。因此：
> - 上线后若仍有直连访问，表中 QPS / 5xx 率 / P95 **只是「经入口那一部分」的口径**，
>   不能拿它当全站指标，更不能据此判断「服务很闲」或「错误率很低」——见 **R9**。
> - 判定直连是否在用：**V11** 取容器内 `ss -tnp`，对端若出现 `.111`/`.112` 之外的地址即为直连。
> - 若将来把入口收敛为唯一通路（HTTPS-only + 关闭 8642 明文面），本限定自动失效，届时再改口径。

### 5.2 L2 —— error_log 能采的信号

| 信号 | 对应配置 | 说明 |
| --- | --- | --- |
| 限流触发 | `limit_req zone=req_all burst=500 nodelay`（`rate=200r/s`，F7） | 触发时写 warn；拆到 `iims_error.log` 后可单独计数 |
| 上游摘除 | `max_fails=3 fail_timeout=30s` | 摘除/恢复相关 warn |
| 上游超时 / 建连失败 | `proxy_connect_timeout 5s`、`proxy_read_timeout 120s`、`proxy_next_upstream` | 与 L1 的 5xx 相互印证 |
| 客户端提前断连 | `499` 类记录 | 保持 warn 时不会大量灌入 info 噪音 |

**【建议 + 待验证】** 上述是 nginx 常见日志模式，**实际文案必须先在现场 `iims_error.log` 抽样确认**再定匹配正则，
不要把本文的模式串直接当既成事实。
**【已核实 / 本轮新增】** 现有全局 `error.log` 近 23 h 无新增（F17），说明 `warn` 级下
限流 / 摘除 / 超时**没有可用历史样本**；上线后需在拆出的 `iims_error.log` 上重新采样一次再写正则（A9）。

### 5.3 L3 —— stub_status / lua_upstream / agent

| 路径 | 现状 | 成本 | 局限 |
| --- | --- | --- | --- |
| `stub_status` | 模块已编入（F3），配置里未启用 | **S**：加 §3.3 ④ 的回环 server | 整机全局，不区分 vhost；可得 Active / accepts / handled / requests / Reading / Writing / Waiting；`accepts - handled` 看丢弃 |
| `ngx_lua_upstream` | 已编入（F3） | **M**：要写并维护 Lua 代码 | 能取各 upstream peer 状态，比解析 error_log 可靠，但引入 Lua 维护面 |
| IIMS agent 上报 | `/api/agent/*` 通道 + `agent_scripts/` 随包分发 + `parse_metric_output` 只解析 16 个 OS 指标（`COLLECTION_COMMANDS` 是唯一权威） | **M~L**：需新增白名单脚本，且要等 v1.2 路线图 §3「自定义检查项」拍板 | 红线：脚本必须随 `agent_scripts/` 版本化分发，**绝不做服务器任意下发脚本** |
| ~~已有 `otelcol-contrib`~~ | **【第 7 批 F47 否决】** 它只用于监控机器信息、属其它团队、**项目组不可使用**。F25/F26/F30/F34/F35 的技术事实（active、不采 nginx 日志、出口为外部后端）仍成立，但**不构成可用资源** | ❌ **不可用**：不得改它的配置、不得新增 receiver / pipeline、不得借它的 exporter 上报 | 第 3–5 批围绕它建立的全部约束（V9c / A11 / R4 / R2 的 P2 分支 / F33 的 HUP 窗口）**一并作废**；集中日志需求转 D9 |

依据：`docs/dev/architecture.md` 模块清单（`routes_agent.py` / `agent_collect.py` / `agent_scripts/` /
`collector/ssh_collector.py`）；`docs/plans/2026-11-13-v1.2-roadmap-planning.md` §3 第 6 项。

**【已核实 / 第 3 批坐实，A8 关闭】** root 版 `ss -lntp` 显示 `127.0.0.1:8888` 与 `*:13133`
都属于 **`otelcol-contrib`（pid 1220775）**，`otelcol-contrib.service` 为 active（F25/F26）。
入口机上**已有 OpenTelemetry Collector**，采集基础设施是现成的，故 §5.4 新增路径 D。

**【第 5 批：不再需要「不要凭端口推断」】** `config.yaml` 已读（F34/F35）：
`127.0.0.1:8888` 是 Collector 自身遥测、`0.0.0.0:13133` 是 `health_check` extension，
**确实都不是业务日志接收端**；`receivers` 里没有 nginx 日志，exporter 通向外部 Loki 与
metrics/logs 后端（**不是 Doris，也不进 IIMS**）。此前 A10 的担心就此证伪。

**【第 4 批补充，仍成立】** F30 的备机单元说明这是**两台都装**的标准打包服务
（`/usr/lib/systemd/system/`，`EnvironmentFile` 注入 `$OTELCOL_OPTIONS`，`User=otelcol-contrib`），
不是临时调试进程。三点实施含义：
① 配置路径以 EnvironmentFile 为准（F31，第 5 批由 F40 坐实），不要凭打包默认值猜；
② 以非特权用户读取日志需要 `o+r` + 目录 `o+x`（F32）——**当前不需要，仅 P2 新增 filelog 时才适用**（V9c 降级）；
③ `ExecReload` 发 HUP 会重建 pipeline（F33），**Collector 侧配置变更要单独排窗口**，
不要与 nginx reload / logrotate 同一次操作。
`resource_detection` 已带 `host.name`；两台同时上报仍需动态 `node_role`（R4，§7.2）。
`.123` 上还有第三个 Collector 实例（F38），但它的采集范围未在本次取证内，不外推。

> **【第 7 批 · F47 对本节的最终改判】** 以上第 3–5 批分析**作为技术履历保留**，但结论已变：
> **Collector 属其它团队、项目组不可使用** → 本节「已有 Collector」这一行以及 §5.4 路径 D
> **全部否决**。① 不再取 `otelcol-contrib --version`（A11 作废）；② 不再验证
> `sudo -u otelcol-contrib` 读日志（V9c 作废）；③ 不再讨论 `node_role` / 双节点上报（R4 作废）；
> ④ 不再为它调整 logrotate 的 `delaycompress` 或权限（R2 的 P2 分支作废）。
> **L3 首期只剩 `stub_status`（回环 8088）**；需要集中日志时走 D9 另立提案，由对方团队评估。
### 5.4 三条接入 IIMS 的路径成本对比

| 路径 | 需要新增什么 | 估工 | 判定 |
| --- | --- | --- | --- |
| **A. 只做 nginx 侧**（日志 + 轮转 + stub_status） | 3 个配置文件 + 1 个 logrotate + 主备同步 | **S** | **推荐首期** |
| **B. nginx 日志 → 时序 → 主动告警** | 采集/解析链路、新 scope（迁移 + `timeseries.py` docstring）、`retention._TABLES` 登记、`DEFAULT_THRESHOLDS` 新增档位 + 项目级自定义、告警引擎新数据源、报告/页面 | **L** | **不建议**，见 §5.5 |
| **C. nginx 日志进 Doris → 复用已有日志页** | 外部日志管道（采集 Agent → Kafka → Doris Routine Load）+ 新表 + `log_query` SQL 白名单 + 快照口径 | **L，且大部分不在 IIMS 代码内** | 可作为中期提案，但属数据平台改造 |
| ~~**D. 对接已有 OTel Collector**（第 5 批曾下调为 S）~~ | ~~新增 `filelog` receiver + 独立 pipeline~~ | — | ❌ **第 7 批 F47 否决：组件属其它团队、项目组不可使用**。技术上可行 ≠ 组织上可用；不得改它的配置、不得借它的 exporter。**集中日志改归 D9（外部阻塞，暂不建卡）** |

关于 C 的重要澄清：IIMS **已有**日志监控页（`routes_logs.py`）、`log_error_snapshot`（0026，90 天保留）、
`DB_LOG_ERROR_*` 单源配置（F11），但那是**只读查询业务应用已写入 Doris 的 `dfr_db.log_record`**。
IIMS 从来不负责「把日志采集进仓」。把 nginx access log 送进 Doris 是数据管道的工作，
不能因为「IIMS 有日志页」就低估 C 的成本。

~~关于 D（第 5 批分析）：F25/F26 证明采集器已在入口机上运行，F34/F35 证明出口与处理器现成
（Loki otlp_http、外部后端 otlp_grpc、batch / memory_limiter / resource_detection / file_storage），
成本从 S~M 下调为 S；D 与 B/C 的区别是消费端为外部可观测平台，不改变 §5.5「首期不做 B」的结论。~~
~~第 5 批三点约束：① 勿复用 audit / journald pipeline；② 新增 filelog 要确认 file_storage offset；
③ 主备角色需动态 node_role（R4）。~~

> **【第 7 批 · 路径 D 否决，以上整段划为历史履历】** F47：Collector 属其它团队、项目组不可使用。
> 因此 **D 不可执行**，上述三点约束、V9c、A11、R4、R2 的 P2 分支**全部作废而非「待办」**。
> 这不是「成本变高」，而是**通道归属**。若将来确需集中日志，只有两条路：
> ① **D9**：向监控/数据平台团队正式提需求，由对方决定是否在其 Collector 上新增 nginx 日志接收；
> ② 另立自建采集方案（属数据平台改造，类比路径 C，成本 L）。
> 两者都**不在本次 nginx 日志改造范围**，也不改变 §5.5「首期采用 A、不做 B」的结论。
> 反向影响是正面的：既然没有外部采集端，**轮转、格式、权限完全自主**，
> §3.7 的「一套 JSON + 一份文件 + 一份轮转」正是最合适的自洽基线。
### 5.5 红线判定（必须明确回答）

**【建议】首期采用 A，不做 B。**

- `docs/plans/2026-11-13-v1.2-roadmap-planning.md` §4 把「自研 Prometheus/Zabbix 替代品」列为
  **不建议清单**，依据是 `iims/core/db_models.py:168` 已留对接位——**对接而非自研**。
  **【第 12 批补遗更正】对接位实际在 `iims/core/db_models.py:189-193`**（`prometheus_metrics` 字段 +
  注释「供后续监控/Prometheus 对接」）；`:168` 为写稿时的引用偏差（该文件在取证基线与本轮 HEAD 间零变更，
  168 行一直是 `log_record` 统计字段），结论不变、仅行号更正。
  B 的本质是自建「日志解析 → 指标时序 → 阈值告警」链路，正是被否决的形态。
- IIMS 的告警引擎只吃内存对象、不读 `item_result`（F13），新增一路 nginx 数据源要改
  `alert_engine` 入参、抑制语义与通知链路，改动面远超「配个日志」。
- 因此：**nginx 侧负责产出高质量、可解析、无凭据的数据；消费交给现有监控平台（若有），
  或作为独立提案在 v1.2 路线图单独拍板。**
- 零新链路的替代：把 IIMS 入口登记成一个 `http_target` 做存活与证书检查（已有能力，F13 之外）。
  注意 `/healthz`、`/readyz` 刻意留在根路径且不经 nginx 暴露
  （`docs/dev/server-ops.md:290`），**不要**去检 `https://.../iims/healthz`（会 404）。

- ~~【第 5 批】已有 otelcol-contrib 属外部现成组件，对接它属「对接而非自研」，路径 D 可行。~~
  **【第 7 批 F47 更正】该组件属其它团队、项目组不可使用 → 路径 D 否决。**
  红线判定不受影响：首期仍是 A（nginx 侧自洽日志），不新增 scope / 阈值 / `alert_engine`；
  **「对接而非自研」的技术原则仍在，但必须是对项目组有使用权的组件**。
  任何集中日志需求通过 D9 由对方团队评估，不与本次 nginx 改造捆绑。
### 5.6 阈值单一来源

**【建议】本次改造不新增任何 IIMS 告警阈值。**

- 若将来 B 被拍板，5xx 率 / 耗时阈值**只能**登记进 `dao/alert_rules.DEFAULT_THRESHOLDS`
  （`AGENTS.md` §4.4 第 4 条「每类阈值只有一个来源」，F13），不得在 nginx 配置、采集脚本或报告模板里另写一套。
- 现场配置里的 `rate=200r/s`、`burst=500`、`max_fails=3 fail_timeout=30s`、
  `proxy_connect_timeout 5s` / `proxy_read_timeout 120s` 是**入口的流量治理参数**，不是 IIMS 告警阈值，
  两者不要混为一谈，也不要把它们抄进 `DEFAULT_THRESHOLDS`。
- 新 scope 若落地，`metric_timeseries` 保留 90 天（`retention.py` `RETENTION_DAYS`），
  且新增追加型表必须登记 `retention._TABLES`（`docs/dev/architecture.md` 模块清单 retention 行），
  漏登记就是只增不减。

---

## 6. 决策点

### D0 备机 `/iims` 挂错域名 —— **VIP 漂移即故障，优先级最高**

**【已核实 / 第 3 批】** F28：主机的 `location /iims` 属于
`server_name possvc-offline.cdf-hn.com` 的 443 server；备机的 `location /iims`
属于 `server_name posstore-offline.cdf-hn.com` 的 443 server，
而备机 possvc 那个 server 里**没有** `/iims`。两台的 `upstream dfr_iims`
（`10.178.8.123:8642`）与 `proxy_pass` 写法完全一致，**错的只是 location 挂在哪个 server 块**。

**后果**：当前 VIP `.110` 在 `dfr-nginx1`（F20），缺陷一直没暴露。一旦 keepalived 把 VIP
漂到 `dfr-nginx2`，`https://possvc-offline.cdf-hn.com/iims/...` 会命中备机 possvc server 的
`location /` → `proxy_pass http://us_dfr_api`（生产业务 API，`.115–.122:19000`），
**而不是** `dfr_iims`。IIMS 直接不可用，且因为 `location /` 转发本身是成功的，
nginx 侧**未必产生 5xx**，靠状态码/进程存活监控很难发现——这正是它比日志问题更危险的地方。

| 方案 | 做法 | 评价 |
| --- | --- | --- |
| **A（推荐）** | 把备机 `/iims` 从 posstore server 移到 possvc server，与主机对齐；posstore 上是否保留一份由运维拍板 | 恢复主备对称，漂移后行为一致；只改 location 位置，不动 upstream / 请求头 / 超时 |
| B | 反过来把主机 `/iims` 也挪到 posstore | 与生产域名契约（F5 / `docs/dev/server-ops.md:269-272`）冲突，**不推荐** |
| C | 不修，赌 VIP 不漂移 | `keepalived.service` 为 active（F26），漂移随时可能发生；**不推荐** |

**改造前先跑一次，预计会坐实缺陷**（§7.1 第 2 步用的就是这条命令）：

```bash
curl -sk -o /dev/null -w '%{http_code}\n' \
  --resolve possvc-offline.cdf-hn.com:443:10.178.8.112 https://possvc-offline.cdf-hn.com/iims/
curl -sk --resolve possvc-offline.cdf-hn.com:443:10.178.8.112 \
  https://possvc-offline.cdf-hn.com/iims/ | head -c 200
```

**出口判据**：备机上该 URL 返回 IIMS 页面，且与主机
`--resolve ...:10.178.8.111` 的结果一致。**建议单独提单、走变更窗口**，
不要塞进本日志规划里顺手改；D0 未关闭前，P1 的两台同片段改造没有意义。

> ⚠️ **第 5 批特别提示（历史口径，保留履历）**：用户口述「111/112 的 openresty 已统一切换为
> `cdf-sa` 用户」（F39）解决的是 F27 的 `user` 指令差异，**没有提到 F28 的 `/iims` server 归属**。
> 当时不得把「配置改过了」读成「D0 已修」，D0 是唯一先于一切日志改造的硬前置。

**【第 7 批 · F48 状态更新】用户明确口述「D0 已解决」。**

| 项 | 新状态 |
| --- | --- |
| 卡状态 | **「口述已修、待现场验收」**——**不是**「✅ 已完成」。口述是责任方结论，不是原始验收输出（§0 ⑩、§2.2 ⑥） |
| 优先级 | 从「最高优先级阻塞」降为「**验收项**」：**不再阻塞 P0-a / P1 / D8 的拍板与准备**，但两台套用同一份改造片段前仍应完成验收 |
| 必补的两条验收 | ① 上面 §6 D0 的 `curl -sk --resolve ...:10.178.8.112 https://<生产域名>/iims/` 返回 IIMS 页面，且与 `--resolve ...:10.178.8.111` 一致；② 两台 `openresty -T` / `diff -u` 建立新基线（F28 消失、F27 已由 F39 消除） |
| 未随之关闭的 | **R3（主备配置漂移）**：验收前不算完全关闭；**D1（client_ip 跨机）**：与 D0 无关，仍开放 |
| 不能据此推断的 | 不能推断 V8 的网络拓扑结论、`F42` 的口径歧义、或任何日志格式已上线 |

> 保留履历：D0 从「第 3 批发现」→「第 5 批仍开放（F39 未涉及）」→「**第 7 批口述已修、待验收**」。
> 本规划没有执行任何 D0 修复动作，也不代为确认验收结果。

### D1 `client_ip()` 跨机失效 —— **第 5 批由「可能」升级为「已核实缺陷」**

**【已核实 / V10 关闭，A5 成立】** `deps.py:283-320` 只在 TCP 对端是 `127.0.0.1` / `::1`
（含 `::ffff:` 映射）时采信 XFF，否则退回 `request.client.host`；文档要求「nginx 与 uvicorn 同机、
uvicorn 只监听回环」（`docs/dev/server-ops.md:187-188`、`:287`）。
而 `upstream dfr_iims` 是跨机直连 `.123:8642`（F5），第 5 批 F36–F38 进一步坐实：
**`0.0.0.0:8642` 由 `docker-proxy` 监听，容器内是单 worker uvicorn，链路上没有本机回环反代**。
→ 回环信任前提**确定失效**，不再是待确认假设。

**后果（第 5 批细化）**：应用不会采信 XFF，直接退回 `request.client.host`。
docker-proxy 是**用户态 TCP 代理**，该值可能是入口 `.111/.112`，也可能是自定义网桥网关
`172.80.0.1`（F41，**A12 待 V11 实测**）。无论哪种，`audit_log.ip` / 会话 IP 都与 nginx
访问日志里的真实客户端 IP 分叉，伪造 XFF 的防护语义同样失效。
**这是审计正确性与安全问题，不是日志格式问题**；影响面是记录值，不影响可用性。

| 方案 | 做法 | 评价 |
| --- | --- | --- |
| ~~A（原推荐，第 5 批改判为不可直接实施）~~ | ~~在 `.123` 加本机反代转 `127.0.0.1:8642`~~ | **第 7 批 F46 彻底否决**：8642 已被 docker-proxy 全网卡发布（F36/F43）且容器编排明确写 `0.0.0.0:8642:8642`（F44）；用户口述 `.123` 本机 OpenResty「没有用」，**不存在可借用的本机反代**（V12 关闭）。此路不再评估 |
| **B（第 5 批改判为推荐）** | 给 `client_ip()` 引入可配「可信代理白名单」（`IIMS_TRUSTED_PROXIES` 含 `.111`/`.112` 与 V11 实测的网桥地址），逐条剥离最右可信条目 | **零基础设施改动**，适配现有 Docker 部署；但触碰安全边界，必须补测试（伪造 XFF / 多段 XFF / IPv4-mapped IPv6）并过安全评审 |
| C | 接受失真，只以 nginx access_log 为准 | 审计失真，**不推荐** |

**出口判据**：先完成 **V11**（容器内实际对端 IP），再从一次真实登录确认 `audit_log.ip`
等于客户端真实 IP、且与 `iims_access.log.xff` 最右条目一致；三个 XFF 负例全通过。
V11 命令见 §2.2。**D1 修复与本次 nginx 日志改造解耦，单独提单**；
优先级低于 D0，但高于 P1（否则 P1 产出的 XFF 字段在应用侧仍不可用）。


### D2 日志格式：JSON vs 分隔文本

**【建议】JSON**。理由：`escape=json` 现场可用；字段多且含可含空格/逗号的 `upstream_*` 与 `xff`，
分隔文本迟早要处理转义；下游解析稳。代价是单行更长、字符串字段需 cast。
**【待拍板】** 若现有日志消费链只吃空格分隔文本，改用分隔格式并重做转义方案。

### D3 是否接 IIMS 时序 / 主动告警

**【建议】首期不接**（§5.5）。**【待拍板】** 若坚持接入，按 §5.4 B 估工 L，
并同步满足 §5.6 的阈值与保留登记要求；建议作为 v1.2 路线图独立条目，不塞进本次日志改造。

### D4 `100m` 与 `24m` 口径统一

**【已核实】** 现场 `/iims` 是 `client_max_body_size 100m`，文档契约要求 24m
（`docs/dev/server-ops.md:189-191`、`:267`、`:285`），理由是刻意大于 `project_bundle.MAX_FILE_BYTES`（20 MB）。
100m 更宽松、不会造成合法包被 413 误拒，**不是故障**，但「刻意 24m」的注释失真。

**【建议】保持现场 100m**，把文档改写成「下限 24m，现场入口统一 100m」。
**【待拍板】** 若要收窄到 24m，须先确认 `/iims` 没有 >24 MB 的合法上传（配置包上限 20 MB，
但 multipart 有开销，24m 的余量本来就是为此留的）。

### D5 台账与现场不符的更正

**【已核实】** `docs/reference/production-inventory.md:15-16` 记入口为 "nginx, keepalived"，
`:28` 把 openresty 记在 `dfr-12`（文件服务），`:27` 把 `.123` 记为构建服务器；
与现场（入口即 OpenResty 1.31.1.1、`.123` 是 IIMS 后端）不一致。
该文件 `:9` 的维护约定是「节点增减 / 规格变更 / 用途变更时**先改本文件再动环境**」。

**【建议】** 单开一次文档更正：入口部署应用补 `OpenResty 1.31.1.1`，`.123` 用途补 `IIMS 服务`，
并注明 `dfr-12` 的 openresty 是**另一个实例**（文件服务），避免读成同一套。

### D6 轮转是否独立上线（第 3 批下调优先级）

**【已核实 + 结论更正】** `access.log` 994 M 且无轮转规则（F19），但 `head -1` 显示首行是
10-15，即 **29 天累积 ≈ 34 MB/天**（F23）。83 G 可用，**不是容量风险**；
轮转的价值在于单文件可管理性、保留策略（R1）与采集器配合（R2；第 5 批后 R2 已降级）。
因此 P0-a 从「紧急止血」改为「低风险的数据治理动作」。
**第 5 批后 V5 / V9 均已关闭，P0-a 只排在 D0 之后**（D0 是配置一致性前置，不是容量前置）。

| 方案 | 评价 |
| --- | --- |
| **A（推荐）** | **独立上线整份 logrotate**：`missingok` 让尚不存在的 `iims_*.log` 自动跳过，实际只轮转默认 `access.log` + `error.log`；不与 P1 格式改造捆绑，回滚时不会连带撤掉轮转 |
| B | 与 P1 一起上。变更面变大，回滚时容易把轮转一起撤掉；不推荐 |
| C | 暂不动。单文件继续增长、历史含查询串日志无限留存；可接受但不推荐 |

**P0-a 的前置（第 5 批大幅收缩，原 ① ② 已作废；⚠️ 本清单是第 5 批口径，夜批 1 留痕见下）**：
① **D0 已排期或修复**（唯一硬前置：备机 `/iims` 归属未修时，不应在同一窗口叠加变更）；
② 两台 `create 0644 cdf-sa cdf-sa` 口径已由 F39 确认一致，**补一条 `ps -o user=,group=` 原始输出作留痕**（非阻塞）；
③ 两台 `ls -l logs/*.log` 确认属主、`id cdf-sa` 确认账户存在；
④ 首次轮转选业务低峰、先 `logrotate -d` 干跑。
**V9（Collector 配置）与 V5（运行用户）均已关闭，不再是前置**；
V6 剩余项、V11/V12、D1 修复 **可以**排在 P0-a 之后。
**【第 7 批 F48/F46 更正 · 夜批 1 留痕】D0 已口述解决、降为验收项，不再是 P0-a 的「唯一硬前置」
（当前唯一硬前置是 V11 对 D1/P0-b，对 P0-a 仅余低峰窗口与属主留痕）；V12 已由 F46 关闭、不再是待办。本清单保留第 5 批原文不改。**

**出口判据**：首次 `logrotate -f` 后 994 M 文件被归档、新 `access.log` 持续写入、
`ls -l` 属主正确（§4.2）、其它 server 日志行为无变化。
**不再需要「采集端无重复/断读」这一项**——F34 已证实现有 Collector 不读 nginx 日志；
仅当 P2 新增 filelog 后才重新纳入。**【第 7 批 F47 更正 · 夜批 1 留痕】P2 的 filelog 分支已随路径 D 否决而作废，
「重新纳入」不再有任何触发条件（§8 R2）；本句保留第 5 批原文不改。**

### D7 主备 `user` 指令不一致 —— **✅ 第 5 批已关闭（决策已落地）**

**【已核实】** F27 曾记录主机 `#user  nobody;`（注释）、备机 `user cdf-sa;`（生效）。
**第 5 批用户口述两台 OpenResty 已统一切换为 `cdf-sa`（F39）** →
决策 A 已执行，两张卡 V5 / D7 关闭、A3（worker = nobody）彻底证伪，
`create 0644 cdf-sa cdf-sa` 两台使用同一份配置即可。

> 保留履历：本卡从「待拍板（第 3 批新增）」→「已关闭（第 5 批，用户口述变更已执行）」。
> **本规划没有改动 `user` 指令**，也不据此推断 D0（F28）已修复。
> 建议补取 `ps -o user=,group= -p <worker pid>` 与两台 `nginx.conf` 首行作为实施留痕。

### D8 是否采纳「上线前一次性定基线」（第 6 批新增）

**【待拍板】** F42 允许改路径与格式，由此产生两条互斥的实施路线，**完整建议见 §3.7**。

| 方案 | 内容 | 评价 |
| --- | --- | --- |
| **A（推荐）** | 整套共享入口确未上生产 → **全局 `edge_json` 一套格式 + `/data/openresty/logs/access.jsonl` 一份全量文件 + 一次上线轮转**（§3.7） | 一次定基线，下游只需一套解析；P0-a / P1 合并；旧 994 M 文件原地封存。**前提：确认 3 个 server 都未上生产** |
| B | 仅 IIMS 链路未上线、其余 server 已在跑生产 → 回退 §3.3 / §4.1（只改 `location /iims`，全局仍 combined，轮转同时纳管默认 `access.log`） | 兼容既有消费者，但保留两种 schema；路径改判只对 IIMS 新文件生效（§3.7.7） |
| C | 暂不改，维持第 5 批计划 | 放弃上线前定基线的窗口，上线后再改要重新排变更窗口；不推荐 |

**拍板前必须回答的三项**（缺一即登记 BLOCKED，不得按 A 实施）：
1. **F42 口径确认**：是「整套入口未上线」还是「仅 IIMS 未上线」；
2. **人工消费者排查**：是否有依赖 combined 的 grep/awk 脚本、运维排障手册或外部取数
   （F34 只排除了机器采集器，未覆盖人工脚本）。**可直接执行的只读排查命令与判读规则见 §3.7.8**，
   输出留痕即视为本项已勾；全无命中也要记录「无人工消费者」结论；
3. **D0（第 7 批 F48）已口述解决、待验收**：**不再是 D8 的硬阻塞**，但两台套用同一份改造片段前
   仍须补 `--resolve` 与主备 `diff -u`（R3）；F42 的口径歧义（A13）**仍未确认**。

**附带勾选项**：是否对外回显 `X-Request-ID`（§3.7.3 ③）、旧 994 M 存量的封存/归档责任人、
以及是否保留 `delaycompress`（现无采集端，可去）。

---

## 7. 落地与回滚

### 7.1 主备同步顺序

> **前置（第 7 批更新 / F48）**：F27 的 `user` 差异已由 F39 消除（两台统一 `cdf-sa`）；
> **F28 的 `/iims` 归属差异（D0）已由用户口述「已解决」**。
> 但口述不是验收输出：下面第 1/3 步的 `--resolve ...:10.178.8.112` 与第 6 步 `diff -u`
> **仍必须补跑**，跑通后才算建立新基线；在此之前不要断言两台配置已字节一致。
> **D0 从「阻塞」降为「验收项」**，不再阻止 P0-a / P1 / D8 的准备与拍板。

1. **D0 验收（第 7 批：修复已由现场口述完成，本步只做验证）**：用
   `--resolve ...:10.178.8.112` 验证生产域名 `/iims` 返回 IIMS 页面，并与主机结果一致；
   同时 `openresty -T` 确认 `/iims` 落在生产域名的 443 server 内。**若命中 `location /`，说明 F28 仍在。**
2. **先备机 `dfr-nginx2`**（F29 确认当前不承载 VIP）：备份原 `nginx.conf` → 放 3 个新文件 →
   按 §3.7.3 加 **2 处 include**（`http{}` 内 `edge-logging.conf`、`location /iims` 内 `edge-iims.conf`）、
   替换 `http{}` 的 `access_log` 与 main 的 `error_log` → `sudo openresty -t`。
3. 备机 `sudo openresty -s reload`。**不切 VIP**，用
   `curl -sk --resolve possvc-offline.cdf-hn.com:443:10.178.8.112 https://possvc-offline.cdf-hn.com/iims/`
   指定备机 IP 验证（SNI 与 Host 都正确）。**这条命令同时是 D0 的验收命令**——
   若返回的是生产业务 API 页面而非 IIMS，说明 F48 的「已解决」不成立，立即回 D0。
4. 观察 24 h：确认 `access.jsonl` 每行合法 JSON、`iims_error.log` 正常落盘。
   **全局写入行为的判据随 D8 相反，先确认走的是哪条再验收**：
   **方案 A**（§3.7 基线）→ 另两个 server 的请求**也应出现在 `access.jsonl`**（`route="other"`），
   旧的 `logs/access.log` 停止增长；
   **方案 B**（§3.7.7 降级）→ 另两个 server **仍写 combined 的 `logs/access.log`**，
   新文件只含 `/iims`，此时若 `access.jsonl` 出现非 IIMS 请求即为配置错误。
5. **再主机 `dfr-nginx1`** 同法实施并 reload。
6. 两台 `diff -u` 配置与 `conf.d/`，确认字节一致——**前提是先完成 D0 的修复**；
   D7 已由 F39 关闭，两台 `user` / `create` 口径一致，不再预期有差异。

> `reload` 是 HUP：master 先做语法校验，失败会回滚并继续用旧配置，老 worker 服务完存量连接再退出。
> 依据：[Controlling nginx – Changing Configuration](https://nginx.org/en/docs/control.html#reconfiguration)。
> 但**语法通过 ≠ 语义正确**，第 3/4 步的抽样验证不能省。
### 7.2 VIP 漂移时的告警口径（避免误报）

- 备机平时无公网流量，访问日志文件长期为空，`logrotate` 的 `notifempty` 不轮转是**正常**。
  （文件名额 D8 而定：方案 A 是共享的 `access.jsonl`，方案 B 才是仅含 IIMS 的独立文件。）
- **【第 11 批 · 由 F54/F55 推出】日志在漂移时刻必然是「两份、不连续」，这是架构属性、不是缺陷。**
  两台是各自独立的文件（无共享存储），VIP 漂移后请求立刻改写到另一台的**另一个文件**，
  于是同一段时间线被切成「旧机尾段 + 新机头段」。所以：**① 排障时必须同时看两台的日志，
  按 `time_iso8601` 拼接，不能只看 VIP 现属那台；② 不要用「某台日志有缺口」推断丢流量**；
  ③ 若要给缺口定位，就记 VIP 漂移的时间点（keepalived `notify` 或监控侧变更记录），
  它与日志断点是同一事件的两个观测面。**另注**：`10.178.8.110` 与 `.111`/`.112` 同属
  `10.178.8.0/24` 同二层，漂移依赖免费 ARP 刷新交换机 MAC 表——**漂移瞬间可能出现秒级黑洞**，
  这在日志上表现为两台都没有记录，同样不能判成「没流量」。
- **【第 3 批新增】备机当前不只是「无流量」，而是 `/iims` 路由错误（D0）**：漂移后
  `location /` 会正常转发给业务 API，nginx 侧**可能根本没有 5xx**，
  因此「5xx 率」「进程存活」「日志 N 分钟无新增」三类监控**都发现不了这个故障**。
  必须对 `https://possvc-offline.cdf-hn.com/iims/` 做**内容断言**（返回体含 IIMS 标识），
  且用 `--resolve` 分别指向 `.111` / `.112` 覆盖主备两台，不能只测 VIP。
- **不要**用「日志 N 分钟无新增」做流量类告警：备机与业务低峰都会误报。
- 流量类指标只挂 **VIP 维度**（`10.178.8.110` / 域名），或至少先判定 VIP 归属再决定采哪台；
  进程存活类监控可以两台都做。
- `stub_status` 若在两台都开，要标注 `host = dfr-nginx1/2`，不要把两台的 `requests` 相加当总 QPS。
- **【第 7 批 · R4 作废，VIP 漂移口径保留】** F47 后项目组不借 Collector 上报，
  ~~`host.name` / 动态 `node_role` / 两台实例不外推~~ 这组约束**不再有适用对象**（R4 作废）。
  但下面这条**通用原则仍然有效，适用于任何将来接入的监控**：**VIP 漂移后主备角色互换，
  不要用固定主机名当角色**；流量类指标只挂 VIP 维度，否则切换时同一指标看起来像翻倍或腰斩
  （§7.2 第 1 条）。备机平时无流量属正常，不要据此判故障。

### 7.3 步骤与验收清单

> 下表是 **P1 全量上线**的清单；**P0-a 只需 §6 D6 列的四项前置**
> （D0 排期/修复 + 属主留痕 + 低峰窗口）。**V9 / V5 已于第 5 批关闭，不再是勾选条件。**

```
[ ] D0：F48 口述已修；**备机 --resolve 生产域名 /iims 返回 IIMS 页面（待补原始输出）**
[ ] D0 验收后两台 diff -u 已建立新基线（F28 消失；F27 已由 F39 消除）
[ ] V9 已关闭：config.yaml 已读、确认不采 nginx 日志（F34/F35）
[ ] R5：本批配置含明文凭据，产物中未落盘；现场已收到轮换建议
[ ] V5 / D7 已关闭：两台 user = cdf-sa（F39）；补 ps -o user=,group= 留痕
[ ] V10 已关闭、D1 已核实成立并单独提单；V11（容器内实际对端 IP）已排期
[ ] D6 已拍板：P0-a 轮转独立上线（推荐 A）
[ ] 首次强制轮转后属主与续写已验收；其它 server 日志行为无变化
[ ] 两台已 mkdir -p /usr/local/openresty/nginx/conf/conf.d（F16：该目录当前不存在）
[ ] 两台原 nginx.conf 已备份（带时间戳，落到 /data）
[ ] sudo openresty -t 通过（两台）
[ ] sudo openresty -s reload（先备后主，间隔 ≥24h）
[ ] tail -1 iims_access.log | python3 -m json.tool 通过
[ ] tail -3 access.log 仍是 combined，且其它 server 请求有新增
[ ] 脱敏 grep（password/token/cookie/authorization）无输出
[ ] 强制 logrotate 后新文件继续写入、旧文件被压缩、USR1 只发一次
[ ] 主备 conf.d/ 与 nginx.conf 的 diff 一致（D0 修复后建立的新基线）
[ ] 24h 内 error.log / iims_error.log 无新增限流或上游异常
```

> **【第 6/7 批口径修正】本清单文件名按「方案 B / 兼容既有生产」写（`iims_access.log`、无全局 JSON）。
> 若 D8 拍板为 A（§3.7），把第 13/14 两条替换为**判据相反**的版本**：
> `tail -1 /data/openresty/logs/access.jsonl | python3 -m json.tool` 通过，
> 且 `route="other"` 的行也在同一文件里；旧的 `logs/access.log` 只用于确认「已停止增长」。
> 两种口径不能混用，验收前先写明走的是哪一条。

~~**仅 P2 路径 D 才需要**：`otelcol-contrib --version` 与 HUP 行为（A11）、V9c 读取权限、
备机/`.123` 的 `config.yaml` 一致性、`node_role`（R4）、新 pipeline 与 `file_storage` offset。~~
**【第 7 批 F47：整组作废】** 组件不可使用，上述命令**一条都不要跑**，也不得出现在夜间任务卡里。

**第 7 批新增的非阻塞待办**（不进 P0-a / P1 出口判据）：
~~`V13` 确认 `.env` 中 `IIMS_DATA_HOST_DIR` / `IIMS_CONTEXT_PATH` 的实际值（F44）~~ →
**✅ 第 8 批关闭（F49/F50）**：`/data/work/iims/data` + `/data/work/iims/secret` + 版本 1.1.4 已取到；
`R6` 确认 compose 里的默认管理员口令已被 `.env` 覆盖并轮换（**值不落盘**）；
`R7` **不是「改不改 `1`」的开关问题**：`.env` 注释写明 `0` 是「直连 HTTP 必须」（F51/F52）→
先收口入口为 HTTPS-only、关闭 8642 明文直连面，再评估置 `1`。**在此之前维持现状**；
~~`V14` 用 `docker inspect` / `curl /iims/` 坐实 `IIMS_CONTEXT_PATH`~~ → **✅ 第 9 批关闭（F51）**：
截图中 `#` 前有空格 → 注释，值 = `/iims`，nginx 契约已核实；
`R8` ~~补 `ls -lh /data/work/iims/data/logs/` 与 `IIMS_LOG_FILE` 写入证据~~ →
**第 10 批已补一半（F53）**：目录内确有 `iims-server.log`（868 K），「从未落盘」被排除；
**仍缺文件属主 / 权限 / `mtime`** → 收窄为一条 `ls -l /data/work/iims/data/logs/`（同时看是否仍在写）；
`R9` **入口日志覆盖范围的限定**：若有直连 `:8642` 的流量，L1 指标只是「经入口」口径（证据随 V11 一并取）；
`V11` 仍是 D1 白名单的唯一硬前置，且**同时是 R9 的唯一证据来源**；
`V8` **判据已改（第 11 批）**：不再等「VIP 前有无四层 LB」的结论，改问**链路有无 SNAT**，
用 §2.1 V8 专段的 `ss` 对端分布自证（附带 `sudo ipvsadm -L -n` 排除本机 LVS director），
**样本不足时记「不足以下结论」**；`diff -u` 仍须重跑作为 D0 新基线。
### 7.4 回滚

```
1. 恢复备份的 nginx.conf（等价于删掉 include 行 + 还原 X-Queue-Start 原行 + 还原 access_log / error_log 路径）
2. 移走 conf.d 下本次新增的片段。**文件名随方案而定，不要照抄一份清单**：
   方案 B（§3.3）→ conf.d/iims-logging.conf、conf.d/iims-location.conf；
   方案 A（§3.7）→ conf.d/edge-logging.conf、conf.d/edge-iims.conf
3. sudo openresty -t && sudo openresty -s reload
4. 保留已产生的日志文件与 logrotate 配置（无害；确认无引用后再清理）。
   **方案 A 下旧的 logs/access.log 封存后不要删**——它是改造前唯一的历史取证来源
```

> 回滚**不改 IIMS 代码、不动 `.123`、不涉及数据库**；V12 已证链路无中间反代，回滚不会切断链路。
> 唯一需要人工确认的是第 4 步：若旧 `logs/access.log` 已被 logrotate 归档，编号文件与新规则不要混管。

### 7.5 分期与出口判据

按仓库口径 `S ≈ 1-2 天，M ≈ 3-5 天，L ≈ 1-2 周`：

| 期 | 内容 | 估工 | 出口判据 |
| --- | --- | --- | --- |
| **P-1（第 7 批改判：阻塞 → 验收）** | **D0：F48 口述已修，只补验收**——备机 `--resolve` + 两台 `diff -u` 建立新基线 | S | 备机 `--resolve ...:10.178.8.112` 的生产域名 `/iims` 返回 IIMS 页面，与主机一致；`diff -u` 无 F28 差异。**不再阻塞 P0-a / P1 / D8 的准备与拍板** |
| **P0（第 7 批再收缩 / 第 8 批减 V13 / 第 9 批减 V14 / 第 10 批 R8 收窄 / 第 11 批 V8 判据改）** | **V9 / V5 / D7 / V10 / V12 / V13 / V14 已关闭，V9c / A11 作废**；只需补：V6 剩余（`tail -1` + `wc -l` + IP 分布）、**V8 的 `ss` 对端分布抽样**（判据已改为「有无 SNAT」，本机自证，网络组降为交叉验证）、**V11（`.123` 容器内实际对端 IP，D1 唯一硬前置、也是 R9 的唯一证据）**、V5 属主原始输出留痕；R5 / **R6** 凭据轮换、**R7** 直连面收口后再评估 cookie、**R8** 仅剩文件属主与 `mtime`（`ls -lh` 已证 `iims-server.log` 868 K 在落盘，F53）、**R9** 入口日志覆盖范围限定 | S | A4 / A12 有结论（A4 已由 F54/F55 收敛到「只差 `ss` 抽样」）；D1 白名单内容可定；L1 指标是否需加「仅入口流量」限定有定论；**不再有 V9 / V12 / V13 / V14 / A11 相关待办，也不再需要「等网络组确认 LB」** |
| **P0-b（第 5 批新增）** | **D1：`client_ip()` 可信代理白名单（方案 B）**，单独提单，先完成 V11 → 代码改动 + 三个 XFF 负例 + 安全评审。**第 7 批：方案 A 已彻底否决（F46），B 是唯一路径** | S~M | 一次真实登录的 `audit_log.ip` 等于客户端真实 IP，且与 `iims_access.log.xff` 最右条目一致 |
| P0-a | 单独上线整份 logrotate（D6-A，**低风险数据治理，非紧急**） | S（半天） | 994 M 存量归档、新文件持续写入、属主正确、其它 server 日志行为无变化；**不再需要采集端无重复/断读**（F34） |
| P1 | 日志格式 + location 拆 error_log + 主备上线（轮转已用 `missingok` 全量纳管，**无需再改 logrotate**） | S | §7.3 清单全通过；建议 P0-b 先完成，否则 XFF 字段在应用侧仍不可用 |
| P2（**第 7 批收缩**） | **仅**可选：回环 `stub_status`（8088 已确认空闲）。**~~对接已有 OTel Collector~~ → F47 否决，路径 D 作废**；集中日志归 **D9**（外部团队立项，暂不建卡） | **S** | 指标可拉取且未暴露公网；`stub_status` 是整机全局指标、不能算 IIMS QPS。**不得再出现 Collector 配置 / HUP / `node_role` 相关验收项** |
| P3 | 仅当 D3 拍板：接入 IIMS 时序 / 告警 | M~L | 新 scope 进 docstring、`retention._TABLES` 与 `DEFAULT_THRESHOLDS` 均登记，离线测试全绿（AGENTS §2.2：测试不连真实网络/数据库） |
| P4 | 仅当另有提案：nginx 日志进 Doris / 集中式日志 | L（多为数据平台工作） | 不在 IIMS 代码范围，另立设计稿 |

> **P2 的变更（第 3 批口径，保留履历）**：第 2 批曾计划「把日志目录迁到 200 G 数据盘」，
> F23/F24 后**取消**——实测 34 MB/天，跨设备 `olddir` 还需 `copytruncate`（与 `create` 互斥、
> 有丢日志窗口），收益为零、风险不为零。详见 §4.3。
>
> **【第 6 批 · 分期重排，仅当 D8 选 A】** F42 使「上线前一次性定基线」成为可能：
> **P0-a（logrotate）与 P1（格式改造）合并为一次上线前配置**，配置内容走 §3.7 而非 §3.3/§4.1；
> 上面 P2 的「取消迁移」结论同步改判为「新日志根目录 = `/data/openresty/logs/`」（§4.3 目录位置行）。
> D0 仍排在一切配置改造之前；P0-b（D1 白名单）不因本批变化而降级。
> 若 D8 选 B 或未拍板，则**维持原分期不动**。
>
> **【第 7 批 · 分期重排】** D0 由 P-1 阻塞降为验收项；路径 D 从 P2 移除（F47）；
> V12 关闭、V9c / A11 / R4 / R2 的 P2 分支作废；新增 V13 / R6 / R7 三项非阻塞待办；
> **D9 列为「外部阻塞、暂不建卡」的产品范围**，不计入任何完成率。
>
> **【第 8 批 · 单项闭环，不重排分期】** **V13 关闭**（F49/F50：`.env` 生效值取到，
> 应用日志宿主机落点 = `/data/work/iims/data/logs/`）；新增 **V14**（`IIMS_CONTEXT_PATH` 的 `#` 歧义，
> 一句话可证）与 **R8**（应用日志目录 `root:root 0755`、写入证据未取）。
> **P0-b（D1 白名单）仍是唯一硬前置，且仍卡在 V11**；本批不改变任何排期。
>
> **【第 9 批 · V14 关闭，R7 反转，新增 R9，仍不重排分期】** V14 由 F51 关闭（截图证 `#` 前有空格）。
> 同图暴露出 `.env` 写明 `IIMS_COOKIE_SECURE=0` 是「**直连 HTTP 必须**」（F52）→
> **R7 从「建议改 1」改为「先收口再改」**；并新增 **R9：入口日志不覆盖直连流量**，
> 已在 §5.1 加了指标口径限定。**V11 的地位反而更重要了**——它同时是 D1 白名单与 R9 的证据来源。
>
> **【第 10 批 · 应用日志落盘实证，R8 收窄但未关闭】** F53：`/data/work/iims/data/logs/` 内只有
> `iims-server.log`、868 K → 「目录为空 / 从未落盘」被排除，§4.3「应用日志不在入口机、由应用内自管」
> 有了实体证据；868 K 远低于 10 MB 也与「从未轮转」自洽。**但 `ls` 未带 `-l`**，属主/权限/`mtime`
> 仍缺——**有 868 K 只证明曾经写过**，不证明此刻仍在写。故 **R8 收窄为一条 `ls -l`，不关闭**。
> 另注：868 K 生于「生产未上线」的近零流量期（F42），**不可用于推算上线后速率**。
>
> **【第 11 批 · 拓扑收敛，V8 判据被推翻】** F54/F55（主备 `ip addr`）把入口拓扑锁定为
> **单网卡 `ens192` / MTU 1500 / 无 bond·VLAN·tun / VIP 为同 /24 secondary（`proto 0x12` = keepalived 安装）**，
> 因此**本机侧不存在改写 `$remote_addr` 的原因**，多网卡 ARP flux 与隧道封装两类失真同时排除。
> 但**真正的收获是指出旧判据本身错了**：「VIP 前有无四层 LB」不能用于推断地址可信度，
> 关键只在**有没有 SNAT**——DR/DSR 与纯路由都保留源 IP。于是 **A4 由「等网络组」改为「本机 `ss` 自证」**，
> 网络组确认降为交叉验证。**结论与分期不变**；日志格式仍同时保留 `remote_addr` 与 `xff`，两条路都能还原。

---
## 8. 待拍板与假设汇总

| 编号 | 类型 | 内容 | 状态 / 推荐 |
| --- | --- | --- | --- |
| **D0** | **口述已修、待验收（第 7 批 F48）** | 备机 `/iims` 挂在 posstore server，VIP 漂移即故障（F28） | **用户明确口述「D0 已解决」** → 从「最高优先级阻塞」降为**验收项**，不再阻塞 P0-a / P1 / D8 准备。**口述 ≠ 验收输出**：仍须补 `--resolve ...:10.178.8.112` 与两台 `diff -u`；在此之前 R3 不算完全关闭。保留第 5 批「F39 未涉及此项」的履历 |
| **D1** | **已核实缺陷 / 待拍板修复方案** | `client_ip()` 跨机失效（V10 / F43 / F44 坐实：`0.0.0.0:8642` = docker-proxy 全网卡发布，无本机反代） | **B 是唯一路径**（可信代理白名单）；**方案 A 第 7 批 F46 彻底否决**（`.123` 本机 OpenResty 无用、无反代可借）。先做 **V11** 取容器内实际对端 IP——F43/F44/F45 都不能代替它；单独提单，优先级高于 P1。**【第 12 批补遗二】修复单范围须扩：按 F58，CI 端口门禁 / compose 绑定 / server-ops.md §7 三方需随白名单方案一并统一到跨机现实** |
| D2 | 待拍板 | JSON vs 分隔文本 | JSON；**第 6 批细化**：D8-A 下升级为「全局一套 `edge_json`」而非只在 `/iims` 用 JSON（§3.7.3） |
| D3 | 待拍板 | 是否接 IIMS 时序/告警 | 首期不接 |
| D4 | 待拍板 | 100m vs 24m 口径 | 保持 100m，改文档 |
| D5 | 待拍板 | 台账更正 | 单开一次文档更正：补 openresty 版本、**`.123` 实为 `app11-prod-pos-sanya` 上的 Docker 化 IIMS 服务**（非构建服务器）、两台 `user` 已统一 `cdf-sa`、主备 `/iims` 归属差异（D0 修复后更新）。**【第 12 批补遗】须一并核对 server-ops.md §7 部署契约与现场 compose 的差异（F56：契约 `127.0.0.1:8642:8642` 仅回环，现场 `0.0.0.0:8642:8642` 全网卡）** |
| D6 | 待拍板 | 轮转是否独立上线 | 第 5 批口径：A 独立上线整份 logrotate，可立即拍板。**第 6 批补充**：若 D8 选 A，则轮转与格式**合并为上线前一次基线配置**（§3.7.4），本卡随之合并；D8 未拍板前维持 A |
| ~~D7~~ | ~~待拍板~~ → **✅ 已关闭** | 主备 `user` 指令不一致（F27） | **第 5 批用户口述已统一为 `cdf-sa`（F39）**，决策已落地；本规划未改 `user` 指令，保留履历 |
| **D8** | **待拍板（第 6 批新增）** | 生产未上线，是否在上线前一次性定日志基线（路径 + 全局格式 + 轮转） | **推荐 A**：整套入口未上生产 → 全局 `edge_json` + `/data/openresty/logs/access.jsonl` + 合并一次上线（§3.7）。**拍板前须确认 F42 口径（A13）、排查依赖 combined 的人工脚本**——**【第 12 批补遗】该排查的仓库半边已由 F57 勾（仓库内 0 命中）；生产机侧 ①–④ 仍待人工两台执行**；**D0 已由 F48 口述解决，不再是硬阻塞，但仍待 `--resolve` / `diff -u` 验收**；若仅 IIMS 未上线走 B（§3.7.7） |
| ~~A1~~ | ~~假设~~ | 日志目录在 100 G 系统盘 | ✅ **已关闭**：F18 = 97 G 根分区 / 83 G 可用 / 11% |
| A2 | 假设 | IIMS 平均 5 QPS / 单行 500 B | ⚠️ **被 F23 大幅下修**：整机实测约 1.4–2.1 QPS、34 MB/天；容量预算已按实测重写（§4.3） |
| ~~A3~~ | ~~假设~~ | worker 用户 `nobody` | ✅ **已关闭 / 证伪**：F17 + **F39 两台统一 `cdf-sa`**；`create 0644 cdf-sa cdf-sa` 定稿 |
| A4 | 假设 | 链路无源地址转换（SNAT / full-NAT），`$remote_addr` 即客户端真实 IP | ◐ **倾向成立，且已从「等网络组」改为「本机自证」**：① F23 首行 `$remote_addr = 10.191.2.241` 属客户端网段，非网关地址；② **F54/F55 证明两台均为单网卡 `ens192`、MTU 1500、无 bond/VLAN/tun，VIP 是同 /24 的 secondary** → **本机侧不存在任何地址改写来源**，多网卡 ARP flux（`arp_ignore` / `arp_announce`）在这套拓扑下不成立；③ 剩余只需 §2.1 V8 专段的 `ss` 对端分布抽样（+ V6 的 `access.log` 首列分布长周期交叉验证）。**样本不足时记「不足以下结论」，不得默认无 SNAT** |
| ~~A5~~ | ~~假设~~ | `.123` 无二次反代 | ✅ **已关闭 / 成立**：V10（F36–F38）证实无本机回环反代 → 直接导致 D1 成立 |
| A6 | 假设 | `conf.d/` 可创建、8088 端口空闲 | ◐ 部分关闭：8088 空闲（F21/F25）；`-T` 无 `conf.d` include（F16）→ 两台需 `mkdir -p` |
| ~~A7~~ | ~~假设~~ | 200 G 数据盘挂载点 | ✅ **已关闭**：`/data` = `/dev/sdb` 196 G / 186 G 可用（F24）。第 3 批据此判「不迁」，**第 6 批因 F42 改判为推荐新日志根目录 `/data/openresty/logs/`**（§4.3 保留履历） |
| ~~A8~~ | ~~假设~~ | 13133 / 8888 是既有监控 agent | ✅ **已关闭**：均为 `otelcol-contrib` pid 1220775，service active（F25/F26） |
| A9 | 假设 | L2 限流 / 摘除信号有可用样本 | ❌ **当前不成立**：`error.log` 近 23 h 无新增（F17）；上线后在新 `iims_error.log` 重新采样 |
| ~~A10~~ | ~~假设~~ | otelcol-contrib 已在采 nginx 日志 | ✅ **已关闭 / 证伪**：V9b 读到 `config.yaml`（F34/F35），无 nginx filelog、`include` 无 `*.log` 通配 → **R2 降级** |
| ~~A11~~ | ~~假设（仅 P2 前置）~~ → **❌ 作废** | ~~已装 Collector 支持 SIGHUP 全量 reload~~ | **第 7 批 F47：组件不可使用，版本号 / HUP 行为不再有任何决策价值。不要再取 `--version`** |
| **A12** | **假设（仍开放）** | docker-proxy 把源 IP 改写为网桥网关 172.80.0.1 | 待 **V11**；**第 7 批 F43/F44/F45 未证实也未证伪**（compose 与宿主机 `curl` 看不到容器内对端）。直接决定 D1 的实际落盘值与白名单内容 |
| **A13** | **假设（第 7 批新增，待确认）** | F42「生产未上线」＝**整套共享入口 3 个 server 都未上线** | 若实为「仅 IIMS 未上线」，D8 只能选 B（§3.7.7），全局格式与路径仍不可动。**夜间按最保守路径登记，不自行选定** |
| R1 | 风险 | 默认 combined 的 `$request` 含查询串，994 M 存量与 14 天保留可能留存凭据 | 抽样确认 `/iims` 查询串；必要时单独拆 logrotate 块、缩短保留并收紧权限。**第 7 批：V9c 作废，收紧权限无需再与采集端协调**；P1 后 `/iims` 不再写 combined（§4.1），D8-A 下全局改 JSON 后本风险从源头消除 |
| ~~**R2**~~ | ~~风险（第 5 批降级）~~ → **❌ 第 7 批全数作废** | ~~OTel Collector 与轮转 / JSON / 权限 / reload 四重耦合~~ | V9 关闭后对 P0-a / P1 已不成立；**F47 后连 P2 分支也作废**（组件不可使用）。**不要再引用「将来新增 filelog 时重新生效」** |
| **R3** | **风险（第 7 批待验收）** | 主备配置漂移 | F27 已由 F39 消除；**F28 由 F48 口述已修，但缺 `--resolve` / `diff -u` 原始输出** → 风险降为「待验收」，不算完全关闭。验收通过前不要断言两台配置字节一致 |
| ~~**R4**~~ | ~~风险（第 5 批部分缓解）~~ → **❌ 作废** | ~~两台 Collector 上报混成一路~~ | F47 后项目组不借该组件上报，`node_role` / 双节点标签不再有适用对象。§7.2 的 VIP 漂移告警口径仍适用于任何**将来**自建的监控 |
| **R5** | **风险（第 5 批）** | 取证输出含明文凭据（Basic / 静态口令），且 `health_check` 绑 `0.0.0.0:13133` | **值与完整生产端点不落盘**（本文只记通道类型）；建议现场轮换该批凭据、后续贴配置先脱敏；与网络组确认 13133 暴露面 |
| **R6** | **风险（第 7 批新增）** | `docker-compose.yml` 里 `IIMS_ADMIN_PASSWORD` 等使用 `${VAR:-默认值}` 形式，**默认值是硬编码的管理员口令** | **值按红线不落盘**；确认现场 `.env` 已覆盖该默认值并轮换；若未覆盖，属凭据泄露面。同类：`IIMS_SECRET_KEY_PATH` 挂载的密钥文件权限。**这不属 nginx 日志改造范围，单独登记** |
| **R7** | **风险（第 7 批新增 / 第 9 批口径反转，待评估）** | `IIMS_COOKIE_SECURE=0`，`.env` 注释写明**「直连 HTTP 必须」**（F51/F52） | **结论反转：不能直接改成 `1`。** 现场把 HTTP 直连当作硬需求，改 `1` 会让经 HTTP（入口 80 端口或直连 `:8642`）的会话 Cookie 立刻不再发送、登录态失效。**正确顺序**：① 先收敛入口为 HTTPS-only；② 关掉 8642 的明文直连面（见 R9）；③ 再评估把 `IIMS_COOKIE_SECURE` 置 `1`。在 ①② 完成前，本项**维持现状**，只登记不修改。**不擅自改应用配置，不落任何会话值** |
| **R9** | **风险（第 9 批新增，口径类）** | **入口访问日志不是 IIMS 请求的全量**：存在绕过 `.111`/`.112` 的直连路径（`0.0.0.0:8642` 全网卡发布，F43） | 直连流量不经过入口，任何基于 `access.jsonl` 的 QPS / 错误率 / 耗时都只覆盖「经入口的那部分」。**本方案不解决这件事**，只负责写清楚，避免以后拿入口日志解释全站指标。**证据来自 V11**：容器内 `ss -tnp` 若出现 `.111`/`.112` 以外的对端，即为直连流量。**若确认直连在用**，则 §5.1 的 L1 指标口径必须加「仅入口流量」限定；是否要统一收口到 443 属产品/网络决策，本规划不代定 |
| **R8** | **风险（第 8 批新增 / 第 10 批收窄，仍未关闭）** | 应用日志目录 `/data/work/iims/data/logs/` 实测 **`root:root` / 0755**（F50）；目录内**确有** `iims-server.log`、**868 K**（F53） | **原来的三选一已排除一项**：③「目录为空 / `IIMS_LOG_FILE` 从未落盘」**不成立**，文件确实写过。**剩下的判断只需一条 `ls -l /data/work/iims/data/logs/`**（同时给出属主、权限、大小、`mtime`）：① 文件同属 `root` → 容器以 root 运行，**现在能写，但将来给容器加 `user:` 就静默写失败**；② 文件属 `cdf-sa` 等非 root uid → 目录 0755 只是 root 建的空壳，当前能写全靠 uid 匹配，随时会踩。**还要看 `mtime`**：若停在 11-08，说明只写过启动那一段、之后没有追加，排障时「看应用日志」会看不到新事件，只能退到 `docker logs`。**非阻塞、不影响 nginx 侧配置**；但 `0644` 明文应用日志的可读面比入口日志更宽（入口侧已脱敏，应用侧未做） |
| **D9** | **外部阻塞 / 暂不建卡（第 7 批新增）** | 集中日志采集通道归属：OTel Collector 属其它团队不可用（F47），项目组无可用采集通道 | 若将来确需集中日志，向监控/数据平台团队正式提需求（由对方决定是否新增 nginx 日志接收），或另立自建采集方案（类比路径 C，成本 L）。**不计入本项目完成率、不与 P0-a / P1 / P2 捆绑、夜间不得虚拟推进** |

---
## 附录 A：本文引用的官方资料

| 主题 | 链接 |
| --- | --- |
| `access_log` 默认值 / 上下文、`log_format` 上下文、`escape=json`(1.11.8)、变量表（含 `$msec` 定义、`$request_time`） | https://nginx.org/en/docs/http/ngx_http_log_module.html |
| `$upstream_*` 单位与多值分隔规则 | https://nginx.org/en/docs/http/ngx_http_upstream_module.html#variables |
| `$request_id`(1.11.0)、`$uri` / `$request_uri` / `$args` | https://nginx.org/en/docs/http/ngx_http_core_module.html |
| `error_log` 上下文与级别、`debug` 需 `--with-debug`、商业订阅 `json` 参数、`pid` 默认值、`user` 默认值 | https://nginx.org/en/docs/ngx_core_module.html |
| USR1 / `-s reopen`、HUP reload 语义、轮转后文件属主 | https://nginx.org/en/docs/control.html#logs |
| logrotate `create mode owner group` 语法（正文允许省略属性、语法行仅列 2/3 参数）/ `maxsize` / `su` 语义 | 现场 `man 8 logrotate`（logrotate 3.22.0）；现场 `sudo logrotate --version`（F19）。已核对：https://man7.org/linux/man-pages/man8/logrotate.8.html |
| OTel Collector 配置结构（`receivers` / `processors` / `exporters` / `extensions`）——P2 新增 filelog 时对照（⚠️ 第 7 批 F47 后路径 D 否决，本行仅作 D9 立项时的技术参考） | https://opentelemetry.io/docs/collector/configuration/ |
| OTel Collector Contrib `filelog` receiver（`include` / `storage` / `start_at` / fingerprint）——P2 路径 D 必读（⚠️ 同上，路径 D 已否决，仅作 D9 立项参考） | https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/receiver/filelogreceiver |
| OTel Collector 的 SIGHUP 处理：`signal.Notify(..., syscall.SIGHUP)` → `reloadConfiguration` 关闭并重建整个 Service（F33，**版本相关**，v0.130.0 线已确认） | https://github.com/open-telemetry/opentelemetry-collector/blob/main/otelcol/collector.go ；https://github.com/open-telemetry/opentelemetry-collector/pull/6000 ；https://github.com/open-telemetry/opentelemetry-collector/pull/13432 |
| OpenResty 1.31.1.1 版本基线（nginx 1.31.1 / OpenSSL 3.5.6） | https://openresty.org/cn/ann-1031001001.html |
| Compose `.env` 语法：`#` 开头的行是注释；**未加引号值的行内注释必须以空格开头**（`VAR=VAL# not a comment` → 值为 `VAL# not a comment`）——V14 的判定依据，第 9 批据此关闭 | https://docs.docker.com/compose/environment-variables/env-file/ |
| **`RTPROT_KEEPALIVED 18`（= `0x12`）** —— 解释 `.111` 上 VIP 的 `proto 0x12`：该地址由 keepalived 通过 netlink 安装，而非人工 `ip addr add`；第 11 批据此判定 VIP 生命周期受 keepalived 管理 | https://codebrowser.dev/qt6/include/linux/rtnetlink.h.html ；https://deepwiki.com/acassen/keepalived/4.2-ip-address-management |
| Linux 地址级 `IFA_PROTO` 自 5.18 起由 keepalived 写入（`ip addr` 输出中的 `proto` 字段可区分 keepalived / 人工添加）——同上，第 11 批 | https://deepwiki.com/acassen/keepalived/4.2-ip-address-management |
