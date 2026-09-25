---
title: IIMS Docker 容器化部署计划
date: 2026-09-23
tags: [Docker, IIMS, 容器化, 部署, Python, FastAPI]
source: AI助手对话整理
status: 进行中
---

# IIMS Docker 容器化部署计划

> 本次 AI 对话围绕「IIMS（智能巡检管理系统）服务器版本容器化部署」展开。  
> 经过多轮迭代，最终确定采用 HTTP 80 端口、去除 nginx sidecar 的简化方案。

## 📋 项目背景

**IIMS（Intelligent Inspection Management System / 智能巡检管理系统）**：连上 VPN 后一键巡检
HTTPS 应用与 MySQL / Redis / Doris 数据库，产出自包含 HTML 日报，可分享到飞书群或微信。

### 当前架构
- **桌面应用**（v1.0 起冻结，只修 bug）：`iims/`
- **命令行**：`iims/cli.py`（同一套 core 引擎，无图形环境可跑）
- **服务端**（v1.0 起，进行中）：`iims_server/`（FastAPI + SQLite + 服务端渲染）

### 容器化目标
将服务端版本通过 Docker 容器部署，支持：
- 内网环境使用 HTTP 80 端口（不使用 SSL 证书）
- 利用公司公网已有的独立 nginx 服务处理 TLS 终止
- 单容器部署（去除 nginx sidecar）

## 🎯 核心决策

### 1. 端口配置
- **原方案**：HTTPS 443 端口 + SSL 证书
- **最终方案**：HTTP 80 端口（内网不启用 SSL）
- **理由**：系统公网有独立的 nginx 服务，TLS 终止由外部 nginx 处理

### 2. 容器架构
- **原方案**：Docker Compose 包含 `iims` + `nginx` 两个服务
- **最终方案**：仅保留 `iims` 单容器
- **理由**：公司公网已有独立 nginx 服务，无需在 Docker Compose 中重复部署

### 3. 安全约束
- 单 worker 模式（SQLite + 调度器硬约束）
- 禁止多 worker 部署（定时任务会重复触发）
- 管理员密码仅从环境变量或 TTY 获取

## ✅ 已完成步骤

### 步骤 1：新增正式 ASGI 入口 `iims_server/web/asgi.py`
- 提供生产环境的 ASGI 应用入口
- 通过环境变量 `IIMS_COOKIE_SECURE` 控制 cookie 安全标志
- 处理 `cookie_secure` 参数，支持内网 HTTP 环境

### 步骤 2：新增 `iims-server serve` 子命令
- 在 `iims_server/cli.py` 中添加 `serve` 子命令
- 支持参数：`--host`、`--port`、`--workers`、`--log-level`
- 强制单 worker 约束（`--workers > 1` 时拒绝启动）
- 集成 uvicorn 启动服务

### 验证结果
- 所有 927 个 pytest 测试用例通过
- `--help` 正确显示选项
- `--workers 2` 被正确拒绝
- 服务可正常启动并响应 `/healthz` 健康检查

## 📝 待完成步骤

### 步骤 3：新增 Dockerfile + .dockerignore
- 创建多阶段构建的 Dockerfile
- 编写 .dockerignore 排除不必要文件
- 验证构建流程

### 步骤 4：新增 docker-entrypoint.sh + docker-compose.yml
- 编写容器启动脚本
- 创建 Docker Compose 配置文件
- 验证本地启动流程

### 步骤 5：新增 scripts/smoke_docker.py
- 创建 Docker 冒烟测试脚本
- 验证 29/29 个冒烟测试用例

### 步骤 6：更新文档
- 更新 `docs/dev/server-ops.md` §7
- 更新 `AGENTS.md` §6

### 步骤 7：新增 CI 工作流
- 创建 `.github/workflows/server.yml`（CI-A / CI-B / CI-C）

### 步骤 8：新增轮子缓存工作流
- 创建 `.github/workflows/wheel-cache.yml`（CI-D）

## 🔧 关键技术点

### 环境变量配置
```bash
IIMS_COOKIE_SECURE=0          # 内网 HTTP 环境关闭 cookie secure
IIMS_LISTEN_HOST=0.0.0.0      # 监听所有网络接口
IIMS_LISTEN_PORT=80           # HTTP 80 端口
```

### 路径计算约定
- 所有路径函数在**调用时**读取配置值（项目作用域）
- 新增路径持有者必须同步更新 `storage.apply()`

### 测试隔离
- 测试与冒烟绝不连真实数据库、不发真实网络请求
- 使用 `check_db_instance(instance, _connect=lambda i: fake_conn)` 注入假连接

## 📊 项目结构

```
iims_server/
  cli.py          # 命令行入口（含 serve 子命令）
  web/
    asgi.py       # 正式 ASGI 入口（新增）
  dao/            # 数据访问层
  db.py           # SQLite 连接 + schema 版本
  migrations.py   # 迁移清单
  models.py       # 数据模型
  paths.py        # 路径配置
  auth.py         # 认证模块
  rbac.py         # 角色权限
```

## 📚 参考文档

- [`docs/2026-09-16-docker-deployment-plan.md`](../../docs/2026-09-16-docker-deployment-plan.md) - 完整部署计划
- [`docs/dev/server-ops.md`](../../docs/dev/server-ops.md) - 服务端运维要点
- [`AGENTS.md`](../../AGENTS.md) - 项目约定文档

## 📅 元数据

- **创建时间**：2026-09-23
- **对话轮次**：8+ 轮（含多次迭代修改）
- **核心主题**：Docker 容器化部署方案设计与实施
- **当前状态**：已完成步骤 1-2，待完成步骤 3-8

---

*如需补充新笔记，请在 `01-Notes/AI对话整理/` 目录下创建，并在此索引页添加链接。*
