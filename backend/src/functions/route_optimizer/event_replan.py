"""Event-triggered route replanning service conforming to spec 0007 AC-21.

Orchestrates:
1. Ingestion and spatiotemporal matching of typed road restriction events.
2. Authority, freshness, temporal overlap, vehicle mode, and route version validation.
3. Milestone progress streaming through job_events.
4. Automatic detour calculation via RouteReplanService preserving completed stops.
5. Inescapable closure handling failing closed with status INFEASIBLE and zero fabricated legs.
6. Detour proposal persistence and Human-in-the-Loop (HITL) approval barrier before route activation.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.routing import (
    Point,
    RoadRestrictionEvent,
    RouteReplanRequest,
    RouteStatus,
)
from contracts.trips import TransportMode
from functions.api.models import TripModel
from functions.orchestrator.execution.job_events import record_job_event
from functions.orchestrator.execution.models import (
    ExecutionModel,
    JobEventModel,
    TravelerQuestionModel,
)
from functions.orchestrator.hitl.service import TravelerAnswerService
from functions.orchestrator.routing.repository import RouteRepository
from functions.route_optimizer.closures import ClosureAvoidanceService, RestrictionClaim
from functions.route_optimizer.replan import RouteReplanService
from functions.route_optimizer.valhalla import ValhallaClient

logger = logging.getLogger(__name__)


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class EventReplanResult(BaseModel):
    """Result of processing a road restriction event."""

    model_config = ConfigDict(frozen=True)

    status: str
    is_applicable: bool = False
    is_duplicate: bool = False
    parent_route_id: UUID | None = None
    candidate_route_id: UUID | None = None
    question_id: UUID | None = None
    detection_delay_ms: float = 0.0
    computation_time_ms: float = 0.0
    duration_delta_seconds: int = 0
    distance_delta_m: int = 0
    reason: str | None = None


class ReplanApprovalResult(BaseModel):
    """Result of processing traveler approval decision for a replan detour."""

    model_config = ConfigDict(frozen=True)

    status: str
    active_route_id: UUID
    active_route_version: int
    decision: str
    message: str


class EventTriggeredReplanService:
    """Orchestrates event-triggered route replanning, detour proposals, and traveler approval gates."""

    def __init__(
        self,
        *,
        replan_service: RouteReplanService | None = None,
        valhalla_client: Any | None = None,
        route_repo: RouteRepository | None = None,
        answer_service: TravelerAnswerService | None = None,
    ) -> None:
        self._valhalla_client = valhalla_client or ValhallaClient()
        self._replan_service = replan_service or RouteReplanService(
            valhalla_client=self._valhalla_client
        )
        self._route_repo = route_repo
        self._answer_service = answer_service or TravelerAnswerService()

    async def process_restriction_event(
        self,
        session: AsyncSession,
        *,
        event: RoadRestrictionEvent,
        execution_id: UUID,
        owner_id: UUID,
        trip_id: UUID,
        current_location: Point,
        completed_stop_ids: list[UUID] | None = None,
        current_time: datetime | None = None,
        require_traveler_approval: bool = True,
        auto_adopt_threshold_minutes: int | None = None,
    ) -> EventReplanResult:
        """Processes a road restriction event against an active trip route.

        1. Checks duplicate delivery idempotency.
        2. Evaluates spatiotemporal matching against remaining uncompleted legs.
        3. Streams RESTRICTION_DETECTED milestone.
        4. Calculates candidate detour via RouteReplanService.
        5. Handles inescapable closures safely failing closed with INFEASIBLE.
        6. Stages HITL approval barrier or auto-adopts when within threshold.
        """
        now = _ensure_utc(current_time) or datetime.now(UTC)

        # 1. Acquire transaction scoped advisory lock on execution identifier
        lock_expr = sa.text("SELECT pg_advisory_xact_lock(hashtext('job_events:' || :exec_id))")
        await session.execute(lock_expr, {"exec_id": str(execution_id)})

        # 2. Duplicate delivery idempotency check
        dup_stmt = select(JobEventModel).where(
            JobEventModel.execution_id == execution_id,
            JobEventModel.safe_payload.contains({"event_id": str(event.event_id)}),
        )
        existing_evt = (await session.execute(dup_stmt)).scalars().first()
        if existing_evt is not None:
            return EventReplanResult(
                status="DUPLICATE_DELIVERY",
                is_applicable=True,
                is_duplicate=True,
                reason="Restriction event was already processed for this execution",
            )

        # 3. Lock execution and trip rows
        exec_stmt = select(ExecutionModel).where(ExecutionModel.id == execution_id).with_for_update()
        execution = (await session.execute(exec_stmt)).scalar_one_or_none()
        if execution is None:
            raise ValueError(f"Execution {execution_id} not found")
        if execution.owner_id != owner_id:
            raise PermissionError(f"Caller {owner_id} does not own execution {execution_id}")

        trip_stmt = (
            select(TripModel)
            .where(TripModel.id == trip_id, TripModel.owner_id == owner_id)
            .with_for_update()
        )
        trip = (await session.execute(trip_stmt)).scalar_one_or_none()
        if trip is None:
            raise ValueError(f"Trip {trip_id} not found for owner {owner_id}")
        if trip.current_route_id is None:
            raise ValueError(f"Trip {trip_id} has no active route to replan")

        # 4. Load active route
        repo = self._route_repo or RouteRepository(session)
        active_route_model = await repo.get_route_by_id(trip.current_route_id, owner_id=owner_id)
        if active_route_model is None:
            raise ValueError(f"Route {trip.current_route_id} not found")
        active_route = active_route_model.to_optimized_route()

        # 5. Evaluate spatiotemporal applicability
        match_res = ClosureAvoidanceService.match_restriction_to_route(
            active_route,
            event,
            completed_stop_ids=completed_stop_ids,
            current_time=now,
        )

        if not match_res.is_applicable:
            await record_job_event(
                session,
                execution_id=execution_id,
                event_type="RESTRICTION_EVALUATED",
                safe_payload={
                    "event_id": str(event.event_id),
                    "status": "IGNORED",
                    "reason": match_res.rejection_reason,
                },
            )
            return EventReplanResult(
                status=match_res.rejection_reason or "IGNORED",
                is_applicable=False,
                reason=match_res.rejection_reason,
            )

        # 6. Applicable closure detected! Measure detection delay and stream milestone
        detection_delay_ms = 0.0
        if event.published_at is not None:
            pub_utc = _ensure_utc(event.published_at)
            if pub_utc is not None:
                detection_delay_ms = max(0.0, (now - pub_utc).total_seconds() * 1000.0)

        await record_job_event(
            session,
            execution_id=execution_id,
            event_type="RESTRICTION_DETECTED",
            safe_payload={
                "event_id": str(event.event_id),
                "claim_id": str(event.claim_id) if event.claim_id else None,
                "affected_leg_order": match_res.affected_leg_order,
                "affected_leg_from": match_res.affected_leg_from,
                "affected_leg_to": match_res.affected_leg_to,
                "estimated_arrival": (
                    match_res.estimated_arrival_at_section.isoformat()
                    if match_res.estimated_arrival_at_section
                    else None
                ),
                "detection_delay_ms": detection_delay_ms,
                "spatial_intersection": True,
                "restriction_type": str(event.restriction_type),
            },
        )

        # 7. Stream replan started
        t0 = time.perf_counter()
        await record_job_event(
            session,
            execution_id=execution_id,
            event_type="REPLAN_STARTED",
            safe_payload={
                "event_id": str(event.event_id),
                "parent_route_id": str(active_route.id),
                "parent_route_version": active_route.route_version,
                "current_location": {
                    "latitude": current_location.latitude,
                    "longitude": current_location.longitude,
                },
                "completed_stop_ids": [str(s) for s in (completed_stop_ids or [])],
                "reason": (
                    f"Road closure on leg {match_res.affected_leg_order} "
                    f"({match_res.affected_leg_from} -> {match_res.affected_leg_to})"
                ),
            },
        )

        # 8. Calculate replacement detour
        claim = RestrictionClaim(
            id=event.event_id,
            claim_id=event.claim_id,
            restriction_type=event.restriction_type,
            geometry=event.geometry,
            allowed_modes=[],
            effective_start=event.effective_start,
            effective_end=event.effective_end,
            is_active=event.is_active,
            is_verified=event.is_verified,
            description=event.description,
        )

        eff_mode = (
            active_route.legs[0].transport_mode
            if active_route.legs
            else TransportMode.CAR_PETROL
        )
        replan_req = RouteReplanRequest(
            current_location=current_location,
            replan_at=now,
            completed_stop_ids=completed_stop_ids or [],
            expected_previous_version=active_route.route_version,
            transport_mode=eff_mode,
        )

        candidate_model = await self._replan_service.replan_and_persist(
            route_id=active_route.id,
            owner_id=owner_id,
            request=replan_req,
            route_repo=repo,
            restrictions=[claim],
            execution_id=execution_id,
        )
        comp_time_ms = (time.perf_counter() - t0) * 1000.0
        candidate_route = candidate_model.to_optimized_route()

        # 9. Handle inescapable closures (no feasible detour exists)
        if candidate_route.status == RouteStatus.INFEASIBLE:
            await record_job_event(
                session,
                execution_id=execution_id,
                event_type="REPLAN_FAILED",
                safe_payload={
                    "event_id": str(event.event_id),
                    "parent_route_id": str(active_route.id),
                    "candidate_route_id": str(candidate_model.id),
                    "status": "INFEASIBLE",
                    "reason": "NO_FEASIBLE_DETOUR: Affected segment is blocked with no valid bypass",
                    "blocked_leg": match_res.affected_leg_order,
                    "computation_time_ms": comp_time_ms,
                },
            )
            return EventReplanResult(
                status="INFEASIBLE",
                is_applicable=True,
                parent_route_id=active_route.id,
                candidate_route_id=candidate_model.id,
                detection_delay_ms=detection_delay_ms,
                computation_time_ms=comp_time_ms,
                reason="NO_FEASIBLE_DETOUR: Segment blocked with no valid bypass",
            )

        # 10. Feasible detour proposed
        dur_delta = max(0, candidate_route.total_travel_seconds - active_route.total_travel_seconds)
        dist_delta = candidate_route.total_distance_m - active_route.total_distance_m

        await record_job_event(
            session,
            execution_id=execution_id,
            event_type="REPLAN_PROPOSED",
            safe_payload={
                "event_id": str(event.event_id),
                "parent_route_id": str(active_route.id),
                "candidate_route_id": str(candidate_model.id),
                "candidate_version": candidate_route.route_version,
                "duration_delta_seconds": dur_delta,
                "distance_delta_m": dist_delta,
                "computation_time_ms": comp_time_ms,
            },
        )

        # 11. Automatic adoption vs HITL traveler approval barrier
        auto_adopt = False
        if not require_traveler_approval:
            thresh_s = (auto_adopt_threshold_minutes or 30) * 60
            has_dropped_mandatory = any(
                getattr(s, "is_skipped", False) and getattr(s, "is_must_visit", False)
                for s in candidate_route.stops
            )
            if dur_delta <= thresh_s and not has_dropped_mandatory:
                auto_adopt = True

        if auto_adopt:
            trip.current_route_id = candidate_model.id
            trip.current_version += 1
            trip.updated_at = now
            execution.updated_at = now

            await record_job_event(
                session,
                execution_id=execution_id,
                event_type="ROUTE_REPLANNED",
                safe_payload={
                    "parent_route_id": str(active_route.id),
                    "active_route_id": str(candidate_model.id),
                    "route_version": candidate_route.route_version,
                    "decision": "AUTO_ADOPTED",
                    "duration_delta_seconds": dur_delta,
                    "computation_time_ms": comp_time_ms,
                },
            )
            return EventReplanResult(
                status="AUTO_ADOPTED",
                is_applicable=True,
                parent_route_id=active_route.id,
                candidate_route_id=candidate_model.id,
                detection_delay_ms=detection_delay_ms,
                computation_time_ms=comp_time_ms,
                duration_delta_seconds=dur_delta,
                distance_delta_m=dist_delta,
                reason="Detour adopted automatically within threshold",
            )

        # Traveler approval required: post question in traveler_questions
        q_id = uuid.uuid4()
        delay_min = max(0, dur_delta // 60)
        question = TravelerQuestionModel(
            id=q_id,
            execution_id=execution_id,
            trip_id=trip_id,
            owner_id=owner_id,
            context_version=execution.context_version,
            question_key=f"replan_approval_{candidate_model.id}",
            question_type="CHOICE",
            prompt=(
                f"Road closure detected on leg {match_res.affected_leg_order} "
                f"({match_res.affected_leg_from} -> {match_res.affected_leg_to}). "
                f"A detour has been calculated ({delay_min} min delay). "
                f"Do you approve switching to route version {candidate_route.route_version}?"
            ),
            validation_rules={
                "choices": ["APPROVE", "REJECT"],
                "candidate_route_id": str(candidate_model.id),
                "parent_route_id": str(active_route.id),
            },
            status="PENDING",
            created_at=now,
        )
        session.add(question)
        execution.status = "WAITING_USER"
        execution.updated_at = now

        await record_job_event(
            session,
            execution_id=execution_id,
            event_type="QUESTION_ASKED",
            safe_payload={
                "question_id": str(q_id),
                "question_key": question.question_key,
                "candidate_route_id": str(candidate_model.id),
                "delay_minutes": delay_min,
            },
        )

        return EventReplanResult(
            status="WAITING_USER",
            is_applicable=True,
            parent_route_id=active_route.id,
            candidate_route_id=candidate_model.id,
            question_id=q_id,
            detection_delay_ms=detection_delay_ms,
            computation_time_ms=comp_time_ms,
            duration_delta_seconds=dur_delta,
            distance_delta_m=dist_delta,
            reason="Detour proposed and waiting for traveler approval",
        )

    async def submit_replan_approval(
        self,
        session: AsyncSession,
        *,
        question_id: UUID,
        caller_id: UUID,
        decision: str,
        expected_context_version: int | None = None,
    ) -> ReplanApprovalResult:
        """Processes traveler approval decision for a pending replan detour."""
        clean_decision = str(decision).upper().strip()
        if clean_decision not in ("APPROVE", "REJECT"):
            raise ValueError(f"Invalid decision '{decision}'; must be 'APPROVE' or 'REJECT'")

        # 1. Look up question row under lock
        q_stmt = (
            select(TravelerQuestionModel)
            .where(TravelerQuestionModel.id == question_id)
            .with_for_update()
        )
        question = (await session.execute(q_stmt)).scalar_one_or_none()
        if question is None:
            raise ValueError(f"Question {question_id} not found")
        if question.owner_id != caller_id:
            raise PermissionError(f"Caller {caller_id} does not own question {question_id}")

        cand_id_str = (question.validation_rules or {}).get("candidate_route_id")
        if not cand_id_str:
            raise ValueError("Question validation rules missing candidate_route_id")
        candidate_route_id = UUID(cand_id_str)

        # 2. Submit answer via answer service
        exp_ver = (
            expected_context_version
            if expected_context_version is not None
            else question.context_version
        )
        await self._answer_service.submit_answer(
            session,
            question_id=question_id,
            caller_id=caller_id,
            answer={"selected": clean_decision},
            expected_context_version=exp_ver,
        )

        # 3. Lock execution and trip
        exec_stmt = (
            select(ExecutionModel)
            .where(ExecutionModel.id == question.execution_id)
            .with_for_update()
        )
        execution = (await session.execute(exec_stmt)).scalar_one()

        trip: TripModel | None = None
        if execution.trip_id is not None:
            trip_stmt = (
                select(TripModel)
                .where(TripModel.id == execution.trip_id)
                .with_for_update()
            )
            trip = (await session.execute(trip_stmt)).scalar_one_or_none()

        repo = self._route_repo or RouteRepository(session)
        candidate_model = await repo.get_route_by_id(candidate_route_id, owner_id=caller_id)
        if candidate_model is None:
            raise ValueError(f"Candidate route {candidate_route_id} not found")

        now = datetime.now(UTC)

        if clean_decision == "APPROVE":
            if trip is not None:
                trip.current_route_id = candidate_route_id
                trip.updated_at = now

            execution.status = "SUCCEEDED"
            execution.updated_at = now

            await record_job_event(
                session,
                execution_id=execution.id,
                event_type="ROUTE_REPLANNED",
                safe_payload={
                    "parent_route_id": str(candidate_model.parent_route_id),
                    "active_route_id": str(candidate_route_id),
                    "route_version": candidate_model.route_version,
                    "decision": "APPROVE",
                },
            )
            await record_job_event(
                session,
                execution_id=execution.id,
                event_type="EXECUTION_SUCCEEDED",
                safe_payload={"message": "Detour route activated successfully"},
            )
            return ReplanApprovalResult(
                status="APPROVED",
                active_route_id=candidate_route_id,
                active_route_version=candidate_model.route_version,
                decision="APPROVE",
                message=f"Detour route {candidate_route_id} approved and made active",
            )
        else:
            # REJECT: active route remains the original route
            active_id = trip.current_route_id if trip else candidate_model.parent_route_id
            active_ver = candidate_model.route_version - 1

            execution.status = "SUCCEEDED"
            execution.updated_at = now

            await record_job_event(
                session,
                execution_id=execution.id,
                event_type="REPLAN_REJECTED",
                safe_payload={
                    "parent_route_id": str(candidate_model.parent_route_id),
                    "rejected_route_id": str(candidate_route_id),
                    "decision": "REJECT",
                },
            )
            await record_job_event(
                session,
                execution_id=execution.id,
                event_type="EXECUTION_SUCCEEDED",
                safe_payload={"message": "Original route preserved following detour rejection"},
            )
            return ReplanApprovalResult(
                status="REJECTED",
                active_route_id=active_id or candidate_route_id,
                active_route_version=max(1, active_ver),
                decision="REJECT",
                message="Detour route rejected; original route remains active",
            )


__all__ = [
    "EventReplanResult",
    "EventTriggeredReplanService",
    "ReplanApprovalResult",
]
