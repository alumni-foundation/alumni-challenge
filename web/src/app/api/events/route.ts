import { NextResponse, type NextRequest } from "next/server";
import { apiBase, setAuthCookies } from "@/lib/server/auth";
import { callAsUser } from "@/lib/server/session";
import { visitorHeaders } from "@/lib/server/visitor";

// Live updates (Server-Sent Events). A route of its own because the general proxy reads the whole
// reply before answering, and this reply never ends. Events: MESSAGING_API_WISHLIST.md.
export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(req: NextRequest) {
  const visitor = visitorHeaders(req.headers);
  const result = await callAsUser(req, visitor, (token) =>
    fetch(`${apiBase()}/events/stream`, {
      headers: { ...visitor, authorization: `Bearer ${token}`, accept: "text/event-stream" },
      cache: "no-store",
      // The browser going away ends the call to the API too, which frees the person's stream slot.
      signal: req.signal,
    }).catch(() => null),
  );
  if (!result.ok) return result.response;
  const { upstream, fresh } = result;

  const type = upstream.headers.get("content-type") ?? "application/json";
  const streaming = upstream.ok && type.startsWith("text/event-stream");
  const res = streaming
    ? new NextResponse(upstream.body, {
        status: 200,
        headers: {
          "content-type": type,
          // no-transform also stops this server compressing, which would hold events back.
          "cache-control": "no-cache, no-transform",
          "x-accel-buffering": "no",
          connection: "keep-alive",
        },
      })
    : new NextResponse(await upstream.text(), {
        status: upstream.status,
        headers: { "content-type": type, "cache-control": "no-store" },
      });
  if (fresh) setAuthCookies(req, res, fresh);
  return res;
}
