import asyncio
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.db.session import AsyncSessionLocal
from app.main import app
from app.models import ChallengeScore, ChallengeScoreDetail, DrawResult, Registration
from app.services import registrations

API = "/api/v1"


def payload() -> dict[str, str]:
    suffix = uuid4().hex
    phone = f"136{int(suffix, 16) % 100_000_000:08d}"
    return {
        "activity_slug": "flipbelt-40s-demo", "channel": "h5", "external_id": phone,
        "name": "七天查重测试", "phone": phone, "number_plate": f"W-{suffix[:12]}",
    }


def admin_headers(client: TestClient) -> dict[str, str]:
    result = client.post(f"{API}/admin/login", json={"username": "admin", "password": "admin123"})
    assert result.status_code == 200
    return {"Authorization": f"Bearer {result.json()['access_token']}"}


def login_payload(data: dict[str, str]) -> dict[str, str]:
    return {key: data[key] for key in ("activity_slug", "channel", "external_id", "name", "number_plate")}


async def backdate(registration_id: int, timestamp: datetime) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(update(Registration).where(Registration.id == registration_id).values(created_at=timestamp))
        await session.commit()


@pytest.mark.parametrize("source", ["public", "admin"])
@pytest.mark.parametrize("age", [timedelta(days=7) - timedelta(microseconds=1), timedelta(days=7),
                                  timedelta(days=7) + timedelta(microseconds=1)])
@pytest.mark.parametrize("match", ["full", "phone", "plate"])
def test_window_boundary_and_recovery(source: str, age: timedelta, match: str, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    monkeypatch.setattr(registrations, "registration_cutoff", lambda: now - timedelta(days=7))
    with TestClient(app) as client:
        original = payload()
        first = client.post(f"{API}/registrations", json=original)
        assert first.status_code == 201
        first_id = first.json()["registration_id"]
        # A non-UTC timestamp denotes the same instant and must use the same 168-hour boundary.
        timestamp = (now - age).astimezone(timezone(timedelta(hours=8)))
        client.portal.call(backdate, first_id, timestamp)
        data = original.copy()
        if match == "phone":
            data.update(name="另一份资料", number_plate=payload()["number_plate"])
        elif match == "plate":
            phone = payload()["phone"]
            data.update(name="另一份资料", phone=phone, external_id=phone)
        headers = admin_headers(client)
        path = f"{API}/registrations" if source == "public" else f"{API}/admin/registrations"
        body = data if source == "public" else {key: data[key] for key in ("name", "phone", "number_plate")}
        response = client.post(path, json=body, headers=headers if source == "admin" else {})
        if age <= timedelta(days=7) and match != "full":
            assert response.status_code == 409, response.text
            assert "最近7天" in response.json()["detail"]
            assert "access_token" not in response.json()
            return
        assert response.status_code == 201, response.text
        new_id = response.json()["registration_id" if source == "public" else "id"]
        assert (new_id == first_id) == (age <= timedelta(days=7))
        retry = client.post(f"{API}/registrations", json=data)
        assert retry.status_code == 201, retry.text
        assert retry.json()["already_registered"] is True
        assert retry.json()["registration_id"] == new_id
        me = client.get(f"{API}/me", headers={"Authorization": f"Bearer {retry.json()['access_token']}"})
        assert me.json()["registration_id"] == new_id
        resumed = client.post(f"{API}/participant/login", json=login_payload(data))
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["registration_id"] == new_id


def test_expired_registration_cannot_resume_but_can_register_again() -> None:
    with TestClient(app) as client:
        data = payload()
        first = client.post(f"{API}/registrations", json=data).json()
        client.portal.call(backdate, first["registration_id"], datetime.now(UTC) - timedelta(days=8))
        resumed = client.post(f"{API}/participant/login", json=login_payload(data))
        assert resumed.status_code == 404
        me = client.get(f"{API}/me", headers={"Authorization": f"Bearer {first['access_token']}"})
        assert me.json()["registered"] is False
        second = client.post(f"{API}/registrations", json=data)
        assert second.status_code == 201, second.text
        assert second.json()["registration_id"] != first["registration_id"]
        assert second.json()["already_registered"] is False


def test_expired_record_keeps_score_details_and_draw_and_new_me_has_no_old_score() -> None:
    with TestClient(app) as client:
        data = payload()
        headers = admin_headers(client)
        first = client.post(f"{API}/registrations", json=data).json()
        registration_id = first["registration_id"]
        activity = client.get(f"{API}/activity/current").json()
        score = client.post(f"{API}/admin/scores", headers=headers, json={
            "registration_id": registration_id,
            "items": [{"score_item_id": activity["score_items"][0]["id"], "quantity": 1}],
        })
        assert score.status_code == 201, score.text
        client.portal.call(backdate, registration_id, datetime.now(UTC) - timedelta(days=8))

        async def add_draw() -> None:
            async with AsyncSessionLocal() as session:
                rank = await session.scalar(select(func.max(DrawResult.prize_rank)).where(DrawResult.activity_id == activity["id"]))
                session.add(DrawResult(
                    activity_id=activity["id"], registration_id=registration_id,
                    prize_rank=(rank or 0) + 1, prize_name="本地历史奖品",
                ))
                await session.commit()

        async def history_snapshot() -> dict[str, list[dict]]:
            async with AsyncSessionLocal() as session:
                score_ids = select(ChallengeScore.id).where(ChallengeScore.registration_id == registration_id)
                queries = {
                    "registration": select(Registration.__table__).where(Registration.id == registration_id),
                    "score": select(ChallengeScore.__table__).where(ChallengeScore.registration_id == registration_id),
                    "details": select(ChallengeScoreDetail.__table__).where(ChallengeScoreDetail.challenge_score_id.in_(score_ids)),
                    "draw": select(DrawResult.__table__).where(DrawResult.registration_id == registration_id),
                }
                return {key: [dict(row) for row in (await session.execute(query)).mappings()] for key, query in queries.items()}

        client.portal.call(add_draw)
        before = client.portal.call(history_snapshot)
        assert all(before.values())
        second = client.post(f"{API}/registrations", json=data)
        assert second.status_code == 201, second.text
        assert second.json()["registration_id"] != registration_id
        me = client.get(f"{API}/me", headers={"Authorization": f"Bearer {second.json()['access_token']}"})
        assert me.json()["registration_id"] == second.json()["registration_id"]
        assert me.json()["score"] is None
        assert me.json()["details"] == []
        assert client.portal.call(history_snapshot) == before
        old = client.get(f"{API}/admin/registrations/{registration_id}", headers=headers)
        assert old.status_code == 200
        assert old.json()["score"] == score.json()["total_score"]
        rows = client.get(f"{API}/admin/registrations?keyword={data['phone']}", headers=headers).json()["items"]
        assert {row["id"] for row in rows} == {registration_id, second.json()["registration_id"]}


def test_channel_identity_is_also_limited_to_seven_days() -> None:
    with TestClient(app) as client:
        data = {**payload(), "channel": "wechat", "external_id": f"local-{uuid4().hex}"}
        first = client.post(f"{API}/registrations", json=data)
        assert first.status_code == 201, first.text
        changed = {**data, "phone": payload()["phone"], "number_plate": payload()["number_plate"]}
        assert client.post(f"{API}/registrations", json=changed).status_code == 409
        client.portal.call(backdate, first.json()["registration_id"], datetime.now(UTC) - timedelta(days=8))
        second = client.post(f"{API}/registrations", json=changed)
        assert second.status_code == 201, second.text
        assert second.json()["registration_id"] != first.json()["registration_id"]


@pytest.mark.parametrize("conflicting", [False, True])
def test_postgresql_serializes_public_and_admin_signup_after_expiry(conflicting: bool) -> None:
    if not get_settings().database_url.startswith("postgresql"):
        pytest.skip("活动事务锁须在PostgreSQL验证")
    with TestClient(app) as client:
        data = payload()
        original = client.post(f"{API}/registrations", json=data).json()
        client.portal.call(backdate, original["registration_id"], datetime.now(UTC) - timedelta(days=8))
        headers = admin_headers(client)

        async def submit():
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://local-test") as concurrent:
                requests = []
                for index in range(8):
                    body = {**data, **({"phone": payload()["phone"], "name": f"不同选手{index}"} if conflicting else {})}
                    body["external_id"] = body["phone"]
                    if index % 2:
                        requests.append(concurrent.post(
                            f"{API}/admin/registrations", headers=headers,
                            json={key: body[key] for key in ("name", "phone", "number_plate")},
                        ))
                    else:
                        requests.append(concurrent.post(f"{API}/registrations", json=body))
                return await asyncio.gather(*requests)

        responses = client.portal.call(submit)
        accepted = [response for response in responses if response.status_code == 201]
        assert len(accepted) == (1 if conflicting else 8), [response.status_code for response in responses]
        assert all(response.status_code in {201, 409} for response in responses)
        assert len({response.json().get("registration_id", response.json().get("id")) for response in accepted}) == 1
        rows = client.get(f"{API}/admin/registrations?keyword={data['number_plate']}", headers=headers).json()["items"]
        assert len(rows) == 2
