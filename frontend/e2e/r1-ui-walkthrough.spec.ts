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
    page.getByRole("paragraph").filter({ hasText: /^True$/ }),
  ).toBeVisible();
  await expect(
    page.getByText("required_assignments_supported").first(),
  ).toBeVisible();
  await expect(page.getByText("training-record-1")).toBeVisible();
  await page.getByLabel("Expected state").selectOption("1");
  await expect(
    page.getByText("required_function_unassigned").first(),
  ).toBeVisible();
  await page
    .getByLabel("Expected state")
    .selectOption({ label: "Undetermined · assignment_evidence_incomplete" });
  await expect(page.locator("#client code")).toHaveText(
    "assignment_evidence_incomplete",
  );
  await page.getByLabel("Obligation").selectOption("3");
  await expect(page.getByText("retention_supported").first()).toBeVisible();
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
