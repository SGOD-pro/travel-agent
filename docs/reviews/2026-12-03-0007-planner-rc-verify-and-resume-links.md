# Code Review: 0007 Pin Planner Release Candidate and Verify Resume Links

**Date:** 2026-12-03
**Branch:** `main` (committed release candidate `27899f0f208f89f093036b1bc23fa77b7fa4198e` + boundary hardening patch)
**Reviewer note:** Reviewed inline on the author model family (no separate contrast model invoked; treat as a single-model review).

## Verdict: Approve

## Summary of Reviewed Changes

- `backend/src/functions/api/routes/jobs.py`:
  - Added optional, backwards-compatible `trip_id: uuid.UUID | None = None` and `is_expired: bool = False` to `JobStatusResponse`, populated from `execution.trip_id` and active deadline expiry (`execution.deadline_at <= datetime.now(UTC)`).
- `frontend/src/app/dashboard/page.tsx`:
  - Rejects deep links (`/dashboard?trip_id=...&job_id=...`) when `snapshot.trip_id` does not match `trip_id` (both during initial `getJob` preflight and during `watchJob` polling), with zero new executions created.
  - Stops polling and renders an explicit recovery banner (`Start New Plan` + `Back to Your Journeys`) when `is_expired` or `SUPERSEDED`/`FAILED`/`CANCELLED`.
- `frontend/src/app/journeys/page.tsx`:
  - Labels loaded-page filter scope (`Filtering loaded page (N of total journeys)`) when `total > items.length`, and shows a page-scoped empty match message with `Clear filters` instead of an account-wide `"No saved journeys yet"` message.
- `frontend/schema.ts` & `frontend/e2e/your-journeys-cross-device-resume.spec.ts`:
  - Regenerated `frontend/schema.ts` from OpenAPI and added Playwright coverage for mismatched `trip_id`/`job_id` deep links, `SUPERSEDED` recovery, and multi-page Your Journeys filtering.

## Open Items Tracked

- Public advisory-triggered replanning remains open.
- Public detour approval remains open.
- Progress latency target (under 3 s backend target vs. last reported 10.66 s gap) remains open.
