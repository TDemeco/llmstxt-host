import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { components } from "@/lib/api/schema";
import { curatedCopy } from "@/lib/copy";

import { CuratedSections } from "./CuratedSections";

type VersionDetail = components["schemas"]["VersionDetail"];

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));
vi.mock("@/lib/api/client", () => ({ api: { GET: getMock } }));

function detail(overrides: Partial<VersionDetail> = {}): VersionDetail {
  return {
    number: 2,
    created_at: "2026-07-18T12:00:00Z",
    trigger: "scheduled",
    generator_version: "1.0.0",
    degraded_reason: null,
    is_current: true,
    site_name: "Example Docs",
    summary: "A short summary.",
    sections: [
      {
        name: "Documentation",
        entries: [
          { url: "https://x/a", name: "A", note: "note a", optional: false },
          { url: "https://x/b", name: "B", note: null, optional: true },
        ],
      },
    ],
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("CuratedSections", () => {
  it("heads the panel with the file name and summary, then its sections and entries", async () => {
    getMock.mockResolvedValue({ data: detail() });
    render(<CuratedSections host="example.com" number={2} />);

    expect(await screen.findByRole("heading", { name: "Example Docs" })).toBeInTheDocument();
    expect(screen.getByText("A short summary.")).toBeInTheDocument();
    expect(screen.getByText("Documentation")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "A" })).toHaveAttribute("href", "https://x/a");
    expect(screen.getByText("note a")).toBeInTheDocument();

    expect(getMock).toHaveBeenCalledWith("/api/sites/{host}/versions/{number}", {
      params: { path: { host: "example.com", number: 2 } },
    });
  });

  it("renders sections in stored order and marks an optional entry without regrouping it", async () => {
    getMock.mockResolvedValue({
      data: detail({
        sections: [
          {
            name: "Documentation",
            entries: [
              { url: "https://x/a", name: "A", note: null, optional: false },
              { url: "https://x/b", name: "B", note: null, optional: true },
            ],
          },
          {
            name: "Optional",
            entries: [{ url: "https://x/c", name: "C", note: null, optional: true }],
          },
        ],
      }),
    });
    render(<CuratedSections host="example.com" number={2} />);

    await screen.findByText("Documentation");
    // Sections keep their stored order rather than being sorted by name or optional.
    const headings = screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent);
    expect(headings).toEqual(["Documentation", "Optional"]);

    // The optional entry B stays under Documentation, marked in place.
    const docList = screen.getByRole("list", { name: "Documentation" });
    expect(within(docList).getByRole("link", { name: "B" })).toHaveAttribute("href", "https://x/b");
    expect(within(docList).getByText(curatedCopy.optional)).toBeInTheDocument();

    const optList = screen.getByRole("list", { name: "Optional" });
    expect(within(optList).getByRole("link", { name: "C" })).toHaveAttribute("href", "https://x/c");
  });

  it("shows the error copy and recovers on retry after a resolved 5xx", async () => {
    getMock.mockResolvedValueOnce({ data: undefined, error: { message: "boom" } });
    getMock.mockResolvedValueOnce({ data: detail() });
    const user = userEvent.setup();
    render(<CuratedSections host="example.com" number={2} />);

    expect(await screen.findByText(curatedCopy.error)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: curatedCopy.retry }));
    expect(await screen.findByRole("heading", { name: "Example Docs" })).toBeInTheDocument();
  });

  it("shows the error copy when the fetch rejects", async () => {
    getMock.mockRejectedValue(new Error("network"));
    render(<CuratedSections host="example.com" number={2} />);

    expect(await screen.findByText(curatedCopy.error)).toBeInTheDocument();
  });

  it("shows the empty copy when the version lists no pages", async () => {
    getMock.mockResolvedValue({ data: detail({ sections: [] }) });
    render(<CuratedSections host="example.com" number={2} />);

    expect(await screen.findByText(curatedCopy.empty)).toBeInTheDocument();
  });
});
