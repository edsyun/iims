# 设计（规格）：主机 agent 上报令牌随配置包迁移

- 日期：2026-11-08
- 状态：已实现（v1.1.4）
- 关联：[v0.4 实施设计 §2](../_archive/v1.0/designs/2026-09-14-v0.4-implementation-design.md)（包格式权威定义）、
  [2026-09-28 导出设计 §6.4](2026-09-28-project-export-design.md)（主机清单存在性语义）、
  AGENTS.md §4.3（agent 通道口径）

## 1. 问题与目标

配置包导出（含批量导出）能把项目检查项、数据库实例、飞书 webhook、主机清单搬到另一台服务器，
但**主机 agent 上报令牌不在包里**。已装 agent 的主机迁移后，新服务器的 `host_agent` 表没有
令牌哈希 → 心跳 401 → 必须逐台在 Web 上重新生成令牌并用新安装命令**重装 agent**。

**目标**：令牌（的哈希）随包一起走；导入端还原哈希后，主机上同一份 `agent.conf`
（同一个明文令牌）**直接心跳成功，零重装**。

**为什么可行**：令牌校验链是「agent 提交明文 → 服务端 `sha256(明文)` → 查
`idx_host_agent_token` 部分唯一索引」。服务端**只存哈希不存明文**，把哈希搬过去，
持有原明文的 agent 就能通过鉴权。明文本身在服务端不存在，想导也导不出来。

## 2. 包格式（`format_version` 保持 1，增量可选字段）

`host_assets[*]` 条目新增两个**可选**键（非空才写，与 `password` 键省略约定一致）：

| 键 | 形态 | 含义 |
| --- | --- | --- |
| `agent_token_hash` | 64 位小写 hex | `sha256(明文令牌)`；非法形状在解析时**清洗成空串**（绝不因一条坏哈希丢弃主机条目） |
| `agent_token_created_at` | 时间文本 | 随哈希一起导出/还原，保住详情页"令牌创建于"的显示连续性 |

- **老读新**：旧版 `HostAsset.from_dict` 只取已知键，未知键忽略 → 优雅降级（令牌不迁移，其余照旧）。
- **新读老**：键缺失 = 同空 = 导入端不动本地令牌。
- 桌面端 / CLI 的包本来就没有 `host_assets` 键（`hosts_known=False`），完全不受影响。

## 3. 导入语义（关键不变量）

| 场景 | 行为 |
| --- | --- |
| 包内条目 `agent_token_hash` 非空，overwrite / new | **以包为准** upsert；本地哈希不同 = 轮换（清 `token_used_at`/`agent_version`/`last_error`），相同 = no-op **不碰行**（保住心跳痕迹） |
| 包内条目 `agent_token_hash` 非空，merge | **只填空**：本地行缺失或哈希为空才写；绝不覆盖本地已有令牌（merge 是非破坏语义，默认预选的就是它） |
| 包内键缺失 / 为空 / null | **绝不动本地令牌，绝不清空**——包是配置的搬运工，不做吊销（与 `replace_assets` "绝不毁凭据"同一教条） |
| 哈希已被**别的** `(scope, ip)` 占用 | 跳过写入 + 计数 + warning 日志（只打 slug/ip），**导入不失败**（场景：同一包导两次成了两个新项目，撞 `idx_host_agent_token` 全表部分唯一索引） |
| `collection_method` | 仍由包内主机条目经 `host_dao.replace_assets` 决定；令牌还原**不切方式**（否则出现两个权威） |
| 运行时字段（`token_used_at` / 心跳 / 待采槽 / `last_error`） | 不导出，导入端从零开始 |

实现入口：`iims_server/dao/host_agent.py::restore_token`（scope 第一位置参数；返回
`"written"/"kept"/"conflict"` 三态），由 `iims_server/bundle_import.py::_write_hosts`
在 `replace_assets` 落定资产行之后逐台调用。

## 4. 导出语义

- `iims_server/bundle_export.py::_host_to_dict`：`host_agent` 行哈希非空才写两键；
  吊销后（`clear_token` 清哈希留行）导出形态与"从未生成"一致。
- 哈希**不受 `include_secrets` 控制**：它是 192bit 高熵令牌的无盐 sha256，不可逆、
  不绑本机密钥（SSH 凭据密文 AAD 绑 ip/项目，令牌哈希不绑——所以能搬）；包整体加密。
- 哈希**不计入 `contains_secrets`**（core `_payload_has_secrets` 只认 password/webhook）。
- 批量导出（`POST /projects/export/bundle`）与单项目导出共用同一 `build_payload`，
  无需任何新开关。

## 5. 页面与审计

- 预览页（`_warnings`）：包内带令牌时提示「项目「X」包含 N 个主机上报令牌，导入后已装
  agent 无需重装」；`PlannedProject.agent_tokens` 计数走 `_PLAN_FIELDS` 白名单进展示件。
- 导入成功重定向带 `tokens=` / `token_conflicts=`，项目页摘要渲染「迁移上报令牌 N 个」。
- 审计：`import_bundle` detail 加 `agent_tokens`（包内容计数）；`export_bundle` detail 加
  `agent_tokens`（实际导出的哈希个数）。两处都**只有计数，哈希绝不进审计**——键集合
  守卫见 `tests/test_server_audit_secrets.py::DETAIL_KEYS`。
- **硬边界**：`_without_secrets`（预览副本）把令牌哈希一并清空——预览结构、展示件、日志
  零秘密形态（哈希虽不可逆，但它是"验证某个明文是否正确"的凭据形态）。

## 6. 不变的事

- **明文令牌永不出服务端**：只在 `generate_token` 返回值里出现一次；包里只有哈希。
- **安装命令刷新即不可再现**：导入端还原的是哈希，不是明文——想再看安装命令仍走主机
  详情页重置令牌（轮换）。
- SSH 凭据（`host_credential` / `host_credential_override`）**依旧不随包迁移**（密文 AAD
  绑 ip/项目，跨机必错配），由用户在新机器上重配——令牌哈希是刻意开出的唯一例外。
- `host_agent` 表 DDL 不变；`upsert_token` / `clear_token` / 鉴权链路零改动。

## 7. 测试策略（全部离线）

| 层 | 文件 | 验收点 |
| --- | --- | --- |
| core | `tests/test_project_bundle.py` | 字段往返、非法哈希清洗、非空才写、明文手写包可读、`ImportReport.summary` 文案 |
| 导出适配器 | `tests/test_server_bundle_export.py` | 哈希+创建时间导出、无令牌/吊销键缺席、`include_secrets=False` 照导、密封包搜不到明文 |
| 导入适配器 | `tests/test_server_bundle_import.py` | new 还原+`authenticate` 命中、overwrite 轮换/幂等 no-op 保 `token_used_at`、merge 只填空、老格式包不动本地令牌、唯一索引冲突跳过不失败、预览计数+去哈希 |
| 闭环 | `tests/test_server_bundle_roundtrip.py` | **头号验收**：生成令牌 → HTTP 导出 → 空主机表导入 → 同一明文 `POST /api/agent/heartbeat` **200**（零重装） |
| Web | `tests/test_server_web_bundle_import.py` | 预览提示文案、展示件/页面/审计无哈希、重定向 `tokens=`、审计 `agent_tokens` |
| 审计契约 | `tests/test_server_audit_secrets.py` | `DETAIL_KEYS` 两条 action 的键集合同步 |
