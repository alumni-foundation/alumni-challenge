import { describe, expect, it } from "vitest";
import { applyEvent, applyNewestPage, applyOlderPage, emptyState, emptyThread, isSeen, mergeConversations, type MessagingState } from "./state";
import { at, conversation, ME, message, THEM } from "./testing";

const loaded = (...ids: number[]) => applyNewestPage(emptyThread(), ids.map((n) => message(n)), 30);
const withThread = (state: Partial<MessagingState> = {}): MessagingState => ({
  ...emptyState(ME),
  conversations: { status: "ready", items: [conversation("c2", 5), conversation("c1", 1)], total: 2, loadingMore: false },
  threads: { c1: loaded(1) },
  ...state,
});
const ids = (s: MessagingState) => s.threads.c1.messages.map((m) => m.id);
const created = (n: number, over = {}) => ({ type: "message.created" as const, data: message(n, over) });

describe("message.created", () => {
  it("adds the message to the thread and moves the conversation to the top with its preview", () => {
    const next = applyEvent(withThread(), created(10), null);
    expect(ids(next)).toEqual(["m001", "m010"]);
    expect(next.conversations.items.map((c) => c.id)).toEqual(["c1", "c2"]);
    expect(next.conversations.items[0]).toMatchObject({ unread_count: 1, updated_at: at(10), last_message: { id: "m010", body: "Message 10" } });
    expect(next.threads.c1.arrived).toEqual({ m010: true });
  });

  it("does not show or count a message twice", () => {
    const once = applyEvent(withThread(), created(10), null);
    const twice = applyEvent(once, created(10), null);
    expect(ids(twice)).toEqual(["m001", "m010"]);
    expect(twice.conversations.items[0].unread_count).toBe(1);
  });

  it("does not count a message in the thread on screen, nor one of my own", () => {
    expect(applyEvent(withThread(), created(10), "c1").conversations.items[0].unread_count).toBe(0);
    expect(applyEvent(withThread(), created(10, { sender_id: ME }), null).conversations.items[0].unread_count).toBe(0);
  });

  it("keeps messages in time order, microseconds included, when they arrive out of order", () => {
    let state = applyEvent(withThread(), created(12), null);
    state = applyEvent(state, created(11, { created_at: "2026-05-04T09:00:11.000002Z" }), null);
    state = applyEvent(state, created(9, { id: "m-early", created_at: "2026-05-04T09:00:11Z" }), null);
    expect(ids(state)).toEqual(["m001", "m-early", "m011", "m012"]);
    // The older arrivals do not take over the preview or move the row back.
    expect(state.conversations.items[0].last_message?.id).toBe("m012");
  });

  it("cuts the preview to the API's length", () => {
    const next = applyEvent(withThread(), created(10, { body: "x".repeat(500) }), null);
    expect(next.conversations.items[0].last_message?.body).toHaveLength(140);
  });
});

describe("message.deleted", () => {
  const gone = { type: "message.deleted" as const, data: { conversation_id: "c1", message_id: "m001" } };

  it("replaces the text in place, in the thread and in the list preview", () => {
    const state = withThread({
      conversations: { status: "ready", total: 1, loadingMore: false, items: [conversation("c1", 1, { last_message: { id: "m001", sender_id: THEM, body: "Message 1", deleted: false, created_at: at(1) } })] },
    });
    const next = applyEvent(state, gone, null);
    expect(next.threads.c1.messages).toMatchObject([{ id: "m001", body: null, deleted: true }]);
    expect(next.conversations.items[0].last_message).toMatchObject({ body: null, deleted: true });
  });

  it("stays deleted when a reply that was already on its way still has the text", () => {
    const next = applyEvent(withThread(), gone, null);
    expect(applyNewestPage(next.threads.c1, [message(1)], 30).messages[0]).toMatchObject({ body: null, deleted: true });
  });

  it("applies to a message that has not loaded yet", () => {
    const next = applyEvent(withThread({ threads: { c1: emptyThread() } }), gone, null);
    expect(applyNewestPage(next.threads.c1, [message(1)], 30).messages[0]).toMatchObject({ body: null, deleted: true });
  });
});

describe("conversation.read", () => {
  const thread = applyNewestPage(emptyThread(), [message(1, { sender_id: ME }), message(2), message(9, { sender_id: ME })], 30);
  const read = (reader_id: string) => ({ type: "conversation.read" as const, data: { conversation_id: "c1", reader_id, read_at: at(5) } });

  it("marks my messages up to that moment as seen, and no later ones", () => {
    const next = applyEvent(withThread({ threads: { c1: thread } }), read(THEM), null).threads.c1;
    expect(next.messages.map((m) => m.read_at)).toEqual([at(5), null, null]);
    expect(next.messages.map((m) => isSeen(next, m))).toEqual([true, true, false]);
  });

  it("is not undone by an older reply, and ignores my own reading", () => {
    const next = applyEvent(withThread({ threads: { c1: thread } }), read(THEM), null).threads.c1;
    expect(applyNewestPage(next, [message(1, { sender_id: ME })], 30).messages[0].read_at).toBe(at(5));
    const mine = withThread({ threads: { c1: thread } });
    expect(applyEvent(mine, read(ME), null)).toBe(mine);
  });
});

describe("unread.changed", () => {
  it("stores the total", () => {
    expect(applyEvent(withThread(), { type: "unread.changed", data: { total: 7 } }, null).unread?.unread_count).toBe(7);
  });

  it("clears every row when nothing is unread", () => {
    const state = withThread({ conversations: { status: "ready", total: 1, loadingMore: false, items: [conversation("c1", 1, { unread_count: 3 })] } });
    expect(applyEvent(state, { type: "unread.changed", data: { total: 0 } }, null).conversations.items[0].unread_count).toBe(0);
  });
});

describe("pages", () => {
  const range = (from: number, to: number) => Array.from({ length: to - from + 1 }, (_, i) => message(from + i));

  it("knows there is nothing older when a page is short", () => {
    expect(applyNewestPage(emptyThread(), range(1, 3), 30).hasOlder).toBe(false);
    expect(applyNewestPage(emptyThread(), range(1, 30).reverse(), 30).hasOlder).toBe(true);
  });

  it("keeps older messages when the newest page is read again", () => {
    let thread = applyNewestPage(emptyThread(), range(31, 60), 30);
    thread = applyOlderPage(thread, "m031", range(1, 30), 30);
    thread = applyNewestPage(thread, range(33, 62), 30);
    expect(thread.messages).toHaveLength(62);
    expect(thread.hasOlder).toBe(true);
  });

  it("drops what no longer joins up after more than a page was missed", () => {
    const thread = applyNewestPage(applyNewestPage(emptyThread(), range(1, 3), 30), range(50, 79), 30);
    expect(thread.messages[0].id).toBe("m050");
    expect(thread.hasOlder).toBe(true);
  });

  it("ignores an older page that no longer matches the oldest message", () => {
    const thread = applyNewestPage(emptyThread(), range(50, 79), 30);
    expect(applyOlderPage(thread, "m001", range(1, 3), 30).messages).toHaveLength(30);
  });

  it("does not let an older list reply undo a newer message", () => {
    const current = [conversation("c1", 20, { unread_count: 1 })];
    expect(mergeConversations(current, [conversation("c1", 10)])[0]).toMatchObject({ updated_at: at(20), unread_count: 1 });
    expect(mergeConversations(current, [conversation("c1", 30)])[0]).toMatchObject({ updated_at: at(30), unread_count: 0 });
  });
});
