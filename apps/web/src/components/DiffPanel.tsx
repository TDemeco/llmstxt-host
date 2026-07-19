"use client";

import { useEffect, useState } from "react";

import { api } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { diffCopy } from "@/lib/copy";

type VersionDiff = components["schemas"]["VersionDiff"];

type State =
  | { status: "loading" }
  | { status: "error" }
  | { status: "loaded"; diff: VersionDiff };

// Color one line of the unified diff by its first character. The file headers
// (--- version N, +++ version M) and the @@ hunk marker start with - or + too,
// so they are matched first and stay plain. Those headers always put a space
// after the three markers, and requiring that space is what keeps a removed
// markdown rule (which reaches the diff as ----) or a removed list item red
// instead of neutral. The +/- prefix stays on screen, so meaning never rests on
// color alone.
function lineClass(line: string): string {
  if (line.startsWith("--- ") || line.startsWith("+++ ") || line.startsWith("@@")) {
    return "text-neutral-500 dark:text-neutral-400";
  }
  if (line.startsWith("+")) return "text-green-700 dark:text-green-400";
  if (line.startsWith("-")) return "text-red-700 dark:text-red-400";
  return "";
}

// The text diff between this version and the one before it, collapsed by default.
// A first version has no predecessor, and a byte identical republish has one but
// an empty diff, so both read as a plain sentence rather than an empty box.
export function DiffPanel({ host, number }: { host: string; number: number }) {
  const [state, setState] = useState<State>({ status: "loading" });
  const [reload, setReload] = useState(0);
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setState({ status: "loading" });
    async function load() {
      try {
        const { data, error } = await api.GET("/api/sites/{host}/versions/{number}/diff", {
          params: { path: { host, number } },
        });
        if (cancelled) return;
        // openapi-fetch resolves an HTTP error with a body instead of throwing,
        // so a missing body or an error field is a failure just like a throw.
        if (data && !error) {
          setState({ status: "loaded", diff: data });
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
    return <DiffSkeleton />;
  }

  if (state.status === "error") {
    return (
      <div className="flex w-full max-w-xl flex-col gap-3">
        <p className="text-sm text-neutral-600 dark:text-neutral-400">{diffCopy.error}</p>
        <button
          type="button"
          onClick={() => setReload((n) => n + 1)}
          className="self-start rounded-lg border border-neutral-300 px-4 py-2 text-sm font-medium text-neutral-800 transition-colors hover:bg-neutral-100 focus:outline-none focus:ring-2 focus:ring-neutral-400 dark:border-neutral-700 dark:text-neutral-200 dark:hover:bg-neutral-800"
        >
          {diffCopy.retry}
        </button>
      </div>
    );
  }

  const { diff } = state;

  return (
    <section className="flex w-full max-w-xl flex-col gap-3">
      <h2 className="text-xl font-semibold">{diffCopy.heading}</h2>
      {diff.previous_number === null ? (
        <p className="text-sm text-neutral-600 dark:text-neutral-400">{diffCopy.firstVersion}</p>
      ) : diff.diff === "" ? (
        <p className="text-sm text-neutral-600 dark:text-neutral-400">{diffCopy.noChanges}</p>
      ) : (
        <div className="flex flex-col gap-3">
          <button
            type="button"
            onClick={() => setExpanded((open) => !open)}
            aria-expanded={expanded}
            className="self-start rounded-lg border border-neutral-300 px-4 py-2 text-sm font-medium text-neutral-800 transition-colors hover:bg-neutral-100 focus:outline-none focus:ring-2 focus:ring-neutral-400 dark:border-neutral-700 dark:text-neutral-200 dark:hover:bg-neutral-800"
          >
            {expanded ? diffCopy.hide : diffCopy.show}
          </button>
          {expanded ? (
            <pre className="max-h-[28rem] overflow-auto rounded-lg border border-neutral-200 bg-neutral-50 p-4 font-mono text-sm leading-relaxed dark:border-neutral-800 dark:bg-neutral-900">
              {diff.diff.split("\n").map((line, index) => (
                <span key={`${index}:${line}`} className={`block ${lineClass(line)}`}>
                  {line === "" ? " " : line}
                </span>
              ))}
            </pre>
          ) : null}
        </div>
      )}
    </section>
  );
}

// A short placeholder while the diff loads.
function DiffSkeleton() {
  return (
    <div className="flex w-full max-w-xl flex-col gap-3" aria-hidden="true">
      <div className="h-6 w-40 animate-pulse rounded bg-neutral-200 dark:bg-neutral-800" />
      <div className="h-9 w-32 animate-pulse rounded-lg bg-neutral-200 dark:bg-neutral-800" />
    </div>
  );
}
