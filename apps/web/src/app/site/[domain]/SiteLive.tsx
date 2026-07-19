"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { CuratedSections } from "@/components/CuratedSections";
import { FilePanel } from "@/components/FilePanel";
import { OutcomeNotice } from "@/components/OutcomeNotice";
import { PendingUpdateBanner } from "@/components/PendingUpdateBanner";
import { ProgressStepper } from "@/components/ProgressStepper";
import { RawFileFallback } from "@/components/RawFileFallback";
import { ThinContentNotice } from "@/components/ThinContentNotice";
import { VersionTimeline } from "@/components/VersionTimeline";
import { api } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import {
  checkCooldownText,
  checkNowCopy,
  failureCard,
  jobFailureText,
  progressLog,
  siteCopy,
  submitErrorText,
  succeeded,
} from "@/lib/copy";
import { bracketHost } from "@/lib/submit";
import { btnPrimary } from "@/lib/ui";
import { useSiteProgress, type SiteProgress } from "@/lib/useSiteProgress";

type SiteInfo = components["schemas"]["SiteInfo"];

type ReadyFileViewProps = {
  host: string;
  initialSite: SiteInfo | null;
  initialFileText: string | null;
};

// The published file view, shared by the server rendered page and the live
// completion path: the panel, the recheck button, the curated page list, and the
// version history, all sitting on one version.
//
// The server hands over the site snapshot and the pinned bytes when it has them,
// so the file paints on the first render with no client fetch. A run that
// finished while the visitor watched arrives with nothing, so it fetches the
// fresh metadata first, then the pinned bytes for that exact version. Pinning the
// bytes to the version number keeps the panel, the curated list, and the metadata
// on one version even if a newer one publishes mid load. A degraded run still
// published a file, so that path is covered too. While the fetch is in flight, or
// if it stumbles, the raw address is always there to fall back on.
// A finished recheck bumps a refresh key to re-run this load and remount the
// history, so a newly published version replaces what is shown without the file
// blinking out. A failed refetch leaves the old bytes in place instead of the
// fallback, since loaded only clears on the very first load.
export function ReadyFileView({ host, initialSite, initialFileText }: ReadyFileViewProps) {
  const hasInitial = initialSite !== null && initialFileText !== null;
  const [loaded, setLoaded] = useState<{ site: SiteInfo; fileText: string } | null>(
    hasInitial ? { site: initialSite, fileText: initialFileText } : null,
  );
  const [failed, setFailed] = useState(false);
  const [refreshKey, setRefreshKey] = useState(0);
  // The server already rendered these bytes, so the first load has nothing to do.
  // Consume the flag on mount and let a recheck be what fetches next.
  const skipInitialFetch = useRef(hasInitial);

  useEffect(() => {
    if (skipInitialFetch.current) {
      skipInitialFetch.current = false;
      return;
    }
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
  }, [host, refreshKey]);

  // The banner reads the client owned site state, so a recheck that opens or
  // clears a hold moves it without a manual reload. Before the first load it
  // falls back to the server snapshot, which keeps a page that arrived already
  // pending showing the banner on the first paint.
  const update = loaded?.site.update ?? initialSite?.update;
  if (loaded) {
    const number = loaded.site.current_version?.number;
    return (
      <div className="flex w-full flex-col gap-8">
        <PendingUpdateBanner update={update} />
        <FilePanel site={loaded.site} fileText={loaded.fileText} />
        <ThinContentNotice thinShare={loaded.site.current_version?.thin_share} />
        <CheckNow
          host={host}
          update={loaded.site.update}
          onChecked={() => setRefreshKey((n) => n + 1)}
        />
        {number !== undefined ? <CuratedSections host={host} number={number} /> : null}
        <VersionTimeline key={refreshKey} host={host} />
      </div>
    );
  }

  return (
    <>
      <PendingUpdateBanner update={update} />
      <RawFileFallback host={host} body={failed ? siteCopy.readyBody : siteCopy.preparingFile} />
    </>
  );
}

// Turn the API's refusal into one plain sentence. The cooldown reply is the only
// one that carries a Retry-After, read here in seconds and shown as whole
// minutes. Everything past the two named reasons falls to a safe generic line.
function checkNoticeText(reason: string, retryAfter: string | null): string {
  if (reason === "check_cooldown") {
    const seconds = Number(retryAfter);
    const minutes = Number.isFinite(seconds) && seconds > 0 ? Math.ceil(seconds / 60) : 1;
    return checkCooldownText(minutes);
  }
  if (reason === "rate_limited") return checkNowCopy.rateLimited;
  return checkNowCopy.generic;
}

type TerminalState = "succeeded" | "degraded" | "failed";

// Watches one recheck to its end with a fresh poller and shows a quiet live line
// while it runs. The file above it stays put the whole time, so this only reports
// motion. onDone fires once, when the run parks on a terminal state, and carries
// that state plus any failure reason so the caller can tell a finish from a
// recheck that could not complete.
function CheckWatch({
  host,
  onDone,
}: {
  host: string;
  onDone: (state: TerminalState, reason: string | null) => void;
}) {
  const progress = useSiteProgress(host);
  const terminal: TerminalState | null =
    progress.state === "succeeded" || progress.state === "degraded" || progress.state === "failed"
      ? progress.state
      : null;
  const fired = useRef(false);

  useEffect(() => {
    if (terminal && !fired.current) {
      fired.current = true;
      onDone(terminal, progress.outcome?.reason ?? null);
    }
  }, [terminal, onDone, progress.outcome]);

  return (
    <div
      role="status"
      aria-live="polite"
      className="flex items-center gap-2 text-sm text-neutral-600 dark:text-neutral-400"
    >
      <span aria-hidden="true" className="h-3 w-3 animate-pulse rounded-full bg-neutral-400" />
      {checkNowCopy.checking}
    </div>
  );
}

type CheckPhase = "idle" | "submitting" | "checking" | "done";

// The recheck control under a published file. A click asks the API for a fresh
// run, then watches it with the same poller the first run used, so the visitor
// sees the recheck happen without the file ever leaving the page. A throttled or
// refused request turns into one plain line and leaves the button ready to retry.
// The refreshed update state decides the confirmation: a recheck that opened a
// hold lets the pending banner speak instead of claiming the file is up to date.
function CheckNow({
  host,
  update,
  onChecked,
}: {
  host: string;
  update: SiteInfo["update"];
  onChecked: () => void;
}) {
  const [phase, setPhase] = useState<CheckPhase>("idle");
  const [notice, setNotice] = useState<string | null>(null);
  const [run, setRun] = useState(0);

  async function start() {
    if (phase === "submitting" || phase === "checking") return;
    setNotice(null);
    setPhase("submitting");
    try {
      const { data, error, response } = await api.POST("/api/sites/{host}/check", {
        params: { path: { host } },
      });
      if (data) {
        // A 202 means the run is queued or already going, so watch it from a
        // fresh poller. The remount key restarts that poller for a second check.
        setRun((n) => n + 1);
        setPhase("checking");
        return;
      }
      // The error body is a union: the throttle replies carry a reason, the
      // validation shape does not, so narrow before reading it.
      const reason = error && "reason" in error ? error.reason : "";
      setNotice(checkNoticeText(reason, response.headers.get("retry-after")));
      setPhase("idle");
    } catch {
      // A transport failure rejects with no body, so fall back to the plain line.
      setNotice(checkNowCopy.generic);
      setPhase("idle");
    }
  }

  // The watched run reached a terminal state. A succeeded or degraded run
  // republished or held the file, so it is the latest version. Pull in the
  // newest file and history, then show a short confirmation. A failed recheck
  // could not finish, so it says so plainly and leaves the last good file in
  // place with the button ready to try again. It never claims the file is up
  // to date.
  function settle(state: TerminalState, reason: string | null) {
    if (state === "failed") {
      setNotice(reason ? jobFailureText(reason) : checkNowCopy.recheckFailed);
      setPhase("idle");
      return;
    }
    onChecked();
    setPhase("done");
  }

  const busy = phase === "submitting" || phase === "checking";

  return (
    <div className="flex w-full max-w-xl flex-col gap-3">
      <button
        type="button"
        onClick={start}
        disabled={busy}
        className="self-start rounded-lg bg-neutral-900 px-5 py-2.5 text-sm font-medium text-white transition-colors hover:bg-neutral-700 focus:outline-none focus:ring-2 focus:ring-neutral-400 disabled:cursor-not-allowed disabled:opacity-60 dark:bg-white dark:text-neutral-900 dark:hover:bg-neutral-200"
      >
        {checkNowCopy.button}
      </button>
      {phase === "checking" ? <CheckWatch key={run} host={host} onDone={settle} /> : null}
      {phase === "done" && update.state !== "pending" ? (
        <p role="status" aria-live="polite" className="text-sm text-neutral-600 dark:text-neutral-400">
          {checkNowCopy.upToDate}
        </p>
      ) : null}
      {notice ? (
        <p role="status" aria-live="polite" className="text-sm text-neutral-600 dark:text-neutral-400">
          {notice}
        </p>
      ) : null}
    </div>
  );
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

type View = "ready" | "succeeded" | "failed" | "active";

// Before the first poll lands the hook reports a null state, so fall back to
// what the server already knew. A terminal run with a published file goes
// straight to the file, a terminal failure to the failure card, and a terminal
// success whose file has not loaded yet to a link that opens it.
function viewFor(progress: SiteProgress, initialSite: SiteInfo | null): View {
  if (progress.versionReady) return "ready";
  if (progress.state === null) {
    return initialSite?.generation_state === "failed" ? "failed" : "active";
  }
  if (progress.state === "failed") return "failed";
  if (progress.state === "succeeded" || progress.state === "degraded") return "succeeded";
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
    // The live path has no server data at mount, so fetch it.
    return <ReadyFileView host={host} initialSite={null} initialFileText={null} />;
  }

  if (view === "succeeded") {
    // The run finished but the file has not loaded into this view yet. Point at
    // the site page, which serves the freshly published file on its own.
    return (
      <div className="flex w-full flex-wrap items-center gap-5">
        <Link
          href={`/site/${encodeURIComponent(host)}`}
          className={`${btnPrimary} focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent`}
        >
          {succeeded}
        </Link>
        <span className="text-[13px] text-faint">{progressLog.publishedCaption}</span>
      </div>
    );
  }

  if (view === "failed") {
    const reason = progress.outcome?.reason ?? initialSite?.last_check?.reason ?? null;
    const degradedReason = progress.outcome?.degraded_reason ?? null;
    // Headline reasons carry their own retry wording. Everything else keeps the
    // plain label and the transient hint. The robots card reuses the policy hint,
    // so a policy denial still reads softer without a special case here.
    const card = reason ? failureCard[reason] : undefined;
    const retryLabel = card?.retryLabel ?? siteCopy.retryLabel;
    const retryHint = card?.retryHint ?? siteCopy.retryHint;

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
      <div className="flex w-full flex-col gap-5">
        <OutcomeNotice failureReason={reason} degradedReason={degradedReason} />
        <div className="flex flex-wrap items-center gap-4">
          <button
            type="button"
            onClick={retry}
            disabled={retrying}
            className={`${btnPrimary} focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:cursor-not-allowed disabled:opacity-60`}
          >
            {retryLabel}
          </button>
          <span className="text-[12px] text-faint">{retryHint}</span>
        </div>
        {retryError ? (
          <p role="alert" className="text-[13px] text-error">
            {retryError}
          </p>
        ) : null}
      </div>
    );
  }

  return (
    <div className="flex w-full flex-col gap-4">
      <ProgressStepper
        state={progress.state}
        phase={progress.phase}
        counters={progress.counters}
      />
      <p className="text-[12px] text-faint">{progressLog.runningNote}</p>
      {progress.reconnecting ? (
        <p className="text-[12px] text-faint">{siteCopy.reconnectingHint}</p>
      ) : null}
    </div>
  );
}
