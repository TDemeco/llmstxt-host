import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { thinContentCopy } from "@/lib/copy";

import { THIN_SHARE_NOTICE_THRESHOLD, ThinContentNotice } from "./ThinContentNotice";

afterEach(cleanup);

describe("ThinContentNotice", () => {
  it("shows the notice when the thin share crosses the threshold", () => {
    render(<ThinContentNotice thinShare={0.8} />);

    expect(screen.getByText(thinContentCopy.heading)).toBeInTheDocument();
    expect(screen.getByText(thinContentCopy.body)).toBeInTheDocument();
  });

  it("reads as a polite status rather than an alert", () => {
    render(<ThinContentNotice thinShare={0.8} />);

    const banner = screen.getByRole("status");
    expect(banner).toHaveAttribute("aria-live", "polite");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("stays hidden at exactly the threshold", () => {
    const { container } = render(
      <ThinContentNotice thinShare={THIN_SHARE_NOTICE_THRESHOLD} />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("stays hidden below the threshold", () => {
    const { container } = render(<ThinContentNotice thinShare={0.4} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("stays hidden when the share is null", () => {
    const { container } = render(<ThinContentNotice thinShare={null} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("stays hidden when the share is absent", () => {
    const { container } = render(<ThinContentNotice thinShare={undefined} />);
    expect(container).toBeEmptyDOMElement();
  });
});
