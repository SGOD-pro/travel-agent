"""FastAPI Trip management routes."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.db import get_session, get_session_factory
from contracts.jobs import Job, JobStatus
from contracts.routing import RouteMapGeoJsonResponse
from contracts.trips import Trip, TripBrief, TripBriefDraft, TripState
from functions.api.idempotency import IdempotencyConflictError
from functions.api.models import TripModel, TripVersionModel
from functions.api.repository import SqlAlchemyUnitOfWork, TripVersionConflictError
from functions.api.trip_planning_service import TripNotFoundError, TripPlanningService
from functions.orchestrator.execution.models import ExecutionModel
from functions.orchestrator.graphs.trip_planner.graph import trip_planning_workflow
from functions.orchestrator.routing.geojson import assemble_route_map_geojson
from functions.orchestrator.routing.repository import RouteRepository
from middleware.auth import AuthenticatedUser, get_current_user

router = APIRouter(prefix="/api/v1/trips", tags=["trips"])


def get_uow() -> SqlAlchemyUnitOfWork:
    return SqlAlchemyUnitOfWork(get_session_factory())


UowDep = Annotated[SqlAlchemyUnitOfWork, Depends(get_uow)]


# --- Request & Response DTOs ---


class CreateTripRequest(BaseModel):
    brief: TripBrief | TripBriefDraft


class UpdateBriefRequest(BaseModel):
    expected_base_version: int
    brief: TripBrief | TripBriefDraft
    command_id: uuid.UUID = Field(default_factory=uuid.uuid4)


class TripResponse(BaseModel):
    id: uuid.UUID
    owner_id: uuid.UUID
    current_version: int
    state: TripState
    status: str | None = None
    brief: TripBrief | TripBriefDraft | None = None
    current_route_id: uuid.UUID | None = None


class TripListItem(BaseModel):
    trip_id: uuid.UUID
    display_label: str
    updated_at: datetime
    current_version: int
    state: TripState
    resumable_job_id: uuid.UUID | None = None
    resumable_job_status: str | None = None
    latest_job_status: str | None = None
    has_published_itinerary: bool = False


class TripListResponse(BaseModel):
    items: list[TripListItem]
    total: int
    limit: int
    offset: int
    has_more: bool


class ItineraryResponse(BaseModel):
    trip_id: uuid.UUID
    version: int = 1
    state: str = "proposed"
    status: str = "ready_for_approval"
    schedule: dict[str, Any] | None = None
    budget_summary: dict[str, Any] | None = None
    budget_lines: list[dict[str, Any]] = Field(default_factory=list)
    editorial_recommendations: list[dict[str, Any]] = Field(default_factory=list)
    excluded_candidates: list[dict[str, Any]] = Field(default_factory=list)
    weather_advisories: list[dict[str, Any]] = Field(default_factory=list)
    weather_status: str = "WEATHER_UNAVAILABLE"
    validated_candidates: list[dict[str, Any]] = Field(default_factory=list)
    discovered_places: list[dict[str, Any]] = Field(default_factory=list)
    attractions_research: list[dict[str, Any]] = Field(default_factory=list)
    must_visit_conflicts: list[dict[str, Any]] = Field(default_factory=list)
    research_coverage: dict[str, Any] | None = Field(default=None)
    food_research: dict[str, Any] | None = Field(default=None)
    hidden_place_research: dict[str, Any] | None = Field(default=None)
    accommodation_research: dict[str, Any] | None = Field(default=None)
    route_id: uuid.UUID | None = None
    route_status: str | None = None
    routing_status: str | None = None
    route_diagnostics: list[str] = Field(default_factory=list)
    provider_diagnostics: dict[str, Any] = Field(default_factory=dict)
    map_geojson: RouteMapGeoJsonResponse | dict[str, Any] | None = None
    timezone: str = "Asia/Kolkata"
    generated_at: str | None = None


class TripWeatherResponse(BaseModel):
    trip_id: uuid.UUID
    weather_status: str = "WEATHER_UNAVAILABLE"
    weather_advisories: list[dict[str, Any]] = Field(default_factory=list)
    overall_caution: str | None = None
    ghat_caution: str | None = None
    attribution: str = "Weather data by Open Meteo.com"
    stops: list[dict[str, Any]] = Field(default_factory=list)
    diagnostics: dict[str, Any] = Field(default_factory=dict)


class PlanJobResponse(BaseModel):
    job_id: uuid.UUID
    trip_id: uuid.UUID
    version: int
    status: str
    result: dict[str, Any] | None = None


class StartPlanRequest(BaseModel):
    planning_options: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Client planning options reserved for future preferences; currently has no "
            "effect on budget or execution behavior, which are authoritatively derived "
            "from the trip brief."
        ),
    )
    workflow: str = "TRAVEL"


class AcceptedPlanResponse(BaseModel):
    job_id: uuid.UUID
    status: str
    status_url: str


# --- Route Handlers ---


RESUMABLE_JOB_STATUSES = frozenset({"CREATED", "RUNNING", "WAITING_TASKS", "WAITING_USER"})


def _build_trip_display_label(trip_id: uuid.UUID, brief_json: dict[str, Any] | None) -> str:
    if not isinstance(brief_json, dict):
        return f"Trip {str(trip_id)[:8]}"
    origin = str(brief_json.get("origin_name") or "").strip()
    raw_dests = brief_json.get("destinations")
    dest_names: list[str] = []
    if isinstance(raw_dests, list):
        for dest in raw_dests:
            if isinstance(dest, dict) and dest.get("name"):
                dest_names.append(str(dest["name"]).strip())
    if origin and dest_names:
        return f"{origin} → {', '.join(dest_names[:2])}"
    if origin:
        return origin
    if dest_names:
        return ", ".join(dest_names[:2])
    return f"Trip {str(trip_id)[:8]}"


@router.get("", response_model=TripListResponse)
async def list_trips(
    session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TripListResponse:
    """Lists trips owned by the authenticated user with stable ordering and resumable job state."""
    total_stmt = select(func.count()).select_from(TripModel).where(TripModel.owner_id == current_user.id)
    total = int((await session.execute(total_stmt)).scalar_one() or 0)

    trips_stmt = (
        select(TripModel)
        .where(TripModel.owner_id == current_user.id)
        .order_by(TripModel.updated_at.desc(), TripModel.id.desc())
        .limit(limit + 1)
        .offset(offset)
    )
    rows = list((await session.execute(trips_stmt)).scalars().all())
    has_more = len(rows) > limit
    trips = rows[:limit]

    if not trips:
        return TripListResponse(items=[], total=total, limit=limit, offset=offset, has_more=False)

    trip_ids = [t.id for t in trips]

    # Fetch brief snapshots for the active version of each listed trip
    version_stmt = select(TripVersionModel).where(TripVersionModel.trip_id.in_(trip_ids))
    version_rows = (await session.execute(version_stmt)).scalars().all()
    briefs_by_trip_version: dict[tuple[uuid.UUID, int], dict[str, Any]] = {
        (v.trip_id, v.version): v.brief_json for v in version_rows
    }

    # Resolve latest TRAVEL execution strictly scoped to (trip_id, current_user.id)
    exec_stmt = (
        select(ExecutionModel)
        .where(
            ExecutionModel.trip_id.in_(trip_ids),
            ExecutionModel.owner_id == current_user.id,
            ExecutionModel.workflow == "TRAVEL",
        )
        .order_by(ExecutionModel.created_at.desc(), ExecutionModel.id.desc())
    )
    exec_rows = (await session.execute(exec_stmt)).scalars().all()
    latest_exec_by_trip: dict[uuid.UUID, ExecutionModel] = {}
    for ex in exec_rows:
        if ex.trip_id is not None and ex.trip_id not in latest_exec_by_trip:
            latest_exec_by_trip[ex.trip_id] = ex

    now = datetime.now(UTC)
    items: list[TripListItem] = []
    for t in trips:
        brief_json = briefs_by_trip_version.get((t.id, t.current_version))
        latest_exec = latest_exec_by_trip.get(t.id)
        resumable_job_id: uuid.UUID | None = None
        resumable_job_status: str | None = None
        latest_job_status: str | None = latest_exec.status if latest_exec else None

        if latest_exec is not None:
            deadline = latest_exec.deadline_at
            is_expired = deadline is not None and deadline <= now
            if latest_exec.status in RESUMABLE_JOB_STATUSES and not is_expired:
                resumable_job_id = latest_exec.id
                resumable_job_status = latest_exec.status
            elif latest_exec.status in RESUMABLE_JOB_STATUSES and is_expired:
                latest_job_status = "EXPIRED"

        items.append(
            TripListItem(
                trip_id=t.id,
                display_label=_build_trip_display_label(t.id, brief_json),
                updated_at=t.updated_at,
                current_version=t.current_version,
                state=TripState(t.state),
                resumable_job_id=resumable_job_id,
                resumable_job_status=resumable_job_status,
                latest_job_status=latest_job_status,
                has_published_itinerary=t.itinerary_json is not None,
            )
        )

    return TripListResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
        has_more=has_more,
    )


@router.post("", response_model=TripResponse, status_code=status.HTTP_201_CREATED)
async def create_trip(
    request: CreateTripRequest,
    uow: UowDep,
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> TripResponse:
    """Creates a new Trip aggregate owned by the authenticated user and persists its initial version (v1)."""
    async with uow:
        trip = Trip(owner_id=current_user.id, current_version=0, state=TripState.DRAFT)
        await uow.trips.save(trip)

        command_id = uuid.uuid4()
        version = await uow.trips.commit_version(
            trip_id=trip.id,
            expected_base_version=0,
            brief=request.brief,
            command_id=command_id,
        )
        await uow.commit()

    return TripResponse(
        id=trip.id,
        owner_id=trip.owner_id,
        current_version=version.version,
        state=trip.state,
        brief=version.brief,
    )


@router.get("/{trip_id}", response_model=TripResponse)
async def get_trip(
    trip_id: uuid.UUID,
    uow: UowDep,
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> TripResponse:
    """Retrieves a Trip aggregate and its latest active brief snapshot."""
    async with uow:
        trip = await uow.trips.get_by_id(trip_id)
        if not trip:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Trip {trip_id} not found",
            )
        if trip.owner_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access forbidden: trip {trip_id} belongs to another tenant",
            )
        version_snapshot = await uow.trips.get_version(trip_id, trip.current_version)

    return TripResponse(
        id=trip.id,
        owner_id=trip.owner_id,
        current_version=trip.current_version,
        state=trip.state,
        status=trip.state.value if hasattr(trip.state, "value") else str(trip.state),
        brief=version_snapshot.brief if version_snapshot else None,
        current_route_id=trip.current_route_id,
    )


@router.post("/{trip_id}/brief", response_model=TripResponse)
async def update_trip_brief(
    trip_id: uuid.UUID,
    request: UpdateBriefRequest,
    uow: UowDep,
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> TripResponse:
    """Updates the trip brief with atomic optimistic locking.

    Enforces trip ownership, returns 409 Conflict if expected_base_version does not match
    current_version, and deduplicates repeated command_id requests idempotently.
    """
    async with uow:
        trip = await uow.trips.get_by_id(trip_id)
        if not trip:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Trip {trip_id} not found",
            )
        if trip.owner_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access forbidden: trip {trip_id} belongs to another tenant",
            )

        try:
            version = await uow.trips.commit_version(
                trip_id=trip_id,
                expected_base_version=request.expected_base_version,
                brief=request.brief,
                command_id=request.command_id,
            )
            await uow.commit()
        except TripVersionConflictError as e:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e),
            ) from e

    return TripResponse(
        id=trip.id,
        owner_id=trip.owner_id,
        current_version=version.version,
        state=trip.state,
        brief=version.brief,
    )


@router.post("/{trip_id}/plan", response_model=PlanJobResponse)
async def plan_trip(
    trip_id: uuid.UUID,
    uow: UowDep,
) -> PlanJobResponse:
    """Triggers end-to-end trip planning workflow and enqueues a durable job."""
    async with uow:
        trip = await uow.trips.get_by_id(trip_id)
        if not trip:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Trip {trip_id} not found",
            )
        snapshot = await uow.trips.get_version(trip_id, trip.current_version)
        if not snapshot:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Trip {trip_id} has no valid brief snapshot",
            )

        job = Job(
            type="trip_planning",
            payload={"trip_id": str(trip_id), "version": trip.current_version},
            status=JobStatus.PENDING,
            idempotency_key=f"plan_{trip_id}_v{trip.current_version}",
        )
        enqueued_job = await uow.jobs.enqueue(job)
        await uow.commit()

    # Execute workflow graph
    workflow_state = {
        "trip_id": str(trip_id),
        "version": trip.current_version,
        "brief": snapshot.brief.model_dump(mode="json"),
    }
    result = await trip_planning_workflow.ainvoke(workflow_state)

    return PlanJobResponse(
        job_id=enqueued_job.id,
        trip_id=trip_id,
        version=trip.current_version,
        status="completed" if result.get("status") == "completed" else "failed",
        result=result.get("proposal"),
    )


@router.post(
    "/{trip_id}/plans",
    response_model=AcceptedPlanResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_trip_plan(
    trip_id: uuid.UUID,
    request: StartPlanRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> AcceptedPlanResponse:
    """Accepts a trip planning job with owner-scoped idempotency reservation.

    Collector budget is derived authoritatively from the accepted brief snapshot through
    QueryPlanningService; client planning_options cannot alter budget or execution identity.
    """
    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key header is required for job acceptance.",
        )

    if request.workflow != "TRAVEL":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported workflow '{request.workflow}'. Only 'TRAVEL' is supported.",
        )

    planning_service = TripPlanningService()
    try:
        response_json = await planning_service.start_planning(
            session,
            trip_id=trip_id,
            owner_id=current_user.id,
            idempotency_key=idempotency_key.strip(),
            workflow=request.workflow,
            planning_options=request.planning_options,
            payload={
                "trip_id": str(trip_id),
                **request.model_dump(mode="json"),
            },
        )
    except TripNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except IdempotencyConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e

    return AcceptedPlanResponse(**response_json)


@router.get("/{trip_id}/itinerary", response_model=ItineraryResponse)
async def get_trip_itinerary(
    trip_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> ItineraryResponse:
    """Retrieves synthesized travel itinerary proposal with linked route map and diagnostics."""
    trip_stmt = select(TripModel).where(TripModel.id == trip_id)
    trip_res = await session.execute(trip_stmt)
    trip = trip_res.scalar_one_or_none()

    if not trip:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Trip {trip_id} not found",
        )

    if trip.owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access forbidden: trip {trip_id} belongs to another tenant",
        )

    if not trip.itinerary_json:
        # Check if planning job is in progress
        active_exec_stmt = select(ExecutionModel.id).where(
            ExecutionModel.trip_id == trip_id,
            ExecutionModel.status.in_(["CREATED", "RUNNING", "WAITING_TASKS"]),
        )
        active_exec = (await session.execute(active_exec_stmt)).scalars().first()
        if active_exec or trip.state == "planning":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Trip planning is in progress",
            )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Itinerary not found. No proposal has been published.",
        )

    proposal = dict(trip.itinerary_json)

    # Attach GeoJSON route map if current_route_id is linked
    map_geojson = None
    if trip.current_route_id:
        route_repo = RouteRepository(session)
        route_model = await route_repo.get_route_by_id(
            trip.current_route_id, owner_id=current_user.id
        )
        if route_model is not None:
            map_geojson = assemble_route_map_geojson(route_model)

    timezone = proposal.get("timezone") or "Asia/Kolkata"

    return ItineraryResponse(
        trip_id=trip.id,
        version=proposal.get("version", trip.current_version),
        state=trip.state,
        status=proposal.get("status", "ready_for_approval"),
        schedule=proposal.get("schedule"),
        budget_summary=proposal.get("budget_summary"),
        budget_lines=proposal.get("budget_lines", []),
        editorial_recommendations=proposal.get("editorial_recommendations", []),
        excluded_candidates=proposal.get("excluded_candidates", []),
        weather_advisories=proposal.get("weather_advisories", []),
        weather_status=proposal.get("weather_status", "WEATHER_UNAVAILABLE"),
        validated_candidates=proposal.get("validated_candidates", []),
        discovered_places=proposal.get("discovered_places", []),
        attractions_research=proposal.get("attractions_research", []),
        must_visit_conflicts=proposal.get("must_visit_conflicts", []),
        research_coverage=proposal.get("research_coverage"),
        food_research=proposal.get("food_research"),
        hidden_place_research=proposal.get("hidden_place_research"),
        accommodation_research=proposal.get("accommodation_research"),
        route_id=trip.current_route_id or proposal.get("route_id"),
        route_status=proposal.get("route_status"),
        routing_status=proposal.get("routing_status"),
        route_diagnostics=proposal.get("route_diagnostics", []),
        provider_diagnostics=proposal.get("provider_diagnostics", {}),
        map_geojson=map_geojson,
        timezone=timezone,
        generated_at=proposal.get("generated_at"),
    )


@router.get("/{trip_id}/weather", response_model=TripWeatherResponse)
async def get_trip_weather(
    trip_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
    current_user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> TripWeatherResponse:
    """Retrieves corridor weather advisory report with Open Meteo attribution."""
    trip_stmt = select(TripModel).where(TripModel.id == trip_id)
    trip_res = await session.execute(trip_stmt)
    trip = trip_res.scalar_one_or_none()

    if not trip:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Trip {trip_id} not found",
        )

    if trip.owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access forbidden: trip {trip_id} belongs to another tenant",
        )

    if not trip.itinerary_json:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Weather advisory not found. No proposal has been published.",
        )

    proposal = dict(trip.itinerary_json)
    weather_advisories = proposal.get("weather_advisories", [])
    weather_status = proposal.get("weather_status", "WEATHER_UNAVAILABLE")
    provider_diagnostics = proposal.get("provider_diagnostics", {})

    stops: list[dict[str, Any]] = []
    overall_caution: str | None = None
    ghat_caution: str | None = None

    for adv in weather_advisories:
        if isinstance(adv, dict):
            if "stop_name" in adv or "stopName" in adv:
                stops.append(adv)
            if adv.get("ghat_caution") and not ghat_caution:
                ghat_caution = adv.get("ghat_caution")
            if adv.get("overall_caution") and not overall_caution:
                overall_caution = adv.get("overall_caution")

    return TripWeatherResponse(
        trip_id=trip.id,
        weather_status=weather_status,
        weather_advisories=weather_advisories,
        overall_caution=overall_caution,
        ghat_caution=ghat_caution,
        attribution="Weather data by Open Meteo.com",
        stops=stops,
        diagnostics=provider_diagnostics.get("weather", {}),
    )
