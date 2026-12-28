"""每日活动总结的统计与持久化。

日期口径（对应任务说明第三节第 2 点）：

- 统一用 Asia/Shanghai。库里的时间是朴素 UTC，换算成上海时间后再取自然日。
- 日报日期指记录所属的自然日，生成时间单独存 generated_at。
- 计划数按 scheduled_on 归属；跨日推迟产生的新安排标为 rollover，不计入次日计划数，
  否则同一条活动会在两天各算一次。
- 推迟次数来自 activity_events 里的 postpone 事件，按事件发生的本地日期归属。
  它是「操作次数」，可能与完成数重叠，不参与「计划数 = 完成 + 跳过 + 未完成」的加总。

统计全部由后端代码算，Agent 只拿到算好的结构化结果写文字，不自己数数。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models import ActivityEvent, ActivityPlan, DailyReport, utcnow

SHANGHAI = ZoneInfo("Asia/Shanghai")

NO_RECORD_NOTE = "未记录久坐时长，无法判断实际久坐情况"
"""没有自报久坐记录时必须显示的话，不是「久坐 0 分钟」。"""

# 跨日顺延生成的新安排用这个来源标记，日报统计时排除
ROLLOVER_SOURCE = "rollover"


def local_today(now: datetime | None = None) -> date:
    """当前上海日期。"""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(SHANGHAI).date()


def local_date_of(moment: datetime | None) -> date | None:
    """把库里的朴素 UTC 时间换算成上海自然日；空值返回 None。"""
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(SHANGHAI).date()


def day_bounds_utc(on_date: date) -> tuple[datetime, datetime]:
    """某个上海自然日对应的 UTC 半开区间 [start, end)。

    查询时用 >= start 且 < end，覆盖当天最后一分钟，不会把次日零点算进来。
    """
    start_local = datetime.combine(on_date, time.min, tzinfo=SHANGHAI)
    end_local = datetime.combine(on_date + timedelta(days=1), time.min, tzinfo=SHANGHAI)
    return (
        start_local.astimezone(timezone.utc).replace(tzinfo=None),
        end_local.astimezone(timezone.utc).replace(tzinfo=None),
    )


@dataclass(frozen=True)
class DailyStats:
    report_date: date
    planned: int
    completed: int
    skipped: int
    pending: int
    postpone_operations: int
    has_records: bool
    sedentary_note: str

    def to_dict(self) -> dict[str, object]:
        return {
            "report_date": self.report_date.isoformat(),
            "planned": self.planned,
            "completed": self.completed,
            "skipped": self.skipped,
            "pending": self.pending,
            "postpone_operations": self.postpone_operations,
            "has_records": self.has_records,
            "sedentary_note": self.sedentary_note,
        }


def collect_stats(db: Session, user_id: int, report_date: date) -> DailyStats:
    """按本地自然日统计，返回给 Agent 的唯一事实来源。"""
    plans: list[ActivityPlan] = list(
        db.scalars(
            select(ActivityPlan).where(
                ActivityPlan.user_id == user_id,
                ActivityPlan.scheduled_on == report_date,
            )
        ).all()
    )
    # 跨日顺延过来的行不增加计划数：它只是同一条活动的另一种时间表示
    counted = [plan for plan in plans if plan.source != ROLLOVER_SOURCE]

    completed = sum(1 for plan in counted if plan.status == "completed")
    skipped = sum(1 for plan in counted if plan.status == "skipped")
    pending = sum(1 for plan in counted if plan.status in ("planned", "postponed"))

    # 事件写入时已经把「本地自然日」算好存进 event_date，统计只按它归属。
    # 不再用 occurred_at 做 UTC 区间过滤：那是存库用的时间戳，重复换算容易把
    # 边界填错，而且 event_date 才是业务上的日期口径。
    postpone_ops: int = db.scalar(
        select(func.count(ActivityEvent.id)).where(
            ActivityEvent.user_id == user_id,
            ActivityEvent.action == "postpone",
            ActivityEvent.event_date == report_date,
        )
    ) or 0

    # 今日没有用户自报的久坐记录来源。留这个判断而不是写死文案，
    # 将来接入自报数据时只需在这里换实现，不影响日报格式与前端展示。
    sedentary_note = NO_RECORD_NOTE

    return DailyStats(
        report_date=report_date,
        planned=len(counted),
        completed=completed,
        skipped=skipped,
        pending=pending,
        postpone_operations=postpone_ops,
        has_records=bool(counted),
        sedentary_note=sedentary_note,
    )


def stats_payload(stats: DailyStats) -> dict[str, object]:
    return stats.to_dict()


def create_or_reuse_report(db: Session, user_id: int, report_date: date) -> tuple[DailyReport, bool]:
    """先占位再生成：返回 (记录, 是否由本次创建)。

    用 INSERT ... ON CONFLICT DO NOTHING 而不是「先查再插」，并发投递时只有一个
    任务能拿到创建权，不会生成两份日报。已有记录（不管成功还是失败）直接复用。
    """
    now = utcnow()
    stmt = (
        sqlite_insert(DailyReport)
        .values(
            user_id=user_id,
            report_date=report_date,
            status="generating",
            stats_json="{}",
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "report_date"])
    )
    result = db.execute(stmt)
    db.commit()
    created = result.rowcount > 0

    row = db.scalar(
        select(DailyReport).where(
            DailyReport.user_id == user_id, DailyReport.report_date == report_date
        )
    )
    assert row is not None  # 刚插入或冲突后必然存在
    return row, created


def save_report_success(
    db: Session,
    report: DailyReport,
    stats: DailyStats,
    review: str,
    advice: str,
) -> DailyReport:
    """把算好的统计和校验过的文字写回；生成时间单独记录。"""
    report.status = "success"
    report.stats_json = json.dumps(stats.to_dict(), ensure_ascii=False)
    report.review = review[:1000]
    report.advice = advice[:500]
    report.sedentary_note = stats.sedentary_note
    report.error_message = None
    report.generated_at = utcnow()
    report.updated_at = utcnow()
    db.commit()
    db.refresh(report)
    return report


def save_report_failure(db: Session, report: DailyReport, reason: str) -> DailyReport:
    """永久失败时写状态与简短原因；不写任何编造的总结。"""
    report.status = "failed"
    report.error_message = reason[:500]
    report.updated_at = utcnow()
    db.commit()
    db.refresh(report)
    return report


def report_payload(report: DailyReport) -> dict[str, object]:
    """对外的日报出参。失败原因只给简短文本，不返回堆栈或提示词。"""
    try:
        stats = json.loads(report.stats_json) if report.stats_json else {}
    except (TypeError, ValueError):
        stats = {}
    return {
        "id": report.id,
        "user_id": report.user_id,
        "report_date": report.report_date,
        "status": report.status,
        "stats": stats,
        "review": report.review,
        "advice": report.advice,
        "sedentary_note": report.sedentary_note,
        "error_message": report.error_message,
        "generated_at": report.generated_at,
    }


def users_with_activity(db: Session, on_date: date) -> list[int]:
    """调度任务用：找出当天有安排或设置的活跃用户，避免给空库里的每个人投递。"""
    rows = db.execute(
        select(ActivityPlan.user_id)
        .where(ActivityPlan.scheduled_on == on_date)
        .union(select(ActivityEvent.user_id).where(ActivityEvent.event_date == on_date))
    ).scalars().all()
    return sorted({int(user_id) for user_id in rows})
