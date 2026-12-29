"""久坐活动助手：设置、当日安排、三个操作、周统计。

设计要点：

- 所有接口强制带登录身份，查询条件一律包含 user_id；操作他人的安排返回 404，
  与「不存在」不可区分。
- 业务规则全部收敛在 app.activity_service，路由只做参数解析和异常到 HTTP 的映射，
  因此 Agent 工具与页面按钮走的是同一套校验，不会出现「对话里能排、页面上不能排」。
- 业务校验失败返回 409 并附带可读原因（免打扰、时段外、状态已终态），
  参数格式错误返回 422；两者区分开，前端才能决定是提示用户改参数还是刷新状态。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from typing import Iterator

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app import activity_service as svc
from app.activity_time import TimeFormatError
from app.config import settings as app_settings
from app.db import get_db
from app.deps import get_current_user
from app.models import ActivityPlan, ActivitySettings, User
from app.schemas_activity import (
    ActivitySettingsIn,
    ActivitySettingsOut,
    DayOut,
    DayStats,
    FromTemplateIn,
    GenerateRequest,
    GenerateResponse,
    MessageOut,
    PlanCreateRequest,
    PlanCreateResponse,
    PlanOut,
    PostponeOut,
    SkipRequest,
    SuggestionOut,
    TemplateIn,
    TemplateOut,
    WeekOut,
    WindowOut,
)

router = APIRouter(prefix="/activity", tags=["activity"])


@contextmanager
def _translate_errors() -> Iterator[None]:
    """把业务层异常翻译成 HTTP 状态码，避免每个路由重复 try/except。"""
    try:
        yield
    except (svc.PlanNotFound, svc.TemplateNotFound) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except svc.PlanConflict as exc:
        # 409：请求本身合法，但与当前状态或规则冲突，用户改一下就能成功
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=exc.message
        ) from exc
    except TimeFormatError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


def _parse_day(value: str | None, field: str = "date") -> date:
    """手动解析日期，给出中文错误信息（Pydantic 默认提示对使用者不够直观）。"""
    if value is None or value == "":
        return date.today()
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{field} 参数应为 YYYY-MM-DD，例如 2026-12-01，收到 {value!r}",
        ) from exc


def _settings_out(row: ActivitySettings) -> ActivitySettingsOut:
    payload = {
        "work_start": row.work_start,
        "work_end": row.work_end,
        "morning_start": row.morning_start,
        "morning_end": row.morning_end,
        "afternoon_start": row.afternoon_start,
        "afternoon_end": row.afternoon_end,
        "quiet_enabled": row.quiet_enabled,
        "quiet_start": row.quiet_start,
        "quiet_end": row.quiet_end,
        "daily_target": row.daily_target,
        "reminders_enabled": row.reminders_enabled,
        "remind_during_work": row.remind_during_work,
        "postpone_policy": row.postpone_policy,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    windows = [WindowOut(**item) for item in svc.windows_payload(row)]
    return ActivitySettingsOut(**payload, windows=windows)


def _plan_out(plan: ActivityPlan) -> PlanOut:
    return PlanOut(**svc.plan_payload(plan))


# ── 设置 ────────────────────────────────────────────────────────────────────


@router.get(
    "/settings",
    response_model=ActivitySettingsOut,
    summary="读取本人的活动设置",
)
def read_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ActivitySettingsOut:
    """首次访问时按默认值建一行，前端不需要先调初始化接口。"""
    return _settings_out(svc.get_settings(db, current_user.id))


@router.put(
    "/settings",
    response_model=ActivitySettingsOut,
    summary="保存活动设置",
)
def update_settings(
    payload: ActivitySettingsIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ActivitySettingsOut:
    """Pydantic 已校验格式与区间关系（工作时段包含可活动时段、上下午不重叠）。"""
    with _translate_errors():
        row = svc.save_settings(db, current_user.id, payload)
    return _settings_out(row)


# ── 当日安排 ────────────────────────────────────────────────────────────────


@router.get("/day", response_model=DayOut, summary="获取当天活动安排")
def read_day(
    date_: str | None = Query(default=None, alias="date", description="YYYY-MM-DD，默认今天"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DayOut:
    on_date = _parse_day(date_)
    row = svc.get_settings(db, current_user.id)
    plans = svc.plans_on(db, current_user.id, on_date)
    due, text = svc.reminder(db, current_user.id, on_date)

    return DayOut(
        date=on_date,
        settings=_settings_out(row),
        plans=[_plan_out(plan) for plan in plans],
        stats=DayStats(**svc.day_stats(plans)),
        reminder_due=due,
        reminder_text=text,
    )


@router.post(
    "/day/generate",
    response_model=GenerateResponse,
    summary="按设置生成当天安排",
)
def generate_day(
    payload: GenerateRequest | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GenerateResponse:
    """已有安排时不重复生成，避免覆盖用户已经做过的操作。"""
    body = payload or GenerateRequest()
    on_date = body.date or date.today()
    with _translate_errors():
        created, count, notes = svc.generate_day(db, current_user.id, on_date, target=body.target)
    return GenerateResponse(created=count, plans=[_plan_out(p) for p in created], notes=notes)


@router.get("/suggestion", response_model=SuggestionOut, summary="获取安排建议（不落库）")
def read_suggestion(
    date_: str | None = Query(default=None, alias="date", description="YYYY-MM-DD，默认今天"),
    target: int | None = Query(default=None, ge=1, le=12, description="希望安排几次"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SuggestionOut:
    """只算不改库；页面上用户确认后才 POST /activity/plans 保存。"""
    on_date = _parse_day(date_)
    with _translate_errors():
        row = svc.get_settings(db, current_user.id)
        _, items, notes = svc.propose_for_day(db, current_user.id, on_date, target=target)
    return SuggestionOut(
        date=on_date,
        target=target or row.daily_target,
        items=svc.suggestion_payload(on_date, items, app_settings.utc_offset_minutes),
        notes=notes,
    )


@router.post(
    "/plans",
    response_model=PlanCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="保存一批安排（确认建议或手动补一条）",
)
def create_plans(
    payload: PlanCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PlanCreateResponse:
    """任一条不合法整批拒绝，不做部分写入——避免用户看到「一半成功」的状态。"""
    on_date = payload.date or date.today()
    with _translate_errors():
        created = svc.create_plans(
            db,
            current_user.id,
            on_date,
            [item.model_dump() for item in payload.items],
            source=payload.source,
        )
    return PlanCreateResponse(created=len(created), plans=[_plan_out(p) for p in created])


# ── 自定义活动模板 ──────────────────────────────────────────────────────────


@router.get(
    "/templates",
    response_model=list[TemplateOut],
    summary="我的活动模板（未归档）",
)
def read_templates(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[TemplateOut]:
    """只返回当前用户的未归档模板，owner 来自登录身份。"""
    rows = svc.list_templates(db, current_user.id)
    return [TemplateOut(**svc.template_payload(row)) for row in rows]


@router.post(
    "/templates",
    response_model=TemplateOut,
    status_code=status.HTTP_201_CREATED,
    summary="新增活动模板",
)
def create_template(
    payload: TemplateIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TemplateOut:
    row = svc.create_template(db, current_user.id, payload)
    return TemplateOut(**svc.template_payload(row))


@router.put(
    "/templates/{template_id}",
    response_model=TemplateOut,
    summary="编辑活动模板",
)
def update_template(
    template_id: int,
    payload: TemplateIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TemplateOut:
    with _translate_errors():
        row = svc.update_template(db, current_user.id, template_id, payload)
    return TemplateOut(**svc.template_payload(row))


@router.post(
    "/templates/{template_id}/archive",
    response_model=TemplateOut,
    summary="归档活动模板",
)
def archive_template(
    template_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TemplateOut:
    """归档后默认列表不再提供该模板，已创建的活动与历史统计保持不变。"""
    with _translate_errors():
        row = svc.archive_template(db, current_user.id, template_id)
    return TemplateOut(**svc.template_payload(row))


@router.post(
    "/plans/from-template",
    response_model=PlanOut,
    status_code=status.HTTP_201_CREATED,
    summary="从模板创建一条活动安排",
)
def create_plan_from_template(
    payload: FromTemplateIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PlanOut:
    """模板内容复制成普通活动记录，之后照常走完成 / 推迟 / 跳过流程。"""
    with _translate_errors():
        plan = svc.create_plan_from_template(
            db, current_user.id, payload.template_id, payload.scheduled_at
        )
    return _plan_out(plan)


# ── 三个操作 ────────────────────────────────────────────────────────────────


@router.post("/plans/{plan_id}/complete", response_model=PlanOut, summary="标记活动完成")
def complete_plan(
    plan_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PlanOut:
    with _translate_errors():
        plan = svc.complete(db, current_user.id, plan_id)
    return _plan_out(plan)


@router.post("/plans/{plan_id}/postpone", response_model=PostponeOut, summary="推迟活动")
def postpone_plan(
    plan_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PostponeOut:
    """当天排满时：偏好为 next_slot 返回 409 并提示改用「今天不方便」；
    偏好为 next_day 则顺延到次日并在 note 里说明。"""
    with _translate_errors():
        plan, note = svc.postpone(db, current_user.id, plan_id)
    return PostponeOut(plan=_plan_out(plan), note=note)


@router.post("/plans/{plan_id}/skip", response_model=PlanOut, summary="今天不方便，跳过")
def skip_plan(
    plan_id: int,
    payload: SkipRequest | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PlanOut:
    with _translate_errors():
        plan = svc.skip(db, current_user.id, plan_id, (payload or SkipRequest()).reason)
    return _plan_out(plan)


# ── 周统计 ──────────────────────────────────────────────────────────────────


@router.get("/week", response_model=WeekOut, summary="本周完成情况")
def read_week(
    date_: str | None = Query(default=None, alias="date", description="周内任意一天，默认今天"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> WeekOut:
    anchor = _parse_day(date_)
    return WeekOut(**svc.week_stats(db, current_user.id, anchor))


@router.post(
    "/reminder/ack",
    response_model=MessageOut,
    summary="关闭页面内提醒（仅本次访问）",
)
def acknowledge_reminder(
    current_user: User = Depends(get_current_user),
) -> MessageOut:
    """第一版不接入真实推送；页面关闭提醒只是本地状态，这里保留一个可观测的确认入口。"""
    return MessageOut(detail=f"已关闭 {current_user.username} 本次会话的页面提醒。")
