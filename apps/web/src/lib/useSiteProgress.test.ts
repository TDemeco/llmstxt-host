import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { components } from "@/lib/api/schema";

import { useSiteProgress } from "./useSiteProgress";

type ProgressResponse = components["schemas"]["ProgressResponse"];

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));

vi.mock("@/lib/api/client", () => ({
  api: { GET: getMock },
}));

function progress(overrides: Partial<ProgressResponse> = {}): { data: ProgressResponse } {
  return {
    data: {
      state: "running",
      phase: "crawling",
      counters: { discovered: 0, fetched: 0, described: 0, page_cap: 30 },
      outcome: { reason: null, degraded_reason: null },
      version_ready: false,
      updated_at: null,
      ...overrides,
    },
  };
}

// Move the fake clock forward and let any settled promises flush, all inside
// act so React state updates are applied without warnings.
async function tick(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function setVisibility(value: DocumentVisibilityState) {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    get: () => value,
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  setVisibility("visible");
});

afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
  setVisibility("visible");
});

describe("useSiteProgress", () => {
  it("polls once a second while the run is active", async () => {
    getMock.mockResolvedValue(progress({ state: "running" }));
    renderHook(() => useSiteProgress("example.com"));

    await tick(0);
    expect(getMock).toHaveBeenCalledTimes(1);
    expect(getMock).toHaveBeenCalledWith("/api/sites/{host}/progress", {
      params: { path: { host: "example.com" } },
      signal: expect.any(AbortSignal),
    });

    await tick(1000);
    expect(getMock).toHaveBeenCalledTimes(2);
    await tick(1000);
    expect(getMock).toHaveBeenCalledTimes(3);
  });

  it("stops polling once the run reaches a terminal state", async () => {
    getMock.mockResolvedValueOnce(progress({ state: "running" }));
    getMock.mockResolvedValue(progress({ state: "succeeded", phase: null }));
    const { result } = renderHook(() => useSiteProgress("example.com"));

    await tick(0);
    await tick(1000);
    expect(getMock).toHaveBeenCalledTimes(2);
    expect(result.current.state).toBe("succeeded");

    await tick(10000);
    expect(getMock).toHaveBeenCalledTimes(2);
  });

  it("keeps the last snapshot and flags reconnecting on a transient failure", async () => {
    getMock.mockResolvedValueOnce(progress({ state: "running", phase: "crawling" }));
    getMock.mockRejectedValueOnce(new Error("dropped"));
    getMock.mockResolvedValue(progress({ state: "running", phase: "crawling" }));
    const { result } = renderHook(() => useSiteProgress("example.com"));

    await tick(0);
    expect(result.current.state).toBe("running");
    expect(result.current.reconnecting).toBe(false);

    await tick(1000);
    expect(result.current.state).toBe("running");
    expect(result.current.reconnecting).toBe(true);

    await tick(1000);
    expect(result.current.reconnecting).toBe(false);
  });

  it("backs off after repeated failures but never waits longer than five seconds", async () => {
    const callTimes: number[] = [];
    let calls = 0;
    getMock.mockImplementation(() => {
      callTimes.push(Date.now());
      calls += 1;
      return calls === 1
        ? Promise.resolve(progress({ state: "running" }))
        : Promise.reject(new Error("down"));
    });
    renderHook(() => useSiteProgress("example.com"));

    await tick(0);
    await tick(60000);

    const gaps = callTimes.slice(1).map((time, i) => time - callTimes[i]);
    expect(gaps.length).toBeGreaterThan(4);
    expect(Math.max(...gaps)).toBeLessThanOrEqual(5000);
    expect(gaps[gaps.length - 1]).toBe(5000);
  });

  it("slows to five seconds while the tab is hidden and returns to one second when visible", async () => {
    getMock.mockResolvedValue(progress({ state: "running" }));
    renderHook(() => useSiteProgress("example.com"));

    await tick(0);
    await tick(1000);
    expect(getMock).toHaveBeenCalledTimes(2);

    setVisibility("hidden");
    document.dispatchEvent(new Event("visibilitychange"));

    await tick(4999);
    expect(getMock).toHaveBeenCalledTimes(2);
    await tick(1);
    expect(getMock).toHaveBeenCalledTimes(3);

    setVisibility("visible");
    document.dispatchEvent(new Event("visibilitychange"));

    await tick(999);
    expect(getMock).toHaveBeenCalledTimes(3);
    await tick(1);
    expect(getMock).toHaveBeenCalledTimes(4);
  });

  it("never has more than one request in flight when a response outlasts an interval", async () => {
    let pending = 0;
    let maxPending = 0;
    const resolvers: Array<(value: { data: ProgressResponse }) => void> = [];
    getMock.mockImplementation(() => {
      pending += 1;
      maxPending = Math.max(maxPending, pending);
      return new Promise<{ data: ProgressResponse }>((resolve) => {
        resolvers.push((value) => {
          pending -= 1;
          resolve(value);
        });
      });
    });
    renderHook(() => useSiteProgress("example.com"));

    await tick(0);
    expect(getMock).toHaveBeenCalledTimes(1);
    expect(pending).toBe(1);

    // A whole interval passes while the first request is still open: no second
    // request may start.
    await tick(5000);
    expect(getMock).toHaveBeenCalledTimes(1);

    resolvers[0](progress({ state: "running" }));
    await tick(1000);
    expect(getMock).toHaveBeenCalledTimes(2);
    expect(maxPending).toBe(1);
  });

  it("ignores a response that lands after unmount and cancels the timer", async () => {
    let resolve: (value: { data: ProgressResponse }) => void = () => {};
    getMock.mockImplementationOnce(
      () =>
        new Promise<{ data: ProgressResponse }>((r) => {
          resolve = r;
        }),
    );
    const { result, unmount } = renderHook(() => useSiteProgress("example.com"));

    await tick(0);
    expect(getMock).toHaveBeenCalledTimes(1);

    unmount();
    await act(async () => {
      resolve(progress({ state: "succeeded" }));
      await Promise.resolve();
    });

    expect(result.current.state).toBeNull();
    await tick(10000);
    expect(getMock).toHaveBeenCalledTimes(1);
  });
});
