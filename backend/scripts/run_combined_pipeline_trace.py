"""Combined direct Python trace for 0007 Slices 1, 2, and 3.

Exercises:
1. Local Valhalla preflight (/status, /route, /sources_to_targets) on http://127.0.0.1:8003.
2. Planning HITL -> parallel research -> routed itinerary on Mysuru-Srirangapatna-Mandya brief.
3. Controlled closure event on an unfinished leg of the exact planner-published route ->
   streamed progress -> detour proposal -> traveler approval -> versioned route activation.
4. Inescapable closure (no detour, labeled mock_valhalla_442_infeasible) -> fail closed INFEASIBLE.
5. Saves structured trace artifact with tested SHA, diff hash, provider modes, route IDs, and timings.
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

import httpx
from shapely.geometry import shape
from sqlalchemy import select

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

import run_hitl_pipeline
from run_hitl_pipeline import DEFAULT_INCOMPLETE_BRIEF, run_pipeline

import config.db as db_module
from config.config import settings
from contracts.llm import (
    PlaceProposal,
    ResearchRequest,
    ResearchResponse,
)
from contracts.routing import (
    Point,
    RestrictionType,
    RoadRestrictionEvent,
)
from contracts.trips import TransportMode
from functions.api.models import TripModel
from functions.evidence_collector.fixtures import FixtureSearchAdapter, RawObservation
from functions.orchestrator.execution.job_events import stream_job_events
from functions.orchestrator.execution.models import ExecutionModel
from functions.orchestrator.llm.adapters.fixture_client import FixtureLlmClient
from functions.orchestrator.routing.repository import RouteRepository
from functions.route_optimizer.event_replan import EventTriggeredReplanService
from functions.route_optimizer.fixtures import MockValhallaClient
from functions.route_optimizer.valhalla import ValhallaClient, ValhallaRoutingError


def _git_sha_and_diff_hash() -> tuple[str, str]:
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    diff_bytes = subprocess.check_output(["git", "diff", "HEAD"])
    diff_hash = hashlib.sha256(diff_bytes).hexdigest()
    return sha, diff_hash


async def _preflight_local_valhalla(base_url: str) -> dict[str, Any]:
    """Verifies local Valhalla /status, /route, and /sources_to_targets before running."""
    waypoints = [
        Point(latitude=12.2958, longitude=76.6394),  # Mysuru
        Point(latitude=12.3052, longitude=76.6552),  # Mysuru Palace
        Point(latitude=12.4218, longitude=76.6932),  # Sri Ranganathaswamy Temple
    ]
    async with httpx.AsyncClient(timeout=10.0) as client:
        status_resp = await client.get(f"{base_url.rstrip('/')}/status")
        if status_resp.status_code != 200:
            raise RuntimeError(
                f"Local Valhalla /status failed ({status_resp.status_code}): {status_resp.text}"
            )
        status_json = status_resp.json()

    valhalla = ValhallaClient(base_url=base_url)
    route_res = await valhalla.route(
        locations=[waypoints[0], waypoints[1]], mode=TransportMode.CAR_PETROL
    )
    if route_res.total_distance_m <= 0:
        raise RuntimeError("Local Valhalla /route preflight returned non-positive distance")

    matrix_res = await valhalla.sources_to_targets(
        waypoints, waypoints, mode=TransportMode.CAR_PETROL
    )
    if not matrix_res.durations_s or matrix_res.durations_s[0][1] is None:
        raise RuntimeError("Local Valhalla /sources_to_targets preflight returned empty matrix")

    return {
        "endpoint": base_url,
        "status_version": status_json.get("version"),
        "preflight_route_distance_m": route_res.total_distance_m,
        "preflight_matrix_size": len(matrix_res.durations_s),
    }


async def run_combined_trace() -> dict[str, Any]:
    local_valhalla_url = os.environ.get("VALHALLA_ENDPOINT_URL", "http://127.0.0.1:8003")
    if "127.0.0.1" not in local_valhalla_url and "localhost" not in local_valhalla_url:
        local_valhalla_url = "http://127.0.0.1:8003"
    os.environ["VALHALLA_ENDPOINT_URL"] = local_valhalla_url
    settings.VALHALLA_ENDPOINT_URL = local_valhalla_url

    preflight_info = await _preflight_local_valhalla(local_valhalla_url)

    os.environ["LLM_PROVIDER"] = "fixture"
    os.environ["WEATHER_PROVIDER"] = "fixture"
    os.environ["SEARCH_API_MODE"] = "fixture"
    settings.LLM_PROVIDER = "fixture"
    settings.WEATHER_PROVIDER = "fixture"

    # Align FixtureLlmClient proposals with Mysuru-Srirangapatna fixture observations
    async def _mysuru_research_places(
        self: FixtureLlmClient, request: ResearchRequest
    ) -> ResearchResponse:
        return ResearchResponse(
            provider="fixture_mysuru_aligned",
            recommended_pace="relaxed",
            regional_travel_notes=["Mysuru to Srirangapatna heritage corridor"],
            candidate_places=[
                PlaceProposal(
                    name="Mysuru Palace",
                    category="heritage",
                    estimated_latitude=12.3052,
                    estimated_longitude=76.6552,
                    notes="Iconic royal residence in Mysuru, open daily 10:00 to 17:30",
                ),
                PlaceProposal(
                    name="Sri Ranganathaswamy Temple",
                    category="heritage",
                    estimated_latitude=12.4218,
                    estimated_longitude=76.6932,
                    notes="Ancient temple in Srirangapatna, timings 07:00 to 13:00 and 16:00 to 20:00",
                ),
                PlaceProposal(
                    name="Mandya",
                    category="heritage",
                    estimated_latitude=12.5242,
                    estimated_longitude=76.8958,
                    notes="Mandya, Karnataka sugar city attractions, gardens, and heritage temples",
                ),
            ],
        )

    FixtureLlmClient.research_places = _mysuru_research_places  # type: ignore[method-assign]

    def _mysuru_fixture_adapter() -> FixtureSearchAdapter:
        now = datetime.now(UTC)
        fixtures = [
            RawObservation.create(
                source_url="https://karnatakatourism.org/mysuru-palace",
                publisher="Karnataka Tourism",
                excerpt_text="Mysuru Palace in Mysuru, Karnataka is an iconic royal residence open daily from 10:00 to 17:30.",
                excerpt_locator="section#timings",
                extraction_method="MANUAL_FIXTURE",
                artifact_ref={"category": "attraction", "status": "AVAILABLE", "latitude": 12.3052, "longitude": 76.6552, "query_purpose": "attractions", "purpose": "attractions"},
                retrieved_at=now,
            ),
            RawObservation.create(
                source_url="https://karnatakatourism.org/srirangapatna-temple",
                publisher="Karnataka Tourism",
                excerpt_text="Sri Ranganathaswamy Temple is an ancient temple in Srirangapatna, Karnataka. Temple timings: 07:00 to 13:00 and 16:00 to 20:00.",
                excerpt_locator="section#timings",
                extraction_method="MANUAL_FIXTURE",
                artifact_ref={"category": "attraction", "status": "AVAILABLE", "latitude": 12.4218, "longitude": 76.6932, "query_purpose": "attractions", "purpose": "attractions"},
                retrieved_at=now,
            ),
            RawObservation.create(
                source_url="https://karnatakatourism.org/mandya-attractions",
                publisher="Karnataka Tourism",
                excerpt_text="Mandya, Karnataka sugar city attractions, gardens, and heritage temples are open to visitors throughout the year.",
                excerpt_locator="section#places",
                extraction_method="MANUAL_FIXTURE",
                artifact_ref={"category": "attraction", "status": "AVAILABLE", "latitude": 12.5242, "longitude": 76.8958, "query_purpose": "attractions", "purpose": "attractions"},
                retrieved_at=now,
            ),
        ]
        return FixtureSearchAdapter(fixtures=fixtures)

    run_hitl_pipeline._build_acceptance_fixture_adapter = _mysuru_fixture_adapter

    # 1. Planning HITL -> parallel research -> routed itinerary
    plan_summary = await run_pipeline(
        interactive=False,
        start_date_str="2026-11-25",
        end_date_str="2026-11-26",
        stop_at_question=False,
        input_brief=dict(DEFAULT_INCOMPLETE_BRIEF),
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

    if len(base_route.legs) < 2 or not all(
        leg.geometry and leg.geometry.get("coordinates") for leg in base_route.legs
    ):
        raise RuntimeError(
            f"Planner-published route {base_route.id} must have >= 2 legs with GeoJSON geometry "
            f"(status={base_route.status}, stops={len(base_route.stops)}, legs={len(base_route.legs)})"
        )

    # 2. Controlled closure event on Leg 1 (unfinished leg) of the exact planner-published route
    target_leg = base_route.legs[1]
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
        description="Controlled road closure on planner-published route leg 1",
        route_id=base_route.id,
        expected_route_version=base_route.route_version,
    )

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

    valhalla_client = ValhallaClient(base_url=local_valhalla_url)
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
    assert replan_res.parent_route_id == base_route_id
    assert replan_res.candidate_route_id is not None
    assert replan_res.question_id is not None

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

    # Duplicate approval must be idempotent and never publish a second ROUTE_REPLANNED
    async with session_factory() as session:
        dup_approval_res = await replan_service.submit_replan_approval(
            session,
            question_id=replan_res.question_id,
            caller_id=owner_id,
            decision="APPROVE",
        )
        await session.commit()
    assert dup_approval_res.is_duplicate is True

    streamed_events: list[dict[str, Any]] = []
    async for evt in stream_job_events(
        session_factory,
        execution_id=replan_exec_id,
        owner_id=owner_id,
        start_cursor=0,
        timeout_seconds=5.0,
    ):
        streamed_events.append({"sequence": evt.sequence, "event_type": evt.event_type})
    assert sum(1 for e in streamed_events if e["event_type"] == "ROUTE_REPLANNED") == 1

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
        "local_valhalla_preflight": preflight_info,
        "provider_modes": plan_summary.get("provider_modes", {}),
        "closure_injection_mode": "controlled_synthetic_event",
        "no_detour_mode": "mock_valhalla_442_infeasible",
        "live_alert_discovery": "not_exercised_separate_check",
        "planning_metrics": {
            "job_id": str(job_id),
            "trip_id": str(trip_id),
            "baseline_route_id": str(base_route_id),
            "baseline_route_version": base_route.route_version,
            "baseline_legs_count": len(base_route.legs),
            "final_status": plan_summary.get("final_status"),
            "metrics": plan_summary.get("metrics", {}),
        },
        "replan_detour_metrics": {
            "replan_execution_id": str(replan_exec_id),
            "parent_route_id": str(replan_res.parent_route_id),
            "candidate_route_id": str(replan_res.candidate_route_id),
            "active_route_id": str(approval_res.active_route_id),
            "active_route_version": approval_res.active_route_version,
            "detection_delay_ms": replan_res.detection_delay_ms,
            "computation_time_ms": replan_res.computation_time_ms,
            "completed_stops_preserved": completed_preserved,
            "detour_avoids_closure": detour_avoids_closure,
            "hitl_approval_status": approval_res.status,
            "streamed_events": streamed_events,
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
    print(f"Planner route: {base_route_id} (v{base_route.route_version}, legs={len(base_route.legs)}) -> Detour: {approval_res.active_route_id} (v{approval_res.active_route_version})")
    print(f"Completed stops preserved: {completed_preserved}, Detour avoids closure: {detour_avoids_closure}")
    print(f"Inescapable closure status: {infeasible_res.status}, legs: {len(inf_model.legs or [])}")
    return trace


if __name__ == "__main__":
    asyncio.run(run_combined_trace())
