"""Integration tests for execution and task deadline calculation and enforcement (0007 P0.4)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from functions.orchestrator.execution.fencing import DeadlineExceededError, WorkerFencingService
from functions.orchestrator.execution.models import ExecutionModel, JobEventModel, TaskModel
from functions.orchestrator.execution.reconciliation import CompletionReconciliationService
from functions.orchestrator.execution.recovery import TaskRecoveryService
from functions.orchestrator.execution.runner import GraphRunnerService


class _SingleBatchGraph:
    def __init__(self, tasks: list[dict[str, Any]]) -> None:
        self._tasks = tasks
        self._ran = False
        self._state: dict[str, Any] = {}

    async def aget_state(self, config: dict[str, Any]) -> Any:
        return type(
            "StateSnap",
            (),
            {
                "values": dict(self._state),
                "next": ("next_node",) if not self._ran else (),
                "config": config,
            },
        )()

    async def aupdate_state(
        self, config: dict[str, Any], values: dict[str, Any], as_node: str | None = None
    ) -> None:
        self._state.update(values)

    async def ainvoke(self, input_data: Any, config: dict[str, Any] | None = None) -> dict[str, Any]:
        self._ran = True
        self._state["pending_tasks"] = self._tasks
        return dict(self._state)


async def _seed_execution(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    deadline_at: datetime,
    workflow: str = "TRAVEL",
) -> uuid.UUID:
    exec_id = uuid.uuid4()
    now = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
    async with session_factory() as session:
        async with session.begin():
            session.add(
                ExecutionModel(
                    id=exec_id,
                    owner_id=uuid.uuid4(),
                    workflow=workflow,
                    status="CREATED",
                    context_version=1,
                    deadline_at=deadline_at,
                    created_at=now,
                    updated_at=now,
                )
            )
    return exec_id


@pytest.mark.asyncio
async def test_earlier_task_deadline_wins_over_later_execution_deadline(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later execution.deadline_at must not override an earlier task deadline_seconds."""
    fixed_now = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(
        "functions.orchestrator.execution.runner.datetime",
        type("FixedDT", (), {"now": staticmethod(lambda tz=None: fixed_now)}),
    )

    exec_deadline = fixed_now + timedelta(hours=1)
    exec_id = await _seed_execution(session_factory, deadline_at=exec_deadline)
    task_id = uuid.uuid4()

    graph = _SingleBatchGraph(
        tasks=[
            {
                "task_id": str(task_id),
                "worker": "EVIDENCE",
                "action": "collect_required",
                "deadline_seconds": 30,
                "payload": {"is_required": True},
            }
        ]
    )

    runner = GraphRunnerService(session_factory=session_factory)
    res = await runner.handle_execution_start(
        event={"execution_id": str(exec_id), "input": {"trip": "test"}},
        graph=graph,
    )
    assert res.status == "WAITING_TASKS"

    async with session_factory() as session:
        task_row = await session.get(TaskModel, task_id)
        assert task_row is not None
        assert task_row.deadline_at == fixed_now + timedelta(seconds=30)


@pytest.mark.asyncio
async def test_execution_deadline_wins_and_optional_ceiling_applies(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Execution deadline wins when earlier; optional research caps at 45s while preserving shorter limits."""
    fixed_now = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(
        "functions.orchestrator.execution.runner.datetime",
        type("FixedDT", (), {"now": staticmethod(lambda tz=None: fixed_now)}),
    )

    # Case 1: Execution deadline (20s) is earlier than task deadline (120s) and optional ceiling (45s)
    exec_short = await _seed_execution(session_factory, deadline_at=fixed_now + timedelta(seconds=20))
    t_req_short = uuid.uuid4()
    t_opt_short = uuid.uuid4()
    runner = GraphRunnerService(session_factory=session_factory)
    await runner.handle_execution_start(
        event={"execution_id": str(exec_short), "input": {"trip": "test"}},
        graph=_SingleBatchGraph(
            tasks=[
                {
                    "task_id": str(t_req_short),
                    "worker": "EVIDENCE",
                    "action": "req",
                    "deadline_seconds": 120,
                    "payload": {"is_required": True},
                },
                {
                    "task_id": str(t_opt_short),
                    "worker": "EVIDENCE",
                    "action": "opt",
                    "deadline_seconds": 120,
                    "payload": {"is_required": False},
                },
            ]
        ),
    )
    async with session_factory() as session:
        r_short = await session.get(TaskModel, t_req_short)
        o_short = await session.get(TaskModel, t_opt_short)
        assert r_short is not None and o_short is not None
        assert r_short.deadline_at == fixed_now + timedelta(seconds=20)
        assert o_short.deadline_at == fixed_now + timedelta(seconds=20)

    # Case 2: Execution deadline is 1h; optional 120s caps at 45s; optional 15s stays 15s
    exec_long = await _seed_execution(session_factory, deadline_at=fixed_now + timedelta(hours=1))
    t_opt_cap = uuid.uuid4()
    t_opt_15 = uuid.uuid4()
    await runner.handle_execution_start(
        event={"execution_id": str(exec_long), "input": {"trip": "test"}},
        graph=_SingleBatchGraph(
            tasks=[
                {
                    "task_id": str(t_opt_cap),
                    "worker": "EVIDENCE",
                    "action": "opt_cap",
                    "deadline_seconds": 120,
                    "payload": {"is_required": False},
                },
                {
                    "task_id": str(t_opt_15),
                    "worker": "EVIDENCE",
                    "action": "opt_15",
                    "deadline_seconds": 15,
                    "payload": {"is_required": False},
                },
            ]
        ),
    )
    async with session_factory() as session:
        o_cap = await session.get(TaskModel, t_opt_cap)
        o_15 = await session.get(TaskModel, t_opt_15)
        assert o_cap is not None and o_15 is not None
        assert o_cap.deadline_at == fixed_now + timedelta(seconds=45)
        assert o_15.deadline_at == fixed_now + timedelta(seconds=15)


@pytest.mark.asyncio
async def test_expired_work_cannot_be_claimed_and_optional_timeout_reports_coverage_gap(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Expired tasks are rejected by FencingService; expired optional task reports coverage gap when required completes."""
    now = datetime.now(UTC)
    exec_id = await _seed_execution(session_factory, deadline_at=now + timedelta(hours=1))
    req_id = uuid.uuid4()
    opt_id = uuid.uuid4()

    runner = GraphRunnerService(session_factory=session_factory)
    await runner.handle_execution_start(
        event={"execution_id": str(exec_id), "input": {"trip": "test"}},
        graph=_SingleBatchGraph(
            tasks=[
                {
                    "task_id": str(req_id),
                    "worker": "EVIDENCE",
                    "action": "req",
                    "deadline_seconds": 300,
                    "payload": {"is_required": True, "purpose": "req_main"},
                },
                {
                    "task_id": str(opt_id),
                    "worker": "EVIDENCE",
                    "action": "opt",
                    "deadline_seconds": 1,
                    "payload": {
                        "is_required": False,
                        "purpose": "opt_slow",
                        "bounded_wait_seconds": 0.0,
                    },
                },
            ]
        ),
    )

    # Expire opt_id in DB and verify FencingService rejects claim
    async with session_factory() as session:
        async with session.begin():
            opt_row = await session.get(TaskModel, opt_id)
            assert opt_row is not None
            opt_row.deadline_at = now - timedelta(seconds=5)

    async with session_factory() as session:
        fencing = WorkerFencingService(session)
        with pytest.raises(DeadlineExceededError):
            await fencing.claim_task(
                message={
                    "task_id": str(opt_id),
                    "execution_id": str(exec_id),
                    "worker": "EVIDENCE",
                    "action": "opt",
                    "attempt": 0,
                    "context_version": 1,
                },
                worker="EVIDENCE",
                action="opt",
            )

    # Complete required task -> batch proceeds and records OPTIONAL_RESEARCH_SKIPPED for opt_slow
    async with session_factory() as session:
        async with session.begin():
            req_row = await session.get(TaskModel, req_id)
            assert req_row is not None
            req_row.status = "COMPLETED"
            req_row.updated_at = now

    reconciler = CompletionReconciliationService(session_factory=session_factory)
    rec = await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(req_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"ok": True},
        },
        graph=None,
    )
    assert rec.graph_resumed is True

    async with session_factory() as session:
        skipped = list(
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
        assert len(skipped) == 1
        assert "opt_slow" in skipped[0].safe_payload.get("missing_purposes", [])


@pytest.mark.asyncio
async def test_late_completion_rejected_and_retry_keeps_original_deadline(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Retry preserves original persisted deadline_at; late completion after expiry raises DeadlineExceededError."""
    now = datetime.now(UTC)
    exec_id = await _seed_execution(session_factory, deadline_at=now + timedelta(hours=1))
    task_id = uuid.uuid4()

    runner = GraphRunnerService(session_factory=session_factory)
    await runner.handle_execution_start(
        event={"execution_id": str(exec_id), "input": {"trip": "test"}},
        graph=_SingleBatchGraph(
            tasks=[
                {
                    "task_id": str(task_id),
                    "worker": "EVIDENCE",
                    "action": "collect",
                    "deadline_seconds": 120,
                    "payload": {"is_required": True},
                }
            ]
        ),
    )

    async with session_factory() as session:
        t_initial = await session.get(TaskModel, task_id)
        assert t_initial is not None
        original_deadline = t_initial.deadline_at

    # Claim attempt 0 and fail with retryable=True -> deadline_at must remain unchanged
    async with session_factory() as session:
        fencing = WorkerFencingService(session)
        claim_0 = await fencing.claim_task(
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
        await fencing.fail_task(
            execution_id=exec_id,
            task_id=task_id,
            lease_token=claim_0.lease_token,
            error={"reason": "transient"},
            retryable=True,
            backoff_seconds=0,
        )

    async with session_factory() as session:
        t_after_retry = await session.get(TaskModel, task_id)
        assert t_after_retry is not None
        assert t_after_retry.status == "PENDING"
        assert t_after_retry.attempt == 1
        assert t_after_retry.deadline_at == original_deadline

    # Claim attempt 1, then expire task.deadline_at -> complete_task must raise DeadlineExceededError
    async with session_factory() as session:
        fencing = WorkerFencingService(session)
        claim_1 = await fencing.claim_task(
            message={
                "task_id": str(task_id),
                "execution_id": str(exec_id),
                "worker": "EVIDENCE",
                "action": "collect",
                "attempt": 1,
                "context_version": 1,
            },
            worker="EVIDENCE",
            action="collect",
        )

    async with session_factory() as session:
        async with session.begin():
            t_exp = await session.get(TaskModel, task_id)
            assert t_exp is not None
            t_exp.deadline_at = datetime.now(UTC) - timedelta(seconds=5)

    async with session_factory() as session:
        fencing = WorkerFencingService(session)
        with pytest.raises(DeadlineExceededError):
            await fencing.complete_task(
                execution_id=exec_id,
                task_id=task_id,
                lease_token=claim_1.lease_token,
                output={"ok": True},
            )


@pytest.mark.asyncio
async def test_expired_required_task_fails_execution_via_recovery_and_reconciliation(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An expired required task is failed by recovery and transitions the execution to FAILED."""
    now = datetime.now(UTC)
    exec_id = await _seed_execution(session_factory, deadline_at=now + timedelta(hours=1))
    req_id = uuid.uuid4()

    runner = GraphRunnerService(session_factory=session_factory)
    await runner.handle_execution_start(
        event={"execution_id": str(exec_id), "input": {"trip": "test"}},
        graph=_SingleBatchGraph(
            tasks=[
                {
                    "task_id": str(req_id),
                    "worker": "EVIDENCE",
                    "action": "req",
                    "deadline_seconds": 60,
                    "payload": {"is_required": True},
                }
            ]
        ),
    )

    async with session_factory() as session:
        async with session.begin():
            req_row = await session.get(TaskModel, req_id)
            assert req_row is not None
            req_row.deadline_at = datetime(2000, 1, 1, tzinfo=UTC)

    recovery = TaskRecoveryService(session_factory=session_factory)
    rec_summary = await recovery.recover_expired_leases(batch_size=10, execution_id=exec_id)
    assert req_id in rec_summary.recovered_failed

    reconciler = CompletionReconciliationService(session_factory=session_factory)
    await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(req_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_FAILED",
            "error": {"reason": "deadline_exceeded"},
        },
        graph=None,
    )

    async with session_factory() as session:
        exec_row = await session.get(ExecutionModel, exec_id)
        assert exec_row is not None
        assert exec_row.status == "FAILED"


@pytest.mark.asyncio
async def test_claimed_task_lease_capped_at_deadline_and_recovered_on_expiry(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """claim_task caps lease_expiry at task.deadline_at and TaskRecoveryService recovers expired CLAIMED tasks."""
    now = datetime.now(UTC)
    exec_id = await _seed_execution(session_factory, deadline_at=now + timedelta(hours=1))
    task_id = uuid.uuid4()

    runner = GraphRunnerService(session_factory=session_factory)
    await runner.handle_execution_start(
        event={"execution_id": str(exec_id), "input": {"trip": "test"}},
        graph=_SingleBatchGraph(
            tasks=[
                {
                    "task_id": str(task_id),
                    "worker": "EVIDENCE",
                    "action": "opt",
                    "deadline_seconds": 30,
                    "payload": {"is_required": False},
                }
            ]
        ),
    )

    async with session_factory() as session:
        t_row = await session.get(TaskModel, task_id)
        assert t_row is not None
        task_deadline = t_row.deadline_at

        fencing = WorkerFencingService(session)
        claim = await fencing.claim_task(
            message={
                "task_id": str(task_id),
                "execution_id": str(exec_id),
                "worker": "EVIDENCE",
                "action": "opt",
                "attempt": 0,
                "context_version": 1,
            },
            worker="EVIDENCE",
            action="opt",
            lease_seconds=300,
        )
        assert claim.lease_expiry <= task_deadline

    # Expire task.deadline_at while lease_expiry is still in the future (simulate active worker past deadline)
    async with session_factory() as session:
        async with session.begin():
            t_exp = await session.get(TaskModel, task_id)
            assert t_exp is not None
            t_exp.deadline_at = now - timedelta(seconds=5)
            t_exp.lease_expiry = now + timedelta(seconds=120)

    recovery = TaskRecoveryService(session_factory=session_factory)
    rec_summary = await recovery.recover_expired_leases(batch_size=10, execution_id=exec_id)
    assert task_id in rec_summary.recovered_failed
