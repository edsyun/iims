# agent_scripts — 主机侧脚本

> 代码参考文档 · 依据 `agent_scripts` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责
`iims_server/agent_scripts` 模块负责管理主机侧 agent 脚本资源，包括心跳、采集及回传逻辑的 `iims-agent.sh` 与安装器模板 `install.sh`。服务端通过该模块读取脚本内容，并基于主机上下文渲染安装脚本，将对外地址、明文令牌及 agent 脚本正文的 base64 编码注入模板后下发。

## 关键文件（机械抽取）

`iims_server/agent_scripts` 共 1 个文件、58 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

| 文件 | 行数 | 模块说明 |
| --- | --- | --- |
| `iims_server/agent_scripts/__init__.py` | 58 | iims_server/agent_scripts/ —— **主机侧** agent 脚本（随包分发，服务端按主机渲染后下发）。  |


## 对外接口
- `read_script`：读取包内指定文件名的脚本内容，编码为 UTF-8。
- `render_install_script`：渲染安装器模板，填充对外地址、明文令牌及 agent 脚本 base64 编码。

## 关键约束
- `read_script` 的 `name` 参数仅允许包内文件名，严禁包含路径分隔符。
- 模块规模固定为 1 个 `.py` 文件，总计 58 行代码。
- 脚本分发机制依赖服务端按主机渲染后下发，非静态直发。
- 安装器模板中的占位符由 `render_install_script` 动态替换，不可手动修改模板结构。

## 依赖关系
- `agent_scripts` 内部无其他模块依赖。
- 当前材料未显示其他包直接依赖此模块，但服务端渲染逻辑隐含调用其接口。

## 改动指引
修改 `iims-agent.sh` 或 `install.sh` 内容时，需同步更新 `read_script` 的读取逻辑及 `render_install_script` 的渲染映射。确保新增脚本文件时，其文件名符合 `read_script` 的安全校验规则（无路径分隔符）。

