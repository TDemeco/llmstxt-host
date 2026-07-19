import { pendingUpdateCopy, relativeTime, type Update } from "@/lib/copy";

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
    <div
      role="status"
      aria-live="polite"
      className="rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 dark:border-amber-900 dark:bg-amber-950"
    >
      <p className="text-sm font-semibold text-amber-900 dark:text-amber-200">
        {pendingUpdateCopy.heading}
      </p>
      <p className="mt-1 text-sm text-amber-800 dark:text-amber-300">{lines.join(" ")}</p>
    </div>
  );
}
