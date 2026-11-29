/**
 * Notifications for new messages (Web Push). The browser keeps a subscription, the API keeps a copy
 * of it, and `ac_push_user` remembers who turned it on in this browser, so that on a shared device
 * one person's notifications never carry over to the next.
 *
 * Permission is asked for only when the person turns the switch on.
 */
import { api, ApiError } from "@/lib/api/client";
import { isIos, isStandalone } from "./install";

export type PushConfig = { enabled: boolean; public_key: string | null };

export type PushState =
  /** The server has no keys, so there is nothing to turn on. */
  | "unavailable"
  /** iPhone and iPad allow notifications only for the app added to the Home Screen. */
  | "ios-install"
  | "unsupported"
  /** The person (or their browser) has refused this site. Only they can undo that. */
  | "blocked"
  | "off"
  | "on";

export type PushFacts = {
  serverEnabled: boolean;
  supported: boolean;
  ios: boolean;
  standalone: boolean;
  permission: NotificationPermission;
  /** This person turned it on here and the browser still holds a subscription. */
  subscribed: boolean;
};

export function pushState(f: PushFacts): PushState {
  if (!f.serverEnabled) return "unavailable";
  if (f.ios && !f.standalone) return "ios-install";
  if (!f.supported) return "unsupported";
  if (f.permission === "denied") return "blocked";
  return f.subscribed && f.permission === "granted" ? "on" : "off";
}

const OWNER = "ac_push_user";
const owner = {
  get: () => {
    try {
      return window.localStorage.getItem(OWNER);
    } catch {
      return null;
    }
  },
  set: (userId: string | null) => {
    try {
      if (userId) window.localStorage.setItem(OWNER, userId);
      else window.localStorage.removeItem(OWNER);
    } catch {
      // Private windows may refuse storage; the switch then starts as off next time.
    }
  },
};

const supported = () => "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;

const WORKER_WAIT_MS = 10_000;

/**
 * The service worker, waiting for it on a first visit, when this can run before it has registered.
 * Undefined where there is none (`next dev`, or a registration that failed), instead of waiting for ever.
 */
async function worker(): Promise<ServiceWorkerRegistration | undefined> {
  if (process.env.NODE_ENV === "development" && !(await navigator.serviceWorker.getRegistration())) return undefined;
  return Promise.race([navigator.serviceWorker.ready, new Promise<undefined>((resolve) => setTimeout(resolve, WORKER_WAIT_MS))]);
}

const currentSubscription = async () => (await worker())?.pushManager.getSubscription() ?? null;

export const keyBytes = (base64url: string) =>
  Uint8Array.from(atob(base64url.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));

const sameKey = (buffer: ArrayBuffer | null, key: Uint8Array) =>
  buffer !== null && buffer.byteLength === key.length && new Uint8Array(buffer).every((b, i) => b === key[i]);

/** The browser's subscription for the server's current key, made if there is none. */
async function browserSubscription(publicKey: string): Promise<PushSubscription> {
  const registration = await worker();
  if (!registration) throw new Error("Notifications need the installed or published app.");
  const key = keyBytes(publicKey);
  const existing = await registration.pushManager.getSubscription();
  if (existing && sameKey(existing.options.applicationServerKey, key)) return existing;
  // Made for an older key: the push service would refuse our messages.
  await existing?.unsubscribe();
  return registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
}

const save = (subscription: PushSubscription) => {
  const { endpoint, keys } = subscription.toJSON();
  return api("push/subscriptions", { method: "POST", body: { endpoint, keys } });
};

let queue: Promise<unknown> = Promise.resolve();

/** One change at a time, in the order asked: a sync still under way must not undo a sign-out that follows it. */
function inTurn<T>(change: () => Promise<T>): Promise<T> {
  const run = queue.then(change);
  queue = run.catch(() => {});
  return run;
}

async function register(userId: string, publicKey: string) {
  const subscription = await browserSubscription(publicKey);
  try {
    await save(subscription);
  } catch (error) {
    if (!(error instanceof ApiError) || error.code !== "subscription_in_use") throw error;
    await subscription.unsubscribe();
    await save(await browserSubscription(publicKey));
  }
  owner.set(userId);
}

export async function readPushState(userId: string, serverEnabled: boolean): Promise<PushState> {
  const can = supported();
  return pushState({
    serverEnabled,
    supported: can && (await worker()) !== undefined,
    ios: isIos(navigator.userAgent, navigator.maxTouchPoints),
    standalone: isStandalone(),
    permission: can ? Notification.permission : "default",
    subscribed: can && owner.get() === userId && (await currentSubscription()) !== null,
  });
}

/** Call straight from the click: browsers only show the permission question for a person's action. */
export async function enablePush(userId: string, publicKey: string): Promise<PushState> {
  const permission = await Notification.requestPermission();
  if (permission === "denied") return "blocked";
  if (permission !== "granted") return "off"; // closed the question without answering
  await inTurn(() => register(userId, publicKey));
  return "on";
}

export const disablePush = () => inTurn(disable);

async function disable() {
  if (!supported()) return;
  const subscription = await currentSubscription();
  owner.set(null);
  if (!subscription) return;
  try {
    await api("push/subscriptions/remove", { method: "POST", body: { endpoint: subscription.endpoint } });
  } finally {
    // Whatever the server said, this browser stops receiving.
    await subscription.unsubscribe();
  }
}

/**
 * On opening the app: tell the server again (the sign-in may be new, the browser may have changed the
 * address), or drop a subscription that belongs to somebody else.
 */
export const syncPush = (userId: string) => inTurn(() => sync(userId));

async function sync(userId: string) {
  if (!supported()) return;
  if (owner.get() !== userId) {
    owner.set(null);
    await (await currentSubscription())?.unsubscribe();
    return;
  }
  if (Notification.permission !== "granted") return;
  const config = await api<PushConfig>("push/config");
  if (config.enabled && config.public_key) await register(userId, config.public_key);
}

/** Before signing out. Never holds the sign-out up for long, and never fails it. */
export async function forgetPushOnSignOut(timeoutMs = 3000) {
  if (typeof window === "undefined") return;
  await Promise.race([disablePush().catch(() => {}), new Promise((resolve) => setTimeout(resolve, timeoutMs))]);
}
