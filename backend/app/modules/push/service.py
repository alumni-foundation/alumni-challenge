"""
Who may be notified, and the sending. A person only ever touches their own subscriptions.

A notification says who wrote and which conversation, never what was written: it shows on lock
screens.
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import delete, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors.exceptions import ConflictError
from app.infrastructure.push import PushOutcome, PushSender
from app.modules.alumni.models import AlumniProfile
from app.modules.identity.models import Session
from app.modules.messaging.models import Conversation, Message
from app.modules.messaging.service import may_deliver
from app.modules.push import schemas
from app.modules.push.models import USER_AGENT_MAX, PushSubscription

logger = structlog.get_logger("push")

MAX_SUBSCRIPTIONS_PER_USER = 10


async def subscribe(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    sign_in_id: uuid.UUID,
    data: schemas.SubscriptionCreate,
    user_agent: str | None,
) -> None:
    """
    Adds this browser, or refreshes it. A browser that someone else used before moves to the
    caller, but only if the caller holds the same keys, which only that browser has.
    """
    values = {
        "user_id": user_id,
        "sign_in_id": sign_in_id,
        "p256dh": data.keys.p256dh,
        "auth": data.keys.auth,
        "user_agent": user_agent[:USER_AGENT_MAX] if user_agent else None,
    }
    saved = await db.scalar(
        pg_insert(PushSubscription)
        # The real time of the insert: the column's default, now(), is the same for every row
        # written in one transaction, which would leave "oldest" undecided.
        .values(
            id=uuid.uuid4(),
            endpoint=data.endpoint,
            created_at=func.clock_timestamp(),
            **values,
        )
        .on_conflict_do_update(
            constraint="uq_push_subscriptions_endpoint",
            set_={**values, "updated_at": func.clock_timestamp()},
            where=or_(
                PushSubscription.user_id == user_id,
                (PushSubscription.p256dh == data.keys.p256dh)
                & (PushSubscription.auth == data.keys.auth),
            ),
        )
        .returning(PushSubscription.id)
    )
    if saved is None:
        raise ConflictError(
            "This browser's notification address is already in use. Turn notifications off and "
            "on again.",
            code="subscription_in_use",
        )
    # Over the limit, the others are dropped in this order: never notified first, then the longest
    # since a notification, then the oldest, then by id. So it is read newest first and the ones
    # past the limit go. The one just saved always stays.
    surplus = (
        select(PushSubscription.id)
        .where(PushSubscription.user_id == user_id, PushSubscription.id != saved)
        .order_by(
            PushSubscription.last_used_at.desc().nulls_last(),
            PushSubscription.created_at.desc(),
            PushSubscription.id.desc(),
        )
        .offset(MAX_SUBSCRIPTIONS_PER_USER - 1)
    )
    await db.execute(delete(PushSubscription).where(PushSubscription.id.in_(surplus)))


async def unsubscribe(db: AsyncSession, *, user_id: uuid.UUID, endpoint: str) -> None:
    """Removing one that is not there, or is someone else's, does nothing and says nothing."""
    await db.execute(
        delete(PushSubscription).where(
            PushSubscription.user_id == user_id, PushSubscription.endpoint == endpoint
        )
    )


async def _live_subscriptions(db: AsyncSession, user_id: uuid.UUID) -> list[PushSubscription]:
    """This person's browsers whose sign-in is still going. The others are removed."""
    lifetime = timedelta(days=get_settings().refresh_token_expire_days)
    signed_in = exists().where(
        Session.user_id == PushSubscription.user_id,
        or_(
            Session.id == PushSubscription.sign_in_id,
            Session.family_id == PushSubscription.sign_in_id,
        ),
        Session.revoked_at.is_(None),
        Session.created_at >= datetime.now(UTC) - lifetime,
    )
    await db.execute(
        delete(PushSubscription).where(PushSubscription.user_id == user_id, ~signed_in)
    )
    rows = await db.scalars(
        select(PushSubscription)
        .where(PushSubscription.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    return list(rows.all())


async def notify_new_message(db: AsyncSession, message_id: uuid.UUID, sender: PushSender) -> int:
    """
    Tells the other person in the thread about a message, on each of their browsers. Returns how
    many accepted it. Decided at the time of sending, so a block made in the meantime counts.
    The caller commits.
    """
    message = await db.get(Message, message_id, populate_existing=True)
    if message is None or message.deleted_at is not None:
        return 0
    conversation = await db.get(Conversation, message.conversation_id)
    if conversation is None:
        return 0
    recipient_id = (
        conversation.user_b_id
        if conversation.user_a_id == message.sender_id
        else conversation.user_a_id
    )
    if not await may_deliver(db, sender_id=message.sender_id, recipient_id=recipient_id):
        return 0
    subscriptions = await _live_subscriptions(db, recipient_id)
    if not subscriptions:
        return 0

    name = await db.scalar(
        select(AlumniProfile.full_name).where(AlumniProfile.user_id == message.sender_id)
    )
    words = (name or "").split()
    payload = json.dumps(
        {
            "body": f"New message from {words[0] if words else 'a member'}",
            "conversation_id": str(conversation.id),
        }
    )
    outcomes = await asyncio.gather(
        *(
            sender.send(endpoint=s.endpoint, p256dh=s.p256dh, auth=s.auth, payload=payload)
            for s in subscriptions
        ),
        return_exceptions=True,
    )
    delivered = 0
    for subscription, outcome in zip(subscriptions, outcomes, strict=True):
        if outcome == PushOutcome.SENT:
            subscription.last_used_at = datetime.now(UTC)
            delivered += 1
        elif outcome == PushOutcome.GONE:
            await db.delete(subscription)
        else:
            logger.warning(
                "push_not_delivered",
                message_id=str(message_id),
                subscription_id=str(subscription.id),
                error=type(outcome).__name__ if isinstance(outcome, BaseException) else None,
            )
    await db.flush()
    return delivered
