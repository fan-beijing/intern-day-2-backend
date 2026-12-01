"""每日总结的统计与幂等测试。

重点覆盖任务说明第五节要求的「统计逻辑和日报重复执行保护」：
日期边界、跨日推迟不重复计数、推迟操作次数口径、无记录判定、唯一约束。
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.activity_service import complete, postpone, skip
from app.daily_report import (
    NO_RECORD_NOTE,
    ROLLOVER_SOURCE,
    SHANGHAI,
    collect_stats,
    create_or_reuse_report,
    day_bounds_utc,
    local_date_of,
    local_today,
    save_report_success,
    users_with_activity,
)
from app.db import SessionLocal, init_db
from app.models import ActivityEvent, ActivityPlan, DailyReport, User, utcnow
from app.summary_agent import SummaryValidationError, parse_response, validate_against_stats


@pytest.fixture()
def db_session():
    init_db()
    with SessionLocal() as db:
        yield db


@pytest.fixture()
def user(db_session) -> User:
    # 测试共用同一个临时库文件，用户名要唯一，否则唯一约束会让后面几条报错
    row = User(
        username=f"summary-user-{datetime.now().timestamp():.6f}".replace(".", ""),
        password_hash="x",
        created_at=utcnow(),
    )
    db_session.add(row)
    db_session.commit()
    db_session.refresh(row)
    return row


def _plan(user_id: int, on: date, minute: int, status: str = "planned", source: str = "rule"):
    return ActivityPlan(
        user_id=user_id,
        scheduled_on=on,
        scheduled_minute=minute,
        activity_type="walk",
        title="活动一下",
        description="",
        status=status,
        source=source,
    )


# ── 时区与日期边界 ──────────────────────────────────────────────────────────

def test_day_bounds_are_half_open_for_shanghai():
    start, end = day_bounds_utc(date(2026, 12, 1))
    # 上海 12-01 00:00 = UTC 11-30 16:00；次日 00:00 = UTC 12-01 16:00
    assert start == datetime(2026, 11, 30, 16, 0)
    assert end == datetime(2026, 12, 1, 16, 0)
    assert end - start == timedelta(hours=24)


def test_local_date_of_converts_utc_to_shanghai_day():
    # UTC 16:30 属于上海次日 00:30
    assert local_date_of(datetime(2026, 11, 30, 16, 30)) == date(2026, 12, 1)
    assert local_date_of(datetime(2026, 12, 1, 15, 59)) == date(2026, 12, 1)
    assert local_date_of(None) is None


def test_local_today_uses_shanghai_not_system_zone():
    moment = datetime(2026, 12, 1, 17, 30, tzinfo=timezone.utc)
    assert local_today(moment) == date(2026, 12, 2)


# ── 统计口径 ────────────────────────────────────────────────────────────────

def test_collect_stats_counts_statuses(db_session, user):
    target = date(2026, 12, 1)
    db_session.add_all(
        [
            _plan(user.id, target, 600, "completed"),
            _plan(user.id, target, 660, "skipped"),
            _plan(user.id, target, 720, "planned"),
            _plan(user.id, target, 780, "postponed"),
            _plan(user.id, target - timedelta(days=1), 600, "completed"),
        ]
    )
    db_session.commit()

    stats = collect_stats(db_session, user.id, target)
    assert stats.planned == 4
    assert stats.completed == 1
    assert stats.skipped == 1
    assert stats.pending == 2
    assert stats.postpone_operations == 0
    assert stats.has_records is True


def test_rollover_plan_does_not_inflate_next_day_count(db_session, user):
    target = date(2026, 12, 2)
    # 同一条活动：原日在，次日有一条顺延出来的副本
    db_session.add_all(
        [
            _plan(user.id, target, 600, "postponed"),
            _plan(user.id, target, 660, "planned", ROLLOVER_SOURCE),
        ]
    )
    db_session.commit()

    stats = collect_stats(db_session, user.id, target)
    assert stats.planned == 1  # 不是 2
    assert stats.pending == 1


def test_postpone_operations_counted_by_event_date(db_session, user):
    target = date(2026, 12, 1)
    start, end = day_bounds_utc(target)
    db_session.add_all(
        [
            _plan(user.id, target, 600, "completed"),
            ActivityEvent(
                user_id=user.id,
                plan_id=1,
                action="postpone",
                event_date=target,
                occurred_at=start + timedelta(hours=1),
            ),
            ActivityEvent(
                user_id=user.id,
                plan_id=1,
                action="postpone",
                event_date=target + timedelta(days=1),
                occurred_at=end + timedelta(hours=1),
            ),
            ActivityEvent(
                user_id=user.id,
                plan_id=1,
                action="complete",
                event_date=target,
                occurred_at=start + timedelta(hours=2),
            ),
        ]
    )
    db_session.commit()

    stats = collect_stats(db_session, user.id, target)
    assert stats.postpone_operations == 1  # 操作次数，且只算当天的
    assert stats.completed == 1  # 与推迟次数重叠，不互斥


def test_no_records_uses_explicit_note(db_session, user):
    stats = collect_stats(db_session, user.id, date(2026, 12, 3))
    assert stats.planned == 0
    assert stats.has_records is False
    assert stats.sedentary_note == NO_RECORD_NOTE


def test_users_with_activity_only_returns_active(db_session, user):
    target = date(2026, 12, 7)  # 用一个没有历史数据的日期，避免共享库里其他测试的记录
    db_session.add(_plan(user.id, target, 600))
    inactive = User(username="inactive", password_hash="x", created_at=utcnow())
    db_session.add(inactive)
    db_session.commit()
    active_ids = users_with_activity(db_session, target)
    assert user.id in active_ids
    assert inactive.id not in active_ids


# ── 三个操作写事件 ──────────────────────────────────────────────────────────

def test_actions_record_events(db_session, user):
    target = local_today()
    plan = _plan(user.id, target, 600)
    db_session.add(plan)
    db_session.commit()

    complete(db_session, user.id, plan.id)
    events = list(
        db_session.scalars(
            select(ActivityEvent).where(ActivityEvent.user_id == user.id)
        ).all()
    )
    assert len(events) == 1
    assert events[0].action == "complete"
    assert events[0].event_date == target


def test_skip_records_event(db_session, user):
    target = local_today()
    plan = _plan(user.id, target, 600)
    db_session.add(plan)
    db_session.commit()

    skip(db_session, user.id, plan.id, "开会")
    event = db_session.scalar(select(ActivityEvent).where(ActivityEvent.user_id == user.id))
    assert event is not None and event.action == "skip"


# ── 幂等与持久化 ────────────────────────────────────────────────────────────

def test_create_or_reuse_report_is_idempotent(db_session, user):
    target = date(2026, 12, 1)
    first, created_first = create_or_reuse_report(db_session, user.id, target)
    second, created_second = create_or_reuse_report(db_session, user.id, target)
    assert created_first is True
    assert created_second is False
    assert first.id == second.id

    rows = list(
        db_session.scalars(
            select(DailyReport).where(
                DailyReport.user_id == user.id, DailyReport.report_date == target
            )
        ).all()
    )
    assert len(rows) == 1


def test_unique_constraint_rejects_duplicate(db_session, user):
    target = date(2026, 12, 2)
    db_session.add(DailyReport(user_id=user.id, report_date=target, status="success"))
    db_session.commit()
    db_session.add(DailyReport(user_id=user.id, report_date=target, status="success"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_saved_report_survives_new_session(user):
    target = date(2026, 12, 4)
    with SessionLocal() as db:
        report, _ = create_or_reuse_report(db, user.id, target)
        stats = collect_stats(db, user.id, target)
        save_report_success(db, report, stats, "当天没有活动记录，数据不足。", "明天固定排两次。")

    with SessionLocal() as db:
        saved = db.scalar(
            select(DailyReport).where(
                DailyReport.user_id == user.id, DailyReport.report_date == target
            )
        )
    assert saved is not None
    assert saved.status == "success"
    assert saved.generated_at is not None
    assert "数据不足" in saved.review


# ── Agent 输出校验 ──────────────────────────────────────────────────────────

def test_parse_response_requires_both_fields():
    review, advice = parse_response("回顾：排了三次。\n建议：明天早一点。")
    assert review == "排了三次。"
    assert advice == "明天早一点。"
    with pytest.raises(SummaryValidationError):
        parse_response("今天挺好的")


def test_validate_rejects_invented_numbers():
    from app.daily_report import DailyStats

    stats = DailyStats(date(2026, 12, 1), 3, 1, 1, 1, 1, True, NO_RECORD_NOTE)
    validate_against_stats(stats, "计划 3 条，完成 1 条。", "建议再来 2 次。")
    with pytest.raises(SummaryValidationError):
        validate_against_stats(stats, "完成了 9 条。", "建议保持。")


def test_validate_rejects_numbers_when_no_records():
    from app.daily_report import DailyStats

    stats = DailyStats(date(2026, 12, 1), 0, 0, 0, 0, 0, False, NO_RECORD_NOTE)
    with pytest.raises(SummaryValidationError):
        validate_against_stats(stats, "当天没有活动记录，完成 0 条。", "建议开始安排。")
