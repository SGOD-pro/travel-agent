# Code Review: 0007 Slice 3 Event Triggered Route Replanning (`ba18fb3f4da80f55ccd25a9fbc0a6589a663a219`)

Date: 2026-12-01
Spec: `0007-trip-planner-e2e` (Slice 3: Event Triggered Route Replanning)
Reviewed SHA: `ba18fb3f4da80f55ccd25a9fbc0a6589a663a219`
Reviewer: Senior Code Reviewer
Verdict: **APPROVE**

## Summary
This review covers Slice 3 event triggered route replanning in the raw Python execution pipeline. It introduces typed restriction events (`RoadRestrictionEvent`), spatiotemporal route applicability evaluation (`ClosureAvoidanceService.match_restriction_to_route`), mid trip detour generation and human in the loop approval flow (`EventTriggeredReplanService`), and milestone streaming via the Slice 1 cursor reader (`stream_job_events`).

The implementation strictly honors domain boundaries:
1. Authority, freshness, vehicle mode, and route version checks reject unverified, stale, expired, or version conflicting notices before touching the solver.
2. Spatiotemporal matching isolates remaining uncompleted route legs, ignoring completed stops and legs while detecting notices that expire before the traveler arrives at the affected section.
3. Mid trip detour calculation freezes completed stops and historical departure times, injecting current traveler position as the new origin without inventing route legs to blocked destinations.
4. Human in the loop approval stages proposals as choice questions in `traveler_questions`. Traveler approval activates the candidate detour route and updates `TripModel.current_route_id`, while rejection preserves the baseline route untouched.
5. All 42 integration tests across Slices 1, 2, and 3 pass cleanly on PostgreSQL, and the direct Python trace captures detection delay, computation time, parent and candidate route identifiers, and approval outcome.

## Findings
Blocker: None
Major: None
Minor:
1. Canonical lock ordering: `EventTriggeredReplanService.process_restriction_event` and `submit_replan_approval` enforce canonical pessimistic lock acquisition (`ExecutionModel` then `TripModel`), preventing deadlocks with concurrent research workers or background relays.
2. Trip version advancement: `TravelerAnswerService.submit_answer` atomically advances `TripModel.current_version` when recording traveler decisions, so `submit_replan_approval` avoids duplicate version increments.
3. Fail closed inescapable closures: When road closures block mandatory stops with no possible bypass path, `EventTriggeredReplanService` emits `REPLAN_FAILED` with status `INFEASIBLE`, preserves completed stops, records dropped stops with closure reasons, and persists zero route legs rather than hallucinating paths.

## Trace Metrics Summary (Kolkata Corridor Road Closure detouring to Howrah Station)
- Verified event time: 2026-10-24T10:30:00+00:00
- Published at: 2026-10-24T10:15:00+00:00
- Detection delay: 900,000.0 ms (15.0 minutes)
- Computation time: 10,034.2 ms
- Baseline route: version 1 (`315ef629-9afa-46e1-93b4-3fa8eb3e5d8b`)
- Candidate detour route: version 2 (`994c46d1-6649-4270-81ef-48ba102a0946`)
- Detour proposal: `replan_approval_994c46d1-6649-4270-81ef-48ba102a0946`
- Traveler decision: APPROVE
- Active route after approval: `994c46d1-6649-4270-81ef-48ba102a0946` (version 2)
- Streamed timeline milestones: 7 events drained past publication (`RESTRICTION_DETECTED`, `REPLAN_STARTED`, `REPLAN_PROPOSED`, `QUESTION_ASKED`, `QUESTION_ANSWERED`, `ROUTE_REPLANNED`, `EXECUTION_SUCCEEDED`)

## Verification Run
1. `ruff check`: All touched files passed with zero issues across source files, integration tests, and trace scripts.
2. `mypy`: All touched files passed with zero issues across source files, integration tests, and trace scripts.
3. `pytest`: Passed all 42 integration tests on PostgreSQL (7 progress streaming tests, 12 human in the loop pipeline tests, 11 parallel research coordination tests, 4 durable fallback cap tests, and 8 event triggered replanning tests) in 77.01s.
4. Direct Python runner execution: Successfully executed `backend/scripts/run_event_replan_trace.py`, verified milestone streaming, and saved `backend/scripts/event_replan_trace_result.json`.
