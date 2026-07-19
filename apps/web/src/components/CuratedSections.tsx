"use client";

import { useEffect, useState } from "react";

import { api } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { curatedCopy } from "@/lib/copy";
import { btnSecondary, Command } from "@/lib/ui";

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
      <div className="flex w-full flex-col gap-3">
        <p className="text-[13px] text-mute">{curatedCopy.error}</p>
        <button
          type="button"
          onClick={() => setReload((n) => n + 1)}
          className={`${btnSecondary} self-start`}
        >
          {curatedCopy.retry}
        </button>
      </div>
    );
  }

  const { detail } = state;
  const hasEntries = detail.sections.some((section) => section.entries.length > 0);

  return (
    <section className="flex w-full flex-col gap-4">
      <header className="flex flex-col gap-1">
        <h2 className="text-[18px] font-bold break-words text-hi">{detail.site_name}</h2>
        {detail.summary ? <p className="text-[14px] leading-relaxed text-mute">{detail.summary}</p> : null}
      </header>

      <Command>{curatedCopy.tree}</Command>

      {!hasEntries ? (
        <p className="text-[13px] text-mute">{curatedCopy.empty}</p>
      ) : (
        <div className="grid [grid-template-columns:repeat(auto-fit,minmax(260px,1fr))] gap-px overflow-hidden rounded-md border border-border bg-border">
          {detail.sections.map((section, sectionIndex) => (
            <div key={`${section.name}-${sectionIndex}`} className="bg-bg px-[30px] py-[26px]">
              <div className="mb-3.5 flex items-baseline gap-1.5">
                <h3 className="text-[12px] uppercase tracking-[0.06em] text-accent">{section.name}</h3>
                <span aria-hidden="true" className="text-[12px] text-accent">
                  · {section.entries.length}
                </span>
              </div>
              <ul aria-label={section.name} className="flex flex-col gap-2.5 text-[13px] leading-relaxed">
                {section.entries.map((entry, entryIndex) => (
                  <li key={`${entry.url}-${entryIndex}`}>
                    <a
                      href={entry.url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-fg hover:text-accent"
                    >
                      {entry.name}
                    </a>
                    {entry.note ? (
                      <>
                        <span aria-hidden="true" className="text-faint"> · </span>
                        <span className="text-faint">{entry.note}</span>
                      </>
                    ) : null}
                    {entry.optional ? (
                      <span className="ml-2 rounded-[3px] border border-border-soft px-1.5 py-px text-[10px] text-dim">
                        {curatedCopy.optional}
                      </span>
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
    <div className="flex w-full flex-col gap-3" aria-hidden="true">
      <div className="h-6 w-40 animate-pulse rounded bg-raised" />
      <div className="h-4 w-full animate-pulse rounded bg-raised" />
      <div className="h-4 w-3/4 animate-pulse rounded bg-raised" />
    </div>
  );
}
