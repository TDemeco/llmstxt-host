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
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const host = decodeURIComponent(url.split("/api/sites/")[1] ?? "");
      const reply = replies[host] ?? { kind: "notFound" };
      if (reply.kind === "throw") throw new Error("network down");
      // A slow host trips the request timeout, which rejects with an AbortError.
      if (reply.kind === "abort") throw new DOMException("timed out", "AbortError");
      if (reply.kind === "notFound") return { ok: false, status: 404 };
      if (reply.kind === "error") return { ok: false, status: reply.status };
      return { ok: true, status: 200, json: async () => reply.site };
    }),
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Gallery", () => {
  it("renders a card for a host that resolves to a published site", async () => {
    stubFetch({ "react.dev": { kind: "ready", site: siteInfo("react.dev") } });

    render(await Gallery());

    expect(screen.getByText(galleryCopy.heading)).toBeInTheDocument();
    expect(screen.getByText("react.dev")).toBeInTheDocument();
  });

  it("points the card links at the site page and the hosted file", async () => {
    stubFetch({ "react.dev": { kind: "ready", site: siteInfo("react.dev") } });

    render(await Gallery());

    expect(
      screen.getByRole("link", { name: "View the site page for react.dev" }),
    ).toHaveAttribute("href", "/site/react.dev");
    expect(
      screen.getByRole("link", { name: "Open the llms.txt for react.dev" }),
    ).toHaveAttribute("href", "/react.dev/llms.txt");
  });

  it("skips a host that 404s or errors without dropping the others", async () => {
    stubFetch({
      "react.dev": { kind: "ready", site: siteInfo("react.dev") },
      "nextjs.org": { kind: "error", status: 500 },
      "vuejs.org": { kind: "throw" },
    });

    render(await Gallery());

    expect(screen.getByText("react.dev")).toBeInTheDocument();
    expect(screen.queryByText("nextjs.org")).toBeNull();
    expect(screen.queryByText("vuejs.org")).toBeNull();
  });

  it("skips a host whose fetch times out without dropping the others", async () => {
    stubFetch({
      "react.dev": { kind: "ready", site: siteInfo("react.dev") },
      "nextjs.org": { kind: "abort" },
    });

    render(await Gallery());

    expect(screen.getByText("react.dev")).toBeInTheDocument();
    expect(screen.queryByText("nextjs.org")).toBeNull();
  });

  it("skips a host that has no current version", async () => {
    stubFetch({
      "react.dev": { kind: "ready", site: siteInfo("react.dev") },
      "nextjs.org": {
        kind: "ready",
        site: siteInfo("nextjs.org", { current_version: null }),
      },
    });

    render(await Gallery());

    expect(screen.getByText("react.dev")).toBeInTheDocument();
    expect(screen.queryByText("nextjs.org")).toBeNull();
  });

  it("renders nothing when every host fails", async () => {
    stubFetch({});

    const { container } = render(await Gallery());

    expect(container).toBeEmptyDOMElement();
    expect(screen.queryByText(galleryCopy.heading)).toBeNull();
  });
});
