"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import {
  AlertTriangle,
  ArrowRight,
  Clock,
  Compass,
  FileEdit,
  Lock,
  Plus,
  RefreshCw,
  Search,
} from "lucide-react";
import { useAuth } from "@/components/providers/AuthProvider";

interface TripListItem {
  trip_id: string;
  display_label: string;
  updated_at: string;
  current_version: number;
  state: string;
  resumable_job_id?: string | null;
  resumable_job_status?: string | null;
  latest_job_status?: string | null;
  has_published_itinerary: boolean;
}

interface TripListResponse {
  items: TripListItem[];
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
}

const PAGE_LIMIT = 10;

export default function YourJourneysPage() {
  const { token, isLoading: authLoading, login } = useAuth();
  const apiBase = process.env.NEXT_PUBLIC_API_BASE_URL || "http://localhost:8000";

  const [items, setItems] = useState<TripListItem[]>([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<"all" | "resumable" | "published" | "draft">(
    "all",
  );

  const fetchJourneys = useCallback(
    async (pageOffset: number) => {
      if (!token) return;
      setLoading(true);
      setLoadError(null);
      setAuthError(null);

      try {
        const res = await fetch(
          `${apiBase}/api/v1/trips?limit=${PAGE_LIMIT}&offset=${pageOffset}`,
          {
            headers: {
              Accept: "application/json",
              Authorization: `Bearer ${token}`,
            },
            cache: "no-store",
          },
        );

        if (res.status === 401) {
          setAuthError("Your session has expired. Sign in again to view your saved journeys.");
          setItems([]);
          return;
        }
        if (!res.ok) {
          const body = await res.json().catch(() => ({}));
          setLoadError(
            typeof body?.detail === "string"
              ? body.detail
              : `Could not load journeys (HTTP ${res.status}).`,
          );
          return;
        }

        const data = (await res.json()) as TripListResponse;
        setItems(data.items);
        setTotal(data.total);
        setHasMore(data.has_more);
      } catch (err) {
        setLoadError(err instanceof Error ? err.message : "Network error loading your journeys.");
      } finally {
        setLoading(false);
      }
    },
    [apiBase, token],
  );

  useEffect(() => {
    if (authLoading) return;
    if (!token) {
      setItems([]);
      setTotal(0);
      setHasMore(false);
      return;
    }
    void fetchJourneys(offset);
  }, [authLoading, fetchJourneys, offset, token]);

  const filteredItems = items.filter((item) => {
    if (
      searchQuery.trim() &&
      !item.display_label.toLowerCase().includes(searchQuery.trim().toLowerCase())
    ) {
      return false;
    }
    if (statusFilter === "resumable") return Boolean(item.resumable_job_id);
    if (statusFilter === "published") return item.has_published_itinerary && !item.resumable_job_id;
    if (statusFilter === "draft") return !item.resumable_job_id && !item.has_published_itinerary;
    return true;
  });

  return (
    <div className="py-10 px-4 sm:px-6 max-w-6xl mx-auto space-y-6">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 pb-6 border-b border-[#15271F]">
        <div>
          <div className="inline-flex items-center gap-2 px-3 py-1 rounded-full bg-[#15271F] border border-[#B7C9AD]/20 text-xs font-semibold text-[#B7C9AD] uppercase tracking-wider mb-2">
            <Compass className="h-3.5 w-3.5" />
            <span>Saved Trips & Active Plans</span>
          </div>
          <h1 className="text-2xl sm:text-3xl font-bold text-[#F7F7F2]">Your Journeys</h1>
          <p className="text-xs text-[#A9B8AD] mt-1">
            Resume in-progress planning jobs, edit saved drafts, or open published itineraries.
          </p>
        </div>

        <Link
          href="/dashboard"
          className="btn-sage px-4 py-2.5 rounded-xl text-xs font-bold inline-flex items-center gap-1.5 self-start sm:self-auto"
        >
          <Plus className="h-4 w-4" />
          <span>New Trip</span>
        </Link>
      </div>

      {/* Sign-in gate */}
      {!authLoading && (!token || authError) && (
        <div
          role="alert"
          className="p-6 rounded-2xl bg-[#15271F] border border-[#D4A373]/40 flex flex-col sm:flex-row sm:items-center justify-between gap-4"
        >
          <div className="flex items-start gap-3 text-xs">
            <Lock className="h-5 w-5 text-[#D4A373] shrink-0 mt-0.5" />
            <div className="space-y-1">
              <p className="font-bold text-[#F7F7F2] text-sm">Authentication Required</p>
              <p className="text-[#A9B8AD]">
                {authError ?? "Sign in with your SWENA account to view and resume your journeys."}
              </p>
            </div>
          </div>

          {/* Page-scoped filter notice when more than 1 API page exists */}
          {total > items.length && (searchQuery.trim() || statusFilter !== "all") && (
            <div className="text-[11px] text-[#A9B8AD] px-1">
              Filtering loaded page ({items.length} of {total} journeys). Use Previous/Next to
              check other pages.
            </div>
          )}
          <button
            type="button"
            onClick={login}
            className="btn-sage px-4 py-2 rounded-xl text-xs font-bold whitespace-nowrap"
          >
            Sign In
          </button>
        </div>
      )}

      {/* Authenticated content */}
      {token && !authError && (
        <>
          {/* Filter & Search Bar */}
          <div className="glass-card p-4 rounded-2xl border border-[#233e32] flex flex-col sm:flex-row gap-3 items-stretch sm:items-center justify-between">
            <div className="relative flex-1">
              <Search className="h-4 w-4 text-[#A9B8AD] absolute left-3 top-2.5" />
              <input
                type="text"
                aria-label="Search journeys"
                placeholder="Search by origin or destination..."
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                className="w-full bg-[#0D1915] border border-[#233e32] rounded-xl pl-9 pr-3 py-2 text-xs text-[#F7F7F2] focus:outline-none focus:border-[#B7C9AD]"
              />
            </div>

            <div className="flex items-center gap-2 flex-wrap">
              {(
                [
                  ["all", "All"],
                  ["resumable", "Resumable"],
                  ["published", "Published"],
                  ["draft", "Drafts"],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  onClick={() => setStatusFilter(key)}
                  className={`px-3 py-1.5 rounded-xl text-xs font-semibold transition-all ${
                    statusFilter === key
                      ? "bg-[#15271F] text-[#B7C9AD] border border-[#B7C9AD]/30"
                      : "text-[#A9B8AD] hover:text-[#F7F7F2]"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>

          {/* Page-scoped filter notice when more than 1 API page exists */}
          {total > items.length && (searchQuery.trim() || statusFilter !== "all") && (
            <div className="text-[11px] text-[#A9B8AD] px-1">
              Filtering loaded page ({items.length} of {total} journeys). Use Previous/Next to
              check other pages.
            </div>
          )}

          {/* Error state */}
          {loadError && (
            <div
              role="alert"
              className="p-4 rounded-2xl bg-[#271E15]/80 border border-[#D4A373]/40 flex items-center justify-between gap-3 text-xs"
            >
              <div className="flex items-center gap-2.5">
                <AlertTriangle className="h-4 w-4 text-[#D4A373] shrink-0" />
                <span className="text-[#F7F7F2]">{loadError}</span>
              </div>
              <button
                type="button"
                onClick={() => void fetchJourneys(offset)}
                className="px-3 py-1.5 rounded-lg bg-[#15271F] text-[#B7C9AD] border border-[#B7C9AD]/30 font-semibold"
              >
                Retry
              </button>
            </div>
          )}

          {/* Loading state */}
          {loading && (
            <div className="space-y-3" aria-label="Loading journeys">
              {[1, 2, 3].map((n) => (
                <div
                  key={n}
                  className="glass-card p-5 rounded-2xl border border-[#233e32] animate-pulse flex items-center justify-between"
                >
                  <div className="space-y-2">
                    <div className="h-4 w-48 bg-[#15271F] rounded" />
                    <div className="h-3 w-32 bg-[#15271F] rounded" />
                  </div>
                  <div className="h-8 w-28 bg-[#15271F] rounded-xl" />
                </div>
              ))}
            </div>
          )}

          {/* Empty state (account has 0 trips vs. 0 matches on current page) */}
          {!loading && !loadError && filteredItems.length === 0 && items.length === 0 && (
            <div className="glass-card p-10 rounded-3xl border border-[#233e32] text-center space-y-3">
              <Compass className="h-8 w-8 text-[#B7C9AD] mx-auto" />
              <h2 className="text-base font-bold text-[#F7F7F2]">No saved journeys yet</h2>
              <p className="text-xs text-[#A9B8AD] max-w-md mx-auto">
                Start a new trip brief in the planner to save drafts, track durable jobs, and revisit
                published itineraries from any device.
              </p>
              <Link
                href="/dashboard"
                className="btn-sage px-4 py-2 rounded-xl text-xs font-bold inline-flex items-center gap-1.5 mt-2"
              >
                <Plus className="h-4 w-4" />
                <span>Start Your First Trip</span>
              </Link>
            </div>
          )}

          {!loading && !loadError && filteredItems.length === 0 && items.length > 0 && (
            <div className="glass-card p-8 rounded-3xl border border-[#233e32] text-center space-y-3">
              <h2 className="text-base font-bold text-[#F7F7F2]">
                No matching journeys on this page
              </h2>
              <p className="text-xs text-[#A9B8AD] max-w-md mx-auto">
                Showing entries {offset + 1}–{offset + items.length} of {total}. Clear filters or
                check another page.
              </p>
              <button
                type="button"
                onClick={() => {
                  setSearchQuery("");
                  setStatusFilter("all");
                }}
                className="btn-sage px-4 py-2 rounded-xl text-xs font-bold"
              >
                Clear filters
              </button>
            </div>
          )}

          {/* Trip list */}
          {!loading && filteredItems.length > 0 && (
            <div className="space-y-3">
              {filteredItems.map((item) => {
                const targetHref = item.resumable_job_id
                  ? `/dashboard?trip_id=${encodeURIComponent(item.trip_id)}&job_id=${encodeURIComponent(item.resumable_job_id)}`
                  : item.has_published_itinerary
                    ? `/trips/${encodeURIComponent(item.trip_id)}`
                    : `/dashboard?trip_id=${encodeURIComponent(item.trip_id)}`;

                const actionLabel = item.resumable_job_id
                  ? "Resume Planning"
                  : item.has_published_itinerary
                    ? "View Itinerary"
                    : "Edit Brief";

                return (
                  <div
                    key={item.trip_id}
                    className="glass-card p-5 rounded-2xl border border-[#233e32] flex flex-col sm:flex-row sm:items-center justify-between gap-4"
                  >
                    <div className="space-y-1.5">
                      <div className="flex items-center gap-2.5 flex-wrap">
                        <h2 className="text-base font-bold text-[#F7F7F2]">{item.display_label}</h2>
                        <span className="px-2 py-0.5 rounded bg-[#15271F] text-[#B7C9AD] text-[10px] font-mono border border-[#233e32]">
                          v{item.current_version}
                        </span>
                        {item.resumable_job_status ? (
                          <span className="px-2 py-0.5 rounded bg-[#271E15] text-[#D4A373] text-[10px] font-mono border border-[#D4A373]/30">
                            {item.resumable_job_status}
                          </span>
                        ) : item.has_published_itinerary ? (
                          <span className="px-2 py-0.5 rounded bg-[#15271F] text-[#B7C9AD] text-[10px] font-mono border border-[#B7C9AD]/30">
                            PUBLISHED
                          </span>
                        ) : item.latest_job_status ? (
                          <span className="px-2 py-0.5 rounded bg-[#15271F] text-[#A9B8AD] text-[10px] font-mono border border-[#233e32]">
                            {item.latest_job_status}
                          </span>
                        ) : (
                          <span className="px-2 py-0.5 rounded bg-[#15271F] text-[#A9B8AD] text-[10px] font-mono border border-[#233e32]">
                            {item.state.toUpperCase()}
                          </span>
                        )}
                      </div>

                      <div className="flex items-center gap-3 text-xs text-[#A9B8AD]">
                        <span className="font-mono">{item.trip_id.slice(0, 8)}</span>
                        <span className="flex items-center gap-1">
                          <Clock className="h-3 w-3" />
                          Updated {new Date(item.updated_at).toLocaleString()}
                        </span>
                      </div>
                    </div>

                    <Link
                      href={targetHref}
                      className="btn-sage px-4 py-2 rounded-xl text-xs font-bold inline-flex items-center gap-1.5 self-start sm:self-auto whitespace-nowrap"
                    >
                      {item.resumable_job_id ? (
                        <RefreshCw className="h-3.5 w-3.5" />
                      ) : !item.has_published_itinerary ? (
                        <FileEdit className="h-3.5 w-3.5" />
                      ) : null}
                      <span>{actionLabel}</span>
                      <ArrowRight className="h-3.5 w-3.5" />
                    </Link>
                  </div>
                );
              })}
            </div>
          )}

          {/* Pagination */}
          {(offset > 0 || hasMore) && (
            <div className="flex items-center justify-between pt-2 text-xs text-[#A9B8AD]">
              <span>
                Showing {offset + 1}–{offset + items.length} of {total}
              </span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  disabled={offset === 0 || loading}
                  onClick={() => setOffset((prev) => Math.max(0, prev - PAGE_LIMIT))}
                  className="px-3 py-1.5 rounded-xl bg-[#15271F] text-[#F7F7F2] border border-[#233e32] disabled:opacity-40"
                >
                  Previous
                </button>
                <button
                  type="button"
                  disabled={!hasMore || loading}
                  onClick={() => setOffset((prev) => prev + PAGE_LIMIT)}
                  className="px-3 py-1.5 rounded-xl bg-[#15271F] text-[#F7F7F2] border border-[#233e32] disabled:opacity-40"
                >
                  Next
                </button>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}
