import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { submitErrorCopy, submitErrorText } from "@/lib/copy";

import { SubmitForm } from "./SubmitForm";

const { pushMock, postMock } = vi.hoisted(() => ({
  pushMock: vi.fn(),
  postMock: vi.fn(),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: pushMock }),
}));
vi.mock("@/lib/api/client", () => ({
  api: { POST: postMock },
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("SubmitForm", () => {
  it("normalizes the address, calls the client, and navigates on success", async () => {
    postMock.mockResolvedValue({
      data: { host: "example.com", action: "created" },
      response: { status: 201 },
    });
    const user = userEvent.setup();
    render(<SubmitForm />);

    await user.type(screen.getByRole("textbox"), "example.com");
    await user.click(screen.getByRole("button"));

    expect(postMock).toHaveBeenCalledWith("/api/sites", {
      body: { url: "https://example.com" },
    });
    await waitFor(() => expect(pushMock).toHaveBeenCalledWith("/site/example.com"));
  });

  it("shows the mapped copy inline when the submit is rejected", async () => {
    postMock.mockResolvedValue({
      error: { reason: "invalid_url", message: "bad" },
      response: { status: 422 },
    });
    const user = userEvent.setup();
    render(<SubmitForm />);

    await user.type(screen.getByRole("textbox"), "not a url");
    await user.click(screen.getByRole("button"));

    expect(await screen.findByText(submitErrorCopy.invalid_url)).toBeInTheDocument();
    expect(pushMock).not.toHaveBeenCalled();
  });

  it("shows the generic fallback and re-enables the button when the request throws", async () => {
    postMock.mockRejectedValueOnce(new Error("network down"));
    const user = userEvent.setup();
    render(<SubmitForm />);

    await user.type(screen.getByRole("textbox"), "example.com");
    const button = screen.getByRole("button");
    await user.click(button);

    expect(await screen.findByText(submitErrorText(""))).toBeInTheDocument();
    expect(button).toBeEnabled();
    expect(pushMock).not.toHaveBeenCalled();
  });

  it("navigates to the tracked site page when the site is already tracked", async () => {
    postMock.mockResolvedValue({
      data: { host: "example.com", action: "tracked" },
      response: { status: 200 },
    });
    const user = userEvent.setup();
    render(<SubmitForm />);

    await user.type(screen.getByRole("textbox"), "example.com");
    await user.click(screen.getByRole("button"));

    await waitFor(() =>
      expect(pushMock).toHaveBeenCalledWith("/site/example.com?tracked=1"),
    );
  });

  it("disables the submit button while a request is in flight", async () => {
    let resolveRequest: (value: unknown) => void = () => {};
    postMock.mockReturnValue(
      new Promise((resolve) => {
        resolveRequest = resolve;
      }),
    );
    const user = userEvent.setup();
    render(<SubmitForm />);

    await user.type(screen.getByRole("textbox"), "example.com");
    const button = screen.getByRole("button");
    await user.click(button);

    expect(button).toBeDisabled();

    resolveRequest({ data: { host: "example.com", action: "created" }, response: { status: 201 } });
    await waitFor(() => expect(pushMock).toHaveBeenCalled());
  });

  it("is keyboard operable: focus the input and press Enter to submit", async () => {
    postMock.mockResolvedValue({
      data: { host: "example.com", action: "created" },
      response: { status: 201 },
    });
    const user = userEvent.setup();
    render(<SubmitForm />);

    const input = screen.getByRole("textbox");
    await user.click(input);
    expect(input).toHaveFocus();

    await user.keyboard("example.com{Enter}");

    await waitFor(() => expect(pushMock).toHaveBeenCalledWith("/site/example.com"));
  });
});
