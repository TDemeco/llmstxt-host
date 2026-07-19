import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { historicalErrorCopy } from "@/lib/copy";

import VersionRouteError from "./error";

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("VersionRouteError", () => {
  it("shows the error copy and retries through reset", async () => {
    const reset = vi.fn();
    const user = userEvent.setup();
    render(<VersionRouteError error={new Error("boom")} reset={reset} />);

    expect(screen.getByText(historicalErrorCopy.message)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: historicalErrorCopy.retry }));
    expect(reset).toHaveBeenCalledOnce();
  });
});
