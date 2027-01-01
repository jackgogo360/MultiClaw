import { describe, expect, it } from "vitest";
import { applyChunk, createAssistantMessage, messageFromHistory, type UiMessage } from "../src/ui-message";

const ref = {
  schema_version: 1,
  tenant_id: "t",
  workspace_id: "w",
  session_id: "s",
  run_id: "r",
  plan_id: "p",
  plan_version: 1,
  aggregate_version: 1,
};

function run(chunks: Record<string, unknown>[]) {
  let message: UiMessage = createAssistantMessage("a");
  const effects = [];
  for (const chunk of chunks) {
    const result = applyChunk(message, chunk);
    message = result.message;
    effects.push(result.effects);
  }
  return { message, effects };
}

describe("applyChunk", () => {
  it("accumulates text and reasoning deltas per part id", () => {
    const { message } = run([
      { type: "reasoning-delta", id: "r1", delta: "think" },
      { type: "text-delta", id: "t1", delta: "Hel" },
      { type: "text-delta", id: "t1", delta: "lo" },
      { type: "finish", finishReason: "stop" },
    ]);
    expect(message.parts).toEqual([
      { kind: "reasoning", id: "r1", text: "think" },
      { kind: "text", id: "t1", text: "Hello" },
    ]);
    expect(message.status).toBe("done");
  });

  it("tracks tool lifecycle including approval requests", () => {
    const { message, effects } = run([
      { type: "tool-input-available", toolCallId: "c1", toolName: "shell", input: { cmd: "ls" } },
      { type: "tool-approval-request", toolCallId: "c1", approvalId: "ap1" },
    ]);
    expect(message.parts[0]).toMatchObject({ kind: "tool", toolName: "shell", state: "approval", approvalId: "ap1" });
    expect(effects[1].approvalRequested).toBe("ap1");
    const done = applyChunk(message, { type: "tool-output-available", toolCallId: "c1", output: { ok: 1 } });
    expect(done.message.parts[0]).toMatchObject({ state: "output", output: { ok: 1 } });
  });

  it("reports run id, plan creation and errors", () => {
    const { message, effects } = run([
      { type: "data-run", data: { session_id: "s", run_id: "run-9" }, transient: true },
      { type: "data-plan-created", data: ref },
      { type: "data-plan-created", data: ref },
      { type: "error", errorText: "boom" },
      { type: "finish" },
    ]);
    expect(effects[0].runId).toBe("run-9");
    expect(message.parts.filter((p) => p.kind === "plan")).toHaveLength(1);
    expect(message.status).toBe("error");
    expect(message.errorText).toBe("boom");
  });

  it("captures data-computer-frame into effects", () => {
    const frame = {
      schema_version: 1,
      tenant_id: "t",
      workspace_id: "w",
      session_id: "s",
      run_id: "r",
      computer_session_id: "cu-1",
      mode: "browser",
      status: "running",
      url: "https://example.com",
      title: "Example",
      sha256: "abc",
      width: 1280,
      height: 800,
      screenshot_url: "/api/computer/sessions/s/screenshot",
      action_count: 1,
      last_action: "browser_open",
      updated_at: 123,
    };
    const res = applyChunk(createAssistantMessage("a"), {
      type: "data-computer-frame",
      data: frame,
      transient: true,
    });
    expect(res.effects.computerFrame).toEqual(frame);
  });

  it("returns the same object for no-op chunks", () => {
    const message = createAssistantMessage("a");
    expect(applyChunk(message, { type: "start-step" }).message).toBe(message);
    expect(applyChunk(message, { type: "data-event", data: {} }).message).toBe(message);
  });
});

describe("messageFromHistory", () => {
  it("maps persisted content and plan parts", () => {
    const message = messageFromHistory({
      id: "m",
      role: "assistant",
      content: "hi",
      parts: [{ type: "data-plan-created", data: ref as never }],
    });
    expect(message.parts.map((p) => p.kind)).toEqual(["text", "plan"]);
  });
});
