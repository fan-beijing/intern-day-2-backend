# 第五天：久坐活动助手后端设计与接口说明

## 一、范围

第一版只覆盖一个用户、一个本地练习环境、一个完整操作闭环：

设置时间段 → 生成当天安排 → 完成 / 推迟 / 跳过 → 查看周统计 → 由 Agent 给出建议并经确认保存。

不包含设备传感器、真实健康数据、系统推送和多租户。用户是否久坐由用户自己声明。

## 二、数据模型

### activity_settings（每用户一行）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| work_start / work_end | 'HH:MM' | 工作时段 |
| morning_start / morning_end | 'HH:MM' | 上午可活动时段 |
| afternoon_start / afternoon_end | 'HH:MM' | 下午可活动时段 |
| quiet_enabled | bool | 是否启用免打扰 |
| quiet_start / quiet_end | 'HH:MM' | 免打扰时段，允许跨零点（如 22:00—08:00） |
| daily_target | int | 每天希望安排的次数，1—12 |
| reminders_enabled | bool | 是否在页面内提示待处理活动 |
| remind_during_work | bool | 工作时段内是否提示 |
| postpone_policy | enum | `next_slot` 顺延到当天下一时段 / `next_day` 留到第二天 |

时间不存数据库的 TIME 类型，统一存 'HH:MM' 字符串。读取时由 `app.activity_time.parse_hhmm` 严格校验，格式不合法会抛出可读错误，不会静默当成 0 点。

### activity_plans（一条活动一条记录）

| 字段 | 说明 |
| --- | --- |
| scheduled_on / scheduled_minute | 日期 + 当天第几分钟，避开 SQLite 的时区歧义 |
| activity_type | walk / water / stretch / stand |
| title / description | 展示文案 |
| status | planned / completed / postponed / skipped |
| source | rule（按设置生成）/ agent（采用建议）/ manual（手动添加） |
| postponed_from_minute | 首次推迟前的时间，用于展示「原定 14:50」 |
| postpone_count | 推迟次数 |
| skip_reason | 跳过原因 |
| completed_at | 完成时间 |

唯一约束 `(user_id, scheduled_on, scheduled_minute)`：同一用户同一天同一时刻只能有一条安排，重复点击或并发写入不会产生两条重合记录。

## 三、状态机

```
planned ──完成──▶ completed   终态
   │
   ├──推迟──▶ postponed ──完成──▶ completed
   │              │
   │              └──推迟──▶ postponed（时间后移，次数 +1）
   │
   └──今天不方便──▶ skipped    终态
```

- `completed` 与 `skipped` 是终态，再次调用完成/推迟/跳过返回 409。接口不做幂等重试：同一个按钮连点两次，第二次会被告知当前状态，而不是悄悄成功。
- `postponed` 仍然可以完成或跳过，因为它还是一条待执行的活动，只是时间变了。
- 跳过之后当天不再为同一活动类型生成安排：生成接口在当天已有安排时直接返回 0 条，不会覆盖用户做过的操作。

## 四、接口清单

所有接口都要求 `Authorization: Bearer <token>`，且只能读写本人的数据。

| 方法 | 路径 | 用途 | 主要参数 | 成功返回 |
| --- | --- | --- | --- | --- |
| GET | /activity/settings | 读取设置 | 无 | 设置对象，含计算后的可活动时段 `windows` |
| PUT | /activity/settings | 保存设置 | 完整设置对象 | 保存后的设置对象 |
| GET | /activity/day | 当天安排 | `date=YYYY-MM-DD`，默认今天 | 日期、设置、安排列表、当日统计、提醒状态 |
| POST | /activity/day/generate | 按设置生成当天安排 | `{date?, target?}` | `{created, plans, notes}` |
| GET | /activity/suggestion | 生成建议（不落库） | `date`、`target` | `{date, target, items, notes}` |
| POST | /activity/plans | 保存一批安排 | `{date?, source, items[]}` | 201 `{created, plans}` |
| POST | /activity/plans/{id}/complete | 标记完成 | 无 | 更新后的安排 |
| POST | /activity/plans/{id}/postpone | 推迟 | 无 | `{plan, note}`，note 用于「已顺延到次日」这类提示 |
| POST | /activity/plans/{id}/skip | 今天不方便 | `{reason?}` | 更新后的安排 |
| GET | /activity/week | 本周统计 | `date`（周内任意一天） | 周起止、四项汇总、每天明细 |
| POST | /activity/reminder/ack | 关闭本次页面提醒 | 无 | `{detail}` |

### 返回示例

`GET /activity/day` 返回当天一条安排的字段：

```json
{
  "id": 12,
  "activity_type": "walk",
  "title": "站起来走动",
  "description": "离开座位走动一会儿，再回来继续工作。",
  "scheduled_at": "2026-12-01T15:05:00+08:00",
  "scheduled_date": "2026-12-01",
  "status": "postponed",
  "source": "rule",
  "postponed_from": "2026-12-01T14:50:00+08:00",
  "postpone_count": 1,
  "skip_reason": null,
  "can_complete": true,
  "can_postpone": true,
  "can_skip": true
}
```

`can_complete / can_postpone / can_skip` 由后端按状态算好，前端不需要重复实现一遍状态判断。终态记录的三个值都是 false，按钮直接置灰。

### 错误码

| 状态码 | 含义 | 例子 |
| --- | --- | --- |
| 401 | 未登录或令牌失效 | 缺少 Authorization |
| 404 | 安排不存在，或不属于当前用户 | 操作他人记录返回同一句「这条活动安排不存在」 |
| 409 | 与当前状态或业务规则冲突 | 重复完成、免打扰内排活动、当天排满无法推迟 |
| 422 | 参数格式错误 | 时间不是 HH:MM、活动类型不受支持、工作结束早于开始 |

409 的 `detail` 直接面向用户，例如：

```
这批安排没有保存：第 1 条：12:30 落在免打扰时段（12:00—13:30）内
```

422 与 409 分开，前端才能区分「改一下输入」和「刷新一下状态」。

## 五、排程算法

实现集中在 `app/activity_time.py`，不碰数据库、不读环境变量，便于单元测试。

1. 可活动时段先与工作时段求交集，长度少于 15 分钟的窗口直接丢弃，避免排出「9:58 到 10:00 活动一下」这种没有意义的结果。
2. 目标次数按各窗口长度比例分配，余数给最后一个窗口。
3. 每个窗口内按等分区间中点取点，向下取整到 5 分钟；该点被占用或落在免打扰内就往后顺延。
4. 任意两条安排的间隔不少于 30 分钟。
5. 当天生成时，早于当前时刻的点不参与排程。
6. 窗口内排不满时，用其他窗口和剩余空位补齐；仍不足则返回更少的条数，并在 `notes` 里说明差了几条。
7. 推迟时从原时间之后至少 15 分钟开始找，并要求与已有安排的间隔不少于 15 分钟。不加这个下界的话，推迟只会把 14:50 变成 14:55，用户看不出区别。

## 六、校验规则

后端在保存与操作时逐条检查，任一条不通过就整批拒绝，不做部分写入：

- 计划时间必须在工作时段内。
- 计划时间不能落在免打扰时段内（免打扰可以跨零点）。
- 计划时间必须落在某个可活动时段内。
- 同一时刻不能有两条安排。
- 活动类型必须是四种之一。
- 已完成、已跳过的活动不能再执行状态操作。
- 推迟时如果当天没有空位，按设置里的偏好处理：`next_slot` 返回 409 并提示改用「今天不方便」；`next_day` 顺延到次日第一个空位，并在 `note` 里说明。
- 所有查询都带 `user_id`，操作他人记录与记录不存在返回同一个 404。

## 七、Agent 设计

链路：

```
React 页面
  → CopilotKit（浏览器）
  → Runtime（前端仓库 server/runtime.mjs，透传 Authorization）
  → 后端 POST /agent/activity（AG-UI，校验令牌）
  → Microsoft Agent Framework
  → 只读工具（数据库）
  → 流式回复
```

Agent 只挂四个只读工具：

| 工具 | 作用 |
| --- | --- |
| read_today_plan | 当天安排与状态统计 |
| read_settings | 工作时段、可活动时段、免打扰、目标次数 |
| suggest_plans | 按规则生成建议，不落库 |
| read_week_stats | 本周计划、完成、推迟、跳过 |

Agent 没有任何写操作工具：完成、推迟、跳过、保存建议都必须由用户在页面上点按钮，走 REST 接口，由同一套业务校验写库。这样模型最坏也只能给出一条不成立的建议，保存时会得到 409 和具体原因，而不是把无效数据写进库里。

用户身份来自 `ContextVar`，由已验证的 Bearer 令牌写入。模型无法指定 user id，工具里也拿不到别人的数据。

Agent 指令里明确要求：时间与数量只能来自工具返回值，不得声称已保存操作，不提供医疗或运动处方类建议，工具返回的提示要如实转述。

## 八、测试

`tests/test_activity.py` 共 23 条，分两层：

- 排程纯函数：时间解析边界、窗口裁剪、跨零点免打扰、建议不落免打扰且间隔达标、推迟位移下界、窗口排满返回 None。
- 接口：设置的默认值与非法组合、未登录 401、生成与重复生成、完成与重复完成 409、推迟与排满 409、跳过与不再重复生成、免打扰内手动安排 409、时段外 409、未知活动类型 422、他人记录 404、建议不落库、确认后保存、周统计口径、提醒开关。

运行：

```bash
.venv/Scripts/python.exe -m pytest -q
```

全量 54 条通过（含前四天的登录、账目、Agent 工具用例）。

## 九、已知限制

- 时区按固定偏移处理（默认 +08:00，由 `APP_UTC_OFFSET_MINUTES` 配置），不支持夏令时切换。
- 一天以内的排程，不支持跨夜工作时段（例如 22:00 上班到次日 06:00 这类夜班）。
- 生成接口在当天已有安排时不重复生成。如果想重新排，需要先清掉当天安排；第一版没有提供「重新生成」按钮，避免覆盖用户已经做过的操作。
- 周统计按自然周（周一到周日）计算，不做自定义周期。
- 提醒只存在于页面内，刷新后重新按当前时间判断，不落库、不推送。

## 十、新增配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| APP_UTC_OFFSET_MINUTES | 480 | 出参时间补的偏移量，换时区部署改这一个值 |
