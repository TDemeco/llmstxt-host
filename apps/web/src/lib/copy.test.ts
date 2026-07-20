import { describe, expect, it } from "vitest";

import type { components } from "@/lib/api/schema";

import {
  changeSummaryClauses,
  changeSummaryLine,
  crawlCountText,
  degradedCopy,
  degradedText,
  enhancementCopy,
  jobFailureCopy,
  jobFailureText,
  submitErrorCopy,
  submitErrorText,
  triggerText,
} from "./copy";

type ChangeSummary = components["schemas"]["ChangeSummary"];

function summary(overrides: Partial<ChangeSummary> = {}): ChangeSummary {
  return { schema: 1, ...overrides };
}

describe("crawl count copy", () => {
  it("reports the fetched count against the pages found mid crawl", () => {
    expect(crawlCountText(8, 12, 30)).toBe("fetched 8 of 12 pages found");
  });
  it("uses the singular page when exactly one is found", () => {
    expect(crawlCountText(1, 1, 30)).toBe("fetched 1 of 1 page found");
  });
  it("mentions the cap when more pages are found than the crawl will fetch", () => {
    expect(crawlCountText(22, 50, 30)).toBe("fetched 22 of 50 pages found, capped at 30");
  });
  it("drops the cap clause when the cap is not known yet", () => {
    expect(crawlCountText(3, 5, null)).toBe("fetched 3 of 5 pages found");
  });
  it("renders sensibly while every counter is still zero", () => {
    expect(crawlCountText(0, 0, 30)).toBe("fetched 0 of 0 pages found");
  });
});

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

describe("change summary copy", () => {
  const countedCases: Array<{
    field:
      | "entries_added"
      | "entries_removed"
      | "entries_renamed"
      | "notes_changed"
      | "optional_flips"
      | "entries_moved";
    singular: string;
    plural: string;
  }> = [
    { field: "entries_added", singular: "1 page added", plural: "2 pages added" },
    { field: "entries_removed", singular: "1 page removed", plural: "2 pages removed" },
    { field: "entries_renamed", singular: "1 page renamed", plural: "2 pages renamed" },
    {
      field: "notes_changed",
      singular: "1 description changed",
      plural: "2 descriptions changed",
    },
    {
      field: "optional_flips",
      singular: "1 page moved between primary and Optional",
      plural: "2 pages moved between primary and Optional",
    },
    { field: "entries_moved", singular: "1 page moved", plural: "2 pages moved" },
  ];

  it.each(countedCases)("pluralizes $field", ({ field, singular, plural }) => {
    expect(
      changeSummaryClauses(summary({ [field]: { count: 1, urls: ["https://example.com/a"] } }))[0]
        .text,
    ).toBe(singular);
    expect(
      changeSummaryClauses(
        summary({
          [field]: {
            count: 2,
            urls: ["https://example.com/a", "https://example.com/b"],
          },
        }),
      )[0].text,
    ).toBe(plural);
  });

  it.each([
    {
      field: "sections_added" as const,
      singular: "1 section added",
      plural: "2 sections added",
      one: ["Guides"],
      two: ["Guides", "Reference"],
    },
    {
      field: "sections_removed" as const,
      singular: "1 section removed",
      plural: "2 sections removed",
      one: ["Guides"],
      two: ["Guides", "Reference"],
    },
    {
      field: "sections_renamed" as const,
      singular: "1 section renamed",
      plural: "2 sections renamed",
      one: [["Guides", "Learn"]] as [string, string][],
      two: [
        ["Guides", "Learn"],
        ["API", "Reference"],
      ] as [string, string][],
    },
  ])("pluralizes $field", ({ field, singular, plural, one, two }) => {
    expect(changeSummaryClauses(summary({ [field]: one }))[0].text).toBe(singular);
    expect(changeSummaryClauses(summary({ [field]: two }))[0].text).toBe(plural);
  });

  it("uses the display order", () => {
    const clauses = changeSummaryClauses(
      summary({
        entries_added: { count: 1, urls: ["https://example.com/added"] },
        entries_removed: { count: 2, urls: [] },
        entries_renamed: { count: 3, urls: [] },
        notes_changed: { count: 4, urls: [] },
        optional_flips: { count: 5, urls: [] },
        entries_moved: { count: 6, urls: [] },
        sections_added: ["Added"],
        sections_removed: ["Removed"],
        sections_renamed: [["Old", "New"]],
        summary_reworded: true,
        site_name_changed: true,
      }),
    );

    expect(clauses.map((clause) => clause.text)).toEqual([
      "1 page added",
      "2 pages removed",
      "3 pages renamed",
      "4 descriptions changed",
      "5 pages moved between primary and Optional",
      "6 pages moved",
      "1 section added",
      "1 section removed",
      "1 section renamed",
      "summary reworded",
      "site name changed",
    ]);
    expect(clauses.map((clause) => clause.entityCount)).toEqual([1, 2, 3, 4, 5, 6, 1, 1, 1, 1, 1]);
    expect(clauses[0].urls).toEqual(["https://example.com/added"]);
  });

  it("keeps exactly three clauses without a suffix", () => {
    expect(
      changeSummaryLine(
        summary({
          entries_added: { count: 1, urls: [] },
          entries_removed: { count: 1, urls: [] },
          entries_renamed: { count: 1, urls: [] },
        }),
      ),
    ).toBe("1 page added, 1 page removed, 1 page renamed");
  });

  it("counts a fourth single item in the suffix", () => {
    expect(
      changeSummaryLine(
        summary({
          entries_added: { count: 1, urls: [] },
          entries_removed: { count: 1, urls: [] },
          entries_renamed: { count: 1, urls: [] },
          notes_changed: { count: 1, urls: [] },
        }),
      ),
    ).toBe("1 page added, 1 page removed, 1 page renamed, and 1 more change");
  });

  it("sums omitted entities across counted and boolean clauses", () => {
    expect(
      changeSummaryLine(
        summary({
          entries_added: { count: 1, urls: [] },
          entries_removed: { count: 1, urls: [] },
          entries_renamed: { count: 1, urls: [] },
          notes_changed: { count: 2, urls: [] },
          optional_flips: { count: 3, urls: [] },
          summary_reworded: true,
        }),
      ),
    ).toBe("1 page added, 1 page removed, 1 page renamed, and 6 more changes");
  });

  it("puts enhancement before semantic clauses", () => {
    expect(
      changeSummaryLine(
        summary({
          enhancement: "improved",
          entries_added: { count: 1, urls: [] },
          entries_removed: { count: 1, urls: [] },
        }),
      ),
    ).toBe("enhancement restored, 1 page added, 1 page removed");
    expect(
      changeSummaryLine(
        summary({ enhancement: "reverted", notes_changed: { count: 1, urls: [] } }),
      ),
    ).toBe("enhancement reduced, 1 description changed");
  });

  it("uses dedicated lines when no content changes are listed", () => {
    expect(changeSummaryLine(null)).toBe("initial version");
    expect(changeSummaryLine(summary())).toBe("republished with improved generation quality");
    expect(changeSummaryLine(summary({ deployment_change: true }))).toBe(
      "republished after a formatting or pipeline update",
    );
  });

  it("keeps enhancement before deployment when both are the only changes", () => {
    expect(
      changeSummaryLine(summary({ enhancement: "improved", deployment_change: true })),
    ).toBe("enhancement restored, republished after a formatting or pipeline update");
    expect(
      changeSummaryLine(summary({ enhancement: "reverted", deployment_change: true })),
    ).toBe("enhancement reduced, republished after a formatting or pipeline update");
    expect(
      changeSummaryClauses(summary({ enhancement: "improved", deployment_change: true })).map(
        (clause) => clause.entityCount,
      ),
    ).toEqual([1, 1]);
  });

  it("renders recognized fields from a newer schema", () => {
    expect(
      changeSummaryLine(summary({ schema: 2, entries_added: { count: 2, urls: [] } })),
    ).toBe("2 pages added");
  });

  it("uses a neutral line when a newer schema has no recognized fields", () => {
    const newer = { schema: 2, future_change: { count: 4 } } as ChangeSummary;
    expect(changeSummaryLine(newer)).toBe("change details use a newer summary format");
  });

  it("treats missing and explicit null optional fields alike", () => {
    const explicitNulls = summary({
      deployment_change: null,
      enhancement: null,
      entries_added: null,
      entries_moved: null,
      entries_removed: null,
      entries_renamed: null,
      notes_changed: null,
      optional_flips: null,
      sections_added: null,
      sections_removed: null,
      sections_renamed: null,
      site_name_changed: null,
      summary_reworded: null,
    });
    expect(changeSummaryClauses(explicitNulls)).toEqual(changeSummaryClauses(summary()));
    expect(changeSummaryLine(explicitNulls)).toBe(changeSummaryLine(summary()));
  });
});

describe("trigger copy", () => {
  it.each([
    ["initial", "initial"],
    ["scheduled", "scheduled"],
    ["manual", "manual"],
  ])("maps %s to %s", (trigger, expected) => {
    expect(triggerText(trigger)).toBe(expected);
  });

  it("keeps an unknown trigger readable", () => {
    expect(triggerText("migration")).toBe("migration");
  });
});
