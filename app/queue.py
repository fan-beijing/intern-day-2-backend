"""Redis 队列连接与投递封装。

API 和 Worker 共用这一份配置，但跑在不同进程：API 只投递任务，Worker 才执行。
Redis 不可用时投递会抛错，由路由层转成明确的 503，不能假装入队成功。
"""

from __future__ import annotations

import logging

from arq import create_pool
from arq.connections import RedisSettings
from arq.jobs import Job

from app.config import settings

logger = logging.getLogger(__name__)

SUMMARY_TASK = "generate_daily_report"
SCHEDULE_TASK = "schedule_daily_reports"


def redis_settings() -> RedisSettings:
    return RedisSettings(
        host=settings.redis_host,
        port=settings.redis_port,
        password=settings.redis_password,
        database=settings.redis_database,
    )


def stable_job_id(user_id: int, report_date: str) -> str:
    """稳定任务标识：同一用户同一天最多一条排队任务，减少重复入队。"""
    return f"daily-report:{user_id}:{report_date}"


async def enqueue_report(user_id: int, report_date: str) -> tuple[Job | None, bool]:
    """投递一份日报任务。返回 (job, 是否为新入队)。

    ARQ 对已存在的 job_id 返回 None；数据库唯一约束仍然保留，因为任务结果会过期，
    job_id 不能代替业务层的幂等。
    """
    redis = await create_pool(redis_settings())
    try:
        job = await redis.enqueue_job(
            SUMMARY_TASK,
            user_id,
            report_date,
            _job_id=stable_job_id(user_id, report_date),
        )
        return job, job is not None
    finally:
        await redis.aclose()
