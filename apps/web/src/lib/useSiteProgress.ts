"use client";

import { useEffect, useState } from "react";

import { api } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";

type ProgressResponse = components["schemas"]["ProgressResponse"];

// One second between polls while a run is live, five seconds while the tab is
// hidden or while we are backing off after a failed request.
const ACTIVE_DELAY_MS = 1000;
const HIDDEN_DELAY_MS = 5000;
const BACKOFF_CAP_MS = 5000;

const TERMINAL_STATES: ReadonlySet<string> = new Set(["succeeded", "degraded", "failed"]);

export type SiteProgress = {
  state: ProgressResponse["state"] | null;
  phase: ProgressResponse["phase"];
  counters: ProgressResponse["counters"] | null;
  outcome: ProgressResponse["outcome"] | null;
  versionReady: boolean;
  updatedAt: string | null;
  reconnecting: boolean;
};

const INITIAL: SiteProgress = {
  state: null,
  phase: null,
  counters: null,
  outcome: null,
  versionReady: false,
  updatedAt: null,
  reconnecting: false,
};

function toProgress(data: ProgressResponse): SiteProgress {
  return {
    state: data.state,
    phase: data.phase,
    counters: data.counters,
    outcome: data.outcome,
    versionReady: data.version_ready,
    updatedAt: data.updated_at,
    reconnecting: false,
  };
}

// Polls the progress endpoint for one host and hands back the latest snapshot.
// The next poll is scheduled only after the current one settles, so a slow
// response can never overlap the following request or land out of order.
export function useSiteProgress(host: string): SiteProgress {
  const [progress, setProgress] = useState<SiteProgress>(INITIAL);

  // A new host starts from a clean slate, so the previous host's snapshot never
  // shows before its first poll settles. Resetting here during render, rather
  // than in the effect, applies it before the new host paints.
  const [pollingHost, setPollingHost] = useState(host);
  if (host !== pollingHost) {
    setPollingHost(host);
    setProgress(INITIAL);
  }

  useEffect(() => {
    let cancelled = false;
    let inFlight = false;
    let backoffMs = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const controller = new AbortController();

    function delayMs(): number {
      const base =
        document.visibilityState === "hidden" ? HIDDEN_DELAY_MS : ACTIVE_DELAY_MS;
      return Math.max(base, backoffMs);
    }

    function schedule() {
      if (cancelled) return;
      timer = setTimeout(run, delayMs());
    }

    function noteError() {
      backoffMs = backoffMs === 0 ? ACTIVE_DELAY_MS : Math.min(backoffMs * 2, BACKOFF_CAP_MS);
      setProgress((prev) => ({ ...prev, reconnecting: true }));
    }

    async function run() {
      if (cancelled) return;
      timer = undefined;
      inFlight = true;
      try {
        const { data } = await api.GET("/api/sites/{host}/progress", {
          params: { path: { host } },
          signal: controller.signal,
        });
        if (cancelled) return;
        if (data) {
          backoffMs = 0;
          setProgress(toProgress(data));
          if (TERMINAL_STATES.has(data.state)) return;
        } else {
          noteError();
        }
      } catch {
        if (cancelled) return;
        noteError();
      } finally {
        inFlight = false;
      }
      schedule();
    }

    // A hidden tab that comes back into view, or the reverse, reschedules the
    // waiting poll with the fresh delay. An in-flight request is left alone: it
    // picks up the new delay when it settles.
    function onVisibilityChange() {
      if (cancelled || inFlight || timer === undefined) return;
      clearTimeout(timer);
      schedule();
    }

    document.addEventListener("visibilitychange", onVisibilityChange);
    run();

    return () => {
      cancelled = true;
      if (timer !== undefined) clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
      controller.abort();
    };
  }, [host]);

  return progress;
}
