/** Stand-ins shared by the messaging tests. Not used by the app. */
import { vi } from "vitest";
import type { Conversation, Message } from "@/lib/api/types";
import { MessagingController, type MessagingApi } from "./controller";

export const ME = "me";
export const THEM = "them";

/** A time `n` seconds into a fixed day, in the API's form. */
export const at = (n: number) => new Date(Date.UTC(2026, 4, 4, 9, 0, n)).toISOString();

export const message = (n: number, over: Partial<Message> = {}): Message => ({
  id: `m${String(n).padStart(3, "0")}`,
  conversation_id: "c1",
  sender_id: THEM,
  body: `Message ${n}`,
  deleted: false,
  created_at: at(n),
  read_at: null,
  ...over,
});

export const conversation = (id = "c1", n = 1, over: Partial<Conversation> = {}): Conversation => ({
  id,
  other_user_id: THEM,
  other_profile_id: "profile",
  other_full_name: "Baraka Sample",
  other_avatar_url: null,
  last_message: { id: `last-${id}`, sender_id: THEM, body: "Earlier", deleted: false, created_at: at(n) },
  unread_count: 0,
  updated_at: at(n),
  can_send: true,
  read_only_reason: null,
  ...over,
});

export function fakeApi() {
  return {
    conversations: vi.fn<MessagingApi["conversations"]>(async () => ({ items: [conversation()], total: 1 })),
    conversation: vi.fn<MessagingApi["conversation"]>(async (id) => conversation(id)),
    start: vi.fn<MessagingApi["start"]>(async () => conversation()),
    remove: vi.fn<MessagingApi["remove"]>(async () => undefined),
    report: vi.fn<MessagingApi["report"]>(async () => undefined),
    messages: vi.fn<MessagingApi["messages"]>(async () => [message(1)]),
    send: vi.fn<MessagingApi["send"]>(async (id, body) => message(100, { conversation_id: id, sender_id: ME, body })),
    markRead: vi.fn<MessagingApi["markRead"]>(async () => undefined),
    unread: vi.fn<MessagingApi["unread"]>(async () => ({ unread_count: 0, unread_conversations: 0 })),
  };
}

export function memoryStorage() {
  const data = new Map<string, string>();
  return {
    data,
    getItem: (k: string) => data.get(k) ?? null,
    setItem: (k: string, v: string) => void data.set(k, v),
    removeItem: (k: string) => void data.delete(k),
  };
}

export function makeController(api = fakeApi(), storage = memoryStorage()) {
  let keys = 0;
  const controller = new MessagingController({ api, newKey: () => `key-${++keys}`, storage, wait: async () => {}, now: () => new Date(at(200)) });
  controller.signIn(ME);
  return { controller, api, storage };
}

/** Lets pending promises finish. */
export const settle = () => new Promise<void>((resolve) => setTimeout(resolve, 0));
