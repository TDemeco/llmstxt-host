import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { LlmsTxt } from "./renderLlmsTxt";

afterEach(cleanup);

// One block covering every prefix branch, plus the tricky lines that must stay
// file colored: a bare "#" with no space, and a "###" heading deeper than "## ".
const sample = [
  "# Acme Labs",
  "> Developer tools, tested in CI.",
  "## Documentation",
  "- [Quickstart](https://acmelabs.dev/docs): install the CLI",
  "#",
  "### Deep heading",
  "",
].join("\n");

describe("LlmsTxt", () => {
  it("colors each line by its markdown prefix", () => {
    const { container } = render(<LlmsTxt text={sample} />);
    const lines = Array.from(container.querySelector("pre")!.children) as HTMLElement[];

    expect(lines[0].className).toContain("text-hi");
    expect(lines[1].className).toContain("text-faint");
    expect(lines[2].className).toContain("text-accent");
    expect(lines[3].className).toContain("text-file");
  });

  it("leaves a bare # and a deeper ### heading in the file color", () => {
    const { container } = render(<LlmsTxt text={sample} />);
    const lines = Array.from(container.querySelector("pre")!.children) as HTMLElement[];

    // "#" has no trailing space, so it is not an H1 and stays file colored.
    expect(lines[4].textContent).toBe("#");
    expect(lines[4].className).toContain("text-file");
    // "### " is deeper than "## ", which we do not special case, so file color.
    expect(lines[5].textContent).toBe("### Deep heading");
    expect(lines[5].className).toContain("text-file");
  });

  it("keeps the exact bytes of every line, prefix and content alike", () => {
    const { container } = render(<LlmsTxt text={sample} />);
    const lines = Array.from(container.querySelector("pre")!.children) as HTMLElement[];

    expect(lines[0].textContent).toBe("# Acme Labs");
    expect(lines[1].textContent).toBe("> Developer tools, tested in CI.");
    expect(lines[2].textContent).toBe("## Documentation");
    expect(lines[3].textContent).toBe("- [Quickstart](https://acmelabs.dev/docs): install the CLI");
  });

  it("renders a blank line as a non-breaking space so it keeps its height", () => {
    const { container } = render(<LlmsTxt text={sample} />);
    const lines = Array.from(container.querySelector("pre")!.children) as HTMLElement[];

    expect(lines).toHaveLength(7);
    expect(lines[6].textContent).toBe(" ");
  });
});
