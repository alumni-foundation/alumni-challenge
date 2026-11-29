"use client";

import { AlertCircle, ArrowDown, ArrowLeft, RotateCw } from "lucide-react";
import Link from "next/link";
import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Button, LinkButton, Skeleton } from "@/components/ui";
import type { Conversation } from "@/lib/api/types";
import { clockTime, groupThread, readOnlyReason, sendProblem, type Item } from "@/lib/messaging/format";
import { useMessaging, useMessagingSession } from "@/lib/messaging/react";
import { DELETED_TEXT, findIn, isSeen, type Pending, type Thread as ThreadData } from "@/lib/messaging/state";
import { cn } from "@/lib/utils";
import { Composer } from "./composer";
import { MessageDialogs, MessageMenu, type MessageAction } from "./message-actions";
import { PersonAvatar, UNNAMED } from "./person";

const NO_PENDING: Pending[] = [];
/** Within this distance of the end, new messages keep the view at the end. */
const NEAR_END_PX = 80;

/* ---- One message ------------------------------------------------------------------------- */

type BubbleProps = {
  item: Item;
  mine: boolean;
  /** First and last of a run from one person. */
  first: boolean;
  last: boolean;
  from: string;
  arrived: boolean;
  /** "Sent" or "Seen", under my newest message only. */
  receipt: string | null;
  canRetry: boolean;
  onRetry: (key: string) => void;
  reported: boolean;
  onAction: (action: MessageAction) => void;
};

/** Why it failed. For a rate limit, says so again once the wait is over. */
function Problem({ error }: { error: Pending["error"] }) {
  const retryAt = error?.retryAt;
  // Which wait has ended, so that a later refusal starts over.
  const [ended, setEnded] = useState<number>();
  useEffect(() => {
    if (!retryAt) return;
    const timer = setTimeout(() => setEnded(retryAt), Math.max(0, retryAt - Date.now()));
    return () => clearTimeout(timer);
  }, [retryAt]);
  return (
    <p role="alert" className="flex min-w-0 items-center gap-1">
      <AlertCircle className="size-3.5 shrink-0" aria-hidden />
      {sendProblem(error, retryAt !== undefined && ended === retryAt)}
    </p>
  );
}

function Bubble({ item, mine, first, last, from, arrived, receipt, canRetry, onRetry, reported, onAction }: BubbleProps) {
  const pending = item.kind === "pending" ? item.pending : null;
  const deleted = item.kind === "sent" && item.message.deleted;
  const body = deleted ? DELETED_TEXT : item.kind === "sent" ? item.message.body : item.pending.body;
  const at = item.kind === "sent" ? item.message.created_at : item.pending.createdAt;
  const failed = pending?.status === "failed";
  return (
    <li
      data-id={item.kind === "sent" ? item.message.id : item.pending.key}
      className={cn("flex flex-col", mine ? "items-end" : "items-start", first ? "mt-3" : "mt-0.5", arrived && "motion-fade")}
    >
      <div className={cn("group/message flex w-full items-center gap-1", mine && "flex-row-reverse")}>
      <p
        className={cn(
          "max-w-[85%] whitespace-pre-wrap rounded-card px-3.5 py-2 text-body [overflow-wrap:anywhere] sm:max-w-[70%]",
          deleted
            ? "border border-dashed border-line-strong italic text-muted"
            : mine
              ? "bg-brand text-white"
              : "bg-sunken text-ink",
          // The corners on the sender's side tighten where bubbles of one run meet.
          mine ? [!first && "rounded-tr-md", !last && "rounded-br-md"] : [!first && "rounded-tl-md", !last && "rounded-bl-md"],
          pending?.status === "sending" && "opacity-70",
          failed && "bg-danger-soft! text-ink! ring-1 ring-inset ring-danger/40",
        )}
      >
        <span className="sr-only">{mine ? "You" : from}: </span>
        {body}
      </p>
      {item.kind === "sent" && !deleted && <MessageMenu mine={mine} reported={reported} onChoose={(kind) => onAction({ kind, id: item.message.id })} />}
      </div>
      {failed ? (
        <div className="mt-1 flex max-w-full flex-wrap items-center justify-end gap-x-2 text-caption text-danger-ink">
          <Problem error={pending.error} />
          {canRetry && (
            <Button variant="danger" size="sm" onClick={() => onRetry(pending.key)} className="touch-manipulation select-none">
              <RotateCw className="size-3.5" aria-hidden /> Retry
            </Button>
          )}
        </div>
      ) : (
        (last || pending || receipt) && (
          <p className="mt-0.5 px-1 text-caption tabular-nums text-muted">
            {pending ? (
              "Sending…"
            ) : (
              <>
                <time dateTime={at}>{clockTime(at)}</time>
                {receipt && <span> · {receipt}</span>}
              </>
            )}
          </p>
        )
      )}
    </li>
  );
}

/* ---- The messages, and where the view sits ------------------------------------------------ */

function MessageList({ conversationId, thread, name, canSend }: { conversationId: string; thread: ThreadData; name: string; canSend: boolean }) {
  const { controller } = useMessagingSession();
  const myId = useMessaging((s) => s.userId) ?? "";
  const outbox = useMessaging((s) => s.outbox[conversationId] ?? NO_PENDING);
  // One already shown as sent is left out; if its call fails after all, it comes back with Retry.
  const pending = useMemo(() => outbox.filter((p) => !(p.echoed && p.status === "sending")), [outbox]);
  const days = useMemo(() => groupThread(thread.messages, pending, myId), [thread.messages, pending, myId]);

  const scroller = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const top = useRef<HTMLDivElement>(null);
  const atEnd = useRef(true);
  const anchor = useRef<{ id: string; top: number } | null>(null);
  const seenEnd = useRef<{ last: string; pending: number } | null>(null);
  const [below, setBelow] = useState(false);
  const [action, setAction] = useState<MessageAction | null>(null);
  const reported = useMessaging((s) => s.reported);

  const toEnd = useCallback(() => {
    const el = scroller.current;
    if (el) el.scrollTop = el.scrollHeight;
    atEnd.current = true;
  }, []);

  // A message that arrives while older ones are being read is announced by a button, not by moving the view.
  useEffect(() => controller.onIncoming(() => !atEnd.current && setBelow(true)), [controller]);

  // Runs before the browser paints, so neither older messages arriving above nor new ones below make the view jump.
  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el) return;
    const rowTop = (id: string) => el.querySelector<HTMLElement>(`[data-id="${CSS.escape(id)}"]`)?.offsetTop;
    const first = thread.messages[0]?.id;
    const lastKey = pending.at(-1)?.key ?? thread.messages.at(-1)?.id ?? "";
    const before = seenEnd.current;

    // Older messages were put above: move by exactly as much as the message that used to be first has moved.
    if (anchor.current && first !== anchor.current.id) {
      const now = rowTop(anchor.current.id);
      if (now !== undefined) el.scrollTop += now - anchor.current.top;
    }
    if (!before) toEnd();
    else if (pending.length > before.pending) toEnd();
    else if (lastKey !== before.last && atEnd.current) toEnd();

    const top = first ? rowTop(first) : undefined;
    anchor.current = first && top !== undefined ? { id: first, top } : null;
    seenEnd.current = { last: lastKey, pending: pending.length };
  });

  // A keyboard opening or the box growing must not hide the newest message.
  useEffect(() => {
    if (typeof ResizeObserver === "undefined" || !scroller.current || !content.current) return;
    const observer = new ResizeObserver(() => {
      if (atEnd.current) toEnd();
    });
    observer.observe(scroller.current);
    observer.observe(content.current);
    return () => observer.disconnect();
  }, [toEnd]);

  // Scrolling near the top loads the page before the oldest message.
  const { hasOlder, loadingOlder, olderFailed } = thread;
  useEffect(() => {
    if (typeof IntersectionObserver === "undefined" || !top.current || !hasOlder || loadingOlder || olderFailed) return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) void controller.loadOlder(conversationId);
      },
      { root: scroller.current, rootMargin: "200px 0px 0px 0px" },
    );
    observer.observe(top.current);
    return () => observer.disconnect();
  }, [controller, conversationId, hasOlder, loadingOlder, olderFailed, thread.messages.length]);

  const newestMine = thread.messages.findLast((m) => m.sender_id === myId && !m.deleted);
  const receiptFor = pending.length === 0 ? newestMine?.id : undefined;
  const retry = (key: string) => void controller.retry(conversationId, key);

  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      <div
        ref={scroller}
        tabIndex={0}
        role="region"
        aria-label="Message history"
        onScroll={(e) => {
          const el = e.currentTarget;
          atEnd.current = el.scrollHeight - el.scrollTop - el.clientHeight < NEAR_END_PX;
          if (atEnd.current && below) setBelow(false);
        }}
        // The browser's own scroll anchoring is off: the position is kept by hand above, once.
        className="relative flex-1 overflow-y-auto overscroll-contain px-3 pb-3 [overflow-anchor:none] focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-brand-ink sm:px-5"
      >
        <div ref={content} className="flex min-h-full flex-col justify-end">
          <div ref={top} />
          {hasOlder && (
            <div className="flex h-12 items-center justify-center">
              {olderFailed ? (
                <Button variant="ghost" size="sm" onClick={() => void controller.loadOlder(conversationId)}>
                  Couldn’t load earlier messages. Try again
                </Button>
              ) : loadingOlder ? (
                <div role="status" aria-label="Loading earlier messages" className="w-full">
                  <Skeleton className="mx-auto h-4 w-40" />
                </div>
              ) : (
                <Button variant="ghost" size="sm" onClick={() => void controller.loadOlder(conversationId)}>
                  Load earlier messages
                </Button>
              )}
            </div>
          )}
          {days.length === 0 && <p className="py-10 text-center text-small text-muted">No messages yet.</p>}
          {days.map((day) => (
            <Fragment key={day.key}>
              <h3 className="mx-auto mt-4 rounded-full border border-line bg-surface px-3 py-0.5 text-caption font-medium tracking-normal text-muted">{day.label}</h3>
              <ol>
                {day.groups.map((group) =>
                  group.items.map((item, i) => {
                    const id = item.kind === "sent" ? item.message.id : item.pending.key;
                    return (
                      <Bubble
                        key={id}
                        item={item}
                        mine={group.senderId === myId}
                        first={i === 0}
                        last={i === group.items.length - 1}
                        from={name}
                        arrived={Boolean(thread.arrived[id])}
                        receipt={item.kind === "sent" && id === receiptFor ? (isSeen(thread, item.message) ? "Seen" : "Sent") : null}
                        canRetry={canSend}
                        onRetry={retry}
                        reported={Boolean(reported[id])}
                        onAction={setAction}
                      />
                    );
                  }),
                )}
              </ol>
            </Fragment>
          ))}
        </div>
      </div>
      {below && (
        <Button
          variant="secondary"
          size="sm"
          onClick={() => {
            toEnd();
            setBelow(false);
          }}
          className="motion-fade absolute bottom-3 left-1/2 -translate-x-1/2 bg-surface! shadow-lifted">
          <ArrowDown className="size-4" aria-hidden /> New messages
        </Button>
      )}
      <MessageDialogs conversationId={conversationId} action={action} onClose={() => setAction(null)} />
    </div>
  );
}

const MessagesSkeleton = () => (
  <div role="status" aria-label="Loading messages" className="flex flex-1 flex-col justify-end gap-3 overflow-hidden px-3 py-4 sm:px-5">
    {["w-3/5 self-start", "w-2/5 self-start", "w-1/2 self-end", "w-2/3 self-start", "w-1/3 self-end", "w-2/5 self-end"].map((shape) => (
      <Skeleton key={shape} className={cn("h-10 shrink-0 rounded-card!", shape)} />
    ))}
  </div>
);

/* ---- The screen --------------------------------------------------------------------------- */

function Header({ conversation }: { conversation: Conversation | undefined }) {
  return (
    <header className="flex min-h-[4.25rem] items-center gap-3 border-b border-line px-4 pb-3 pt-[calc(0.75rem+env(safe-area-inset-top,0px))] lg:pt-3">
      <Link
        href="/messages"
        aria-label="Back to conversations"
        className="-ml-2 grid size-11 shrink-0 touch-manipulation place-items-center rounded-full transition-transform duration-150 ease-calm hover:bg-sunken active:scale-[0.97] lg:hidden"
      >
        <ArrowLeft className="size-5" aria-hidden />
      </Link>
      {conversation ? (
        <>
          <PersonAvatar conversation={conversation} size={40} />
          <h2 className="min-w-0 truncate text-body font-semibold">
            {conversation.other_full_name ?? <span className="sr-only">{UNNAMED}</span>}
          </h2>
        </>
      ) : (
        <>
          <Skeleton className="size-10 shrink-0 rounded-full!" />
          <Skeleton className="h-4 w-36" />
        </>
      )}
    </header>
  );
}

function ReadOnly({ conversation }: { conversation: Conversation }) {
  return (
    <p className="min-h-[4.25rem] border-t border-line bg-sunken px-4 py-4 pb-[calc(1rem+env(safe-area-inset-bottom,0px))] text-center text-small text-muted">
      {readOnlyReason(conversation.read_only_reason)}
    </p>
  );
}

/** Says each new message from the other person once, politely. It is on the page from the start so that it is heard. */
function Announcer({ name }: { name: string }) {
  const { controller } = useMessagingSession();
  const [latest, setLatest] = useState<{ id: string; body: string } | null>(null);
  useEffect(() => controller.onIncoming((m) => setLatest({ id: m.id, body: m.body ?? DELETED_TEXT })), [controller]);
  return (
    <div aria-live="polite" className="sr-only">
      {latest && (
        <p key={latest.id}>
          New message from {name}: {latest.body}
        </p>
      )}
    </div>
  );
}

export function Thread({ conversationId }: { conversationId: string }) {
  const { controller } = useMessagingSession();
  const userId = useMessaging((s) => s.userId);
  const thread = useMessaging((s) => s.threads[conversationId]);
  const conversation = useMessaging((s) => findIn(s, conversationId));
  const [found, setFound] = useState<{ id: string; outcome: "found" | "missing" | "error" } | null>(null);
  const outcome = found?.id === conversationId ? found.outcome : null;

  useEffect(() => {
    if (!userId) return;
    let current = true;
    controller.setActive(conversationId);
    void controller.findConversation(conversationId).then((outcome) => current && setFound({ id: conversationId, outcome }));
    return () => {
      current = false;
      controller.setActive(null);
    };
  }, [controller, conversationId, userId]);

  const name = conversation?.other_full_name ?? UNNAMED;
  const missing = thread?.status === "missing" || outcome === "missing";
  const failed = !missing && (thread?.status === "error" || (!conversation && outcome === "error"));

  if (missing || failed) {
    return (
      <div className="flex flex-1 flex-col items-center justify-center gap-4 px-6 py-10 text-center">
        <p className="text-lead font-semibold">{missing ? "This conversation isn’t available" : "We couldn’t load this conversation"}</p>
        {failed && <p className="text-small text-muted">Check your connection and try again.</p>}
        <div className="flex flex-wrap justify-center gap-3">
          {failed && (
            <Button
              onClick={() => {
                void controller.openThread(conversationId);
                setFound(null);
                void controller.findConversation(conversationId).then((outcome) => setFound({ id: conversationId, outcome }));
              }}
            >
              Try again
            </Button>
          )}
          <LinkButton href="/messages" variant="secondary">
            Back to conversations
          </LinkButton>
        </div>
      </div>
    );
  }

  return (
    <>
      <Header conversation={conversation} />
      <Announcer name={name} />
      {thread?.status === "ready" ? (
        <MessageList conversationId={conversationId} thread={thread} name={name} canSend={conversation?.can_send ?? false} />
      ) : (
        <MessagesSkeleton />
      )}
      {!conversation ? null : conversation.can_send ? <Composer conversationId={conversationId} /> : <ReadOnly conversation={conversation} />}
    </>
  );
}
