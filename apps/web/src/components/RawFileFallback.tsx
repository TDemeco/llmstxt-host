import { siteCopy } from "@/lib/copy";

// The minimal ready view for when a file exists but its text is not in hand: the
// server fetch came back empty, or the client is still loading it. The raw
// address is always reachable, so link straight to it. The caller supplies the
// body line since the two callers word it differently.
export function RawFileFallback({ host, body }: { host: string; body: string }) {
  return (
    <div className="flex w-full max-w-xl flex-col gap-3">
      <p className="text-neutral-600 dark:text-neutral-400">{body}</p>
      <a
        href={`/api/sites/${encodeURIComponent(host)}/llms.txt`}
        className="text-sm font-medium underline underline-offset-4 hover:no-underline"
      >
        {siteCopy.readyLinkLabel}
      </a>
    </div>
  );
}
