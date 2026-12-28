# 第二周第一天：Redis + ARQ 每日活动总结设计

## 需求边界

在第五天的久坐活动助手上增加每日总结：每天自动收集用户当天的活动记录，交给后台 Worker，由 Agent 生成回顾和建议，保存到业务库，用户登录后可在页面查看。

总结只能依据已有的安排与操作记录。当前系统没有自报久坐时长的数据源，因此日报固定写「未记录久坐时长，无法判断实际久坐情况」。不从活动状态反推久坐时间，也不声称系统检测过用户是否坐着。

## 架构

```text
api（FastAPI，8000）        worker（ARQ，独立进程）       redis（容器网络内）
    │  POST /summary/daily/trigger                            │
    ├──────────────────────→ 队列 ──────────────────────────→│
    │                          │                              │
    │                   cron 00:05（Asia/Shanghai）            │
    │                          │                              │
    │                   调度任务投递（按用户）                  │
    │                          │                              │
    │                   总结任务：读库 → 统计 → Agent → 校验 → 写回
    │                          │                              │
    │  GET /summary/daily ←────┴── 业务库 SQLite（共用数据卷）  │
```

- API 与 Worker 共用镜像和数据库配置，但启动命令不同、进程独立。
- Redis 只存队列、调度与任务结果；日报以业务库为准。
- Redis 容器由 Debian 官方 `redis-server` 包构建，开启 appendonly，数据落在命名卷，不映射公网端口。

## 数据模型

新增两张表，不改动原有活动表结构：

| 表 | 关键字段 | 用途 |
| --- | --- | --- |
| `activity_events` | user_id, plan_id, action, event_date, occurred_at | 完成/推迟/跳过各记一行，供日报按自然日统计操作次数 |
| `daily_reports` | user_id, report_date, status, stats_json, review, advice, sedentary_note, error_message, generated_at | 日报；(user_id, report_date) 唯一约束 |

跨日推迟会在次日生成一条 `source='rollover'` 的安排。它只是同一活动的另一种时间表示，日报统计次日计划数时排除。

## 日期口径

统一 `Asia/Shanghai`，Worker 的 `timezone` 显式设为东八区，不用容器默认时区。

- 日报日期 = 记录所属自然日；生成时间单独存 `generated_at`。
- 默认 00:05 生成前一天的完整总结，对应 UTC 半开区间 `[前一日16:00, 当日16:00)`，覆盖前一天最后一分钟。
- 计划数按 `scheduled_on` 归属；推迟次数按 `activity_events.event_date` 归属。
- 推迟是操作次数，可与完成数重叠，不参与活动总数加总。

## 任务设计

### 调度任务 `schedule_daily_reports`

cron 触发后算出目标日期，查询当天有安排或操作事件的用户，逐个投递 `generate_daily_report`。任务标识 `daily-report:<user_id>:<date>` 稳定，减少重复入队。一个用户投递失败不影响其他人。

### 总结任务 `generate_daily_report`

参数只有 `user_id` 和 `report_date`（ISO 字符串），不含密钥、Token 或敏感数据。

1. 用 `INSERT ... ON CONFLICT DO NOTHING` 先占位，拿到创建权。已有成功日报直接复用；正在生成中的跳过。
2. 短事务读库，计算统计，随后关闭会话。
3. 调用 Agent：结构化统计是唯一事实来源，模型只写回顾和建议。
4. 校验输出格式与数字，失败抛出异常交给 ARQ 重试（最多 3 次，超时 180 秒）。
5. 最终失败时写 `failed` 和简短原因，不写编造的总结。

### Agent 的职责

Worker 里直接调用 Microsoft Agent Framework，不走 AG-UI，也不依赖浏览器会话。工具不是必须的：统计已经由后端算好，模型没有数数的机会。输出要求固定的「回顾 / 建议」两行，后端解析后校验：

- 回顾里的数字必须在统计允许集合内；
- 无记录时不允许写出活动数量；
- 建议是面向未来的，里面的数字不按历史统计校验；
- 不给疾病诊断、治疗方案或统一医学提醒间隔。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/summary/daily?date=` | 查询日报，缺省为最近一个已结束自然日；未生成返回 `state=missing` |
| POST | `/summary/daily/trigger` | 补跑指定日期，入队后立即返回；Redis 不可用返回 503 |

两个接口都要求登录，只按当前用户身份读写。未来日期返回 422。

## 限制

- 自动调度只处理「昨天」，停机期间漏掉的日期不自动补跑，需手动补。
- 跨日顺延的安排若在次日完成，不计入次日日报的完成数。
- Redis 练习环境不开密码，只绑容器网络，不暴露公网。
- 日报文字依赖模型服务；未配置密钥时任务会写明确的失败状态，不会编造成功日报。
