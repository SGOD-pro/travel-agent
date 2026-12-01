# 0007. Raw Python Execution Pipeline Redesign

**Parent umbrella**: [0007. Trip Planner End to End Execution](index.md)
**Date**: 2026-11-30
**Reviewed commit**: ba18fb3f4da80f55ccd25a9fbc0a6589a663a219

## Summary

This specification redesigns the raw Python execution pipeline for the travel planner before building API endpoints or frontend screens. It tightens Slice 1 progress streaming by establishing owner scoped reads, explicit cursor acknowledgment, and a single sequence allocation lock rule that prevents concurrent write collisions without deadlocking existing producers. It treats `PROPOSAL_PUBLISHED` as a major milestone and defines how readers drain through final execution outcomes. It separates raw collected observations from verified candidate results, measures progress latency metrics, and documents open questions for later slices.

## Context

The travel planning pipeline at commit ba18fb3f coordinates brief parsing, place discovery, evidence gathering, route solving, weather checks, and proposal publication. The direct Python runner in `backend/scripts/run_hitl_pipeline.py` currently polls coarse job status every second. It displays no intermediate progress while research workers or route solvers run in the background.

Three architectural areas require precision before code implementation:
1. Progress visibility and sequence allocation locking: Multiple components record timeline events concurrently, including the graph runner, worker fencing, route optimizer, and reconciliation. The existing query in `job_events.py` calculates `MAX(sequence) + 1` without concurrency protection. If two transactions execute this query simultaneously, one fails with a unique constraint violation on `uq_job_events_execution_sequence`. Row locking the parent execution row directly within `record_job_event` causes an inverted lock order deadlock with worker fencing, which updates tasks before recording events. A transaction scoped advisory lock on the execution identifier resolves this concurrency safely across all producers.
2. Owner scoping and stream lifecycle: Timeline queries must enforce tenant isolation so unauthorized callers cannot inspect another traveler's journey. Direct runner disconnects or timeouts must leave background execution running. Reconnecting with an acknowledged cursor must avoid duplicate event logs while replaying unacknowledged messages. Additionally, `PROPOSAL_PUBLISHED` is a graph milestone, not the terminal execution event. Readers must continue draining until the parent execution commits its final outcome (`EXECUTION_SUCCEEDED`, `EXECUTION_PARTIAL`, `EXECUTION_FAILED`, or `JOB_CANCELLED`).
3. Research coordination and replanning questions: Slices 2 and 3 introduce parallel research tasks and event triggered rerouting. The exact probe budget rules for local clusters versus transit legs, restaurant classification heuristics, and replan temporal intersection thresholds must be recorded as explicit design questions. Furthermore, commit ba18fb3f updated the historical verification record in `backend/scripts/rerouting_verification_result.json` to reflect live Valhalla test runs on port 8003. That artifact change is historical test evidence and remains separate from the Slice 1 code contracts.

## Requirements

**User stories**:
- As a traveler running the direct Python pipeline, I want real time progress milestones and verified place discoveries streamed to my terminal so that I can see useful findings before final publication.
- As a traveler disconnected from a running session, I want to reconnect using an acknowledged event cursor so that I see missed updates without receiving duplicate logs or restarting completed work.
- As a platform security engineer, I want event queries scoped strictly to the execution owner so that unauthorized callers cannot read other travelers' timeline events.
- As an engineer running research, I want independent queries for venues, dining, hidden places, road safety, and corridor weather to run in parallel so that slow optional queries never stall mandatory itinerary generation.
- As a traveler on the road, I want verified road closures intersecting my remaining route to trigger an automated replan or prompt me for input so that I avoid impassable roads.

**Acceptance criteria**:
- **AC-19 (Durable progress streaming and pause resume)**:
  - Event queries require an authorized `owner_id`. If the caller does not match `ExecutionModel.owner_id`, the system raises `ExecutionOwnerMismatchError` (or `PermissionError`) and denies access.
  - Event sequence allocation uses a single PostgreSQL transaction scoped advisory lock: `SELECT pg_advisory_xact_lock(hashtext('job_events:' || :execution_id::text))`. This serializes sequence generation per execution without acquiring table level row locks on `executions` or `tasks`, eliminating deadlocks across all existing producers.
  - The direct runner consumes a cursor based event reader over `job_events`. The reader maintains an `acknowledged_cursor` tracking successfully processed events. On reconnect, the reader requests `sequence > acknowledged_cursor`. Replay is idempotent, and reader disconnect or timeout leaves the background job running.
  - `PROPOSAL_PUBLISHED` is treated as a major milestone. The reader continues draining subsequent events until a true terminal execution outcome (`EXECUTION_SUCCEEDED`, `EXECUTION_PARTIAL`, `EXECUTION_FAILED`, `JOB_CANCELLED`) is received.
  - When attaching to an already finished execution, the reader queries from the provided cursor, replays all historical milestones up to the terminal outcome, and terminates without blocking.
  - Safe committed progress distinguishes raw `OBSERVATIONS_COLLECTED` from `CANDIDATES_VERIFIED`. Raw excerpts are never presented as verified travel facts.
  - Progress metrics are tracked and logged separately: time to first useful event ($T_{\text{first}} < 2.0$ seconds), longest silent gap ($G_{\text{silent}} < 3.0$ seconds), and total runtime ($T_{\text{total}}$).
- **AC-20 (Independent research and coordination)**:
  - The orchestrator dispatches independent research tasks concurrently for venue hours, dining specialties, hidden places, corridor road advisories, and early corridor weather.
  - Stop time weather forecasts remain deferred until route stop arrival timestamps exist.
  - Slow optional workers enforce strict task deadlines (at most 45 seconds). When an optional task reaches timeout, the pipeline drops the slow query with an explicit diagnostic and publishes verified mandatory results on time.
  - Fallback probe budgets for route solving remain partitioned so local destination clusters never consume inter city fallback probes. Dining venues are classified as restaurants and excluded from mandatory sightseeing attraction stops.
- **AC-21 (Event triggered replanning)**:
  - The replan engine ingests verified road and weather restrictions, checks spatial intersection with remaining uncompleted route legs, and verifies temporal overlap with estimated traversal hours. Stale or expired notices are ignored.
  - If a detour adds at most 30 minutes and drops zero mandatory stops, the system adopts route version N+1 automatically.
  - If a detour drops a mandatory stop or adds over 60 minutes, the pipeline pauses in `WAITING_USER` for traveler direction.
  - Inescapable closures fail closed with status `INFEASIBLE`, zero fabricated legs, and explicit diagnostic reasons.

## Decision

We update Slice 1 to establish durable progress streaming, owner scoped event security, explicit cursor acknowledgment, and a deadlock safe advisory lock rule for sequence allocation. We treat `PROPOSAL_PUBLISHED` as a progress milestone that drains through final execution completion. We record open design questions for Slices 2 and 3 and document the historical test artifact update separately.

**Implementation skills**: None (core orchestrator and route optimizer architecture).

## Feature design

### 1. Existing event trace and transaction ownership

We pin all existing event producers, their database transaction contexts, and their exact event names across the repository:

| Producer component | Transaction owner | Pinned event type | Transaction scope and state changes |
|---|---|---|---|
| `TripPlanningService.start_planning` (via `idempotency.py`) | API caller session | `JOB_ACCEPTED` | Inserts `ExecutionModel(status='PENDING')`, `IdempotencyRecordModel`, `OutboxEventModel(kind='EXECUTION_START')`. |
| `GraphRunnerService.handle_execution_start` Phase 1 | Runner session transaction | `EXECUTION_STARTED` | Acquires `with_for_update()` on `ExecutionModel`, sets `status='RUNNING'`, updates lease token and lease expiry. |
| `GraphRunnerService.handle_execution_start` Phase 3 | Runner session transaction | `TASKS_DISPATCHED` | Inserts `TaskModel` rows, stages `TASK_DISPATCH` outbox records, sets `ExecutionModel.status='WAITING_TASKS'`. |
| `GraphRunnerService.handle_execution_start` Phase 3 | Runner session transaction | `QUESTION_ASKED` | Inserts `TravelerQuestionModel`, flushes checkpointer, sets `ExecutionModel.status='WAITING_USER'`, releases lease. |
| `GraphRunnerService.handle_execution_start` Phase 3 | Runner session transaction | `EXECUTION_SUCCEEDED` / `EXECUTION_PARTIAL` / `EXECUTION_FAILED` | Updates `ExecutionModel.status` to terminal state, flushes checkpointer. |
| `GraphRunnerService.handle_execution_resume` Phase 1 | Runner session transaction | `EXECUTION_RESUMING` | Acquires `with_for_update()` on `ExecutionModel`, refreshes runner lease. |
| `TravelerAnswerService.submit_answer` | HITL service session transaction | `QUESTION_ANSWERED` | Acquires `with_for_update()` on `TravelerQuestionModel`, `ExecutionModel`, and `TripModel`. Updates question to `ANSWERED`, advances `ExecutionModel.context_version`, creates `TripVersionModel`, flushes checkpointer, stages `EXECUTION_RESUME`. |
| `WorkerFencingService.complete_task` | Worker session transaction | `TASK_COMPLETED` | Updates `TaskModel(status='COMPLETED')`, inserts `CompletionReceiptModel`, updates `WorkerResultModel`, stages outbox completion event. |
| `WorkerFencingService.fail_task` | Worker session transaction | `TASK_FAILED` | Updates `TaskModel(status='FAILED')`, records error, stages outbox event. |
| `RouteOptimizerWorkerService.execute_task` | Worker session transaction | `ROUTE_OPTIMIZED` | Inserts `RouteModel` in `routes` table, completes task under fencing. |
| `CompletionReconciliationService.reconcile_task_event` | Reconciler session transaction | `GRAPH_RESUMED` | Locks `ExecutionModel` with `with_for_update()`, updates `CompletionReceiptModel.reconciled_at`, updates checkpointer, stages `EXECUTION_RESUME`. |
| `publish_proposal_node` in `trip_planner/graph.py` | Node session transaction | `PROPOSAL_SUPERSEDED` | Triggered when `trip.current_version != expected_version`. Sets execution superseded. |
| `publish_proposal_node` in `trip_planner/graph.py` | Node session transaction | `PROPOSAL_PUBLISHED` | Acquires `SELECT FOR UPDATE` on `trips`, inserts `ProposalModel`, updates `TripModel` current route and itinerary. |
| `CancellationService.cancel_execution` | Cancellation session transaction | `JOB_CANCELLED` | Locks `ExecutionModel`, sets `status='CANCELLED'`, cancels pending tasks. |
| `TaskRecoveryService.recover_expired_leases` | Recovery session transaction | `EXECUTION_LEASE_RECOVERED` / `EXECUTION_FAILED` | Resets expired runner leases or fails executions exceeding retry limits. |

### 2. Sequence allocation lock rule

To guarantee strictly monotonic sequence numbering without unique constraint collisions or database deadlocks, `job_events.py` uses a transaction scoped advisory lock on the execution identifier.

#### Lock order trace and hazard of row locking `ExecutionModel`
In `fencing.py`, worker operations (`claim_task`, `complete_task`, `fail_task`) consistently lock `ExecutionModel` first and `TaskModel` second. Similarly, `reconciliation.py` locks `ExecutionModel` first then `TaskModel`.

However, other event producers across the codebase lock different root entities first:
- `publish_proposal_node` in `trip_planner/graph.py` acquires `SELECT FOR UPDATE` on `trips` before reading `executions`.
- `idempotency.py` inserts `idempotency_records` before inserting `executions`.
- `route_optimizer/service.py` completes tasks and saves routes in `routes` before recording `ROUTE_OPTIMIZED`.

If `record_job_event` were to acquire a row lock on `ExecutionModel` via `SELECT FOR UPDATE`, transactions touching `trips` or `idempotency_records` would risk deadlock cycles against transactions locking `ExecutionModel` first. Furthermore, re locking `ExecutionModel` within transactions that already hold it adds unnecessary lock acquisition overhead.

#### Safe advisory lock rule
PostgreSQL provides 64 bit advisory locks that live for the duration of the transaction (`pg_advisory_xact_lock`). Because no producer acquires advisory locks on table rows, this lock serializes event sequence allocation per execution without colliding with table row locks:

```python
async def record_job_event(
    session: AsyncSession,
    *,
    execution_id: uuid.UUID,
    event_type: str,
    safe_payload: dict[str, Any] | None = None,
) -> JobEventModel:
    # 1. Acquire transaction scoped advisory lock for this execution
    lock_expr = sa.text("SELECT pg_advisory_xact_lock(hashtext('job_events:' || :exec_id))")
    await session.execute(lock_expr, {"exec_id": str(execution_id)})

    # 2. Allocate strictly monotonic sequence
    seq_stmt = select(sa.func.coalesce(sa.func.max(JobEventModel.sequence), 0) + 1).where(
        JobEventModel.execution_id == execution_id
    )
    next_seq = (await session.execute(seq_stmt)).scalar() or 1

    # 3. Insert event
    event = JobEventModel(
        id=uuid.uuid4(),
        execution_id=execution_id,
        sequence=next_seq,
        event_type=event_type,
        safe_payload=safe_payload or {},
        timestamp=datetime.now(UTC),
    )
    session.add(event)
    await session.flush()
    return event
```

This rule is fully compatible with every producer listed in the event trace table.

---

### 3. Owner scoped reads, cursor acknowledgment, and stream lifecycle

#### Owner scoped event queries
Reading events requires verifying tenant ownership. The repository function `get_job_events` joins with `ExecutionModel` to validate ownership:

```python
async def get_job_events(
    session: AsyncSession,
    *,
    execution_id: uuid.UUID,
    owner_id: uuid.UUID,
    cursor: int | None = None,
    limit: int = 50,
) -> tuple[list[JobEventModel], int | None]:
    # 1. Verify owner authorization
    exec_stmt = select(ExecutionModel.owner_id).where(ExecutionModel.id == execution_id)
    real_owner = (await session.execute(exec_stmt)).scalar_one_or_none()
    if real_owner is None:
        raise ExecutionNotFoundError(f"Execution {execution_id} not found")
    if real_owner != owner_id:
        raise ExecutionOwnerMismatchError(
            f"Caller {owner_id} is not authorized to read events for execution {execution_id}"
        )

    # 2. Paginated cursor fetch
    clamped_limit = max(1, min(limit, 100))
    stmt = (
        select(JobEventModel)
        .where(JobEventModel.execution_id == execution_id)
    )
    if cursor is not None:
        stmt = stmt.where(JobEventModel.sequence > cursor)
    stmt = stmt.order_by(JobEventModel.sequence.asc()).limit(clamped_limit + 1)

    rows = list((await session.execute(stmt)).scalars().all())
    if len(rows) > clamped_limit:
        events = rows[:clamped_limit]
        next_cursor = events[-1].sequence
    else:
        events = rows
        next_cursor = None

    return events, next_cursor
```

#### Cursor acknowledgment, disconnect tolerance, and process exit guarantees
The direct Python reader tracks two distinct cursor pointers:
- `delivered_cursor`: the highest sequence yielded to the local caller.
- `acknowledged_cursor`: the highest sequence confirmed processed by the caller.

We distinguish reader termination from runner process termination:
- **Reader disconnect or timeout**: If the reader task disconnects, crashes, cancels, or times out, it releases local memory. Because the reader holds zero database write transactions or row locks, reader termination leaves the background execution, worker consumers, and transactional outbox relay running undisturbed in PostgreSQL. The reader can reconnect at any time using `start_cursor = acknowledged_cursor`.
- **Process exit guarantees**: If the in process runner and relay process itself exits (e.g. process termination), in process task consumers halt. Any task claimed by an in process consumer remains in status `CLAIMED` until its `lease_expiry` passes, after which `TaskRecoveryService` recovers the lease when the process restarts. When independent external workers execute tasks, terminating the direct runner process does not stop the external workers: they finish their work, persist results, and outbox reconciliation resumes once the runner or relay restarts.
- **Replay semantics**: On reconnection, the reader passes `start_cursor = acknowledged_cursor`. Any events delivered but unacknowledged before disconnect replay safely. Events with `sequence <= acknowledged_cursor` are never re delivered.

#### Terminal completion and draining
`PROPOSAL_PUBLISHED` is emitted by `publish_proposal_node` inside LangGraph when the proposal is committed to the database. Following this milestone, LangGraph exits to `END`, and `GraphRunnerService` commits `ExecutionModel.status = 'SUCCEEDED'` (or `PARTIAL`) alongside event `EXECUTION_SUCCEEDED` (or `EXECUTION_PARTIAL`).

The reader treats `PROPOSAL_PUBLISHED` as a major progress milestone and continues draining events until it encounters a true terminal outcome (`EXECUTION_SUCCEEDED`, `EXECUTION_PARTIAL`, `EXECUTION_FAILED`, `JOB_CANCELLED`):

```python
TERMINAL_EVENT_TYPES = {
    "EXECUTION_SUCCEEDED",
    "EXECUTION_PARTIAL",
    "EXECUTION_FAILED",
    "JOB_CANCELLED",
}

async def stream_job_events(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    execution_id: uuid.UUID,
    owner_id: uuid.UUID,
    start_cursor: int = 0,
    poll_interval_seconds: float = 0.3,
    timeout_seconds: float = 180.0,
) -> AsyncIterator[JobEventModel]:
    cursor = start_cursor
    deadline = time.monotonic() + timeout_seconds

    while time.monotonic() < deadline:
        async with session_factory() as session:
            events, _ = await get_job_events(
                session,
                execution_id=execution_id,
                owner_id=owner_id,
                cursor=cursor,
                limit=50,
            )

        for evt in events:
            cursor = evt.sequence
            yield evt
            if evt.event_type in TERMINAL_EVENT_TYPES:
                return

        await asyncio.sleep(poll_interval_seconds)
```

Terminal attachment rules:
- If a reader attaches to an execution that has already completed and `start_cursor` is behind the terminal event, it fetches all events from `cursor` up to the terminal event, yields each historical milestone immediately, and terminates cleanly without blocking.
- If a reader attaches to an execution that has already completed and `start_cursor` is already at or past the terminal event (zero unread events exist), the reader exits immediately without yielding any events and without blocking.

---

### 4. Safe committed progress and labeling

The pipeline streams distinct progress events that differentiate raw collected excerpts from verified place facts:

| Milestone event | Emitted by | Status / Category | Safe payload contents |
|---|---|---|---|
| `RESEARCH_DISPATCHED` | Graph runner | Progress | `categories: list[str]`, `query_count: int`, `destinations: list[str]` |
| `OBSERVATIONS_COLLECTED` | Evidence worker | Raw evidence | `source_domain: str`, `observation_count: int`, `canonical_urls: list[str]`. Labeled explicitly as unverified observations. |
| `CANDIDATES_VERIFIED` | Eligibility gate | Verified facts | `verified_count: int`, `candidates: list[dict]` with `place_id`, `name`, `verification_status` (`VERIFIED_HOURS` or `HOURS_ASSUMED`). |
| `BROWSER_ESCALATION_QUEUED` | Decision router | Progress | `target_url: str`, `reason: str` (e.g. dynamic opening hours table). |
| `BROWSER_EVIDENCE_COLLECTED` | Browser worker | Raw evidence | `target_url: str`, `screenshot_ref: str`, `extracted_bytes: int`. |
| `WAITING_USER` | Graph runner | HITL pause | `question_id: str`, `question_key: str`, `prompt: str`, `validation_rules: dict`. |
| `QUESTION_ANSWERED` | Traveler answer service | HITL resume | `question_id: str`, `context_version: int`. |
| `ROUTE_SOLVING_STARTED` | Graph runner | Progress | `stops_count: int`, `transit_mode: str`. |
| `ROUTE_FALLBACK_PROBED` | Route optimizer | Degraded recovery | `probe_index: int`, `max_probes: int`, `origin: str`, `target: str`, `path_distance_m: float`. |
| `ROUTE_SOLVED` | Route optimizer | Milestone | `route_id: str`, `total_distance_m: float`, `travel_seconds: int`, `stops_count: int`. |
| `PROPOSAL_PUBLISHED` | Proposal publisher | Milestone | `proposal_id: str`, `trip_id: str`, `version: int`. |
| `EXECUTION_SUCCEEDED` | Graph runner | Terminal outcome | `execution_id: str`, `status: "SUCCEEDED"`. |

#### Metric measurement rules
The direct runner instruments three separate performance metrics during streaming:
1. $T_{\text{first}}$ (Time to first useful event): Clocked from initial job dispatch to the receipt of either `WAITING_USER` (when user input is required) or `CANDIDATES_VERIFIED` (when research yields confirmed places). Target is under 2.0 seconds.
2. $G_{\text{silent}}$ (Longest silent gap): Measured as $\max (t_k - t_{k-1})$ across all consecutive streamed events. Emitting `OBSERVATIONS_COLLECTED` and `ROUTE_SOLVING_STARTED` ensures the gap stays under 3.0 seconds during long external calls.
3. $T_{\text{total}}$ (Total runtime): Measured from job inception to the final `EXECUTION_SUCCEEDED` event.

---

### 5. Direct Python acceptance test specification

We specify a direct acceptance test runnable via `pytest` on an isolated loopback PostgreSQL database:

```python
@pytest.mark.asyncio
async def test_slice1_progress_streaming_lifecycle(session_factory):
    """Verifies owner isolation, concurrency locking, rollback safety, and progress streaming."""
    owner_a = uuid.uuid4()
    owner_b = uuid.uuid4()
    service = TripPlanningService()

    # 1. Start execution with draft brief missing travel dates
    brief_data = {
        "origin_name": "Bengaluru",
        "destination_name": "Mysuru",
        "destinations": [{"name": "Mysuru", "stay_days": 1}],
    }
    async with session_factory() as session:
        trip, _ = await service.create_draft_trip(session, owner_id=owner_a, brief=brief_data)
        plan_res = await service.start_planning(session, trip_id=trip.id, owner_id=owner_a, workflow="TRAVEL")
        job_id = uuid.UUID(plan_res["job_id"])
        await session.commit()

    # 2. Verify wrong owner read rejection
    async with session_factory() as session:
        with pytest.raises(ExecutionOwnerMismatchError):
            await get_job_events(session, execution_id=job_id, owner_id=owner_b, cursor=0)

    # 3. Verify rollback visibility
    # A rolled back transaction must not leave visible events or corrupt sequences
    async with session_factory() as session:
        async with session.begin():
            await record_job_event(session, execution_id=job_id, event_type="SPECULATIVE_PROBE")
            await session.rollback()

    async with session_factory() as session:
        events, _ = await get_job_events(session, execution_id=job_id, owner_id=owner_a, cursor=0)
        assert all(e.event_type != "SPECULATIVE_PROBE" for e in events)

    # 4. Verify concurrent writers with advisory locking
    # Multiple simultaneous writers must allocate unique strictly increasing sequences
    async def _concurrent_writer(ev_type: str):
        async with session_factory() as session:
            async with session.begin():
                return await record_job_event(session, execution_id=job_id, event_type=ev_type)

    results = await asyncio.gather(
        _concurrent_writer("CONCURRENT_WORKER_1"),
        _concurrent_writer("CONCURRENT_WORKER_2"),
        _concurrent_writer("CONCURRENT_WORKER_3"),
    )
    assigned_sequences = [r.sequence for r in results]
    assert len(set(assigned_sequences)) == 3, "Advisory lock failed to prevent duplicate sequences"

    # 5. Start relay and stream progress until WAITING_USER
    relay = LocalOutboxRelay(session_factory, target_owner_id=owner_a)
    relay.start()

    streamed_events: list[JobEventModel] = []
    acknowledged_cursor = 0
    t0 = time.monotonic()
    first_useful_time = None
    max_gap = 0.0
    last_time = t0

    async for evt in stream_job_events(session_factory, execution_id=job_id, owner_id=owner_a, start_cursor=0):
        now = time.monotonic()
        gap = now - last_time
        if gap > max_gap:
            max_gap = gap
        last_time = now

        streamed_events.append(evt)
        acknowledged_cursor = evt.sequence

        if evt.event_type == "WAITING_USER" and first_useful_time is None:
            first_useful_time = now - t0
            break

    assert first_useful_time is not None
    assert first_useful_time < 2.0, f"Time to first useful event exceeded 2s: {first_useful_time}"
    assert any(e.event_type == "WAITING_USER" for e in streamed_events)

    # 6. Simulate reader disconnect and reconnect from acknowledged_cursor
    reconnected_stream: list[JobEventModel] = []
    async with session_factory() as session:
        duplicate_check, _ = await get_job_events(
            session, execution_id=job_id, owner_id=owner_a, cursor=acknowledged_cursor, limit=10
        )
        assert len(duplicate_check) == 0, "Reconnect replayed already acknowledged events"

    # 7. Submit traveler answer and resume execution
    async with session_factory() as session:
        state = await service.get_job_state(session, job_id=job_id, owner_id=owner_a)
        q_id = uuid.UUID(state["pending_questions"][0]["id"])
        sub_res = await service.submit_answer(
            session,
            job_id=job_id,
            question_id=q_id,
            owner_id=owner_a,
            answer={"start_date": "2026-12-05", "end_date": "2026-12-06"},
            expected_context_version=1,
        )
        await session.commit()
    assert sub_res.status == "ANSWERED"

    # 8. Stream resumed execution, verifying PROPOSAL_PUBLISHED and draining to EXECUTION_SUCCEEDED
    seen_milestone = False
    async for evt in stream_job_events(
        session_factory, execution_id=job_id, owner_id=owner_a, start_cursor=acknowledged_cursor
    ):
        reconnected_stream.append(evt)
        if evt.event_type == "PROPOSAL_PUBLISHED":
            seen_milestone = True
        if evt.event_type == "EXECUTION_SUCCEEDED":
            break

    relay.stop()

    assert seen_milestone is True, "Stream missed PROPOSAL_PUBLISHED milestone"
    assert reconnected_stream[-1].event_type == "EXECUTION_SUCCEEDED", "Stream failed to drain to EXECUTION_SUCCEEDED"

    # 9. Verify attach after completion
    async with session_factory() as session:
        completed_events, _ = await get_job_events(
            session, execution_id=job_id, owner_id=owner_a, cursor=0, limit=100
        )
        assert len(completed_events) > 0
        assert completed_events[-1].event_type == "EXECUTION_SUCCEEDED"
```

---

### 6. Open design questions for Slices 2 and 3

We record the following technical questions to settle during Slices 2 and 3 architecture:

#### Slice 2: Independent research and coordination (Settled in Slice 2)
1. Probe budget partition boundary:
   - Settled in Slice 2 regression closure. Restored durable 3 attempt fallback cap per execution. Local destination cluster legs under 50 kilometers from the destination centroid are marked `is_local_cluster_leg=True` and bypass the probe fallback budget debit while strictly enforcing lease fencing, with calls accounted under `local_hydration`. Inter city transit legs reserve up to the durable cap of 3 attempts per job.
2. Restaurant classification multi signal weights:
   - Settled in Slice 2 implementation. Candidate venues containing regional dining keywords in name or notes are classified as `PlaceCategory.DINING` and routed to editorial dining recommendations, preventing schedule pollution in sightseeing stops.
3. Advisory closure filtering:
   - Settled in Slice 2 regression closure. `ClosureAvoidanceService.extract_valhalla_exclude_polygons` enforces trip departure time filtering to ignore expired restrictions. Verified active closures constrain route solving; missing, expired, or unverified notices produce `ADVISORY_UNKNOWN` without hard exclusion.

#### Slice 3: Event-triggered replanning
1. Temporal buffer window for closure intersection:
   - What buffer window around estimated arrival time should trigger an intersection? If traveler arrival is predicted at 14:00 IST, does a road closure active until 13:30 IST trigger a precautionary detour? We recommend a 60 minute safety buffer.
2. Traveler interaction escalation thresholds:
   - Under what exact delay threshold should the system adopt a detour automatically versus prompting the traveler? We recommend automatic adoption when delay is under 30 minutes with zero dropped mandatory stops, and prompting the traveler when delay exceeds 60 minutes or requires skipping a must visit venue.
3. Telemetry contract:
   - Where should `detection_delay_ms` and `replan_latency_ms` be logged? We recommend writing them into `routes.diagnostics` and emitting a `ROUTE_REPLANNED` job event with safe payload metadata.

---

### 7. Historical rerouting artifact note

Commit ba18fb3f updated `backend/scripts/rerouting_verification_result.json` to record live Valhalla verification results on test port 8003. That update documents:
- Baseline route generation connecting Victoria Memorial, Indian Museum, and Howrah Station.
- Explicit detour replanning around a synthetic road closure polygon on Leg 1, proving avoidance (`detour_avoids_closure: true`).
- Inescapable closure verification enclosing Howrah Station, proving fail closed safety with `RouteStatus.INFEASIBLE` and zero fabricated legs.

That file represents recorded historical test execution output. It is completely separate from the Slice 1 progress streaming and sequence allocation contracts defined in this specification.

---

## Build plan

1. Slice 1: Durable progress streaming and pause resume (Completed and verified)
   - [x] Task 1.1: Add advisory lock sequence allocation in `backend/src/functions/orchestrator/execution/job_events.py`.
   - [x] Task 1.2: Add owner validation to `get_job_events` in `backend/src/functions/orchestrator/execution/job_events.py`.
   - [x] Task 1.3: Implement `stream_job_events` with cursor acknowledgment and terminal draining in `job_events.py`.
   - [x] Task 1.4: Update `backend/scripts/run_hitl_pipeline.py` to stream milestones, handle disconnects, and report $T_{\text{first}}$, $G_{\text{silent}}$, and $T_{\text{total}}$.
   - [x] Task 1.5: Write unit and integration acceptance tests in `backend/tests/integration/test_durable_progress_streaming.py`.

2. Slice 2: Independent research and coordination (Completed and verified)
   - [x] Task 2.1: Define parallel research task schemas with explicit deadline ceilings.
   - [x] Task 2.2: Refactor `route_evidence_decision_node` to fan out independent tasks (`attractions_hours`, `dining`, `lodging`, `advisory`, `hidden_places`, `corridor_weather`).
   - [x] Task 2.3: Implement bounded wait and timeout handling in `reconciliation.py` to drop slow optional queries with honest coverage gaps while failing fast on required worker failures.
   - [x] Task 2.4: Add fallback probe budget partitioning in `route_optimizer/service.py` with 50 km cluster exemption under lease fencing, restored durable 3 attempt fallback cap, bounded local hydration tracking, and departure time closure filtering.
   - [x] Task 2.5: Implement multi signal restaurant classification in place candidate extraction and graph ingestion.
   - [x] Task 2.6: Write acceptance tests in `backend/tests/integration/test_parallel_research_coordination.py`.
   - Benchmark verification: Mysuru brief runtime reduced from 26,403.66 ms (Slice 1 sequential) to 8,100.87 ms (Slice 2 regression closure), achieving 69.3% end to end latency reduction with 4 concurrent research tasks and 34 passing integration tests.

3. Slice 3: Event triggered replanning (Completed and verified)
   - [x] Task 3.1: Build spatiotemporal intersection matching in `route_optimizer/closures.py` (`ClosureAvoidanceService.match_restriction_to_route`).
   - [x] Task 3.2: Implement `EventTriggeredReplanService` with automatic adoption, traveler approval gates, and canonical pessimistic locking.
   - [x] Task 3.3: Instrument replan latency and detection delay telemetry, emitting Slice 1 milestones through `stream_job_events`.
   - [x] Task 3.4: Write PostgreSQL integration acceptance tests in `backend/tests/integration/test_event_triggered_replanning.py` (8 passed).
   - [x] Task 3.5: Record direct Python trace artifact in `backend/scripts/event_replan_trace_result.json` (detection delay 900.0s, computation 10.0s, 7 streamed events, approval activated).

## Consequences

- Direct Python runs provide immediate, transparent feedback without waiting for API or frontend components.
- Reader disconnects and network interruptions become safe, non destructive events.
- Advisory locking eliminates event sequence collisions across parallel workers without deadlocking table row locks.
- Owner validation protects timeline data from cross tenant inspection.
- Treating `PROPOSAL_PUBLISHED` as a milestone ensures the reader drains through final execution outcomes.
- Negative consequence: Advisory locks require database connection persistence during the insert transaction, slightly increasing transaction hold time during high concurrency bursts.

## Rationale

See [rationale.md](rationale.md) for overarching context and provider trade offs. Inline rationale:
Tightening Slice 1 before implementation prevents subtle concurrency bugs from entering the code. Tracing every existing producer revealed that row locking `ExecutionModel` inside `record_job_event` would produce deadlocks with worker fencing. Adopting PostgreSQL transaction scoped advisory locks solves sequence allocation cleanly across all producers. Ensuring owner scoped reads, cursor acknowledgment, and distinct milestone draining guarantees that the direct Python runner operates as a robust, production grade foundation before any web API or frontend is built.
