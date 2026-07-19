import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { components } from "@/lib/api/schema";
import { diffCopy } from "@/lib/copy";

import { DiffPanel } from "./DiffPanel";

type VersionDiff = components["schemas"]["VersionDiff"];

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));
vi.mock("@/lib/api/client", () => ({ api: { GET: getMock } }));

function diff(overrides: Partial<VersionDiff> = {}): VersionDiff {
  return {
    number: 2,
    created_at: "2026-07-18T12:00:00Z",
    previous_number: 1,
    previous_created_at: "2026-07-17T12:00:00Z",
    diff: [
      "--- a/llms.txt",
      "+++ b/llms.txt",
      "@@ -1,3 +1,3 @@",
      " unchanged line",
      "-old line",
      "+new line",
    ].join("\n"),
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("DiffPanel", () => {
  it("starts collapsed and reveals a colored diff on expand, leaving header lines uncolored", async () => {
    getMock.mockResolvedValue({ data: diff() });
    const user = userEvent.setup();
    render(<DiffPanel host="example.com" number={2} />);

    // Collapsed: the toggle is present but the diff body is not on screen yet.
    const toggle = await screen.findByRole("button", { name: diffCopy.show });
    expect(screen.queryByText("+new line")).not.toBeInTheDocument();

    await user.click(toggle);

    expect(screen.getByText("+new line").className).toMatch(/text-accent/);
    expect(screen.getByText("-old line").className).toMatch(/text-error/);

    // The header lines of the unified diff carry a + or - too, so they must not
    // read as an added or removed line.
    expect(screen.getByText("+++ b/llms.txt").className).not.toMatch(/text-(accent|error)/);
    expect(screen.getByText("--- a/llms.txt").className).not.toMatch(/text-(accent|error)/);
    expect(screen.getByText("@@ -1,3 +1,3 @@").className).not.toMatch(/text-(accent|error)/);

    expect(getMock).toHaveBeenCalledWith("/api/sites/{host}/versions/{number}/diff", {
      params: { path: { host: "example.com", number: 2 } },
    });
  });

  it("colors a removed rule and an added ++ line by prefix, keeping the real headers neutral", async () => {
    getMock.mockResolvedValue({
      data: diff({
        diff: [
          "--- version 1",
          "+++ version 2",
          "@@ -1,4 +1,4 @@",
          " unchanged line",
          "----",
          "+++new",
        ].join("\n"),
      }),
    });
    const user = userEvent.setup();
    render(<DiffPanel host="example.com" number={2} />);

    const toggle = await screen.findByRole("button", { name: diffCopy.show });
    await user.click(toggle);

    // A removed markdown rule (content ---) reaches the diff as ----, and an
    // added line whose content starts with ++ reaches it as +++new. Both keep
    // their removed or added color rather than reading as a file header.
    expect(screen.getByText("----").className).toMatch(/text-error/);
    expect(screen.getByText("+++new").className).toMatch(/text-accent/);

    // The real difflib headers put a space after the three markers, so they stay
    // neutral.
    expect(screen.getByText("--- version 1").className).not.toMatch(/text-(accent|error)/);
    expect(screen.getByText("+++ version 2").className).not.toMatch(/text-(accent|error)/);
    expect(screen.getByText("@@ -1,4 +1,4 @@").className).not.toMatch(/text-(accent|error)/);
  });

  it("names the first version instead of a diff when there is no predecessor", async () => {
    getMock.mockResolvedValue({
      data: diff({ previous_number: null, previous_created_at: null, diff: "" }),
    });
    render(<DiffPanel host="example.com" number={1} />);

    expect(await screen.findByText(diffCopy.firstVersion)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: diffCopy.show })).not.toBeInTheDocument();
  });

  it("reports no textual changes for a byte identical republish", async () => {
    getMock.mockResolvedValue({ data: diff({ diff: "" }) });
    render(<DiffPanel host="example.com" number={2} />);

    expect(await screen.findByText(diffCopy.noChanges)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: diffCopy.show })).not.toBeInTheDocument();
  });

  it("shows the error copy and recovers on retry after a resolved 5xx", async () => {
    getMock.mockResolvedValueOnce({ data: undefined, error: { message: "boom" } });
    getMock.mockResolvedValueOnce({ data: diff() });
    const user = userEvent.setup();
    render(<DiffPanel host="example.com" number={2} />);

    expect(await screen.findByText(diffCopy.error)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: diffCopy.retry }));
    expect(await screen.findByRole("button", { name: diffCopy.show })).toBeInTheDocument();
  });

  it("shows the error copy when the fetch rejects", async () => {
    getMock.mockRejectedValue(new Error("network"));
    render(<DiffPanel host="example.com" number={2} />);

    expect(await screen.findByText(diffCopy.error)).toBeInTheDocument();
  });
});
