"use client";

import { MessageCircle } from "lucide-react";
import Link from "next/link";
import { Button, Icon3D, LinkButton, Skeleton } from "@/components/ui";
import type { Conversation } from "@/lib/api/types";
import { listTime } from "@/lib/messaging/format";
import { useMessaging, useMessagingSession } from "@/lib/messaging/react";
import { DELETED_TEXT } from "@/lib/messaging/state";
import { cn } from "@/lib/utils";
import { PersonAvatar, UNNAMED } from "./person";

function Row({ conversation: c, selected }: { conversation: Conversation; selected: boolean }) {
  const myId = useMessaging((s) => s.userId);
  const unsent = useMessaging((s) => s.outbox[c.id]?.some((p) => p.status === "failed") ?? false);
  const last = c.last_message;
  const unread = c.unread_count > 0;
  return (
    <li>
      <Link
        href={`/messages/${c.id}`}
        aria-current={selected ? "page" : undefined}
        className={cn(
          "flex min-h-[4.5rem] touch-manipulation select-none items-center gap-3 px-4 py-3 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-brand-ink",
          selected ? "bg-brand-soft" : "hover:bg-sunken active:bg-sunken",
        )}
      >
        <PersonAvatar conversation={c} size={44} />
        <span className="min-w-0 flex-1">
          <span className="flex items-baseline gap-2">
            <span className={cn("min-w-0 flex-1 truncate", unread ? "font-bold" : "font-semibold")}>
              {c.other_full_name ?? <span className="sr-only">{UNNAMED}</span>}
            </span>
            {last && (
              <time dateTime={last.created_at} className={cn("shrink-0 text-caption tabular-nums", unread ? "font-semibold text-brand-ink" : "text-muted")}>
                {listTime(last.created_at)}
              </time>
            )}
          </span>
          <span className="flex items-center gap-2">
            <span className={cn("min-w-0 flex-1 truncate text-small", unread ? "font-medium text-ink" : "text-muted")}>
              {unsent ? (
                <span className="font-medium text-danger-ink">Message not sent</span>
              ) : last ? (
                `${last.sender_id === myId ? "You: " : ""}${last.deleted ? DELETED_TEXT : last.body}`
              ) : (
                "No messages yet"
              )}
            </span>
            {unread && (
              <span className="size-2.5 shrink-0 rounded-full bg-brand">
                <span className="sr-only">Unread</span>
              </span>
            )}
          </span>
        </span>
      </Link>
    </li>
  );
}

const ListSkeleton = ({ rows = 5, label = "Loading conversations" }: { rows?: number; label?: string }) => (
  <div role="status" aria-label={label} className="divide-y divide-line overflow-hidden">
    {Array.from({ length: rows }, (_, i) => (
      <div key={i} className="flex min-h-[4.5rem] items-center gap-3 px-4 py-3">
        <Skeleton className="size-11 shrink-0 rounded-full!" />
        <div className="flex-1 space-y-2">
          <Skeleton className="h-4 w-2/5" />
          <Skeleton className="h-3.5 w-4/5" />
        </div>
      </div>
    ))}
  </div>
);

export function ConversationList({ selected }: { selected: string | null }) {
  const { controller } = useMessagingSession();
  const { status, items, total, loadingMore } = useMessaging((s) => s.conversations);

  if (status !== "ready" && items.length === 0) {
    if (status !== "error") return <ListSkeleton />;
    return (
      <div className="space-y-3 px-4 py-6 text-center">
        <p className="text-small text-muted">We couldn’t load your conversations. Check your connection.</p>
        <Button variant="secondary" size="sm" onClick={() => void controller.loadConversations()}>
          Try again
        </Button>
      </div>
    );
  }
  if (items.length === 0) {
    return (
      <div className="flex flex-1 flex-col items-center justify-center gap-3 px-6 py-10 text-center">
        <Icon3D icon={MessageCircle} tone="gold" size="lg" />
        <p className="text-lead font-semibold">No conversations yet</p>
        <p className="max-w-xs text-small text-muted">Messages with the people you’re connected with show up here.</p>
        <LinkButton href="/connections" variant="secondary">
          See your connections
        </LinkButton>
      </div>
    );
  }
  return (
    <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
      <ul className="divide-y divide-line">
        {items.map((c) => (
          <Row key={c.id} conversation={c} selected={c.id === selected} />
        ))}
      </ul>
      {total !== null &&
        items.length < total &&
        (loadingMore ? (
          <div className="border-t border-line">
            <ListSkeleton rows={2} label="Loading older conversations" />
          </div>
        ) : (
          <div className="flex justify-center border-t border-line p-3">
            <Button variant="ghost" size="sm" onClick={() => void controller.loadMoreConversations()}>
              Show older conversations
            </Button>
          </div>
        ))}
    </div>
  );
}
