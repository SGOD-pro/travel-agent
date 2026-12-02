import type { components } from "./schema";

type Schemas = components["schemas"];
export type JobSnapshot = Schemas["JobStatusResponse"];
export type JobEvent = Schemas["JobEventDTO"];
export type JobEventsPage = Schemas["JobEventsPageResponse"];
export type JobAnswerResult = Schemas["AnswerSubmissionResult"];
export type JobCancellation = Schemas["CancelJobResponse"];

export type TravelerAnswer =
  { start_date: string; end_date: string } | { selected: string } | { text: string };

export type JobAnswer = Schemas["QuestionAnswerRequest"] & {
  expected_context_version: number;
  answer: TravelerAnswer;
};

export interface JobApiOptions {
  baseUrl: string;
  getAccessToken: () => string | Promise<string>;
}

export class JobApiError extends Error {
  constructor(
    readonly status: number,
    readonly detail: unknown,
    readonly retryAfter: string | null,
  ) {
    super(`Job request failed (HTTP ${status})`);
    this.name = "JobApiError";
  }
}

class JobNetworkError extends Error {
  constructor(cause: unknown) {
    super("Could not reach the job API", { cause });
    this.name = "JobNetworkError";
  }
}

const PAGE_SIZE = 100;
const TERMINAL_STATUSES = new Set(["SUCCEEDED", "FAILED", "CANCELLED", "PARTIAL", "SUPERSEDED"]);

function pageQuery(cursor: number) {
  if (!Number.isSafeInteger(cursor) || cursor < 0) {
    throw new RangeError("The job cursor must be a nonnegative safe integer");
  }
  return new URLSearchParams({ cursor: String(cursor), limit: String(PAGE_SIZE) });
}

export function createJobApi({ baseUrl, getAccessToken }: JobApiOptions) {
  const jobsUrl = `${baseUrl.replace(/\/+$/, "")}/api/v1/jobs`;
  async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
    init.signal?.throwIfAborted();
    const accessToken = await getAccessToken();
    const headers = new Headers(init.headers);
    headers.set("Accept", "application/json");
    headers.set("Authorization", `Bearer ${accessToken}`);
    if (init.body != null) headers.set("Content-Type", "application/json");

    let response: Response;
    try {
      response = await fetch(`${jobsUrl}/${path}`, { ...init, headers, cache: "no-store" });
    } catch (error) {
      init.signal?.throwIfAborted();
      throw new JobNetworkError(error);
    }

    if (!response.ok) {
      const body: unknown = await response.json().catch(() => undefined);
      const detail = body && typeof body === "object" && "detail" in body ? body.detail : body;
      throw new JobApiError(response.status, detail, response.headers.get("Retry-After"));
    }
    return (await response.json()) as T;
  }

  return {
    getJob(jobId: string, cursor = 0, signal?: AbortSignal) {
      return request<JobSnapshot>(`${encodeURIComponent(jobId)}?${pageQuery(cursor)}`, { signal });
    },
    getEvents(jobId: string, cursor = 0, signal?: AbortSignal) {
      return request<JobEventsPage>(`${encodeURIComponent(jobId)}/events?${pageQuery(cursor)}`, {
        signal,
      });
    },
    answer(jobId: string, body: JobAnswer, signal?: AbortSignal) {
      return request<JobAnswerResult>(`${encodeURIComponent(jobId)}/responses`, {
        method: "POST",
        body: JSON.stringify(body),
        signal,
      });
    },
    cancel(jobId: string, body?: Schemas["CancelJobRequest"], signal?: AbortSignal) {
      return request<JobCancellation>(`${encodeURIComponent(jobId)}/cancel`, {
        method: "POST",
        body: body === undefined ? undefined : JSON.stringify(body),
        signal,
      });
    },
  };
}

export interface WatchJobOptions {
  jobId: string;
  cursor?: number;
  signal?: AbortSignal;
  /** Apply an event and checkpoint its sequence before resolving. */
  onEvent: (event: JobEvent) => void | Promise<void>;
  onSnapshot: (snapshot: JobSnapshot) => void | Promise<void>;
  onReconnect?: (attempt: number, delayMs: number) => void;
}

function wait(ms: number, signal?: AbortSignal): Promise<void> {
  signal?.throwIfAborted();
  return new Promise((resolve, reject) => {
    const abort = () => {
      clearTimeout(timer);
      reject(signal?.reason);
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", abort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", abort, { once: true });
  });
}

function readRetryDelay(error: unknown, failures: number): number | null {
  if (failures > 4) return null;
  const backoff = 1000 * 2 ** (failures - 1);
  if (error instanceof JobNetworkError) return backoff;
  if (!(error instanceof JobApiError) || ![429, 502, 503, 504].includes(error.status)) {
    return null;
  }
  const header = error.retryAfter?.trim();
  if (!header) return backoff;
  const delay = /^\d+$/.test(header) ? Number(header) * 1000 : Date.parse(header) - Date.now();
  if (!Number.isFinite(delay)) return backoff;
  // Surface long cooldowns to the caller rather than retrying earlier than requested.
  return delay > 60_000 ? null : Math.max(backoff, delay);
}

/** Turns finite JSON pages into a resumable client-side sequence of committed events. */
export async function watchJob(
  api: Pick<ReturnType<typeof createJobApi>, "getJob">,
  { jobId, cursor = 0, signal, onEvent, onSnapshot, onReconnect }: WatchJobOptions,
) {
  pageQuery(cursor);
  let failures = 0;
  while (true) {
    signal?.throwIfAborted();
    let snapshot: JobSnapshot;
    try {
      snapshot = await api.getJob(jobId, cursor, signal);
    } catch (error) {
      signal?.throwIfAborted();
      const delay = readRetryDelay(error, ++failures);
      if (delay === null) throw error;
      onReconnect?.(failures, delay);
      await wait(delay, signal);
      continue;
    }

    failures = 0;
    signal?.throwIfAborted();
    if (snapshot.job_id !== jobId) throw new Error("Job response ID does not match the request");
    for (const event of snapshot.timeline ?? []) {
      signal?.throwIfAborted();
      if (event.sequence <= cursor) continue;
      await onEvent(event);
      cursor = event.sequence;
    }
    await onSnapshot(snapshot);

    // A terminal snapshot can still carry the first of several event pages.
    if ((snapshot.timeline?.length ?? 0) === PAGE_SIZE) continue;
    if (TERMINAL_STATUSES.has(snapshot.status)) return { snapshot, cursor };

    await wait((snapshot.retry_after_seconds || 5) * 1000, signal);
  }
}
