import { test, expect } from "@playwright/test";

test("R1 walkthrough shows the selected assertion on desktop", async ({
  page,
}, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/regulatory-audit");
  await expect(
    page.getByRole("heading", { name: "Regulatory audit walkthrough" }),
  ).toBeVisible();
  await expect(
    page
      .locator("#client")
      .getByRole("status")
      .filter({ hasText: /^True$/ }),
  ).toBeVisible();
  await expect(
    page
      .locator("#client code")
      .filter({ hasText: "required_assignments_supported" }),
  ).toBeVisible();
  await expect(page.getByText("training-record-1")).toBeVisible();
  await page
    .getByLabel("Expected state")
    .selectOption({ label: "False · required_function_unassigned" });
  await expect(
    page
      .locator("#client code")
      .filter({ hasText: "required_function_unassigned" }),
  ).toBeVisible();
  await page
    .getByLabel("Expected state")
    .selectOption({ label: "Undetermined · assignment_evidence_incomplete" });
  await expect(page.locator("#client code")).toHaveText(
    "assignment_evidence_incomplete",
  );
  await page
    .getByLabel("Obligation")
    .selectOption({ label: "R1-LOG · Provider and deployer logs" });
  await expect(
    page.locator("#client code").filter({ hasText: "retention_supported" }),
  ).toBeVisible();
  await expect(
    page.getByText(
      "Gate 1 replay pending. Blob identity alone does not record evaluator confirmation.",
    ),
  ).toBeVisible();
  await expect(
    page.evaluate(() => document.documentElement.scrollWidth > innerWidth),
  ).resolves.toBe(false);
  await page.screenshot({
    path: testInfo.outputPath("r1-walkthrough-desktop.png"),
    fullPage: true,
  });
});

test("R1 walkthrough fits mobile widths", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/regulatory-audit");
  await expect(
    page.getByRole("heading", { name: "Regulatory audit walkthrough" }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Evidence and coverage" }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Bundle integrity" }),
  ).toBeVisible();
  await expect(
    page.evaluate(() => document.documentElement.scrollWidth > innerWidth),
  ).resolves.toBe(false);
  await page.screenshot({
    path: testInfo.outputPath("r1-walkthrough-mobile.png"),
    fullPage: true,
  });

  await page.setViewportSize({ width: 320, height: 720 });
  await page.reload();
  await expect(
    page.getByRole("heading", { name: "Bundle integrity" }),
  ).toBeVisible();
  await expect(
    page.evaluate(() => document.documentElement.scrollWidth > innerWidth),
  ).resolves.toBe(false);
});

test("workspace navigation clears its hash and revision badges fit on mobile", async ({
  page,
}) => {
  const revision = "12345678-1234-1234-1234-123456789abc";
  await page.route("**/api/graph/metrics", (route) =>
    route.fulfill({
      json: {
        total_assets: 1,
        total_relationships: 0,
        asset_classes: {},
        avg_degree: 0,
        max_degree: 0,
        network_density: 0,
      },
    }),
  );
  await page.route("**/api/visualization", (route) =>
    route.fulfill({
      json: {
        nodes: [],
        edges: [],
        network_density: 0,
        publication: {
          publication_id: "publication-1",
          revision_id: revision,
          rebuild_job_id: "job-1",
          execution_id: "execution-1",
          published_at: "2026-12-12T00:00:00Z",
          purpose: "financial-relationship-graph",
          effective_at: "2026-12-12T00:00:00Z",
          known_at: "2026-12-12T00:00:00Z",
          contract_version: "grac-v1",
          projector_version: "v1",
          edge_set_hash: "sha256:edges",
          projection_hash: "sha256:projection",
          governed_scopes: [],
        },
      },
    }),
  );

  await page.setViewportSize({ width: 320, height: 720 });
  await page.goto("/maintainer");
  await expect(page.getByText(`Revision ${revision}`)).toBeVisible();
  await expect(
    page.evaluate(() => document.documentElement.scrollWidth > innerWidth),
  ).resolves.toBe(false);

  await page.goto("/workspace#assets");
  await page.getByRole("link", { name: "Intelligence" }).click();
  await expect(page).toHaveURL(/\/workspace$/);
  await expect(page.getByRole("link", { name: /^Overview/ })).toHaveAttribute(
    "aria-current",
    "page",
  );
  await expect(
    page.getByRole("link", { name: /Asset Explorer/ }),
  ).not.toHaveAttribute("aria-current");
});

for (const [route, initial, next] of [
  ["workspace", "onboarding", "assets"],
  ["maintainer", "ingestion", "diagnostics"],
]) {
  test(`${route} fragments move focus and fit narrow screens`, async ({
    page,
  }) => {
    await page.setViewportSize({ width: 320, height: 720 });
    await page.goto(`/${route}#${initial}`);
    await expect(page.locator(`#${initial}`)).toBeFocused();
    await expect(page.locator(`#${initial}`)).toBeInViewport();
    await expect(
      page.evaluate(() => document.documentElement.scrollWidth > innerWidth),
    ).resolves.toBe(false);

    const link = page.locator(`nav a[href="/${route}#${next}"]`);
    await link.press("Enter");
    await expect(page.locator(`#${next}`)).toBeFocused();
    await expect(page.locator(`#${next}`)).toBeInViewport();
    await link.press("Enter");
    await expect(page.locator(`#${next}`)).toBeFocused();
  });
}
