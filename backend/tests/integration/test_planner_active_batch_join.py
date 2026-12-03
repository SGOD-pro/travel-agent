"""Integration tests for scoping planner joins to the active dispatch batch."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from functions.orchestrator.execution.models import (
    ExecutionModel,
    JobEventModel,
    OutboxEventModel,
    TaskModel,
)
from functions.orchestrator.execution.reconciliation import CompletionReconciliationService
from functions.orchestrator.execution.runner import GraphRunnerService


class _FakeGraph:
    """Minimal multi-stage graph for TRAVEL execution with same context_version."""

    def __init__(self, stages: dict[int, list[dict[str, Any]]]) -> None:
        self._stages = stages
        self._stage_idx = 0
        self._state: dict[str, Any] = {}

    async def aget_state(self, config: dict[str, Any]) -> Any:
        has_next = self._stage_idx < len(self._stages)
        return type(
            "StateSnap",
            (),
            {
                "values": dict(self._state),
                "next": ("next_node",) if has_next else (),
                "config": config,
            },
        )()

    async def aupdate_state(
        self, config: dict[str, Any], values: dict[str, Any], as_node: str | None = None
    ) -> None:
        self._state.update(values)

    async def ainvoke(self, input_data: Any, config: dict[str, Any] | None = None) -> dict[str, Any]:
        tasks = self._stages.get(self._stage_idx, [])
        self._stage_idx += 1
        self._state["pending_tasks"] = tasks
        if not tasks and self._stage_idx >= len(self._stages):
            self._state["status"] = "SUCCEEDED"
        return dict(self._state)


async def _seed_execution(
    session_factory: async_sessionmaker,
    workflow: str = "TRAVEL",
) -> uuid.UUID:
    exec_id = uuid.uuid4()
    now = datetime.now(UTC)
    async with session_factory() as session:
        async with session.begin():
            session.add(
                ExecutionModel(
                    id=exec_id,
                    owner_id=uuid.uuid4(),
                    workflow=workflow,
                    status="CREATED",
                    context_version=1,
                    deadline_at=now + timedelta(hours=1),
                    created_at=now,
                    updated_at=now,
                )
            )
    return exec_id


async def _mark_task_status(
    session_factory: async_sessionmaker,
    task_id: uuid.UUID,
    status: str,
) -> None:
    async with session_factory() as session:
        async with session.begin():
            row = await session.get(TaskModel, task_id)
            assert row is not None
            row.status = status
            row.updated_at = datetime.now(UTC)


@pytest.mark.asyncio
async def test_historical_optional_task_does_not_affect_current_batch_join(
    session_factory: async_sessionmaker,
    postgres_checkpointer: Any,
) -> None:
    """Leaving an optional research task outstanding in batch 1 must not affect batch 2 join or coverage."""
    exec_id = await _seed_execution(session_factory, workflow="TRAVEL")
    req_1_id = uuid.uuid4()
    opt_1_id = uuid.uuid4()
    req_2_id = uuid.uuid4()

    graph = _FakeGraph(
        stages={
            0: [
                {
                    "task_id": str(req_1_id),
                    "worker": "EVIDENCE",
                    "action": "collect_required",
                    "payload": {"is_required": True, "purpose": "req_stage_1"},
                },
                {
                    "task_id": str(opt_1_id),
                    "worker": "EVIDENCE",
                    "action": "collect_optional",
                    "payload": {
                        "is_required": False,
                        "purpose": "opt_stage_1",
                        "bounded_wait_seconds": 0.0,
                    },
                },
            ],
            1: [
                {
                    "task_id": str(req_2_id),
                    "worker": "OPTIMIZER",
                    "action": "solve",
                    "payload": {"is_required": True, "purpose": "opt_stage_2"},
                }
            ],
        }
    )

    runner = GraphRunnerService(session_factory=session_factory)
    reconciler = CompletionReconciliationService(session_factory=session_factory)

    res1 = await runner.handle_execution_start(
        event={"execution_id": str(exec_id), "input": {"trip": "test"}},
        graph=graph,
    )
    assert res1.status == "WAITING_TASKS"
    assert set(res1.task_ids) == {req_1_id, opt_1_id}

    # Complete req_1; opt_1 remains PENDING with bounded_wait_seconds=0.0
    await _mark_task_status(session_factory, req_1_id, "COMPLETED")
    await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(req_1_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"ok": True},
        },
        graph=graph,
    )
    # Trigger bounded join if not already resumed on completion
    await reconciler.check_and_resume_bounded_joins(execution_id=exec_id, graph=graph)

    # Resume execution -> dispatches batch 2 (req_2), while opt_1 is STILL PENDING
    res2 = await runner.handle_execution_resume(
        event={"execution_id": str(exec_id)},
        graph=graph,
    )
    assert res2.status == "WAITING_TASKS"
    assert res2.task_ids == [req_2_id]

    # Complete req_2 in batch 2
    await _mark_task_status(session_factory, req_2_id, "COMPLETED")
    rec2 = await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(req_2_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"route": "ok"},
        },
        graph=graph,
    )
    assert rec2.graph_resumed is True

    # Batch 2 had NO optional tasks, so OPTIONAL_RESEARCH_SKIPPED must only be recorded once (for batch 1)
    async with session_factory() as session:
        skipped_events = list(
            (
                await session.execute(
                    select(JobEventModel).where(
                        JobEventModel.execution_id == exec_id,
                        JobEventModel.event_type == "OPTIONAL_RESEARCH_SKIPPED",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(skipped_events) == 1


@pytest.mark.asyncio
async def test_unfinished_required_task_in_current_batch_blocks_join(
    session_factory: async_sessionmaker,
    postgres_checkpointer: Any,
) -> None:
    """An unfinished required task in the current batch blocks join even if another required task completed."""
    exec_id = await _seed_execution(session_factory, workflow="TRAVEL")
    req_1_id = uuid.uuid4()
    req_2_id = uuid.uuid4()

    graph = _FakeGraph(
        stages={
            0: [
                {
                    "task_id": str(req_1_id),
                    "worker": "EVIDENCE",
                    "action": "collect_1",
                    "payload": {"is_required": True},
                },
                {
                    "task_id": str(req_2_id),
                    "worker": "EVIDENCE",
                    "action": "collect_2",
                    "payload": {"is_required": True},
                },
            ]
        }
    )

    runner = GraphRunnerService(session_factory=session_factory)
    reconciler = CompletionReconciliationService(session_factory=session_factory)

    await runner.handle_execution_start(
        event={"execution_id": str(exec_id), "input": {"trip": "test"}},
        graph=graph,
    )

    await _mark_task_status(session_factory, req_1_id, "COMPLETED")
    rec1 = await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(req_1_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"ok": True},
        },
        graph=graph,
    )
    assert rec1.graph_resumed is False

    bounded_res = await reconciler.check_and_resume_bounded_joins(execution_id=exec_id, graph=graph)
    assert bounded_res == []


@pytest.mark.asyncio
async def test_failed_required_task_in_current_batch_fails_execution(
    session_factory: async_sessionmaker,
    postgres_checkpointer: Any,
) -> None:
    """A failed required task in the current batch transitions execution to FAILED."""
    exec_id = await _seed_execution(session_factory, workflow="TRAVEL")
    req_1_id = uuid.uuid4()

    graph = _FakeGraph(
        stages={
            0: [
                {
                    "task_id": str(req_1_id),
                    "worker": "EVIDENCE",
                    "action": "collect_1",
                    "payload": {"is_required": True},
                }
            ]
        }
    )

    runner = GraphRunnerService(session_factory=session_factory)
    reconciler = CompletionReconciliationService(session_factory=session_factory)

    await runner.handle_execution_start(
        event={"execution_id": str(exec_id), "input": {"trip": "test"}},
        graph=graph,
    )

    await _mark_task_status(session_factory, req_1_id, "FAILED")
    rec = await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(req_1_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_FAILED",
            "error": {"reason": "provider_error"},
        },
        graph=graph,
    )
    assert rec.status == "FAILED_TASK_APPLIED"
    assert rec.graph_resumed is False

    async with session_factory() as session:
        exec_row = await session.get(ExecutionModel, exec_id)
        assert exec_row is not None
        assert exec_row.status == "FAILED"


@pytest.mark.asyncio
async def test_concurrent_duplicate_delivery_stages_exactly_one_resume(
    session_factory: async_sessionmaker,
    postgres_checkpointer: Any,
) -> None:
    """Concurrent/duplicate delivery of completion events stages exactly one EXECUTION_RESUME."""
    exec_id = await _seed_execution(session_factory, workflow="TRAVEL")
    req_1_id = uuid.uuid4()

    graph = _FakeGraph(
        stages={
            0: [
                {
                    "task_id": str(req_1_id),
                    "worker": "EVIDENCE",
                    "action": "collect_1",
                    "payload": {"is_required": True},
                }
            ]
        }
    )

    runner = GraphRunnerService(session_factory=session_factory)
    reconciler_a = CompletionReconciliationService(session_factory=session_factory)
    reconciler_b = CompletionReconciliationService(session_factory=session_factory)

    await runner.handle_execution_start(
        event={"execution_id": str(exec_id), "input": {"trip": "test"}},
        graph=graph,
    )

    event_id = str(uuid.uuid4())
    evt = {
        "event_id": event_id,
        "task_id": str(req_1_id),
        "execution_id": str(exec_id),
        "attempt": 0,
        "event_type": "TASK_COMPLETED",
        "output": {"ok": True},
    }

    await _mark_task_status(session_factory, req_1_id, "COMPLETED")
    res_a, res_b = await asyncio.gather(
        reconciler_a.reconcile_task_event(event=evt, graph=graph),
        reconciler_b.reconcile_task_event(event=evt, graph=graph),
    )
    assert sum(1 for r in (res_a, res_b) if r.graph_resumed) == 1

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
async def test_late_prior_stage_completion_cannot_republish_proposal(
    session_factory: async_sessionmaker,
    postgres_checkpointer: Any,
) -> None:
    """Late completion of a prior-stage optional task after execution SUCCEEDED does not emit EXECUTION_RESUME."""
    exec_id = await _seed_execution(session_factory, workflow="TRAVEL")
    req_1_id = uuid.uuid4()
    opt_1_id = uuid.uuid4()

    graph = _FakeGraph(
        stages={
            0: [
                {
                    "task_id": str(req_1_id),
                    "worker": "EVIDENCE",
                    "action": "collect_required",
                    "payload": {"is_required": True},
                },
                {
                    "task_id": str(opt_1_id),
                    "worker": "EVIDENCE",
                    "action": "collect_optional",
                    "payload": {"is_required": False, "bounded_wait_seconds": 0.0},
                },
            ],
            1: [],
        }
    )

    runner = GraphRunnerService(session_factory=session_factory)
    reconciler = CompletionReconciliationService(session_factory=session_factory)

    await runner.handle_execution_start(
        event={"execution_id": str(exec_id), "input": {"trip": "test"}},
        graph=graph,
    )
    await _mark_task_status(session_factory, req_1_id, "COMPLETED")
    await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(req_1_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"ok": True},
        },
        graph=graph,
    )
    await reconciler.check_and_resume_bounded_joins(execution_id=exec_id, graph=graph)
    res2 = await runner.handle_execution_resume(event={"execution_id": str(exec_id)}, graph=graph)
    assert res2.status == "SUCCEEDED"

    # Now execution is SUCCEEDED; late opt_1 completion arrives
    await _mark_task_status(session_factory, opt_1_id, "COMPLETED")
    late_res = await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(opt_1_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"late": True},
        },
        graph=graph,
    )
    assert late_res.status == "PARENT_TERMINAL"
    assert late_res.graph_resumed is False


@pytest.mark.asyncio
async def test_standalone_optimizer_completion_still_works(
    session_factory: async_sessionmaker,
    postgres_checkpointer: Any,
) -> None:
    """Standalone ROUTE_OPTIMIZATION workflow still terminalizes to SUCCEEDED."""
    exec_id = await _seed_execution(session_factory, workflow="ROUTE_OPTIMIZATION")
    opt_task_id = uuid.uuid4()

    graph = _FakeGraph(
        stages={
            0: [
                {
                    "task_id": str(opt_task_id),
                    "worker": "OPTIMIZER",
                    "action": "solve",
                    "payload": {"is_required": True},
                }
            ]
        }
    )

    runner = GraphRunnerService(session_factory=session_factory)
    reconciler = CompletionReconciliationService(session_factory=session_factory)

    await runner.handle_execution_start(
        event={"execution_id": str(exec_id), "input": {"trip": "test"}},
        graph=graph,
    )
    await _mark_task_status(session_factory, opt_task_id, "COMPLETED")
    rec = await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(opt_task_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"route_id": str(uuid.uuid4())},
        },
        graph=graph,
    )
    assert rec.status == "APPLIED"
    async with session_factory() as session:
        exec_row = await session.get(ExecutionModel, exec_id)
        assert exec_row is not None
        assert exec_row.status == "SUCCEEDED"


@pytest.mark.asyncio
async def test_dispatch_replay_with_existing_task_id_and_empty_dispatch(
    session_factory: async_sessionmaker,
    postgres_checkpointer: Any,
) -> None:
    """Replaying a dispatch with an existing task ID must not strand or duplicate resumes."""
    exec_id = await _seed_execution(session_factory, workflow="TRAVEL")
    req_1_id = uuid.uuid4()

    graph = _FakeGraph(
        stages={
            0: [
                {
                    "task_id": str(req_1_id),
                    "worker": "EVIDENCE",
                    "action": "collect_1",
                    "idempotency_key": f"{exec_id}:collect_1:fixed",
                    "payload": {"is_required": True},
                }
            ],
            1: [],
        }
    )

    runner = GraphRunnerService(session_factory=session_factory)
    res1 = await runner.handle_execution_start(
        event={"execution_id": str(exec_id), "input": {"trip": "test"}},
        graph=graph,
    )
    assert res1.status == "WAITING_TASKS"
    assert res1.task_ids == [req_1_id]

    # Replay handle_execution_resume while WAITING_TASKS: must not create empty wait or duplicate resume
    res_replay = await runner.handle_execution_resume(
        event={"execution_id": str(exec_id)},
        graph=graph,
    )
    assert res_replay.status == "WAITING_TASKS"
    assert res_replay.graph_advanced is False


@pytest.mark.asyncio
async def test_late_completion_from_previous_batch_racing_timed_join(
    session_factory: async_sessionmaker,
    postgres_checkpointer: Any,
) -> None:
    """Late completion from batch 1 during batch 2 WAITING_TASKS cannot release/fail batch 2 or change coverage."""
    exec_id = await _seed_execution(session_factory, workflow="TRAVEL")
    req_1_id = uuid.uuid4()
    opt_1_id = uuid.uuid4()
    req_2_id = uuid.uuid4()

    graph = _FakeGraph(
        stages={
            0: [
                {
                    "task_id": str(req_1_id),
                    "worker": "EVIDENCE",
                    "action": "collect_req_1",
                    "payload": {"is_required": True, "purpose": "req_1"},
                },
                {
                    "task_id": str(opt_1_id),
                    "worker": "EVIDENCE",
                    "action": "collect_opt_1",
                    "payload": {
                        "is_required": False,
                        "purpose": "opt_1",
                        "bounded_wait_seconds": 0.0,
                    },
                },
            ],
            1: [
                {
                    "task_id": str(req_2_id),
                    "worker": "OPTIMIZER",
                    "action": "solve",
                    "payload": {"is_required": True, "purpose": "opt_stage_2"},
                }
            ],
            2: [],
        }
    )

    runner = GraphRunnerService(session_factory=session_factory)
    reconciler = CompletionReconciliationService(session_factory=session_factory)

    await runner.handle_execution_start(
        event={"execution_id": str(exec_id), "input": {"trip": "test"}},
        graph=graph,
    )
    await _mark_task_status(session_factory, req_1_id, "COMPLETED")
    await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(req_1_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"ok": True},
        },
        graph=graph,
    )
    await reconciler.check_and_resume_bounded_joins(execution_id=exec_id, graph=graph)

    # Enter batch 2 (req_2_id is PENDING)
    res2 = await runner.handle_execution_resume(event={"execution_id": str(exec_id)}, graph=graph)
    assert res2.status == "WAITING_TASKS"
    assert res2.task_ids == [req_2_id]

    # Late completion of batch 1's opt_1_id arrives while batch 2 is WAITING_TASKS
    await _mark_task_status(session_factory, opt_1_id, "COMPLETED")
    late_res = await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(opt_1_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"late_opt": True},
        },
        graph=graph,
    )
    assert late_res.graph_resumed is False

    # Timed join check while req_2_id is still PENDING must not resume
    timed_res = await reconciler.check_and_resume_bounded_joins(execution_id=exec_id, graph=graph)
    assert timed_res == []

    # Now complete req_2_id -> exactly one EXECUTION_RESUME for batch 2
    await _mark_task_status(session_factory, req_2_id, "COMPLETED")
    rec2 = await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(req_2_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"route": "ok"},
        },
        graph=graph,
    )
    assert rec2.graph_resumed is True


@pytest.mark.asyncio
async def test_legacy_waiting_tasks_without_task_ids_falls_back_cleanly(
    session_factory: async_sessionmaker,
    postgres_checkpointer: Any,
) -> None:
    """Legacy TASKS_DISPATCHED events without task_ids fall back to execution-wide task scoping."""
    exec_id = await _seed_execution(session_factory, workflow="TRAVEL")
    task_id = uuid.uuid4()
    now = datetime.now(UTC)

    async with session_factory() as session:
        async with session.begin():
            exec_row = await session.get(ExecutionModel, exec_id)
            assert exec_row is not None
            exec_row.status = "WAITING_TASKS"
            session.add(
                TaskModel(
                    id=task_id,
                    execution_id=exec_id,
                    worker="EVIDENCE",
                    action="collect_legacy",
                    payload_ref={"is_required": True},
                    input_hash="legacy_hash",
                    idempotency_key=f"{exec_id}:legacy",
                    attempt=0,
                    max_attempts=3,
                    context_version=1,
                    status="COMPLETED",
                    deadline_at=now + timedelta(hours=1),
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                JobEventModel(
                    id=uuid.uuid4(),
                    execution_id=exec_id,
                    sequence=1,
                    event_type="TASKS_DISPATCHED",
                    safe_payload={"count": 1, "status": "WAITING_TASKS"},
                    timestamp=now,
                )
            )

    reconciler = CompletionReconciliationService(session_factory=session_factory)
    res = await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(task_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"ok": True},
        },
        graph=None,
    )
    assert res.graph_resumed is True
