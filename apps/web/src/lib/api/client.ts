import createClient, { type MethodResponse } from "openapi-fetch";
import type { paths } from "./schema";

export const api = createClient<paths>({ baseUrl: "/" });

export type VersionTimelineResponse = MethodResponse<
  typeof api,
  "get",
  "/api/sites/{host}/versions"
>;
export type VersionTimelineItem = VersionTimelineResponse["versions"][number];
export type VersionDetailResponse = MethodResponse<
  typeof api,
  "get",
  "/api/sites/{host}/versions/{number}"
>;
