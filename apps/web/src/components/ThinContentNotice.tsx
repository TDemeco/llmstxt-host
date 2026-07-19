import { thinContentCopy } from "@/lib/copy";

// Above this share of thin pages the notice appears. Half the crawl reading as
// sparse is the line where the caveat is worth stating.
export const THIN_SHARE_NOTICE_THRESHOLD = 0.5;

// A calm amber note for a site whose pages held little extractable text
// relative to their markup size. It qualifies the file without the urgency of
// a failure banner, and a missing signal never shows it.
export function ThinContentNotice({ thinShare }: { thinShare: number | null | undefined }) {
  if (thinShare === null || thinShare === undefined || thinShare <= THIN_SHARE_NOTICE_THRESHOLD) {
    return null;
  }
  return (
    <div
      role="status"
      aria-live="polite"
      data-tone="thin"
      className="rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-200"
    >
      <p className="font-medium">{thinContentCopy.heading}</p>
      <p className="mt-1">{thinContentCopy.body}</p>
    </div>
  );
}
