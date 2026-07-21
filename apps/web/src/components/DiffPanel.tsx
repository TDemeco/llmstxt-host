"use client";

import { useEffect, useState } from "react";

import { api } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { diffCopy } from "@/lib/copy";
import { btnSecondary, CodeBlock, Command } from "@/lib/ui";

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
    return "text-faint";
  }
  if (line.startsWith("+")) return "text-accent";
  if (line.startsWith("-")) return "text-error";
  return "text-file";
}

// The text diff between this version and the one before it, collapsed by default.
// A first version has no predecessor, and a byte identical republish has one but
// an empty diff, so both read as a plain sentence rather than an empty box.
export function DiffPanel({ host, number }: { host: string; number: number }) {
  const [retryGeneration, setRetryGeneration] = useState(0);
  return (
    <DiffPanelRequest
      key={JSON.stringify([host, number, retryGeneration])}
      host={host}
      number={number}
      onRetry={() => setRetryGeneration((value) => value + 1)}
    />
  );
}

function DiffPanelRequest({
  host,
  number,
  onRetry,
}: {
  host: string;
  number: number;
  onRetry: () => void;
}) {
  const [state, setState] = useState<State>({ status: "loading" });
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    let cancelled = false;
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
  }, [host, number]);

  if (state.status === "loading") {
    return <DiffSkeleton />;
  }

  if (state.status === "error") {
    return (
      <div className="flex w-full flex-col gap-3">
        <p className="text-[13px] text-mute">{diffCopy.error}</p>
        <button
          type="button"
          onClick={onRetry}
          className={`${btnSecondary} self-start`}
        >
          {diffCopy.retry}
        </button>
      </div>
    );
  }

  const { diff } = state;

  return (
    <section className="flex w-full flex-col gap-4">
      {diff.previous_number !== null ? (
        <Command>{diffCopy.caption(diff.previous_number, diff.number)}</Command>
      ) : null}
      {diff.previous_number === null ? (
        <p className="text-[13px] text-mute">{diffCopy.firstVersion}</p>
      ) : diff.diff === "" ? (
        <p className="text-[13px] text-mute">{diffCopy.noChanges}</p>
      ) : (
        <div className="flex flex-col gap-3">
          <button
            type="button"
            onClick={() => setExpanded((open) => !open)}
            aria-expanded={expanded}
            className={`${btnSecondary} self-start`}
          >
            {expanded ? diffCopy.hide : diffCopy.show}
          </button>
          {expanded ? (
            <CodeBlock className="max-h-[28rem]">
              {diff.diff.split("\n").map((line, index) => (
                <span key={`${index}:${line}`} className={`block ${lineClass(line)}`}>
                  {line === "" ? " " : line}
                </span>
              ))}
            </CodeBlock>
          ) : null}
        </div>
      )}
    </section>
  );
}

// A short placeholder while the diff loads.
function DiffSkeleton() {
  return (
    <div className="flex w-full flex-col gap-3" aria-hidden="true">
      <div className="h-6 w-40 animate-pulse rounded bg-raised" />
      <div className="h-9 w-32 animate-pulse rounded-md bg-raised" />
    </div>
  );
}
