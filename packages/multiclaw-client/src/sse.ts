import { ApiError } from "./errors";
import type { PlanDataPart } from "./types";

export interface SseEvent<T = unknown> {
  /** Value of the last `id:` field in the frame, if any (usable as a replay cursor). */
  id: string | null;
  data: T;
}

/** Parse one SSE frame (text between blank lines). Returns null for comments/keep-alives/[DONE]. */
export function parseSseFrame<T = unknown>(frame: string): SseEvent<T> | null {
  let id: string | null = null;
  const dataLines: string[] = [];
  for (const line of frame.split(/\r?\n/)) {
    if (line.startsWith("data:")) dataLines.push(line.slice(5).replace(/^ /, ""));
    else if (line.startsWith("id:")) id = line.slice(3).trim();
  }
  if (dataLines.length === 0) return null;
  const raw = dataLines.join("\n");
  if (raw === "[DONE]") return null;
  return { id, data: JSON.parse(raw) as T };
}

/**
 * Incrementally split a text stream into SSE events. Works with any
 * ReadableStream<Uint8Array> (web fetch, expo/fetch).
 */
export async function* readSse<T = unknown>(
  body: ReadableStream<Uint8Array>,
  signal?: AbortSignal,
): AsyncGenerator<SseEvent<T>> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    for (;;) {
      if (signal?.aborted) return;
      const { done, value } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop() ?? "";
      if (done && buffer.trim()) {
        frames.push(buffer);
        buffer = "";
      }
      for (const frame of frames) {
        const event = parseSseFrame<T>(frame);
        if (event) yield event;
      }
      if (done) return;
    }
  } finally {
    reader.releaseLock();
  }
}

/** Consume a plan action stream; throws if it errors or ends before `finish`. */
export async function consumePlanAction(
  response: Response,
  onPart: (part: PlanDataPart) => void,
): Promise<void> {
  if (!response.body) throw new ApiError({ status: 502, message: "Missing action stream" });
  let finished = false;
  for await (const { data } of readSse<{ type?: unknown; errorText?: unknown }>(response.body)) {
    if (data.type === "error") {
      throw new Error(typeof data.errorText === "string" ? data.errorText : "Plan action failed");
    }
    if (data.type === "finish") finished = true;
    if (typeof data.type === "string" && data.type.startsWith("data-plan-")) {
      onPart(data as unknown as PlanDataPart);
    }
  }
  if (!finished) throw new Error("Plan action stream ended before completion");
}
