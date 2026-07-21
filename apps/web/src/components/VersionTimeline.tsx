"use client";

import Link from "next/link";
import { useEffect, useState } from "react";

import { api, type VersionTimelineItem } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import {
  changeSummaryLine,
  degradedText,
  generatedAtText,
  timelineCopy,
  triggerText,
} from "@/lib/copy";
import { btnSecondary, Command } from "@/lib/ui";

type ChangeSummaryValue = components["schemas"]["ChangeSummary"];

type State =
  | { status: "loading" }
  | { status: "error" }
  | { status: "loaded"; versions: VersionTimelineItem[] };

// Every version this site has published, newest first. The current version reads
// as plain text, and each older one links into its own read only view. On a
// version page activeNumber names the version being viewed, which pins that row
// and turns the current row into a link back to the site page.
export function VersionTimeline({
  host,
  activeNumber,
}: {
  host: string;
  activeNumber?: number;
}) {
  const [retryGeneration, setRetryGeneration] = useState(0);
  return (
    <VersionTimelineRequest
      key={JSON.stringify([host, retryGeneration])}
      host={host}
      activeNumber={activeNumber}
      onRetry={() => setRetryGeneration((value) => value + 1)}
    />
  );
}

function VersionTimelineRequest({
  host,
  activeNumber,
  onRetry,
}: {
  host: string;
  activeNumber?: number;
  onRetry: () => void;
}) {
  const [state, setState] = useState<State>({ status: "loading" });

  useEffect(() => {
    let cancelled = false;
    async function load() {
      try {
        const { data, error } = await api.GET("/api/sites/{host}/versions", {
          params: { path: { host } },
        });
        if (cancelled) return;
        // openapi-fetch resolves an HTTP error with a body instead of throwing,
        // so a missing body or an error field is a failure just like a throw.
        if (data && !error) {
          setState({ status: "loaded", versions: data.versions });
        } else {
          setState({ status: "error" });
        }
      } catch {
        if (!cancelled) setState({ status: "error" });
      }
    }
    load();
    return () => {
      cancelled = true;
    };
  }, [host]);

  if (state.status === "loading") {
    return <TimelineSkeleton />;
  }

  if (state.status === "error") {
    return (
      <div className="flex w-full flex-col gap-3">
        <p className="text-[13px] text-mute">{timelineCopy.error}</p>
        <button
          type="button"
          onClick={onRetry}
          className={`${btnSecondary} self-start`}
        >
          {timelineCopy.retry}
        </button>
      </div>
    );
  }

  return (
    <section className="flex w-full flex-col gap-4">
      <Command>{timelineCopy.gitLog}</Command>
      <ol className="overflow-hidden rounded-md border border-border">
        {state.versions.map((item) => (
          <TimelineRow key={item.number} host={host} item={item} activeNumber={activeNumber} />
        ))}
      </ol>
    </section>
  );
}

function RowMeta({ item }: { item: VersionTimelineItem }) {
  return (
    <span className="min-w-0 flex-1 text-[13px] text-mute">
      {triggerText(item.trigger)}
      <span className="text-faint"> · {generatedAtText(item.created_at)}</span>
      {item.degraded_reason ? (
        <span className="ml-2 text-[11px] text-warn" title={degradedText(item.degraded_reason)}>
          {timelineCopy.degraded}
        </span>
      ) : null}
    </span>
  );
}

function TimelineRow({
  host,
  item,
  activeNumber,
}: {
  host: string;
  item: VersionTimelineItem;
  activeNumber?: number;
}) {
  const summary = changeSummaryLine(item.change_summary as ChangeSummaryValue | null);
  const label = `v${item.number}`;
  const summaryLine = <span className="text-[12px] text-mute">{summary}</span>;
  const isActive = activeNumber !== undefined && item.number === activeNumber;

  // The version being viewed sits here, so its row is static and pinned with a
  // green left bar. The bottom hairline drops on the last row, but the bar stays.
  if (isActive) {
    return (
      <li className="flex flex-wrap items-baseline gap-4 border-b border-l-2 border-border border-l-accent bg-raised px-6 py-[18px] last:border-b-0">
        <div className="flex min-w-0 flex-1 items-baseline gap-4">
          <span className="text-[13px] font-bold text-accent">{label}</span>
          <RowMeta item={item} />
        </div>
        <div className="flex items-baseline gap-4">
          {summaryLine}
          <span className="text-[11px] font-bold text-accent">{timelineCopy.viewing}</span>
        </div>
      </li>
    );
  }

  // The current version. On the site page the visitor is already there, so the row
  // is static. On a version page (activeNumber set) it links back to the site page
  // so they can hop to current without stepping back first.
  if (item.is_current) {
    if (activeNumber === undefined) {
      return (
        <li className="flex flex-wrap items-baseline gap-4 border-b border-border bg-raised px-6 py-[18px] last:border-0">
          <div className="flex min-w-0 flex-1 items-baseline gap-4">
            <span className="text-[13px] font-bold text-accent">{label}</span>
            <RowMeta item={item} />
          </div>
          <div className="flex items-baseline gap-4">
            {summaryLine}
            <span className="text-[11px] font-bold text-accent">{timelineCopy.current}</span>
          </div>
        </li>
      );
    }
    return (
      <li className="border-b border-border last:border-0">
        <Link
          href={`/site/${encodeURIComponent(host)}`}
          className="flex w-full flex-wrap items-baseline gap-4 bg-raised px-6 py-[18px] text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        >
          <div className="flex min-w-0 flex-1 items-baseline gap-4">
            <span className="text-[13px] font-bold text-accent">{label}</span>
            <RowMeta item={item} />
          </div>
          <div className="flex items-baseline gap-4">
            {summaryLine}
            <span className="text-[11px] font-bold text-accent">{timelineCopy.current}</span>
          </div>
        </Link>
      </li>
    );
  }

  return (
    <li className="border-b border-border last:border-0">
      <Link
        href={`/site/${encodeURIComponent(host)}/versions/${item.number}`}
        className="flex w-full flex-wrap items-baseline gap-4 px-6 py-[18px] text-left hover:bg-raised focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
      >
        <div className="flex min-w-0 flex-1 items-baseline gap-4">
          <span className="text-[13px] font-bold text-dim">{label}</span>
          <RowMeta item={item} />
        </div>
        <div className="flex items-baseline gap-4">
          {summaryLine}
          <span className="text-[12px] text-faint">{timelineCopy.view}</span>
        </div>
      </Link>
    </li>
  );
}

// A short placeholder while the timeline loads.
function TimelineSkeleton() {
  return (
    <div className="flex w-full flex-col gap-3" aria-hidden="true">
      <div className="h-6 w-40 animate-pulse rounded bg-raised" />
      <div className="h-16 w-full animate-pulse rounded-md bg-raised" />
      <div className="h-16 w-full animate-pulse rounded-md bg-raised" />
    </div>
  );
}
