import { degradedText, failureCard, jobFailureText } from "@/lib/copy";
import { Notice } from "@/lib/ui";

type OutcomeNoticeProps = {
  failureReason?: string | null;
  degradedReason?: string | null;
};

// A calm card explaining why a run failed or came back degraded. Both read as a
// polite status, not an error dump, so screen readers announce them without the
// urgency of an alert. A failure with a headline variant shows a tag, a title,
// and a body. Any other reason falls back to the tag plus its plain sentence.
export function OutcomeNotice({ failureReason, degradedReason }: OutcomeNoticeProps) {
  if (failureReason) {
    const card = failureCard[failureReason];
    const tone = card?.tag === "policy" ? "warn" : "error";
    const tag = card?.tag ?? "error";
    const heading = card?.title ?? jobFailureText(failureReason);
    return (
      <Notice tone={tone} role="status" aria-live="polite" data-tone="failure">
        <div className="flex flex-wrap items-baseline gap-2.5">
          <span className="text-[13px] font-bold">{tag}</span>
          <span className="text-[14px] font-medium text-hi">{heading}</span>
        </div>
        {card ? (
          <p className="mt-2 text-[13px] leading-[1.7] text-mute">{card.body}</p>
        ) : null}
      </Notice>
    );
  }
  if (degradedReason) {
    return (
      <Notice tone="warn" role="status" aria-live="polite" data-tone="degraded">
        {degradedText(degradedReason)}
      </Notice>
    );
  }
  return null;
}
