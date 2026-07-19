import { describe, expect, it } from "vitest";

import { normalizeUrl, routeForSubmit } from "./submit";

describe("normalizeUrl", () => {
  it("trims surrounding whitespace", () => {
    expect(normalizeUrl("  example.com  ")).toBe("https://example.com");
  });
  it("prepends https when the address has no scheme", () => {
    expect(normalizeUrl("example.com")).toBe("https://example.com");
  });
  it("leaves an explicit https scheme alone", () => {
    expect(normalizeUrl("https://example.com")).toBe("https://example.com");
  });
  it("leaves an explicit http scheme alone", () => {
    expect(normalizeUrl("http://example.com")).toBe("http://example.com");
  });
  it("leaves an uppercase scheme alone", () => {
    expect(normalizeUrl("HTTPS://x.com")).toBe("HTTPS://x.com");
  });
  it("leaves a dotless bare scheme alone so the API reports its real reason", () => {
    expect(normalizeUrl("mailto:a@b.com")).toBe("mailto:a@b.com");
    expect(normalizeUrl("ftp:host")).toBe("ftp:host");
  });
  it("treats a dotted host with a port as schemeless and prepends https", () => {
    expect(normalizeUrl("example.com:8080/docs")).toBe("https://example.com:8080/docs");
  });
  it("prepends https to a scheme-relative address, matching the API", () => {
    expect(normalizeUrl("//example.com")).toBe("https:////example.com");
  });
  it("leaves an empty value after trimming unchanged", () => {
    expect(normalizeUrl("   ")).toBe("https://");
  });
});

describe("routeForSubmit", () => {
  it("sends a freshly created site to its page with a run active", () => {
    expect(routeForSubmit(201, "created", "example.com")).toEqual({
      href: "/site/example.com",
    });
  });
  it("sends a requeued site to its page with a run active", () => {
    expect(routeForSubmit(202, "requeued", "example.com")).toEqual({
      href: "/site/example.com",
    });
  });
  it("flags an already tracked site so the page can explain it", () => {
    expect(routeForSubmit(200, "tracked", "example.com")).toEqual({
      href: "/site/example.com?tracked=1",
    });
  });
  it("sends a site that is already running to its live page", () => {
    expect(routeForSubmit(200, "in_progress", "example.com")).toEqual({
      href: "/site/example.com",
    });
  });
});
