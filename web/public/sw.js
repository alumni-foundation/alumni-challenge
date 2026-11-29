/*
 * The service worker. Hand-written and deliberately small.
 *
 * It answers only two kinds of request, both same-origin GETs:
 *   - page navigations: always from the network, with the offline page when there is no connection.
 *     Pages are never stored: they are personal and carry a one-time CSP nonce.
 *   - build assets and icons: from the cache first.
 * It also shows the notification for a new message.
 *
 * Everything else, including all of /api (sign-in, sign-out, the live event stream), never passes
 * through here. That allow-list is what keeps personal responses out of the cache: a worker cannot
 * see Set-Cookie, so it must not store anything that could carry one.
 *
 * The version comes from the address the page registers (/sw.js?v=<build>), so every deploy installs
 * a new worker, which takes over at once and deletes the old caches.
 */
const VERSION = new URL(self.location.href).searchParams.get("v") || "dev";
const SHELL = `ac-shell-${VERSION}`;
const STATIC = `ac-static-${VERSION}`;
const OFFLINE_URL = "/offline.html";
const PRECACHE = [OFFLINE_URL, "/icons/icon-192.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(SHELL)
      // "reload" skips the browser's HTTP cache, so a new version never precaches an old file.
      .then((cache) => cache.addAll(PRECACHE.map((url) => new Request(url, { cache: "reload" }))))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((key) => key !== SHELL && key !== STATIC).map((key) => caches.delete(key))))
      .then(() => self.clients.claim()),
  );
});

const isStaticAsset = (path) => path.startsWith("/_next/static/") || path.startsWith("/icons/");

/** Only a plain, successful, same-origin answer that does not forbid storing it. */
const mayStore = (res) => res.ok && res.type === "basic" && !/no-store|private/i.test(res.headers.get("cache-control") || "");

async function page(request) {
  try {
    return await fetch(request);
  } catch (error) {
    const offline = await caches.match(OFFLINE_URL, { cacheName: SHELL });
    if (offline) return offline;
    throw error;
  }
}

async function asset(event) {
  const hit = await caches.match(event.request);
  if (hit) return hit;
  const res = await fetch(event.request);
  if (mayStore(res)) {
    const copy = res.clone();
    // A full disk must not break the page: the answer is returned either way.
    event.waitUntil(caches.open(STATIC).then((cache) => cache.put(event.request, copy)).catch(() => {}));
  }
  return res;
}

self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname === "/api" || url.pathname.startsWith("/api/")) return;
  if (request.mode === "navigate") event.respondWith(page(request));
  else if (isStaticAsset(url.pathname)) event.respondWith(asset(event));
});

/* ---- Notifications. The push carries who wrote and which conversation, never the message. ---- */

const CONVERSATION_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const windows = () => self.clients.matchAll({ type: "window", includeUncontrolled: true });
const pathOf = (client) => new URL(client.url).pathname;

async function notify(data) {
  const id = typeof data.conversation_id === "string" && CONVERSATION_ID.test(data.conversation_id) ? data.conversation_id : null;
  const path = id ? `/messages/${id}` : "/messages";
  // Someone looking at the conversation has already seen the message arrive.
  if (id && (await windows()).some((c) => c.visibilityState === "visible" && pathOf(c) === path)) return;
  await self.registration.showNotification(typeof data.body === "string" ? data.body : "New message", {
    icon: "/icons/icon-192.png",
    // One per conversation: a newer message replaces the older notice, and still alerts.
    tag: id ? `conversation-${id}` : "messages",
    renotify: true,
    data: { path },
  });
}

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    // Unreadable: still say that something arrived.
  }
  event.waitUntil(notify(data || {}));
});

async function open(path) {
  const all = await windows();
  const there = all.find((c) => pathOf(c) === path);
  if (there) return there.focus();
  const [first] = all;
  if (first) {
    try {
      const focused = await first.focus();
      // Refused for a window this worker does not control: open a new one below.
      if (await focused.navigate(path)) return;
    } catch {}
  }
  return self.clients.openWindow(path);
}

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const path = event.notification.data?.path;
  // Only ever a page of this site.
  event.waitUntil(open(typeof path === "string" && path.startsWith("/messages") ? path : "/messages"));
});

