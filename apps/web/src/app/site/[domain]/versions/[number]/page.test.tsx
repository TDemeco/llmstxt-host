import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { VersionDetailResponse } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { changeSummaryCopy, filePanelCopy, historicalCopy, siteCopy } from "@/lib/copy";

import VersionPage from "./page";

type SiteInfo = components["schemas"]["SiteInfo"];
type VersionInfo = components["schemas"]["VersionInfo"];

const { getMock, redirectMock, notFoundMock } = vi.hoisted(() => ({
  getMock: vi.fn(),
  redirectMock: vi.fn((url: string) => {
    // The real redirect halts rendering by throwing, so mirror that here.
    throw new Error(`REDIRECT:${url}`);
  }),
  notFoundMock: vi.fn(() => {
    throw new Error("NEXT_NOT_FOUND");
  }),
}));

vi.mock("@/lib/api/server", () => ({ serverApi: { GET: getMock } }));
vi.mock("@/lib/api/client", () => ({ api: { GET: vi.fn(), POST: vi.fn() } }));
vi.mock("next/navigation", () => ({
  redirect: redirectMock,
  notFound: notFoundMock,
  useRouter: () => ({ push: vi.fn(), refresh: vi.fn() }),
}));
// The curated list and the diff fetch their own data in an effect. Stand them in
// with markers so this stays about the route composition, not their internals.
vi.mock("@/components/CuratedSections", () => ({
  CuratedSections: ({ number }: { number: number }) => (
    <div data-testid="curated">curated {number}</div>
  ),
}));
vi.mock("@/components/DiffPanel", () => ({
  DiffPanel: ({ number }: { number: number }) => <div data-testid="diff">diff {number}</div>,
}));

function versionInfo(overrides: Partial<VersionInfo> = {}): VersionInfo {
  return {
    number: 3,
    created_at: "2026-07-18T12:00:00Z",
    generator_version: "1.0.0",
    trigger: "scheduled",
    degraded_reason: null,
    thin_share: null,
    ...overrides,
  };
}

function siteInfo(overrides: Partial<SiteInfo> = {}): SiteInfo {
  return {
    host: "example.com",
    root_url: "https://example.com",
    status: "tracked",
    generation_state: "ready",
    check_interval_s: 86400,
    next_check_at: "2026-07-20T00:00:00Z",
    current_version: versionInfo(),
    last_check: null,
    enhancement: null,
    update: { state: "current" },
    ...overrides,
  };
}

function versionDetail(
  overrides: Partial<VersionDetailResponse> = {},
): VersionDetailResponse {
  return {
    number: 2,
    created_at: "2026-07-17T12:00:00Z",
    trigger: "scheduled",
    generator_version: "1.0.0",
    degraded_reason: null,
    is_current: false,
    change_summary: null,
    site_name: "Example Docs",
    summary: "A short summary.",
    sections: [],
    ...overrides,
  };
}

function pageProps(domain: string, number: string) {
  return { params: Promise.resolve({ domain, number }) };
}

type Payload = { data: unknown; status: number };

// Answer the three server fetches by path with the given payloads, defaulting an
// absent one to a 200 with no body.
function mockRoute(payloads: { site?: Payload; detail?: Payload; file?: Payload }) {
  getMock.mockImplementation((path: string) => {
    if (path === "/api/sites/{host}") {
      return Promise.resolve({
        data: payloads.site?.data ?? null,
        response: { status: payloads.site?.status ?? 200 },
      });
    }
    if (path === "/api/sites/{host}/versions/{number}") {
      return Promise.resolve({
        data: payloads.detail?.data ?? null,
        response: { status: payloads.detail?.status ?? 200 },
      });
    }
    return Promise.resolve({
      data: payloads.file?.data ?? null,
      response: { status: payloads.file?.status ?? 200 },
    });
  });
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("VersionPage", () => {
  it("banners the historical version and renders the file block for that version", async () => {
    mockRoute({
      site: { data: siteInfo({ current_version: versionInfo({ number: 3 }) }), status: 200 },
      detail: { data: versionDetail({ number: 2, created_at: "2026-07-17T12:00:00Z" }), status: 200 },
      file: { data: "# Example v2\n", status: 200 },
    });

    render(await VersionPage(pageProps("example.com", "2")));

    expect(
      screen.getByText(historicalCopy.banner(2, "2026-07-17T12:00:00Z")),
    ).toBeInTheDocument();
    // The banner states the historical fact and names no current version number.
    expect(screen.queryByText(/Current version is/)).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: historicalCopy.backToCurrent })).toHaveAttribute(
      "href",
      "/site/example.com",
    );
    // The raw link points at that version's own api route, not the one shaped
    // like the domain.
    expect(screen.getByRole("link", { name: filePanelCopy.rawLinkLabel })).toHaveAttribute(
      "href",
      "/api/sites/example.com/versions/2/llms.txt",
    );
    // The pinned bytes for that version render in the file block.
    expect(screen.getByText("# Example v2")).toBeInTheDocument();
    // Provenance and the removal link carry the same labeling as the current file.
    expect(screen.getByText(filePanelCopy.provenance, { exact: false })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: filePanelCopy.removalLinkLabel })).toHaveAttribute(
      "href",
      "/removal",
    );
    // The curated list and the diff panel compose below the file.
    expect(screen.getByTestId("curated")).toBeInTheDocument();
    expect(screen.getByTestId("diff")).toBeInTheDocument();
  });

  it("places the change summary between the historical file and supporting details", async () => {
    mockRoute({
      site: { data: siteInfo({ current_version: versionInfo({ number: 3 }) }), status: 200 },
      detail: {
        data: versionDetail({
          number: 2,
          change_summary: {
            schema: 1,
            entries_added: {
              count: 1,
              urls: ["https://example.com/new-page"],
            },
          },
        }),
        status: 200,
      },
      file: { data: "# Example v2\n", status: 200 },
    });

    render(await VersionPage(pageProps("example.com", "2")));

    const summary = screen.getByRole("region", { name: changeSummaryCopy.regionLabel });
    expect(within(summary).getByText("1 page added")).toBeInTheDocument();
    expect(summary.previousElementSibling).toContainElement(screen.getByText("# Example v2"));
    expect(summary.nextElementSibling).toBe(screen.getByTestId("curated"));
    expect(screen.getByTestId("curated").nextElementSibling).toBe(screen.getByTestId("diff"));
  });

  it("names no current version number in the banner, whatever the site fetch reports as current", async () => {
    // The site snapshot and the version detail are separate fetches, so any
    // current number named here could already be stale by the time it renders.
    // The site reports 4 as current, and the banner still states only the fact of
    // this past version, pointing at the current one through its link instead.
    mockRoute({
      site: { data: siteInfo({ current_version: versionInfo({ number: 4 }) }), status: 200 },
      detail: { data: versionDetail({ number: 2, is_current: false }), status: 200 },
      file: { data: "# Example v2\n", status: 200 },
    });

    render(await VersionPage(pageProps("example.com", "2")));

    expect(
      screen.getByText(historicalCopy.banner(2, "2026-07-17T12:00:00Z")),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Current version is/)).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: historicalCopy.backToCurrent })).toHaveAttribute(
      "href",
      "/site/example.com",
    );
  });

  it("funnels an untracked host to the prefilled submit form", async () => {
    mockRoute({ site: { data: null, status: 404 } });

    render(await VersionPage(pageProps("missing.example", "2")));

    expect(screen.getByText(siteCopy.notFoundHeading)).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveValue("missing.example");
    expect(notFoundMock).not.toHaveBeenCalled();
  });

  it("enters the not-found boundary for a missing version under a tracked host", async () => {
    mockRoute({
      site: { data: siteInfo(), status: 200 },
      detail: { data: null, status: 404 },
    });

    await expect(VersionPage(pageProps("example.com", "2"))).rejects.toThrow(
      "NEXT_NOT_FOUND",
    );
    expect(notFoundMock).toHaveBeenCalledOnce();
    expect(getMock).toHaveBeenCalledTimes(2);
  });

  it("enters the not-found boundary for a non-positive or invalid version segment", async () => {
    for (const value of ["abc", "0", "-1", "9007199254740992"]) {
      await expect(VersionPage(pageProps("example.com", value))).rejects.toThrow(
        "NEXT_NOT_FOUND",
      );
    }
    expect(notFoundMock).toHaveBeenCalledTimes(4);
    expect(getMock).not.toHaveBeenCalled();
  });

  it("redirects to the current site page when the requested version is current", async () => {
    mockRoute({
      site: { data: siteInfo({ current_version: versionInfo({ number: 2 }) }), status: 200 },
      detail: { data: versionDetail({ number: 2, is_current: true }), status: 200 },
    });

    await expect(VersionPage(pageProps("example.com", "2"))).rejects.toThrow(
      "REDIRECT:/site/example.com",
    );
    expect(redirectMock).toHaveBeenCalledWith("/site/example.com");
    expect(notFoundMock).not.toHaveBeenCalled();
  });

  it("throws so the error boundary catches a 5xx on the site fetch", async () => {
    mockRoute({ site: { data: null, status: 500 } });

    await expect(VersionPage(pageProps("example.com", "2"))).rejects.toThrow();
    expect(notFoundMock).not.toHaveBeenCalled();
  });

  it("throws so the error boundary catches a 5xx on the version fetch", async () => {
    mockRoute({
      site: { data: siteInfo(), status: 200 },
      detail: { data: null, status: 500 },
    });

    await expect(VersionPage(pageProps("example.com", "2"))).rejects.toThrow();
    expect(notFoundMock).not.toHaveBeenCalled();
  });

  it("throws when the historical file response has no string body", async () => {
    mockRoute({
      site: { data: siteInfo(), status: 200 },
      detail: { data: versionDetail(), status: 200 },
      file: { data: null, status: 200 },
    });

    await expect(VersionPage(pageProps("example.com", "2"))).rejects.toThrow();
    expect(notFoundMock).not.toHaveBeenCalled();
  });
});
