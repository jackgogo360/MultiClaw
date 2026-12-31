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
});
