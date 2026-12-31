import { describe, expect, it, vi } from "vitest";
import { AuthError, ApiError } from "../src/errors";
import { createClient } from "../src/client";

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

describe("createClient", () => {
  it("sends Bearer token and never sends cookies/CSRF headers", async () => {
    const fetchMock = vi.fn(async () => jsonResponse([]));
    const client = createClient({ baseUrl: "https://h/api/", getToken: () => "tok", fetch: fetchMock as never });
    await client.sessions.list();
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("https://h/api/sessions");
    const headers = init.headers as Record<string, string>;
    expect(headers.Authorization).toBe("Bearer tok");
    expect(headers["X-CSRF-Token"]).toBeUndefined();
  });

  it("omits Authorization for unauthenticated auth calls", async () => {
    const fetchMock = vi.fn(async () => jsonResponse({ ok: true }));
    const client = createClient({ baseUrl: "https://h/api", getToken: () => "tok", fetch: fetchMock as never });
    await client.auth.sendCode("a@b.co");
    const init = (fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1];
    expect((init.headers as Record<string, string>).Authorization).toBeUndefined();
  });

  it("raises AuthError and calls onUnauthorized on 401", async () => {
    const onUnauthorized = vi.fn();
    const client = createClient({
      baseUrl: "https://h/api",
      getToken: () => "tok",
      onUnauthorized,
      fetch: (async () => jsonResponse({ detail: "Unauthorized" }, 401)) as never,
    });
    await expect(client.sessions.list()).rejects.toBeInstanceOf(AuthError);
    expect(onUnauthorized).toHaveBeenCalledOnce();
  });

  it("does not trigger onUnauthorized for failed login attempts", async () => {
    const onUnauthorized = vi.fn();
    const client = createClient({
      baseUrl: "https://h/api",
      onUnauthorized,
      fetch: (async () => jsonResponse({ detail: "Invalid or expired verification code" }, 401)) as never,
    });
    await expect(client.auth.verify("a@b.co", "000000", { name: "p", platform: "ios" })).rejects.toBeInstanceOf(AuthError);
    expect(onUnauthorized).not.toHaveBeenCalled();
  });

  it("parses structured error details and retry-after", async () => {
    const client = createClient({
      baseUrl: "https://h/api",
      fetch: (async () =>
        new Response(JSON.stringify({ detail: { code: "ACTIVE_RUNS", message: "busy" } }), {
          status: 409,
          headers: { "content-type": "application/json", "Retry-After": "3" },
        })) as never,
    });
    const error = await client.sessions.list().catch((e) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 409, code: "ACTIVE_RUNS", message: "busy", retryAfter: 3 });
  });

  it("manages push devices without setting cookies", async () => {
    const device = {
      device_id: "d1",
      platform: "ios",
      provider: "expo",
      events: ["awaiting_user"],
      enabled: true,
      created_at: 1,
      updated_at: 1,
    };
    const fetchMock = vi.fn(async () => jsonResponse(device));
    const client = createClient({ baseUrl: "https://h/api", getToken: () => "tok", fetch: fetchMock as never });
    await client.devices.register("ExponentPushToken[abcdefgh]", ["awaiting_user"]);
    await client.devices.update("d1", { enabled: false });
    await client.devices.remove("d1");

    const [regUrl, regInit] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(regUrl).toBe("https://h/api/mobile/devices/register");
    expect(regInit.method).toBe("POST");
    expect(JSON.parse(regInit.body as string)).toEqual({
      provider: "expo",
      token: "ExponentPushToken[abcdefgh]",
      events: ["awaiting_user"],
    });
    const [patchUrl, patchInit] = fetchMock.mock.calls[1] as unknown as [string, RequestInit];
    expect(patchUrl).toBe("https://h/api/mobile/devices/d1");
    expect(patchInit.method).toBe("PATCH");
    const [delUrl, delInit] = fetchMock.mock.calls[2] as unknown as [string, RequestInit];
    expect(delUrl).toBe("https://h/api/mobile/devices/d1");
    expect(delInit.method).toBe("DELETE");
  });

  it("sends FormData as-is without overriding Content-Type on knowledge upload", async () => {
    const fetchMock = vi.fn(async () => jsonResponse({ id: "doc1", document_id: "doc1", title: "notes" }, 201));
    const client = createClient({ baseUrl: "https://h/api", getToken: () => "tok", fetch: fetchMock as never });
    const form = new FormData();
    form.append("file", new Blob(["hello"], { type: "text/plain" }), "notes.txt");
    await client.knowledge.upload("col 1", form);

    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("https://h/api/knowledge/collections/col%201/upload");
    expect(init.method).toBe("POST");
    expect(init.body).toBe(form);
    const headers = init.headers as Record<string, string>;
    expect(headers["Content-Type"]).toBeUndefined();
    expect(headers.Authorization).toBe("Bearer tok");
  });
});

