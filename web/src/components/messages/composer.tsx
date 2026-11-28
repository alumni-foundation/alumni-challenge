"use client";

import { Send } from "lucide-react";
import { useLayoutEffect, useRef } from "react";
import { Button, Textarea } from "@/components/ui";
import { BODY_MAX, bodyLength, COUNTER_FROM } from "@/lib/messaging/format";
import { useMessaging, useMessagingSession } from "@/lib/messaging/react";
import { cn } from "@/lib/utils";

/** The send box. Enter sends, Shift+Enter starts a new line. The text lives in the store, so it survives leaving the page. */
export function Composer({ conversationId }: { conversationId: string }) {
  const { controller } = useMessagingSession();
  const text = useMessaging((s) => s.drafts[conversationId] ?? "");
  const box = useRef<HTMLTextAreaElement>(null);
  const length = bodyLength(text);
  const tooLong = length > BODY_MAX;
  const canSend = length > 0 && !tooLong;

  // Grows with the text, up to the height set by max-h; then it scrolls.
  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    el.style.height = "auto";
    if (el.scrollHeight) el.style.height = `${el.scrollHeight + el.offsetHeight - el.clientHeight}px`;
  }, [text]);

  function send() {
    if (!canSend) return;
    void controller.send(conversationId, text);
    box.current?.focus();
  }

  return (
    <form
      aria-label="Write a message"
      onSubmit={(e) => {
        e.preventDefault();
        send();
      }}
      className="border-t border-line p-3 pb-[calc(0.75rem+env(safe-area-inset-bottom,0px))] sm:p-4"
    >
      <div className="flex items-end gap-2">
        <Textarea
          ref={box}
          rows={1}
          aria-label="Message"
          aria-describedby={length >= COUNTER_FROM ? "message-count" : undefined}
          aria-invalid={tooLong || undefined}
          placeholder="Write a message"
          enterKeyHint="send"
          value={text}
          onChange={(e) => controller.setDraft(conversationId, e.target.value)}
          onKeyDown={(e) => {
            // While an input method is composing a character, Enter belongs to it.
            if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing) return;
            e.preventDefault();
            send();
          }}
          className="max-h-32 min-h-11! flex-1 resize-none"
        />
        <Button
          type="submit"
          variant="dark"
          disabled={!canSend}
          aria-label="Send"
          // Keeps the phone's keyboard open: the button never takes focus from the box.
          onPointerDown={(e) => e.preventDefault()}
          className="shrink-0 touch-manipulation select-none px-4! sm:px-6!"
        >
          <Send className="size-4" aria-hidden /> <span className="hidden sm:inline">Send</span>
        </Button>
      </div>
      {length >= COUNTER_FROM && (
        <p id="message-count" className={cn("mt-1.5 text-right text-caption tabular-nums", tooLong ? "font-medium text-danger-ink" : "text-muted")}>
          {tooLong ? `Too long by ${length - BODY_MAX}. ` : ""}
          {length} / {BODY_MAX}
        </p>
      )}
    </form>
  );
}
