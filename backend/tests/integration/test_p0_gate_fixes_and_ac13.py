"""Direct verification of P0 gate fixes (4afb5f2) and AC-13 browser escalation."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from functions.evidence_collector.service import EvidenceCollectorService
from functions.orchestrator.execution.budget import reserve_budget_entry
from functions.orchestrator.execution.checkpointer import TransactionBoundCheckpointer
from functions.orchestrator.execution.models import (
    ExecutionModel,
    OutboxEventModel,
    TaskModel,
)
from functions.orchestrator.execution.reconciliation import CompletionReconciliationService
from functions.orchestrator.execution.runner import GraphRunnerService
from functions.orchestrator.graphs.trip_planner.graph import (
    compile_trip_planning_workflow,
    escalate_dynamic_evidence_node,
)


@pytest.mark.asyncio
async def test_timed_join_flushes_skipped_research_to_postgres_checkpoint(
    session_factory: async_sessionmaker[AsyncSession],
    postgres_checkpointer: TransactionBoundCheckpointer,
) -> None:
    """Timed join flushes skipped_research_areas to PostgreSQL so a fresh checkpointer reads it."""
    now = datetime.now(UTC)
    exec_id = uuid.uuid4()
    req_id = uuid.uuid4()
    opt_id = uuid.uuid4()

    async with session_factory() as session:
        async with session.begin():
            session.add(
                ExecutionModel(
                    id=exec_id,
                    owner_id=uuid.uuid4(),
                    workflow="TRAVEL",
                    status="WAITING_TASKS",
                    context_version=1,
                    deadline_at=now + timedelta(hours=1),
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                TaskModel(
                    id=req_id,
                    execution_id=exec_id,
                    worker="EVIDENCE",
                    action="req",
                    payload_ref={"is_required": True, "purpose": "attractions_hours"},
                    input_hash="h1",
                    idempotency_key=f"{exec_id}:req",
                    attempt=0,
                    max_attempts=3,
                    context_version=1,
                    status="COMPLETED",
                    deadline_at=now + timedelta(minutes=5),
                    created_at=now,
                    updated_at=now - timedelta(seconds=5),
                )
            )
            session.add(
                TaskModel(
                    id=opt_id,
                    execution_id=exec_id,
                    worker="EVIDENCE",
                    action="opt",
                    payload_ref={
                        "is_required": False,
                        "purpose": "dining",
                        "bounded_wait_seconds": 1.0,
                    },
                    input_hash="h2",
                    idempotency_key=f"{exec_id}:opt",
                    attempt=0,
                    max_attempts=3,
                    context_version=1,
                    status="PENDING",
                    deadline_at=now + timedelta(minutes=5),
                    created_at=now,
                    updated_at=now,
                )
            )

    graph = compile_trip_planning_workflow(checkpointer=postgres_checkpointer)
    reconciler = CompletionReconciliationService(
        session_factory=session_factory,
        workflow_graphs={"TRAVEL": graph},
    )
    res = await reconciler.check_and_resume_bounded_joins(execution_id=exec_id)
    assert len(res) == 1
    assert res[0].graph_resumed is True

    # Fresh checkpointer in a new session must read persisted skipped_research_areas from PostgreSQL
    fresh_cp = TransactionBoundCheckpointer(session_factory=session_factory)
    tup = await fresh_cp.aget_tuple({"configurable": {"thread_id": str(exec_id)}})
    assert tup is not None
    channel_values = tup.checkpoint.get("channel_values", {})
    skipped = channel_values.get("skipped_research_areas", [])
    assert any(isinstance(x, dict) and x.get("purpose") == "dining" for x in skipped)

    async with session_factory() as session:
        resumes = list(
            (
                await session.execute(
                    select(OutboxEventModel).where(
                        OutboxEventModel.execution_id == exec_id,
                        OutboxEventModel.kind == "EXECUTION_RESUME",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(resumes) == 1


@pytest.mark.asyncio
async def test_budget_rejection_and_noop_init_release_row_lock_immediately(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """After budget exhaustion or no-op init, a second session can immediately acquire FOR UPDATE NOWAIT."""
    now = datetime.now(UTC)
    exec_id = uuid.uuid4()
    async with session_factory() as session:
        async with session.begin():
            session.add(
                ExecutionModel(
                    id=exec_id,
                    owner_id=uuid.uuid4(),
                    workflow="TRAVEL",
                    status="WAITING_TASKS",
                    context_version=1,
                    deadline_at=now + timedelta(hours=1),
                    budget={"remaining_tool_calls": 0, "remaining_cost_minor": 0},
                    created_at=now,
                    updated_at=now,
                )
            )

    # 1. No-op initialize_execution_budget_if_needed must release lock
    async with session_factory() as s1:
        svc = EvidenceCollectorService(s1)
        await svc.initialize_execution_budget_if_needed(exec_id, {"remaining_tool_calls": 5})
        async with session_factory() as s2:
            async with s2.begin():
                row = (
                    await s2.execute(
                        select(ExecutionModel)
                        .where(ExecutionModel.id == exec_id)
                        .with_for_update(nowait=True)
                    )
                ).scalar_one()
                assert row.id == exec_id

    # 2. Rejected reserve_budget_entry must release lock
    async with session_factory() as s1:
        res = await reserve_budget_entry(s1, execution_id=exec_id, cost_minor=100)
        assert res is None
        async with session_factory() as s2:
            async with s2.begin():
                row = (
                    await s2.execute(
                        select(ExecutionModel)
                        .where(ExecutionModel.id == exec_id)
                        .with_for_update(nowait=True)
                    )
                ).scalar_one()
                assert row.id == exec_id


def test_ac13_browser_escalation_dedup_cap_and_retry_isolation() -> None:
    """AC-13 caps 0007 browser escalation at 2 distinct URLs and deduplicates retries."""
    exec_id = str(uuid.uuid4())
    state = {
        "execution_id": exec_id,
        "trip_id": str(uuid.uuid4()),
        "task_outputs": {
            "t1": {
                "browser_requests": [
                    {"url": "https://example.com/a", "canonical_url": "https://example.com/a"},
                    {"url": "https://example.com/a?utm=1", "canonical_url": "https://example.com/a"},
                    {"url": "https://example.com/b", "canonical_url": "https://example.com/b"},
                    {"url": "https://example.com/c", "canonical_url": "https://example.com/c"},
                ]
            }
        },
        "dispatched_browser_urls": [],
    }
    out = escalate_dynamic_evidence_node(state)  # type: ignore[arg-type]
    assert len(out["pending_tasks"]) == 2
    assert len(out["dispatched_browser_urls"]) == 2
    assert set(out["dispatched_browser_urls"]) == {
        "https://example.com/a",
        "https://example.com/b",
    }
    assert all(t["max_attempts"] == 3 for t in out["pending_tasks"])
    # Retry / replay with dispatched_browser_urls already populated dispatches 0 new tasks
    state_retry = {
        **state,
        "dispatched_browser_urls": out["dispatched_browser_urls"],
    }
    out_retry = escalate_dynamic_evidence_node(state_retry)  # type: ignore[arg-type]
    assert out_retry["pending_tasks"] == []
