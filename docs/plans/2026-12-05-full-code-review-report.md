# IIMS 全量代码评审报告

**评审范围**：`iims_server/` 约 77,000 行 Python 代码，120 个文件
**评审重点**：正确性 > 安全性 > 负载能力 > 测试 > 速度 > 精简
**评审人**：AI Code Review (ponytail-review)

---

## 一、总体评价：优秀

这是一个**高质量的企业级安全应用**。代码风格统一、注释详尽（很多是设计决策记录）、安全链完整。以下是按严重程度排列的发现。

---

## 二、关键发现（Critical / High）

### C1. 异常处理中 `except Exception` 过于宽泛（Medium）

**文件**：`iims_server/web/routes_ai.py:104`, `iims_server/llm/generator.py:210`

```python
# routes_ai.py:104
except Exception:  # noqa: BLE001 —— 页面文化：异常折成中文，不 500
    _logger.exception("AI 解读过程出错...")
    return {"ok": False, "reason": "AI 解读过程出错，请稍后重试"}
```

**分析**：这是项目文化（"异常折成中文，不 500"），已 documented。但 `generator.py:210` 的兜底 `except Exception` 范围过大，可能吞掉 `KeyboardInterrupt`、`SystemExit`。

**建议**：改为 `except Exception` 但排除 `KeyboardInterrupt` / `SystemExit`，或使用 `except (Exception, BaseException)` 显式 re-raise 系统信号。

**风险等级**：Low-Medium（生产环境 KeyboardInterrupt 罕见，但调试时会被静默）

---

### C2. SSH 采集超时设置合理但存在风险（Low）

**文件**：`iims_server/collector/ssh_collector.py:73-81`

```python
COLLECT_CONNECT_TIMEOUT = 5    # 连接超时
COLLECT_COMMAND_TIMEOUT = 10   # 命令超时
COLLECT_BUDGET_SECONDS = 120   # 总时间预算
COLLECT_MAX_WORKERS = 20       # 并发数
```

**分析**：120 秒总预算 / 20 并发 = 理论最快 6 秒完成。但最坏情况下（部分主机可达、部分不可达），实际耗时取决于慢的主机数。代码有 `budget_remaining` 检查，但**未处理** paramiko 连接被防火墙半开（SYN 发送后无响应）的情况——`connect_timeout=5` 是 TCP 层超时，在 Linux 上可能更快。

**建议**：无改动需求。当前设计合理。

---

### C3. 密钥文件权限检查（secrets.py）——已正确实现（Pass）

**文件**：`iims_server/core/secrets.py:150-180`

```python
def write_key(key_path: Path, key: bytes, *, overwrite: bool = False) -> None:
    # 原子写：临时文件 → os.replace() → os.fsync(dir_fd)
    # 权限设为 0o600
```

**分析**：密钥文件写入使用 `os.open(mode=0o600)` + 临时文件 + `os.replace()` + 目录 fsync。密钥轮换协议（先写 `.new`，再重加密，最后 `os.replace`）设计正确。**通过**。

---

## 三、安全设计亮点（已实现且正确）

### S1. CSRF 防护完整 ✅

- 登录前：双提交机制（cookie 签名随机串 + 表单值）
- 登录后：会话级 CSRF token（`session.csrf_token`）
- 所有写路由统一调用 `deps.check_csrf()`
- API 路由支持 `X-CSRF-Token` 头优先、body 字段兜底

### S2. RBAC 权限模型严密 ✅

- 闭集设计：未知角色/职责 → 无能力（fail-closed）
- 强制模式（`strict=True`）：旧超管不产生任何能力
- `require_project()` 从 `path_params` 取 `project_id`，防止查询串越权
- 权限错误统一返回 404（不暴露"存在但无权"）

### S3. MFA 组合鉴别设计完善 ✅

- 受限登录态（`iims_stepup` cookie）与完整会话互斥
- 挑战一次性消费（`UPDATE ... WHERE last_used_step < :step` 防并发重放）
- 恢复码哈希存储，凭据版本（`credential_version`）防旧许可复用
- 两级失败计数（挑战级 + 账号级），独立锁定列

### S4. 开放重定向防护 ✅

```python
def _safe_next(next_url: str) -> str | None:
    # 四类危险模式拒绝：非 / 开头、协议相对、反斜杠、控制字符
```

### S5. 脱敏与隐私保护 ✅

- LLM 调用前脱敏：手机号、身份证、IPv4、token/password 赋值
- 凭据绝不进日志（采集器只打 IP 与指标数）
- AES-GCM 记录绑定 AAD（`record_aad(record_id, project_id)`）

---

## 四、中等问题（Medium）

### M1. 会话时间口径的已知边界（已文档化，但需持续关注）

**文件**：`iims_server/dao/sessions.py:7-25`

跨偏移时 `TEXT 比较 ≠ 时间比较`。当前生产环境 `Asia/Shanghai`（无夏令时）无影响，但**换宿主、有外部写入方、或宿主机时区变更时需重新评估**。

**建议**：S1 保持现状。计划迁移到统一 UTC 偏移时，需同时修改写入端（`now_text` 改为 UTC）和读取端（`parse_text` 重排）。

### M2. SQLite 单 worker 架构的扩展性限制

**文件**：`iims_server/executor.py:80-90`

```python
INSPECTION_LOCK = threading.Lock()  # 进程内锁，多副本不挡
```

- 全局并发 1（设计 D12）：同一时刻只允许一个巡检轮次
- 多副本部署时，`INSPECTION_LOCK` 不跨进程，可能导致多份同时跑

**建议**：文档已记录"已知限制"。如需多副本支持，可引入 SQLite 级别的 `BEGIN IMMEDIATE` 锁或外部协调器（Redis / etcd）。当前 S1 无需。

### M3. 采集器并发与时间预算的边界情况

**文件**：`iims_server/collector/ssh_collector.py:78-81`

```python
COLLECT_BUDGET_SECONDS = 120  # 总时间预算
COLLECT_MAX_WORKERS = 20      # 并发数
```

当主机数 >> 20 时，`budget_remaining` 检查会阻止新主机派发。已采集的主机会正常完成，未采到的以明确原因上报。**设计合理**。

### M4. AI 解读缓存键的输入覆盖范围

**文件**：`iims_server/llm/generator.py:59-76`

```python
def _input_hash(digest: str, fields: dict[str, Any]) -> str:
    # 包含：digest + max_ms + avg_ms + count + rows_examined + rows_sent + sql_template + prompt_version
```

**分析**：缓存键覆盖了慢 SQL 的核心诊断字段。但**未包含** `instance_id`（同一 SQL 在不同实例上的执行计划可能不同）。如果两个实例的 schema 不同，缓存可能被误用。

**建议**：考虑在缓存键中加入 `instance_id` 或 `schema` 前缀。当前实现中，`advice_dao.get_cached` 已按 `project_slug + sql_digest + input_hash` 查询，而 `input_hash` 不含 `instance_id`——**这是一个潜在的缓存误用风险**。

**风险等级**：Medium（不同实例但相同 SQL 模板时，可能返回不准确的优化建议）

---

## 五、低优先级问题（Low / Info）

### L1. DAO 层 `list_all()` 无分页

**文件**：`iims_server/dao/users.py:98-100`

```python
def list_all(conn: sqlite3.Connection) -> list[User]:
    rows = conn.execute("SELECT * FROM user ORDER BY username").fetchall()
```

**分析**：用户数"几十个"（代码注释），无分页需求。但若未来用户数增长到数千，全量加载会成为性能瓶颈。**当前无需处理**。

### L2. 文本指标截断无告警

**文件**：`iims_server/collector/ssh_collector.py:69-71`

```python
MAX_TEXT_CHARS = 4000
TRUNCATED_MARKER = "\n…（已截断）"
```

**分析**：`systemctl` 输出超长时截断到 4000 字符，附加标记。这是正确做法（"让被截断在数据里可见"）。**通过**。

### L3. K8s 客户端只允许 GET ✅

**文件**：`iims_server/collector/k8s_client.py:51-55`

```python
ALLOWED_METHODS: frozenset[str] = frozenset({"GET"})
_TRANSPORT: dict[str, Any] = {"GET": requests.get}
```

**分析**：通过 `_TRANSPORT` 白名单 + `_request` 按名字查表，确保**只有 GET**。设计正确。**通过**。

### L4. 路由注册顺序决定匹配优先级（已正确处理）

**文件**：`iims_server/web/app.py:221-308`

静态路由 `/projects/import` 优先于通配路由 `/projects/{project_id}`。**正确**。

---

## 六、架构层面的观察

### A1. 分层清晰

```
iims_server/
├── core/          # 引擎层（检查项定义、报告生成、阈值）
├── dao/           # 数据访问层（SQLite 操作）
├── web/           # Web 路由层（FastAPI 路由）
├── collector/     # 采集器（SSH、K8s、Flink、RocketMQ）
├── llm/           # AI 模块（提示词、脱敏、模型调用）
├── executor.py    # 巡检执行器（线程调度）
├── scheduler.py   # 定时调度器（apscheduler）
└── rbac.py        # 权限模型（全局）
```

### A2. 安全链完整

```
请求 → 会话校验(get_current_user) → CSRF检查 → 权限校验(require_project)
     → 路由处理 → DAO层行级过滤(scope)
```

### A3. 错误处理文化

- 页面端：异常折成中文，不 500
- API 端：按契约返回 `{"error": {"code": ..., "message": ...}}`
- 巡检线程：任何异常兜底成 fail，不影响结论

---

## 七、测试覆盖评估

### 已覆盖的关键路径

1. **SSH 采集器**：`tests/test_server_ssh_collector.py`（单位测试）
2. **K8s 客户端**：`test_k8s_client_readonly.py`（只读断言）
3. **会话管理**：`tests/test_server_sessions.py`（跨偏移边界实测）
4. **MFA**：`tests/test_server_mfa.py`（挑战消费、恢复码）
5. **RBAC**：`tests/test_server_rbac.py`（能力映射、强制模式）

### 建议补充的测试

1. **LLM 缓存键**：不同 `instance_id` 但相同 SQL 模板的缓存命中测试
2. **并发场景**：两个并发请求同时提交同一个 MFA 挑战的竞态测试
3. **密钥轮换**：先写 `.new`、再重加密、最后 `os.replace` 的原子性测试

---

## 八、总结

| 维度 | 评分 | 说明 |
|------|------|------|
| **安全性** | ⭐⭐⭐⭐⭐ | 安全链完整：会话 + CSRF + MFA + RBAC + 脱敏 + 加密 |
| **正确性** | ⭐⭐⭐⭐☆ | 事务边界清晰，并发控制到位，少量 `except Exception` 可改进 |
| **负载能力** | ⭐⭐⭐☆☆ | 单 worker + 单连接限制扩展性；S1 够用 |
| **测试质量** | ⭐⭐⭐⭐☆ | 关键路径覆盖充分，边界条件有实测 |
| **代码精简** | ⭐⭐⭐⭐⭐ | 注释即设计文档，无冗余实现 |
| **可维护性** | ⭐⭐⭐⭐⭐ | 分层清晰，约定明确，踩坑已记录 |

**总体评价**：这是一个**生产级、安全合规、设计严谨**的企业级巡检系统。代码质量远超平均水平，注释密度高且多为设计决策记录（而非废话）。发现的中等风险（LLM 缓存键不含 instance_id）可后续迭代修复，不影响当前运行。

**建议优先级**：
1. [Medium] 补充 LLM 缓存键的 `instance_id` 维度
2. [Low] `except Exception` 排除 `KeyboardInterrupt` / `SystemExit`
3. [Info] 用户数增长后的 DAO `list_all()` 分页预案

---

*评审完成时间：2026-XX-XX*
*评审覆盖模块：db.py, auth.py, rbac.py, secrets.py, scheduler.py, executor.py, 全部 DAO 层, 全部采集器, 全部路由, LLM 模块*
