import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { components } from "@/lib/api/schema";
import { galleryCopy } from "@/lib/copy";

import { Gallery } from "./Gallery";

type SiteInfo = components["schemas"]["SiteInfo"];
type VersionInfo = components["schemas"]["VersionInfo"];

// Gallery reads the origin off the server module, which pulls in "server-only".
// Stub the module so the test runs outside a request, matching the site page test.
vi.mock("@/lib/api/server", () => ({ apiOrigin: "http://api.test" }));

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

function siteInfo(host: string, overrides: Partial<SiteInfo> = {}): SiteInfo {
  return {
    host,
    root_url: `https://${host}`,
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

// One place to describe how each host responds. A missing entry is a 404.
type HostReply =
  | { kind: "ready"; site: SiteInfo }
  | { kind: "notFound" }
  | { kind: "error"; status: number }
  | { kind: "throw" }
  | { kind: "abort" };

function stubFetch(replies: Record<string, HostReply>) {
  const fetchMock = vi.fn(async (url: string) => {
    const host = decodeURIComponent(url.split("/api/sites/")[1] ?? "");
    const reply = replies[host] ?? { kind: "notFound" };
    if (reply.kind === "throw") throw new Error("network down");
    // A slow host trips the request timeout, which rejects with an AbortError.
    if (reply.kind === "abort") throw new DOMException("timed out", "AbortError");
    if (reply.kind === "notFound") return { ok: false, status: 404 };
    if (reply.kind === "error") return { ok: false, status: reply.status };
    return { ok: true, status: 200, json: async () => reply.site };
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

// The exact hosts and order the gallery ships, and hosts that were dropped and
// must never be requested again.
const GALLERY_HOSTS = [
  "developer.mozilla.org",
  "nextjs.org",
  "angular.dev",
  "tc39.es",
  "www.mkdocs.org",
  "virtis.app",
];

const REMOVED_HOSTS = [
  "kubernetes.io",
  "www.wikipedia.org",
  "react.dev",
  "vuejs.org",
  "docs.python.org",
  "en.wikipedia.org",
  "example.com",
];

function requestedHosts(fetchMock: ReturnType<typeof stubFetch>): string[] {
  return fetchMock.mock.calls.map(([url]) =>
    decodeURIComponent(String(url).split("/api/sites/")[1] ?? ""),
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Gallery", () => {
  it("requests every configured host in order and renders exactly six cards", async () => {
    const replies: Record<string, HostReply> = {};
    for (const host of GALLERY_HOSTS) {
      replies[host] = { kind: "ready", site: siteInfo(host) };
    }
    const fetchMock = stubFetch(replies);

    render(await Gallery());

    const requested = requestedHosts(fetchMock);
    expect(requested).toEqual(GALLERY_HOSTS);
    for (const removed of REMOVED_HOSTS) {
      expect(requested).not.toContain(removed);
    }

    const cardLinks = screen
      .getAllByRole("link", { name: /^View the site page for / })
      .map((link) => link.getAttribute("href"));
    expect(cardLinks).toHaveLength(6);
    expect(cardLinks).toEqual(GALLERY_HOSTS.map((host) => `/site/${host}`));
  });

  it("renders a card for a host that resolves to a published site", async () => {
    stubFetch({ "developer.mozilla.org": { kind: "ready", site: siteInfo("developer.mozilla.org") } });

    render(await Gallery());

    expect(screen.getByText(galleryCopy.heading)).toBeInTheDocument();
    expect(screen.getByText("developer.mozilla.org")).toBeInTheDocument();
  });

  it("points the card links at the site page and the hosted file", async () => {
    stubFetch({ "developer.mozilla.org": { kind: "ready", site: siteInfo("developer.mozilla.org") } });

    render(await Gallery());

    expect(
      screen.getByRole("link", { name: "View the site page for developer.mozilla.org" }),
    ).toHaveAttribute("href", "/site/developer.mozilla.org");
    expect(
      screen.getByRole("link", { name: "Open the llms.txt for developer.mozilla.org" }),
    ).toHaveAttribute("href", "/developer.mozilla.org/llms.txt");
  });

  it("skips a host that 404s or errors without dropping the others", async () => {
    stubFetch({
      "developer.mozilla.org": { kind: "ready", site: siteInfo("developer.mozilla.org") },
      "angular.dev": { kind: "error", status: 500 },
      "tc39.es": { kind: "throw" },
    });

    render(await Gallery());

    expect(screen.getByText("developer.mozilla.org")).toBeInTheDocument();
    expect(screen.queryByText("angular.dev")).toBeNull();
    expect(screen.queryByText("tc39.es")).toBeNull();
  });

  it("isolates an aborted fetch without dropping the others", async () => {
    stubFetch({
      "developer.mozilla.org": { kind: "ready", site: siteInfo("developer.mozilla.org") },
      "nextjs.org": { kind: "abort" },
    });

    render(await Gallery());

    expect(screen.getByText("developer.mozilla.org")).toBeInTheDocument();
    expect(screen.queryByText("nextjs.org")).toBeNull();
  });

  it("skips a host that has no current version", async () => {
    stubFetch({
      "developer.mozilla.org": { kind: "ready", site: siteInfo("developer.mozilla.org") },
      "nextjs.org": {
        kind: "ready",
        site: siteInfo("nextjs.org", { current_version: null }),
      },
    });

    render(await Gallery());

    expect(screen.getByText("developer.mozilla.org")).toBeInTheDocument();
    expect(screen.queryByText("nextjs.org")).toBeNull();
  });

  it("renders nothing when every host fails", async () => {
    stubFetch({});

    const { container } = render(await Gallery());

    expect(container).toBeEmptyDOMElement();
    expect(screen.queryByText(galleryCopy.heading)).toBeNull();
  });
});
