"""ARQ Worker：定时调度 + 按用户生成每日活动总结。

启动命令（与 API 不同进程）：

    uv run python -m app.worker

cron 默认每天 00:05（Asia/Shanghai）生成「前一天」的日报。Worker 的 timezone
显式写死东八区，不依赖容器或宿主机的默认时区。

两个职责：

1. schedule_daily_reports：cron 触发后算出目标日期，给活跃用户逐个投递任务。
2. generate_daily_report：接收 (user_id, report_date)，读库统计、调用 Agent、
   校验后保存。任务参数只有用户 id 和日期，不含密钥或 Token。

一个用户失败不影响其他人：投递是逐用户的，任务函数各自捕获失败。
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone

from arq import Retry, Worker, cron, create_pool
from arq.connections import RedisSettings

from app.agent_config import AgentSettings
from app.queue import SCHEDULE_TASK, SUMMARY_TASK, redis_settings, stable_job_id
from app.summary_agent import generate_summary

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

# 东八区固定偏移的 tzinfo；cron 的比较都在这里进行，不用系统本地时间
SHANGHAI_TZ = timezone(timedelta(hours=8))

MAX_TRIES = 3
JOB_TIMEOUT_SECONDS = 180
# generating 状态超过这个时间就视为陈旧：Worker 被强杀后没有机会写 failed，
# 占位行会一直停在 generating。允许后续任务接管，避免日报永久卡住。
STALE_GENERATING_SECONDS = JOB_TIMEOUT_SECONDS * 2 + 60


def _is_stale(report) -> bool:
    from datetime import datetime

    from app.models import utcnow

    updated = report.updated_at or report.created_at
    if updated is None:
        return True
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - updated).total_seconds()
    return age > STALE_GENERATING_SECONDS


def target_date_for_schedule(now: datetime | None = None) -> date:
    """cron 在 00:05 跑，目标是「前一天」这个自然日。"""
    moment = now or datetime.now(SHANGHAI_TZ)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=SHANGHAI_TZ)
    else:
        moment = moment.astimezone(SHANGHAI_TZ)
    return (moment.date() - timedelta(days=1))


async def startup(ctx: dict) -> None:
    ctx["redis"] = await create_pool(redis_settings())
    logger.info(
        "Worker 已连接 Redis host=%s db=%s",
        os.getenv("REDIS_HOST", "localhost"),
        os.getenv("REDIS_DATABASE", "0"),
    )


async def shutdown(ctx: dict) -> None:
    redis = ctx.get("redis")
    if redis is not None:
        await redis.aclose()
    logger.info("Worker 已退出")


async def ping(ctx: dict) -> str:
    """测试任务：证明 Worker 能从队列取活并回写结果。"""
    return "pong"


async def schedule_daily_reports(ctx: dict) -> dict[str, object]:
    """cron 调度：确定目标日期，为需要生成日报的用户投递任务。"""
    from app.db import SessionLocal
    from app.daily_report import users_with_activity

    report_date = target_date_for_schedule()
    date_iso = report_date.isoformat()

    with SessionLocal() as db:
        user_ids = users_with_activity(db, report_date)

    redis = ctx["redis"]
    queued = 0
    for user_id in user_ids:
        job = await redis.enqueue_job(
            SUMMARY_TASK,
            user_id,
            date_iso,
            _job_id=stable_job_id(user_id, date_iso),
        )
        if job is not None:
            queued += 1

    logger.info(
        "cron 调度完成 task=%s date=%s users=%d queued=%d",
        SCHEDULE_TASK,
        date_iso,
        len(user_ids),
        queued,
    )
    return {"date": date_iso, "users": len(user_ids), "queued": queued}


async def generate_daily_report(
    ctx: dict, user_id: int, report_date_iso: str
) -> dict[str, object]:
    """单个用户的日报任务。

    流程：占位 → 查库统计（短事务）→ 调用 Agent（不持有写锁）→ 校验 → 写回。
    已有成功日报直接复用；参数错误属于永久错误，不重试。
    """
    from sqlalchemy.exc import SQLAlchemyError

    from app.db import SessionLocal
    from app.daily_report import (
        collect_stats,
        create_or_reuse_report,
        report_payload,
        save_report_failure,
        save_report_success,
    )

    try:
        report_date = date.fromisoformat(report_date_iso)
    except (TypeError, ValueError) as exc:
        # 永久错误：日期格式不对就别重试了，日志里写清用户和日期
        logger.error("日报任务参数错误 user=%s date=%r err=%s", user_id, report_date_iso, exc)
        return {"status": "invalid_date", "user_id": user_id, "date": report_date_iso}

    settings = AgentSettings()
    if not settings.enabled:
        reason = "未配置 MODEL_API_KEY，无法生成日报"
        logger.error("日报任务配置缺失 user=%s date=%s reason=%s", user_id, report_date, reason)
        with SessionLocal() as db:
            report, _ = create_or_reuse_report(db, user_id, report_date)
            if report.status != "success":
                save_report_failure(db, report, reason)
        return {"status": "config_error", "user_id": user_id, "date": report_date_iso}

    with SessionLocal() as db:
        report, created = create_or_reuse_report(db, user_id, report_date)

        if report.status == "success":
            logger.info("日报已存在，复用 user=%s date=%s", user_id, report_date)
            return {"status": "reused", "user_id": user_id, "date": report_date_iso}

        if report.status == "generating" and not created:
            # 同一 job 的重试也会走到这里。用任务尝试次数区分：
            # 第一次尝试说明另一个任务正在处理，跳过；重试则说明是上一轮自己失败了，
            # 必须继续处理，否则会永远卡在 generating。
            attempt = int(ctx.get("job_try", 1))
            if attempt <= 1 and not _is_stale(report):
                logger.info("日报正在生成，跳过 user=%s date=%s", user_id, report_date)
                return {"status": "in_progress", "user_id": user_id, "date": report_date_iso}
            logger.info(
                "日报继续处理 user=%s date=%s try=%d stale=%s",
                user_id,
                report_date,
                attempt,
                _is_stale(report),
            )

        stats = collect_stats(db, user_id, report_date)

    try:
        review, advice = await generate_summary(settings, stats)
    except Exception as exc:  # noqa: BLE001  重试策略需要捕获所有模型/网络异常
        attempt = int(ctx.get("job_try", 1))
        # 只给可排查的简短原因，不把堆栈或提示词写进数据库
        reason = f"{type(exc).__name__}: {str(exc)[:200]}"
        logger.warning(
            "日报生成失败 user=%s date=%s try=%d/%d reason=%s",
            user_id,
            report_date,
            attempt,
            MAX_TRIES,
            reason,
        )
        if attempt >= MAX_TRIES:
            with SessionLocal() as db:
                current = db.merge(report)
                save_report_failure(db, current, reason)
            logger.error("日报最终失败 user=%s date=%s reason=%s", user_id, report_date, reason)
            # 永久失败：已经写好 failed 状态，不再抛 Retry，避免无意义重试
            return {"status": "failed", "user_id": user_id, "date": report_date_iso}

        # ARQ 0.26 只对 Retry 异常重试，普通异常会直接判失败。
        # 短等待后重试几次；每次等待时间不同，避免对模型服务形成尖峰。
        raise Retry(defer=2**attempt)

    try:
        with SessionLocal() as db:
            current = db.merge(report)
            saved = save_report_success(db, current, stats, review, advice)
            payload = report_payload(saved)
    except SQLAlchemyError as exc:
        logger.error("日报保存失败 user=%s date=%s err=%s", user_id, report_date, exc)
        raise

    logger.info(
        "日报保存成功 user=%s date=%s planned=%s completed=%s",
        user_id,
        report_date,
        payload["stats"].get("planned"),
        payload["stats"].get("completed"),
    )
    return {"status": "saved", "user_id": user_id, "date": report_date_iso}


def _cron_expression() -> tuple[int, int]:
    """从配置读调度时间。默认 00:05，演示时可临时改成分钟级。"""
    return int(os.getenv("SUMMARY_CRON_HOUR", "0")), int(os.getenv("SUMMARY_CRON_MINUTE", "5"))


hour, minute = _cron_expression()
# hour=-1 表示演示模式：hour 与 minute 都不指定，ARQ 就按每分钟触发。
# 默认是 hour=0, minute=5，即每天 00:05。
cron_kwargs = {"name": "daily-summary-cron", "unique": True, "max_tries": 1}
if hour == -1:
    cron_kwargs["second"] = 0
else:
    cron_kwargs.update(hour=hour, minute=minute)

WorkerSettings = Worker(
    functions=[ping, schedule_daily_reports, generate_daily_report],
    cron_jobs=[cron(schedule_daily_reports, **cron_kwargs)],
    redis_settings=RedisSettings(
        host=os.getenv("REDIS_HOST", "localhost"),
        port=int(os.getenv("REDIS_PORT", "6379")),
        password=os.getenv("REDIS_PASSWORD", "") or None,
        database=int(os.getenv("REDIS_DATABASE", "0")),
    ),
    on_startup=startup,
    on_shutdown=shutdown,
    timezone=SHANGHAI_TZ,
    max_tries=MAX_TRIES,
    job_timeout=JOB_TIMEOUT_SECONDS,
    keep_result=3600,
)


if __name__ == "__main__":
    WorkerSettings.run()
