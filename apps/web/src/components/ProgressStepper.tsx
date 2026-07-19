"use client";

import { useState } from "react";

import type { components } from "@/lib/api/schema";
import { crawlCountText, progressStepCopy, progressWorkingText } from "@/lib/copy";

type ProgressResponse = components["schemas"]["ProgressResponse"];
type State = ProgressResponse["state"];
type Phase = ProgressResponse["phase"];
type Counters = ProgressResponse["counters"];

type StepId = keyof typeof progressStepCopy;
type StepStatus = "pending" | "active" | "complete";

type ProgressStepperProps = {
  state: State | null;
  phase: Phase;
  counters: Counters | null;
};

// Which step a live phase belongs to. Finishing folds into assembling, and both
// success states land on the final step. A failed run has no active step here,
// the outcome banner explains it instead.
function currentStep(state: State | null, phase: Phase): StepId | null {
  if (state === "succeeded" || state === "degraded") return "done";
  if (state === "failed") return null;
  // A queued run sits in the ordered stepper on the submitted step, whatever the
  // phase reads. Only a running run with no phase yet falls through to the
  // working indicator below.
  if (state === "queued") return "submitted";
  switch (phase) {
    case "queued":
      return "submitted";
    case "crawling":
      return "crawling";
    case "describing":
      return "describing";
    case "assembling":
    case "finishing":
      return "assembling";
    default:
      return null;
  }
}

function visibleSteps(showDescribe: boolean): StepId[] {
  return showDescribe
    ? ["submitted", "crawling", "describing", "assembling", "done"]
    : ["submitted", "crawling", "assembling", "done"];
}

// A step before the current one is done, the current one is active while the run
// is live and done once it finishes, and anything after is still pending.
function stepStatus(index: number, currentIndex: number, finished: boolean): StepStatus {
  if (index < currentIndex) return "complete";
  if (index > currentIndex) return "pending";
  return finished ? "complete" : "active";
}

export function ProgressStepper({ state, phase, counters }: ProgressStepperProps) {
  const active = state === "queued" || state === "running";
  const stepId = currentStep(state, phase);
  const indeterminate = active && stepId === null;

  // The describe step only exists once the backend actually describes pages, so
  // a run that skips description never shows an empty step. Once shown it stays
  // shown: a run whose descriptions all failed reaches assembling with a zero
  // count, and dropping the step there would make it vanish mid run. The latch
  // remembers it was shown so a live run never loses a step it already had.
  const [shownDescribe, setShownDescribe] = useState(false);
  const showDescribe =
    shownDescribe || phase === "describing" || (counters?.described ?? 0) > 0;
  if (showDescribe && !shownDescribe) {
    setShownDescribe(true);
  }
  const steps = visibleSteps(showDescribe);
  const currentIndex = stepId ? steps.indexOf(stepId) : -1;
  const finished = state === "succeeded" || state === "degraded";

  const liveLabel = stepId ? progressStepCopy[stepId] : progressWorkingText;

  return (
    <div className="w-full max-w-xl">
      <p role="status" aria-live="polite" className="sr-only">
        {liveLabel}
      </p>
      {indeterminate ? (
        <div
          role="progressbar"
          aria-busy="true"
          aria-label={progressWorkingText}
          className="flex items-center gap-2 text-sm text-neutral-600 dark:text-neutral-400"
        >
          <span
            aria-hidden="true"
            className="h-3 w-3 animate-pulse rounded-full bg-neutral-400"
          />
          {progressWorkingText}
        </div>
      ) : (
        <ol className="flex flex-col gap-2">
          {steps.map((id, index) => {
            const status = stepStatus(index, currentIndex, finished);
            const showCount =
              id === "crawling" && counters !== null && status !== "pending";
            return (
              <li
                key={id}
                data-status={status}
                aria-current={status === "active" ? "step" : undefined}
                className="flex items-baseline gap-2 text-sm"
              >
                <span
                  className={
                    status === "pending"
                      ? "text-neutral-400 dark:text-neutral-600"
                      : "font-medium text-neutral-900 dark:text-neutral-100"
                  }
                >
                  {progressStepCopy[id]}
                </span>
                {showCount ? (
                  <span className="text-neutral-500 dark:text-neutral-400">
                    {crawlCountText(counters.fetched, counters.discovered, counters.page_cap)}
                  </span>
                ) : null}
              </li>
            );
          })}
        </ol>
      )}
    </div>
  );
}
