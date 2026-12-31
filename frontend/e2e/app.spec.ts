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
  await expect(page.getByRole("button", { name: /Explore Architecture/ })).toBeVisible();

  // 1b. Verify In-App Manual modal and language toggle
  await page.getByRole("button", { name: "Manual" }).click();
  const manualDialog = page.getByRole("dialog", { name: "Workspace Manual" });
  await expect(manualDialog).toBeVisible();
  await manualDialog.getByRole("button", { name: "EN", exact: true }).click();
  await expect(manualDialog.getByText("MultiClaw Console User Manual")).toBeVisible();
  await manualDialog.getByRole("button", { name: "Close" }).click();
  await expect(manualDialog).toBeHidden();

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

  await settingsDialog.getByRole("button", { name: "Instructions", exact: true }).click();
  await expect(
    settingsDialog.getByRole("heading", { name: "Custom System Instructions" })
  ).toBeVisible();
  await settingsDialog.getByLabel("Custom instructions").fill("Be concise and cite files.");
  await settingsDialog.getByRole("button", { name: "Save Instructions" }).click();
  await expect(settingsDialog.getByText("Custom instructions saved.")).toBeVisible();
  await settingsDialog.getByLabel("Template name").fill("review");
  await settingsDialog.getByLabel("Template content").fill("Review all modified files carefully.");
  await settingsDialog.getByRole("button", { name: "Create Template" }).click();
  await expect(settingsDialog.getByText("Created template /review.")).toBeVisible();

  await settingsDialog.getByRole("button", { name: "Tools & MCP" }).click();
  await expect(settingsDialog.getByText("Sandbox Status")).toBeVisible();

  await settingsDialog.getByRole("button", { name: "Memory & RAG" }).click();
  await expect(settingsDialog.getByRole("heading", { name: "Long-Term Memories" })).toBeVisible();
  await settingsDialog.getByLabel("Memory content").fill("Always run pytest before commit");
  await settingsDialog.getByRole("button", { name: "Add Memory" }).click();
  await expect(settingsDialog.getByText("Always run pytest before commit")).toBeVisible();
  await settingsDialog.getByRole("button", { name: "Edit" }).first().click();
  await settingsDialog.getByLabel("Edit memory content").fill("Always run pytest and lint");
  await settingsDialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(settingsDialog.getByText("Always run pytest and lint")).toBeVisible();
  await settingsDialog.getByRole("button", { name: "Pin", exact: true }).first().click();
  await expect(settingsDialog.getByText("Pinned", { exact: true }).first()).toBeVisible();
  await settingsDialog.getByRole("button", { name: "Distill Current Chat" }).click();

  await settingsDialog.getByRole("button", { name: "Permissions" }).click();
  await expect(
    settingsDialog.getByRole("heading", { name: "Declarative Permission Rules" })
  ).toBeVisible();
  await settingsDialog.getByRole("button", { name: "Add Rule" }).click();
  await expect(settingsDialog.getByText("Added allow rule for shell.")).toBeVisible();

  await settingsDialog.getByRole("button", { name: "Audit Log" }).click();
  await expect(
    settingsDialog.getByRole("heading", { name: "Security & Execution Audit Log" })
  ).toBeVisible();

  await settingsDialog.getByRole("button", { name: "Usage" }).click();
  await expect(settingsDialog.getByText("Usage by Model")).toBeVisible();
  await expect(
    settingsDialog.getByText("claude-3-5-sonnet", { exact: true })
  ).toBeVisible();

  await settingsDialog.getByRole("button", { name: "Close" }).click();

  // 5. Open Tasks panel (if collapsed), select latest run, and inspect run trace timeline
  const tasksPanel = page.getByRole("region", { name: "Tasks panel" });
  const tasksToggle = tasksPanel.getByRole("button", { name: /^Tasks/ });
  await expect(tasksToggle).toBeVisible();
  await expect(tasksToggle).not.toHaveText("Tasks · 0");
  if ((await tasksToggle.getAttribute("aria-expanded")) !== "true") {
    await tasksToggle.click();
  }
  const sessionRuns = tasksPanel.getByLabel("Session runs");
  await expect(sessionRuns).toBeVisible();
  await sessionRuns.locator("button").first().click();
  await page.getByRole("button", { name: "Inspect Trace" }).click();
  await expect(page.getByLabel("Run trace timeline")).toBeVisible();

  // 5b. Open Workspace Files drawer, switch to Git Diff tab, & verify Composer @/ bar
  await page.getByRole("button", { name: "Workspace Files" }).click();
  const wsDrawer = page.getByRole("complementary", { name: "Workspace and Artifact Drawer" });
  await expect(wsDrawer).toBeVisible();
  await page.getByRole("button", { name: "Git Diff" }).first().click();
  await expect(wsDrawer.getByText("Git Changes")).toBeVisible();
  await wsDrawer.getByLabel("Close drawer").click();
  await expect(wsDrawer).toBeHidden();

  await page.getByRole("button", { name: "@ Add Context" }).click();
  await expect(page.getByRole("listbox", { name: "Context reference suggestions" })).toBeVisible();
  await page.getByRole("button", { name: "Esc" }).click();

  await page.getByRole("button", { name: "/ Commands" }).click();
  const slashMenu = page.getByRole("listbox", { name: "Slash command suggestions" });
  await expect(slashMenu).toBeVisible();
  await slashMenu.getByRole("option", { name: /\/review/ }).click();
  await expect(composerInput).toHaveValue("Review all modified files carefully.");
  await composerInput.fill("");

  const searchInput = page.getByLabel("Search chats");
  await searchInput.fill("Hello MultiClaw");
  await expect(page.getByText("Hello MultiClaw").first()).toBeVisible();
  await searchInput.fill("");

  // 6. Switch planning mode to Always -> generate PlanCard -> Approve plan
  await planningSelect.selectOption("always");
  await composerInput.fill("Run planned verification");
  await page.getByRole("button", { name: "Send" }).click();

  const planCard = page.getByRole("region", { name: "Execution plan" });
  await expect(planCard).toBeVisible();
  await expect(planCard.getByText("Execute E2E verification step")).toBeVisible();

  await planCard.getByRole("button", { name: "Approve" }).click();
  await expect(planCard.getByText("Latest run: completed")).toBeVisible();

  // 7. Open Automations dialog and exercise Triggers (including Edit), Webhooks, and Notification Channels
  await page.getByRole("button", { name: "Automations" }).click();
  const automationsDialog = page.getByRole("dialog", { name: "Automations" });
  await expect(automationsDialog).toBeVisible();

  await automationsDialog.getByLabel("Trigger name").fill("Nightly Regression");
  await automationsDialog.getByLabel("Cron expression").fill("0 2 * * *");
  await automationsDialog.getByLabel("Trigger prompt").fill("Run nightly health summary");
  await automationsDialog.getByRole("button", { name: "Add Trigger" }).click();
  await expect(
    automationsDialog.getByText('Created scheduled trigger "Nightly Regression".')
  ).toBeVisible();
  await automationsDialog.getByRole("button", { name: "Edit" }).first().click();
  await automationsDialog.getByLabel("Edit trigger name").fill("Nightly Regression v2");
  await automationsDialog.getByRole("button", { name: "Save Changes" }).click();
  await expect(
    automationsDialog.getByText('Updated trigger "Nightly Regression v2".')
  ).toBeVisible();
  await automationsDialog.getByRole("button", { name: "Delete" }).first().click();

  await automationsDialog.getByRole("button", { name: "Webhooks" }).click();
  await automationsDialog.getByLabel("Webhook name").fill("Deploy Hook");
  await automationsDialog.getByRole("button", { name: "Create Webhook" }).click();
  await expect(automationsDialog.getByTestId("webhook-secret-value")).toContainText("mcwh_");
  await automationsDialog.getByRole("button", { name: "Delete" }).first().click();

  await automationsDialog.getByRole("button", { name: "Notification Channels" }).click();
  await automationsDialog.getByLabel("Channel name").fill("Ops Slack");
  await automationsDialog.getByLabel("Channel type").selectOption("slack");
  await automationsDialog.getByLabel("Channel URL").fill("https://hooks.slack.com/services/T0/B0/X");
  await automationsDialog.getByRole("button", { name: "Add Channel" }).click();
  await expect(
    automationsDialog.getByText('Added notification channel "Ops Slack".')
  ).toBeVisible();
  await automationsDialog.getByRole("button", { name: "Delete" }).first().click();

  await automationsDialog.getByRole("button", { name: "Close" }).click();
  await expect(automationsDialog).toBeHidden();
});
