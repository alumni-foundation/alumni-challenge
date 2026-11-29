"use client";

import { MessageCircle } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { CountBadge } from "@/components/ui/count-badge";
import { Icon3D } from "@/components/ui/icon3d";
import { useUnreadMessages } from "@/lib/messaging/react";
import { cn } from "@/lib/utils";

/** The chat icon in the top bar, next to the bell, with the number of unread messages. */
export function MessagesLink({ className }: { className?: string }) {
  const active = usePathname().startsWith("/messages");
  const unread = useUnreadMessages() ?? 0;
  return (
    <Link
      href="/messages"
      aria-label={unread ? `Messages, ${unread} unread` : "Messages"}
      aria-current={active ? "page" : undefined}
      className={cn("relative grid size-11 place-items-center rounded-2xl focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ink", className)}
    >
      <Icon3D icon={MessageCircle} tone={active ? "ember" : "paper"} size="sm" />
      <CountBadge count={unread} max={99} className="right-0 top-0" />
    </Link>
  );
}
