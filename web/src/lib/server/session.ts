import { cookies } from "next/headers";
import { NextResponse, type NextRequest } from "next/server";
import {
  ACCESS_COOKIE,
  REFRESH_COOKIE,
  SIGNED_OUT_COOKIE,
  clearAuthCookies,
  isSessionRevoked,
  jsonError,
  markSignedOut,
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
  const signedOutReply = () => jsonError(401, "session_revoked", "You have been signed out.");
  if (!refresh) {
    const response = jar.get(SIGNED_OUT_COOKIE) ? signedOutReply() : jsonError(401, "unauthorized", "Not signed in.");
    return { ok: false, response };
  }

  /** The sign-in is over: drop both cookies. `signedOut` tells the browser which note to show. */
  const over = (signedOut = false): UserCall => {
    const response = signedOut ? signedOutReply() : jsonError(401, "unauthorized", "Your session has expired.");
    clearAuthCookies(req, response);
    if (signedOut) markSignedOut(req, response);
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
    if (!r.ok) return r.reason === "invalid" ? over(r.signedOut) : unavailable();
    fresh = r.tokens;
    access = fresh.access_token;
  }

  let upstream = await call(access);
  if (upstream && upstream.status === 401 && !fresh) {
    // "session_revoked" means this sign-in was ended, so there is nothing to refresh. The one
    // innocent case is a request that crossed with our own refresh, which is still remembered.
    const revoked = await isSessionRevoked(upstream);
    const pending = revoked ? recentRefresh(refresh) : refreshTokens(refresh, visitor);
    if (!pending) return over(true);
    const r = await pending;
    if (!r.ok) return r.reason === "invalid" ? over(revoked || r.signedOut) : unavailable();
    fresh = r.tokens;
    upstream = await call(fresh.access_token);
  }
  if (!upstream) return unavailable();
  if (await isSessionRevoked(upstream)) return over(true);
  return { ok: true, upstream, fresh };
}
