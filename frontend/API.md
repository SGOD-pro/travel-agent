# SWENA HTTP API and frontend integration

Backend reference revision `48d8b129c86e3c2fe7910c8f786f9ff126005e0a`. The mounted FastAPI routes and their Pydantic models define the wire contract. [Generated TypeScript](./schema.ts) contains the HTTP types. [Job transport](./job-timeline.ts) implements the polling adapter used by the flow below.

## Mounted backend endpoints

Use the full paths in this table. Request and response names correspond to OpenAPI schemas. “Hold” indicates a mounted handler that the production frontend should leave disconnected until the stated gap is closed.

| Method and path | Request | Success | Frontend behavior |
|---|---|---|---|
| `GET /health` | None | `200` status, service, version | Liveness only. Use job reads for actual planning state. |
| `GET /api/v1/trips` | Optional `limit` (1–50, default 20) and `offset` (default 0) | `200 TripListResponse` | Owner-scoped paginated trip list ordered by `updated_at DESC, id DESC` with `display_label`, `resumable_job_id`, `resumable_job_status`, `latest_job_status`, and `has_published_itinerary`. |
| `POST /api/v1/trips` | `CreateTripRequest` (requires Bearer auth; `owner_id` derived from token) | `201 TripResponse` | Creates a versioned draft owned by the authenticated user, including briefs with missing dates. |
| `GET /api/v1/trips/{trip_id}` | Trip ID | `200 TripResponse` | Load the current brief, version, and route ID. |
| `POST /api/v1/trips/{trip_id}/brief` | `UpdateBriefRequest` (requires Bearer auth; owner-scoped) | `200 TripResponse` | Enforces trip ownership (`403` cross-owner, `404` missing), `expected_base_version` (`409` stale), and `command_id` idempotent replay. |
| `POST /api/v1/trips/{trip_id}/plan` | Trip ID | `200 PlanJobResponse` | Legacy inline graph path. Use `/plans` for durable planning. |
| `POST /api/v1/trips/{trip_id}/plans` | `StartPlanRequest`, required `Idempotency-Key` | `202 AcceptedPlanResponse` | Send `{"workflow":"TRAVEL"}`. The persisted brief supplies the execution scope and budget. `planning_options` is reserved. |
| `GET /api/v1/trips/{trip_id}/itinerary` | Trip ID | `200 ItineraryResponse` | Published schedule, budget, route/map, attractions and hidden-place research, must-visit conflicts, and research coverage. `409` while planning with no published proposal, `404` when a proposal does not exist. |
| `GET /api/v1/trips/{trip_id}/weather` | Trip ID | `200 TripWeatherResponse` | Show weather status and source attribution. `404` without published itinerary data. |
| `GET /api/v1/jobs/{job_id}` | Optional `cursor` and `limit` | `200 JobStatusResponse` | Job status, pending questions, and an event page in `timeline`. |
| `GET /api/v1/jobs/{job_id}/events` | Optional `cursor` and `limit` | `200 JobEventsPageResponse` | Event-only replay or pagination. |
| `POST /api/v1/jobs/{job_id}/responses` | `QuestionAnswerRequest` | `200 AnswerSubmissionResult` | Submit a planner question. A duplicate can return `is_duplicate: true`. |
| `POST /api/v1/jobs/{job_id}/cancel` | Optional `CancelJobRequest` | `200 CancelJobResponse` | Render returned `status` and `cancelled`. A job that finished first can remain succeeded. |
| `POST /api/v1/optimization/routes` | `RouteRequest`, optional `Idempotency-Key` | `202 AcceptedRouteResponse` | Solve edited waypoints asynchronously. Client should supply a stable key for retries. |
| `GET /api/v1/optimization/routes/by-job/{job_id}` | Job ID | `200 OptimizedRoute` | Look up a route produced by an optimization job. |
| `GET /api/v1/optimization/routes/{route_id}` | Route ID | `200 OptimizedRoute` | Read solver status, schedule, legs, skipped stops, and diagnostics. |
| `GET /api/v1/optimization/routes/{route_id}/map` | Route ID | `200 RouteMapGeoJsonResponse` | Read authoritative GeoJSON. Keep stop list usable without geometry. |
| `GET /api/v1/optimization/routes/{route_id}/versions` | Route ID | `200 RouteVersionHistoryResponse` | Show parent/child route lineage. |
| `POST /api/v1/optimization/routes/{route_id}/replans` | `RouteReplanRequest`, optional `Idempotency-Key` | `202 AcceptedRouteResponse` | Explicit manual replan. Send `current_location`, `replan_at`, `completed_stop_ids`, and the known `expected_previous_version`. |
| `POST /api/v1/trips/{trip_id}/exports` | `ExportTripRequest` | `202 ExportJobResponse` | Export job plus artifact ID. **Hold for ownership and worker/download verification.** |
| `GET /api/v1/artifacts/{artifact_id}` | Artifact ID | `200 ArtifactResponse` | Export metadata/status. **Hold for ownership verification.** |
| `GET /api/v1/artifacts/{artifact_id}/download` | Artifact ID | `200` binary response | Currently reads a local PDF filename regardless of requested format. `409` while unready, `404` for missing artifact or payload. **Hold.** |
| `GET /api/v1/benchmarks` | None | `200` benchmark report | Diagnostics endpoint. The OpenAPI response is a generic JSON object. |
| `POST /api/v1/support/inquiries` | `ContactInquiryRequest` | `201 ContactInquiryResponse` | Acknowledges and logs the intake. Delivery and response time require separate verification. |

FastAPI also provides `GET /openapi.json`, `/docs`, `/docs/oauth2-redirect`, and `/redoc`. The Next.js app has its own `GET /api/auth/login`, `GET /api/auth/callback`, `GET /api/auth/me`, `GET|POST /api/auth/logout`, and `POST /api/support/inquiries` proxy. Those handlers are outside FastAPI OpenAPI.

### Ownership and request retries

- Send `Authorization: Bearer <access-token>` on owner-scoped calls. The frontend job adapter accepts a token getter. Keep access tokens out of query parameters, timeline state, and browser storage used for cursors.
- **Production release gate:** `POST /api/v1/trips` and `POST /api/v1/trips/{trip_id}/brief` authenticate requests, derive `owner_id` from the verified Bearer token (`owner_id` removed from `CreateTripRequest`), and enforce ownership before editing. The legacy `/plan` handler and export/artifact handlers (`/exports`, `/artifacts/{artifact_id}`, `/artifacts/{artifact_id}/download`) still lack request-level owner enforcement and remain held for production.
- For trip start and route commands, reuse the same idempotency key with the same body after an ambiguous network failure. Generate a new key for a new intent. Route submit/replan accept omitted keys but generate unique values, so client retries without a stable key can become new work. Create/export have no equivalent client replay guarantee.
- FastAPI currently uses `{"detail":"…"}` for many HTTP errors and a `detail` array for validation errors. Handle `401` by recovering authentication, `403/404` as access/missing outcomes, `409` by refreshing authoritative state, and `422` as form validation. Authenticated endpoints can choose different `403/404` semantics. Keep raw diagnostics out of traveler-facing copy.
- For job reads, the adapter retries network errors and `429/502/503/504` at most four times with backoff, respecting readable `Retry-After` values. Long cooldowns are returned to the caller. Mutations have no automatic retry.

## Job progress transport

The shipped “activity stream” is successive **JSON snapshots and committed event pages**. FastAPI has no public SSE, WebSocket, NDJSON, or token-delta response on this revision. The raw Python cursor reader is an internal acceptance/runtime interface. React server-rendering streams, if used, are separate from job progress.

1. Start planning with `POST /api/v1/trips/{trip_id}/plans`. Keep the returned `job_id` and the trip ID. For a standalone solve or manual replan, start at the corresponding optimization POST.
2. Read `GET /api/v1/jobs/{job_id}?cursor=0&limit=100`. Events are ascending by `sequence`, exclusive of the provided integer cursor. The server defaults to 50 and bounds the page to 100. Response `next_cursor` is a string or null and can equal the requested cursor on an empty page.
3. Apply events once by `(job_id, sequence)`. Persist the last **applied** sequence, scoped to the signed-in account and job. The supplied `watchJob` callback should apply and checkpoint the event before resolving. On reconnection, give it that cursor. If restoring only a cursor with no display history, replay from zero or restore the last display state too.
4. Drain full pages immediately. A non-null `next_cursor` does not imply more pages already exist. When caught up, honor `retry_after_seconds` (currently five seconds for active jobs). Closing the tab or aborting a read stops the local watcher. Backend cancellation uses the cancel endpoint.
5. On `WAITING_USER`, render `pending_questions` from the job snapshot. Use the actual `prompt` and `validation_rules`, then submit `question_id`, the question's `context_version` as `expected_context_version`, and the answer. Supported answer shapes are `{start_date,end_date}` in ISO dates, `{selected}` for a backend choice, and `{text}`. On a conflict, reload the job and ask again if needed.
6. Treat `PROPOSAL_PUBLISHED` as a result milestone. Drain events through the final job status. `watchJob` resolves only after it drains the terminal snapshot's pages. For a trip, load or refresh `/trips/{trip_id}/itinerary` under `/api/v1`. For standalone routing, resolve the route from `result_ref.route_id` or `/optimization/routes/by-job/{job_id}` under `/api/v1`. There is no generic `/jobs/{job_id}/result` route. A succeeded execution can carry a partial or infeasible domain outcome. If required dining research produces no verified venue, the itinerary is partial and its research coverage carries the reason. Venue verification alone does not verify a dietary claim.

Example timeline event (illustrative IDs and values):

```json
{
  "id": "c59eb7d9-3879-4879-80a7-f415771fbb92",
  "sequence": 12,
  "event_type": "CANDIDATES_VERIFIED",
  "timestamp": "2026-12-02T10:00:00Z",
  "safe_payload": {
    "total_eligible_stops": 2,
    "total_editorial": 1,
    "total_excluded": 0,
    "sample_verified": []
  }
}
```

| Event groups | Progress and data handling |
|---|---|
| `JOB_ACCEPTED`, `EXECUTION_STARTED`, `GRAPH_RESUMED` | Render execution-level activity. |
| `TASKS_DISPATCHED` | Use the committed batch `count`, `status`, and `task_ids` when present. The batch does not identify each task's provider or research purpose. |
| `TASK_COMPLETED` | Use `task_id`, `worker`, `action`, and `attempt` from `safe_payload` when present. This identifies the worker class and action. It does not establish a provider call, a verified claim, or publication. |
| `CANDIDATES_VERIFIED`, `OPTIONAL_RESEARCH_SKIPPED` | Render only supported counts, verified samples, or scope gaps from the safe payload. Unvalidated research stays out of the verified result panel. |
| `QUESTION_ASKED`, `QUESTION_ANSWERED`, `EXECUTION_RESUMING` | Refresh the snapshot to get current question state. Avoid reconstructing an answer from log text. |
| `PROPOSAL_PUBLISHED`, `PROPOSAL_SUPERSEDED` | Refresh the authoritative proposal where applicable. Partial proposals can have a null route ID or null map. |
| `EXECUTION_SUCCEEDED`, `EXECUTION_FAILED`, `EXECUTION_PARTIAL`, `EXECUTION_SUPERSEDED`, `JOB_CANCELLED` | Render the final job state and domain outcome independently. Keep previous committed milestones visible. |
| `RESTRICTION_DETECTED`, `REPLAN_STARTED`, `REPLAN_PROPOSED`, `ROUTE_REPLANNED` | Observed in controlled service traces. The shipped manual replan endpoint is a separate flow. Public advisory-triggered approval remains open. |

Use text nodes for labels, previews, and source excerpts. Treat `safe_payload` as extensible data and narrow fields before using them. Unknown event types can appear as generic activity without breaking replay. During silence show the current stage, optional elapsed time, and connection status. Avoid synthetic progress percentages or deadlines. The last reported combined run had a 10.66 s gap against the under-3 s backend target.

### Future push response contract

If a push transport is added, specify it separately in OpenAPI and keep cursor polling as the compatibility path. One proposed contract is `GET /api/v1/jobs/{job_id}/stream?cursor=<last-applied-sequence>` with `Accept: text/event-stream`, bearer auth, and the same owner check as event polling. This route is unmounted. An authenticated `fetch` reader can send the bearer header and abort when the page leaves. Keep the last applied sequence in client state and send it on reconnect.

| Kind | Fields and client handling |
|---|---|
| `job.event` | Carries the existing durable `JobEventDTO`. Resume with the last applied durable sequence. |
| `job.snapshot` | Carries the current job snapshot. Apply job state and keep the durable event cursor independent of snapshot delivery. |
| `text.delta` | Carries `message_id`, per-message `index`, and plain `delta`. Append each index once, handle UTF-8 across transport chunks, and discard provisional text when resuming without a replay contract. |
| `text.final` | Carries `message_id` and final text. Replace the provisional text. Verification and publication still come from durable events and result endpoints. |
| Heartbeat | An SSE comment for connection liveness. Does not advance the event cursor, count as user-visible work, or confirm any result. |

If adopted, use `event:` for the kind and `data:` for its JSON payload. Add `id:` only to durable `job.event` frames, using their sequence. Decode each response with a streaming UTF-8 decoder, buffer incomplete frames, and parse JSON after a frame delimiter. A dropped stream should trigger cursor recovery, while a persisted terminal event closes the workflow after the client applies it. Unverified text previews should never set map, budget, or verified-evidence state. The current TypeScript adapter consumes the mounted JSON endpoints.

## Design handoff

The attached `travel_agent_ui(1).zip` is a screen and state reference. Use its layouts with real response fields. The sample Darjeeling fares, coordinates, confidence labels, and timeline copy are illustrative.

| Design screens | Frontend wiring |
|---|---|
| Home, About, Product Home | Static marketing and navigation. “Recent journeys” needs a server-side owner-scoped list before it represents synced records. |
| Plan a Trip | Bind structured inputs to `TripBriefDraft`. A natural-language-to-brief endpoint is absent. Do not silently translate narrative text into confirmed constraints. |
| Planning in Progress, Waiting for Input, Connection Lost, Cancellation | Use job status/timeline, responses, and cancel. Reload or reconnect with the stored cursor. “Planner decides” requires an actual offered backend choice. |
| Full Itinerary, Partial Itinerary | Use itinerary and weather responses with route/map data where available. Keep unknown prices and unavailable geometry explicit. Request changes uses a versioned brief update (`POST /api/v1/trips/{trip_id}/brief`) and a fresh scoped plan attempt (`POST /api/v1/trips/{trip_id}/plans`). |
| Route Map Stop Editor, Waypoint Picker | Build `RouteRequest` from verified coordinates and local waypoint edits. A public waypoint search/geocoding endpoint is absent. |
| Route Result, Constraints Conflict | Use route detail, map, version history, and manual replan. Render actual diagnostics. A proposed remedy is a new input, with its own solve result. |
| Your Journeys | Wired to `GET /api/v1/trips` with pagination, sign-in/loading/empty/error states, draft editing (`/dashboard?trip_id=...`), job resume (`/dashboard?trip_id=...&job_id=...` replaying from cursor 0 on fresh sessions), and published itinerary links (`/trips/{trip_id}`). Archive, delete, and draft import remain unmounted. |
| Media input and candidate results | Upload grants, media analysis, and candidate selection are future API work. |
| Contact Inquiries | Use the existing Next.js support proxy or FastAPI inquiry endpoint and show the returned acknowledgement. |

Units follow the generated wire types and domain contracts. Date ranges are ISO calendar dates. Timestamp fields carry offsets, and schedules use the trip IANA timezone. Distances are meters and durations seconds. GeoJSON positions are longitude then latitude. Preserve Decimal currency amounts as serialized, and display null amounts as unknown. A successful proposal gives no booking or price lock.

## Type generation and integration checks

Generate from the app without starting a database or live providers:

```bash
cd backend
AWS_EC2_METADATA_DISABLED=true uv run --locked python -c 'import json; from functions.api.app import app; print(json.dumps(app.openapi(), indent=2))' > /tmp/swena-openapi.json
cd ../frontend
npx --yes openapi-typescript@7.10.1 /tmp/swena-openapi.json -o schema.ts
npx tsc --noEmit
```

Use generated `paths`, `operations`, and `components` for wire models. Keep screen view models separate where a layout needs derived labels. Some backend fields remain generic JSON, including `safe_payload`, `pending_questions`, and portions of itinerary data. Narrow before rendering and version the backend DTO if stable nested typing is required. For export download, read the binary body regardless of the default OpenAPI media type.

Browser acceptance should demonstrate one trip start, pause, answer, cursor reconnect without duplicates, and final itinerary readback, with cancellation or partial output tested separately. Owner isolation on export writes and the public advisory-to-replan flow need their own acceptance cases before enabling those actions.
