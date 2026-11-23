# IIMS 服务端生产环境发布更新手册

> 面向**已按 [`prod-deploy.md`](prod-deploy.md) 完成首次上线**的生产环境做版本更新：
> 从"拿到新版本"到"更新完成并可回滚"的完整步骤，复制粘贴即可执行。
> 首次部署、nginx 反代、日常运维与数据恢复不在本文范围（见 prod-deploy.md 与 [server-ops.md](server-ops.md)）。
>
> 三条硬边界先记牢，全文都围绕它们展开：
> 1. **更新前必须备份，且数据与密钥成对**——备份是回滚的唯一凭据；
> 2. **降级保护**：库 schema 版本高于程序支持版本时，程序拒绝启动——所以回滚必须**先恢复备份库、再起旧程序**，顺序反了就是重启循环；
> 3. **镜像 tag 由 `.env` 的 `IIMS_VERSION` 决定**，升级必须显式 bump——否则新构建顶着旧 tag，旧镜像被覆盖，回滚没凭据。

---

## 1. 更新路线二选一（先选，不要混用）

| 路线 | 前提 | 生产机上的动作 |
| --- | --- | --- |
| **A：源码发布包**（文档化默认路线） | 构建侧已用 `scripts/make_release.sh` 产出 `iims-server-{版本}.tar.gz` | 上传解压替换 `/opt/iims` → 服务器上 `docker compose build` → 迁移 → 起服 |
| **B：镜像仓库拉取** | Jenkins（或手动推送）已把镜像推到 `registry.example.com/psp/iims:<tag>` | `.env` 改 tag → `docker compose pull` → 迁移 → 起服 |

**不要混用两条路线**：compose 里同时写了 `build: .` 与 `image:`，`docker compose up -d --build`
会用**本地构建**覆盖同名镜像 tag——刚 pull 下来的镜像被顶掉，"路线 B"就悄悄变成了"路线 A"。
一次更新全程只用一条；本文两节步骤各自完整，任选其一执行到底。

**镜像 tag 机制**（`docker-compose.yml`）：

```yaml
image: registry.example.com/psp/iims:${IIMS_VERSION:-1.1.6}
```

- compose 里的默认值可能**落后于** `iims_server/__init__.py` 的 `__version__`（版本号唯一来源，
  AGENTS.md §2 第 7 条）；**升级时必须在生产 `.env` 里显式写 `IIMS_VERSION=<新版本>`**。
- 路线 A 不 bump 的后果：新镜像顶着旧 tag 构建，旧镜像被覆盖——回滚只能靠旧 tarball 重新构建。
- 路线 B 不 bump 的后果：`pull` 拉的还是旧版本——"升级完成"其实什么都没换。
- ⚠️ `scripts/build_and_push.sh` 的默认镜像名是 `psp/psp-iims`，与 compose 引用的
  `psp/iims` **不一致**（Jenkinsfile 构建的 `psp/iims:<appVersion>` 才与 compose 一致）。
  手动推镜像前先核对镜像名，推错了 compose 永远拉不到。

---

## 2. 发布前检查（构建 / 开发侧）

逐项确认后再把产物交给生产：

| # | 检查项 | 命令 / 位置 |
| --- | --- | --- |
| 1 | 版本号已按本次发版意图 bump（唯一来源 `iims_server/__init__.py` 的 `__version__`；buildid 由 `scripts/stamp_build.py` 注入，不要在任何别处写死版本号） | `iims_server/__init__.py` |
| 2 | `docker-compose.yml` 的默认 tag 与 Jenkinsfile 的 `appVersion` 是否随本次发版 bump——没 bump 也行，但**必须在生产 `.env` 显式设 `IIMS_VERSION`**（见 §1） | `docker-compose.yml` / `Jenkinsfile` |
| 3 | 走路线 B 时：Jenkinsfile 从 `*/master` 分支构建且 `appVersion` 硬编码——先把发布内容合入 `master` 并 bump `appVersion`，再触发 Jenkins | `Jenkinsfile` |
| 4 | 离线测试全绿（2.0.0 起全仓库无 Qt） | `.venv311/bin/python -m pytest -q` |
| 5 | 产出发布包（路线 A） | `python3 scripts/make_release.sh` → `dist/iims-server-{版本}.tar.gz`（含 Dockerfile / compose / entrypoint / pyproject / `iims/` / `iims_server/`，**不含 `.env` 与数据**） |
| 6 | 本次版本带了哪些新迁移（决定验证重点，见附录 A） | `iims_server/migrations.py` |
| 7 | 新功能哪些默认关闭（见附录 C）——不配置不影响升级 | 设计稿对应小节 |

---

## 3. 更新前必做（生产机，按顺序执行）

以下命令的变量按现场实际替换：

```bash
cd /opt/iims
NEW_VERSION=1.1.6                                        # 本次目标版本
BACKUP_DIR="/backup/iims/$(date +%Y-%m-%d)-pre-${NEW_VERSION}"
```

### 3.1 记录现状（回滚核对的基准）

```bash
# 当前运行的应用版本
docker compose exec iims python -c "from iims_server import version_string; print(version_string())"

# 当前库 schema 版本（与附录 A 对照，确认本次会新增哪些迁移）
docker compose exec iims python -c "
import sqlite3
print(sqlite3.connect('/var/lib/iims/iims.db').execute('select max(version) from schema_version').fetchone()[0])
"

# 密钥指纹（备份完成后要与它核对）
docker compose exec iims python -c "
from iims_server import paths
from iims.core import secrets as s
print('密钥指纹：' + s.key_fingerprint(s.load_key(paths.secret_key_file())))
"
```

### 3.2 选更新窗口（避开定时任务）

服务器在预定时刻没运行就**跳过那一次、不补跑**；更新期间进行中的巡检 / 采集会被打断。
窗口选在业务低峰，并避开：

| 定时任务 | 时刻 | 位置 |
| --- | --- | --- |
| 保留清理（retention） | 每天 02:30 | scheduler cron |
| 接口调用聚合 | 每天 03:10 | scheduler cron |
| 数据同步对账 | 项目级时刻（默认 03:30） | `sync-check-tick` |
| 定时采集 + 一键巡检 | 各项目自己配置的时刻 | 项目页「定时巡检」卡片 / 主机监控页「定时任务」卡片 |

错过窗口的补救：更新完成后手动点一轮「一键巡检」/「立即采集」补当天数据。

### 3.3 完整备份（数据 + 报告 + 密钥，成对）——回滚的唯一凭据

> **绝不能直接 `cp iims.db`**：WAL 模式下已提交的数据可能还在 `-wal` 里。正确做法是
> SQLite 一致性快照 `VACUUM INTO`；它的目标是**容器内路径**，所以必须两步
> （容器内快照到 `/tmp` → `docker compose cp` 拷回宿主机）。
> 背景：早先文档把宿主机路径直接写进 `VACUUM INTO`，产出"只有 reports、没有 iims.db"的
> 静默半备份（2026-11-06 真实发生过），见 prod-deploy.md §5.2。

```bash
mkdir -p "$BACKUP_DIR"

# ① 数据：容器内 VACUUM INTO 一致性快照 → 拷回宿主机 → 清理容器内临时文件
docker compose exec iims python -c "
import sqlite3
sqlite3.connect('/var/lib/iims/iims.db').execute('VACUUM INTO \"/tmp/iims-snapshot.db\"')
print('容器内快照完成：/tmp/iims-snapshot.db')
"
docker compose cp iims:/tmp/iims-snapshot.db "$BACKUP_DIR/iims.db"
docker compose exec iims rm -f /tmp/iims-snapshot.db
ls -l "$BACKUP_DIR/iims.db"        # 必须看到非 0 字节，否则备份没成功

# ② 报告目录（按日 HTML 文件，独立于库）
docker compose cp iims:/var/lib/iims/reports "$BACKUP_DIR/"

# ③ 密钥（与数据成对；丢了它，库里密文全部不可解）
docker compose exec iims cat /etc/iims/secret.key > "$BACKUP_DIR/secret.key"
chmod 600 "$BACKUP_DIR/secret.key"
```

备份完成后核对密钥指纹与 §3.1 记录一致；`$BACKUP_DIR` 建议拷一份到生产机之外。

### 3.4 磁盘空间

```bash
df -h /var/lib/docker /mnt/disk1   # 数据目录所在盘留足余量（新镜像 + 报告累积）
docker system df                   # 镜像累积情况；升级会留下旧版本镜像（回滚凭据，先别删）
```

---

## 4. 更新步骤

### 4.1 路线 A：源码发布包（服务器上构建）

```bash
cd /opt/iims

# 0) 停服（数据是宿主机 bind mount，不受影响）；**在替换 compose 文件之前先 down**
docker compose down

# 1) 备份 .env（发布包里没有它；清目录时顺手保护）
cp .env /tmp/iims-env-backup

# 2) 清空应用目录并解压新发布包
sudo rm -rf /opt/iims/*
tar xzf /tmp/iims-server-${NEW_VERSION}.tar.gz -C /opt/iims/
cp /tmp/iims-env-backup .env

# 3) .env 更新镜像版本（见 §1，这一步不能省）
#    IIMS_VERSION=${NEW_VERSION}

# 4) 构建新镜像（此时还没起服；新镜像顶着新 tag，旧镜像的旧 tag 原样保留 → 即时回滚凭据）
docker compose build

# 5) 显式跑迁移（失败当场可见，见 §4.3；迁移已应用时为无操作）
docker compose run --rm --entrypoint python iims -m iims_server migrate

# 6) 起服（IIMS_AUTO_INIT=1 时 entrypoint 的 init 会再跑一次迁移，幂等）
docker compose up -d

# 7) 验证（§5）
```

> ⚠️ **清目录那一步**：`rm -rf /opt/iims/*` 的 glob 不匹配点文件，`.env` 不会被删——
> 但**别**改成 `rm -rf /opt/iims`（连目录一起删就真没了），也不要依赖这个行为而不做第 1 步的备份。

### 4.2 路线 B：镜像仓库拉取

```bash
cd /opt/iims

# 0) 确认 Jenkins 已产出本次 tag 的镜像（IIMS_VERSION 写了没发布的版本号，下一步直接报错）
docker pull registry.example.com/psp/iims:${NEW_VERSION}   # 拉得到再继续；不造就留给 compose 拉也行

# 1) 停服
docker compose down

# 2) .env 更新镜像版本
#    IIMS_VERSION=${NEW_VERSION}

# 3) 拉镜像
docker compose pull

# 4) 显式跑迁移
docker compose run --rm --entrypoint python iims -m iims_server migrate

# 5) 起服
docker compose up -d

# 6) 验证（§5）
```

### 4.3 迁移语义（为什么这么跑）

- **迁移命令必须显式覆盖 entrypoint**：
  `docker compose run --rm --entrypoint python iims -m iims_server migrate`。
  ⚠️ **不要**照旧文档写 `docker compose run --rm iims python -m iims_server migrate`——
  容器 `ENTRYPOINT` 是 `docker-entrypoint.sh` 且**忽略传入参数**（最后写死 `exec … serve`），
  那条命令实际效果是"跑一遍 init（附带迁移）然后把第二个服务起起来"，前台永远不退出。
- **服务启动也会自动迁移**：`IIMS_AUTO_INIT=1` 时 entrypoint 先跑 `iims-server init`
  （内含迁移 + "已有用户则跳过超管"）。迁移是幂等的，重复跑无害；显式跑一遍是为了
  **失败可见、不进重启循环**，也覆盖 `IIMS_AUTO_INIT=0` 的部署（那种部署不显式迁移就起服，
  新代码对着旧 schema 报错）。
- **每个迁移是独立事务**：脚本内 `BEGIN/COMMIT`，中途失败显式回滚、整段不落半成品；
  修好原因后可安全重跑（`ALTER TABLE ADD COLUMN` 这类非幂等语句靠"要么整段成功要么整段没跑"保证）。
- **降级保护**：库 schema 版本高于程序支持版本时抛 `SchemaTooNewError`，CLI 打印人话并以
  退出码 1 拒绝（init 里同样拦截）。看到它只有两个原因：把 `IIMS_VERSION` 指到了旧版本，
  或者正在回滚但还没恢复备份库——处置见 §6 / §7。

---

## 5. 更新后验证（全过才算更新完成）

```bash
# ① 容器健康（应 healthy；healthcheck 探的是容器内 /healthz）
docker compose ps

# ② 两个探针都在根路径，不经 nginx、不跟 IIMS_CONTEXT_PATH 走
curl -s http://127.0.0.1:8642/healthz   # 期望: ok
curl -s http://127.0.0.1:8642/readyz    # 期望: ok

# ③ 自检 8 项全过（Python 3.11 / 目录 / 库 schema / 密钥指纹 / 加解密 / 报告目录 / 时区…）
docker compose exec iims python -m iims_server doctor

# ④ 版本核对：容器内版本号 = 本次目标版本
docker compose exec iims python -c "from iims_server import version_string; print(version_string())"
#     页面上 /about 与报告页脚应显示同一版本

# ⑤ 库 schema 已升到本次目标（与附录 A 末行一致）
docker compose exec iims python -c "
import sqlite3
print(sqlite3.connect('/var/lib/iims/iims.db').execute('select max(version) from schema_version').fetchone()[0])
"

# ⑥ 登录冒烟（浏览器走公司 nginx 入口；context path 按部署实际，如 /iims/login）
# ⑦ 服务端自检（可选；退出码 0 健康 / 1 有异常，供脚本当门禁）
docker compose exec iims python -m iims_server self-check
```

**功能抽样**（对照附录 B 本次更新内容挑重点）：

| 抽样 | 途径 | 期望 |
| --- | --- | --- |
| 手动跑一轮「一键巡检」 | 项目页 | 报告正常产出，HTTP / 数据库 / 主机三分区齐全 |
| 门户工作台三卡 | 首页 | 待办 / 告警 / 系统消息正常聚合渲染 |
| 巡检历史 | 历史报告页 | 轮次表能看到刚跑的这轮（含全部状态） |
| 定时链路 | `docker compose logs iims \| grep 定时` | 次日能看到「定时巡检已启动 / 完成」 |
| 新增巡检分区 | 报告页 | 表空间明细 / 慢 SQL 归因按本次版本出现 |
| 运行日志 | `<数据目录>/logs/iims-server.log` | 无持续刷屏的异常栈 |

---

## 6. 回滚

**红线先行**：新版跑过迁移后，库 schema 就高于旧程序支持版本——旧程序**拒绝启动**
（显式 migrate 退出码 1；起服时 init 同样拦截 → 容器重启循环）。所以回滚的正确顺序是
**停服 → 恢复备份库 → 指回旧版本镜像 → 起服**，任何一步颠倒都会撞上降级保护。

```bash
cd /opt/iims

# 1) 停服
docker compose down

# 2) 恢复备份库（数据目录是宿主机 bind mount，直接文件操作；把"新版库"改名留档，不要删）
cd /mnt/disk1/work/psp/iims/iims-data        # = .env 的 IIMS_DATA_HOST_DIR
mv iims.db "iims.db.new-schema-$(date +%Y%m%d-%H%M%S)"
mv iims.db-wal "iims.db-wal.new-schema-$(date +%Y%m%d-%H%M%S)" 2>/dev/null || true
mv iims.db-shm "iims.db-shm.new-schema-$(date +%Y%m%d-%H%M%S)" 2>/dev/null || true
cp "$BACKUP_DIR/iims.db" iims.db
#   reports/ 与 logs/ 是按日磁盘文件，不动；secret.key 不动（同一把密钥，指纹核对即可）

# 3) 指回旧版本镜像（三选一）
#    a) 升级时 bump 过 IIMS_VERSION、旧镜像 tag 还在（最常见）：
#         .env 里 IIMS_VERSION=<旧版本>
#         docker compose up -d          # ← 不带 --build！带 build 会用新源码覆盖旧 tag
#    b) 旧镜像不在：拿旧版本 tarball 重走 §4.1（IIMS_VERSION 指回旧版本再 build）
#    c) 路线 B：.env 指回旧版本 → docker compose pull → docker compose up -d

# 4) 验证：doctor 全过 + 密钥指纹与 §3.1 记录一致 + 登录冒烟
docker compose up -d
docker compose exec iims python -m iims_server doctor
```

> 当前 compose 用**宿主机目录 bind mount**（`IIMS_DATA_HOST_DIR` / `IIMS_SECRET_HOST_DIR`），
> 所以恢复是宿主机文件操作。若某套环境用的是 named volume（prod-deploy.md §9 的旧示例），
> 按那份文档的临时容器卷替换法操作。

---

## 7. 更新场景故障排查速查

| 现象 | 排查 | 处置 |
| --- | --- | --- |
| `pull` 报 manifest unknown | `.env` 的 `IIMS_VERSION` 写了没发布的 tag；或镜像名不是 `psp/iims`（注意 `build_and_push.sh` 默认名是 `psp/psp-iims`） | 确认 Jenkins 已产出该 tag；镜像名以 compose 引用为准 |
| 容器重启循环，日志「数据库 schema 版本为 X，高于本程序支持的 Y」 | 降级保护触发 | 升级场景：`.env` 的 `IIMS_VERSION` 指错了旧版本，改回新版本；回滚场景：还没恢复备份库，先做 §6 第 2 步 |
| `docker compose run … migrate` 前台不退出、一直占着终端 | entrypoint 忽略传入参数、把服务起起来了 | 用 `--entrypoint python` 显式覆盖（§4.3），Ctrl+C 停掉误起的那份 |
| 起 `/healthz` 200 但 `/readyz` 503 | `docker compose exec iims python -m iims_server doctor` | 看哪项 ✗：目录不可写 / 密钥权限 / 库 schema 未迁移（`IIMS_AUTO_INIT=0` 且没显式迁移时典型） |
| 迁移退出码 1 | 看输出的人话（不是 traceback） | 单事务整段回滚，修复原因后重跑；**绝不手工改 `schema_version` 表** |
| 登录后 303 回登录页 | `docker compose exec iims grep IIMS_COOKIE_SECURE /proc/1/environ` | 内网 HTTP 必须 `IIMS_COOKIE_SECURE=0` |
| 入口看板显示失败态 | `IIMS_NGX_LITE_DIR` 挂载目录是否真实存在、有无 `access.jsonl` | 目录缺失 = lite 源不可用（页面如实失败，不显示 0）；`.env` 显式写 `IIMS_NGX_LITE_DIR=`（空）可关闭 lite 源 |
| 其余通用问题 | prod-deploy.md §6 故障排查表 | — |

---

## 附录 A：schema 迁移全表（0001–0036）

> 更新前后用 §3.1 / §5 的命令各查一次 `max(version)`，即可知道本次实际新增了哪些迁移。
> 编号 13 / 14 是**历史空号**（曾规划未落库），不是缺迁移。

| 版本 | 名称 | 版本 | 名称 |
| --- | --- | --- | --- |
| 1 | identity（身份 / 用户 / 会话） | 19 | alert_rules_two_levels（告警规则两级覆盖） |
| 2 | projects（项目 / 成员 / 审计） | 20 | schedule_frequency（定时频率） |
| 3 | monitoring（主机台账） | 21 | notify_suppression（通知抑制） |
| 4 | host_credential（SSH 凭据） | 22 | flink_cdc（Flink CDC 巡检） |
| 5 | host_enabled_and_override（启停 + 主机级覆盖） | 23 | rocketmq_inspection（RocketMQ 巡检） |
| 6 | schedule（定时调度） | 24 | k8s_inspection（K8s 集群巡检） |
| 7 | host_override_port（覆盖加端口） | 25 | cmdb（资产台账） |
| 8 | host_credential_port（项目级端口） | 26 | weekly_report_email（周报定时邮件） |
| 9 | inspection_run（巡检轮次） | 27 | log_monitor（日志监控） |
| 10 | item_result（巡检项结果） | 28 | system_health（服务端自监控） |
| 11 | inspect_schedule（一键巡检定时） | 29 | ops_todo（运维待办） |
| 12 | host_agent（agent 上报） | 30 | ops_todo_notify（待办通知） |
| 15 | slow_sql_history（慢 SQL 历史） | 31 | api_token（OpenAPI Token） |
| 16 | slow_sql_instance_text（慢 SQL 实例文本化） | 32 | api_call_stats（接口调用聚合） |
| 17 | smtp_and_alert_rules（SMTP + 告警规则） | 33 | sync_reconciliation（数据同步对账） |
| 18 | metric_timeseries（指标时序） | 34 | ai_interpretation（AI 解读缓存） |
| — | — | 35 | ai_slow_sql_advice（慢 SQL AI 建议） |
| — | — | 36 | user_default_project（首页默认项目） |

## 附录 B：本次更新内容示例（1.1.6，以 `git log` 为准）

> 用途：给 §5 的功能抽样提供对照。每次发版更新本附录，或单独成 CHANGELOG。

- **首页门户工作台**：待办 / 告警 / 系统消息三卡 + 默认项目聚焦或平铺（迁移 0036）
- **巡检历史**：历史报告页升级为轮次表（全部状态）+ 按日筛选
- **二级导航两行分组**：4 组 16 入口
- **大模型 AI 解读**：gateway + 报告摘要 + 告警/待办解读；**默认关闭**（`IIMS_LLM_BASE_URL` 空 = 全站 AI 关闭）
- **慢 SQL AI 归因分析**：模板归因 + AI 建议幂等缓存（迁移 0035，默认关闭）
- **数据库表空间统计**：MySQL / Doris 表记录数与存储空间随巡检采集 + Web 一览页
- **数据同步对账**：MySQL→TDSQL-C（DTS）每日库侧对账（迁移 0033，项目级时刻默认 03:30）
- **接口调用分析**：夜间跑批聚合 + 看板（迁移 0032，每日 03:10）
- **日志监控 / 入口看板筛选增强**：应用与日内时间段筛选（含 `DATE_FORMAT` 单 `%` 静默失败修复）
- **修复**：巡检落库把慢 SQL 时间字段转 ISO 文本——此前 datetime 不可序列化会炸掉整轮落库（数据正确性修复，升级后值得重点验证一轮巡检）
- **资源**：容器内存上限 4g → 2g

## 附录 C：本次更新涉及的可选环境变量

> 全部**不配置 = 对应功能关闭**，不影响升级与既有功能；按需在 `.env` 追加（只对 compose
> 里写成 `${…}` 的键生效，加了 compose 没引用的键不会报错也完全没作用）。**2026-11-22 起
> `IIMS_LLM_*` / `IIMS_AI_ADVICE_ENABLED` / `IIMS_SELF_NOTIFY_WEBHOOK` 已在 compose
> environment 里写好 `${…}` 透传**，直接追加 `.env` 即生效；改完需 `docker compose up -d`
> 重建容器（gateway 虽按调用时读 env，但容器进程的环境在启动时定型）。

| 变量 | 默认 | 用途 |
| --- | --- | --- |
| `IIMS_LLM_BASE_URL` / `_API_KEY` / `_MODEL` / `_TIMEOUT_SECONDS` / `_REDACT_PROFILE` | 空 = 全站 AI 关闭 | 大模型 provider **唯一一套配置**（2026-11-22 统一）：AI 解读（报告摘要 / 告警待办解读）与慢 SQL AI 建议共用，OpenAI 兼容接口；脱敏档默认 `public` |
| `IIMS_AI_ADVICE_ENABLED` | `0` | 慢 SQL AI 建议的独立闸门（每轮出网，默认关）；须同时配置上行 `IIMS_LLM_*` 才生效。原 `IIMS_AI_ADVICE_ENDPOINT/_API_KEY/_MODEL/_TIMEOUT` 已删除（配置收编进 `IIMS_LLM_*`） |
| `IIMS_SELF_NOTIFY_WEBHOOK` | 空 = 降级纯落库 | 服务端自监控的飞书推送通道 |
| `IIMS_NGX_LITE_DIR` / `APP_LOG_DIR` | compose 默认 `/app/log`（`:ro`） | 入口看板 lite 数据源；目录缺失 = lite 不可用，不影响其它功能 |

其余环境变量速查见 [`prod-deploy.md`](prod-deploy.md) §8。
