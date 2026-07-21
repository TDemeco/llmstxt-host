import { expect, test } from "@playwright/test";

// The stack under test replays a recorded crawl of this fictional site, so the
// run is deterministic and never touches the network. See docker/compose.e2e.yml.
const SITE_URL = "https://harborlight.test/";

test("generates and shows the llms.txt for the replayed site", async ({ page, request }) => {
  await page.goto("/");

  await page.getByRole("textbox", { name: "Website address" }).fill(SITE_URL);
  await page.getByRole("button", { name: "run →" }).click();

  // The per response replay delay keeps the crawl on screen long enough to see
  // the crawling step before the file is ready.
  await expect(page.getByRole("listitem").filter({ hasText: "Crawling" })).toBeVisible();

  // Once the run finishes the file panel replaces the stepper.
  await expect(page.getByText("Unofficial, machine generated")).toBeVisible();
  await expect(page.getByRole("button", { name: "Copy" })).toBeVisible();

  // The file block holds real content: every llms.txt opens with a top heading.
  const file = page.locator("pre");
  await expect(file).toBeVisible();
  await expect(file).toContainText("#");

  const missing = await request.get("/site/harborlight.test/versions/999999");
  expect(missing.status()).toBe(404);
  expect(await missing.text()).toContain("Historical version not found.");
});
