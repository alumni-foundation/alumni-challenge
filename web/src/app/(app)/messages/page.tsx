"use client";

import { MessageCircle } from "lucide-react";
import { Icon3D } from "@/components/ui";
import { useMessaging } from "@/lib/messaging/react";

/** Nothing selected. Only wide screens show this: on phones the list is the whole screen. */
export default function MessagesPage() {
  const any = useMessaging((s) => s.conversations.items.length > 0);
  return (
    <div className="flex flex-1 flex-col items-center justify-center gap-4 px-6 py-10 text-center">
      <Icon3D icon={MessageCircle} tone="gold" size="lg" />
      <p className="max-w-sm text-body text-muted">{any ? "Choose a conversation to read it here." : "Your messages will open here."}</p>
    </div>
  );
}
