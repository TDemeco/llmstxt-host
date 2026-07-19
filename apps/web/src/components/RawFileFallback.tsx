import { siteCopy } from "@/lib/copy";

// The minimal ready view for when a file exists but its text is not in hand: the
// server fetch came back empty, or the client is still loading it. The raw
// address is always reachable, so link straight to it. The caller supplies the
// body line since the two callers word it differently.
export function RawFileFallback({ host, body }: { host: string; body: string }) {
  return (
    <div className="flex w-full flex-col gap-4">
      <p className="text-[14px] leading-[1.8] text-mute">{body}</p>
      <div className="rounded-md border border-border bg-inset p-7">
        <a
          href={`/api/sites/${encodeURIComponent(host)}/llms.txt`}
          className="font-mono text-[13.5px] text-dim underline underline-offset-4 hover:text-accent hover:no-underline"
        >
          {siteCopy.readyLinkLabel}
        </a>
      </div>
    </div>
  );
}
