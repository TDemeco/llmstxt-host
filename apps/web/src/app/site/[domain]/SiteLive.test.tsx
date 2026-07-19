import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { filePanelCopy } from "@/lib/copy";
import type { components } from "@/lib/api/schema";
import { jobFailureCopy, progressStepCopy, siteCopy, submitErrorText } from "@/lib/copy";
import type { SiteProgress } from "@/lib/useSiteProgress";

import { SiteLive } from "./SiteLive";

type SiteInfo = components["schemas"]["SiteInfo"];
type VersionInfo = components["schemas"]["VersionInfo"];

const { useSiteProgressMock, postMock, getMock } = vi.hoisted(() => ({
  useSiteProgressMock: vi.fn(),
  postMock: vi.fn(),
  getMock: vi.fn(),
}));

vi.mock("@/lib/useSiteProgress", () => ({
  useSiteProgress: useSiteProgressMock,
}));
vi.mock("@/lib/api/client", () => ({
  api: { POST: postMock, GET: getMock },
}));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), refresh: vi.fn() }),
}));
// The two version blocks fetch their own data in an effect. Stand them in with
// markers so this test stays about the ready path, not their internals.
vi.mock("@/components/CuratedSections", () => ({
  CuratedSections: ({ number }: { number: number }) => (
    <div data-testid="curated">curated {number}</div>
  ),
}));
vi.mock("@/components/VersionTimeline", () => ({
  VersionTimeline: ({ host }: { host: string }) => <div data-testid="timeline">timeline {host}</div>,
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
    expect(screen.getByText("fetched 0 of 3 pages found")).toBeInTheDocument();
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

  it("fetches the file and renders the panel once a version is ready", async () => {
    const version: VersionInfo = {
      number: 1,
      created_at: "2026-07-18T12:00:00Z",
      generator_version: "1.0.0",
      trigger: "submit",
      degraded_reason: null,
      thin_share: null,
    };
    getMock.mockImplementation((path: string) => {
      if (path === "/api/sites/{host}") {
        return Promise.resolve({ data: siteInfo({ current_version: version }) });
      }
      return Promise.resolve({ data: "# Example llms" });
    });
    useSiteProgressMock.mockReturnValue(siteProgress({ versionReady: true }));
    render(<SiteLive host="example.com" initialSite={siteInfo()} />);

    expect(await screen.findByText("# Example llms")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: filePanelCopy.rawLinkLabel })).toHaveAttribute(
      "href",
      "/example.com/llms.txt",
    );
    // The curated list and the timeline render below the panel.
    expect(screen.getByTestId("curated")).toBeInTheDocument();
    expect(screen.getByTestId("timeline")).toBeInTheDocument();
    // The displayed bytes come from the pinned route for that version, read as
    // text so openapi-fetch does not try to JSON.parse the Markdown.
    expect(getMock).toHaveBeenCalledWith("/api/sites/{host}/versions/{number}/llms.txt", {
      params: { path: { host: "example.com", number: 1 } },
      parseAs: "text",
    });
  });
});
