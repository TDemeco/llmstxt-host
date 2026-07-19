import { pendingUpdateCopy, relativeTime, type Update } from "@/lib/copy";
import { Notice } from "@/lib/ui";

type PendingUpdateBannerProps = {
  update?: Update | null;
};

// Shown above the current file when a newer update is waiting: the site changed
// but its improved file is not ready yet. The current file stays served, so this
// reads as a calm heads up rather than an error. Nothing renders unless an update
// is actually pending.
export function PendingUpdateBanner({ update }: PendingUpdateBannerProps) {
  if (update?.state !== "pending") {
    return null;
  }
  const lines = [pendingUpdateCopy.body];
  if (update.pending_since) {
    lines.push(pendingUpdateCopy.waitingSince(relativeTime(update.pending_since)));
  }
  if (update.next_retry_at) {
    lines.push(pendingUpdateCopy.nextAttempt(relativeTime(update.next_retry_at)));
  }
  return (
    <Notice tone="warn" role="status" aria-live="polite">
      <p className="font-semibold">{pendingUpdateCopy.heading}</p>
      <p className="mt-1 leading-relaxed">{lines.join(" ")}</p>
    </Notice>
  );
}
