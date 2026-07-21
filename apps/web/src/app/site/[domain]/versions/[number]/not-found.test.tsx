import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import VersionNotFound from "./not-found";

afterEach(() => {
  cleanup();
});

describe("VersionNotFound", () => {
  it("renders a generic terminal missing version page with a home link", () => {
    render(<VersionNotFound />);

    expect(screen.getByText("Historical version not found.")).toBeInTheDocument();
    expect(
      screen.getByText("That version does not exist or is no longer available."),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to homepage" })).toHaveAttribute(
      "href",
      "/",
    );
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
  });
});
