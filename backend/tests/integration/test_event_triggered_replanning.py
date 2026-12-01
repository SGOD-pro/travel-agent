"""Integration tests for Slice 3: Event-triggered route replanning in PostgreSQL.

Conforms strictly to specification 0007 AC-21:
- Proves on isolated PostgreSQL that one applicable closure triggers one replan.
- Validates typed restriction event processing through existing orchestration and replan services.
- Covers duplicate delivery idempotency.
- Covers stale and expired notices.
- Covers notice expiring before traveler reaches it.
- Covers unrelated geographic notices.
- Covers competing route updates (version mismatch).
- Covers inescapable closures failing closed with INFEASIBLE and zero invented legs.
- Proves detour proposal persistence and traveler HITL approval before route activation.
- Streams detection, replan start, and completion milestones through Slice 1 reader.
"""

from __future__ import annotations

import socket
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from contracts.routing import (
    OptimizedRoute,
    Point,
    RestrictionType,
    RoadRestrictionEvent,
    RouteLegOutput,
    RouteStatus,
    ScheduledStopOutput,
    SolverStatus,
    StopType,
)
from contracts.trips import TransportMode
from functions.api.models import TripModel, TripVersionModel
from functions.orchestrator.execution.job_events import (
    JobEventModel,
    get_job_events,
    record_job_event,
    stream_job_events,
)
from functions.orchestrator.execution.models import (
    ExecutionModel,
    TravelerQuestionModel,
)
from functions.orchestrator.hitl.service import StaleContextError
from functions.orchestrator.routing.models import RouteModel
from functions.orchestrator.routing.repository import RouteRepository
from functions.route_optimizer.event_replan import EventTriggeredReplanService
from functions.route_optimizer.fixtures import MockValhallaClient
from functions.route_optimizer.valhalla import ValhallaRoutingError

_orig_getaddrinfo = socket.getaddrinfo
_dns_cache: dict[tuple[Any, ...], Any] = {
    ("pg-070905-cloud-postgress-db.d.aivencloud.com", 20266): [
        (
            socket.AddressFamily.AF_INET,
            socket.SocketKind.SOCK_STREAM,
            6,
            "",
            ("139.59.42.218", 20266),
        )
    ],
    ("pg-070905-cloud-postgress-db.d.aivencloud.com", "20266"): [
        (
            socket.AddressFamily.AF_INET,
            socket.SocketKind.SOCK_STREAM,
            6,
            "",
            ("139.59.42.218", 20266),
        )
    ],
}


def _resilient_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
    key = (host, port)
    if key in _dns_cache:
        return _dns_cache[key]
    last_err: Exception | None = None
    for _ in range(5):
        try:
            res = _orig_getaddrinfo(host, port, *args, **kwargs)
            _dns_cache[key] = res
            return res
        except socket.gaierror as e:
            last_err = e
            time.sleep(0.3)
    if key in _dns_cache:
        return _dns_cache[key]
    if last_err:
        raise last_err
    raise socket.gaierror(-5, "No address associated with hostname")


socket.getaddrinfo = _resilient_getaddrinfo


async def _setup_trip_and_baseline_route(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    owner_id: uuid.UUID,
    trip_id: uuid.UUID,
    exec_id: uuid.UUID,
    base_time: datetime,
) -> tuple[uuid.UUID, list[uuid.UUID], list[ScheduledStopOutput], list[RouteLegOutput]]:
    """Seeds TripModel, ExecutionModel, and baseline 3-stop route in PostgreSQL."""
    stop_0_id = uuid.uuid4()
    stop_1_id = uuid.uuid4()
    stop_2_id = uuid.uuid4()

    loc_origin = Point(latitude=22.5448, longitude=88.3426)  # Victoria Memorial
    loc_mid = Point(latitude=22.5579, longitude=88.3511)  # Indian Museum
    loc_dest = Point(latitude=22.5850, longitude=88.3420)  # Howrah Station

    stops_v1 = [
        ScheduledStopOutput(
            id=stop_0_id,
            stop_id=stop_0_id,
            stop_order=0,
            name="Victoria Memorial",
            location=loc_origin,
            stop_type=StopType.ORIGIN,
            planned_arrival_at=base_time,
            planned_departure_at=base_time,
            dwell_seconds=0,
            is_completed=True,
            is_must_visit=True,
        ),
        ScheduledStopOutput(
            id=stop_1_id,
            stop_id=stop_1_id,
            stop_order=1,
            name="Indian Museum",
            location=loc_mid,
            stop_type=StopType.DESTINATION,
            planned_arrival_at=base_time + timedelta(minutes=30),
            planned_departure_at=base_time + timedelta(minutes=90),
            dwell_seconds=3600,
            is_completed=True,
            is_must_visit=True,
        ),
        ScheduledStopOutput(
            id=stop_2_id,
            stop_id=stop_2_id,
            stop_order=2,
            name="Howrah Station",
            location=loc_dest,
            stop_type=StopType.DESTINATION,
            planned_arrival_at=base_time + timedelta(minutes=120),
            planned_departure_at=base_time + timedelta(minutes=150),
            dwell_seconds=1800,
            is_completed=False,
            is_must_visit=True,
        ),
    ]

    legs_v1 = [
        RouteLegOutput(
            id=uuid.uuid4(),
            leg_order=0,
            from_stop_id=stop_0_id,
            to_stop_id=stop_1_id,
            from_stop_name="Victoria Memorial",
            to_stop_name="Indian Museum",
            transport_mode=TransportMode.CAR_PETROL,
            departure_at=base_time,
            arrival_at=base_time + timedelta(minutes=30),
            distance_m=2500,
            travel_seconds=1800,
            geometry={
                "type": "LineString",
                "coordinates": [[88.3426, 22.5448], [88.3470, 22.5510], [88.3511, 22.5579]],
            },
        ),
        RouteLegOutput(
            id=uuid.uuid4(),
            leg_order=1,
            from_stop_id=stop_1_id,
            to_stop_id=stop_2_id,
            from_stop_name="Indian Museum",
            to_stop_name="Howrah Station",
            transport_mode=TransportMode.CAR_PETROL,
            departure_at=base_time + timedelta(minutes=90),
            arrival_at=base_time + timedelta(minutes=120),
            distance_m=4500,
            travel_seconds=1800,
            geometry={
                "type": "LineString",
                "coordinates": [[88.3511, 22.5579], [88.3465, 22.5715], [88.3420, 22.5850]],
            },
        ),
    ]

    opt_v1 = OptimizedRoute(
        id=uuid.uuid4(),
        owner_id=owner_id,
        trip_id=trip_id,
        execution_id=exec_id,
        route_version=1,
        status=RouteStatus.FEASIBLE,
        solver_status=SolverStatus.OPTIMAL,
        departure_at=base_time,
        stops=stops_v1,
        legs=legs_v1,
        total_distance_m=7000,
        total_travel_seconds=3600,
    )

    async with session_factory() as session:
        trip = TripModel(
            id=trip_id,
            owner_id=owner_id,
            current_version=1,
            state="published",
            created_at=base_time,
            updated_at=base_time,
        )
        ver = TripVersionModel(
            trip_id=trip_id,
            version=1,
            brief_json={
                "origin_name": "Victoria Memorial",
                "origin_lat": 22.5448,
                "origin_lng": 88.3426,
                "destinations": [
                    {
                        "name": "Howrah Station",
                        "latitude": 22.5850,
                        "longitude": 88.3420,
                    }
                ],
                "start_date": "2026-10-24",
                "end_date": "2026-10-24",
            },
            schema_version=1,
            command_id=uuid.uuid4(),
            created_at=base_time,
        )
        execution = ExecutionModel(
            id=exec_id,
            owner_id=owner_id,
            trip_id=trip_id,
            workflow="TRAVEL",
            status="RUNNING",
            context_version=1,
            deadline_at=datetime.now(UTC) + timedelta(hours=24),
            budget={},
            created_at=base_time,
            updated_at=base_time,
        )
        session.add(trip)
        session.add(ver)
        session.add(execution)
        await session.flush()

        repo = RouteRepository(session)
        route_row = await repo.save_route(
            opt_v1,
            owner_id=owner_id,
            trip_id=trip_id,
            execution_id=exec_id,
            route_version=1,
        )
        trip.current_route_id = route_row.id
        await session.commit()

        completed_ids = [s.id for s in route_row.stops if s.stop_order in (0, 1)]

    return route_row.id, completed_ids, stops_v1, legs_v1


@pytest.mark.asyncio
class TestEventTriggeredReplanningPostgres:
    """Proves AC-21 event-triggered replanning behaviors on PostgreSQL."""

    async def test_applicable_road_closure_triggers_replan_and_hitl_approval(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Assertion 1: Verified active closure triggers detour proposal, HITL pause, and approval activation."""
        owner_id = uuid.uuid4()
        trip_id = uuid.uuid4()
        exec_id = uuid.uuid4()
        base_time = datetime(2026, 10, 24, 9, 0, tzinfo=UTC)

        base_route_id, completed_ids, stops, legs = await _setup_trip_and_baseline_route(
            session_factory,
            owner_id=owner_id,
            trip_id=trip_id,
            exec_id=exec_id,
            base_time=base_time,
        )

        # Traveler completed Stop 0 and Stop 1; current location is near Indian Museum departing at 10:30 UTC
        curr_loc = Point(latitude=22.5580, longitude=88.3510)
        curr_time = base_time + timedelta(minutes=90)  # 10:30 UTC

        # Road closure polygon intersecting Leg 1 midpoint (88.3465, 22.5715)
        # Active between 10:00 UTC and 14:00 UTC (overlaps Leg 1 traversal 10:30 - 11:00 UTC)
        closure_poly = {
            "type": "Polygon",
            "coordinates": [
                [
                    [88.345, 22.570],
                    [88.348, 22.570],
                    [88.348, 22.573],
                    [88.345, 22.573],
                    [88.345, 22.570],
                ]
            ],
        }

        closure_event = RoadRestrictionEvent(
            event_id=uuid.uuid4(),
            claim_id=None,
            restriction_type=RestrictionType.ROAD_CLOSURE,
            geometry=closure_poly,
            authority_domain="traffic.wb.gov.in",
            is_verified=True,
            is_active=True,
            effective_start=curr_time - timedelta(minutes=30),
            effective_end=curr_time + timedelta(hours=3),
            published_at=curr_time - timedelta(minutes=15),
            applicable_modes=[TransportMode.CAR_PETROL, "driving"],
            description="Emergency water main repair near Central Avenue",
            route_id=base_route_id,
            expected_route_version=1,
        )

        valhalla_mock = MockValhallaClient()
        service = EventTriggeredReplanService(valhalla_client=valhalla_mock)

        # 1. Process restriction event
        async with session_factory() as session:
            result = await service.process_restriction_event(
                session,
                event=closure_event,
                execution_id=exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                current_location=curr_loc,
                completed_stop_ids=completed_ids,
                current_time=curr_time,
                require_traveler_approval=True,
            )
            await session.commit()

        # Verification: Detour proposed, waiting for traveler input
        assert result.is_applicable is True
        assert result.status == "WAITING_USER"
        assert result.parent_route_id == base_route_id
        assert result.candidate_route_id is not None
        assert result.question_id is not None
        assert result.detection_delay_ms == 900000.0  # 15 minutes = 900,000 ms

        # Verify candidate route in PostgreSQL
        async with session_factory() as session:
            repo = RouteRepository(session)
            cand_route = await repo.get_route_by_id(result.candidate_route_id, owner_id=owner_id)
            assert cand_route is not None
            assert cand_route.parent_route_id == base_route_id
            assert cand_route.route_version == 2
            assert cand_route.status == "FEASIBLE"
            assert len(cand_route.legs or []) >= 1

            # Verify pending question row
            q_row = (
                await session.execute(
                    select(TravelerQuestionModel).where(
                        TravelerQuestionModel.id == result.question_id
                    )
                )
            ).scalar_one()
            assert q_row.status == "PENDING"
            assert q_row.question_type == "CHOICE"
            assert "choices" in q_row.validation_rules

            # Verify execution status
            exec_row = (
                await session.execute(
                    select(ExecutionModel).where(ExecutionModel.id == exec_id)
                )
            ).scalar_one()
            assert exec_row.status == "WAITING_USER"

        # 2. Traveler approves detour via HITL flow
        async with session_factory() as session:
            approval_res = await service.submit_replan_approval(
                session,
                question_id=result.question_id,
                caller_id=owner_id,
                decision="APPROVE",
            )
            await session.commit()

        assert approval_res.status == "APPROVED"
        assert approval_res.active_route_id == result.candidate_route_id
        assert approval_res.active_route_version == 2

        # Verify TripModel updated to point to candidate route as active
        async with session_factory() as session:
            trip_row = (
                await session.execute(
                    select(TripModel).where(TripModel.id == trip_id)
                )
            ).scalar_one()
            assert trip_row.current_route_id == result.candidate_route_id
            assert trip_row.current_version == 2

            exec_row = (
                await session.execute(
                    select(ExecutionModel).where(ExecutionModel.id == exec_id)
                )
            ).scalar_one()
            assert exec_row.status == "SUCCEEDED"

        # 3. Verify event stream through Slice 1 reader
        streamed_events: list[JobEventModel] = []
        async for evt in stream_job_events(
            session_factory,
            execution_id=exec_id,
            owner_id=owner_id,
            start_cursor=0,
            timeout_seconds=5.0,
        ):
            streamed_events.append(evt)

        event_types = [e.event_type for e in streamed_events]
        assert "RESTRICTION_DETECTED" in event_types
        assert "REPLAN_STARTED" in event_types
        assert "REPLAN_PROPOSED" in event_types
        assert "QUESTION_ASKED" in event_types
        assert "QUESTION_ANSWERED" in event_types
        assert "ROUTE_REPLANNED" in event_types
        assert "EXECUTION_SUCCEEDED" in event_types

        # Milestone payload assertions
        det_evt = next(e for e in streamed_events if e.event_type == "RESTRICTION_DETECTED")
        assert det_evt.safe_payload["affected_leg_order"] == 1
        assert det_evt.safe_payload["spatial_intersection"] is True

        rep_evt = next(e for e in streamed_events if e.event_type == "ROUTE_REPLANNED")
        assert rep_evt.safe_payload["decision"] == "APPROVE"
        assert rep_evt.safe_payload["active_route_id"] == str(result.candidate_route_id)

    async def test_duplicate_delivery_idempotent_no_duplicate_replan(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Assertion 2: Duplicate delivery of same event_id is idempotent with zero duplicate replans."""
        owner_id = uuid.uuid4()
        trip_id = uuid.uuid4()
        exec_id = uuid.uuid4()
        base_time = datetime(2026, 10, 24, 9, 0, tzinfo=UTC)

        base_route_id, completed_ids, _, _ = await _setup_trip_and_baseline_route(
            session_factory,
            owner_id=owner_id,
            trip_id=trip_id,
            exec_id=exec_id,
            base_time=base_time,
        )

        curr_loc = Point(latitude=22.5580, longitude=88.3510)
        curr_time = base_time + timedelta(minutes=90)

        shared_event_id = uuid.uuid4()
        closure_poly = {
            "type": "Polygon",
            "coordinates": [
                [[88.345, 22.570], [88.348, 22.570], [88.348, 22.573], [88.345, 22.573], [88.345, 22.570]]
            ],
        }

        closure_event = RoadRestrictionEvent(
            event_id=shared_event_id,
            claim_id=None,
            restriction_type=RestrictionType.ROAD_CLOSURE,
            geometry=closure_poly,
            is_verified=True,
            is_active=True,
            effective_start=curr_time - timedelta(minutes=30),
            effective_end=curr_time + timedelta(hours=3),
            published_at=curr_time,
            applicable_modes=[TransportMode.CAR_PETROL],
            route_id=base_route_id,
            expected_route_version=1,
        )

        service = EventTriggeredReplanService(valhalla_client=MockValhallaClient())

        # First delivery
        async with session_factory() as session:
            res1 = await service.process_restriction_event(
                session,
                event=closure_event,
                execution_id=exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                current_location=curr_loc,
                completed_stop_ids=completed_ids,
                current_time=curr_time,
            )
            await session.commit()
        assert res1.is_applicable is True
        assert res1.is_duplicate is False

        # Duplicate delivery with identical event_id
        async with session_factory() as session:
            res2 = await service.process_restriction_event(
                session,
                event=closure_event,
                execution_id=exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                current_location=curr_loc,
                completed_stop_ids=completed_ids,
                current_time=curr_time,
            )
            await session.commit()
        assert res2.status == "DUPLICATE_DELIVERY"
        assert res2.is_duplicate is True

        # Verify only 1 candidate route was created
        async with session_factory() as session:
            routes = list(
                (
                    await session.execute(
                        select(RouteModel).where(RouteModel.parent_route_id == base_route_id)
                    )
                ).scalars().all()
            )
            assert len(routes) == 1

    async def test_stale_and_expired_notice_ignored_without_replan(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Assertion 3: Expired or stale notices are ignored safely without triggering route replan."""
        owner_id = uuid.uuid4()
        trip_id = uuid.uuid4()
        exec_id = uuid.uuid4()
        base_time = datetime(2026, 10, 24, 9, 0, tzinfo=UTC)

        base_route_id, completed_ids, _, _ = await _setup_trip_and_baseline_route(
            session_factory,
            owner_id=owner_id,
            trip_id=trip_id,
            exec_id=exec_id,
            base_time=base_time,
        )

        curr_loc = Point(latitude=22.5580, longitude=88.3510)
        curr_time = base_time + timedelta(minutes=90)

        closure_poly = {
            "type": "Polygon",
            "coordinates": [
                [[88.345, 22.570], [88.348, 22.570], [88.348, 22.573], [88.345, 22.573], [88.345, 22.570]]
            ],
        }

        # Restriction that ended 2 hours before current time
        expired_event = RoadRestrictionEvent(
            event_id=uuid.uuid4(),
            restriction_type=RestrictionType.ROAD_CLOSURE,
            geometry=closure_poly,
            is_verified=True,
            is_active=True,
            effective_start=curr_time - timedelta(hours=6),
            effective_end=curr_time - timedelta(hours=2),
            published_at=curr_time - timedelta(hours=8),
            applicable_modes=[TransportMode.CAR_PETROL],
            route_id=base_route_id,
            expected_route_version=1,
        )

        service = EventTriggeredReplanService(valhalla_client=MockValhallaClient())

        async with session_factory() as session:
            result = await service.process_restriction_event(
                session,
                event=expired_event,
                execution_id=exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                current_location=curr_loc,
                completed_stop_ids=completed_ids,
                current_time=curr_time,
            )
            await session.commit()

        assert result.is_applicable is False
        assert result.status == "EXPIRED_NOTICE"

        # Verify zero candidate routes created
        async with session_factory() as session:
            routes = list(
                (
                    await session.execute(
                        select(RouteModel).where(RouteModel.parent_route_id == base_route_id)
                    )
                ).scalars().all()
            )
            assert len(routes) == 0

    async def test_unrelated_geographic_notice_ignored(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Assertion 4: Notices located far outside the remaining route are ignored as unrelated."""
        owner_id = uuid.uuid4()
        trip_id = uuid.uuid4()
        exec_id = uuid.uuid4()
        base_time = datetime(2026, 10, 24, 9, 0, tzinfo=UTC)

        base_route_id, completed_ids, _, _ = await _setup_trip_and_baseline_route(
            session_factory,
            owner_id=owner_id,
            trip_id=trip_id,
            exec_id=exec_id,
            base_time=base_time,
        )

        curr_loc = Point(latitude=22.5580, longitude=88.3510)
        curr_time = base_time + timedelta(minutes=90)

        # Polygon located in Delhi (lat ~28.6, lon ~77.2)
        delhi_poly = {
            "type": "Polygon",
            "coordinates": [
                [[77.20, 28.60], [77.22, 28.60], [77.22, 28.62], [77.20, 28.62], [77.20, 28.60]]
            ],
        }

        unrelated_event = RoadRestrictionEvent(
            event_id=uuid.uuid4(),
            restriction_type=RestrictionType.ROAD_CLOSURE,
            geometry=delhi_poly,
            is_verified=True,
            is_active=True,
            effective_start=curr_time - timedelta(hours=1),
            effective_end=curr_time + timedelta(hours=5),
            published_at=curr_time,
            applicable_modes=[TransportMode.CAR_PETROL],
            route_id=base_route_id,
            expected_route_version=1,
        )

        service = EventTriggeredReplanService(valhalla_client=MockValhallaClient())

        async with session_factory() as session:
            result = await service.process_restriction_event(
                session,
                event=unrelated_event,
                execution_id=exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                current_location=curr_loc,
                completed_stop_ids=completed_ids,
                current_time=curr_time,
            )
            await session.commit()

        assert result.is_applicable is False
        assert result.status == "UNRELATED_GEOMETRY"

    async def test_notice_expiring_before_traveler_arrival_ignored(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Assertion 5: Closure intersecting route geometry but expiring before traveler reaches it is ignored."""
        owner_id = uuid.uuid4()
        trip_id = uuid.uuid4()
        exec_id = uuid.uuid4()
        base_time = datetime(2026, 10, 24, 9, 0, tzinfo=UTC)

        base_route_id, completed_ids, _, _ = await _setup_trip_and_baseline_route(
            session_factory,
            owner_id=owner_id,
            trip_id=trip_id,
            exec_id=exec_id,
            base_time=base_time,
        )

        curr_loc = Point(latitude=22.5580, longitude=88.3510)
        curr_time = base_time + timedelta(minutes=30)  # 09:30 UTC

        # Leg 1 departs at 10:30 UTC. Restriction is active now (09:00 - 10:00 UTC) but ends before departure (10:30 UTC)
        closure_poly = {
            "type": "Polygon",
            "coordinates": [
                [[88.345, 22.570], [88.348, 22.570], [88.348, 22.573], [88.345, 22.573], [88.345, 22.570]]
            ],
        }

        early_expiry_event = RoadRestrictionEvent(
            event_id=uuid.uuid4(),
            claim_id=None,
            restriction_type=RestrictionType.ROAD_CLOSURE,
            geometry=closure_poly,
            is_verified=True,
            is_active=True,
            effective_start=base_time,
            effective_end=base_time + timedelta(minutes=60),  # Ended at 10:00 UTC (before 10:30 departure)
            published_at=base_time - timedelta(minutes=15),
            applicable_modes=[TransportMode.CAR_PETROL],
            route_id=base_route_id,
            expected_route_version=1,
        )

        service = EventTriggeredReplanService(valhalla_client=MockValhallaClient())

        async with session_factory() as session:
            result = await service.process_restriction_event(
                session,
                event=early_expiry_event,
                execution_id=exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                current_location=curr_loc,
                completed_stop_ids=completed_ids,
                current_time=curr_time,
            )
            await session.commit()

        assert result.is_applicable is False
        assert result.status == "EXPIRED_BEFORE_ARRIVAL"

    async def test_competing_route_update_rejected_on_version_mismatch(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Assertion 6: Restriction formulated against an older route version is rejected on version conflict."""
        owner_id = uuid.uuid4()
        trip_id = uuid.uuid4()
        exec_id = uuid.uuid4()
        base_time = datetime(2026, 10, 24, 9, 0, tzinfo=UTC)

        base_route_id, completed_ids, _, _ = await _setup_trip_and_baseline_route(
            session_factory,
            owner_id=owner_id,
            trip_id=trip_id,
            exec_id=exec_id,
            base_time=base_time,
        )

        curr_loc = Point(latitude=22.5580, longitude=88.3510)
        curr_time = base_time + timedelta(minutes=90)

        # Suppose route already advanced to version 2 concurrently
        async with session_factory() as session:
            r_row = (await session.execute(select(RouteModel).where(RouteModel.id == base_route_id))).scalar_one()
            r_row.route_version = 2
            await session.commit()

        closure_poly = {
            "type": "Polygon",
            "coordinates": [
                [[88.345, 22.570], [88.348, 22.570], [88.348, 22.573], [88.345, 22.573], [88.345, 22.570]]
            ],
        }

        stale_version_event = RoadRestrictionEvent(
            event_id=uuid.uuid4(),
            restriction_type=RestrictionType.ROAD_CLOSURE,
            geometry=closure_poly,
            is_verified=True,
            is_active=True,
            effective_start=curr_time - timedelta(minutes=30),
            effective_end=curr_time + timedelta(hours=3),
            published_at=curr_time,
            applicable_modes=[TransportMode.CAR_PETROL],
            route_id=base_route_id,
            expected_route_version=1,  # Mismatch: route is version 2
        )

        service = EventTriggeredReplanService(valhalla_client=MockValhallaClient())

        async with session_factory() as session:
            result = await service.process_restriction_event(
                session,
                event=stale_version_event,
                execution_id=exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                current_location=curr_loc,
                completed_stop_ids=completed_ids,
                current_time=curr_time,
            )
            await session.commit()

        assert result.is_applicable is False
        assert result.status == "ROUTE_VERSION_MISMATCH"

    async def test_inescapable_closure_fails_closed_infeasible_without_invented_legs(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Assertion 7: Inescapable closure fails closed with INFEASIBLE and zero invented legs."""
        owner_id = uuid.uuid4()
        trip_id = uuid.uuid4()
        exec_id = uuid.uuid4()
        base_time = datetime(2026, 10, 24, 9, 0, tzinfo=UTC)

        base_route_id, completed_ids, _, _ = await _setup_trip_and_baseline_route(
            session_factory,
            owner_id=owner_id,
            trip_id=trip_id,
            exec_id=exec_id,
            base_time=base_time,
        )

        curr_loc = Point(latitude=22.5580, longitude=88.3510)
        curr_time = base_time + timedelta(minutes=90)

        # Box enclosing Howrah Station (88.3420, 22.5850)
        inescapable_poly = {
            "type": "Polygon",
            "coordinates": [
                [[88.339, 22.582], [88.345, 22.582], [88.345, 22.588], [88.339, 22.588], [88.339, 22.582]]
            ],
        }

        inescapable_event = RoadRestrictionEvent(
            event_id=uuid.uuid4(),
            claim_id=None,
            restriction_type=RestrictionType.ROAD_CLOSURE,
            geometry=inescapable_poly,
            is_verified=True,
            is_active=True,
            effective_start=curr_time - timedelta(minutes=30),
            effective_end=curr_time + timedelta(hours=3),
            published_at=curr_time,
            applicable_modes=[TransportMode.CAR_PETROL],
            route_id=base_route_id,
            expected_route_version=1,
        )

        # Simulate routing engine unable to find any bypass path to destination
        valhalla_mock = MockValhallaClient()
        orig_route = valhalla_mock.route

        async def _mock_route_with_infeasible(
            locations: list[Point],
            mode: TransportMode | str | None = None,
            exclude_polygons: list[list[list[float]]] | None = None,
        ) -> Any:
            if exclude_polygons:
                raise ValhallaRoutingError(
                    status_code=442, message="No path could be found for input"
                )
            mode_val = TransportMode(mode) if isinstance(mode, str) else (mode or TransportMode.CAR_PETROL)
            return await orig_route(locations, mode=mode_val, exclude_polygons=exclude_polygons)

        valhalla_mock.route = _mock_route_with_infeasible  # type: ignore[assignment]

        service = EventTriggeredReplanService(valhalla_client=valhalla_mock)

        async with session_factory() as session:
            result = await service.process_restriction_event(
                session,
                event=inescapable_event,
                execution_id=exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                current_location=curr_loc,
                completed_stop_ids=completed_ids,
                current_time=curr_time,
            )
            await session.commit()

        assert result.status == "INFEASIBLE"
        assert result.is_applicable is True
        assert result.candidate_route_id is not None

        # Verify candidate route has status INFEASIBLE and preserves completed legs without invented legs
        async with session_factory() as session:
            repo = RouteRepository(session)
            infeasible_route = await repo.get_route_by_id(
                result.candidate_route_id, owner_id=owner_id
            )
            assert infeasible_route is not None
            assert infeasible_route.status == "INFEASIBLE"
            assert infeasible_route.legs == []
            assert infeasible_route.parent_route_id == base_route_id
            assert infeasible_route.route_version == 2

            # Historical completed stops are preserved
            completed_stops = [s for s in (infeasible_route.stops or []) if s.is_completed]
            assert len(completed_stops) >= 1

            # Dropped/blocked destination is recorded with skip reason
            dropped_dest = next(
                s
                for s in (infeasible_route.stops or [])
                if s.name == "Howrah Station" and s.is_skipped
            )
            assert dropped_dest.is_skipped is True
            assert "road closure" in str(dropped_dest.skip_reason).lower() or "unreachable" in str(dropped_dest.skip_reason).lower() or "infeasible" in str(dropped_dest.skip_reason).lower()

    async def test_traveler_rejection_preserves_original_route(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Assertion 8: Traveler rejecting proposed detour preserves the original active route."""
        owner_id = uuid.uuid4()
        trip_id = uuid.uuid4()
        exec_id = uuid.uuid4()
        base_time = datetime(2026, 10, 24, 9, 0, tzinfo=UTC)

        base_route_id, completed_ids, _, _ = await _setup_trip_and_baseline_route(
            session_factory,
            owner_id=owner_id,
            trip_id=trip_id,
            exec_id=exec_id,
            base_time=base_time,
        )

        curr_loc = Point(latitude=22.5580, longitude=88.3510)
        curr_time = base_time + timedelta(minutes=90)

        closure_poly = {
            "type": "Polygon",
            "coordinates": [
                [[88.345, 22.570], [88.348, 22.570], [88.348, 22.573], [88.345, 22.573], [88.345, 22.570]]
            ],
        }

        closure_event = RoadRestrictionEvent(
            event_id=uuid.uuid4(),
            claim_id=None,
            restriction_type=RestrictionType.ROAD_CLOSURE,
            geometry=closure_poly,
            is_verified=True,
            is_active=True,
            effective_start=curr_time - timedelta(minutes=30),
            effective_end=curr_time + timedelta(hours=3),
            published_at=curr_time,
            applicable_modes=[TransportMode.CAR_PETROL],
            route_id=base_route_id,
            expected_route_version=1,
        )

        service = EventTriggeredReplanService(valhalla_client=MockValhallaClient())

        # Propose detour
        async with session_factory() as session:
            res = await service.process_restriction_event(
                session,
                event=closure_event,
                execution_id=exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                current_location=curr_loc,
                completed_stop_ids=completed_ids,
                current_time=curr_time,
                require_traveler_approval=True,
            )
            await session.commit()

        assert res.question_id is not None

        # Traveler rejects detour
        async with session_factory() as session:
            approval_res = await service.submit_replan_approval(
                session,
                question_id=res.question_id,
                caller_id=owner_id,
                decision="REJECT",
            )
            await session.commit()

        assert approval_res.status == "REJECTED"
        assert approval_res.active_route_id == base_route_id

        # Verify TripModel still points to baseline route
        async with session_factory() as session:
            trip_row = (
                await session.execute(
                    select(TripModel).where(TripModel.id == trip_id)
                )
            ).scalar_one()
            assert trip_row.current_route_id == base_route_id
            assert trip_row.current_version == 2

    async def test_streaming_observes_restriction_and_replan_start_while_provider_open(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Regression 1: Separate reader observes committed RESTRICTION_DETECTED & REPLAN_STARTED while provider call is held open."""
        import asyncio

        owner_id = uuid.uuid4()
        trip_id = uuid.uuid4()
        exec_id = uuid.uuid4()
        base_time = datetime(2026, 10, 24, 9, 0, tzinfo=UTC)

        base_route_id, completed_ids, _, _ = await _setup_trip_and_baseline_route(
            session_factory,
            owner_id=owner_id,
            trip_id=trip_id,
            exec_id=exec_id,
            base_time=base_time,
        )

        curr_loc = Point(latitude=22.5580, longitude=88.3510)
        curr_time = base_time + timedelta(minutes=90)
        closure_poly = {
            "type": "Polygon",
            "coordinates": [
                [[88.345, 22.570], [88.348, 22.570], [88.348, 22.573], [88.345, 22.573], [88.345, 22.570]]
            ],
        }
        closure_event = RoadRestrictionEvent(
            event_id=uuid.uuid4(),
            claim_id=None,
            restriction_type=RestrictionType.ROAD_CLOSURE,
            geometry=closure_poly,
            is_verified=True,
            is_active=True,
            effective_start=curr_time - timedelta(minutes=30),
            effective_end=curr_time + timedelta(hours=3),
            published_at=curr_time - timedelta(minutes=5),
            applicable_modes=[TransportMode.CAR_PETROL],
            route_id=base_route_id,
            expected_route_version=1,
        )

        provider_entered = asyncio.Event()
        release_provider = asyncio.Event()
        valhalla_mock = MockValhallaClient()
        orig_route = valhalla_mock.route

        async def _held_open_route(
            locations: list[Point],
            mode: TransportMode | str | None = None,
            exclude_polygons: list[list[list[float]]] | None = None,
        ) -> Any:
            provider_entered.set()
            await release_provider.wait()
            mode_val = TransportMode(mode) if isinstance(mode, str) else (mode or TransportMode.CAR_PETROL)
            return await orig_route(locations, mode=mode_val, exclude_polygons=exclude_polygons)

        valhalla_mock.route = _held_open_route  # type: ignore[assignment]
        service = EventTriggeredReplanService(valhalla_client=valhalla_mock)

        async def _run_replan() -> Any:
            async with session_factory() as session:
                res = await service.process_restriction_event(
                    session,
                    event=closure_event,
                    execution_id=exec_id,
                    owner_id=owner_id,
                    trip_id=trip_id,
                    current_location=curr_loc,
                    completed_stop_ids=completed_ids,
                    current_time=curr_time,
                    require_traveler_approval=True,
                )
                await session.commit()
                return res

        replan_task = asyncio.create_task(_run_replan())
        await asyncio.wait_for(provider_entered.wait(), timeout=10.0)

        # While provider call is held open, separate reader must observe committed events
        async with session_factory() as reader_session:
            events, _ = await get_job_events(
                reader_session, execution_id=exec_id, owner_id=owner_id, cursor=0
            )
            types_seen = [e.event_type for e in events]
            assert "RESTRICTION_DETECTED" in types_seen
            assert "REPLAN_STARTED" in types_seen
            assert "REPLAN_PROPOSED" not in types_seen

            # Verify DB row locks were released before external provider call
            locked_exec = (
                await reader_session.execute(
                    select(ExecutionModel).where(ExecutionModel.id == exec_id).with_for_update(nowait=True)
                )
            ).scalar_one()
            assert locked_exec.id == exec_id
            await reader_session.rollback()

        release_provider.set()
        result = await asyncio.wait_for(replan_task, timeout=10.0)
        assert result.status == "WAITING_USER"

        # Duplicate delivery after split still returns DUPLICATE_DELIVERY
        async with session_factory() as session:
            dup_res = await service.process_restriction_event(
                session,
                event=closure_event,
                execution_id=exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                current_location=curr_loc,
                completed_stop_ids=completed_ids,
                current_time=curr_time,
            )
            await session.commit()
        assert dup_res.status == "DUPLICATE_DELIVERY"
        assert dup_res.is_duplicate is True

    async def test_stale_and_duplicate_replan_approval_rejected_atomically(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Regression 2: Changing active route in another TX rejects old approval atomically; duplicate approval does not publish twice."""
        owner_id = uuid.uuid4()
        trip_id = uuid.uuid4()
        exec_id = uuid.uuid4()
        base_time = datetime(2026, 10, 24, 9, 0, tzinfo=UTC)

        base_route_id, completed_ids, stops_v1, legs_v1 = await _setup_trip_and_baseline_route(
            session_factory,
            owner_id=owner_id,
            trip_id=trip_id,
            exec_id=exec_id,
            base_time=base_time,
        )

        curr_loc = Point(latitude=22.5580, longitude=88.3510)
        curr_time = base_time + timedelta(minutes=90)
        closure_poly = {
            "type": "Polygon",
            "coordinates": [
                [[88.345, 22.570], [88.348, 22.570], [88.348, 22.573], [88.345, 22.573], [88.345, 22.570]]
            ],
        }
        closure_event = RoadRestrictionEvent(
            event_id=uuid.uuid4(),
            claim_id=None,
            restriction_type=RestrictionType.ROAD_CLOSURE,
            geometry=closure_poly,
            is_verified=True,
            is_active=True,
            effective_start=curr_time - timedelta(minutes=30),
            effective_end=curr_time + timedelta(hours=3),
            published_at=curr_time,
            applicable_modes=[TransportMode.CAR_PETROL],
            route_id=base_route_id,
            expected_route_version=1,
        )

        service = EventTriggeredReplanService(valhalla_client=MockValhallaClient())

        async with session_factory() as session:
            res = await service.process_restriction_event(
                session,
                event=closure_event,
                execution_id=exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                current_location=curr_loc,
                completed_stop_ids=completed_ids,
                current_time=curr_time,
                require_traveler_approval=True,
            )
            await session.commit()
        assert res.question_id is not None

        # Change active route in another transaction (e.g. route v3)
        new_active_route_id = uuid.uuid4()
        async with session_factory() as session:
            repo = RouteRepository(session)
            opt_v3 = OptimizedRoute(
                id=new_active_route_id,
                owner_id=owner_id,
                trip_id=trip_id,
                execution_id=exec_id,
                route_version=3,
                status=RouteStatus.FEASIBLE,
                solver_status=SolverStatus.OPTIMAL,
                departure_at=base_time,
                stops=stops_v1,
                legs=legs_v1,
                total_distance_m=7000,
                total_travel_seconds=3600,
            )
            await repo.save_route(
                opt_v3,
                owner_id=owner_id,
                trip_id=trip_id,
                execution_id=exec_id,
                route_version=3,
            )
            trip_row = (
                await session.execute(select(TripModel).where(TripModel.id == trip_id))
            ).scalar_one()
            trip_row.current_route_id = new_active_route_id
            await session.commit()

        # Submitting old approval must fail atomically with StaleContextError
        async with session_factory() as session:
            with pytest.raises(StaleContextError):
                await service.submit_replan_approval(
                    session,
                    question_id=res.question_id,
                    caller_id=owner_id,
                    decision="APPROVE",
                )
            await session.rollback()

        # Verify active route is still new_active_route_id and question is still PENDING
        async with session_factory() as session:
            trip_row = (
                await session.execute(select(TripModel).where(TripModel.id == trip_id))
            ).scalar_one()
            assert trip_row.current_route_id == new_active_route_id
            q_row = (
                await session.execute(
                    select(TravelerQuestionModel).where(TravelerQuestionModel.id == res.question_id)
                )
            ).scalar_one()
            assert q_row.status == "PENDING"
            evts, _ = await get_job_events(session, execution_id=exec_id, owner_id=owner_id, cursor=0)
            assert not any(e.event_type == "ROUTE_REPLANNED" for e in evts)

        # Now test duplicate approval idempotency on a fresh trip
        owner_2 = uuid.uuid4()
        trip_2 = uuid.uuid4()
        exec_2 = uuid.uuid4()
        base_2, comp_2, _, _ = await _setup_trip_and_baseline_route(
            session_factory,
            owner_id=owner_2,
            trip_id=trip_2,
            exec_id=exec_2,
            base_time=base_time,
        )
        ev_2 = closure_event.model_copy(update={"event_id": uuid.uuid4(), "route_id": base_2})
        async with session_factory() as session:
            res_2 = await service.process_restriction_event(
                session,
                event=ev_2,
                execution_id=exec_2,
                owner_id=owner_2,
                trip_id=trip_2,
                current_location=curr_loc,
                completed_stop_ids=comp_2,
                current_time=curr_time,
                require_traveler_approval=True,
            )
            await session.commit()
        assert res_2.question_id is not None

        async with session_factory() as session:
            app_1 = await service.submit_replan_approval(
                session, question_id=res_2.question_id, caller_id=owner_2, decision="APPROVE"
            )
            await session.commit()
        assert app_1.is_duplicate is False

        async with session_factory() as session:
            app_2 = await service.submit_replan_approval(
                session, question_id=res_2.question_id, caller_id=owner_2, decision="APPROVE"
            )
            await session.commit()
        assert app_2.is_duplicate is True

        async with session_factory() as session:
            evts_2, _ = await get_job_events(session, execution_id=exec_2, owner_id=owner_2, cursor=0)
            assert sum(1 for e in evts_2 if e.event_type == "ROUTE_REPLANNED") == 1
            assert sum(1 for e in evts_2 if e.event_type == "EXECUTION_SUCCEEDED") == 1

    async def test_in_flight_duplicate_delivery_blocked_by_lease_and_dead_worker_recovered(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """Regression 3: In-flight duplicate delivery starts only one computation; dead worker with expired lease recovers cleanly."""
        import asyncio

        owner_id = uuid.uuid4()
        trip_id = uuid.uuid4()
        exec_id = uuid.uuid4()
        base_time = datetime(2026, 10, 24, 9, 0, tzinfo=UTC)

        base_route_id, completed_ids, _, _ = await _setup_trip_and_baseline_route(
            session_factory,
            owner_id=owner_id,
            trip_id=trip_id,
            exec_id=exec_id,
            base_time=base_time,
        )

        curr_loc = Point(latitude=22.5580, longitude=88.3510)
        curr_time = base_time + timedelta(minutes=90)
        closure_poly = {
            "type": "Polygon",
            "coordinates": [
                [[88.345, 22.570], [88.348, 22.570], [88.348, 22.573], [88.345, 22.573], [88.345, 22.570]]
            ],
        }
        closure_event = RoadRestrictionEvent(
            event_id=uuid.uuid4(),
            claim_id=None,
            restriction_type=RestrictionType.ROAD_CLOSURE,
            geometry=closure_poly,
            is_verified=True,
            is_active=True,
            effective_start=curr_time - timedelta(minutes=30),
            effective_end=curr_time + timedelta(hours=3),
            published_at=curr_time - timedelta(minutes=5),
            applicable_modes=[TransportMode.CAR_PETROL],
            route_id=base_route_id,
            expected_route_version=1,
        )

        provider_entered = asyncio.Event()
        release_provider = asyncio.Event()
        provider_call_count = 0
        valhalla_mock = MockValhallaClient()
        orig_route = valhalla_mock.route

        async def _counted_held_route(
            locations: list[Point],
            mode: TransportMode | str | None = None,
            exclude_polygons: list[list[list[float]]] | None = None,
        ) -> Any:
            nonlocal provider_call_count
            provider_call_count += 1
            provider_entered.set()
            await release_provider.wait()
            mode_val = TransportMode(mode) if isinstance(mode, str) else (mode or TransportMode.CAR_PETROL)
            return await orig_route(locations, mode=mode_val, exclude_polygons=exclude_polygons)

        valhalla_mock.route = _counted_held_route  # type: ignore[assignment]
        service = EventTriggeredReplanService(valhalla_client=valhalla_mock)

        async def _run_first() -> Any:
            async with session_factory() as session:
                res = await service.process_restriction_event(
                    session,
                    event=closure_event,
                    execution_id=exec_id,
                    owner_id=owner_id,
                    trip_id=trip_id,
                    current_location=curr_loc,
                    completed_stop_ids=completed_ids,
                    current_time=curr_time,
                    require_traveler_approval=True,
                )
                await session.commit()
                return res

        first_task = asyncio.create_task(_run_first())
        await asyncio.wait_for(provider_entered.wait(), timeout=10.0)

        # Deliver same restriction again while first Valhalla call is held open
        async with session_factory() as dup_session:
            dup_res = await service.process_restriction_event(
                dup_session,
                event=closure_event,
                execution_id=exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                current_location=curr_loc,
                completed_stop_ids=completed_ids,
                current_time=curr_time,
            )
            await dup_session.commit()
        assert dup_res.status == "IN_FLIGHT_DUPLICATE"
        assert dup_res.is_duplicate is True
        assert provider_call_count == 1

        # Verify lock ordering against a concurrent real event producer
        async with session_factory() as prod_session:
            hb_evt = await record_job_event(
                prod_session,
                execution_id=exec_id,
                event_type="CONCURRENT_PRODUCER_HEARTBEAT",
                safe_payload={"source": "concurrent_producer"},
            )
            await prod_session.commit()
        assert hb_evt.sequence >= 3

        release_provider.set()
        first_res = await asyncio.wait_for(first_task, timeout=10.0)
        assert first_res.status == "WAITING_USER"
        assert provider_call_count == 2  # 2 legs of the single first computation

        # Dead worker recovery: simulate expired lease after Phase 1 committed
        owner_r = uuid.uuid4()
        trip_r = uuid.uuid4()
        exec_r = uuid.uuid4()
        base_r, comp_r, _, _ = await _setup_trip_and_baseline_route(
            session_factory,
            owner_id=owner_r,
            trip_id=trip_r,
            exec_id=exec_r,
            base_time=base_time,
        )
        ev_r = closure_event.model_copy(update={"event_id": uuid.uuid4(), "route_id": base_r})
        async with session_factory() as s:
            await record_job_event(
                s,
                execution_id=exec_r,
                event_type="RESTRICTION_DETECTED",
                safe_payload={"event_id": str(ev_r.event_id)},
            )
            await record_job_event(
                s,
                execution_id=exec_r,
                event_type="REPLAN_STARTED",
                safe_payload={"event_id": str(ev_r.event_id)},
            )
            ex_row = (await s.execute(select(ExecutionModel).where(ExecutionModel.id == exec_r))).scalar_one()
            ex_row.lease_token = uuid.uuid4()
            ex_row.lease_expiry = datetime.now(UTC) - timedelta(seconds=10)
            await s.commit()

        rec_service = EventTriggeredReplanService(valhalla_client=MockValhallaClient())
        async with session_factory() as s:
            rec_res = await rec_service.process_restriction_event(
                s,
                event=ev_r,
                execution_id=exec_r,
                owner_id=owner_r,
                trip_id=trip_r,
                current_location=curr_loc,
                completed_stop_ids=comp_r,
                current_time=curr_time,
                require_traveler_approval=True,
            )
            await s.commit()
        assert rec_res.status == "WAITING_USER"
        assert rec_res.candidate_route_id is not None
