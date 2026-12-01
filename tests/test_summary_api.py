"""日报接口测试：权限、日期校验、入队失败不假装成功。

用 monkeypatch 替换 enqueue_report，避免依赖真实 Redis；队列本身的连通性
由容器内的测试任务验证。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError

from app.db import SessionLocal, init_db
from app.main import app
from app.models import DailyReport, User, utcnow
from app.routers import summary as summary_router
from app.security import hash_password


@pytest.fixture()
def client():
    init_db()
    with TestClient(app) as test_client:
        yield test_client


def _account(client, name: str) -> tuple[User, str]:
    """建练习账号并走真实登录接口拿令牌。"""
    from datetime import datetime

    username = f"{name}-{datetime.now().timestamp():.6f}".replace(".", "")
    password = "pass-123"
    with SessionLocal() as db:
        user = User(
            username=username,
            password_hash=hash_password(password),
            created_at=utcnow(),
        )
        db.add(user)
        db.commit()
        db.refresh(user)
    response = client.post(
        "/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return user, response.json()["token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_query_missing_report_returns_explicit_state(client):
    _, token = _account(client, "query")
    target = date.today() - timedelta(days=5)
    response = client.get("/summary/daily", params={"date": target.isoformat()}, headers=_auth(token))
    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "missing"
    assert body["report"] is None
    assert "尚未生成" in body["hint"]


def test_failed_report_without_stats_is_queryable(client):
    """失败日报没有统计快照，接口不能返回 500；失败原因要可读。"""
    user, token = _account(client, "failed")
    target = date.today() - timedelta(days=6)
    with SessionLocal() as db:
        db.add(
            DailyReport(
                user_id=user.id,
                report_date=target,
                status="failed",
                error_message="ChatClientException: model unavailable",
            )
        )
        db.commit()
    response = client.get(
        "/summary/daily", params={"date": target.isoformat()}, headers=_auth(token)
    )
    assert response.status_code == 200
    body = response.json()
    assert body["report"]["status"] == "failed"
    assert body["report"]["stats"]["planned"] == 0
    assert "model unavailable" in body["report"]["error_message"]


def test_query_requires_login(client):
    response = client.get("/summary/daily")
    assert response.status_code == 401


def test_cannot_read_another_users_report(client):
    owner, _ = _account(client, "owner")
    _, other_token = _account(client, "other")
    target = date.today() - timedelta(days=4)
    with SessionLocal() as db:
        db.add(DailyReport(user_id=owner.id, report_date=target, status="success"))
        db.commit()

    # 接口只按当前登录用户查，别人的日报查不到
    response = client.get(
        "/summary/daily", params={"date": target.isoformat()}, headers=_auth(other_token)
    )
    assert response.status_code == 200
    assert response.json()["state"] == "missing"
    assert response.json()["report"] is None


def test_trigger_rejects_future_date(client, monkeypatch):
    _, token = _account(client, "future")

    async def fake_enqueue(user_id, report_date):
        raise AssertionError("未来日期不应入队")

    monkeypatch.setattr(summary_router, "enqueue_report", fake_enqueue)
    future = (date.today() + timedelta(days=3)).isoformat()
    response = client.post("/summary/daily/trigger", json={"date": future}, headers=_auth(token))
    assert response.status_code == 422


def test_trigger_returns_503_when_redis_down(client, monkeypatch):
    _, token = _account(client, "redis-down")

    async def fake_enqueue(user_id, report_date):
        raise RedisConnectionError("connection refused")

    monkeypatch.setattr(summary_router, "enqueue_report", fake_enqueue)
    response = client.post("/summary/daily/trigger", json={}, headers=_auth(token))
    assert response.status_code == 503
    assert "没有入队" in response.json()["detail"]


def test_trigger_enqueues_and_returns_job_id(client, monkeypatch):
    _, token = _account(client, "trigger")
    calls: list[tuple[int, str]] = []

    async def fake_enqueue(user_id, report_date):
        calls.append((user_id, report_date))
        return object(), True

    monkeypatch.setattr(summary_router, "enqueue_report", fake_enqueue)
    target = (date.today() - timedelta(days=1)).isoformat()
    response = client.post("/summary/daily/trigger", json={"date": target}, headers=_auth(token))
    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "queued"
    assert body["date"] == target
    assert body["job_id"].startswith("daily-report:")
    assert len(calls) == 1


def test_trigger_reuses_existing_success(client, monkeypatch):
    user, token = _account(client, "existing")
    target = date.today() - timedelta(days=2)
    with SessionLocal() as db:
        db.add(DailyReport(user_id=user.id, report_date=target, status="success"))
        db.commit()

    async def fake_enqueue(user_id, report_date):
        raise AssertionError("已有日报不应再入队")

    monkeypatch.setattr(summary_router, "enqueue_report", fake_enqueue)
    response = client.post(
        "/summary/daily/trigger", json={"date": target.isoformat()}, headers=_auth(token)
    )
    assert response.status_code == 200
    assert response.json()["state"] == "already_reported"
