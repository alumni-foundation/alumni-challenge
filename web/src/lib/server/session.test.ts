import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NextRequest, NextResponse } from "next/server";
import { GET } from "@/app/api/backend/[...path]/route";
import { GET as stream } from "@/app/api/events/route";
import { setAuthCookies } from "@/lib/server/auth";
import { proxy } from "@/proxy";

const jar = new Map<string, string>();
vi.mock("next/headers", () => ({
  cookies: async () => ({ get: (name: string) => (jar.has(name) ? { value: jar.get(name) } : undefined) }),
}));

const PAIR = { access_token: "new-access", refresh_token: "new-refresh", token_type: "bearer" };
const refused = (code: string) =>
  new Response(JSON.stringify({ error: { code, message: "No." } }), {
    status: 401,
    headers: { "content-type": "application/json" },
  });
const ok = (body: unknown = {}) =>
  new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });

let n = 0;
const signIn = (access: string | null) => {
  // The refresh cache is keyed by token and lives for the whole process, so each test uses its own.
  jar.set("ac_refresh", `session-test-refresh-${n++}`);
  if (access) jar.set("ac_access", access);
};
const call = () =>
  GET(new NextRequest("http://web.test/api/backend/auth/me"), { params: Promise.resolve({ path: ["auth", "me"] }) });

/** What the browser holds after the response: a cookie set to nothing is removed. */
const browserCookies = (res: NextResponse) => {
  const left = new Map(jar);
  for (const { name, value, maxAge } of res.cookies.getAll()) {
    if (!value || maxAge === 0) left.delete(name);
    else left.set(name, value);
  }
  return [...left].map(([name, value]) => `${name}=${value}`).join("; ");
};

describe("a sign-in the API says has been ended", () => {
  const fetchMock = vi.fn();
  const urls = () => fetchMock.mock.calls.map(([url]) => String(url).replace("http://api.test/api/v1/", ""));

  beforeEach(() => {
    process.env.API_URL = "http://api.test";
    jar.clear();
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => vi.unstubAllGlobals());

  const expectSignedOut = async (res: NextResponse) => {
    expect(res.status).toBe(401);
    expect((await res.json()).error.code).toBe("session_revoked");
    for (const name of ["ac_access", "ac_refresh"]) {
      expect(res.cookies.get(name)).toMatchObject({ value: "", maxAge: 0, path: "/" });
    }
  };

  it("clears both cookies when the refresh is answered session_revoked", async () => {
    signIn(null);
    fetchMock.mockResolvedValue(refused("session_revoked"));

    await expectSignedOut(await call());
    expect(urls()).toEqual(["auth/refresh"]);
  });

  it("does the same when a rejected access token leads to that answer", async () => {
    signIn("stale");
    fetchMock.mockResolvedValueOnce(refused("unauthorized")).mockResolvedValueOnce(refused("session_revoked"));

    await expectSignedOut(await call());
    expect(urls()).toEqual(["auth/me", "auth/refresh"]);
  });

  it("gives every request that was waiting on the same refresh the same answer", async () => {
    signIn(null);
    fetchMock.mockResolvedValue(refused("session_revoked"));

    const responses = await Promise.all([call(), call(), call()]);

    for (const res of responses) await expectSignedOut(res);
    expect(urls()).toEqual(["auth/refresh"]);
  });

  it("clears the cookies when the call itself is refused, without asking to refresh", async () => {
    signIn("access");
    fetchMock.mockResolvedValue(refused("session_revoked"));

    await expectSignedOut(await call());
    expect(urls()).toEqual(["auth/me"]);
  });

  it("does not hand out a new pair for a sign-in that ended right after the refresh", async () => {
    signIn(null);
    fetchMock.mockResolvedValueOnce(ok(PAIR)).mockResolvedValueOnce(refused("session_revoked"));

    await expectSignedOut(await call());
  });

  it("leaves the browser able to open the sign-in page, with nothing left half signed in", async () => {
    signIn(null);
    fetchMock.mockResolvedValue(refused("session_revoked"));
    const cookie = browserCookies(await call());
    const visit = (path: string) => proxy(new NextRequest(`http://web.test${path}`, { headers: { cookie } }));

    expect(cookie).toBe("ac_signed_out=1"); // neither sign-in cookie is left
    // No bounce back from the sign-in page, which would loop; and member pages stay closed.
    expect(visit("/login?reason=signed_out&next=%2Fhome").headers.get("location")).toBeNull();
    expect(visit("/home").headers.get("location")).toContain("/login?reason=signed_out&next=%2Fhome");
  });

  it("still says signed out when the live stream was the first to find out", async () => {
    signIn("access");
    fetchMock.mockResolvedValue(refused("session_revoked"));
    const first = await stream(new NextRequest("http://web.test/api/events"));
    expect(first.cookies.get("ac_signed_out")).toMatchObject({ value: "1", httpOnly: true, maxAge: 300 });

    jar.clear();
    jar.set("ac_signed_out", "1");
    const next = await call();

    expect(next.status).toBe(401);
    expect((await next.json()).error.code).toBe("session_revoked");
    expect(urls()).toEqual(["events/stream"]); // the second request never reached the API
  });

  it("drops the signed-out marker at the next sign-in", () => {
    const req = new NextRequest("http://web.test/api/auth/login", { headers: { cookie: "ac_signed_out=1" } });
    const res = NextResponse.json({});

    setAuthCookies(req, res, PAIR);

    expect(res.cookies.get("ac_signed_out")).toMatchObject({ value: "", maxAge: 0 });
  });

  it("still calls any other refusal an expired session", async () => {
    signIn(null);
    fetchMock.mockResolvedValue(refused("unauthorized"));

    const res = await call();

    expect((await res.json()).error.code).toBe("unauthorized");
    expect(res.cookies.get("ac_refresh")?.value).toBe("");
    expect(res.cookies.get("ac_signed_out")).toBeUndefined();
  });
});
