"use client";

import { useEffect, useState } from "react";

import type { components } from "@/lib/api/schema";
import {
  degradedText,
  enhancementCopy,
  filePanelCopy,
  generatedAtText,
  nextCheckText,
} from "@/lib/copy";
import { readEnhancement } from "@/lib/enhancement";

type SiteInfo = components["schemas"]["SiteInfo"];

// The stable domain shaped address an owner can proxy, served straight off the
// site root rather than under /api.
function rawFileHref(host: string): string {
  return `/${encodeURIComponent(host)}/llms.txt`;
}

// The download uses a data URL so the browser saves the exact text on screen
// without a round trip. llms.txt files are small, so the encoded size is fine.
function downloadHref(fileText: string): string {
  return `data:text/plain;charset=utf-8,${encodeURIComponent(fileText)}`;
}

// The finished file: the header, any honest warnings about how it was built, the
// file itself in a scrollable block, and the ways to take it away (copy,
// download, or the raw address).
export function FilePanel({ site, fileText }: { site: SiteInfo; fileText: string }) {
  const [copied, setCopied] = useState(false);

  // Let the confirmation fade on its own so a stale "Copied" never lingers, and
  // drop the timer if the panel unmounts first.
  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), 2000);
    return () => clearTimeout(timer);
  }, [copied]);

  async function copy() {
    try {
      await navigator.clipboard.writeText(fileText);
      setCopied(true);
    } catch {
      // The clipboard can be denied by the browser. Clear any earlier
      // confirmation so it cannot sit over a failure, and leave the file on
      // screen to select by hand.
      setCopied(false);
    }
  }

  const version = site.current_version;
  const enhancement = readEnhancement(site);
  const enhancementNote = enhancement ? enhancementCopy[enhancement.state] : "";
  const degradedReason = version?.degraded_reason ?? null;
  // When an enhancement banner is showing, it already states the enhancement
  // outcome with an accurate count, so the llm_failed banner would only repeat
  // that fact with a wrong count. Drop it in that case. Every other degraded
  // reason carries something the enhancement copy does not, so it stays.
  const degradedNote =
    degradedReason && !(enhancementNote && degradedReason === "llm_failed")
      ? degradedText(degradedReason)
      : null;
  const warnings = [degradedNote, enhancementNote || null].filter(
    (note): note is string => Boolean(note),
  );

  return (
    <div className="flex w-full max-w-xl flex-col gap-4">
      <header className="flex flex-col gap-1">
        <h1 className="text-2xl font-semibold break-words">{site.host}</h1>
        <p className="text-xs font-medium uppercase tracking-wide text-neutral-500 dark:text-neutral-400">
          {filePanelCopy.machineGeneratedLabel}
        </p>
        {version ? (
          <p className="text-sm text-neutral-600 dark:text-neutral-400">
            {generatedAtText(version.created_at)}
          </p>
        ) : null}
      </header>

      {warnings.length > 0 ? (
        <div role="status" aria-live="polite" className="flex flex-col gap-2">
          {warnings.map((note) => (
            <p
              key={note}
              className="rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-200"
            >
              {note}
            </p>
          ))}
        </div>
      ) : null}

      <pre className="max-h-[28rem] overflow-auto whitespace-pre-wrap break-words rounded-lg border border-neutral-200 bg-neutral-50 p-4 font-mono text-sm leading-relaxed text-neutral-800 dark:border-neutral-800 dark:bg-neutral-900 dark:text-neutral-200">
        {fileText}
      </pre>

      <div className="flex flex-wrap items-center gap-3">
        <button
          type="button"
          onClick={copy}
          className="rounded-lg bg-neutral-900 px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-neutral-700 focus:outline-none focus:ring-2 focus:ring-neutral-400 dark:bg-white dark:text-neutral-900 dark:hover:bg-neutral-200"
        >
          {filePanelCopy.copyButton}
        </button>
        <a
          href={downloadHref(fileText)}
          download="llms.txt"
          className="rounded-lg border border-neutral-300 px-4 py-2 text-sm font-medium text-neutral-800 transition-colors hover:bg-neutral-100 focus:outline-none focus:ring-2 focus:ring-neutral-400 dark:border-neutral-700 dark:text-neutral-200 dark:hover:bg-neutral-800"
        >
          {filePanelCopy.downloadButton}
        </a>
        <a
          href={rawFileHref(site.host)}
          className="text-sm font-medium underline underline-offset-4 hover:no-underline"
        >
          {filePanelCopy.rawLinkLabel}
        </a>
        {copied ? (
          <span role="status" aria-live="polite" className="text-sm text-green-700 dark:text-green-400">
            {filePanelCopy.copyConfirmation}
          </span>
        ) : null}
      </div>

      <div className="flex flex-col gap-1 text-xs text-neutral-500 dark:text-neutral-400">
        <p>{filePanelCopy.formatChecked}</p>
        <p>
          {filePanelCopy.provenance}{" "}
          <a href="/removal" className="underline underline-offset-4 hover:no-underline">
            {filePanelCopy.removalLinkLabel}
          </a>
        </p>
        <p>{nextCheckText(site.next_check_at)}</p>
      </div>
    </div>
  );
}
