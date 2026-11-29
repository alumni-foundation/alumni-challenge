"use client";

import { MessageCircle } from "lucide-react";
import { useRouter } from "next/navigation";
import { useRef, useState } from "react";
import { Button, useToast } from "@/components/ui";
import { ApiError } from "@/lib/api/client";
import { friendlyError } from "@/lib/api/messages";
import { waitText } from "@/lib/messaging/format";
import { useMessagingSession } from "@/lib/messaging/react";

type Props = Pick<React.ComponentProps<typeof Button>, "variant" | "size" | "className"> & {
  userId: string;
  /** Read out with the button, where several of them are on one page. */
  name?: string;
};

/** Opens the conversation with a connected person (making it if there is none yet). Only show it to connected people. */
export function MessageButton({ userId, name, ...look }: Props) {
  const { controller } = useMessagingSession();
  const router = useRouter();
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const going = useRef(false);

  async function open() {
    if (going.current) return;
    going.current = true;
    setBusy(true);
    try {
      router.push(`/messages/${await controller.startConversation(userId)}`);
    } catch (e) {
      const wait = e instanceof ApiError && e.retryAfter ? ` Try again in ${waitText(e.retryAfter)}.` : "";
      toast(wait ? `You’ve started a lot of new conversations.${wait}` : friendlyError(e), "info");
      going.current = false;
      setBusy(false);
      return;
    }
    going.current = false;
    // The button stays busy until the page changes.
  }

  return (
    <Button {...look} loading={busy} onClick={() => void open()}>
      <MessageCircle className="size-4" aria-hidden /> Message{name && <span className="sr-only"> {name}</span>}
    </Button>
  );
}
