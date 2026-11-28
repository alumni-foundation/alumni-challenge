"""
"Something in a conversation changed", announced AFTER the change is committed. The next task
(live updates over Server-Sent Events, with Redis pub/sub between API workers) subscribes here.

Deliberately not the domain_events outbox. That queue exists for work that must happen sooner or
later (emails): it is drained every 5 seconds, 20 rows at a time, so chat events would arrive late,
keep a row per message for ever, and queue up in front of password-reset emails. A live update is
the opposite: worthless if late, and safe to lose, because the messages themselves are in the
database and a client that reconnects reads them from there.

An event carries ids only, never message text.
"""

import enum
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

logger = logging.getLogger("messaging")


class EventType(enum.StrEnum):
    MESSAGE_CREATED = "message.created"
    MESSAGE_DELETED = "message.deleted"
    CONVERSATION_READ = "conversation.read"


@dataclass(frozen=True)
class MessagingEvent:
    type: EventType
    conversation_id: uuid.UUID
    member_ids: tuple[uuid.UUID, uuid.UUID]
    # The message created or deleted; for a read, the newest message it covered.
    message_id: uuid.UUID
    # Who did it: the sender, the deleter or the reader.
    actor_user_id: uuid.UUID


Subscriber = Callable[[MessagingEvent], Awaitable[None]]

_subscribers: list[Subscriber] = []


def subscribe(subscriber: Subscriber) -> Callable[[], None]:
    """Adds a subscriber and returns the function that removes it again."""
    _subscribers.append(subscriber)
    return lambda: _subscribers.remove(subscriber)


async def emit(event: MessagingEvent) -> None:
    """
    Call only after the commit. A subscriber that fails is logged and skipped: the change has
    already happened, so the request must not report an error for it.
    """
    for subscriber in list(_subscribers):
        try:
            await subscriber(event)
        except Exception:  # noqa: BLE001
            logger.exception(
                "messaging_event_subscriber_failed",
                extra={"event_type": event.type.value, "message_id": str(event.message_id)},
            )
