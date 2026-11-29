/** public/sw.js is plain script, so it is run here against a stand-in for the worker's globals. */
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { describe, expect, it, vi } from "vitest";

const source = readFileSync(new URL("../../../public/sw.js", import.meta.url), "utf8");
const ORIGIN = "https://app.example";
const ID = "dcb0e236-30d9-403b-9405-350948744592";

type FakeWindow = { url: string; visibilityState: "visible" | "hidden"; focus: ReturnType<typeof vi.fn>; navigate: ReturnType<typeof vi.fn> };

function fakeWindow(path: string, visibilityState: FakeWindow["visibilityState"] = "visible"): FakeWindow {
  const w: FakeWindow = { url: ORIGIN + path, visibilityState, focus: vi.fn(async () => w), navigate: vi.fn(async () => w) };
  return w;
}

function worker(windows: FakeWindow[] = []) {
  const listeners = new Map<string, (event: unknown) => void>();
  const showNotification = vi.fn(async () => {});
  const openWindow = vi.fn(async () => null);
  const self = {
    location: new URL(`${ORIGIN}/sw.js?v=test`),
    addEventListener: (type: string, listener: (event: unknown) => void) => listeners.set(type, listener),
    clients: { matchAll: async () => windows, openWindow },
    registration: { showNotification },
  };
  runInNewContext(source, { self, URL });
  async function fire(type: string, event: Record<string, unknown>) {
    let work: Promise<unknown> | undefined;
    listeners.get(type)!({ ...event, waitUntil: (p: Promise<unknown>) => (work = p), respondWith: (p: Promise<unknown>) => (work = p) });
    await work;
    return work !== undefined;
  }
  const push = (data: unknown) => fire("push", { data: { json: () => data } });
  const click = (path: unknown) => fire("notificationclick", { notification: { data: { path }, close: () => {} } });
  return { fire, push, click, showNotification, openWindow };
}

const message = { body: "New message from Amina", conversation_id: ID };

describe("service worker notifications", () => {
  it("shows who wrote, and remembers the conversation", async () => {
    const sw = worker([fakeWindow("/home")]);
    await sw.push(message);
    expect(sw.showNotification).toHaveBeenCalledWith("New message from Amina", expect.objectContaining({ tag: `conversation-${ID}`, data: { path: `/messages/${ID}` } }));
  });

  it("stays quiet while that conversation is on screen, but not when it is in the background", async () => {
    const open = worker([fakeWindow(`/messages/${ID}`)]);
    await open.push(message);
    expect(open.showNotification).not.toHaveBeenCalled();

    const hidden = worker([fakeWindow(`/messages/${ID}`, "hidden")]);
    await hidden.push(message);
    expect(hidden.showNotification).toHaveBeenCalledOnce();
  });

  it("never builds an address from something that is not a conversation id", async () => {
    const sw = worker();
    await sw.push({ body: "x", conversation_id: "../../evil" });
    expect(sw.showNotification).toHaveBeenCalledWith("x", expect.objectContaining({ data: { path: "/messages" } }));
  });

  it("focuses the window that already has the conversation", async () => {
    const there = fakeWindow(`/messages/${ID}`, "hidden");
    const sw = worker([fakeWindow("/home"), there]);
    await sw.click(`/messages/${ID}`);
    expect(there.focus).toHaveBeenCalledOnce();
    expect(sw.openWindow).not.toHaveBeenCalled();
  });

  it("takes an open window to the conversation, or opens one", async () => {
    const home = fakeWindow("/home");
    await worker([home]).click(`/messages/${ID}`);
    expect(home.navigate).toHaveBeenCalledWith(`/messages/${ID}`);

    const none = worker();
    await none.click(`/messages/${ID}`);
    expect(none.openWindow).toHaveBeenCalledWith(`/messages/${ID}`);
  });

  it("opens only pages of this site", async () => {
    const sw = worker();
    await sw.click("https://evil.example/");
    expect(sw.openWindow).toHaveBeenCalledWith("/messages");
  });
});

describe("service worker requests", () => {
  it("leaves the API, the event stream, sign-in and anything that writes alone", async () => {
    const sw = worker();
    for (const [path, method, mode] of [["/api/events", "GET", "cors"], ["/api/auth/logout", "POST", "cors"], ["/api/backend/auth/me", "GET", "cors"], ["/api/v1/files/1/content", "GET", "navigate"], ["/home?_rsc=1", "GET", "cors"], ["/login", "POST", "navigate"]]) {
      expect(await sw.fire("fetch", { request: { url: ORIGIN + path, method, mode } }), path).toBe(false);
    }
  });
});
