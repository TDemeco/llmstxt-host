"use client";

import { historicalErrorCopy } from "@/lib/copy";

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
    <main className="flex min-h-screen flex-col items-center justify-center px-6 py-16">
      <div className="flex w-full max-w-xl flex-col items-center gap-6 text-center">
        <p className="text-neutral-600 dark:text-neutral-400">{historicalErrorCopy.message}</p>
        <button
          type="button"
          onClick={reset}
          className="rounded-lg border border-neutral-300 px-4 py-2 text-sm font-medium text-neutral-800 transition-colors hover:bg-neutral-100 focus:outline-none focus:ring-2 focus:ring-neutral-400 dark:border-neutral-700 dark:text-neutral-200 dark:hover:bg-neutral-800"
        >
          {historicalErrorCopy.retry}
        </button>
      </div>
    </main>
  );
}
