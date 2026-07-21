import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { thinContentCopy, type EnhancementState } from "@/lib/copy";

import { THIN_SHARE_NOTICE_THRESHOLD, ThinContentNotice } from "./ThinContentNotice";

afterEach(cleanup);

describe("ThinContentNotice", () => {
  it("explains enhancement from usable content when a thin source is fully enhanced", () => {
    render(<ThinContentNotice thinShare={0.8} enhancementState="full" />);

    expect(screen.getByText(thinContentCopy.fullBody)).toBeInTheDocument();
    expect(screen.queryByText(thinContentCopy.limitedBody)).not.toBeInTheDocument();
  });

  it.each<EnhancementState>(["partial", "none"])(
    "keeps the conservative warning for %s enhancement",
    (enhancementState) => {
      render(<ThinContentNotice thinShare={0.8} enhancementState={enhancementState} />);
      expect(screen.getByText(thinContentCopy.limitedBody)).toBeInTheDocument();
    },
  );

  it("keeps the conservative warning for an absent legacy enhancement value", () => {
    render(<ThinContentNotice thinShare={0.8} enhancementState={undefined} />);
    expect(screen.getByText(thinContentCopy.limitedBody)).toBeInTheDocument();
  });

  it("reads as a polite status rather than an alert", () => {
    render(<ThinContentNotice thinShare={0.8} enhancementState="full" />);

    const banner = screen.getByRole("status");
    expect(banner).toHaveAttribute("aria-live", "polite");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("stays hidden at exactly the threshold", () => {
    const { container } = render(
      <ThinContentNotice
        thinShare={THIN_SHARE_NOTICE_THRESHOLD}
        enhancementState="full"
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("stays hidden below the threshold", () => {
    const { container } = render(
      <ThinContentNotice thinShare={0.4} enhancementState="full" />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it.each([null, undefined] as const)("stays hidden when the share is %s", (thinShare) => {
    const { container } = render(
      <ThinContentNotice thinShare={thinShare} enhancementState="full" />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
