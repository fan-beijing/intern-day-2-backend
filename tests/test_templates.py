"""自定义活动模板回归用例：CRUD、权限隔离、归档保留历史、从模板创建活动。

重点覆盖：
- 模板只有本人可见可改，构造请求体 user_id 也绕不过去；
- 归档后默认列表不再提供，编辑 / 再归档 / 继续创建活动给出明确冲突；
- 从模板创建的活动是独立记录，模板归档或修改不影响既有活动与日报统计；
- 时间非法、落在免打扰/时段外、重复时间时不产生半条活动。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.daily_report import collect_stats
from app.db import SessionLocal
from app.main import app
from app.models import AuthSession, User, utcnow
from app.security import hash_password, hash_token

USERNAME = "demo"
PASSWORD = "test-password-123"

# 每个用例用独立的未来日期，避免与其它测试文件或本文件其它用例的时间撞车
# 其它测试文件用到 today+7..21，这里取更远的日期避免共用库时撞车
DAY_1 = date.today() + timedelta(days=70)
DAY_2 = date.today() + timedelta(days=71)
DAY_3 = date.today() + timedelta(days=72)
DAY_4 = date.today() + timedelta(days=73)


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
    raw_token = "test-token-for-template-second-user"
    with SessionLocal() as db:
        user = User(username="template-second-user", password_hash=hash_password("another-pass-123"))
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


def _create(client: TestClient, headers: dict[str, str], **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "activity_type": "stretch",
        "title": "肩颈拉伸",
        "description": "抬头看远处，活动一下肩膀",
        "duration_minutes": 5,
    }
    payload.update(overrides)
    response = client.post("/activity/templates", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _day_plans(client: TestClient, headers: dict[str, str], on_date: date) -> list[dict[str, object]]:
    response = client.get(f"/activity/day?date={on_date.isoformat()}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["plans"]


def test_create_list_update_and_archive(client: TestClient, headers: dict[str, str]) -> None:
    created = _create(client, headers, title="  午后散步  ", duration_minutes=8)
    # 去掉首尾空格后保存
    assert created["title"] == "午后散步"
    assert created["activity_type"] == "stretch"
    assert created["duration_minutes"] == 8
    assert created["archived_at"] is None
    template_id = created["id"]

    listed = client.get("/activity/templates", headers=headers)
    assert listed.status_code == 200
    assert any(item["id"] == template_id for item in listed.json())

    updated = client.put(
        f"/activity/templates/{template_id}",
        json={
            "activity_type": "walk",
            "title": "起身走动",
            "description": "去窗边站两分钟",
            "duration_minutes": 3,
        },
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["title"] == "起身走动"
    assert body["activity_type"] == "walk"
    assert body["duration_minutes"] == 3
    # 刷新（重新查询）后仍是新内容
    refreshed = client.get("/activity/templates", headers=headers).json()
    assert any(
        item["id"] == template_id and item["title"] == "起身走动" and item["description"] == "去窗边站两分钟"
        for item in refreshed
    )

    archived = client.post(f"/activity/templates/{template_id}/archive", headers=headers)
    assert archived.status_code == 200, archived.text
    assert archived.json()["archived_at"] is not None

    # 默认列表不再提供已归档模板
    after_archive = client.get("/activity/templates", headers=headers).json()
    assert all(item["id"] != template_id for item in after_archive)

    # 已归档后不能再编辑、不能重复归档
    assert (
        client.put(
            f"/activity/templates/{template_id}",
            json={"activity_type": "walk", "title": "改名", "description": "", "duration_minutes": None},
            headers=headers,
        ).status_code
        == 409
    )
    assert client.post(f"/activity/templates/{template_id}/archive", headers=headers).status_code == 409


def test_template_input_validation(client: TestClient, headers: dict[str, str]) -> None:
    cases = [
        {"title": ""},
        {"title": "   "},
        {"title": "长" * 41},
        {"description": "说" * 201},
        {"duration_minutes": 0},
        {"duration_minutes": 121},
        {"activity_type": "unknown"},
    ]
    for overrides in cases:
        payload: dict[str, object] = {
            "activity_type": "stretch",
            "title": "有效名称",
            "description": "",
            "duration_minutes": None,
        }
        payload.update(overrides)
        response = client.post("/activity/templates", json=payload, headers=headers)
        assert response.status_code == 422, f"{overrides} -> {response.status_code} {response.text}"


def test_owner_isolation_and_body_user_id_cannot_escape(
    client: TestClient, headers: dict[str, str], other_headers: dict[str, str]
) -> None:
    """两个账号模板互不可见不可改；请求体里塞 user_id 也无效。"""
    mine = _create(client, headers, title="A 的模板")
    other_id = _create(client, other_headers, title="B 的模板")["id"]

    other_list = client.get("/activity/templates", headers=other_headers).json()
    other_ids = {item["id"] for item in other_list}
    assert mine["id"] not in other_ids
    assert other_id in other_ids

    # 直接构造请求访问他人模板：编辑、归档、从模板创建都返回 404
    assert (
        client.put(
            f"/activity/templates/{mine['id']}",
            json={"activity_type": "walk", "title": "越权改名", "description": "", "duration_minutes": None},
            headers=other_headers,
        ).status_code
        == 404
    )
    assert client.post(f"/activity/templates/{mine['id']}/archive", headers=other_headers).status_code == 404
    assert (
        client.post(
            "/activity/plans/from-template",
            json={"template_id": mine["id"], "scheduled_at": f"{DAY_1.isoformat()}T10:15:00+08:00"},
            headers=other_headers,
        ).status_code
        == 404
    )

    # 请求体故意带上他人的 user_id：服务端忽略，归属仍是当前登录用户
    with SessionLocal() as db:
        other_user_id = db.scalar(select(User.id).where(User.username == "template-second-user"))
    injected = _create(client, headers, title="尝试注入归属", user_id=other_user_id)
    assert injected["title"] == "尝试注入归属"
    other_list_after = {item["id"] for item in client.get("/activity/templates", headers=other_headers).json()}
    assert injected["id"] not in other_list_after

    # 未登录一律 401
    assert client.get("/activity/templates").status_code == 401
    assert client.post("/activity/templates", json={"title": "x"}).status_code == 401


def test_from_template_creates_normal_plan_and_archive_keeps_history(
    client: TestClient, headers: dict[str, str]
) -> None:
    template = _create(
        client,
        headers,
        activity_type="stretch",
        title="看远处放松眼睛",
        description="走到窗边看 20 秒远处",
        duration_minutes=2,
    )
    response = client.post(
        "/activity/plans/from-template",
        json={
            "template_id": template["id"],
            "scheduled_at": f"{DAY_1.isoformat()}T10:10:00+08:00",
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    plan = response.json()
    assert plan["source"] == "template"
    assert plan["title"] == "看远处放松眼睛"
    assert plan["description"] == "走到窗边看 20 秒远处"
    assert plan["activity_type"] == "stretch"
    assert plan["status"] == "planned"
    assert plan["scheduled_at"].startswith(f"{DAY_1.isoformat()}T10:10")

    # 今日安排中可见，并能走现有完成流程
    day = client.get(f"/activity/day?date={DAY_1.isoformat()}", headers=headers).json()
    assert [item["id"] for item in day["plans"]] == [plan["id"]]
    completed = client.post(f"/activity/plans/{plan['id']}/complete", headers=headers)
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "completed"

    with SessionLocal() as db:
        demo_id = db.scalar(select(User.id).where(User.username == USERNAME))
        stats_before = collect_stats(db, demo_id, DAY_1)

    # 编辑模板不会改写已经创建的活动（活动保存的是创建时的副本）
    edited = client.put(
        f"/activity/templates/{template['id']}",
        json={
            "activity_type": "walk",
            "title": "改过的模板名",
            "description": "改过的说明",
            "duration_minutes": 9,
        },
        headers=headers,
    )
    assert edited.status_code == 200, edited.text

    # 归档模板
    assert client.post(f"/activity/templates/{template['id']}/archive", headers=headers).status_code == 200

    plans_after_archive = _day_plans(client, headers, DAY_1)
    assert len(plans_after_archive) == 1
    kept = plans_after_archive[0]
    assert kept["id"] == plan["id"]
    assert kept["title"] == "看远处放松眼睛"
    assert kept["description"] == "走到窗边看 20 秒远处"
    assert kept["status"] == "completed"

    with SessionLocal() as db:
        demo_id = db.scalar(select(User.id).where(User.username == USERNAME))
        stats_after = collect_stats(db, demo_id, DAY_1)
    assert stats_after.planned == stats_before.planned
    assert stats_after.completed == stats_before.completed == 1
    assert stats_after.skipped == stats_before.skipped


def test_from_template_errors_leave_no_partial_plan(
    client: TestClient, headers: dict[str, str], other_headers: dict[str, str]
) -> None:
    template = _create(client, headers, title="模板创建校验")
    url = "/activity/plans/from-template"

    # 1) 模板不存在 / 已归档
    missing = client.post(
        url,
        json={"template_id": 999999, "scheduled_at": f"{DAY_2.isoformat()}T10:20:00+08:00"},
        headers=headers,
    )
    assert missing.status_code == 404

    # 2) 时间格式错误：422，不落库
    bad_format = client.post(
        url, json={"template_id": template["id"], "scheduled_at": "not-a-time"}, headers=headers
    )
    assert bad_format.status_code == 422

    # 3) 免打扰时段（默认 12:00-13:30）：409，讲清原因，不落库
    quiet = client.post(
        url,
        json={"template_id": template["id"], "scheduled_at": f"{DAY_2.isoformat()}T12:30:00+08:00"},
        headers=headers,
    )
    assert quiet.status_code == 409
    assert "免打扰" in quiet.json()["detail"]

    # 4) 工作时段外：409，不落库
    outside = client.post(
        url,
        json={"template_id": template["id"], "scheduled_at": f"{DAY_2.isoformat()}T08:00:00+08:00"},
        headers=headers,
    )
    assert outside.status_code == 409
    assert "时段" in outside.json()["detail"]

    assert _day_plans(client, headers, DAY_2) == []

    # 5) 正常创建一条后，同一时间重复添加被拒绝，仍只有一条
    ok = client.post(
        url,
        json={"template_id": template["id"], "scheduled_at": f"{DAY_2.isoformat()}T10:20:00+08:00"},
        headers=headers,
    )
    assert ok.status_code == 201, ok.text
    duplicate = client.post(
        url,
        json={"template_id": template["id"], "scheduled_at": f"{DAY_2.isoformat()}T10:20:00+08:00"},
        headers=headers,
    )
    assert duplicate.status_code == 409
    assert len(_day_plans(client, headers, DAY_2)) == 1

    # 6) 归档后不能再用于创建活动，既有那一条不受影响
    assert client.post(f"/activity/templates/{template['id']}/archive", headers=headers).status_code == 200
    archived = client.post(
        url,
        json={"template_id": template["id"], "scheduled_at": f"{DAY_3.isoformat()}T10:30:00+08:00"},
        headers=headers,
    )
    assert archived.status_code == 409
    assert "归档" in archived.json()["detail"]
    assert _day_plans(client, headers, DAY_3) == []
    assert len(_day_plans(client, headers, DAY_2)) == 1


def test_template_plan_supports_postpone_and_skip(
    client: TestClient, headers: dict[str, str]
) -> None:
    """模板创建的活动是普通记录，可以继续推迟与跳过，状态与后端一致。"""
    template = _create(client, headers, title="模板活动推迟跳过")
    created = client.post(
        "/activity/plans/from-template",
        json={
            "template_id": template["id"],
            "scheduled_at": f"{DAY_4.isoformat()}T10:05:00+08:00",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    plan = created.json()

    postponed = client.post(f"/activity/plans/{plan['id']}/postpone", headers=headers)
    assert postponed.status_code == 200, postponed.text
    moved = postponed.json()["plan"]
    assert moved["status"] == "postponed"
    assert moved["postpone_count"] == 1
    assert moved["scheduled_at"].startswith(f"{DAY_4.isoformat()}T10:")
    assert moved["scheduled_at"] != plan["scheduled_at"]

    skipped = client.post(f"/activity/plans/{plan['id']}/skip", json={"reason": "今天不方便"}, headers=headers)
    assert skipped.status_code == 200, skipped.text
    assert skipped.json()["status"] == "skipped"

    day = client.get(f"/activity/day?date={DAY_4.isoformat()}", headers=headers).json()
    current = next(item for item in day["plans"] if item["id"] == plan["id"])
    assert current["status"] == "skipped"
    assert current["source"] == "template"
