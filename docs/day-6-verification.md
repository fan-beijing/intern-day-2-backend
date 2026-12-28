# 第二周第一天：每日总结验收记录

测试日期：2026-12-01，复查与补强：2026-12-28。目标日期：2026-11-30（上海自然日）。链路：浏览器 → Vite 容器 → 后端 API 容器 → ARQ Worker 容器 → Redis 容器 → 真实模型服务。

2026-12-28 复查时补了两处边界并重新实测：

- 调度改为覆盖所有已注册用户：没有活动记录的用户也会自动生成一份写明「数据不足」的日报（此前只给当天有记录的用户投递，无记录日期会一直停在「尚未生成」）。
- 修复失败后补跑被 ARQ 旧结果键挡住的问题：任务结果保留 1 小时，此前同一日期在失败后一小时内再次触发会返回 `already_queued` 却不执行。现在入队被拒时先查任务状态，已结束则清掉旧的任务键与结果键再重新入队；仍在排队或执行中才返回 `already_queued`。

## 自动化

| 项目 | 命令 | 结果 |
| --- | --- | --- |
| 后端全量 | `.venv/Scripts/python.exe -m pytest -q` | 81 passed（2026-12-28 复查） |
| 前端类型 | `pnpm exec tsc -b` | 0 错误 |
| 前端 lint | `pnpm run lint` | 0 警告 |

新增用例分布：统计与幂等 17 条（时区边界、状态计数、跨日推迟去重、事件次数口径、无记录文案、唯一约束、Agent 输出校验），接口 8 条（查询状态、登录校验、越权隔离、未来日期、Redis 失败、入队与复用、失败日报可查询），队列投递 3 条（旧结果保留期内重新入队、排队中不删除、首次入队）。

## 场景执行结果

### 1. 自动执行（已验证）

把 `SUMMARY_CRON_HOUR=-1` 写入 `.env` 让 cron 每分钟触发，清空 2026-11-30 的日报和 Redis 任务结果，不点任何按钮。Worker 日志：

```text
14:26:00,234  daily-summary-cron()
14:26:00,274  cron 调度完成 task=schedule_daily_reports date=2026-11-30 users=1 queued=1
14:26:00,735  daily-report:1:2026-11-30:generate_daily_report(1, '2026-11-30')
14:26:03,613  HTTP Request: POST .../chat/completions "HTTP/1.1 200 OK"
14:26:03,627  日报总结生成成功 task=summary date=2026-11-30 planned=4 completed=1
14:26:03,659  日报保存成功 user=1 date=2026-11-30 planned=4 completed=1
14:26:03,660  daily-report:1:2026-11-30 ● {'status': 'saved', ...}
```

浏览器没有打开也能生成。演示结束后 `SUMMARY_CRON_HOUR` 已改回 `0`，Worker 已用默认配置重建。

### 2. 统计正确（已验证）

2026-11-30 准备 4 条安排：完成 1、跳过 1、推迟 1、未完成 1，并给前三条补上归属当天的操作事件。日报统计与数据库一致：

```json
{"report_date":"2026-11-30","planned":4,"completed":1,"skipped":1,"pending":2,
 "postpone_operations":1,"has_records":true,
 "sedentary_note":"未记录久坐时长，无法判断实际久坐情况"}
```

`pending=2` 包含一条 planned 和一条 postponed；`postpone_operations=1` 是操作次数，与完成数不互斥，也没有被加进活动总数。页面数值相同，截图 `24-daily-report-ready.png`。

### 3. 无记录（已验证）

查询没有日报的 2026-11-20：`state=missing`、无日报对象，页面显示「这一天的总结尚未生成」，没有出现「久坐 0 分钟」或「没有活动」这类结论。

2026-12-28 补充实测：对没有活动记录的 2026-12-18 触发补跑，Worker 生成 `status=success`、`stats.has_records=false` 的日报，Agent 回顾为「2026-12-18 当天没有活动记录，数据不足；未记录久坐时长，无法判断实际久坐情况。」，久坐说明为「未记录久坐时长，无法判断实际久坐情况」。页面在该状态下显示单独的「当天没有活动记录，数据不足」提示，不再展示一排 0 统计。调度现在覆盖所有注册用户，00:05 的自动任务同样会为无记录用户生成这份说明。

### 4. 重复执行（已验证）

- 同一用户同一天连续调用 `create_or_reuse_report`，第二次返回 `created=False`，数据库只有一行。
- 数据库唯一约束 `(user_id, report_date)` 的重复插入抛 `IntegrityError`。
- 已有成功日报时手动触发返回 `already_reported`，不再入队。
- ARQ 稳定 job_id 挡住重复入队；任务结果过期后如果业务库还保留着成功日报，直接复用。

### 5. 失败与恢复（已验证）

临时把 `MODEL_ID` 设为不存在的值，投递 2026-11-28 的日报：

```text
14:36:35  日报生成失败 try=1/3 reason=ChatClientException: 404 model does not exist
14:36:35  ↻ retrying job in 2.00s
14:36:37  日报生成失败 try=2/3
14:36:37  ↻ retrying job in 4.00s
14:36:42  日报生成失败 try=3/3
14:36:42  日报最终失败 ... reason=ChatClientException...
```

查询状态为 `failed`，`review` 与 `advice` 都是空，只有简短错误原因，没有编造的总结。非法日期参数直接返回 `invalid_date`，不重试，日志能定位用户和日期。模型配置已恢复为 `deepseek-chat`，Worker 已重建。

2026-12-28 补充实测（修复失败后补跑被旧结果键挡住的问题）：在业务库写入 2026-12-18 的 `failed` 日报，并在 Redis 写入同一 job_id 的旧结果键（模拟失败后 1 小时内补跑）。调用 `POST /summary/daily/trigger` 返回 `{"state":"queued"}`，Worker 日志显示 `generate_daily_report(1, '2026-12-18')` 执行并 `日报保存成功`，随后查询该日期为 `status=success`。修复前同一场景会返回 `already_queued` 且任务不执行。

### 6. Worker 暂停（已验证）

停掉 Worker，Redis 正常时投递 2026-11-27 的日报，返回 `queued`，任务留在队列。启动 Worker 后日志显示它取到任务并尝试执行：

```text
14:40:49  日报继续处理 user=1 date=2026-11-27 try=2 stale=False
14:40:50  daily-report:1:2026-11-27 ● {'status': 'failed', ...}
```

那次执行用的是仍在生效的无效模型配置，所以最终失败；队列被消费这件事本身已经验证。恢复默认模型后重新投递可以成功。

### 7. 持久化与权限（已验证）

- 重启 API 容器后查询 2026-11-30：日报仍为 `success`，计划 4、推迟 1。
- 建第二个用户 `other-user` 查询同一日期：`state=missing`、`report=null`，读不到 demo 的日报。接口测试也覆盖了这一点。

### 8. Redis 异常（已验证）

停掉 Redis 后手动触发：

```text
HTTP 503
{"detail":"任务队列暂时不可用，日报没有入队。请稍后重试。"}
```

没有假装入队成功。Redis 已恢复。

## 截图

| 文件 | 内容 |
| --- | --- |
| `24-daily-report-ready.png` | 2026-11-30 的成功日报：统计、回顾、建议、久坐说明 |
| `25-assistant-with-report.png` | 完整助手页，日报面板在右栏最上方 |
| `26-daily-report-missing.png` | 未生成日报的日期，显示「尚未生成」 |

截图脚本：`.tools/day6-shots.js`（项目根，不进仓库）。

## 未验证

- 跨日顺延的安排若在次日完成，按当前口径不计入次日日报的完成数。代码里有对应测试，但没有用真实数据做端到端演示。
- 服务停机期间漏掉的 cron 日期没有自动补跑。手动补跑接口可用，但没有做「停机数日再启动」的实际演练。
- Redis 持久化只验证了容器重启后队列可用，没有验证 AOF 文件在卷重建后的恢复。
