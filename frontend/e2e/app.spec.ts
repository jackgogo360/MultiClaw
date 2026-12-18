import { expect, test } from "@playwright/test";

test("authenticated chat, model/planning selection, settings tabs, and plan card flow", async ({
  page,
}) => {
  await page.goto("/");

  // 1. Login via OTP (E2E server sets forced code 123456)
  await page.getByPlaceholder("hello@example.com").fill("e2e@example.com");
  await page.getByRole("button", { name: "Send Code" }).click();

  await expect(page.getByText("Sent to e2e@example.com")).toBeVisible();
  const codeInputs = page.locator('input[inputmode="numeric"]');
  await expect(codeInputs.first()).toBeFocused();
  for (let i = 0; i < 6; i += 1) {
    await codeInputs.nth(i).fill(String(i + 1));
    await expect(codeInputs.nth(i)).toHaveValue(String(i + 1));
  }
  await page.getByRole("button", { name: "Verify" }).click();

  await expect(page.getByText("Start a conversation")).toBeVisible();

  // 2. Verify Composer Model & Planning Mode selectors
  const modelSelect = page.getByLabel("Model");
  await expect(modelSelect).toBeVisible();
  await modelSelect.selectOption("claude-3-5-sonnet");

  const planningSelect = page.getByLabel("Planning mode");
  await planningSelect.selectOption("never");

  // 3. Create a session and send a chat message with overridden model
  await page.getByRole("button", { name: "+ New Chat" }).click();
  const composerInput = page.getByPlaceholder("Type a message...");
  await composerInput.fill("Hello MultiClaw");
  await page.getByRole("button", { name: "Send" }).click();

  await expect(
    page.getByRole("paragraph").filter({ hasText: "E2E reply using model=claude-3-5-sonnet" })
  ).toBeVisible();

  // 4. Open Settings and inspect Models, Tools & MCP, and Usage tabs
  const settingsDialog = page.locator(".settings-panel");
  await page.getByRole("button", { name: "Settings" }).click();
  await expect(settingsDialog.getByRole("heading", { name: "Settings" })).toBeVisible();

  await settingsDialog.getByRole("button", { name: "Models", exact: true }).click();
  await expect(settingsDialog.getByLabel("Default Model")).toBeVisible();
  await settingsDialog.getByLabel("Default Model").selectOption("claude-3-5-sonnet");
  await settingsDialog.getByRole("button", { name: "Save Model Preferences" }).click();
  await expect(settingsDialog.getByText("Model & routing preferences saved.")).toBeVisible();

  await settingsDialog.getByRole("button", { name: "Tools & MCP" }).click();
  await expect(settingsDialog.getByText("Sandbox Status")).toBeVisible();

  await settingsDialog.getByRole("button", { name: "Usage" }).click();
  await expect(settingsDialog.getByText("Usage by Model")).toBeVisible();
  await expect(
    settingsDialog.getByText("claude-3-5-sonnet", { exact: true })
  ).toBeVisible();

  await settingsDialog.getByRole("button", { name: "Close" }).click();

  // 5. Switch planning mode to Always -> generate PlanCard -> Approve plan
  await planningSelect.selectOption("always");
  await composerInput.fill("Run planned verification");
  await page.getByRole("button", { name: "Send" }).click();

  const planCard = page.getByRole("region", { name: "Execution plan" });
  await expect(planCard).toBeVisible();
  await expect(planCard.getByText("Execute E2E verification step")).toBeVisible();

  await planCard.getByRole("button", { name: "Approve" }).click();
  await expect(planCard.getByText("Latest run: completed")).toBeVisible();
});
