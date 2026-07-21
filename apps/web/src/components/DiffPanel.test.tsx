import { act, cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { components } from "@/lib/api/schema";
import { diffCopy } from "@/lib/copy";

import { DiffPanel } from "./DiffPanel";

type VersionDiff = components["schemas"]["VersionDiff"];

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));
vi.mock("@/lib/api/client", () => ({ api: { GET: getMock } }));

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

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

  it("loads each request identity independently and resets expansion", async () => {
    const firstA = deferred<{ data: VersionDiff }>();
    const requestB = deferred<{ data: VersionDiff }>();
    const secondA = deferred<{ data: VersionDiff }>();
    getMock
      .mockReturnValueOnce(firstA.promise)
      .mockReturnValueOnce(requestB.promise)
      .mockReturnValueOnce(secondA.promise);
    const user = userEvent.setup();
    const { rerender } = render(<DiffPanel host="a.test" number={2} />);

    await act(async () => {
      firstA.resolve({ data: diff({ diff: "-first A\n+first A replacement" }) });
      await firstA.promise;
    });
    await user.click(screen.getByRole("button", { name: diffCopy.show }));
    expect(screen.getByText("+first A replacement")).toBeInTheDocument();

    rerender(<DiffPanel host="b.test" number={3} />);
    rerender(<DiffPanel host="a.test" number={2} />);

    expect(document.querySelector(".animate-pulse")).toBeInTheDocument();
    expect(screen.queryByText("+first A replacement")).not.toBeInTheDocument();

    await act(async () => {
      secondA.resolve({ data: diff({ diff: "-second A\n+second A replacement" }) });
      await secondA.promise;
    });
    await user.click(screen.getByRole("button", { name: diffCopy.show }));
    expect(screen.getByText("+second A replacement")).toBeInTheDocument();

    await act(async () => {
      requestB.resolve({ data: diff({ number: 3, diff: "-late B\n+late B replacement" }) });
      await requestB.promise;
    });
    expect(screen.getByText("+second A replacement")).toBeInTheDocument();
    expect(screen.queryByText("+late B replacement")).not.toBeInTheDocument();
  });

  it("shows loading while retrying and recovers after a resolved 5xx", async () => {
    const retry = deferred<{ data: VersionDiff }>();
    getMock.mockResolvedValueOnce({ data: undefined, error: { message: "boom" } });
    getMock.mockReturnValueOnce(retry.promise);
    const user = userEvent.setup();
    render(<DiffPanel host="example.com" number={2} />);

    expect(await screen.findByText(diffCopy.error)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: diffCopy.retry }));
    expect(document.querySelector(".animate-pulse")).toBeInTheDocument();

    await act(async () => {
      retry.resolve({ data: diff() });
      await retry.promise;
    });
    expect(screen.getByRole("button", { name: diffCopy.show })).toBeInTheDocument();
  });

  it("shows the error copy when the fetch rejects", async () => {
    getMock.mockRejectedValue(new Error("network"));
    render(<DiffPanel host="example.com" number={2} />);

    expect(await screen.findByText(diffCopy.error)).toBeInTheDocument();
  });
});
