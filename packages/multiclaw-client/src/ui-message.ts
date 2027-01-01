import { readPlanReference } from "./plan-normalizer";
import type { Message, PlanReference } from "./types";

/** Render model for one chat message, built from history or from UIMessageChunk SSE events. */
export type UiPart =
  | { kind: "text"; id: string; text: string }
  | { kind: "reasoning"; id: string; text: string }
  | {
      kind: "tool";
      toolCallId: string;
      toolName: string;
      input: Record<string, unknown>;
      state: "input" | "approval" | "output" | "error";
      approvalId: string | null;
      output: unknown;
      errorText: string | null;
    }
  | { kind: "plan"; reference: PlanReference };

export interface UiMessage {
  id: string;
  role: "user" | "assistant";
  parts: UiPart[];
  status: "streaming" | "done" | "error";
  errorText: string | null;
}

/** Side information extracted from chunks that is not part of the message body. */
export interface ChunkEffects {
  runId?: string;
  approvalRequested?: string;
  planReference?: PlanReference;
  planChanged?: boolean;
  computerFrame?: import("./types").ComputerFrameData;
  finished?: boolean;
}

export function messageFromHistory(message: Message): UiMessage {
  const parts: UiPart[] = [];
  if (message.content) parts.push({ kind: "text", id: `${message.id}:text`, text: message.content });
  for (const part of message.parts ?? []) {
    const reference = part.type === "data-plan-created" ? readPlanReference(part.data) : null;
    if (reference) parts.push({ kind: "plan", reference });
  }
  return { id: message.id, role: message.role, parts, status: "done", errorText: null };
}

export function createAssistantMessage(id: string): UiMessage {
  return { id, role: "assistant", parts: [], status: "streaming", errorText: null };
}

type Chunk = Record<string, unknown> & { type?: unknown };

function str(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function appendDelta(parts: UiPart[], kind: "text" | "reasoning", id: string, delta: string): UiPart[] {
  const index = parts.findIndex((p) => p.kind === kind && p.id === id);
  if (index === -1) return [...parts, { kind, id, text: delta }];
  const next = parts.slice();
  const current = next[index] as { kind: typeof kind; id: string; text: string };
  next[index] = { ...current, text: current.text + delta };
  return next;
}

function updateTool(
  parts: UiPart[],
  toolCallId: string,
  patch: Partial<Extract<UiPart, { kind: "tool" }>>,
): UiPart[] {
  const index = parts.findIndex((p) => p.kind === "tool" && p.toolCallId === toolCallId);
  if (index === -1) {
    return [
      ...parts,
      {
        kind: "tool",
        toolCallId,
        toolName: "tool",
        input: {},
        state: "input",
        approvalId: null,
        output: null,
        errorText: null,
        ...patch,
      },
    ];
  }
  const next = parts.slice();
  next[index] = { ...(next[index] as Extract<UiPart, { kind: "tool" }>), ...patch };
  return next;
}

/**
 * Apply one UIMessageChunk (as emitted by the backend DataStreamEncoder) to the
 * streaming assistant message. Pure: returns a new message when it changes.
 */
export function applyChunk(message: UiMessage, chunk: Chunk): { message: UiMessage; effects: ChunkEffects } {
  const effects: ChunkEffects = {};
  let parts = message.parts;
  let status = message.status;
  let errorText = message.errorText;
  const type = str(chunk.type);

  switch (type) {
    case "text-start":
    case "reasoning-start":
    case "text-end":
    case "reasoning-end":
    case "start":
    case "start-step":
    case "finish-step":
      break;
    case "text-delta":
      parts = appendDelta(parts, "text", str(chunk.id), str(chunk.delta));
      break;
    case "reasoning-delta":
      parts = appendDelta(parts, "reasoning", str(chunk.id), str(chunk.delta));
      break;
    case "tool-input-available":
      parts = updateTool(parts, str(chunk.toolCallId), {
        toolName: str(chunk.toolName) || "tool",
        input: (chunk.input as Record<string, unknown>) ?? {},
      });
      break;
    case "tool-approval-request":
      parts = updateTool(parts, str(chunk.toolCallId), { state: "approval", approvalId: str(chunk.approvalId) });
      effects.approvalRequested = str(chunk.approvalId);
      break;
    case "tool-output-available":
      parts = updateTool(parts, str(chunk.toolCallId), { state: "output", output: chunk.output });
      break;
    case "tool-output-error":
      parts = updateTool(parts, str(chunk.toolCallId), { state: "error", errorText: str(chunk.errorText) });
      break;
    case "finish":
      status = status === "error" ? "error" : "done";
      effects.finished = true;
      break;
    case "error":
      status = "error";
      errorText = str(chunk.errorText) || "Stream failed";
      break;
    default:
      if (type === "data-run") {
        const data = chunk.data as { run_id?: unknown } | undefined;
        if (typeof data?.run_id === "string") effects.runId = data.run_id;
      } else if (type === "data-computer-frame") {
        if (chunk.data && typeof chunk.data === "object") {
          effects.computerFrame = chunk.data as unknown as import("./types").ComputerFrameData;
        }
      } else if (type.startsWith("data-plan-")) {
        const reference = readPlanReference(chunk.data);
        if (reference) {
          effects.planReference = reference;
          effects.planChanged = true;
          if (type === "data-plan-created" && !parts.some((p) => p.kind === "plan" && p.reference.plan_id === reference.plan_id)) {
            parts = [...parts, { kind: "plan", reference }];
          }
        }
      }
  }

  if (parts === message.parts && status === message.status && errorText === message.errorText) {
    return { message, effects };
  }
  return { message: { ...message, parts, status, errorText }, effects };
}
