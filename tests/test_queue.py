"""队列投递测试：失败任务在结果保留期内也要能重新入队。

ARQ 的 enqueue_job 在 job 键或 result 键存在时返回 None。任务结果默认保留
keep_result 秒，若上一次生成失败后马上补跑，同 job_id 会被旧结果键挡住。
这里用假 Redis 验证 enqueue_report 的分支，不依赖真实 Redis。
"""

from __future__ import annotations

import asyncio

from arq.connections import job_key_prefix, result_key_prefix
from arq.jobs import JobStatus

from app import queue as queue_module
from app.queue import enqueue_report, stable_job_id


class FakeRedis:
    def __init__(self, status: JobStatus | None):
        self.status = status
        self.deleted: list[str] = []
        self.enqueued: list[tuple[str, tuple, str]] = []
        self.closed = False

    async def enqueue_job(self, function, *args, _job_id=None):
        # 模拟 ARQ：旧任务/旧结果还在时返回 None；清掉后才允许入队
        if self.status is not None and not self.deleted:
            return None
        self.enqueued.append((function, args, _job_id))
        return object()

    async def delete(self, *keys):
        self.deleted.extend(keys)
        return len(keys)

    async def aclose(self):
        self.closed = True


class FakeJob:
    def __init__(self, job_id, redis):
        self._status = redis.status

    async def status(self):
        return self._status


def _patch(monkeypatch, redis: FakeRedis):
    async def fake_pool(_settings):
        return redis

    monkeypatch.setattr(queue_module, "create_pool", fake_pool)
    monkeypatch.setattr(queue_module, "Job", FakeJob)


def test_retry_after_failed_job_clears_stale_result(monkeypatch):
    """上一次任务已结束（complete）但结果仍在保留期：清掉旧键后重新入队。"""
    redis = FakeRedis(JobStatus.complete)
    _patch(monkeypatch, redis)

    job, is_new = asyncio.run(enqueue_report(1, "2026-11-30"))

    job_id = stable_job_id(1, "2026-11-30")
    assert job is not None and is_new is True
    assert redis.deleted == [job_key_prefix + job_id, result_key_prefix + job_id]
    assert len(redis.enqueued) == 1
    assert redis.enqueued[0][2] == job_id
    assert redis.closed is True


def test_does_not_clear_job_still_in_queue(monkeypatch):
    """任务仍在排队或执行中：不能删，如实返回已在队列。"""
    redis = FakeRedis(JobStatus.queued)
    _patch(monkeypatch, redis)

    job, is_new = asyncio.run(enqueue_report(1, "2026-11-30"))

    assert job is None and is_new is False
    assert redis.deleted == []
    assert redis.enqueued == []


def test_first_enqueue_returns_new_job(monkeypatch):
    redis = FakeRedis(None)
    _patch(monkeypatch, redis)

    job, is_new = asyncio.run(enqueue_report(1, "2026-11-30"))

    assert job is not None and is_new is True
    assert redis.deleted == []
    assert len(redis.enqueued) == 1
