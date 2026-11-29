// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/api/client";
import type { Conversation } from "@/lib/api/types";
import { MessagingProvider, type MessagingSession } from "@/lib/messaging/react";
import { conversation, fakeApi, makeController, ME, message, THEM } from "@/lib/messaging/testing";
import { Thread } from "./thread";

beforeAll(() => {
  // jsdom has no CSS.escape; the ids here need no escaping.
  vi.stubGlobal("CSS", { escape: (s: string) => s });
});
afterEach(cleanup);

function show(api = fakeApi()) {
  const { controller } = makeController(api);
  const session: MessagingSession = { controller, start: () => {}, pause: () => {}, signOut: () => {}, retryNow: () => {} };
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  render(
    <QueryClientProvider client={queries}>
      <MessagingProvider session={session}>
        <Thread conversationId="c1" />
      </MessagingProvider>
    </QueryClientProvider>,
  );
  return { controller, api };
}

const box = () => screen.findByRole("textbox", { name: "Message" }) as Promise<HTMLTextAreaElement>;
async function type(text: string) {
  const field = await box();
  fireEvent.change(field, { target: { value: text } });
  return field;
}

describe("sending", () => {
  it("shows the message as sending at once, then as sent, and empties the box", async () => {
    let answer!: () => void;
    const api = fakeApi();
    api.send.mockImplementation((_id, body) => new Promise((resolve) => (answer = () => resolve(message(100, { sender_id: ME, body })))));
    show(api);
    const field = await type("Hello there");
    fireEvent.keyDown(field, { key: "Enter" });
    expect(screen.getByText("Hello there", { selector: "p" })).toBeTruthy();
    expect(screen.getByText("Sending…")).toBeTruthy();
    expect(field.value).toBe("");
    await waitFor(() => expect(api.send).toHaveBeenCalled());
    await act(async () => answer());
    expect(screen.queryByText("Sending…")).toBeNull();
    expect(screen.getByText("· Sent")).toBeTruthy();
    expect(screen.getAllByText("Hello there", { selector: "p" })).toHaveLength(1);
  });

  it("does not send on Shift+Enter, while composing a character, or when the box is blank", async () => {
    const { api } = show();
    const field = await type("Hello");
    fireEvent.keyDown(field, { key: "Enter", shiftKey: true });
    fireEvent.keyDown(field, { key: "Enter", isComposing: true });
    fireEvent.change(field, { target: { value: "   " } });
    fireEvent.keyDown(field, { key: "Enter" });
    expect(api.send).not.toHaveBeenCalled();
    expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("shows the counter only near the limit and stops a message that is too long", async () => {
    show();
    await type("x".repeat(100));
    expect(screen.queryByText(/\/ 2000/)).toBeNull();
    await type("x".repeat(1900));
    expect(screen.getByText("1900 / 2000")).toBeTruthy();
    await type("x".repeat(2001));
    expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("marks a failed message, keeps its text, and retries with the same key", async () => {
    const api = fakeApi();
    api.send.mockRejectedValueOnce(new ApiError(0, "network", "offline"));
    show(api);
    await type("Do not lose me");
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Not sent. Check your connection.");
    expect(screen.getByText("Do not lose me", { selector: "p" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Retry" })).toBeNull());
    expect(api.send.mock.calls.map((c) => c[2])).toEqual(["key-1", "key-1"]);
    expect(screen.getAllByText("Do not lose me", { selector: "p" })).toHaveLength(1);
  });

  it("says how long to wait after too many messages, then that it can be retried", async () => {
    const api = fakeApi();
    api.send.mockRejectedValueOnce(new ApiError(429, "rate_limited", "slow down", [], 1));
    const { controller } = show(api);
    await type("One more");
    // The test's clock is fixed in the past, so move the wait's end to just ahead of the real one.
    const clock = vi.spyOn(Date, "now");
    clock.mockReturnValue(Date.parse(message(200).created_at));
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Not sent. You’re sending too fast. Try again in 1 second.");
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("Not sent. You can try again now."), { timeout: 3000 });
    expect(controller.getState().outbox.c1).toHaveLength(1);
    clock.mockRestore();
  });
});

describe("the thread", () => {
  it("shows deleted messages and Seen under my last one", async () => {
    const api = fakeApi();
    api.messages.mockResolvedValue([message(1, { body: null, deleted: true }), message(2, { sender_id: ME, read_at: message(3).created_at })]);
    show(api);
    expect(await screen.findByText("Message deleted")).toBeTruthy();
    expect(screen.getByText("· Seen")).toBeTruthy();
  });

  it("turns Sent into Seen when the other person reads", async () => {
    const api = fakeApi();
    api.messages.mockResolvedValue([message(2, { sender_id: ME })]);
    const { controller } = show(api);
    expect(await screen.findByText("· Sent")).toBeTruthy();
    act(() => controller.receive({ type: "conversation.read", data: { conversation_id: "c1", reader_id: THEM, read_at: message(9).created_at } }));
    expect(screen.getByText("· Seen")).toBeTruthy();
  });

  it("announces a new message politely", async () => {
    const { controller } = show();
    await box();
    await screen.findByText("Message 1");
    act(() => controller.receive({ type: "message.created", data: message(10, { body: "Just in" }) }));
    expect(document.querySelector('[aria-live="polite"]')?.textContent).toBe("New message from Baraka Sample: Just in");
  });

  it("opens a conversation that the list does not hold", async () => {
    const api = fakeApi();
    api.conversation.mockResolvedValue(conversation("c1", 1, { other_full_name: "Opened By Link" }));
    show(api);
    expect(await screen.findByRole("heading", { name: "Opened By Link" })).toBeTruthy();
    expect(await box()).toBeTruthy();
    expect(api.conversations).not.toHaveBeenCalled();
  });

  it("says when a conversation does not exist", async () => {
    const api = fakeApi();
    api.messages.mockRejectedValue(new ApiError(404, "not_found", "no"));
    api.conversation.mockRejectedValue(new ApiError(404, "not_found", "no"));
    show(api);
    expect(await screen.findByText("This conversation isn’t available")).toBeTruthy();
  });
});

describe("read-only conversations", () => {
  const cases: [Conversation["read_only_reason"], string][] = [
    ["connection_ended", "You’re no longer connected, so you can’t send messages here."],
    ["blocked_by_you", "You’ve blocked this person, so you can’t send messages here."],
    ["unavailable", "This person isn’t available, so you can’t send messages here."],
  ];

  it.each(cases)("hides the send box and says why: %s", async (read_only_reason, text) => {
    const api = fakeApi();
    api.conversation.mockResolvedValue(conversation("c1", 1, { can_send: false, read_only_reason }));
    show(api);
    expect(await screen.findByText(text)).toBeTruthy();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Send" })).toBeNull();
  });

  it("switches to read-only when a send is refused, keeping the text with no Retry", async () => {
    const api = fakeApi();
    api.send.mockRejectedValue(new ApiError(403, "conversation_read_only", "no"));
    api.conversation
      .mockResolvedValueOnce(conversation())
      .mockResolvedValue(conversation("c1", 1, { can_send: false, read_only_reason: "connection_ended" }));
    show(api);
    await type("Are you there?");
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(await screen.findByText("You’re no longer connected, so you can’t send messages here.")).toBeTruthy();
    expect(screen.getByText("Are you there?", { selector: "p" })).toBeTruthy();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });
});
