"""每日活动总结的接口出入参。"""

from __future__ import annotations

from datetime import date as DateType
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

ReportStatus = Literal["generating", "success", "failed"]


class DailyStatsOut(BaseModel):
    # 失败日报没有统计快照，字段必须给默认值，否则接口返回 500
    report_date: str = ""
    planned: int = 0
    completed: int = 0
    skipped: int = 0
    pending: int = 0
    postpone_operations: int = 0
    has_records: bool = False
    sedentary_note: str = ""


class DailyReportOut(BaseModel):
    id: int
    user_id: int
    report_date: DateType
    status: ReportStatus
    stats: DailyStatsOut
    review: str = ""
    advice: str = ""
    sedentary_note: str = ""
    error_message: str | None = None
    generated_at: datetime | None = None


class DailyQueryOut(BaseModel):
    """查询日报：既有日报直接返回；没有日报时给出明确状态，不伪造一份。"""

    date: DateType
    report: DailyReportOut | None = None
    state: Literal["ready", "missing", "stale"] = "missing"
    hint: str = ""


class TriggerRequest(BaseModel):
    date: DateType | None = None


class TriggerOut(BaseModel):
    date: DateType
    job_id: str
    state: Literal["queued", "already_queued", "already_reported"]
    hint: str = ""
