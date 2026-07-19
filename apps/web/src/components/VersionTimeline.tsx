"use client";

import Link from "next/link";
import { useEffect, useState } from "react";

import { api } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { degradedText, generatedAtText, timelineCopy } from "@/lib/copy";

type VersionTimelineItem = components["schemas"]["VersionTimelineItem"];

type State =
  | { status: "loading" }
  | { status: "error" }
  | { status: "loaded"; versions: VersionTimelineItem[] };

// Every version this site has published, newest first. The current version reads
// as plain text, and each older one links into its own read only view.
export function VersionTimeline({ host }: { host: string }) {
  const [state, setState] = useState<State>({ status: "loading" });
  const [reload, setReload] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setState({ status: "loading" });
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
  }, [host, reload]);

  if (state.status === "loading") {
    return <TimelineSkeleton />;
  }

  if (state.status === "error") {
    return (
      <div className="flex w-full max-w-xl flex-col gap-3">
        <p className="text-sm text-neutral-600 dark:text-neutral-400">{timelineCopy.error}</p>
        <button
          type="button"
          onClick={() => setReload((n) => n + 1)}
          className="self-start rounded-lg border border-neutral-300 px-4 py-2 text-sm font-medium text-neutral-800 transition-colors hover:bg-neutral-100 focus:outline-none focus:ring-2 focus:ring-neutral-400 dark:border-neutral-700 dark:text-neutral-200 dark:hover:bg-neutral-800"
        >
          {timelineCopy.retry}
        </button>
      </div>
    );
  }

  return (
    <section className="flex w-full max-w-xl flex-col gap-3">
      <h2 className="text-xl font-semibold">{timelineCopy.heading}</h2>
      <ol className="flex flex-col gap-3">
        {state.versions.map((item) => (
          <TimelineRow key={item.number} host={host} item={item} />
        ))}
      </ol>
    </section>
  );
}

function TimelineRow({ host, item }: { host: string; item: VersionTimelineItem }) {
  const title = `Version ${item.number}`;
  const change = timelineCopy.changeLine(item.change);

  return (
    <li className="flex flex-col gap-1 rounded-lg border border-neutral-200 px-4 py-3 dark:border-neutral-800">
      <div className="flex flex-wrap items-center gap-2">
        {item.is_current ? (
          <>
            <span className="font-medium">{title}</span>
            <span className="rounded bg-green-100 px-1.5 py-0.5 text-xs font-medium text-green-800 dark:bg-green-900 dark:text-green-200">
              {timelineCopy.current}
            </span>
          </>
        ) : (
          <Link
            href={`/site/${encodeURIComponent(host)}/versions/${item.number}`}
            className="font-medium underline underline-offset-4 hover:no-underline"
          >
            {title}
          </Link>
        )}
        <span className="text-xs capitalize text-neutral-500 dark:text-neutral-400">
          {item.trigger}
        </span>
      </div>
      <p className="text-sm text-neutral-600 dark:text-neutral-400">
        {generatedAtText(item.created_at)}
      </p>
      {item.degraded_reason ? (
        <p
          className="text-xs text-amber-700 dark:text-amber-400"
          title={degradedText(item.degraded_reason)}
        >
          {timelineCopy.degraded}
        </p>
      ) : null}
      {change ? <p className="text-sm text-neutral-600 dark:text-neutral-400">{change}</p> : null}
    </li>
  );
}

// A short placeholder while the timeline loads.
function TimelineSkeleton() {
  return (
    <div className="flex w-full max-w-xl flex-col gap-3" aria-hidden="true">
      <div className="h-6 w-40 animate-pulse rounded bg-neutral-200 dark:bg-neutral-800" />
      <div className="h-16 w-full animate-pulse rounded-lg bg-neutral-200 dark:bg-neutral-800" />
      <div className="h-16 w-full animate-pulse rounded-lg bg-neutral-200 dark:bg-neutral-800" />
    </div>
  );
}
