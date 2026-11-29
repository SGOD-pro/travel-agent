# 0007. Raw Python Execution Pipeline Redesign

**Parent umbrella**: [0007. Trip Planner End to End Execution](index.md)
**Date**: 2026-11-30

## Summary

This specification redesigns the raw Python execution pipeline for the travel planner before adding API endpoints or frontend screens. It establishes durable progress streaming with a cursor based event reader, independent parallel research tasks with slow worker boundaries, and event triggered route replanning. It reuses existing PostgreSQL tables and LangGraph checkpoints without creating duplicate state stores. The design guarantees that travelers receive real time milestones, completed work is never repeated, and road closures update itineraries safely.

## Context

The travel planning pipeline at commit 6967de7d coordinates brief parsing, place discovery, evidence gathering, route solving, weather checks, and proposal publication. The direct Python runner (`backend/scripts/run_hitl_pipeline.py`) currently polls coarse job status every second. It displays no intermediate progress while research workers or route solvers run in the background.

Three architectural gaps limit the current execution pipeline:
1. Progress visibility and connection recovery: When a job runs, the direct runner waits in silence for long periods. If the terminal process disconnects, the traveler cannot inspect what happened or resume progress streaming cleanly. Event sequence allocation in `job_events.py` also lacks concurrency serialization under simultaneous worker writes.
2. Research serialisation and slow workers: Research tasks currently run sequentially or through a single bundled query step. Tasks for venue hours, dining, regional gems, road advisories, and corridor weather can run in parallel, but need clear coordination. Without explicit deadline boundaries, a slow optional worker (such as deep browser scraping for an offbeat spot) delays final itinerary publication. Stop time weather forecasts also require solved arrival times, whereas broad corridor weather does not.
3. Mid trip replan triggers: The route replan engine (`RouteReplanService`) supports freezing completed stops and detouring around road closures, but operates only through explicit caller invocation. No background detection matches incoming road or weather notices against upcoming travel legs, checks temporal overlap, or asks the traveler when a detour causes heavy delay.

## Requirements

**User stories**:
- As a traveler running the direct Python pipeline, I want real time progress milestones and verified place discoveries streamed to my terminal so that I can see useful findings before final publication.
- As a traveler disconnected from a running session, I want to reconnect using an event cursor so that I see missed updates without receiving duplicate logs or restarting completed work.
- As an engineer running research, I want independent queries for venues, dining, hidden places, road safety, and corridor weather to run in parallel so that slow optional queries never stall mandatory itinerary generation.
- As a traveler on the road, I want verified road closures intersecting my remaining route to trigger an automated replan or prompt me for input so that I avoid impassable roads.

**Acceptance criteria**:
- **AC-19 (Durable progress streaming and pause/resume)**: The direct Python runner consumes a cursor based event reader over `job_events` using monotonic sequence numbers. It streams milestones including research started, partial discoveries, user pause prompts, browser evidence escalation, route solving probes, and terminal outcomes. Event ordering under concurrent writes is serialized by parent execution row locks. State transitions, traveler questions, and checkpoint flushes commit atomically in single database transactions. Reconnecting with a cursor delivers only unseen events without duplicates or state corruption.
- **AC-20 (Independent research and coordination)**: The orchestrator dispatches independent research tasks concurrently for venue hours, dining specialties, hidden places, corridor road advisories, and early corridor weather. Stop time weather forecasts remain deferred until route stop arrival timestamps exist. Slow optional workers enforce strict task deadlines (at most 45 seconds). When an optional task reaches timeout, the pipeline drops the slow query with an explicit diagnostic and publishes verified mandatory results on time. Fallback probe budgets for route solving remain partitioned so local destination clusters never consume inter city fallback probes. Dining venues are classified as restaurants and excluded from mandatory sightseeing attraction stops.
- **AC-21 (Event triggered replanning)**: The replan engine ingests verified road and weather restrictions, checks spatial intersection with remaining uncompleted route legs, and verifies temporal overlap with estimated traversal hours. Stale or expired notices are ignored. If a detour adds at most 30 minutes and drops zero mandatory stops, the system adopts route version N+1 automatically. If a detour drops a mandatory stop or adds over 60 minutes, the pipeline pauses in `WAITING_USER` for traveler direction. Inescapable closures fail closed with status `INFEASIBLE`, zero fabricated legs, and explicit diagnostic reasons.

## Decision

We adopt a three slice architectural enhancement to the raw Python execution pipeline:
1. Slice 1: Implement a cursor based streaming reader in the direct runner that queries `job_events` by monotonic sequence, streams partial verified places, and maintains atomic state and event commits under parent row locking.
2. Slice 2: Reorganize LangGraph research into parallel task dispatches with explicit required versus optional boundaries, deadline enforcement, corridor weather separation, probe budget isolation, and multi signal restaurant classification.
3. Slice 3: Build an event triggered replan service that evaluates spatiotemporal intersection between active restrictions and upcoming route legs, reuses immutable route versions, and routes major schedule disruptions to traveler confirmation.

**Implementation skills**: None (core orchestrator and route optimizer architecture).

## Feature design

### 1. Current execution trace at HEAD (commit 6967de7d)

The existing Python pipeline executes through the following sequence:

1. `backend/scripts/run_hitl_pipeline.py` starts:
   - Validates the local loopback acceptance database connection through `validate_safe_acceptance_database`.
   - Creates a draft trip using `TripPlanningService.create_draft_trip`.
   - Starts planning through `TripPlanningService.start_planning`, inserting an `ExecutionModel` in status `PENDING` and staging an `EXECUTION_START` outbox event.
2. `LocalOutboxRelay` background loop:
   - Polls `OutboxEventModel` where `delivered_at` is null every 300 milliseconds.
   - Dispatches `EXECUTION_START` to `GraphRunnerService.handle_execution_start`.
3. `GraphRunnerService.handle_execution_start`:
   - Phase 1: Acquires a database lock on `ExecutionModel` using `with_for_update()`, updates status to `RUNNING`, sets a runner lease token, and records `EXECUTION_STARTED` in `job_events`.
   - Phase 2: Compiles `TripPlanningGraph` with `TransactionBoundCheckpointer`. Invokes LangGraph.
   - Node `parse_and_validate_brief_node`: Detects missing travel dates. Persists a row in `traveler_questions` with question key `travel_dates` and status `PENDING`. Returns status `WAITING_USER`.
   - Conditional routing directs execution to node `AWAIT_USER_INPUT`, where LangGraph interrupts.
   - Phase 3: `_apply_graph_outcome` flushes checkpointer writes, sets `ExecutionModel.status = 'WAITING_USER'`, releases the runner lease, and records `QUESTION_ASKED` in `job_events`.
4. Direct runner interaction:
   - Runner polls `TripPlanningService.get_job_state` every 1.0 second.
   - Observes status `WAITING_USER`. Displays prompt and date constraints on the terminal.
   - Collects traveler answer (such as `2026-12-05` to `2026-12-06`).
   - Calls `TripPlanningService.submit_answer` which routes to `TravelerAnswerService.submit_answer`.
5. `TravelerAnswerService.submit_answer`:
   - Locks `TravelerQuestionModel` and `ExecutionModel` using `with_for_update()`.
   - Validates date format and logic (`start_date <= end_date`).
   - Updates question status to `ANSWERED`.
   - Increments `ExecutionModel.context_version`.
   - Increments `TripModel.current_version` and records a new `TripVersionModel`.
   - Updates LangGraph checkpointer thread state with the complete brief and clears `pending_question`.
   - Records `QUESTION_ANSWERED` in `job_events`.
   - Stages an `EXECUTION_RESUME` outbox event.
6. Execution resumption and task execution:
   - `LocalOutboxRelay` picks up `EXECUTION_RESUME` and calls `GraphRunnerService.handle_execution_resume`.
   - Graph resumes from `AWAIT_USER_INPUT` and advances to `DISCOVER_CANDIDATES`.
   - Node `discover_candidates_node` invokes the LLM client port to generate place proposals.
   - Node `route_evidence_decision_node` evaluates evidence requirements and stages a single evidence collection task.
   - Graph interrupts at `AWAIT_EVIDENCE_RESULTS`. Runner Phase 3 commits `TaskModel` and stages `TASK_DISPATCH`.
   - `LocalOutboxRelay` routes task to `evidence_collector_consumer.process_record`. Search executes and records observations in `source_observations`. Task completes.
   - `CompletionReconciliationService.reconcile_task_event` applies results to the checkpointer and emits `EXECUTION_RESUME`.
   - Graph resumes through `EVALUATE_CANDIDATES`, `RANK_CANDIDATES`, and `DISPATCH_ROUTE_OPTIMIZER`.
   - Optimizer task runs through `route_optimizer_consumer.process_record` on Valhalla and OR Tools, saving the route to `routes`.
   - Graph resumes through `CONSUME_ROUTE_RESULT`, `FETCH_WEATHER`, `COMPUTE_BUDGET`, `SYNTHESIZE_PROPOSAL`, and `PUBLISH_PROPOSAL`.
   - `PUBLISH_PROPOSAL` acquires a pessimistic row lock on `trips`, writes the proposal, sets execution status to `SUCCEEDED`, and records `EXECUTION_SUCCEEDED`.
   - Direct runner finishes polling and outputs the complete itinerary.

---

### 2. Slice 1: Durable progress streaming and pause/resume

#### Cursor based event reader
The runner reads timeline records directly from `job_events` using sequence cursors rather than polling coarse job status strings.

```python
async def stream_job_events(
    session_factory: async_sessionmaker[AsyncSession],
    execution_id: uuid.UUID,
    *,
    start_cursor: int = 0,
    poll_interval_seconds: float = 0.4,
    timeout_seconds: float = 180.0,
) -> AsyncIterator[JobEventModel]:
    cursor = start_cursor
    deadline = time.monotonic() + timeout_seconds
    terminal_types = {
        "EXECUTION_SUCCEEDED",
        "EXECUTION_FAILED",
        "EXECUTION_CANCELLED",
        "EXECUTION_SUPERSEDED",
        "PROPOSAL_PUBLISHED",
    }
    while time.monotonic() < deadline:
        async with session_factory() as session:
            stmt = (
                select(JobEventModel)
                .where(
                    JobEventModel.execution_id == execution_id,
                    JobEventModel.sequence > cursor,
                )
                .order_by(JobEventModel.sequence.asc())
                .limit(50)
            )
            events = list((await session.execute(stmt)).scalars().all())

        for evt in events:
            cursor = evt.sequence
            yield evt
            if evt.event_type in terminal_types:
                return

        await asyncio.sleep(poll_interval_seconds)
```

#### Event hierarchy and streamed milestones
The pipeline emits typed events during execution:

| Event type | Payload contents | When emitted |
|---|---|---|
| `EXECUTION_STARTED` | `status: RUNNING`, `workflow` | Graph runner acquires lease |
| `WAITING_USER` | `question_id`, `question_key`, `prompt`, `validation_rules` | Brief parser detects missing dates or user choice |
| `QUESTION_ANSWERED` | `question_id`, `context_version` | Traveler submits typed answer |
| `RESEARCH_STARTED` | `categories`, `destinations`, `planned_query_count` | Query planner issues search batch |
| `RESEARCH_PARTIAL_RESULT` | `category`, `places_count`, `sample_names`, `provenance_links` | Collector reconciles candidate observations |
| `BROWSER_EVIDENCE_PENDING` | `target_url`, `reason` | Complex table or dynamic schedule escalates to browser |
| `RESEARCH_COMPLETED` | `total_places`, `verified_places`, `uncovered_destinations` | Evidence gate evaluation completes |
| `ROUTE_SOLVING_STARTED` | `mandatory_stops`, `optional_pois`, `mode` | Optimizer task dispatched |
| `ROUTE_SOLVING_FALLBACK` | `attempt`, `max_attempts`, `origin`, `target` | Matrix error 154 triggers point to point route probe |
| `ROUTE_SOLVED` | `route_id`, `distance_m`, `travel_seconds`, `stops_count` | Optimizer completes feasible route |
| `WEATHER_FETCHED` | `status`, `forecast_points`, `monsoon_risk` | Open Meteo forecast checks finish |
| `BUDGET_COMPUTED` | `quoted_total`, `estimated_total`, `unknown_count` | Deterministic budget lines classified |
| `PROPOSAL_PUBLISHED` | `proposal_id`, `trip_id`, `status` | Atomic proposal transaction commits |

#### Concurrency and atomic commit contracts
1. Sequence allocation ownership:
   `JobEventModel.sequence` must increment monotonically without duplicate key collisions. Under concurrent writes (such as parallel workers recording progress and outbox relays updating receipts), transactions recording events acquire a row lock on the parent `ExecutionModel` using `SELECT FOR UPDATE` or acquire a transaction scoped advisory lock on `execution_id`.
   
   ```sql
   SELECT pg_advisory_xact_lock(hashtext(execution_id::text));
   SELECT COALESCE(MAX(sequence), 0) + 1 FROM job_events WHERE execution_id = :exec_id;
   INSERT INTO job_events (id, execution_id, sequence, event_type, safe_payload, timestamp) ...
   ```

2. Atomic commit boundaries:
   - User pause boundary: Updates `ExecutionModel.status = 'WAITING_USER'`, inserts `TravelerQuestionModel`, writes LangGraph checkpoint, and inserts `JobEventModel(event_type='WAITING_USER')` inside one database transaction.
   - Question answer boundary: Updates `TravelerQuestionModel.status = 'ANSWERED'`, increments `TripModel.current_version`, inserts `TripVersionModel`, increments `ExecutionModel.context_version`, updates checkpointer state, inserts `OutboxEventModel(kind='EXECUTION_RESUME')`, and inserts `JobEventModel(event_type='QUESTION_ANSWERED')` inside one database transaction.
   - Task completion boundary: Updates `TaskModel.status = 'COMPLETED'`, inserts `CompletionReceiptModel`, updates worker result, and inserts `JobEventModel(event_type='TASK_COMPLETED')` inside one database transaction.
   - Publication boundary: Acquires `SELECT FOR UPDATE` on `trips`, inserts `proposals`, updates `ExecutionModel.status = 'SUCCEEDED'`, and inserts `JobEventModel(event_type='PROPOSAL_PUBLISHED')` inside one database transaction.

3. Reconnection, duplicate suppression, and cancellation:
   - When the runner disconnects and reconnects, it supplies `cursor = last_acknowledged_sequence`.
   - The query filters `sequence > cursor`, guaranteeing zero duplicated progress messages.
   - If an execution is cancelled, `ExecutionModel.status = 'CANCELLED'` stops worker claims, writes `EXECUTION_CANCELLED`, and stops reader polling immediately.
   - Events matching older `context_version` values carry their original version in `safe_payload`. The reader displays version indicators to avoid confusing stale historical updates with current context.

4. Performance metrics:
   - Time to first useful event: measured from job inception to the first event providing actionable travel data (either `WAITING_USER` prompt or first `RESEARCH_PARTIAL_RESULT`), target under 2.0 seconds.
   - Longest silent gap: maximum elapsed duration between any two consecutive events during the run, target under 3.0 seconds.
   - End to end runtime: total wall clock duration from brief submission to terminal publication.

---

### 3. Slice 2: Independent research and coordination

#### Task dependency mapping and concurrency matrix
The research phase splits into independent parallel workers and coordinated downstream solvers:

```
[ Brief Validated ]
        |
        +---> [ Task 1: Venues & Operating Hours ] (Required for schedule)
        |
        +---> [ Task 2: Regional Food & Lodging ]   (Optional: dining & price bands)
        |
        +---> [ Task 3: Hidden Gems & Offbeat ]     (Optional: regional suggestions)
        |
        +---> [ Task 4: Corridor Road Advisories ]   (Required for route exclusions)
        |
        +---> [ Task 5: Early Corridor Weather ]     (Optional: broad monsoon warnings)
        |
   [ Barrier Join: Required completed or deadline reached ]
        |
        v
[ Deterministic Eligibility Gate & Ranking ]
        |
        v
[ Dispatch Route Optimizer (Valhalla & OR Tools) ]
        |
        v
[ Route Solved: Stop arrival timestamps known ]
        |
        +---> [ Stop Time Weather Forecast ] (Requires exact stop coordinates & arrival hours)
        |
        v
[ Budget Computation & Synthesis ]
        |
        v
[ Proposal Publication ]
```

#### Task specifications and boundaries

| Task domain | Start condition | Output contract | Required vs optional | Timeout ceiling |
|---|---|---|---|---|
| Venues and hours | Brief validated | `list[PlaceProposal]` with verified or assumed hours | Required for route stops | 30 seconds |
| Food and lodging | Brief validated | `list[DishRecommendation]`, `LodgingEstimate` | Optional (falls back to editorial) | 30 seconds |
| Hidden places | Brief validated | `list[HiddenPlaceRecommendation]` | Optional (falls back to editorial) | 30 seconds |
| Corridor advisories | Brief validated | `list[RestrictionClaim]` with geometry polygons | Required for route safety | 20 seconds |
| Early corridor weather | Brief validated | `CorridorWeatherSummary` (monsoon risk, rainfall) | Optional (general advisory) | 15 seconds |
| Stop time weather | Route solved | `list[StopWeatherForecast]` (hourly arrival conditions) | Optional (honest unavailable tag) | 15 seconds |

#### Slow optional worker policy
Optional workers must never block final publication:
1. Each dispatched research task carries an explicit `deadline_seconds` and maximum attempt ceiling.
2. In `route_evidence_decision_node`, required tasks (must visit venue facts and corridor safety advisories) must complete.
3. If an optional worker (such as deep browser scraping for an offbeat monument or a slow culinary query) exceeds its deadline, the reconciler records a timeout diagnostic:
   `safe_payload: {"warning": "OPTIONAL_RESEARCH_TIMEOUT", "domain": "hidden_places"}`.
4. The candidate eligibility gate evaluates whatever source observations currently exist in `source_observations`. Unverified candidates remain labeled `EDITORIAL_DISCOVERY` and stay outside the route optimizer stops.
5. Publication completes without delaying the traveler.

#### Preservation of regression fixes
1. Hyderabad three probe fallback regression:
   - Problem at commit 6967de7d: When matrix routing between Bengaluru and Hyderabad (> 400 km) failed with error 154, the fallback mechanism used point to point `/route` probes. During leg geometry hydration, local destination cluster legs (< 50 km) were mistakenly treated as fallback probes, exhausting the 3 probe cap and raising HTTP 429.
   - Redesigned contract: The 3 probe fallback budget (`FALLBACK_MAX_PROBES = 3`) is strictly reserved for inter city transit legs where straight line distance exceeds the Valhalla matrix limit (`auto.max_matrix_distance = 400 km`). Local destination cluster legs (within 50 km of destination centroid) are solved via standard local matrix or point to point routing without debiting the fallback probe ledger.
2. Restaurant classification regression:
   - Problem at commit 6967de7d: In the Mysuru itinerary, dining spots (`The Old House` and `The Fisherman's Wharf Mysuru`) were extracted with category `attraction` and scheduled as driving sightseeing stops.
   - Redesigned contract: Candidate place ingestion applies multi signal classification:
     - Check venue name heuristics (contains "restaurant", "cafe", "dhaba", "bhavan", "mess", "house", "wharf").
     - Check cuisine tags and menu indicators in scraped excerpts.
     - Categorize place as `PlaceCategory.DINING`.
     - Places labeled `DINING` populate the proposal dining recommendations and meal windows. They are excluded from mandatory sightseeing attraction stops in OR Tools.

---

### 4. Slice 3: Event-triggered replanning

#### Input sources and freshness validation
The replan listener monitors external advisories:
1. Authoritative sources: State police social feeds, highway authority circulars, Indian Meteorological Department warnings, and traveler delay notifications.
2. Freshness standards:
   - Road closure advisories: maximum age 24 hours from publication.
   - Weather alert polygons: maximum age 6 hours.
   - Notices with `effective_end < current_time` are marked `STALE` and discarded.

#### Spatiotemporal intersection calculation
A road notice must only trigger a replan when it intersects the uncompleted route during the traveler's traversal window:

```python
def should_trigger_replan(
    route: OptimizedRoute,
    completed_stop_ids: set[uuid.UUID],
    restriction: RestrictionClaim,
    current_time: datetime,
) -> tuple[bool, str]:
    if not restriction.is_active or not restriction.is_verified:
        return False, "RESTRICTION_INACTIVE_OR_UNVERIFIED"

    if restriction.effective_end and restriction.effective_end <= current_time:
        return False, "RESTRICTION_EXPIRED"

    restriction_poly = Polygon(restriction.geometry["coordinates"][0])

    # Find upcoming uncompleted legs
    upcoming_legs = [
        leg for leg in route.legs
        if leg.target_stop_id not in completed_stop_ids
    ]
    if not upcoming_legs:
        return False, "ALL_LEGS_COMPLETED"

    # Evaluate each upcoming leg geometry and planned arrival window
    for leg in upcoming_legs:
        leg_line = LineString(leg.geometry["coordinates"])
        if leg_line.intersects(restriction_poly):
            leg_start = leg.planned_departure_at
            leg_end = leg.planned_arrival_at
            # Check temporal intersection
            if restriction.effective_start <= leg_end and (
                restriction.effective_end is None or restriction.effective_end >= leg_start
            ):
                return True, f"INTERSECTS_UPCOMING_LEG_{leg.source_stop_id}_TO_{leg.target_stop_id}"

    return False, "NO_SPATIOTEMPORAL_INTERSECTION"
```

#### Replan triggering authority and traveler interaction
1. Triggering authority:
   - System automated trigger: Ingests verified active road closure intersecting upcoming route legs.
   - Traveler explicit trigger: Traveler reports a flat tire, scenic delay, or route deviation.
2. Traveler interaction gate:
   - Low impact detour: Detour adds at most 30 minutes, increases distance by at most 25 kilometers, and drops zero mandatory stops. The system computes route version N+1, saves it to `routes`, and notifies the traveler via a progress event.
   - High impact detour: Detour adds over 60 minutes, breaches a mandatory visit window (such as reaching a temple or palace after closing time), or requires dropping a must visit place. The system pauses in status `WAITING_USER`, persists a question row in `traveler_questions`, and prompts the traveler for their choice (e.g., skip the stop, delay arrival, or halt).
   - Inescapable closure: Surrounding closure polygon allows no valid detour. The solver returns `RouteStatus.INFEASIBLE`, fabricated legs count is zero, completed stops remain frozen, and an explicit diagnostic is recorded: `"No valid detour found for mandatory stop '<name>'"`.

#### Four test scenarios
1. Affected route: Active closure polygon intersects upcoming highway leg during traversal window. System recalculates detour on live Valhalla, freezes completed stops, increments route version to 2, and logs `replan_latency_ms`.
2. Unrelated or expired notice: Notice is located 80 kilometers away or expired 2 hours ago. System evaluates intersection as false, skips replan, and logs `NO_OP`.
3. Duplicate notice: Incoming notice has identical claim ID or content digest. System deduplicates without triggering recalculation.
4. Inescapable closure: Destination is fully enclosed by an impassable closure polygon. Solver returns `RouteStatus.INFEASIBLE` with zero legs and preserved completed stops, proving fail closed safety.

---

## Direct Python acceptance tests

### Slice 1 acceptance test: Progress streaming and pause/resume

```python
@pytest.mark.asyncio
async def test_slice1_progress_streaming_and_pause_resume(session_factory):
    """Verifies cursor streaming, WAITING_USER pause, resume, and reader disconnect."""
    owner_id = uuid.uuid4()
    service = TripPlanningService()
    brief_data = {
        "origin_name": "Bengaluru",
        "destination_name": "Mysuru",
        "destinations": [{"name": "Mysuru", "stay_days": 1}],
        # Missing travel dates to force WAITING_USER
    }

    # 1. Create trip and start planning
    async with session_factory() as session:
        trip, _ = await service.create_draft_trip(session, owner_id=owner_id, brief=brief_data)
        plan_res = await service.start_planning(
            session, trip_id=trip.id, owner_id=owner_id, workflow="TRAVEL"
        )
        job_id = uuid.UUID(plan_res["job_id"])
        await session.commit()

    relay = LocalOutboxRelay(session_factory, target_owner_id=owner_id)
    relay.start()

    # 2. Stream events until WAITING_USER
    received_events: list[JobEventModel] = []
    last_cursor = 0
    t0 = time.monotonic()
    first_useful_time = None
    max_silent_gap = 0.0
    last_event_time = t0

    async for event in stream_job_events(session_factory, job_id, start_cursor=0, timeout_seconds=15.0):
        now = time.monotonic()
        gap = now - last_event_time
        if gap > max_silent_gap:
            max_silent_gap = gap
        last_event_time = now

        received_events.append(event)
        last_cursor = event.sequence

        if event.event_type in ("WAITING_USER", "QUESTION_ASKED") and first_useful_time is None:
            first_useful_time = now - t0
            break

    assert first_useful_time is not None
    assert first_useful_time < 3.0, f"First useful event took {first_useful_time}s"
    assert any(e.event_type in ("WAITING_USER", "QUESTION_ASKED") for e in received_events)

    # 3. Simulate reader disconnect and reconnect with cursor
    reconnected_events: list[JobEventModel] = []
    # Fetch using last_cursor: must return zero duplicate events
    async with session_factory() as session:
        dup_check, _ = await get_job_events(session, execution_id=job_id, cursor=last_cursor, limit=10)
        assert len(dup_check) == 0, "Reconnect with cursor returned duplicate events"

    # 4. Submit typed answer through TravelerAnswerService
    async with session_factory() as session:
        pending = await service.get_job_state(session, job_id=job_id, owner_id=owner_id)
        q_id = uuid.UUID(pending["pending_questions"][0]["id"])
        sub_res = await service.submit_answer(
            session,
            job_id=job_id,
            question_id=q_id,
            owner_id=owner_id,
            answer={"start_date": "2026-12-05", "end_date": "2026-12-06"},
            expected_context_version=1,
        )
        await session.commit()
    assert sub_res.status == "ANSWERED"

    # 5. Stream remaining milestones until completion
    async for event in stream_job_events(session_factory, job_id, start_cursor=last_cursor, timeout_seconds=30.0):
        reconnected_events.append(event)
        last_cursor = event.sequence
        if event.event_type in ("PROPOSAL_PUBLISHED", "EXECUTION_SUCCEEDED"):
            break

    relay.stop()

    assert any(e.event_type == "QUESTION_ANSWERED" for e in reconnected_events)
    assert any(e.event_type in ("PROPOSAL_PUBLISHED", "EXECUTION_SUCCEEDED") for e in reconnected_events)
    all_sequences = [e.sequence for e in received_events + reconnected_events]
    assert all_sequences == sorted(all_sequences), "Event sequence was not monotonically strictly increasing"
```

### Slice 2 acceptance test: Independent research and coordination

```python
@pytest.mark.asyncio
async def test_slice2_independent_research_and_coordination(session_factory):
    """Verifies parallel task fan out, slow worker boundary, and regression guards."""
    owner_id = uuid.uuid4()
    brief = TripBrief.model_validate({
        "origin_name": "Bengaluru",
        "destination_name": "Mysuru",
        "destinations": [{"name": "Mysuru", "stay_days": 1}],
        "start_date": "2026-12-05",
        "end_date": "2026-12-06",
        "must_visit_places": ["Mysuru Palace"],
        "dining_preferences": ["Authentic Karnataka thali", "Mysore Pak"],
    })

    # 1. Parallel query planning produces distinct domains
    tasks = plan_independent_research_tasks(brief)
    task_domains = {t["domain"] for t in tasks}
    assert "venues_hours" in task_domains
    assert "food_lodging" in task_domains
    assert "hidden_places" in task_domains
    assert "corridor_advisories" in task_domains
    assert "early_corridor_weather" in task_domains

    # 2. Slow optional worker does not stall publication
    mock_results = {
        "venues_hours": {"status": "SUCCESS", "places": [{"name": "Mysuru Palace", "hours": "10:00-17:30"}]},
        "food_lodging": {"status": "SUCCESS", "dishes": [{"dish": "Mysore Pak", "venue": "Guru Sweet Mart"}]},
        "hidden_places": {"status": "TIMEOUT", "error": "Worker deadline exceeded after 30s"},
        "corridor_advisories": {"status": "SUCCESS", "restrictions": []},
        "early_corridor_weather": {"status": "SUCCESS", "monsoon_risk": "LOW"},
    }
    gated_candidates = evaluate_research_batch_results(mock_results)
    assert len(gated_candidates["mandatory_stops"]) >= 1
    assert gated_candidates["hidden_places_dropped_due_to_timeout"] is True

    # 3. Hyderabad three probe fallback partition guard
    # Ensure local legs within destination do not consume transit fallback budget
    transit_leg_distance_m = 567000.0  # 567 km > 400 km limit
    local_leg_distance_m = 12000.0      # 12 km < 50 km cluster
    assert is_eligible_for_fallback_probe(transit_leg_distance_m) is True
    assert is_eligible_for_fallback_probe(local_leg_distance_m) is False

    # 4. Restaurant classification guard
    classified_dining = classify_place_proposal(
        name="The Old House",
        raw_category="attraction",
        scraped_text="The Old House is an authentic Italian restaurant and cafe in Mysuru serving wood fired pizza.",
    )
    assert classified_dining.category == PlaceCategory.DINING
    assert classified_dining.eligible_for_sightseeing_stop is False
```

### Slice 3 acceptance test: Event-triggered replanning

```python
@pytest.mark.asyncio
async def test_slice3_event_triggered_replanning(session_factory):
    """Verifies spatiotemporal intersection, detour replan, and inescapable closure."""
    valhalla = ValhallaClient()
    solver = OrToolsRoutingSolver()
    owner_id = uuid.uuid4()
    t0 = datetime.now(UTC)

    # 1. Baseline route generation
    baseline_stops = [
        RouteStopInput(id=uuid.uuid4(), name="Origin", location=Point(latitude=12.9716, longitude=77.5946), stop_type=StopType.ORIGIN, dwell_seconds=0),
        RouteStopInput(id=uuid.uuid4(), name="Stop 1", location=Point(latitude=12.4180, longitude=76.6947), stop_type=StopType.WAYPOINT, dwell_seconds=3600),
        RouteStopInput(id=uuid.uuid4(), name="Destination", location=Point(latitude=12.3051, longitude=76.6551), stop_type=StopType.DESTINATION, dwell_seconds=0),
    ]
    # Solve baseline route...
    # 2. Scenario A: Active closure intersects upcoming leg during travel time -> replan triggered
    closure_poly = [[76.68, 12.35], [76.71, 12.35], [76.71, 12.38], [76.68, 12.38], [76.68, 12.35]]
    active_restriction = RestrictionClaim(
        id=uuid.uuid4(),
        restriction_type=RestrictionType.ROAD_CLOSURE,
        geometry={"type": "Polygon", "coordinates": [closure_poly]},
        effective_start=t0 - timedelta(hours=1),
        effective_end=t0 + timedelta(hours=6),
        is_active=True,
        is_verified=True,
    )
    should_replan, reason = should_trigger_replan(baseline_route, {baseline_stops[0].id}, active_restriction, t0)
    assert should_replan is True

    # 3. Scenario B: Expired notice -> NO_OP
    expired_restriction = active_restriction.model_copy(update={"effective_end": t0 - timedelta(minutes=10)})
    should_replan_exp, reason_exp = should_trigger_replan(baseline_route, {baseline_stops[0].id}, expired_restriction, t0)
    assert should_replan_exp is False
    assert reason_exp == "RESTRICTION_EXPIRED"

    # 4. Scenario C: Inescapable closure -> INFEASIBLE with 0 legs
    box_dest = [[76.64, 12.29], [76.67, 12.29], [76.67, 12.32], [76.64, 12.32], [76.64, 12.29]]
    inescapable = active_restriction.model_copy(update={"geometry": {"type": "Polygon", "coordinates": [box_dest]}})
    replanned = await replan_service.replan_route(baseline_route, replan_req, restrictions=[inescapable])
    assert replanned.status == RouteStatus.INFEASIBLE
    assert len(replanned.legs) == 0
    assert any("cannot complete service" in d or "No valid detour" in d for d in replanned.diagnostics)
```

---

## Controlled run verification scenario

To prove the redesigned pipeline works end to end in raw Python, we execute one controlled run covering all three slices:

1. Setup:
   - Run hermetically using the local PostgreSQL acceptance database on loopback.
   - Configure fixture backed LLM and weather adapters, with live Valhalla test routing on port 8003.
2. Controlled execution steps:
   - Submit an incomplete brief missing travel dates for Bengaluru to Mysuru.
   - Start the cursor based event reader in a background task.
   - Verify progress events stream in sequence (`EXECUTION_STARTED`, `PARSE_BRIEF`).
   - The graph pauses at `AWAIT_USER_INPUT` in status `WAITING_USER`.
   - Reader disconnect simulation: Cancel the reader task at sequence N. Verify no database locks remain open.
   - Reader reconnect: Start a new reader task with `start_cursor = N`. Verify zero duplicate events.
   - Answer submission: Submit travel dates (`2026-12-05` to `2026-12-06`) via `TravelerAnswerService`. Verify context version increments to 2.
   - Resumption and research: Graph resumes. Independent research tasks launch concurrently for venue hours, dining, hidden gems, and corridor advisories.
   - Milestone streaming: While research tasks execute, the reader streams `RESEARCH_STARTED` and `RESEARCH_PARTIAL_RESULT`.
   - Controlled slow worker: The hidden places task is delayed by 35 seconds. The pipeline hits the 30 second optional deadline, logs `OPTIONAL_RESEARCH_TIMEOUT`, and proceeds without halting publication.
   - Route solving and proposal: Route optimizer solves feasible schedule. Open Meteo fetches arrival time forecasts. Proposal publishes with status `ready`.
   - Active closure injection: Introduce a synthetic road closure on the upcoming leg to Mysuru Palace. Event replan triggers, freezes completed origin, recalculates detour around closure polygon, and publishes route version 2.
3. Success verification:
   - Time to first useful event under 2.0 seconds.
   - Monotonic strictly increasing sequence numbers with zero gaps.
   - Zero duplicated events upon reader reconnection.
   - Published proposal contains verified venues, valid detour route, and classified dining recommendations.

## Build plan

1. Slice 1: Durable progress streaming and pause/resume
   - Task 1.1: Add monotonic sequence locking in `backend/src/functions/orchestrator/execution/job_events.py` via parent execution row lock.
   - Task 1.2: Implement `stream_job_events` cursor reader in `backend/src/functions/orchestrator/execution/job_events.py`.
   - Task 1.3: Update `backend/scripts/run_hitl_pipeline.py` to stream live milestones, partial results, and handle reader disconnects.
   - Task 1.4: Write unit and integration acceptance tests in `backend/tests/unit/test_durable_progress_streaming.py`.

2. Slice 2: Independent research and coordination
   - Task 2.1: Define typed task contracts for parallel research domains (venues, food, hidden places, road advisories, early weather).
   - Task 2.2: Refactor `route_evidence_decision_node` in `trip_planner/graph.py` to fan out independent tasks with deadline ceilings.
   - Task 2.3: Implement deadline timeout handling in `reconciliation.py` to allow optional workers to drop without failing the job.
   - Task 2.4: Add route fallback probe partition guard in `functions/route_optimizer/service.py` to protect the 3 probe cap against local destination legs.
   - Task 2.5: Implement multi signal restaurant classification in place candidate ingestion.
   - Task 2.6: Write tests in `backend/tests/unit/test_independent_research_coordination.py`.

3. Slice 3: Event-triggered replanning
   - Task 3.1: Implement spatiotemporal restriction matching in `backend/src/functions/route_optimizer/closures.py`.
   - Task 3.2: Build `EventTriggeredReplanService` in `backend/src/functions/route_optimizer/replan.py`.
   - Task 3.3: Wire traveler impact evaluation to pause in `WAITING_USER` when detour delay exceeds 60 minutes or drops must visit stops.
   - Task 3.4: Write tests in `backend/tests/unit/test_event_triggered_replanning.py`.

## Consequences

- Direct Python runs provide immediate, transparent feedback without waiting for API or frontend components.
- Reader disconnects and network interruptions become safe, non destructive events.
- Concurrency locking on parent execution eliminates sequence collisions during parallel worker writes.
- Parallel research reduces overall planning latency by overlapping independent web and geocoder calls.
- Slow optional queries no longer threaten end to end execution deadlines.
- Road closures update routes before or during travel, preserving completed stops and maintaining passenger safety.
- Negative consequence: Parallel task fan out increases peak database connection utilization during research bursts, requiring pooled connection limits.

## Rationale

See [rationale.md](rationale.md) for overarching context and provider trade offs. Inline rationale:
Fixing the raw Python execution pipeline before building HTTP endpoints or frontend interfaces follows the tracer bullet build approach. If event ordering, parallel task timeouts, and replan barriers are not proven in pure Python on PostgreSQL, exposing them over WebSockets or REST endpoints would compound debugging complexity. Establishing cursor based streaming, regression free route fallback, and spatiotemporal closure detection at the foundation guarantees that subsequent API and UI layers sit on a proven, reliable core.
