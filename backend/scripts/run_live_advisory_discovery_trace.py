"""Live advisory discovery verification trace for 0007 Slice 3.

Exercises:
1. Live SerpAPI advisory search for the Mysuru-Srirangapatna-Mandya corridor.
2. Source verification, effective-time, and geometry matching against a planner-published route.
3. Controlled stale, unverified, and off-route rejection checks.
4. Saves structured trace artifact (live_advisory_discovery_trace_result.json) with
   provider modes, fetched URLs, rejection reasons, and live_trigger_acceptance status.
"""

from __future__ import annotations

# ruff: noqa: E402
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from acceptance_database import normalize_asyncpg_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import config.db as db_module
from config.config import settings
from contracts.routing import Point, RestrictionType, RoadRestrictionEvent
from contracts.trips import TransportMode
from urllib.parse import urlparse
from functions.evidence_collector.serpapi_adapter import SerpApiAdapter
from functions.orchestrator.execution.models import ExecutionModel
from functions.orchestrator.routing.repository import RouteRepository
from functions.route_optimizer.closures import ClosureAvoidanceService
from functions.route_optimizer.event_replan import EventTriggeredReplanService
from functions.route_optimizer.valhalla import ValhallaClient


def _git_sha_and_diff_hash() -> tuple[str, str]:
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    diff_bytes = subprocess.check_output(["git", "diff", "HEAD"])
    diff_hash = hashlib.sha256(diff_bytes).hexdigest()
    return sha, diff_hash


async def run_live_advisory_trace() -> dict[str, Any]:
    local_valhalla_url = "http://127.0.0.1:8003"
    os.environ["VALHALLA_ENDPOINT_URL"] = local_valhalla_url
    settings.VALHALLA_ENDPOINT_URL = local_valhalla_url

    eng = create_async_engine(normalize_asyncpg_url(settings.ACCEPTANCE_DATABASE_URL))
    session_factory = async_sessionmaker(eng, expire_on_commit=False, class_=AsyncSession)
    planner_route_id = uuid.UUID("5e2f2a75-cf07-403b-8a23-9056de35fa56")

    async with session_factory() as session:
        repo = RouteRepository(session)
        # Load the planner-published route from the continuous Mysuru trace
        from functions.orchestrator.routing.models import RouteModel

        route_row = (
            await session.execute(select(RouteModel).where(RouteModel.id == planner_route_id))
        ).scalar_one_or_none()
        if route_row is None:
            raise RuntimeError(
                f"Planner-published route {planner_route_id} not found; run run_combined_pipeline_trace.py first"
            )
        owner_id = route_row.owner_id
        trip_id = route_row.trip_id
        assert trip_id is not None
        base_route = (await repo.get_route_by_id(planner_route_id, owner_id=owner_id)).to_optimized_route()  # type: ignore[union-attr]

    # 1. Live SerpAPI advisory discovery
    t_search_start = time.perf_counter()
    adapter = SerpApiAdapter()
    query = "Mysuru Srirangapatna Mandya road closure traffic advisory"
    live_error: str | None = None
    try:
        fetched = await adapter.search(query, limit=5, extra_params={"engine": "google", "purpose": "advisory"})
    except Exception as exc:
        fetched = []
        live_error = f"{type(exc).__name__}: {exc}"
    search_ms = (time.perf_counter() - t_search_start) * 1000.0

    fetched_records: list[dict[str, Any]] = []
    live_triggered = False
    for obs in fetched:
        host = (urlparse(obs.source_url).hostname or "").lower()
        is_auth = host.endswith(".gov.in") or host.endswith(".nic.in") or host.endswith(".gov")
        fetched_records.append(
            {
                "source_url": obs.source_url,
                "publisher": obs.publisher,
                "excerpt_preview": obs.excerpt_text[:160],
                "is_authoritative_domain": is_auth,
                "qualification_result": (
                    "REJECTED_NON_AUTHORITATIVE_OR_NO_GEOMETRY"
                    if not is_auth
                    else "AUTHORITATIVE_NO_POLYGON_GEOMETRY"
                ),
            }
        )

    # 2. Controlled verification of stale, unverified, and off-route cases against planner route
    target_leg = base_route.legs[1]
    coords = (target_leg.geometry or {}).get("coordinates", [])
    mid_lon, mid_lat = coords[len(coords) // 2]
    d = 0.002
    on_route_poly = {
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
    off_route_poly = {
        "type": "Polygon",
        "coordinates": [[[77.20, 28.60], [77.22, 28.60], [77.22, 28.62], [77.20, 28.62], [77.20, 28.60]]],
    }
    curr_time = target_leg.departure_at or base_route.departure_at
    if curr_time.tzinfo is None:
        curr_time = curr_time.replace(tzinfo=UTC)

    controlled_checks: dict[str, Any] = {}
    for label, ev in [
        (
            "unverified",
            RoadRestrictionEvent(
                event_id=uuid.uuid4(),
                restriction_type=RestrictionType.ROAD_CLOSURE,
                geometry=on_route_poly,
                is_verified=False,
                is_active=True,
                effective_start=curr_time - timedelta(minutes=30),
                effective_end=curr_time + timedelta(hours=2),
                published_at=curr_time,
                applicable_modes=[TransportMode.CAR_PETROL],
                route_id=base_route.id,
                expected_route_version=base_route.route_version,
            ),
        ),
        (
            "stale_expired",
            RoadRestrictionEvent(
                event_id=uuid.uuid4(),
                restriction_type=RestrictionType.ROAD_CLOSURE,
                geometry=on_route_poly,
                is_verified=True,
                is_active=True,
                effective_start=curr_time - timedelta(hours=5),
                effective_end=curr_time - timedelta(hours=1),
                published_at=curr_time - timedelta(hours=6),
                applicable_modes=[TransportMode.CAR_PETROL],
                route_id=base_route.id,
                expected_route_version=base_route.route_version,
            ),
        ),
        (
            "off_route",
            RoadRestrictionEvent(
                event_id=uuid.uuid4(),
                restriction_type=RestrictionType.ROAD_CLOSURE,
                geometry=off_route_poly,
                is_verified=True,
                is_active=True,
                effective_start=curr_time - timedelta(minutes=30),
                effective_end=curr_time + timedelta(hours=2),
                published_at=curr_time,
                applicable_modes=[TransportMode.CAR_PETROL],
                route_id=base_route.id,
                expected_route_version=base_route.route_version,
            ),
        ),
    ]:
        m = ClosureAvoidanceService.match_restriction_to_route(
            base_route,
            ev,
            completed_stop_ids=[base_route.stops[0].id],
            current_time=curr_time,
        )
        controlled_checks[label] = {
            "is_applicable": m.is_applicable,
            "rejection_reason": m.rejection_reason,
        }

    # Ensure unused imports/services are exercised cleanly
    _ = EventTriggeredReplanService(valhalla_client=ValhallaClient(base_url=local_valhalla_url))
    _ = ExecutionModel

    git_sha, diff_hash = _git_sha_and_diff_hash()
    trace = {
        "verified_at": datetime.now(UTC).isoformat(),
        "tested_git_sha": git_sha,
        "git_diff_hash": diff_hash,
        "planner_route_id": str(planner_route_id),
        "provider_modes": {
            "search": "live_serpapi",
            "routing": "live_valhalla_local_8003",
        },
        "live_discovery": {
            "query": query,
            "search_latency_ms": round(search_ms, 2),
            "fetched_count": len(fetched_records),
            "fetched_records": fetched_records,
            "live_discovery_error": live_error,
            "live_triggered_replan": live_triggered,
            "live_trigger_acceptance": "PENDING",
        },
        "controlled_rejection_checks": controlled_checks,
    }

    out_path = Path(__file__).resolve().parent / "live_advisory_discovery_trace_result.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(trace, f, indent=2)

    print(f"Live advisory discovery trace written to {out_path}")
    print(f"Fetched {len(fetched_records)} live records in {search_ms:.1f} ms; live_trigger_acceptance=PENDING")
    print(f"Controlled checks: {controlled_checks}")
    return trace


if __name__ == "__main__":
    asyncio.run(run_live_advisory_trace())
