import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { VersionDetailResponse } from "@/lib/api/client";
import { curatedCopy } from "@/lib/copy";

import { CuratedSections } from "./CuratedSections";

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));
vi.mock("@/lib/api/client", () => ({ api: { GET: getMock } }));

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

function detail(overrides: Partial<VersionDetailResponse> = {}): VersionDetailResponse {
  return {
    number: 2,
    created_at: "2026-07-18T12:00:00Z",
    trigger: "scheduled",
    generator_version: "1.0.0",
    degraded_reason: null,
    is_current: true,
    change_summary: null,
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
  it("renders its sections and entries", async () => {
    getMock.mockResolvedValue({ data: detail() });
    render(<CuratedSections host="example.com" number={2} />);

    expect(await screen.findByText("Documentation")).toBeInTheDocument();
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

  it("loads each request identity independently and ignores a late stale response", async () => {
    const firstA = deferred<{ data: VersionDetailResponse }>();
    const requestB = deferred<{ data: VersionDetailResponse }>();
    const secondA = deferred<{ data: VersionDetailResponse }>();
    getMock
      .mockReturnValueOnce(firstA.promise)
      .mockReturnValueOnce(requestB.promise)
      .mockReturnValueOnce(secondA.promise);
    const { rerender } = render(<CuratedSections host="a.test" number={1} />);

    await act(async () => {
      firstA.resolve({
        data: detail({
          sections: [
            {
              name: "First A",
              entries: [{ url: "https://a.test/first", name: "First", note: null, optional: false }],
            },
          ],
        }),
      });
      await firstA.promise;
    });
    expect(screen.getByText("First A")).toBeInTheDocument();

    rerender(<CuratedSections host="b.test" number={2} />);
    rerender(<CuratedSections host="a.test" number={1} />);

    expect(document.querySelector(".animate-pulse")).toBeInTheDocument();
    expect(screen.queryByText("First A")).not.toBeInTheDocument();

    await act(async () => {
      secondA.resolve({
        data: detail({
          sections: [
            {
              name: "Second A",
              entries: [
                { url: "https://a.test/second", name: "Second", note: null, optional: false },
              ],
            },
          ],
        }),
      });
      await secondA.promise;
    });
    expect(screen.getByText("Second A")).toBeInTheDocument();

    await act(async () => {
      requestB.resolve({
        data: detail({
          sections: [
            {
              name: "Late B",
              entries: [{ url: "https://b.test", name: "B", note: null, optional: false }],
            },
          ],
        }),
      });
      await requestB.promise;
    });
    expect(screen.getByText("Second A")).toBeInTheDocument();
    expect(screen.queryByText("Late B")).not.toBeInTheDocument();
  });

  it("shows loading while retrying and recovers after a resolved 5xx", async () => {
    const retry = deferred<{ data: VersionDetailResponse }>();
    getMock.mockResolvedValueOnce({ data: undefined, error: { message: "boom" } });
    getMock.mockReturnValueOnce(retry.promise);
    const user = userEvent.setup();
    render(<CuratedSections host="example.com" number={2} />);

    expect(await screen.findByText(curatedCopy.error)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: curatedCopy.retry }));
    expect(document.querySelector(".animate-pulse")).toBeInTheDocument();

    await act(async () => {
      retry.resolve({ data: detail() });
      await retry.promise;
    });
    expect(screen.getByText("Documentation")).toBeInTheDocument();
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
