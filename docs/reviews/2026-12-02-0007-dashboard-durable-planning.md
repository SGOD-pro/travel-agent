# Code Review: 0007 Connect Dashboard to Authenticated Durable Trip Planning

**Date:** 2026-12-02
**Branch:** `main` (base revision `8a3dfe3339922360eea793da49694907b992b5cc` + uncommitted changes)
**Reviewer note:** Reviewed inline on the author model family (no separate contrast model invoked; treat as a single-model review).

## Verdict: Approve with nits

## Summary of Reviewed Changes

- `frontend/src/app/dashboard/page.tsx`:
  - Replaced local mock schedule/budget/weather calculation and legacy `/plan` call with authenticated `POST /api/v1/trips` (`{ brief }`) and `POST /api/v1/trips/{trip_id}/plans` (`Idempotency-Key`, `{"workflow": "TRAVEL"}`).
  - Retains `savedTripId` and `pendingIdempotencyKey` on `/plans` failure so retries reuse the same trip and key.
  - Uses `frontend/job-timeline.ts` (`createJobApi`, `watchJob`) for cursor-based polling, `sessionStorage` cursor/event persistence scoped to `user.id`, deduplicated event application, explicit `reconnecting`/`disconnected` states separate from `cancel`, and real `pending_questions` rendering/submission (`DATE_RANGE`, `CHOICE`, `FREE_TEXT`).
  - Loads `GET /api/v1/trips/{trip_id}/itinerary` on `SUCCEEDED`/`PARTIAL` and renders `CorridorMapWrapper`, `CorridorWeatherAdvisory`, `budget_lines`, and `editorial_recommendations` without inventing polylines or fallback schedules.
- `backend/tests/integration/test_job_surfaces.py`:
  - Updated `test_timeline_ordering_pagination_and_rollback_consistency` to assert the documented empty-page cursor behavior (`p4_cursor == 5` when empty) and prove a newly recorded 6th event is read once from that cursor.
- `docs/reference/API.md`:
  - Reconciled with `frontend/API.md` so `frontend/API.md` is the single wire-contract owner and `docs/reference/API.md` links to it.
- `frontend/e2e/dashboard-durable-planning.spec.ts`:
  - Browser acceptance suite covering expired-session sign-in gate, full authenticated create -> durable start -> `DATE_RANGE` question -> answer -> page reload cursor reconnect -> published itinerary with local Valhalla, and partial/no-geometry rendering.

## Findings

### Minor / Nits

1. **`react-hooks/set-state-in-effect` warnings (2 warnings, 0 errors) in `dashboard/page.tsx`**: Both the `?corridor=` preset initializer and the `sessionStorage` restore `useEffect` call `setState` synchronously on mount. Behavior is guarded by `restoredForUserRef`, so there is no loop, though deriving initial state lazily or via reducer could silence the React compiler warning later.
2. **Partial/no-geometry browser test uses route interception for the `PARTIAL` job/itinerary response**: The routed happy path ran end-to-end against real FastAPI + PostgreSQL/PostGIS + local Valhalla (`route_id=07438153-56ec-4700-914d-bbee9c0178b6`), while the partial/no-geometry UI case used Playwright route fulfillment to deterministically exercise `ROUTING_UNAVAILABLE` and `map_geojson: null`.
