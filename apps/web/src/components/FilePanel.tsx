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
import { LlmsTxt } from "@/lib/renderLlmsTxt";
import { btnPrimary, btnSecondary, Command, Notice, Pill } from "@/lib/ui";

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

  // Let the confirmation fade on its own so a stale "copied" never lingers, and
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
  // The "enhanced" badge only shows for a fully enhanced file. Partial and none
  // already speak through the amber warning above, so a badge there would fight it.
  const fullyEnhanced = enhancement?.state === "full";

  return (
    <div className="flex w-full flex-col gap-4">
      <header className="flex flex-wrap items-baseline justify-between gap-3">
        <h1 className="text-[clamp(22px,5vw,30px)] font-bold break-words text-hi">
          {site.host}
          <span aria-hidden="true" className="font-normal text-faint">
            /llms.txt
          </span>
        </h1>
        <div className="flex items-center gap-2.5">
          {version ? (
            <Pill variant="current" className="font-bold">
              {filePanelCopy.currentPill(version.number)}
            </Pill>
          ) : null}
          {fullyEnhanced ? <Pill variant="muted">{filePanelCopy.enhancedPill}</Pill> : null}
        </div>
      </header>

      <p className="text-[12px] text-faint">
        <span>{filePanelCopy.machineGeneratedLabel}</span>
        {version ? (
          <>
            {" · "}
            <span>{generatedAtText(version.created_at)}</span>
          </>
        ) : null}
        {" · "}
        <span>{nextCheckText(site.next_check_at)}</span>
      </p>

      {warnings.length > 0 ? (
        <div role="status" aria-live="polite" className="flex flex-col gap-2">
          {warnings.map((note) => (
            <Notice key={note} tone="warn">
              {note}
            </Notice>
          ))}
        </div>
      ) : null}

      <div className="flex flex-col gap-3">
        <Command>{filePanelCopy.caption}</Command>
        <LlmsTxt text={fileText} />
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <button type="button" onClick={copy} className={btnPrimary}>
          {filePanelCopy.copyButton}
        </button>
        <a href={downloadHref(fileText)} download="llms.txt" className={btnSecondary}>
          {filePanelCopy.downloadButton}
        </a>
        <a
          href={rawFileHref(site.host)}
          className="text-[13px] text-dim underline underline-offset-4 hover:text-accent hover:no-underline"
        >
          {filePanelCopy.rawLink(site.host)}{" "}
          <span aria-hidden="true">↗</span>
        </a>
        {copied ? (
          <span role="status" aria-live="polite" className="text-[13px] text-accent">
            {filePanelCopy.copyConfirmation}
          </span>
        ) : null}
      </div>

      <div className="mt-8 flex flex-col gap-1 text-[12px] leading-[1.8] text-faint">
        <p>{filePanelCopy.formatChecked}</p>
        <p>
          <span>{filePanelCopy.provenance}</span>
          {" · "}
          <a
            href="/removal"
            className="text-dim underline underline-offset-[3px] hover:text-accent hover:no-underline"
          >
            {filePanelCopy.removalLinkLabel}
          </a>
        </p>
      </div>
    </div>
  );
}
