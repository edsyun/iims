# 本地 LLM 生成的告警流程说明（PoC 实测）

> 模型：`Qwen3.6-35B-A3B-4bit` · 端点：`http://127.0.0.1:8000/v1` · 生成时间：2026-12-02
> 输入：alert_engine.py / alert_records.py / alert_rules.py 关键片段（约 276 行）
> token 用量：prompt=5110 completion=1564

> ⚠️ **人工核实提示**：本文由本地模型自动生成，已发现 2 处与代码不符：
> ①"通知渠道"只写企微，实际还有邮件（`email_notify.send_threshold_alert_email`，因输入片段未包含该模块）；
> ②"易误解点一"脑补了"指标恢复后才重新触发"，实际是 12h 抑制窗口到期即触发，与是否恢复无关。
> 准确版本见 `主动告警-业务流程说明样例.md`。本文仅作"LLM 产出质量"的对照样本。

---

# 巡检系统「主动告警」模块流程说明

## 1. 机制本质概括
本模块在每次巡检结束后，基于**项目级配置的阈值**对主机、数据库、Flink、RocketMQ 及 K8s 等组件的实时指标进行判定；若指标越限，则通过**12小时去重抑制窗口**过滤重复告警，最终通过企业微信（WeCom）发送通知并落库记录。

---

## 2. 告警处理流程图 (Mermaid)

```mermaid
flowchart TD
    Start([巡检轮次结束]) --> GatherData[收集各组件数据<br/>主机/DB/Flink/RocketMQ/K8s/HTTP]
    
    subgraph CheckPhase [阈值判定阶段]
        GatherData --> HostCheck{主机指标检查}
        HostCheck -->|disk/memory/cpu| HostAlert[生成 AlertTrigger<br/>Critical/Warning]
        
        GatherData --> DBCheck{数据库指标检查}
        DBCheck -->|replication_lag/slow_sql| DBAlert[生成 AlertTrigger<br/>Critical/Warning]
        
        GatherData --> FlinkCheck{Flink 链路检查}
        FlinkCheck -->|纯阈值指标| FlinkThresholdAlert[生成 AlertTrigger<br/>消费延迟/余量/反压等]
        FlinkCheck -->|Verdict 红色预警| FlinkVerdictAlert[直接生成 Critical<br/>重启预算/OOM/不可达等]
        
        GatherData --> MQCheck{RocketMQ 集群检查}
        MQCheck -->|纯阈值指标| MQThresholdAlert[生成 AlertTrigger<br/>Pod重启/Warning数等]
        MQCheck -->|Verdict 条件判据| MQVerdictAlert[直接生成 Critical/Warning<br/>拓扑残缺/Broker非法等]
        
        GatherData --> K8sCheck{K8s 集群检查}
        K8sCheck -->|纯阈值指标| K8sThresholdAlert[生成 AlertTrigger<br/>内存/CPU超配率等]
    end

    HostAlert --> MergeTriggers[合并所有 AlertTrigger 列表]
    DBAlert --> MergeTriggers
    FlinkThresholdAlert --> MergeTriggers
    FlinkVerdictAlert --> MergeTriggers
    MQThresholdAlert --> MergeTriggers
    MQVerdictAlert --> MergeTriggers
    K8sThresholdAlert --> MergeTriggers

    MergeTriggers --> SuppressCheck{抑制判定<br/>is_suppressed}
    
    subgraph SuppressLogic [抑制逻辑]
        SuppressCheck -->|窗口内已有成功通知| Suppressed[标记为 Suppressed<br/>不发送通知]
        SuppressCheck -->|无历史成功记录| NotSuppressed[标记为未抑制]
    end

    Suppressed --> CountStats[统计计数<br/>Checked/Triggered/Notified/Suppressed]
    NotSuppressed --> SendWeCom[发送企业微信通知<br/>wecom_batch]
    
    SendWeCom --> SaveRecord[写入 alert_records 表<br/>notified=1, suppressed=0]
    SaveRecord --> CountStats
    
    CountStats --> End([返回处理结果])

    style CheckPhase fill:#e1f5fe,stroke:#01579b
    style SuppressLogic fill:#fff3e0,stroke:#ff6f00
    style SendWeCom fill:#e8f5e9,stroke:#2e7d32
```

---

## 3. 业务规则表

| 规则维度 | 详细说明 |
| :--- | :--- |
| **阈值来源** | 1. **默认值**：代码中 `DEFAULT_THRESHOLDS` 定义了基础阈值（如磁盘>90%为Critical，>70%为Warning）。<br>2. **项目覆盖**：支持通过 `rules_dao` 按项目（project_id）自定义阈值，优先级高于默认值。<br>3. **特殊处理**：Flink 的 `binlog_days_left`（余量）是“越小越糟”，代码中有特殊方向处理；其他指标均为“越大越糟”。 |
| **判定逻辑** | 1. **分级判定**：统一检查 `critical` 和 `warning` 两个档位。<br>2. **高优原则**：同一指标若同时触发 Critical 和 Warning，**只报 Critical**（`continue` 跳过 Warning）。<br>3. **缺档跳过**：若数据库中未配置某指标的阈值（`get_threshold_or_none` 返回 None），则整档跳过，不告警。<br>4. **数据源差异**：<br>- **纯阈值指标**：通过数值比较生成告警。<br>- **Verdict 直发指标**（如 Flink 重启预算、RocketMQ 拓扑残缺）：由巡检结论直接生成告警，阈值比较在判定层已完成，此处仅做记录。 |
| **不通知情况（抑制）** | 1. **时间窗口**：默认 **12小时**（`DEFAULT_SUPPRESS_HOURS`）。<br>2. **判定条件**：查询 `alert_records` 表，若同一 `project_id` + `ip`（或集群名）+ `metric` + `level` 在窗口内存在 **`notified=1`** 且 **`suppressed=0`** 的记录，则本次抑制。<br>3. **关键语义**：**只认“触达成功”的记录**。如果上一次告警通知发送失败（`notified=0`），即使时间未到，本次**仍会触发告警**（产品口径：通知触达优先于抑制）。 |
| **通知渠道** | **企业微信（WeCom）**。代码中明确使用 `wecom_batch` 列表收集告警，并调用相关接口发送。 |
| **自动恢复** | **代码中未发现**。系统仅负责“触发”和“抑制”，未检测到基于指标回归正常值自动关闭告警或发送“恢复通知”的逻辑。 |

---

## 4. 业务人员易误解点（基于代码事实）

### 误解一：“只要指标超标就会一直报警，直到我手动处理”
*   **代码事实**：系统存在**12小时静默抑制窗口**。
*   **解释**：如果主机磁盘使用率超过 90%（Critical），系统会在 12 小时内**不再发送**该主机该指标的告警通知，即使磁盘依然超标。这是为了防止告警风暴打扰运维人员。只有当指标恢复正常后，下次巡检再次超标才会重新触发。

### 误解二：“如果第一次告警没发出去（比如微信挂了），第二次巡检就不会再报了”
*   **代码事实**：抑制判定严格依赖 `alert_records` 表中的 **`notified = 1`** 字段。
*   **解释**：如果第一次告警因为网络或配置错误导致**发送失败**（`notified = 0`），系统**不会**将其视为“已通知”。因此，在下一个巡检周期（即使仍在 12 小时内），只要指标依然超标，系统**会再次尝试发送告警**。这确保了关键故障不会被“静默抑制”机制掩盖。
