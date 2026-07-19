// The published file, colored by markdown prefix instead of shown as a flat blob.
// Every byte stays exactly as generated: we only pick a color per line and swap a
// truly empty line for a non-breaking space so blank lines keep their height.
export function LlmsTxt({ text }: { text: string }) {
  return (
    <pre className="max-h-[480px] overflow-auto rounded-md border border-border bg-inset p-7 font-mono text-[13.5px] leading-[2] text-file">
      {text.split("\n").map((line, i) => {
        let color = "text-file";
        if (line.startsWith("# ")) color = "text-hi";
        else if (line.startsWith("> ")) color = "text-faint";
        else if (line.startsWith("## ")) color = "text-accent";
        return (
          <div key={i} className={color}>
            {line === "" ? " " : line}
          </div>
        );
      })}
    </pre>
  );
}
