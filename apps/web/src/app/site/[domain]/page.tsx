import Link from "next/link";

import { serverApi } from "@/lib/api/server";
import { siteCopy, trackedNoticeText } from "@/lib/copy";

import { ReadyPlaceholder, SiteLive } from "./SiteLive";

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
    // A 404 means we simply do not track this site yet, which is a normal path
    // that invites the visitor to submit it. Any other error is a real failure,
    // so let it reach the error boundary rather than tell them to resubmit.
    if (response.status !== 404) {
      throw new Error(`Failed to load site ${host}: ${response.status}`);
    }
    return (
      <main className="flex min-h-screen flex-col items-center justify-center px-6 py-16">
        <div className="flex w-full max-w-xl flex-col items-center gap-4 text-center">
          <h1 className="text-2xl font-semibold sm:text-3xl">{siteCopy.notFoundHeading}</h1>
          <p className="text-neutral-600 dark:text-neutral-400">{siteCopy.notFoundBody}</p>
          <Link href="/" className="text-sm font-medium underline underline-offset-4">
            {siteCopy.notFoundHomeLink}
          </Link>
        </div>
      </main>
    );
  }

  const tracked = sp.tracked !== undefined;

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
        {data.current_version ? (
          <ReadyPlaceholder host={host} />
        ) : (
          <SiteLive host={host} initialSite={data} />
        )}
      </div>
    </main>
  );
}
