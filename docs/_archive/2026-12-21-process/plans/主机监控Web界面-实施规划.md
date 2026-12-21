# 主机监控 Web 界面实施规划（评审修正版）

> **✅ 本计划已实施完成（S0–S7）。** 实现状态见文末 §15「实施结果」；
> 下面是计划原文（保留作为设计依据与决策记录）。
>
> ⚠️ **2026-09-19 起阈值与指标数已变，本文相关表述只代表当时的需求**：磁盘阈值不再只有固定 80 ——
> 已收口到 **`iims/core/host_thresholds.py`** 并按**容量分档**（>1T 主机 85%、其余 80%，70% 起算警戒档；
> 另新增**内存 80%**，此前没有内存阈值），页面徽标/对比页红黄牌/HTML 报告/周巡检报告全部走
> `host_thresholds.host_verdict()`；`collector/ssh_collector.py` 的 `HOST_DISK_WARN_PERCENT` 保留为**同名别名**。
> 采集指标 13 → **14**（新增 `autostart_missing`「未设开机自启」）。现状见 `AGENTS.md` §4 与
> `docs/dev/architecture.md`；因此本文里"一处定义阈值（`ssh_collector.py`）"、
> "`over_80_partitions` 非空 → 红"、"`inode_usage >= HOST_DISK_WARN_PERCENT` → 黄"这些句子
> **不要照它实现**。
>
> 范围：把工作树里**已存在但未提交**的 `iims_server/collector/ssh_collector.py` +
> `iims_server/dao/host_monitor.py` + `iims_server/reporter/html_report.py` +
> `iims_server/web/routes_monitoring.py` 补成可用的 Web 界面，并**先修掉它们里已经存在的硬缺陷**。
> 目标对齐：与"HTTP 检查项"、"数据库实例"两个页签相同的视觉/交互范式，挂在"我的项目"里做第三个页签。
>
> **本版说明**：原版是对**当时尚未落地的**状态写的规划。截至本次评审，监控后端已经写了一部分
> （未提交），且这部分**实测不可用**（6 条路由全 500、两个写函数必抛异常）。原版的
> §1 / §4 / §6.1 / §7.3 因此与事实不符，照它施工会做无用功、且做完仍然点不动。
> §0 逐条列出修正与证据；§1 起是修正后的计划。
> 原版全文保存在本次会话的附件里（`sha256:d532b5a3…`）。

---

## 0. 评审修正记录

一句话结论：**原计划的页面设计、交互范式与边界判断基本正确，但它对"现状"的判断错了，
并且漏掉了 5 个会直接让功能跑不起来的缺陷。**

### 0.1 事实性错误（原计划说 X，实际是 Y）

| # | 原计划 | 实测事实 | 证据 |
| --- | --- | --- | --- |
| F1 | §1「已有能力」：DAO / Collector / API「已就绪」，只是"缺 UI 入口" | **监控后端全链路不可用**：6 条 `/api/monitoring/*` 全部 **500**；`upsert_asset` / `insert_metrics` 100% 抛异常 | F2 / F3 两行 |
| F2 | §3.3「JSON API 已存在 ✓」 | 6 条路由全部 `RuntimeError: 路由路径参数必须命名为 project_id` → **500**。这些路径里没有 `{project_id}` 占位符，而 `deps.require_project` **只从 `request.path_params` 取**（`deps.py:243`） | 探针实测 500：`/api/monitoring/assets`、`…assets?project_id=…`、`…report?project_id=…`、`…metrics?…`、`…metrics/summary?…` |
| F3 | §1「DAO 层已就绪，已守住 §2.9 scope 约束」 | `upsert_asset` 与 `insert_metrics` 都执行 `SELECT id FROM host_assets …`，而 `host_assets` **没有 `id` 列**（PK 是 `(scope, ip)`）⇒ 两个写函数**每次都失败** | 探针实测 `OperationalError: no such column: id`；`PRAGMA table_info(host_assets)` = `scope, ip, type, environment, notes, updated_at` |
| F4 | §4「新增一张表 `host_credential`」+ §4.1 DDL（`password_json` / `key_filename`） | 表**已经存在**且 DAO 已写完：`_M0004_HOST_CREDENTIAL` 已在 `migrations.py`，列名是 `username` / `password_enc` / `key_path_enc`；`SCHEMA_VERSION` 已经是 **4** | `migrations.py`；`tests/test_server_db.py:281` 已把 `host_credential` 纳入精确集合 |
| F5 | §4.2「schema 测试需加 `host_credential`」（列为待办） | 这条已经做了；**真正红的是另一条**：`tests/test_server_projects_isolation.py::test_migration_v1_to_v2_and_downgrade_protection` 仍钉 `SCHEMA_VERSION == 3` | 全量基线实测 **`1 failed, 1293 passed`**，唯一失败就是 `assert 4 == 3` |
| F6 | §6.1 复用 `core/project_bundle.py` 的 `encrypt_secret/decrypt_secret`，密钥取 `iims.core.secrets.load_key(paths.secret_key_file())` | 实际链路是 **`iims_server/secretstore.py`**：`encrypt_secret / decrypt_secret / decrypt_or_reason / load_master_key`；AAD 由 `core_secrets.record_aad(record_id, slug)` 构造，两个 `record_id` 是 `HOST_CREDENTIAL_RECORD_ID="host_credential"` 与 `HOST_KEY_RECORD_ID="host_credential_key"`（**故意不同**，互换会响亮地解密失败） | `secretstore.py` docstring；`dao/host_monitor.py:46-52` |
| F7 | §3.1/§3.2 全部路由写 `/projects/{slug}/…` | 路径参数**必须逐字叫 `project_id`**：`require_project` 只认这个名字，写错 → 500；且有源码扫描护栏长期钉住 | `tests/test_server_projects_isolation.py::test_every_project_route_names_its_path_param_project_id` |
| F8 | §7.3「`collector/ssh_collector.py` 已经有 `_open_ssh` 注入点」 | **没有这个函数**。连接在 `collect_host_metrics` 内部直接 `paramiko.SSHClient()` | `grep -n "_open_ssh" iims_server/` 无输出；`ssh_collector.py:119-130` |
| F9 | §3.2/§9「删除主机（CASCADE 删指标）」「FK `ON DELETE CASCADE` 就是要这个语义」 | `host_metrics` **只有** `REFERENCES project(slug)`，没有指向 `host_assets(scope, ip)` 的外键；`delete_asset` 也不删指标 ⇒ 删主机后指标**永久成为孤儿** | 探针实测：`delete_asset` 后 `host_assets=0` 而 `host_metrics=1` |
| F10 | §6.5「原子：任一行失败全表回滚」+「走 DAO `upsert_asset` 逐条 upsert」 | 自相矛盾且会崩：`db.transaction` **不可嵌套**（约定是"一个 DAO 函数一层事务，不在事务里调用别的 DAO 函数"）⇒ 外层事务里循环调 `upsert_asset` 会 `OperationalError: cannot start a transaction within a transaction` | `iims_server/db.py:53-71` |
| F11 | §1 把 `iims_server/config/hosts.json` 列为"已有能力：主机静态配置" | 该目录**没有 `__init__.py`**，`parse_hosts_json` **没有任何调用点**（在 `routes_monitoring.py` 里被 import 却未使用）⇒ 死文件。且 `AGENTS.md` §3 明确"以 SQLite 表为唯一权威" | `grep -rn "hosts.json\|parse_hosts_json"`：除定义与注释外无调用 |
| F12 | §6.3 新增 `core/config.py` 的 `HOST_DISK_WARN_RATIO = 80` | `core` 是**已冻结**的桌面层；且 80 这个数已硬编码在采集命令（`$5+0>80`）与指标名 `over_80_partitions` 里 ⇒ 再加一个 Python 常量就是**第三处** | `ssh_collector.py:79` |
| F13 | §5.2「前端硬编码 `METRIC_LABELS` / `METRIC_COLUMNS`」 | 会造出第二份指标清单并必然漂移。**唯一权威是 `COLLECTION_COMMANDS`**（13 项，含 `is_numeric`） | `ssh_collector.py:53-80` |
| F14 | §1 #7「`over_80_partitions` / `inode_usage` ≥ 80 给红牌」（暗示全分区 inode） | inode **只采了根分区**（`df -i \| awk 'NR==2{print $5}'`）⇒ 这个承诺做不到 | `ssh_collector.py:73` |
| F15 | §7.2 只需给 `tests/test_server_web_nested_forms.py` 的 `PAGES` 加 4 个模板 | 出口套件在**另一个文件**里还有 3 张必须同步的注册表，漏了必红 | `tests/test_server_projects_isolation.py`：`_S2_ROUTERS`、`_EXPECTED_WRITE_PATHS`、`PAGES`/`_PAGES_EXCEPTIONS` |
| F16 | §3.1 `/monitoring/report`「直接重定向到 API」 | API 返回的就是 `HTMLResponse`，重定向没有意义（且目标现在 500） | `routes_monitoring.py:242-280` |
| F17 | §4.2 引用的测试名 `test_schema_shape_is_exactly_expected_at_*` | 实际只有一个 `test_schema_shape_is_exactly_expected_at_v2`（名字里的 v2 已过期，内容断言的是 v4 的 13 张表） | `tests/test_server_db.py:264` |
| F18 | §3.2 批量「启用/停用/删除」；§5.1 状态列 | `host_assets` **没有 `enabled` 列**（DDL：`scope, ip, type, environment, notes, updated_at`）⇒ 启用/停用做不了，除非再开一次迁移 | `migrations.py::_M0003_MONITORING`（**已于本次实施补上：v5 迁移加 `enabled`，见 §14**） |

### 0.2 原计划漏掉的缺陷（它没提，但会拦路）

| # | 缺陷 | 影响 | 证据 |
| --- | --- | --- | --- |
| M1 | `[tool.setuptools] packages` 缺 `iims_server.collector`、`iims_server.reporter` | **非 editable 安装拿不到这两个子包**（Docker 的 `pip install '.[server]'` 就是非 editable）⇒ 容器内采集端点会 `ImportError`。当前容器只是**侥幸**能用（`python -m iims_server` 的 `sys.path[0]` 是 cwd `/app`，源码目录恰好先于 site-packages 命中） | 实测打 wheel：`iims-1.0.0-py3-none-any.whl` 内**没有**这两个包。`AGENTS.md` §6 已明确警告过这条 |
| M2 | 新增的 `setup.py` 写死 `version="1.0.0"` | 违反 `AGENTS.md` §2.7「版本号只有一个来源：`iims/__init__.py` 的 `__version__`」；今天恰好相等，改版本号那天就分叉 | `setup.py` 末行 |
| M3 | `disk_capacity_tb` 用 `df -h` 的 `$2`（形如 `500G`）除以 1024 | `500/1024=0.48` 取整 → **`0`**：磁盘总容量**恒为 0** | `printf '…\n/dev/vda1 500G 350G 150G 70%% /\n' \| awk 'NR==2{printf "%.0f", $2/1024}'` → `0` |
| M4 | `memory_capacity_gb` 用 `free` 的 `$2`（**KiB**）除以 1024 | 得到的是 **MiB**，指标名却叫 `_gb`：16 GiB 机器报 **16384**（1024 倍偏差） | `printf 'Mem: 16777216 …' \| awk 'NR==2{printf "%.0f", $2/1024}'` → `16384` |
| M5 | `_execute_command` 把**任何非空 stderr 当失败** | `systemctl list-units` 的告警、`top` 的 TERM 提示会让「已部署应用」等指标长期 `fail`：采集到了却不入库 | `ssh_collector.py:135` `if stderr or not stdout:` |
| M6 | `collect_all_hosts` 吞掉线程异常（只 log）；`collect_metrics` 里 `errors` 算完**不用** | `collected + failed ≠ 主机数`；失败原因永远拿不到——而原计划 §5.3 恰恰要求"显示每台主机的成功/失败" | `ssh_collector.py:217-218`；`routes_monitoring.py:220-237` |
| M7 | 凭据接线未做：`host_credential` 表 + `get/upsert/delete_credential` 已就绪，但 `collect_metrics` 仍从**请求体**读 `password` / `key_filename` | 原计划 §1 #4 说"没有持久化"→ 实际是"持久化了但没人用"；不接线则"一次配好天天跑"仍是空话 | `routes_monitoring.py:196-199` |
| M8 | 时间戳口径与全仓不一致：`host_monitor` 用 `datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")`（UTC），全仓其它时间戳走 `models.now_text()`（**本地时区 + 偏移**） | `list_metrics` 的 `collected_at >= cutoff` 是**字符串比较**，两种口径混存会让排序与筛选出错；页面又要为它开特例 | `dao/host_monitor.py:194,264,305`；`iims_server/models.py:76` |
| M9 | 模板内联 JS 的存储型 XSS 面 | 主机 `ip`/`type`/`environment`/`notes` 与项目名一样是**用户输入**；行内删除写成 `onsubmit="confirm('删除 {{ a.ip }}?')"` 就撞护栏（且真能被利用） | 护栏 `test_no_template_interpolates_into_inline_js_strings`（`\son[a-z]+\s*=\s*"[^"]*\{\{`）；`project_detail.html` 有刻意不插值的同款注释 |
| M10 | 同步采集的耗时上限没有依据 | 最坏：60 台 × 13 命令 × `timeout=30s` ÷ 10 并发 ≈ **39 分钟**，必然撞 nginx/浏览器超时；原计划只写"加进度条"，而进度条不解决服务端超时 | `ssh_collector.py:103,210` |
| M11 | `paramiko` 不在 `pyproject.toml` 的**任何** extra 里 | 离线/容器部署 `ImportError`。`server` extra 只有 fastapi/uvicorn/jinja2/apscheduler/itsdangerous/python-multipart | `pyproject.toml:29-36` |
| M12 | 监控后端**零测试覆盖** | 1293 条测试全绿的同时，6 条路由 500、两个写函数必抛。原计划把测试放在最后一步（S6）——正是这种排期造就了现状 | 全量基线 `1 failed, 1293 passed`，其中没有任何用例打到这些函数/路由 |

### 0.3 保留原计划中判断正确的部分

- 页面/交互范式照搬 `project_instances.html` / `project_targets.html`（左侧导航、CSRF、303、
  嵌套表单护栏）——**正确**，本版沿用。
- 不引入新 JS 框架、SVG 内联画折线——**正确**。
- 阈值不做逐项目覆盖（YAGNI）——**正确**（但落地位置要改，见 F12）。
- 本期不做定时调度、不做告警推送、不做阈值可配置——**正确**。
- 密码不进模板/日志、落库后不回显——**正确**（已有 `secretstore` 三态支撑）。
- 原计划 §10 引用的 `AGENTS.md` 编号（§2.1 / §2.2 / §2.5 / §2.7 / §2.9 / §4.6）**全部核对无误**。

---

## 1. 现状盘点（实测，非推测）

### 1.1 工作树里已存在（**未提交**）

`git status`：这批文件是 untracked，`migrations.py` / `app.py` / 两个测试文件是 modified。

| 模块 | 状态 |
| --- | --- |
| `iims_server/migrations.py` v3（`host_assets`/`host_metrics`）+ v4（`host_credential`） | 已写，`SCHEMA_VERSION = 4` |
| `iims_server/dao/host_monitor.py` | 443 行；读函数可用，**两个写函数坏**（F3），凭据 CRUD 可用 |
| `iims_server/collector/ssh_collector.py` | 245 行；可用，但有 M3/M4/M5/M6 |
| `iims_server/reporter/html_report.py` | 384 行，`generate_monitoring_report(project_id, host_summaries)` |
| `iims_server/web/routes_monitoring.py` | 280 行；**6 条路由全 500**（F2） |
| `iims_server/web/app.py` | 已 include `monitoring_router`（在 `projects_router` 之后，多一段不冲突 ✓） |
| `tests/test_server_db.py` | 已把 `host_credential` 加入精确集合（✓ 已做） |
| `tests/test_server_projects_isolation.py` | **只升到 v3，漏了 v4** ⇒ 基线红（F5） |
| Docker 相关（`Dockerfile`/`docker-compose.yml`/`.dockerignore`/`server-ops.md §7.8`/`setup.py`） | 已改（容器化），**引入 M1/M2/M11 未处理** |
| `iims_server/config/hosts.json` | 死文件（F11） |
| `docs/req/主机监控Web界面-实施规划.md` | 本文件 |

### 1.2 仍然缺失的（= 本期真正要做的）

1. **任何监控 HTML 页面**（`templates/` 下 0 个）
2. **项目详情页入口**：`/projects/{project_id}` 里没有主机监控链接（实测 `"monitoring" in page == False`）
3. **凭据 UI**，以及**采集端点读取 `host_credential`**
4. **CSV 导入**
5. **指标曲线 / 历史表**
6. **采集层与监控后端的任何测试**

### 1.3 基线（动手前必须记住的数字）

```bash
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py
# 实测：1 failed, 1293 passed in 67.24s
# 唯一失败：tests/test_server_projects_isolation.py:981  assert 4 == 3
```

**计划第 0 步就是把这条修绿**，否则后面每个"顺手跑一下全量"的人都会以为是自己弄红的。

---

## 2. 设计原则（在原版基础上收紧）

1. **不引入新 JS 框架**：原生 HTML + 最小 JS；曲线用内联 `<svg>`（不引第三方库）。
2. **复用既有页面骨架**：`base.html` + `render()` + `deps.require_project` + `deps.check_csrf` +
   `RedirectResponse(status_code=303)`，照搬 `routes_instances.py`。
3. **路由路径参数逐字写 `project_id`**（F7）：`{slug}` / `{pid}` 一律禁止。
4. **单一权威**：指标清单只认 `ssh_collector.COLLECTION_COMMANDS`；主机清单只认 SQLite
   `host_assets`（不读 `hosts.json`）；模板不手抄第二份清单（F13）。
5. **一处定义阈值**：`HOST_DISK_WARN_PERCENT` 定义在 `iims_server/collector/ssh_collector.py`，
   **由它生成**采集命令，也是 UI 红牌的唯一依据；`core/config.py` **不动**（F12）。
6. **写操作一律 DAO 单函数单事务**：不在事务里调别的 DAO 函数（`db.transaction` 不可嵌套，F10）。
7. **密码/私钥路径不进模板、不进日志、不回显**：页面只渲染 `secretstore.decrypt_or_reason` 的三态。
8. **不在内联 JS 里插值任何用户输入**（M9）。
9. **测试先行**：后端每个写函数与路由先有用例再修/再加（M12）。

---

## 3. 第一步（S0）：把已落地但坏掉的修好

> 顺序很重要：**不做 S0 就做 UI，等于给一堆 500 的端点画界面。**

### S0-1 修 6 条 API 路由的 500（F2）

把监控 API 从裸 `/api/monitoring/*` **迁到项目作用域下**，让 `require_project` 能取到 `project_id`：

| 旧（实测 500） | 新 |
| --- | --- |
| `GET /api/monitoring/assets` | `GET /projects/{project_id}/monitoring/api/assets` |
| `GET /api/monitoring/assets/{ip}` | `GET /projects/{project_id}/monitoring/api/assets/{ip}` |
| `GET /api/monitoring/metrics` | `GET /projects/{project_id}/monitoring/api/metrics` |
| `GET /api/monitoring/metrics/summary` | `GET /projects/{project_id}/monitoring/api/metrics/summary` |
| `POST /api/monitoring/collect` | 由 HTML 表单端点取代（§4.1） |
| `GET /api/monitoring/report` | `GET /projects/{project_id}/monitoring/report`（HTML，§7.5） |

理由：这些端点**没有任何现存调用方**（全仓 grep 只有路由自身与 `docs/req/` 的旧设计），
没有兼容包袱；迁到 `/projects/{project_id}/…` 后既满足 `require_project`，又落入
`test_every_project_route_names_its_path_param_project_id` 的扫描覆盖范围。

同时：改掉 `app.py:118` 的注释；补一条**回归护栏**——
「`routes_monitoring` 的每条路由都必须带 `{project_id}` 占位符」（现在缺的就是这条）。

### S0-2 修 `upsert_asset` / `insert_metrics`（F3）

`host_assets` 的 PK 是 `(scope, ip)`，不需要 `id`。直接用 SQLite 的 upsert：

```sql
INSERT INTO host_assets (scope, ip, type, environment, notes, updated_at)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT(scope, ip) DO UPDATE SET
    type = excluded.type,
    environment = excluded.environment,
    notes = excluded.notes,
    updated_at = excluded.updated_at
```

`insert_metrics` 里「资产不存在就补一行 `'未知'`」的那段 `SELECT id …` 同样改写为
`INSERT … ON CONFLICT(scope, ip) DO NOTHING`（**不要**覆盖已有资产的 `type`/`environment`）。

> 保留"采集时自动补资产行"是**有意**的：手工触发采集时主机可能还没登记。UI 上要提示它会以
> 「类型=未知 / 环境=未知」建行，避免用户以为是数据错乱。

### S0-3 删主机要真的删指标（F9）

`host_assets` 与 `host_metrics` 之间**没有**外键，不能指望 CASCADE。在 `delete_asset`
**同一个事务**里先删指标再删资产（单函数单事务，符合 §2.6）：

```python
def delete_asset(scope, conn, project_id, ip) -> tuple[bool, int]:
    """删主机 + 它的全部指标；返回 (是否删到主机, 删掉的指标条数)。"""
```

**不新增外键**的理由：SQLite 事后给已有表补外键要重建表；v3 尚未提交，但边界上应按"已发布"
对待。DAO 层修法对任何历史库都安全，还能顺带返回条数用于审计文案（"已删除主机 X 及其 N 条指标"）。

### S0-4 修基线红测（F5）

`tests/test_server_projects_isolation.py::test_migration_v1_to_v2_and_downgrade_protection`
升到 v4：`SCHEMA_VERSION == 4`、表集合加 `host_credential`、版本行 `[1, 2, 3, 4]`、
幂等计数 `4`、降级保护后 `schema_version == 4`；函数名与 docstring 里的"升 v3"一并改为 v4。

顺手把 `tests/test_server_db.py::test_schema_shape_is_exactly_expected_at_v2` 改名为
`…_at_v4`（它断言的内容早已是 v4，名字是误导）。

### S0-5 打包与版本号（M1、M2、M11）

```toml
packages = [
    "iims", "iims.core", "iims.ui",
    "iims_server", "iims_server.dao", "iims_server.web",
    "iims_server.collector", "iims_server.reporter",   # ← 新增
]
```

`server` extra 补 `"paramiko>=3.4"`（当时还要同步 Docker 的离线 wheels 下载清单；该清单与离线构建
已于 2026-09-18 整体移除，commit `68c846e`，不再需要同步）。

`setup.py` 的 `version="1.0.0"` 必须去掉，或改为**从 `iims/__init__.py` 读文本**：
`AGENTS.md` §2.7 只允许一个来源。若 Docker 构建期确实需要兜底，就
`re.search(r'__version__ = "([^"]+)"', ...)`，**不要写字面量**，并在
`docs/dev/server-ops.md` 注明这个兜底的存在与边界。

验证方式（可复现）：

```bash
.venv311/bin/python -m pip wheel . --no-deps --no-build-isolation -w /tmp/whl
.venv311/bin/python -c "import zipfile,glob;n=zipfile.ZipFile(glob.glob('/tmp/whl/*.whl')[0]).namelist();print(any('collector' in x for x in n), any('reporter' in x for x in n))"
# 期望：True True
```

### S0-6 死文件处置（F11）

`iims_server/config/hosts.json` 二选一：**删掉**，或明确标注为"仅作首批导入的示例数据"。
`routes_monitoring.py` 里 `parse_hosts_json` 的无用 import 一并删除。

---

## 4. 路由与页面

### 4.1 路由清单（全部在 `routes_monitoring.py`）

| 路径 | 方法 | 模板/响应 | 权限 | 用途 |
| --- | --- | --- | --- | --- |
| `/projects/{project_id}/monitoring` | GET | `project_monitoring.html` | VIEW_REPORTS | 主机列表 + 健康概览 + **SSH 凭据表单** |
| `/projects/{project_id}/monitoring/credential` | POST | →303 | EDIT_PROJECT | 保存/清空 SSH 凭据 |
| `/projects/{project_id}/monitoring/hosts/new` | GET | `host_form.html` | EDIT_PROJECT | 新增表单 |
| `/projects/{project_id}/monitoring/hosts` | POST | →303 | EDIT_PROJECT | 新增主机（**照 instances 的写法，POST 落在集合路径上**） |
| `/projects/{project_id}/monitoring/hosts/{ip}/edit` | GET/POST | `host_form.html` / →303 | EDIT_PROJECT | 编辑 |
| `/projects/{project_id}/monitoring/hosts/{ip}/credential` | POST | →303 / 200 重渲染 | EDIT_PROJECT | 保存 / 清除本机覆盖（`action` ∈ save/clear） |
| `/projects/{project_id}/monitoring/hosts/{ip}/delete` | POST | →303 | EDIT_PROJECT | 删除主机 + 指标 |
| `/projects/{project_id}/monitoring/hosts/batch` | POST | →303 | EDIT_PROJECT | 批量**启用/停用/删除**（闭集合 `op` ∈ enable/disable/delete） |
| `/projects/{project_id}/monitoring/hosts/import` | POST | →303 | EDIT_PROJECT | CSV 导入（multipart） |
| `/projects/{project_id}/monitoring/hosts/{ip}` | GET | `host_detail.html` | VIEW_REPORTS | 单机详情 |
| `/projects/{project_id}/monitoring/collect` | GET | `host_collect.html` | EDIT_PROJECT | 采集页 |
| `/projects/{project_id}/monitoring/collect` | POST | 200 重渲染 | EDIT_PROJECT | 执行采集并当场显示每台结果 |
| `/projects/{project_id}/monitoring/report` | GET | `HTMLResponse` | VIEW_REPORTS | 下载自包含 HTML 报告 |
| `…/monitoring/api/assets` 等 4 条 | GET | JSON | VIEW_REPORTS | 见 S0-1 |

**注册顺序（硬要求）**：`/hosts/new`、`/hosts/import`、`/hosts/batch` 必须**先于**
`/hosts/{ip}` 注册——否则 `new` / `import` / `batch` 会被 `{ip}` 吃掉（Starlette 线性首命中）。
在模块 docstring 与代码注释里各写一次，并补一条 `GET …/hosts/new == 200` 的用例钉住。

### 4.2 权限与 CSRF

沿用现有两条依赖：

```python
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
_REQUIRE_EDIT = [Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))]
```

所有 POST 一律 `deps.check_csrf(request, csrf_token)`（与 `routes_instances.py` 同款）。

### 4.3 不再新增 JSON "history" 端点

原计划 §3.3 的 `GET /api/monitoring/metrics/history` **不要做**：`list_metrics` 已按
`(scope, ip, collected_at)` 返回全部指标行，7 天 × 13 指标 = 91 行、30 天 = 390 行，
路由内按 `collected_at` 分组即可供 SVG 使用。少一个端点、少一份权限面。

---

## 5. 数据层修正

### 5.1 不要动已写的迁移（F4）

`_M0004_HOST_CREDENTIAL` 保持原样（`username` / `password_enc` / `key_path_enc`）。
`migrations.py` 第一条规则是"**只在末尾追加**，绝不改写已发布的迁移"；原计划 §4.1 那份带
`password_json` / `key_filename` 的 DDL 与此冲突，**作废**。

### 5.2 时间戳口径统一（M8）

把 `dao/host_monitor.py` 里 3 处 `datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")`
改为 `models.now_text(now)`，与全仓一致（本地时区 + 偏移）。改完后：

- `updated_at` / `collected_at` 的**展示**走 `models.parse_text()`，不再需要"这是 UTC"的特例；
- `list_metrics` 的 `cutoff` 用同一口径生成，否则字符串比较会在跨口径数据上出错；
- 页面上的"上次采集：2 小时前"用 `parse_text(collected_at)` 算差值，**不要在模板里手写 `Z` 解析**。

> 现在正是改的时机：`host_metrics` 还没有真实数据（后端写不进去，见 F3），零迁移成本。

### 5.3 新增一个批量导入 DAO 函数（F10）

CSV 导入要求"任一行失败、全表回滚"，必须**一个函数一层事务**：

```python
def import_assets(scope, conn, project_id, rows, *, now=None) -> tuple[int, int]:
    """单事务导入 [(ip, type, environment, notes), …]；返回 (新增数, 更新数)。

    行级校验（IP 格式、列数、空行）在**进入本函数之前**由路由层做完；本函数只在
    校验全通过后落库，任一条失败整批回滚（`db.transaction` 语义）。
    """
```

路由层：解析 → 逐行校验并收集"行号 + 原因" → 有错就 200 重渲染表单显示全部错误 →
全通过才调 `import_assets` → 303 到列表页（`?import=ok&added=N&updated=M`）。

---

## 6. 采集层修正

### 6.1 指标公式（M3、M4）

| 指标 | 现状 | 修法 |
| --- | --- | --- |
| `disk_capacity_tb` | `df -h /` 的 `$2/1024` ⇒ **恒 0** | `df -B1 / \| awk 'NR==2{printf "%.1f", $2/1024/1024/1024/1024}'` |
| `memory_capacity_gb` | `free` 的 KiB `$2/1024` ⇒ **MiB 冒充 GB** | `free -b \| awk 'NR==2{printf "%.0f", $2/1024/1024/1024}'` |

两项各补一条**纯函数级**用例：断言 `disk_capacity_tb` 对 500G 盘约 `0.5`、
`memory_capacity_gb` 对 16 GiB 得 `16`。现在这两个指标没有任何"值正确性"断言，
所以坏了 1293 条测试也不响。

### 6.2 命令失败判定（M5）

`_execute_command` 改为返回 `(stdout, stderr, exit_code)`，只有 `exit_code != 0` 才算失败；
`exit_code == 0` 时 stderr 只记 debug（可截断后附在 `messages` 里）。
这样 `systemctl` 的告警不会再让「已部署应用」常年 fail。

### 6.3 失败要能上报（M6）

- `collect_all_hosts` 的 `except Exception` 必须**写回 results**，而不是只 log：
  `results[host.ip] = [MetricResult(ip, m, error=f"采集异常: {exc}") for m, _, _ in COLLECTION_COMMANDS]`。
- 采集端点返回**每台主机的结构化结果**，而不是只有两个计数：

```python
@dataclass
class HostCollectOutcome:
    ip: str
    ok: bool
    metrics_saved: int
    error: str | None      # 连接失败 / 全部指标失败时的中文原因
```

页面据此渲染"✅ 10.1.1.1 共 13 个指标已保存 / ❌ 10.1.1.2 连接超时"。
`collected + failed == len(hosts)` 要有**用例钉住**。

### 6.4 耗时预算（M10）

同步采集能成立的前提是"快失败"：

- 连接超时 `connect_timeout=5`、单命令超时 `command_timeout=10`（现在是 30）；
- 并发 `max_workers=20`；
- **总预算** `COLLECT_DEADLINE_SECONDS = 120`：到点后不再派发新主机，未采集的主机以
  "未采集：超出本轮时间预算，请分批重试"上报；
- 页面提示单次主机数上限（如 ≤ 200 台）。

典型值：60 台健康主机 ≈ 12–15 s（每台约 1.5–2.5 s，`top -bn1` 是主要耗时）；
60 台全不可达 ≈ 15 s（5 s 连接超时 ÷ 20 并发 × 3 批）。**不引入 SSE、不引入后台任务队列**，
因此也不需要 `GET /collect/status?job=`（原计划 §5.3 那条可以删）。

### 6.5 凭据接线（M7）

`POST /projects/{project_id}/monitoring/collect`：

1. `deps.check_csrf`
2. `host_dao.get_credential(scope, conn, project_id)`；无凭据 → 200 重渲染并提示
   "请先在本页配置 SSH 凭据"（**不是 303**，没有跳转目标语义）
3. `secretstore.decrypt_or_reason(cred.password_enc, key, record_id=HOST_CREDENTIAL_RECORD_ID, project_id=…)`，
   `key = secretstore.load_master_key()`；解不开 → 渲染"密钥不可读"，**绝不**带空密码去连
   （否则会表现成"密码错误"，运维会往错方向查）
4. 私钥路径同理，用 `HOST_KEY_RECORD_ID`
5. 只把**解密后的明文**传给 `collect_all_hosts(...)`，**不写日志、不进 URL、不进模板**
6. 采集完 → 200 重渲染 `host_collect.html`（带 per-host 结果）

### 6.6 凭据表单三态

`upsert_credential` 已实现 `None=不修改 / ""=清空 / 有值=加密落库`。表单照抄
`project_detail.html` 的 webhook 三态写法：**先判 `*_set`，再判 reason**
（顺序反了会把一个恰好等于文案的真口令显示成"未设置"）。

字段：`username`（默认 `root`）、`password`、`key_path`、`clear_password` / `clear_key_path`
复选框。**两个秘密字段各自独立**，不要把"留空"当成"清空"。

> 部署前置（写进 `docs/dev/server-ops.md`）：走密钥登录时私钥必须在**服务端**且进程可读；
> `host_credential` 存的是**路径的密文**，不是密钥内容。本期不做密钥上传（会引入额外权限面）。

---

## 7. 前端页面设计

CSS 只能复用 `static/app.css` 已有的类（**不要凭空发明**）：
`.card .table .btn .alert .field .check .form .grid-form .stats .tag .pager .actions .mono .muted .ok-text .fail-text .inline-input .linklike`。
注意**没有** `.badge`：状态徽标用 `.tag` + `.ok-text`/`.fail-text` 组合；不够就**改 `app.css`**，
别在模板里写 `style`。

### 7.1 `project_monitoring.html`（列表 + 凭据）

- 概览卡：`共 N 台 · 上次采集 <相对时间> · 异常分区 M 台`（`<ul class="stats">`）
- 主机表：`IP / 类型 / 环境 / 状态 / 操作`；状态由 `get_metrics_summary` 派生：
  `over_80_partitions` 非空 → 红；`disk_usage >= HOST_DISK_WARN_PERCENT` → 红；
  `inode_usage >= HOST_DISK_WARN_PERCENT` → 黄（**只覆盖根分区**，F14，文案要写明）；
  无指标 → 灰「未采集」
- 分组：按 `environment` 分组（与 instances 页"按系统分组"同款）
- 批量删除：`<form id="batch-form">` **放在 `<table>` 之外**，复选框用 `form="batch-form"` 关联。
  ⚠️ `tests/test_server_web_nested_forms.py` 的整个存在理由就是"列表页把批量 form 包住了表格"
  （真 Chromium 实测过行内删除按钮误绑批量表单）。实现后本页必须同时进 `PAGES` 与 `BATCH_LIST_PAGES`
- 行内删除确认：`onsubmit="return confirm('确定删除该主机及其全部指标？');"` ——**不插值 ip/notes**（M9）
- SSH 凭据卡：三态展示 + 表单（§6.6）

### 7.2 `host_detail.html`

- 当前指标卡：**遍历 `COLLECTION_COMMANDS` 渲染**（`is_numeric=False` 走文本、`True` 走数值）；
  拿不到的指标**不显示 0 或假值**，显示「-」（沿用 `slow_sql_format` 的既定立场）
- 异常分区红牌：直接用 `over_80_partitions` 的原文（`df -h` 行），**不要二次解析重排**
- CPU / 内存 / 磁盘 三张 SVG 折线：数据 = 路由里按 `collected_at` 分组后的序列；
  **缺值的点断线**，不要用 0 补（否则"采集失败"看起来像"使用率 0%"）
- 历史表：时间 + 7 个数值列（CPU% / 内存% / 磁盘% / inode% / 负载 / 内存容量 / 磁盘容量），
  按 `collected_at` 倒序，`?days=7|30` 切换，`.pager` 分页（每页 50 行）
- 「立即采集」跳采集页；「编辑/删除」同列表页

### 7.3 `host_form.html`

IP（**新增时必填、编辑时只读**——IP 是 `host_assets` 主键的一部分，改了等于换一台机器）、
类型（`应用服务器 / 数据库服务器 / 中间件服务器 / 其他`）、环境（`腾讯云 / 阿里云 / 自建机房 / 其他`）、
备注。IP 校验用标准库 `ipaddress.IPv4Address`，**不要手写正则**。

### 7.4 `host_collect.html`

- 凭据状态（三态，不回显）
- 主机复选框（默认全选，带全选/反选）
- 「立即采集」→ POST → **200 重渲染**本页 + per-host 结果表（✅/❌ + 原因）
- 「测试连接」跳过（会引入一条只跑 `echo ok` 的旁路；采集本身就是最好的测试）
- 不做进度条/轮询（§6.4）

### 7.5 报告下载

`GET /projects/{project_id}/monitoring/report`：调
`generate_monitoring_report(project_id, host_summaries)` 返回 `HTMLResponse`，并加
`Content-Disposition: attachment; filename="主机监控-{safe_name_component(project.name)}-{YYYYMMDD}.html"`。
文件名必须过 `iims/core/report.py::safe_name_component`（AGENTS §5 的硬约定）。
无主机时给中文提示页 + 返回链接。

### 7.6 导航入口

`project_detail.html` 的「概览」卡加第三个链接
`<a href="/projects/{{ project.slug }}/monitoring">主机监控</a>`，并在 `<ul class="stats">`
加一项 `{{ hosts }} 台主机`（`routes_projects` 里补一个 `host_dao.list_assets` 计数）。
⚠️ 这会改到 `routes_projects.py`——检查它在 `_S2_ROUTERS` 的渲染路由清单里，别引入未登记页面。

---

## 8. 阈值与告警

- **一个常量**：`iims_server/collector/ssh_collector.py::HOST_DISK_WARN_PERCENT = 80`，
  由它生成 `over_80_partitions` 的命令字符串（f-string），UI 红牌也读它。
  `core/config.py` **不动**（F12），也不做逐项目覆盖（AGENTS §4.4 / YAGNI）。
- 只做 UI 红黄牌，**不推送**飞书/邮件（与"报告只读不发"的边界一致）。
- 报告里必须写明口径（AGENTS §4.6）：`over_80_partitions` 是**全分区磁盘**、
  `inode_usage` 是**根分区**、`cpu_usage` 来自 `top -bn1` 的**开机以来均值**、
  磁盘容量按 `df -B1` 换算 TB。

---

## 9. CSV 导入

- 格式：`ip,type,environment,notes`（UTF-8，允许 `#` 注释行与空行）
- 编码：接受 UTF-8 与 UTF-8-BOM（Excel 导出常见形态），其它编码明确报错
- 校验：列数、`ipaddress.IPv4Address`、`type`/`environment` 非空、行数上限（如 2000）
- 报错：**全部**错误一次性列出（行号 + 原因），200 重渲染
- 落库：`import_assets(...)` 单事务（§5.3）
- 成功：303 → `?import=ok&added=N&updated=M`

---

## 10. 测试计划（**前置**，不是收尾）

### 10.1 必须新增的用例

| 文件 | 内容 |
| --- | --- |
| `tests/test_server_host_monitor_dao.py` | `upsert_asset` 新增/更新幂等（**回归 F3**）；`insert_metrics` 入库 + 自动补资产且**不覆盖**已有 type/env；`delete_asset` 连带删指标并返回条数（**回归 F9**）；`list_metrics` 的 days 边界；`get_metrics_summary` 每 metric 取最新；时间戳口径（**回归 M8**） |
| `tests/test_server_host_credential.py` | `upsert_credential` 三态（None 保留 / "" 清空 / 有值加密）；`get_credential` 往返；**AAD 互换必失败**（密码密文塞进 key 列 → `DecryptError`）；密钥不可读时写非空 → `SecretKeyUnavailableError`；密钥不可读时纯清空**不**失败 |
| `tests/test_server_ssh_collector.py` | `COLLECTION_COMMANDS` 恰好 13 项且名字唯一（**回归 F13**）；`disk_capacity_tb` / `memory_capacity_gb` 的换算（**回归 M3/M4**）；退出码非 0 才算失败、stderr 非空但退出码 0 不算（**回归 M5**）；连接异常时 13 个指标全部带 error（**回归 M6**）；`collect_all_hosts` 对抛异常的主机也写回 results。**全部 monkeypatch `ssh_collector.paramiko.SSHClient`，不连真网**（AGENTS §2.2） |
| `tests/test_server_web_monitoring.py` | 列表/详情/表单/采集页 200；未授权 303 或 404；新增/编辑/删除主机；批量删除；CSV 正常/缺列/IP 错/空文件/BOM；采集成功/部分失败/全失败/无凭据/密钥不可读；报告 200 + 合法 HTML + 有 `Content-Disposition`；**「collected + failed == 主机数」**；**「每条监控路由都不返回 500」**（回归 F2，本期最有价值的护栏）；`GET …/hosts/new == 200`（回归路由顺序） |
| `tests/test_server_db.py` | schema 形状测试改名 v4；补一条 `host_credential` 的 FK CASCADE（删项目 → 凭据一并清） |

### 10.2 必须同步的守卫注册表（F15）

| 文件 | 注册表 | 动作 |
| --- | --- | --- |
| `tests/test_server_web_nested_forms.py` | `PAGES` | 加 4 个新页面（列表/新增/编辑/采集） |
| 同上 | `BATCH_LIST_PAGES` | 加 `("monitoring_list", "/projects/{pid}/monitoring", "data-host-ip", "/monitoring/hosts/batch")` |
| `tests/test_server_projects_isolation.py` | `_S2_ROUTERS` | 加 `routes_monitoring`（让"越权写路由 404 + 零副作用"覆盖新端点） |
| 同上 | `_EXPECTED_WRITE_PATHS` | 加 6 条新 POST（credential / hosts / hosts/{ip}/edit / hosts/{ip}/delete / hosts/batch / hosts/import / collect） |
| 同上 | `PAGES` / `_PAGES_EXCEPTIONS` | 出口套件覆盖 |

⚠️ `_S2_ROUTERS` 一加，`test_write_route_inventory_matches_routers` 与
`test_exit_criteria_pages_list_covers_every_s2_get_page` 会**立刻变红**——这正是它们的设计意图，
按上表补齐即可。

### 10.3 冒烟

`scripts/smoke_server.py` 补一段：建项目 → 登录 → `GET /projects/{slug}/monitoring` 200 →
`GET /…/hosts/new` 200（**同时验证路由顺序没被 `{ip}` 吃掉**）→ `GET /…/report` 200。
不连真实 SSH。

---

## 11. 实施步骤与估时

| Step | 内容 | 估时 | 前置 |
| --- | --- | --- | --- |
| **S0** | 修基线红测 + 修 2 个 DAO 写函数 + 删主机带删指标 + 6 条路由迁到 `/projects/{project_id}/monitoring/api/*` + 补 `packages`/`paramiko`/`setup.py` 版本号 + 清死文件 | 1d | 无 |
| **S1** | 采集层修正：指标换算、退出码判定、失败上报、耗时预算、凭据接线；配套 `test_server_ssh_collector.py` | 1d | S0 |
| **S2** | 数据层：时间戳口径、`delete_asset` 返回条数、`import_assets`、凭据 DAO 测试 | 0.5d | S0 |
| **S3** | 列表页 + 凭据卡 + 新增/编辑/删除 + 批量删除 + CSV 导入 | 2d | S1, S2 |
| **S4** | 采集页（含 per-host 结果） | 1d | S1 |
| **S5** | 详情页：指标卡 + 3 张 SVG + 历史表分页 | 2d | S3 |
| **S6** | 报告下载 + 导航入口 + 全部守卫注册表 + 出口套件 + 冒烟 | 1d | S3, S4, S5 |
| **S7** | 文档同步（§13） | 0.5d | 全部 |

合计 **约 9 个工作日**。比原版的 7.5d 多，多出来的就是 S0（1d）与 S1/S2 的测试（0.5d）——
这正是原版把测试放到最后而省掉、结果欠下的账。

---

## 12. 风险

| 风险 | 应对 |
| --- | --- |
| `paramiko` 缺依赖声明（M11 实测） | 加进 `server` extra 并同步 `server-ops.md`；否则部署后 SSH 采集 `ImportError`（"同步 Docker 离线 wheels 清单"已随该机制于 2026-09-18 移除而作废） |
| `known_hosts` / agent 行为 | 已用 `AutoAddPolicy`（TOFU）。**在 `pitfalls.md` 写明这是有意取舍**，并给出"主机换机后 host key 变了"的处理办法 |
| 采集耗时长 | §6.4 的预算 + 快失败超时；不做进度条 |
| 大批量删除主机 | 批量删除前 `confirm` 明示"将连同 N 条历史指标一起删除"，文案里给条数 |
| 凭据泄漏到日志 | 明文密码/私钥路径只在 `collect_all_hosts` 的实参里存在；`ssh_collector` 现有 3 处 log 都不打凭据，但要加注释钉住；模板上下文只放三态结果 |
| 主机 `type`/`environment`/`notes` 是用户输入 | 全部经 Jinja autoescape；**禁止**放进内联 JS（M9 的源码护栏会红） |
| 表结构还要再动 | v3/v4 一旦提交只能追加迁移；本计划刻意选了"零 DDL 变更"的实现路径（不改 v3、不新增外键、不加 `enabled` 列） |

---

## 13. 文档同步清单

| 文档 | 要写什么 |
| --- | --- |
| `docs/dev/architecture.md` §3 | 模块清单补 `routes_monitoring.py`（HTML + API 两段）、`dao/host_monitor.py`、`collector/`、`reporter/`；写明监控路由的**注册顺序**要求 |
| `docs/dev/server-ops.md` | 新增"主机监控运维"小节：SSH 凭据（项目级、加密、AAD 绑定）、私钥放服务端的前置、`host_metrics` 的保留/清理建议、报告目录 |
| `docs/dev/pitfalls.md` | ①`host_assets` 无 `id` 列（`SELECT id` 必炸）；②删主机不连带删指标（无外键）；③`db.transaction` 不可嵌套 → 批量导入要单函数单事务；④时间戳两种口径；⑤`require_project` 只认 `project_id`；⑥`df -h` 的 `$2` 不能直接当数值；⑦`free` 默认 KiB |
| `AGENTS.md` §3 | 监控数据"以 SQLite 的 `host_assets`/`host_metrics` 为唯一权威，不读 `hosts.json`" |
| `AGENTS.md` §4.6 | 补全口径：`cpu_usage` 是开机以来均值、inode 只覆盖根分区、`over_80_partitions` 是全分区 |
| `AGENTS.md` §6 | 加"主机监控冒烟"一行（Docker 小节已在未提交的改动里） |
| `docs/req/零售终端平台巡检-功能规划.md` | §5 的 API 契约已过期（`?scope={scope}`、"从 JWT 自动注入"）——按 §4.1 更新或标注作废 |
| `docs/dev/packaging.md` | 把"新增子包必须同步 `packages`"写进必做清单（M1 就是这么漏的） |

---

## 14. 后续（不在本期）

> **已完成（2026-09-17）**：第 4 项「凭据下沉到单主机」与第 5 项「批量启用/停用」已实施——
> v5 迁移加了 `host_assets.enabled` 与稀疏表 `host_credential_override`（复合外键级联、
> 密文 AAD 按 ip 绑定），凭据走**两级回退**（覆盖非空 → 用覆盖，否则回退项目默认；覆盖坏掉
> **不回退**）。设计见
> [`docs/superpowers/specs/2026-09-17-host-enabled-and-per-host-credential-design.md`](../superpowers/specs/2026-09-17-host-enabled-and-per-host-credential-design.md)，
> 实施计划已归档至 [`docs/_archive/v1.0/superpowers-plans/2026-09-17-host-enabled-and-per-host-credential.md`](../_archive/v1.0/superpowers-plans/2026-09-17-host-enabled-and-per-host-credential.md)。
> 下面第 4、5 项保留原文作为决策记录。

1. ~~把"采集"挂到 S4 调度器每天定时~~ → **已完成（2026-09-18）**：按项目配开关与时刻、
   错过不补跑、手动与定时共用一把采集锁、单副本文件锁。设计见
   [`docs/superpowers/specs/2026-09-18-host-scheduled-collection-design.md`](../superpowers/specs/2026-09-18-host-scheduled-collection-design.md)。
   （`executor.py` / `notify.py` 仍未建，§14 第 2、6 项照旧待办。）
2. 超阈值推送飞书（与项目 webhook 共用密文链路）
3. 7d/30d 增长率、多主机对比、趋势预测 —— **前两半已完成（2026-09-17）：主机详情页趋势卡片新增
   「较窗口起点」（最早/最新两个有该指标的点之差 + 百分比，起点为 0 时只给绝对差），
   列表页新增只读的多主机对比页 `/projects/{project_id}/monitoring/compare`；
   **趋势预测仍留后续**（只呈现已采数据，不引入新的存储/阈值/采集，线性回归预测在"每天一次 +
   手动触发"的数据形态下是假精度）。设计见
   [`docs/superpowers/specs/2026-09-17-host-metrics-compare-and-growth-design.md`](../superpowers/specs/2026-09-17-host-metrics-compare-and-growth-design.md)
   （§5 说明为什么砍掉预测）。本项**不勾掉**：预测没做。
4. ~~凭据下沉到单主机（现在项目级）~~ → **已完成，见上方说明**
5. ~~批量启用/停用（需要给 `host_assets` 加 `enabled` 列 + 新迁移）~~ → **已完成，见上方说明**
6. 密钥上传（浏览器上传私钥到服务端）——**仍未做**，会引入"把私钥写进服务器"的额外权限面，需单独设计

---

## 附录 A：本次评审的复现命令

```bash
# 基线（动手前）
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py
# 实测：1 failed, 1293 passed —— 唯一红：test_migration_v1_to_v2_and_downgrade_protection

# F2：6 条路由全 500（用 conftest 的 server_app/login 夹具 + TestClient(raise_server_exceptions=False)）
#   实测 500：/api/monitoring/assets | …?project_id=… | report | metrics | metrics/summary
# F3：两个写函数必抛
#   upsert_asset   -> sqlite3.OperationalError: no such column: id
#   insert_metrics -> sqlite3.OperationalError: no such column: id
# F9：删主机不删指标（直接 SQL 造数后 delete_asset）
#   assets=0, metrics=1
# M1：wheel 里没有 collector/reporter
.venv311/bin/python -m pip wheel . --no-deps --no-build-isolation -w /tmp/whl

# M3/M4：换算错误
printf 'Filesystem Size Used Avail Use%% Mounted on\n/dev/vda1 500G 350G 150G 70%% /\n' \
  | awk 'NR==2{printf "%.0f", $2/1024}'      # -> 0
printf 'Mem: 16777216 8388608 8388608\n' \
  | awk 'NR==2{printf "%.0f", $2/1024}'      # -> 16384（应为 16）
```

---

## 15. 实施结果（S0–S7 已完成）

### 15.1 计划里没有、实施时才暴露的三条

| 新增发现 | 处理 |
| --- | --- |
| `routes_monitoring` 的 8 条写路由此前**不在**出口套件的 `_S2_ROUTERS` 覆盖内 | 已把 `routes_monitoring` 纳入 `_S2_ROUTERS`：8 条 POST（含新增的主机级凭据路由 `/hosts/{ip}/credential`）现在都受"越权者持有效会话 + 有效 CSRF → 404 且整库零副作用"的用例覆盖 |
| `secret_world` 夹具里没有主机/凭据 | 已补上（含一条**真** SSH 口令）：第 4 条"响应体不含秘密"扫描因此**自动延伸到 5 个监控页面**，明文与密文都进探针 |
| `pyproject.toml` 的 `setup.py` 其实**不需要**：实测没有它 `pip wheel` 也能从 `iims/__init__.py` 读出版本号 | 直接删掉 `setup.py`（Dockerfile 的 `COPY` 同步改掉）——比"改成读文本"更干净，M2 从根上消失 |

### 15.2 各步落地的东西

| Step | 落地物 |
| --- | --- |
| **S0** | API/报告路由迁到 `/projects/{project_id}/monitoring*`；`upsert_asset` / `insert_metrics` 改 `ON CONFLICT`；`delete_asset` 连带删指标并返回条数；基线红测修到 v4；`packages` 补 `collector`/`reporter`、`paramiko` 进 `server` extra、删 `setup.py`；死文件 `iims_server/config/hosts.json` 移成 `docs/req/hosts.sample.json` |
| **S1** | `MetricSpec`（名字/标签/命令/是否数值/**换算系数**/是否允许空）；远端只吐字节、换算回 Python；成败看退出码；`allow_empty`；文本截断；`_open_ssh_client` 唯一连接缝；失败主机写回结果；总时间预算；`host_collect.py` 读 `host_credential` → 解密 → 采集 → 落库 → per-host 结果 |
| **S2** | 时间戳统一 `models.now_text()`（含 `upsert_credential`）；`latest_collected_at`；`import_assets` 单事务导入；`host_csv.py` 纯函数解析器（BOM/CRLF/表头/注释/引号/行号错误/行数上限） |
| **S3** | `project_monitoring.html`：概览 + 三态凭据卡 + 按环境分组的主机表 + 红黄牌 + 批量删除 + CSV 导入（失败回填与逐行错误） |
| **S4** | `host_collect.html`：凭据状态 + 主机勾选 + 同步采集 + 每台成败；`host_form.html`（编辑时 IP 只读） |
| **S5** | `host_detail.html`：13 项指标卡（缺值显示「—」）+ 3 张内联 SVG 折线（缺值不补 0）+ 历史快照表（7/30 天、分页） |
| **S6** | 报告下载（自包含 HTML + RFC 5987 中文文件名，过 `safe_name_component`）；项目详情页第三入口与主机计数；4 张守卫注册表；冒烟 +6 项 |
| **S7** | `architecture.md`（模块表 / DAO 列表 / 注册顺序 / 项目作用域硬要求）、`server-ops.md` §8 主机监控运维、`pitfalls.md` §7.2 九条、`AGENTS.md`（§1/§3/§4.6/§6） |

### 15.3 验证（都是实测）

```bash
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py
#   实施前：1 failed, 1293 passed
#   实施后：1484 passed（+191 条用例：DAO 30 / 凭据 20 / 采集层 21 / 编排 20 / CSV 22 / 监控页面与 API 53）
.venv311/bin/python scripts/smoke_server.py
#   实施前：39 项通过（不含监控）；实施后：44 项通过，0 项失败
.venv311/bin/python -m pip wheel . --no-deps --no-build-isolation -w /tmp/whl
#   collector: True / reporter: True（实施前两者都是 False）
```

**未做（有意留到后续）**：定时采集（依赖 S4 调度器）、告警推送、密钥上传。
批量启用/停用与凭据下沉到单主机在**后续一轮**已交付（见 §14 顶部说明）。
真机 SSH 采集**没有**在开发环境验证过（AGENTS.md §2 第 2 条禁止连真实主机）——
首次上生产请在页面上先用一台机器点「立即采集」确认。
