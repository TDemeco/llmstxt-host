import Link from "next/link";

import { apiOrigin } from "@/lib/api/server";
import type { components } from "@/lib/api/schema";
import { galleryCopy, galleryVersionText, nextCheckText } from "@/lib/copy";
import { Command } from "@/lib/ui";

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
    <section className="mt-20">
      <Command className="mb-2">{galleryCopy.heading}</Command>
      <p className="mb-4 text-[13px] text-mute">{galleryCopy.subheading}</p>
      <ul className="grid overflow-hidden rounded-md border border-border bg-border [grid-template-columns:repeat(auto-fit,minmax(240px,1fr))] gap-px">
        {cards.map(({ host, site, version }) => (
          <li key={host} className="flex flex-col gap-2 bg-bg p-7">
            <span className="text-[15px] font-medium text-hi">{host}</span>
            <span className="text-[12px] text-faint">
              {galleryVersionText(version.number, version.created_at)}
            </span>
            <span className="text-[12px] text-faint">{nextCheckText(site.next_check_at)}</span>
            <span className="mt-2 flex flex-wrap gap-4 text-[13px]">
              <Link
                href={`/site/${host}`}
                aria-label={`View the site page for ${host}`}
                className="text-accent hover:text-accent-hover"
              >
                {galleryCopy.viewLabel}
              </Link>
              <a
                href={`/${encodeURIComponent(host)}/llms.txt`}
                aria-label={`Open the llms.txt for ${host}`}
                className="text-dim underline underline-offset-4 hover:text-accent"
              >
                {galleryCopy.fileLabel}
              </a>
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}
