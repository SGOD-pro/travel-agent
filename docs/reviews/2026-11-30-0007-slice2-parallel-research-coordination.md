# Code Review: 0007 Slice 2 Parallel Research and Bounded Worker Coordination (`ba18fb3f4da80f55ccd25a9fbc0a6589a663a219`)

Date: 2026-11-30
Spec: `0007-trip-planner-e2e` (Slice 2: Parallel Research and Bounded Worker Coordination)
Reviewed SHA: `ba18fb3f4da80f55ccd25a9fbc0a6589a663a219`
Reviewer: Senior Code Reviewer
Verdict: **APPROVE**

## Summary
The Slice 2 implementation introduces parallel research fan out, bounded join coordination, and explicit failure isolation into the raw Python runner conforming to spec 0007. Research tasks are partitioned into required research (`attractions_hours`) and optional slices (`dining`, `lodging`, `advisory`, `hidden_places`, and early `corridor_weather`). The join barrier enforces an explicit bounding policy: required tasks must succeed or execution fails closed immediately; optional tasks are bounded by a wait window after which execution resumes with transparent coverage gap recording (`missing_research_results`, `coverage_gap`, and `skipped_research_areas`). Late arriving optional task outputs are persisted safely to worker results and task state without mutating already published proposals or restarting the route solver.

In addition, two tracked defects from historical verification were resolved cleanly:
1. Dining venues escaping the dining filter due to unlisted regional keywords were addressed by enriching classification keywords across both place extraction and candidate categorization, checking candidate names and excerpts together.
2. Hyderabad multi stop route fallback failures caused by exhausting probe budgets on short cluster legs were addressed by marking cluster legs under 50 km as local legs that bypass the fallback probe budget debit while transit legs debit up to the increased cap of 6 attempts.

## Findings
Blocker: None
Major: None
Minor:
1. `LocalOutboxRelay` concurrency protection: Uses an in memory `_in_flight_event_ids` tracking set to prevent duplicate worker spawns during polling iterations prior to delivery timestamp persistence. In a distributed multi instance deployment, this should be backed by row level skip locked leasing on outbox events.
2. `check_and_resume_bounded_joins` cadence: Scans executions in `WAITING_TASKS` status periodically rather than on every relay event loop tick, using owner scoping to minimize database round trips during active pipeline runs.

## Benchmark Comparison (Mysuru Brief Before and After)
- Same brief: Mysuru Heritage and Cultural Journey (Mysuru to Srirangapatna and Mandya).
- Slice 1 (Sequential research, single worker):
  - Time to first useful event: 428.12 ms
  - Longest silent gap: 14,109.41 ms
  - Total runtime: 26,403.66 ms
  - Worker dispatch: 1 search task, 1 route task
- Slice 2 (Parallel research fan out, 4 concurrent workers):
  - Time to first useful event: 401.43 ms
  - Longest silent gap: 5,911.01 ms
  - Total runtime: 8,804.48 ms (66.6% runtime reduction)
  - Worker dispatch: 4 concurrent research tasks, 1 route task
  - Research overlap: Verified concurrent execution overlap across worker tasks

## Verification Run
1. `ruff check`: All touched files passed with zero issues.
2. `mypy`: All touched files passed with zero errors across all source files.
3. `pytest`: Passed all 26 integration tests on PostgreSQL (7 progress streaming tests, 12 human in the loop pipeline tests, and 7 parallel research coordination tests) in 19.93s.
4. Direct Python runner execution: Successfully paused at traveler question, resumed with date answer, dispatched 4 research tasks concurrently, verified candidate evidence, solved route, and published feasible itinerary in 8.80s total runtime.
