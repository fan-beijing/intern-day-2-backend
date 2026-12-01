# 第五天：验收记录

对照任务说明第八节的 12 个场景逐条执行。执行环境为本地开发链路（Vite 5173 → Runtime 4001 → 后端 8000，SQLite）与 Compose 三容器两种方式。

截图在 `intern-day-2-frontend/docs/screenshots/`。

| 场景 | 操作 | 结果 | 证据 |
| --- | --- | --- | --- |
| 1. 设置时段 | 在设置面板填写工作 09:00—18:00、上午 10:00—12:00、下午 14:00—17:30、免打扰 12:00—13:30，保存 | 保存成功，后端返回的 `windows` 为两个时段；填写时段越界或上下午重叠时返回 422 并说明原因 | `21-settings-panel.png`；`test_settings_reject_window_outside_work_hours` |
| 2. 生成安排 | 点「生成今日安排」 | 按当前设置生成 3 条，全部为 `planned`，没有落在免打扰时段内 | `13-plans-generated.png` |
| 3. 完成一条 | 点第一条的「完成」 | 状态变 `completed`，按钮置灰；当日统计变为 1/3（33%），周统计「已完成」变 1 | `14-after-complete.png` |
| 4. 推迟一条 | 点第二条的「推迟」 | 时间从 14:50 变为 15:05，状态 `postponed`，显示「已推迟 1 次，原定 14:50」 | `15-after-postpone.png` |
| 5. 没有可用时段 | 把可活动时段压缩到 15 分钟并排满后点「推迟」 | 返回 409：「当天剩余的可用时段已经排满，无法继续推迟。可以改成「今天不方便」，或者调整可活动时段后再试。」 | `test_postpone_without_slot_returns_readable_conflict` |
| 6. 今天不方便 | 点第三条的「今天不方便」 | 状态 `skipped`，标题加删除线，跳过原因为「今天不方便」；再次点生成返回 0 条，不会重新排出 | `16-after-skip.png`；`test_skip_keeps_status_and_is_not_regenerated` |
| 7. 刷新保持 | 刷新浏览器 | 三种状态与周统计数字全部保留 | `17-after-reload.png` |
| 8. Agent 建议与确认保存 | 点「生成 2 条建议」→「采用这些建议」 | 采用前列表不变；采用后增加 2 条，来源为「采纳助手建议」 | `18-suggestion.png`、`19-suggestion-saved.png` |
| 9. 建议落在免打扰 | 手动添加 12:30（免打扰 12:00—13:30） | 返回 409：「这批安排没有保存：第 1 条：12:30 落在免打扰时段（12:00—13:30）内」，列表不变 | `20-quiet-hours-rejected.png`；`test_manual_plan_inside_quiet_hours_is_rejected` |
| 10. 关闭提醒 | 关闭「在页面内提示待处理活动」后重新读取当天数据 | `reminder_due` 为 false，页面不再出现提醒条 | `test_day_endpoint_reports_reminder_state` |
| 11. 周统计 | 完成 1 条、推迟 1 条、跳过 1 条后查看周视图 | 计划 3、完成 1、推迟次数 1、跳过 1，当天进度条显示 1/3 且标注跳过 1 | `17-after-reload.png`；`test_week_stats_aggregate_states` |
| 12. 容器内启动与操作 | `docker compose up -d` 两个仓库，浏览器登录 demo，完成一条活动并对话一次 | 三个容器均 Up（后端与 Runtime 为 healthy）；登录、完成操作、助手对话全部成功，页面无 JS 错误 | `23-docker-container.png` |

## 补充验证

- Agent 权限边界：`POST /agent/activity` 不带令牌返回 401；助手只有四个只读工具，回答中不会声称已保存操作。
- 建议不落库：调用 `GET /activity/suggestion` 后当天安排条数不变，只有 `POST /activity/plans` 才会写入。
- 越权：用第二个账号操作 demo 的安排，完成/推迟/跳过均返回 404；该账号的周统计里看不到 demo 的数据。
- 自动化测试：后端全量 53 条通过；前端 `tsc -b` 0 错误、`oxlint` 0 警告。

## 关于场景 9 的说明

活动助手的建议由后端规则计算，本身不会排进免打扰时段，因此这条场景用「手动添加」路径演示同一段校验：两者都调用 `create_plans`，位置校验是同一个函数。如果模型给出一个违规时间并要求保存，走的也是这条路径，拒绝逻辑一致。
