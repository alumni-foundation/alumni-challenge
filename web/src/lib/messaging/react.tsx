"use client";

/**
 * Messaging for the whole app: one store and one live connection per browser tab. The provider sits above every page, so
 * moving between pages keeps the same connection. The signed-in app shell says who is signed in (useLiveSession), and
 * signing out closes the connection and forgets everything.
 */
import { createContext, useContext, useEffect, useState, useSyncExternalStore } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { api, apiPage } from "@/lib/api/client";
import type { Conversation, Message, UnreadCount } from "@/lib/api/types";
import { newIdempotencyKey } from "@/lib/events";
import { LiveConnection } from "./connection";
import { MessagingController, type MessagingApi } from "./controller";
import { emptyState, type MessagingState } from "./state";

export const messagingApi: MessagingApi = {
  conversations: (limit, offset) => apiPage<Conversation>(`conversations?limit=${limit}&offset=${offset}`),
  conversation: (id) => api<Conversation>(`conversations/${encodeURIComponent(id)}`),
  start: (userId) => api<Conversation>("conversations", { method: "POST", body: { user_id: userId } }),
  remove: (id) => api(`messages/${encodeURIComponent(id)}`, { method: "DELETE" }),
  report: (id, reason) => api("reports", { method: "POST", body: { target_type: "message", target_id: id, reason } }),
  messages: (id, q) => {
    const params = new URLSearchParams({ limit: String(q.limit), ...(q.before ? { before: q.before } : {}) });
    return api<Message[]>(`conversations/${encodeURIComponent(id)}/messages?${params}`);
  },
  send: (id, body, key) =>
    api<Message>(`conversations/${encodeURIComponent(id)}/messages`, {
      method: "POST",
      body: { body },
      headers: { "Idempotency-Key": key },
      // A request that never answers must end as "failed", with its Retry button.
      signal: AbortSignal.timeout(20_000),
    }),
  markRead: (id) => api(`conversations/${encodeURIComponent(id)}/read`, { method: "POST" }),
  unread: () => api<UnreadCount>("messages/unread-count"),
};

export type MessagingSession = {
  controller: MessagingController;
  start: (userId: string) => void;
  /** Closes the connection but keeps what is loaded. */
  pause: () => void;
  signOut: () => void;
  retryNow: () => void;
};

function createSession(queryClient: QueryClient): MessagingSession {
  const controller = new MessagingController({
    api: messagingApi,
    newKey: newIdempotencyKey,
    storage: {
      getItem: (k) => window.sessionStorage.getItem(k),
      setItem: (k, v) => window.sessionStorage.setItem(k, v),
      removeItem: (k) => window.sessionStorage.removeItem(k),
    },
    // A refused send means these two lists are out of date.
    onRefused: () => {
      void queryClient.invalidateQueries({ queryKey: ["blocked"] });
      void queryClient.invalidateQueries({ queryKey: ["connections"] });
    },
  });
  const connection = new LiveConnection({
    onReady: () => void controller.ready(),
    onEvent: (event) => controller.receive(event),
  });
  return {
    controller,
    start(userId) {
      if (controller.getState().userId !== userId) connection.stop();
      controller.signIn(userId);
      controller.setVisible(document.visibilityState === "visible");
      connection.start();
    },
    pause: () => connection.stop(),
    signOut() {
      connection.stop();
      controller.signOut();
    },
    retryNow: () => connection.retryNow(),
  };
}

const Context = createContext<MessagingSession | null>(null);

/** `session` is for tests, which bring their own. */
export function MessagingProvider({ session: given, children }: { session?: MessagingSession; children: React.ReactNode }) {
  const queryClient = useQueryClient();
  const [session] = useState(() => given ?? createSession(queryClient));
  useEffect(() => {
    const onVisibility = () => session.controller.setVisible(document.visibilityState === "visible");
    const onOnline = () => session.retryNow();
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("online", onOnline);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("online", onOnline);
      session.pause();
    };
  }, [session]);
  return <Context.Provider value={session}>{children}</Context.Provider>;
}

export function useMessagingSession(): MessagingSession {
  const session = useContext(Context);
  if (!session) throw new Error("MessagingProvider is missing");
  return session;
}

/** Opens the live connection for the signed-in person. It stays open until sign-out. */
export function useLiveSession(userId: string | undefined) {
  const session = useMessagingSession();
  useEffect(() => {
    if (userId) session.start(userId);
  }, [session, userId]);
}

const SERVER_STATE = emptyState();

/** One part of the messaging state. The selector must return something already in the state, not a new object. */
export function useMessaging<T>(selector: (state: MessagingState) => T): T {
  const { controller } = useMessagingSession();
  return useSyncExternalStore(controller.subscribe, () => selector(controller.getState()), () => selector(SERVER_STATE));
}

/** Unread messages in total, kept current by the live connection. Null until first known. */
export const useUnreadMessages = () => useMessaging((s) => s.unread?.unread_count ?? null);
