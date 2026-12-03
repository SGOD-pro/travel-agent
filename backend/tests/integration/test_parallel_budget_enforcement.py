"""Integration tests for parallel worker budget enforcement and isolation (0007 P0.6)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from functions.api.models import TripModel
from functions.evidence_collector.fixtures import (
    FixtureSearchAdapter,
    FixtureWebExtractionAdapter,
)
from functions.evidence_collector.service import (
    EvidenceCollectorService,
    TaskDispatchEnvelope,
)
from functions.orchestrator.execution.budget import (
    ensure_execution_budget_structure,
    ensure_route_fallback_budget_structure,
    reconcile_route_fallback_attempt,
    reserve_budget_entry,
    reserve_route_fallback_attempt,
)
from functions.orchestrator.execution.fencing import WorkerFencingService
from functions.orchestrator.execution.models import (
    ExecutionModel,
    TaskModel,
    WorkerResultModel,
)
from functions.orchestrator.execution.recovery import TaskRecoveryService


async def _seed_exec_with_tasks(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    budget: dict[str, Any],
    task_specs: list[dict[str, Any]],
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    owner_id = uuid.uuid4()
    trip_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    now = datetime.now(UTC)
    task_ids: list[uuid.UUID] = []

    async with session_factory() as session:
        async with session.begin():
            session.add(
                TripModel(
                    id=trip_id,
                    owner_id=owner_id,
                    current_version=1,
                    state="draft",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                ExecutionModel(
                    id=exec_id,
                    owner_id=owner_id,
                    trip_id=trip_id,
                    workflow="TRAVEL",
                    status="WAITING_TASKS",
                    context_version=1,
                    deadline_at=now + timedelta(minutes=30),
                    budget=budget,
                    created_at=now,
                    updated_at=now,
                )
            )
            for idx, spec in enumerate(task_specs):
                tid = uuid.uuid4()
                task_ids.append(tid)
                session.add(
                    TaskModel(
                        id=tid,
                        execution_id=exec_id,
                        worker=spec.get("worker", "EVIDENCE"),
                        action=spec.get("action", "collect"),
                        payload_ref=spec["payload"],
                        input_hash=f"hash_{idx}_{tid}",
                        idempotency_key=f"idem_{tid}",
                        attempt=0,
                        max_attempts=3,
                        context_version=1,
                        status="PENDING",
                        deadline_at=now + timedelta(minutes=15),
                        created_at=now,
                        updated_at=now,
                    )
                )
    return exec_id, task_ids


@pytest.mark.asyncio
async def test_concurrent_evidence_workers_cannot_exceed_execution_budget_cap(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Two concurrent EVIDENCE tasks share one execution cap and cannot exceed remaining_tool_calls."""
    initial_budget = {
        "remaining_tool_calls": 3,
        "remaining_cost_minor": 300,
        "currency": "INR",
        "cost_per_call_minor": 100,
    }
    payload_a = {"queries": ["a1", "a2"], "budget": initial_budget, "is_required": True}
    payload_b = {"queries": ["b1", "b2"], "budget": initial_budget, "is_required": False}

    exec_id, (task_a, task_b) = await _seed_exec_with_tasks(
        session_factory,
        budget=initial_budget,
        task_specs=[{"payload": payload_a}, {"payload": payload_b}],
    )

    shared_adapter = FixtureSearchAdapter()
    shared_extract = FixtureWebExtractionAdapter()

    async def _run_worker(tid: uuid.UUID, payload: dict[str, Any]) -> tuple[uuid.UUID, list[uuid.UUID]]:
        env = TaskDispatchEnvelope(
            event_id=uuid.uuid4(),
            execution_id=exec_id,
            task_id=tid,
            kind="TASK_DISPATCH",
            outbox_delivery_attempts=0,
            task_attempt=0,
            context_version=1,
            worker="EVIDENCE",
            action="collect",
            inner_payload=payload,
        )
        async with session_factory() as session:
            svc = EvidenceCollectorService(session)
            return await svc.execute_collection_task(
                env, adapter=shared_adapter, extraction_adapter=shared_extract
            )

    (res_a, _), (res_b, _) = await asyncio.gather(
        _run_worker(task_a, payload_a),
        _run_worker(task_b, payload_b),
    )

    # Combined provider calls across both concurrent workers must not exceed cap (3)
    assert shared_adapter.call_count == 3

    async with session_factory() as session:
        exec_row = await session.get(ExecutionModel, exec_id)
        assert exec_row is not None
        b = ensure_execution_budget_structure(exec_row.budget)
        assert b["remaining_tool_calls"] == 0
        assert b["spent_tool_calls"] == 3
        assert b["reserved_tool_calls"] == 0
        assert b["remaining_cost_minor"] == 0
        assert b["spent_cost_minor"] == 300

        wr_a = await session.get(WorkerResultModel, res_a)
        wr_b = await session.get(WorkerResultModel, res_b)
        assert wr_a is not None and wr_b is not None
        assert bool((wr_a.output_ref or {}).get("budget_exhausted")) or bool(
            (wr_b.output_ref or {}).get("budget_exhausted")
        )


@pytest.mark.asyncio
async def test_route_fallback_budget_is_isolated_from_evidence_budget(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Route fallback probes (cap=3) remain independent from exhausted evidence tool-call budget."""
    budget = ensure_route_fallback_budget_structure(
        {"remaining_tool_calls": 0, "remaining_cost_minor": 0, "spent_tool_calls": 5},
        default_cap=3,
    )
    exec_id, (task_id,) = await _seed_exec_with_tasks(
        session_factory,
        budget=budget,
        task_specs=[{"worker": "OPTIMIZER", "action": "solve", "payload": {"is_required": True}}],
    )

    async with session_factory() as session:
        fencing = WorkerFencingService(session)
        claim = await fencing.claim_task(
            message={
                "task_id": str(task_id),
                "execution_id": str(exec_id),
                "worker": "OPTIMIZER",
                "action": "solve",
                "attempt": 0,
                "context_version": 1,
            },
            worker="OPTIMIZER",
            action="solve",
        )

    for idx in range(3):
        async with session_factory() as session:
            res_id, denial = await reserve_route_fallback_attempt(
                session,
                execution_id=exec_id,
                probe_key=f"leg_{idx}",
                task_id=task_id,
                attempt=claim.attempt,
                lease_token=claim.lease_token,
            )
            assert res_id is not None and denial is None
            await reconcile_route_fallback_attempt(
                session,
                execution_id=exec_id,
                reservation_id=res_id,
                success=True,
                task_id=task_id,
                attempt=claim.attempt,
                lease_token=claim.lease_token,
            )

    # 4th probe must be denied by route_fallback cap=3
    async with session_factory() as session:
        res_4, denial_4 = await reserve_route_fallback_attempt(
            session,
            execution_id=exec_id,
            probe_key="leg_3",
            task_id=task_id,
            attempt=claim.attempt,
            lease_token=claim.lease_token,
        )
        assert res_4 is None and denial_4 == "budget_exhausted"

    async with session_factory() as session:
        exec_row = await session.get(ExecutionModel, exec_id)
        assert exec_row is not None and exec_row.budget is not None
        assert exec_row.budget["spent_tool_calls"] == 5
        assert exec_row.budget["route_fallback"]["spent_attempts"] == 3
        assert exec_row.budget["route_fallback"]["remaining_attempts"] == 0


@pytest.mark.asyncio
async def test_timeout_after_dispatch_preserves_uncertain_spend_and_retry_cannot_overspend(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Abandoned reservation marks uncertain spend so retry cannot spend the same 1-call allowance twice."""
    initial_budget = {
        "remaining_tool_calls": 1,
        "remaining_cost_minor": 100,
        "currency": "INR",
        "cost_per_call_minor": 100,
    }
    payload = {"queries": ["q1"], "budget": initial_budget, "is_required": True}
    exec_id, (task_id,) = await _seed_exec_with_tasks(
        session_factory,
        budget=initial_budget,
        task_specs=[{"payload": payload}],
    )

    # Simulate worker claim + budget reservation + timeout/crash before reconciliation
    async with session_factory() as session:
        fencing = WorkerFencingService(session)
        claim = await fencing.claim_task(
            message={
                "task_id": str(task_id),
                "execution_id": str(exec_id),
                "worker": "EVIDENCE",
                "action": "collect",
                "attempt": 0,
                "context_version": 1,
            },
            worker="EVIDENCE",
            action="collect",
        )
    async with session_factory() as session:
        res_id = await reserve_budget_entry(
            session,
            execution_id=exec_id,
            task_id=task_id,
            attempt=claim.attempt,
            lease_token=claim.lease_token,
            cost_minor=100,
        )
        assert res_id is not None

    # Expire lease and run recovery
    async with session_factory() as session:
        async with session.begin():
            t_row = await session.get(TaskModel, task_id)
            assert t_row is not None
            t_row.lease_expiry = datetime.now(UTC) - timedelta(seconds=10)

    recovery = TaskRecoveryService(session_factory=session_factory)
    rec = await recovery.recover_expired_leases(batch_size=10, execution_id=exec_id)
    assert task_id in rec.recovered_retried

    # Simulate retry backoff elapsed before worker retries attempt 1
    async with session_factory() as session:
        async with session.begin():
            t_row = await session.get(TaskModel, task_id)
            assert t_row is not None
            t_row.lease_expiry = None

    # Retry on attempt 1 must make 0 provider calls because uncertain spend consumed the 1-call cap
    adapter = FixtureSearchAdapter()
    env_retry = TaskDispatchEnvelope(
        event_id=uuid.uuid4(),
        execution_id=exec_id,
        task_id=task_id,
        kind="TASK_DISPATCH",
        outbox_delivery_attempts=1,
        task_attempt=1,
        context_version=1,
        worker="EVIDENCE",
        action="collect",
        inner_payload=payload,
    )
    async with session_factory() as session:
        svc = EvidenceCollectorService(session)
        await svc.execute_collection_task(env_retry, adapter=adapter)

    assert adapter.call_count == 0
    async with session_factory() as session:
        exec_row = await session.get(ExecutionModel, exec_id)
        assert exec_row is not None
        b = ensure_execution_budget_structure(exec_row.budget)
        assert b["uncertain_tool_calls"] == 1
        assert b["uncertain_cost_minor"] == 100
        assert b["reserved_tool_calls"] == 0
        assert b["remaining_tool_calls"] == 0
