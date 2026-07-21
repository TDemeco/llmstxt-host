import Link from "next/link";

import { historicalNotFoundCopy } from "@/lib/copy";
import { Command } from "@/lib/ui";

export default function VersionNotFound() {
  return (
    <div className="mx-auto max-w-[860px] px-[clamp(20px,5vw,40px)] pt-[clamp(44px,8vw,72px)] pb-20">
      <Command className="mb-5">{historicalNotFoundCopy.prompt}</Command>
      <h1 className="mb-5 text-[clamp(22px,5vw,30px)] font-bold leading-[1.15] tracking-[-0.02em] text-hi">
        {historicalNotFoundCopy.heading}
      </h1>
      <p className="mb-8 max-w-[620px] text-[15px] leading-[1.7] text-mute">
        {historicalNotFoundCopy.body}
      </p>
      <Link href="/" className="text-[13px] text-accent hover:text-accent-hover">
        {historicalNotFoundCopy.home}
      </Link>
    </div>
  );
}
