"""IIMS 服务端（v1.0）：Web 界面 + 多用户/多角色/多项目。

硬边界（与 iims/core 同款，AGENTS.md §2）：**本包绝不 import Qt**。
服务端在无图形环境运行；桌面端已冻结，因此所有 Web/会话/DAO 概念
只允许出现在本包内，不许反向污染 iims/core。
"""
