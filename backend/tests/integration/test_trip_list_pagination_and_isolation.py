"""Isolated PostgreSQL integration tests for GET /api/v1/trips pagination, isolation, and resumable job resolution."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from acceptance_keys import TEST_PUBLIC_KEY_PEM, generate_jwt
from config.config import settings
from config.db import get_session
from functions.api.app import app
from functions.api.models import TripModel
from functions.api.repository import SqlAlchemyUnitOfWork
from functions.api.routes.trips import get_uow
from functions.orchestrator.execution.models import ExecutionModel
from middleware.auth import get_current_user


def _make_brief(dest_name: str) -> dict[str, Any]:
    return {
        "origin_name": "Bengaluru",
        "origin_lat": 12.9716,
        "origin_lng": 77.5946,
        "destinations": [
            {
                "name": dest_name,
                "latitude": 12.2958,
                "longitude": 76.6394,
                "stay_days": 2,
            }
        ],
        "timezone": "Asia/Kolkata",
        "adults": 2,
    }


def _configure_env(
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
async def test_trip_list_pagination_owner_isolation_and_resumable_jobs(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_env(monkeypatch, session_factory)

    owner_a = uuid.uuid4()
    owner_b = uuid.uuid4()
    token_a = generate_jwt(sub=owner_a, email="a@swena.internal")
    token_b = generate_jwt(sub=owner_b, email="b@swena.internal")

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Unauthenticated -> 401
            unauth = await client.get("/api/v1/trips")
            assert unauth.status_code == 401

            # 2. Bounded page size validation
            bad_limit = await client.get(
                "/api/v1/trips?limit=51",
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert bad_limit.status_code == 422

            # 3. Create 3 trips for owner_a and 1 trip for owner_b
            t1 = uuid.UUID(
                (
                    await client.post(
                        "/api/v1/trips",
                        headers={"Authorization": f"Bearer {token_a}"},
                        json={"brief": _make_brief("Mysuru")},
                    )
                ).json()["id"]
            )
            t2 = uuid.UUID(
                (
                    await client.post(
                        "/api/v1/trips",
                        headers={"Authorization": f"Bearer {token_a}"},
                        json={"brief": _make_brief("Ooty")},
                    )
                ).json()["id"]
            )
            t3 = uuid.UUID(
                (
                    await client.post(
                        "/api/v1/trips",
                        headers={"Authorization": f"Bearer {token_a}"},
                        json={"brief": _make_brief("Coorg")},
                    )
                ).json()["id"]
            )
            tb = uuid.UUID(
                (
                    await client.post(
                        "/api/v1/trips",
                        headers={"Authorization": f"Bearer {token_b}"},
                        json={"brief": _make_brief("Hampi")},
                    )
                ).json()["id"]
            )

            now = datetime.now(UTC)
            exec_waiting = uuid.uuid4()
            exec_superseded = uuid.uuid4()
            exec_expired = uuid.uuid4()

            async with session_factory() as session:
                # t3: WAITING_USER active execution -> resumable
                session.add(
                    ExecutionModel(
                        id=exec_waiting,
                        owner_id=owner_a,
                        trip_id=t3,
                        workflow="TRAVEL",
                        status="WAITING_USER",
                        context_version=1,
                        deadline_at=now + timedelta(hours=1),
                        created_at=now,
                        updated_at=now,
                    )
                )
                # t2: SUPERSEDED execution + published itinerary -> not resumable, published=True
                session.add(
                    ExecutionModel(
                        id=exec_superseded,
                        owner_id=owner_a,
                        trip_id=t2,
                        workflow="TRAVEL",
                        status="SUPERSEDED",
                        context_version=1,
                        deadline_at=now + timedelta(hours=1),
                        created_at=now,
                        updated_at=now,
                    )
                )
                t2_row = await session.get(TripModel, t2)
                assert t2_row is not None
                t2_row.itinerary_json = {"status": "ready_for_approval", "schedule": {"stops": []}}
                # t1: stale WAITING_USER with expired deadline -> not resumable, latest_job_status=EXPIRED
                session.add(
                    ExecutionModel(
                        id=exec_expired,
                        owner_id=owner_a,
                        trip_id=t1,
                        workflow="TRAVEL",
                        status="WAITING_USER",
                        context_version=1,
                        deadline_at=now - timedelta(minutes=5),
                        created_at=now,
                        updated_at=now,
                    )
                )
                await session.commit()

            # 4. Paginate owner_a trips (limit=2, offset=0 -> t3, t2)
            page1 = await client.get(
                "/api/v1/trips?limit=2&offset=0",
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert page1.status_code == 200, page1.text
            p1 = page1.json()
            assert p1["total"] == 3
            assert p1["limit"] == 2
            assert p1["offset"] == 0
            assert p1["has_more"] is True
            assert [uuid.UUID(item["trip_id"]) for item in p1["items"]] == [t3, t2]

            item_t3, item_t2 = p1["items"]
            assert item_t3["display_label"] == "Bengaluru → Coorg"
            assert uuid.UUID(item_t3["resumable_job_id"]) == exec_waiting
            assert item_t3["resumable_job_status"] == "WAITING_USER"
            assert item_t3["has_published_itinerary"] is False

            assert item_t2["display_label"] == "Bengaluru → Ooty"
            assert item_t2["resumable_job_id"] is None
            assert item_t2["latest_job_status"] == "SUPERSEDED"
            assert item_t2["has_published_itinerary"] is True

            # 5. Page 2 (limit=2, offset=2 -> t1)
            page2 = await client.get(
                "/api/v1/trips?limit=2&offset=2",
                headers={"Authorization": f"Bearer {token_a}"},
            )
            assert page2.status_code == 200
            p2 = page2.json()
            assert p2["total"] == 3
            assert p2["has_more"] is False
            assert len(p2["items"]) == 1
            item_t1 = p2["items"][0]
            assert uuid.UUID(item_t1["trip_id"]) == t1
            assert item_t1["resumable_job_id"] is None
            assert item_t1["latest_job_status"] == "EXPIRED"

            # 6. Owner B only sees tb
            page_b = await client.get(
                "/api/v1/trips",
                headers={"Authorization": f"Bearer {token_b}"},
            )
            assert page_b.status_code == 200
            pb = page_b.json()
            assert pb["total"] == 1
            assert uuid.UUID(pb["items"][0]["trip_id"]) == tb
    finally:
        app.dependency_overrides.clear()
