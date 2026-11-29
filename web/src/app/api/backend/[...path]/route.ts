import { NextResponse, type NextRequest } from "next/server";
import { apiBase, isSameOrigin, jsonError, setAuthCookies } from "@/lib/server/auth";
import { callAsUser } from "@/lib/server/session";
import { visitorHeaders } from "@/lib/server/visitor";

// Login, register, refresh and logout have their own routes. Only these auth paths may pass through.
const ALLOWED_AUTH = /^auth\/(me|me\/roles|email\/verify\/request|sessions|sessions\/[0-9a-fA-F-]{36})$/;

async function handler(req: NextRequest, ctx: { params: Promise<{ path: string[] }> }) {
  const { path } = await ctx.params;
  if (path.some((s) => s === "." || s === ".." || s === "")) return jsonError(400, "bad_path", "Bad path.");
  const joined = path.join("/");
  if (joined.startsWith("auth/") && !ALLOWED_AUTH.test(joined)) {
    return jsonError(404, "not_found", "Not found.");
  }
  const unsafe = !["GET", "HEAD"].includes(req.method);
  if (unsafe && !isSameOrigin(req)) return jsonError(403, "bad_origin", "Cross-site request blocked.");

  const visitor = visitorHeaders(req.headers);

  // Uploads are the one place a body is not JSON. Pass the file through with its multipart boundary.
  const contentType = req.headers.get("content-type") ?? "";
  const multipart = joined === "files" && contentType.startsWith("multipart/form-data");
  const body = !unsafe ? undefined : multipart ? await req.arrayBuffer() : await req.text();
  const url = `${apiBase()}/${joined}${req.nextUrl.search}`;
  // A booking is sent once however many times it is retried: the API needs the same key on every retry.
  const idempotencyKey = req.headers.get("idempotency-key")?.slice(0, 255);
  const call = (token: string) =>
    fetch(url, {
      method: req.method,
      headers: {
        ...visitor,
        // So a notification subscription can be listed by the browser it belongs to.
        ...(joined === "push/subscriptions" ? { "user-agent": req.headers.get("user-agent") ?? "" } : {}),
        authorization: `Bearer ${token}`,
        ...(idempotencyKey ? { "idempotency-key": idempotencyKey } : {}),
        ...(body ? { "content-type": multipart ? contentType : "application/json" } : {}),
      },
      body: body || undefined,
      cache: "no-store",
    }).catch(() => null);

  const result = await callAsUser(req, visitor, call);
  if (!result.ok) return result.response;
  const { upstream, fresh } = result;

  const text = await upstream.text();
  const headers: Record<string, string> = {
    "content-type": upstream.headers.get("content-type") ?? "application/json",
  };
  // The directory reports how many people match in this header.
  const total = upstream.headers.get("x-total-count");
  if (total) headers["x-total-count"] = total;
  const res = new NextResponse(upstream.status === 204 ? null : text, { status: upstream.status, headers });
  if (fresh) setAuthCookies(req, res, fresh);
  return res;
}

export { handler as GET, handler as POST, handler as PUT, handler as PATCH, handler as DELETE };
