"use client";

import { historicalErrorCopy } from "@/lib/copy";
import { btnSecondary, Notice } from "@/lib/ui";

// Missing or invalid versions use not-found.tsx. Other failures land here so
// the user can retry.
export default function VersionRouteError({
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  return (
    <div className="mx-auto flex max-w-[860px] flex-col gap-5 px-[clamp(20px,5vw,40px)] pt-[clamp(44px,8vw,72px)] pb-20">
      <Notice tone="error">{historicalErrorCopy.message}</Notice>
      <button type="button" onClick={reset} className={`${btnSecondary} self-start`}>
        {historicalErrorCopy.retry}
      </button>
    </div>
  );
}
