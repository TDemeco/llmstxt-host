import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { VersionTimelineItem } from "@/lib/api/client";
import { timelineCopy } from "@/lib/copy";

import { VersionTimeline } from "./VersionTimeline";

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));
vi.mock("@/lib/api/client", () => ({ api: { GET: getMock } }));

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

function item(overrides: Partial<VersionTimelineItem> = {}): VersionTimelineItem {
  return {
    number: 1,
    created_at: "2026-07-18T12:00:00Z",
    trigger: "scheduled",
    generator_version: "1.0.0",
    degraded_reason: null,
    is_current: false,
    change: null,
    change_summary: null,
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("timelineCopy.changeLine", () => {
  it("signs a positive byte delta with a plus", () => {
    expect(
      timelineCopy.changeLine({ pages_added: 2, pages_removed: 1, rendered_bytes_delta: 12 }),
    ).toBe("2 pages added, 1 page removed, +12 bytes");
  });

  it("signs a negative byte delta without a double sign", () => {
    const line = timelineCopy.changeLine({
      pages_added: 0,
      pages_removed: 0,
      rendered_bytes_delta: -50,
    });
    expect(line).toContain("-50 bytes");
    expect(line).not.toContain("+-50");
  });

  it("omits the bytes clause on a zero delta", () => {
    const line = timelineCopy.changeLine({
      pages_added: 3,
      pages_removed: 0,
      rendered_bytes_delta: 0,
    });
    expect(line).not.toContain("bytes");
  });

  it("omits the bytes clause on a null delta", () => {
    const line = timelineCopy.changeLine({
      pages_added: 5,
      pages_removed: 0,
      rendered_bytes_delta: null,
    });
    expect(line).not.toContain("bytes");
  });

  it("returns null when there is no change object", () => {
    expect(timelineCopy.changeLine(null)).toBeNull();
  });
});

describe("VersionTimeline", () => {
  it("renders rows newest first, marking the current one and leaving it unlinked", async () => {
    getMock.mockResolvedValue({
      data: {
        versions: [
          item({
            number: 3,
            is_current: true,
            change: { pages_added: 1, pages_removed: 0, rendered_bytes_delta: 12 },
          }),
          item({ number: 2, is_current: false }),
          item({ number: 1, is_current: false, trigger: "initial" }),
        ],
      },
    });
    render(<VersionTimeline host="example.com" />);

    const rows = await screen.findAllByRole("listitem");
    expect(within(rows[0]).getByText("v3")).toBeInTheDocument();
    expect(within(rows[1]).getByText("v2")).toBeInTheDocument();
    expect(within(rows[2]).getByText("v1")).toBeInTheDocument();

    // The current row is marked and not a link.
    expect(within(rows[0]).getByText(timelineCopy.current)).toBeInTheDocument();
    expect(within(rows[0]).queryByRole("link")).toBeNull();

    // Past rows link into the historical view.
    expect(within(rows[1]).getByRole("link")).toHaveAttribute(
      "href",
      "/site/example.com/versions/2",
    );
    expect(within(rows[2]).getByRole("link")).toHaveAttribute(
      "href",
      "/site/example.com/versions/1",
    );
  });

  it("includes the trigger and summary in a historical link's accessible name", async () => {
    getMock.mockResolvedValue({
      data: {
        versions: [
          item({
            number: 2,
            trigger: "manual",
            change_summary: {
              schema: 1,
              entries_added: { count: 2, urls: [] },
            },
          }),
        ],
      },
    });
    render(<VersionTimeline host="example.com" />);

    expect(await screen.findByRole("link")).toHaveAccessibleName(/manual.*2 pages added/);
  });

  it("highlights the viewed version and links the current row back to the site page", async () => {
    getMock.mockResolvedValue({
      data: {
        versions: [
          item({ number: 4, is_current: true }),
          item({ number: 3, is_current: false }),
          item({ number: 2, is_current: false }),
        ],
      },
    });
    render(<VersionTimeline host="example.com" activeNumber={3} />);

    const rows = await screen.findAllByRole("listitem");

    // The viewed version is static, tagged, and not a link.
    expect(within(rows[1]).getByText("v3")).toBeInTheDocument();
    expect(within(rows[1]).getByText(timelineCopy.viewing)).toBeInTheDocument();
    expect(within(rows[1]).queryByRole("link")).toBeNull();

    // The current row links back to the site page so a reader can jump to current
    // without going back first, keeping its current tag.
    expect(
      within(rows[0]).getByRole("link", {
        name: /v4.*scheduled.*initial version.*current/,
      }),
    ).toHaveAttribute("href", "/site/example.com");
    expect(within(rows[0]).getByText(timelineCopy.current)).toBeInTheDocument();

    // The third row, neither viewed nor current, still links to its own version.
    expect(within(rows[2]).getByRole("link")).toHaveAttribute(
      "href",
      "/site/example.com/versions/2",
    );
  });

  it("shows a degraded marker when a version carries a degraded reason", async () => {
    getMock.mockResolvedValue({
      data: { versions: [item({ number: 1, is_current: true, degraded_reason: "partial_crawl" })] },
    });
    render(<VersionTimeline host="example.com" />);

    expect(await screen.findByText(timelineCopy.degraded)).toBeInTheDocument();
  });

  it("renders the change summary instead of page and byte counts", async () => {
    getMock.mockResolvedValue({
      data: {
        versions: [
          item({
            number: 2,
            is_current: true,
            change: { pages_added: 9, pages_removed: 4, rendered_bytes_delta: 12 },
            change_summary: {
              schema: 1,
              entries_added: { count: 2, urls: [] },
              notes_changed: { count: 1, urls: [] },
            },
          }),
        ],
      },
    });
    render(<VersionTimeline host="example.com" />);

    const row = (await screen.findAllByRole("listitem"))[0];
    expect(within(row).getByText("2 pages added, 1 description changed")).toBeInTheDocument();
    expect(within(row).queryByText(/9 pages added/)).toBeNull();
    expect(within(row).queryByText(/bytes/)).toBeNull();
  });

  it("renders only the initial line when the summary is null", async () => {
    getMock.mockResolvedValue({
      data: {
        versions: [
          item({
            number: 1,
            is_current: true,
            change: { pages_added: 12, pages_removed: 0, rendered_bytes_delta: 900 },
            change_summary: null,
          }),
        ],
      },
    });
    render(<VersionTimeline host="example.com" />);

    const row = (await screen.findAllByRole("listitem"))[0];
    expect(within(row).getByText("initial version")).toBeInTheDocument();
    expect(within(row).queryByText(/12 pages added/)).toBeNull();
    expect(within(row).queryByText(/bytes/)).toBeNull();
  });

  it("loads each request identity independently and ignores a late stale response", async () => {
    const firstA = deferred<{ data: { versions: VersionTimelineItem[] } }>();
    const requestB = deferred<{ data: { versions: VersionTimelineItem[] } }>();
    const secondA = deferred<{ data: { versions: VersionTimelineItem[] } }>();
    getMock
      .mockReturnValueOnce(firstA.promise)
      .mockReturnValueOnce(requestB.promise)
      .mockReturnValueOnce(secondA.promise);
    const { rerender } = render(<VersionTimeline host="a.test" />);

    await act(async () => {
      firstA.resolve({ data: { versions: [item({ number: 1, is_current: true })] } });
      await firstA.promise;
    });
    expect(screen.getByText("v1")).toBeInTheDocument();

    rerender(<VersionTimeline host="b.test" />);
    rerender(<VersionTimeline host="a.test" />);

    expect(document.querySelector(".animate-pulse")).toBeInTheDocument();
    expect(screen.queryByText("v1")).not.toBeInTheDocument();

    await act(async () => {
      secondA.resolve({ data: { versions: [item({ number: 3, is_current: true })] } });
      await secondA.promise;
    });
    expect(screen.getByText("v3")).toBeInTheDocument();

    await act(async () => {
      requestB.resolve({ data: { versions: [item({ number: 8, is_current: true })] } });
      await requestB.promise;
    });
    expect(screen.getByText("v3")).toBeInTheDocument();
    expect(screen.queryByText("v8")).not.toBeInTheDocument();
  });

  it("shows loading while retrying and recovers after a resolved 5xx", async () => {
    const retry = deferred<{ data: { versions: VersionTimelineItem[] } }>();
    getMock.mockResolvedValueOnce({ data: undefined, error: { message: "boom" } });
    getMock.mockReturnValueOnce(retry.promise);
    const user = userEvent.setup();
    render(<VersionTimeline host="example.com" />);

    expect(await screen.findByText(timelineCopy.error)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: timelineCopy.retry }));
    expect(document.querySelector(".animate-pulse")).toBeInTheDocument();

    await act(async () => {
      retry.resolve({ data: { versions: [item({ number: 1, is_current: true })] } });
      await retry.promise;
    });
    expect(screen.getByText("v1")).toBeInTheDocument();
  });

  it("shows the error copy when the fetch rejects", async () => {
    getMock.mockRejectedValue(new Error("network"));
    render(<VersionTimeline host="example.com" />);

    expect(await screen.findByText(timelineCopy.error)).toBeInTheDocument();
  });
});
