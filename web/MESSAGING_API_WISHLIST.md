# Messaging API wishlist

The `/messages` page, the chat icon in the top bar and the **Message** buttons (profile pages, directory cards) are a
layout only. There is no messaging backend, so nothing here is called yet. This is what the web app needs, so the
backend agent can decide what to build. Names follow the existing API style (snake_case, UUID ids, ISO-8601 UTC times,
`limit` / `offset` paging with `X-Total-Count`).

## Rules the UI assumes

- Only two people who are **connected** (an accepted connection) can message each other. If the connection ends or
  either person blocks the other, the thread becomes read-only (or disappears); a new message is refused with an error
  code the UI can show in plain words.
- A conversation is one-to-one. A thread exists once, per pair of users (no duplicates when either side starts it).
- Suspended accounts cannot send, and their threads are hidden from the other person.
- Sending takes an `Idempotency-Key` header, like bookings, so a retry never posts twice.

## Shapes

```ts
type Conversation = {
  id: string;                  // uuid
  other_user_id: string;       // uuid
  other_profile_id: string | null; // uuid, so the UI can link to /alumni/{id}
  other_full_name: string | null;
  other_avatar_url: string | null;
  last_message: MessagePreview | null;
  unread_count: number;        // messages from the other person after my last read
  updated_at: string;          // time of the last message, for sorting
  can_send: boolean;           // false when the connection ended, someone is blocked or suspended
};

type MessagePreview = {
  id: string;
  sender_id: string;           // uuid of the user
  body: string;                // first ~140 characters
  created_at: string;
};

type Message = {
  id: string;
  conversation_id: string;
  sender_id: string;
  body: string;                // plain text, 1 to 2000 characters
  created_at: string;
  read_at: string | null;      // when the other person read it (null = not yet)
};

type UnreadCount = { unread_count: number; unread_conversations: number };
```

## Endpoints

| Call | Purpose |
|---|---|
| `GET /conversations?limit=&offset=` | My conversations, newest activity first. Returns `Conversation[]` and `X-Total-Count`. |
| `POST /conversations` with `{ user_id }` | Open (or return the existing) conversation with a connected person. Used by the **Message** buttons, which could then link to `/messages?c={id}`. 403 when not connected. |
| `GET /conversations/{id}/messages?limit=&before=` | A page of messages, newest first, cursor by `before` (a message id or time). |
| `POST /conversations/{id}/messages` with `{ body }` | Send. Returns the `Message`. Needs `Idempotency-Key`. |
| `POST /conversations/{id}/read` | Mark everything up to now as read; clears this conversation's unread count. |
| `GET /messages/unread-count` | `UnreadCount`, for a badge on the chat icon in the top bar. |

## Nice to have

- A push channel, so the open thread and the badge update without polling. **Built: see Live events below.**
- Report a message (`POST /reports` with `target_type: "message"`), so moderators can review it.
- Delete my own message (soft delete, shown as "Message deleted").
- Rate limit per sender, and a clear `429` the UI can word nicely.

## Live events

`GET /api/events` (the web app's route; it forwards to the API's `GET /api/v1/events/stream`) is a Server-Sent Events
stream of the signed-in person's own events. Use `new EventSource("/api/events")`.

### Events

Each has a name and one line of JSON as its data. Ids are UUID strings, times are ISO-8601 UTC, as everywhere else.

| `event:` | `data:` | Sent to |
|---|---|---|
| `ready` | `{}` | This stream, once, when it starts delivering. |
| `message.created` | `Message` as `GET /conversations/{id}/messages` returns it: `{ id, conversation_id, sender_id, body, created_at, read_at }` (`read_at` is `null`) | The other member. **Not the sender**, so not the sender's other tabs either. |
| `message.deleted` | `{ conversation_id, message_id }` | Both members. Show the message as "Message deleted". |
| `conversation.read` | `{ conversation_id, reader_id, read_at }` | The other member. Their messages in that conversation, up to now, were read at `read_at`. |
| `unread.changed` | `{ total }` | The person whose number it is. `total` equals `unread_count` from `GET /messages/unread-count`. |

`unread.changed` follows a new message (to the receiver), a deletion (to the member who did not delete) and a read (to
the reader). It is sent even when the number happens to be the same. It counts messages, not conversations.

```
retry: 5000

event: ready
data: {}

event: message.created
data: {"id": "…", "conversation_id": "…", "sender_id": "…", "body": "Hello", "created_at": "2026-11-28T18:00:00.123456Z", "read_at": null}

event: unread.changed
data: {"total": 1}

: ping
```

### There is no replay

Events that happen while no stream is open are gone: nothing is stored, no event has an `id:`, and `Last-Event-ID` is
ignored. **On every `ready`** (the first one and after each reconnect) refetch `GET /messages/unread-count` and, if a
conversation is open, its messages (and the conversation list if it is on screen). Treat events as hints that may
repeat what a fetch already returned: match messages by `id`.

### The connection

- A comment line, `: ping`, arrives every 15 seconds. `EventSource` does not report comments.
- The server ends the stream when the session or account is no longer good (signed out, revoked, suspended, deleted;
  checked every 60 seconds, so up to about a minute later). It also ends it **when the sign-in is refreshed**, which
  replaces the session: expect a reconnect roughly every 15 minutes of activity. A deploy ends it too.
- When the server ends the stream or the network drops, `EventSource` reconnects by itself after 5 seconds (`retry:`).
- When a (re)connect is answered with anything but a 200 stream, `EventSource` **gives up for good**
  (`readyState === EventSource.CLOSED`). The UI must then make a new one, waiting longer each time:
  `503` the service is unavailable; `429 too_many_streams` this person already has 5 streams open (tabs and devices
  together); `401` signed out, so do not retry, send them to sign in. `EventSource` does not expose the status: check
  with any ordinary call, which answers 401 when the session is over.
- Because of the limit of 5, open one stream per tab at most, close it when it is not needed, and consider sharing one
  between tabs (`BroadcastChannel`). A closed tab frees its slot at once; a slot lost to a crashed server frees itself
  within about 45 seconds.
