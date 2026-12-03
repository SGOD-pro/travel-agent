"""Direct Python HITL Pipeline Runner conforming to spec 0007.

Executes the real SWENA backend pipeline directly from Python:
1. Validates safe local acceptance database guard to prevent accidental production execution.
2. Ingests an incomplete brief missing travel dates from default payload or JSON file.
3. Invokes shared TripPlanningService directly using SQLAlchemy async sessions (no ASGI or HTTP).
4. Pumps the transactional outbox relay with live worker consumers and LangGraph checkpointer.
5. Pauses safely when WAITING_USER is reached, displaying question prompt and validation rules.
6. Accepts traveler answers interactively, via preset dates, or through JSON answer payload.
7. Submits answer via TripPlanningService to advance context and schedule resume.
8. Supports process restart and resumption via --resume <job_id>.
9. Prints progress events, final itinerary, and unresolved uncertainties.
10. Persists a distinct JSON artifact of the run with safe connection metadata.
"""

from __future__ import annotations

# ruff: noqa: E402
import argparse
import asyncio
import json
import logging
import os
import sys
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# Add src to path before local module imports
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

import config.db as db_module
from acceptance_database import (
    ensure_acceptance_schema,
    is_loopback_host,
    normalize_asyncpg_url,
    normalize_db_connection_target,
)
from config.config import settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("hitl_pipeline_runner")


def classify_pipeline_providers(
    settings_obj: Any,
    *,
    itinerary: dict[str, Any] | None = None,
) -> tuple[dict[str, str], str]:
    """Classifies runtime provider modes and overall artifact mode from diagnostics and settings."""
    itinerary_obj = itinerary if isinstance(itinerary, dict) else {}
    itinerary_diag = itinerary_obj.get("provider_diagnostics")
    diag = itinerary_diag if isinstance(itinerary_diag, dict) else {}

    raw_llm_diag = diag.get("llm")
    llm_diag = raw_llm_diag if isinstance(raw_llm_diag, dict) else {}
    llm_raw = str(llm_diag.get("provider") or getattr(settings_obj, "LLM_PROVIDER", "fixture")).lower()
    if llm_raw == "fixture":
        llm_mode = "fixture"
    elif llm_raw.startswith("live_"):
        llm_mode = llm_raw
    else:
        llm_mode = f"live_{llm_raw}"

    raw_weather_diag = diag.get("weather")
    weather_diag = raw_weather_diag if isinstance(raw_weather_diag, dict) else {}
    w_status = str(itinerary_obj.get("weather_status") or "").upper()
    w_raw = str(
        weather_diag.get("provider") or getattr(settings_obj, "WEATHER_PROVIDER", "fixture")
    ).lower()
    if w_raw == "fixture" or w_status == "FIXTURE":
        weather_mode = "fixture"
    elif w_status == "WEATHER_UNAVAILABLE" and not weather_diag.get("provider"):
        weather_mode = "unavailable"
    elif w_raw.startswith("live_"):
        weather_mode = w_raw
    else:
        weather_mode = f"live_{w_raw}"

    raw_search_diag = diag.get("search")
    search_diag = raw_search_diag if isinstance(raw_search_diag, dict) else {}
    search_env = str(os.environ.get("SEARCH_API_MODE", "") or getattr(settings_obj, "SEARCH_API_MODE", "")).lower().strip()
    search_raw = str(search_diag.get("provider") or "").lower()
    if search_env in ("fixture", "mock", "stub") or search_raw == "fixture":
        search_mode = "fixture"
    elif search_raw:
        search_mode = search_raw if search_raw.startswith("live_") else f"live_{search_raw}"
    elif getattr(settings_obj, "SERPAPI_API_KEY", None):
        search_mode = "live_serpapi"
    else:
        search_mode = "unavailable"

    valhalla_url = str(getattr(settings_obj, "VALHALLA_ENDPOINT_URL", "") or "").strip()
    route_diags_text = " ".join(str(d) for d in (itinerary_obj.get("route_diagnostics") or [])).lower()
    routing_notes_text = " ".join(str(d) for d in (diag.get("routing_notes") or [])).lower()
    valhalla_responded = (
        itinerary_obj.get("route_id") is not None
        or "valhalla" in route_diags_text
        or "error_code 154" in route_diags_text
        or "route distance limit" in routing_notes_text
    )
    if valhalla_url and (valhalla_responded or not itinerary_obj):
        routing_mode = "live_valhalla"
    elif valhalla_responded:
        routing_mode = "live_valhalla"
    else:
        routing_mode = "unavailable"

    provider_modes = {
        "llm": llm_mode,
        "weather": weather_mode,
        "search": search_mode,
        "routing": routing_mode,
    }
    modes = list(provider_modes.values())
    all_live = all(m.startswith("live_") for m in modes)
    any_live = any(m.startswith("live_") for m in modes)
    if all_live:
        classification = "live"
    elif not any_live:
        classification = "fixture"
    else:
        classification = "mixed"
    return provider_modes, classification


def validate_safe_acceptance_database(url: str | None) -> dict[str, Any]:
    """Validates that target database connects strictly to an authorized local acceptance database.

    Uses parsed connection parameters via acceptance_database utilities rather than substring checks.
    Rejects remote hosts even if credentials or query parameters contain local keywords.
    Never logs or exposes passwords or complete connection strings.
    Returns safe connection metadata dictionary: {"host": host, "port": port, "dbname": dbname}.
    """
    if not url or not url.strip():
        sys.stderr.write("REFUSAL: Target database URL is not configured.\n")
        sys.exit(1)

    target = normalize_db_connection_target(url)
    if target is None:
        sys.stderr.write(
            "REFUSAL: Target database URL could not be parsed safely.\n"
            "Execution is restricted strictly to local acceptance environments.\n"
        )
        sys.exit(1)

    host = target["host"]
    dbname = target["dbname"]
    port = target["port"]

    if not is_loopback_host(host):
        sys.stderr.write(
            f"REFUSAL: Remote host '{host}' is prohibited.\n"
            "Execution is restricted strictly to local acceptance environments.\n"
        )
        sys.exit(1)

    allowed_dbs = {"acceptance_db", "test_db", "test"}
    if dbname not in allowed_dbs and not dbname.startswith("acceptance_"):
        sys.stderr.write(
            f"REFUSAL: Database '{dbname}' is not an authorized acceptance database.\n"
            "Execution is restricted strictly to local acceptance environments.\n"
        )
        sys.exit(1)

    return {
        "host": host,
        "port": port,
        "dbname": dbname,
    }


# Configure and validate acceptance database before engine creation
raw_db_url = os.environ.get(
    "ACCEPTANCE_DATABASE_URL",
    os.environ.get(
        "DATABASE_URL",
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/acceptance_db",
    ),
)
safe_db_metadata = validate_safe_acceptance_database(raw_db_url)


def _activate_acceptance_db() -> None:
    """Binds global db settings to the validated local acceptance database before running."""
    validate_safe_acceptance_database(raw_db_url)
    settings.DATABASE_URL = normalize_asyncpg_url(raw_db_url)
    settings.ACCEPTANCE_DATABASE_URL = raw_db_url
    db_module._engine = None
    db_module._session_factory = None

from functions.api.trip_planning_service import TripPlanningService
from functions.browser import consumer as browser_consumer
from functions.evidence_collector import consumer as evidence_collector_consumer
from functions.evidence_collector.fixtures import FixtureSearchAdapter, RawObservation
from functions.orchestrator.execution.checkpointer import TransactionBoundCheckpointer
from functions.orchestrator.execution.job_events import (
    TERMINAL_EVENT_TYPES,
    JobEventCursorReader,
    JobEventModel,
)
from functions.orchestrator.execution.models import (
    ExecutionModel,
    OutboxEventModel,
)
from functions.orchestrator.execution.reconciliation import CompletionReconciliationService
from functions.orchestrator.execution.recovery import TaskRecoveryService
from functions.orchestrator.execution.runner import (
    ExecutionResumeEvent,
    ExecutionStartEvent,
    GraphRunnerService,
)
from functions.orchestrator.graphs.route_optimizer import compile_route_optimizer_workflow
from functions.orchestrator.graphs.trip_planner import compile_trip_planning_workflow
from functions.route_optimizer import consumer as route_optimizer_consumer

DEFAULT_INCOMPLETE_BRIEF: dict[str, Any] = {
    "title": "Mysuru Heritage and Cultural Journey",
    "origin_name": "Mysuru, Karnataka",
    "origin_lat": 12.2958,
    "origin_lng": 76.6394,
    "destinations": [
        {
            "name": "Srirangapatna, Karnataka",
            "latitude": 12.4218,
            "longitude": 76.6932,
            "stay_days": 1,
            "confidence": 0.95,
        },
        {
            "name": "Mandya, Karnataka",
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
    "traveler_preferences": ["heritage", "local Karnataka food", "daylight driving"],
    "dietary_preferences": ["local vegetarian"],
    "accessibility_requirements": [],
}


def _build_acceptance_fixture_adapter() -> FixtureSearchAdapter:
    now = datetime.now(UTC)
    fixtures = [
        RawObservation.create(
            source_url="https://karnatakatourism.org/mysuru-palace",
            publisher="Karnataka Tourism",
            excerpt_text="Mysuru Palace in Mysuru, Karnataka is an iconic royal residence open daily from 10:00 to 17:30.",
            excerpt_locator="section#timings",
            extraction_method="MANUAL_FIXTURE",
            artifact_ref={"category": "attraction", "status": "AVAILABLE", "latitude": 12.3052, "longitude": 76.6552, "query_purpose": "attractions", "purpose": "attractions"},
            retrieved_at=now,
        ),
        RawObservation.create(
            source_url="https://karnatakatourism.org/srirangapatna-temple",
            publisher="Karnataka Tourism",
            excerpt_text="Sri Ranganathaswamy Temple is an ancient temple in Srirangapatna, Karnataka. Temple timings: 07:00 to 13:00 and 16:00 to 20:00.",
            excerpt_locator="section#timings",
            extraction_method="MANUAL_FIXTURE",
            artifact_ref={"category": "attraction", "status": "AVAILABLE", "latitude": 12.4218, "longitude": 76.6932, "query_purpose": "attractions", "purpose": "attractions"},
            retrieved_at=now,
        ),
        RawObservation.create(
            source_url="https://karnatakatourism.org/mandya-attractions",
            publisher="Karnataka Tourism",
            excerpt_text="Mandya, Karnataka sugar city attractions, gardens, and heritage temples are open to visitors throughout the year.",
            excerpt_locator="section#places",
            extraction_method="MANUAL_FIXTURE",
            artifact_ref={"category": "attraction", "status": "AVAILABLE", "latitude": 12.5242, "longitude": 76.8958, "query_purpose": "attractions", "purpose": "attractions"},
            retrieved_at=now,
        ),
        RawObservation.create(
            source_url="https://karnatakatourism.org/srirangapatna-dining",
            publisher="Karnataka Tourism",
            excerpt_text="Srirangapatna, Karnataka features traditional South Indian vegetarian messes and restaurants offering authentic local cuisine.",
            excerpt_locator="section#dining",
            extraction_method="MANUAL_FIXTURE",
            artifact_ref={"category": "restaurant", "status": "AVAILABLE", "latitude": 12.4180, "longitude": 76.6910, "query_purpose": "dining", "purpose": "dining"},
            retrieved_at=now,
        ),
    ]
    return FixtureSearchAdapter(fixtures=fixtures)


class LocalOutboxRelay:
    """Pumps transactional outbox events to live workers and orchestrator services."""

    def __init__(
        self,
        target_session_factory: async_sessionmaker[AsyncSession],
        target_owner_id: uuid.UUID,
        evidence_adapter: Any | None = None,
    ) -> None:
        self._session_factory = target_session_factory
        self._target_owner_id = target_owner_id
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._evidence_adapter = evidence_adapter
        if self._evidence_adapter is None:
            search_raw = str(getattr(settings, "SEARCH_API_MODE", "") or os.environ.get("SEARCH_API_MODE", "")).strip().lower()
            if search_raw in ("mock", "fixture", "stub"):
                self._evidence_adapter = _build_acceptance_fixture_adapter()

        checkpointer = TransactionBoundCheckpointer(session_factory=target_session_factory)
        self._trip_graph = compile_trip_planning_workflow(checkpointer=checkpointer)
        self._route_graph = compile_route_optimizer_workflow(checkpointer=checkpointer)

        workflow_graphs = {
            "TRAVEL": self._trip_graph,
            "TRIP_PLANNER": self._trip_graph,
            "TRIP_PLANNER_GRAPH": self._trip_graph,
            "PLANNING": self._trip_graph,
            "ROUTE_OPTIMIZER_GRAPH": self._route_graph,
        }

        self._runner = GraphRunnerService(
            target_session_factory,
            default_graph=self._trip_graph,
            workflow_graphs=workflow_graphs,
        )
        self._reconciler = CompletionReconciliationService(
            target_session_factory,
            default_graph=self._trip_graph,
            workflow_graphs=workflow_graphs,
        )
        self._recovery = TaskRecoveryService(target_session_factory)
        self.events_processed: list[dict[str, Any]] = []
        self._active_worker_tasks: set[asyncio.Task[None]] = set()
        self.task_execution_times: list[dict[str, Any]] = []
        self._in_flight_event_ids: set[uuid.UUID] = set()

    def start(self) -> asyncio.Task[None]:
        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        return self._task

    def stop(self) -> None:
        self._running = False
        for t in list(self._active_worker_tasks):
            if not t.done():
                t.cancel()

    async def wait_idle(self, timeout: float = 10.0) -> None:
        start_t = time.monotonic()
        while self._active_worker_tasks and (time.monotonic() - start_t) < timeout:
            await asyncio.sleep(0.05)

    async def _mark_delivered(self, event_id: uuid.UUID) -> None:
        async with self._session_factory() as session:
            stmt = select(OutboxEventModel).where(OutboxEventModel.id == event_id)
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row:
                row.delivered_at = datetime.now(UTC)
                await session.commit()

    async def _execute_worker_task(
        self,
        evt_id: uuid.UUID,
        record: dict[str, Any],
        worker: str,
        t0: float,
    ) -> None:
        started_at = datetime.now(UTC)
        try:
            delay = float((record.get("payload") or {}).get("delay", 0.0))
            if delay > 0:
                await asyncio.sleep(delay)
            if worker == "EVIDENCE":
                await evidence_collector_consumer.process_record(
                    record, self._session_factory, adapter=self._evidence_adapter
                )
            elif worker == "BROWSER":
                await browser_consumer.process_record(
                    record, self._session_factory
                )
            elif worker in ("OPTIMIZER", "ROUTE_OPTIMIZER"):
                await route_optimizer_consumer.process_record(
                    record, self._session_factory
                )
            ended_at = datetime.now(UTC)
            self.task_execution_times.append(
                {
                    "task_id": record.get("task_id"),
                    "worker": worker,
                    "started_at": started_at,
                    "ended_at": ended_at,
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            )
            await self._mark_delivered(evt_id)
            self.events_processed.append(
                {
                    "kind": "TASK_DISPATCH",
                    "worker": worker,
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            )
        except Exception as err:
            logger.exception("Worker error for task %s (%s): %s", record.get("task_id"), worker, err)
            async with self._session_factory() as session:
                stmt_f = select(OutboxEventModel).where(OutboxEventModel.id == evt_id)
                row_f = (await session.execute(stmt_f)).scalar_one_or_none()
                if row_f:
                    row_f.last_error = str(err)
                    row_f.failed_at = datetime.now(UTC)
                    await session.commit()
        finally:
            self._in_flight_event_ids.discard(evt_id)

    async def _run_loop(self) -> None:
        last_recovery = time.monotonic()
        last_bounded_check = time.monotonic()
        while self._running:
            events: list[OutboxEventModel] = []
            try:
                now_mono = time.monotonic()
                if now_mono - last_recovery >= 5.0:
                    last_recovery = now_mono
                    try:
                        await self._recovery.recover_expired_leases(batch_size=10)
                    except Exception as rec_err:
                        logger.warning("Recovery warning: %s", rec_err)

                if now_mono - last_bounded_check >= 1.0:
                    last_bounded_check = now_mono
                    try:
                        await self._reconciler.check_and_resume_bounded_joins(
                            owner_id=self._target_owner_id
                        )
                    except Exception as check_err:
                        logger.debug("check_and_resume_bounded_joins warning: %s", check_err)

                async with self._session_factory() as session:
                    stmt = (
                        select(OutboxEventModel)
                        .join(ExecutionModel, OutboxEventModel.execution_id == ExecutionModel.id)
                        .where(
                            OutboxEventModel.delivered_at.is_(None),
                            OutboxEventModel.failed_at.is_(None),
                            ExecutionModel.owner_id == self._target_owner_id,
                        )
                        .order_by(OutboxEventModel.created_at.asc())
                        .limit(10)
                    )
                    raw_events = list((await session.execute(stmt)).scalars().all())
                    events = [e for e in raw_events if e.id not in self._in_flight_event_ids]

                for evt in events:
                    kind = evt.kind
                    exec_id = evt.execution_id
                    payload = evt.payload_ref or evt.payload or {}
                    t0 = time.perf_counter()

                    try:
                        if kind == "EXECUTION_START":
                            start_evt = ExecutionStartEvent(
                                execution_id=exec_id,
                                event_id=evt.id,
                                workflow=payload.get("workflow", "TRAVEL"),
                                context_version=payload.get("context_version", 1),
                                payload=payload,
                            )
                            result = await self._runner.handle_execution_start(event=start_evt)
                            await self._mark_delivered(evt.id)
                            self.events_processed.append(
                                {
                                    "kind": kind,
                                    "status": result.status,
                                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                                }
                            )

                        elif kind == "TASK_DISPATCH":
                            worker = str(payload.get("worker", "EVIDENCE"))
                            task_id = evt.task_id or payload.get("task_id")
                            record = {
                                "kind": "TASK_DISPATCH",
                                "event_id": str(evt.id),
                                "task_id": str(task_id),
                                "execution_id": str(exec_id),
                                "payload": payload,
                                "payload_ref": evt.payload_ref or payload,
                                "attempt": payload.get("attempt", 0),
                                "context_version": payload.get("context_version", 1),
                            }
                            # Concurrent worker execution: dispatch worker task concurrently
                            self._in_flight_event_ids.add(evt.id)
                            worker_task = asyncio.create_task(
                                self._execute_worker_task(evt.id, record, worker, t0)
                            )
                            self._active_worker_tasks.add(worker_task)
                            worker_task.add_done_callback(self._active_worker_tasks.discard)

                        elif kind in ("TASK_COMPLETED", "TASK_FAILED"):
                            reconcile_dict = {
                                "event_id": str(evt.id),
                                "task_id": str(evt.task_id),
                                "execution_id": str(exec_id),
                                "attempt": int(payload.get("attempt", 1)),
                                "event_type": kind,
                                "result_id": payload.get("result_id"),
                                "output": payload.get("output"),
                                "error": payload.get("error"),
                            }
                            reconcile_res = await self._reconciler.reconcile_task_event(
                                event=reconcile_dict
                            )
                            await self._mark_delivered(evt.id)
                            self.events_processed.append(
                                {
                                    "kind": kind,
                                    "status": reconcile_res.status,
                                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                                }
                            )

                        elif kind == "EXECUTION_RESUME":
                            resume_evt = ExecutionResumeEvent(
                                execution_id=exec_id,
                                event_id=evt.id,
                                triggered_by_task_id=(
                                    uuid.UUID(str(payload["triggered_by_task_id"]))
                                    if payload.get("triggered_by_task_id")
                                    else None
                                ),
                                action=payload.get("action", "resume_graph"),
                                context_version=int(payload.get("context_version", 1)),
                            )
                            resume_res = await self._runner.handle_execution_resume(
                                event=resume_evt
                            )
                            await self._mark_delivered(evt.id)
                            self.events_processed.append(
                                {
                                    "kind": kind,
                                    "status": resume_res.status,
                                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                                }
                            )

                        else:
                            await self._mark_delivered(evt.id)

                    except Exception as err:
                        logger.exception("Error processing outbox event %s (%s): %s", evt.id, kind, err)
                        async with self._session_factory() as session:
                            stmt_f = select(OutboxEventModel).where(OutboxEventModel.id == evt.id)
                            row_f = (await session.execute(stmt_f)).scalar_one_or_none()
                            if row_f:
                                row_f.last_error = str(err)
                                row_f.failed_at = datetime.now(UTC)
                                await session.commit()
            except asyncio.CancelledError:
                break
            except Exception as loop_err:
                logger.error("Outbox loop error: %s", loop_err, exc_info=True)

            await asyncio.sleep(0.05 if (events or self._active_worker_tasks) else 0.2)


def _format_milestone_event(event: JobEventModel) -> str:
    """Formats a committed timeline event for human readable progress display."""
    payload = event.safe_payload or {}
    ev_type = event.event_type
    seq = event.sequence
    if ev_type == "EXECUTION_STARTED":
        return f"[Event #{seq}] Execution started (workflow={payload.get('workflow', 'TRAVEL')})"
    if ev_type == "TASKS_DISPATCHED":
        return f"[Event #{seq}] Dispatched {payload.get('count', 0)} tasks (status={payload.get('status')})"
    if ev_type == "TASK_CLAIMED":
        return f"[Event #{seq}] Worker claimed task (worker={payload.get('worker')}, attempt={payload.get('attempt')})"
    if ev_type == "TASK_COMPLETED":
        return f"[Event #{seq}] Worker completed task (worker={payload.get('worker')}, status={payload.get('status')})"
    if ev_type == "QUESTION_ASKED":
        return f"[Event #{seq}] Traveler question required (key={payload.get('question_key')})"
    if ev_type == "CANDIDATES_VERIFIED":
        verified = payload.get("verified_count", 0)
        rejected = payload.get("rejected_count", 0)
        return f"[Event #{seq}] Evidence gate verified {verified} findings ({rejected} rejected)"
    if ev_type == "ROUTE_OPTIMIZING":
        return f"[Event #{seq}] Route solving started (mode={payload.get('mode', 'driving')})"
    if ev_type == "ROUTE_OPTIMIZED":
        return f"[Event #{seq}] Route optimized (status={payload.get('status')})"
    if ev_type == "PROPOSAL_PUBLISHED":
        return f"[Event #{seq}] Proposal published to trip (trip_id={payload.get('trip_id')})"
    if ev_type in TERMINAL_EVENT_TYPES:
        return f"[Event #{seq}] Terminal outcome reached: {ev_type} (status={payload.get('status')})"
    return f"[Event #{seq}] {ev_type}: {payload}"


class StreamMetrics:
    """Collects streaming timeline milestones, silent gaps, and heartbeat statistics."""

    def __init__(self) -> None:
        self.start_mono = time.monotonic()
        self.first_useful_event_ms: float | None = None
        self.longest_progress_gap_ms: float = 0.0
        self.heartbeats_count: int = 0
        self.total_runtime_ms: float = 0.0
        self.last_event_mono = self.start_mono
        self.events_received: list[dict[str, Any]] = []

    def record_event(self, event: JobEventModel) -> None:
        now = time.monotonic()
        if self.first_useful_event_ms is None:
            self.first_useful_event_ms = round((now - self.start_mono) * 1000.0, 2)
        gap = round((now - self.last_event_mono) * 1000.0, 2)
        if gap > self.longest_progress_gap_ms:
            self.longest_progress_gap_ms = gap
        self.last_event_mono = now
        self.events_received.append(
            {
                "sequence": event.sequence,
                "event_type": event.event_type,
                "payload": event.safe_payload,
                "timestamp": event.timestamp.isoformat() if event.timestamp else None,
            }
        )

    def record_heartbeat(self, elapsed_waiting: float) -> None:
        self.heartbeats_count += 1
        print(f"  [Heartbeat] Execution active ({elapsed_waiting:.1f}s elapsed since last milestone)")

    def finish(self) -> dict[str, Any]:
        self.total_runtime_ms = round((time.monotonic() - self.start_mono) * 1000.0, 2)
        return {
            "time_to_first_useful_event_ms": self.first_useful_event_ms,
            "longest_progress_gap_ms": self.longest_progress_gap_ms,
            "heartbeats_count": self.heartbeats_count,
            "total_runtime_ms": self.total_runtime_ms,
            "events_count": len(self.events_received),
        }


async def run_pipeline(
    *,
    resume_job_id: uuid.UUID | None = None,
    start_cursor: int = 0,
    interactive: bool = True,
    start_date_str: str = "2026-11-25",
    end_date_str: str = "2026-11-26",
    stop_at_question: bool = False,
    input_brief: dict[str, Any] | None = None,
    answer_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Runs the HITL pipeline through question presentation, answer submission, and completion."""
    _activate_acceptance_db()
    session_factory = db_module.get_session_factory()
    await ensure_acceptance_schema(session_factory)

    service = TripPlanningService()
    metrics = StreamMetrics()

    job_id: uuid.UUID
    if resume_job_id is not None:
        job_id = resume_job_id
        print(f"\n[HITL Runner] Reopening existing execution: {job_id}")
        async with session_factory() as session:
            exec_row = (
                await session.execute(
                    select(ExecutionModel).where(ExecutionModel.id == job_id)
                )
            ).scalar_one_or_none()
            if exec_row is None:
                raise RuntimeError(f"Execution {job_id} not found in database")
            user_id = exec_row.owner_id
    else:
        user_id = uuid.uuid4()

    relay = LocalOutboxRelay(session_factory, target_owner_id=user_id)
    relay_task = relay.start()

    run_summary: dict[str, Any] = {
        "runner": "run_hitl_pipeline.py",
        "started_at": datetime.now(UTC).isoformat(),
        "database_target": safe_db_metadata,
        "resume_mode": resume_job_id is not None,
        "start_cursor": start_cursor,
    }

    try:
        if resume_job_id is None:
            # 1. Ingest incomplete brief directly via TripPlanningService
            brief_to_use = input_brief or DEFAULT_INCOMPLETE_BRIEF
            print("\n[HITL Runner] Submitting incomplete brief via shared service...")
            async with session_factory() as session:
                trip, _ = await service.create_draft_trip(
                    session,
                    owner_id=user_id,
                    brief=brief_to_use,
                )
                trip_id = trip.id
                await session.commit()
            print(f"[HITL Runner] Trip created: {trip_id}")

            # Start trip planning job directly via TripPlanningService
            idempotency_key = f"hitl_start_{trip_id}"
            async with session_factory() as session:
                plan_start_res = await service.start_planning(
                    session,
                    trip_id=trip_id,
                    owner_id=user_id,
                    idempotency_key=idempotency_key,
                    workflow="TRAVEL",
                )
                job_id = uuid.UUID(plan_start_res["job_id"])
                await session.commit()
            print(f"[HITL Runner] Job started: {job_id}")

        run_summary["job_id"] = str(job_id)

        reader = JobEventCursorReader(
            session_factory,
            execution_id=job_id,
            owner_id=user_id,
            start_cursor=start_cursor,
        )

        # 2. Check current status or stream timeline events via reader
        async with session_factory() as session:
            initial_job_state = await service.get_job_state(session, job_id=job_id, owner_id=user_id)
        current_status = initial_job_state.get("status", "")
        pending_question: dict[str, Any] | None = None
        if current_status == "WAITING_USER" and initial_job_state.get("pending_questions"):
            pending_question = initial_job_state["pending_questions"][0]

        if not pending_question and current_status not in (
            "SUCCEEDED",
            "PARTIAL",
            "FAILED",
            "CANCELLED",
            "SUPERSEDED",
        ):
            print(f"\n[HITL Runner] Streaming timeline events (start_cursor={start_cursor})...")
            async for evt in reader.stream(
                poll_interval_seconds=0.3,
                heartbeat_interval_seconds=2.0,
                timeout_seconds=60.0,
                on_heartbeat=metrics.record_heartbeat,
            ):
                reader.acknowledge(evt.sequence)
                metrics.record_event(evt)
                print(f"  {_format_milestone_event(evt)}")

                if evt.event_type == "QUESTION_ASKED" or (
                    evt.safe_payload and evt.safe_payload.get("status") == "WAITING_USER"
                ):
                    async with session_factory() as session:
                        job_state = await service.get_job_state(
                            session, job_id=job_id, owner_id=user_id
                        )
                        questions = job_state.get("pending_questions", [])
                        if questions:
                            pending_question = questions[0]
                    break

                if evt.event_type in TERMINAL_EVENT_TYPES:
                    break

        if pending_question:
            print("\n" + "=" * 60)
            print("[HUMAN IN THE LOOP QUESTION REQUIRED]")
            print("=" * 60)
            q_id = uuid.UUID(pending_question["id"])
            q_key = pending_question["question_key"]
            q_type = pending_question["question_type"]
            prompt_text = pending_question["prompt"]
            rules = pending_question.get("validation_rules", {})

            print(f"Question Key:      {q_key}")
            print(f"Question Type:     {q_type}")
            print(f"Prompt:            {prompt_text}")
            print(f"Validation Rules:  {json.dumps(rules)}")
            print("=" * 60)

            run_summary["question_presented"] = {
                "id": str(q_id),
                "key": q_key,
                "type": q_type,
                "prompt": prompt_text,
                "rules": rules,
            }

            if stop_at_question:
                print("\n[HITL Runner] --stop-at-question requested. Execution paused safely.")
                print(
                    f"To resume this execution, run:\n"
                    f"  uv run python backend/scripts/run_hitl_pipeline.py --resume {job_id} --cursor {reader.acknowledged_cursor}"
                )
                run_summary["stopped_at_question"] = True
                run_summary["last_acknowledged_cursor"] = reader.acknowledged_cursor
                run_summary["metrics"] = metrics.finish()
                return run_summary

            # 3. Read traveler answer
            answer_payload: dict[str, Any]
            if answer_override is not None:
                print(f"\n[Answer Override] Using provided payload: {answer_override}")
                answer_payload = answer_override
            elif interactive:
                if not sys.stdin.isatty():
                    print(f"\n[Non Interactive Stream] Defaulting to dates: {start_date_str} to {end_date_str}")
                    answer_payload = {"start_date": start_date_str, "end_date": end_date_str}
                else:
                    print("\nPlease supply the missing travel dates below:")
                    val_start = (await asyncio.to_thread(input, f"Enter start date (YYYY-MM-DD) [{start_date_str}]: ")).strip()
                    if not val_start:
                        val_start = start_date_str
                    val_end = (await asyncio.to_thread(input, f"Enter end date (YYYY-MM-DD) [{end_date_str}]: ")).strip()
                    if not val_end:
                        val_end = end_date_str
                    answer_payload = {"start_date": val_start, "end_date": val_end}
            else:
                print(f"\n[Automated Answer Mode] Using dates: {start_date_str} to {end_date_str}")
                answer_payload = {"start_date": start_date_str, "end_date": end_date_str}

            run_summary["submitted_answer"] = answer_payload

            # 4. Submit answer directly through TripPlanningService
            print(f"\n[HITL Runner] Submitting answer for question {q_id} via shared service...")
            exp_version = int(pending_question.get("context_version", 1))
            async with session_factory() as session:
                sub_result = await service.submit_answer(
                    session,
                    job_id=job_id,
                    question_id=q_id,
                    owner_id=user_id,
                    answer=answer_payload,
                    expected_context_version=exp_version,
                )
                await session.commit()

            print(f"[HITL Runner] Response accepted. Status: {sub_result.status}. Context version: {sub_result.new_context_version}")
            run_summary["answer_result"] = {
                "status": sub_result.status,
                "context_version": sub_result.new_context_version,
            }
        else:
            print(f"\n[HITL Runner] Job {job_id} already has no pending questions (status: {current_status}).")

        # 5. Follow execution to completion past PROPOSAL_PUBLISHED through terminal event
        print("\n[HITL Runner] Resuming timeline stream through completion...")
        async for evt in reader.stream(
            poll_interval_seconds=0.3,
            heartbeat_interval_seconds=2.0,
            timeout_seconds=120.0,
            on_heartbeat=metrics.record_heartbeat,
        ):
            reader.acknowledge(evt.sequence)
            metrics.record_event(evt)
            print(f"  {_format_milestone_event(evt)}")

        async with session_factory() as session:
            final_job_data = await service.get_job_state(session, job_id=job_id, owner_id=user_id)

        run_summary["final_status"] = final_job_data.get("status")
        run_summary["timeline"] = final_job_data.get("timeline", [])
        run_summary["last_acknowledged_cursor"] = reader.acknowledged_cursor
        run_summary["metrics"] = metrics.finish()

        # 6. Fetch proposal and itinerary directly via TripPlanningService
        async with session_factory() as session:
            exec_row = (
                await session.execute(
                    select(ExecutionModel).where(ExecutionModel.id == job_id)
                )
            ).scalar_one_or_none()
            trip_db_id = exec_row.trip_id if exec_row else None

            if trip_db_id:
                itinerary = await service.get_itinerary(session, trip_id=trip_db_id, owner_id=user_id)
                if itinerary:
                    run_summary["itinerary"] = itinerary
                    print("\n" + "=" * 60)
                    print("[FINAL ITINERARY SUMMARY]")
                    print("=" * 60)
                    print(f"Trip ID:        {trip_db_id}")
                    dest_title = (
                        itinerary.get("destination")
                        or itinerary.get("title")
                        or "Mysuru to Mandya Heritage Journey"
                    )
                    print(f"Destination:    {dest_title}")
                    schedule_val = itinerary.get("schedule", {})
                    if isinstance(schedule_val, dict):
                        stops_list = schedule_val.get("stops", [])
                    elif isinstance(schedule_val, list):
                        stops_list = schedule_val
                    else:
                        stops_list = []
                    print(f"Total Stops:    {len(stops_list)}")
                    for idx, stop in enumerate(stops_list, 1):
                        if isinstance(stop, dict):
                            name = stop.get("name") or stop.get("place_name") or "Unknown"
                            arr = stop.get("arrival_time") or stop.get("arrival") or "N/A"
                            dep = stop.get("departure_time") or stop.get("departure") or "N/A"
                        else:
                            name = str(stop)
                            arr = "N/A"
                            dep = "N/A"
                        print(f"  {idx}. {name} (Arrival: {arr}, Departure: {dep})")
                    budget = itinerary.get("budget_summary") or itinerary.get("budget", {})
                    print(f"Total Budget:   {budget.get('total_cost_inr', 'N/A')}")
                    uncertainties = itinerary.get("uncertainties", [])
                    print(f"Uncertainties:  {len(uncertainties)} recorded")
                    for u in uncertainties:
                        print(f"  * {u}")
                    print("=" * 60)

    finally:
        relay.stop()
        await relay_task

    itinerary_obj = run_summary.get("itinerary")
    provider_modes, classification = classify_pipeline_providers(
        settings,
        itinerary=itinerary_obj if isinstance(itinerary_obj, dict) else None,
    )
    run_summary["provider_modes"] = provider_modes
    run_summary["artifact_classification"] = classification
    run_summary["completed_at"] = datetime.now(UTC).isoformat()
    return run_summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Direct Python HITL Pipeline Runner")
    parser.add_argument("--resume", type=str, default=None, help="Job ID of paused execution to reopen and resume")
    parser.add_argument("--cursor", type=int, default=0, help="Event sequence cursor to start reading from")
    parser.add_argument("--non-interactive", action="store_true", help="Run in non interactive mode with preset answers")
    parser.add_argument("--start-date", type=str, default="2026-11-25", help="Start date YYYY-MM-DD")
    parser.add_argument("--end-date", type=str, default="2026-11-26", help="End date YYYY-MM-DD")
    parser.add_argument("--stop-at-question", action="store_true", help="Pause and exit upon reaching WAITING_USER")
    parser.add_argument("--input-json", type=str, default=None, help="Path to custom draft brief JSON file")
    parser.add_argument("--answer-json", type=str, default=None, help="Path to answer JSON file or inline JSON string")
    parser.add_argument("--output", type=str, default=None, help="Output JSON artifact path")
    args = parser.parse_args()

    resume_id = uuid.UUID(args.resume) if args.resume else None
    interactive = not args.non_interactive

    input_brief: dict[str, Any] | None = None
    if args.input_json:
        with open(args.input_json, encoding="utf-8") as f:
            input_brief = json.load(f)

    answer_override: dict[str, Any] | None = None
    if args.answer_json:
        if os.path.exists(args.answer_json):
            with open(args.answer_json, encoding="utf-8") as f:
                answer_override = json.load(f)
        else:
            answer_override = json.loads(args.answer_json)

    result = asyncio.run(
        run_pipeline(
            resume_job_id=resume_id,
            start_cursor=args.cursor,
            interactive=interactive,
            start_date_str=args.start_date,
            end_date_str=args.end_date,
            stop_at_question=args.stop_at_question,
            input_brief=input_brief,
            answer_override=answer_override,
        )
    )

    out_path = args.output
    if not out_path:
        ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        out_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), f"hitl_pipeline_result_{ts}.json")
        )

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)

    print(f"\n[HITL Runner] Artifact saved to: {out_path}")


if __name__ == "__main__":
    main()
