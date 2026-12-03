"""Integration tests for terminal-state ownership and proposal publication order (0007 P0.5)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from functions.api.models import TripDeltaModel, TripModel
from functions.api.routes.trips import get_trip_itinerary
from functions.orchestrator.execution.models import (
    ExecutionModel,
    JobEventModel,
    OutboxEventModel,
    TaskModel,
)
from functions.orchestrator.execution.reconciliation import CompletionReconciliationService
from functions.orchestrator.execution.runner import GraphRunnerService
from functions.orchestrator.graphs.trip_planner.graph import publish_proposal_node
from middleware.auth import AuthenticatedUser


async def _seed_trip_and_execution(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    workflow: str = "TRAVEL",
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    owner_id = uuid.uuid4()
    trip_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    now = datetime.now(UTC)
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
                    workflow=workflow,
                    status="CREATED",
                    context_version=1,
                    deadline_at=now + timedelta(hours=1),
                    created_at=now,
                    updated_at=now,
                )
            )
    return owner_id, trip_id, exec_id


class _PublishingPlannerGraph:
    """Two-stage graph: dispatches 1 worker, then runs real publish_proposal_node on resume."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        owner_id: uuid.UUID,
        trip_id: uuid.UUID,
        exec_id: uuid.UUID,
        task_id: uuid.UUID,
        proposal: dict[str, Any],
        fail_in_publish: bool = False,
    ) -> None:
        self._sf = session_factory
        self._owner_id = owner_id
        self._trip_id = trip_id
        self._exec_id = exec_id
        self._task_id = task_id
        self._proposal = proposal
        self._fail_in_publish = fail_in_publish
        self._stage = 0
        self._state: dict[str, Any] = {}

    async def aget_state(self, config: dict[str, Any]) -> Any:
        return type(
            "Snap",
            (),
            {
                "values": dict(self._state),
                "next": ("publish_proposal",) if self._stage < 2 else (),
                "config": config,
            },
        )()

    async def aupdate_state(
        self, config: dict[str, Any], values: dict[str, Any], as_node: str | None = None
    ) -> None:
        self._state.update(values)

    async def ainvoke(self, input_data: Any, config: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._stage == 0:
            self._stage = 1
            self._state["pending_tasks"] = [
                {
                    "task_id": str(self._task_id),
                    "worker": "EVIDENCE",
                    "action": "collect",
                    "deadline_seconds": 60,
                    "payload": {"is_required": True, "purpose": "attractions_hours"},
                }
            ]
            return dict(self._state)

        self._stage = 2
        self._state["pending_tasks"] = []
        if self._fail_in_publish:
            raise RuntimeError("Simulated publication failure")

        cfg = dict(config or {})
        cfg_inner = dict(cfg.get("configurable") or {})
        cfg_inner["session_factory"] = self._sf
        cfg["configurable"] = cfg_inner

        pub_state = {
            "trip_id": str(self._trip_id),
            "owner_id": str(self._owner_id),
            "execution_id": str(self._exec_id),
            "version": 1,
            "proposal": self._proposal,
            "validated_candidates": [],
        }
        pub_out = await publish_proposal_node(pub_state, cfg)  # type: ignore[arg-type]
        self._state.update(pub_out)
        return dict(self._state)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("proposal_status_in", "expected_exec_status"),
    [
        ("ready_for_approval", "SUCCEEDED"),
        ("partial", "SUCCEEDED"),
    ],
)
async def test_travel_terminal_state_only_after_proposal_committed_and_readable(
    session_factory: async_sessionmaker[AsyncSession],
    proposal_status_in: str,
    expected_exec_status: str,
) -> None:
    """TRAVEL reaches SUCCEEDED/PARTIAL only after publish_proposal_node commits, readable via get_trip_itinerary."""
    owner_id, trip_id, exec_id = await _seed_trip_and_execution(session_factory, workflow="TRAVEL")
    task_id = uuid.uuid4()
    proposal = {
        "status": proposal_status_in,
        "summary": "Darjeeling 2-day plan",
        "days": [{"day": 1, "stops": ["Mall Road"]}],
    }

    graph = _PublishingPlannerGraph(
        session_factory=session_factory,
        owner_id=owner_id,
        trip_id=trip_id,
        exec_id=exec_id,
        task_id=task_id,
        proposal=proposal,
    )
    runner = GraphRunnerService(session_factory=session_factory)
    reconciler = CompletionReconciliationService(session_factory=session_factory)

    # 1. Start -> WAITING_TASKS (no itinerary published yet)
    res_start = await runner.handle_execution_start(event={"execution_id": str(exec_id)}, graph=graph)
    assert res_start.status == "WAITING_TASKS"

    # 2. Worker completes -> reconciler resumes graph (RUNNING, NOT terminal)
    async with session_factory() as session:
        async with session.begin():
            t_row = await session.get(TaskModel, task_id)
            assert t_row is not None
            t_row.status = "COMPLETED"
            t_row.updated_at = datetime.now(UTC)

    rec = await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(task_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"ok": True},
        },
        graph=graph,
    )
    assert rec.graph_resumed is True

    async with session_factory() as session:
        exec_mid = await session.get(ExecutionModel, exec_id)
        trip_mid = await session.get(TripModel, trip_id)
        assert exec_mid is not None and exec_mid.status == "RUNNING"
        assert trip_mid is not None and trip_mid.itinerary_json is None

    # 3. Runner resumes -> publishes proposal -> commits terminal status
    res_end = await runner.handle_execution_resume(event={"execution_id": str(exec_id)}, graph=graph)
    assert res_end.status == expected_exec_status

    # 4. Readable through itinerary API and duplicate/late completion does not overwrite
    async with session_factory() as session:
        exec_final = await session.get(ExecutionModel, exec_id)
        assert exec_final is not None and exec_final.status == expected_exec_status
        itinerary = await get_trip_itinerary(
            trip_id=trip_id,
            session=session,
            current_user=AuthenticatedUser(id=owner_id, email="test@example.com"),
        )
        assert itinerary.status == proposal_status_in
        assert itinerary.trip_id == trip_id

        deltas = list(
            (await session.execute(select(TripDeltaModel).where(TripDeltaModel.trip_id == trip_id)))
            .scalars()
            .all()
        )
        assert len(deltas) == 1

        outbox_succ = list(
            (
                await session.execute(
                    select(OutboxEventModel).where(
                        OutboxEventModel.execution_id == exec_id,
                        OutboxEventModel.kind == "EXECUTION_SUCCEEDED",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(outbox_succ) == 1

        job_events = list(
            (
                await session.execute(
                    select(JobEventModel)
                    .where(JobEventModel.execution_id == exec_id)
                    .order_by(JobEventModel.sequence.asc())
                )
            )
            .scalars()
            .all()
        )
        ev_types = [e.event_type for e in job_events]
        assert "PROPOSAL_PUBLISHED" in ev_types
        assert "EXECUTION_SUCCEEDED" in ev_types
        assert ev_types.index("PROPOSAL_PUBLISHED") < ev_types.index("EXECUTION_SUCCEEDED")

    late = await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(task_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"late": True},
        },
        graph=graph,
    )
    assert late.status == "PARENT_TERMINAL"
    assert late.graph_resumed is False


@pytest.mark.asyncio
async def test_publication_rollback_leaves_no_false_success_or_itinerary(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """If proposal publication fails/rolls back, execution is not SUCCEEDED and itinerary remains None."""
    owner_id, trip_id, exec_id = await _seed_trip_and_execution(session_factory, workflow="TRAVEL")
    task_id = uuid.uuid4()
    graph = _PublishingPlannerGraph(
        session_factory=session_factory,
        owner_id=owner_id,
        trip_id=trip_id,
        exec_id=exec_id,
        task_id=task_id,
        proposal={"status": "ready_for_approval"},
        fail_in_publish=True,
    )
    runner = GraphRunnerService(session_factory=session_factory)
    reconciler = CompletionReconciliationService(session_factory=session_factory)

    await runner.handle_execution_start(event={"execution_id": str(exec_id)}, graph=graph)
    async with session_factory() as session:
        async with session.begin():
            t_row = await session.get(TaskModel, task_id)
            assert t_row is not None
            t_row.status = "COMPLETED"
            t_row.updated_at = datetime.now(UTC)
    await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(task_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"ok": True},
        },
        graph=graph,
    )

    with pytest.raises(RuntimeError, match="Simulated publication failure"):
        await runner.handle_execution_resume(event={"execution_id": str(exec_id)}, graph=graph)

    async with session_factory() as session:
        exec_row = await session.get(ExecutionModel, exec_id)
        trip_row = await session.get(TripModel, trip_id)
        assert exec_row is not None and exec_row.status not in ("SUCCEEDED", "PARTIAL")
        assert trip_row is not None and trip_row.itinerary_json is None


@pytest.mark.asyncio
async def test_concurrent_cancellation_race_does_not_publish_or_overwrite(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Concurrent cancellation during resume prevents publication and preserves CANCELLED outcome."""
    owner_id, trip_id, exec_id = await _seed_trip_and_execution(session_factory, workflow="TRAVEL")
    task_id = uuid.uuid4()

    class _RaceGraph(_PublishingPlannerGraph):
        async def ainvoke(self, input_data: Any, config: dict[str, Any] | None = None) -> dict[str, Any]:
            if self._stage == 1:
                # Cancel execution concurrently before publish_proposal_node runs
                async with self._sf() as s:
                    async with s.begin():
                        er = await s.get(ExecutionModel, self._exec_id)
                        assert er is not None
                        er.status = "CANCELLED"
                        er.cancelled_at = datetime.now(UTC)
            return await super().ainvoke(input_data, config)

    graph = _RaceGraph(
        session_factory=session_factory,
        owner_id=owner_id,
        trip_id=trip_id,
        exec_id=exec_id,
        task_id=task_id,
        proposal={"status": "ready_for_approval"},
    )
    runner = GraphRunnerService(session_factory=session_factory)
    reconciler = CompletionReconciliationService(session_factory=session_factory)

    await runner.handle_execution_start(event={"execution_id": str(exec_id)}, graph=graph)
    async with session_factory() as session:
        async with session.begin():
            t_row = await session.get(TaskModel, task_id)
            assert t_row is not None
            t_row.status = "COMPLETED"
            t_row.updated_at = datetime.now(UTC)
    await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(task_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"ok": True},
        },
        graph=graph,
    )

    res = await runner.handle_execution_resume(event={"execution_id": str(exec_id)}, graph=graph)
    assert res.status == "CANCELLED"

    async with session_factory() as session:
        exec_row = await session.get(ExecutionModel, exec_id)
        trip_row = await session.get(TripModel, trip_id)
        assert exec_row is not None and exec_row.status == "CANCELLED"
        assert trip_row is not None and trip_row.itinerary_json is None


@pytest.mark.asyncio
async def test_standalone_route_optimization_reaches_succeeded_with_result(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Standalone ROUTE_OPTIMIZATION terminalizes to SUCCEEDED directly on completion reconciliation."""
    _, _, exec_id = await _seed_trip_and_execution(session_factory, workflow="ROUTE_OPTIMIZATION")
    opt_task_id = uuid.uuid4()
    route_id = str(uuid.uuid4())

    class _OptGraph:
        def __init__(self) -> None:
            self._state: dict[str, Any] = {}

        async def aget_state(self, config: dict[str, Any]) -> Any:
            return type("Snap", (), {"values": dict(self._state), "next": ("n",), "config": config})()

        async def aupdate_state(
            self, config: dict[str, Any], values: dict[str, Any], as_node: str | None = None
        ) -> None:
            self._state.update(values)

        async def ainvoke(self, input_data: Any, config: dict[str, Any] | None = None) -> dict[str, Any]:
            self._state["pending_tasks"] = [
                {
                    "task_id": str(opt_task_id),
                    "worker": "OPTIMIZER",
                    "action": "solve",
                    "deadline_seconds": 60,
                    "payload": {"is_required": True},
                }
            ]
            return dict(self._state)

    runner = GraphRunnerService(session_factory=session_factory)
    reconciler = CompletionReconciliationService(session_factory=session_factory)
    graph = _OptGraph()

    await runner.handle_execution_start(event={"execution_id": str(exec_id)}, graph=graph)
    async with session_factory() as session:
        async with session.begin():
            t_row = await session.get(TaskModel, opt_task_id)
            assert t_row is not None
            t_row.status = "COMPLETED"
            t_row.updated_at = datetime.now(UTC)

    rec = await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(opt_task_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"route_id": route_id, "status": "OPTIMAL"},
        },
        graph=graph,
    )
    assert rec.status == "APPLIED"

    async with session_factory() as session:
        exec_row = await session.get(ExecutionModel, exec_id)
        assert exec_row is not None and exec_row.status == "SUCCEEDED"
        succ_events = list(
            (
                await session.execute(
                    select(OutboxEventModel).where(
                        OutboxEventModel.execution_id == exec_id,
                        OutboxEventModel.kind == "EXECUTION_SUCCEEDED",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(succ_events) == 1


@pytest.mark.asyncio
async def test_version_conflict_supersedes_execution_without_publishing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Concurrent trip version advance causes publish_proposal_node to mark SUPERSEDED and emit EXECUTION_SUPERSEDED."""
    owner_id, trip_id, exec_id = await _seed_trip_and_execution(session_factory, workflow="TRAVEL")
    task_id = uuid.uuid4()
    graph = _PublishingPlannerGraph(
        session_factory=session_factory,
        owner_id=owner_id,
        trip_id=trip_id,
        exec_id=exec_id,
        task_id=task_id,
        proposal={"status": "ready_for_approval"},
    )
    runner = GraphRunnerService(session_factory=session_factory)
    reconciler = CompletionReconciliationService(session_factory=session_factory)

    await runner.handle_execution_start(event={"execution_id": str(exec_id)}, graph=graph)
    async with session_factory() as session:
        async with session.begin():
            t_row = await session.get(TaskModel, task_id)
            trip_row = await session.get(TripModel, trip_id)
            assert t_row is not None and trip_row is not None
            t_row.status = "COMPLETED"
            t_row.updated_at = datetime.now(UTC)
            trip_row.current_version = 2  # Advance version concurrently

    await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(task_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"ok": True},
        },
        graph=graph,
    )

    res = await runner.handle_execution_resume(event={"execution_id": str(exec_id)}, graph=graph)
    assert res.status == "SUPERSEDED"

    async with session_factory() as session:
        exec_row = await session.get(ExecutionModel, exec_id)
        trip_row = await session.get(TripModel, trip_id)
        assert exec_row is not None and exec_row.status == "SUPERSEDED"
        assert trip_row is not None and trip_row.itinerary_json is None
        sup_outbox = list(
            (
                await session.execute(
                    select(OutboxEventModel).where(
                        OutboxEventModel.execution_id == exec_id,
                        OutboxEventModel.kind == "EXECUTION_SUPERSEDED",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(sup_outbox) == 1
