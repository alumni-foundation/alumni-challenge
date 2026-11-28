import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { refreshTokens } from "@/lib/server/auth";
import { GET, dynamic, runtime } from "./route";

const jar = new Map<string, string>();
vi.mock("next/headers", () => ({
  cookies: async () => ({ get: (name: string) => (jar.has(name) ? { value: jar.get(name) } : undefined) }),
}));

const PAIR = { access_token: "new-access", refresh_token: "new-refresh", token_type: "bearer" };
const json = (status: number, code = "unauthorized") =>
  new Response(JSON.stringify({ error: { code, message: "No." } }), {
    status,
    headers: { "content-type": "application/json" },
  });
const stream = (body: ReadableStream<Uint8Array> | string = "retry: 5000\n\n") =>
  new Response(body, { status: 200, headers: { "content-type": "text/event-stream; charset=utf-8" } });
const refreshed = () => new Response(JSON.stringify(PAIR), { status: 200 });

let n = 0;
const request = () => {
  const controller = new AbortController();
  return { controller, req: new NextRequest("http://web.test/api/events", { signal: controller.signal }) };
};
const signIn = (access: string | null = "access") => {
  // The refresh cache is keyed by token and lives for the whole process, so each test uses its own.
  const refresh = `refresh-${n++}`;
  jar.set("ac_refresh", refresh);
  if (access) jar.set("ac_access", access);
  return refresh;
};

describe("GET /api/events", () => {
  const fetchMock = vi.fn();
  const urls = () => fetchMock.mock.calls.map(([url]) => String(url).replace("http://api.test/api/v1/", ""));

  beforeEach(() => {
    process.env.API_URL = "http://api.test";
    jar.clear();
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => vi.unstubAllGlobals());

  it("is a dynamic Node route", () => {
    expect([runtime, dynamic]).toEqual(["nodejs", "force-dynamic"]);
  });

  it("is 401 without a session, and does not call the API", async () => {
    const res = await GET(request().req);

    expect(res.status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("passes each chunk on as it arrives, with headers that forbid buffering", async () => {
    signIn();
    let upstream!: ReadableStreamDefaultController<Uint8Array>;
    fetchMock.mockResolvedValue(stream(new ReadableStream({ start: (c) => void (upstream = c) })));

    const res = await GET(request().req);
    const reader = res.body!.getReader();
    // The API's reply is still open: the response must already be readable.
    upstream.enqueue(new TextEncoder().encode("event: ready\ndata: {}\n\n"));
    const first = await reader.read();

    expect(new TextDecoder().decode(first.value)).toBe("event: ready\ndata: {}\n\n");
    expect(res.headers.get("content-type")).toContain("text/event-stream");
    expect(res.headers.get("cache-control")).toBe("no-cache, no-transform");
    expect(res.headers.get("x-accel-buffering")).toBe("no");
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://api.test/api/v1/events/stream");
    expect(init.headers.authorization).toBe("Bearer access");
    await reader.cancel();
  });

  it("ends the API call when the browser goes away", async () => {
    signIn();
    fetchMock.mockResolvedValue(stream());
    const { controller, req } = request();

    await GET(req);
    const { signal } = fetchMock.mock.calls[0][1];
    expect(signal.aborted).toBe(false);
    controller.abort();

    expect(signal.aborted).toBe(true);
  });

  it("refreshes a missing access token and sets the new cookies on the stream", async () => {
    signIn(null);
    fetchMock.mockResolvedValueOnce(refreshed()).mockResolvedValueOnce(stream());

    const res = await GET(request().req);

    expect(res.status).toBe(200);
    expect(res.cookies.get("ac_refresh")?.value).toBe("new-refresh");
    expect(urls()).toEqual(["auth/refresh", "events/stream"]);
  });

  it("refreshes once when the access token is rejected", async () => {
    signIn();
    fetchMock.mockResolvedValueOnce(json(401)).mockResolvedValueOnce(refreshed()).mockResolvedValueOnce(stream());

    const res = await GET(request().req);

    expect(res.status).toBe(200);
    expect(fetchMock.mock.calls[2][1].headers.authorization).toBe("Bearer new-access");
  });

  it("signs a revoked session out WITHOUT replaying its refresh token", async () => {
    // Replaying it would make the API sign the person out on every device.
    signIn();
    fetchMock.mockResolvedValue(json(401, "session_revoked"));

    const res = await GET(request().req);

    expect(res.status).toBe(401);
    expect(urls()).toEqual(["events/stream"]);
    expect(res.cookies.get("ac_refresh")?.value).toBe("");
  });

  it("carries on when the session was revoked only because we had just refreshed it", async () => {
    const refresh = signIn();
    fetchMock.mockResolvedValueOnce(refreshed());
    await refreshTokens(refresh);
    fetchMock.mockResolvedValueOnce(json(401, "session_revoked")).mockResolvedValueOnce(stream());

    const res = await GET(request().req);

    expect(res.status).toBe(200);
    expect(res.cookies.get("ac_access")?.value).toBe("new-access");
    expect(urls()).toEqual(["auth/refresh", "events/stream", "events/stream"]);
  });

  it("passes the stream limit through as an ordinary error", async () => {
    signIn();
    fetchMock.mockResolvedValue(json(429, "too_many_streams"));

    const res = await GET(request().req);

    expect(res.status).toBe(429);
    expect((await res.json()).error.code).toBe("too_many_streams");
  });

  it("is 503 when the API cannot be reached, keeping a pair it has just issued", async () => {
    signIn(null);
    fetchMock.mockResolvedValueOnce(refreshed()).mockRejectedValueOnce(new Error("down"));

    const res = await GET(request().req);

    expect(res.status).toBe(503);
    expect(res.cookies.get("ac_refresh")?.value).toBe("new-refresh");
  });
});
