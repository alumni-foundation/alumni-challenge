/**
 * What the messages screens know, and the pure functions that change it. Nothing here fetches or renders.
 *
 * Three rules hold whatever order things arrive in (a reply to a request, a live event, a re-read after a reconnect):
 * a message appears once (by id), a deleted message never gets its text back, and a read message never turns unread.
 */
import type { Conversation, Message, UnreadCount } from "@/lib/api/types";

export const DELETED_TEXT = "Message deleted";
/** The API cuts the list preview at this many characters. */
const PREVIEW_LENGTH = 140;

export type Status = "idle" | "loading" | "ready" | "error";

export type Thread = {
  /** "missing": there is no such conversation for this person. */
  status: "loading" | "ready" | "error" | "missing";
  /** Oldest first. */
  messages: Message[];
  hasOlder: boolean;
  loadingOlder: boolean;
  olderFailed: boolean;
  /** Ids known to be deleted, so a reply that was already on its way cannot bring the text back. */
  deleted: Record<string, true>;
  /** The latest moment the other person is known to have read up to. */
  otherReadAt: string | null;
  /** Ids that arrived live while the thread was open (they get a soft entrance). */
  arrived: Record<string, true>;
};

/** A message of mine that the server has not confirmed. `key` is its Idempotency-Key, for every attempt. */
export type Pending = {
  key: string;
  conversationId: string;
  body: string;
  createdAt: string;
  status: "sending" | "failed";
  error?: { code: string; message: string; retryAfter?: number; retryAt?: number };
  /** The message has already been announced to us, while the call that sent it is still open. */
  echoed?: boolean;
};

export type MessagingState = {
  userId: string | null;
  /** Conversations opened by their id that the loaded list does not hold. */
  opened: Record<string, Conversation>;
  /** Messages I have reported, so that they are not offered for reporting again. */
  reported: Record<string, true>;
  conversations: { status: Status; items: Conversation[]; total: number | null; loadingMore: boolean };
  threads: Record<string, Thread>;
  outbox: Record<string, Pending[]>;
  drafts: Record<string, string>;
  unread: UnreadCount | null;
};

export const emptyState = (userId: string | null = null): MessagingState => ({
  userId,
  conversations: { status: "idle", items: [], total: null, loadingMore: false },
  opened: {},
  reported: {},
  threads: {},
  outbox: {},
  drafts: {},
  unread: null,
});

export const emptyThread = (): Thread => ({
  status: "loading",
  messages: [],
  hasOlder: false,
  loadingOlder: false,
  olderFailed: false,
  deleted: {},
  otherReadAt: null,
  arrived: {},
});

/* ---- Times and ordering ----------------------------------------------------------------- */

/** A key that sorts the API's UTC times correctly, microseconds included (some carry a fraction, some none). */
export function timeKey(iso: string): string {
  const m = /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(?:Z|\+00:00)$/.exec(iso);
  if (!m) return new Date(iso).toISOString().slice(0, -1) + "000";
  return `${m[1]}.${(m[2] ?? "").padEnd(6, "0").slice(0, 6)}`;
}
const compare = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0);
const byAge = (a: Message, b: Message) => compare(timeKey(a.created_at), timeKey(b.created_at)) || compare(a.id, b.id);
const newestFirst = (a: Conversation, b: Conversation) => compare(timeKey(b.updated_at), timeKey(a.updated_at)) || compare(a.id, b.id);
const later = (a: string | null, b: string | null) => (!a ? b : !b ? a : timeKey(a) >= timeKey(b) ? a : b);

/* ---- Messages ---------------------------------------------------------------------------- */

const asDeleted = <T extends { body: string | null; deleted: boolean }>(m: T): T => ({ ...m, body: null, deleted: true });

/** Adds or updates messages in a thread, keeping what is already known to be read or deleted. */
export function mergeMessages(thread: Thread, incoming: Message[]): Thread {
  const byId = new Map(thread.messages.map((m) => [m.id, m]));
  for (const m of incoming) {
    const known = byId.get(m.id);
    const merged = { ...m, read_at: m.read_at ?? known?.read_at ?? null };
    byId.set(m.id, thread.deleted[m.id] || known?.deleted ? asDeleted(merged) : merged);
  }
  return { ...thread, messages: [...byId.values()].sort(byAge) };
}

/**
 * The newest page, as fetched when a thread opens or after a reconnect. It is merged into what is already loaded. If more
 * was written than one page holds, the old messages no longer join up with the new ones, so they are dropped and can be
 * loaded again by scrolling up.
 */
export function applyNewestPage(thread: Thread, page: Message[], limit: number): Thread {
  const full = page.length >= limit;
  const oldest = page.length ? [...page].sort(byAge)[0] : null;
  const ids = new Set(page.map((m) => m.id));
  const joins = thread.messages.some((m) => ids.has(m.id));
  let base = thread;
  let hasOlder = thread.status === "ready" ? thread.hasOlder : full;
  if (!full) hasOlder = false;
  else if (oldest && !joins) {
    const kept = thread.messages.filter((m) => byAge(m, oldest) > 0);
    if (kept.length !== thread.messages.length) hasOlder = true;
    base = { ...thread, messages: kept };
  }
  return { ...mergeMessages(base, page), status: "ready", hasOlder };
}

/** An older page, fetched with `before` = the oldest message then loaded. Ignored if that is no longer the oldest. */
export function applyOlderPage(thread: Thread, before: string, page: Message[], limit: number): Thread {
  const settled = { ...thread, loadingOlder: false };
  if (thread.messages[0]?.id !== before) return settled;
  return { ...mergeMessages(settled, page), olderFailed: false, hasOlder: page.length >= limit };
}

/** True once the other person has read this message of mine. */
export const isSeen = (thread: Thread, m: Message) =>
  m.read_at !== null || (thread.otherReadAt !== null && timeKey(m.created_at) <= timeKey(thread.otherReadAt));

/* ---- Conversations ----------------------------------------------------------------------- */

/**
 * Rows from the server replace ours, except where ours already shows a newer message (a live event, or my own send, that
 * the reply was too early to include). Rows the reply does not mention stay.
 */
export function mergeConversations(current: Conversation[], incoming: Conversation[]): Conversation[] {
  const byId = new Map(current.map((c) => [c.id, c]));
  for (const row of incoming) {
    const known = byId.get(row.id);
    const stale = known && timeKey(known.updated_at) > timeKey(row.updated_at);
    byId.set(row.id, stale ? { ...row, last_message: known.last_message, updated_at: known.updated_at, unread_count: known.unread_count } : row);
  }
  return [...byId.values()].sort(newestFirst);
}

const preview = (m: Message) => ({
  id: m.id,
  sender_id: m.sender_id,
  body: m.body === null ? null : Array.from(m.body).slice(0, PREVIEW_LENGTH).join(""),
  deleted: m.deleted,
  created_at: m.created_at,
});

/** Moves a conversation to the top with this message as its preview, unless it already shows this one or a newer one. */
export function bumpConversation(items: Conversation[], m: Message, countUnread: boolean): Conversation[] {
  return items
    .map((c) => {
      if (c.id !== m.conversation_id) return c;
      const last = c.last_message;
      if (last && (last.id === m.id || timeKey(last.created_at) >= timeKey(m.created_at))) return c;
      return { ...c, last_message: preview(m), updated_at: m.created_at, unread_count: c.unread_count + (countUnread ? 1 : 0) };
    })
    .sort(newestFirst);
}

export const patchConversation = (state: MessagingState, id: string, patch: Partial<Conversation>): MessagingState => ({
  ...state,
  opened: state.opened[id] ? { ...state.opened, [id]: { ...state.opened[id], ...patch } } : state.opened,
  conversations: { ...state.conversations, items: state.conversations.items.map((c) => (c.id === id ? { ...c, ...patch } : c)) },
});

export const findIn = (state: MessagingState, id: string): Conversation | undefined =>
  state.conversations.items.find((c) => c.id === id) ?? state.opened[id];

/** Stores one conversation as just read. It joins the list only if it is already there, so that paging stays right. */
export function keepConversation(state: MessagingState, row: Conversation): MessagingState {
  const { items } = state.conversations;
  if (!items.some((c) => c.id === row.id)) return { ...state, opened: { ...state.opened, [row.id]: row } };
  return { ...state, conversations: { ...state.conversations, items: mergeConversations(items, [row]) } };
}

export const setThread = (state: MessagingState, id: string, thread: Thread): MessagingState => ({
  ...state,
  threads: { ...state.threads, [id]: thread },
});

/* ---- Live events (contract: MESSAGING_API_WISHLIST.md, "Live events") --------------------- */

export type LiveEvent =
  | { type: "message.created"; data: Message }
  | { type: "message.deleted"; data: { conversation_id: string; message_id: string } }
  | { type: "conversation.read"; data: { conversation_id: string; reader_id: string; read_at: string } }
  | { type: "unread.changed"; data: { total: number } };

/** `watching` is the conversation on screen in a visible tab, if any. */
export function applyEvent(state: MessagingState, event: LiveEvent, watching: string | null): MessagingState {
  switch (event.type) {
    case "message.created": {
      const m = event.data;
      const thread = state.threads[m.conversation_id];
      const mine = m.sender_id === state.userId;
      const isNew = !thread?.messages.some((x) => x.id === m.id);
      const next = thread
        ? setThread(state, m.conversation_id, {
            ...mergeMessages(thread, [m]),
            arrived: isNew && !mine ? { ...thread.arrived, [m.id]: true as const } : thread.arrived,
          })
        : state;
      const items = bumpConversation(next.conversations.items, m, !mine && isNew && watching !== m.conversation_id);
      return { ...next, conversations: { ...next.conversations, items } };
    }
    case "message.deleted": {
      const { conversation_id: id, message_id: gone } = event.data;
      const thread = state.threads[id];
      const next = thread
        ? setThread(state, id, {
            ...thread,
            deleted: { ...thread.deleted, [gone]: true },
            messages: thread.messages.map((m) => (m.id === gone ? asDeleted(m) : m)),
          })
        : state;
      const row = next.conversations.items.find((c) => c.id === id);
      return row?.last_message?.id === gone ? patchConversation(next, id, { last_message: asDeleted(row.last_message) }) : next;
    }
    case "conversation.read": {
      const { conversation_id: id, reader_id, read_at } = event.data;
      const thread = state.threads[id];
      if (!thread || reader_id === state.userId) return state;
      return setThread(state, id, {
        ...thread,
        otherReadAt: later(thread.otherReadAt, read_at),
        messages: thread.messages.map((m) =>
          m.sender_id === state.userId && m.read_at === null && timeKey(m.created_at) <= timeKey(read_at) ? { ...m, read_at } : m,
        ),
      });
    }
    case "unread.changed": {
      const total = event.data.total;
      const unread = { unread_count: total, unread_conversations: total === 0 ? 0 : (state.unread?.unread_conversations ?? 1) };
      // Nothing unread at all, for instance after reading on another device: no row keeps its dot.
      const items = total === 0 ? state.conversations.items.map((c) => (c.unread_count ? { ...c, unread_count: 0 } : c)) : state.conversations.items;
      return { ...state, unread, conversations: { ...state.conversations, items } };
    }
  }
}
