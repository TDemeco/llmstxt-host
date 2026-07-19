import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { components } from "@/lib/api/schema";
import { jobFailureCopy, progressStepCopy, siteCopy, submitErrorText } from "@/lib/copy";
import type { SiteProgress } from "@/lib/useSiteProgress";

import { SiteLive } from "./SiteLive";

type SiteInfo = components["schemas"]["SiteInfo"];

const { useSiteProgressMock, postMock } = vi.hoisted(() => ({
  useSiteProgressMock: vi.fn(),
  postMock: vi.fn(),
}));

vi.mock("@/lib/useSiteProgress", () => ({
  useSiteProgress: useSiteProgressMock,
}));
vi.mock("@/lib/api/client", () => ({
  api: { POST: postMock },
}));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), refresh: vi.fn() }),
}));

function siteInfo(overrides: Partial<SiteInfo> = {}): SiteInfo {
  return {
    host: "example.com",
    root_url: "https://example.com",
    status: "tracked",
    generation_state: "running",
    check_interval_s: 86400,
    next_check_at: "2026-07-20T00:00:00Z",
    current_version: null,
    last_check: null,
    enhancement: null,
    update: { state: "current" },
    ...overrides,
  };
}

function siteProgress(overrides: Partial<SiteProgress> = {}): SiteProgress {
  return {
    state: "running",
    phase: "crawling",
    counters: { discovered: 3, fetched: 0, described: 0, page_cap: 30 },
    outcome: { reason: null, degraded_reason: null },
    versionReady: false,
    updatedAt: null,
    reconnecting: false,
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("SiteLive", () => {
  it("shows the progress stepper while a run is active", () => {
    useSiteProgressMock.mockReturnValue(siteProgress({ state: "running", phase: "crawling" }));
    render(<SiteLive host="example.com" initialSite={siteInfo()} />);

    const steps = within(screen.getByRole("list"));
    expect(steps.getByText(progressStepCopy.crawling)).toBeInTheDocument();
    expect(screen.getByText("found 3 pages, fetching up to 30")).toBeInTheDocument();
  });

  it("explains a terminal failure and offers a working retry that resubmits the root url", async () => {
    useSiteProgressMock.mockReturnValue(
      siteProgress({
        state: "failed",
        phase: null,
        outcome: { reason: "internal", degraded_reason: null },
      }),
    );
    postMock.mockResolvedValue({
      data: { host: "example.com", action: "requeued" },
      response: { status: 202 },
    });
    const user = userEvent.setup();
    render(<SiteLive host="example.com" initialSite={siteInfo({ generation_state: "failed" })} />);

    expect(screen.getByText(jobFailureCopy.internal)).toBeInTheDocument();
    expect(screen.getByText(siteCopy.retryHint)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: siteCopy.retryLabel }));
    expect(postMock).toHaveBeenCalledWith("/api/sites", {
      body: { url: "https://example.com" },
    });
  });

  it("surfaces a failed resubmit inline through the mapped copy", async () => {
    useSiteProgressMock.mockReturnValue(
      siteProgress({
        state: "failed",
        phase: null,
        outcome: { reason: "internal", degraded_reason: null },
      }),
    );
    postMock.mockResolvedValue({
      error: { reason: "at_capacity" },
      response: { status: 503 },
    });
    const user = userEvent.setup();
    render(<SiteLive host="example.com" initialSite={siteInfo({ generation_state: "failed" })} />);

    await user.click(screen.getByRole("button", { name: siteCopy.retryLabel }));
    expect(await screen.findByText(submitErrorText("at_capacity"))).toBeInTheDocument();
  });

  it("restarts polling after a successful retry by remounting the live view", async () => {
    useSiteProgressMock.mockReturnValue(
      siteProgress({
        state: "failed",
        phase: null,
        outcome: { reason: "internal", degraded_reason: null },
      }),
    );
    postMock.mockResolvedValue({
      data: { host: "example.com", action: "requeued" },
      response: { status: 202 },
    });
    const user = userEvent.setup();
    render(<SiteLive host="example.com" initialSite={siteInfo({ generation_state: "failed" })} />);

    const callsBeforeRetry = useSiteProgressMock.mock.calls.length;
    await user.click(screen.getByRole("button", { name: siteCopy.retryLabel }));

    // The keyed remount instantiates the progress hook afresh, which is how the
    // poller starts over from a terminal state it had parked on.
    expect(useSiteProgressMock.mock.calls.length).toBeGreaterThan(callsBeforeRetry);
  });

  it("shows a quiet reconnecting hint while the poller is retrying", () => {
    useSiteProgressMock.mockReturnValue(
      siteProgress({ state: "running", phase: "crawling", reconnecting: true }),
    );
    render(<SiteLive host="example.com" initialSite={siteInfo()} />);

    expect(screen.getByText(siteCopy.reconnectingHint)).toBeInTheDocument();
  });

  it("distinguishes a robots policy denial from an infrastructure failure in the retry copy", () => {
    useSiteProgressMock.mockReturnValue(
      siteProgress({
        state: "failed",
        phase: null,
        outcome: { reason: "robots_disallowed", degraded_reason: null },
      }),
    );
    render(<SiteLive host="example.com" initialSite={siteInfo({ generation_state: "failed" })} />);

    expect(screen.getByText(jobFailureCopy.robots_disallowed)).toBeInTheDocument();
    expect(screen.getByText(siteCopy.retryHintPolicy)).toBeInTheDocument();
    expect(screen.queryByText(siteCopy.retryHint)).not.toBeInTheDocument();
  });

  it("shows the ready placeholder with the raw file link once a version is ready", () => {
    useSiteProgressMock.mockReturnValue(siteProgress({ versionReady: true }));
    render(<SiteLive host="example.com" initialSite={siteInfo()} />);

    expect(screen.getByText(siteCopy.readyHeading)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: siteCopy.readyLinkLabel })).toHaveAttribute(
      "href",
      "/api/sites/example.com/llms.txt",
    );
  });
});
