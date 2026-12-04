"use client";

import React, { Suspense, useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import {
  AlertTriangle,
  Bike,
  Car,
  CheckCircle2,
  Clock,
  Compass,
  ExternalLink,
  HelpCircle,
  Lock,
  Map as MapIcon,
  MapPin,
  Plus,
  Receipt,
  RefreshCw,
  Route,
  Sparkles,
  Trash2,
  WifiOff,
  XCircle,
} from "lucide-react";
import CorridorMapWrapper from "@/components/map/CorridorMapWrapper";
import type { MapPlace, MapStop } from "@/components/map/CorridorMap";
import CorridorWeatherAdvisory, { StopWeather } from "@/components/weather/CorridorWeatherAdvisory";
import { useAuth } from "@/components/providers/AuthProvider";
import type { ItineraryResponse } from "@/types/itinerary";
import {
  createJobApi,
  JobApiError,
  type JobAnswer,
  type JobEvent,
  type JobSnapshot,
  watchJob,
} from "../../../job-timeline";

interface DestinationItem {
  id: string;
  name: string;
  lat: number;
  lng: number;
  stayDays: number;
}

interface PendingQuestionItem {
  question_id: string;
  question_type?: string;
  prompt: string;
  context_version: number;
  validation_rules?: {
    type?: string;
    fields?: string[];
    choices?: string[];
  };
}

interface PersistedPlannerSession {
  tripId: string;
  jobId: string;
  cursor: number;
  events: JobEvent[];
}

type ConnectionState =
  | { kind: "idle" }
  | { kind: "polling" }
  | { kind: "reconnecting"; attempt: number; delayMs: number }
  | { kind: "disconnected"; message: string };

const EVENT_LABELS: Record<string, string> = {
  JOB_ACCEPTED: "Planning job accepted",
  EXECUTION_STARTED: "Workflow execution started",
  TASKS_DISPATCHED: "Research or solver tasks dispatched",
  TASK_COMPLETED: "Worker task completed",
  GRAPH_RESUMED: "Planner resumed",
  CANDIDATES_VERIFIED: "Candidate places verified",
  OPTIONAL_RESEARCH_SKIPPED: "Optional slow research skipped",
  QUESTION_ASKED: "Waiting for traveler input",
  QUESTION_ANSWERED: "Traveler answer recorded",
  EXECUTION_RESUMING: "Resuming from traveler input",
  PROPOSAL_PUBLISHED: "Itinerary proposal published",
  PROPOSAL_SUPERSEDED: "Proposal superseded by newer brief",
  EXECUTION_SUCCEEDED: "Planning completed",
  EXECUTION_PARTIAL: "Planning completed with partial results",
  EXECUTION_FAILED: "Planning failed",
  EXECUTION_SUPERSEDED: "Execution superseded",
  JOB_CANCELLED: "Planning cancelled",
};

const TERMINAL_STATUSES = new Set(["SUCCEEDED", "FAILED", "CANCELLED", "PARTIAL", "SUPERSEDED"]);

function storageKey(userId: string | undefined): string {
  return `swena:planner:v1:${userId ?? "anonymous"}`;
}

function readPersistedSession(userId: string | undefined): PersistedPlannerSession | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.sessionStorage.getItem(storageKey(userId));
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<PersistedPlannerSession>;
    if (
      typeof parsed.tripId === "string" &&
      typeof parsed.jobId === "string" &&
      typeof parsed.cursor === "number" &&
      Array.isArray(parsed.events)
    ) {
      return {
        tripId: parsed.tripId,
        jobId: parsed.jobId,
        cursor: parsed.cursor,
        events: parsed.events,
      };
    }
  } catch {
    // Ignore malformed storage entries
  }
  return null;
}

function writePersistedSession(
  userId: string | undefined,
  session: PersistedPlannerSession | null,
): void {
  if (typeof window === "undefined") return;
  try {
    if (!session) {
      window.sessionStorage.removeItem(storageKey(userId));
    } else {
      window.sessionStorage.setItem(storageKey(userId), JSON.stringify(session));
    }
  } catch {
    // Ignore storage quota errors
  }
}

function getCorridorPreset(corridorParam: string | null): {
  origin: string;
  originLat: number;
  originLng: number;
  destinations: DestinationItem[];
} {
  if (corridorParam === "rajasthan") {
    return {
      origin: "Delhi",
      originLat: 28.6139,
      originLng: 77.209,
      destinations: [
        { id: "1", name: "Jaipur", lat: 26.9124, lng: 75.7873, stayDays: 2 },
        { id: "2", name: "Pushkar", lat: 26.4899, lng: 74.5511, stayDays: 1 },
      ],
    };
  }
  if (corridorParam === "konkan" || corridorParam === "konkan-coast") {
    return {
      origin: "Mumbai",
      originLat: 19.076,
      originLng: 72.8777,
      destinations: [
        { id: "1", name: "Alibaug", lat: 18.6534, lng: 72.877, stayDays: 1 },
        { id: "2", name: "Ratnagiri", lat: 16.9902, lng: 73.312, stayDays: 2 },
      ],
    };
  }
  if (corridorParam === "western-ghats") {
    return {
      origin: "Bengaluru",
      originLat: 12.9716,
      originLng: 77.5946,
      destinations: [
        { id: "1", name: "Mysuru", lat: 12.2958, lng: 76.6394, stayDays: 2 },
        { id: "2", name: "Coorg (Madikeri)", lat: 12.4244, lng: 75.7382, stayDays: 2 },
      ],
    };
  }
  return {
    origin: "Bengaluru",
    originLat: 12.9716,
    originLng: 77.5946,
    destinations: [{ id: "1", name: "Mysuru", lat: 12.2958, lng: 76.6394, stayDays: 2 }],
  };
}

function DashboardContent() {
  const searchParams = useSearchParams();
  const corridorParam = searchParams.get("corridor");
  const tripIdParam = searchParams.get("trip_id");
  const jobIdParam = searchParams.get("job_id");
  const initialPreset = getCorridorPreset(corridorParam);
  const { user, token, isLoading: authLoading, login } = useAuth();
  const apiBase = process.env.NEXT_PUBLIC_API_BASE_URL || "http://localhost:8000";

  const tokenRef = useRef<string | null>(token);
  useEffect(() => {
    tokenRef.current = token;
  }, [token]);

  // Brief configuration state
  const [origin, setOrigin] = useState(initialPreset.origin);
  const [originLat, setOriginLat] = useState(initialPreset.originLat);
  const [originLng, setOriginLng] = useState(initialPreset.originLng);
  const [startDate, setStartDate] = useState("");
  const [hardConstraintsText, setHardConstraintsText] = useState("");
  const [endDate, setEndDate] = useState("");
  const [adults, setAdults] = useState(2);
  const [rooms, setRooms] = useState(1);
  const [mode, setMode] = useState<"car" | "motorcycle">("car");
  const [destinations, setDestinations] = useState<DestinationItem[]>(initialPreset.destinations);

  // Durable trip/job/cursor state
  const [savedTripId, setSavedTripId] = useState<string | null>(null);
  const [tripVersion, setTripVersion] = useState<number>(1);
  const [briefDirty, setBriefDirty] = useState(false);
  const loadedFromServerRef = useRef(false);
  const [pendingIdempotencyKey, setPendingIdempotencyKey] = useState<string | null>(null);
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [jobSnapshot, setJobSnapshot] = useState<JobSnapshot | null>(null);
  const [timelineEvents, setTimelineEvents] = useState<JobEvent[]>([]);
  const [appliedCursor, setAppliedCursor] = useState<number>(0);
  const appliedCursorRef = useRef<number>(0);
  const eventsRef = useRef<JobEvent[]>([]);

  // UI/outcome state
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [isCancelling, setIsCancelling] = useState(false);
  const [isAnswering, setIsAnswering] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const [backendError, setBackendError] = useState<string | null>(null);
  const [connectionState, setConnectionState] = useState<ConnectionState>({ kind: "idle" });
  const [itinerary, setItinerary] = useState<ItineraryResponse | null>(null);
  const [activeTab, setActiveTab] = useState<
    "itinerary" | "map" | "budget" | "recommendations"
  >("itinerary");

  // Pending question form drafts keyed by question_id
  const [dateAnswers, setDateAnswers] = useState<Record<string, { start: string; end: string }>>(
    {},
  );
  const [textAnswers, setTextAnswers] = useState<Record<string, string>>({});
  const [choiceAnswers, setChoiceAnswers] = useState<Record<string, string>>({});

  const watchAbortRef = useRef<AbortController | null>(null);
  const restoredForUserRef = useRef<string | null>(null);
  const previousActiveUserRef = useRef<string | null>(null);

  useEffect(() => {
    return () => {
      watchAbortRef.current?.abort();
    };
  }, []);

  const jobApi = useCallback(
    () =>
      createJobApi({
        baseUrl: apiBase,
        getAccessToken: () => tokenRef.current ?? "",
      }),
    [apiBase],
  );

  const fetchPublishedItinerary = useCallback(
    async (tripId: string) => {
      const currentToken = tokenRef.current;
      if (!currentToken) {
        setAuthError("Sign in to load the published itinerary.");
        return;
      }

      try {
        const res = await fetch(`${apiBase}/api/v1/trips/${encodeURIComponent(tripId)}/itinerary`, {
          headers: {
            Accept: "application/json",
            Authorization: `Bearer ${currentToken}`,
          },
          cache: "no-store",
        });

        if (res.status === 401) {
          setAuthError("Your session has expired. Sign in again to load your itinerary.");
          return;
        }
        if (res.status === 404 || res.status === 409) {
          const errBody = await res.json().catch(() => ({}));
          setBackendError(
            typeof errBody?.detail === "string"
              ? errBody.detail
              : "No published itinerary is available yet for this trip.",
          );
          return;
        }
        if (!res.ok) {
          const errBody = await res.json().catch(() => ({}));
          setBackendError(
            typeof errBody?.detail === "string"
              ? errBody.detail
              : `Failed to load itinerary (HTTP ${res.status}).`,
          );
          return;
        }

        const data = (await res.json()) as ItineraryResponse;
        setItinerary(data);
      } catch (err) {
        setBackendError(
          err instanceof Error ? err.message : "Network error while loading published itinerary.",
        );
      }
    },
    [apiBase],
  );

  const startWatchingJob = useCallback(
    async (tripId: string, jobId: string, initialCursor: number) => {
      watchAbortRef.current?.abort();
      const controller = new AbortController();
      watchAbortRef.current = controller;

      setConnectionState({ kind: "polling" });
      setBackendError(null);

      try {
        const result = await watchJob(jobApi(), {
          jobId,
          cursor: initialCursor,
          signal: controller.signal,
          onEvent: (event) => {
            if (event.sequence <= appliedCursorRef.current) return;
            const nextEvents = [...eventsRef.current, event];
            eventsRef.current = nextEvents;
            appliedCursorRef.current = event.sequence;
            setTimelineEvents(nextEvents);
            setAppliedCursor(event.sequence);
            writePersistedSession(user?.id, {
              tripId,
              jobId,
              cursor: event.sequence,
              events: nextEvents,
            });
          },
          onSnapshot: (snapshot) => {
            if (snapshot.trip_id && snapshot.trip_id !== tripId) {
              controller.abort();
              setActiveJobId(null);
              setJobSnapshot(null);
              setTimelineEvents([]);
              setAppliedCursor(0);
              setConnectionState({ kind: "idle" });
              setBackendError("This planning job does not belong to the selected trip.");
              return;
            }
            setJobSnapshot(snapshot);
            if (snapshot.is_expired) {
              controller.abort();
              setConnectionState({ kind: "idle" });
              return;
            }
            setConnectionState({ kind: "polling" });
          },
          onReconnect: (attempt, delayMs) => {
            setConnectionState({ kind: "reconnecting", attempt, delayMs });
          },
        });

        setConnectionState({ kind: "idle" });
        setJobSnapshot(result.snapshot);
        if (result.snapshot.status === "SUCCEEDED" || result.snapshot.status === "PARTIAL") {
          await fetchPublishedItinerary(tripId);
        }
      } catch (error) {
        if (controller.signal.aborted) return;

        if (error instanceof JobApiError && error.status === 401) {
          setConnectionState({ kind: "idle" });
          setAuthError("Your session has expired. Sign in again to resume monitoring.");
          return;
        }

        if (error instanceof JobApiError && (error.status === 403 || error.status === 404)) {
          setConnectionState({ kind: "idle" });
          setBackendError(
            typeof error.detail === "string"
              ? error.detail
              : `Job unavailable (HTTP ${error.status}).`,
          );
          return;
        }

        setConnectionState({
          kind: "disconnected",
          message:
            error instanceof Error
              ? error.message
              : "Connection lost while polling job progress.",
        });
      }
    },
    [fetchPublishedItinerary, jobApi, user?.id],
  );

  // Restore saved job & cursor for the authenticated user, load ?trip_id=/?job_id= cross-device, and clear previous user state on account switch
  useEffect(() => {
    if (authLoading) return;

    if (!token || !user?.id) {
      watchAbortRef.current?.abort();
      restoredForUserRef.current = null;
      return;
    }

    const restoreKey = `${user.id}:${tripIdParam ?? ""}:${jobIdParam ?? ""}`;
    if (restoredForUserRef.current === restoreKey) return;
    restoredForUserRef.current = restoreKey;

    const switchedAccount =
      previousActiveUserRef.current !== null && previousActiveUserRef.current !== user.id;
    previousActiveUserRef.current = user.id;

    let cancelled = false;

    const hydrate = async () => {
      if (switchedAccount || tripIdParam) {
        watchAbortRef.current?.abort();
        loadedFromServerRef.current = false;
        setBriefDirty(false);
        setSavedTripId(null);
        setTripVersion(1);
        setPendingIdempotencyKey(null);
        setActiveJobId(null);
        setJobSnapshot(null);
        eventsRef.current = [];
        appliedCursorRef.current = 0;
        setTimelineEvents([]);
        setAppliedCursor(0);
        setItinerary(null);
        setBackendError(null);
        setAuthError(null);
        setConnectionState({ kind: "idle" });
      }

      if (tripIdParam) {
        try {
          const tripRes = await fetch(
            `${apiBase}/api/v1/trips/${encodeURIComponent(tripIdParam)}`,
            {
              headers: {
                Accept: "application/json",
                Authorization: `Bearer ${token}`,
              },
              cache: "no-store",
            },
          );
          if (cancelled) return;
          if (tripRes.status === 401) {
            setAuthError("Your session has expired. Sign in again to open this trip.");
            return;
          }
          if (!tripRes.ok) {
            const errBody = await tripRes.json().catch(() => ({}));
            setBackendError(
              typeof errBody?.detail === "string"
                ? errBody.detail
                : `Could not open trip (HTTP ${tripRes.status}).`,
            );
            return;
          }
          const tripData = (await tripRes.json()) as {
            id: string;
            current_version: number;
            brief?: {
              origin_name?: string;
              origin_lat?: number;
              origin_lng?: number;
              start_date?: string | null;
              end_date?: string | null;
              adults?: number;
              rooms?: number;
              preferred_modes?: string[];
              destinations?: Array<{
                name: string;
                latitude: number;
                longitude: number;
                stay_days?: number;
              }>;
            } | null;
          };
          if (cancelled) return;

          loadedFromServerRef.current = true;
          setSavedTripId(tripData.id);
          setTripVersion(tripData.current_version);
          setBriefDirty(false);

          const b = tripData.brief;
          if (b) {
            if (b.origin_name) setOrigin(b.origin_name);
            if (typeof b.origin_lat === "number") setOriginLat(b.origin_lat);
            if (typeof b.origin_lng === "number") setOriginLng(b.origin_lng);
            setStartDate(b.start_date ?? "");
            setEndDate(b.end_date ?? "");
            if (typeof b.adults === "number") setAdults(b.adults);
            if (typeof b.rooms === "number") setRooms(b.rooms);
            if (Array.isArray(b.preferred_modes) && b.preferred_modes[0]?.includes("motorcycle")) {
              setMode("motorcycle");
            } else {
              setMode("car");
            }
            if (Array.isArray(b.destinations) && b.destinations.length > 0) {
              setDestinations(
                b.destinations.map((d, idx) => ({
                  id: `${idx + 1}`,
                  name: d.name,
                  lat: d.latitude,
                  lng: d.longitude,
                  stayDays: d.stay_days ?? 1,
                })),
              );
            }
          }

          if (jobIdParam) {
            const saved = readPersistedSession(user.id);
            const matching = saved && saved.jobId === jobIdParam ? saved : null;
            const initialCursor = matching ? matching.cursor : 0;
            const initialEvents = matching ? matching.events : [];

            const initialSnap = await jobApi().getJob(jobIdParam, initialCursor);
            if (cancelled) return;

            if (initialSnap.trip_id && initialSnap.trip_id !== tripData.id) {
              setBackendError("This planning job does not belong to the selected trip.");
              return;
            }

            const newEvents = (initialSnap.timeline ?? []).filter(
              (ev) => ev.sequence > initialCursor,
            );
            const mergedEvents = [...initialEvents, ...newEvents];
            const nextCursor =
              newEvents.length > 0 ? newEvents[newEvents.length - 1].sequence : initialCursor;

            eventsRef.current = mergedEvents;
            appliedCursorRef.current = nextCursor;
            setTimelineEvents(mergedEvents);
            setAppliedCursor(nextCursor);
            setActiveJobId(jobIdParam);
            setJobSnapshot(initialSnap);
            writePersistedSession(user.id, {
              tripId: tripData.id,
              jobId: jobIdParam,
              cursor: nextCursor,
              events: mergedEvents,
            });

            if (
              !initialSnap.is_expired &&
              !TERMINAL_STATUSES.has(initialSnap.status)
            ) {
              void startWatchingJob(tripData.id, jobIdParam, nextCursor);
            } else if (
              initialSnap.status === "SUCCEEDED" ||
              initialSnap.status === "PARTIAL"
            ) {
              void fetchPublishedItinerary(tripData.id);
            }
          }
        } catch (err) {
          if (!cancelled) {
            setBackendError(
              err instanceof Error ? err.message : "Network error while loading trip.",
            );
          }
        }
        return;
      }

      const saved = readPersistedSession(user.id);
      if (!saved) return;

      setSavedTripId(saved.tripId);
      setActiveJobId(saved.jobId);
      eventsRef.current = saved.events;
      appliedCursorRef.current = saved.cursor;
      setTimelineEvents(saved.events);
      setAppliedCursor(saved.cursor);
      void startWatchingJob(saved.tripId, saved.jobId, saved.cursor);
    };

    queueMicrotask(() => {
      void hydrate();
    });

    return () => {
      cancelled = true;
    };
  }, [apiBase, authLoading, jobIdParam, startWatchingJob, token, tripIdParam, user?.id]);

  const resetDraftBinding = () => {
    if (loadedFromServerRef.current && savedTripId) {
      setBriefDirty(true);
      setPendingIdempotencyKey(null);
      return;
    }
    setSavedTripId(null);
    setPendingIdempotencyKey(null);
  };

  const addDestination = () => {
    resetDraftBinding();
    setDestinations((prev) => [
      ...prev,
      { id: String(Date.now()), name: "Wayanad", lat: 11.6854, lng: 76.132, stayDays: 1 },
    ]);
  };

  const removeDestination = (id: string) => {
    if (destinations.length <= 1) return;
    resetDraftBinding();
    setDestinations((prev) => prev.filter((d) => d.id !== id));
  };

  const updateDestination = (
    id: string,
    field: keyof DestinationItem,
    value: DestinationItem[keyof DestinationItem],
  ) => {
    resetDraftBinding();
    setDestinations((prev) => prev.map((d) => (d.id === id ? { ...d, [field]: value } : d)));
  };

  const triggerDurablePlan = async () => {
    if (!token) {
      setAuthError("Sign in to create a trip and start durable planning.");
      return;
    }

    setIsSubmitting(true);
    setAuthError(null);
    setBackendError(null);

    try {
      let tripId = savedTripId;

      const buildBriefPayload = () => {
        const briefPayload: Record<string, unknown> = {
          origin_name: origin,
          origin_lat: originLat,
          origin_lng: originLng,
          destinations: destinations.map((d) => ({
            name: d.name,
            latitude: d.lat,
            longitude: d.lng,
            confidence: 1.0,
            stay_days: d.stayDays,
          })),
          timezone: "Asia/Kolkata",
          adults,
          rooms,
          preferred_modes: [mode === "car" ? "car_petrol" : "motorcycle_petrol"],
        };
        if (startDate) briefPayload.start_date = startDate;
        if (endDate) briefPayload.end_date = endDate;
        const parsedConstraints = hardConstraintsText
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
        if (parsedConstraints.length > 0) {
          briefPayload.hard_constraints = parsedConstraints;
        }
        return briefPayload;
      };

      if (!tripId) {
        const createRes = await fetch(`${apiBase}/api/v1/trips`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${token}`,
          },
          body: JSON.stringify({ brief: buildBriefPayload() }),
        });

        if (createRes.status === 401) {
          setAuthError("Your session has expired. Sign in again to create a trip.");
          return;
        }
        if (!createRes.ok) {
          const errBody = await createRes.json().catch(() => ({}));
          setBackendError(
            typeof errBody?.detail === "string"
              ? errBody.detail
              : `Could not create trip draft (HTTP ${createRes.status}).`,
          );
          return;
        }

        const created = (await createRes.json()) as { id: string; current_version: number };
        tripId = created.id;
        loadedFromServerRef.current = true;
        setSavedTripId(tripId);
        setTripVersion(created.current_version);
        setBriefDirty(false);
      } else if (briefDirty) {
        const updateRes = await fetch(
          `${apiBase}/api/v1/trips/${encodeURIComponent(tripId)}/brief`,
          {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              Authorization: `Bearer ${token}`,
            },
            body: JSON.stringify({
              expected_base_version: tripVersion,
              brief: buildBriefPayload(),
              command_id: crypto.randomUUID(),
            }),
          },
        );
        if (updateRes.status === 401) {
          setAuthError("Your session has expired. Sign in again to update this trip.");
          return;
        }
        if (!updateRes.ok) {
          const errBody = await updateRes.json().catch(() => ({}));
          setBackendError(
            typeof errBody?.detail === "string"
              ? errBody.detail
              : `Could not update trip brief (HTTP ${updateRes.status}).`,
          );
          return;
        }
        const updated = (await updateRes.json()) as { current_version: number };
        setTripVersion(updated.current_version);
        setBriefDirty(false);
      }

      const idempotencyKey = pendingIdempotencyKey ?? crypto.randomUUID();
      if (!pendingIdempotencyKey) {
        setPendingIdempotencyKey(idempotencyKey);
      }

      const planRes = await fetch(`${apiBase}/api/v1/trips/${encodeURIComponent(tripId)}/plans`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${token}`,
          "Idempotency-Key": idempotencyKey,
        },
        body: JSON.stringify({ workflow: "TRAVEL" }),
      });

      if (planRes.status === 401) {
        setAuthError("Your session has expired. Sign in again to start planning.");
        return;
      }
      if (!planRes.ok) {
        const errBody = await planRes.json().catch(() => ({}));
        setBackendError(
          typeof errBody?.detail === "string"
            ? errBody.detail
            : `Could not start durable planning (HTTP ${planRes.status}). Your saved trip ID was retained for retry.`,
        );
        return;
      }

      const accepted = (await planRes.json()) as { job_id: string; status: string };
      setPendingIdempotencyKey(null);
      setItinerary(null);
      setJobSnapshot(null);
      eventsRef.current = [];
      appliedCursorRef.current = 0;
      setTimelineEvents([]);
      setAppliedCursor(0);
      setActiveJobId(accepted.job_id);
      writePersistedSession(user?.id, {
        tripId,
        jobId: accepted.job_id,
        cursor: 0,
        events: [],
      });

      void startWatchingJob(tripId, accepted.job_id, 0);
    } catch (err) {
      setBackendError(
        err instanceof Error ? err.message : "Network error communicating with planning API.",
      );
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleSubmitQuestion = async (question: PendingQuestionItem) => {
    if (!activeJobId || !token) {
      setAuthError("Sign in to submit your answer.");
      return;
    }

    let answer: JobAnswer["answer"];
    const qType = question.question_type?.toUpperCase();
    const choices = question.validation_rules?.choices;
    if (qType === "DATE_RANGE" || question.validation_rules?.type === "date_range") {
      const draft = dateAnswers[question.question_id] ?? {
        start: startDate || "",
        end: endDate || "",
      };
      if (!draft.start || !draft.end) {
        setBackendError("Enter both a start date and an end date to continue.");
        return;
      }
      answer = { start_date: draft.start, end_date: draft.end };
    } else if (qType === "CHOICE" || (Array.isArray(choices) && choices.length > 0)) {
      const selected = choiceAnswers[question.question_id] ?? choices?.[0] ?? "";
      if (!selected) {
        setBackendError("Select an option before submitting.");
        return;
      }
      answer = { selected };
    } else {
      const text = (textAnswers[question.question_id] ?? "").trim();
      if (!text) {
        setBackendError("Enter an answer before submitting.");
        return;
      }
      answer = { text };
    }

    setIsAnswering(true);
    setBackendError(null);
    setAuthError(null);
    try {
      await jobApi().answer(activeJobId, {
        question_id: question.question_id,
        expected_context_version: question.context_version,
        answer,
      });

      if (savedTripId) {
        void startWatchingJob(savedTripId, activeJobId, appliedCursorRef.current);
      }
    } catch (err) {
      if (err instanceof JobApiError && err.status === 401) {
        setAuthError("Your session has expired. Sign in again to submit your answer.");
      } else if (err instanceof JobApiError && err.status === 409) {
        setBackendError("Question context changed. Refreshed latest pending question.");
        try {
          const fresh = await jobApi().getJob(activeJobId, appliedCursorRef.current);
          setJobSnapshot(fresh);
          if (savedTripId && !TERMINAL_STATUSES.has(fresh.status)) {
            void startWatchingJob(savedTripId, activeJobId, appliedCursorRef.current);
          }
        } catch {
          if (savedTripId) {
            void startWatchingJob(savedTripId, activeJobId, appliedCursorRef.current);
          }
        }
      } else {
        setBackendError(err instanceof Error ? err.message : "Failed to submit answer.");
      }
    } finally {
      setIsAnswering(false);
    }
  };

  const handleCancelJob = async () => {
    if (!activeJobId || !token) return;
    setIsCancelling(true);
    setBackendError(null);
    try {
      watchAbortRef.current?.abort();
      const res = await jobApi().cancel(activeJobId, { reason: "Cancelled by traveler" });
      setConnectionState({ kind: "idle" });
      setJobSnapshot((prev) =>
        prev
          ? { ...prev, status: res.status }
          : {
              job_id: res.job_id,
              status: res.status,
              is_expired: false,
              context_version: 1,
              result_available: false,
              retry_after_seconds: 0,
            },
      );
    } catch (err) {
      if (err instanceof JobApiError && err.status === 401) {
        setAuthError("Your session has expired. Sign in again to cancel this job.");
      } else {
        setBackendError(err instanceof Error ? err.message : "Failed to cancel planning job.");
      }
    } finally {
      setIsCancelling(false);
    }
  };

  const pendingQuestions = (jobSnapshot?.pending_questions ?? []) as unknown as PendingQuestionItem[];
  const isJobExpired = Boolean(jobSnapshot?.is_expired);
  const isJobActive = jobSnapshot
    ? !isJobExpired && !TERMINAL_STATUSES.has(jobSnapshot.status)
    : Boolean(activeJobId && !itinerary);

  const mapStops: MapStop[] = (itinerary?.schedule?.stops ?? []).map((stop) => ({
    name: stop.name,
    lat: stop.latitude,
    lng: stop.longitude,
    stayMinutes: stop.stay_duration_minutes,
    arrivalTime: stop.arrival_time,
    departureTime: stop.departure_time,
  }));

  const mapPlaces: MapPlace[] = (itinerary?.editorial_recommendations ?? [])
    .filter((rec) => typeof (rec.latitude ?? rec.lat) === "number" && typeof (rec.longitude ?? rec.lng) === "number")
    .map((rec) => ({
      name: rec.name ?? rec.primary_name ?? "Recommended stop",
      category: rec.category ?? "Editorial",
      fitScore: rec.fit_score,
      detourKm: rec.detour_km,
      extraDurationMins: rec.extra_duration_minutes,
      source: rec.source ?? null,
      uncertainty: rec.uncertainty,
      lat: (rec.latitude ?? rec.lat) as number,
      lng: (rec.longitude ?? rec.lng) as number,
      description: rec.description,
    }));

  const weatherStops: StopWeather[] = (itinerary?.weather_advisories ?? []).map((w) => ({
    stopName: w.stop_name ?? w.stopName ?? "Corridor Stop",
    temperatureC: w.temperature_celsius ?? w.temperatureC ?? null,
    condition: w.condition,
    humidityPercent: w.humidity_percent ?? w.humidityPercent ?? null,
    monsoonRisk: w.monsoon_risk ?? w.monsoonRisk ?? null,
    ghatCaution: w.ghat_caution ?? w.ghatCaution ?? null,
  }));

  return (
    <div className="py-8 px-4 sm:px-6 max-w-7xl mx-auto">
      {/* Top Header */}
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-4 mb-8 pb-6 border-b border-[#15271F]">
        <div>
          <div className="inline-flex items-center gap-2 px-3 py-1 rounded-full bg-[#15271F] border border-[#B7C9AD]/20 text-xs font-semibold text-[#B7C9AD] uppercase tracking-wider mb-2">
            <Compass className="h-3.5 w-3.5" />
            <span>Authenticated Durable Trip Planner</span>
          </div>
          <h1 className="text-2xl sm:text-3xl font-bold text-[#F7F7F2]">Trip Planning Console</h1>
        </div>

        <div className="flex items-center flex-wrap gap-3">
          {savedTripId && (
            <div className="glass-panel px-3 py-1.5 rounded-xl text-xs flex items-center gap-2 text-[#B7C9AD] border border-[#B7C9AD]/30">
              <span>Trip:</span>
              <span className="font-mono">{savedTripId.slice(0, 8)}</span>
              <span className="text-[#A9B8AD]">v{tripVersion}</span>
            </div>
          )}
          {activeJobId && (
            <div className="glass-panel px-3 py-1.5 rounded-xl text-xs flex items-center gap-2 text-[#F7F7F2] border border-[#233e32]">
              <span>Job:</span>
              <span className="font-mono text-[#B7C9AD]">{activeJobId.slice(0, 8)}</span>
              {jobSnapshot?.status && (
                <span className="px-2 py-0.5 rounded bg-[#15271F] text-[10px] font-mono text-[#B7C9AD]">
                  {jobSnapshot.status}
                </span>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Sign-in gate / expired session */}
      {!authLoading && (!token || authError) && (
        <div
          role="alert"
          className="mb-6 p-5 rounded-2xl bg-[#15271F] border border-[#D4A373]/40 flex flex-col sm:flex-row sm:items-center justify-between gap-4"
        >
          <div className="flex items-start gap-3 text-xs">
            <Lock className="h-5 w-5 text-[#D4A373] shrink-0 mt-0.5" />
            <div className="space-y-1">
              <p className="font-bold text-[#F7F7F2] text-sm">Authentication Required</p>
              <p className="text-[#A9B8AD]">
                {authError ?? "Sign in with your SWENA account to create trips and run durable planning."}
              </p>
            </div>
          </div>
          <button
            onClick={login}
            className="btn-sage px-4 py-2 rounded-xl text-xs font-bold whitespace-nowrap"
          >
            Sign In
          </button>
        </div>
      )}

      {/* Backend error banner */}
      {backendError && (
        <div
          role="alert"
          className="mb-6 p-4 rounded-2xl bg-[#271E15]/80 border border-[#D4A373]/50 flex items-start justify-between gap-3 text-xs"
        >
          <div className="flex items-start gap-2.5">
            <AlertTriangle className="h-4 w-4 text-[#D4A373] shrink-0 mt-0.5" />
            <div>
              <p className="font-semibold text-[#F7F7F2]">Planning Error</p>
              <p className="text-[#A9B8AD] mt-0.5">{backendError}</p>
            </div>
          </div>
          {savedTripId && !activeJobId && (
            <button
              onClick={triggerDurablePlan}
              disabled={isSubmitting}
              className="px-3 py-1.5 rounded-lg bg-[#15271F] text-[#B7C9AD] border border-[#B7C9AD]/30 font-semibold whitespace-nowrap"
            >
              Retry Plan Start
            </button>
          )}
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-12 gap-8">
        {/* LEFT COLUMN: BRIEF EDITOR */}
        <div className="lg:col-span-4 space-y-6">
          <div className="glass-card p-6 rounded-3xl border border-[#233e32]">
            <h2 className="text-base font-bold text-[#F7F7F2] flex items-center gap-2 mb-5">
              <Route className="h-4 w-4 text-[#B7C9AD]" />
              <span>Travel Brief Specification</span>
            </h2>

            <div className="space-y-4 text-xs">
              <div>
                <label className="block text-[#A9B8AD] mb-1 font-medium uppercase tracking-wider">
                  Origin Hub
                </label>
                <div className="relative">
                  <MapPin className="h-4 w-4 text-[#B7C9AD] absolute left-3 top-3" />
                  <input
                    type="text"
                    aria-label="Origin Hub"
                    value={origin}
                    onChange={(e) => {
                      resetDraftBinding();
                      setOrigin(e.target.value);
                    }}
                    className="w-full bg-[#0D1915] border border-[#233e32] rounded-xl pl-9 pr-3 py-2.5 text-[#F7F7F2] focus:outline-none focus:border-[#B7C9AD]"
                  />
                </div>
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-[#A9B8AD] mb-1 font-medium uppercase tracking-wider">
                    Departure (optional)
                  </label>
                  <input
                    type="date"
                    aria-label="Departure date"
                    value={startDate}
                    onChange={(e) => {
                      resetDraftBinding();
                      setStartDate(e.target.value);
                    }}
                    className="w-full bg-[#0D1915] border border-[#233e32] rounded-xl px-3 py-2 text-[#F7F7F2] focus:outline-none focus:border-[#B7C9AD]"
                  />
                </div>
                <div>
                  <label className="block text-[#A9B8AD] mb-1 font-medium uppercase tracking-wider">
                    Return (optional)
                  </label>
                  <input
                    type="date"
                    aria-label="Return date"
                    value={endDate}
                    onChange={(e) => {
                      resetDraftBinding();
                      setEndDate(e.target.value);
                    }}
                    className="w-full bg-[#0D1915] border border-[#233e32] rounded-xl px-3 py-2 text-[#F7F7F2] focus:outline-none focus:border-[#B7C9AD]"
                  />
                </div>
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-[#A9B8AD] mb-1 font-medium uppercase tracking-wider">
                    Travelers
                  </label>
                  <select
                    aria-label="Travelers"
                    value={adults}
                    onChange={(e) => {
                      resetDraftBinding();
                      setAdults(Number(e.target.value));
                    }}
                    className="w-full bg-[#0D1915] border border-[#233e32] rounded-xl px-3 py-2 text-[#F7F7F2] focus:outline-none focus:border-[#B7C9AD]"
                  >
                    <option value={1}>1 Adult</option>
                    <option value={2}>2 Adults</option>
                    <option value={4}>4 Adults</option>
                  </select>
                </div>
                <div>
                  <label className="block text-[#A9B8AD] mb-1 font-medium uppercase tracking-wider">
                    Rooms
                  </label>
                  <select
                    aria-label="Rooms"
                    value={rooms}
                    onChange={(e) => {
                      resetDraftBinding();
                      setRooms(Number(e.target.value));
                    }}
                    className="w-full bg-[#0D1915] border border-[#233e32] rounded-xl px-3 py-2 text-[#F7F7F2] focus:outline-none focus:border-[#B7C9AD]"
                  >
                    <option value={1}>1 Room</option>
                    <option value={2}>2 Rooms</option>
                  </select>
                </div>
              </div>

              <div>
                <label className="block text-[#A9B8AD] mb-2 font-medium uppercase tracking-wider">
                  Transport Preference
                </label>
                <div className="grid grid-cols-2 gap-2 bg-[#0D1915] p-1 rounded-xl border border-[#233e32]">
                  <button
                    type="button"
                    onClick={() => {
                      resetDraftBinding();
                      setMode("car");
                    }}
                    className={`flex items-center justify-center gap-2 py-2 rounded-lg font-semibold transition-all ${
                      mode === "car" ? "bg-[#15271F] text-[#B7C9AD]" : "text-[#A9B8AD]"
                    }`}
                  >
                    <Car className="h-3.5 w-3.5" />
                    <span>Petrol Car</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      resetDraftBinding();
                      setMode("motorcycle");
                    }}
                    className={`flex items-center justify-center gap-2 py-2 rounded-lg font-semibold transition-all ${
                      mode === "motorcycle" ? "bg-[#15271F] text-[#B7C9AD]" : "text-[#A9B8AD]"
                    }`}
                  >
                    <Bike className="h-3.5 w-3.5" />
                    <span>Motorcycle</span>
                  </button>
                </div>
              </div>

              <div className="pt-2">
                <div className="flex items-center justify-between mb-2">
                  <label className="block text-[#A9B8AD] font-medium uppercase tracking-wider">
                    Destinations & Stays
                  </label>
                  <button
                    type="button"
                    onClick={addDestination}
                    className="text-[#B7C9AD] hover:text-[#c9dbbe] flex items-center gap-1 font-semibold text-[11px]"
                  >
                    <Plus className="h-3 w-3" />
                    <span>Add Stop</span>
                  </button>
                </div>

                <div className="space-y-2.5">
                  {destinations.map((dest) => (
                    <div
                      key={dest.id}
                      className="bg-[#0D1915] p-3 rounded-xl border border-[#233e32] flex items-center justify-between gap-2"
                    >
                      <div className="flex-1">
                        <input
                          type="text"
                          value={dest.name}
                          onChange={(e) => updateDestination(dest.id, "name", e.target.value)}
                          className="w-full bg-transparent font-semibold text-[#F7F7F2] focus:outline-none"
                        />
                        <div className="flex items-center gap-2 text-[11px] text-[#A9B8AD] mt-1">
                          <span>Stay:</span>
                          <input
                            type="number"
                            min={1}
                            max={10}
                            value={dest.stayDays}
                            onChange={(e) =>
                              updateDestination(dest.id, "stayDays", Number(e.target.value))
                            }
                            className="w-10 bg-[#15271F] px-1 py-0.5 rounded text-center text-[#B7C9AD] focus:outline-none"
                          />
                          <span>nights</span>
                        </div>
                      </div>

                      {destinations.length > 1 && (
                        <button
                          type="button"
                          onClick={() => removeDestination(dest.id)}
                          className="text-[#687d6f] hover:text-[#e06d53] p-1 transition-colors"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              </div>

              <div className="pt-2">
                <label
                  htmlFor="hard-constraints-input"
                  className="block text-[#A9B8AD] font-medium uppercase tracking-wider mb-1.5"
                >
                  Hard Constraints
                </label>
                <input
                  id="hard-constraints-input"
                  type="text"
                  placeholder="e.g. must have halal dining, no lodging"
                  value={hardConstraintsText}
                  onChange={(e) => setHardConstraintsText(e.target.value)}
                  className="w-full bg-[#0D1915] px-3 py-2 rounded-xl border border-[#233e32] text-[#F7F7F2] placeholder-[#687d6f] focus:outline-none"
                />
              </div>

              <button
                type="button"
                onClick={triggerDurablePlan}
                disabled={isSubmitting || authLoading || !token}
                className="btn-sage w-full py-3 rounded-xl font-bold flex items-center justify-center gap-2 text-sm mt-4 shadow-lg disabled:opacity-60"
              >
                {isSubmitting ? (
                  <>
                    <RefreshCw className="h-4 w-4 animate-spin" />
                    <span>Starting Durable Plan...</span>
                  </>
                ) : savedTripId && pendingIdempotencyKey ? (
                  <>
                    <RefreshCw className="h-4 w-4" />
                    <span>Retry Plan Start</span>
                  </>
                ) : (
                  <>
                    <Sparkles className="h-4 w-4" />
                    <span>Start Durable Plan</span>
                  </>
                )}
              </button>
            </div>
          </div>
        </div>

        {/* RIGHT COLUMN: LIVE JOB PROGRESS, QUESTIONS, AND PUBLISHED RESULT */}
        <div className="lg:col-span-8 space-y-6">
          {/* Job Progress & Timeline Card */}
          {activeJobId && (
            <div className="glass-card p-6 rounded-3xl border border-[#233e32] space-y-4">
              <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                <div>
                  <h2 className="text-sm font-bold text-[#F7F7F2] uppercase tracking-wider flex items-center gap-2">
                    <Clock className="h-4 w-4 text-[#B7C9AD]" />
                    <span>Planning Progress</span>
                  </h2>
                  <p className="text-xs text-[#A9B8AD] mt-1">
                    Stage:{" "}
                    <span className="text-[#F7F7F2] font-semibold">
                      {(typeof jobSnapshot?.progress?.current_step === "string"
                        ? jobSnapshot.progress.current_step
                        : undefined) ||
                        jobSnapshot?.status ||
                        "QUEUED"}
                    </span>{" "}
                    · Applied cursor:{" "}
                    <span className="font-mono text-[#B7C9AD]">#{appliedCursor}</span>
                  </p>
                </div>

                <div className="flex items-center gap-2">
                  {connectionState.kind === "reconnecting" && (
                    <span className="text-xs text-[#D4A373] flex items-center gap-1.5">
                      <WifiOff className="h-3.5 w-3.5" />
                      Reconnecting (attempt {connectionState.attempt})...
                    </span>
                  )}
                  {connectionState.kind === "disconnected" && (
                    <button
                      type="button"
                      onClick={() =>
                        savedTripId &&
                        activeJobId &&
                        startWatchingJob(savedTripId, activeJobId, appliedCursor)
                      }
                      className="px-3 py-1.5 rounded-xl bg-[#15271F] text-[#B7C9AD] border border-[#B7C9AD]/30 text-xs font-semibold flex items-center gap-1.5"
                    >
                      <RefreshCw className="h-3.5 w-3.5" />
                      <span>Reconnect from #{appliedCursor}</span>
                    </button>
                  )}
                  {isJobActive && (
                    <button
                      type="button"
                      onClick={handleCancelJob}
                      disabled={isCancelling}
                      className="px-3 py-1.5 rounded-xl bg-[#271E15] text-[#D4A373] border border-[#D4A373]/30 text-xs font-semibold flex items-center gap-1.5 disabled:opacity-50"
                    >
                      <XCircle className="h-3.5 w-3.5" />
                      <span>{isCancelling ? "Cancelling..." : "Cancel Job"}</span>
                    </button>
                  )}
                </div>
              </div>

              {connectionState.kind === "disconnected" && (
                <div className="p-3 rounded-xl bg-[#271E15]/80 border border-[#D4A373]/40 text-xs text-[#D4A373]">
                  Connection lost: {connectionState.message}. Your job is still running on the
                  server; click Reconnect to resume from cursor #{appliedCursor}.
                </div>
              )}

              {/* Pending Questions (WAITING_USER) */}
              {!isJobExpired && jobSnapshot?.status === "WAITING_USER" && pendingQuestions.length > 0 && (
                <div className="space-y-3 pt-2 border-t border-[#233e32]">
                  {pendingQuestions.map((q) => {
                    const qType = q.question_type?.toUpperCase();
                    const choices = q.validation_rules?.choices;
                    const isDateRange =
                      qType === "DATE_RANGE" || q.validation_rules?.type === "date_range";
                    const isChoice =
                      qType === "CHOICE" || (Array.isArray(choices) && choices.length > 0);
                    const dateDraft = dateAnswers[q.question_id] ?? {
                      start: startDate || "",
                      end: endDate || "",
                    };

                    return (
                      <div
                        key={q.question_id}
                        className="p-4 rounded-2xl bg-[#0D1915] border border-[#B7C9AD]/40 space-y-3"
                      >
                        <div className="flex items-start justify-between gap-2">
                          <div className="flex items-start gap-2 text-xs">
                            <HelpCircle className="h-4 w-4 text-[#B7C9AD] shrink-0 mt-0.5" />
                            <div>
                              <p className="font-semibold text-[#F7F7F2]">{q.prompt}</p>
                              <p className="text-[11px] text-[#A9B8AD] mt-0.5">
                                Context version v{q.context_version}
                              </p>
                            </div>
                          </div>
                        </div>

                        {isDateRange ? (
                          <div className="grid grid-cols-2 gap-3 text-xs">
                            <div>
                              <label className="block text-[#A9B8AD] mb-1">Start date</label>
                              <input
                                type="date"
                                aria-label="Question start date"
                                value={dateDraft.start}
                                onChange={(e) =>
                                  setDateAnswers((prev) => ({
                                    ...prev,
                                    [q.question_id]: { ...dateDraft, start: e.target.value },
                                  }))
                                }
                                className="w-full bg-[#15271F] border border-[#233e32] rounded-xl px-3 py-2 text-[#F7F7F2]"
                              />
                            </div>
                            <div>
                              <label className="block text-[#A9B8AD] mb-1">End date</label>
                              <input
                                type="date"
                                aria-label="Question end date"
                                value={dateDraft.end}
                                onChange={(e) =>
                                  setDateAnswers((prev) => ({
                                    ...prev,
                                    [q.question_id]: { ...dateDraft, end: e.target.value },
                                  }))
                                }
                                className="w-full bg-[#15271F] border border-[#233e32] rounded-xl px-3 py-2 text-[#F7F7F2]"
                              />
                            </div>
                          </div>
                        ) : isChoice && choices && choices.length > 0 ? (
                          <div className="flex flex-wrap gap-2">
                            {choices.map((choice) => {
                              const selected = choiceAnswers[q.question_id] ?? choices[0];
                              return (
                                <button
                                  key={choice}
                                  type="button"
                                  onClick={() =>
                                    setChoiceAnswers((prev) => ({
                                      ...prev,
                                      [q.question_id]: choice,
                                    }))
                                  }
                                  className={`px-3 py-1.5 rounded-xl text-xs font-semibold border ${
                                    selected === choice
                                      ? "bg-[#15271F] text-[#B7C9AD] border-[#B7C9AD]"
                                      : "bg-[#15271F]/50 text-[#A9B8AD] border-[#233e32]"
                                  }`}
                                >
                                  {choice}
                                </button>
                              );
                            })}
                          </div>
                        ) : isChoice ? (
                          <input
                            type="text"
                            aria-label="Question choice"
                            value={choiceAnswers[q.question_id] ?? ""}
                            onChange={(e) =>
                              setChoiceAnswers((prev) => ({
                                ...prev,
                                [q.question_id]: e.target.value,
                              }))
                            }
                            placeholder="Enter selected option..."
                            className="w-full bg-[#15271F] border border-[#233e32] rounded-xl px-3 py-2 text-xs text-[#F7F7F2]"
                          />
                        ) : (
                          <input
                            type="text"
                            aria-label="Question answer"
                            value={textAnswers[q.question_id] ?? ""}
                            onChange={(e) =>
                              setTextAnswers((prev) => ({
                                ...prev,
                                [q.question_id]: e.target.value,
                              }))
                            }
                            placeholder="Enter your answer..."
                            className="w-full bg-[#15271F] border border-[#233e32] rounded-xl px-3 py-2 text-xs text-[#F7F7F2]"
                          />
                        )}

                        <button
                          type="button"
                          onClick={() => handleSubmitQuestion(q)}
                          disabled={isAnswering}
                          className="btn-sage px-4 py-2 rounded-xl text-xs font-bold disabled:opacity-50"
                        >
                          {isAnswering ? "Submitting..." : "Submit Answer"}
                        </button>
                      </div>
                    );
                  })}
                </div>
              )}

              {/* Terminal failure / cancellation / superseded / expired recovery banner */}
              {jobSnapshot &&
                (isJobExpired ||
                  jobSnapshot.status === "FAILED" ||
                  jobSnapshot.status === "CANCELLED" ||
                  jobSnapshot.status === "SUPERSEDED") && (
                  <div className="p-4 rounded-2xl bg-[#271E15]/80 border border-[#D4A373]/40 text-xs flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                    <div className="space-y-1">
                      <p className="font-bold text-[#F7F7F2]">
                        {isJobExpired ? "Job expired" : `Job ${jobSnapshot.status.toLowerCase()}`}
                      </p>
                      <p className="text-[#A9B8AD]">
                        {isJobExpired
                          ? "This planning job passed its execution deadline. Start a new plan for this trip."
                          : (typeof jobSnapshot.error?.message === "string"
                              ? jobSnapshot.error.message
                              : typeof jobSnapshot.error?.detail === "string"
                                ? jobSnapshot.error.detail
                                : null) ||
                            (jobSnapshot.status === "SUPERSEDED"
                              ? "This planning job was superseded by a newer trip version or execution."
                              : jobSnapshot.status === "CANCELLED"
                                ? "Planning was cancelled before completion."
                                : "No itinerary was published for this execution.")}
                      </p>
                    </div>
                    <div className="flex items-center gap-2 shrink-0">
                      <button
                        type="button"
                        onClick={() => void triggerDurablePlan()}
                        disabled={isSubmitting}
                        className="btn-sage px-3.5 py-2 rounded-xl text-xs font-bold whitespace-nowrap"
                      >
                        Start New Plan
                      </button>
                      <Link
                        href="/journeys"
                        className="px-3 py-2 rounded-xl bg-[#15271F] text-[#B7C9AD] border border-[#233e32] text-xs font-semibold whitespace-nowrap"
                      >
                        Back to Your Journeys
                      </Link>
                    </div>
                  </div>
                )}

              {/* Committed Timeline Events */}
              {timelineEvents.length > 0 && (
                <div className="space-y-1.5 pt-2 border-t border-[#233e32] max-h-56 overflow-y-auto">
                  {timelineEvents.map((ev) => (
                    <div
                      key={ev.id || `${activeJobId}-${ev.sequence}`}
                      className="flex items-center justify-between text-xs py-1 px-2 rounded-lg bg-[#0D1915]/70"
                    >
                      <span className="text-[#F7F7F2]">
                        <span className="font-mono text-[#B7C9AD] mr-2">#{ev.sequence}</span>
                        {EVENT_LABELS[ev.event_type] ?? ev.event_type}
                      </span>
                      <span className="text-[10px] font-mono text-[#A9B8AD]">
                        {new Date(ev.timestamp).toLocaleTimeString()}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* Empty state before planning */}
          {!activeJobId && !itinerary && (
            <div className="glass-card p-8 rounded-3xl border border-[#233e32] text-center space-y-2">
              <Compass className="h-8 w-8 text-[#B7C9AD] mx-auto" />
              <h2 className="text-base font-bold text-[#F7F7F2]">Ready for Durable Planning</h2>
              <p className="text-xs text-[#A9B8AD] max-w-md mx-auto">
                Configure your origin, destinations, and optional dates, then start a durable
                planning job. Live progress, questions, route geometry, and budget will appear here.
              </p>
            </div>
          )}

          {/* Published Itinerary View */}
          {itinerary && (
            <div className="space-y-6">
              {/* Partial / Infeasible / Unavailable Geometry Banner */}
              {(itinerary.status === "partial" ||
                itinerary.routing_status === "ROUTING_UNAVAILABLE" ||
                itinerary.route_status === "INFEASIBLE" ||
                !itinerary.map_geojson) && (
                <div className="p-4 rounded-2xl bg-[#271E15]/80 border border-[#D4A373]/40 text-xs space-y-1">
                  <div className="flex items-center gap-2 font-bold text-[#F7F7F2]">
                    <AlertTriangle className="h-4 w-4 text-[#D4A373]" />
                    <span>
                      Partial or Unrouted Result ({itinerary.routing_status || itinerary.route_status || itinerary.status})
                    </span>
                  </div>
                  {itinerary.route_diagnostics.length > 0 ? (
                    <ul className="list-disc pl-5 text-[#A9B8AD] space-y-0.5">
                      {itinerary.route_diagnostics.map((diag, idx) => (
                        <li key={idx}>{diag}</li>
                      ))}
                    </ul>
                  ) : (
                    <p className="text-[#A9B8AD]">
                      Authoritative road geometry is unavailable for this proposal; stops and
                      advisories are preserved without fabricated polylines.
                    </p>
                  )}
                </div>
              )}

              {/* Subheader & Tabs */}
              <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-[#233e32] pb-3">
                <div className="flex items-center flex-wrap gap-2">
                  {(
                    [
                      ["itinerary", "Solved Schedule"],
                      ["map", "Corridor Map"],
                      ["budget", "Itemized Budget"],
                      ["recommendations", "Corridor Places"],
                    ] as const
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => setActiveTab(key)}
                      className={`px-3 py-1.5 rounded-xl text-xs font-semibold transition-all ${
                        activeTab === key
                          ? "bg-[#15271F] text-[#B7C9AD] border border-[#B7C9AD]/30"
                          : "text-[#A9B8AD] hover:text-[#F7F7F2]"
                      }`}
                    >
                      {label}
                    </button>
                  ))}
                </div>

                {savedTripId && (
                  <Link
                    href={`/trips/${savedTripId}`}
                    className="text-xs text-[#B7C9AD] bg-[#15271F] hover:bg-[#1c352a] border border-[#B7C9AD]/30 px-3 py-1.5 rounded-xl flex items-center gap-1.5 font-semibold"
                  >
                    <span>Open Full Trip View</span>
                    <ExternalLink className="h-3.5 w-3.5" />
                  </Link>
                )}
              </div>

              {/* TAB 1: SOLVED SCHEDULE */}
              {activeTab === "itinerary" && (
                <div className="space-y-4">
                  {weatherStops.length > 0 ? (
                    <CorridorWeatherAdvisory stops={weatherStops} />
                  ) : (
                    <div className="p-3 rounded-xl bg-[#15271F]/60 border border-[#233e32] text-xs text-[#A9B8AD]">
                      Weather status: <span className="font-mono text-[#B7C9AD]">{itinerary.weather_status}</span>
                    </div>
                  )}

                  <div className="grid grid-cols-3 gap-3">
                    <div className="glass-card p-4 rounded-2xl border border-[#233e32]">
                      <span className="text-[11px] text-[#A9B8AD] block">Route Status</span>
                      <span className="text-sm font-bold text-[#F7F7F2]">
                        {itinerary.route_status || itinerary.routing_status || "UNROUTED"}
                      </span>
                    </div>
                    <div className="glass-card p-4 rounded-2xl border border-[#233e32]">
                      <span className="text-[11px] text-[#A9B8AD] block">Total Travel Time</span>
                      <span className="text-sm font-bold text-[#F7F7F2]">
                        {itinerary.schedule
                          ? `${Math.floor(itinerary.schedule.total_travel_minutes / 60)}h ${
                              itinerary.schedule.total_travel_minutes % 60
                            }m`
                          : "Unavailable"}
                      </span>
                    </div>
                    <div className="glass-card p-4 rounded-2xl border border-[#233e32]">
                      <span className="text-[11px] text-[#A9B8AD] block">Solver</span>
                      <span className="text-sm font-bold text-[#B7C9AD] flex items-center gap-1">
                        <CheckCircle2 className="h-4 w-4" />
                        {itinerary.schedule?.is_optimal ? "Optimal" : itinerary.status}
                      </span>
                    </div>
                  </div>

                  <div className="glass-card p-6 rounded-3xl border border-[#233e32] space-y-4">
                    <h3 className="text-sm font-bold text-[#F7F7F2] uppercase tracking-wider">
                      Published Stop Schedule
                    </h3>
                    {itinerary.schedule && itinerary.schedule.stops.length > 0 ? (
                      <div className="relative pl-6 border-l-2 border-[#233e32] space-y-6 ml-3">
                        {itinerary.schedule.stops.map((stop, idx) => (
                          <div key={`${stop.position}-${stop.name}`} className="relative">
                            <div className="absolute -left-[31px] top-0.5 h-4 w-4 rounded-full bg-[#15271F] border-2 border-[#B7C9AD]" />
                            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                              <div>
                                <div className="flex items-center gap-2">
                                  <span className="text-xs font-mono text-[#B7C9AD]">
                                    Stop #{stop.position}
                                  </span>
                                  <h4 className="text-sm font-bold text-[#F7F7F2]">{stop.name}</h4>
                                  {(stop.is_hours_assumed || stop.hours_status === "HOURS_ASSUMED") && (
                                    <span className="px-1.5 py-0.5 rounded bg-[#271E15] text-[#D4A373] text-[10px] font-mono">
                                      HOURS_ASSUMED
                                    </span>
                                  )}
                                </div>
                                <p className="text-xs text-[#A9B8AD] mt-1">
                                  Arrival: <span className="text-[#F7F7F2]">{stop.arrival_time}</span>{" "}
                                  • Departure:{" "}
                                  <span className="text-[#F7F7F2]">{stop.departure_time}</span>
                                </p>
                              </div>
                              {idx > 0 && itinerary.schedule?.legs[idx - 1] && (
                                <div className="bg-[#0D1915] px-3 py-1.5 rounded-xl border border-[#233e32] text-xs">
                                  <span className="font-semibold text-[#B7C9AD]">
                                    {itinerary.schedule.legs[idx - 1].distance_km} km (
                                    {itinerary.schedule.legs[idx - 1].duration_minutes}m)
                                  </span>
                                </div>
                              )}
                            </div>
                          </div>
                        ))}
                      </div>
                    ) : (
                      <p className="text-xs text-[#A9B8AD]">
                        No solved driving schedule was produced for this result.
                      </p>
                    )}
                  </div>
                </div>
              )}

              {/* TAB 2: CORRIDOR MAP */}
              {activeTab === "map" && (
                <div className="space-y-4">
                  <div className="bg-[#15271F] p-4 rounded-2xl border border-[#233E32] flex items-center justify-between">
                    <div className="flex items-center gap-2 text-sm font-bold text-[#F7F7F2]">
                      <MapIcon className="w-4 h-4 text-[#B7C9AD]" />
                      <span>Authoritative Route Map</span>
                    </div>
                    <span className="text-xs font-mono text-[#B7C9AD]">
                      {itinerary.route_id ? `Route ${itinerary.route_id.slice(0, 8)}` : "No route geometry"}
                    </span>
                  </div>
                  {itinerary.map_geojson ? (
                    <div className="h-[480px] w-full rounded-2xl overflow-hidden border border-[#233E32]">
                      <CorridorMapWrapper
                        geoJson={itinerary.map_geojson}
                        stops={mapStops}
                        places={mapPlaces}
                        timezone={itinerary.timezone}
                      />
                    </div>
                  ) : (
                    <div className="p-6 rounded-2xl bg-[#0D1915] border border-[#233e32] text-xs text-[#A9B8AD]">
                      No road geometry is available for this itinerary. Per fail-closed routing rules,
                      straight-line polylines are not drawn.
                    </div>
                  )}
                </div>
              )}

              {/* TAB 3: ITEMIZED BUDGET */}
              {activeTab === "budget" && (
                <div className="glass-card rounded-3xl p-6 border border-[#233e32] space-y-4">
                  <h3 className="text-sm font-bold text-[#F7F7F2] uppercase tracking-wider flex items-center gap-2">
                    <Receipt className="h-4 w-4 text-[#B7C9AD]" />
                    <span>Itemized Budget</span>
                  </h3>
                  <div className="divide-y divide-[#15271F] text-xs">
                    {itinerary.budget_lines.map((line, idx) => (
                      <div key={`${line.category}-${idx}`} className="py-3 flex items-center justify-between gap-4">
                        <div>
                          <div className="flex items-center gap-2">
                            <span className="font-semibold text-[#F7F7F2]">{line.category}</span>
                            <span className="px-1.5 py-0.5 rounded bg-[#15271F] text-[#B7C9AD] text-[10px] font-mono">
                              {line.amount === null ? "UNKNOWN" : line.estimated ? "ESTIMATED" : "QUOTED"}
                            </span>
                          </div>
                          <span className="text-[#A9B8AD]">
                            {line.unknown_reason || line.basis}
                          </span>
                        </div>
                        <span className="font-mono font-bold text-[#F7F7F2]">
                          {line.amount === null ? "UNKNOWN" : `${line.currency} ${line.amount}`}
                        </span>
                      </div>
                    ))}
                  </div>
                  {itinerary.budget_summary && (
                    <div className="pt-3 border-t border-[#233e32] flex items-center justify-between text-xs">
                      <span className="text-[#A9B8AD]">
                        Known total ({itinerary.budget_summary.is_complete ? "complete" : `${itinerary.budget_summary.unknown_count} unknown items`})
                      </span>
                      <span className="font-mono font-bold text-[#B7C9AD] text-sm">
                        {itinerary.budget_summary.known_total.currency}{" "}
                        {itinerary.budget_summary.known_total.amount}
                      </span>
                    </div>
                  )}
                </div>
              )}

              {/* TAB 4: CORRIDOR PLACES */}
              {activeTab === "recommendations" && (
                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                  {itinerary.editorial_recommendations.length > 0 ? (
                    itinerary.editorial_recommendations.map((rec, idx) => (
                      <div
                        key={`${rec.name ?? rec.primary_name ?? idx}`}
                        className="glass-card p-5 rounded-2xl border border-[#233e32] space-y-2 text-xs"
                      >
                        <div className="flex items-center justify-between">
                          <span className="font-bold text-[#F7F7F2] text-sm">
                            {rec.name ?? rec.primary_name ?? "Editorial Place"}
                          </span>
                          <span className="px-2 py-0.5 rounded bg-[#15271F] text-[#B7C9AD] text-[10px] font-mono">
                            {rec.uncertainty}
                          </span>
                        </div>
                        {rec.description && <p className="text-[#A9B8AD]">{rec.description}</p>}
                        {rec.source && (
                          <p className="text-[11px] text-[#B7C9AD]">Source: {rec.source}</p>
                        )}
                      </div>
                    ))
                  ) : (
                    <div className="col-span-full p-6 rounded-2xl bg-[#0D1915] border border-[#233e32] text-xs text-[#A9B8AD]">
                      No editorial corridor recommendations were returned for this itinerary.
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

export default function DashboardPage() {
  return (
    <Suspense
      fallback={
        <div className="min-h-screen bg-[#0D1915] flex flex-col items-center justify-center text-[#B7C9AD] gap-3">
          <div className="h-8 w-8 rounded-full border-2 border-[#B7C9AD] border-t-transparent animate-spin" />
          <span className="text-xs font-mono tracking-wider uppercase">
            Loading SWENA planner...
          </span>
        </div>
      }
    >
      <DashboardContent />
    </Suspense>
  );
}
