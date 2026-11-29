/**
 * Holds the messaging state for the signed-in tab and does the work: loading, sending, retrying, marking read and taking
 * in live events. It knows nothing about React; the API calls are passed in, so tests drive it directly.
 */
import { ApiError } from "@/lib/api/client";
import type { Conversation, Message, UnreadCount } from "@/lib/api/types";
import {
  applyEvent,
  applyNewestPage,
  applyOlderPage,
  bumpConversation,
  emptyState,
  emptyThread,
  mergeConversations,
  mergeMessages,
  keepConversation, patchConversation,
  setThread,
  type LiveEvent,
  type MessagingState,
  type Pending,
  type Thread,
} from "./state";
import { normalizeBody } from "./format";

export const THREAD_PAGE = 30;
export const LIST_PAGE = 50;
const MAX_PAGE = 100;
/** How long to wait before asking again when the API says the first attempt is still being handled. */
const IN_PROGRESS_WAIT_MS = 2000;
const IN_PROGRESS_TRIES = 20;

export type MessagingApi = {
  conversations: (limit: number, offset: number) => Promise<{ items: Conversation[]; total: number | null }>;
  conversation: (conversationId: string) => Promise<Conversation>;
  /** The conversation with this person, made if there is none yet. */
  start: (userId: string) => Promise<Conversation>;
  remove: (messageId: string) => Promise<unknown>;
  report: (messageId: string, reason: string) => Promise<unknown>;
  messages: (conversationId: string, q: { limit: number; before?: string }) => Promise<Message[]>;
  send: (conversationId: string, body: string, idempotencyKey: string) => Promise<Message>;
  markRead: (conversationId: string) => Promise<unknown>;
  unread: () => Promise<UnreadCount>;
};

type Options = {
  api: MessagingApi;
  newKey: () => string;
  /** Where unsent messages and drafts survive a reload (sessionStorage in the browser). */
  storage?: Pick<Storage, "getItem" | "setItem" | "removeItem">;
  wait?: (ms: number) => Promise<void>;
  now?: () => Date;
  /** Called when a send is refused because the thread may no longer be written to. */
  onRefused?: () => void;
};

const storageKey = (userId: string) => `ac_messages:${userId}`;
const READ_ONLY_CODES = new Set(["conversation_read_only", "blocked_by_you", "not_connected"]);
const clamp = (n: number, low: number, high: number) => Math.min(Math.max(n, low), high);

export class MessagingController {
  private state: MessagingState = emptyState();
  private listeners = new Set<() => void>();
  private incoming = new Set<(m: Message) => void>();
  private active: string | null = null;
  private visible = true;
  /** Changes at every sign-in and sign-out, so that a late reply for the previous person is thrown away. */
  private session = 0;
  private listRequest = 0;
  private queues = new Map<string, Promise<void>>();
  private reading = new Set<string>();
  private reconcile: ReturnType<typeof setTimeout> | null = null;

  constructor(private readonly options: Options) {}

  getState = () => this.state;
  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => void this.listeners.delete(listener);
  };
  /** New messages from the other person in the open thread, for the screen-reader announcement. */
  onIncoming = (listener: (m: Message) => void) => {
    this.incoming.add(listener);
    return () => void this.incoming.delete(listener);
  };

  private set(next: MessagingState) {
    if (next === this.state) return;
    const unsent = next.outbox !== this.state.outbox || next.drafts !== this.state.drafts || next.reported !== this.state.reported;
    this.state = next;
    if (unsent) this.save();
    for (const listener of this.listeners) listener();
  }

  /* ---- Session ---------------------------------------------------------------------------- */

  signIn(userId: string) {
    if (this.state.userId === userId) return;
    this.reset();
    this.set({ ...emptyState(userId), ...this.restore(userId) });
  }

  /** Forgets everything, unsent text included: nothing may linger for whoever signs in next. */
  signOut() {
    const userId = this.state.userId;
    if (userId) this.options.storage?.removeItem(storageKey(userId));
    this.reset();
    this.set(emptyState());
  }

  private reset() {
    this.session++;
    this.queues.clear();
    this.reading.clear();
    this.active = null;
    if (this.reconcile) clearTimeout(this.reconcile);
    this.reconcile = null;
  }

  private save() {
    const { userId, outbox, drafts, reported } = this.state;
    if (!userId) return;
    try {
      this.options.storage?.setItem(storageKey(userId), JSON.stringify({ outbox, drafts, reported }));
    } catch {
      // Full or blocked storage only costs surviving a reload.
    }
  }

  private restore(userId: string): Partial<MessagingState> {
    try {
      const saved = JSON.parse(this.options.storage?.getItem(storageKey(userId)) ?? "null") as Partial<Pick<MessagingState, "outbox" | "drafts" | "reported">> | null;
      if (!saved) return {};
      // Whatever was still on its way when the page went is unknown now. Retry, with its key, settles it.
      const outbox = Object.fromEntries(
        Object.entries(saved.outbox ?? {}).map(([id, list]) => [
          id,
          list.map((p): Pending => (p.status === "sending" ? { ...p, status: "failed", error: { code: "interrupted", message: "" } } : p)),
        ]),
      );
      return { outbox, drafts: saved.drafts ?? {}, reported: saved.reported ?? {} };
    } catch {
      return {};
    }
  }

  /* ---- Loading ---------------------------------------------------------------------------- */

  async loadConversations(): Promise<void> {
    const session = this.session;
    const request = ++this.listRequest;
    const { items, status } = this.state.conversations;
    if (status !== "ready") this.set({ ...this.state, conversations: { ...this.state.conversations, status: "loading" } });
    try {
      const page = await this.options.api.conversations(clamp(items.length, LIST_PAGE, MAX_PAGE), 0);
      if (session !== this.session || request !== this.listRequest) return;
      this.set({
        ...this.state,
        conversations: {
          ...this.state.conversations,
          status: "ready",
          items: mergeConversations(this.state.conversations.items, page.items),
          total: page.total,
        },
      });
      void this.markReadIfNeeded();
    } catch {
      if (session !== this.session || request !== this.listRequest) return;
      if (this.state.conversations.status !== "ready") this.set({ ...this.state, conversations: { ...this.state.conversations, status: "error" } });
    }
  }

  /** The next page of the list. False when nothing more could be added. */
  async loadMoreConversations(): Promise<boolean> {
    const session = this.session;
    const { items, total, loadingMore } = this.state.conversations;
    if (loadingMore || total === null || items.length >= total) return false;
    this.set({ ...this.state, conversations: { ...this.state.conversations, loadingMore: true } });
    try {
      const page = await this.options.api.conversations(LIST_PAGE, items.length);
      if (session !== this.session) return false;
      const merged = mergeConversations(this.state.conversations.items, page.items);
      this.set({ ...this.state, conversations: { ...this.state.conversations, items: merged, total: page.total, loadingMore: false } });
      return merged.length > items.length;
    } catch {
      if (session === this.session) this.set({ ...this.state, conversations: { ...this.state.conversations, loadingMore: false } });
      return false;
    }
  }

  /** Reads one conversation, for a thread opened by its address and to see whether it can still be written to. */
  async findConversation(id: string): Promise<"found" | "missing" | "error"> {
    const session = this.session;
    try {
      const row = await this.options.api.conversation(id);
      if (session === this.session) this.set(keepConversation(this.state, row));
      return "found";
    } catch (e) {
      // 422: the address does not hold an id.
      return e instanceof ApiError && (e.status === 404 || e.status === 422) ? "missing" : "error";
    }
  }

  /** The id of the conversation with this person. */
  async startConversation(userId: string): Promise<string> {
    const session = this.session;
    const row = await this.options.api.start(userId);
    if (session === this.session) {
      this.set(keepConversation(this.state, row));
      if (this.state.conversations.status === "ready") void this.loadConversations();
    }
    return row.id;
  }

  /* ---- Deleting and reporting -------------------------------------------------------------- */

  async deleteMessage(conversationId: string, messageId: string): Promise<void> {
    const session = this.session;
    await this.options.api.remove(messageId);
    if (session !== this.session) return;
    // The same change the live event makes, without waiting for it.
    this.receive({ type: "message.deleted", data: { conversation_id: conversationId, message_id: messageId } });
  }

  async report(messageId: string, reason: string): Promise<"sent" | "already"> {
    const session = this.session;
    let outcome: "sent" | "already" = "sent";
    try {
      await this.options.api.report(messageId, reason);
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 409)) throw e;
      outcome = "already";
    }
    if (session === this.session) this.set({ ...this.state, reported: { ...this.state.reported, [messageId]: true } });
    return outcome;
  }

  async refreshUnread(): Promise<void> {
    const session = this.session;
    try {
      const unread = await this.options.api.unread();
      if (session === this.session) this.set({ ...this.state, unread });
    } catch {
      // The next event or reconnect brings it.
    }
  }

  setActive(conversationId: string | null) {
    if (this.active === conversationId) return;
    this.active = conversationId;
    if (!conversationId) return;
    // The soft entrance belongs to the moment a message arrives, not to opening the thread again.
    this.patchThread(conversationId, (t) => ({ ...t, arrived: {} }));
    void this.openThread(conversationId);
  }

  setVisible(visible: boolean) {
    this.visible = visible;
    if (visible) void this.markReadIfNeeded();
  }

  private patchThread(id: string, change: (t: Thread) => Thread) {
    const thread = this.state.threads[id];
    if (thread) this.set(setThread(this.state, id, change(thread)));
  }

  /** Loads (or re-reads) the newest messages of a thread. */
  async openThread(id: string): Promise<void> {
    const session = this.session;
    const known = this.state.threads[id];
    if (!known) this.set(setThread(this.state, id, emptyThread()));
    else if (known.status !== "ready") this.set(setThread(this.state, id, { ...known, status: "loading" }));
    // Re-read as much as is on screen, so that changes made while disconnected show.
    const limit = clamp(this.state.threads[id]?.messages.length ?? 0, THREAD_PAGE, MAX_PAGE);
    try {
      const page = await this.options.api.messages(id, { limit });
      if (session !== this.session) return;
      this.patchThread(id, (t) => applyNewestPage(t, page, limit));
      void this.markReadIfNeeded();
    } catch (e) {
      if (session !== this.session) return;
      const missing = e instanceof ApiError && (e.status === 404 || e.status === 422);
      this.patchThread(id, (t) => (missing ? { ...t, status: "missing" } : t.status === "ready" ? t : { ...t, status: "error" }));
    }
  }

  async loadOlder(id: string): Promise<void> {
    const session = this.session;
    const thread = this.state.threads[id];
    const before = thread?.messages[0]?.id;
    if (!thread || !before || !thread.hasOlder || thread.loadingOlder) return;
    this.patchThread(id, (t) => ({ ...t, loadingOlder: true, olderFailed: false }));
    try {
      const page = await this.options.api.messages(id, { limit: THREAD_PAGE, before });
      if (session === this.session) this.patchThread(id, (t) => applyOlderPage(t, before, page, THREAD_PAGE));
    } catch {
      if (session === this.session) this.patchThread(id, (t) => ({ ...t, loadingOlder: false, olderFailed: true }));
    }
  }

  /* ---- Read state ------------------------------------------------------------------------- */

  /** Marks the open thread read, but only in a visible tab and only when something new is there. */
  async markReadIfNeeded(): Promise<void> {
    const session = this.session;
    const id = this.active;
    if (!id || !this.visible || this.reading.has(id)) return;
    const thread = this.state.threads[id];
    if (!thread || thread.status !== "ready") return;
    const unread = thread.messages.filter((m) => m.sender_id !== this.state.userId && m.read_at === null && !thread.deleted[m.id]);
    const row = this.state.conversations.items.find((c) => c.id === id);
    if (unread.length === 0 && !row?.unread_count) return;
    this.reading.add(id);
    let ok = false;
    try {
      await this.options.api.markRead(id);
      ok = true;
    } catch {
      // Tried again at the next message, reconnect or return to the tab.
    }
    if (session !== this.session) return;
    this.reading.delete(id);
    if (!ok) return;
    const readAt = (this.options.now?.() ?? new Date()).toISOString();
    const covered = new Set(unread.map((m) => m.id));
    this.patchThread(id, (t) => ({ ...t, messages: t.messages.map((m) => (covered.has(m.id) ? { ...m, read_at: readAt } : m)) }));
    this.set(patchConversation(this.state, id, { unread_count: 0 }));
    // Something may have arrived while the call was on its way.
    void this.markReadIfNeeded();
  }

  /* ---- Sending ---------------------------------------------------------------------------- */

  setDraft(conversationId: string, text: string) {
    this.set({ ...this.state, drafts: { ...this.state.drafts, [conversationId]: text } });
  }

  /** Shows the message at once and sends it. The key made here is used for every attempt at this message. */
  send(conversationId: string, text: string): Promise<void> {
    const body = normalizeBody(text);
    if (!body || !this.state.userId) return Promise.resolve();
    const pending: Pending = {
      key: this.options.newKey(),
      conversationId,
      body,
      createdAt: (this.options.now?.() ?? new Date()).toISOString(),
      status: "sending",
    };
    const outbox = { ...this.state.outbox, [conversationId]: [...(this.state.outbox[conversationId] ?? []), pending] };
    this.set({ ...this.state, outbox, drafts: { ...this.state.drafts, [conversationId]: "" } });
    return this.queue(pending);
  }

  retry(conversationId: string, key: string): Promise<void> {
    const pending = this.state.outbox[conversationId]?.find((p) => p.key === key);
    if (!pending || pending.status === "sending") return Promise.resolve();
    this.updatePending(conversationId, key, { status: "sending", error: undefined });
    return this.queue(pending);
  }

  /** One at a time per conversation, so that messages arrive in the order they were written. */
  private queue(pending: Pending): Promise<void> {
    const session = this.session;
    const previous = this.queues.get(pending.conversationId) ?? Promise.resolve();
    const next = previous.then(() => (session === this.session ? this.deliver(pending, session) : undefined));
    this.queues.set(pending.conversationId, next);
    return next;
  }

  private updatePending(conversationId: string, key: string, patch: Partial<Pending> | null) {
    const list = this.state.outbox[conversationId] ?? [];
    const next = patch === null ? list.filter((p) => p.key !== key) : list.map((p) => (p.key === key ? { ...p, ...patch } : p));
    this.set({ ...this.state, outbox: { ...this.state.outbox, [conversationId]: next } });
  }

  private async deliver({ conversationId: id, key, body }: Pending, session: number): Promise<void> {
    for (let attempt = 1; ; attempt++) {
      try {
        const message = await this.options.api.send(id, body, key);
        if (session !== this.session) return;
        this.confirm(key, message);
        return;
      } catch (e) {
        if (session !== this.session) return;
        const code = e instanceof ApiError ? e.code : "error";
        if (code === "idempotency_in_progress" && attempt < IN_PROGRESS_TRIES) {
          await (this.options.wait ?? ((ms) => new Promise((r) => setTimeout(r, ms))))(IN_PROGRESS_WAIT_MS);
          if (session !== this.session) return;
          continue;
        }
        const retryAfter = e instanceof ApiError ? e.retryAfter : undefined;
        const retryAt = retryAfter ? (this.options.now?.() ?? new Date()).getTime() + retryAfter * 1000 : undefined;
        this.updatePending(id, key, { status: "failed", error: { code, message: e instanceof ApiError ? e.message : "", retryAfter, retryAt } });
        if (READ_ONLY_CODES.has(code)) {
          this.set(patchConversation(this.state, id, { can_send: false, read_only_reason: null }));
          this.options.onRefused?.();
          void this.findConversation(id);
        }
        return;
      }
    }
  }

  /** The server has the message: it replaces the optimistic one, once. */
  private confirm(key: string, message: Message) {
    const id = message.conversation_id;
    this.updatePending(id, key, null);
    this.patchThread(id, (t) => mergeMessages(t, [message]));
    if (this.state.conversations.items.some((c) => c.id === id)) {
      const items = bumpConversation(this.state.conversations.items, message, false);
      this.set({ ...this.state, conversations: { ...this.state.conversations, items } });
    } else void this.loadConversations();
  }

  /* ---- Live ------------------------------------------------------------------------------- */

  receive(event: LiveEvent) {
    if (!this.state.userId) return;
    const watching = this.visible ? this.active : null;
    const fresh =
      event.type === "message.created" &&
      event.data.conversation_id === this.active &&
      event.data.sender_id !== this.state.userId &&
      !this.state.threads[event.data.conversation_id]?.messages.some((m) => m.id === event.data.id);
    if (event.type === "message.created") this.noteEcho(event.data);
    this.set(applyEvent(this.state, event, watching));
    if (event.type === "message.created") {
      if (fresh) for (const listener of this.incoming) listener(event.data);
      // A conversation that was hidden until its first message is not in the list yet.
      if (!this.state.conversations.items.some((c) => c.id === event.data.conversation_id)) void this.loadConversations();
      void this.markReadIfNeeded();
    }
    // The event does not say what the row's count is now.
    if (event.type === "message.deleted") this.reconcileSoon();
    if (event.type === "unread.changed") {
      const shown = this.state.conversations.items.reduce((sum, c) => sum + c.unread_count, 0);
      if (shown !== event.data.total) this.reconcileSoon();
    }
  }

  /**
   * My own message can be announced before the call that sent it returns. The pending copy is
   * marked so that it is not shown twice; it stays in the outbox until the call settles.
   */
  private noteEcho(m: Message) {
    if (m.sender_id !== this.state.userId) return;
    if (this.state.threads[m.conversation_id]?.messages.some((x) => x.id === m.id)) return;
    const match = this.state.outbox[m.conversation_id]?.find((p) => p.status === "sending" && !p.echoed && p.body === m.body);
    if (match) this.updatePending(m.conversation_id, match.key, { echoed: true });
  }

  /** Several events usually come together; one re-read covers them. */
  private reconcileSoon() {
    if (this.reconcile) return;
    this.reconcile = setTimeout(() => {
      this.reconcile = null;
      if (this.state.conversations.status === "ready") void this.loadConversations();
    }, 500);
  }

  /** The stream (re)opened. Nothing is replayed, so read the current state again. */
  async ready(): Promise<void> {
    // Threads that are not on screen are read afresh when next opened.
    const open = this.active && this.state.threads[this.active];
    this.set({ ...this.state, threads: open ? { [this.active as string]: open } : {} });
    const id = this.active;
    await Promise.all([this.loadConversations(), this.refreshUnread(), ...(id ? [this.openThread(id), this.findConversation(id)] : [])]);
  }
}
