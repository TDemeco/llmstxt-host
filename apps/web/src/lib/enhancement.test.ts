import { describe, expect, it } from "vitest";

import { readEnhancement } from "./enhancement";

describe("readEnhancement", () => {
  it("returns the typed state when the enhancement field is present", () => {
    expect(readEnhancement({ enhancement: { state: "partial" } })).toEqual({ state: "partial" });
    expect(readEnhancement({ enhancement: { state: "none" } })).toEqual({ state: "none" });
    expect(readEnhancement({ enhancement: { state: "full" } })).toEqual({ state: "full" });
  });

  it("returns null when the enhancement field is absent", () => {
    expect(readEnhancement({ host: "example.com" })).toBeNull();
    expect(readEnhancement({ enhancement: null })).toBeNull();
  });

  it("returns null when the state is missing or not a known value", () => {
    expect(readEnhancement({ enhancement: {} })).toBeNull();
    expect(readEnhancement({ enhancement: { state: "weird" } })).toBeNull();
    expect(readEnhancement({ enhancement: { state: 3 } })).toBeNull();
  });

  it("returns null for a null or undefined site", () => {
    expect(readEnhancement(null)).toBeNull();
    expect(readEnhancement(undefined)).toBeNull();
  });
});
