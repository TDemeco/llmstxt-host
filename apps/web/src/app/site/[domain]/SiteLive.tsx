"use client";

import { useState } from "react";

import { OutcomeNotice } from "@/components/OutcomeNotice";
import { ProgressStepper } from "@/components/ProgressStepper";
import { api } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { siteCopy, submitErrorText } from "@/lib/copy";
import { useSiteProgress, type SiteProgress } from "@/lib/useSiteProgress";

type SiteInfo = components["schemas"]["SiteInfo"];

// The stable address every finished file answers on. Shown as a minimal note
// for now, replaced later by the full file panel. Rendered by both the server
// component and the live view so a page that loads ready and a run that finishes
// mid view land on the same thing.
export function ReadyPlaceholder({ host }: { host: string }) {
  const href = `/api/sites/${encodeURIComponent(host)}/llms.txt`;
  return (
    <div className="flex w-full max-w-xl flex-col gap-3">
      <h1 className="text-2xl font-semibold">{siteCopy.readyHeading}</h1>
      <p className="text-neutral-600 dark:text-neutral-400">{siteCopy.readyBody}</p>
      <a
        href={href}
        className="text-sm font-medium underline underline-offset-4 hover:no-underline"
      >
        {siteCopy.readyLinkLabel}
      </a>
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
// site was first submitted with, so prefer it. Falling back to the bare host
// covers a remounted retry with no snapshot: an IPv6 host is stored without
// brackets, so wrap it back in the brackets a URL needs.
function retrySubmitUrl(initialSite: SiteInfo | null, host: string): string {
  if (initialSite?.root_url) return initialSite.root_url;
  return host.includes(":") ? `[${host}]` : host;
}

function LiveView({ host, initialSite, onRetried }: LiveViewProps) {
  const progress = useSiteProgress(host);
  const [retrying, setRetrying] = useState(false);
  const [retryError, setRetryError] = useState<string | null>(null);
  const view = viewFor(progress, initialSite);

  if (view === "ready") {
    return <ReadyPlaceholder host={host} />;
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
