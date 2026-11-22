# 测试与离屏冒烟

> 本文是 [`AGENTS.md`](../../AGENTS.md) 的子文档。总纲与硬性边界见 AGENTS.md §2，此处只讲**怎么写测试**。

## 1. 命名与组织

- 一个模块对应一个 `tests/test_<模块>.py`；数据库相关用 `test_db_*.py`（如 `test_db_checkers.py`）；
  界面层相关用例放 `tests/test_ui.py`。
- 全部用例**离线**：不连真实数据库、不发外部网络请求（硬性边界，见 AGENTS.md §2 第 2 条）。
- 会落盘的用例必须先重定向数据目录（`config.DATA_DIR` / `config.REPORTS_DIR` /
  `report_module.REPORTS_DIR` / `db_config.DATA_DIR`），否则会污染真实的 `~/Documents/巡检报告`。
  现成范例：`scripts/smoke_ui.py`、`tests/test_config.py`。

## 2. 数据库用例的统一模式

```python
# 构造假 handler（按 SQL 返回数据）→ 注入假连接 → 调用被测入口
fake = _FakeMysqlConn(_slow_sql_handler())
check = check_db_instance(instance, _connect=lambda i: fake)
```

- 参考 `tests/test_db_checkers.py` 的 `_FakeMysqlConn` / `_FakeRedis`、`_slow_sql_handler` /
  `_doris_handler`（后者带 `seen` 列表，可断言实际下推的 SQL 与参数）。
- **假 handler 遇到未预期的 SQL 必须 `raise AssertionError(f"未预期的 SQL: {sql}")`**，
  这样新增查询会立刻暴露，而不是静默返回空、把测试变成假绿灯。
- 不连真实库也**不要**用 SSH、真实实例、真实 webhook 去"验证"。

## 3. 改断言前先确认谁对

本仓库出现过多次**测试自身写错**的案例：

| 现象 | 真相 |
| --- | --- |
| 分组统计断言写成不可能的值 | 测试错，不是实现错 |
| `dlg.echoMode() == 2` 恒为 False | PySide6 6.11 枚举不能与 `int` 比较，要用 `QLineEdit.EchoMode.Password` |
| 越界端口断言失败 | `QSpinBox` 会 clamp 到 `range()` 内，需先临时放宽 `setRange` |

遇到失败先判断是「实现错」还是「测试错」，**不确定就问**。不要为了绿灯去改实现或放宽断言。

## 4. 报告类断言：用 `_flat()` 折叠标签间空白

HTML 渲染器只在「每行首个 `<td>`」前换行、后续 `<td>` 相邻，**原始空白不可靠**：
照着 probe 输出写断言会写出既难读又易碎、还容易写错的用例。

`tests/test_report.py` 的约定是先用 `_flat()` 把 `>` 与 `<` 之间的空白压掉（不动单元格内文本），
再按「单元格序列」比对：

```python
html = _flat(render_html(_http_ok_report(), db_report=_db_report(_db_checks())))
assert "<td>订单库</td><td>MySQL</td><td>8.0.36</td>" in html
```

**删除渲染器/格式时**：先逐条比对被删用例与其对应用例，把**缺失的断言并入**保留的用例后再删，
否则会静默丢失覆盖。2026-09-13 去掉 Markdown 报告时就是这么做的
（原 `test_render_markdown_*` 的计数、明细字段、各系统汇总数字、口径说明等断言并入
`test_render_html_*`）。

## 5. 离屏冒烟（不入 pytest 集合）

`scripts/smoke_ui.py` 覆盖 `MainWindow` 完整流程：真实 `QThread` 跨线程信号 + 假驱动，
跑完即删临时目录，**不进 pytest 集合**。

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py
```

覆盖点：窗口构造 / 表格建模 / 历史列表（仅 HTML，忽略 `.md`）/ 对话框校验 /
mock 整轮巡检落盘与状态栏 / **不自动弹预览** / 预览入口 / 分享（微信剪贴板 + 飞书 mock）/
页签结构 / 链式巡检与合并报告 / 慢 SQL TopN 与面板 / 停止联动。

调消息框请 monkeypatch `QMessageBox.*`（离屏下模态会阻塞），参考该脚本的 `fake_info` / `fake_warn`。

## 6. 命令

```bash
.venv/bin/python -m pytest -q                                          # 单元测试
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py         # 界面离屏冒烟
.venv311/bin/python -m pytest -m browser -q --ignore=tests/test_ui.py  # 浏览器车道（opt-in）
```

**浏览器渲染层的功能用例**（真 Chromium + 真 uvicorn）不属离线口径，单独住 `tests/browser/`；
约束见 [`browser-testing.md`](browser-testing.md)，逐模块用例清单与覆盖矩阵见
[`playwright-functional-testcases.md`](playwright-functional-testcases.md)。

本仓库**没有**配置 linter / formatter（`pyproject.toml` 里无 ruff / black 配置），
不要凭空发明 lint 命令。
