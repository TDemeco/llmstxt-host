import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { degradedCopy, jobFailureCopy } from "@/lib/copy";

import { OutcomeNotice } from "./OutcomeNotice";

afterEach(cleanup);

describe("OutcomeNotice", () => {
  it("renders the mapped copy for every failure reason", () => {
    for (const [reason, text] of Object.entries(jobFailureCopy)) {
      const { unmount } = render(<OutcomeNotice failureReason={reason} />);
      expect(screen.getByText(text)).toBeInTheDocument();
      unmount();
    }
  });

  it("renders the warning copy for every degraded reason", () => {
    for (const [reason, text] of Object.entries(degradedCopy)) {
      const { unmount } = render(<OutcomeNotice degradedReason={reason} />);
      expect(screen.getByText(text)).toBeInTheDocument();
      unmount();
    }
  });

  it("reads as a polite status rather than an alert", () => {
    render(<OutcomeNotice failureReason="internal" />);

    const banner = screen.getByRole("status");
    expect(banner).toHaveAttribute("aria-live", "polite");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("prefers the failure message when a run both failed and degraded", () => {
    render(<OutcomeNotice failureReason="internal" degradedReason="partial_crawl" />);

    expect(screen.getByText(jobFailureCopy.internal)).toBeInTheDocument();
    expect(screen.queryByText(degradedCopy.partial_crawl)).not.toBeInTheDocument();
  });

  it("renders nothing without an outcome to report", () => {
    const { container } = render(<OutcomeNotice />);
    expect(container).toBeEmptyDOMElement();
  });
});
