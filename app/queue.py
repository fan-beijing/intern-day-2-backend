"""Redis 队列连接与投递封装。

API 和 Worker 共用这一份配置，但跑在不同进程：API 只投递任务，Worker 才执行。
Redis 不可用时投递会抛错，由路由层转成明确的 503，不能假装入队成功。
"""

from __future__ import annotations

import logging

from arq import create_pool
from arq.connections import RedisSettings, job_key_prefix, result_key_prefix
from arq.jobs import Job, JobStatus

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

    ARQ 的 enqueue_job 只要发现同名的 job 键或 result 键存在就返回 None。
    任务结果默认保留 keep_result 秒，上一次任务（例如模型失败）结束后结果还在，
    这时用同一个 job_id 补跑会被旧结果键挡住。因此入队被拒时先看任务状态：
    仍在排队或执行中就如实返回「已在队列」；已经结束（complete / not_found）
    则清掉旧的任务键与结果键再重新入队，保证失败后能补跑。
    数据库唯一约束仍然是业务层幂等的最终保障，任务结果过期后也不依赖它。
    """
    redis = await create_pool(redis_settings())
    try:
        job_id = stable_job_id(user_id, report_date)
        job = await redis.enqueue_job(
            SUMMARY_TASK,
            user_id,
            report_date,
            _job_id=job_id,
        )
        if job is not None:
            return job, True

        status = await Job(job_id, redis).status()
        if status in (JobStatus.complete, JobStatus.not_found):
            await redis.delete(job_key_prefix + job_id, result_key_prefix + job_id)
            job = await redis.enqueue_job(
                SUMMARY_TASK,
                user_id,
                report_date,
                _job_id=job_id,
            )
            return job, job is not None
        return None, False
    finally:
        await redis.aclose()
