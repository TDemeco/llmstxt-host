import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { components } from "@/lib/api/schema";
import { degradedCopy, filePanelCopy, siteCopy } from "@/lib/copy";

import SitePage from "./page";

type SiteInfo = components["schemas"]["SiteInfo"];
type VersionInfo = components["schemas"]["VersionInfo"];

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));

vi.mock("@/lib/api/server", () => ({ serverApi: { GET: getMock } }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock("@/lib/api/client", () => ({ api: { GET: vi.fn(), POST: vi.fn() } }));

function versionInfo(overrides: Partial<VersionInfo> = {}): VersionInfo {
  return {
    number: 1,
    created_at: "2026-07-18T12:00:00Z",
    generator_version: "1.0.0",
    trigger: "submit",
    degraded_reason: null,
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

function pageProps(domain: string) {
  return {
    params: Promise.resolve({ domain }),
    searchParams: Promise.resolve({}),
  };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("SitePage", () => {
  it("renders the file panel with a degraded banner for a published site", async () => {
    getMock.mockImplementation((path: string) => {
      if (path === "/api/sites/{host}") {
        return Promise.resolve({
          data: siteInfo({ current_version: versionInfo({ degraded_reason: "partial_crawl" }) }),
          response: { status: 200 },
        });
      }
      return Promise.resolve({ data: "# Example\n\n> summary\n", response: { status: 200 } });
    });

    render(await SitePage(pageProps("example.com")));

    expect(screen.getByText(degradedCopy.partial_crawl)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: filePanelCopy.rawLinkLabel })).toHaveAttribute(
      "href",
      "/api/sites/example.com/llms.txt",
    );
    // The raw text is served as text/plain, so it must be read as text or
    // openapi-fetch would try to JSON.parse the Markdown.
    expect(getMock).toHaveBeenCalledWith("/api/sites/{host}/llms.txt", {
      params: { path: { host: "example.com" } },
      parseAs: "text",
    });
  });

  it("falls back to the raw link when the file text comes back empty", async () => {
    getMock.mockImplementation((path: string) => {
      if (path === "/api/sites/{host}") {
        return Promise.resolve({ data: siteInfo(), response: { status: 200 } });
      }
      return Promise.resolve({ data: null, response: { status: 502 } });
    });

    const { container } = render(await SitePage(pageProps("example.com")));

    expect(screen.getByText(siteCopy.readyBody)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: siteCopy.readyLinkLabel })).toHaveAttribute(
      "href",
      "/api/sites/example.com/llms.txt",
    );
    // No empty panel: without file text there is nothing to copy or download.
    expect(container.querySelector("pre")).toBeNull();
  });

  it("turns a 404 into a funnel with a prefilled submit form", async () => {
    getMock.mockResolvedValue({ data: null, response: { status: 404 } });

    render(await SitePage(pageProps("missing.example")));

    expect(screen.getByText(siteCopy.notFoundHeading)).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveValue("missing.example");
  });

  it("brackets an IPv6 host when prefilling the funnel form", async () => {
    getMock.mockResolvedValue({ data: null, response: { status: 404 } });

    render(await SitePage(pageProps("2001:db8::1")));

    expect(screen.getByRole("textbox")).toHaveValue("[2001:db8::1]");
  });
});
