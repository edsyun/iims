# IIMS 智能巡检工作台

把线上 IIMS（<https://psp.tcc-cloud.com/iims>）在 2026-10-05 的真实运行态，重做成一个可交互的单页工作台，
托管在资料库里：<https://www.workbuddy.cn/space/d/gjtKEnVBjmhVtVVPBW8fsT>（我的资料 · 草稿态）。

设计语言参照「护理信息项目管理工作台」
（<https://www.workbuddy.cn/space/d/h7jjTmfehPVtKZZRRR1Xha>）：深蓝侧栏、卡片化分区、KPI 数字条、
纯 SVG 手绘图表，无外部图表库依赖。

## 文件

| 文件 | 说明 |
| --- | --- |
| `iims-workbench.html` | 工作台页面本体。单文件、零外部依赖，已剥离资料库的节点注入标记，可直接再次导入资料库 |
| `dataset.json` | 6 张表的记录快照（项目 10 / 应用巡检项 13 / 数据库实例 6 / 主机 6 / 报告 10 / 待办 7，共 52 条），静态副本，仅供回溯 |
| `data-sources.json` | 资料库页面节点、6 张数据表的 ID 与线上来源信息 |

## 页面结构

八个视图，左侧导航切换：

- **巡检总览** —— 6 个 KPI、项目健康度环形图、各项目巡检项/实例/主机对比柱图、主机磁盘水位条形图
- **项目台账** —— 10 个项目，含调度/状态/最近结论/上次巡检
- **应用巡检项 / 数据库巡检 / 主机资产** —— 巡检对象明细，带项目与状态筛选
- **巡检报告归档** —— 10 份历史报告
- **运维待办** —— 由巡检结果派生出的 7 条待办
- **口径与阈值** —— 指标口径、告警线与状态判定规则说明

页面直接读写资料库数据表（可筛选、新增、编辑、删除），字段与下拉选项全部来自表结构，
离线打开时因缺少资料库 SDK 只显示空态，属预期行为。

## 数据来源

用浏览器以 admin 登录线上 IIMS 抓取，覆盖 `/iims/projects` 及其下各项目的
targets / instances / monitoring / monitoring/compare / reports 页面，落库 52 条真实记录。

运维待办不是线上数据，是从巡检结果派生的判断：

- p-0001 免税零售开发环境：定时巡检「本轮 0 项」，应用与数据库巡检均未产出结果
- p-0002 海南日销品26版系统：项目与 6 个巡检项全部停用，最近巡检停留在 09-30
- 万丰海岸城 / 佛山顺联 / 摩登百货 / 上海富都 / 上海陆家嘴：调度已启用但巡检对象为 0
- 深圳海岸城：3 台 Agent 上报模式主机待跟踪回传
- 深圳海岸城会员系统 47.115.62.232：根分区已用 40%（全场最高），内存仅 30.6GB，告警线 80%

## 重新同步到资料库

页面需要更新时，改完 `iims-workbench.html` 后重新导入即可，数据表 ID 不变：

```bash
SK="/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/resources/plugins/workbuddy-builtin/skills/library"
python3 "$SK/page/import_html.py" docs/workbench/iims-workbench.html \
  --node-block-id gjtKEnVBjmhVtVVPBW8fsT \
  --file-name "IIMS 智能巡检工作台.html" \
  --databases '[{"id":"3MgY79RHdIBeYaEnSdJQ7e"},{"id":"HxySRFTNB2PIIqoEq1sKsL"},{"id":"iNxHQSPZgBzULYXHkG3beD"},{"id":"Lm87HxkmbSHqqd50v2EbaY"},{"id":"1wOlg9VuVPS7auUd6yTiJp"},{"id":"VF98K6vpz0NBPcs5vTIqyj"}]'
```

注意：参考设计页所在的空间没有写权限，因此页面与数据表建在「我的资料」空间下。
