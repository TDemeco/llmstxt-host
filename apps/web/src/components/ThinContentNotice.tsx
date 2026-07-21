import { thinContentCopy, type EnhancementState } from "@/lib/copy";
import { Notice } from "@/lib/ui";

// Above this share of thin pages the notice appears. Half the crawl reading as
// sparse is the line where the caveat is worth stating.
export const THIN_SHARE_NOTICE_THRESHOLD = 0.5;

// A calm amber note for a site whose pages held little extractable text
// relative to their markup size. It qualifies the file without the urgency of
// a failure banner, and a missing signal never shows it.
export function ThinContentNotice({
  thinShare,
  enhancementState,
}: {
  thinShare: number | null | undefined;
  enhancementState: EnhancementState | null | undefined;
}) {
  if (thinShare === null || thinShare === undefined || thinShare <= THIN_SHARE_NOTICE_THRESHOLD) {
    return null;
  }
  const body =
    enhancementState === "full" ? thinContentCopy.fullBody : thinContentCopy.limitedBody;
  return (
    <Notice tone="warn" role="status" aria-live="polite">
      <p className="font-semibold">{thinContentCopy.heading}</p>
      <p className="mt-1 leading-relaxed">{body}</p>
    </Notice>
  );
}
