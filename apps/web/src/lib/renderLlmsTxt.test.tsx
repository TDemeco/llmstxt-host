import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { LlmsTxt } from "./renderLlmsTxt";

afterEach(cleanup);

// One block covering every prefix branch and the lines that must stay file
// colored, plus a blank line and a trailing newline so the reconstruction check
// has bytes that a naive render, one div per line, would drop.
const sample = [
  "# Acme Labs",
  "> Developer tools, tested in CI.",
  "",
  "## Documentation",
  "- [Quickstart](https://acmelabs.dev/docs): install the CLI",
  "#",
  "### Deep heading",
  "",
].join("\n");

// The color the component assigns to each line of the sample above, in order.
const expectedColors = [
  "text-hi", // "# " heading
  "text-faint", // "> " summary
  "text-file", // blank line
  "text-accent", // "## " section
  "text-file", // list item
  "text-file", // bare "#", no trailing space so not an H1
  "text-file", // "### " is deeper than "## ", which we do not special case
  "text-file", // trailing blank line from the final newline
];

describe("LlmsTxt", () => {
  it("reconstructs the source bytes exactly from the rendered block", () => {
    const { container } = render(<LlmsTxt text={sample} />);
    // The pre's textContent walks the colored spans and the newline text nodes
    // between them, so it must equal the input character for character.
    expect(container.querySelector("pre")!.textContent).toBe(sample);
  });

  it("colors each line by its markdown prefix", () => {
    const { container } = render(<LlmsTxt text={sample} />);
    const spans = Array.from(container.querySelector("pre")!.children) as HTMLElement[];

    expect(spans).toHaveLength(expectedColors.length);
    spans.forEach((span, i) => {
      expect(span.className).toContain(expectedColors[i]);
    });
  });

  it("keeps the tricky lines that look like headings but are not", () => {
    const { container } = render(<LlmsTxt text={sample} />);
    const spans = Array.from(container.querySelector("pre")!.children) as HTMLElement[];

    // A bare "#" has no trailing space, so it is not an H1 and stays file colored.
    expect(spans[5].textContent).toBe("#");
    expect(spans[5].className).toContain("text-file");
    // "### " is a deeper heading than "## ", which is the only hash prefix we tint.
    expect(spans[6].textContent).toBe("### Deep heading");
    expect(spans[6].className).toContain("text-file");
    // A blank line renders as an empty span, with the newlines around it carrying
    // its height.
    expect(spans[2].textContent).toBe("");
  });
});
