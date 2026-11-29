import { afterEach, describe, expect, it, vi } from "vitest";

const calls: string[] = [];
vi.mock("@/lib/api/client", () => ({
  ApiError: class extends Error {},
  api: async (path: string) => {
    calls.push(path);
    // The server is slow to answer, so a sign-out can arrive in the middle of a sync.
    await new Promise((resolve) => setTimeout(resolve, 5));
    return { enabled: true, public_key: "AAAA" };
  },
}));

afterEach(() => vi.unstubAllGlobals());

describe("signing out while the subscription is still being saved", () => {
  it("removes it last, so it stays removed", async () => {
    let subscribed = true;
    const subscription = {
      endpoint: "https://fcm.googleapis.com/fcm/send/x",
      options: { applicationServerKey: new Uint8Array([0, 0, 0]).buffer },
      toJSON: () => ({ endpoint: "https://fcm.googleapis.com/fcm/send/x", keys: {} }),
      unsubscribe: async () => {
        subscribed = false;
        return true;
      },
    };
    const registration = { pushManager: { getSubscription: async () => (subscribed ? subscription : null), subscribe: async () => subscription } };
    const stored = new Map([["ac_push_user", "me"]]);
    vi.stubGlobal("window", {
      addEventListener: () => {}, // the install helper listens as it loads
      PushManager: {},
      Notification: {},
      localStorage: { getItem: (k: string) => stored.get(k) ?? null, setItem: (k: string, v: string) => stored.set(k, v), removeItem: (k: string) => stored.delete(k) },
    });
    vi.stubGlobal("Notification", { permission: "granted" });
    vi.stubGlobal("navigator", { serviceWorker: { ready: Promise.resolve(registration), getRegistration: async () => registration } });
    const { forgetPushOnSignOut, syncPush } = await import("./push");

    const syncing = syncPush("me");
    await forgetPushOnSignOut();
    await syncing;

    expect(calls).toEqual(["push/config", "push/subscriptions", "push/subscriptions/remove"]);
    expect(subscribed).toBe(false);
    expect(stored.has("ac_push_user")).toBe(false);
  });
});
