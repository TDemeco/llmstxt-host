"use client";

import { useEffect, useState } from "react";

import { CuratedSections } from "@/components/CuratedSections";
import { FilePanel } from "@/components/FilePanel";
import { OutcomeNotice } from "@/components/OutcomeNotice";
import { ProgressStepper } from "@/components/ProgressStepper";
import { RawFileFallback } from "@/components/RawFileFallback";
import { VersionTimeline } from "@/components/VersionTimeline";
import { api } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { siteCopy, submitErrorText } from "@/lib/copy";
import { bracketHost } from "@/lib/submit";
import { useSiteProgress, type SiteProgress } from "@/lib/useSiteProgress";

type SiteInfo = components["schemas"]["SiteInfo"];

// A run that finished while the visitor watched has a file now but no server
// snapshot of it, so fetch the fresh metadata first, then the pinned bytes for
// that exact version, and hand both to the same panel the server renders.
// Pinning the bytes to the version number keeps the panel, the curated list, and
// the metadata on one version even if a newer one publishes mid load. A degraded
// run still published a file, so this path covers it too. While the fetch is in
// flight, or if it stumbles, the raw address is always there to fall back on.
function ReadyFile({ host }: { host: string }) {
  const [loaded, setLoaded] = useState<{ site: SiteInfo; fileText: string } | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    async function load() {
      try {
        const siteRes = await api.GET("/api/sites/{host}", { params: { path: { host } } });
        if (cancelled) return;
        const site = siteRes.data;
        const number = site?.current_version?.number;
        if (!site || number === undefined) {
          setFailed(true);
          return;
        }
        const textRes = await api.GET("/api/sites/{host}/versions/{number}/llms.txt", {
          params: { path: { host, number } },
          parseAs: "text",
        });
        if (cancelled) return;
        if (typeof textRes.data === "string") {
          setLoaded({ site, fileText: textRes.data });
        } else {
          setFailed(true);
        }
      } catch {
        if (!cancelled) setFailed(true);
      }
    }
    load();
    return () => {
      cancelled = true;
    };
  }, [host]);

  if (loaded) {
    const number = loaded.site.current_version?.number;
    return (
      <div className="flex w-full flex-col gap-8">
        <FilePanel site={loaded.site} fileText={loaded.fileText} />
        {number !== undefined ? <CuratedSections host={host} number={number} /> : null}
        <VersionTimeline host={host} />
      </div>
    );
  }

  return <RawFileFallback host={host} body={failed ? siteCopy.readyBody : siteCopy.preparingFile} />;
}

type SiteLiveProps = {
  host: string;
  initialSite: SiteInfo;
};

// The lifecycle of a site with no published file yet. A retry remounts the inner
// view so the progress hook starts polling again from scratch: once it parks on
// a terminal state it will not poll on its own.
export function SiteLive({ host, initialSite }: SiteLiveProps) {
  const [attempt, setAttempt] = useState(0);
  return (
    <LiveView
      key={attempt}
      host={host}
      // Only the first mount trusts the server snapshot. A retry has just
      // requeued the run, so a stale failed snapshot must not flash.
      initialSite={attempt === 0 ? initialSite : null}
      onRetried={() => setAttempt((n) => n + 1)}
    />
  );
}

type View = "ready" | "failed" | "active";

// Before the first poll lands the hook reports a null state, so fall back to
// what the server already knew. Once polling reports a terminal state with no
// published file, the run ended with nothing to show.
function viewFor(progress: SiteProgress, initialSite: SiteInfo | null): View {
  if (progress.versionReady) return "ready";
  if (progress.state === null) {
    return initialSite?.generation_state === "failed" ? "failed" : "active";
  }
  if (
    progress.state === "failed" ||
    progress.state === "succeeded" ||
    progress.state === "degraded"
  ) {
    return "failed";
  }
  return "active";
}

type LiveViewProps = {
  host: string;
  initialSite: SiteInfo | null;
  onRetried: () => void;
};

// The address to resubmit on retry. The stored root URL is the exact thing the
// site was first submitted with, so prefer it. Falling back to the bracketed
// host covers a remounted retry with no snapshot.
function retrySubmitUrl(initialSite: SiteInfo | null, host: string): string {
  if (initialSite?.root_url) return initialSite.root_url;
  return bracketHost(host);
}

function LiveView({ host, initialSite, onRetried }: LiveViewProps) {
  const progress = useSiteProgress(host);
  const [retrying, setRetrying] = useState(false);
  const [retryError, setRetryError] = useState<string | null>(null);
  const view = viewFor(progress, initialSite);

  if (view === "ready") {
    return <ReadyFile host={host} />;
  }

  if (view === "failed") {
    const reason = progress.outcome?.reason ?? initialSite?.last_check?.reason ?? null;
    const degradedReason = progress.outcome?.degraded_reason ?? null;
    const policyDenial = reason === "robots_disallowed";

    async function retry() {
      if (retrying) return;
      setRetrying(true);
      setRetryError(null);
      try {
        const { data, error } = await api.POST("/api/sites", {
          body: { url: retrySubmitUrl(initialSite, host) },
        });
        if (data) {
          onRetried();
          return;
        }
        // A non-2xx hands back an error body instead of throwing, so map its
        // reason to a sentence rather than silently re-enabling the button.
        setRetryError(submitErrorText(error?.reason ?? ""));
      } catch {
        // A transport failure rejects with no body, so show the generic fallback.
        setRetryError(submitErrorText(""));
      }
      setRetrying(false);
    }

    return (
      <div className="flex w-full max-w-xl flex-col gap-4">
        <OutcomeNotice failureReason={reason} degradedReason={degradedReason} />
        <p className="text-sm text-neutral-600 dark:text-neutral-400">
          {policyDenial ? siteCopy.retryHintPolicy : siteCopy.retryHint}
        </p>
        <button
          type="button"
          onClick={retry}
          disabled={retrying}
          className="self-start rounded-lg bg-neutral-900 px-5 py-2.5 text-sm font-medium text-white transition-colors hover:bg-neutral-700 focus:outline-none focus:ring-2 focus:ring-neutral-400 disabled:cursor-not-allowed disabled:opacity-60 dark:bg-white dark:text-neutral-900 dark:hover:bg-neutral-200"
        >
          {siteCopy.retryLabel}
        </button>
        {retryError ? (
          <p role="alert" className="text-sm text-red-600 dark:text-red-400">
            {retryError}
          </p>
        ) : null}
      </div>
    );
  }

  return (
    <div className="flex w-full max-w-xl flex-col gap-3">
      <ProgressStepper
        state={progress.state}
        phase={progress.phase}
        counters={progress.counters}
      />
      {progress.reconnecting ? (
        <p className="text-xs text-neutral-400 dark:text-neutral-500">
          {siteCopy.reconnectingHint}
        </p>
      ) : null}
    </div>
  );
}
