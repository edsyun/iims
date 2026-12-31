# 大模型 AI 解读（gateway + S1 报告摘要 + S2 页面点按）——设计（规格）

- 日期：2026-11-19（**已实现并合入本工作树**，随实现回写）
- 来源：调研规划稿 `docs/_archive/2026-12-21-process/plans/2026-11-18-llm-aiops-planning.md`（`../_archive/2026-12-21-process/plans/2026-11-18-llm-aiops-planning.md`）
  （驱动提示词 `docs/_archive/2026-12-21-process/prompts/2026-11-18-llm-aiops-planning-prompt.md`（`../_archive/2026-12-21-process/prompts/2026-11-18-llm-aiops-planning-prompt.md`））；
  D1 已由决策人拍板立项（2026-11-19），近期档三件套落地。
- 定位：**AI 只做解读层**——输入已判定的结构化事实，输出中文解读文本；绝不参与
  verdict / 阈值判定，绝不写回巡检/告警/待办的任何判定字段。

---

## 1. 决策记录（D1–D9 落地表）

| # | 议题 | 落地值 | 状态 |
| --- | --- | --- | --- |
| D1 | 是否立项 | **立项**，近期档三件套 | ✅ 拍板（2026-11-19） |
| D2 | API key 存放 | 环境变量 `IIMS_LLM_*` 先行（照自监控 D1 先例）；全局凭据存储 v1.3 统一收编 | ✅ 按推荐档落地 |
| D3 | 脱敏档位 | 默认 `public` 保守档；`internal` 手动切（内网部署）；两档结构性剥凭据键 | ✅ 按推荐档落地 |
| D4 | 知识库形态 | 不在本期；近期唯一动作=待办关闭引导文案（中期随知识库一期评估） | ⏸ 待拍板（中期） |
| D5 | S1 生成时机 | **修正为 worker 同步生成**（规划稿原推荐 c/a）——见 §2.1 理由 | ✅ 落地（含修正说明） |
| D6 | S2 是否进通知 | **不进**；页面点按 + 24h 同键缓存 | ✅ 按推荐档落地 |
| D7 | 内网模型选型 | gateway 与 provider 无关（OpenAI 兼容），选型不影响本期实现；真机 PoC 待做 | ⏸ 待拍板（真机 PoC 前置） |
| D8 | 开关粒度 | 全局 env 先行；项目级后续按需 | ✅ 按推荐档落地 |
| D9 | 成本护栏 | 公网形态才需要；首版不做（内网优先 + 24h 缓存 + 默认关闭已构成基本护栏） | ⏸ 待拍板（公网部署前） |

**D5 修正理由**（对规划稿 §4.6 推荐的偏离，实现期探查后拍板）：报告写盘在 worker
`_write_report`（executor.py:624），重建视图 `read_run_report`（executor.py:1205）与当轮
**共用 `core.report.render_html`**——只有 worker 时机能把摘要烘进自包含 HTML 文件
（分享到飞书/微信的那份就带摘要）；规划稿推荐的 c（cron）无法注入静态文件、
a（打开时惰性生成）与「磁盘自包含文件 + iframe 沙箱」的既有模型冲突。
代价 = 启用后每轮 +LLM 超时上限（默认 30s），期间 `INSPECTION_LOCK` 持有——与
`AGENT_REPORT_WAIT_SECONDS`（≤90s，executor.py:85-93 注释）同款已接受的取舍；
未配置（默认）则零影响。

### 1.1 统一改造记录（2026-11-22）

慢 SQL AI 建议原来自带的 HTTP 客户端与 `IIMS_AI_ADVICE_ENDPOINT/_API_KEY/_MODEL/_TIMEOUT`
第二套配置已删除，`iims_server/llm/` 改走本 gateway——**全仓 provider 配置只剩
`IIMS_LLM_*` 一套**；`IIMS_AI_ADVICE_ENABLED` 保留为 C 形态独立闸门（每轮出网，默认关）。
`chat()` 为此加了 keyword-only 的 `temperature` / `max_tokens` 覆盖参数（默认 0.2 / 700，
S1/S2 逐字节不变；慢 SQL 建议传 `temperature=0`、`max_tokens=None`——批量 JSON 数组不套
700 截断）。改造动机：两套端点语义不同（完整 URL vs base URL）曾误导配置、导入期固读
与「按调用时读」约定冲突、HTTP 出口重复实现。

**同日追加（2026-11-22 晚，迁移 0038）**：provider 配置升级为**页面优先、env 兜底**
（供应商/模型清单入库 + 模型设置页 + 项目级选择），本模块保持 env-only 原语不动，
装配单点在 `llm_settings.resolve_config`；`LlmConfig` 新增 `api_format`（OpenAI 兼容
+ Anthropic Messages 双格式分派）与 `max_output_tokens`（模型条目「最大输出 Token」
在 `max_tokens=None` 链路生效；Anthropic 路径缺省兜 `ANTHROPIC_DEFAULT_MAX_TOKENS=4096`
补协议必填）。语义与差异清单见
[`docs/designs/2026-11-22-llm-provider-settings-design.md`](2026-11-22-llm-provider-settings-design.md)；
D2 拍板的「全局凭据存储」由该迁移落地（API Key 密文 AAD 绑 provider 行 id + `"__global__"`）。

## 2. 模块与数据流

```
S1（每轮一次，worker 收尾、写报告之前）
  executor._worker
    └─ ai_advisor.generate_run_summary(slug, run_id, result=…, hosts=…, trend_history=…, conn=…)
         ├─ llm_gateway.config()                 # env 现读；None → 返回 None（零网络）
         ├─ _run_summary_context(...)            # 装配原始上下文（§2.3）
         ├─ llm_redact.redact(context, profile)  # 脱敏（§3）
         ├─ llm_gateway.chat(system, user)       # 唯一 LLM 出口（§2.4）
         └─ dao/ai_interpretation.save(...)      # 追加缓存行（kind='run_summary', ref_key='run:<id>'）
    └─ _write_report(..., ai_summary=payload)    # 烘进自包含 HTML
  /runs/<id>/report（read_run_report）
    └─ _ai_summary_payload_from_run(...)         # 从缓存行还原同一区块

S2（页面点按，随时）
  告警详情页 / 待办列表行内 <details>
    └─ POST /projects/{id}/ai/interpret {kind, ref_id}   # routes_ai.py，VIEW_REPORTS + CSRF
         └─ ai_advisor.interpret_alert / interpret_todo
              ├─ dao latest_for_key            # 24h 新鲜 → 直接返回缓存
              ├─ llm_gateway.config()          # None → unavailable（不落缓存行）
              ├─ 上下文 = 本条 + 同键历史（dao list_same_key，resolve_note 语料）
              ├─ redact + chat + save          # 同 §2.1 公共路径
```

### 2.1 S1 上下文（`_run_summary_context`，原始、装配后过 redact）

- `verdict`：**复述 executor 的既有口径**（各分区 fail 数求和，executor.py:387-391；
  主机不进整轮 verdict），不新造第二份判定；
- `counts`：应用/数据库（`_verdict_counts`，warn 口径 = http 的 `warning` 布尔 ∪ db 的
  `warnings` 列表）+ 主机（collect 的 total/ok/warn/unseen）+ Flink/RocketMQ/K8s
  （`_cluster_counts`，fail/attention/warning 与 `_payload_totals` 同形）；
- `fail_items` / `warn_items`：逐对象 messages/warnings，各截 10 条（截断置
  `fail_items_truncated`）；
- `host_attention`：`host_verdict`（`core/host_thresholds` 唯一来源）判 bad/watch/unknown
  的主机 + summary；
- `cluster_attention`：三家族 verdict=fail 或 severity critical/warning 的链路/集群卡；
- `cert_warnings`：`cert_days_left ≤ warning 档`（唯一来源
  `dao/alert_rules.DEFAULT_THRESHOLDS`，缺档整段跳过）；
- `previous_run`：`trend_history[0]`（最近一次已完成轮次统计，给模型"变好/变坏"参照）；
- `stopped`：布尔。

### 2.2 S2 上下文

- 告警：本条字段（ip/metric/metric_label/value/threshold/level/status/triggered_at）
  + `list_same_key`（同 ip+metric，排除自身，最新 5 条）；
- 待办：本条字段（kind 中文标签/object/title/detail/status/首末发现时刻）
  + 同键 resolved 行的 `resolve_note`（**独家语料管道**：规划稿 §0.5——
  「这个问题当时实际怎么处理的」；public 档被剥、internal 档完整，见 §3）。

### 2.3 提示词（`ai_advisor` 内常量，边界全写在 system 里）

只基于给定数据、绝不编造、绝不给自动化执行指令、中文分点、纯文本输出；
S1 ≤200 字（管理层摘要）、S2 ≤300 字（原因 + ≤3 条建议）。

## 3. 脱敏口径（`llm_redact`，两档唯一来源）

| 处理 | `public`（默认，公网/未知 provider） | `internal`（内网 vLLM/Ollama，手动切） |
| --- | --- | --- |
| 凭据类键（password/token/secret/api_key/credential/webhook/authorization/session/cookie/csrf/auth…**子串不区分大小写**） | 剥除 | 剥除 |
| 自由文本键（messages/warnings/fail_reasons/alerts/actions/notes/note/resolve_note/detail/title/error/…） | **整体剥除**（k8sgpt `--anonymize` 已证明日志文本遮不住内网信息——保守档直接不给） | 保留 |
| 对象名键（ip/name/object/source_key/scope_id/host/cluster_name/link_name） | **代称化**（主机-01 / 对象-02…，别名映射只留本次调用内存，用完即弃） | 保留 |
| 数值/verdict/metrics/时间戳/计数 | 保留 | 保留 |

- 遍历保序 → 同一输入恒得同一别名（测试钉住）；入参绝不原地改动；
- `IIMS_LLM_REDACT_PROFILE` 未知值回落 `public`；
- **D3 的代价如实入测**：public 档下 S2 拿不到 resolve_note 语料——S2 建议质量在
  internal（内网）档才完整；这是「公网保守」的刻意取舍，不是缺陷。

## 4. 缓存与保留（迁移 0034 `ai_interpretation`）

- 追加型：同键每次生成插新行，读侧取最新（`(scope, kind, ref_key, id)` 索引）；
- kind 闭集 `run_summary / alert / ops_todo`，status 闭集 `ok / unavailable`；
- **S2 24h 新鲜度**（`ai_advisor.CACHE_FRESH_HOURS`）：ok 与 unavailable 行同样生效——
  生成失败也不刷模型接口；未配置**不落缓存行**（配置到达后立即可用）；
- S1 每轮一行（`ref_key="run:<id>"`，**刻意无外键**——与 ops_todo.last_run_id 同款取舍，
  轮次清理后重建拿不到行 → 区块整体不出现，与 flink/rocketmq 分区同款取舍）；
- retention **两处登记**（`RETENTION_DAYS` + `_TABLES`，90 天，时间列 `created_at`）；
- 未实现为落库的内容：别名映射（内存用完即弃）、API key（env 即用即逝）。

## 5. 失败降级（单向降级，照 `timeseries.collect_and_store_timeseries` 模板）

| 场景 | 行为 |
| --- | --- |
| 未配置（`BASE_URL` 空） | S1 返回 `None` → 报告区块整段不出现、**输出与旧版逐字节一致**；S2 返回 `unavailable` 载荷（中文原因），不落缓存行 |
| 配置了但 gateway 失败（七类原因：未配置/不可达/超时/认证失败/配额耗尽/返回格式错误/接口错误） | 写 `unavailable` 缓存行；报告/页面显示「AI 解读不可得：原因」；**不重试** |
| 编排层自身异常 | 只记日志；S1 返回 None（区块不出现）、S2 折成 `ok:False` 的中文原因（路由层兜底，绝不满 500） |
| 模型不可达期间巡检 | 巡检/告警/待办/报告主链路**零影响**（`generate_run_summary` 全兜底，调用点裸调） |

gateway 细节：OpenAI 兼容 `POST {base}/chat/completions`（`stream=false`、
`temperature=0.2`、`max_tokens=700`）；`_TRANSPORT` dict 注入点（k8s_client 先例）
供测试离线；API key 只进 `Authorization` 头，日志只记异常类名。

## 6. Web 端点与页面

- `POST /projects/{project_id}/ai/interpret`（`routes_ai.py`，唯一端点）：
  body `{kind: 'alert'|'ops_todo', ref_id}`；CSRF = `X-CSRF-Token` 头优先、
  body 字段兜底（routes_alerts `_csrf_from` 同款）；权限 `VIEW_REPORTS`
  （viewer 是解读主要受众；成本双闸 = 默认未配置 + 24h 缓存）；响应
  `{ok, cached, status, content, reason, model, generated_at}`，错误折成
  `{ok: False, reason}` 绝不满 500；**不写审计**（纯缓存写入，非状态变更）；
- 告警详情页（`alert_detail.html`）：「AI 解读」卡片 + 按钮，fetch JSON 就地渲染；
- 待办列表页（`todos.html`）：行内 `<details>` 懒加载展开（slow_sql_detail 的
  fetch→innerHTML 模式），首次展开才请求；
- 两处文案统一「AI 生成 · 仅供参考」标识 + 不可得原因原样展示；
- D6：解读**不进**飞书/邮件通知链路。

## 7. 报告区块规格（`core/report.py`）

- `render_html` / `write_html_report` 各加 keyword-only/末尾 `ai_summary: dict | None = None`，
  现有调用方（桌面端 / CLI 位置调用）零破坏；
- 位置：健康评分区之后、趋势对比区之前（首屏可读）；
- **None / 空载荷 → 整段不出现**（keyword-only「逐字节一致」守卫，flink P0 DoD ⑥ 同款；
  `.ai-summary` 样式**条件拼接**——未启用时连样式字符串都不进内联 CSS）；
- ok 形态：标题「AI 摘要」+「AI 生成 · 模型名」徽标 + 正文逐行成段（**照常转义**——
  AI 输出也是不可信输入）+ 免责脚注「仅供参考；结论与口径以本报告数据为准」；
- unavailable 形态：「AI 解读不可得：原因」；
- **绝不碰页脚字符串**（`share.py` 用两条子串正则从页脚抠「正常/异常/预警」与日期）；
- 桌面端 v1.0 冻结不受影响（参数可选、纯展示层）。

## 8. 测试策略（全部离线）

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_llm_redact.py` | 两档逐键行为、代称确定性（同值恒同代称、按前缀独立编号）、黑名单子串匹配、入参不可变、未知档位回落 |
| `tests/test_server_llm_gateway.py` | 未配置零网络、缺模型可操作报错、OpenAI 载荷形状、API key 头有无、HTTP 错误五档、非 JSON/坏形状、超时/不可达折叠、**key 绝不进日志**、profile 回落与超时解析 |
| `tests/test_server_ai_advisor.py` | S1 未配置 None/成功落缓存/public 剥 messages + 代称化/internal 保留/gateway 失败 unavailable 行/异常降级 None/主机与证书上下文；S2 未知对象/未配置不落行/成功上下文与 24h 缓存命中/过期重生成/**AI 不写回判定字段**；DAO 往返与闭集校验；**executor 端到端**（真 worker + 假引擎 + 假 chat：摘要烘进磁盘报告、重建视图还原、未配置零痕迹） |
| `tests/test_server_ai_routes.py` | 303 未登录、缺 CSRF 400、超管成功流、24h 缓存、未配置降级、ops_todo 流、未知 kind 折叠、gateway 失败折 unavailable、超管对未知项目无存在性 oracle |
| `tests/test_report_ai_summary.py` | None 整段不出现、空载荷不渲染空壳、ok/unavailable 两形态、多行成段 + 转义、`write_html_report` 透传、区块位置不进页脚 |
| 守卫跟随 | `test_server_db.py`（0034 表/索引精确集合）、`test_server_scope.py`（`INTERNAL_ALLOWED` 收 `ai_advisor.py`）、`test_server_sync_check.py`（0033 只允许向后追加）、`test_server_memberships.py`（新 DAO scope 第一参数自动扫描）、`test_server_package.py`（Qt 红线） |

## 9. 已知边界与后续

1. **D4/D7/D9 未拍板**：知识库形态（中期）、内网模型真机 PoC（模型选型）、公网成本护栏；
2. **通知附带未做**：S1 摘要随飞书/邮件通知附带（可选增强）留待后续，届时必须复用
   notify 抑制框架（§5 不建议清单第 10 条）；
3. **S3 慢 SQL / S4 日志解读 / S6 问数 / S7 报告问答**：中期/远期档，gateway 已就绪，
   按规划稿 §6 路线图推进；
4. **知识库语料管道**：待办关闭表单的「处置说明将沉淀进知识库」引导文案属中期 S5 一期，
   本期未动表单（`resolve_note` 已在自然积累）；
5. **轮次耗时**：配置 LLM 后每轮 +超时上限内的同步等待（默认 30s），`INSPECTION_LOCK`
   全程持有——与 agent 等待窗口同款取舍，已在 executor 注释与测试中固化；
6. **重建视图的 90 天边界**：缓存行过期后旧轮次重建报告不含 AI 区块（与 flink/rocketmq
   分区同款取舍，retention 注释已写明）。
