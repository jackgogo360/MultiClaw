import { describe, expect, it } from "vitest";
import { consumePlanAction, parseSseFrame, readSse } from "../src/sse";

function streamOf(chunks: string[]): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
}

async function collect<T>(gen: AsyncGenerator<T>): Promise<T[]> {
  const out: T[] = [];
  for await (const item of gen) out.push(item);
  return out;
}

describe("parseSseFrame", () => {
  it("parses data and id, ignores comments, keep-alives and [DONE]", () => {
    expect(parseSseFrame('id: 7\ndata: {"type":"x"}')).toEqual({ id: "7", data: { type: "x" } });
    expect(parseSseFrame(": keep-alive")).toBeNull();
    expect(parseSseFrame("data: [DONE]")).toBeNull();
  });
});

describe("readSse", () => {
  it("reassembles frames split across chunks and multibyte characters", async () => {
    const events = await collect(
      readSse<{ n: number; t?: string }>(
        streamOf(['data: {"n":1,"t":"你', '好"}\n\ndata: {"n":2}\r\n', "\r\ndata: {\"n\":3}"]),
      ),
    );
    expect(events.map((e) => e.data.n)).toEqual([1, 2, 3]);
    expect(events[0].data.t).toBe("你好");
  });
});

describe("consumePlanAction", () => {
  const response = (chunks: string[]) => ({ body: streamOf(chunks) }) as unknown as Response;

  it("forwards plan parts and requires finish", async () => {
    const parts: string[] = [];
    await consumePlanAction(
      response(['data: {"type":"data-plan-decision","data":{}}\n\n', 'data: {"type":"finish"}\n\n']),
      (p) => parts.push(p.type),
    );
    expect(parts).toEqual(["data-plan-decision"]);
  });

  it("throws on error frames and on truncated streams", async () => {
    await expect(
      consumePlanAction(response(['data: {"type":"error","errorText":"boom"}\n\n']), () => {}),
    ).rejects.toThrow("boom");
    await expect(
      consumePlanAction(response(['data: {"type":"data-plan-created","data":{}}\n\n']), () => {}),
    ).rejects.toThrow("ended before completion");
  });
});
