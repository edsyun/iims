# 主机监控：启用/停用 + 凭据下沉到单主机（设计）

> 日期：2026-09-17
> 范围：`docs/_archive/2026-12-21-process/plans/主机监控Web界面-实施规划.md` §14「后续工作」里的第 4 项与第 5 项。
> **不含**定时采集、告警推送、密钥上传（前者依赖尚未创建的 S3/S4，后者另行立项）。
> 前置：S5 主机监控已落地（`host_collect.py` / `host_csv.py` / `routes_monitoring.py` /
> `collector/ssh_collector.py` / 四个模板 / 1484 条全绿）。

---

## 1. 目标与非目标

### 目标

1. **主机启用/停用**：`host_assets` 加 `enabled` 列（v5 迁移），列表页可批量启停
   （**勾选一行即单行启停**——不另做"单行切换"按钮：那需要一套额外的路由与表单，而批量按钮已经
   完全覆盖单行场景）；停用的主机不参与采集、不计入告警统计、不出现在报告里，
   但列表/详情/历史指标照常可查。
2. **凭据下沉到单主机**：在项目级默认凭据之上加一层**稀疏的主机级覆盖**，让"60 台同构机器配一次"
   与"少数机器用另一个账号"两件事同时成立。

### 非目标（明确不做，避免范围蔓延）

| 不做 | 理由 |
| --- | --- |
| 定时采集 | 依赖 S3（`executor.py`）/ S4（`scheduler.py`），尚不存在；设计见 `docs/_archive/v1.0/designs/2026-09-14-v1.0-server-web-multi-user-design.md` §7.4 |
| 告警推送（飞书） | 仓库里 `feishu_webhook_enc` 只解决"密文怎么存"，**没有任何发送代码**；属 S4「调度与通知」 |
| 密钥上传（浏览器上传私钥内容） | 会引入"把私钥写进服务器"的额外权限面（文件命名/路径穿越/落盘权限/备份与清理），单独走一遍设计 |
| 「批量把一套凭据应用到所选主机」 | 两级回退已经覆盖"多数同构 + 少数特例"；再加批量应用是同一需求的第二种表达方式（YAGNI） |
| 停用时清理历史指标 | 数据保留是既定口径（停用 ≠ 删除） |
| CSV 导入第 5 列 `enabled` | 导入的主机一律启用（新导入的就是要采集的）；少一列少一处歧义 |

---

## 2. 已确认的三项决策

| 决策 | 选择 |
| --- | --- |
| 凭据下沉模型 | **两级回退**：`host_credential`（项目级默认）+ 新增 `host_credential_override`（主机级覆盖，稀疏） |
| 密钥上传 | **不在本轮**（覆盖表只存 `password_enc` + `key_path_enc` 服务端路径，与项目级同构） |
| 停用语义 | **报告排除 + 不参与告警统计**，但列表/详情/历史指标仍可查 |

---

## 3. 数据模型：追加 v5 迁移

### 3.1 迁移脚本

`iims_server/migrations.py` **只在末尾追加**（v3/v4 原样不动——即使尚未提交，Docker 部署路径
可能已经跑过 v4，改写已执行过的迁移会让线上库的 `schema_version` 与实际表结构脱节）：

```sql
-- 主机启用/停用。老库里的既有行自动得到 1（常量默认值），不需要数据回填。
ALTER TABLE host_assets ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1;

-- 主机级凭据覆盖：稀疏表。有行 = 覆盖，无行 = 回退项目级默认。
CREATE TABLE IF NOT EXISTS host_credential_override (
  scope        TEXT NOT NULL,
  ip           TEXT NOT NULL,
  username     TEXT NOT NULL DEFAULT 'root',
  password_enc TEXT NOT NULL DEFAULT '',
  key_path_enc TEXT NOT NULL DEFAULT '',
  updated_at   TEXT NOT NULL,
  PRIMARY KEY (scope, ip),
  FOREIGN KEY (scope, ip) REFERENCES host_assets(scope, ip) ON DELETE CASCADE
);
```

### 3.2 两个关键设计点

**（a）复合外键是**新表**才有的机会。**

`host_metrics` 没有指向 `host_assets(scope, ip)` 的外键，所以"删主机"必须在 DAO 层显式连带删指标
（规划 §0 的 F9）。`host_credential_override` 是**新表**，不受"SQLite 事后无法给已有表补外键"的限制，
因此**直接建复合外键**：删主机时覆盖自动清掉，不重复踩那个坑。`host_assets` 的 PK `(scope, ip)`
满足外键目标要求（PK 或 UNIQUE）。

`delete_asset` 的现有实现（先删指标、再删资产）不需要改：删 `host_assets` 那一句会级联清掉覆盖。

**（b）AAD 必须按主机绑定。**

`secretstore` 的 AAD 是 `core_secrets.record_aad(record_id, project_id)`，`project_id` 一律 slug。
覆盖行的两个字段用：

| 字段 | `record_id` |
| --- | --- |
| `password_enc` | **`ip`** |
| `key_path_enc` | **`f"{ip}#key"`** |

**为什么不能复用项目级的 `"host_credential"` / `"host_credential_key"`**：那样 A 机的密码密文被复制到
B 机的覆盖行里仍然能解开——"某台机器忽然用了别人的密码"会表现成认证失败，而没人会想到是密文被搬运过。
绑上 ip 之后这种搬运会**响亮地解密失败**。

**为什么不会撞上项目级哨兵串**：`ip` 经过 IPv4 校验（`ipaddress.IPv4Address`，写入口与 CSV 导入
共用同一条判定），只可能含数字与点，结构上不可能等于 `"host_credential"` 或 `"host_credential_key"`。
`#` 也不出现在合法 IPv4 里，所以 `"… #key"` 不会与某个 ip 的密码 `record_id` 相同。

### 3.3 时间戳

`updated_at` 一律走 `models.now_text()`（本地时区 + 偏移），与 v5 之前统一过的口径一致。

---

## 4. DAO 层（`iims_server/dao/host_monitor.py`）

所有函数**`scope` 是第一个位置参数且无默认值**（`tests/test_server_memberships.py` 的守卫继续覆盖）。

| 函数 | 签名要点 | 说明 |
| --- | --- | --- |
| `list_assets` | `(scope, conn, project_id, *, only_enabled: bool = False)` | 默认返回全部（列表页要看到停用的）；报告与采集传 `only_enabled=True` |
| `list_override_ips` | `(scope, conn, project_id) -> frozenset[str]` | 有覆盖的主机 ip 集合。**一条查询**，供列表页打"本机凭据"标记用（避免逐台查一遍） |
| `set_enabled_many` | `(scope, conn, project_id, ips: Sequence[str], *, enabled: bool) -> int` | 照 `instances.set_enabled_many`：空列表短路返回 0（`IN ()` 是语法错误）、`db.transaction` 一层、返回命中行数 |
| `get_credential_override` | `(scope, conn, project_id, ip) -> HostCredential \| None` | 复用现有 `HostCredential` 读模型（它是纯密文持有者，不区分来源） |
| `upsert_credential_override` | `(scope, conn, project_id, ip, *, username, password, key_path, master_key=None, now=None) -> HostCredential` | 三态语义与 `upsert_credential` **完全同构**：`None`=不修改 / `""`=显式清空 / 有值=加密落库；密钥不可读且要写非空 → `SecretKeyUnavailableError` |
| `delete_credential_override` | `(scope, conn, project_id, ip) -> bool` | 未命中返回 `False`（越权仍 `PermissionError`，两者可区分） |
| `resolve_credential` | `(scope, conn, project_id, ip) -> ResolvedCredential` | **只返回密文行 + 来源**，不做解密 |

```python
@dataclass(frozen=True)
class ResolvedCredential:
    """一台主机实际生效的凭据（**密文形态**）与它的来源。"""
    credential: HostCredential | None
    source: str          # "override" | "project" | "none"
```

### 4.1 `AssetInfo` 与两条"不许动 enabled"的不变量

- `AssetInfo` 增加 `enabled: bool` 槽位（`from_row` 里 `bool(row["enabled"])`），否则列表页拿不到它。
- **`upsert_asset` 的 `DO UPDATE` 不触碰 `enabled`**：编辑元数据（类型/环境/备注）不该把一台
  刻意停用的主机重新启用。
- **`import_assets` 的 `DO UPDATE` 同样不触碰 `enabled`**：CSV 导入是"更新清单里的元数据"，
  不是"把清单里出现过的机器全部启用"。这两条各配一条用例（"停用后重新导入，仍然是停用"）。

### 4.2 项目详情页的主机计数口径

`routes_projects.py` 的 `N 台主机` 用**默认口径（含停用）**——它表达"这个项目登记了多少台主机"，
是资产盘点而不是巡检范围。（若要显示巡检范围，那是列表页"异常分区 M 台"的职责，见 §7.1。）

**为什么解析放 DAO、解密不放 DAO**：回退规则是纯数据问题（选哪一行），只有一处实现才好单测；
而"解密"是秘密边界，`dao/instances.py` 已经写明"读函数只返回 `password_enc`，**不提供任何顺手解密的
读接口**"，本设计沿用同一条边界——解密留在 `host_collect.py`。

**越权与"不存在"不可区分**：`scope.require(project_id)` 先跑，越权一律 `PermissionError`。

---

## 5. 采集层（`iims_server/collector/ssh_collector.py`）

### 5.1 签名变更

| 函数 | 变更 |
| --- | --- |
| `collect_host_metrics(host, username, password, key_filename, ...)` | **不变**（它的用例全部保留） |
| `collect_all_hosts(hosts, credentials_by_ip, *, connect_timeout, command_timeout, budget_seconds, max_workers)` | 从"一套凭据给所有主机"改成**每台主机各自的凭据** |

**为什么不做成"新增一个 multi 版本、旧的留着"**：生产调用方只有 `host_collect.collect_hosts` 一处，
留两个入口就是在堆重复实现（AGENTS.md §2 第 4 条）。

**为什么凭据不进 `HostInfo`**：`HostInfo` 是带默认 `repr` 的 dataclass，把口令塞进去意味着某天有人
`logger.info(host)` 就把明文打进日志。凭据单独走映射。

映射里缺某台主机 → 那台主机以明确原因失败（"未找到该主机的凭据"），**不影响其它主机**（与"某台连不上
不影响其它台"同一条失败隔离原则）。

### 5.2 `CollectCredentials` 下移

`CollectCredentials` 从 `host_collect.py` **移到 `collector/ssh_collector.py`**，`host_collect` 再导入它
（对外名字不变）。理由：它是"SSH 认证参数"这个形状的持有者；留在编排层会造成
"采集层（低层）import 编排层（高层）"的倒挂。

---

## 6. 采集编排（`iims_server/host_collect.py`）

| 函数 | 变更 |
| --- | --- |
| `load_credentials(scope, conn, project_id)` | → `load_credentials(scope, conn, project_id, ip)`：先 `resolve_credential`，再解密。失败文案点明来源（"主机级覆盖不可用…" / "项目级默认凭据不可用…" / "尚未配置 SSH 凭据"） |
| `collect_hosts(scope, conn, project_id, ips, ...)` | ① 先按 `only_enabled=True` 取启用集合；**"已登记但停用"的 ip 记为"已停用，跳过采集"**（服务端强制，不能只靠页面上不勾）；② 为每台主机解析各自凭据；③ 传给 `collect_all_hosts` |

`CredentialUnavailable` 仍然在**一个请求都不发**的前提下抛出。

---

## 7. 路由与界面（`iims_server/web/routes_monitoring.py` + 模板）

### 7.0 路由变更清单（**不新增页面**，只加一条 POST）

| 路径 | 方法 | 变更 |
| --- | --- | --- |
| `/projects/{project_id}/monitoring` | GET | 列表页加 host 级凭据标记；批量区从 1 个 op 扩成 3 个 |
| `/projects/{project_id}/monitoring/hosts/batch` | POST | `op` 闭集合 `{enable, disable, delete}`（原来只有 `delete`） |
| `/projects/{project_id}/monitoring/hosts/{ip}/credential` | POST | **新增**：保存 / 清除本机覆盖（同一条路由，见 §7.3） |
| `/projects/{project_id}/monitoring/hosts/{ip}` | GET | 详情页加"SSH 凭据"卡片 |
| `/projects/{project_id}/monitoring/collect` | GET/POST | 只列启用主机；提示跳过台数 |
| `/projects/{project_id}/monitoring/report` | GET | 只含启用主机 |

注册顺序不变（`/hosts/batch`、`/hosts/import`、`/hosts/new` 仍在 `/hosts/{ip}` 之前）；
新增的 `/hosts/{ip}/credential` 比 `/hosts/{ip}` 多一段，与它不冲突。

### 7.1 列表页 `project_monitoring.html`

- **不新增列**：沿用现有的"状态"列。停用主机的健康状态没有意义，该列显示灰色**已停用**；
  启用主机照旧显示 未采集 / 正常 / 磁盘告警 / inode 偏高。
- IP 单元格旁加一个 `.tag`**本机凭据**标记，仅当该主机有覆盖时显示（数据来自
  `list_override_ips` 的**一次**查询）。
- 批量区从"删除所选"扩成 **启用所选 / 停用所选 / 删除所选**（照 `project_instances.html` 的三按钮，
  都用 `form="batch-form"` 关联表格外的批量表单，**绝不嵌套**）。
- `_BATCH_ACTIONS` 扩成 `{"enable": "已启用", "disable": "已停用", "delete": "已删除"}`（闭集合，
  未知 op 仍 200 中文报错）。
- `异常分区 M 台` 与红黄牌**只统计启用主机**；停用行仍显示（占一行、可点进详情）。

### 7.2 采集页 `host_collect.html`

只列**启用**主机；若存在停用主机，页面上说明"N 台已停用，已跳过"。

### 7.3 主机详情页 `host_detail.html`

新增"SSH 凭据"卡片（`can_edit` 才显示表单）：

- **生效来源**：`覆盖（本机）` / `项目默认` / `未设置`；
- **三态**：未覆盖 / 已覆盖可读 / 已覆盖不可读（原因）——**先判可读、再判原因**（沿用既有口径：
  一个恰好等于文案的真口令不能被显示成"未设置"）；
- 表单字段：`username` / `password`（`type="password"`，留空=不修改）/ `key_path` /
  `clear_password` / `clear_key_path` 复选框；
- **"保存"与"清除本机覆盖"是同一个 POST 的两个 submit 按钮**，用 `action` 字段区分：

  | `action` | 行为 |
  | --- | --- |
  | `save`（默认） | 走 `upsert_credential_override` 的三态（留空=不改 / 勾选=清空该字段 / 有值=写入） |
  | `clear` | `delete_credential_override` → 整行消失 → **回退项目默认**（忽略同表单里的其它字段） |

  `action` 是**闭集合**：未知值 → 200 中文报错，不猜、也不反射回页面。
  这样一个路由、一条审计动作，且"回退"与"部分清空某个字段"语义不会混。

- 明文与密文都不进模板上下文（只放文案与布尔）。

### 7.4 报告 `reporter/html_report.py`

`export_report` 改传 `only_enabled=True` 的资产列表 → 停用主机不出现在报告里。
报告里新增一行口径说明："本报告只含启用主机"。

### 7.5 权限与 CSRF

| 动作 | 能力 |
| --- | --- |
| 查看（含详情页的凭据三态） | `require_project(VIEW_REPORTS)` |
| 批量启停、保存/清除主机级覆盖 | `require_project(EDIT_PROJECT)` |

所有新增 POST 一律 `deps.check_csrf`（不通过 → 400）。

### 7.6 审计

- 新增动作 `set_host_credential_override`（`audit.ACTION_LABELS` 补中文名）。
- 批量启停**复用现有 `batch_hosts` 标签**，把 `op` / `hits` 记进 `detail`——批量启停与批量删除是同一个
  路由的同一个动作族，不需要第二个标签。
- `detail` **绝不放**密码、密文、私钥路径，只放用户名与两个"是否变化"的布尔。

> `tests/test_server_audit_labels.py` 用 AST 扫全部调用点，**既查缺失也查孤儿**：多写一个没人用的
> 标签同样会红，所以标签与调用点必须同时改。

---

## 8. 错误处理与降级

| 情况 | 行为 |
| --- | --- |
| 项目级默认没配、本机也没覆盖 | 采集前抛 `CredentialUnavailable`（文案："尚未配置 SSH 凭据…"）；采集页 200 重渲染提示，**一个请求都不发** |
| 有覆盖但密钥不可读 | 抛 `CredentialUnavailable`，文案点明是"覆盖"坏掉；**绝不**退化成用项目级默认去连（那会用错身份登录，比失败更糟） |
| 覆盖的存在但两个密文字段都是空串 | 视为"未配置该主机凭据"（`""` = 没有秘密），回退项目默认 |
| 停用主机被手工 POST 提交采集 | `collect_hosts` 返回"已停用，跳过采集"的结果，不发请求 |
| 批量启停传了不属于本项目的 ip | 不命中（`hits` 不增加）、不报错、零副作用（`WHERE scope=?` 兜住） |
| 升级前的老库 | `ALTER TABLE … DEFAULT 1` 让既有行全部变成启用，行为与升级前一致（原本没有"停用"概念） |

---

## 9. 测试计划

### 9.1 迁移（`tests/test_server_db.py` / `test_server_projects_isolation.py`）

- v4 带数据的库升 v5：既有主机行 `enabled=1`、既有指标与凭据不丢。
- `test_schema_shape_is_exactly_expected_at_v5`：表集合加 `host_credential_override`；列集合加
  `host_assets.enabled`。
- `test_migration_v1_to_v2_and_downgrade_protection` 的 `latest == 5`。
- 新表的外键**真的会级联**：删 `host_assets` 行 → 覆盖行消失。

### 9.2 DAO（`tests/test_server_host_monitor_dao.py`）

`enabled` 默认 1；`set_enabled_many` 的启用/停用/空列表/跨项目不命中；`only_enabled` 过滤；
`list_override_ips` 只返回有覆盖的 ip；
**"停用后编辑元数据仍是停用"**（`upsert_asset` 不碰 `enabled`）；
**"停用后重新导入仍是停用"**（`import_assets` 不碰 `enabled`）；
覆盖 CRUD 三态；`resolve_credential` 的三种来源（override 优先 / 回退 project / 都没有 → none）；
**跨主机密文互换必失败**；**覆盖与项目级密文互换必失败**；密钥不可读时写非空 → 抛错且零副作用；
删主机级联清覆盖；越权一律 `PermissionError`。

### 9.3 采集（`tests/test_server_ssh_collector.py` / `tests/test_server_host_collect.py`）

`collect_all_hosts` 对每台主机使用**各自**的凭据（假 SSH 客户端记录收到的用户名/口令哈希）；
缺凭据的主机单独失败；停用主机被 `collect_hosts` 拒（返回"已停用"且不发请求）；
覆盖优先于项目默认；覆盖坏掉时**不**回退、也**不**改用项目默认去连。
既有 `load_credentials` 的用例签名从 `(scope, conn, project_id, master_key=…)` 变为多一个 `ip` 位置参数；
`test_server_ssh_collector.py` 里 4 条 `collect_all_hosts` 用例改为传 `credentials_by_ip`。

### 9.4 Web（`tests/test_server_web_monitoring.py`）

批量启用/停用 303 + `hits`；未知 op → 200 中文报错；停用主机不计入"异常分区"计数；
报告 200 且**不含**停用主机；详情页凭据卡三态与生效来源；保存（`action=save`）→ 303；
清除（`action=clear`）→ 覆盖行消失且生效来源回到"项目默认"；未知 `action` → 200 中文报错；
覆盖不可读时降级显示而不是 500；越权 404；CSRF 400。

### 9.5 守卫注册表（一处漏了就红）

| 文件 | 注册表 | 动作 |
| --- | --- | --- |
| `tests/test_server_projects_isolation.py` | `_EXPECTED_WRITE_PATHS` | **加 1 条**：`/projects/{project_id}/monitoring/hosts/{ip}/credential`；非空跑阈值从 21 调到 22（`/monitoring/hosts/batch` 已在清单里，op 扩值不改变路径集合，无需改动） |
| 同上 | `_secret_ciphertexts` | 把 `host_credential_override` 的两个密文列纳入探针 |
| 同上 | `two_project_world` | 乙项目加一台**带覆盖**的主机，让"越权写覆盖"有真实靶子 |
| `tests/test_server_web_nested_forms.py` | `PAGES` | 详情页已在；若新增独立凭据页则要加（本设计不加独立页） |
| 同上 | `BATCH_LIST_PAGES` | 监控列表页已在（op 从 1 个变 3 个，断言不变） |

### 9.6 出口套件

详情页已在 `_PAGE_TEMPLATES` 里 → 新增的凭据卡**自动**进入"响应体不含秘密"扫描。

---

## 10. 与既有边界的契合

| 边界 | 检查点 |
| --- | --- |
| AGENTS §2.1 不 import Qt | 全部服务端 |
| AGENTS §2.2 测试不连真网 | 假 SSH 客户端；不发起真实连接 |
| AGENTS §2.9 `scope` 首参、`INTERNAL` 只许 executor/scheduler | 新 DAO 函数 `scope` 首参；本轮**不引用** `INTERNAL` |
| AGENTS §4.3 拿不到的数据不冒充 | 停用主机的陈旧指标不参与告警统计、不进报告 |
| AGENTS §5 秘密边界 | 覆盖的明文与密文都不进模板上下文、不进日志、不进 URL |
| `migrations.py` 首条规则 | v5 追加，不改 v3/v4 |
| `db.transaction` 不可嵌套 | `set_enabled_many` / 覆盖写入各一层事务，不在事务里调别的 DAO 函数 |

---

## 11. 风险

| 风险 | 应对 |
| --- | --- |
| `ALTER TABLE ADD COLUMN` 在 SQLite 上的限制 | 只加**常量默认值**的列（`NOT NULL DEFAULT 1`）是允许的；不设可变默认、不改列类型 |
| AAD 按 ip 绑定后，ip 被"编辑"过的主机解不开旧覆盖 | ip 本来就是 `host_assets` 主键的一部分，编辑页**只读**（服务端也忽略提交的 `ip=`）；真要换 ip 是"删旧增新" |
| 停用主机的历史指标长期占库 | 已有运维手段（`server-ops.md` §8.4 的手工 `DELETE … WHERE collected_at < ?`）；不引入自动清理 |
| 两级回退让人搞不清"现在到底用哪套" | 详情页显式显示**生效来源**；列表页对"有覆盖"的主机打标记 |
| 批量 op 扩成三个值后，页面上误点"停用" | 停用可逆（再点启用即恢复），且不删数据；删除仍单独确认 |

---

## 12. 落地顺序（供实施计划参考）

1. v5 迁移 + schema 守卫（含"新表真级联"用例）
2. DAO：`enabled` + `set_enabled_many` + 覆盖 CRUD + `resolve_credential` + 测试
3. 采集层：`CollectCredentials` 下移、`collect_all_hosts` 按台取凭据 + 测试
4. 编排：`load_credentials(ip)`、停用拦截、`collect_hosts` 按台解析 + 测试
5. 界面：列表页批量启停与告警口径、采集页只列启用、详情页凭据卡、报告排除停用
6. 守卫注册表 + 出口套件 + 冒烟
7. 文档同步（architecture / server-ops / pitfalls / AGENTS / 规划 §14 勾掉两项）
