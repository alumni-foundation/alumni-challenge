/** Words, dates and grouping for the messages screens. Dates are Nairobi dates, as elsewhere in the app. */
import type { Conversation, Message } from "@/lib/api/types";
import type { Pending } from "./state";

export const BODY_MAX = 2000;
/** The counter appears from this many characters. */
export const COUNTER_FROM = 1800;
export const DELETED_ACCOUNT = "Deleted account";
/** Messages from one person this close together, on the same day, share a group. */
const GROUP_GAP_MS = 10 * 60_000;
const TZ = "Africa/Nairobi";

/** What is sent. The same text on every attempt, which the API requires of a repeated key. */
export const normalizeBody = (text: string) => text.replace(/\r\n?/g, "\n").trim();
/** Counted as the API counts it: by code point, so an emoji is one or a few, never double. */
export const bodyLength = (text: string) => Array.from(normalizeBody(text)).length;

const format = (date: Date, options: Intl.DateTimeFormatOptions) => new Intl.DateTimeFormat("en-GB", { timeZone: TZ, ...options }).format(date);
export const dayKey = (iso: string) => new Intl.DateTimeFormat("en-CA", { timeZone: TZ }).format(new Date(iso));
export const clockTime = (iso: string) => format(new Date(iso), { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });

const daysAgo = (iso: string, now: Date) => Math.round((Date.parse(dayKey(now.toISOString())) - Date.parse(dayKey(iso))) / 86_400_000);
const sameYear = (iso: string, now: Date) => dayKey(iso).slice(0, 4) === dayKey(now.toISOString()).slice(0, 4);

/** In the list: the time today, then "Yesterday", the weekday for a week, then the date. */
export function listTime(iso: string, now: Date = new Date()): string {
  const ago = daysAgo(iso, now);
  if (ago <= 0) return clockTime(iso);
  if (ago === 1) return "Yesterday";
  if (ago < 7) return format(new Date(iso), { weekday: "short" });
  return format(new Date(iso), { day: "numeric", month: "short", ...(sameYear(iso, now) ? {} : { year: "numeric" }) });
}

/** The heading above a day's messages. */
export function dayLabel(iso: string, now: Date = new Date()): string {
  const ago = daysAgo(iso, now);
  if (ago <= 0) return "Today";
  if (ago === 1) return "Yesterday";
  if (ago < 7) return format(new Date(iso), { weekday: "long" });
  return format(new Date(iso), { day: "numeric", month: "long", ...(sameYear(iso, now) ? {} : { year: "numeric" }) });
}

export type Item = { kind: "sent"; message: Message } | { kind: "pending"; pending: Pending };
export type Group = { key: string; senderId: string; items: Item[]; lastAt: string };
export type Day = { key: string; label: string; groups: Group[] };

/** Sent messages (oldest first), then unsent ones, in days, and within a day in runs from one person. */
export function groupThread(messages: Message[], pending: Pending[], myId: string, now: Date = new Date()): Day[] {
  const items = [
    ...messages.map((message) => ({ item: { kind: "sent", message } as Item, at: message.created_at, sender: message.sender_id, id: message.id })),
    ...pending.map((p) => ({ item: { kind: "pending", pending: p } as Item, at: p.createdAt, sender: myId, id: p.key })),
  ];
  const days: Day[] = [];
  for (const { item, at, sender, id } of items) {
    let day = days.at(-1);
    const key = dayKey(at);
    // An unsent message stays at the bottom even if this device's clock is behind: it never opens an earlier day.
    if (!day || (day.key !== key && !(item.kind === "pending" && key < day.key))) days.push((day = { key, label: dayLabel(at, now), groups: [] }));
    const group = day.groups.at(-1);
    if (group && group.senderId === sender && Date.parse(at) - Date.parse(group.lastAt) <= GROUP_GAP_MS) {
      group.items.push(item);
      group.lastAt = at;
    } else day.groups.push({ key: id, senderId: sender, items: [item], lastAt: at });
  }
  return days;
}

/** "1 second", "42 seconds", "3 minutes": rounded up, so that waiting that long is enough. */
export function waitText(seconds: number): string {
  const [n, unit] = seconds < 60 ? [Math.max(1, Math.ceil(seconds)), "second"] : [Math.ceil(seconds / 60), "minute"];
  return `${n} ${unit}${n === 1 ? "" : "s"}`;
}

/** Why a message did not go, in a few plain words. `waited` is true once a rate limit's wait is over. */
export function sendProblem(error: Pending["error"], waited = false): string {
  switch (error?.code) {
    case "not_connected": return "Not sent. You’re no longer connected.";
    case "conversation_read_only": return "Not sent. You can’t send messages here any more.";
    case "blocked_by_you": return "Not sent. You’ve blocked this person.";
    case "rate_limited":
      if (waited) return "Not sent. You can try again now.";
      return `Not sent. You’re sending too fast. Try again in ${error.retryAfter ? waitText(error.retryAfter) : "about a minute"}.`;
    case "network": return "Not sent. Check your connection.";
    case "interrupted": return "Not confirmed. Retry to make sure it went.";
    case "validation_error": return "Not sent. This message can’t be sent as written.";
    default: return "Not sent. Please try again.";
  }
}

/** The one line that replaces the send box. */
export function readOnlyReason(reason: Conversation["read_only_reason"]): string {
  switch (reason) {
    case "blocked_by_you": return "You’ve blocked this person, so you can’t send messages here.";
    case "connection_ended": return "You’re no longer connected, so you can’t send messages here.";
    case "unavailable": return "This person isn’t available, so you can’t send messages here.";
    // A send was just refused and the reason is still on its way.
    default: return "You can’t send messages here any more.";
  }
}
