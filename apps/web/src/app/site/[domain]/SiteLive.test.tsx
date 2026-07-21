import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { components } from "@/lib/api/schema";
import {
  checkCooldownText,
  checkNowCopy,
  failureCard,
  filePanelCopy,
  jobFailureCopy,
  pendingUpdateCopy,
  progressStepCopy,
  siteCopy,
  submitErrorText,
  thinContentCopy,
} from "@/lib/copy";
import type { SiteProgress } from "@/lib/useSiteProgress";

import { ReadyFileView, SiteLive } from "./SiteLive";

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

const fullEnhancement = {
  degraded_reasons: [],
  generated_at: "2026-07-18T12:01:00Z",
  pipeline_version: "pipe-2",
  source_crawl_started_at: "2026-07-18T12:00:00Z",
  state: "full",
} satisfies NonNullable<SiteInfo["enhancement"]>;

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

function versionInfo(overrides: Partial<VersionInfo> = {}): VersionInfo {
  return {
    number: 1,
    created_at: "2026-07-18T12:00:00Z",
    generator_version: "1.0.0",
    trigger: "submit",
    degraded_reason: null,
    thin_share: null,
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

// Renders the ready view for a site with a current version and its bytes on
// hand, so the check now control shows. Progress state is overridable so a test
// can hold the recheck mid run or land it on a terminal state.
async function renderReady(progress: Partial<SiteProgress> = {}) {
  const version = versionInfo();
  getMock.mockImplementation((path: string) => {
    if (path === "/api/sites/{host}") {
      return Promise.resolve({ data: siteInfo({ current_version: version }) });
    }
    return Promise.resolve({ data: "# Example llms" });
  });
  useSiteProgressMock.mockReturnValue(siteProgress({ versionReady: true, ...progress }));
  const view = render(<SiteLive host="example.com" initialSite={siteInfo()} />);
  expect(await screen.findByText("# Example llms")).toBeInTheDocument();
  return view;
}

// Repoints the progress mock at a new snapshot and re-renders, standing in for a
// live poll that lands a new state. The static mock never updates on its own, so
// a rerender is how the watcher sees a running to terminal transition.
function landProgress(view: ReturnType<typeof render>, progress: Partial<SiteProgress>) {
  useSiteProgressMock.mockReturnValue(siteProgress({ versionReady: true, ...progress }));
  view.rerender(<SiteLive host="example.com" initialSite={siteInfo()} />);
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

    expect(screen.getByText(failureCard.robots_disallowed.title)).toBeInTheDocument();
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
    const { container } = render(<SiteLive host="example.com" initialSite={siteInfo()} />);

    expect(await screen.findByText("# Example llms")).toBeInTheDocument();
    // The raw link is found by its stable path, since its accessible name is now
    // the visible URL rather than a fixed sentence.
    const rawLink = container.querySelector<HTMLAnchorElement>('a[href="/example.com/llms.txt"]');
    expect(rawLink).not.toBeNull();
    expect(rawLink).toHaveAccessibleName(filePanelCopy.rawLink("example.com"));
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

  it("offers a check now button on the ready view", async () => {
    await renderReady();
    expect(screen.getByRole("button", { name: checkNowCopy.button })).toBeInTheDocument();
  });

  it("renders the file and the check now button from server data without a fetch", () => {
    const version: VersionInfo = {
      number: 1,
      created_at: "2026-07-18T12:00:00Z",
      generator_version: "1.0.0",
      trigger: "submit",
      degraded_reason: null,
      thin_share: null,
    };
    render(
      <ReadyFileView
        host="example.com"
        initialSite={siteInfo({ current_version: version })}
        initialFileText="# Example llms"
      />,
    );

    // Seeded from the server props, so the file and its recheck button paint on
    // the first render and the load effect skips its fetch.
    expect(screen.getByText("# Example llms")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: checkNowCopy.button })).toBeInTheDocument();
    expect(getMock).not.toHaveBeenCalled();
  });

  it("posts to the check endpoint when the button is clicked", async () => {
    await renderReady();
    postMock.mockResolvedValue({
      data: { host: "example.com", action: "requeued" },
      response: { status: 202 },
    });
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: checkNowCopy.button }));
    expect(postMock).toHaveBeenCalledWith("/api/sites/{host}/check", {
      params: { path: { host: "example.com" } },
    });
  });

  it("shows a live checking line after a 202 without removing the file", async () => {
    await renderReady({ state: "running" });
    postMock.mockResolvedValue({
      data: { host: "example.com", action: "requeued" },
      response: { status: 202 },
    });
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: checkNowCopy.button }));
    expect(await screen.findByText(checkNowCopy.checking)).toBeInTheDocument();
    // The published file stays put while the recheck runs.
    expect(screen.getByText("# Example llms")).toBeInTheDocument();
  });

  it("confirms the check and refreshes the view once the run reaches a terminal state", async () => {
    await renderReady({ state: "succeeded" });
    postMock.mockResolvedValue({
      data: { host: "example.com", action: "requeued" },
      response: { status: 202 },
    });
    const callsBeforeCheck = getMock.mock.calls.length;
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: checkNowCopy.button }));
    expect(await screen.findByText(checkNowCopy.upToDate)).toBeInTheDocument();
    // A finished run re-runs the ready view's own fetches so a new version shows.
    await waitFor(() =>
      expect(getMock.mock.calls.length).toBeGreaterThan(callsBeforeCheck),
    );
  });

  it("holds the checking line while running, then confirms and refetches on success", async () => {
    const view = await renderReady({ state: "running" });
    postMock.mockResolvedValue({
      data: { host: "example.com", action: "requeued" },
      response: { status: 202 },
    });
    const callsBeforeCheck = getMock.mock.calls.length;
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: checkNowCopy.button }));

    // While the run is still going the live line shows, the file stays, and
    // nothing has confirmed or refetched yet.
    expect(await screen.findByText(checkNowCopy.checking)).toBeInTheDocument();
    expect(screen.getByText("# Example llms")).toBeInTheDocument();
    expect(screen.queryByText(checkNowCopy.upToDate)).not.toBeInTheDocument();
    expect(getMock.mock.calls.length).toBe(callsBeforeCheck);

    // The poller now lands on a terminal success. The watcher reads that as the
    // run finishing, so the confirmation shows and the ready view refetches.
    landProgress(view, { state: "succeeded" });
    expect(await screen.findByText(checkNowCopy.upToDate)).toBeInTheDocument();
    await waitFor(() =>
      expect(getMock.mock.calls.length).toBeGreaterThan(callsBeforeCheck),
    );
  });

  it("reports a failed recheck with its reason and never claims the file is up to date", async () => {
    await renderReady({
      state: "failed",
      outcome: { reason: "unreachable", degraded_reason: null },
    });
    postMock.mockResolvedValue({
      data: { host: "example.com", action: "requeued" },
      response: { status: 202 },
    });
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: checkNowCopy.button }));

    // A failed recheck shows its own reason text and skips the up to date
    // confirmation, since the file was not re-verified.
    expect(await screen.findByText(jobFailureCopy.unreachable)).toBeInTheDocument();
    expect(screen.queryByText(checkNowCopy.upToDate)).not.toBeInTheDocument();
  });

  it("shows the pending banner and drops the up to date line when a recheck opens a hold", async () => {
    const version: VersionInfo = {
      number: 1,
      created_at: "2026-07-18T12:00:00Z",
      generator_version: "1.0.0",
      trigger: "submit",
      degraded_reason: null,
      thin_share: null,
    };
    // The site reads current at first, then pending once the recheck lands,
    // standing in for a recheck that opens a hold.
    let update: SiteInfo["update"] = { state: "current" };
    getMock.mockImplementation((path: string) => {
      if (path === "/api/sites/{host}") {
        return Promise.resolve({ data: siteInfo({ current_version: version, update }) });
      }
      return Promise.resolve({ data: "# Example llms" });
    });
    useSiteProgressMock.mockReturnValue(siteProgress({ versionReady: true, state: "running" }));
    const view = render(<SiteLive host="example.com" initialSite={siteInfo()} />);
    expect(await screen.findByText("# Example llms")).toBeInTheDocument();

    postMock.mockResolvedValue({
      data: { host: "example.com", action: "requeued" },
      response: { status: 202 },
    });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: checkNowCopy.button }));

    // The recheck settles succeeded at the queue level, but the refetched site
    // now reports a held update. The banner reads that refreshed state, and the
    // completion line steps aside rather than claiming the file is up to date.
    update = {
      state: "pending",
      pending_since: "2026-07-19T10:00:00Z",
      next_retry_at: "2026-07-19T18:00:00Z",
    };
    landProgress(view, { state: "succeeded" });

    expect(await screen.findByText(pendingUpdateCopy.heading)).toBeInTheDocument();
    expect(screen.queryByText(checkNowCopy.upToDate)).not.toBeInTheDocument();
  });

  it("reports the cooldown in minutes read from the Retry-After header", async () => {
    await renderReady();
    postMock.mockResolvedValue({
      error: { reason: "check_cooldown", message: "too soon" },
      response: { status: 429, headers: new Headers({ "Retry-After": "120" }) },
    });
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: checkNowCopy.button }));
    // 120 seconds rounds up to two whole minutes.
    expect(await screen.findByText(checkCooldownText(2))).toBeInTheDocument();
    // A cooldown does not start the checking state.
    expect(screen.queryByText(checkNowCopy.checking)).not.toBeInTheDocument();
  });

  it("shows the rate limited message on a 429 rate_limited", async () => {
    await renderReady();
    postMock.mockResolvedValue({
      error: { reason: "rate_limited", message: "slow down" },
      response: { status: 429, headers: new Headers() },
    });
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: checkNowCopy.button }));
    expect(await screen.findByText(checkNowCopy.rateLimited)).toBeInTheDocument();
  });

  it("falls back to a generic message on any other refusal", async () => {
    await renderReady();
    postMock.mockResolvedValue({
      error: { reason: "queue_unavailable", message: "no queue" },
      response: { status: 503, headers: new Headers() },
    });
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: checkNowCopy.button }));
    expect(await screen.findByText(checkNowCopy.generic)).toBeInTheDocument();
  });

  it("explains a fully enhanced file from a thin source", () => {
    const version = versionInfo({ thin_share: 0.8 });
    render(
      <ReadyFileView
        host="example.com"
        initialSite={siteInfo({
          current_version: version,
          enhancement: fullEnhancement,
        })}
        initialFileText="# Docs"
      />,
    );

    expect(screen.getByText(thinContentCopy.fullBody)).toBeInTheDocument();
  });

  it("keeps the conservative warning when enhancement data is absent", () => {
    const version = versionInfo({ thin_share: 0.8 });
    render(
      <ReadyFileView
        host="example.com"
        initialSite={siteInfo({ current_version: version, enhancement: null })}
        initialFileText="# Docs"
      />,
    );

    expect(screen.getByText(thinContentCopy.limitedBody)).toBeInTheDocument();
  });

  it("hides the thin source notice at the threshold", () => {
    const version = versionInfo({ thin_share: 0.5 });
    render(
      <ReadyFileView
        host="example.com"
        initialSite={siteInfo({
          current_version: version,
          enhancement: fullEnhancement,
        })}
        initialFileText="# Docs"
      />,
    );

    expect(screen.queryByText(thinContentCopy.heading)).not.toBeInTheDocument();
  });
});
