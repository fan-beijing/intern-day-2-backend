"""久坐活动助手回归用例。

分两层：
- 排程算法是纯函数，直接测边界（免打扰、跨零点、时长过短、排满）；
- 接口测状态机与权限（完成/推迟/跳过、重复操作、他人数据、周统计口径）。

日期一律用「今天 + N 天」，避免与真实当天的时间、已有安排相互干扰。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import activity_service as svc
from app import activity_time as at
from app.db import SessionLocal
from app.main import app
from app.models import ActivityPlan, AuthSession, User, utcnow
from app.security import hash_password, hash_token

USERNAME = "demo"
PASSWORD = "test-password-123"

# 每个用例用一个独立的未来日期，互不影响
DAY_A = date.today() + timedelta(days=7)
DAY_B = date.today() + timedelta(days=8)
DAY_C = date.today() + timedelta(days=9)
DAY_D = date.today() + timedelta(days=10)
DAY_E = date.today() + timedelta(days=11)


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def token(client: TestClient) -> str:
    response = client.post("/auth/login", json={"username": USERNAME, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return response.json()["token"]


@pytest.fixture(scope="module")
def headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def other_headers() -> dict[str, str]:
    """另一个用户，用来验证「只能看到自己的数据」。"""
    raw_token = "test-token-for-the-second-user"
    with SessionLocal() as db:
        user = User(username="second-user", password_hash=hash_password("another-pass-123"))
        db.add(user)
        db.commit()
        db.refresh(user)
        db.add(
            AuthSession(
                user_id=user.id,
                token_hash=hash_token(raw_token),
                expires_at=utcnow() + timedelta(hours=1),
            )
        )
        db.commit()
    return {"Authorization": f"Bearer {raw_token}"}


def default_settings(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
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
    payload.update(overrides)
    return payload


def set_settings(client: TestClient, headers: dict[str, str], **overrides: object) -> None:
    response = client.put("/activity/settings", json=default_settings(**overrides), headers=headers)
    assert response.status_code == 200, response.text


def day_payload(client: TestClient, headers: dict[str, str], on_date: date) -> dict:
    response = client.get(f"/activity/day?date={on_date.isoformat()}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


# ── 排程纯函数 ──────────────────────────────────────────────────────────────


def test_parse_hhmm_accepts_valid_and_rejects_malformed() -> None:
    assert at.parse_hhmm("09:30") == 570
    assert at.parse_hhmm("00:00") == 0
    assert at.parse_hhmm("23:59") == 1439
    for bad in ("9:30", "24:00", "09:60", "", "09:3", "09：30"):
        with pytest.raises(at.TimeFormatError):
            at.parse_hhmm(bad)


def test_windows_are_clipped_to_work_hours() -> None:
    rules = at.DayRules(
        work_start=at.parse_hhmm("10:00"),
        work_end=at.parse_hhmm("16:00"),
        morning=(at.parse_hhmm("09:00"), at.parse_hhmm("12:00")),
        afternoon=(at.parse_hhmm("14:00"), at.parse_hhmm("18:00")),
        quiet_enabled=False,
        quiet=(0, 0),
        daily_target=2,
    )
    windows = rules.windows()
    assert [w.label for w in windows] == ["上午", "下午"]
    assert (windows[0].start, windows[0].end) == (600, 720)
    assert (windows[1].start, windows[1].end) == (840, 960)


def test_quiet_hours_cross_midnight() -> None:
    rules = at.DayRules(
        work_start=0,
        work_end=1439,
        morning=(0, 1439),
        afternoon=(0, 1439),
        quiet_enabled=True,
        quiet=(at.parse_hhmm("22:00"), at.parse_hhmm("08:00")),
        daily_target=1,
    )
    assert rules.is_quiet(at.parse_hhmm("23:30"))
    assert rules.is_quiet(at.parse_hhmm("07:59"))
    assert not rules.is_quiet(at.parse_hhmm("08:00"))
    assert not rules.is_quiet(at.parse_hhmm("12:00"))


def test_proposal_never_lands_in_quiet_hours_or_too_close() -> None:
    rules = at.DayRules(
        work_start=at.parse_hhmm("09:00"),
        work_end=at.parse_hhmm("18:00"),
        morning=(at.parse_hhmm("09:00"), at.parse_hhmm("13:00")),
        afternoon=(at.parse_hhmm("14:00"), at.parse_hhmm("18:00")),
        quiet_enabled=True,
        quiet=(at.parse_hhmm("12:00"), at.parse_hhmm("13:00")),
        daily_target=4,
    )
    items = at.propose(rules, target=4, min_gap=30)
    assert len(items) == 4
    minutes = [item.minute for item in items]
    assert minutes == sorted(minutes)
    for minute in minutes:
        assert not rules.is_quiet(minute)
        assert rules.in_activity_window(minute)
    for earlier, later in zip(minutes, minutes[1:]):
        assert later - earlier >= 30


def test_next_available_shifts_by_at_least_fifteen_minutes() -> None:
    """推迟要有实际位移：不能只往后挪 5 分钟，否则用户看不出变化。"""
    rules = at.DayRules(
        work_start=at.parse_hhmm("09:00"),
        work_end=at.parse_hhmm("18:00"),
        morning=(at.parse_hhmm("10:00"), at.parse_hhmm("12:00")),
        afternoon=(at.parse_hhmm("14:00"), at.parse_hhmm("17:30")),
        quiet_enabled=False,
        quiet=(0, 0),
        daily_target=1,
    )
    slot = at.next_available(rules, set(), after=at.parse_hhmm("10:00"))
    assert slot is not None
    assert slot >= at.parse_hhmm("10:15")


def test_next_available_returns_none_when_window_is_full() -> None:
    rules = at.DayRules(
        work_start=at.parse_hhmm("09:00"),
        work_end=at.parse_hhmm("09:15"),
        morning=(at.parse_hhmm("09:00"), at.parse_hhmm("09:15")),
        afternoon=(at.parse_hhmm("09:00"), at.parse_hhmm("09:15")),
        quiet_enabled=False,
        quiet=(0, 0),
        daily_target=1,
    )
    packed = set(range(at.parse_hhmm("09:00"), at.parse_hhmm("09:15")))
    assert at.next_available(rules, packed, after=at.parse_hhmm("09:00")) is None


# ── 设置 ────────────────────────────────────────────────────────────────────


def test_settings_defaults_and_windows(client: TestClient, headers: dict[str, str]) -> None:
    set_settings(client, headers)
    payload = client.get("/activity/settings", headers=headers).json()
    assert payload["daily_target"] == 3
    assert payload["quiet_enabled"] is True
    labels = [item["label"] for item in payload["windows"]]
    assert labels == ["上午", "下午"]


def test_settings_reject_window_outside_work_hours(
    client: TestClient, headers: dict[str, str]
) -> None:
    response = client.put(
        "/activity/settings",
        json=default_settings(morning_start="08:00"),
        headers=headers,
    )
    assert response.status_code == 422
    assert "工作时段" in response.text


def test_settings_reject_overlapping_windows(
    client: TestClient, headers: dict[str, str]
) -> None:
    response = client.put(
        "/activity/settings",
        json=default_settings(afternoon_start="11:00"),
        headers=headers,
    )
    assert response.status_code == 422


def test_settings_reject_bad_time_format(client: TestClient, headers: dict[str, str]) -> None:
    response = client.put(
        "/activity/settings",
        json=default_settings(work_end="18:60"),
        headers=headers,
    )
    assert response.status_code == 422


def test_activity_requires_login(client: TestClient) -> None:
    assert client.get("/activity/settings").status_code == 401
    assert client.get(f"/activity/day?date={DAY_A.isoformat()}").status_code == 401
    assert client.get("/activity/week").status_code == 401


# ── 生成与三个操作 ──────────────────────────────────────────────────────────


def test_generate_creates_plans_inside_allowed_windows(
    client: TestClient, headers: dict[str, str]
) -> None:
    set_settings(client, headers, daily_target=3)
    response = client.post(
        "/activity/day/generate", json={"date": DAY_A.isoformat()}, headers=headers
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["created"] == 3
    for plan in body["plans"]:
        assert plan["status"] == "planned"
        assert plan["source"] == "rule"
        # 12:00—13:30 是免打扰，不能被排进去
        assert "T12:" not in plan["scheduled_at"]

    # 已有安排时不重复生成，避免覆盖用户操作
    again = client.post(
        "/activity/day/generate", json={"date": DAY_A.isoformat()}, headers=headers
    ).json()
    assert again["created"] == 0
    assert again["notes"]


def test_complete_then_repeat_is_conflict(client: TestClient, headers: dict[str, str]) -> None:
    set_settings(client, headers)
    plan = client.post(
        "/activity/day/generate", json={"date": DAY_B.isoformat()}, headers=headers
    ).json()["plans"][0]

    done = client.post(f"/activity/plans/{plan['id']}/complete", headers=headers)
    assert done.status_code == 200
    assert done.json()["status"] == "completed"
    assert done.json()["can_complete"] is False

    repeat = client.post(f"/activity/plans/{plan['id']}/complete", headers=headers)
    assert repeat.status_code == 409
    assert "不能再次" in repeat.json()["detail"]

    # 刷新后状态仍在
    refreshed = day_payload(client, headers, DAY_B)
    target = next(item for item in refreshed["plans"] if item["id"] == plan["id"])
    assert target["status"] == "completed"
    assert refreshed["stats"]["completed"] == 1


def test_postpone_moves_to_later_slot(client: TestClient, headers: dict[str, str]) -> None:
    set_settings(client, headers, daily_target=2)
    plans = client.post(
        "/activity/day/generate", json={"date": DAY_C.isoformat()}, headers=headers
    ).json()["plans"]
    first = plans[0]

    response = client.post(f"/activity/plans/{first['id']}/postpone", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()["plan"]
    assert body["status"] == "postponed"
    assert body["postpone_count"] == 1
    assert body["postponed_from"] is not None
    assert body["scheduled_at"] > first["scheduled_at"]


def test_postpone_without_slot_returns_readable_conflict(
    client: TestClient, headers: dict[str, str]
) -> None:
    """把上午压成 15 分钟并排满，推迟必须返回 409 而不是静默丢失。"""
    set_settings(
        client,
        headers,
        work_start="09:00",
        work_end="10:00",
        morning_start="09:00",
        morning_end="09:15",
        afternoon_start="09:15",
        afternoon_end="09:30",
        quiet_start="08:00",
        quiet_end="08:30",
        quiet_enabled=False,
        daily_target=1,
    )
    # 直接把 09:00—09:14 全部占满，绕开接口每次最多 12 条的批量限制
    with SessionLocal() as db:
        user = db.query(User).filter(User.username == USERNAME).one()
        for minute in range(at.parse_hhmm("09:00"), at.parse_hhmm("09:15")):
            db.add(
                ActivityPlan(
                    user_id=user.id,
                    scheduled_on=DAY_D,
                    scheduled_minute=minute,
                    activity_type="walk",
                    title="填满时段",
                    description="",
                    status="planned",
                    source="manual",
                )
            )
        db.commit()

    packed = day_payload(client, headers, DAY_D)["plans"]
    assert len(packed) == 15
    response = client.post(f"/activity/plans/{packed[0]['id']}/postpone", headers=headers)
    assert response.status_code == 409
    assert "无法继续推迟" in response.json()["detail"]


def test_skip_keeps_status_and_is_not_regenerated(
    client: TestClient, headers: dict[str, str]
) -> None:
    set_settings(client, headers, daily_target=3)
    plans = client.post(
        "/activity/day/generate", json={"date": DAY_E.isoformat()}, headers=headers
    ).json()["plans"]

    skipped = client.post(
        f"/activity/plans/{plans[0]['id']}/skip",
        json={"reason": "下午开会"},
        headers=headers,
    )
    assert skipped.status_code == 200
    assert skipped.json()["status"] == "skipped"
    assert skipped.json()["skip_reason"] == "下午开会"

    again = client.post(
        "/activity/day/generate", json={"date": DAY_E.isoformat()}, headers=headers
    ).json()
    assert again["created"] == 0
    assert len(again["plans"]) == 3


def test_manual_plan_inside_quiet_hours_is_rejected(
    client: TestClient, headers: dict[str, str]
) -> None:
    set_settings(client, headers)
    response = client.post(
        "/activity/plans",
        json={
            "date": DAY_A.isoformat(),
            "source": "manual",
            "items": [
                {
                    "activity_type": "walk",
                    "title": "午休时走动",
                    "description": "",
                    "scheduled_at": f"{DAY_A.isoformat()}T12:30:00+08:00",
                }
            ],
        },
        headers=headers,
    )
    assert response.status_code == 409
    assert "免打扰" in response.json()["detail"]


def test_manual_plan_outside_windows_is_rejected(
    client: TestClient, headers: dict[str, str]
) -> None:
    set_settings(client, headers)
    response = client.post(
        "/activity/plans",
        json={
            "date": DAY_A.isoformat(),
            "source": "manual",
            "items": [
                {
                    "activity_type": "stretch",
                    "title": "早会前伸展",
                    "description": "",
                    "scheduled_at": f"{DAY_A.isoformat()}T09:05:00+08:00",
                }
            ],
        },
        headers=headers,
    )
    assert response.status_code == 409
    assert "不在可活动时段" in response.json()["detail"]


def test_unknown_activity_type_is_rejected(
    client: TestClient, headers: dict[str, str]
) -> None:
    response = client.post(
        "/activity/plans",
        json={
            "date": DAY_A.isoformat(),
            "items": [
                {
                    "activity_type": "run",
                    "title": "跑步",
                    "description": "",
                    "scheduled_at": f"{DAY_A.isoformat()}T10:00:00+08:00",
                }
            ],
        },
        headers=headers,
    )
    assert response.status_code == 422


def test_other_user_cannot_touch_my_plan(
    client: TestClient, headers: dict[str, str], other_headers: dict[str, str]
) -> None:
    set_settings(client, headers)
    plan = client.post(
        "/activity/day/generate", json={"date": DAY_A.isoformat()}, headers=headers
    ).json()["plans"][0]

    for action in ("complete", "postpone", "skip"):
        response = client.post(f"/activity/plans/{plan['id']}/{action}", headers=other_headers)
        # 他人记录与不存在返回同一个 404，不暴露 id 是否真实存在
        assert response.status_code == 404

    # 自己的周统计里也不会出现对方的安排
    other_week = client.get(f"/activity/week?date={DAY_A.isoformat()}", headers=other_headers)
    assert other_week.status_code == 200
    assert other_week.json()["total"] == 0


# ── 建议与周统计 ────────────────────────────────────────────────────────────


def test_suggestion_does_not_write(client: TestClient, headers: dict[str, str]) -> None:
    set_settings(client, headers, daily_target=2)
    free_day = date.today() + timedelta(days=14)
    suggestion = client.get(
        f"/activity/suggestion?date={free_day.isoformat()}&target=2", headers=headers
    )
    assert suggestion.status_code == 200, suggestion.text
    body = suggestion.json()
    assert body["target"] == 2
    assert len(body["items"]) == 2

    # 只算不落库：当天仍然没有安排
    assert day_payload(client, headers, free_day)["plans"] == []

    # 确认后保存，来源标记为 agent
    response = client.post(
        "/activity/plans",
        json={
            "date": free_day.isoformat(),
            "source": "agent",
            "items": [
                {
                    "activity_type": item["activity_type"],
                    "title": item["title"],
                    "description": item["description"],
                    "scheduled_at": item["scheduled_at"],
                }
                for item in body["items"]
            ],
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    assert response.json()["created"] == 2
    assert all(plan["source"] == "agent" for plan in response.json()["plans"])


def test_week_stats_aggregate_states(
    client: TestClient, headers: dict[str, str]
) -> None:
    set_settings(client, headers, daily_target=3)
    # 同一周内挑一个干净的日期，先清空该周已有安排
    anchor = date.today() + timedelta(days=21)
    start, end = svc.week_range(anchor)
    with SessionLocal() as db:
        user = db.query(User).filter(User.username == USERNAME).one()
        db.query(ActivityPlan).filter(
            ActivityPlan.user_id == user.id,
            ActivityPlan.scheduled_on >= start,
            ActivityPlan.scheduled_on <= end,
        ).delete()
        db.commit()

    plans = client.post(
        "/activity/day/generate", json={"date": anchor.isoformat()}, headers=headers
    ).json()["plans"]
    assert len(plans) == 3

    client.post(f"/activity/plans/{plans[0]['id']}/complete", headers=headers)
    client.post(f"/activity/plans/{plans[1]['id']}/skip", headers=headers)
    client.post(f"/activity/plans/{plans[2]['id']}/postpone", headers=headers)

    week = client.get(f"/activity/week?date={anchor.isoformat()}", headers=headers).json()
    assert week["week_start"] == start.isoformat()
    assert week["week_end"] == end.isoformat()
    assert week["total"] == 3
    assert week["completed"] == 1
    assert week["skipped"] == 1
    assert week["postponed"] == 1
    assert len(week["days"]) == 7


def test_day_endpoint_reports_reminder_state(
    client: TestClient, headers: dict[str, str]
) -> None:
    set_settings(client, headers, reminders_enabled=False)
    payload = day_payload(client, headers, date.today())
    assert payload["reminder_due"] is False
    assert payload["reminder_text"] == ""
