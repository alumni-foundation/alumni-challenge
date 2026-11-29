/**
 * The one live connection of a tab (GET /api/events, Server-Sent Events).
 *
 * The browser reconnects by itself after a network drop or when the server ends the stream. When a reconnect is answered
 * with an error it gives up for good and does not say why, so this asks an ordinary question that goes through the usual
 * sign-in refresh: signed out means stop; anything else means try again, waiting longer each time.
 */
import type { LiveEvent } from "./state";

const EVENT_TYPES: LiveEvent["type"][] = ["message.created", "message.deleted", "conversation.read", "unread.changed"];
const CLOSED = 2;
const FIRST_DELAY_MS = 1000;
const MAX_DELAY_MS = 30_000;

/** 1s, doubling to 30s, moved by up to a fifth either way so that many tabs do not return in step. */
export function backoffDelay(attempt: number, random: () => number = Math.random): number {
  const base = Math.min(FIRST_DELAY_MS * 2 ** attempt, MAX_DELAY_MS);
  return Math.min(Math.round(base * (0.8 + 0.4 * random())), MAX_DELAY_MS);
}

export type SessionCheck = "signed-in" | "signed-out" | "unknown";

/** Goes through the web app's proxy, which refreshes an expired sign-in. Unlike api(), a 401 does not move the page. */
export async function checkSession(): Promise<SessionCheck> {
  try {
    const res = await fetch("/api/backend/auth/me", { cache: "no-store" });
    if (res.status === 401) return "signed-out";
    return res.ok ? "signed-in" : "unknown";
  } catch {
    return "unknown";
  }
}

export type Source = Pick<EventSource, "readyState" | "close" | "addEventListener"> & { onerror: ((e: Event) => void) | null };

type Options = {
  onReady: () => void;
  onEvent: (event: LiveEvent) => void;
  createSource?: () => Source;
  check?: () => Promise<SessionCheck>;
  random?: () => number;
};

export class LiveConnection {
  private source: Source | null = null;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private attempt = 0;
  private running = false;
  /** Changes at every start and stop, so that an answer from before is ignored. */
  private generation = 0;

  constructor(private readonly options: Options) {}

  start() {
    if (this.running) return;
    this.running = true;
    this.attempt = 0;
    this.generation++;
    this.open();
  }

  stop() {
    this.running = false;
    this.generation++;
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    this.source?.close();
    this.source = null;
  }

  /** The network is back: there is no reason to keep waiting. */
  retryNow() {
    if (!this.timer) return;
    clearTimeout(this.timer);
    this.timer = null;
    this.open();
  }

  private open() {
    const source = this.options.createSource?.() ?? (new EventSource("/api/events") as Source);
    this.source = source;
    source.addEventListener("ready", () => {
      if (this.source !== source) return;
      this.attempt = 0;
      this.options.onReady();
    });
    for (const type of EVENT_TYPES) {
      source.addEventListener(type, (e) => {
        if (this.source !== source) return;
        let data: unknown;
        try {
          data = JSON.parse((e as MessageEvent<string>).data);
        } catch {
          return;
        }
        this.options.onEvent({ type, data } as LiveEvent);
      });
    }
    source.onerror = () => {
      // Still "connecting" means the browser is retrying on its own.
      if (this.source !== source || source.readyState !== CLOSED) return;
      source.close();
      this.source = null;
      void this.recover(this.generation);
    };
  }

  private async recover(generation: number) {
    const session = await (this.options.check ?? checkSession)();
    if (generation !== this.generation) return;
    if (session === "signed-out") {
      this.running = false;
      return;
    }
    this.timer = setTimeout(() => {
      this.timer = null;
      this.open();
    }, backoffDelay(this.attempt++, this.options.random));
  }
}
