import "server-only";

import createClient from "openapi-fetch";

import type { paths } from "./schema";

// Server components fetch straight from the internal API origin, not through the
// browser rewrite the client uses. The origin is read at runtime so one built
// image can point at any API.
export const apiOrigin = process.env.API_ORIGIN ?? "http://localhost:8000";

// no-store keeps an SSR snapshot of a queued or missing site from being served
// stale out of Next's data cache.
export const serverApi = createClient<paths>({
  baseUrl: apiOrigin,
  cache: "no-store",
});
