# 常用命令与测试约束（从 AGENTS.md §6 下沉）

> 安装、测试、浏览器车道、Docker 冒烟的完整说明与注释。AGENTS.md 只保留一行入口。

---

## 6. 常用命令

```bash
# 安装（可编辑）；⚠️ **新增 Python 子包必须同步 pyproject.toml 的 [tool.setuptools] packages**：
# 漏掉不会报错，只会让**非 editable** 安装（Docker 的 pip install '.[server]'、真实 wheel）
# 静默缺包、运行期才 ImportError（iims_server.collector / .reporter 就这么漏过一次）。
python3.11 -m venv .venv311 && .venv311/bin/pip install -e '.[server,test]'   # 服务端（无 Qt，需 3.11）

.venv311/bin/python -m pytest -q                        # 全部测试（离线）
.venv311/bin/python scripts/smoke_server.py             # 服务端冒烟（真 uvicorn + 真 HTTP）
.venv311/bin/python scripts/smoke_docker.py             # Docker 镜像冒烟（需先起 compose）
.venv311/bin/iims-server --help                         # 唯一入口（2.0.0 起无独立 CLI）

# 浏览器自动化车道（**opt-in**，默认套件不含它 —— 缺 Chromium 时用例 skip 而不是红）。
# 真 Chromium 打真 uvicorn；四条硬约束（子进程 env / IIMS_COOKIE_SECURE=0 / 绝不连真目标 …）
# 与踩坑清单见 docs/dev/browser-testing.md。用 -m "not browser" 排除它。
.venv311/bin/pip install -e '.[browser]' && .venv311/bin/python -m playwright install chromium
.venv311/bin/python -m pytest -m browser -q

# 主机监控（S5）：冒烟只走到"建主机 / 配凭据 / 下载报告"为止，**不触发真实 SSH 采集**
# （AGENTS.md §2 第 2 条：测试与冒烟绝不连真实主机）。真机采集靠页面上的「立即采集」。
.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q   # 监控页面与 API
.venv311/bin/python -m pytest tests/test_server_ssh_collector.py -q    # 采集层（全部假 SSH）

# 周巡检报告（Excel）：装配 + 渲染 + 下载口（不连真 SSH；模板缺失时报中文错而不是 200）
# 依赖：openpyxl（已在 [server] extra 里；模板随包分发，见 reporter/templates/）
.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q

# v1.1 趋势 / 告警 / SMTP / 慢 SQL 监控 / 总览（全部离线，不发真邮件、不连真 SMTP）
.venv311/bin/python -m pytest -q -k "alert or timeseries or retention or smtp or slow_sql or trend or overview"

# Docker 容器化部署（详见 docs/dev/server-ops.md §7.8）
# 依赖由 pip 从公开 PyPI（或 `PYPI_INDEX_URL` 指定的企业镜像）**在线**装进 builder 阶段；
# 早先"本地 dist/wheels + --find-links 离线构建"的做法已移除，别再往 Dockerfile 里加回来。
docker compose up -d --build                               # 构建并启动（首次 ~3min，再次 <1s）
docker compose ps                                          # 查看容器状态（应 healthy）
docker compose logs -f iims                                # 跟踪服务日志
docker compose exec -e IIMS_ADMIN_PASSWORD='YourPass' iims \
    iims-server init-admin --username admin                # 重置超管（仅当库里无用户时）
```

- 服务端镜像构建走 `scripts/build_and_push.sh`，部署与运维见 [`docs/dev/server-ops.md`](../server-ops.md)；
  2.0.0 起无桌面打包与图标约定。
- lint 已接入 **ruff**（2026-11-23，配置在 `pyproject.toml` 的 `[tool.ruff]`，规则集 = ruff
  默认集 E4/E7/E9/F，豁免见 per-file-ignores）：提交前跑 `ruff check .`，CI（Forgejo Actions，
  见 `docs/dev/ci-cd.md`）强制。**formatter 未启用**——存量风格已统一，勿借格式化工具大规模重排；
  扩展 lint 规则（I / UP / B…）待存量清零后单独立项，不要凭空发明本仓库没有的检查。

---
