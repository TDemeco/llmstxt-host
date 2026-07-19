import { removalCopy } from "@/lib/copy";
import { CodeBlock, Command } from "@/lib/ui";

const eyebrow = "mb-3 text-[12px] tracking-[0.08em] text-accent";
const body = "text-[14px] leading-[1.9] text-mute";

export default function RemovalPage() {
  return (
    <div className="mx-auto max-w-[860px] px-[clamp(20px,5vw,40px)] pt-[clamp(48px,8vw,88px)] pb-20">
      <Command className="mb-3">{removalCopy.prompt}</Command>
      <h1 className="mb-10 text-[26px] font-bold text-hi">{removalCopy.heading}</h1>
      <div className="flex max-w-[680px] flex-col gap-9">
        <div>
          <div className={eyebrow}>{removalCopy.whatThis.label}</div>
          <p className={body}>{removalCopy.whatThis.body}</p>
        </div>
        <div>
          <div className={eyebrow}>{removalCopy.howTo.label}</div>
          <p className={`mb-4 ${body}`}>{removalCopy.howTo.intro}</p>
          <CodeBlock className="whitespace-pre-wrap break-words">
            {removalCopy.howTo.steps.map((step) => (
              <div key={step.marker}>
                <span className="text-accent">{step.marker}</span>{" "}
                {step.segments.map((seg) => (
                  <span key={seg.text} className={seg.hi ? "text-hi" : undefined}>
                    {seg.text}
                  </span>
                ))}
              </div>
            ))}
          </CodeBlock>
        </div>
        <div>
          <div className={eyebrow}>{removalCopy.notes.label}</div>
          <p className={body}>{removalCopy.notes.body}</p>
        </div>
      </div>
    </div>
  );
}
