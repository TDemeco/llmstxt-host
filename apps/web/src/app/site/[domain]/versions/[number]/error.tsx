"use client";

import { historicalErrorCopy } from "@/lib/copy";
import { btnSecondary, Notice } from "@/lib/ui";

// The server fetches for a historical version can fail on a real outage. This
// boundary catches that and offers a retry rather than leaving a dead page. The
// two 404 paths are handled inline in the route, so they never reach here.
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
