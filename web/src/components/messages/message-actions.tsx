"use client";

import { Flag, MoreHorizontal, Trash2 } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { Alert, Button, ConfirmDialog, Dialog, Field, Textarea, useToast } from "@/components/ui";
import { ApiError } from "@/lib/api/client";
import { useMessagingSession } from "@/lib/messaging/react";
import { cn } from "@/lib/utils";

export type MessageAction = { kind: "delete" | "report"; id: string };

/** Room needed under the button before the menu opens above it instead. */
const MENU_ROOM_PX = 64;

/** The small menu beside a message: delete for my own, report for the other person's. */
export function MessageMenu({ mine, reported, onChoose }: { mine: boolean; reported: boolean; onChoose: (kind: MessageAction["kind"]) => void }) {
  const [open, setOpen] = useState(false);
  const [above, setAbove] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const item = useRef<HTMLButtonElement>(null);
  const id = useId();

  useEffect(() => {
    if (!open) return;
    item.current?.focus({ preventScroll: true });
    const onPointer = (e: PointerEvent) => !root.current?.contains(e.target as Node) && setOpen(false);
    document.addEventListener("pointerdown", onPointer);
    return () => document.removeEventListener("pointerdown", onPointer);
  }, [open]);

  function toggle() {
    const button = trigger.current!;
    const area = button.closest('[role="region"]')?.getBoundingClientRect();
    setAbove(Boolean(area && area.bottom - button.getBoundingClientRect().bottom < MENU_ROOM_PX));
    setOpen((v) => !v);
  }
  function close() {
    setOpen(false);
    trigger.current?.focus({ preventScroll: true });
  }

  const Icon = mine ? Trash2 : Flag;
  return (
    <div
      ref={root}
      className="relative shrink-0"
      onKeyDown={(e) => {
        if (open && e.key === "Escape") {
          e.stopPropagation();
          close();
        }
      }}
      onBlur={(e) => !e.currentTarget.contains(e.relatedTarget) && setOpen(false)}
    >
      <button
        ref={trigger}
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? id : undefined}
        aria-label="Message options"
        onClick={toggle}
        // 32px to look at, 44px to tap. Where there is a mouse it stays out of the way until pointed at or focused.
        className="relative grid size-8 touch-manipulation select-none place-items-center rounded-full text-muted transition-[opacity,transform] duration-150 ease-calm after:absolute after:-inset-1.5 hover:bg-sunken hover:text-ink focus-visible:opacity-100 focus-visible:outline-2 focus-visible:outline-brand-ink active:scale-[0.97] aria-expanded:opacity-100! [@media(hover:hover)]:opacity-0 [@media(hover:hover)]:group-hover/message:opacity-100"
      >
        <MoreHorizontal className="size-4" aria-hidden />
      </button>
      {open && (
        <div
          id={id}
          role="menu"
          className={cn(
            "menu-pop absolute z-20 w-max rounded-xl border border-line bg-surface p-1 shadow-lifted",
            above ? "bottom-full mb-1" : "top-full mt-1",
            // Opens towards the bubble, which keeps it inside the screen.
            mine ? "left-0" : "right-0",
            // It grows from the corner nearest its button. `!` wins over the origin that menu-pop sets.
            above ? (mine ? "origin-bottom-left!" : "origin-bottom-right!") : mine ? "origin-top-left!" : "origin-top-right!",
          )}
        >
          <button
            ref={item}
            role="menuitem"
            type="button"
            aria-disabled={reported || undefined}
            onClick={() => {
              if (reported) return;
              close();
              onChoose(mine ? "delete" : "report");
            }}
            className={cn(
              "flex min-h-11 w-full items-center gap-2.5 rounded-lg px-3 text-left text-small",
              reported ? "text-muted" : mine ? "text-danger-ink hover:bg-danger-soft" : "text-ink hover:bg-sunken",
            )}
          >
            <Icon className="size-4" aria-hidden />
            {mine ? "Delete message" : reported ? "Reported" : "Report message"}
          </button>
        </div>
      )}
    </div>
  );
}

export const REPORT_REASONS = ["Spam or a scam", "Harassment or bullying", "Hate speech", "Sexual or upsetting content", "Something else"] as const;
const OTHER = "Something else";
const DETAIL_MAX = 400;

function ReportDialog({ messageId, onClose }: { messageId: string | null; onClose: () => void }) {
  const { controller } = useMessagingSession();
  const toast = useToast();
  const [reason, setReason] = useState("");
  const [detail, setDetail] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const id = useId();
  const full = reason === OTHER ? (detail.trim() ? `${OTHER}: ${detail.trim()}` : "") : reason;

  function close() {
    setReason("");
    setDetail("");
    setError(null);
    onClose();
  }
  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!messageId || !full) return;
    setBusy(true);
    setError(null);
    try {
      const outcome = await controller.report(messageId, full);
      toast(outcome === "sent" ? "Thank you. Our moderators will take a look." : "You already reported this message.");
      close();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Something went wrong. Please try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog
      open={messageId !== null}
      onClose={close}
      title="Report this message"
      busy={busy}
      footer={
        <>
          <Button variant="secondary" onClick={close} disabled={busy}>Cancel</Button>
          <Button type="submit" form={`${id}-form`} variant="danger" loading={busy} disabled={!full}>Send report</Button>
        </>
      }
    >
      <form id={`${id}-form`} onSubmit={submit} className="space-y-4">
        <fieldset>
          <legend className="mb-2 text-small text-muted">What is wrong with it? Only moderators will see your report.</legend>
          {REPORT_REASONS.map((r) => (
            <label key={r} className="flex min-h-11 cursor-pointer items-center gap-3 rounded-lg px-2 text-body hover:bg-sunken">
              <input type="radio" name={`${id}-reason`} value={r} checked={reason === r} onChange={() => setReason(r)} className="size-4 accent-brand" />
              {r}
            </label>
          ))}
        </fieldset>
        {reason === OTHER && (
          <Field label="What happened?" htmlFor={`${id}-detail`} hint={`${detail.trim().length} of ${DETAIL_MAX} characters`}>
            <Textarea id={`${id}-detail`} value={detail} maxLength={DETAIL_MAX} required onChange={(e) => setDetail(e.target.value)} />
          </Field>
        )}
        {error && <Alert>{error}</Alert>}
      </form>
    </Dialog>
  );
}

/** The confirm step for deleting and the reasons for reporting, once per thread. */
export function MessageDialogs({ conversationId, action, onClose }: { conversationId: string; action: MessageAction | null; onClose: () => void }) {
  const { controller } = useMessagingSession();
  return (
    <>
      <ConfirmDialog
        open={action?.kind === "delete"}
        title="Delete this message?"
        body="It will show as “Message deleted” for both of you. You can’t undo this."
        confirmLabel="Delete message"
        danger
        onClose={onClose}
        onConfirm={async () => {
          if (action) await controller.deleteMessage(conversationId, action.id);
        }}
      />
      <ReportDialog messageId={action?.kind === "report" ? action.id : null} onClose={onClose} />
    </>
  );
}
