# Code Review: 0007 Slice 3 Hardening and Combined Raw Python Flow (`4c9be0d738679343439a1dbe1eacdf18ded19335`)

Date: 2026-12-01
Spec: `0007-trip-planner-e2e` (Slice 3 Hardening and Combined Flow)
Reviewed SHA: `4c9be0d738679343439a1dbe1eacdf18ded19335` (diff hash `578a0c4e632b6c47c789285b244b85d0264381c241f7cad0a18ccda0183333fc`)
Reviewer: Senior Code Reviewer
Verdict: **APPROVE**

## Summary
This review covers the Slice 3 concurrency hardening and combined direct Python pipeline trace. `EventTriggeredReplanService.process_restriction_event` now splits its transaction boundary so `RESTRICTION_DETECTED` and `REPLAN_STARTED` commit and release all database locks before external route computation begins, preserving duplicate delivery and crash recovery idempotency. `EventTriggeredReplanService.submit_replan_approval` now acquires canonical locks (`TravelerQuestionModel`, `ExecutionModel`, `TripModel`) and revalidates `trip.current_route_id` and `parent_route_version` atomically before accepting the answer or activating the candidate, and handles duplicate approvals idempotently without republishing.

## Findings
Blocker: None
Major: None
Minor: None

## Verification Run
1. `pytest`: 45 passed in 128.73s across `test_durable_progress_streaming.py`, `test_hitl_pipeline.py`, `test_parallel_research_coordination.py`, `test_valhalla_fallback_durable_cap.py`, and `test_event_triggered_replanning.py` (including early progress streaming, stale/duplicate approval, and in-flight duplicate + dead-worker lease recovery regressions).
2. `ruff check` and `mypy`: 0 issues across all touched files.
3. Combined direct Python trace (`backend/scripts/run_combined_pipeline_trace.py`): passed end to end with live Valhalla (`https://valhalla1.openstreetmap.de`), verifying planning HITL, parallel research, routed itinerary, controlled closure injection, streamed progress, detour proposal, traveler approval, versioned route activation, and inescapable closure fail closed handling.
