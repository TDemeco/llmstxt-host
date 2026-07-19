import Link from "next/link";
import { redirect } from "next/navigation";

import { CuratedSections } from "@/components/CuratedSections";
import { DiffPanel } from "@/components/DiffPanel";
import { SubmitForm } from "@/components/SubmitForm";
import { serverApi } from "@/lib/api/server";
import {
  degradedText,
  filePanelCopy,
  generatedAtText,
  historicalCopy,
  siteCopy,
} from "@/lib/copy";
import type { components } from "@/lib/api/schema";
import { bracketHost } from "@/lib/submit";

type VersionDetail = components["schemas"]["VersionDetail"];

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
    <main className="flex min-h-screen flex-col items-center px-6 py-16">
      <div className="flex w-full max-w-xl flex-col gap-8">
        <div
          role="status"
          className="rounded-lg border border-neutral-200 bg-neutral-50 px-4 py-3 text-sm text-neutral-700 dark:border-neutral-800 dark:bg-neutral-900 dark:text-neutral-300"
        >
          {historicalCopy.banner(number, detail.created_at)}{" "}
          <Link
            href={siteHref}
            className="font-medium underline underline-offset-4 hover:no-underline"
          >
            {historicalCopy.backToCurrent}
          </Link>
        </div>

        <HistoricalFile host={host} number={number} detail={detail} fileText={fileText} />

        <CuratedSections host={host} number={number} />

        <DiffPanel host={host} number={number} />
      </div>
    </main>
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
  detail: VersionDetail;
  fileText: string;
}) {
  const degraded = detail.degraded_reason ? degradedText(detail.degraded_reason) : null;
  const rawHref = `/api/sites/${encodeURIComponent(host)}/versions/${number}/llms.txt`;

  return (
    <div className="flex w-full flex-col gap-4">
      <header className="flex flex-col gap-1">
        <h1 className="text-2xl font-semibold break-words">{host}</h1>
        <p className="text-xs font-medium uppercase tracking-wide text-neutral-500 dark:text-neutral-400">
          {filePanelCopy.machineGeneratedLabel}
        </p>
        <p className="text-sm text-neutral-600 dark:text-neutral-400">
          {generatedAtText(detail.created_at)}
        </p>
      </header>

      {degraded ? (
        <p
          role="status"
          className="rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-200"
        >
          {degraded}
        </p>
      ) : null}

      <pre className="max-h-[28rem] overflow-auto whitespace-pre-wrap break-words rounded-lg border border-neutral-200 bg-neutral-50 p-4 font-mono text-sm leading-relaxed text-neutral-800 dark:border-neutral-800 dark:bg-neutral-900 dark:text-neutral-200">
        {fileText}
      </pre>

      <div className="flex flex-wrap items-center gap-3">
        <a
          href={rawHref}
          className="text-sm font-medium underline underline-offset-4 hover:no-underline"
        >
          {filePanelCopy.rawLinkLabel}
        </a>
      </div>

      <div className="flex flex-col gap-1 text-xs text-neutral-500 dark:text-neutral-400">
        <p>
          {filePanelCopy.provenance}{" "}
          <a href="/removal" className="underline underline-offset-4 hover:no-underline">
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
    <main className="flex min-h-screen flex-col items-center justify-center px-6 py-16">
      <div className="flex w-full max-w-xl flex-col items-center gap-6 text-center">
        <h1 className="text-2xl font-semibold sm:text-3xl">
          {historicalCopy.versionNotFound(label)}
        </h1>
        <Link
          href={`/site/${encodeURIComponent(host)}`}
          className="font-medium underline underline-offset-4 hover:no-underline"
        >
          {historicalCopy.backToCurrent}
        </Link>
      </div>
    </main>
  );
}

// The same funnel the site page uses for a host we do not track yet: the submit
// form, prefilled with what they typed so one click starts a run.
function NotFoundFunnel({ host }: { host: string }) {
  return (
    <main className="flex min-h-screen flex-col items-center justify-center px-6 py-16">
      <div className="flex w-full max-w-xl flex-col items-center gap-6 text-center">
        <h1 className="text-2xl font-semibold sm:text-3xl">{siteCopy.notFoundHeading}</h1>
        <p className="text-neutral-600 dark:text-neutral-400">{siteCopy.notFoundBody}</p>
        <SubmitForm initialUrl={bracketHost(host)} />
      </div>
    </main>
  );
}
