# Orchestrator Execution Engine

## Overview

The orchestrator execution engine handles the durable execution, outbox relay, fenced task distribution, lease recovery, and LangGraph checkpoint reconciliation for SWENA asynchronous workflows. It ensures at-least-once queue delivery and exactly-once state machine progression using PostgreSQL as the single source of truth.

## Key files

| File | Owns |
|---|---|
| `models.py` | Canonical SQLAlchemy models for executions, tasks, worker results, outbox events, and completion receipts. |
| `daemon.py` | Continuous background process that manages queue polling and scheduler loops. |
| `consumer.py` / `completion_consumer.py` / `worker_consumer.py` | SQS message consumers using `asyncio.gather` for concurrent processing and partial batch responses. |
| `checkpointer.py` | Transaction-bound checkpointer that buffers writes and flushes atomically with the SQLAlchemy session. |
| `job_events.py` | Transactional timeline event recording, advisory locked sequence allocation, and owner scoped cursor reading. |
| `reconciliation.py` | Deduplicates completion events, resumes LangGraph execution safely using accepted result markers, and maintains execution state. |
| `fencing.py` | Fenced worker claim and lease renewals utilizing skip-locked patterns. |

## Commands

```bash
# Verify End-to-End trace
uv run python tests/integration/verify_e2e_trace.py
```

## Conventions

- **Transaction Boundaries**: Each execution phase (job acceptance, task dispatch, worker claim, worker result, relay, and graph resume) must execute within precisely defined, isolated database transactions. No transaction is held open while awaiting network calls or long-running computations.
- **Worker Fencing**: Task claiming and completion are protected by monotonic attempt counters and unique `lease_token`s. Stale workers whose leases have expired can never overwrite newer results or advance task state.
- **Checkpoint Rollback**: The `TransactionBoundCheckpointer` buffers checkpoint writes and clears them only after successful DB execution. A failure mid-flush retains pending writes for a clean retry.
- **SQS Partial Batch Responses**: Message handlers appropriately return `{ "itemIdentifier": message_id }` for individual message failures inside an `asyncio.gather` loop to leverage AWS Lambda's partial batch failure contract.
- **Stalled Receipts**: Recovery relies on `event_type` from `CompletionReceiptModel` instead of hardcoded strings to accurately identify the stalled event type (e.g., `TASK_COMPLETED`).
- **Orphan Tasks Cleanup**: The daemon uses a bounded timeout (`asyncio.wait(..., timeout=2.0)`) during shutdown cancellation to prevent zombie asyncio tasks while avoiding indefinite hangs.
- **Boundary Isolation**: Generic worker consumer dispatches only registered workers via executor registry; dedicated worker domains such as evidence collection route via dedicated queues and consumers without reverse imports into orchestrator.
- **Atomic Decision Persistence**: Graph runner persists decision envelopes in laya_decisions alongside pending tasks, outbox events, and checkpoint state under execution fencing.
- **Standalone Reconciliation Isolation**: Standalone completion reconciliation scopes strictly to standalone optimizer workflows (ROUTE_OPTIMIZATION, ROUTE_REPLAN, OPTIMIZER, ROUTE_OPTIMIZER) which terminalize directly to SUCCEEDED. Graph workflows (ROUTE_OPTIMIZER_GRAPH, TRAVEL) transition from WAITING_TASKS to RUNNING and stage EXECUTION_RESUME for state machine continuation.
- **Authoritative Execution Identity & Start Contract**: GraphRunnerService.handle_execution_start strictly validates execution owner and trip identity against the authoritative execution record (ExecutionModel.owner_id and ExecutionModel.trip_id), rejecting mismatches with ExecutionOwnerMismatchError and ExecutionTripMismatchError. Canonical state fields (status, execution_id, owner_id, trip_id) in initial_state strictly override payload attributes, and trip_id is stripped if the execution record carries no trip. The consumer parses canonical outbox payloads via event_id and payload with backward compatible fallbacks to id and payload_ref, and rejects non dict payloads from contaminating graph state.
- **Human in the Loop Wait Barrier**: When graph planning pauses for traveler input, the runner transitions execution status to WAITING_USER, releases the runner lease, and records QUESTION_ASKED without keeping database transactions or background loops open.
- **Human in the Loop Answer Handling**: Traveler answer submissions enforce row lock ordering (TravelerQuestionModel before ExecutionModel before TripModel with SELECT ... FOR UPDATE), recheck deadlines and execution status after lock waits, and reject stale answers without mutating the newer brief when the trip brief advances independently.
- **Job Events Sequence Locking and Cursor Streaming**: Timeline sequence allocation is serialized per execution using PostgreSQL transaction scoped advisory locks (pg_advisory_xact_lock on the execution identifier hash), avoiding deadlocks across worker fencing and root table locks. Event reads are owner scoped, replay unacknowledged events idempotently, filter rolled back transactions, and cleanly drain through terminal execution outcomes past proposal publication.
- **Parallel Research Coordination and Bounded Joins**: Independent research tasks (attractions, hours, dining, lodging, transit advisories, hidden places, and corridor weather) are partitioned into required and optional slices. The explicit join barrier advances immediately when required research is satisfied, while optional research waits up to bounded timeouts without delaying publication. Late arriving optional task outputs are persisted cleanly to worker results and task state without mutating published proposals or restarting the graph solve. Local cluster routing legs under 50 km bypass inter city route probe budget reservations under active lease fencing, while inter city transit legs strictly enforce the durable cap of 3 fallback attempts per execution. Road closures filter out expired restrictions based on trip departure time, and missing or unverified advisories resolve safely to ADVISORY_UNKNOWN without hard exclusions.
- **Event Triggered Route Replanning**: Controlled restriction events (`RoadRestrictionEvent`) are evaluated against authority, freshness, vehicle mode, and route version. `EventTriggeredReplanService.process_restriction_event` uses a split transaction boundary with durable lease claiming (`ExecutionModel.lease_token` and `lease_expiry`): Phase 1 claims the lease, commits `RESTRICTION_DETECTED` and `REPLAN_STARTED`, and releases all database locks before external route computation (blocking concurrent in-flight duplicates with `IN_FLIGHT_DUPLICATE` while allowing expired-lease dead-worker recovery); Phase 2 computes the detour without holding DB locks; and Phase 3 re-acquires canonical locks (`ExecutionModel` then `TripModel`), verifies the lease token, and persists/stages HITL. `submit_replan_approval` revalidates `trip.current_route_id` and `parent_route_version` atomically under lock before accepting answers or activating candidates, and handles duplicate approvals idempotently without republishing.
- **Active Wait Batch Scoping**: `GraphRunnerService` persists `task_ids` in `TASKS_DISPATCHED` `safe_payload` when entering `WAITING_TASKS`. `CompletionReconciliationService` (`reconcile_task_event` and `check_and_resume_bounded_joins`) and `GraphRunnerService.handle_execution_resume` scope their task-join and active-task checks to the latest `TASKS_DISPATCHED.safe_payload["task_ids"]` (falling back to all execution tasks for legacy jobs without `task_ids`), preventing historical or skipped optional tasks from prior stages from affecting the current wait batch.
- **Earliest Task Deadline Enforcement (AC-20)**: `GraphRunnerService._apply_graph_outcome` computes `task_deadline = min(execution.deadline_at, now + timedelta(seconds=task_seconds))`, capping optional research tasks (`is_required=False` on non-optimizer workers) at 45 seconds while preserving any shorter `deadline_seconds`. `WorkerFencingService` and `TaskRecoveryService` enforce `task.deadline_at <= now` and `execution.deadline_at <= now`.
