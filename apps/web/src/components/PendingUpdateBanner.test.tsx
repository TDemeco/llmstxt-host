import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { pendingUpdateCopy } from "@/lib/copy";

import { PendingUpdateBanner } from "./PendingUpdateBanner";

afterEach(cleanup);

describe("PendingUpdateBanner", () => {
  it("announces the wait with its schedule when an update is pending", () => {
    render(
      <PendingUpdateBanner
        update={{
          state: "pending",
          pending_since: "2026-07-19T10:00:00Z",
          next_retry_at: "2026-07-19T18:00:00Z",
        }}
      />,
    );

    expect(screen.getByText(pendingUpdateCopy.heading)).toBeInTheDocument();
    const body = screen.getByText(new RegExp(pendingUpdateCopy.body));
    expect(body).toHaveTextContent("Waiting since");
    expect(body).toHaveTextContent("Next attempt");
  });

  it("reads as a polite status rather than an alert", () => {
    render(<PendingUpdateBanner update={{ state: "pending" }} />);

    const banner = screen.getByRole("status");
    expect(banner).toHaveAttribute("aria-live", "polite");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("omits the schedule lines when the markers are absent", () => {
    render(<PendingUpdateBanner update={{ state: "pending" }} />);

    expect(screen.getByText(pendingUpdateCopy.body)).toBeInTheDocument();
    expect(screen.queryByText(/Waiting since/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Next attempt/)).not.toBeInTheDocument();
  });

  it("renders nothing while the served file is current", () => {
    const { container } = render(<PendingUpdateBanner update={{ state: "current" }} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing when a snapshot carries no update at all", () => {
    const { container } = render(<PendingUpdateBanner update={null} />);
    expect(container).toBeEmptyDOMElement();
  });
});
