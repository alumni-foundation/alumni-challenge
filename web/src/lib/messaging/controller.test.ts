import { describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/api/client";
import { sendProblem } from "./format";
import { conversation, fakeApi, makeController, ME, message, settle } from "./testing";

const fail = (status: number, code: string) => new ApiError(status, code, code);
const sentKeys = (api: ReturnType<typeof fakeApi>) => api.send.mock.calls.map((c) => c[2]);

async function opened(api = fakeApi()) {
  const made = makeController(api);
  await made.controller.loadConversations();
  made.controller.setActive("c1");
  await settle();
  return made;
}

describe("sending", () => {
  it("shows the message at once, then replaces it with the server's, once", async () => {
    const { controller } = await opened();
    const done = controller.send("c1", "  Hello\r\nthere  ");
    expect(controller.getState().outbox.c1).toMatchObject([{ body: "Hello\nthere", status: "sending" }]);
    await done;
    // The event for a message that is already there adds nothing.
    controller.receive({ type: "message.created", data: message(100, { sender_id: ME, body: "Hello\nthere" }) });
    expect(controller.getState().outbox.c1).toEqual([]);
    expect(controller.getState().threads.c1.messages.map((m) => m.id)).toEqual(["m001", "m100"]);
    expect(controller.getState().conversations.items[0].last_message?.id).toBe("m100");
  });

  it("marks the pending copy when its own announcement beats the reply, and keeps it if the call then fails", async () => {
    let refuse!: () => void;
    const api = fakeApi();
    api.send.mockImplementationOnce(() => new Promise((_, reject) => (refuse = () => reject(fail(0, "network")))));
    const { controller } = await opened(api);
    const done = controller.send("c1", "Hello");
    await settle();
    controller.receive({ type: "message.created", data: message(100, { sender_id: ME, body: "Hello" }) });
    expect(controller.getState().outbox.c1).toMatchObject([{ status: "sending", echoed: true }]);
    expect(controller.getState().threads.c1.arrived).toEqual({});
    refuse();
    await done;
    expect(controller.getState().outbox.c1).toMatchObject([{ status: "failed" }]);
  });

  it("keeps the same Idempotency-Key and text on every retry, and a new key for the next message", async () => {
    const api = fakeApi();
    api.send.mockRejectedValueOnce(fail(0, "network")).mockRejectedValueOnce(fail(429, "rate_limited"));
    const { controller } = await opened(api);
    await controller.send("c1", "Hello");
    await controller.retry("c1", "key-1");
    expect(controller.getState().outbox.c1).toMatchObject([{ status: "failed", body: "Hello", error: { code: "rate_limited" } }]);
    await controller.retry("c1", "key-1");
    await controller.send("c1", "Again");
    expect(sentKeys(api)).toEqual(["key-1", "key-1", "key-1", "key-2"]);
    expect(api.send.mock.calls.slice(0, 3).map((c) => c[1])).toEqual(["Hello", "Hello", "Hello"]);
  });

  it("sends once when Retry is pressed twice", async () => {
    const api = fakeApi();
    api.send.mockRejectedValueOnce(fail(0, "network"));
    const { controller } = await opened(api);
    await controller.send("c1", "Hello");
    await Promise.all([controller.retry("c1", "key-1"), controller.retry("c1", "key-1")]);
    expect(api.send).toHaveBeenCalledTimes(2);
  });

  it("waits and asks again, with the same key, while the first attempt is still being handled", async () => {
    const api = fakeApi();
    api.send.mockRejectedValueOnce(fail(409, "idempotency_in_progress"));
    const { controller } = await opened(api);
    await controller.send("c1", "Hello");
    expect(sentKeys(api)).toEqual(["key-1", "key-1"]);
    expect(controller.getState().outbox.c1).toEqual([]);
  });

  it("sends in the order written", async () => {
    let release!: () => void;
    const api = fakeApi();
    api.send.mockImplementationOnce(() => new Promise((resolve) => (release = () => resolve(message(100, { sender_id: ME })))));
    const { controller } = await opened(api);
    const first = controller.send("c1", "One");
    const second = controller.send("c1", "Two");
    await settle();
    expect(api.send).toHaveBeenCalledTimes(1);
    release();
    await Promise.all([first, second]);
    expect(api.send.mock.calls.map((c) => c[1])).toEqual(["One", "Two"]);
  });

  it.each(["conversation_read_only", "blocked_by_you", "not_connected"])("turns the thread read-only after %s and keeps the text", async (code) => {
    const api = fakeApi();
    api.send.mockRejectedValue(fail(403, code));
    api.conversation.mockResolvedValue(conversation("c1", 1, { can_send: false, read_only_reason: "connection_ended" }));
    api.conversations.mockResolvedValue({ items: [conversation("c1", 1, { can_send: false })], total: 1 });
    const { controller } = await opened(api);
    await controller.send("c1", "Hello");
    await settle();
    expect(controller.getState().conversations.items[0].can_send).toBe(false);
    expect(controller.getState().outbox.c1[0]).toMatchObject({ body: "Hello", status: "failed", error: { code } });
  });

  it("sends nothing for blank text", async () => {
    const { controller, api } = await opened();
    await controller.send("c1", "  \n ");
    expect(api.send).not.toHaveBeenCalled();
  });

  it("keeps an unconfirmed message and its key over a reload", async () => {
    const api = fakeApi();
    api.send.mockImplementationOnce(() => new Promise(() => {}));
    const first = await opened(api);
    void first.controller.send("c1", "Hello");
    first.controller.setDraft("c1", "half written");
    const again = makeController(fakeApi(), first.storage);
    expect(again.controller.getState().drafts.c1).toBe("half written");
    expect(again.controller.getState().outbox.c1).toMatchObject([{ key: "key-1", body: "Hello", status: "failed" }]);
    await again.controller.retry("c1", "key-1");
    expect(sentKeys(again.api)).toEqual(["key-1"]);
  });

  it("forgets everything at sign-out", async () => {
    const { controller, storage } = await opened();
    controller.setDraft("c1", "private");
    controller.signOut();
    expect(storage.data.size).toBe(0);
    expect(controller.getState()).toMatchObject({ userId: null, drafts: {}, threads: {} });
  });
});

describe("error messages", () => {
  it("are short and say when to try again", () => {
    const text = (code: string) => sendProblem({ code, message: "" });
    expect(text("not_connected")).toContain("no longer connected");
    expect(text("conversation_read_only")).toContain("can’t send");
    expect(text("blocked_by_you")).toContain("blocked");
    expect(text("rate_limited")).toContain("in about a minute");
  });
});

describe("read state", () => {
  const read = (api: ReturnType<typeof fakeApi>) => api.markRead.mock.calls.length;

  it("marks an open thread read once", async () => {
    const { controller, api } = await opened();
    await controller.markReadIfNeeded();
    expect(read(api)).toBe(1);
  });

  it("waits while the tab is hidden", async () => {
    const api = fakeApi();
    const { controller } = makeController(api);
    controller.setVisible(false);
    await controller.loadConversations();
    controller.setActive("c1");
    await settle();
    controller.receive({ type: "message.created", data: message(10) });
    await settle();
    expect(read(api)).toBe(0);
    controller.setVisible(true);
    await settle();
    expect(read(api)).toBe(1);
  });

  it("marks again when something new arrives, but not for my own", async () => {
    const { controller, api } = await opened();
    controller.receive({ type: "message.created", data: message(10, { sender_id: ME }) });
    await settle();
    expect(read(api)).toBe(1);
    controller.receive({ type: "message.created", data: message(11) });
    await settle();
    expect(read(api)).toBe(2);
  });
});

describe("live updates", () => {
  it("announces only new messages from the other person in the open thread", async () => {
    const { controller } = await opened();
    const heard = vi.fn();
    controller.onIncoming(heard);
    controller.receive({ type: "message.created", data: message(10) });
    controller.receive({ type: "message.created", data: message(10) });
    controller.receive({ type: "message.created", data: message(11, { sender_id: ME }) });
    controller.receive({ type: "message.created", data: message(12, { conversation_id: "c9" }) });
    expect(heard).toHaveBeenCalledTimes(1);
  });

  it("reads the list again for a conversation it does not know", async () => {
    const { controller, api } = await opened();
    api.conversations.mockClear();
    controller.receive({ type: "message.created", data: message(12, { conversation_id: "c9" }) });
    expect(api.conversations).toHaveBeenCalled();
  });

  it("on ready reads the list, the open thread and the unread count again", async () => {
    const { controller, api } = await opened();
    api.conversations.mockClear();
    api.messages.mockClear();
    api.messages.mockResolvedValue([message(1), message(2)]);
    await controller.ready();
    expect(api.conversations).toHaveBeenCalledTimes(1);
    expect(api.messages).toHaveBeenCalledWith("c1", { limit: 30 });
    expect(api.unread).toHaveBeenCalledTimes(1);
    expect(controller.getState().threads.c1.messages).toHaveLength(2);
  });

  it("reads a conversation opened by its address without adding it to the list", async () => {
    const api = fakeApi();
    const { controller } = makeController(api);
    await controller.loadConversations();
    expect(await controller.findConversation("old")).toBe("found");
    expect(controller.getState().opened.old.id).toBe("old");
    expect(controller.getState().conversations.items.map((c) => c.id)).toEqual(["c1"]);
    api.conversation.mockRejectedValue(fail(404, "not_found"));
    expect(await controller.findConversation("gone")).toBe("missing");
  });
});
