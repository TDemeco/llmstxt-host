import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import type { components } from "@/lib/api/schema";
import { progressStepCopy, progressWorkingText } from "@/lib/copy";

import { ProgressStepper } from "./ProgressStepper";

type Counters = components["schemas"]["ProgressCounters"];

function counters(overrides: Partial<Counters> = {}): Counters {
  return { discovered: 0, fetched: 0, described: 0, page_cap: 30, ...overrides };
}

// The step labels live in the ordered list. The live region mirrors the current
// label for screen readers, so step assertions look inside the list to avoid
// matching that announcement too.
function steps() {
  return within(screen.getByRole("list"));
}

afterEach(cleanup);

describe("ProgressStepper", () => {
  it("shows the phase steps with the crawl count as pages are found", () => {
    render(
      <ProgressStepper
        state="running"
        phase="crawling"
        counters={counters({ discovered: 12, page_cap: 30 })}
      />,
    );

    expect(steps().getByText(progressStepCopy.submitted)).toBeInTheDocument();
    expect(steps().getByText(progressStepCopy.crawling)).toBeInTheDocument();
    expect(steps().getByText(progressStepCopy.assembling)).toBeInTheDocument();
    expect(steps().getByText(progressStepCopy.done)).toBeInTheDocument();
    expect(screen.getByText("found 12 pages, fetching up to 30")).toBeInTheDocument();
  });

  it("says page in the singular when exactly one is found", () => {
    render(
      <ProgressStepper
        state="running"
        phase="crawling"
        counters={counters({ discovered: 1, page_cap: 30 })}
      />,
    );

    expect(screen.getByText("found 1 page, fetching up to 30")).toBeInTheDocument();
  });

  it("tolerates the discovered count exceeding the page cap", () => {
    render(
      <ProgressStepper
        state="running"
        phase="crawling"
        counters={counters({ discovered: 50, page_cap: 30 })}
      />,
    );

    expect(screen.getByText("found 50 pages, fetching up to 30")).toBeInTheDocument();
  });

  it("drops the cap clause when the page cap is not known yet", () => {
    render(
      <ProgressStepper
        state="running"
        phase="crawling"
        counters={counters({ discovered: 5, page_cap: null })}
      />,
    );

    expect(screen.getByText("found 5 pages")).toBeInTheDocument();
    expect(screen.queryByText(/fetching up to/)).not.toBeInTheDocument();
  });

  it("omits the describe step without a describe signal", () => {
    render(
      <ProgressStepper
        state="running"
        phase="assembling"
        counters={counters({ discovered: 20, described: 0 })}
      />,
    );

    expect(steps().queryByText(progressStepCopy.describing)).not.toBeInTheDocument();
    expect(steps().getByText(progressStepCopy.assembling)).toBeInTheDocument();
  });

  it("shows the describe step while the describe phase is reported", () => {
    render(
      <ProgressStepper
        state="running"
        phase="describing"
        counters={counters({ described: 0 })}
      />,
    );

    expect(steps().getByText(progressStepCopy.describing)).toBeInTheDocument();
  });

  it("keeps the describe step once shown even when the count stays at zero", () => {
    const { rerender } = render(
      <ProgressStepper
        state="running"
        phase="describing"
        counters={counters({ described: 0 })}
      />,
    );

    expect(steps().getByText(progressStepCopy.describing)).toBeInTheDocument();

    // Every description attempt failed, so the phase moves on with a zero count.
    // The step still belongs to this run, so it must not vanish mid run.
    rerender(
      <ProgressStepper
        state="running"
        phase="assembling"
        counters={counters({ described: 0 })}
      />,
    );

    expect(steps().getByText(progressStepCopy.describing)).toBeInTheDocument();
  });

  it("does not grow a describe step on a run that reaches assembling without one", () => {
    render(
      <ProgressStepper
        state="running"
        phase="assembling"
        counters={counters({ described: 0 })}
      />,
    );

    expect(steps().queryByText(progressStepCopy.describing)).not.toBeInTheDocument();
  });

  it("shows the describe step once pages have been described", () => {
    render(
      <ProgressStepper
        state="running"
        phase="crawling"
        counters={counters({ described: 4 })}
      />,
    );

    expect(steps().getByText(progressStepCopy.describing)).toBeInTheDocument();
  });

  it("shows the ordered stepper with submitted active while a run is queued", () => {
    render(<ProgressStepper state="queued" phase={null} counters={null} />);

    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    const submitted = steps().getByText(progressStepCopy.submitted).closest("li");
    expect(submitted).toHaveAttribute("data-status", "active");
  });

  it("renders an indeterminate working state when the phase is unknown", () => {
    render(<ProgressStepper state="running" phase={null} counters={null} />);

    const bar = screen.getByRole("progressbar");
    expect(bar).toHaveAttribute("aria-busy", "true");
    expect(bar).toHaveAttribute("aria-label", progressWorkingText);
  });

  it("announces the current step through a polite live region", () => {
    render(
      <ProgressStepper state="running" phase="crawling" counters={counters()} />,
    );

    const region = screen.getByRole("status");
    expect(region).toHaveAttribute("aria-live", "polite");
    expect(region).toHaveTextContent(progressStepCopy.crawling);
  });
});
