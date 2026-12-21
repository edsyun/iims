# 贡献指南

感谢关注 IIMS（智能巡检系统）。本文面向想改代码的贡献者；[`AGENTS.md`](AGENTS.md)
是仓库「当前真实成立的约定」完整版（面向人与 AI 代理），本文是从中提炼的对外贡献版。

参与本项目即表示同意遵守 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。

## 环境搭建

需要 **Python 3.11+**。测试全部离线——不连真实数据库、不发真实网络请求：

```bash
python3.11 -m venv .venv311
.venv311/bin/pip install -e '.[server,test]'
.venv311/bin/python -m pytest -q          # 默认套件必须全绿
```

可选的浏览器端到端车道（**opt-in**：缺 Chromium 时用例 skip 而不是红）：

```bash
.venv311/bin/pip install -e '.[browser]' && .venv311/bin/python -m playwright install chromium
.venv311/bin/python -m pytest -m browser -q
```

## 仓库布局

| 位置 | 职责 |
| --- | --- |
| `iims_server/core/` | 纯 Python 巡检引擎层（不依赖 Web 框架，可在最小 Linux / cron / CI 环境运行） |
| `iims_server/` 其余 | 服务端：FastAPI + SQLite + 服务端渲染，唯一入口 `iims-server` |
| `tests/` | 全离线测试 |
| `docs/designs/` / `docs/_archive/2026-12-21-process/plans/` | 设计稿与规划稿（实现后回写） |
| `docs/dev/` | 开发约定（架构 / 测试 / 踩坑 / 运维） |
| [`AGENTS.md`](AGENTS.md) | 当前真实成立的约定全文，**改代码前必读** |

## 硬性边界（违反即视为 bug）

这些不是风格偏好，是承重约束，每条都真实踩过坑：

1. **`core/` 绝不 import Web 框架或图形库**；数据库驱动（PyMySQL / redis）只在函数内
   延迟导入。为什么：`core` 必须能在无图形环境的最小环境里运行，顶层 import 会让
   未装驱动的环境连 `import iims_server.core` 都挂。
2. **测试绝不连真实数据库、不发真实网络请求**。用假连接注入：
   `check_db_instance(instance, _connect=lambda i: fake_conn)`，或 monkeypatch 驱动。
   为什么：可重复、可离线、不误伤真实环境。
3. **会落盘的测试必须先重定向数据目录**（`config.DATA_DIR`、`report.REPORTS_DIR` 等，
   完整清单见 `docs/dev/testing.md`）。为什么：否则会污染真实用户数据。
4. **路径在调用时按现值计算**，绝不模块级固化。为什么：切项目 / 换数据目录后，
   写死的路径指向旧位置，测试也无法重定向。
5. **每类阈值只有一个来源**（`core/config.py`、`core/host_thresholds.py`、
   `dao/alert_rules.DEFAULT_THRESHOLDS` 等）。新增阈值必须登记进唯一来源并在
   `AGENTS.md` §4 挂号，禁止散落硬编码。
6. **拿不到的指标不要输出**，展示一律「-」或「明细不可得」，绝不 0 冒充；
   用户可见文案一律中文且可操作。
7. **版本号只有一个来源**：`iims_server/__init__.py` 的 `__version__`；
   比较版本走 `iims_server.version_tuple()`。
8. **新增 Python 子包必须同步 `pyproject.toml` 的 `[tool.setuptools] packages`**——
   漏掉不报错，非 editable 安装（真实 wheel / Docker）运行期才 ImportError。
9. **服务端单 worker + 进程内调度**，部署禁止多副本。为什么：SQLite 单写者 +
   进程内定时任务，多副本会让定时巡检重复触发。
10. **「表为唯一权威」**：服务端不读写磁盘上的 `targets.json` / `hosts.json`，
    SQLite 表才是权威；主机清单同理。

## 提交与 PR

- 提交信息用 Conventional Commits（仓库提交历史即样例）：`feat` / `fix` / `docs` /
  `refactor` / `test` / `chore` + 中文一句话描述。
- 分支流程：Fork 仓库 → 从主干拉特性分支 → 提 PR 回主干。
- PR 描述模板见 [.gitee/PULL_REQUEST_TEMPLATE.md](.gitee/PULL_REQUEST_TEMPLATE.md)，
  核心两项：**测试证据**（贴 pytest 命令与输出）、**影响面自查**
  （是否触碰阈值口径 / 数据库迁移 / 权限边界 / 文档同步）。

## 如何新增一个巡检能力（速查）

以「新增一类检查项」为例，涉及落点（详细展开见 `AGENTS.md` 与 `docs/dev/architecture.md`）：

1. 检查逻辑进 `iims_server/core/`（纯函数优先；碰网络的部分把连接 / session 作参数注入）；
2. 数据模型（dataclass）与落库 / 还原字段**成对改**（新增字段要对老轮次缺键安全）；
3. 报告分区进 `core/report.py`（None = 整段不出现；失败要写「明细不可得：原因」，
   不许让分区静默消失）；
4. Web 路由与模板按既有「页面 / 写操作 / API」三段模式；
5. 离线测试覆盖判定边界与落库还原形状；
6. 文档同步：设计稿回写 + `AGENTS.md` 对应小节。

## 测试怎么写

- 假驱动模式与数据目录重定向清单见 [`docs/dev/testing.md`](docs/dev/testing.md)；
  会落盘的用例必须先重定向（autouse 夹具已处理设置文件，业务目录要自己改）。
- 新增能力必须带离线测试；报告断言参考既有测试的「还原形状与渲染输出」两层断言。
- 浏览器车道四条硬约束见 [`docs/dev/browser-testing.md`](docs/dev/browser-testing.md)。

## 文档同步原则

实现与文档必须同步：新增指标 / 改口径 / 改边界时，更新对应设计稿与 `AGENTS.md`。
「文档写 A、代码做 B」是这个仓库里最高级别的 bug。

## 许可证

提交 PR 即表示同意将你的贡献按 [Apache License 2.0](LICENSE)（含显式专利授权条款）
授权给本项目与所有用户；版权归属见 [NOTICE](NOTICE)。
