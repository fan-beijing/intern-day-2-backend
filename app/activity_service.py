"""久坐活动助手的业务层。

HTTP 路由和 Agent 工具都调用这里，保证「对话里讲到的规则」和「页面上点按钮执行的规则」
是同一份代码，不存在两套判断。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.activity_time import (
    ACTIVITY_TYPES,
    DayRules,
    ProposedItem,
    TimeFormatError,
    describe_window,
    fmt_hhmm,
    next_available,
    parse_local_datetime,
    propose,
    to_iso,
)
from app.config import settings as app_settings
from app.daily_report import ROLLOVER_SOURCE, local_today
from app.models import ActivityEvent, ActivityPlan, ActivitySettings, ActivityTemplate, utcnow
from app.schemas_activity import ActivitySettingsIn, TemplateIn

# 状态语义：
#   planned   已计划，等待执行
#   postponed 已推迟，新时间仍是待执行（可以继续完成或跳过）
#   completed 已完成（终态）
#   skipped   今天不方便（终态，当天不再为该类型生成安排）
ACTIONABLE = ("planned", "postponed")
TERMINAL = ("completed", "skipped")

POSITION_LABEL = {
    "planned": "已计划",
    "postponed": "已推迟",
    "completed": "已完成",
    "skipped": "已跳过",
}


class PlanNotFound(Exception):
    """安排不存在或不属于当前用户。路由层统一转 404，不暴露记录是否存在。"""


class PlanConflict(Exception):
    """业务校验失败。由路由层转成 409，detail 直接面向用户。"""

    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.errors = errors or []


class TemplateNotFound(Exception):
    """模板不存在或不属于当前用户。与 PlanNotFound 一样统一返回 404。"""


def now_local() -> datetime:
    """当前本地时间（不带时区），便于和「日期 + 分钟」比较。"""
    return datetime.now()


def _record_event(db: Session, user_id: int, plan_id: int, action: str) -> None:
    """记一条操作事件，供每日总结按自然日统计次数。

    事件与安排同事务提交：要么都成功，要么都不写，不出现「状态改了但统计没记」。
    """
    db.add(
        ActivityEvent(
            user_id=user_id,
            plan_id=plan_id,
            action=action,
            event_date=local_today(),
        )
    )


def _offset_minutes() -> int:
    return app_settings.utc_offset_minutes


# ── 设置 ────────────────────────────────────────────────────────────────────

DEFAULT_SETTINGS = {
    "work_start": "09:00",
    "work_end": "18:00",
    "morning_start": "10:00",
    "morning_end": "12:00",
    "afternoon_start": "14:00",
    "afternoon_end": "17:30",
    "quiet_enabled": True,
    "quiet_start": "12:00",
    "quiet_end": "13:30",
    "daily_target": 3,
    "reminders_enabled": True,
    "remind_during_work": True,
    "postpone_policy": "next_slot",
}


def get_settings(db: Session, user_id: int) -> ActivitySettings:
    """读取设置；首次访问时按默认值建一行，避免前端要先「初始化」。"""
    row = db.scalar(select(ActivitySettings).where(ActivitySettings.user_id == user_id))
    if row is not None:
        return row

    row = ActivitySettings(user_id=user_id, **DEFAULT_SETTINGS)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def save_settings(db: Session, user_id: int, payload: ActivitySettingsIn) -> ActivitySettings:
    row = get_settings(db, user_id)
    for field, value in payload.model_dump().items():
        setattr(row, field, value)
    row.updated_at = utcnow()
    db.commit()
    db.refresh(row)
    return row


def rules_of(row: ActivitySettings) -> DayRules:
    """把设置行换算成排程规则；库里数据异常时抛 TimeFormatError。"""
    return DayRules.from_settings(row)


def windows_payload(row: ActivitySettings) -> list[dict[str, object]]:
    return [
        {
            "label": window.label,
            "start": fmt_hhmm(window.start),
            "end": fmt_hhmm(window.end),
            "length_minutes": window.length,
        }
        for window in rules_of(row).windows()
    ]


# ── 自定义活动模板 ──────────────────────────────────────────────────────────

def template_payload(row: ActivityTemplate) -> dict[str, object]:
    return {
        "id": row.id,
        "activity_type": row.activity_type,
        "title": row.title,
        "description": row.description,
        "duration_minutes": row.duration_minutes,
        "archived_at": row.archived_at.isoformat() if row.archived_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def list_templates(db: Session, user_id: int) -> list[ActivityTemplate]:
    """默认只返回本人未归档的模板；归档的不再出现在可选列表中。"""
    return list(
        db.scalars(
            select(ActivityTemplate)
            .where(
                ActivityTemplate.user_id == user_id,
                ActivityTemplate.archived_at.is_(None),
            )
            .order_by(ActivityTemplate.id)
        ).all()
    )


def template_of(db: Session, user_id: int, template_id: int) -> ActivityTemplate:
    """只按当前身份取模板；他人的模板与不存在返回同一个 404。"""
    row = db.scalar(
        select(ActivityTemplate).where(
            ActivityTemplate.id == template_id,
            ActivityTemplate.user_id == user_id,
        )
    )
    if row is None:
        raise TemplateNotFound("这条活动模板不存在")
    return row


def create_template(db: Session, user_id: int, payload: TemplateIn) -> ActivityTemplate:
    row = ActivityTemplate(
        user_id=user_id,
        activity_type=payload.activity_type,
        title=payload.title,
        description=payload.description,
        duration_minutes=payload.duration_minutes,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def update_template(
    db: Session, user_id: int, template_id: int, payload: TemplateIn
) -> ActivityTemplate:
    row = template_of(db, user_id, template_id)
    if row.archived_at is not None:
        raise PlanConflict("这条模板已经归档，不能再编辑。可以新建一条模板。")
    row.activity_type = payload.activity_type
    row.title = payload.title
    row.description = payload.description
    row.duration_minutes = payload.duration_minutes
    row.updated_at = utcnow()
    db.commit()
    db.refresh(row)
    return row


def archive_template(db: Session, user_id: int, template_id: int) -> ActivityTemplate:
    """归档只打标记、不删行；已创建的活动保存的是自己的副本，不受影响。"""
    row = template_of(db, user_id, template_id)
    if row.archived_at is not None:
        raise PlanConflict("这条模板已经归档，无需重复归档。")
    row.archived_at = utcnow()
    row.updated_at = utcnow()
    db.commit()
    db.refresh(row)
    return row


def create_plan_from_template(
    db: Session, user_id: int, template_id: int, scheduled_at: str
) -> ActivityPlan:
    """把模板内容复制成一条普通活动安排，校验与写入复用 create_plans。

    任一校验失败（时间落在免打扰、时段外、重复时间、格式错误）都不会写入半条活动。
    """
    row = template_of(db, user_id, template_id)
    if row.archived_at is not None:
        raise PlanConflict("这条模板已经归档，不能用于创建活动。请选择未归档的模板，或新建一条。")
    on_date, _ = parse_local_datetime(scheduled_at, _offset_minutes())
    created = create_plans(
        db,
        user_id,
        on_date,
        [
            {
                "activity_type": row.activity_type,
                "title": row.title,
                "description": row.description,
                "scheduled_at": scheduled_at,
            }
        ],
        source="template",
    )
    return created[0]


# ── 当日安排 ────────────────────────────────────────────────────────────────

def plans_on(db: Session, user_id: int, on_date: date) -> list[ActivityPlan]:
    return list(
        db.scalars(
            select(ActivityPlan)
            .where(ActivityPlan.user_id == user_id, ActivityPlan.scheduled_on == on_date)
            .order_by(ActivityPlan.scheduled_minute)
        ).all()
    )


def plan_of(db: Session, user_id: int, plan_id: int) -> ActivityPlan:
    plan = db.scalar(
        select(ActivityPlan).where(
            ActivityPlan.id == plan_id, ActivityPlan.user_id == user_id
        )
    )
    if plan is None:
        # 他人的安排与不存在返回同一个 404，不暴露记录是否存在
        raise PlanNotFound("这条活动安排不存在")
    return plan


def occupied_minutes(plans: list[ActivityPlan], exclude_id: int | None = None) -> set[int]:
    return {p.scheduled_minute for p in plans if p.id != exclude_id}


def day_stats(plans: list[ActivityPlan]) -> dict[str, int]:
    stats = {"total": len(plans), "planned": 0, "completed": 0, "postponed": 0, "skipped": 0}
    for plan in plans:
        if plan.status in stats:
            stats[plan.status] += 1
    return stats


def plan_payload(plan: ActivityPlan) -> dict[str, object]:
    """单条安排的出参；can_* 由后端算好，前端不用重复实现状态机。"""
    return {
        "id": plan.id,
        "activity_type": plan.activity_type,
        "title": plan.title,
        "description": plan.description,
        "scheduled_at": to_iso(plan.scheduled_on, plan.scheduled_minute, _offset_minutes()),
        "scheduled_date": plan.scheduled_on,
        "status": plan.status,
        "source": plan.source,
        "postponed_from": (
            to_iso(plan.scheduled_on, plan.postponed_from_minute, _offset_minutes())
            if plan.postponed_from_minute is not None
            else None
        ),
        "postpone_count": plan.postpone_count,
        "skip_reason": plan.skip_reason,
        "can_complete": plan.status in ACTIONABLE,
        "can_postpone": plan.status in ACTIONABLE,
        "can_skip": plan.status in ACTIONABLE,
    }


# ── 校验 ────────────────────────────────────────────────────────────────────

def _check_minute(rules: DayRules, minute: int) -> str | None:
    if not rules.in_work_hours(minute):
        return f"{fmt_hhmm(minute)} 不在工作时段（{fmt_hhmm(rules.work_start)}—{fmt_hhmm(rules.work_end)}）内"
    if rules.is_quiet(minute):
        return (
            f"{fmt_hhmm(minute)} 落在免打扰时段"
            f"（{fmt_hhmm(rules.quiet[0])}—{fmt_hhmm(rules.quiet[1])}）内"
        )
    if not rules.in_activity_window(minute):
        allowed = "、".join(describe_window(w) for w in rules.windows()) or "无"
        return f"{fmt_hhmm(minute)} 不在可活动时段内（当前为 {allowed}）"
    return None


# ── 生成建议 ────────────────────────────────────────────────────────────────

def propose_for_day(
    db: Session,
    user_id: int,
    on_date: date,
    *,
    target: int | None = None,
    now: datetime | None = None,
) -> tuple[DayRules, list[ProposedItem], list[str]]:
    """按设置与当天已有安排算出建议；不写库。返回 (规则, 建议, 提示)。"""
    row = get_settings(db, user_id)
    rules = rules_of(row)
    existing = plans_on(db, user_id, on_date)
    wanted = target or row.daily_target
    notes: list[str] = []

    skipped_types = frozenset(
        plan.activity_type for plan in existing if plan.status == "skipped"
    )

    not_before: int | None = None
    current = now or now_local()
    if on_date == current.date():
        not_before = current.hour * 60 + current.minute
        if not_before >= rules.work_end:
            notes.append("今天的工作时段已经结束，建议适用于明天。")

    items = propose(
        rules,
        target=wanted,
        occupied=occupied_minutes(existing),
        not_before=not_before,
        exclude_types=skipped_types,
    )
    if len(items) < wanted:
        notes.append(
            f"按当前时段只排出 {len(items)} 条（目标 {wanted} 条），"
            "可以放宽可活动时段或减少次数。"
        )
    if not items:
        notes.append("今天的可用时段不足以安排活动，请调整可活动时段或免打扰设置。")
    return rules, items, notes


def suggestion_payload(
    on_date: date, items: list[ProposedItem], offset_minutes: int
) -> list[dict[str, object]]:
    return [
        {
            "activity_type": item.activity_type,
            "title": item.title,
            "description": item.description,
            "scheduled_at": to_iso(on_date, item.minute, offset_minutes),
            "window_label": item.window_label,
        }
        for item in items
    ]


# ── 保存安排（确认建议 / 手动补一条）─────────────────────────────────────────

def create_plans(
    db: Session,
    user_id: int,
    on_date: date,
    items: list[dict[str, object]],
    *,
    source: str = "agent",
) -> list[ActivityPlan]:
    """把一批待保存的安排写入；任一条不合法就整批拒绝，不做部分写入。"""
    row = get_settings(db, user_id)
    rules = rules_of(row)
    existing = plans_on(db, user_id, on_date)
    used = occupied_minutes(existing)
    offset = _offset_minutes()

    prepared: list[tuple[int, dict[str, object]]] = []
    errors: list[str] = []

    for index, raw in enumerate(items, start=1):
        raw_time = str(raw.get("scheduled_at", ""))
        try:
            item_date, minute = parse_local_datetime(raw_time, offset)
        except TimeFormatError as exc:
            errors.append(f"第 {index} 条：{exc}")
            continue

        if item_date != on_date:
            errors.append(f"第 {index} 条：时间 {raw_time} 不属于 {on_date.isoformat()}")
            continue

        problem = _check_minute(rules, minute)
        if problem:
            errors.append(f"第 {index} 条：{problem}")
            continue

        if minute in used:
            errors.append(f"第 {index} 条：{fmt_hhmm(minute)} 已经有其他安排了")
            continue

        activity_type = str(raw.get("activity_type", ""))
        if activity_type not in ACTIVITY_TYPES:
            errors.append(f"第 {index} 条：活动类型 {activity_type!r} 不受支持")
            continue

        used.add(minute)
        prepared.append(
            (
                minute,
                {
                    "activity_type": activity_type,
                    "title": str(raw.get("title") or "活动一下")[:40],
                    "description": str(raw.get("description") or "")[:200],
                },
            )
        )

    if errors:
        raise PlanConflict("这批安排没有保存：" + "；".join(errors), errors)
    if not prepared:
        raise PlanConflict("没有可以保存的安排")

    created: list[ActivityPlan] = []
    for minute, data in sorted(prepared, key=lambda pair: pair[0]):
        plan = ActivityPlan(
            user_id=user_id,
            scheduled_on=on_date,
            scheduled_minute=minute,
            activity_type=str(data["activity_type"]),
            title=str(data["title"]),
            description=str(data["description"]),
            status="planned",
            source=source,
        )
        db.add(plan)
        created.append(plan)

    db.commit()
    for plan in created:
        db.refresh(plan)
    return created


def generate_day(
    db: Session,
    user_id: int,
    on_date: date,
    *,
    target: int | None = None,
) -> tuple[list[ActivityPlan], int, list[str]]:
    """按规则生成当天安排。已有安排时不重复生成，避免覆盖用户操作。"""
    existing = plans_on(db, user_id, on_date)
    if existing:
        return existing, 0, [f"当天已有 {len(existing)} 条安排，未重复生成。"]

    _, items, notes = propose_for_day(db, user_id, on_date, target=target)
    if not items:
        raise PlanConflict("今天没有可用时段，无法生成安排。请调整可活动时段或免打扰设置。")

    created = create_plans(
        db,
        user_id,
        on_date,
        [
            {
                "activity_type": item.activity_type,
                "title": item.title,
                "description": item.description,
                "scheduled_at": to_iso(on_date, item.minute, _offset_minutes()),
            }
            for item in items
        ],
        source="rule",
    )
    return created, len(created), notes


# ── 三个操作 ────────────────────────────────────────────────────────────────

def complete(db: Session, user_id: int, plan_id: int) -> ActivityPlan:
    plan = plan_of(db, user_id, plan_id)
    if plan.status in TERMINAL:
        raise PlanConflict(
            f"这条活动已经是「{POSITION_LABEL[plan.status]}」状态，不能再次标记完成。"
        )

    plan.status = "completed"
    plan.completed_at = utcnow()
    _record_event(db, user_id, plan.id, "complete")
    db.commit()
    db.refresh(plan)
    return plan


def postpone(db: Session, user_id: int, plan_id: int) -> tuple[ActivityPlan, str | None]:
    """推迟到当天下一个可用时段；当天排不下时按偏好给出明确结论。"""
    plan = plan_of(db, user_id, plan_id)
    if plan.status in TERMINAL:
        raise PlanConflict(
            f"这条活动已经是「{POSITION_LABEL[plan.status]}」状态，不能推迟。"
        )

    row = get_settings(db, user_id)
    rules = rules_of(row)
    siblings = plans_on(db, user_id, plan.scheduled_on)

    slot = next_available(
        rules,
        occupied_minutes(siblings, exclude_id=plan.id),
        after=plan.scheduled_minute,
    )
    original = plan.postponed_from_minute
    if slot is None:
        if row.postpone_policy == "next_day":
            return _move_to_next_day(db, user_id, plan, rules)
        raise PlanConflict(
            "当天剩余的可用时段已经排满，无法继续推迟。"
            "可以改成「今天不方便」，或者调整可活动时段后再试。"
        )

    if original is None:
        plan.postponed_from_minute = plan.scheduled_minute
    plan.scheduled_minute = slot
    plan.postpone_count += 1
    plan.status = "postponed"
    _record_event(db, user_id, plan.id, "postpone")
    db.commit()
    db.refresh(plan)
    return plan, None


def _move_to_next_day(
    db: Session, user_id: int, plan: ActivityPlan, rules: DayRules
) -> tuple[ActivityPlan, str]:
    """偏好为「顺延到次日」且当天排满时，把活动挪到第二天的第一个空位。"""
    tomorrow = plan.scheduled_on + timedelta(days=1)
    siblings = plans_on(db, user_id, tomorrow)
    slot = next_available(rules, occupied_minutes(siblings), after=-1)
    if slot is None:
        raise PlanConflict("明天也没有可用时段，请调整可活动时段后再试。")

    if plan.postponed_from_minute is None:
        plan.postponed_from_minute = plan.scheduled_minute
    plan.status = "postponed"
    plan.postpone_count += 1
    plan.skip_reason = "当天已排满，已顺延至次日"
    _record_event(db, user_id, plan.id, "postpone")

    # 顺延出来的这一条只是同一活动的另一种时间表示。标成 rollover，
    # 日报统计次日计划数时排除它，避免「一次推迟 = 两天各一条计划」。
    moved = ActivityPlan(
        user_id=user_id,
        scheduled_on=tomorrow,
        scheduled_minute=slot,
        activity_type=plan.activity_type,
        title=plan.title,
        description=plan.description,
        status="planned",
        source=ROLLOVER_SOURCE,
    )
    db.add(moved)
    db.commit()
    db.refresh(plan)
    return plan, f"当天没有空位，已顺延到 {tomorrow.isoformat()} {fmt_hhmm(slot)}。"


def skip(
    db: Session, user_id: int, plan_id: int, reason: str | None = None
) -> ActivityPlan:
    plan = plan_of(db, user_id, plan_id)
    if plan.status in TERMINAL:
        raise PlanConflict(
            f"这条活动已经是「{POSITION_LABEL[plan.status]}」状态，不能重复跳过。"
        )

    plan.status = "skipped"
    plan.skip_reason = (reason or "今天不方便")[:100]
    _record_event(db, user_id, plan.id, "skip")
    db.commit()
    db.refresh(plan)
    return plan


# ── 周统计 ──────────────────────────────────────────────────────────────────

def week_range(anchor: date) -> tuple[date, date]:
    start = anchor - timedelta(days=anchor.weekday())
    return start, start + timedelta(days=6)


def week_stats(db: Session, user_id: int, anchor: date) -> dict[str, object]:
    start, end = week_range(anchor)
    rows = list(
        db.scalars(
            select(ActivityPlan).where(
                ActivityPlan.user_id == user_id,
                ActivityPlan.scheduled_on >= start,
                ActivityPlan.scheduled_on <= end,
            )
        ).all()
    )

    days: list[dict[str, object]] = []
    cursor = start
    totals = {"total": 0, "completed": 0, "postponed": 0, "skipped": 0}
    while cursor <= end:
        todays = [plan for plan in rows if plan.scheduled_on == cursor]
        stat = {
            "date": cursor,
            "total": len(todays),
            "completed": sum(1 for p in todays if p.status == "completed"),
            "postponed": sum(p.postpone_count for p in todays),
            "skipped": sum(1 for p in todays if p.status == "skipped"),
        }
        days.append(stat)
        for key in totals:
            totals[key] += int(stat[key])
        cursor += timedelta(days=1)

    pending = totals["total"] - totals["completed"] - totals["skipped"]
    return {
        "week_start": start,
        "week_end": end,
        "total": totals["total"],
        "completed": totals["completed"],
        "postponed": totals["postponed"],
        "skipped": totals["skipped"],
        "pending": max(0, pending),
        "days": days,
    }


# ── 提醒 ────────────────────────────────────────────────────────────────────

def reminder(db: Session, user_id: int, on_date: date, now: datetime | None = None) -> tuple[bool, str]:
    """页面内的「待处理」提醒：只读设置与安排，不推送、不写库。"""
    row = get_settings(db, user_id)
    if not row.reminders_enabled:
        return False, ""

    current = now or now_local()
    if on_date != current.date():
        return False, ""

    rules = rules_of(row)
    minute = current.hour * 60 + current.minute
    if not row.remind_during_work and rules.in_work_hours(minute):
        # 用户选择「工作时段内不提醒」
        return False, ""
    if rules.is_quiet(minute):
        return False, ""

    pending = [
        plan
        for plan in plans_on(db, user_id, on_date)
        if plan.status in ACTIONABLE and plan.scheduled_minute <= minute + 10
    ]
    if not pending:
        return False, ""

    earliest = min(pending, key=lambda plan: plan.scheduled_minute)
    if earliest.scheduled_minute < minute:
        return True, f"{fmt_hhmm(earliest.scheduled_minute)} 的「{earliest.title}」还没处理，方便的话现在活动一下。"
    return True, f"{fmt_hhmm(earliest.scheduled_minute)} 的「{earliest.title}」快到了。"
