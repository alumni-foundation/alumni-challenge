"""
Who is told what, when a conversation changes. The names and payloads are the contract in
web/MESSAGING_API_WISHLIST.md ("Live events").

`message.created` is the only event with text in it: the message exactly as the messages endpoint
returns it, sent to both people, so that the sender's other tabs and devices show it too. Nothing
here logs a payload.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.live.channels import publish
from app.modules.messaging import events, service
from app.modules.messaging.events import EventType, MessagingEvent
from app.modules.messaging.models import Message


async def _unread_changed(db: AsyncSession, user_id: uuid.UUID) -> None:
    count = await service.unread_count(db, user_id)
    await publish(user_id, "unread.changed", {"total": count.unread_count})


async def announce(db: AsyncSession, event: MessagingEvent) -> None:
    others = [m for m in event.member_ids if m != event.actor_user_id]
    conversation_id = str(event.conversation_id)
    if event.type == EventType.MESSAGE_CREATED:
        message = await db.get(Message, event.message_id, populate_existing=True)
        if message is None:
            return
        data = service.message_response(message).model_dump(mode="json")
        for member in event.member_ids:
            await publish(member, event.type.value, data)
        for member in others:
            await _unread_changed(db, member)
    elif event.type == EventType.MESSAGE_DELETED:
        data = {"conversation_id": conversation_id, "message_id": str(event.message_id)}
        for member in event.member_ids:
            await publish(member, event.type.value, data)
        for member in others:
            await _unread_changed(db, member)
    elif event.type == EventType.CONVERSATION_READ:
        assert event.read_at is not None
        for member in others:
            await publish(
                member,
                event.type.value,
                {
                    "conversation_id": conversation_id,
                    "reader_id": str(event.actor_user_id),
                    # Written the way the API writes times everywhere else.
                    "read_at": event.read_at.isoformat().replace("+00:00", "Z"),
                },
            )
        await _unread_changed(db, event.actor_user_id)


events.subscribe(announce)
