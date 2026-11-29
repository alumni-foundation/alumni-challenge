import { cookies } from "next/headers";
import { NextResponse, type NextRequest } from "next/server";
import { visitorHeaders } from "./visitor";

export const ACCESS_COOKIE = "ac_access";
export const REFRESH_COOKIE = "ac_refresh";
/**
 * Left behind for a few minutes when the API ends a sign-in. Whichever request finds that out first
 * drops the other two cookies, and it may be one the page does not react to (the live stream), so
 * the requests after it need this to still say "signed out".
 */
export const SIGNED_OUT_COOKIE = "ac_signed_out";
const SIGNED_OUT_MAX_AGE = 60 * 5;

export type TokenPair = { access_token: string; refresh_token: string; token_type: string };

const inProduction = process.env.NODE_ENV === "production";
const REFRESH_MAX_AGE = 60 * 60 * 24 * 30; // matches backend refresh_token_expire_days

/** Whether this visitor has a session cookie. Public pages use it to stop offering sign-up to members. */
export async function hasSession(): Promise<boolean> {
  return (await cookies()).has(REFRESH_COOKIE);
}

export function apiBase(): string {
  const url = process.env.API_URL ?? (inProduction ? undefined : "http://localhost:8000");
  if (!url) throw new Error("API_URL is not set");
  return `${url.replace(/\/$/, "")}/api/v1`;
}

function jwtExp(token: string): number | undefined {
  try {
    const payload = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString());
    return typeof payload.exp === "number" ? payload.exp : undefined;
  } catch {
    return undefined;
  }
}

/**
 * True when the visitor reached us over https. Behind Cloudflare or another proxy the hop to this
 * server is plain http, so the proxy's X-Forwarded-Proto says what the browser actually used.
 * Cookies get the Secure flag only then: a Secure cookie set over plain http is silently dropped.
 */
export function isHttps(req: NextRequest): boolean {
  const forwarded = req.headers.get("x-forwarded-proto")?.split(",")[0].trim().toLowerCase();
  return forwarded ? forwarded === "https" : req.nextUrl.protocol === "https:";
}

export function setAuthCookies(req: NextRequest, res: NextResponse, tokens: TokenPair): void {
  const exp = jwtExp(tokens.access_token);
  // Access cookie expires 30s before the token does, so we refresh instead of sending a dead token.
  const maxAge = exp ? Math.max(exp - Math.floor(Date.now() / 1000) - 30, 1) : 600;
  const base = { httpOnly: true, secure: isHttps(req), sameSite: "lax" as const, path: "/" };
  res.cookies.set(ACCESS_COOKIE, tokens.access_token, { ...base, maxAge });
  res.cookies.set(REFRESH_COOKIE, tokens.refresh_token, { ...base, maxAge: REFRESH_MAX_AGE });
  if (req.cookies.has(SIGNED_OUT_COOKIE)) res.cookies.set(SIGNED_OUT_COOKIE, "", { ...base, maxAge: 0 });
}

export function markSignedOut(req: NextRequest, res: NextResponse): void {
  res.cookies.set(SIGNED_OUT_COOKIE, "1", {
    httpOnly: true,
    secure: isHttps(req),
    sameSite: "lax",
    path: "/",
    maxAge: SIGNED_OUT_MAX_AGE,
  });
}

export function clearAuthCookies(req: NextRequest, res: NextResponse): void {
  for (const name of [ACCESS_COOKIE, REFRESH_COOKIE]) {
    res.cookies.set(name, "", { httpOnly: true, secure: isHttps(req), sameSite: "lax", path: "/", maxAge: 0 });
  }
}

/** State-changing requests must come from our own origin (CSRF defence on top of SameSite=Lax). */
export function isSameOrigin(req: NextRequest): boolean {
  const origin = req.headers.get("origin");
  if (!origin) return false;
  const host = req.headers.get("x-forwarded-host") ?? req.headers.get("host");
  try {
    return new URL(origin).host === host;
  } catch {
    return false;
  }
}

export type RefreshResult =
  | { ok: true; tokens: TokenPair }
  /** `signedOut`: the API said this sign-in has been ended, not merely that the token is no good. */
  | { ok: false; reason: "invalid" | "unavailable"; signedOut?: true };

/** Whether the API's reply is its "this sign-in has been ended" answer. */
export async function isSessionRevoked(res: Response): Promise<boolean> {
  if (res.status !== 401) return false;
  try {
    const body = (await res.clone().json()) as { error?: { code?: string } };
    return body.error?.code === "session_revoked";
  } catch {
    return false;
  }
}

/**
 * Refresh tokens rotate, and the backend treats reuse of an old one as possible theft and
 * refuses it. Several parallel requests can all find the access token expired, so all of
 * them must share ONE refresh call. Results are kept for 30s so a request that was already
 * in flight with the old cookie gets the same new pair instead of replaying the old token.
 * In-process only: with more than one web instance this needs a shared lock (Redis).
 */
const TTL_MS = 30_000;
const inflight = new Map<string, { promise: Promise<RefreshResult>; at: number }>();

export function refreshTokens(refreshToken: string, visitor: Record<string, string> = {}): Promise<RefreshResult> {
  const now = Date.now();
  for (const [key, entry] of inflight) if (now - entry.at > TTL_MS) inflight.delete(key);
  const existing = inflight.get(refreshToken);
  if (existing) return existing.promise;

  const promise = (async (): Promise<RefreshResult> => {
    try {
      const res = await fetch(`${apiBase()}/auth/refresh`, {
        method: "POST",
        headers: { "content-type": "application/json", ...visitor },
        body: JSON.stringify({ refresh_token: refreshToken }),
        cache: "no-store",
      });
      if (res.ok) return { ok: true, tokens: (await res.json()) as TokenPair };
      if (res.status >= 500) return { ok: false, reason: "unavailable" };
      return { ok: false, reason: "invalid", ...((await isSessionRevoked(res)) ? { signedOut: true as const } : {}) };
    } catch {
      return { ok: false, reason: "unavailable" };
    }
  })();
  inflight.set(refreshToken, { promise, at: now });
  void promise.then((r) => {
    if (!r.ok && r.reason === "unavailable") inflight.delete(refreshToken);
  });
  return promise;
}

/** The result of a refresh of this token made in the last 30s, if there was one. Never calls the API. */
export function recentRefresh(refreshToken: string): Promise<RefreshResult> | null {
  const entry = inflight.get(refreshToken);
  return entry && Date.now() - entry.at <= TTL_MS ? entry.promise : null;
}

export const jsonError = (status: number, code: string, message: string) =>
  NextResponse.json({ error: { code, message } }, { status });

/**
 * Forwards a sign-in-free auth call (forgot password, reset password, verify email) to the API.
 * These never carry or set cookies. The API rate-limits them; a 429 is passed straight through.
 */
export async function forwardPublicPost(req: NextRequest, apiPath: string): Promise<NextResponse> {
  if (!isSameOrigin(req)) return jsonError(403, "bad_origin", "Cross-site request blocked.");
  try {
    const upstream = await fetch(`${apiBase()}/${apiPath}`, {
      method: "POST",
      headers: { "content-type": "application/json", ...visitorHeaders(req.headers) },
      body: await req.text(),
      cache: "no-store",
    });
    const text = await upstream.text();
    return new NextResponse(text || null, {
      status: upstream.status,
      headers: text ? { "content-type": "application/json" } : undefined,
    });
  } catch {
    return jsonError(503, "unavailable", "The service is unavailable. Try again.");
  }
}
