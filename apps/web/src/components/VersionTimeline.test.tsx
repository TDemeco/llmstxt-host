import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { components } from "@/lib/api/schema";
import { timelineCopy } from "@/lib/copy";

import { VersionTimeline } from "./VersionTimeline";

type VersionTimelineItem = components["schemas"]["VersionTimelineItem"];

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));
vi.mock("@/lib/api/client", () => ({ api: { GET: getMock } }));

function item(overrides: Partial<VersionTimelineItem> = {}): VersionTimelineItem {
  return {
    number: 1,
    created_at: "2026-07-18T12:00:00Z",
    trigger: "scheduled",
    generator_version: "1.0.0",
    degraded_reason: null,
    is_current: false,
    change: null,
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
    expect(within(rows[1]).getByRole("link", { name: "Version 2" })).toHaveAttribute(
      "href",
      "/site/example.com/versions/2",
    );
    expect(within(rows[2]).getByRole("link", { name: "Version 1" })).toHaveAttribute(
      "href",
      "/site/example.com/versions/1",
    );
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
    expect(within(rows[0]).getByRole("link", { name: "Version 4" })).toHaveAttribute(
      "href",
      "/site/example.com",
    );
    expect(within(rows[0]).getByText(timelineCopy.current)).toBeInTheDocument();

    // The third row, neither viewed nor current, still links to its own version.
    expect(within(rows[2]).getByRole("link", { name: "Version 2" })).toHaveAttribute(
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

  it("renders a change line where one exists and none where change is null", async () => {
    getMock.mockResolvedValue({
      data: {
        versions: [
          item({
            number: 2,
            is_current: true,
            change: { pages_added: 2, pages_removed: 1, rendered_bytes_delta: 12 },
          }),
          item({ number: 1, is_current: false, change: null }),
        ],
      },
    });
    render(<VersionTimeline host="example.com" />);

    const rows = await screen.findAllByRole("listitem");
    expect(within(rows[0]).getByText("2 pages added, 1 page removed, +12 bytes")).toBeInTheDocument();
    expect(within(rows[1]).queryByText(/pages added/)).toBeNull();
  });

  it("shows the error copy and recovers on retry after a resolved 5xx", async () => {
    getMock.mockResolvedValueOnce({ data: undefined, error: { message: "boom" } });
    getMock.mockResolvedValueOnce({
      data: { versions: [item({ number: 1, is_current: true })] },
    });
    const user = userEvent.setup();
    render(<VersionTimeline host="example.com" />);

    expect(await screen.findByText(timelineCopy.error)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: timelineCopy.retry }));
    expect(await screen.findByText("v1")).toBeInTheDocument();
  });

  it("shows the error copy when the fetch rejects", async () => {
    getMock.mockRejectedValue(new Error("network"));
    render(<VersionTimeline host="example.com" />);

    expect(await screen.findByText(timelineCopy.error)).toBeInTheDocument();
  });
});
