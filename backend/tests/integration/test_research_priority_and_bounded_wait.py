"""Integration tests for traveler research priority (P0.2) and bounded optional waits (P0.3)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from functions.orchestrator.execution.models import (
    ExecutionModel,
    JobEventModel,
    OutboxEventModel,
    TaskModel,
)
from functions.orchestrator.execution.reconciliation import CompletionReconciliationService
from functions.orchestrator.execution.runner import GraphRunnerService
from functions.orchestrator.graphs.trip_planner.graph import route_evidence_decision_node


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
async def test_explicit_food_and_hidden_place_hard_constraints_are_required_while_preferences_stay_optional(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Explicit hard_constraints for food/hidden places produce is_required=True; soft preferences stay optional."""
    exec_id = str(uuid.uuid4())
    # Case 1: hard_constraints demands local food and hidden places
    state_hard = {
        "execution_id": exec_id,
        "owner_id": str(uuid.uuid4()),
        "trip_id": str(uuid.uuid4()),
        "brief": {
            "origin_name": "Kolkata",
            "origin_lat": 22.5726,
            "origin_lng": 88.3639,
            "destinations": [{"name": "Darjeeling", "latitude": 27.041, "longitude": 88.2663, "stay_days": 2}],
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "traveler_preferences": ["hidden gems"],
            "hard_constraints": ["must include local food dining", "must include hidden places"],
        },
        "laya_decisions": [],
        "bypass_laya": True,
        "_session_factory": session_factory,
    }
    out_hard = await route_evidence_decision_node(state_hard)  # type: ignore[arg-type]
    tasks_hard = {t["payload"]["purpose"]: t["payload"] for t in out_hard["pending_tasks"]}
    assert tasks_hard["attractions_hours"]["is_required"] is True
    assert tasks_hard["dining"]["is_required"] is True
    assert tasks_hard["hidden_places"]["is_required"] is True
    assert tasks_hard["lodging"]["is_required"] is False

    # Case 2: soft traveler_preferences and dietary_preferences without hard_constraints stay optional
    state_pref = {
        "execution_id": exec_id,
        "owner_id": str(uuid.uuid4()),
        "trip_id": str(uuid.uuid4()),
        "brief": {
            "origin_name": "Kolkata",
            "origin_lat": 22.5726,
            "origin_lng": 88.3639,
            "destinations": [{"name": "Darjeeling", "latitude": 27.041, "longitude": 88.2663, "stay_days": 2}],
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "traveler_preferences": ["hidden gems", "street food"],
            "dietary_preferences": ["vegetarian"],
            "hard_constraints": [],
        },
        "laya_decisions": [],
        "bypass_laya": True,
        "_session_factory": session_factory,
    }
    out_pref = await route_evidence_decision_node(state_pref)  # type: ignore[arg-type]
    tasks_pref = {t["payload"]["purpose"]: t["payload"] for t in out_pref["pending_tasks"]}
    assert tasks_pref["attractions_hours"]["is_required"] is True
    assert tasks_pref["dining"]["is_required"] is False
    assert tasks_pref["hidden_places"]["is_required"] is False


@pytest.mark.asyncio
async def test_expired_optional_task_does_not_block_for_grace_and_runtime_loop_advances_timed_join(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Expired optional task resolves immediately; run_reconciliation_loop advances timed joins."""
    now = datetime.now(UTC)
    exec_id = await _seed_execution(session_factory, deadline_at=now + timedelta(hours=1))
    req_id = uuid.uuid4()
    opt_id = uuid.uuid4()

    class _Graph:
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
                    "task_id": str(req_id),
                    "worker": "EVIDENCE",
                    "action": "req",
                    "deadline_seconds": 60,
                    "payload": {"is_required": True, "purpose": "attractions_hours"},
                },
                {
                    "task_id": str(opt_id),
                    "worker": "EVIDENCE",
                    "action": "opt",
                    "deadline_seconds": 10,
                    "payload": {
                        "is_required": False,
                        "purpose": "dining",
                        "bounded_wait_seconds": 10.0,
                    },
                },
            ]
            return dict(self._state)

    runner = GraphRunnerService(session_factory=session_factory)
    await runner.handle_execution_start(
        event={"execution_id": str(exec_id)},
        graph=_Graph(),
    )

    # Mark required completed NOW, and mark optional expired in DB (deadline_at in past)
    async with session_factory() as session:
        async with session.begin():
            req_row = await session.get(TaskModel, req_id)
            opt_row = await session.get(TaskModel, opt_id)
            assert req_row is not None and opt_row is not None
            req_row.status = "COMPLETED"
            req_row.updated_at = now
            opt_row.deadline_at = now - timedelta(seconds=1)

    # Runtime reconciliation loop (reconciliation_handler -> run_reconciliation_loop)
    # must advance the timed join without another worker completion!
    reconciler = CompletionReconciliationService(session_factory=session_factory)
    await reconciler.run_reconciliation_loop(execution_id=exec_id, graph=None)

    async with session_factory() as session:
        exec_row = await session.get(ExecutionModel, exec_id)
        assert exec_row is not None
        assert exec_row.status == "RUNNING"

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
        assert "dining" in skipped[0].safe_payload.get("missing_purposes", [])


@pytest.mark.asyncio
async def test_optional_within_wait_included_and_late_duplicate_causes_no_second_resume(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Optional task completing within wait is included without coverage gap; duplicate/late delivery causes no second resume."""
    now = datetime.now(UTC)
    exec_id = await _seed_execution(session_factory, deadline_at=now + timedelta(hours=1))
    req_id = uuid.uuid4()
    opt_id = uuid.uuid4()

    class _Graph:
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
                    "task_id": str(req_id),
                    "worker": "EVIDENCE",
                    "action": "req",
                    "deadline_seconds": 60,
                    "payload": {"is_required": True, "purpose": "attractions_hours"},
                },
                {
                    "task_id": str(opt_id),
                    "worker": "EVIDENCE",
                    "action": "opt",
                    "deadline_seconds": 45,
                    "payload": {
                        "is_required": False,
                        "purpose": "dining",
                        "bounded_wait_seconds": 5.0,
                    },
                },
            ]
            return dict(self._state)

    runner = GraphRunnerService(session_factory=session_factory)
    reconciler = CompletionReconciliationService(session_factory=session_factory)
    graph = _Graph()
    await runner.handle_execution_start(event={"execution_id": str(exec_id)}, graph=graph)

    # Complete required first -> bounded wait 5.0s has not elapsed, so still WAITING_TASKS
    async with session_factory() as session:
        async with session.begin():
            req_row = await session.get(TaskModel, req_id)
            assert req_row is not None
            req_row.status = "COMPLETED"
            req_row.updated_at = datetime.now(UTC)

    res_req = await reconciler.reconcile_task_event(
        event={
            "event_id": str(uuid.uuid4()),
            "task_id": str(req_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"attractions": ["Mall"]},
        },
        graph=graph,
    )
    assert res_req.graph_resumed is False

    # Optional completes within the 5.0s wait -> included, resumes with NO OPTIONAL_RESEARCH_SKIPPED
    async with session_factory() as session:
        async with session.begin():
            opt_row = await session.get(TaskModel, opt_id)
            assert opt_row is not None
            opt_row.status = "COMPLETED"
            opt_row.updated_at = datetime.now(UTC)

    opt_evt_id = str(uuid.uuid4())
    res_opt = await reconciler.reconcile_task_event(
        event={
            "event_id": opt_evt_id,
            "task_id": str(opt_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"dining": ["Glenarys"]},
        },
        graph=graph,
    )
    assert res_opt.graph_resumed is True

    # Duplicate delivery causes no second resume
    res_dup = await reconciler.reconcile_task_event(
        event={
            "event_id": opt_evt_id,
            "task_id": str(opt_id),
            "execution_id": str(exec_id),
            "attempt": 0,
            "event_type": "TASK_COMPLETED",
            "output": {"dining": ["Glenarys"]},
        },
        graph=graph,
    )
    assert res_dup.graph_resumed is False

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
        assert skipped == []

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
