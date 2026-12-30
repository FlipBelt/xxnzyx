from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from app.db.session import AsyncSessionLocal
from app.main import app
from app.models import AdminUser, AuditLog, ChallengeScore, ChallengeScoreDetail, DrawResult, Registration
from app.services.security import create_access_token, hash_password

BASE = "/api/v1/admin/registration-cleanup"


def admin_session(client):
    response = client.post("/api/v1/admin/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    return headers, client.get("/api/v1/admin/config", headers=headers).json()


def entrant(client, headers):
    code = uuid4().hex[:12]
    data = {"name": "历史清理回归", "phone": f"135{int(code, 16) % 100_000_000:08d}", "number_plate": f"C-{code}"}
    result = client.post("/api/v1/admin/registrations", json=data, headers=headers)
    assert result.status_code == 201, result.text
    return result.json(), data


async def backdate(registration_id, timestamp):
    async with AsyncSessionLocal() as session:
        await session.execute(update(Registration).where(Registration.id == registration_id).values(created_at=timestamp))
        await session.commit()


def scope_for(activity, data):
    today = (datetime.now(UTC) + timedelta(hours=8)).date()
    return {"activity_id": activity["id"], "before_date": today.isoformat(), "number_plate": data["number_plate"], "include_scored": False}


def request_for(scope, preview):
    return {**scope, "preview_version": preview["preview_version"], "operation_id": str(uuid4()), "confirmation": "清理历史号码牌"}


def test_releases_old_plate_and_retries_without_deleting_new_signup():
    with TestClient(app) as client:
        headers, activity = admin_session(client)
        row, data = entrant(client, headers)
        client.portal.call(backdate, row["id"], datetime.now(UTC) - timedelta(days=2))
        scope = scope_for(activity, data)
        preview = client.post(f"{BASE}/preview", json=scope, headers=headers).json()
        assert preview["registration_count"] == 1
        request = request_for(scope, preview)
        assert client.post(BASE, json={**request, "confirmation": "yes"}, headers=headers).status_code == 422
        public = {**data, "phone": "130" + data["phone"][3:], "channel": "h5", "activity_slug": activity["slug"]}
        public["external_id"] = public["phone"]
        assert client.post("/api/v1/registrations", json=public).status_code == 409
        removed = client.post(BASE, json=request, headers=headers)
        assert removed.status_code == 200, removed.text
        assert removed.json()["deleted_count"] == 1
        receipt_path = f"{BASE}/{request['operation_id']}?activity_id={activity['id']}"
        assert client.get(receipt_path).status_code == 401
        assert client.get(receipt_path, headers=headers).json() == {"receipt": removed.json()}
        assert client.get(f"/api/v1/admin/registrations/{row['id']}", headers=headers).status_code == 404
        created = client.post("/api/v1/registrations", json=public)
        assert created.status_code == 201, created.text
        assert client.post(BASE, json=request, headers=headers).json() == removed.json()
        assert client.get(f"/api/v1/admin/registrations/{created.json()['registration_id']}", headers=headers).status_code == 200
        assert client.post(BASE, json={**request, "number_plate": "other"}, headers=headers).status_code == 409

        async def receipt_count():
            async with AsyncSessionLocal() as session:
                return len(
                    (
                        await session.scalars(
                            select(AuditLog).where(AuditLog.action == "registration.cleanup", AuditLog.entity_id == request["operation_id"])
                        )
                    ).all()
                )

        assert client.portal.call(receipt_count) == 1


def test_score_changes_invalidate_preview_and_explicit_cleanup_removes_details():
    with TestClient(app) as client:
        headers, activity = admin_session(client)
        row, data = entrant(client, headers)
        client.portal.call(backdate, row["id"], datetime.now(UTC) - timedelta(days=3))
        scope = scope_for(activity, data)
        first = client.post(f"{BASE}/preview", json=scope, headers=headers).json()
        score = client.post(
            "/api/v1/admin/scores",
            headers=headers,
            json={"registration_id": row["id"], "items": [{"score_item_id": activity["score_items"][0]["id"], "quantity": 1}]},
        )
        assert score.status_code == 201, score.text
        assert client.post(BASE, json=request_for(scope, first), headers=headers).status_code == 409
        retained = client.post(f"{BASE}/preview", json=scope, headers=headers).json()
        assert retained["registration_count"] == 0 and retained["retained_score_count"] == 1
        scope["include_scored"] = True
        preview = client.post(f"{BASE}/preview", json=scope, headers=headers).json()
        assert preview["score_count"] == 1
        removed = client.post(BASE, json=request_for(scope, preview), headers=headers)
        assert removed.status_code == 200 and removed.json()["deleted_score_count"] == 1

        async def orphan_counts():
            async with AsyncSessionLocal() as session:
                return (
                    await session.scalar(select(ChallengeScore.id).where(ChallengeScore.id == score.json()["id"])),
                    await session.scalar(
                        select(ChallengeScoreDetail.id).where(ChallengeScoreDetail.challenge_score_id == score.json()["id"])
                    ),
                )

        assert client.portal.call(orphan_counts) == (None, None)
        assert all(entry["registration_id"] != row["id"] for entry in client.get("/api/v1/leaderboard").json()["entries"])


def test_preserves_today_boundary_other_plates_and_draw_winners():
    with TestClient(app) as client:
        headers, activity = admin_session(client)
        row, data = entrant(client, headers)
        scope = scope_for(activity, data)
        cutoff = datetime.fromisoformat(scope["before_date"]).replace(tzinfo=UTC) - timedelta(hours=8)
        client.portal.call(backdate, row["id"], cutoff)
        assert client.post(f"{BASE}/preview", json=scope, headers=headers).json()["matched_count"] == 0
        assert (
            client.post(
                f"{BASE}/preview",
                json={**scope, "before_date": (datetime.now(UTC) + timedelta(days=2)).date().isoformat()},
                headers=headers,
            ).status_code
            == 422
        )
        assert client.post(f"{BASE}/preview", json={**scope, "activity_id": activity["id"] + 10000}, headers=headers).status_code == 409
        client.portal.call(backdate, row["id"], cutoff - timedelta(seconds=1))
        other, _ = entrant(client, headers)

        async def protect():
            async with AsyncSessionLocal() as session:
                winner = DrawResult(activity_id=activity["id"], registration_id=row["id"], prize_rank=999, prize_name="保护测试")
                session.add(winner)
                await session.commit()
                return winner.id

        winner_id = client.portal.call(protect)
        try:
            preview = client.post(f"{BASE}/preview", json={**scope, "include_scored": True}, headers=headers).json()
            assert preview["matched_count"] == 1 and preview["protected_count"] == 1 and preview["registration_count"] == 0
            assert client.post(BASE, json=request_for({**scope, "include_scored": True}, preview), headers=headers).status_code == 409
            assert client.get(f"/api/v1/admin/registrations/{row['id']}", headers=headers).status_code == 200
            assert client.get(f"/api/v1/admin/registrations/{other['id']}", headers=headers).status_code == 200
        finally:

            async def unprotect():
                async with AsyncSessionLocal() as session:
                    await session.execute(delete(DrawResult).where(DrawResult.id == winner_id))
                    await session.commit()

            client.portal.call(unprotect)


@pytest.mark.parametrize("role", [None, "scorer", "participant"])
def test_only_administrators_can_preview_or_cleanup(role):
    with TestClient(app) as client:
        headers, activity = admin_session(client)
        if role == "scorer":

            async def scorer():
                async with AsyncSessionLocal() as session:
                    admin = AdminUser(
                        username=f"cleanup-{uuid4().hex}",
                        display_name="只录分",
                        password_hash=hash_password("local-test-only"),
                        role="scorer",
                    )
                    session.add(admin)
                    await session.commit()
                    return admin.id

            actor_id = client.portal.call(scorer)
            headers = {"Authorization": f"Bearer {create_access_token(f'admin:{actor_id}', 'scorer')}"}
        elif role == "participant":
            headers = {"Authorization": f"Bearer {create_access_token('participant:999999', 'participant')}"}
        else:
            headers = {}
        scope = {"activity_id": activity["id"], "before_date": "2020-01-01"}
        expected = 401 if role is None else 403
        assert client.post(f"{BASE}/preview", json=scope, headers=headers).status_code == expected
        assert (
            client.post(
                BASE,
                json={**scope, "preview_version": "0" * 64, "operation_id": str(uuid4()), "confirmation": "清理历史号码牌"},
                headers=headers,
            ).status_code
            == expected
        )


def test_zero_quantity_is_hidden_publicly_but_editable_in_admin_and_reenableable():
    with TestClient(app) as client:
        headers, activity = admin_session(client)
        original = next(item for item in activity["score_items"] if item["code"] == "trekking_pole")
        url = f"/api/v1/admin/config/score-items/{original['id']}"
        try:
            assert client.put(url, json={**original, "max_quantity": 0}, headers=headers).status_code == 200
            assert all(item["id"] != original["id"] for item in client.get("/api/v1/activity/current").json()["score_items"])
            config = client.get("/api/v1/admin/config", headers=headers).json()
            assert next(item for item in config["score_items"] if item["id"] == original["id"])["max_quantity"] == 0
            assert config["rules_version"] != activity["rules_version"]
            row, _ = entrant(client, headers)
            invalid = {"registration_id": row["id"], "items": [{"score_item_id": original["id"], "quantity": 1}]}
            assert client.post("/api/v1/admin/scores", json=invalid, headers=headers).status_code == 422
            zero = {**invalid, "items": [{"score_item_id": original["id"], "quantity": 0}]}
            response = client.post("/api/v1/admin/scores", json=zero, headers=headers)
            assert response.status_code == 201, response.text
            assert client.put(url, json={**original, "points": 0, "max_quantity": None}, headers=headers).status_code == 200
            visible = client.get("/api/v1/activity/current").json()["score_items"]
            assert next(item for item in visible if item["id"] == original["id"])["points"] == 0
        finally:
            assert client.put(url, json=original, headers=headers).status_code == 200


def test_concurrent_cleanup_and_score_on_postgresql():
    import asyncio

    from httpx import ASGITransport, AsyncClient

    from app.core.config import get_settings

    if not get_settings().database_url.startswith("postgresql"):
        pytest.skip("并发锁在PostgreSQL上验证")

    async def compete(headers, payload, row, activity):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://local-test", headers=headers) as remote:
            score_payload = {"registration_id": row["id"], "items": [{"score_item_id": activity["score_items"][0]["id"], "quantity": 1}]}
            cleanup, score = await asyncio.gather(remote.post(BASE, json=payload), remote.post("/api/v1/admin/scores", json=score_payload))
            if cleanup.status_code == 200:
                assert score.status_code == 422
            else:
                assert cleanup.status_code == 409 and score.status_code == 201

    with TestClient(app) as client:
        headers, activity = admin_session(client)
        row, data = entrant(client, headers)
        client.portal.call(backdate, row["id"], datetime.now(UTC) - timedelta(days=2))
        scope = scope_for(activity, data)
        preview = client.post(f"{BASE}/preview", json=scope, headers=headers).json()
        client.portal.call(compete, headers, request_for(scope, preview), row, activity)


def test_concurrent_duplicate_cleanup_has_one_audit_receipt_on_postgresql():
    import asyncio

    from httpx import ASGITransport, AsyncClient

    from app.core.config import get_settings

    if not get_settings().database_url.startswith("postgresql"):
        pytest.skip("并发锁在PostgreSQL上验证")

    async def retries(headers, payload):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://local-test", headers=headers) as remote:
            responses = await asyncio.gather(*[remote.post(BASE, json=payload) for _ in range(3)])
            assert all(response.status_code == 200 for response in responses)
            assert responses[0].json() == responses[1].json() == responses[2].json()
        async with AsyncSessionLocal() as session:
            audits = (
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.action == "registration.cleanup",
                        AuditLog.entity_id == payload["operation_id"],
                    )
                )
            ).all()
            assert len(audits) == 1

    with TestClient(app) as client:
        headers, activity = admin_session(client)
        row, data = entrant(client, headers)
        client.portal.call(backdate, row["id"], datetime.now(UTC) - timedelta(days=2))
        scope = scope_for(activity, data)
        preview = client.post(f"{BASE}/preview", json=scope, headers=headers).json()
        client.portal.call(retries, headers, request_for(scope, preview))
