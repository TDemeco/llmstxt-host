import { describe, expect, it } from "vitest";

import {
  degradedCopy,
  degradedText,
  enhancementCopy,
  jobFailureCopy,
  jobFailureText,
  submitErrorCopy,
  submitErrorText,
} from "./copy";

describe("submit error copy", () => {
  const reasons = [
    "invalid_url",
    "unsupported_scheme",
    "userinfo",
    "forbidden_port",
    "blocked_address",
    "upstream_unreachable",
    "root_error",
    "probe_timeout",
    "at_capacity",
    "queue_unavailable",
  ] as const;
  it.each(reasons)("has one human sentence for %s", (reason) => {
    expect(submitErrorCopy[reason]).toMatch(/\S/);
  });
  it("falls back to a generic sentence for an unknown reason", () => {
    expect(submitErrorText("some_new_reason")).toMatch(/\S/);
  });
  it("uses the mapped sentence for a known reason", () => {
    expect(submitErrorText("invalid_url")).toBe(submitErrorCopy.invalid_url);
  });
});

describe("job failure copy", () => {
  const reasons = [
    "unreachable",
    "robots_disallowed",
    "no_html",
    "timeout_budget",
    "render_invalid",
    "identity_drift",
    "internal",
    "robots_server_error",
    "robots_unreachable",
    "partial_crawl",
  ] as const;
  it.each(reasons)("has one human sentence for %s", (reason) => {
    expect(jobFailureCopy[reason]).toMatch(/\S/);
  });
  it("keeps a robots policy denial distinct from robots infrastructure failure", () => {
    expect(jobFailureCopy.robots_disallowed).not.toBe(jobFailureCopy.robots_server_error);
    expect(jobFailureCopy.robots_disallowed).not.toBe(jobFailureCopy.robots_unreachable);
  });
  it("falls back to a generic sentence for an unknown reason", () => {
    expect(jobFailureText("some_new_reason")).toMatch(/\S/);
  });
  it("uses the mapped sentence for a known reason", () => {
    expect(jobFailureText("no_html")).toBe(jobFailureCopy.no_html);
  });
});

describe("degraded copy", () => {
  const reasons = ["partial_crawl", "truncated_content", "llm_failed", "budget_hit"] as const;
  it.each(reasons)("has one human sentence for %s", (reason) => {
    expect(degradedCopy[reason]).toMatch(/\S/);
  });
  it("falls back to a generic sentence for an unknown reason", () => {
    expect(degradedText("some_new_reason")).toMatch(/\S/);
  });
  it("uses the mapped sentence for a known reason", () => {
    expect(degradedText("budget_hit")).toBe(degradedCopy.budget_hit);
  });
});

describe("enhancement copy", () => {
  it("has distinct sentences for partial and none", () => {
    expect(enhancementCopy.partial).toMatch(/\S/);
    expect(enhancementCopy.none).toMatch(/\S/);
    expect(enhancementCopy.partial).not.toBe(enhancementCopy.none);
  });
  it("renders nothing for a fully enhanced file", () => {
    expect(enhancementCopy.full).toBe("");
  });
});
