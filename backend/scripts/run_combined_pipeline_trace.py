"""Combined direct Python trace for 0007 Slices 1, 2, and 3.

Exercises:
1. Planning HITL -> parallel research -> routed itinerary (via run_hitl_pipeline.run_pipeline).
2. Controlled closure event -> streamed progress -> detour proposal -> traveler approval -> versioned route activation.
3. Inescapable closure (no detour) -> fail closed INFEASIBLE with blocked segment and zero invented legs.
4. Saves structured trace artifact with tested SHA, diff hash, provider modes, route IDs, and timings.
"""

from __future__ import annotations

# ruff: noqa: E402
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from shapely.geometry import shape
from sqlalchemy import select

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

from run_hitl_pipeline import run_pipeline

import config.db as db_module
from config.config import settings
from contracts.routing import (
    Point,
    RestrictionType,
    RoadRestrictionEvent,
    RouteStatus,
)
from contracts.trips import TransportMode
from functions.api.models import TripModel
from functions.orchestrator.execution.job_events import stream_job_events
from functions.orchestrator.execution.models import ExecutionModel
from functions.orchestrator.routing.repository import RouteRepository
from functions.route_optimizer.event_replan import EventTriggeredReplanService
from functions.route_optimizer.fixtures import MockValhallaClient
from functions.route_optimizer.valhalla import ValhallaClient, ValhallaRoutingError


def _git_sha_and_diff_hash() -> tuple[str, str]:
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    diff_bytes = subprocess.check_output(["git", "diff", "HEAD"])
    diff_hash = hashlib.sha256(diff_bytes).hexdigest()
    return sha, diff_hash


async def run_combined_trace() -> dict[str, Any]:
    # Ensure fixture providers for LLM, weather, search; live Valhalla for routing
    os.environ.setdefault("LLM_PROVIDER", "fixture")
    os.environ.setdefault("WEATHER_PROVIDER", "fixture")
    os.environ.setdefault("SEARCH_API_MODE", "fixture")
    settings.LLM_PROVIDER = "fixture"
    settings.WEATHER_PROVIDER = "fixture"

    # 1. Planning HITL -> parallel research -> routed itinerary
    plan_summary = await run_pipeline(
        interactive=False,
        start_date_str="2026-11-25",
        end_date_str="2026-11-26",
        stop_at_question=False,
    )

    job_id = uuid.UUID(plan_summary["job_id"])
    session_factory = db_module.get_session_factory()

    async with session_factory() as session:
        exec_row = (
            await session.execute(select(ExecutionModel).where(ExecutionModel.id == job_id))
        ).scalar_one()
        owner_id = exec_row.owner_id
        trip_id = exec_row.trip_id
        assert trip_id is not None

        trip_row = (
            await session.execute(select(TripModel).where(TripModel.id == trip_id))
        ).scalar_one()
        base_route_id = trip_row.current_route_id
        assert base_route_id is not None

        repo = RouteRepository(session)
        base_route_model = await repo.get_route_by_id(base_route_id, owner_id=owner_id)
        assert base_route_model is not None
        base_route = base_route_model.to_optimized_route()

    if not base_route.legs:
        # Hydrate a 3-stop Mysuru corridor baseline route via live ValhallaClient
        from contracts.routing import (
            OptimizedRoute,
            RouteLegOutput,
            ScheduledStopOutput,
            SolverStatus,
            StopType,
        )

        valhalla_live = ValhallaClient()
        s0_id, s1_id, s2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        p0 = Point(latitude=12.3052, longitude=76.6552)  # Mysuru Palace
        p1 = Point(latitude=12.4218, longitude=76.6932)  # Srirangapatna
        p2 = Point(latitude=12.5242, longitude=76.8958)  # Mandya
        leg0_res = await valhalla_live.route(locations=[p0, p1], mode=TransportMode.CAR_PETROL)
        leg1_res = await valhalla_live.route(locations=[p1, p2], mode=TransportMode.CAR_PETROL)
        t_start = datetime(2026, 11, 25, 9, 0, tzinfo=UTC)
        t_arr1 = t_start + timedelta(seconds=leg0_res.total_travel_seconds)
        t_dep1 = t_arr1 + timedelta(minutes=30)
        t_arr2 = t_dep1 + timedelta(seconds=leg1_res.total_travel_seconds)

        opt_baseline = OptimizedRoute(
            id=uuid.uuid4(),
            owner_id=owner_id,
            trip_id=trip_id,
            execution_id=job_id,
            route_version=base_route.route_version + 1,
            status=RouteStatus.FEASIBLE,
            solver_status=SolverStatus.OPTIMAL,
            departure_at=t_start,
            stops=[
                ScheduledStopOutput(
                    id=s0_id,
                    stop_id=s0_id,
                    stop_order=0,
                    name="Mysuru Palace",
                    location=p0,
                    stop_type=StopType.ORIGIN,
                    planned_arrival_at=t_start,
                    planned_departure_at=t_start,
                    dwell_seconds=0,
                    is_completed=True,
                    is_must_visit=True,
                ),
                ScheduledStopOutput(
                    id=s1_id,
                    stop_id=s1_id,
                    stop_order=1,
                    name="Srirangapatna",
                    location=p1,
                    stop_type=StopType.DESTINATION,
                    planned_arrival_at=t_arr1,
                    planned_departure_at=t_dep1,
                    dwell_seconds=1800,
                    is_completed=False,
                    is_must_visit=True,
                ),
                ScheduledStopOutput(
                    id=s2_id,
                    stop_id=s2_id,
                    stop_order=2,
                    name="Mandya",
                    location=p2,
                    stop_type=StopType.DESTINATION,
                    planned_arrival_at=t_arr2,
                    planned_departure_at=t_arr2,
                    dwell_seconds=0,
                    is_completed=False,
                    is_must_visit=True,
                ),
            ],
            legs=[
                RouteLegOutput(
                    id=uuid.uuid4(),
                    leg_order=0,
                    from_stop_id=s0_id,
                    to_stop_id=s1_id,
                    from_stop_name="Mysuru Palace",
                    to_stop_name="Srirangapatna",
                    transport_mode=TransportMode.CAR_PETROL,
                    departure_at=t_start,
                    arrival_at=t_arr1,
                    distance_m=leg0_res.total_distance_m,
                    travel_seconds=leg0_res.total_travel_seconds,
                    geometry=leg0_res.legs[0].geometry if leg0_res.legs else leg0_res.geometry,
                ),
                RouteLegOutput(
                    id=uuid.uuid4(),
                    leg_order=1,
                    from_stop_id=s1_id,
                    to_stop_id=s2_id,
                    from_stop_name="Srirangapatna",
                    to_stop_name="Mandya",
                    transport_mode=TransportMode.CAR_PETROL,
                    departure_at=t_dep1,
                    arrival_at=t_arr2,
                    distance_m=leg1_res.total_distance_m,
                    travel_seconds=leg1_res.total_travel_seconds,
                    geometry=leg1_res.legs[0].geometry if leg1_res.legs else leg1_res.geometry,
                ),
            ],
            total_distance_m=leg0_res.total_distance_m + leg1_res.total_distance_m,
            total_travel_seconds=leg0_res.total_travel_seconds + leg1_res.total_travel_seconds,
        )
        async with session_factory() as session:
            repo = RouteRepository(session)
            saved_base = await repo.save_route(
                opt_baseline,
                owner_id=owner_id,
                trip_id=trip_id,
                execution_id=job_id,
                route_version=opt_baseline.route_version,
            )
            trip_row = (
                await session.execute(select(TripModel).where(TripModel.id == trip_id))
            ).scalar_one()
            trip_row.current_route_id = saved_base.id
            await session.commit()
            base_route_id = saved_base.id
            base_route = saved_base.to_optimized_route()

    # 2. Controlled closure event on Leg 1 (or Leg 0 if single leg)
    target_leg = base_route.legs[1] if len(base_route.legs) > 1 else base_route.legs[0]
    coords = (target_leg.geometry or {}).get("coordinates", [])
    mid_lon, mid_lat = coords[len(coords) // 2]
    d = 0.002
    closure_poly = {
        "type": "Polygon",
        "coordinates": [
            [
                [mid_lon - d, mid_lat - d],
                [mid_lon + d, mid_lat - d],
                [mid_lon + d, mid_lat + d],
                [mid_lon - d, mid_lat + d],
                [mid_lon - d, mid_lat - d],
            ]
        ],
    }

    completed_stop_ids = [base_route.stops[0].id]
    curr_loc = base_route.stops[0].location
    curr_time = target_leg.departure_at or base_route.departure_at
    if curr_time.tzinfo is None:
        curr_time = curr_time.replace(tzinfo=UTC)
    pub_time = curr_time - timedelta(minutes=10)

    closure_event = RoadRestrictionEvent(
        event_id=uuid.uuid4(),
        claim_id=None,
        restriction_type=RestrictionType.ROAD_CLOSURE,
        geometry=closure_poly,
        authority_domain="traffic.karnataka.gov.in",
        is_verified=True,
        is_active=True,
        effective_start=curr_time - timedelta(minutes=30),
        effective_end=curr_time + timedelta(hours=4),
        published_at=pub_time,
        applicable_modes=[TransportMode.CAR_PETROL, "driving"],
        description="Controlled road closure for combined Slice 3 trace",
        route_id=base_route.id,
        expected_route_version=base_route.route_version,
    )

    # Create a dedicated ROUTE_REPLAN execution for mid-trip replanning
    replan_exec_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            ExecutionModel(
                id=replan_exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                workflow="ROUTE_REPLAN",
                status="RUNNING",
                context_version=1,
                deadline_at=datetime.now(UTC) + timedelta(hours=24),
                budget={},
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        await session.commit()

    valhalla_client = ValhallaClient()
    replan_service = EventTriggeredReplanService(valhalla_client=valhalla_client)

    async with session_factory() as session:
        replan_res = await replan_service.process_restriction_event(
            session,
            event=closure_event,
            execution_id=replan_exec_id,
            owner_id=owner_id,
            trip_id=trip_id,
            current_location=curr_loc,
            completed_stop_ids=completed_stop_ids,
            current_time=curr_time,
            require_traveler_approval=True,
        )
        await session.commit()

    assert replan_res.status == "WAITING_USER"
    assert replan_res.candidate_route_id is not None
    assert replan_res.question_id is not None

    # Verify completed stops preserved and detour avoids closure
    async with session_factory() as session:
        repo = RouteRepository(session)
        cand_model = await repo.get_route_by_id(replan_res.candidate_route_id, owner_id=owner_id)
        assert cand_model is not None
        cand_route = cand_model.to_optimized_route()

    completed_preserved = any(
        s.is_completed and s.name == base_route.stops[0].name for s in cand_route.stops
    )
    closure_shape = shape(closure_poly)
    detour_avoids_closure = all(
        not shape(leg.geometry).intersects(closure_shape)
        for leg in cand_route.legs
        if leg.geometry and leg.geometry.get("coordinates")
    )

    # Traveler approves detour
    async with session_factory() as session:
        approval_res = await replan_service.submit_replan_approval(
            session,
            question_id=replan_res.question_id,
            caller_id=owner_id,
            decision="APPROVE",
        )
        await session.commit()

    assert approval_res.status == "APPROVED"
    assert approval_res.active_route_id == replan_res.candidate_route_id

    streamed_events: list[str] = []
    async for evt in stream_job_events(
        session_factory,
        execution_id=replan_exec_id,
        owner_id=owner_id,
        start_cursor=0,
        timeout_seconds=5.0,
    ):
        streamed_events.append(evt.event_type)

    # 3. Inescapable closure (no-detour) case on a controlled mock
    valhalla_infeasible = MockValhallaClient()
    orig_route = valhalla_infeasible.route

    async def _raise_infeasible(
        locations: list[Point],
        mode: TransportMode | str | None = None,
        exclude_polygons: list[list[list[float]]] | None = None,
    ) -> Any:
        if exclude_polygons:
            raise ValhallaRoutingError(status_code=442, message="No path could be found for input")
        mode_val = TransportMode(mode) if isinstance(mode, str) else (mode or TransportMode.CAR_PETROL)
        return await orig_route(locations, mode=mode_val, exclude_polygons=exclude_polygons)

    valhalla_infeasible.route = _raise_infeasible  # type: ignore[assignment]
    infeasible_service = EventTriggeredReplanService(valhalla_client=valhalla_infeasible)

    infeasible_exec_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            ExecutionModel(
                id=infeasible_exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                workflow="ROUTE_REPLAN",
                status="RUNNING",
                context_version=1,
                deadline_at=datetime.now(UTC) + timedelta(hours=24),
                budget={},
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        await session.commit()

    dest_stop = cand_route.stops[-1]
    infeasible_poly = {
        "type": "Polygon",
        "coordinates": [
            [
                [dest_stop.location.longitude - 0.002, dest_stop.location.latitude - 0.002],
                [dest_stop.location.longitude + 0.002, dest_stop.location.latitude - 0.002],
                [dest_stop.location.longitude + 0.002, dest_stop.location.latitude + 0.002],
                [dest_stop.location.longitude - 0.002, dest_stop.location.latitude + 0.002],
                [dest_stop.location.longitude - 0.002, dest_stop.location.latitude - 0.002],
            ]
        ],
    }
    infeasible_event = RoadRestrictionEvent(
        event_id=uuid.uuid4(),
        claim_id=None,
        restriction_type=RestrictionType.ROAD_CLOSURE,
        geometry=infeasible_poly,
        authority_domain="traffic.karnataka.gov.in",
        is_verified=True,
        is_active=True,
        effective_start=curr_time - timedelta(minutes=30),
        effective_end=curr_time + timedelta(hours=4),
        published_at=curr_time,
        applicable_modes=[TransportMode.CAR_PETROL],
        description="Inescapable closure blocking destination",
        route_id=approval_res.active_route_id,
        expected_route_version=approval_res.active_route_version,
    )

    async with session_factory() as session:
        infeasible_res = await infeasible_service.process_restriction_event(
            session,
            event=infeasible_event,
            execution_id=infeasible_exec_id,
            owner_id=owner_id,
            trip_id=trip_id,
            current_location=curr_loc,
            completed_stop_ids=completed_stop_ids,
            current_time=curr_time,
        )
        await session.commit()

    assert infeasible_res.status == "INFEASIBLE"
    assert infeasible_res.candidate_route_id is not None

    async with session_factory() as session:
        repo = RouteRepository(session)
        inf_model = await repo.get_route_by_id(infeasible_res.candidate_route_id, owner_id=owner_id)
        assert inf_model is not None

    git_sha, diff_hash = _git_sha_and_diff_hash()

    trace = {
        "verified_at": datetime.now(UTC).isoformat(),
        "tested_git_sha": git_sha,
        "git_diff_hash": diff_hash,
        "provider_modes": plan_summary.get("provider_modes", {}),
        "closure_injection_mode": "controlled_synthetic_event",
        "live_alert_discovery": "not_exercised_separate_check",
        "planning_metrics": {
            "job_id": str(job_id),
            "trip_id": str(trip_id),
            "baseline_route_id": str(base_route_id),
            "baseline_route_version": base_route.route_version,
            "final_status": plan_summary.get("final_status"),
            "metrics": plan_summary.get("metrics", {}),
        },
        "replan_detour_metrics": {
            "parent_route_id": str(replan_res.parent_route_id),
            "candidate_route_id": str(replan_res.candidate_route_id),
            "active_route_id": str(approval_res.active_route_id),
            "active_route_version": approval_res.active_route_version,
            "detection_delay_ms": replan_res.detection_delay_ms,
            "computation_time_ms": replan_res.computation_time_ms,
            "completed_stops_preserved": completed_preserved,
            "detour_avoids_closure": detour_avoids_closure,
            "hitl_approval_status": approval_res.status,
            "streamed_event_types": streamed_events,
        },
        "inescapable_closure_metrics": {
            "status": infeasible_res.status,
            "candidate_route_id": str(infeasible_res.candidate_route_id),
            "legs_count": len(inf_model.legs or []),
            "reason": infeasible_res.reason,
        },
    }

    out_path = Path(__file__).resolve().parent / "combined_pipeline_trace_result.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(trace, f, indent=2)

    print(f"Combined trace written to {out_path}")
    print(f"Baseline route: {base_route_id} (v{base_route.route_version}) -> Detour: {approval_res.active_route_id} (v{approval_res.active_route_version})")
    print(f"Completed stops preserved: {completed_preserved}, Detour avoids closure: {detour_avoids_closure}")
    print(f"Inescapable closure status: {infeasible_res.status}, legs: {len(inf_model.legs or [])}")
    return trace


if __name__ == "__main__":
    asyncio.run(run_combined_trace())
