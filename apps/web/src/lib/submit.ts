import type { components } from "./api/schema";

export type SubmitAction = components["schemas"]["SubmitAccepted"]["action"];

// The API does the real validation. Here we only smooth over what people
// naturally type: stray spaces, and a bare host with no scheme. The scheme
// test mirrors the API exactly so a schemed value it would reject keeps its
// real reason instead of being turned into an https URL that fails differently.
export function normalizeUrl(raw: string): string {
  const trimmed = raw.trim();
  // The API reads the label before the first colon as a scheme. A real scheme
  // is written "scheme://" or a bare "scheme:" whose name carries no dot, like
  // mailto: or ftp:. A dotted label before a colon, like "example.com:8080", is
  // a host and port, so it still needs https prepended.
  const schemeMatch = /^([a-z][a-z0-9+.-]*):/i.exec(trimmed);
  if (schemeMatch) {
    const scheme = schemeMatch[1];
    const hasAuthority = trimmed.slice(scheme.length).startsWith("://");
    if (hasAuthority || !scheme.includes(".")) {
      return trimmed;
    }
  }
  return `https://${trimmed}`;
}

// An IPv6 host is stored without brackets, but a URL needs them, so wrap a host
// that contains a colon. A plain hostname passes through untouched.
export function bracketHost(host: string): string {
  return host.includes(":") ? `[${host}]` : host;
}

// Where a successful submit lands. Every outcome goes to the site's own page.
// A 200 with action "tracked" means the site was already tracked, so we carry a
// flag the page uses to show when the next check runs.
export function routeForSubmit(
  status: number,
  action: SubmitAction,
  host: string,
): { href: string } {
  const path = `/site/${encodeURIComponent(host)}`;
  if (status === 200 && action === "tracked") {
    return { href: `${path}?tracked=1` };
  }
  return { href: path };
}
