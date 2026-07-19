import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";

import { removalCopy } from "@/lib/copy";

import RemovalPage from "./page";

afterEach(() => {
  cleanup();
});

test("removal page states the manual process and shows no form", () => {
  render(<RemovalPage />);
  expect(screen.getByText(removalCopy.heading)).toBeInTheDocument();
  expect(screen.getByText(removalCopy.howTo.intro)).toBeInTheDocument();
  expect(document.querySelector("form")).toBeNull();
  expect(document.querySelector("button")).toBeNull();
});
