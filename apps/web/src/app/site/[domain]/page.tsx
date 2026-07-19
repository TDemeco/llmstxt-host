import { CuratedSections } from "@/components/CuratedSections";
import { FilePanel } from "@/components/FilePanel";
import { RawFileFallback } from "@/components/RawFileFallback";
import { SubmitForm } from "@/components/SubmitForm";
import { VersionTimeline } from "@/components/VersionTimeline";
import { serverApi } from "@/lib/api/server";
import { siteCopy, trackedNoticeText } from "@/lib/copy";
import { bracketHost } from "@/lib/submit";

import { SiteLive } from "./SiteLive";

type SitePageProps = {
  params: Promise<{ domain: string }>;
  searchParams: Promise<Record<string, string | string[] | undefined>>;
};

export default async function SitePage({ params, searchParams }: SitePageProps) {
  const { domain } = await params;
  const sp = await searchParams;
  const host = domain;

  const { data, response } = await serverApi.GET("/api/sites/{host}", {
    params: { path: { host } },
  });

  if (!data) {
    // A 404 means we simply do not track this site yet, which is a normal path.
    // Rather than a dead end, offer the submit form prefilled with what they
    // typed so one click starts the run. Any other error is a real failure, so
    // let it reach the error boundary instead of inviting a resubmit.
    if (response.status !== 404) {
      throw new Error(`Failed to load site ${host}: ${response.status}`);
    }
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

  const tracked = sp.tracked !== undefined;

  // A site with a published version renders the file, its curated page list, and
  // its history straight away. Read the bytes from the pinned route for that
  // version, not the mutable current one, so the panel, the curated list, and the metadata
  // all stay on the same version if a newer one publishes while this page renders.
  // The raw text is served as text/plain, so read it with parseAs "text" or
  // openapi-fetch would try to JSON.parse the Markdown and throw.
  let body = <SiteLive host={host} initialSite={data} />;
  if (data.current_version) {
    const number = data.current_version.number;
    const { data: fileText } = await serverApi.GET(
      "/api/sites/{host}/versions/{number}/llms.txt",
      {
        params: { path: { host, number } },
        parseAs: "text",
      },
    );
    const fileBlock =
      typeof fileText === "string" ? (
        <FilePanel site={data} fileText={fileText} />
      ) : (
        // The metadata says a file exists but the text fetch came back empty, so
        // show the same minimal ready view the client falls back on rather than
        // a panel with nothing to copy or download.
        <RawFileFallback host={host} body={siteCopy.readyBody} />
      );
    body = (
      <div className="flex w-full flex-col gap-8">
        {fileBlock}
        <CuratedSections host={host} number={number} />
        <VersionTimeline host={host} />
      </div>
    );
  }

  return (
    <main className="flex min-h-screen flex-col items-center px-6 py-16">
      <div className="flex w-full max-w-xl flex-col gap-6">
        {tracked ? (
          <div
            role="status"
            className="rounded-lg border border-neutral-200 bg-neutral-50 px-4 py-3 text-sm text-neutral-700 dark:border-neutral-800 dark:bg-neutral-900 dark:text-neutral-300"
          >
            {trackedNoticeText(data.next_check_at)}
          </div>
        ) : null}
        {body}
      </div>
    </main>
  );
}
