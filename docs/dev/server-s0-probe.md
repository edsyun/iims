# S0：候选服务器连通性验证（跑完才决定是否继续 S1+）

## 为什么必须先跑
若候选机到不了那 46 个 HTTPS 目标或数据库端口，后面 S1~S7 全部白做。
**这是 go / no-go 检查点**，不是可跳过的准备动作。

## 为什么不能只跑 CLI
`iims/cli.py` 只有 HTTP 路径（已核实无任何数据库代码），所以必须用本探针补 DB 端口。
探针**只做 TCP 连接**，不需要数据库驱动、不需要口令——它回答"能不能到"，不回答"口令对不对"。

## 步骤

1. 把代码放上去（任选一种）：
   - 拷仓库 + `python3.11 -m venv .venv311 && .venv311/bin/pip install -e '.[server,test]'`；
   - 或只拷 `iims/` 与 `scripts/`，用系统 `python3.11` 装 `requests certifi`（探针只需要这两个）。
2. 把目标清单放上去：在装有桌面端/配置包的机器上导出配置包，然后
   ```bash
   IIMS_BUNDLE_PASSPHRASE='口令' python3.11 -m iims.cli --import-projects iims-projects.json
   ```
   （口令**只走环境变量**，不接受命令行参数——argv 在 `ps` 里可见。）
3. 跑探针：
   ```bash
   .venv311/bin/python scripts/probe_server_reachability.py
   ```
   可选：`--hosts 10.0.0.5:3306,10.0.0.6:9030` 补测任意端口；`--timeout 10` 放宽超时。
4. 判读：
   - 退出码 0 = 全部可达 → S0 通过；
   - 退出码 1 = 有不可达项 → 见下方清单；
   - 退出码 2 = 一个目标都没探到（配置没导进来，不算通过）。

## 多项目：默认全测，`--project` 只测一个
`config.load_targets()` 与 `db_config.load_instances()` **只读当前活动项目**，而 S0 出口标准是
"46 个 HTTPS 全通"（配置包导入后通常拆成 3 个项目）。因此探针默认**遍历所有已登记项目**，
逐个切到该项目再探，跑完把活动项目还原（脚本不留下状态改动）：

```bash
.venv311/bin/python scripts/probe_server_reachability.py                 # 全部项目
.venv311/bin/python scripts/probe_server_reachability.py --project <slug>  # 只测一个
```

- 每行结果都带项目名，如 `FAIL [http] [proj-a] 门户-前端  https://…  接口异常…`；
- `--hosts` 的临时补测项不属于任何项目，前缀为空；
- 汇总与退出码是**跨所有项目**聚合的：任一项不可达就退 1；
- `--project` 写了不存在的 slug 会立即报错退出（不静默探 0 项——那会被误读成"通过"）。

## 跑得慢是正常的（别以为卡死）
HTTP 探针用的是真实巡检的同一套代码 `core.checkers.check_target`，它对**失败**的 HTTP 目标
会**重试 3 次、每次之间等 5 秒**，即每个不可达目标约 10 秒。46 个目标大半不通时整轮约 8 分钟。
探针**每探完一项就立刻打印一行并 flush**，所以进度行是"慢慢一行行冒出来"的，属预期现象：

```
OK   [http] [proj-a] 门户-前端  https://…  正常
FAIL [http] [proj-a] 订单-后端  https://…  接口异常（3 次尝试均失败）：连接失败/无法访问…
```

想先快速摸清网络，可用 `--skip-http` / `--skip-db` / `--hosts` 缩小范围。

## 出口标准（规格 §13 S0）
46 个 HTTPS 全部可达 + 全部数据库端口可达。不通过的逐条列出并**重新评估**该目标：
是探针所在机器不可达（换机器/加放行），还是目标本身已下线（改配置）。

## 已知口径
- HTTP 探针会做 DNS → HTTP → 证书三项检查，与真实巡检同一套代码（`core.checkers.check_target`）；
- 证书临期只标"正常（证书临期）"，不影响可达性结论（与报告口径一致：预警不改判定）；
- DB 探针只看 TCP，**登录失败不会被报成网络不通**——这正是把它与真实巡检分开的原因。
- 探针只在内存里切项目、跑完还原，不写报告；唯一可能的落盘是 `projects.load_projects()`
  对缺 `project_id` 的老注册表做一次幂等补齐（配置包导入生成的项目都带 `project_id`，正常不会触发）。
