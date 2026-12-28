"""每日活动总结接口：查询结果 + 受登录保护的手动触发。

日报本身由后台 Worker 生成，页面只读取保存好的结果。手动触发用于补跑和测试，
入队后立即返回，不等模型；这里只操作当前登录用户，不能查别人的日报。
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, status
from redis.exceptions import RedisError
from sqlalchemy import select

from app.daily_report import local_today, report_payload
from app.db import SessionLocal, get_db
from app.deps import AuthContext, get_auth_context
from app.queue import enqueue_report, stable_job_id
from app.schemas_summary import (
    DailyQueryOut,
    DailyReportOut,
    DailyStatsOut,
    TriggerOut,
    TriggerRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/summary", tags=["summary"])


def _default_report_date() -> date:
    """默认展示最近一个已结束的自然日（上海时间昨天）。"""
    return local_today() - timedelta(days=1)


@router.get("/daily", response_model=DailyQueryOut, summary="查询某一天的每日总结")
def get_daily_summary(
    date_: date | None = Query(default=None, alias="date"),
    db=Depends(get_db),
    context: AuthContext = Depends(get_auth_context),
) -> DailyQueryOut:
    from app.models import DailyReport

    target = date_ or _default_report_date()
    row = db.scalar(
        select(DailyReport).where(
            DailyReport.user_id == context.user.id,
            DailyReport.report_date == target,
        )
    )
    if row is None:
        return DailyQueryOut(
            date=target,
            state="missing",
            hint="这一天的总结尚未生成。可稍后刷新，或点「生成总结」补跑。",
        )

    payload = report_payload(row)
    # stats_json 可能为空（占位后进程中断），此时不能把它当成成功日报展示
    state = "ready" if row.status == "success" and payload.get("stats") else "stale"
    return DailyQueryOut(
        date=target,
        report=DailyReportOut(
            id=int(payload["id"]),
            user_id=int(payload["user_id"]),
            report_date=target,
            status=payload["status"],
            stats=DailyStatsOut(**(payload.get("stats") or {})),
            review=str(payload.get("review") or ""),
            advice=str(payload.get("advice") or ""),
            sedentary_note=str(payload.get("sedentary_note") or ""),
            error_message=payload.get("error_message"),
            generated_at=payload.get("generated_at"),
        ),
        state=state,
        hint=(
            "总结已生成。"
            if state == "ready"
            else "总结还在生成或上次未成功，稍后刷新即可。"
        ),
    )


@router.post("/daily/trigger", response_model=TriggerOut, summary="补跑指定日期的每日总结")
async def trigger_daily_summary(
    payload: TriggerRequest | None = None,
    context: AuthContext = Depends(get_auth_context),
) -> TriggerOut:
    """入队后立即返回。Redis 不可用或入队失败返回明确错误，不假装成功。"""
    from app.models import DailyReport

    target = (payload.date if payload else None) or _default_report_date()
    if target > local_today():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="不能生成未来日期的总结。",
        )

    # 已有成功日报时直接说明，不做强制重新生成
    with SessionLocal() as db:
        existing = db.scalar(
            select(DailyReport).where(
                DailyReport.user_id == context.user.id,
                DailyReport.report_date == target,
            )
        )
        if existing is not None and existing.status == "success":
            return TriggerOut(
                date=target,
                job_id=stable_job_id(context.user.id, target.isoformat()),
                state="already_reported",
                hint="这一天的总结已生成，可直接查看。",
            )

    job_id = stable_job_id(context.user.id, target.isoformat())
    try:
        job, is_new = await enqueue_report(context.user.id, target.isoformat())
    except RedisError as exc:
        logger.warning("日报入队失败 user=%s date=%s err=%s", context.user.id, target, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="任务队列暂时不可用，日报没有入队。请稍后重试。",
        ) from exc
    except Exception as exc:  # noqa: BLE001  连接层异常类型较多，统一转成明确错误
        logger.warning("日报入队异常 user=%s date=%s err=%s", context.user.id, target, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="任务队列暂时不可用，日报没有入队。请稍后重试。",
        ) from exc

    return TriggerOut(
        date=target,
        job_id=job_id,
        state="queued" if is_new else "already_queued",
        hint=("任务已入队，请稍后刷新查看。" if is_new else "这一天已有任务在队列中。"),
    )
