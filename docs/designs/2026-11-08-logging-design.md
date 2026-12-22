# 服务端日志体系 —— 设计文档

- 日期：2026-11-08
- 主题：为 `iims_server` 补齐运行日志的统一配置与关键链路埋点（标准库 `logging`，不引入新框架）
- 状态：已实施（2026-11-08，S1/S2/S3 全部落地；§6 表已按实际改动范围修订）

## 1. 背景与现状诊断

**结论先行：本仓库的日志"埋点"已基本齐全，缺的是最后一公里——没有任何一处配置。**

| 层 | 现状 |
| --- | --- |
| `iims_server`（服务端） | 21 个模块统一用 `logging.getLogger(__name__)` + 中文消息（`executor.py` / `scheduler.py` / `notify.py` / `alert_engine.py` / `timeseries.py` / `agent_collect.py` 等），但**全仓没有一处 `basicConfig` / `dictConfig` / handler 配置** |
| `iims/core`（巡检层） | 零日志——刻意的分层：结论/失败原因全部作为**数据**（`verdict` / `messages`）落库进报告，"表为唯一权威" |
| `iims/ui`（桌面端） | 无日志，v1.0 起冻结 |
| `iims_server/cli.py` | `print` 面向用户，合理 |
| `audit_log` 表 | 已有业务审计（谁在什么时候改了什么配置，365 天保留，页面可查）——与运行日志是两个东西 |
| agent 主机侧 | 已有自己的通道（`journalctl -t iims-agent` 或 `grep iims-agent /var/log/messages`），口径是"值得看的才写" |

"没有任何配置"在当前部署形态下的真实后果（`iims_server/web/app.py` 顶部注释表明这是**刻意预留的接插件**：
"没人配置 logging 时静默、配置了就出得来"）：

- uvicorn 默认只配置它自己的 `uvicorn.*` loggers，不碰 root logger。于是 `iims_server.*` 的
  **INFO / DEBUG 全部被静默丢弃**，只有 WARNING 及以上经 `logging.lastResort` 落到 stderr——
  且是**裸消息**：无时间戳、无级别、无 logger 名。
- 这些 stderr 被容器的 json-file driver 收走（100m × 3 轮转，见 `docker-compose.yml`），
  所以排障只能靠 `docker compose logs | grep`，且**只有错误能看见**。
  "调度器今天早上有没有触发？巡检跑了多久？通知发没发出去？"这类问题目前日志里查不到——
  `scheduler.py` 的 `_logger.info("定时采集调度器已启动…")`、`timeseries.py` 的
  "时序数据写入完成"、`agent_collect.py` 的"已受理上报"在生产里根本不会出现。

所以本方案不是"引入日志框架"，而是三件事：**补配置 + 补关键埋点 + 把约定写进文档**。

## 2. 范围与非目标

**范围**：`iims_server` 的运行日志（配置 + 埋点 + 文档）。核心改动约一个新文件、`cli.py` 两处接线、
若干既有模块补几行 INFO。

**非目标（明确不做）**：

1. **不引入第三方日志库**（loguru / structlog 等）。标准库 `logging` 对单进程单 worker 的规模足够；
   真要接集中式日志（Loki / ELK），那是 Docker logging driver 层的运维动作（换 driver 即可），不进代码。
2. **不做结构化 JSON 日志**、request-id 中间件、contextvars 上下文过滤器。单 worker 下链路靠
   run_id / 项目 slug 的消息内插即可还原；真需要时二期再加，不留半成品抽象。
3. **不动 `iims/core`**：core 的失败已全部转成 `messages` / `fail` 落库进报告（数据即日志的载体），
   另加日志价值低，还破坏"纯层无副作用"的姿态。真有需要时按 `secretstore` 先例逐点加 DEBUG。
4. **不动桌面端**（`iims/ui` 冻结）。
5. **不把日志写进 SQLite**：日志是诊断流；进库会与 WAL 下大 DELETE 长锁阻塞读的老问题搅在一起。
6. **不替代 `audit_log` 表**（详见 §8）。

## 3. 设计原则（五条）

1. **延续既有接插件姿态**：模块内 `getLogger(__name__)` + 中文消息不动，只在装配期"配置了就出得来"；
   未配置时行为与今天完全一致（INFO 静默、WARNING 走 lastResort）。21 个模块的既有日志调用
   **零改动即可生效**。
2. **配置命名空间，不配置 root**。只给 `iims` 这棵 logger 树（覆盖 `iims_server.*` 与 `iims.core.*`）
   挂 handler：root 挂 INFO 会把 urllib3 / requests 等三方噪音一起放出来，还会跟 pytest 的日志
   夹具打架。uvicorn 自己的 logger（含 access log）保持 uvicorn 现状，由 CLI 既有 `--log-level` 管。
3. **审计与运行日志不合并**（详见 §8）。
4. **安全红线**（详见 §7）：密码、密钥、令牌、cookie 等绝不进日志。
5. **容器走 stderr、非容器可选文件**：不双写。Docker json-file driver 已有轮转，文件 handler
   只服务 systemd / 裸机部署。

## 4. 总体设计

```
iims-server serve（唯一生产入口，Docker ENTRYPOINT 即它）
  └─ _cmd_serve()
       └─ logging_setup.configure(level=args.log_level, file_path=IIMS_LOG_FILE)
            ├─ StreamHandler(stderr)                       ← 始终挂
            └─ RotatingFileHandler（10MB × 5，UTF-8）      ← 仅 IIMS_LOG_FILE 非空时
       └─ uvicorn.run(..., log_level=args.log_level)        ← uvicorn 自家 logger，现状不动
```

- 配置目标是**两棵 logger 树的根**：`logging.getLogger("iims_server")` 与 `logging.getLogger("iims")`。
  两个顶层包名**不同树**（`iims_server.*` 并不是 `iims` 的子节点），所以必须挂两处；同一份
  handler 实例挂在两边，同一条记录只经过其中一棵树，不会双写。两根都设 `propagate=False`。
- 格式统一为 `%(asctime)s %(levelname)s [%(name)s] %(message)s`（消息体保持中文，含既有
  `%s` 内插的 run_id / 项目 slug / IP 等上下文）。
- 环境变量（沿用"按调用时读取环境变量"的仓库惯例，不做模块级固化）：

| 变量 | 默认 | 语义 |
| --- | --- | --- |
| `IIMS_LOG_LEVEL` | `info` | `iims_server` / `iims` 命名空间的输出级别（`serve` 的 `--log-level` 压过它，uvicorn 与应用共用一个值）；排障时设 `debug` |
| `IIMS_LOG_FILE` | 未设置 | 完整日志文件路径；未设置 = 只走 stderr |

- `docker-compose.yml` **设** `IIMS_LOG_FILE=/var/lib/iims/logs/iims-server.log`
  （2026-11-08 用户决议：日志要落宿主机文件——数据卷把宿主机 `${IIMS_DATA_HOST_DIR}` 挂在
  `/var/lib/iims`，宿主机直接看 `<数据目录>/logs/`；stderr 双写保留，`docker compose logs`
  与 json-file 轮转照常），并透传 `IIMS_LOG_LEVEL`；systemd / 裸机部署同样在 env 里指到文件。

## 5. S1 基建：`iims_server/logging_setup.py`

新模块，对外只暴露一个函数，约 60 行：

```python
def configure(*, level: str = "INFO", file_path: Path | None = None) -> None:
    """给 `iims` 命名空间配置 handler。幂等：重复调用先摘掉旧 handler 再挂新的。"""
```

行为细则：

1. **幂等**：模块内记录已挂的 handler 引用，重复 `configure()` 先移除再挂——测试重复装配、
   进程内多次调用都不产生双份输出。
2. **格式**：`%(asctime)s %(levelname)s [%(name)s] %(message)s`，日期格式 `%Y-%m-%d %H:%M:%S`。
3. **文件 handler**：`RotatingFileHandler(file_path, maxBytes=10MB, backupCount=5,
   encoding="utf-8", delay=True)`；父目录不存在则创建。
4. **级别解析**：与 `logging.getLevelNamesMapping()` 对齐，非法值回退 `INFO` 并打一行
   WARNING（此时必然走 lastResort，可见）。
5. **不碰 root、不碰 uvicorn 的 logger**、不调 `logging.captureWarnings`。
6. 模块 docstring 写明 §7 安全红线。

**接线点只有一处**：`iims_server/cli.py` 的 `_cmd_serve()`，在 `uvicorn.run` 之前调用；
CLI 现有 `--log-level` 同时喂给本函数与 uvicorn（现在它只管 uvicorn 自家 logger）。

**刻意不在 `create_app()` 里配置**：测试会大量创建 app，跟着配置会产生噪音并改变既有
测试输出姿态；`asgi.py` 直跑 uvicorn 的路径保持"未配置 = 静默"，`server-ops.md` 注明
生产一律走 `iims-server serve`（Docker ENTRYPOINT 本来就是它）。

## 6. S2 埋点：把关键链路补成 INFO

验收标准一句话：**任意一轮定时巡检，从"到点触发"到"报告落盘 + 通知发出"，只看日志就能拼出完整链路。**

已有埋点（S1 配置后立即生效，**不用改**）：调度器启动/关停、**定时巡检到点启动（run_id）**、
定时采集失败与"执行器忙跳过"、时序写入完成/失败、agent 令牌生成/吊销/受理上报、告警检测聚合
结果（检查/触发/通知/抑制）、各类 exception。

实施时核实后的**新增**埋点（比初稿预估少——大半关键 INFO 早就打好，只是被丢弃看不见）：

| 模块 | 新增埋点 | 理由 |
| --- | --- | --- |
| `executor.py` | 轮次开始（run_id / 项目 / kind）、轮次完成（结论 / 检查数 / 失败数 / 耗时）、被用户停止 | 起止现在只有失败才打；正常轮次完全不可见，无法回答"今早巡检跑了多久" |
| `scheduler.py` | 定时采集完成汇总（N 个项目、主机成功 / 失败数） | 逐项目触发已有 INFO（`runs_due` 的"定时巡检已启动"），采集侧缺一条收口汇总 |
| `notify.py` | 通知已发出 / 被抑制窗口跳过（含原因） | 现在只有失败分支（exception/warning）；"没发"的原因安静得像没这回事。"正常轮次不推送"是每天稳态，**刻意不打**（会刷屏） |

`email_notify.py` **不需要改**：发送失败已有逐次尝试的 warning/exception；成功路径的可见性由
`notify.py` 的 outcome INFO（轮次通知）与 `alert_engine` 的聚合 INFO（阈值告警）覆盖。

**不打**的：`routes_*` 的配置变更类写操作——它们已有 `audit_log` 审计行（可查询、有保留策略、
页面可看），日志里重复打只是噪音；只在审计覆盖不到的地方（配置包导入、测试通知）打。

## 7. 安全红线

**密码、密钥、令牌、cookie、Authorization、webhook / SMTP 密码绝不进日志。**

- 密钥只允许打指纹（`core_secrets.key_fingerprint`，`doctor` 与 `secretstore` 的既有先例）。
- agent 令牌明文只在生成那一次响应里出现，日志一律不打（令牌本体只存 sha256）。
- SSH 凭据、数据库密码解密后只在内存用一次，不落任何日志参数。
- 这条写进 `logging_setup.py` 的模块 docstring 与 `docs/dev/pitfalls.md`；评审时按红线检查
  新增日志调用的参数。

## 8. 与既有机制的关系

| 机制 | 职责 | 与运行日志的边界 |
| --- | --- | --- |
| `audit_log` 表 | 业务审计：谁在什么时候对哪个对象做了什么写操作（user_id / ip / action，页面可查，365 天保留） | 互不复制：审计答"谁改的"，日志答"程序发生了什么"。定时轮次无操作者的例外口径不变 |
| 通知（飞书 / 邮件） | 面向人的异常播报，"只报忧、只推最新一轮" | 通知是产品行为，日志是诊断流；发送结果本身按 §6 落 INFO |
| agent 主机侧日志 | 主机侧脚本自己的通道（`journalctl -t iims-agent`） | 两端各自记录，服务端日志只记服务端视角（受理/下发） |
| Docker json-file | 容器部署的日志持久化与轮转（100m × 3） | 保持现状；接集中式采集时改 driver，不改代码 |

## 9. 测试策略

- `logging_setup` 单元测试（`tests/test_server_logging_setup.py`）：
  - 幂等性：连续 `configure()` 两次，命名空间上只有一份 handler；
  - 级别生效：`IIMS_LOG_LEVEL=DEBUG` 时 DEBUG 记录出站，默认 INFO 时被滤掉；
  - 文件输出：`IIMS_LOG_FILE` 指向临时目录时产生文件、内容含时间戳与级别；
  - **姿态钉子**：未调用 `configure()` 时，INFO 记录不落到任何 handler（钉住"未配置 = 静默"
    的既有接插件姿态，防止将来有人顺手在 `create_app` 里加配置）。
- **conftest 不全局配置 handler**：测试继续静默；显式测日志的用例自挂临时 handler 与临时目录
  （遵守"落盘测试先重定向数据目录"，AGENTS.md §2 第 3 条）。
- 离线全部可跑，不发网络请求（现有约束不变）。

## 10. 实施分期与文档同步

| 期 | 内容 | 涉及 |
| --- | --- | --- |
| S1 | `logging_setup.py` + `_cmd_serve` 接线 + `IIMS_LOG_LEVEL` / `IIMS_LOG_FILE` + compose 透传 + 单测 | 新文件、`cli.py` 两处、`docker-compose.yml` 两行 |
| S2 | §6 埋点表（4 个文件各几行） | `executor.py` / `scheduler.py` / `notify.py` / `email_notify.py` |
| S3 | 文档同步 | `docs/dev/server-ops.md`（"怎么看日志"小节改写：新 env 的语义、生产排障 SOP、
  生产一律走 `iims-server serve` 的说明）；`docs/dev/pitfalls.md`（安全红线 + "只配 `iims`
  命名空间不配 root"的原因）；本文档登记进 AGENTS.md 子文档表 |

回滚：纯增量，未配置时行为与今天完全一致；出问题删掉接线两行即回到现状。
