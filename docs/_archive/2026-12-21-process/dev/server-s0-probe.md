# S0：候选服务器连通性验证（跑完才决定是否继续 S1+）

> **历史文档提示**：本探针针对 2.0.0 之前的独立 `iims` 配置与 CLI。2.0.0 起仓库只保留
> `iims_server` 服务端，运行时权威配置在 SQLite；新部署请按
> [`prod-deploy.md`](prod-deploy.md) 与 [`server-ops.md`](server-ops.md) 操作。本页仅供
> 维护旧环境时参考，不作为当前版本的安装步骤。

## 为什么必须先跑
若候选机到不了那 46 个 HTTPS 目标或数据库端口，后面 S1~S7 全部白做。
**这是 go / no-go 检查点**，不是可跳过的准备动作。

## 为什么不能只跑 CLI
`iims/cli.py` 只有 HTTP 路径（已核实无任何数据库代码），所以必须用本探针补 DB 端口。
探针**只做 TCP 连接**，不需要数据库驱动、不需要口令——它回答"能不能到"，不回答"口令对不对"。

## 步骤

1. 把代码放上去（任选一种）：
   - **完整方式**：拷整个仓库，然后
     ```bash
     python3.11 -m venv .venv311 && .venv311/bin/pip install -e '.[server,test]'
     ```
     （把 `iims` 装进环境，`import iims` 自然可用；后续命令直接用 `.venv311/bin/python`。）
   - **最小方式**：只拷 `iims/` 与 `scripts/`。探针**只依赖 `requests` + `certifi`**——不需要 Qt、
     不需要数据库驱动、也不需要 `cryptography`（已实测：在一个只有这两个依赖的 3.11 环境里能跑）。
     但内网机通常**没有 PyPI**，所以先在能上网的机器上取纯 Python wheel（与目标机 OS/架构无关）：
     ```bash
     pip download requests certifi -d wheels --only-binary=:all: \
       --python-version 3.11 --implementation py --abi none --platform any
     ```
     本仓库工作区已备好一份：`dist/s0-wheels/`（5 个 `py3-none-any` wheel，共 476 KB；`dist/` 不入库，
     丢了就按上面命令重新生成）。拷到目标机后：
     ```bash
     python3.11 -m venv .venv311
     .venv311/bin/pip install --no-index --find-links wheels requests certifi
     ```
     ⚠️ **最小方式必须带 `PYTHONPATH=.` 运行探针**：脚本的 `sys.path[0]` 是 `scripts/` 而不是仓库根，
     不设就会 `ModuleNotFoundError: No module named 'iims'`（已实测复现）。
2. 把目标清单放上去。**推荐直接拷数据目录**（拷 `projects.json` 与 `projects/<slug>/` 整个目录到候选机上，
   例如 `/opt/iims-s0-config/`）——因为探针只读 JSON，不需要 `cryptography`：
   > ⚠️ 别用 `python -m iims.cli --import-projects` 走最小方式：`iims/cli.py` 会 import
   > `core/project_bundle`，而它依赖 `cryptography`（**实测**在只有 requests+certifi 的环境里会
   > `ModuleNotFoundError`）。配置包导入留给"完整方式"或能访问 PyPI 的机器。

   若确实要在候选机上导入配置包（完整方式）：
   ```bash
   IIMS_BUNDLE_PASSPHRASE='口令' .venv311/bin/python -m iims.cli --import-projects iims-projects.json
   ```
   （口令**只走环境变量**，不接受命令行参数——argv 在 `ps` 里可见。）
3. 跑探针，**显式指定数据目录**：
   ```bash
   PYTHONPATH=. .venv311/bin/python scripts/probe_server_reachability.py --data-dir /opt/iims-s0-config
   ```
   > **`--data-dir` 不是可选项，强烈建议每次都带。** 不带的话探针读平台默认目录
   > （Linux：`$XDG_DATA_HOME/IIMS` 或 `~/.local/share/IIMS`），而那里可能正好有一份**陈旧配置**——
   > 实测踩过：配置拷到别处后没指定目录，探针读到本机另一份配置，直接向不相干的生产端点发了请求。
   > `--data-dir` 目录不存在时会硬失败（避免 core 回退到 46 个内置目标而静默探错东西）。

   最小方式下**必须**带 `PYTHONPATH=.`（见第 1 步）。
   可选：`--hosts 192.0.2.5:3306,192.0.2.6:9030` 补测任意端口；`--timeout 10`
   只放宽 **TCP/DB 端口**的连接超时（HTTP 目标用各自配置的超时，改这里没用——而耗时的大头正是 HTTP）。
4. 判读：
   - 退出码 0 = 全部可达 → S0 通过；
   - 退出码 1 = 有不可达项 → 见下方清单（每项一行；进度行里才是完整重试详情）；
   - 退出码 2 = 一个目标都没探到（已登记项目与根作用域 `targets.json` 都查过了，不算通过）。
   脚本开头会先打印**读取的数据目录**与即将探测的作用域数，判读前先核对这个目录是不是你要的那份配置。

## 多项目：默认全测，`--project` 只测一个
`config.load_targets()` 与 `db_config.load_instances()` **只读当前活动项目**，而 S0 出口标准是
"46 个 HTTPS 全通"（配置包导入后通常拆成 3 个项目）。因此探针默认**遍历所有已登记项目**，
逐个切到该项目再探，跑完把活动项目还原（脚本不留下状态改动）：

```bash
.venv311/bin/python scripts/probe_server_reachability.py                 # 全部项目
.venv311/bin/python scripts/probe_server_reachability.py --project <slug>  # 只测一个
# 最小方式（未 pip install -e .）请在命令前加 PYTHONPATH=. —— 否则 import iims 会失败
```

- 每行结果都带项目名，如 `FAIL [http] [proj-a] 门户-前端  https://…  接口异常…`；
- `--hosts` 的临时补测项不属于任何项目，前缀为空；
- 每个作用域的表头会写明**本轮实际会探测多少启用目标**，如
  `—— 项目 p-0001（将探测 HTTP 12 / DB 3）——`；两条腿都是 0 时写 `（没有启用中的目标）`；
- 汇总与退出码是**跨所有项目**聚合的：任一项不可达就退 1；
- `--project` 写了不存在的 slug 会立即报错退出（不静默探 0 项——那会被误读成"通过"）。

**一个项目都没登记时不再拒绝探测**：旧版布局（数据目录根下直接放 `targets.json`、没有
`projects.json`）会回退探**根作用域**，表头为 `—— 旧版布局（根作用域）——`，此时不切项目、
跑完 `ACTIVE_PROJECT` 原样保留。只有显式 `--project` 点名了未登记的项目才硬失败。

**小心"内置目标"陷阱**：项目目录下**没有** `targets.json` 时，`config.load_targets()` 会静默
回退到 46 个内置目标（`config.default_targets()`），探针**真的会去连这些地址**，而不是报"没有目标"。
只想验证项目自己配置的目标，先确认 `projects/<slug>/targets.json` 存在；表头里的
`将探测 HTTP n` 是 n≈46 而不是项目实际条数时，就是这个回退发生了。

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
