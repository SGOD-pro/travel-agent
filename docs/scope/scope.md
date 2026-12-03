# Scope: SWENA Travel Intelligence

Asynchronous travel planning and intelligence platform with durable workflow execution.

**Build approach:** Tracer Bullet (thin end to end slices across canonical PostgreSQL persistence).
**Workflow:** GA (requires /check verify, /check review, and regression test suites before done).

## At a glance

| # | Feature | Phase | Status |
|---|---------|-------|--------|
| 1 | Orchestrator execution engine, transactional outbox, and reconciliation | Foundation | done |
| 2 | Evidence collection with provenance and canonical place/claim verification | Phase 4: Evidence & Verification | done |
| 3 | Browser escalation worker service and orchestrator dispatch | Phase 5: Browser Escalation | done |
| 4 | Remote LAYA decision router integration | Phase 6: Decision Routing | done |
| 5 | Route optimizer and multimodal itinerary planning | Phase 7: Route Optimization | done |
| 6 | Route graph, map GeoJSON, and end to end vertical slice | Phase 8: Route Graph & Map | done |
| 7 | Trip planner end to end execution, hosted LLM integration, and weather advisory | Phase 12: Trip Planner Graph | in-progress |

## Foundations

### 1. Orchestrator execution engine, transactional outbox, and reconciliation · done
Durable execution engine, transactional outbox relay, worker lease fencing, scheduled lease recovery, and LangGraph checkpoint reconciliation.
**Done when:** executions, tasks, outbox relay, worker leases, crash recovery, and checkpoint reconciliation run conflict free on live PostgreSQL with atomic transaction boundaries.
- [x] Design it (spec): `docs/specs/0001-orchestrator-execution-engine.md`
- [x] Build it: `/develop orchestrator execution engine`
   - [x] Canonical tables migration and idempotency reservation (AC-1..4)
   - [x] Worker claim and lease fencing slice (AC-6..8)
   - [x] Bounded transactional outbox relay slice (AC-12)
   - [x] Scheduled task recovery slice (AC-10..12) (verified and reviewed, two nits noted)
   - [x] LangGraph result application and checkpoint reconciliation slice (AC-13..14) (verified and reviewed)
   - [x] Graph runner consumers for EXECUTION_START and EXECUTION_RESUME events (verified and reviewed)
   - [x] Worker task dispatch queue polling loop and SQS event handler
   - [x] Completion receipt consumer wiring for TASK_COMPLETED reconciliation
   - [x] Continuous background daemon failure supervision and scheduler loop wiring for relay and recovery
   - [x] SAM bindings for SQS consumers, partial batch responses, DLQ redrive policies, and scheduled triggers
   - [ ] Deployed AWS infrastructure evidence (live cloud stack execution, queue redrive, and EventBridge schedules) (deferred)
- [x] Verify it: `/check verify 0001-orchestrator-execution-engine`
   - [x] Scheduled task recovery verification: [verify.md](../specs/0001-orchestrator-execution-engine/verify.md) (passed all 32 behaviors)
   - [x] Graph runner checkpoint protection verification: [2026-10-09-0001-graph-runner-verification.md](../archive/0001/2026-10-09-0001-graph-runner-verification.md) (passed all 8 behaviors)
   - [x] End to end execution trace verification (Graph Runner slice): passed ([report](../reviews/2026-10-09-0001-e2e-trace-verification.md), trace test [verify_e2e_trace.py](../../backend/tests/integration/verify_e2e_trace.py))
   - [x] End to end execution trace verification (Full Wiring): passed ([report](../reviews/2026-10-09-0001-e2e-trace-verification.md), trace test [verify_e2e_trace.py](../../backend/tests/integration/verify_e2e_trace.py))
- [x] Review it: `/check review 0001-orchestrator-execution-engine`
   - [x] Full execution engine review: [2026-10-08-0001-orchestrator-execution-engine.md](../archive/0001/2026-10-08-0001-orchestrator-execution-engine.md) (Approve with nits)
   - [x] Scheduled task recovery re review: [2026-10-08-scheduled-task-recovery-re-review.md](../archive/0001/2026-10-08-scheduled-task-recovery-re-review.md) (Approve with two nits)
   - [x] Graph runner verification review: [2026-10-09-main.md](../archive/0001/2026-10-09-main.md) (Blocked)
   - [x] Graph runner verification re-review: [2026-10-09-main-re-review.md](../archive/0001/2026-10-09-main-re-review.md) (Approve)
   - [x] Consumer layer final review: [2026-10-09-main-final-review.md](../archive/0001/2026-10-09-main-final-review.md) (Approve with nits)
   - [x] Execution engine final review: [2026-10-09-execution-engine-final-review.md](../reviews/2026-10-09-execution-engine-final-review.md) (Approve)
- [x] Test it: `/test 0001-orchestrator-execution-engine` (90 tests passing)

Spec 0001 (`docs/specs/0001-orchestrator-execution-engine.md`, Status: Accepted) · code in `backend/src/functions/orchestrator/execution/`

## Phase 4: Evidence & Verification

### 2. Evidence collection with provenance and canonical place/claim verification · done
Collect source evidence with immutable provenance and verify canonical places and claims following Phase 4 in `docs/DEVELOPMENT.md`, depending on accepted 0001 execution infrastructure. Strictly excludes routing, media, browser automation, full itinerary generation, and live AWS deployment.
**Done when:** evidence search and permitted page extraction store immutable source observations, link claims to canonical places, evaluate deterministic verification policy states, preserve contradictory or stale assertions, and execute via the 0001 worker registry on live PostgreSQL.
- [x] Design it (spec): [0002](../specs/0002-evidence-collection-and-verification.md)
- [x] Build it: `/develop evidence collection with provenance and canonical place/claim verification`
   - [x] Offline source-backed vertical slice with fixture adapter, SQS handler, and immutable observation persistence (AC-3, AC-14, AC-15, AC-16)
   - [x] Claim and place persistence models with PostGIS extensions (AC-5, AC-8)
   - [x] Live provider adapters for SerpAPI and Scrapling with SSRF checks (AC-1, AC-2, AC-4, AC-13, AC-14, AC-18)
   - [x] Canonical place resolution service with spatial band discovery (AC-6, AC-7)
   - [x] Deterministic Policy Engine for claim verification, freshness windows, and conflict preservation (AC-9, AC-10, AC-11, AC-12)
   - [x] Standalone SAM packaging template and verification suites (AC-17)
- [x] Verify it: `/check verify 0002-evidence-collection-and-verification`
   - [x] Fixture evidence verification: [verify.md](../specs/0002-evidence-collection-and-verification/verify.md)
   - [x] Claim and place persistence verification: [verify.md](../specs/0002-evidence-collection-and-verification/verify.md) (9 behaviors verified on live PostgreSQL)
   - [x] Live provider smoke test (credentialed with SERPAPI_API_KEY)
   - [x] Canonical place resolution and annular band spatial verification: [verify.md](../specs/0002-evidence-collection-and-verification/verify.md) (19 tests, index scan proof, and live PostGIS query proof)
   - [x] Deterministic policy engine verification: [verify.md](../specs/0002-evidence-collection-and-verification/verify.md) (12 tests and live database proof for authority, conflicts, and freshness)
   - [x] SAM packaging and connected source verification: [verify.md](../specs/0002-evidence-collection-and-verification/verify.md) (AC-17, package size limits, and end to end trace)
   - [x] Production evidence dispatch and adapter wiring verification: [verify.md](../specs/0002-evidence-collection-and-verification/verify.md) (single owner claim and completion, echo stub removal, live adapter wiring, and observation persistence)
   - [ ] Deployed AWS infrastructure evidence (deferred)
- [x] Review it: `/check review 0002-evidence-collection-and-verification` (2026-10-10 Slice 1 Approve with nits · 2026-10-11 Slice 2 Approve with nits · 2026-10-14 Slice 3 Approve · 2026-10-14 Slice 4 Approve · 2026-10-14 Slice 5 Approve with nits · 2026-10-14 Slice 6 Approve with nits · 2026-10-15 Production Dispatch Wiring Approve with nits · 2026-10-15 Standalone Packaging Approve)
- [x] Test it: `/test 0002-evidence-collection-and-verification` (289 tests passing across entire system · 183 tests for spec 0002)
- [x] Document it: `/document 0002-evidence-collection-and-verification`

Spec 0002 (`docs/specs/0002-evidence-collection-and-verification.md`, Status: Accepted) · code in `backend/src/functions/evidence_collector/`, `backend/src/functions/orchestrator/places/`, and `backend/src/functions/orchestrator/evidence/`
 
## Phase 5: Browser Escalation

### 3. Browser escalation worker service and orchestrator dispatch · done
Dedicated serverless browser escalation worker to render dynamic client side web pages emitted from evidence collection, execute Playwright navigation with SSRF route filtering, and persist rendered observations under orchestrator lease fencing. Strictly excludes booking, payment, checkout, transaction automation, ECS or ECR container deployments, and live AWS deployment.
**Done when:** browser tasks are claimed and completed under lease fencing, target URLs navigate under SSRF protection, rendered DOM HTML is captured and parsed with Scrapling, immutable source observations are persisted with extraction_method BROWSER_HTML, and the browser worker packages independently beneath AWS Lambda size ceilings.
- [x] Design it (spec): [0003](../specs/0003-browser-escalation.md)
- [x] Build it: `/develop browser escalation worker service and orchestrator dispatch`
   - [x] Browser domain contracts and offline fixture adapter (AC-5)
   - [x] Orchestrator SQS transport routing and LangGraph escalation node (AC-1, AC-2)
   - [x] Fenced browser worker service, observation persistence, and graceful error degradation (AC-3, AC-6, AC-7)
   - [x] Playwright driver adapter with route level private IP and metadata interception (AC-4, AC-5)
   - [x] SQS consumer Lambda handler, SAM template with Chromium layer, and combined packaging acceptance (AC-8)
- [x] Verify it: `/check verify 0003-browser-escalation`
   - [x] Slice 3 fenced worker service and observation persistence: [verify.md](../specs/0003-browser-escalation/verify.md) (passed all 5 behaviors on live PostgreSQL)
   - [x] Full feature and Slice 5 packaging verification: [verify.md](../specs/0003-browser-escalation/verify.md) (passed all 8 acceptance criteria, live Chromium execution, live PostgreSQL schema proof, and clean Python 3.12 -S -P isolation)
   - [x] Obscura permanent engine migration acceptance corrections: [verify.md](../specs/0003-browser-escalation/verify.md) (passed all 8 acceptance criteria and 4 migration corrections, AL2023 clean container proof under read only root, end to end integration trace, and 197 tests passing)
- [x] Review it (fresh model): `/check review 0003-browser-escalation`
   - [x] Slice 2 orchestrator transport and escalation node: [2026-10-15-main.md](../reviews/2026-10-15-main.md) (Approve)
   - [x] Slice 3 fenced worker service and observation persistence: [2026-10-16-main.md](../reviews/2026-10-16-main.md) (Approve)
   - [x] Slice 4 Playwright driver adapter and live network controls: [2026-10-16-browser-slice4.md](../reviews/2026-10-16-browser-slice4.md) (Approve)
   - [x] Slice 5 SQS consumer Lambda, SAM template, and packaging acceptance: [2026-10-16-browser-slice5.md](../reviews/2026-10-16-browser-slice5.md) (Approve)
   - [x] Closure findings C1 to C5 resolution: [2026-10-17-main.md](../reviews/2026-10-17-main.md) (Approve)
   - [x] Obscura permanent engine migration: [2026-11-20-obscura-migration.md](../reviews/2026-11-20-obscura-migration.md) (Approve)
   - [x] Obscura acceptance gaps and hardening: [2026-11-22-obscura-acceptance-gaps.md](../reviews/2026-11-22-obscura-acceptance-gaps.md) (Approve with nits)
- [x] Test it: `/test 0003-browser-escalation` (197 tests passing across 8 files)
- [x] Document it: `/document 0003-browser-escalation`

Spec 0003 (`docs/specs/0003-browser-escalation.md`, Status: Accepted) · code in `backend/src/functions/browser/` and `backend/src/functions/orchestrator/`

## Phase 6: Decision Routing

### 4. Remote LAYA decision router integration · done
Integrate the remote LAYA decision model hosted on Kaggle through a public Cloudflare tunnel to guide evidence collection strategies without generative drift. Validates all proposed actions deterministically, enforces timeouts, bounded retries, and privacy sanitization, with automatic fallback to static search on endpoint outages or budget limits. Strictly excludes route optimization, full trip planner, media generation, and AWS deployment.
**Done when:** versioned decision contracts and HTTP client adapter communicate with LAYA, deterministic policy validator gates dispatch at or above 0.700 confidence, fallback to static search triggers reliably on errors or unconfigured URLs, sanitized telemetry is persisted in `laya_decisions`, and LangGraph evidence routing node executes end to end with offline and connected suites.
- [x] Design it (spec): [0004](../specs/0004-remote-laya-decision-router.md)
- [x] Build it: `/develop remote LAYA decision router`
   - [x] Decision domain contracts, configuration, and offline mock adapter (AC-1, AC-2)
   - [x] Remote Cloudflare client adapter, retries, and telemetry sanitization (AC-4, AC-5, AC-6)
   - [x] Deterministic policy engine and explicit fallback routing (AC-2, AC-3, AC-5)
   - [x] Database migration, persistence repository, and state deduplication (AC-1, AC-6)
   - [x] LangGraph decision node, workflow wiring, and end to end acceptance scenario (AC-8, AC-10)
- [x] Verify it: `/check verify 0004-remote-laya-decision-router`
- [x] Review it (fresh model): `/check review 0004-remote-laya-decision-router`
   - [x] Slice 1 domain contracts, schemas, config, and fixtures: [2026-10-17-laya-slice1.md](../reviews/2026-10-17-laya-slice1.md) (Approve)
   - [x] Slice 2 remote client, dual auth, deadlines, and sanitization: [2026-10-17-laya-slice2.md](../reviews/2026-10-17-laya-slice2.md) (Approve)
   - [x] Slice 3 policy validator, confidence gating, and deterministic fallback: [2026-10-17-laya-slice3.md](../reviews/2026-10-17-laya-slice3.md) (Approve)
   - [x] Slice 4 canonical replay digest, migration, and persistence repository: [2026-10-18-laya-slice4.md](../reviews/2026-10-18-laya-slice4.md) (Approve)
   - [x] Slice 5 LangGraph node, connected acceptance, and benchmark suite: [2026-10-18-laya-slice5.md](../reviews/2026-10-18-laya-slice5.md) (Approve)
   - [x] Full integration and lifecycle repair review: [2026-10-18-main.md](../reviews/2026-10-18-main.md) (Approve)
   - [x] 0004 closure findings review: [2026-10-22-main.md](../reviews/2026-10-22-main.md) (Approve)
- [x] Test it: `/test 0004-remote-laya-decision-router` (100 unit tests, 4 connected lifecycle tests, 2 connected live endpoint tests passing)
- [x] Document it: `/document 0004-remote-laya-decision-router` (8 capability entries in CHANGELOG.md)

Spec 0004 (`docs/specs/0004-remote-laya-decision-router.md`, Status: Accepted) · code in `backend/src/contracts/decision.py`, `backend/src/functions/decision_router/`, `backend/src/functions/orchestrator/decision/`, and `backend/src/functions/orchestrator/graphs/trip_planner/`

## Phase 7: Route Optimization

### 5. Route optimizer and multimodal itinerary planning · done
Optimize multi stop itineraries across opening hours, dwell times, and transit modes using Google OR Tools constraint solving and Valhalla road matrices, with automated parking hub injection for pedestrian destinations, dynamic road closure avoidance, and mid trip replanning. Strictly excludes payments, booking checkout, client user interfaces, and live AWS deployment.
**Done when:** domain contracts and PostGIS tables persist routes and legs, OR Tools solver enforces time windows and stop priorities with drop penalties for optional stops, Valhalla adapter calculates road and pedestrian matrices with circuit breaking, parking hubs are injected for pedestrian restricted venues, mid trip replanning freezes completed stops from live GPS coordinates, and async worker executes under PostgreSQL lease fencing.
- [x] Design it (spec): [0005](../specs/0005-route-optimizer.md)
- [x] Build it: `/develop route optimizer and multimodal itinerary planning`
   - [x] Offline core solver vertical slice, routing contracts, and scheduler facade (AC-1, AC-2, AC-5)
   - [x] Database migration and PostGIS repository with UUID foreign keys (AC-6)
   - [x] Multimodal vehicle continuity and canonical parking hub service (AC-4)
   - [x] External Valhalla HTTP client, hard closure avoidance, and connected gate (AC-3, AC-7)
   - [x] Mid trip dynamic replanning engine and optimistic concurrency (AC-8)
   - [x] Fenced SQS worker service, job API polling, and standalone Lambda packaging (AC-7, AC-9)
   - [x] Standalone Lambda ZIP packaging and connected provider acceptance (AC-7, AC-9)
- [x] Verify it: `/check verify 0005-route-optimizer`
   - [x] Slice 1 offline core solver and routing contracts: [verify.md](../specs/0005-route-optimizer/verify.md) (passed all 15 behaviors)
   - [x] Slice 2 database migration and PostGIS repository: [verify.md](../specs/0005-route-optimizer/verify.md) (passed all 4 live database behaviors)
   - [x] Slice 3 multimodal vehicle continuity and parking hub service: [verify.md](../specs/0005-route-optimizer/verify.md) (passed all 12 behaviors)
   - [x] Slice 4 external Valhalla HTTP client and hard closure avoidance: [verify.md](../specs/0005-route-optimizer/verify.md) (passed all 19 unit and integration behaviors)
   - [x] Slice 5 mid trip dynamic replanning engine and optimistic concurrency: [verify.md](../specs/0005-route-optimizer/verify.md) (passed all 11 behaviors)
   - [x] Slice 6 fenced SQS worker service, REST API, and standalone packaging: [verify.md](../specs/0005-route-optimizer/verify.md) (passed all 13 behaviors)
   - [x] Slice 7 standalone Lambda ZIP packaging and connected provider acceptance: [verify.md](../specs/0005-route-optimizer/verify.md) (passed all 12 unit and integration behaviors)
- [x] Review it (fresh model): `/check review 0005-route-optimizer`
   - [x] Slice 1 offline core solver and routing contracts: [2026-10-23-route-optimizer-slice1.md](../reviews/2026-10-23-route-optimizer-slice1.md) (Approve)
   - [x] Slice 2 database migration and PostGIS repository: [2026-10-23-route-optimizer-slice2.md](../reviews/2026-10-23-route-optimizer-slice2.md) (Approve)
   - [x] Slice 3 multimodal vehicle continuity and parking hub service: [2026-10-23-route-optimizer-slice3.md](../reviews/2026-10-23-route-optimizer-slice3.md) (Approve with nits)
   - [x] Slice 4 external Valhalla HTTP client and hard closure avoidance: [2026-10-24-route-optimizer-slice4.md](../reviews/2026-10-24-route-optimizer-slice4.md) (Approve)
   - [x] Slice 5 mid trip dynamic replanning engine and optimistic concurrency: [2026-10-24-route-optimizer-slice5.md](../reviews/2026-10-24-route-optimizer-slice5.md) (Approve)
   - [x] Slice 6 fenced SQS worker service, REST API, and standalone packaging: [2026-10-24-route-optimizer-slice6.md](../reviews/2026-10-24-route-optimizer-slice6.md) (Approve with nits)
   - [x] Slice 7 standalone Lambda ZIP packaging and connected provider acceptance: [2026-10-24-route-optimizer-slice7.md](../reviews/2026-10-24-route-optimizer-slice7.md) (Approve with nits)
   - [x] Production integration repair: [2026-10-25-main.md](../reviews/2026-10-25-main.md) (Approve)
- [x] Test it: `/test 0005-route-optimizer` (111 tests passing across unit and live database integration suites including 13 production regressions, 7 connected tests cleanly gated)
- [ ] Document it: `/document 0005-route-optimizer`

Spec 0005 (`docs/specs/0005-route-optimizer.md`, Status: Accepted) · code in `backend/src/contracts/routing.py`, `backend/src/functions/route_optimizer/`, and `backend/src/functions/orchestrator/routing/`
 
## Phase 8: Route Graph & Map

### 6. Route graph, map GeoJSON, and end to end vertical slice · done
Orchestrate route solving and dynamic mid trip replanning inside a dedicated LangGraph state machine, compile PostGIS route geometries into standards compliant GeoJSON FeatureCollections, and extend frontend Leaflet CorridorMap for interactive multi color route inspection. Strictly excludes payments, booking checkout, client user interfaces, and live AWS deployment.
**Done when:** RouteOptimizerGraph executes under transactional checkpointing, GET /api/v1/optimization/routes/{route_id}/map returns valid styled GeoJSON FeatureCollections, replanning records parent_route_id lineage and version comparison deltas, Leaflet CorridorMap renders driving, walking, detour, and parking legs, and automated integration trace passes on live PostgreSQL.
- [x] Design it (spec): [0006](../specs/0006-route-graph-and-map-e2e.md)
- [x] Build it: `/develop route graph, map GeoJSON, and end to end vertical slice`
   - [x] Core submit, graph dispatch, worker resume, job discovery, and map vertical slice (AC-1, AC-2, AC-3, AC-4, AC-5, AC-9)
   - [x] Mid trip replanning engine, parent lineage tracking, and versions history (AC-6, AC-7)
   - [x] Infeasible and partial route handling, diagnostic preservation, and failure separation (AC-8)
   - [x] Frontend CorridorMap GeoJSON layer integration, safe popups, and attribution (AC-10)
   - [x] Browser end to end test suite and connected Valhalla verification gate (AC-11)
- [x] Verify it: `/check verify 0006-route-graph-and-map-e2e`
   - [x] Slice 1 core submit, graph dispatch, worker resume, job discovery, and map: [verify.md](../specs/0006-route-graph-and-map-e2e/verify.md) (passed on live PostgreSQL)
   - [x] Slice 2 mid trip replanning engine, parent lineage tracking, and versions history: [verify.md](../specs/0006-route-graph-and-map-e2e/verify.md) (passed on live PostgreSQL)
   - [x] Slice 3 infeasible and partial route handling, diagnostic preservation, and failure separation: [verify.md](../specs/0006-route-graph-and-map-e2e/verify.md) (passed on live PostgreSQL)
   - [x] Slice 4 frontend CorridorMap GeoJSON, safe popups, and live page verification: [verify.md](../specs/0006-route-graph-and-map-e2e/verify.md) (passed TypeScript, Next.js build, and live HTTP rendering)
   - [x] Slice 5 browser end to end suite and connected Valhalla verification gate: [verify.md](../specs/0006-route-graph-and-map-e2e/verify.md) (passed Playwright suite, clean skip, and live Valhalla provider execution)
- [x] Review it (fresh model): `/check review 0006-route-graph-and-map-e2e`
   - [x] Slice 1 core submit, graph dispatch, worker resume, job discovery, and map: [2026-10-25-route-optimizer-graph-slice1.md](../reviews/2026-10-25-route-optimizer-graph-slice1.md) (Approve with nits)
   - [x] Slice 2 mid trip replanning engine, parent lineage tracking, and versions history: [2026-10-26-route-optimizer-graph-slice2.md](../reviews/2026-10-26-route-optimizer-graph-slice2.md) (Approve with nits)
   - [x] Slice 3 infeasible and partial route handling, diagnostic preservation, and failure separation: [2026-10-26-route-optimizer-graph-slice3.md](../reviews/2026-10-26-route-optimizer-graph-slice3.md) (Approve with nits)
   - [x] Slice 4 frontend CorridorMap GeoJSON, safe popups, and polling hook: [2026-10-26-route-optimizer-graph-slice4.md](../reviews/2026-10-26-route-optimizer-graph-slice4.md) (Approve)
   - [x] Slice 5 browser end to end suite and connected Valhalla verification gate: [2026-10-26-route-optimizer-graph-slice5.md](../reviews/2026-10-26-route-optimizer-graph-slice5.md) (Approve)
   - [x] Acceptance and replan lifecycle gaps: [2026-10-28-route-optimizer-acceptance-gaps.md](../reviews/2026-10-28-route-optimizer-acceptance-gaps.md) (Approve)
   - [x] Acceptance isolation and cleanup ordering: [2026-10-28-route-optimizer-acceptance-isolation.md](../reviews/2026-10-28-route-optimizer-acceptance-isolation.md) (Approve)
   - [x] Database safety guards and checkpointer isolation: [2026-10-28-route-optimizer-database-safety-guards.md](../reviews/2026-10-28-route-optimizer-database-safety-guards.md) (Approve)
   - [x] DNS cache port handling: [2026-10-28-route-optimizer-dns-cache-port-handling.md](../reviews/2026-10-28-route-optimizer-dns-cache-port-handling.md) (Approve)
- [x] Test it: `/test 0006-route-graph-and-map-e2e` (32 unit tests, 5 live database integration suites, 8 mocked UI tests, 7 browser acceptance tests, and 1 connected provider gate passing)
- [x] Document it: `/document 0006-route-graph-and-map-e2e` (10 capability entries in CHANGELOG.md)

Spec 0006 (`docs/specs/0006-route-graph-and-map-e2e.md`, Status: Accepted) · code in `backend/src/functions/orchestrator/graphs/route_optimizer/`, `backend/src/functions/api/routes/optimization.py`, and `frontend/src/components/map/`

## Phase 12: Trip Planner Graph

### 7. Trip planner end to end execution, language model integration, and weather advisory · in-progress
Coordinate brief parsing, generative place research, deterministic candidate validation, evidence collection, weather advisory fetching, route optimization, budget computation, and proposal synthesis under transactional checkpointing. Strictly excludes payments, booking checkout, and live AWS deployment.
**Done when:** TripPlannerGraph executes under transactional checkpointing, language model client proposes candidate places via provider neutral port with bounded retries, Open Meteo fetches corridor weather metrics with 16 day horizon gating, asynchronous route optimizer worker solves routes under lease fencing and links route_id to trips, GET /api/v1/trips/{trip_id}/itinerary returns the complete proposal, Next.js frontend renders the inspectable itinerary, and automated integration trace passes on live PostgreSQL.
- [x] Design it (spec): [0007](../specs/0007-trip-planner-e2e/index.md)
- [ ] Build it: `/develop trip planner end to end execution, language model integration, and weather advisory`
   - [x] Provider neutral language model client contracts, abstract port, and offline fixtures (AC-2, AC-3)
   - [x] Open Meteo weather service, forecast horizon policy, and corridor weather aggregator (AC-6)
   - [x] Place candidate registration, spatial corridor validation, and deterministic claim eligibility gate (AC-1, AC-3)
   - [x] Route optimizer task dispatch, interrupt boundary, worker resume, and trip linking (AC-4, AC-5)
   - [x] End to end trip planner graph compilation, budget calculation, and atomic proposal publication under pessimistic locking (AC-1, AC-7, AC-8, AC-9)
   - [x] REST API updates and Next.js frontend itinerary view integration (AC-8, AC-10, AC-11)
   - [ ] Gated scenario evaluation suite across offline and live gates (AC-12)
   - [x] Real runner execution, bounded research query planning, evidence task dispatch, browser fallback, and resume reconciliation (AC-13, AC-14, AC-15, AC-16)
   - [x] Human in the loop (HITL) flow, question persistence, WAITING_USER pause, and direct Python pipeline runner (AC-17, AC-18)
   - [x] Event triggered route replanning, typed restrictions, and HITL approval detour activation (AC-21)
- [ ] Verify it: `/check verify 0007-trip-planner-e2e`
   - [x] Slice 1 provider neutral language model client contracts and offline fixtures: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, strict mypy typing, and ruff linting)
   - [x] Slice 2 Open Meteo weather service, forecast horizon policy, and corridor weather aggregator: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, separately gated live smoke, strict mypy typing, and ruff linting)
   - [x] Slice 3 place candidate registration, spatial corridor validation, and deterministic claim eligibility gate: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, live PostgreSQL integration suite, strict mypy typing, and ruff linting)
   - [x] Slice 4 route optimizer task dispatch, interrupt boundary, worker resume, and trip linking: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, live PostgreSQL integration suite, strict mypy typing, and ruff linting)
   - [x] Slice 5 end to end trip planner graph compilation, budget calculation, and atomic proposal publication under pessimistic locking: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, live PostgreSQL integration suite, strict mypy typing, and ruff linting)
   - [x] Slice 6 REST API updates and Next.js frontend itinerary view integration: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, live PostgreSQL lifecycle integration test, Next.js build, and Playwright browser acceptance suite)
   - [x] Slice 8 real runner execution, bounded research query planning, evidence task dispatch, browser fallback, and resume reconciliation: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, live PostgreSQL runner lifecycle integration suite, and connected evidence report)
   - [x] Non-hallucinatory search query planning, place discovery via SerpAPI with real geolocation coordinates, multi-site consensus ranking, and API timing middleware: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, live connected AWS Bedrock and SerpAPI integration test, clean ruff linting, and strict mypy verification)
   - [x] Bounded destination research coverage and search routing: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, live PostgreSQL dispatch integration suite, clean ruff linting, and strict mypy verification)
   - [x] Research policy enforcement and credential safe logging: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, live PostgreSQL dispatch and contract integration suite, clean ruff linting, and strict mypy verification)
   - [x] Bounded and semantically correct route optimizer dispatch: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, live PostgreSQL dispatch integration suite, clean ruff linting, and strict mypy verification)
   - [x] Valhalla matrix distance rejection recovery: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, isolated PostgreSQL lifecycle integration suite, live backend journey evaluation on Bengaluru to Mysuru to Madikeri corridor, clean ruff linting, and strict mypy verification)
   - [x] Restrict Valhalla matrix distance rejection recovery to TRAVEL: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, isolated PostgreSQL lifecycle integration suite, clean ruff linting, and strict mypy verification)
   - [x] Correct lodging night budget accounting: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, strict mypy typing, and ruff linting)
   - [x] Finish lodging budget review follow ups: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, PDF export fallback tests, strict mypy typing, and ruff linting)
   - [x] Correct overnight waiting and attraction visit boundaries: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, same day regression test, worker geometry hydration, graph consumption, strict mypy typing, and ruff linting)
   - [x] Human in the loop (HITL) flow and direct Python pipeline runner: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed 12 integration tests on live PostgreSQL, pause and resume demonstration on Mysuru corridor, clean ruff linting, and strict mypy typing)
   - [x] Mysuru opening hours acceptance run: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed 122 tests across unit and PostgreSQL integration suites, ruff, strict mypy, and live Bengaluru to Mysuru pipeline trace)
   - [x] Source-backed local food research: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed unit test suite, strict mypy typing, ruff linting, and live Bengaluru to Mysuru pipeline trace)
   - [x] Source-backed hidden-place research: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed 11 hidden-place unit tests, 101 regression and PostgreSQL hours integration tests, ruff, strict mypy, and live Mysuru pipeline trace)
   - [x] Backend acceptance and hidden-place route eligibility: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed 4 live scenarios including Bengaluru to Mysuru HITL pause and resume, standalone detour reroute, fail-closed closure, and Raniganj to Ooty degradation)
   - [x] Mysuru Palace activity-scoped hours and backend acceptance follow-ups: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed 114 targeted unit tests, 17 PostgreSQL integration tests, ruff, strict mypy, v6 mixed-mode local Valhalla scheduling PASS at 13:47:23 to 14:47:23 IST, and v7 live Bedrock Nova Lite + Open-Meteo + SerpAPI + local Valhalla baseline PASS)
   - [x] Explicit must-visit bounded place lookup and Ooty live HITL replay: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed 147 unit and PostgreSQL integration tests, ruff, strict mypy, and v11 live Ooty replay scheduling Government Botanical Garden at 16:48:33 to 17:48:33 IST with honest partial status)
   - [x] Scraped page SEO title entity-match fallback for claim ingestion: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed 117 unit and PostgreSQL integration tests, ruff, and strict mypy; v12/v13 live Ooty hours closure remains PENDING when search returns 403/excerpt-less pages)
   - [x] Final backend E2E verification at 7efe5c9 (tree identical to 2124a30): [verify.md](../specs/0007-trip-planner-e2e/verify.md) (HITL pause/resume, Ooty lookup/scheduling, Mysuru standalone optimizer baseline/closure/infeasible, and 20 bounded-fallback tests PASS; Ooty hours PENDING; Mysuru Palace verified 10:00-17:30 IST with follow-up on live INFEASIBLE dispatch)
   - [x] Resolve Mysuru required-stop scheduling infeasibility: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (prevented `destination` centroids from hijacking venue/hours claims in `claim_ingestion.py`, passed 112 unit & PostgreSQL integration tests, ruff, strict mypy, fresh `pro` review APPROVE, and live HITL replay scheduling Mysuru Palace at 12:47:42-13:47:42 IST)
   - [x] Separate venue locality evidence from page navigation: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (stripped semantic nav/header/footer/aside in `scrape.py`, bounded `city_hint` and tour-package nav exemptions in `claim_ingestion.py`, passed 79 unit & PostgreSQL integration tests, ruff, strict mypy, fresh `pro` review APPROVE, and live HITL replays closing Ooty verified hours at 07:00-18:30 IST with Government Botanical Garden scheduled 16:48:33-17:48:33 IST)
   - [x] Improve multi-day itinerary pacing where brief supports it: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (added `daily_windows` across dispatch, OR-Tools `RemoveInterval`, worker hydration, replanning, and multimodal; passed 85 unit & PostgreSQL integration tests, ruff, strict mypy, fresh `pro` review APPROVE, and live Ooty `v16` / Mysuru `v6_paced` replays eliminating Day 1 drops with `route_status: FEASIBLE`)
   - [x] Rehearse multi-agent trip planner and standalone route optimizer demos: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (rehearsed direct Python backend on tested commit 6ed2b99f; Demo 1 Ooty HITL pause and resume, multi-day pacing, and GeoJSON geometry PASS; Demo 2 standalone optimizer baseline, closure detour, and inescapable closure PASS; demo runbook in swena_demo_runbook.md; live hours PENDING on Wikipedia 429; live LAYA untested)
   - [x] Road routing and multi agent research pre frontend verification: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (Valhalla straight line limits 400km matrix / 1200km route on test instance 8003, Raniganj to Ooty over limit road request, bounded fallback attempt ledger with 3 attempt probe cap and HTTP 429 block, standalone recalculation with departure shift +2h and St. Philomena window fit, road closure replan with preserved completed stop and detour avoidance, inescapable closure fail closed INFEASIBLE, Bengaluru to Ooty and Mysuru live HITL pipeline acceptance runs with multi day pacing and truthful budget partitioning, research worker audit across SerpAPI and Scrapling web discovery, live Open Meteo weather at stop arrival IST times, authoritative advisory checks without stale warnings, food dish claims and hidden place public access gating, research only rail exclusion, 33 unit and integration tests passing, and supported UI output states)
   - [x] Close frontend handoff evidence gaps: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (Bengaluru to Hyderabad matrix 154 error and 2 probe point to point recovery PASS with Route 78581148 FEASIBLE; first failing stage on multi stop brief isolated to service.py local hydration eating fallback budget; blog vs official domain audit PASS; dish to venue Guru Sweet Mart and hidden place Melody World Wax Museum PASS; dated rail option PENDING; active vs stale advisory handling PASS; Mysuru brief restaurants in sightseeing stops identified; 5 serialized frontend handoff payloads captured and HITL resume contract verified)
   - [x] Raw Python pipeline Slice 1 durable progress streaming: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed 19 PostgreSQL integration tests, monotonic advisory sequence locking, owner isolation, disconnect and reconnect without duplicates, streaming past proposal publication through terminal outcome, clean terminal attach, and separate heartbeat metrics)
   - [x] Raw Python pipeline Slice 2 parallel research, budget restoration, and advisory regressions: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed all 11 tests in test_parallel_research_coordination.py, 34 suite tests in 34.15s, restored durable 3 attempt fallback cap with 50 km local cluster leg exemption under lease fencing, bounded local hydration tracking, departure time filtering for expired closures, verified applicable closure routing constraint, missing advisory ADVISORY_UNKNOWN, regional dining keyword classification, and direct Python runner benchmark showing 69.3% runtime reduction from 26.4s to 8.1s)
   - [x] Raw Python pipeline Slice 3 event triggered route replanning: [verify.md](../specs/0007-trip-planner-e2e/verify.md) (passed 10 PostgreSQL integration tests in test_event_triggered_replanning.py, 44 full regression tests in 106.02s, split transaction streaming while provider open, atomic parent/version revalidation on approval, and combined direct Python trace)
   - [x] Secure trip drafts before frontend integration: passed FastAPI + isolated PostgreSQL integration test (`test_trip_draft_ownership_lifecycle.py`) covering 401 unauthenticated, JWT-derived `owner_id`, 403 cross-owner denial with zero DB mutation, v1->v2 brief edit, 409 stale version, `command_id` replay, and 202 `/plans` start, plus `frontend/schema.ts` OpenAPI regeneration and `npx tsc --noEmit`
   - [x] Connect dashboard to authenticated durable trip planning: passed Playwright browser acceptance (`e2e/dashboard-durable-planning.spec.ts`) against FastAPI + isolated PostgreSQL/PostGIS + local Valhalla (LAYA off) covering expired session, authenticated create -> `/plans` -> `DATE_RANGE` question -> answer -> reload cursor reconnect -> published itinerary, and real partial/no-geometry result (plus `CHOICE`/`TEXT`/409 refresh and account-switch recovery), `test_job_surfaces.py` (5/5), `tsc --noEmit`, and `eslint` (0 errors, 0 warnings)
   - [x] Build Your Journeys with cross-device trip resume: passed `test_trip_list_pagination_and_isolation.py` + `e2e/your-journeys-cross-device-resume.spec.ts` (fresh browser context with empty `sessionStorage` resuming `WAITING_USER` job from cursor 0 without creating a new execution, plus cross-owner denial), regenerated `frontend/schema.ts`, updated `frontend/API.md`, `tsc --noEmit`, and `eslint`
   - [x] Pin planner release candidate and verify resume links (`27899f0`): hardened `JobStatusResponse.trip_id`/`is_expired` deep-link mismatch rejection and expired/superseded recovery actions, labeled Your Journeys page-scoped filtering, passed 12/12 backend integration tests, `ruff`, `mypy`, `tsc`, `eslint`, and 6/6 Playwright tests (LAYA off); open: public advisory-triggered replanning, public detour approval, and progress latency target
- [x] Review it (fresh model): `/check review 0007-trip-planner-e2e`
   - [x] Slice 1 provider neutral language model client contracts and offline fixtures: [2026-10-29-trip-planner-llm-slice1.md](../reviews/2026-10-29-trip-planner-llm-slice1.md) (Approve)
   - [x] Slice 2 Open Meteo weather service, forecast horizon policy, and corridor weather aggregator: [2026-10-31-trip-planner-weather-slice2.md](../reviews/2026-10-31-trip-planner-weather-slice2.md) (Approve)
   - [x] Slice 3 place candidate registration, spatial corridor validation, and deterministic claim eligibility gate: [2026-10-31-trip-planner-candidate-slice3.md](../reviews/2026-10-31-trip-planner-candidate-slice3.md) · [2026-11-01-main.md](../reviews/2026-11-01-main.md) (Approve)
   - [x] Slice 4 route optimizer task dispatch, interrupt boundary, worker resume, and trip linking: [2026-11-01-main.md](../reviews/2026-11-01-main.md) (Approve)
   - [x] Slice 5 end to end trip planner graph compilation, budget calculation, and atomic proposal publication under pessimistic locking: [2026-11-02-main.md](../reviews/2026-11-02-main.md) (Approve)
   - [x] Slice 6 REST API updates and Next.js frontend itinerary view integration: [2026-11-03-main.md](../reviews/2026-11-03-main.md) · [2026-11-04-main.md](../reviews/2026-11-04-main.md) (Approve)
   - [x] Live provider wiring for Bedrock LLM research and ranking and Open Meteo weather graph integration: [2026-11-05-main.md](../reviews/2026-11-05-main.md) (Approve)
   - [x] Slice 8A bounded search backed vertical slice: [2026-11-07-main.md](../reviews/2026-11-07-main.md) (Approve)
   - [x] Non-hallucinatory search query planning, place discovery via SerpAPI with real geolocation coordinates, multi-site consensus ranking, and API timing middleware: [2026-11-14-main.md](../reviews/2026-11-14-main.md) (Approve)
   - [x] Slice 8 worker shutdown and residual work isolation: [2026-11-17-worker-shutdown-residual-work.md](../reviews/2026-11-17-worker-shutdown-residual-work.md) (Approve with nits)
   - [x] Slice 8 residual thread isolation and bounded container executor: [2026-11-17-residual-thread-isolation.md](../reviews/2026-11-17-residual-thread-isolation.md) (Approve with nits)
   - [x] Slice 8 production browser DNS saturation correction: [2026-11-18-production-dns-saturation.md](../reviews/2026-11-18-production-dns-saturation.md) (Approve with nits)
   - [x] Slice 8 API to runner start contract correction: [2026-11-18-api-to-runner-start-contract.md](../reviews/2026-11-18-api-to-runner-start-contract.md) · [2026-11-19-api-to-runner-start-contract.md](../reviews/2026-11-19-api-to-runner-start-contract.md) (Approve with nits)
   - [x] Bounded destination research coverage and search routing: [2026-11-19-destination-research-coverage.md](../reviews/2026-11-19-destination-research-coverage.md) · [2026-11-20-destination-research-coverage.md](../reviews/2026-11-20-destination-research-coverage.md) (Approve with nits)
   - [x] Research policy enforcement and credential safe logging: [2026-11-20-research-policy-and-credential-safety.md](../reviews/2026-11-20-research-policy-and-credential-safety.md) · [2026-11-20-research-policy-re-review.md](../reviews/2026-11-20-research-policy-re-review.md) (Approve)
   - [x] Bounded and semantically correct route optimizer dispatch: [2026-11-21-feat-0007-optimizer-dispatch.md](../reviews/2026-11-21-feat-0007-optimizer-dispatch.md) (Approve)
   - [x] Valhalla matrix distance rejection recovery: [2026-11-22-0007-valhalla-distance-rejection-recovery.md](../reviews/2026-11-22-0007-valhalla-distance-rejection-recovery.md) (Approve)
   - [x] Restrict Valhalla matrix distance rejection recovery to TRAVEL: [2026-11-22-0007-restrict-distance-recovery-to-travel.md](../reviews/2026-11-22-0007-restrict-distance-recovery-to-travel.md) (Approve)
   - [x] Correct lodging night budget accounting: [2026-11-22-0007-correct-lodging-night-budget-accounting.md](../reviews/2026-11-22-0007-correct-lodging-night-budget-accounting.md) (Approve)
   - [x] Finish lodging budget review follow ups: [2026-11-23-0007-lodging-budget-review-followups.md](../reviews/2026-11-23-0007-lodging-budget-review-followups.md) (Approve)
   - [x] Correct overnight waiting and attraction visit boundaries: [2026-11-23-0007-overnight-waiting-and-attraction-boundaries.md](../reviews/2026-11-23-0007-overnight-waiting-and-attraction-boundaries.md) (Approve)
   - [x] Human in the loop (HITL) flow and direct Python pipeline runner: [2026-11-23-0007-backend-hitl-flow-and-direct-runner.md](../reviews/2026-11-23-0007-backend-hitl-flow-and-direct-runner.md) (Approve with nits)
   - [x] Human in the loop (HITL) review findings and direct runner acceptance: [2026-11-24-0007-hitl-review-findings-and-direct-runner.md](../reviews/2026-11-24-0007-hitl-review-findings-and-direct-runner.md) (Blocked)
   - [x] Bounded Valhalla fallback and truthful partial itineraries: [2026-11-24-valhalla-bounded-fallback.md](../reviews/2026-11-24-valhalla-bounded-fallback.md) (Approve)
   - [x] Mysuru opening hours acceptance run: [2026-11-25-0007-mysuru-hours-acceptance.md](../reviews/2026-11-25-0007-mysuru-hours-acceptance.md) (Approve)
   - [x] Source-backed local food research: [2026-11-25-0007-food-research.md](../reviews/2026-11-25-0007-food-research.md) (Approve)
   - [x] Source-backed hidden-place research: [2026-11-25-0007-hidden-places.md](../reviews/2026-11-25-0007-hidden-places.md) (Approve with nits)
   - [x] Backend acceptance and hidden-place route eligibility: [2026-11-26-0007-backend-acceptance.md](../reviews/2026-11-26-0007-backend-acceptance.md) (Request changes)
   - [x] Mysuru Palace hours scoping and backend acceptance follow-ups: [2026-11-26-0007-mysuru-hours-and-review-fixes.md](../reviews/2026-11-26-0007-mysuru-hours-and-review-fixes.md) (Approve with nits)
   - [x] Explicit must-visit bounded place lookup: [2026-11-26-0007-must-visit-place-lookup.md](../reviews/2026-11-26-0007-must-visit-place-lookup.md) (Approve)
   - [x] Raw Python pipeline Slice 1 durable progress streaming: [2026-11-30-0007-slice1-durable-progress-streaming.md](../reviews/2026-11-30-0007-slice1-durable-progress-streaming.md) (Approve)
   - [x] Raw Python pipeline Slice 2 parallel research and bounded worker coordination: [2026-11-30-0007-slice2-parallel-research-coordination.md](../reviews/2026-11-30-0007-slice2-parallel-research-coordination.md) (Approve)
   - [x] Raw Python pipeline Slice 2 budget and advisory regressions: [2026-12-01-0007-slice2-budget-and-advisory-regressions.md](../reviews/2026-12-01-0007-slice2-budget-and-advisory-regressions.md) (Approve)
   - [x] Raw Python pipeline Slice 3 event triggered route replanning: [2026-12-01-0007-slice3-event-triggered-replanning.md](../reviews/2026-12-01-0007-slice3-event-triggered-replanning.md) · [2026-12-01-0007-slice3-hardening-and-combined-flow.md](../reviews/2026-12-01-0007-slice3-hardening-and-combined-flow.md) (Approve)
   - [x] Secure trip drafts before frontend integration: [2026-12-02-0007-secure-trip-drafts.md](../reviews/2026-12-02-0007-secure-trip-drafts.md) (Approve with nits)
   - [x] Connect dashboard to authenticated durable trip planning: [2026-12-02-0007-dashboard-durable-planning.md](../reviews/2026-12-02-0007-dashboard-durable-planning.md) · [2026-12-02-0007-verify-real-partial-results-and-recovery.md](../reviews/2026-12-02-0007-verify-real-partial-results-and-recovery.md) (Approve)
   - [x] Build Your Journeys with cross-device trip resume: [2026-12-03-0007-your-journeys-cross-device-resume.md](../reviews/2026-12-03-0007-your-journeys-cross-device-resume.md) (Approve with nits)
   - [x] Pin planner release candidate and verify resume links: [2026-12-03-0007-planner-rc-verify-and-resume-links.md](../reviews/2026-12-03-0007-planner-rc-verify-and-resume-links.md) (Approve)
- [ ] Test it: `/test 0007-trip-planner-e2e`
- [ ] Document it: `/document 0007-trip-planner-e2e`

Spec 0007 (`docs/specs/0007-trip-planner-e2e/index.md`, Status: In Progress) · code in `backend/src/functions/orchestrator/graphs/trip_planner/`, `backend/src/functions/orchestrator/llm/`, `backend/src/functions/orchestrator/weather/`, `backend/src/functions/orchestrator/evidence/`, `backend/src/functions/api/routes/trips.py`, and `frontend/src/app/trips/[id]/`
