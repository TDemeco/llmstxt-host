import Link from "next/link";
import { redirect } from "next/navigation";

import { ChangeSummary } from "@/components/ChangeSummary";
import { CuratedSections } from "@/components/CuratedSections";
import { DiffPanel } from "@/components/DiffPanel";
import { SubmitForm } from "@/components/SubmitForm";
import { VersionTimeline } from "@/components/VersionTimeline";
import type { VersionDetailResponse } from "@/lib/api/client";
import { serverApi } from "@/lib/api/server";
import { degradedText, filePanelCopy, historicalCopy, siteCopy } from "@/lib/copy";
import { LlmsTxt } from "@/lib/renderLlmsTxt";
import { bracketHost } from "@/lib/submit";
import { Command, Notice } from "@/lib/ui";

type VersionPageProps = {
  params: Promise<{ domain: string; number: string }>;
};

export default async function VersionPage({ params }: VersionPageProps) {
  const { domain: host, number: numberParam } = await params;

  // Parse the version number ourselves. A segment that is not a positive integer
  // can never name a real version, so answer it as a missing version without
  // spending a fetch on it.
  const number = Number(numberParam);
  const validNumber = /^\d+$/.test(numberParam) && Number.isSafeInteger(number) && number > 0;
  if (!validNumber) {
    return <UnknownVersion host={host} label={numberParam} />;
  }

  const { data: site, response: siteResponse } = await serverApi.GET("/api/sites/{host}", {
    params: { path: { host } },
  });
  if (!site) {
    if (siteResponse.status !== 404) {
      throw new Error(`Failed to load site ${host}: ${siteResponse.status}`);
    }
    // An untracked host is a normal path, not an error. Offer the same prefilled
    // funnel the site page uses so one click starts a run.
    return <NotFoundFunnel host={host} />;
  }

  const { data: detail, response: detailResponse } = await serverApi.GET(
    "/api/sites/{host}/versions/{number}",
    { params: { path: { host, number } } },
  );
  if (!detail) {
    if (detailResponse.status !== 404) {
      throw new Error(`Failed to load version ${number} for ${host}: ${detailResponse.status}`);
    }
    return <UnknownVersion host={host} label={String(number)} />;
  }

  // The current file lives on the site page with its live metadata. Never dress
  // it up as historical here.
  if (detail.is_current) {
    redirect(`/site/${encodeURIComponent(host)}`);
  }

  const { data: fileText, response: fileResponse } = await serverApi.GET(
    "/api/sites/{host}/versions/{number}/llms.txt",
    { params: { path: { host, number } }, parseAs: "text" },
  );
  if (typeof fileText !== "string") {
    throw new Error(`Failed to load version ${number} file for ${host}: ${fileResponse.status}`);
  }

  const siteHref = `/site/${encodeURIComponent(host)}`;

  return (
    <div className="mx-auto flex max-w-[860px] flex-col gap-8 px-[clamp(20px,5vw,40px)] pt-[clamp(44px,8vw,72px)] pb-20">
      <div
        role="status"
        className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-border-soft bg-raised px-4 py-3 text-[13px]"
      >
        <span className="text-mute">
          <span aria-hidden="true" className="mr-2 text-warn">
            ◷
          </span>
          {historicalCopy.banner(number, detail.created_at)}
        </span>
        <Link href={siteHref} className="text-accent hover:text-accent-hover">
          {historicalCopy.backToCurrent}
        </Link>
      </div>

      <HistoricalFile host={host} number={number} detail={detail} fileText={fileText} />

      <ChangeSummary summary={detail.change_summary} />

      <CuratedSections host={host} number={number} />

      <DiffPanel host={host} number={number} />

      <VersionTimeline host={host} activeNumber={number} />
    </div>
  );
}

// The historical file block. Its metadata comes from the version itself, never
// from the site's current version, so a past file is never stamped with the
// current one's date or degraded note. The raw link points at that version's own
// api route so it always serves these exact bytes.
function HistoricalFile({
  host,
  number,
  detail,
  fileText,
}: {
  host: string;
  number: number;
  detail: VersionDetailResponse;
  fileText: string;
}) {
  const degraded = detail.degraded_reason ? degradedText(detail.degraded_reason) : null;
  const rawHref = `/api/sites/${encodeURIComponent(host)}/versions/${number}/llms.txt`;

  return (
    <div className="flex w-full flex-col gap-4">
      <header className="flex flex-col gap-2">
        <h1 className="text-[clamp(22px,5vw,30px)] font-bold break-words text-hi">
          {host}
          <span aria-hidden="true" className="font-normal text-faint">
            /llms.txt
          </span>
          <span aria-hidden="true" className="font-normal text-faint">
            {" "}
            @ v{number}
          </span>
        </h1>
        <p className="text-[12px] text-faint">{historicalCopy.meta}</p>
      </header>

      {degraded ? (
        <Notice tone="warn" role="status" aria-live="polite">
          {degraded}
        </Notice>
      ) : null}

      <div className="flex flex-col gap-3">
        <Command>{historicalCopy.fileCaption(number)}</Command>
        <LlmsTxt text={fileText} />
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <a
          href={rawHref}
          className="text-[13px] text-dim underline underline-offset-4 hover:text-accent hover:no-underline"
        >
          {filePanelCopy.rawLinkLabel}
        </a>
      </div>

      <div className="mt-8 flex flex-col gap-1 text-[12px] leading-[1.8] text-faint">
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

// Shown when a version number has no version behind it, and for a segment that is
// not a positive integer. Links back to the current version, where the timeline
// lists the versions that do exist.
function UnknownVersion({ host, label }: { host: string; label: string }) {
  return (
    <div className="mx-auto max-w-[860px] px-[clamp(20px,5vw,40px)] pt-[clamp(44px,8vw,72px)] pb-20">
      <Command className="mb-5">{siteCopy.prompt}</Command>
      <h1 className="mb-5 text-[clamp(22px,5vw,30px)] font-bold leading-[1.15] tracking-[-0.02em] text-hi">
        {historicalCopy.versionNotFound(label)}
      </h1>
      <Link
        href={`/site/${encodeURIComponent(host)}`}
        className="text-[13px] text-accent hover:text-accent-hover"
      >
        {historicalCopy.backToCurrent}
      </Link>
    </div>
  );
}

// The same funnel the site page uses for a host we do not track yet: the submit
// form, prefilled with what they typed so one click starts a run.
function NotFoundFunnel({ host }: { host: string }) {
  return (
    <div className="mx-auto max-w-[860px] px-[clamp(20px,5vw,40px)] pt-[clamp(44px,8vw,72px)] pb-20">
      <Command className="mb-5">{siteCopy.prompt}</Command>
      <h1 className="mb-5 text-[clamp(22px,5vw,30px)] font-bold leading-[1.15] tracking-[-0.02em] text-hi">
        {siteCopy.notFoundHeading}
      </h1>
      <p className="mb-8 max-w-[620px] text-[15px] leading-[1.7] text-mute">
        {siteCopy.notFoundBody}
      </p>
      <SubmitForm initialUrl={bracketHost(host)} />
    </div>
  );
}
