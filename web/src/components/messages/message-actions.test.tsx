// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { MessagesLink } from "@/components/shell/messages-link";
import { ToastProvider } from "@/components/ui";
import { ApiError } from "@/lib/api/client";
import { MessagingProvider, type MessagingSession } from "@/lib/messaging/react";
import { conversation, fakeApi, makeController, ME, memoryStorage, message, THEM } from "@/lib/messaging/testing";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MessageButton } from "./message-button";
import { Thread } from "./thread";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }), usePathname: () => "/home" }));

beforeAll(() => {
  vi.stubGlobal("CSS", { escape: (s: string) => s });
  // jsdom has no modal dialogs.
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function () {
    this.open = false;
  };
});
afterEach(() => {
  cleanup();
  push.mockClear();
});

function show(node: React.ReactNode, api = fakeApi(), storage = memoryStorage()) {
  const { controller } = makeController(api, storage);
  const session: MessagingSession = { controller, start: () => {}, pause: () => {}, signOut: () => {}, retryNow: () => {} };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MessagingProvider session={session}>
        <ToastProvider>{node}</ToastProvider>
      </MessagingProvider>
    </QueryClientProvider>,
  );
  return { controller, api, storage };
}

describe("the Message button", () => {
  it("gets or makes the conversation with that person and opens it", async () => {
    const api = fakeApi();
    api.start.mockResolvedValue(conversation("c9"));
    show(<MessageButton userId={THEM} name="Baraka Sample" />, api);
    const button = screen.getByRole("button", { name: /^Message ?Baraka Sample$/ });
    fireEvent.click(button);
    fireEvent.click(button);
    await waitFor(() => expect(push).toHaveBeenCalledWith("/messages/c9"));
    expect(api.start.mock.calls).toEqual([[THEM]]);
  });

  it("stays put and says why when the API refuses", async () => {
    const api = fakeApi();
    api.start.mockRejectedValue(new ApiError(429, "rate_limited", "slow down", [], 1800));
    show(<MessageButton userId={THEM} />, api);
    fireEvent.click(screen.getByRole("button", { name: "Message" }));
    expect(await screen.findByText(/Try again in 30 minutes/)).toBeTruthy();
    expect(push).not.toHaveBeenCalled();
  });
});

describe("the unread badge", () => {
  const link = () => screen.getByRole("link");

  it("is hidden at zero, counts, and stops at 99+", () => {
    const { controller } = show(<MessagesLink />);
    const total = (n: number) => act(() => controller.receive({ type: "unread.changed", data: { total: n } }));
    expect(link().getAttribute("aria-label")).toBe("Messages");
    total(0);
    expect(link().textContent).toBe("");
    total(7);
    expect(link().textContent).toBe("7");
    expect(link().getAttribute("aria-label")).toBe("Messages, 7 unread");
    total(99);
    expect(link().textContent).toBe("99");
    total(100);
    expect(link().textContent).toBe("99+");
    expect(link().getAttribute("aria-label")).toBe("Messages, 100 unread");
  });
});

const both = () => {
  const api = fakeApi();
  api.messages.mockResolvedValue([message(1, { body: "Their words" }), message(2, { sender_id: ME, body: "My words" })]);
  return api;
};
/** The options button of the message holding this text. */
async function options(text: string) {
  const bubble = await screen.findByText(text, { selector: "p" });
  fireEvent.click(bubble.closest("li")!.querySelector('[aria-label="Message options"]')!);
}

describe("deleting my message", () => {
  it("asks first, then shows Message deleted in its place", async () => {
    const { api } = show(<Thread conversationId="c1" />, both());
    await options("My words");
    expect(screen.queryByRole("menuitem", { name: "Report message" })).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: "Delete message" }));
    expect(api.remove).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Delete message" }));
    expect(await screen.findByText("Message deleted")).toBeTruthy();
    expect(screen.queryByText("My words")).toBeNull();
    expect(api.remove.mock.calls).toEqual([["m002"]]);
    // A deleted message has no menu.
    expect(screen.getAllByRole("button", { name: "Message options" })).toHaveLength(1);
  });

  it("keeps the message when cancelled or refused", async () => {
    const api = both();
    api.remove.mockRejectedValue(new ApiError(500, "error", "Not now."));
    show(<Thread conversationId="c1" />, api);
    await options("My words");
    fireEvent.click(screen.getByRole("menuitem", { name: "Delete message" }));
    fireEvent.click(screen.getByRole("button", { name: "Delete message" }));
    expect(await screen.findByText("Not now.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByText("My words", { selector: "p" })).toBeTruthy();
    expect(screen.queryByText("Message deleted")).toBeNull();
  });

  it("closes the menu on Escape and returns to its button", async () => {
    show(<Thread conversationId="c1" />, both());
    await options("My words");
    fireEvent.keyDown(screen.getByRole("menuitem"), { key: "Escape" });
    expect(screen.queryByRole("menu")).toBeNull();
    expect(document.activeElement?.getAttribute("aria-label")).toBe("Message options");
  });
});

describe("reporting their message", () => {
  async function report(reason: string) {
    await options("Their words");
    fireEvent.click(screen.getByRole("menuitem", { name: "Report message" }));
    fireEvent.click(screen.getByRole("radio", { name: reason }));
    fireEvent.click(screen.getByRole("button", { name: "Send report" }));
  }

  it("sends the chosen reason, thanks, and does not offer it again", async () => {
    const { api, storage } = show(<Thread conversationId="c1" />, both());
    await report("Harassment or bullying");
    expect(await screen.findByText("Thank you. Our moderators will take a look.")).toBeTruthy();
    expect(api.report.mock.calls).toEqual([["m001", "Harassment or bullying"]]);
    await options("Their words");
    const item = screen.getByRole("menuitem", { name: "Reported" });
    expect(item.getAttribute("aria-disabled")).toBe("true");
    fireEvent.click(item);
    expect(screen.queryByRole("radio")).toBeNull();
    // Remembered over a reload.
    const again = makeController(fakeApi(), storage);
    expect(again.controller.getState().reported).toEqual({ m001: true });
  });

  it("needs the detail for Something else", async () => {
    const { api } = show(<Thread conversationId="c1" />, both());
    await report("Something else");
    expect(api.report).not.toHaveBeenCalled();
    fireEvent.change(screen.getByRole("textbox", { name: "What happened?" }), { target: { value: "  asks for money " } });
    fireEvent.click(screen.getByRole("button", { name: "Send report" }));
    await waitFor(() => expect(api.report).toHaveBeenCalledWith("m001", "Something else: asks for money"));
  });

  it("treats an earlier report as done", async () => {
    const api = both();
    api.report.mockRejectedValue(new ApiError(409, "conflict", "You already have an open report on this."));
    show(<Thread conversationId="c1" />, api);
    await report("Hate speech");
    expect(await screen.findByText("You already reported this message.")).toBeTruthy();
    await options("Their words");
    expect(screen.getByRole("menuitem", { name: "Reported" })).toBeTruthy();
  });
});
