"use client";

import { useEffect, useState } from "react";

import { api } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { curatedCopy } from "@/lib/copy";

type VersionDetail = components["schemas"]["VersionDetail"];

type State =
  | { status: "loading" }
  | { status: "error" }
  | { status: "loaded"; detail: VersionDetail };

// The curated page list for one version: the file's own name and summary, then
// its sections exactly as the generator grouped them. An optional entry is only
// marked in place, never lifted into a section of its own.
export function CuratedSections({ host, number }: { host: string; number: number }) {
  const [state, setState] = useState<State>({ status: "loading" });
  const [reload, setReload] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setState({ status: "loading" });
    async function load() {
      try {
        const { data, error } = await api.GET("/api/sites/{host}/versions/{number}", {
          params: { path: { host, number } },
        });
        if (cancelled) return;
        // openapi-fetch resolves an HTTP error with a body instead of throwing,
        // so a missing body or an error field is a failure just like a throw.
        if (data && !error) {
          setState({ status: "loaded", detail: data });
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
  }, [host, number, reload]);

  if (state.status === "loading") {
    return <CuratedSkeleton />;
  }

  if (state.status === "error") {
    return (
      <div className="flex w-full max-w-xl flex-col gap-3">
        <p className="text-sm text-neutral-600 dark:text-neutral-400">{curatedCopy.error}</p>
        <button
          type="button"
          onClick={() => setReload((n) => n + 1)}
          className="self-start rounded-lg border border-neutral-300 px-4 py-2 text-sm font-medium text-neutral-800 transition-colors hover:bg-neutral-100 focus:outline-none focus:ring-2 focus:ring-neutral-400 dark:border-neutral-700 dark:text-neutral-200 dark:hover:bg-neutral-800"
        >
          {curatedCopy.retry}
        </button>
      </div>
    );
  }

  const { detail } = state;
  const hasEntries = detail.sections.some((section) => section.entries.length > 0);

  return (
    <section className="flex w-full max-w-xl flex-col gap-4">
      <header className="flex flex-col gap-1">
        <h2 className="text-xl font-semibold break-words">{detail.site_name}</h2>
        {detail.summary ? (
          <p className="text-sm text-neutral-600 dark:text-neutral-400">{detail.summary}</p>
        ) : null}
      </header>

      {!hasEntries ? (
        <p className="text-sm text-neutral-500 dark:text-neutral-400">{curatedCopy.empty}</p>
      ) : (
        <div className="flex flex-col gap-6">
          {detail.sections.map((section, sectionIndex) => (
            <div key={`${section.name}-${sectionIndex}`} className="flex flex-col gap-2">
              <h3 className="text-sm font-medium uppercase tracking-wide text-neutral-500 dark:text-neutral-400">
                {section.name}
              </h3>
              <ul aria-label={section.name} className="flex flex-col gap-2">
                {section.entries.map((entry, entryIndex) => (
                  <li key={`${entry.url}-${entryIndex}`} className="text-sm leading-relaxed">
                    <a
                      href={entry.url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="font-medium underline underline-offset-4 hover:no-underline"
                    >
                      {entry.name}
                    </a>
                    {entry.optional ? (
                      <span className="ml-2 rounded bg-neutral-100 px-1.5 py-0.5 text-xs font-medium text-neutral-500 dark:bg-neutral-800 dark:text-neutral-400">
                        {curatedCopy.optional}
                      </span>
                    ) : null}
                    {entry.note ? (
                      <span className="text-neutral-600 dark:text-neutral-400"> {entry.note}</span>
                    ) : null}
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

// A calm placeholder while the version detail loads, so the layout does not jump
// when the real list arrives.
function CuratedSkeleton() {
  return (
    <div className="flex w-full max-w-xl flex-col gap-3" aria-hidden="true">
      <div className="h-6 w-40 animate-pulse rounded bg-neutral-200 dark:bg-neutral-800" />
      <div className="h-4 w-full animate-pulse rounded bg-neutral-200 dark:bg-neutral-800" />
      <div className="h-4 w-3/4 animate-pulse rounded bg-neutral-200 dark:bg-neutral-800" />
    </div>
  );
}
