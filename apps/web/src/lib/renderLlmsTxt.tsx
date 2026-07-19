import { Fragment } from "react";

import { CodeBlock } from "@/lib/ui";

// The published file, tinted by markdown prefix but byte for byte the same text.
// Each line is a colored span with a real newline between lines, so selecting the
// block copies the exact bytes: blank lines, inner spaces, and trailing newline
// all survive. A blank line is just an empty span between two of those newlines.
export function LlmsTxt({ text }: { text: string }) {
  return (
    <CodeBlock className="max-h-[480px]">
      {text.split("\n").map((line, i) => {
        let color = "text-file";
        if (line.startsWith("# ")) color = "text-hi";
        else if (line.startsWith("> ")) color = "text-faint";
        else if (line.startsWith("## ")) color = "text-accent";
        return (
          <Fragment key={i}>
            {i > 0 ? "\n" : null}
            <span className={color}>{line}</span>
          </Fragment>
        );
      })}
    </CodeBlock>
  );
}
