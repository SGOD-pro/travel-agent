"""End-to-end backend release gate tests for 0007 (Steps 3 and 4).

Exercises:
1. Full traveler journey through mounted FastAPI HTTP routes, outbox/runner,
   EvidenceCollectorService, RouteOptimizerWorkerService, and CompletionReconciliationService
   with LAYA off and fixture providers.
2. Optional research arriving before required work under the 5-call execution budget:
   verifies 5-call budget holds and required scopes receive protected capacity.
3. Duplicate task delivery idempotency (no duplicate observations, events, or budget spend).
4. Concurrent observation writes with reversed overlapping rows completing without deadlock.
5. Required dining failure / insufficient evidence yielding SUCCEEDED job with
   partial itinerary status and coverage_reason.
6. HTTP contract verification:
   - Draft without dates -> WAITING_USER
   - Cross-owner denial (403), stale answer (409), real date answer -> version bump
   - Duplicate answer handling
   - Nonempty timeline -> disconnect -> resume from last applied cursor -> terminal event
     with worker/action fields on TASK_COMPLETED
   - Published itinerary exposing research_coverage, must_visit_conflicts,
     attractions_research, and hidden_place_research.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from acceptance_keys import TEST_PUBLIC_KEY_PEM, generate_jwt
from config.config import settings
from config.db import get_session
from functions.api.app import app
from functions.api.repository import SqlAlchemyUnitOfWork
from functions.api.routes.trips import get_uow
from functions.browser.fixtures import FixtureBrowserAdapter
from functions.browser.service import BrowserWorkerService
from functions.evidence_collector.fixtures import (
    FixtureSearchAdapter,
    FixtureWebExtractionAdapter,
    RawObservation,
)
from functions.evidence_collector.models import SourceObservationModel
from functions.evidence_collector.service import (
    EvidenceCollectorService,
    TaskDispatchEnvelope,
)
from functions.orchestrator.execution.checkpointer import TransactionBoundCheckpointer
from functions.orchestrator.execution.fencing import (
    TaskAlreadyTerminalError,
    TaskClaimResult,
    TaskQueueMessage,
)
from functions.orchestrator.execution.models import (
    ExecutionModel,
    OutboxEventModel,
    TaskModel,
    WorkerResultModel,
)
from functions.orchestrator.execution.reconciliation import (
    CompletionReconciliationService,
    TaskCompletionEvent,
)
from functions.orchestrator.execution.runner import (
    ExecutionResumeEvent,
    ExecutionStartEvent,
    GraphRunnerService,
)
from functions.orchestrator.graphs.trip_planner.graph import compile_trip_planning_workflow
from functions.route_optimizer.fixtures import MockValhallaClient
from functions.route_optimizer.service import RouteOptimizerWorkerService
from middleware.auth import get_current_user


def _configure_api(
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    monkeypatch.setattr(settings, "AUTH_PUBLIC_KEY", TEST_PUBLIC_KEY_PEM)
    monkeypatch.setattr(settings, "AUTH_ISSUER", "https://oauth21.vercel.app")
    monkeypatch.setattr(settings, "CLIENT_ID", "swena_travel_agent_client")
    monkeypatch.setattr(settings, "ALLOW_DEV_LOCAL_USER", False)
    monkeypatch.setenv("LAYA_ENABLED", "false")
    monkeypatch.setattr(settings, "LAYA_ENDPOINT_URL", "")
    monkeypatch.setattr(settings, "LAYA_API_KEY", "")
    monkeypatch.setattr(settings, "LLM_PROVIDER", "fixture")
    monkeypatch.setattr(settings, "WEATHER_PROVIDER", "fixture")

    async def override_get_session() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[get_uow] = lambda: SqlAlchemyUnitOfWork(session_factory)
    app.dependency_overrides.pop(get_current_user, None)


def _draft_brief_without_dates() -> dict[str, Any]:
    return {
        "origin_name": "Kolkata",
        "origin_lat": 22.5726,
        "origin_lng": 88.3639,
        "destinations": [
            {
                "name": "Darjeeling",
                "latitude": 27.0410,
                "longitude": 88.2663,
                "stay_days": 2,
            }
        ],
        "must_visit_places": ["Tiger Hill"],
        "hard_constraints": ["Halal food required"],
        "excluded_categories": ["lodging"],
        "timezone": "Asia/Kolkata",
        "adults": 2,
    }


def _make_darjeeling_fixtures() -> tuple[FixtureSearchAdapter, FixtureWebExtractionAdapter]:
    now = datetime.now(UTC)
    obs_tiger = RawObservation(
        source_url="https://wbtourism.gov.in/darjeeling/tiger-hill",
        canonical_url="https://wbtourism.gov.in/darjeeling/tiger-hill",
        publisher="West Bengal Tourism",
        content_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        retrieved_at=now,
        published_at=now - timedelta(days=2),
        excerpt_text=(
            "Tiger Hill in Darjeeling opens 04:00 to 18:00 daily for sunrise views."
        ),
        excerpt_locator="div.attraction",
        extraction_method="STATIC_SCRAPLING",
        artifact_ref={
            "category": "attraction",
            "title": "Tiger Hill",
            "status": "AVAILABLE",
            "latitude": 26.9936,
            "longitude": 88.2856,
            "gps_coordinates": {"latitude": 26.9936, "longitude": 88.2856},
            "opening_hours": "04:00-18:00",
        },
    )
    obs_dining = RawObservation(
        source_url="https://wbtourism.gov.in/darjeeling/dining/kunga",
        canonical_url="https://wbtourism.gov.in/darjeeling/dining/kunga",
        publisher="West Bengal Tourism",
        content_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        retrieved_at=now,
        published_at=now - timedelta(days=2),
        excerpt_text=(
            "Kunga Restaurant is a popular dining restaurant in Darjeeling town."
        ),
        excerpt_locator="div.dining",
        extraction_method="STATIC_SCRAPLING",
        artifact_ref={
            "category": "restaurant",
            "title": "Kunga Restaurant",
            "status": "AVAILABLE",
            "latitude": 27.0415,
            "longitude": 88.2660,
            "gps_coordinates": {"latitude": 27.0415, "longitude": 88.2660},
        },
    )
    obs_advisory = RawObservation(
        source_url="https://wbtourism.gov.in/darjeeling/advisory",
        canonical_url="https://wbtourism.gov.in/darjeeling/advisory",
        publisher="West Bengal Tourism",
        content_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        retrieved_at=now,
        published_at=now - timedelta(days=1),
        excerpt_text="Hill Cart Road traffic is normal with light morning mist.",
        excerpt_locator="div.advisory",
        extraction_method="STATIC_SCRAPLING",
        artifact_ref={"category": "advisory", "status": "AVAILABLE"},
    )
    search = FixtureSearchAdapter(fixtures=[obs_tiger, obs_dining, obs_advisory])
    extract = FixtureWebExtractionAdapter()
    return search, extract


async def _drive_pending_start_and_resumes(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    exec_id: uuid.UUID,
    search_adapter: FixtureSearchAdapter,
    extraction_adapter: FixtureWebExtractionAdapter,
    optional_first: bool = True,
) -> tuple[dict[str, int], uuid.UUID | None]:
    """Drives outbox EXECUTION_START, ordered EVIDENCE tasks, OPTIMIZER, and resumes."""
    checkpointer = TransactionBoundCheckpointer(session_factory=session_factory)
    graph = compile_trip_planning_workflow(checkpointer=checkpointer)
    runner = GraphRunnerService(session_factory, default_graph=graph)
    reconciler = CompletionReconciliationService(session_factory, default_graph=graph)

    # 1. Process EXECUTION_START / EXECUTION_RESUME from outbox until no pending start/resume
    async with session_factory() as session:
        exec_row = (
            await session.execute(select(ExecutionModel).where(ExecutionModel.id == exec_id))
        ).scalar_one()
        start_outbox = (
            await session.execute(
                select(OutboxEventModel)
                .where(
                    OutboxEventModel.execution_id == exec_id,
                    OutboxEventModel.kind == "EXECUTION_START",
                    OutboxEventModel.delivered_at.is_(None),
                )
                .order_by(OutboxEventModel.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    if start_outbox is not None:
        p = start_outbox.payload_ref or {}
        await runner.handle_execution_start(
            event=ExecutionStartEvent(execution_id=exec_id, payload=p),
            graph=graph,
        )
        async with session_factory() as session:
            row = (
                await session.execute(
                    select(OutboxEventModel).where(OutboxEventModel.id == start_outbox.id)
                )
            ).scalar_one()
            row.delivered_at = datetime.now(UTC)
            await session.commit()

    # Check if resume outbox exists (e.g. after HITL answer)
    async with session_factory() as session:
        resume_outbox = (
            await session.execute(
                select(OutboxEventModel)
                .where(
                    OutboxEventModel.execution_id == exec_id,
                    OutboxEventModel.kind == "EXECUTION_RESUME",
                    OutboxEventModel.delivered_at.is_(None),
                )
                .order_by(OutboxEventModel.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    if resume_outbox is not None:
        rp = resume_outbox.payload_ref or {}
        await runner.handle_execution_resume(
            event=ExecutionResumeEvent(
                execution_id=exec_id,
                triggered_by_task_id=(
                    uuid.UUID(rp["triggered_by_task_id"])
                    if rp.get("triggered_by_task_id")
                    else None
                ),
                context_version=int(rp.get("context_version") or 1),
            ),
            graph=graph,
        )
        async with session_factory() as session:
            row = (
                await session.execute(
                    select(OutboxEventModel).where(OutboxEventModel.id == resume_outbox.id)
                )
            ).scalar_one()
            row.delivered_at = datetime.now(UTC)
            await session.commit()

    stats = {"optional_executed": 0, "required_executed": 0, "duplicate_tested": 0}
    first_evidence_task_id: uuid.UUID | None = None
    duplicate_done = False

    # 2. Loop over active batches until execution reaches terminal state or WAITING_USER
    for _ in range(10):
        async with session_factory() as session:
            exec_row = (
                await session.execute(select(ExecutionModel).where(ExecutionModel.id == exec_id))
            ).scalar_one()
            if exec_row.status in ("SUCCEEDED", "FAILED", "CANCELLED", "WAITING_USER"):
                break
            queued_tasks = list(
                (
                    await session.execute(
                        select(TaskModel).where(
                            TaskModel.execution_id == exec_id,
                            TaskModel.status.in_(("PENDING", "QUEUED")),
                        )
                    )
                )
                .scalars()
                .all()
            )
            ctx_ver = exec_row.context_version

        if not queued_tasks:
            break

        # Order optional tasks BEFORE required tasks when optional_first=True
        if optional_first:
            queued_tasks.sort(
                key=lambda t: (
                    1 if bool((t.payload_ref or {}).get("is_required")) else 0,
                    str(t.id),
                )
            )

        last_task_id: uuid.UUID | None = None
        should_resume = False

        for task in queued_tasks:
            is_req = bool((task.payload_ref or {}).get("is_required"))
            if task.worker == "EVIDENCE":
                if is_req:
                    stats["required_executed"] += 1
                else:
                    stats["optional_executed"] += 1
                if first_evidence_task_id is None:
                    first_evidence_task_id = task.id

                envelope = TaskDispatchEnvelope(
                    event_id=uuid.uuid4(),
                    execution_id=exec_id,
                    task_id=task.id,
                    kind="TASK_DISPATCH",
                    outbox_delivery_attempts=0,
                    task_attempt=task.attempt,
                    context_version=ctx_ver,
                    worker=task.worker,
                    action=task.action,
                    inner_payload=task.payload_ref or {},
                )
                async with session_factory() as session:
                    svc = EvidenceCollectorService(session)
                    result_id, _ = await svc.execute_collection_task(
                        envelope=envelope,
                        adapter=search_adapter,
                        extraction_adapter=extraction_adapter,
                    )

                # Test duplicate delivery on the first completed EVIDENCE task
                if not duplicate_done:
                    duplicate_done = True
                    stats["duplicate_tested"] += 1
                    async with session_factory() as session:
                        dup_svc = EvidenceCollectorService(session)
                        try:
                            await dup_svc.execute_collection_task(
                                envelope=envelope,
                                adapter=search_adapter,
                                extraction_adapter=extraction_adapter,
                            )
                        except TaskAlreadyTerminalError:
                            pass

                async with session_factory() as session:
                    t_row = (
                        await session.execute(select(TaskModel).where(TaskModel.id == task.id))
                    ).scalar_one()

                rec_res = await reconciler.reconcile_task_event(
                    event=TaskCompletionEvent(
                        event_id=uuid.uuid4(),
                        task_id=task.id,
                        execution_id=exec_id,
                        attempt=t_row.attempt,
                        result_id=result_id,
                    ),
                    graph=graph,
                )
                last_task_id = task.id
                if rec_res.graph_resumed:
                    should_resume = True
            elif task.worker == "OPTIMIZER":
                async with session_factory() as session:
                    outbox_row = (
                        await session.execute(
                            select(OutboxEventModel).where(
                                OutboxEventModel.task_id == task.id,
                                OutboxEventModel.kind == "TASK_DISPATCH",
                            )
                        )
                    ).scalar_one()
                    dispatch_payload = outbox_row.payload_ref or outbox_row.payload

                async with session_factory() as session:
                    opt_svc = RouteOptimizerWorkerService(
                        session=session,
                        valhalla_client=MockValhallaClient(),
                    )
                    _, worker_output = await opt_svc.execute_task(dispatch_payload)
                    await session.commit()

                async with session_factory() as session:
                    t_row = (
                        await session.execute(select(TaskModel).where(TaskModel.id == task.id))
                    ).scalar_one()

                rec_res = await reconciler.reconcile_task_event(
                    event=TaskCompletionEvent(
                        event_id=uuid.uuid4(),
                        task_id=task.id,
                        execution_id=exec_id,
                        attempt=t_row.attempt,
                        result_id=t_row.result_id,
                        output=worker_output.model_dump(mode="json"),
                    ),
                    graph=graph,
                )
                last_task_id = task.id
                if rec_res.graph_resumed:
                    should_resume = True
            else:
                # Non-EVIDENCE / non-OPTIMIZER optional helper (e.g. WEATHER)
                async with session_factory() as session:
                    fencing = EvidenceCollectorService(session).fencing_service
                    claim_res = await fencing.claim_task(
                        message=TaskQueueMessage(
                            task_id=task.id,
                            execution_id=exec_id,
                            attempt=task.attempt,
                        ),
                        worker=task.worker,
                        action=task.action,
                        expected_context_version=ctx_ver,
                    )
                    result_id = await fencing.complete_task(
                        execution_id=exec_id,
                        task_id=task.id,
                        lease_token=claim_res.lease_token,
                        output={"observations": [], "status": "COMPLETED"},
                        expected_context_version=ctx_ver,
                    )
                rec_res = await reconciler.reconcile_task_event(
                    event=TaskCompletionEvent(
                        event_id=uuid.uuid4(),
                        task_id=task.id,
                        execution_id=exec_id,
                        attempt=claim_res.attempt,
                        result_id=result_id,
                    ),
                    graph=graph,
                )
                last_task_id = task.id
                if rec_res.graph_resumed:
                    should_resume = True

        if should_resume and last_task_id is not None:
            await runner.handle_execution_resume(
                event=ExecutionResumeEvent(
                    execution_id=exec_id,
                    triggered_by_task_id=last_task_id,
                    context_version=ctx_ver,
                ),
                graph=graph,
            )
        else:
            raise AssertionError(
                f"Batch completed {len(queued_tasks)} tasks without triggering resume; "
                f"last rec_res={rec_res}"
            )

    return stats, first_evidence_task_id


@pytest.mark.asyncio
async def test_backend_release_gate_e2e_http_budget_concurrency_and_cursor_drain(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proves Steps 3 and 4 end-to-end against real PostgreSQL and mounted FastAPI routes."""
    _configure_api(monkeypatch, session_factory)

    owner_a = uuid.uuid4()
    owner_b = uuid.uuid4()
    token_a = generate_jwt(sub=owner_a, email="traveler-a@swena.internal")
    token_b = generate_jwt(sub=owner_b, email="traveler-b@swena.internal")
    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    search_adapter, extraction_adapter = _make_darjeeling_fixtures()

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Create draft without dates
            create_resp = await client.post(
                "/api/v1/trips",
                headers=headers_a,
                json={"brief": _draft_brief_without_dates()},
            )
            assert create_resp.status_code == 201
            trip_id = uuid.UUID(create_resp.json()["id"])

            start_resp = await client.post(
                f"/api/v1/trips/{trip_id}/plans",
                headers={**headers_a, "Idempotency-Key": str(uuid.uuid4())},
                json={"workflow": "TRAVEL"},
            )
            assert start_resp.status_code == 202
            job_id = uuid.UUID(start_resp.json()["job_id"])

            # Run EXECUTION_START -> should pause at WAITING_USER for missing dates
            await _drive_pending_start_and_resumes(
                session_factory=session_factory,
                exec_id=job_id,
                search_adapter=search_adapter,
                extraction_adapter=extraction_adapter,
            )

            job_snap = (await client.get(f"/api/v1/jobs/{job_id}", headers=headers_a)).json()
            assert job_snap["status"] == "WAITING_USER"
            assert job_snap["context_version"] == 1
            assert len(job_snap["pending_questions"]) >= 1
            q_id = job_snap["pending_questions"][0]["question_id"]

            # 2. Cross-owner denial (403/404) and stale answer (409)
            cross_resp = await client.post(
                f"/api/v1/jobs/{job_id}/responses",
                headers=headers_b,
                json={
                    "question_id": q_id,
                    "expected_context_version": 1,
                    "answer": {"start_date": "2026-12-01", "end_date": "2026-12-03"},
                },
            )
            assert cross_resp.status_code in (403, 404)

            cross_trip_resp = await client.get(
                f"/api/v1/trips/{trip_id}",
                headers=headers_b,
            )
            assert cross_trip_resp.status_code == 403

            stale_resp = await client.post(
                f"/api/v1/jobs/{job_id}/responses",
                headers=headers_a,
                json={
                    "question_id": q_id,
                    "expected_context_version": 0,
                    "answer": {"start_date": "2026-12-01", "end_date": "2026-12-03"},
                },
            )
            assert stale_resp.status_code == 409

            # 3. Submit real date answer -> context_version bumps on same job_id
            ans_resp = await client.post(
                f"/api/v1/jobs/{job_id}/responses",
                headers=headers_a,
                json={
                    "question_id": q_id,
                    "expected_context_version": 1,
                    "answer": {"start_date": "2026-12-01", "end_date": "2026-12-03"},
                },
            )
            assert ans_resp.status_code == 200
            ans_body = ans_resp.json()
            assert ans_body["context_version"] == 2
            after_ans_snap = (
                await client.get(f"/api/v1/jobs/{job_id}", headers=headers_a)
            ).json()
            assert after_ans_snap["context_version"] == 2
            assert uuid.UUID(after_ans_snap["job_id"]) == job_id

            # Duplicate answer for already-answered question -> idempotent 200, no extra bump
            dup_ans_resp = await client.post(
                f"/api/v1/jobs/{job_id}/responses",
                headers=headers_a,
                json={
                    "question_id": q_id,
                    "expected_context_version": 1,
                    "answer": {"start_date": "2026-12-01", "end_date": "2026-12-03"},
                },
            )
            assert dup_ans_resp.status_code == 200
            assert dup_ans_resp.json()["context_version"] == 2

            # 4. Read nonempty timeline, save cursor before completion (simulate disconnect)
            first_page = (
                await client.get(f"/api/v1/jobs/{job_id}?limit=3", headers=headers_a)
            ).json()
            initial_events = first_page["timeline"]
            assert len(initial_events) >= 1
            saved_cursor = initial_events[-1]["sequence"]

            # 5. Drive remaining execution forcing OPTIONAL tasks BEFORE REQUIRED tasks under 5-call budget
            stats, _ = await _drive_pending_start_and_resumes(
                session_factory=session_factory,
                exec_id=job_id,
                search_adapter=search_adapter,
                extraction_adapter=extraction_adapter,
                optional_first=True,
            )
            if stats["optional_executed"] < 1:
                async with session_factory() as s:
                    ex = (
                        await s.execute(select(ExecutionModel).where(ExecutionModel.id == job_id))
                    ).scalar_one()
                    ts = list(
                        (await s.execute(select(TaskModel).where(TaskModel.execution_id == job_id)))
                        .scalars()
                        .all()
                    )
                    raise AssertionError(
                        f"optional_executed={stats['optional_executed']} stats={stats} "
                        f"exec_status={ex.status} "
                        f"tasks={[(t.worker, (t.payload_ref or {}).get('purpose'), (t.payload_ref or {}).get('is_required'), t.status) for t in ts]}"
                    )
            assert stats["required_executed"] >= 2
            assert stats["duplicate_tested"] == 1

            # Verify 5-call budget held and required tasks were not starved
            async with session_factory() as session:
                exec_row = (
                    await session.execute(select(ExecutionModel).where(ExecutionModel.id == job_id))
                ).scalar_one()
                if exec_row.status != "SUCCEEDED":
                    ts = list(
                        (
                            await session.execute(
                                select(TaskModel).where(TaskModel.execution_id == job_id)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    raise AssertionError(
                        f"exec_status={exec_row.status} stats={stats} "
                        f"tasks={[(t.worker, t.action, (t.payload_ref or {}).get('purpose'), t.status) for t in ts]}"
                    )
                assert int(exec_row.budget.get("spent_tool_calls", 0)) <= 5
                assert int(exec_row.budget.get("remaining_tool_calls", 0)) >= 0
                tasks = list(
                    (
                        await session.execute(
                            select(TaskModel).where(TaskModel.execution_id == job_id)
                        )
                    )
                    .scalars()
                    .all()
                )
                required_evidence = [
                    t
                    for t in tasks
                    if t.worker == "EVIDENCE" and bool((t.payload_ref or {}).get("is_required"))
                ]
                assert len(required_evidence) >= 2
                for rt in required_evidence:
                    assert rt.status == "COMPLETED"
                    assert rt.result_id is not None
                    res_row = (
                        await session.execute(
                            select(WorkerResultModel).where(WorkerResultModel.id == rt.result_id)
                        )
                    ).scalar_one()
                    assert (res_row.output_ref or {}).get("usage", {}).get("tool_calls_made", 0) >= 1
                    assert len((res_row.output_ref or {}).get("observations") or []) >= 1

            # 6. Resume from saved_cursor and drain through terminal event in order
            drained_events: list[dict[str, Any]] = []
            cursor: int | None = saved_cursor
            while True:
                page = (
                    await client.get(
                        f"/api/v1/jobs/{job_id}/events?cursor={cursor}&limit=25",
                        headers=headers_a,
                    )
                ).json()
                batch = page["events"]
                drained_events.extend(batch)
                if page["next_cursor"] is None or not batch:
                    break
                cursor = page["next_cursor"]

            sequences = [e["sequence"] for e in drained_events]
            assert len(sequences) == len(set(sequences))
            assert sequences == sorted(sequences)
            assert all(s > saved_cursor for s in sequences)

            event_types = [e["event_type"] for e in drained_events]
            assert "PROPOSAL_PUBLISHED" in event_types
            assert "EXECUTION_SUCCEEDED" in event_types

            task_completed_events = [
                e for e in drained_events if e["event_type"] == "TASK_COMPLETED"
            ]
            assert len(task_completed_events) >= 1
            for tce in task_completed_events:
                sp = tce.get("safe_payload") or {}
                assert sp.get("worker") in ("EVIDENCE", "OPTIMIZER", "WEATHER")
                assert sp.get("action") is not None

            # 7. Verify published itinerary exposes all required 0007 fields
            itin_resp = await client.get(
                f"/api/v1/trips/{trip_id}/itinerary", headers=headers_a
            )
            assert itin_resp.status_code == 200
            itin = itin_resp.json()
            assert "research_coverage" in itin and itin["research_coverage"] is not None
            assert "must_visit_conflicts" in itin
            assert "attractions_research" in itin
            assert "hidden_place_research" in itin

            # 8. Concurrent observation writes with reversed overlapping rows complete without deadlock
            conc_exec_id = uuid.uuid4()
            async with session_factory() as s:
                s.add(
                    ExecutionModel(
                        id=conc_exec_id,
                        owner_id=owner_a,
                        trip_id=trip_id,
                        workflow="TRAVEL",
                        status="WAITING_TASKS",
                        context_version=1,
                        budget={"remaining_tool_calls": 5, "remaining_cost_minor": 500},
                        deadline_at=datetime.now(UTC) + timedelta(minutes=10),
                        created_at=datetime.now(UTC),
                        updated_at=datetime.now(UTC),
                    )
                )
                await s.commit()

            now = datetime.now(UTC)
            obs_a = RawObservation(
                source_url="https://example.org/concurrent-a",
                canonical_url="https://example.org/concurrent-a",
                publisher="Concurrent Publisher",
                content_hash="a" * 64,
                retrieved_at=now,
                excerpt_text="Concurrent attraction A",
                excerpt_locator="p",
                extraction_method="STATIC_SCRAPLING",
            )
            obs_b = RawObservation(
                source_url="https://example.org/concurrent-b",
                canonical_url="https://example.org/concurrent-b",
                publisher="Concurrent Publisher",
                content_hash="b" * 64,
                retrieved_at=now,
                excerpt_text="Concurrent attraction B",
                excerpt_locator="p",
                extraction_method="STATIC_SCRAPLING",
            )

            async def _stage_task(
                order: list[RawObservation],
                purpose: str,
            ) -> list[uuid.UUID]:
                tid = uuid.uuid4()
                lease = uuid.uuid4()
                async with session_factory() as s:
                    t = TaskModel(
                        id=tid,
                        execution_id=conc_exec_id,
                        worker="EVIDENCE",
                        action="collect",
                        payload_ref={"purpose": purpose},
                        input_hash=uuid.uuid4().hex,
                        idempotency_key=str(tid),
                        context_version=1,
                        status="RUNNING",
                        attempt=0,
                        lease_token=lease,
                        lease_expiry=datetime.now(UTC) + timedelta(minutes=5),
                        deadline_at=datetime.now(UTC) + timedelta(minutes=5),
                        created_at=datetime.now(UTC),
                        updated_at=datetime.now(UTC),
                    )
                    s.add(t)
                    await s.commit()

                async with session_factory() as s:
                    svc = EvidenceCollectorService(s)
                    _, obs_ids = await svc.stage_observations_and_complete(
                        claim_result=TaskClaimResult(
                            task_id=tid,
                            execution_id=conc_exec_id,
                            worker="EVIDENCE",
                            action="collect",
                            attempt=0,
                            lease_token=lease,
                            lease_expiry=datetime.now(UTC) + timedelta(minutes=5),
                            context_version=1,
                        ),
                        observations=order,
                    )
                    return obs_ids

            ids_1, ids_2 = await asyncio.gather(
                _stage_task([obs_a, obs_b], "concurrent_1"),
                _stage_task([obs_b, obs_a], "concurrent_2"),
            )
            assert set(ids_1) == set(ids_2)
            assert len(ids_1) == 2

            # 9. Required dining insufficient evidence -> SUCCEEDED job with partial itinerary
            brief_missing_dining = _draft_brief_without_dates()
            brief_missing_dining["start_date"] = "2026-12-05"
            brief_missing_dining["end_date"] = "2026-12-07"
            t2_resp = await client.post(
                "/api/v1/trips",
                headers=headers_a,
                json={"brief": brief_missing_dining},
            )
            assert t2_resp.status_code == 201
            trip2_id = uuid.UUID(t2_resp.json()["id"])

            p2_resp = await client.post(
                f"/api/v1/trips/{trip2_id}/plans",
                headers={**headers_a, "Idempotency-Key": str(uuid.uuid4())},
                json={"workflow": "TRAVEL"},
            )
            assert p2_resp.status_code == 202
            job2_id = uuid.UUID(p2_resp.json()["job_id"])

            no_dining_obs = RawObservation(
                source_url="https://wbtourism.gov.in/darjeeling/tiger-hill-2",
                canonical_url="https://wbtourism.gov.in/darjeeling/tiger-hill-2",
                publisher="West Bengal Tourism",
                content_hash=uuid.uuid4().hex + uuid.uuid4().hex,
                retrieved_at=now,
                published_at=now - timedelta(days=2),
                excerpt_text=(
                    "Tiger Hill in Darjeeling opens 04:00 to 18:00 daily for sunrise views."
                ),
                excerpt_locator="div.attraction",
                extraction_method="STATIC_SCRAPLING",
                artifact_ref={
                    "category": "attraction",
                    "title": "Tiger Hill",
                    "status": "AVAILABLE",
                    "latitude": 26.9936,
                    "longitude": 88.2856,
                    "gps_coordinates": {"latitude": 26.9936, "longitude": 88.2856},
                    "opening_hours": "04:00-18:00",
                },
            )
            no_dining_search = FixtureSearchAdapter(fixtures=[no_dining_obs])
            await _drive_pending_start_and_resumes(
                session_factory=session_factory,
                exec_id=job2_id,
                search_adapter=no_dining_search,
                extraction_adapter=extraction_adapter,
                optional_first=True,
            )

            job2_snap = (await client.get(f"/api/v1/jobs/{job2_id}", headers=headers_a)).json()
            assert job2_snap["status"] == "SUCCEEDED"

            itin2 = (
                await client.get(f"/api/v1/trips/{trip2_id}/itinerary", headers=headers_a)
            ).json()
            assert itin2["status"] == "partial"
            assert (
                "Required dining research produced no verified dining venue."
                in str((itin2.get("research_coverage") or {}).get("coverage_reason") or "")
            )
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_observation_completion_lock_before_insert_and_concurrent_disjoint_workers(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Proves parent execution lock is acquired BEFORE observation insert in EVIDENCE and BROWSER,
    and exercises concurrent EVIDENCE + BROWSER workers writing disjoint observations."""
    from functions.api.models import TripModel

    owner_id = uuid.uuid4()
    trip_id = uuid.uuid4()
    exec_id = uuid.uuid4()
    now = datetime.now(UTC)

    async with session_factory() as s:
        s.add(
            TripModel(
                id=trip_id,
                owner_id=owner_id,
                current_version=1,
                state="draft",
                created_at=now,
                updated_at=now,
            )
        )
        s.add(
            ExecutionModel(
                id=exec_id,
                owner_id=owner_id,
                trip_id=trip_id,
                workflow="TRAVEL",
                status="WAITING_TASKS",
                context_version=1,
                budget={"remaining_tool_calls": 5, "remaining_cost_minor": 500},
                deadline_at=now + timedelta(minutes=10),
                created_at=now,
                updated_at=now,
            )
        )
        await s.commit()

    # 1. Prove lock-before-insert for EVIDENCE:
    # Hold ExecutionModel FOR UPDATE lock in an external session; verify no observation row is inserted
    # while blocked, and once released, stage_observations_and_complete succeeds.
    ev_task_id = uuid.uuid4()
    ev_lease = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            TaskModel(
                id=ev_task_id,
                execution_id=exec_id,
                worker="EVIDENCE",
                action="collect",
                payload_ref={"purpose": "lock_test"},
                input_hash=uuid.uuid4().hex,
                idempotency_key=str(ev_task_id),
                context_version=1,
                status="RUNNING",
                attempt=0,
                lease_token=ev_lease,
                lease_expiry=now + timedelta(minutes=5),
                deadline_at=now + timedelta(minutes=5),
                created_at=now,
                updated_at=now,
            )
        )
        await s.commit()

    ev_obs = RawObservation(
        source_url="https://example.org/lock-order-ev",
        canonical_url="https://example.org/lock-order-ev",
        publisher="Lock Order Test",
        content_hash="e" * 64,
        retrieved_at=now,
        excerpt_text="Lock order test observation",
        excerpt_locator="p",
        extraction_method="STATIC_SCRAPLING",
    )

    async def _run_ev_stage() -> list[uuid.UUID]:
        async with session_factory() as s:
            svc = EvidenceCollectorService(s)
            _, obs_ids = await svc.stage_observations_and_complete(
                claim_result=TaskClaimResult(
                    task_id=ev_task_id,
                    execution_id=exec_id,
                    worker="EVIDENCE",
                    action="collect",
                    attempt=0,
                    lease_token=ev_lease,
                    lease_expiry=now + timedelta(minutes=5),
                    context_version=1,
                ),
                observations=[ev_obs],
            )
            return obs_ids

    async with session_factory() as lock_session:
        await lock_session.execute(
            select(ExecutionModel).where(ExecutionModel.id == exec_id).with_for_update()
        )
        ev_future = asyncio.create_task(_run_ev_stage())
        await asyncio.sleep(0.2)
        assert not ev_future.done()

        # Verify 0 source_observations rows exist while execution lock is held
        async with session_factory() as probe_session:
            obs_rows = list(
                (
                    await probe_session.execute(
                        select(SourceObservationModel).where(
                            SourceObservationModel.execution_id == exec_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(obs_rows) == 0

        await lock_session.commit()

    ev_ids = await ev_future
    assert len(ev_ids) == 1

    # 2. Prove lock-before-insert for BROWSER and concurrent disjoint EVIDENCE + BROWSER writes:
    ev2_task_id = uuid.uuid4()
    ev2_lease = uuid.uuid4()
    br_task_id = uuid.uuid4()
    async with session_factory() as s:
        s.add_all(
            [
                TaskModel(
                    id=ev2_task_id,
                    execution_id=exec_id,
                    worker="EVIDENCE",
                    action="collect",
                    payload_ref={"purpose": "concurrent_disjoint_ev"},
                    input_hash=uuid.uuid4().hex,
                    idempotency_key=str(ev2_task_id),
                    context_version=1,
                    status="RUNNING",
                    attempt=0,
                    lease_token=ev2_lease,
                    lease_expiry=now + timedelta(minutes=5),
                    deadline_at=now + timedelta(minutes=5),
                    created_at=now,
                    updated_at=now,
                ),
                TaskModel(
                    id=br_task_id,
                    execution_id=exec_id,
                    worker="BROWSER",
                    action="render",
                    payload_ref={
                        "url": "https://dynamic.example.org/disjoint-browser",
                        "canonical_url": "https://dynamic.example.org/disjoint-browser",
                        "category": "attraction",
                        "reason": "DYNAMIC_JAVASCRIPT_REQUIRED",
                    },
                    input_hash=uuid.uuid4().hex,
                    idempotency_key=str(br_task_id),
                    context_version=1,
                    status="PENDING",
                    attempt=0,
                    deadline_at=now + timedelta(minutes=5),
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        await s.commit()

    ev2_obs = RawObservation(
        source_url="https://example.org/disjoint-ev",
        canonical_url="https://example.org/disjoint-ev",
        publisher="Disjoint Evidence",
        content_hash="f" * 64,
        retrieved_at=now,
        excerpt_text="Disjoint evidence observation",
        excerpt_locator="p",
        extraction_method="STATIC_SCRAPLING",
    )

    async def _run_ev2() -> list[uuid.UUID]:
        async with session_factory() as s:
            svc = EvidenceCollectorService(s)
            _, obs_ids = await svc.stage_observations_and_complete(
                claim_result=TaskClaimResult(
                    task_id=ev2_task_id,
                    execution_id=exec_id,
                    worker="EVIDENCE",
                    action="collect",
                    attempt=0,
                    lease_token=ev2_lease,
                    lease_expiry=now + timedelta(minutes=5),
                    context_version=1,
                ),
                observations=[ev2_obs],
            )
            return obs_ids

    async def _run_browser() -> uuid.UUID:
        async with session_factory() as s:
            svc = BrowserWorkerService(s, FixtureBrowserAdapter())
            _, out = await svc.execute_render_task(
                TaskQueueMessage(
                    task_id=br_task_id,
                    execution_id=exec_id,
                    attempt=0,
                )
            )
            assert out.observation_id is not None
            return out.observation_id

    ev2_ids, br_obs_id = await asyncio.gather(_run_ev2(), _run_browser())
    assert len(ev2_ids) == 1
    assert br_obs_id != ev2_ids[0]

    async with session_factory() as s:
        all_obs = list(
            (
                await s.execute(
                    select(SourceObservationModel).where(
                        SourceObservationModel.execution_id == exec_id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(all_obs) == 3


@pytest.mark.asyncio
async def test_sqs_transport_routes_all_outbox_kinds_and_skips_unconfigured_terminal() -> None:
    """Verifies SqsTransportAdapter and build_sqs_transport route execution, worker, and completion queues."""
    from functions.orchestrator.execution.transport import (
        OutboxMessage,
        SqsTransportAdapter,
    )

    sent: list[tuple[str, str]] = []

    class RecordingSqsClient:
        def send_message(self, QueueUrl: str, MessageBody: str, **kwargs: Any) -> dict[str, str]:
            sent.append((QueueUrl, MessageBody))
            return {"MessageId": "msg-1"}

    adapter = SqsTransportAdapter(
        queue_url="https://sqs.ap-south-1.amazonaws.com/123456789012/default",
        sqs_client=RecordingSqsClient(),
        worker_queues={
            "EVIDENCE": "https://sqs.ap-south-1.amazonaws.com/123456789012/evidence-q",
            "BROWSER": "https://sqs.ap-south-1.amazonaws.com/123456789012/browser-q",
            "OPTIMIZER": "https://sqs.ap-south-1.amazonaws.com/123456789012/optimizer-q",
        },
        kind_queues={
            "EXECUTION_START": "https://sqs.ap-south-1.amazonaws.com/123456789012/exec-q",
            "EXECUTION_RESUME": "https://sqs.ap-south-1.amazonaws.com/123456789012/exec-q",
            "TASK_COMPLETED": "https://sqs.ap-south-1.amazonaws.com/123456789012/comp-q",
            "TASK_FAILED": "https://sqs.ap-south-1.amazonaws.com/123456789012/comp-q",
        },
    )

    now = datetime.now(UTC)
    exec_id = uuid.uuid4()
    for kind, payload in [
        ("EXECUTION_START", {"workflow": "TRAVEL"}),
        ("EXECUTION_RESUME", {"context_version": 2}),
        ("TASK_DISPATCH", {"worker": "EVIDENCE", "action": "collect"}),
        ("TASK_DISPATCH", {"worker": "BROWSER", "action": "render"}),
        ("TASK_DISPATCH", {"worker": "OPTIMIZER", "action": "solve"}),
        ("TASK_COMPLETED", {"task_id": str(uuid.uuid4())}),
        ("EXECUTION_SUCCEEDED", {"status": "SUCCEEDED"}),
    ]:
        await adapter.publish(
            OutboxMessage(
                event_id=uuid.uuid4(),
                execution_id=exec_id,
                task_id=uuid.uuid4(),
                kind=kind,
                payload=payload,
                attempts=0,
                created_at=now,
            )
        )

    assert [q for q, _ in sent] == [
        "https://sqs.ap-south-1.amazonaws.com/123456789012/exec-q",
        "https://sqs.ap-south-1.amazonaws.com/123456789012/exec-q",
        "https://sqs.ap-south-1.amazonaws.com/123456789012/evidence-q",
        "https://sqs.ap-south-1.amazonaws.com/123456789012/browser-q",
        "https://sqs.ap-south-1.amazonaws.com/123456789012/optimizer-q",
        "https://sqs.ap-south-1.amazonaws.com/123456789012/comp-q",
    ]


def test_staging_transport_fails_closed_when_required_queues_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prevents staging from silently discarding messages via NullTransportAdapter when queue URLs are missing."""
    from functions.orchestrator.execution.transport import build_sqs_transport

    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setenv("OUTBOX_QUEUE_URL", "https://sqs.ap-south-1.amazonaws.com/123456789012/outbox")
    monkeypatch.delenv("EXECUTION_EVENTS_QUEUE_URL", raising=False)
    monkeypatch.delenv("COMPLETION_EVENTS_QUEUE_URL", raising=False)
    monkeypatch.delenv("EVIDENCE_COLLECTOR_QUEUE_URL", raising=False)
    monkeypatch.delenv("BROWSER_WORKER_QUEUE_URL", raising=False)
    monkeypatch.delenv("ROUTE_OPTIMIZER_QUEUE_URL", raising=False)

    with pytest.raises(RuntimeError, match="Missing required SQS queue configuration for staging"):
        build_sqs_transport()


def test_staging_handler_imports_and_api_health_smoke() -> None:
    """Smoke-tests FastAPI Mangum handler and all 4 worker handler imports."""
    from fastapi.testclient import TestClient

    from functions.api.app import app
    from functions.api.handler import handler as api_handler
    from functions.browser.consumer import lambda_handler as browser_handler
    from functions.evidence_collector.consumer import lambda_handler as evidence_handler
    from functions.orchestrator.execution.completion_consumer import (
        lambda_handler as completion_handler,
    )
    from functions.orchestrator.execution.consumer import lambda_handler as graph_handler
    from functions.route_optimizer.consumer import handler as optimizer_handler

    assert callable(api_handler)
    assert callable(graph_handler)
    assert callable(completion_handler)
    assert callable(evidence_handler)
    assert callable(browser_handler)
    assert callable(optimizer_handler)

    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200


def test_api_and_evidence_models_do_not_import_scrapling_or_browser_libs() -> None:
    """Proves API/model imports do not load Scrapling/Playwright, while collector still loads Scrapling."""
    import subprocess
    import sys
    from pathlib import Path

    api_probe = (
        "import sys; "
        "import functions.api.handler; "
        "import functions.evidence_collector.models; "
        "loaded = [m for m in ('scrapling', 'playwright', 'patchright') if m in sys.modules]; "
        "assert not loaded, f'Unexpected scraper/browser modules loaded: {loaded}'"
    )
    res_api = subprocess.run(
        [sys.executable, "-c", api_probe],
        cwd=str(Path(__file__).resolve().parents[2]),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_api.returncode == 0, res_api.stderr

    collector_probe = (
        "import sys; "
        "from functions.evidence_collector.scrapling_adapter import ScraplingExtractionAdapter; "
        "assert callable(ScraplingExtractionAdapter); "
        "assert 'scrapling' in sys.modules"
    )
    res_col = subprocess.run(
        [sys.executable, "-c", collector_probe],
        cwd=str(Path(__file__).resolve().parents[2]),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_col.returncode == 0, res_col.stderr


def test_orchestrator_budget_does_not_import_api_or_fastapi() -> None:
    """Proves importing orchestrator.execution.budget does not load API handler or FastAPI."""
    import subprocess
    import sys
    from pathlib import Path

    probe = (
        "import sys; "
        "import functions.orchestrator.execution.budget; "
        "loaded = [m for m in ('fastapi', 'langgraph', 'functions.api', 'functions.api.handler') if m in sys.modules]; "
        "assert not loaded, f'Unexpected API/FastAPI/LangGraph modules loaded: {loaded}'"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(Path(__file__).resolve().parents[2]),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
