import type { Enhancement } from "./copy";

// Read the enhancement block off a site response without leaning on the generated
// schema to declare it. When the field is present and names a state we know, hand
// it back typed. Otherwise return null and the file panel shows no enhancement
// note, which is also the honest answer for a fully enhanced file.
export function readEnhancement(site: unknown): Enhancement | null {
  const value = (site as { enhancement?: { state?: string } })?.enhancement;
  if (!value || typeof value.state !== "string") return null;
  if (value.state === "none" || value.state === "partial" || value.state === "full") {
    return { state: value.state };
  }
  return null;
}
