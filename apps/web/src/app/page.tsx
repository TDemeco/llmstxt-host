import { Fragment } from "react";

import { Gallery } from "@/components/Gallery";
import { SubmitForm } from "@/components/SubmitForm";
import { homeFeatures, submitFormCopy } from "@/lib/copy";
import { Command } from "@/lib/ui";

// Render on every request. force-dynamic makes each fetch no-store, so the
// gallery is live on the first paint after a deploy instead of baking an empty
// list at build time when no API is reachable. Each view fans out one API read
// per curated host against the local API, which is fine for this deployment. A
// cache can come back when traffic warrants it.
export const dynamic = "force-dynamic";

export default function Home() {
  return (
    <div className="mx-auto max-w-[860px] px-[clamp(20px,5vw,40px)] pt-[clamp(52px,9vw,104px)] pb-20">
      <Command className="mb-5">{submitFormCopy.prompt}</Command>
      <h1 className="mb-5 text-[clamp(30px,6vw,44px)] font-bold leading-[1.15] tracking-[-0.02em] text-hi">
        {submitFormCopy.heading.split("\n").map((line, i) => (
          <Fragment key={line}>
            {i > 0 ? <br /> : null}
            {line}
          </Fragment>
        ))}
      </h1>
      <p className="mb-11 max-w-[620px] text-[16px] leading-[1.7] text-mute">
        {submitFormCopy.tagline}
      </p>
      <SubmitForm />
      <p className="mt-3.5 text-[12px] text-faint">{submitFormCopy.subCaption}</p>

      <section className="mt-[72px]">
        <Command className="mb-4">{submitFormCopy.helpCaption}</Command>
        <div className="grid overflow-hidden rounded-md border border-border bg-border [grid-template-columns:repeat(auto-fit,minmax(220px,1fr))] gap-px">
          {homeFeatures.map((feature) => (
            <div key={feature.eyebrow} className="bg-bg p-8">
              <div className="mb-3 text-[13px] text-accent">{feature.eyebrow}</div>
              <div className="mb-2 text-[15px] font-medium text-hi">{feature.title}</div>
              <div className="text-[13px] leading-[1.7] text-dim">{feature.body}</div>
            </div>
          ))}
        </div>
      </section>

      <Gallery />
    </div>
  );
}
