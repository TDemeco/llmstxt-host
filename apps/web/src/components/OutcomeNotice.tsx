import { degradedText, jobFailureText } from "@/lib/copy";

type OutcomeNoticeProps = {
  failureReason?: string | null;
  degradedReason?: string | null;
};

// A calm banner explaining why a run failed or came back degraded. Both cases
// read as a polite status, not an error dump, so screen readers announce them
// without the urgency of an alert.
export function OutcomeNotice({ failureReason, degradedReason }: OutcomeNoticeProps) {
  if (failureReason) {
    return (
      <div
        role="status"
        aria-live="polite"
        data-tone="failure"
        className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-800 dark:border-red-900 dark:bg-red-950 dark:text-red-200"
      >
        {jobFailureText(failureReason)}
      </div>
    );
  }
  if (degradedReason) {
    return (
      <div
        role="status"
        aria-live="polite"
        data-tone="degraded"
        className="rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-200"
      >
        {degradedText(degradedReason)}
      </div>
    );
  }
  return null;
}
