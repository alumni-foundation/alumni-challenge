"use client";

import { useSelectedLayoutSegment } from "next/navigation";
import { useEffect } from "react";
import { ConversationList } from "@/components/messages/conversation-list";
import { Card } from "@/components/ui";
import { useMessaging, useMessagingSession } from "@/lib/messaging/react";
import { cn } from "@/lib/utils";

/**
 * The list stays in place while threads change. On wide screens the list and the open thread sit side by side; on phones
 * the list is one screen and a thread covers the whole display, tab bar included, with a Back button.
 */
export default function MessagesLayout({ children }: { children: React.ReactNode }) {
  const selected = useSelectedLayoutSegment();
  const { controller } = useMessagingSession();
  const userId = useMessaging((s) => s.userId);

  // Fresh on every visit: whether someone can still be messaged may have changed on another page.
  useEffect(() => {
    if (userId) void controller.loadConversations();
  }, [controller, userId]);

  return (
    <div className="mx-auto max-w-[1280px]">
      <h1 className="sr-only">Messages</h1>
      <Card large className="flex h-[calc(100dvh-13rem)] min-h-[26rem] overflow-hidden p-0! lg:h-[calc(100dvh-7.5rem)]">
        <section aria-label="Conversations" className={cn("min-w-0 flex-col border-line lg:flex lg:w-80 lg:shrink-0 lg:border-r xl:w-96", selected ? "hidden" : "flex w-full")}>
          <h2 className="border-b border-line p-4 text-heading font-semibold">Conversations</h2>
          <ConversationList selected={selected} />
        </section>
        <section
          aria-label="Conversation"
          className={cn("min-w-0 flex-1 flex-col lg:flex", selected ? "fixed inset-0 z-40 flex bg-surface lg:static lg:z-auto lg:bg-transparent" : "hidden")}
        >
          {children}
        </section>
      </Card>
    </div>
  );
}
