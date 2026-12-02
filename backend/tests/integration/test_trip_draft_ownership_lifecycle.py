"""Isolated PostgreSQL integration tests for trip draft creation, ownership, and brief updates.

Covers:
1. Unauthenticated POST /api/v1/trips and POST /api/v1/trips/{trip_id}/brief -> 401.
2. Authenticated POST /api/v1/trips derives owner_id from verified JWT identity.
3. Cross-owner POST /api/v1/trips/{trip_id}/brief -> 403 Forbidden with zero DB mutation.
4. Valid owner edit advances current_version (v1 -> v2).
5. Stale expected_base_version -> 409 Conflict with zero DB mutation.
6. Replaying the same command_id returns the persisted version idempotently.
7. The same owner can start durable planning via POST /api/v1/trips/{trip_id}/plans -> 202.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from acceptance_keys import TEST_PUBLIC_KEY_PEM, generate_jwt
from config.config import settings
from config.db import get_session
from functions.api.app import app
from functions.api.models import TripModel, TripVersionModel
from functions.api.repository import SqlAlchemyUnitOfWork
from functions.api.routes.trips import get_uow
from functions.orchestrator.execution.models import ExecutionModel, OutboxEventModel
from middleware.auth import get_current_user


def _make_brief(
    *,
    origin_name: str = "Bengaluru",
    destination_name: str = "Mysuru",
    dest_lat: float = 12.2958,
    dest_lng: float = 76.6394,
    start_date: str = "2026-12-01",
    end_date: str = "2026-12-02",
) -> dict[str, Any]:
    return {
        "origin_name": origin_name,
        "origin_lat": 12.9716,
        "origin_lng": 77.5946,
        "destinations": [
            {
                "name": destination_name,
                "latitude": dest_lat,
                "longitude": dest_lng,
                "stay_days": 2,
            }
        ],
        "start_date": start_date,
        "end_date": end_date,
        "timezone": "Asia/Kolkata",
        "adults": 2,
    }


def _configure_auth_and_db(
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    monkeypatch.setattr(settings, "AUTH_PUBLIC_KEY", TEST_PUBLIC_KEY_PEM)
    monkeypatch.setattr(settings, "AUTH_ISSUER", "https://oauth21.vercel.app")
    monkeypatch.setattr(settings, "CLIENT_ID", "swena_travel_agent_client")
    monkeypatch.setattr(settings, "ALLOW_DEV_LOCAL_USER", False)

    async def override_get_session() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[get_uow] = lambda: SqlAlchemyUnitOfWork(session_factory)
    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_trip_draft_auth_ownership_versioning_replay_and_plans_start(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_auth_and_db(monkeypatch, session_factory)

    owner_id = uuid.uuid4()
    other_owner_id = uuid.uuid4()
    owner_token = generate_jwt(sub=owner_id, email="owner@swena.internal")
    other_token = generate_jwt(sub=other_owner_id, email="other@swena.internal")

    brief_v1 = _make_brief(destination_name="Mysuru")
    brief_v2 = _make_brief(destination_name="Ooty", dest_lat=11.4102, dest_lng=76.6950)
    brief_rogue = _make_brief(destination_name="RogueCity", dest_lat=15.0, dest_lng=75.0)

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Unauthenticated creation -> 401
            unauth_create = await client.post("/api/v1/trips", json={"brief": brief_v1})
            assert unauth_create.status_code == 401

            # 2. Authenticated creation derives owner_id from verified JWT (ignores any extra owner_id)
            create_resp = await client.post(
                "/api/v1/trips",
                headers={"Authorization": f"Bearer {owner_token}"},
                json={"owner_id": str(other_owner_id), "brief": brief_v1},
            )
            assert create_resp.status_code == 201, create_resp.text
            created = create_resp.json()
            trip_id = uuid.UUID(created["id"])
            assert uuid.UUID(created["owner_id"]) == owner_id
            assert created["current_version"] == 1
            assert created["state"] == "draft"
            assert created["brief"]["destinations"][0]["name"] == "Mysuru"

            # 3. Unauthenticated brief edit -> 401
            unauth_edit = await client.post(
                f"/api/v1/trips/{trip_id}/brief",
                json={
                    "expected_base_version": 1,
                    "brief": brief_rogue,
                    "command_id": str(uuid.uuid4()),
                },
            )
            assert unauth_edit.status_code == 401

            # 4. Cross-owner brief edit -> 403 Forbidden with zero mutation
            cross_edit = await client.post(
                f"/api/v1/trips/{trip_id}/brief",
                headers={"Authorization": f"Bearer {other_token}"},
                json={
                    "expected_base_version": 1,
                    "brief": brief_rogue,
                    "command_id": str(uuid.uuid4()),
                },
            )
            assert cross_edit.status_code == 403, cross_edit.text

            async with session_factory() as session:
                trip_row = await session.get(TripModel, trip_id)
                assert trip_row is not None
                assert trip_row.owner_id == owner_id
                assert trip_row.current_version == 1
                versions = (
                    await session.execute(
                        select(TripVersionModel)
                        .where(TripVersionModel.trip_id == trip_id)
                        .order_by(TripVersionModel.version)
                    )
                ).scalars().all()
                assert len(versions) == 1
                assert versions[0].brief_json["destinations"][0]["name"] == "Mysuru"

            # 5. Missing trip brief edit -> 404 Not Found
            missing_edit = await client.post(
                f"/api/v1/trips/{uuid.uuid4()}/brief",
                headers={"Authorization": f"Bearer {owner_token}"},
                json={
                    "expected_base_version": 1,
                    "brief": brief_v2,
                    "command_id": str(uuid.uuid4()),
                },
            )
            assert missing_edit.status_code == 404

            # 6. Valid owner brief edit -> 200 OK, advances to v2
            edit_command_id = uuid.uuid4()
            valid_edit = await client.post(
                f"/api/v1/trips/{trip_id}/brief",
                headers={"Authorization": f"Bearer {owner_token}"},
                json={
                    "expected_base_version": 1,
                    "brief": brief_v2,
                    "command_id": str(edit_command_id),
                },
            )
            assert valid_edit.status_code == 200, valid_edit.text
            edited = valid_edit.json()
            assert edited["current_version"] == 2
            assert edited["brief"]["destinations"][0]["name"] == "Ooty"

            # 7. Stale version rejection -> 409 Conflict, no mutation
            stale_edit = await client.post(
                f"/api/v1/trips/{trip_id}/brief",
                headers={"Authorization": f"Bearer {owner_token}"},
                json={
                    "expected_base_version": 1,
                    "brief": brief_rogue,
                    "command_id": str(uuid.uuid4()),
                },
            )
            assert stale_edit.status_code == 409, stale_edit.text

            # 8. Command-ID replay -> 200 OK returning v2 idempotently without new version row
            replay_edit = await client.post(
                f"/api/v1/trips/{trip_id}/brief",
                headers={"Authorization": f"Bearer {owner_token}"},
                json={
                    "expected_base_version": 1,
                    "brief": brief_v2,
                    "command_id": str(edit_command_id),
                },
            )
            assert replay_edit.status_code == 200, replay_edit.text
            replayed = replay_edit.json()
            assert replayed["current_version"] == 2
            assert replayed["brief"]["destinations"][0]["name"] == "Ooty"

            async with session_factory() as session:
                versions_after = (
                    await session.execute(
                        select(TripVersionModel)
                        .where(TripVersionModel.trip_id == trip_id)
                        .order_by(TripVersionModel.version)
                    )
                ).scalars().all()
                assert [v.version for v in versions_after] == [1, 2]
                assert versions_after[1].brief_json["destinations"][0]["name"] == "Ooty"

            # 9. Same owner starts durable planning via POST /api/v1/trips/{trip_id}/plans -> 202
            plan_resp = await client.post(
                f"/api/v1/trips/{trip_id}/plans",
                headers={
                    "Authorization": f"Bearer {owner_token}",
                    "Idempotency-Key": f"draft-secure-{uuid.uuid4()}",
                },
                json={"workflow": "TRAVEL"},
            )
            assert plan_resp.status_code == 202, plan_resp.text
            plan_body = plan_resp.json()
            execution_id = uuid.UUID(plan_body["job_id"])
            assert plan_body["status"] == "QUEUED"
            assert plan_body["status_url"] == f"/api/v1/jobs/{execution_id}"

            async with session_factory() as session:
                exec_row = await session.get(ExecutionModel, execution_id)
                assert exec_row is not None
                assert exec_row.owner_id == owner_id
                assert exec_row.trip_id == trip_id
                outbox_rows = (
                    await session.execute(
                        select(OutboxEventModel).where(
                            OutboxEventModel.aggregate_id == execution_id
                        )
                    )
                ).scalars().all()
                assert len(outbox_rows) == 1
    finally:
        app.dependency_overrides.clear()
