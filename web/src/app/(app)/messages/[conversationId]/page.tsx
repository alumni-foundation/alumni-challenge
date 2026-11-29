"use client";

import { useParams } from "next/navigation";
import { Thread } from "@/components/messages/thread";

export default function ConversationPage() {
  const { conversationId } = useParams<{ conversationId: string }>();
  // A fresh screen per conversation: scroll position and announcements never carry over.
  return <Thread key={conversationId} conversationId={conversationId} />;
}
