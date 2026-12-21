# 权限与身份安全增强 PRD v4 · 正文归档与追溯说明

**归档日期**：2026-12-02  
**代码基线**：`develop` / `f64d4228`  
**正文归档**：[prd-rbac-menu-permission-2026-12-01.md](../designs/prd-rbac-menu-permission-2026-12-01.md)  
**原文路径**：`deliverables/product-strategy/prd-rbac-menu-permission-2026-12-01.md`

## 1. 为什么有这份归档

最终评审（[2026-12-01-rbac-menu-permission-prd-final-review.md](2026-12-01-rbac-menu-permission-prd-final-review.md)）与 M1/M2 技术设计都以 PRD v4 为需求基线，但原文所在目录 `deliverables/` 被 `.gitignore` 排除，不进版本控制；2026-12-02 核对时，本地该路径下的文件已退化为 194 行的 v1 菜单稿，不含 §4 组合鉴别、§5 职责分离、§9 密钥与 28 项验收编号。

为让后续实现、验收和评审能引用同一份正文，已从 2026-12-01 17:18 的 Codex 会话日志中恢复 v4 正文，按 2026-12-02 要求归档到 `docs/designs/`（原在 `docs/plans/`）。注意 `docs/designs/` 会随公开仓分发，公开前需确认该 PRD 的内部信息可公开。

## 2. 恢复来源与完整性

| 项 | 值 |
| --- | --- |
| 来源 | 2026-12-01 17:18 的 Codex 会话日志（`rollout-2026-12-01T17-18-17-01a230e5-cfbf-7b81-8f33-d355b33482b8.jsonl`）中对该文件的 `sed -n '1,260p'` 与 `sed -n '260,550p'` 输出 |
| 恢复方式 | 两段输出按第 260 行拼接，剔除第二段末尾追加的 `rg` 输出；未改写任何字句、表格或链接 |
| 行数 | 483 |
| 字符数 | 26,614（UTF-8 解码后） |
| 字节数 | 63,465 |
| sha256 | `3f51184149cd72854a6f9065bf37e567a94e88799f231217b7aebb9e887ca680` |
| 结构校验 | §1–§13 标题齐全；28 个验收编号 A01–A08 / R01–R07 / L01–L08 / U01–U04 / C01 唯一且连续；16 个相对链接全部可解析（`docs/designs/` 与原文目录同为仓库根下两级，`../../` 语义不变） |
| 未恢复内容 | 无；正文至 §13 末尾完整 |

若将来找到原始 v4 文件，先比对 sha256。不一致时以原文为准，保留本归档并记录差异，不要静默覆盖。

## 3. 文档链

| 时间 / 提交 | 文档 | 角色 |
| --- | --- | --- |
| 2026-12-01 | `deliverables/product-strategy/prd-rbac-menu-permission-2026-12-01.md`（v1，194 行） | 原菜单权限稿；其中“viewer 仅 7/16 可用”“按能力隐藏 9 个入口”等结论已在 v2 撤销 |
| 2026-12-01 | [2026-12-01-rbac-menu-permission-prd-v2-review.md](2026-12-01-rbac-menu-permission-prd-v2-review.md) | v2 评审（F1–F18），末尾附 v3 修订落点 |
| 2026-12-01 | 本归档 PRD v4 | 三项功能的需求基线：组合鉴别、职责分离、独立审计保护 |
| 2026-12-01 | [2026-12-01-rbac-menu-permission-prd-final-review.md](2026-12-01-rbac-menu-permission-prd-final-review.md) | v4 最终评审（F01–F12） |
| 2026-12-01 / `9c440cb7` | [2026-12-01-mfa-identity-design.md](../designs/2026-12-01-mfa-identity-design.md) | M1 技术设计（A01–A08） |
| 2026-12-01 / `57053d3f` | [2026-12-01-rbac-separation-design.md](../designs/2026-12-01-rbac-separation-design.md) | M2 技术设计（R01–R07） |

## 4. 最终评审 F01–F12 的实现状态（截至 `f64d4228`）

| 编号 | 状态 | 主要落点 |
| --- | --- | --- |
| F01 绑定许可 | ✅ | [mfa.py](../../iims_server/mfa.py)：签发人≠目标、摘要存储、限时单次核销；A02/A06 有用例 |
| F02 绑定即撤销旧凭据 | ✅ | 状态机 + `credential_version` 提升 + 会话/Token 吊销；A04/A07 有用例 |
| F03 唯一职责人员恢复 | ✅ 代码 / ⚠️ 说明 | 最后有效职责人员守卫 + 离线 `duty-grant/duty-revoke/duties-status`；R03/R06 有用例。“三职责最低、六人冗余”见 v4 §12 风险表，运维手册尚未展开 |
| F04 独立审计读取权 | ❌ | 属 M3；当前只有 `audit_log` 与 `/admin/audit`（已改挂 `VIEW_AUDIT`），无独立接收端、具名断言与读取留痕 |
| F05 主密钥备份/恢复 | ⚠️ | [server-ops.md](../dev/server-ops.md) §2 有成对备份、指纹核对与恢复步骤；缺隔离副本演练与“永久丢失→受控重新初始化”的可执行记录 |
| F06 审计容量/断链行为 | ❌ | 属 M3；无 spool、硬容量与满盘拒写逻辑 |
| F07 断链修复凭据 | ❌ | 属 M3；无独立投递链路与修复入口 |
| F08 最小管理投影/导入边界 | ✅ | `list_management_directory` / `users.list_directory`；新建项目不自动授角色；导入逐目标要求 `EDIT_PROJECT`，整批零写入；R07 有用例 |
| F09 旧超管使用点清单 | ✅ | `can/capabilities_for/scope_for_user` 三处按 `strict` 收敛；强制模式拒绝 Web 旧标志授权；授权选择器与角色文案已调整；R01/R04 有用例 |
| F10 TOTP 参数与再鉴别 | ✅ | TOTP 参数固定；`POLICY_RANGES` 限定策略；高风险写路由统一 5 分钟再鉴别；重发恢复码保留 TOTP 种子 |
| F11 导航与代码边界 | ✅ | 全局安全入口在全局侧栏；项目导航守卫仍只扫描 `project-nav`；未重构全局侧栏 |
| F12 容量/版本检查/M3 验收拆分 | ⚠️ | 降级保护与发布入口版本核验已实现；容量基线与“本地契约 vs 远端集成验收”随 M3，尚未开始 |

## 5. 验收场景状态

| 场景组 | 状态 | 证据 |
| --- | --- | --- |
| A01–A08（组合鉴别） | ✅ | [test_server_mfa.py](../../tests/test_server_mfa.py) 20 例 |
| R01–R07（职责分离） | ✅ | [test_server_global_roles.py](../../tests/test_server_global_roles.py) 15 例 |
| L01（本地事件契约） | ⚠️ 部分 | 登录/MFA/审批等审计动作已落 `audit_log`；独立端可查未实现 |
| L02–L08（独立审计端） | ❌ | M3 未开始：无接收端、队列、健康页、查询/导出、容量与修复闭环 |
| U01–U02 | ✅ 基本覆盖 | 凭据版本/会话吊销；离线职责恢复 |
| U03–U04 | ⚠️ 部分 | 备份/恢复与降级保护文档已有；无隔离副本演练、永久丢失重新初始化演练、发布入口强制校验记录 |
| C01 | ⚠️ 部分 | 新增控件按当前项目能力判断；既有八模块按钮错显按 v4 §1.1 明确不修，验收未闭环 |

最近一次离线核对：`tests/test_server_mfa.py` + `tests/test_server_global_roles.py` + `tests/test_server_rbac.py` 共 53 passed；`tests/test_server_audit_secrets.py` + `tests/test_server_web_project_entries.py` + `tests/test_server_projects_isolation.py` 共 134 passed / 1 failed，失败项为 v4 §11 已点名的 `test_bundle_router_is_included_before_projects_router`（FastAPI/Starlette 路由包装兼容问题，仍未定论）。

## 6. 维护约定

- 引用 PRD v4 时一律链接本归档，不再链接 `deliverables/` 下的原路径；该路径不受版本控制，且当前内容是 v1。
- 若原文后续修订为 v5，新建归档文件并在本表登记，不覆盖 v4；本归档保持 v4 原文不变。
- 本归档只解决可追溯性，不改变 v4 的“功能尚未实施”状态声明；实现进度以代码、测试与本表为准。
