"""Runs direct Python trace for AC-21 event-triggered route replanning.

Executes end to end flow against acceptance PostgreSQL:
1. Baseline route setup with completed stops.
2. Verified road closure restriction event evaluation and milestone emission.
3. Candidate detour generation and HITL question proposal.
4. Traveler approval submission and route activation.
5. Slice 1 cursor streaming verification.
6. Persists structured trace artifact with detection delay, computation time, route IDs, and HITL result.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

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
from functions.orchestrator.execution.job_events import stream_job_events
from functions.orchestrator.execution.models import (
    ExecutionModel,
)
from functions.orchestrator.routing.repository import RouteRepository
from functions.route_optimizer.event_replan import EventTriggeredReplanService
from functions.route_optimizer.fixtures import MockValhallaClient


async def run_trace() -> None:
    from config.config import settings

    raw_url = (
        os.environ.get("TEST_DATABASE_URL")
        or os.environ.get("ACCEPTANCE_DATABASE_URL")
        or getattr(settings, "TEST_DATABASE_URL", None)
        or settings.ACCEPTANCE_DATABASE_URL
    )
    if not raw_url:
        raise RuntimeError("TEST_DATABASE_URL or ACCEPTANCE_DATABASE_URL must be set")

    url = raw_url
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://") and not url.startswith("postgresql+asyncpg://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]

    engine = create_async_engine(url, echo=False)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    owner_id = uuid.uuid4()
    trip_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    base_time = datetime(2026, 10, 24, 9, 0, tzinfo=UTC)

    # Kolkata corridor stops
    stop_0_id = uuid.uuid4()
    stop_1_id = uuid.uuid4()
    stop_2_id = uuid.uuid4()

    stops_v1 = [
        ScheduledStopOutput(
            id=stop_0_id,
            stop_id=stop_0_id,
            stop_order=0,
            name="Victoria Memorial",
            location=Point(latitude=22.5448, longitude=88.3426),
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
            location=Point(latitude=22.5579, longitude=88.3511),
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
            location=Point(latitude=22.5850, longitude=88.3420),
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

        base_route_id = route_row.id
        completed_ids = [s.id for s in route_row.stops if s.stop_order in (0, 1)]

    # Traveler is departing Indian Museum at 10:30 UTC
    curr_loc = Point(latitude=22.5580, longitude=88.3510)
    curr_time = base_time + timedelta(minutes=90)  # 10:30 UTC
    pub_time = curr_time - timedelta(minutes=15)   # 10:15 UTC (15 min detection delay)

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

    event_id = uuid.uuid4()
    closure_event = RoadRestrictionEvent(
        event_id=event_id,
        claim_id=None,
        restriction_type=RestrictionType.ROAD_CLOSURE,
        geometry=closure_poly,
        authority_domain="traffic.wb.gov.in",
        is_verified=True,
        is_active=True,
        effective_start=curr_time - timedelta(minutes=30),
        effective_end=curr_time + timedelta(hours=3),
        published_at=pub_time,
        applicable_modes=[TransportMode.CAR_PETROL, "driving"],
        description="Emergency water main repair near Central Avenue",
        route_id=base_route_id,
        expected_route_version=1,
    )

    valhalla_mock = MockValhallaClient()
    service = EventTriggeredReplanService(valhalla_client=valhalla_mock)

    # 1. Process restriction event
    async with session_factory() as session:
        replan_res = await service.process_restriction_event(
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

    # 2. Traveler approves detour via HITL flow
    async with session_factory() as session:
        approval_res = await service.submit_replan_approval(
            session,
            question_id=replan_res.question_id,  # type: ignore[arg-type]
            caller_id=owner_id,
            decision="APPROVE",
        )
        await session.commit()

    # 3. Read streamed job events via Slice 1 reader
    streamed_events: list[dict[str, object]] = []
    async for evt in stream_job_events(
        session_factory,
        execution_id=exec_id,
        owner_id=owner_id,
        start_cursor=0,
        timeout_seconds=5.0,
    ):
        streamed_events.append(
            {
                "event_type": evt.event_type,
                "sequence": evt.sequence,
                "timestamp": evt.timestamp.isoformat(),
                "safe_payload": evt.safe_payload,
            }
        )

    # Git commit SHA
    git_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()

    trace_data = {
        "verified_at": datetime.now(UTC).isoformat(),
        "tested_git_sha": git_sha,
        "workflow": "EVENT_TRIGGERED_ROUTE_REPLANNING",
        "restriction_event": {
            "event_id": str(event_id),
            "restriction_type": str(closure_event.restriction_type),
            "authority_domain": closure_event.authority_domain,
            "published_at": pub_time.isoformat(),
            "effective_start": (
                closure_event.effective_start.isoformat()
                if closure_event.effective_start
                else None
            ),
            "effective_end": (
                closure_event.effective_end.isoformat()
                if closure_event.effective_end
                else None
            ),
            "event_evaluation_time": curr_time.isoformat(),
        },
        "replan_metrics": {
            "detection_delay_ms": replan_res.detection_delay_ms,
            "computation_time_ms": replan_res.computation_time_ms,
            "is_applicable": replan_res.is_applicable,
            "status": replan_res.status,
            "parent_route_id": str(replan_res.parent_route_id),
            "candidate_route_id": str(replan_res.candidate_route_id),
            "question_id": str(replan_res.question_id),
        },
        "hitl_approval": {
            "decision": "APPROVE",
            "approval_status": approval_res.status,
            "active_route_id": str(approval_res.active_route_id),
            "active_route_version": approval_res.active_route_version,
        },
        "streamed_milestones_count": len(streamed_events),
        "streamed_events": streamed_events,
    }

    out_path = Path(__file__).resolve().parent / "event_replan_trace_result.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(trace_data, f, indent=2)

    print(f"Event replan trace successfully written to: {out_path}")
    print(f"Detection delay: {replan_res.detection_delay_ms:.1f} ms")
    print(f"Computation time: {replan_res.computation_time_ms:.1f} ms")
    print(f"Parent route: {replan_res.parent_route_id} -> Candidate route: {replan_res.candidate_route_id}")
    print(f"Active route after approval: {approval_res.active_route_id} (version {approval_res.active_route_version})")


if __name__ == "__main__":
    asyncio.run(run_trace())
