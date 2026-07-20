import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { components } from "@/lib/api/schema";
import { changeSummaryCopy } from "@/lib/copy";

import { ChangeSummary } from "./ChangeSummary";

type ChangeSummaryValue = components["schemas"]["ChangeSummary"];

function summary(overrides: Partial<ChangeSummaryValue> = {}): ChangeSummaryValue {
  return { schema: 1, ...overrides };
}

afterEach(cleanup);

describe("ChangeSummary", () => {
  it("renders clauses and URL samples in display order", () => {
    render(
      <ChangeSummary
        summary={summary({
          enhancement: "improved",
          entries_added: {
            count: 2,
            urls: ["https://example.com/alpha", "https://example.com/beta"],
          },
          entries_removed: { count: 1, urls: ["https://example.com/old"] },
          summary_reworded: true,
        })}
      />,
    );

    const list = screen.getByRole("list", { name: changeSummaryCopy.listLabel });
    const clauses = within(list).getAllByRole("listitem", { name: /.+/ });
    expect(clauses.map((clause) => clause.getAttribute("aria-label"))).toEqual([
      "enhancement restored",
      "2 pages added",
      "1 page removed",
      "summary reworded",
    ]);
    expect(screen.getByRole("link", { name: "https://example.com/alpha" })).toHaveAttribute(
      "href",
      "https://example.com/alpha",
    );
    expect(screen.getByRole("link", { name: "https://example.com/old" })).toHaveAttribute(
      "href",
      "https://example.com/old",
    );
  });

  it("shows at most 20 URLs and reports the total", () => {
    const urls = Array.from({ length: 21 }, (_, index) => `https://example.com/page-${index + 1}`);
    render(
      <ChangeSummary summary={summary({ entries_added: { count: 25, urls } })} />,
    );

    expect(screen.getAllByRole("link")).toHaveLength(20);
    expect(screen.getByText("showing 20 of 25")).toBeInTheDocument();
  });

  it("renders repeated URLs without duplicate key warnings", () => {
    const url = "https://example.com/repeated";
    const error = vi.spyOn(console, "error").mockImplementation(() => undefined);

    try {
      render(
        <ChangeSummary
          summary={summary({ entries_added: { count: 2, urls: [url, url] } })}
        />,
      );

      expect(screen.getAllByRole("link", { name: url })).toHaveLength(2);
      expect(error.mock.calls.flat().join(" ")).not.toContain("same key");
    } finally {
      error.mockRestore();
    }
  });

  it("omits the count when every URL is shown", () => {
    render(
      <ChangeSummary
        summary={summary({
          entries_added: {
            count: 2,
            urls: ["https://example.com/a", "https://example.com/b"],
          },
        })}
      />,
    );

    expect(screen.queryByText(/showing /)).not.toBeInTheDocument();
  });

  it("renders the initial line for a null summary", () => {
    render(<ChangeSummary summary={null} />);
    expect(screen.getByText("initial version")).toBeInTheDocument();
  });

  it.each([
    [summary(), "republished with improved generation quality"],
    [
      summary({ deployment_change: true }),
      "republished after a formatting or pipeline update",
    ],
    [
      { schema: 2, future_change: true } as ChangeSummaryValue,
      "change details use a newer summary format",
    ],
  ])("renders summaries without content changes", (value, expected) => {
    render(<ChangeSummary summary={value} />);
    expect(screen.getByText(expected)).toBeInTheDocument();
  });
});
