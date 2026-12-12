import { test, expect } from "@playwright/test";

test("R1 walkthrough behavior and responsive layout", async ({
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
  const desktopOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth > innerWidth,
  );
  expect(desktopOverflow).toBe(false);
  await page.screenshot({
    path: testInfo.outputPath("r1-walkthrough-desktop.png"),
    fullPage: true,
  });

  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  await expect(
    page.getByRole("heading", { name: "Regulatory audit walkthrough" }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Evidence and coverage" }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Bundle integrity" }),
  ).toBeVisible();
  const mobileOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth > innerWidth,
  );
  expect(mobileOverflow).toBe(false);
  await page.screenshot({
    path: testInfo.outputPath("r1-walkthrough-mobile.png"),
    fullPage: true,
  });
});
