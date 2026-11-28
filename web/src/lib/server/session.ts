import { cookies } from "next/headers";
import { NextResponse, type NextRequest } from "next/server";
import {
  ACCESS_COOKIE,
  REFRESH_COOKIE,
  clearAuthCookies,
  jsonError,
  recentRefresh,
  refreshTokens,
  setAuthCookies,
  type TokenPair,
} from "./auth";

export type UserCall =
  /** The API answered. When `fresh` is set the caller MUST put it on its response with setAuthCookies. */
  | { ok: true; upstream: Response; fresh: TokenPair | null }
  /** Nothing to pass on: send this response. */
  | { ok: false; response: NextResponse };

async function isSessionRevoked(res: Response): Promise<boolean> {
  try {
    const body = (await res.clone().json()) as { error?: { code?: string } };
    return body.error?.code === "session_revoked";
  } catch {
    return false;
  }
}

/**
 * Turns the visitor's cookies into a call to the API made as them: refreshes a missing or rejected
 * access token once, and ends the session when it cannot be refreshed. `call` returns null when the
 * API could not be reached.
 */
export async function callAsUser(
  req: NextRequest,
  visitor: Record<string, string>,
  call: (accessToken: string) => Promise<Response | null>,
): Promise<UserCall> {
  const jar = await cookies();
  const refresh = jar.get(REFRESH_COOKIE)?.value;
  let access = jar.get(ACCESS_COOKIE)?.value;
  if (!refresh) return { ok: false, response: jsonError(401, "unauthorized", "Not signed in.") };

  const expired = (): UserCall => {
    const response = jsonError(401, "unauthorized", "Your session has expired.");
    clearAuthCookies(req, response);
    return { ok: false, response };
  };
  let fresh: TokenPair | null = null;
  const unavailable = (): UserCall => {
    const response = jsonError(503, "unavailable", "The service is unavailable. Try again.");
    // A pair that was just issued must reach the browser even so: the old one is used up.
    if (fresh) setAuthCookies(req, response, fresh);
    return { ok: false, response };
  };

  if (!access) {
    const r = await refreshTokens(refresh, visitor);
    if (!r.ok) return r.reason === "invalid" ? expired() : unavailable();
    fresh = r.tokens;
    access = fresh.access_token;
  }

  let upstream = await call(access);
  if (upstream && upstream.status === 401 && !fresh) {
    // "session_revoked" means this sign-in was ended. Asking to refresh it would look like a stolen
    // token to the API, which then signs the person out EVERYWHERE. The one innocent case is a
    // request that crossed with our own refresh, and that refresh is still remembered.
    const pending = (await isSessionRevoked(upstream)) ? recentRefresh(refresh) : refreshTokens(refresh, visitor);
    if (!pending) return expired();
    const r = await pending;
    if (!r.ok) return r.reason === "invalid" ? expired() : unavailable();
    fresh = r.tokens;
    upstream = await call(fresh.access_token);
  }
  if (!upstream) return unavailable();
  return { ok: true, upstream, fresh };
}
