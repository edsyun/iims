# dev —— 开发者文档

改代码前必读；贡献流程另见根 [`CONTRIBUTING.md`](../../CONTRIBUTING.md)。

- [`architecture.md`](architecture.md)：分层与模块清单、路由注册顺序、跨切约定（**第一入口**）
- [`testing.md`](testing.md) / [`browser-testing.md`](browser-testing.md) /
  [`playwright-functional-testcases.md`](playwright-functional-testcases.md)：测试怎么写、假驱动、浏览器车道与用例清单
- [`pitfalls.md`](pitfalls.md)：踩坑全表（都真实发生过）
- [`server-ops.md`](server-ops.md) / [`docker-deploy.md`](docker-deploy.md) /
- `.github/workflows/ci.yml`：CI/门禁总览（GitLab 镜像构建、本地门禁复现、tag 规范；Forgejo Actions CI 已于 2026-12-24 删除）
  [`prod-deploy.md`](prod-deploy.md) / [`prod-release-update.md`](prod-release-update.md)：运维与部署
- [`report-layout.md`](report-layout.md) 报告布局；[`split-routes-monitoring.md`](split-routes-monitoring.md)
  监控页路由拆分；[`v1.1-incremental-acceptance-checklist.md`](v1.1-incremental-acceptance-checklist.md) 真机验收
- 另有若干**内部运维口径稿**（ngx 链路、镜像构建、生产 SQL 等，含内网信息，公开仓不携带）
