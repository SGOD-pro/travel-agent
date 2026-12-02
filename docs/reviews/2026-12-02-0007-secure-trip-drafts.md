# Code Review: 0007 Secure Trip Drafts Before Frontend Integration

**Date:** 2026-12-02
**Branch:** `main` (base revision `3e4558567bb9ffa2ec44de2db27079a9d358ab01` + uncommitted changes)
**Reviewer note:** Reviewed inline on the author model family (no separate contrast model invoked; treat as a single-model review).

## Verdict: Approve with nits

## Summary of Reviewed Changes

- `backend/src/functions/api/routes/trips.py`:
  - Removed `owner_id` from `CreateTripRequest` (breaking DTO change).
  - Added `Depends(get_current_user)` to `create_trip` (`POST /api/v1/trips`) and derived `Trip.owner_id` from `current_user.id`.
  - Added `Depends(get_current_user)` to `update_trip_brief` (`POST /api/v1/trips/{trip_id}/brief`) and enforced `trip.owner_id != current_user.id` -> `403 Forbidden` (after `404 Not Found` check, before `commit_version`).
  - Preserved `expected_base_version` optimistic locking (`409 Conflict`) and `command_id` idempotent replay.
  - Kept legacy `/plan` and `/exports` handlers unchanged and gated for production.
- Callers updated for `CreateTripRequest` and auth:
  - `backend/tests/integration/test_api_to_runner_start_contract.py`
  - `backend/scripts/run_live_backend_journey.py`
  - `frontend/src/app/dashboard/page.tsx`
- New isolated PostgreSQL integration test:
  - `backend/tests/integration/test_trip_draft_ownership_lifecycle.py`
- Contract and docs:
  - `frontend/schema.ts` regenerated from FastAPI OpenAPI (`CreateTripRequest` no longer includes `owner_id`).
  - `frontend/API.md` updated to unlock `POST /api/v1/trips` and `POST /api/v1/trips/{trip_id}/brief` while keeping `/plan` and `/exports` gated.

## Findings

### Minor / Nits

1. **`frontend/src/app/dashboard/page.tsx` still sends unauthenticated `fetch` in `triggerPlanning`**: `owner_id` was removed from the request body, but wiring `Authorization: Bearer ...` and migrating from `/plan` to `/plans` is deferred to the later frontend page integration slice.
2. **`CreateTripRequest` ignores extra fields by default**: Pydantic v2 `BaseModel` defaults to `extra="ignore"`, so any caller that still sends `owner_id` will have it silently ignored rather than rejected with `422`. Ownership is still safely derived from `current_user.id`.
