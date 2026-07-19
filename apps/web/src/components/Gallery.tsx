import Link from "next/link";

import { apiOrigin } from "@/lib/api/server";
import type { components } from "@/lib/api/schema";
import { galleryCopy, galleryVersionText, nextCheckText } from "@/lib/copy";

type SiteInfo = components["schemas"]["SiteInfo"];
type VersionInfo = components["schemas"]["VersionInfo"];

// Hosts this deployment has already generated files for, shown as a gallery.
// The list is hardcoded on purpose. There is no listing endpoint and no per site
// visibility flag, so publishing a directory of anonymous submissions is a
// privacy call the product cannot make without an ownership signal. These are
// the sites we ran ourselves while testing across the real web.
const GALLERY_HOSTS = [
  "react.dev",
  "nextjs.org",
  "angular.dev",
  "vuejs.org",
  "docs.python.org",
  "developer.mozilla.org",
  "kubernetes.io",
  "en.wikipedia.org",
  "simonwillison.net",
  "jvns.ca",
  "danluu.com",
  "stripe.com",
  "basecamp.com",
  "linear.app",
  "plausible.io",
  "www.ycombinator.com",
  "www.bbc.com",
  "www.theguardian.com",
  "www.aljazeera.net",
  "www.aozora.gr.jp",
  "www.hel.fi",
  "www.dishoom.com",
  "bruno-simon.com",
  "books.toscrape.com",
  "tc39.es",
  "example.com",
];

// Fetch one site snapshot. A miss, an error, a network fault, or a slow API all
// resolve to null so one bad host never takes down the rest of the gallery. The
// timeout bounds a hung backend so it cannot block the landing page render.
async function fetchSite(host: string): Promise<SiteInfo | null> {
  try {
    const res = await fetch(`${apiOrigin}/api/sites/${encodeURIComponent(host)}`, {
      signal: AbortSignal.timeout(3000),
    });
    if (!res.ok) return null;
    return (await res.json()) as SiteInfo;
  } catch {
    return null;
  }
}

// A card only exists once a host has resolved to a site with a published
// version, so it carries that version directly and nothing here is nullable.
type ReadyCard = { host: string; site: SiteInfo; version: VersionInfo };

export async function Gallery() {
  const snapshots = await Promise.all(
    GALLERY_HOSTS.map(async (host) => ({ host, site: await fetchSite(host) })),
  );

  // Keep only hosts that resolved to a site with a published version. A host with
  // no current version has nothing to link to yet, so it is skipped rather than
  // shown as an empty card.
  const cards: ReadyCard[] = snapshots.flatMap(({ host, site }) => {
    if (site === null || site.current_version === null) return [];
    return [{ host, site, version: site.current_version }];
  });

  // No resolved hosts means no section at all, so the home page falls back to the
  // hero and form on its own.
  if (cards.length === 0) return null;

  return (
    <section className="flex w-full max-w-4xl flex-col gap-6">
      <div className="flex flex-col gap-1 text-center">
        <h2 className="text-xl font-semibold sm:text-2xl">{galleryCopy.heading}</h2>
        <p className="text-sm text-neutral-600 dark:text-neutral-400">{galleryCopy.subheading}</p>
      </div>
      <ul className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
        {cards.map(({ host, site, version }) => (
          <li
            key={host}
            className="flex flex-col gap-2 rounded-lg border border-neutral-200 bg-neutral-50 p-4 text-left dark:border-neutral-800 dark:bg-neutral-900"
          >
            <span className="font-medium">{host}</span>
            <span className="text-xs text-neutral-600 dark:text-neutral-400">
              {galleryVersionText(version.number, version.created_at)}
            </span>
            <span className="text-xs text-neutral-600 dark:text-neutral-400">
              {nextCheckText(site.next_check_at)}
            </span>
            <span className="mt-1 flex gap-4 text-sm">
              <Link
                href={`/site/${host}`}
                aria-label={`View the site page for ${host}`}
                className="underline underline-offset-4 hover:no-underline"
              >
                view site page
              </Link>
              <a
                href={`/${encodeURIComponent(host)}/llms.txt`}
                aria-label={`Open the llms.txt for ${host}`}
                className="underline underline-offset-4 hover:no-underline"
              >
                llms.txt
              </a>
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}
