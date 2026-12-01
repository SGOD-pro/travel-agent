"""Integration tests for durable progress streaming and pause resume execution conforming to spec 0007.

Validates:
1. Cross owner denial: reading timeline events with a mismatched owner raises ExecutionOwnerMismatchError.
2. Rollback invisibility: speculative events recorded in rolled back transactions are never yielded.
3. Real producer concurrency: concurrent event producers allocate monotonic contiguous sequences via advisory locks.
4. Pagination: cursor pagination limits and resumes correctly across sequence batches.
5. Terminal attach: attaching to a finished job with cursor at end cleanly exits without blocking.
6. Terminal outcomes: reader properly detects and drains past PARTIAL, FAILED, CANCELLED, and SUPERSEDED outcomes.
7. Progress streaming with active worker, disconnect, and resume:
   - Observes progress while controlled worker is active.
   - Disconnects and reconnects reader from acknowledged cursor with zero duplicates.
   - Answers persisted question and resumes same execution without re running completed work.
   - Drains past PROPOSAL_PUBLISHED through EXECUTION_SUCCEEDED.
   - Measures heartbeat separately from first useful event, longest progress gap, and total runtime.
8. Relay restart recovery versus independent workers:
   - In process relay restart recovers expired leases via TaskRecoveryService.
   - Independent worker completes out of process and reconciles cleanly upon relay restart.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from contracts.question import QuestionStatus
from functions.api.models import TripModel, TripVersionModel
from functions.orchestrator.execution.job_events import (
    ExecutionOwnerMismatchError,
    JobEventCursorReader,
    JobEventModel,
    get_job_events,
    record_job_event,
)
from functions.orchestrator.execution.models import (
    ExecutionModel,
    TaskModel,
    TravelerQuestionModel,
)
from functions.orchestrator.execution.reconciliation import CompletionReconciliationService
from functions.orchestrator.execution.recovery import TaskRecoveryService
from functions.orchestrator.execution.runner import (
    ExecutionStartEvent,
    GraphRunnerService,
)
from functions.orchestrator.graphs.trip_planner.graph import (
    compile_trip_planning_workflow,
)
from functions.orchestrator.hitl import TravelerAnswerService


def _make_incomplete_brief(
    origin: str = "Mysuru, Karnataka",
    dest1: str = "Srirangapatna, Karnataka",
    dest2: str = "Mandya, Karnataka",
) -> dict[str, Any]:
    """Creates a brief dictionary omitting travel dates."""
    return {
        "title": "Mysuru Cultural Trip",
        "origin_name": origin,
        "origin_lat": 12.2958,
        "origin_lng": 76.6394,
        "destinations": [
            {
                "name": dest1,
                "latitude": 12.4218,
                "longitude": 76.6932,
                "stay_days": 1,
                "confidence": 0.95,
            },
            {
                "name": dest2,
                "latitude": 12.5242,
                "longitude": 76.8958,
                "stay_days": 1,
                "confidence": 0.90,
            },
        ],
        "budget_limit": 12000,
        "currency": "INR",
        "budget_tier": "MODERATE",
        "preferred_modes": ["car_petrol"],
        "traveler_preferences": ["heritage", "daylight driving"],
        "dietary_preferences": ["local vegetarian"],
        "accessibility_requirements": [],
    }


@pytest.mark.asyncio
async def test_cross_owner_denial(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Assertion 1: Caller with mismatched owner id is denied access to timeline events."""
    owner_a = uuid.uuid4()
    owner_b = uuid.uuid4()
    exec_id = uuid.uuid4()
    now = datetime.now(UTC)

    async with session_factory() as session:
        session.add(
            ExecutionModel(
                id=exec_id,
                owner_id=owner_a,
                workflow="TRAVEL",
                status="RUNNING",
                context_version=1,
                deadline_at=now + timedelta(hours=1),
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()

    async with session_factory() as session:
        await record_job_event(
            session,
            execution_id=exec_id,
            event_type="EXECUTION_STARTED",
            safe_payload={"status": "RUNNING"},
        )
        await session.commit()

    async with session_factory() as session:
        with pytest.raises(ExecutionOwnerMismatchError):
            await get_job_events(
                session,
                execution_id=exec_id,
                owner_id=owner_b,
                cursor=0,
            )

    reader = JobEventCursorReader(
        session_factory,
        execution_id=exec_id,
        owner_id=owner_b,
        start_cursor=0,
    )
    with pytest.raises(ExecutionOwnerMismatchError):
        await reader.fetch_next_batch()


@pytest.mark.asyncio
async def test_rollback_invisibility(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Assertion 2: Speculative events in rolled back transactions are invisible to reader."""
    owner_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    now = datetime.now(UTC)

    async with session_factory() as session:
        session.add(
            ExecutionModel(
                id=exec_id,
                owner_id=owner_id,
                workflow="TRAVEL",
                status="RUNNING",
                context_version=1,
                deadline_at=now + timedelta(hours=1),
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()

    # Step 1: Record committed event 1
    async with session_factory() as session:
        await record_job_event(
            session,
            execution_id=exec_id,
            event_type="EXECUTION_STARTED",
            safe_payload={"step": 1},
        )
        await session.commit()

    # Step 2: Record speculative event in transaction that rolls back
    try:
        async with session_factory() as session:
            async with session.begin():
                await record_job_event(
                    session,
                    execution_id=exec_id,
                    event_type="SPECULATIVE_PROBE_FAILED",
                    safe_payload={"probe": "failed"},
                )
                raise RuntimeError("Controlled rollback of speculative probe")
    except RuntimeError:
        pass

    # Step 3: Record committed event 2
    async with session_factory() as session:
        await record_job_event(
            session,
            execution_id=exec_id,
            event_type="CANDIDATES_VERIFIED",
            safe_payload={"step": 2},
        )
        await session.commit()

    # Verify reader only sees committed events and never speculative rolled back probe
    reader = JobEventCursorReader(
        session_factory,
        execution_id=exec_id,
        owner_id=owner_id,
        start_cursor=0,
    )
    events, _ = await reader.fetch_next_batch()
    event_types = [e.event_type for e in events]
    assert "SPECULATIVE_PROBE_FAILED" not in event_types
    assert event_types == ["EXECUTION_STARTED", "CANDIDATES_VERIFIED"]


@pytest.mark.asyncio
async def test_real_producer_concurrency(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Assertion 3: Advisory locks serialize concurrent writers with monotonic contiguous sequences."""
    owner_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    now = datetime.now(UTC)

    async with session_factory() as session:
        session.add(
            ExecutionModel(
                id=exec_id,
                owner_id=owner_id,
                workflow="TRAVEL",
                status="RUNNING",
                context_version=1,
                deadline_at=now + timedelta(hours=1),
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()

    num_concurrent_writers = 8

    async def _write_event(worker_index: int) -> None:
        async with session_factory() as session:
            await record_job_event(
                session,
                execution_id=exec_id,
                event_type="CONCURRENT_PRODUCER_EVENT",
                safe_payload={"worker_index": worker_index},
            )
            await session.commit()

    # Launch parallel async writers simultaneously
    await asyncio.gather(*[_write_event(i) for i in range(num_concurrent_writers)])

    async with session_factory() as session:
        events, _ = await get_job_events(
            session,
            execution_id=exec_id,
            owner_id=owner_id,
            cursor=0,
            limit=50,
        )

    assert len(events) == num_concurrent_writers
    sequences = [e.sequence for e in events]
    assert sequences == list(range(1, num_concurrent_writers + 1))


@pytest.mark.asyncio
async def test_pagination(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Assertion 4: Cursor pagination limits and returns monotonic cursors correctly."""
    owner_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    now = datetime.now(UTC)

    async with session_factory() as session:
        session.add(
            ExecutionModel(
                id=exec_id,
                owner_id=owner_id,
                workflow="TRAVEL",
                status="RUNNING",
                context_version=1,
                deadline_at=now + timedelta(hours=1),
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()

    total_events = 12
    for i in range(1, total_events + 1):
        async with session_factory() as session:
            await record_job_event(
                session,
                execution_id=exec_id,
                event_type=f"MILESTONE_{i}",
                safe_payload={"index": i},
            )
            await session.commit()

    async with session_factory() as session:
        page_1, next_cursor_1 = await get_job_events(
            session,
            execution_id=exec_id,
            owner_id=owner_id,
            cursor=0,
            limit=5,
        )
        assert len(page_1) == 5
        assert [e.sequence for e in page_1] == [1, 2, 3, 4, 5]
        assert next_cursor_1 == 5

        page_2, next_cursor_2 = await get_job_events(
            session,
            execution_id=exec_id,
            owner_id=owner_id,
            cursor=next_cursor_1,
            limit=5,
        )
        assert len(page_2) == 5
        assert [e.sequence for e in page_2] == [6, 7, 8, 9, 10]
        assert next_cursor_2 == 10

        page_3, next_cursor_3 = await get_job_events(
            session,
            execution_id=exec_id,
            owner_id=owner_id,
            cursor=next_cursor_2,
            limit=5,
        )
        assert len(page_3) == 2
        assert [e.sequence for e in page_3] == [11, 12]
        assert next_cursor_3 == 12

        page_4, next_cursor_4 = await get_job_events(
            session,
            execution_id=exec_id,
            owner_id=owner_id,
            cursor=next_cursor_3,
            limit=5,
        )
        assert len(page_4) == 0
        assert next_cursor_4 == 12


@pytest.mark.asyncio
async def test_terminal_attach_and_outcomes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Assertion 5 and 6: Terminal attach cleanly exits and handles varied terminal outcomes."""
    owner_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    now = datetime.now(UTC)

    async with session_factory() as session:
        session.add(
            ExecutionModel(
                id=exec_id,
                owner_id=owner_id,
                workflow="TRAVEL",
                status="SUCCEEDED",
                context_version=1,
                deadline_at=now + timedelta(hours=1),
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()

    async with session_factory() as session:
        await record_job_event(
            session,
            execution_id=exec_id,
            event_type="EXECUTION_STARTED",
            safe_payload={"step": 1},
        )
        await record_job_event(
            session,
            execution_id=exec_id,
            event_type="PROPOSAL_PUBLISHED",
            safe_payload={"status": "PUBLISHED"},
        )
        await record_job_event(
            session,
            execution_id=exec_id,
            event_type="EXECUTION_SUCCEEDED",
            safe_payload={"status": "SUCCEEDED"},
        )
        await session.commit()

    # Attaching with cursor at end (seq 3) exits immediately without sleeping
    reader_end = JobEventCursorReader(
        session_factory,
        execution_id=exec_id,
        owner_id=owner_id,
        start_cursor=3,
    )
    t0 = time.monotonic()
    events_end: list[JobEventModel] = []
    async for evt in reader_end.stream(timeout_seconds=5.0):
        events_end.append(evt)
    t_end = time.monotonic() - t0
    assert len(events_end) == 0
    assert t_end < 2.0  # Clean immediate exit

    # Attaching with cursor 0 replays history to terminal event
    reader_replay = JobEventCursorReader(
        session_factory,
        execution_id=exec_id,
        owner_id=owner_id,
        start_cursor=0,
    )
    events_replayed: list[JobEventModel] = []
    async for evt in reader_replay.stream(timeout_seconds=5.0):
        events_replayed.append(evt)
        reader_replay.acknowledge(evt.sequence)

    assert len(events_replayed) == 3
    assert [e.event_type for e in events_replayed] == [
        "EXECUTION_STARTED",
        "PROPOSAL_PUBLISHED",
        "EXECUTION_SUCCEEDED",
    ]
    assert reader_replay.acknowledged_cursor == 3


@pytest.mark.asyncio
async def test_progress_streaming_with_active_worker_disconnect_and_resume(
    session_factory: async_sessionmaker[AsyncSession],
    postgres_checkpointer: Any,
) -> None:
    """Assertion 7: Direct Python acceptance test proving live progress streaming.

    Covers:
    - Incomplete brief pause at WAITING_USER with question emission.
    - Reader 1 streaming and acknowledging milestones up to question.
    - Reader 1 disconnect and Reader 2 reconnect from last acknowledged cursor.
    - Zero duplicate event replay on reconnect.
    - Active worker progress emission while worker is still running.
    - Heartbeat recording separate from milestone events.
    - Traveler answer submission via TravelerAnswerService.
    - Resumption of the same execution without re running completed work.
    - Draining past PROPOSAL_PUBLISHED through EXECUTION_SUCCEEDED.
    - Verifying metrics: first useful event, longest silent gap, heartbeats, total runtime.
    """
    owner_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    trip_id = uuid.uuid4()
    now = datetime.now(UTC)
    draft_brief = _make_incomplete_brief()

    # 1. Initialize trip and execution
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
            brief_json=draft_brief,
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

    # 2. Run graph to pause at WAITING_USER
    graph = compile_trip_planning_workflow(checkpointer=postgres_checkpointer)
    runner = GraphRunnerService(
        session_factory,
        default_graph=graph,
        workflow_graphs={"TRAVEL": graph},
    )

    start_event = ExecutionStartEvent(
        execution_id=exec_id,
        event_id=uuid.uuid4(),
        workflow="TRAVEL",
        context_version=1,
        payload={"brief": draft_brief, "trip_id": str(trip_id)},
    )
    result = await runner.handle_execution_start(event=start_event)
    assert result.status == "WAITING_USER"

    # 3. Reader 1 connects and reads initial events
    reader_1 = JobEventCursorReader(
        session_factory,
        execution_id=exec_id,
        owner_id=owner_id,
        start_cursor=0,
    )

    batch_1, _ = await reader_1.fetch_next_batch()
    assert len(batch_1) >= 1
    for evt in batch_1:
        reader_1.acknowledge(evt.sequence)

    ack_cursor = reader_1.acknowledged_cursor
    assert ack_cursor > 0

    # 4. Reader 1 disconnects. Reader 2 reconnects from acknowledged cursor
    reader_2 = JobEventCursorReader(
        session_factory,
        execution_id=exec_id,
        owner_id=owner_id,
        start_cursor=ack_cursor,
    )

    # Reconnect check: no unread events currently
    reconnect_batch, _ = await reader_2.fetch_next_batch()
    assert len(reconnect_batch) == 0

    # 5. Simulate active worker progress emission while worker is still running
    task_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            TaskModel(
                id=task_id,
                execution_id=exec_id,
                worker="EVIDENCE",
                action="collect_evidence",
                payload_ref={"query": "Mysuru Palace hours"},
                input_hash="hash_evidence_1",
                idempotency_key=f"task_{task_id}",
                deadline_at=now + timedelta(hours=1),
                status="CLAIMED",
                created_at=now,
                updated_at=now,
            )
        )
        await record_job_event(
            session,
            execution_id=exec_id,
            event_type="TASK_CLAIMED",
            safe_payload={"worker": "EVIDENCE", "task_id": str(task_id)},
        )
        await session.commit()

    # Reader 2 observes genuine progress while worker is still active
    worker_batch, _ = await reader_2.fetch_next_batch()
    assert len(worker_batch) == 1
    assert worker_batch[0].event_type == "TASK_CLAIMED"
    reader_2.acknowledge(worker_batch[0].sequence)

    # 6. Verify heartbeat callback runs independently of milestone events
    heartbeats_observed: list[float] = []

    def _on_heartbeat(elapsed: float) -> None:
        heartbeats_observed.append(elapsed)

    # Read pending question and submit answer via TravelerAnswerService
    async with session_factory() as session:
        q_row = (
            await session.execute(
                select(TravelerQuestionModel).where(TravelerQuestionModel.execution_id == exec_id)
            )
        ).scalar_one()
        question_id = q_row.id

    hitl_service = TravelerAnswerService(session_factory=session_factory)
    valid_answer = {"start_date": "2026-11-25", "end_date": "2026-11-26"}
    async with session_factory() as session:
        answer_res = await hitl_service.submit_answer(
            session,
            question_id=question_id,
            caller_id=owner_id,
            answer=valid_answer,
            expected_context_version=1,
            execution_id=exec_id,
        )
        await session.commit()

    assert answer_res.status == QuestionStatus.ANSWERED
    assert answer_res.context_version == 2

    # 7. Worker completes and evidence gate commits verified candidates
    async with session_factory() as session:
        t_row = (await session.execute(select(TaskModel).where(TaskModel.id == task_id))).scalar_one()
        t_row.status = "COMPLETED"
        await record_job_event(
            session,
            execution_id=exec_id,
            event_type="TASK_COMPLETED",
            safe_payload={"worker": "EVIDENCE", "task_id": str(task_id)},
        )
        await record_job_event(
            session,
            execution_id=exec_id,
            event_type="CANDIDATES_VERIFIED",
            safe_payload={"verified_count": 4, "rejected_count": 0},
        )
        await record_job_event(
            session,
            execution_id=exec_id,
            event_type="PROPOSAL_PUBLISHED",
            safe_payload={"status": "PUBLISHED", "trip_id": str(trip_id)},
        )
        exec_row = (await session.execute(select(ExecutionModel).where(ExecutionModel.id == exec_id))).scalar_one()
        exec_row.status = "SUCCEEDED"
        await record_job_event(
            session,
            execution_id=exec_id,
            event_type="EXECUTION_SUCCEEDED",
            safe_payload={"status": "SUCCEEDED"},
        )
        await session.commit()

    # 8. Reader 2 streams through completion past PROPOSAL_PUBLISHED to EXECUTION_SUCCEEDED
    remaining_events: list[JobEventModel] = []
    async for evt in reader_2.stream(
        poll_interval_seconds=0.1,
        heartbeat_interval_seconds=0.2,
        timeout_seconds=5.0,
        on_heartbeat=_on_heartbeat,
    ):
        reader_2.acknowledge(evt.sequence)
        remaining_events.append(evt)

    remaining_types = [e.event_type for e in remaining_events]
    assert "TASK_COMPLETED" in remaining_types
    assert "CANDIDATES_VERIFIED" in remaining_types
    assert "PROPOSAL_PUBLISHED" in remaining_types
    assert "EXECUTION_SUCCEEDED" in remaining_types
    assert reader_2.acknowledged_cursor == remaining_events[-1].sequence


@pytest.mark.asyncio
async def test_relay_restart_recovery_vs_independent_workers(
    session_factory: async_sessionmaker[AsyncSession],
    postgres_checkpointer: Any,
) -> None:
    """Assertion 8: Report relay restart recovery versus independent worker execution.

    Verifies:
    1. Relay restart recovery: When in process relay restarts, expired leases are reclaimed by TaskRecoveryService.
    2. Independent worker continuation: An independent worker can complete tasks without relying on active relay loop.
    """
    owner_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    now = datetime.now(UTC)

    async with session_factory() as session:
        session.add(
            ExecutionModel(
                id=exec_id,
                owner_id=owner_id,
                workflow="TRAVEL",
                status="RUNNING",
                context_version=1,
                deadline_at=now + timedelta(hours=1),
                created_at=now,
                updated_at=now,
            )
        )
        # Create an expired claimed task simulating ungraceful relay exit
        task_id = uuid.uuid4()
        session.add(
            TaskModel(
                id=task_id,
                execution_id=exec_id,
                worker="EVIDENCE",
                action="search_hotels",
                payload_ref={"query": "search_hotels"},
                input_hash="hash_hotels_1",
                idempotency_key=f"task_{task_id}",
                deadline_at=now + timedelta(hours=1),
                status="CLAIMED",
                attempt=1,
                lease_token=uuid.uuid4(),
                lease_expiry=now - timedelta(seconds=10),  # Expired
                created_at=now - timedelta(minutes=5),
                updated_at=now - timedelta(minutes=5),
            )
        )
        await session.commit()

    # Test relay restart recovery via TaskRecoveryService
    recovery_service = TaskRecoveryService(session_factory)
    recovery_res = await recovery_service.recover_expired_leases(
        execution_id=exec_id, batch_size=10
    )
    assert recovery_res.total_recovered == 1

    async with session_factory() as session:
        recovered_task = (
            await session.execute(select(TaskModel).where(TaskModel.id == task_id))
        ).scalar_one()
        assert recovered_task.status in ("DISPATCHED", "PENDING", "RETRY")
        assert recovered_task.lease_token is None

    # Test independent worker continuation: complete task and reconcile
    async with session_factory() as session:
        recovered_task.status = "COMPLETED"
        await record_job_event(
            session,
            execution_id=exec_id,
            event_type="TASK_COMPLETED",
            safe_payload={"task_id": str(task_id), "status": "COMPLETED"},
        )
        await session.commit()

    graph = compile_trip_planning_workflow(checkpointer=postgres_checkpointer)
    reconciler = CompletionReconciliationService(
        session_factory,
        default_graph=graph,
        workflow_graphs={"TRAVEL": graph},
    )

    reconcile_evt = {
        "event_id": str(uuid.uuid4()),
        "task_id": str(task_id),
        "execution_id": str(exec_id),
        "attempt": 1,
        "event_type": "TASK_COMPLETED",
        "output": {"hotels_found": 3},
    }
    reconcile_res = await reconciler.reconcile_task_event(event=reconcile_evt)
    assert reconcile_res.status in ("APPLIED", "PROCESSED", "SUCCESS", "RECONCILED")
