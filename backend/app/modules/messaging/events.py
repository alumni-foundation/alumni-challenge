"""
"Something in a conversation changed", announced AFTER the change is committed. `live.py`
subscribes here and turns these into the Server-Sent Events people receive.

Deliberately not the domain_events outbox. That queue exists for work that must happen sooner or
later (emails): it is drained every 5 seconds, 20 rows at a time, so chat events would arrive late,
keep a row per message for ever, and queue up in front of password-reset emails. A live update is
the opposite: worthless if late, and safe to lose, because the messages themselves are in the
database and a client that reconnects reads them from there.

The event itself carries ids and times only, never message text. A subscriber that needs the
text reads it from the database.
"""

import enum
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger("messaging")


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
    # For a read only: when it happened.
    read_at: datetime | None = None


# Given the request's session, whose changes are already committed.
Subscriber = Callable[[AsyncSession, MessagingEvent], Awaitable[None]]

_subscribers: list[Subscriber] = []


def subscribe(subscriber: Subscriber) -> Callable[[], None]:
    """Adds a subscriber and returns the function that removes it again."""
    _subscribers.append(subscriber)
    return lambda: _subscribers.remove(subscriber)


async def emit(db: AsyncSession, event: MessagingEvent) -> None:
    """
    Call only after the commit. A subscriber that fails is logged and skipped: the change has
    already happened, so the request must not report an error for it. The log line carries the
    request id, and the kind of error but not its text, which could quote what was being sent.
    """
    for subscriber in list(_subscribers):
        try:
            await subscriber(db, event)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "messaging_event_subscriber_failed",
                event_type=event.type.value,
                message_id=str(event.message_id),
                error=type(exc).__name__,
            )
