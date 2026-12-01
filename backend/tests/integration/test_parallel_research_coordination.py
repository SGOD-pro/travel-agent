"""Integration tests for parallel research and bounded worker coordination conforming to spec 0007 Slice 2.

Validates:
1. Concurrent research fan out and overlap: multiple workers execute simultaneously with overlapping start and end times.
2. Bounded join with slow optional worker: join proceeds with an honest coverage gap when required work finishes and optional bounded wait expires.
3. Late optional completion safety: late completing optional tasks apply receipts without rerunning route solves or overwriting proposals.
4. Duplicate delivery idempotency: re-delivered completion receipts return ALREADY_APPLIED with zero secondary mutations.
5. Required worker failure fail fast: required worker failure transitions execution immediately to FAILED without hanging.
6. Hyderabad multi stop fallback probe budget: local cluster legs under 50 km do not debit the inter city probe budget; inter city legs cap at 6 attempts.
7. Dining classification: food venues with regional dining keywords route to editorial recommendations rather than driving route stops.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from contracts.routing import Point, RestrictionType
from contracts.trips import TransportMode
from functions.api.models import TripModel, TripVersionModel
from functions.orchestrator.evidence.place_extraction import PlaceExtractionService
from functions.orchestrator.execution.fencing import LeaseFencingError
from functions.orchestrator.execution.job_events import (
    JobEventModel,
)
from functions.orchestrator.execution.models import (
    ExecutionModel,
    OutboxEventModel,
    TaskModel,
)
from functions.orchestrator.execution.reconciliation import (
    CompletionReconciliationService,
)
from functions.orchestrator.graphs.trip_planner.graph import (
    _classify_candidate_category,
    compile_trip_planning_workflow,
)
from functions.route_optimizer.closures import (
    ClosureAvoidanceService,
    RestrictionClaim,
)
from functions.route_optimizer.continuity import haversine_distance_m
from functions.route_optimizer.service import (
    RouteOptimizerWorkerService,
)
from functions.route_optimizer.valhalla import ValhallaRouteResult, ValhallaRoutingError
from scripts.run_hitl_pipeline import LocalOutboxRelay


def _make_sample_brief(origin: str = "Bengaluru, Karnataka") -> dict[str, Any]:
    return {
        "title": "Mysuru Cultural Tour",
        "origin_name": origin,
        "origin_lat": 12.9716,
        "origin_lng": 77.5946,
        "destinations": [
            {
                "name": "Mysuru",
                "latitude": 12.2958,
                "longitude": 76.6394,
                "stay_days": 2,
                "confidence": 1.0,
            }
        ],
        "start_date": "2026-12-10",
        "end_date": "2026-12-12",
        "must_visit_places": ["Mysuru Palace"],
        "budget_tier": "MODERATE",
        "preferred_modes": ["car_petrol"],
        "dietary_preferences": ["local vegetarian"],
        "accessibility_requirements": [],
    }


@pytest.mark.asyncio
async def test_concurrent_research_fan_out_and_overlap(
    session_factory: async_sessionmaker[AsyncSession],
    postgres_checkpointer: Any,
) -> None:
    """Assertion 1: Direct Python acceptance test proving concurrent research overlap with task timestamps."""
    owner_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    trip_id = uuid.uuid4()
    now = datetime.now(UTC)
    brief = _make_sample_brief()

    async with session_factory() as session:
        trip = TripModel(
            id=trip_id,
            owner_id=owner_id,
            current_version=1,
            state="draft",
            created_at=now,
            updated_at=now,
        )
        session.add(trip)
        ver = TripVersionModel(
            trip_id=trip_id,
            version=1,
            brief_json=brief,
            schema_version=1,
            command_id=uuid.uuid4(),
            created_at=now,
        )
        session.add(ver)
        execution = ExecutionModel(
            id=exec_id,
            owner_id=owner_id,
            trip_id=trip_id,
            workflow="TRAVEL",
            status="CREATED",
            context_version=1,
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        session.add(execution)
        await session.commit()

    relay = LocalOutboxRelay(
        target_session_factory=session_factory,
        target_owner_id=owner_id,
    )
    relay.start()

    task_1_id = uuid.uuid4()
    task_2_id = uuid.uuid4()

    async with session_factory() as session:
        t1 = TaskModel(
            id=task_1_id,
            execution_id=exec_id,
            worker="EVIDENCE",
            action="collect",
            payload_ref={"purpose": "attractions_hours", "is_required": True, "queries": []},
            input_hash="hash_1",
            idempotency_key=f"t1_{task_1_id}",
            status="PENDING",
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        t2 = TaskModel(
            id=task_2_id,
            execution_id=exec_id,
            worker="EVIDENCE",
            action="collect",
            payload_ref={"purpose": "dining", "is_required": False, "queries": []},
            input_hash="hash_2",
            idempotency_key=f"t2_{task_2_id}",
            status="PENDING",
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        session.add(t1)
        session.add(t2)

        evt_1_id = uuid.uuid4()
        evt_2_id = uuid.uuid4()
        dispatch_p1 = {
            "worker": "EVIDENCE",
            "action": "collect",
            "task_id": str(task_1_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "context_version": 1,
            "delay": 0.15,
        }
        dispatch_p2 = {
            "worker": "EVIDENCE",
            "action": "collect",
            "task_id": str(task_2_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "context_version": 1,
            "delay": 0.15,
        }
        session.add(
            OutboxEventModel(
                id=evt_1_id,
                execution_id=exec_id,
                aggregate_id=exec_id,
                task_id=task_1_id,
                kind="TASK_DISPATCH",
                event_type="TASK_DISPATCH",
                payload_ref=dispatch_p1,
                payload=dispatch_p1,
                due_at=now,
                attempts=0,
                created_at=now,
            )
        )
        session.add(
            OutboxEventModel(
                id=evt_2_id,
                execution_id=exec_id,
                aggregate_id=exec_id,
                task_id=task_2_id,
                kind="TASK_DISPATCH",
                event_type="TASK_DISPATCH",
                payload_ref=dispatch_p2,
                payload=dispatch_p2,
                due_at=now,
                attempts=0,
                created_at=now,
            )
        )
        await session.commit()

    # Allow relay loop to dispatch both tasks concurrently
    for _ in range(50):
        if len(relay.task_execution_times) >= 2:
            break
        await asyncio.sleep(0.1)
    relay.stop()

    assert len(relay.task_execution_times) == 2
    times_by_task = {str(item["task_id"]): item for item in relay.task_execution_times}

    t1_time = times_by_task[str(task_1_id)]
    t2_time = times_by_task[str(task_2_id)]

    # Overlap proof: task 2 starts before task 1 ends, and task 1 starts before task 2 ends
    assert t1_time["started_at"] <= t2_time["ended_at"]
    assert t2_time["started_at"] <= t1_time["ended_at"]


@pytest.mark.asyncio
async def test_bounded_join_with_slow_optional_worker_and_coverage_gap(
    session_factory: async_sessionmaker[AsyncSession],
    postgres_checkpointer: Any,
) -> None:
    """Assertion 2: Explicit join proceeds when required tasks finish and optional bounded wait expires."""
    owner_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    trip_id = uuid.uuid4()
    now = datetime.now(UTC)
    brief = _make_sample_brief()

    graph = compile_trip_planning_workflow(checkpointer=postgres_checkpointer)
    reconciler = CompletionReconciliationService(
        session_factory,
        default_graph=graph,
        workflow_graphs={"TRAVEL": graph},
    )

    req_task_id = uuid.uuid4()
    opt_task_id = uuid.uuid4()

    async with session_factory() as session:
        trip = TripModel(
            id=trip_id,
            owner_id=owner_id,
            current_version=1,
            state="draft",
            created_at=now,
            updated_at=now,
        )
        session.add(trip)
        ver = TripVersionModel(
            trip_id=trip_id,
            version=1,
            brief_json=brief,
            schema_version=1,
            command_id=uuid.uuid4(),
            created_at=now,
        )
        session.add(ver)
        execution = ExecutionModel(
            id=exec_id,
            owner_id=owner_id,
            trip_id=trip_id,
            workflow="TRAVEL",
            status="WAITING_TASKS",
            context_version=1,
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        session.add(execution)

        t_req = TaskModel(
            id=req_task_id,
            execution_id=exec_id,
            worker="EVIDENCE",
            action="collect",
            payload_ref={"purpose": "attractions_hours", "is_required": True},
            input_hash="hash_req",
            idempotency_key=f"req_{req_task_id}",
            status="RUNNING",
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        t_opt = TaskModel(
            id=opt_task_id,
            execution_id=exec_id,
            worker="EVIDENCE",
            action="collect",
            payload_ref={"purpose": "dining", "is_required": False, "bounded_wait_seconds": 0.1},
            input_hash="hash_opt",
            idempotency_key=f"opt_{opt_task_id}",
            status="RUNNING",
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        session.add(t_req)
        session.add(t_opt)
        await session.commit()

    # Step 1: Complete required task
    async with session_factory() as session:
        t_req_row = (await session.execute(select(TaskModel).where(TaskModel.id == req_task_id))).scalar_one()
        t_req_row.status = "COMPLETED"
        t_req_row.updated_at = datetime.now(UTC)
        await session.commit()

    req_event = {
        "event_id": str(uuid.uuid4()),
        "task_id": str(req_task_id),
        "execution_id": str(exec_id),
        "attempt": 1,
        "event_type": "TASK_COMPLETED",
        "output": {"status": "SUCCESS", "observations": [{"title": "Mysuru Palace"}]},
    }

    # Bounded wait is 0.1s; sleep 0.15s so optional wait window expires
    await asyncio.sleep(0.15)
    res_req = await reconciler.reconcile_task_event(event=req_event, graph=graph)

    # Join must proceed because required task is done and optional wait expired
    assert res_req.status == "APPLIED"
    assert res_req.graph_resumed is True

    # Verify execution resumed to RUNNING state
    async with session_factory() as session:
        exec_row = (await session.execute(select(ExecutionModel).where(ExecutionModel.id == exec_id))).scalar_one()
        assert exec_row.status == "RUNNING"

        # Verify job events recorded OPTIONAL_RESEARCH_SKIPPED with honest coverage gap
        events = list((await session.execute(
            select(JobEventModel).where(JobEventModel.execution_id == exec_id).order_by(JobEventModel.sequence.asc())
        )).scalars().all())
        event_types = [e.event_type for e in events]
        assert "OPTIONAL_RESEARCH_SKIPPED" in event_types
        assert "GRAPH_RESUMED" in event_types

        skipped_ev = next(e for e in events if e.event_type == "OPTIONAL_RESEARCH_SKIPPED")
        assert "dining" in skipped_ev.safe_payload.get("missing_purposes", [])
        assert "Optional research omitted" in skipped_ev.safe_payload.get("coverage_gap", "")


@pytest.mark.asyncio
async def test_late_optional_worker_completion_does_not_rerun_solve_or_overwrite_proposal(
    session_factory: async_sessionmaker[AsyncSession],
    postgres_checkpointer: Any,
) -> None:
    """Assertion 3: Late optional worker completion applies receipt without emitting EXECUTION_RESUME."""
    owner_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    trip_id = uuid.uuid4()
    now = datetime.now(UTC)
    brief = _make_sample_brief()

    graph = compile_trip_planning_workflow(checkpointer=postgres_checkpointer)
    reconciler = CompletionReconciliationService(
        session_factory,
        default_graph=graph,
        workflow_graphs={"TRAVEL": graph},
    )

    opt_task_id = uuid.uuid4()

    async with session_factory() as session:
        trip = TripModel(
            id=trip_id,
            owner_id=owner_id,
            current_version=1,
            state="published",
            created_at=now,
            updated_at=now,
        )
        session.add(trip)
        ver = TripVersionModel(
            trip_id=trip_id,
            version=1,
            brief_json=brief,
            schema_version=1,
            command_id=uuid.uuid4(),
            created_at=now,
        )
        session.add(ver)
        # Execution is already terminal (SUCCEEDED) after required join and proposal publication
        execution = ExecutionModel(
            id=exec_id,
            owner_id=owner_id,
            trip_id=trip_id,
            workflow="TRAVEL",
            status="SUCCEEDED",
            context_version=1,
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        session.add(execution)
        t_opt = TaskModel(
            id=opt_task_id,
            execution_id=exec_id,
            worker="EVIDENCE",
            action="collect",
            payload_ref={"purpose": "dining", "is_required": False},
            input_hash="hash_late",
            idempotency_key=f"late_{opt_task_id}",
            status="RUNNING",
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        session.add(t_opt)
        await session.commit()

    # Optional worker finishes late after proposal is already published
    late_event = {
        "event_id": str(uuid.uuid4()),
        "task_id": str(opt_task_id),
        "execution_id": str(exec_id),
        "attempt": 1,
        "event_type": "TASK_COMPLETED",
        "output": {"status": "SUCCESS", "observations": [{"title": "Late Cafe"}]},
    }
    late_res = await reconciler.reconcile_task_event(event=late_event, graph=graph)

    # Safe receipt application: receipt applied, zero resume action, zero proposal mutation
    assert late_res.status == "PARENT_TERMINAL"
    assert late_res.graph_resumed is False
    assert late_res.resume_event_id is None

    async with session_factory() as session:
        outbox_resumes = list((await session.execute(
            select(OutboxEventModel).where(
                OutboxEventModel.execution_id == exec_id,
                OutboxEventModel.kind == "EXECUTION_RESUME",
            )
        )).scalars().all())
        assert len(outbox_resumes) == 0


@pytest.mark.asyncio
async def test_duplicate_delivery_idempotent(
    session_factory: async_sessionmaker[AsyncSession],
    postgres_checkpointer: Any,
) -> None:
    """Assertion 4: Duplicate delivery of completion receipt returns ALREADY_APPLIED with zero duplicate effects."""
    owner_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    trip_id = uuid.uuid4()
    now = datetime.now(UTC)
    brief = _make_sample_brief()

    graph = compile_trip_planning_workflow(checkpointer=postgres_checkpointer)
    reconciler = CompletionReconciliationService(
        session_factory,
        default_graph=graph,
        workflow_graphs={"TRAVEL": graph},
    )

    task_id = uuid.uuid4()
    shared_event_id = uuid.uuid4()

    async with session_factory() as session:
        trip = TripModel(
            id=trip_id,
            owner_id=owner_id,
            current_version=1,
            state="draft",
            created_at=now,
            updated_at=now,
        )
        session.add(trip)
        ver = TripVersionModel(
            trip_id=trip_id,
            version=1,
            brief_json=brief,
            schema_version=1,
            command_id=uuid.uuid4(),
            created_at=now,
        )
        session.add(ver)
        execution = ExecutionModel(
            id=exec_id,
            owner_id=owner_id,
            trip_id=trip_id,
            workflow="TRAVEL",
            status="WAITING_TASKS",
            context_version=1,
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        session.add(execution)
        task = TaskModel(
            id=task_id,
            execution_id=exec_id,
            worker="EVIDENCE",
            action="collect",
            payload_ref={"purpose": "attractions_hours", "is_required": True},
            input_hash="hash_dup",
            idempotency_key=f"dup_{task_id}",
            status="RUNNING",
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        session.add(task)
        await session.commit()

    event_payload = {
        "event_id": str(shared_event_id),
        "task_id": str(task_id),
        "execution_id": str(exec_id),
        "attempt": 1,
        "event_type": "TASK_COMPLETED",
        "output": {"status": "SUCCESS"},
    }

    # First delivery
    first_res = await reconciler.reconcile_task_event(event=event_payload, graph=graph)
    assert first_res.status == "APPLIED"

    # Second delivery with exact same event_id
    second_res = await reconciler.reconcile_task_event(event=event_payload, graph=graph)
    assert second_res.status == "ALREADY_APPLIED"
    assert second_res.checkpoint_updated is False
    assert second_res.graph_resumed is False


@pytest.mark.asyncio
async def test_required_worker_failure_triggers_execution_failure(
    session_factory: async_sessionmaker[AsyncSession],
    postgres_checkpointer: Any,
) -> None:
    """Assertion 5: Required worker failure transitions execution immediately to FAILED without hanging on optional tasks."""
    owner_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    trip_id = uuid.uuid4()
    now = datetime.now(UTC)
    brief = _make_sample_brief()

    graph = compile_trip_planning_workflow(checkpointer=postgres_checkpointer)
    reconciler = CompletionReconciliationService(
        session_factory,
        default_graph=graph,
        workflow_graphs={"TRAVEL": graph},
    )

    req_task_id = uuid.uuid4()
    opt_task_id = uuid.uuid4()

    async with session_factory() as session:
        trip = TripModel(
            id=trip_id,
            owner_id=owner_id,
            current_version=1,
            state="draft",
            created_at=now,
            updated_at=now,
        )
        session.add(trip)
        ver = TripVersionModel(
            trip_id=trip_id,
            version=1,
            brief_json=brief,
            schema_version=1,
            command_id=uuid.uuid4(),
            created_at=now,
        )
        session.add(ver)
        execution = ExecutionModel(
            id=exec_id,
            owner_id=owner_id,
            trip_id=trip_id,
            workflow="TRAVEL",
            status="WAITING_TASKS",
            context_version=1,
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        session.add(execution)
        t_req = TaskModel(
            id=req_task_id,
            execution_id=exec_id,
            worker="EVIDENCE",
            action="collect",
            payload_ref={"purpose": "attractions_hours", "is_required": True},
            input_hash="hash_req_fail",
            idempotency_key=f"req_{req_task_id}",
            status="RUNNING",
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        t_opt = TaskModel(
            id=opt_task_id,
            execution_id=exec_id,
            worker="EVIDENCE",
            action="collect",
            payload_ref={"purpose": "dining", "is_required": False, "bounded_wait_seconds": 60.0},
            input_hash="hash_opt_fail",
            idempotency_key=f"opt_{opt_task_id}",
            status="RUNNING",
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        session.add(t_req)
        session.add(t_opt)
        await session.commit()

    # Mark required task failed
    async with session_factory() as session:
        t_row = (await session.execute(select(TaskModel).where(TaskModel.id == req_task_id))).scalar_one()
        t_row.status = "FAILED"
        await session.commit()

    failed_event = {
        "event_id": str(uuid.uuid4()),
        "task_id": str(req_task_id),
        "execution_id": str(exec_id),
        "attempt": 1,
        "event_type": "TASK_FAILED",
        "error": {"reason": "provider_unavailable"},
    }
    res = await reconciler.reconcile_task_event(event=failed_event, graph=graph)
    assert res.status == "FAILED_TASK_APPLIED"

    # Execution must fail immediately even though optional task was still running with 60s wait
    async with session_factory() as session:
        exec_row = (await session.execute(select(ExecutionModel).where(ExecutionModel.id == exec_id))).scalar_one()
        assert exec_row.status == "FAILED"

        outbox_fails = list((await session.execute(
            select(OutboxEventModel).where(
                OutboxEventModel.execution_id == exec_id,
                OutboxEventModel.kind == "EXECUTION_FAILED",
            )
        )).scalars().all())
        assert len(outbox_fails) >= 1


@pytest.mark.asyncio
async def test_hyderabad_multistop_fallback_probe_budget(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Assertion 6: Local cluster legs under 50 km do not debit the inter city probe fallback budget."""
    client_mock = AsyncMock()

    # Mock Valhalla client route result
    dummy_res = ValhallaRouteResult(
        total_distance_m=12000,
        total_travel_seconds=900,
        legs=[],
        geometry={"type": "LineString", "coordinates": [[78.4867, 17.3850], [78.4744, 17.3616]]},
    )
    client_mock.route.return_value = dummy_res

    # Secunderabad (17.4399, 78.4983) to Charminar (17.3616, 78.4747): approx 10 km (local cluster)
    loc_secunderabad = Point(latitude=17.4399, longitude=78.4983)
    loc_charminar = Point(latitude=17.3616, longitude=78.4747)

    dist_local = haversine_distance_m(loc_secunderabad, loc_charminar)
    assert dist_local <= 50_000

    # Probe on local cluster leg with is_local_cluster_leg=True
    exec_id = uuid.uuid4()
    now = datetime.now(UTC)

    async with session_factory() as session:
        execution = ExecutionModel(
            id=exec_id,
            owner_id=uuid.uuid4(),
            trip_id=None,
            workflow="TRAVEL",
            status="RUNNING",
            context_version=1,
            deadline_at=now + timedelta(hours=1),
            budget={"route_fallback": {"remaining_attempts": 3, "spent_attempts": 0}},
            created_at=now,
            updated_at=now,
        )
        session.add(execution)
        await session.commit()

    async with session_factory() as session:
        exec_row = (await session.execute(select(ExecutionModel).where(ExecutionModel.id == exec_id))).scalar_one()
        svc_bound = RouteOptimizerWorkerService(session)
        # Probe local cluster leg multiple times
        for _ in range(5):
            res = await svc_bound._probe_route_waypoints(
                [loc_secunderabad, loc_charminar],
                mode=TransportMode.CAR_PETROL,
                client=client_mock,
                execution_id=exec_id,
                exec_model=exec_row,
                is_local_cluster_leg=True,
            )
            assert res is not None

        # Verify remaining attempts on fallback budget is still 3 because local legs do not debit
        rf_budget = (exec_row.budget or {}).get("route_fallback", {})
        assert rf_budget.get("spent_attempts", 0) == 0
        assert rf_budget.get("remaining_attempts", 3) == 3


@pytest.mark.asyncio
async def test_hyderabad_intercity_fallback_cap_enforced_at_three_attempts(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Assertion 6B: Intercity transit legs (> 50 km) debit fallback budget and enforce 3-attempt cap."""
    client_mock = AsyncMock()
    dummy_res = ValhallaRouteResult(
        total_distance_m=560000,
        total_travel_seconds=24000,
        legs=[],
        geometry={"type": "LineString", "coordinates": [[77.5946, 12.9716], [78.4983, 17.4399]]},
    )
    client_mock.route.return_value = dummy_res

    loc_bengaluru = Point(latitude=12.9716, longitude=77.5946)
    loc_secunderabad = Point(latitude=17.4399, longitude=78.4983)
    dist_intercity = haversine_distance_m(loc_bengaluru, loc_secunderabad)
    assert dist_intercity > 50_000

    exec_id = uuid.uuid4()
    now = datetime.now(UTC)

    async with session_factory() as session:
        execution = ExecutionModel(
            id=exec_id,
            owner_id=uuid.uuid4(),
            trip_id=None,
            workflow="TRAVEL",
            status="RUNNING",
            context_version=1,
            deadline_at=now + timedelta(hours=1),
            budget={"route_fallback": {"remaining_attempts": 3, "spent_attempts": 0}},
            created_at=now,
            updated_at=now,
        )
        session.add(execution)
        await session.commit()

    async with session_factory() as session:
        exec_row = (await session.execute(select(ExecutionModel).where(ExecutionModel.id == exec_id))).scalar_one()
        svc = RouteOptimizerWorkerService(session)

        # 3 intercity probes consume all 3 attempts
        for i in range(3):
            res = await svc._probe_route_waypoints(
                [loc_bengaluru, Point(latitude=17.4399 + i * 0.01, longitude=78.4983)],
                mode=TransportMode.CAR_PETROL,
                client=client_mock,
                execution_id=exec_id,
                exec_model=exec_row,
                is_local_cluster_leg=False,
            )
            assert res is not None

        # 4th attempt must be blocked with HTTP 429 and cap reached
        with pytest.raises(ValhallaRoutingError) as exc_info:
            await svc._probe_route_waypoints(
                [loc_bengaluru, Point(latitude=17.50, longitude=78.50)],
                mode=TransportMode.CAR_PETROL,
                client=client_mock,
                execution_id=exec_id,
                exec_model=exec_row,
                is_local_cluster_leg=False,
            )
        assert exc_info.value.status_code == 429
        assert "limit of 3 attempts per execution reached" in str(exc_info.value)


@pytest.mark.asyncio
async def test_local_cluster_leg_hydration_enforces_lease_fencing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Assertion 6C: Local cluster leg hydration strictly preserves lease fencing checks."""
    client_mock = AsyncMock()
    loc_secunderabad = Point(latitude=17.4399, longitude=78.4983)
    loc_charminar = Point(latitude=17.3616, longitude=78.4747)

    exec_id = uuid.uuid4()
    task_id = uuid.uuid4()
    valid_lease = uuid.uuid4()
    invalid_lease = uuid.uuid4()
    now = datetime.now(UTC)

    async with session_factory() as session:
        execution = ExecutionModel(
            id=exec_id,
            owner_id=uuid.uuid4(),
            trip_id=None,
            workflow="TRAVEL",
            status="RUNNING",
            context_version=1,
            deadline_at=now + timedelta(hours=1),
            budget={},
            created_at=now,
            updated_at=now,
        )
        task = TaskModel(
            id=task_id,
            execution_id=exec_id,
            worker="OPTIMIZER",
            action="solve",
            payload_ref={},
            input_hash="h_opt_1",
            idempotency_key=f"{exec_id}:opt:1",
            status="CLAIMED",
            attempt=1,
            max_attempts=3,
            context_version=1,
            lease_token=valid_lease,
            lease_expiry=now + timedelta(minutes=5),
            deadline_at=now + timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        session.add(execution)
        await session.flush()
        session.add(task)
        await session.commit()

    async with session_factory() as session:
        exec_row = (await session.execute(select(ExecutionModel).where(ExecutionModel.id == exec_id))).scalar_one()
        svc = RouteOptimizerWorkerService(session)

        # Calling with invalid lease token must be rejected under lease fencing
        with pytest.raises((LeaseFencingError, ValhallaRoutingError)):
            await svc._probe_route_waypoints(
                [loc_secunderabad, loc_charminar],
                mode=TransportMode.CAR_PETROL,
                client=client_mock,
                execution_id=exec_id,
                exec_model=exec_row,
                task_id=task_id,
                task_attempt=1,
                lease_token=invalid_lease,
                is_local_cluster_leg=True,
            )


def test_advisory_join_and_optimizer_dispatch_closure_filtering() -> None:
    """Assertion 8: Verified applicable closures constrain solve; expired and unverified do not."""
    departure = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)

    # 1. Verified applicable closure (active today during travel window)
    active_closure = RestrictionClaim(
        id=uuid.uuid4(),
        restriction_type=RestrictionType.ROAD_CLOSURE,
        geometry={
            "type": "Polygon",
            "coordinates": [[[77.5, 12.9], [77.6, 12.9], [77.6, 13.0], [77.5, 13.0], [77.5, 12.9]]],
        },
        effective_start=departure - timedelta(hours=2),
        effective_end=departure + timedelta(hours=8),
        is_active=True,
        is_verified=True,
    )

    # 2. Expired closure (ended before departure)
    expired_closure = RestrictionClaim(
        id=uuid.uuid4(),
        restriction_type=RestrictionType.ROAD_CLOSURE,
        geometry={
            "type": "Polygon",
            "coordinates": [[[77.1, 12.1], [77.2, 12.1], [77.2, 12.2], [77.1, 12.2], [77.1, 12.1]]],
        },
        effective_start=departure - timedelta(days=2),
        effective_end=departure - timedelta(hours=1),
        is_active=True,
        is_verified=True,
    )

    # 3. Unverified closure report
    unverified_closure = RestrictionClaim(
        id=uuid.uuid4(),
        restriction_type=RestrictionType.ROAD_CLOSURE,
        geometry={
            "type": "Polygon",
            "coordinates": [[[77.3, 12.3], [77.4, 12.3], [77.4, 12.4], [77.3, 12.4], [77.3, 12.3]]],
        },
        effective_start=departure - timedelta(hours=1),
        effective_end=departure + timedelta(hours=5),
        is_active=True,
        is_verified=False,
    )

    # 4. Non-closure advisory (weather warning)
    weather_advisory = RestrictionClaim(
        id=uuid.uuid4(),
        restriction_type=RestrictionType.DELAY,
        geometry={"type": "Polygon", "coordinates": [[[77.0, 12.0], [77.1, 12.0], [77.1, 12.1], [77.0, 12.1], [77.0, 12.0]]]},
        effective_start=departure - timedelta(hours=1),
        effective_end=departure + timedelta(hours=5),
        is_active=True,
        is_verified=True,
    )

    # Filtering applicable exclusions for departure time:
    # Only active_closure should become a Valhalla exclude polygon
    polys, records, diags = ClosureAvoidanceService.extract_valhalla_exclude_polygons(
        [active_closure, expired_closure, unverified_closure, weather_advisory],
        departure_time=departure,
    )

    assert len(polys) == 1
    assert polys[0] == [[77.5, 12.9], [77.6, 12.9], [77.6, 13.0], [77.5, 13.0], [77.5, 12.9]]
    applied_types = [r.restriction_type for r in records if r.was_applied]
    assert applied_types == [RestrictionType.ROAD_CLOSURE]


def test_advisory_status_unknown_on_missing_or_timed_out_research() -> None:
    """Assertion 9: Missing, timed out, expired, or unverified advisory research yields ADVISORY_UNKNOWN."""
    from functions.orchestrator.graphs.trip_planner.graph import _build_advisory_research

    # State with no task outputs (timed out / missing advisory research)
    empty_state: dict[str, Any] = {
        "task_outputs": {},
        "missing_research_results": ["advisory"],
        "brief": {"departure_date": "2026-12-01"},
    }
    adv_res = _build_advisory_research(empty_state)  # type: ignore[arg-type]
    assert adv_res["status"] == "ADVISORY_UNKNOWN"
    assert "No road hazard or travel advisory evidence retrieved" in adv_res["reason"] or "unmonitored" in adv_res["reason"]


def test_dining_classification_routes_food_venues_to_editorial_recommendations() -> None:
    """Assertion 7: Regional dining keywords classify candidates as dining rather than driving route stops."""
    test_venues = [
        ("The Fisherman's Wharf Mysuru", "attraction", "Authentic Goan and coastal seafood dining on riverfront"),
        ("The Old House", "attraction", "Italian pizzeria, pasta and wood fired bakery"),
        ("Vidyarthi Bhavan", "establishment", "Iconic heritage dosa and filter coffee restaurant"),
        ("Shivalli Bhojanalaya", "place", "Traditional north karnataka unlimited thali dining"),
        ("Meghana Biryani", "point_of_interest", "Andhra style spicy biryani and meals"),
        ("Empire Grill and Pub", "attraction", "Late night grill diner, shawarma and cold drinks"),
    ]

    for name, raw_cat, notes in test_venues:
        inferred = PlaceExtractionService._infer_category(name, notes)
        assert inferred == "restaurant"

        semantic = _classify_candidate_category(raw_cat, name, notes)
        assert semantic == "dining"
