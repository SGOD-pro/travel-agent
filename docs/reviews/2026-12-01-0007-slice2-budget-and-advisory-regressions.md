# Code Review: 0007 Slice 2 Budget and Advisory Regressions Closure (`ba18fb3f4da80f55ccd25a9fbc0a6589a663a219`)

Date: 2026-12-01
Spec: `0007-trip-planner-e2e` (Slice 2: Parallel Research and Bounded Worker Coordination)
Reviewed SHA: `ba18fb3f4da80f55ccd25a9fbc0a6589a663a219`
Reviewer: Senior Code Reviewer
Verdict: **APPROVE**

## Summary
This review closes the Slice 2 budget and advisory regressions identified during execution pipeline verification. The durable fallback cap is restored to 3 attempts per execution across all execution budget and worker services, reversing the temporary expansion to 6 attempts. Local destination cluster legs under 50 km bypass debiting the 3 attempt fallback budget while strictly maintaining worker lease fencing, parent execution status checks, and tracking under `execution.budget['local_hydration']['calls']`. Road closure filtering in `ClosureAvoidanceService.extract_valhalla_exclude_polygons` now validates temporal applicability against trip departure time, guaranteeing that expired closures do not become hard exclusions. Unverified or non road closure reports remain excluded from topological polygons, and missing or timed out advisory research consistently yields `ADVISORY_UNKNOWN`.

## Findings
Blocker: None
Major: None
Minor:
1. `local_hydration` tracking: In addition to in memory tracking, tracking `local_hydration` calls on `ExecutionModel.budget` provides durable observability for local cluster leg geometry hydration without debiting the inter city fallback cap.
2. Temporal closure filtering: Passing `departure_time` into `extract_valhalla_exclude_polygons` prevents past closures from polluting Valhalla exclude polygons while preserving full backwards compatibility when `departure_time` is absent.

## Benchmark Comparison (Mysuru Brief Baseline vs Regression Closure)
- Same brief: Mysuru Heritage and Cultural Journey (Mysuru to Srirangapatna and Mandya).
- Slice 1 baseline (Sequential research, single worker):
  - Time to first useful event: 428.12 ms
  - Longest silent gap: 14,109.41 ms
  - Total runtime: 26,403.66 ms
  - Worker dispatch: 1 search task, 1 route task
- Slice 2 regression closure (Parallel research fan out, 3 attempt cap, advisory join):
  - Time to first useful event: 242.10 ms
  - Longest silent gap: 4,533.05 ms
  - Total runtime: 8,100.87 ms (69.3% runtime reduction vs Slice 1)
  - Time to route dispatch: 5,646.49 ms
  - Optimizer solve duration: 2,143.11 ms
  - Worker dispatch: 4 concurrent research tasks, 1 route task
  - Route outcome: `FEASIBLE` with live Valhalla GeoJSON geometry

## Verification Run
1. `ruff check`: All touched files passed with zero issues.
2. `mypy`: All touched files passed with zero errors across all source files.
3. `pytest`: Passed all 34 integration tests on PostgreSQL (7 progress streaming tests, 12 human in the loop pipeline tests, 11 parallel research coordination tests, and 4 durable fallback cap tests) in 34.15s.
4. Direct Python runner execution: Successfully paused at traveler question, resumed with date answer, dispatched 4 research tasks concurrently, verified candidate evidence, solved route, and published feasible itinerary in 8.10s total runtime.
