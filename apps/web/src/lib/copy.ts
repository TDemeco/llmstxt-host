import type { components } from "@/lib/api/schema";

// Human sentences for every reason the API can hand back. Each vocabulary is a
// separate exhaustive map, so a literal added upstream fails typechecking and
// the tests until copy exists for it. The lookup helpers take the reason as a
// plain string (that is how it arrives in the generated schema) and fall back
// to a safe generic sentence, so an unmapped reason never renders as undefined.

type SubmitErrorReason =
  | "invalid_url"
  | "unsupported_scheme"
  | "userinfo"
  | "forbidden_port"
  | "blocked_address"
  | "upstream_unreachable"
  | "root_error"
  | "probe_timeout"
  | "at_capacity"
  | "queue_unavailable";

export const submitErrorCopy: Record<SubmitErrorReason, string> = {
  invalid_url: "That does not look like a valid web address. Please check it and try again.",
  unsupported_scheme: "Only http and https addresses can be tracked. Please enter one of those.",
  userinfo: "Please remove the username or password from the address before submitting it.",
  forbidden_port: "That address uses a port we cannot track. Please submit the site on its standard address.",
  blocked_address: "That address resolves to a location we cannot reach from here. Please try a public website.",
  upstream_unreachable: "We could not reach that site just now. Please check the address or try again in a moment.",
  root_error: "The site answered with an error, so we could not start tracking it. Please try again later.",
  probe_timeout: "The site took too long to respond. Please try again in a little while.",
  at_capacity: "We are handling a lot of requests right now. Please try again in a few minutes.",
  queue_unavailable: "We could not queue the site just now, but we will keep trying. Please check back shortly.",
};

export function submitErrorText(reason: string): string {
  return (
    submitErrorCopy[reason as SubmitErrorReason] ??
    "The site could not be submitted. Please try again."
  );
}

// The visible words on the home page hero and submit form. Kept here so the one
// place that owns product copy stays the one place, and components never inline
// it. The heading carries its line break as a newline the hero splits on.
export const submitFormCopy = {
  prompt: "~/web $",
  heading: "llms.txt for any site.\nGenerated, hosted, kept fresh.",
  tagline:
    "We crawl your site, distill a spec conformant llms.txt, serve it at a stable URL you can proxy, and recrawl on a schedule so it never goes stale.",
  inputLabel: "Website address",
  commandPrefix: "generate ",
  placeholder: "acmelabs.dev",
  button: "run →",
  submitting: "working…",
  subCaption: "free · no signup · yours at llmstxt.host/<your-site>/llms.txt",
  helpCaption: "$ llmstxt --help",
};

// The three feature cards under the help caption on the home page. Each has an
// eyebrow, a short title, and one supporting line, in the terminal voice.
export const homeFeatures: ReadonlyArray<{
  eyebrow: string;
  title: string;
  body: string;
}> = [
  {
    eyebrow: "01 / crawl",
    title: "We read your public pages",
    body: "Respects robots rules, up to 100 pages, metadata extracted from every one.",
  },
  {
    eyebrow: "02 / curate",
    title: "A model names and groups them",
    body: "Short descriptions, named sections, always linted against the spec, never malformed.",
  },
  {
    eyebrow: "03 / host",
    title: "Stable URL, updated automatically",
    body: "Proxy it from your own domain. A new version only when content actually changes.",
  },
];

// The step labels for the live progress view. Same home as the rest of the
// product copy so a component never spells these out inline.
export const progressStepCopy = {
  submitted: "run queued",
  crawling: "crawling the site",
  describing: "describing pages",
  assembling: "assembling the file",
  done: "published",
} as const;

// Shown while a run is live but the backend has not reported a phase yet.
export const progressWorkingText = "Working";

// The crawl step's live line. It carries the fetched count against the number of
// pages found so it keeps moving while pages come down, well after discovery
// settles. The cap only earns a mention once more pages are found than the crawl
// will fetch, since below that it never binds.
export function crawlCountText(fetched: number, discovered: number, cap: number | null): string {
  const pages = discovered === 1 ? "page" : "pages";
  const line = `fetched ${fetched} of ${discovered} ${pages} found`;
  return cap !== null && discovered > cap ? `${line}, capped at ${cap}` : line;
}

// Supporting lines for the live progress log. The line text for each phase is
// progressStepCopy above. These two are the note under a running log and the
// caption beside the finished run link.
export const progressLog = {
  runningNote: "this usually takes ~30 seconds · the page keeps itself updated",
  publishedCaption: "published · next check in 24h",
};

// The link shown once a run finishes. It points at the published file.
export const successCtaLabel = "cat llms.txt →";

type JobFailureReason =
  | "unreachable"
  | "robots_disallowed"
  | "no_html"
  | "timeout_budget"
  | "render_invalid"
  | "identity_drift"
  | "internal"
  | "robots_server_error"
  | "robots_unreachable"
  | "partial_crawl";

export const jobFailureCopy: Record<JobFailureReason, string> = {
  unreachable: "We could not reach the site while checking it. We will try again automatically.",
  // The site's own rules ask crawlers to stay out, so this is a policy denial,
  // not an outage on their end.
  robots_disallowed: "The site's robots rules ask crawlers not to visit it, so we cannot generate a file for it.",
  no_html: "We reached the site but found no readable HTML pages to work from.",
  timeout_budget: "The site took too long to crawl within our time budget. We will try again automatically.",
  render_invalid: "We could not build a valid file from the site's pages this time.",
  identity_drift: "The site now points somewhere different from what we first tracked, so we paused updates to be safe.",
  internal: "Something went wrong on our side while processing the site. We will try again automatically.",
  // The next two are the site's robots file misbehaving, which is infrastructure
  // trouble rather than a deliberate block, so they read differently from the
  // policy denial above.
  robots_server_error: "The site's robots file returned a server error, so we held off crawling. We will try again automatically.",
  robots_unreachable: "We could not load the site's robots file, so we held off crawling. We will try again automatically.",
  partial_crawl: "We could only crawl part of the site this time, so the update did not finish. We will try again automatically.",
};

export function jobFailureText(reason: string): string {
  return (
    jobFailureCopy[reason as JobFailureReason] ??
    "The site could not be processed this time. We will try again automatically."
  );
}

type DegradedReason = "partial_crawl" | "truncated_content" | "llm_failed" | "budget_hit";

export const degradedCopy: Record<DegradedReason, string> = {
  partial_crawl: "Some of the site could not be crawled, so this file may not cover every page.",
  truncated_content: "Some pages were long and had to be shortened, so a few descriptions may be less detailed.",
  llm_failed: "Description enhancement was unavailable this time, so some descriptions come straight from the page text.",
  budget_hit: "The enhancement budget was reached, so some descriptions come straight from the page text.",
};

export function degradedText(reason: string): string {
  return (
    degradedCopy[reason as DegradedReason] ??
    "This file was generated with some limitations, so parts of it may be less complete."
  );
}

// The site page shows one plain state at a time before a file exists: a run in
// progress, a run that failed, a finished file, or a site we do not track yet.
// The words live here with the rest of the product copy.
export const siteCopy = {
  prompt: "~/web $",
  notFoundHeading: "We do not track that site yet.",
  notFoundBody: "Enter its address below and we will crawl it and generate an llms.txt now.",
  readyBody: "The generated file lives at its stable address.",
  readyLinkLabel: "Open the raw llms.txt",
  preparingFile: "Preparing the file.",
  retryLabel: "Try again",
  reconnectingHint: "Connection hiccup, retrying.",
  retryHint: "You can start another run now instead of waiting for the next automatic attempt.",
  // A robots block is the site's own choice, so retrying only helps once that
  // choice changes. The wording says so rather than promising a fresh attempt.
  retryHintPolicy: "If the site later allows crawlers, you can start another run here.",
};

type FailureCardCopy = {
  tag: string;
  title: string;
  body: string;
  retryLabel: string;
  retryHint: string;
};

// The three headline failure variants each get their own titled card. Every
// other reason falls back to a plain error card built from its jobFailureCopy
// sentence, so this map only needs the three. The robots case reuses the policy
// retry hint so the softer wording stays in one place.
export const failureCard: Record<string, FailureCardCopy> = {
  robots_disallowed: {
    tag: "policy",
    title: "This site asks crawlers to stay out",
    body: "The site's robots.txt disallows crawling, so we cannot generate a file for it. This is the site's own choice, not an outage.",
    retryLabel: "check again",
    retryHint: siteCopy.retryHintPolicy,
  },
  unreachable: {
    tag: "error",
    title: "We could not reach the site",
    body: "The origin did not respond within our time budget. This is usually temporary, a scheduled recheck will try again automatically.",
    retryLabel: "try again",
    retryHint: "or wait, we retry on our own shortly",
  },
  no_html: {
    tag: "error",
    title: "No readable pages found",
    body: "We reached the site but found no HTML pages to work from. It may be a single page app that renders without server HTML, or gated behind a login.",
    retryLabel: "try again",
    retryHint: "check the address points at public pages",
  },
};

// The recheck control on a published site. A visitor can ask for a fresh check
// instead of waiting for the scheduled one. These strings cover the button, the
// live line while it runs, the confirmation once it settles, the plain line for
// a recheck that could not complete, and the throttle reply the API sends when
// checks come too fast.
export const checkNowCopy = {
  button: "check now",
  checking: "checking for updates…",
  upToDate: "✓ up to date",
  // Shown when a recheck ends in failure but the API gave no specific reason.
  // The last good file is still on the page, so this points back to it.
  recheckFailed: "We could not finish the recheck this time. The file above is the last version we generated.",
  rateLimited: "You have made a lot of requests. Please try again later.",
  generic: "We could not start a check just now. Please try again in a moment.",
};

// The cooldown reply carries a Retry-After in seconds. Round up to whole minutes
// so the wait reads as a plain "about N minutes" instead of an exact count.
export function checkCooldownText(minutes: number): string {
  const unit = minutes === 1 ? "minute" : "minutes";
  return `This site was checked recently. You can check again in about ${minutes} ${unit}.`;
}

// One UTC formatter for every server rendered timestamp, so the same instant
// reads identically wherever the page renders.
function formatUtc(iso: string): string {
  return new Intl.DateTimeFormat("en-US", {
    dateStyle: "medium",
    timeStyle: "short",
    timeZone: "UTC",
  }).format(new Date(iso));
}

// The banner shown when someone resubmits a site we already track.
export function trackedNoticeText(nextCheckAt: string): string {
  return `This site is already tracked. The next check is scheduled for ${formatUtc(nextCheckAt)} UTC.`;
}

// The words on the finished file panel. Grouped here so the component stays copy
// free like the rest of the product surface.
export const filePanelCopy = {
  machineGeneratedLabel: "Unofficial, machine generated",
  // The current version pill and the model enhancement badge in the panel header.
  currentPill: (number: number) => `v${number} · current`,
  enhancedPill: "enhanced",
  caption: "$ cat llms.txt",
  copyButton: "copy",
  copyConfirmation: "✓ copied",
  downloadButton: "download",
  // The stable address an owner can proxy, shown as the link's own text so its
  // visible label and its accessible name are the same. The trailing arrow is
  // decorative and rendered on its own, so it stays out of this text.
  rawLink: (host: string) => `llmstxt.host/${host}/llms.txt`,
  // A plain sentence label for the raw link on the historical version view, where
  // the address is not spelled out inline.
  rawLinkLabel: "Open the raw file",
  formatChecked: "Checked against the llms.txt format before publishing.",
  provenance:
    "generated automatically from a public crawl · not published or endorsed by the site owner",
  removalLinkLabel: "request removal",
};

// The static removal page. No form and no button: with no accounts there is
// nothing to authenticate a self serve delete against, so it describes a human
// reviewed request rather than dressing up a flow that does not exist. The
// steps split into segments because the design paints the contact address a
// shade brighter than the words around it.
export const removalCopy = {
  prompt: "~/web $",
  heading: "$ man llmstxt-removal",
  whatThis: {
    label: "WHAT THIS IS",
    body: "This service generates an llms.txt from a public crawl of your site, hosts it at a stable address, and rechecks it on a schedule. Every file is unofficial and carries no endorsement from you.",
  },
  howTo: {
    label: "HOW TO REMOVE YOUR SITE",
    intro:
      "Prove you control the domain, and we delete the site and every version we hold. Two ways:",
    steps: [
      {
        marker: "1.",
        segments: [
          { text: "email ", hi: false },
          { text: "removal@llmstxt.host", hi: true },
          { text: " from an address at your domain", hi: false },
        ],
      },
      {
        marker: "2.",
        segments: [{ text: "or place a DNS TXT record we give you", hi: false }],
      },
    ],
  },
  notes: {
    label: "NOTES",
    body: "A person reviews each request, usually within a few days. There are no accounts, so ownership can't be proven in the browser, which is why this is handled by hand.",
  },
};

export function generatedAtText(createdAt: string): string {
  return `Generated ${formatUtc(createdAt)} UTC.`;
}

export function nextCheckText(nextCheckAt: string): string {
  return `Next check scheduled for ${formatUtc(nextCheckAt)} UTC.`;
}

// The gallery of files this deployment has already generated, shown on the home
// page below the feature grid. The caption is the section heading, and the
// subheading says plainly where the list comes from so it reads as our own
// testing, not a public directory of submissions.
export const galleryCopy = {
  heading: "$ ls ~/generated",
  subheading: "A few sites we ran while testing across the real web.",
  viewLabel: "view site →",
  fileLabel: "llms.txt ↗",
};

// One card's version line: which version is current and when it was made.
export function galleryVersionText(number: number, createdAt: string): string {
  return `Version ${number}, generated ${formatUtc(createdAt)} UTC`;
}

export type UpdateState = "current" | "pending";

// Read optionally off the site response. Absent on snapshots from before the
// monitored hold feature shipped.
export type Update = {
  state: UpdateState;
  pending_since?: string | null;
  next_retry_at?: string | null;
  reason?: string | null;
};

// A short human phrase like "2 hours ago" or "in 5 minutes" for a timestamp,
// measured against now. The pending banner reads its schedule in plain words
// rather than a raw UTC stamp. Rendered on the server at page load, so the phrase
// is fixed against the moment the page was built.
const relativeUnits: [Intl.RelativeTimeFormatUnit, number][] = [
  ["year", 60 * 60 * 24 * 365],
  ["month", 60 * 60 * 24 * 30],
  ["day", 60 * 60 * 24],
  ["hour", 60 * 60],
  ["minute", 60],
  ["second", 1],
];

export function relativeTime(iso: string, now: Date = new Date()): string {
  const deltaSeconds = (new Date(iso).getTime() - now.getTime()) / 1000;
  const formatter = new Intl.RelativeTimeFormat("en-US", { numeric: "auto" });
  const [unit, size]: [Intl.RelativeTimeFormatUnit, number] =
    relativeUnits.find(([, seconds]) => Math.abs(deltaSeconds) >= seconds) ?? ["second", 1];
  return formatter.format(Math.round(deltaSeconds / size), unit);
}

// The banner shown above the served file when a newer update is waiting. No
// reason specific wording: budget_hit and llm_failed read the same, since the
// public surface never explains provider internals.
export const pendingUpdateCopy = {
  heading: "A newer update is waiting",
  body: "The site changed, but the improved version of this file is not ready yet. The current file below stays available while we retry.",
  waitingSince: (when: string) => `Waiting since ${when}.`,
  nextAttempt: (when: string) => `Next attempt ${when}.`,
};

export type EnhancementState = "none" | "partial" | "full";

// Read optionally off the site response. Absent before the enhancement feature ships.
export type Enhancement = { state: EnhancementState };

export const enhancementCopy: Record<EnhancementState, string> = {
  partial: "Some page descriptions could not be enhanced, so they use text extracted directly from the site.",
  none: "This file was generated without model enhancement, so all descriptions come straight from the pages.",
  // A fully enhanced file needs no warning. The absence of a message is the signal.
  full: "",
};

// Shown when most crawled pages held little extractable text relative to their
// markup size. It states only what the crawl measured, never why.
export const thinContentCopy = {
  heading: "Pages had little text for their size",
  body: "When we crawled this site, most pages carried very little extractable text relative to their size, so the generated file reflects what the server sent.",
};

// The curated page list for one version. Kept copy free like the rest of the
// product surface so the component only arranges what these strings say.
export const curatedCopy = {
  tree: "$ tree --sections",
  empty: "This version lists no pages.",
  error: "Could not load the page list.",
  retry: "Try again",
  // Some pages are marked optional by the generator. The label flags them in
  // place rather than moving them into a section of their own.
  optional: "optional",
};

type ChangeCounts = components["schemas"]["ChangeCounts"];
type ChangeSummary = components["schemas"]["ChangeSummary"];
type CountedUrls = components["schemas"]["CountedUrls"];

export type ChangeClause = {
  text: string;
  entityCount: number;
  urls?: string[];
};

function noun(count: number, singular: string, plural: string): string {
  return count === 1 ? singular : plural;
}

function countedClause(
  value: CountedUrls | null | undefined,
  singular: string,
  plural: string,
  action: string,
): ChangeClause | null {
  if (!value) return null;
  return {
    text: `${value.count} ${noun(value.count, singular, plural)} ${action}`,
    entityCount: value.count,
    urls: value.urls,
  };
}

function sectionClause(
  values: readonly unknown[] | null | undefined,
  action: string,
): ChangeClause | null {
  if (!values || values.length === 0) return null;
  return {
    text: `${values.length} ${noun(values.length, "section", "sections")} ${action}`,
    entityCount: values.length,
  };
}

export const changeSummaryCopy = {
  heading: "$ git show --summary",
  regionLabel: "Changes in this version",
  listLabel: "Change summary",
  showing: (shown: number, total: number) => `showing ${shown} of ${total}`,
};

export function changeSummaryClauses(summary: ChangeSummary | null): ChangeClause[] {
  if (summary === null) {
    return [{ text: "initial version", entityCount: 1 }];
  }

  const clauses: ChangeClause[] = [];

  if (summary.enhancement) {
    clauses.push({
      text:
        summary.enhancement === "improved"
          ? "enhancement restored"
          : "enhancement unavailable",
      entityCount: 1,
    });
  }

  const semantic = [
    countedClause(summary.entries_added, "page", "pages", "added"),
    countedClause(summary.entries_removed, "page", "pages", "removed"),
    countedClause(summary.entries_renamed, "page", "pages", "renamed"),
    countedClause(summary.notes_changed, "description", "descriptions", "changed"),
    countedClause(
      summary.optional_flips,
      "page",
      "pages",
      "moved between primary and Optional",
    ),
    countedClause(summary.entries_moved, "page", "pages", "moved"),
    sectionClause(summary.sections_added, "added"),
    sectionClause(summary.sections_removed, "removed"),
    sectionClause(summary.sections_renamed, "renamed"),
  ];
  for (const clause of semantic) {
    if (clause) clauses.push(clause);
  }

  if (summary.summary_reworded) {
    clauses.push({ text: "summary reworded", entityCount: 1 });
  }
  if (summary.site_name_changed) {
    clauses.push({ text: "site name changed", entityCount: 1 });
  }
  if (summary.deployment_change) {
    clauses.push({
      text: "republished after a formatting or pipeline update",
      entityCount: 1,
    });
  }

  if (clauses.length > 0) return clauses;
  return [
    {
      text:
        summary.schema === 1
          ? "republished with improved generation quality"
          : "change details use a newer summary format",
      entityCount: 1,
    },
  ];
}

export function changeSummaryLine(summary: ChangeSummary | null): string {
  const clauses = changeSummaryClauses(summary);
  const visible = clauses.slice(0, 3).map((clause) => clause.text);
  if (clauses.length <= 3) return visible.join(", ");

  const omitted = clauses
    .slice(3)
    .reduce((total, clause) => total + clause.entityCount, 0);
  return `${visible.join(", ")}, and ${omitted} more ${noun(omitted, "change", "changes")}`;
}

export const triggerCopy: Record<string, string> = {
  initial: "initial",
  scheduled: "scheduled",
  manual: "manual",
};

export function triggerText(trigger: string): string {
  return triggerCopy[trigger] ?? trigger;
}

function pageWord(count: number): string {
  return noun(count, "page", "pages");
}

// The version history list. changeLine turns the coarse change counts into one
// readable sentence, tolerating the nulls the API sends (version 1 has no byte
// delta, and a version with no publishing check has no counts at all).
export const timelineCopy = {
  gitLog: "$ git log --versions",
  error: "Could not load the version history.",
  retry: "Try again",
  current: "● current",
  viewing: "● viewing",
  view: "view →",
  degraded: "△ generated with limitations",
  // The fuller label a screen reader reads for a row, since the visible number is
  // a terse "v3".
  rowLabel: (number: number) => `Version ${number}`,
  changeLine(change: ChangeCounts | null): string | null {
    if (change === null) return null;
    const parts: string[] = [];
    if (change.pages_added !== null) {
      parts.push(`${change.pages_added} ${pageWord(change.pages_added)} added`);
    }
    if (change.pages_removed !== null) {
      parts.push(`${change.pages_removed} ${pageWord(change.pages_removed)} removed`);
    }
    const bytes = change.rendered_bytes_delta;
    // Sign the delta by hand so a shrinking file reads "-50 bytes", never
    // "+-50 bytes". An unchanged or unknown size drops the clause entirely.
    if (bytes !== null && bytes !== 0) {
      parts.push(`${bytes >= 0 ? `+${bytes}` : String(bytes)} bytes`);
    }
    return parts.length > 0 ? parts.join(", ") : null;
  },
};

// The text diff between a version and the one before it. The two "nothing to
// show" states read as plain sentences rather than an empty box, and they are
// distinct: a first version has no predecessor, while a byte identical republish
// has one but changed no bytes.
export const diffCopy = {
  // The git style caption above the diff, naming the two versions it compares.
  caption: (previous: number, current: number) => `$ diff v${previous} v${current}`,
  show: "show changes",
  hide: "hide changes",
  firstVersion: "This is the first version, so there is nothing to compare it against.",
  noChanges: "No textual changes in this version.",
  error: "Could not load the changes.",
  retry: "Try again",
};

// The read only view of a past version. The banner names which version this is
// and when it was made, and the fallback line answers a number that has no
// version behind it.
export const historicalCopy = {
  backToCurrent: "back to current →",
  // The static meta line under the historical file header. The bytes are pinned to
  // this version and cached, so they read the same forever once published.
  meta: "unofficial, machine generated · pinned bytes, cached forever",
  // The command caption above a pinned version's file block.
  fileCaption: (number: number) => `$ cat llms.txt@v${number}`,
  // States only the historical fact. It does not name the current version number:
  // the site snapshot and the version detail are separate fetches, so a publish
  // landing between them would make any such number stale. The link back to the
  // site page resolves to whatever is current at click time, so that carries the
  // pointer instead of a number that can go wrong.
  banner(number: number, createdAt: string): string {
    return `historical version ${number} · generated ${formatUtc(createdAt)} UTC`;
  },
  versionNotFound(label: string): string {
    return `Version ${label} was not found for this site.`;
  },
};

// The error boundary for the historical version route. A retry runs the
// server fetches again rather than leaving a dead page.
export const historicalErrorCopy = {
  message: "Something went wrong loading this version. Please try again.",
  retry: "Try again",
};

type ChromeNavItem = { label: string; href: string; external?: boolean };

// The header wordmark, nav links, and footer lines shown on every route. The nav
// arrow and the footer middot are terminal glyphs a visitor reads, so they live
// in the copy. "machine generated" stays unhyphenated to match the file panel.
export const chromeCopy: {
  wordmark: string;
  nav: ReadonlyArray<ChromeNavItem>;
  footerLeft: string;
  footerRight: string;
} = {
  wordmark: "llmstxt.host",
  nav: [
    { label: "generate", href: "/" },
    { label: "removal", href: "/removal" },
    { label: "github ↗", href: "https://github.com/TDemeco/llms-txt-tobias-demeco", external: true },
  ],
  footerLeft: "llmstxt.host · unofficial, machine generated files",
  footerRight: "removal@llmstxt.host",
};
