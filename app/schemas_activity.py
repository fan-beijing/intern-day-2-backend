"""久坐活动助手的接口出入参。

时间对外的表示：

- 设置里的时段用 'HH:MM' 字符串，便于人读、也便于前端直接放进 <input type="time">；
- 单条安排的时间用带偏移量的 ISO 字符串（例如 2026-12-01T10:30:00+08:00），
  库里存的是「日期 + 当天分钟数」，转换集中在 activity_time。
"""

from __future__ import annotations

from datetime import date as DateType
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

from app.activity_time import (
    TimeFormatError,
    parse_hhmm,
    ranges_overlap,
)

TimeStr = Annotated[str, StringConstraints(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]

ActivityType = Literal["walk", "water", "stretch", "stand"]
ActivityStatus = Literal["planned", "completed", "postponed", "skipped"]
# rollover 是跨日顺延产生的行，只用于统计去重，前端按「已顺延」展示
ActivitySource = Literal["rule", "agent", "manual", "template", "rollover"]


class WindowOut(BaseModel):
    label: str
    start: str
    end: str
    length_minutes: int


class ActivitySettingsIn(BaseModel):
    work_start: TimeStr = "09:00"
    work_end: TimeStr = "18:00"
    morning_start: TimeStr = "10:00"
    morning_end: TimeStr = "12:00"
    afternoon_start: TimeStr = "14:00"
    afternoon_end: TimeStr = "17:30"

    quiet_enabled: bool = True
    quiet_start: TimeStr = "12:00"
    quiet_end: TimeStr = "13:30"

    daily_target: int = Field(default=3, ge=1, le=12)

    reminders_enabled: bool = True
    remind_during_work: bool = True
    postpone_policy: Literal["next_slot", "next_day"] = "next_slot"

    @model_validator(mode="after")
    def _check_ranges(self) -> "ActivitySettingsIn":
        if self.work_start >= self.work_end:
            raise ValueError("工作开始时间必须早于结束时间")
        if self.morning_start >= self.morning_end:
            raise ValueError("上午可活动时段的开始时间必须早于结束时间")
        if self.afternoon_start >= self.afternoon_end:
            raise ValueError("下午可活动时段的开始时间必须早于结束时间")

        work_start = parse_hhmm(self.work_start)
        work_end = parse_hhmm(self.work_end)
        morning_start = parse_hhmm(self.morning_start)
        morning_end = parse_hhmm(self.morning_end)
        afternoon_start = parse_hhmm(self.afternoon_start)
        afternoon_end = parse_hhmm(self.afternoon_end)

        if morning_start < work_start or morning_end > work_end:
            raise ValueError("上午可活动时段必须落在工作时段之内")
        if afternoon_start < work_start or afternoon_end > work_end:
            raise ValueError("下午可活动时段必须落在工作时段之内")
        if ranges_overlap(morning_start, morning_end, afternoon_start, afternoon_end):
            raise ValueError("上午与下午的可活动时段不能重叠")

        if self.quiet_enabled:
            if self.quiet_start == self.quiet_end:
                raise ValueError("免打扰时段的开始与结束时间不能相同")
            quiet_start = parse_hhmm(self.quiet_start)
            quiet_end = parse_hhmm(self.quiet_end)
            if quiet_start < quiet_end and quiet_start <= work_start and quiet_end >= work_end:
                raise ValueError("免打扰时段覆盖了整个工作时段，将无法安排任何活动")
        return self


class ActivitySettingsOut(BaseModel):
    work_start: str
    work_end: str
    morning_start: str
    morning_end: str
    afternoon_start: str
    afternoon_end: str
    quiet_enabled: bool
    quiet_start: str
    quiet_end: str
    daily_target: int
    reminders_enabled: bool
    remind_during_work: bool
    postpone_policy: Literal["next_slot", "next_day"]
    updated_at: str | None = None
    windows: list[WindowOut] = Field(default_factory=list)


class PlanOut(BaseModel):
    id: int
    activity_type: ActivityType
    title: str
    description: str
    scheduled_at: str
    scheduled_date: DateType
    status: ActivityStatus
    source: ActivitySource
    postponed_from: str | None = None
    postpone_count: int = 0
    skip_reason: str | None = None
    can_complete: bool
    can_postpone: bool
    can_skip: bool


class DayStats(BaseModel):
    total: int = 0
    planned: int = 0
    completed: int = 0
    postponed: int = 0
    skipped: int = 0


class DayOut(BaseModel):
    date: DateType
    settings: ActivitySettingsOut
    plans: list[PlanOut]
    stats: DayStats
    reminder_due: bool = False
    reminder_text: str = ""


class WeekDayStat(BaseModel):
    date: DateType
    total: int
    completed: int
    postponed: int
    skipped: int


class WeekOut(BaseModel):
    week_start: DateType
    week_end: DateType
    total: int
    completed: int
    postponed: int
    skipped: int
    pending: int
    days: list[WeekDayStat]


class PlanItemIn(BaseModel):
    activity_type: ActivityType
    title: str = Field(min_length=1, max_length=40)
    description: str = Field(default="", max_length=200)
    scheduled_at: str = Field(min_length=10, max_length=40)

    @model_validator(mode="after")
    def _check_time(self) -> "PlanItemIn":
        # 只做「能不能解析」的检查；是否落在时段内由业务层判断，错误信息更具体。
        try:
            from app.activity_time import parse_local_datetime

            parse_local_datetime(self.scheduled_at, 0)
        except TimeFormatError as exc:
            raise ValueError(str(exc)) from exc
        return self


class PlanCreateRequest(BaseModel):
    date: DateType | None = None
    # 来源只用于记录这条安排是「采纳助手建议」还是「手动补一条」，不参与权限判断
    source: Literal["agent", "manual"] = "agent"
    items: list[PlanItemIn] = Field(min_length=1, max_length=12)


class PlanCreateResponse(BaseModel):
    created: int
    plans: list[PlanOut]


class GenerateRequest(BaseModel):
    date: DateType | None = None
    target: int | None = Field(default=None, ge=1, le=12)


class GenerateResponse(BaseModel):
    created: int
    plans: list[PlanOut]
    notes: list[str] = Field(default_factory=list)


class PostponeOut(BaseModel):
    """推迟结果：新时间 + 需要额外告知用户的情况（例如顺延到次日）。"""

    plan: PlanOut
    note: str | None = None


class SkipRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=100)


class SuggestionItem(BaseModel):
    activity_type: ActivityType
    title: str
    description: str
    scheduled_at: str
    window_label: str


class SuggestionOut(BaseModel):
    date: DateType
    target: int
    items: list[SuggestionItem]
    notes: list[str] = Field(default_factory=list)


class MessageOut(BaseModel):
    detail: str


class TemplateIn(BaseModel):
    """新增或编辑模板的入参。owner 由登录身份决定，这里不接受 user_id。"""

    activity_type: ActivityType = "stretch"
    title: str = Field(min_length=1, max_length=40)
    description: str = Field(default="", max_length=200)
    duration_minutes: int | None = Field(default=None, ge=1, le=120)

    @field_validator("title", "description")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _check_title(self) -> "TemplateIn":
        if not self.title:
            raise ValueError("请填写活动名称")
        return self


class TemplateOut(BaseModel):
    id: int
    activity_type: ActivityType
    title: str
    description: str
    duration_minutes: int | None = None
    archived_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class FromTemplateIn(BaseModel):
    """从模板创建当天活动：只接受模板 id 与时间，不信任请求体里的 user_id。"""

    template_id: int = Field(gt=0)
    scheduled_at: str = Field(min_length=10, max_length=40)

    @model_validator(mode="after")
    def _check_time(self) -> "FromTemplateIn":
        from app.activity_time import parse_local_datetime

        try:
            parse_local_datetime(self.scheduled_at, 0)
        except TimeFormatError as exc:
            raise ValueError(str(exc)) from exc
        return self
