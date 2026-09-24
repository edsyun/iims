# 命令行参考（`iims` / `python -m iims`）

> 无图形环境（服务器 / cron / CI）下跑巡检；与桌面端**共用同一套 `core` 引擎**。
> 本文是 [`README.md`](../README.md)「使用 → 命令行」的完整版。

```bash
iims --help                       # 或 .venv/bin/python -m iims --help
```

| 参数 | 说明 |
| --- | --- |
| `--list-targets` | 仅打印本次将巡检的目标后退出 |
| `-t, --targets FILE` | 指定目标清单 JSON（默认读已配置清单或内置默认项） |
| `--project SLUG` | 指定项目（默认用上次打开的项目；无项目时按旧布局读取） |
| `--export-projects FILE` | 导出配置包（需配合 `--project SLUG` 或 `--all`） |
| `--import-projects FILE` | 导入配置包（默认新建；`--mode` 可选 overwrite / merge） |
| `--all` / `--no-secrets` | 导出全部项目 / 导出时不包含密码与 webhook |
| `--mode {new,overwrite,merge}` | 导入冲突处理，默认 `new` |
| `--storage-dir DIR` | 数据存储目录（配置放 `DIR/config`、报告放 `DIR/reports`）；不传则用桌面端保存的设置 |
| `-o, --output-dir DIR` | 报告输出目录（默认当前项目的报告目录，无项目时为 `~/Documents/巡检报告`） |
| `-c, --concurrency N` | 并发数，默认 8 |
| `--timeout SECONDS` | 覆盖每个目标的超时秒数 |
| `--share-feishu` / `--webhook URL` | 生成后分享到飞书群 |
| `-q, --quiet` | 精简输出：仅打印报告文件路径 |

**退出码**：`0` 全部正常 · `1` 存在异常项 · `2` 参数/配置/写入/分享失败（便于调度系统判断）。

```bash
# 每天 7:30 巡检并分享到飞书
30 7 * * * cd /opt/iims && .venv/bin/python -m iims -q --share-feishu
```

## 三条注意

- ⚠️ **数据库巡检目前只在桌面界面提供**，命令行版本只跑 HTTPS 巡检（核心引擎已具备，缺 CLI 接线）。
- ⚠️ **命令行不校验登录密码**（密码只是桌面端的使用门槛，不应阻塞 cron / CI），也**不写入**存储目录设置，
  只读地用桌面端保存的设置（可用 `--storage-dir` 临时覆盖）。
- 导出/导入的口令只从环境变量 `IIMS_BUNDLE_PASSPHRASE` 或终端交互读取，**不接受命令行参数**
  （argv 在 `ps` 里对所有本机用户可见）：`IIMS_BUNDLE_PASSPHRASE=… iims --import-projects 包.iims.json`。
