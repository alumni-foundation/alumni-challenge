"""
One-to-one messaging between connected people. Every rule lives here; the router only commits and
announces.

* Membership is the only way in. A thread or message the caller is not part of is "not found",
  exactly like one that does not exist, so ids cannot be probed. Staff roles give no access.
* Writing needs an accepted connection, no block either way and an active account on the other
  side, checked at the moment of writing. Reading what is already there stays possible.
* The other person is never told they were blocked: a refused send gives them the same
  `conversation_read_only` as an ended connection, and `read_only_reason` calls it
  "unavailable", as for a suspended or deleted account. Only the person who set a block is told
  so (as the connections module already does).
* Everything that orders messages happens under the conversation's row lock: `created_at` is
  taken after the lock, so it rises in commit order, and a page or a "read up to here" can never
  be overtaken by a message that commits later with an earlier time.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, case, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors.exceptions import ForbiddenError, NotFoundError, ValidationError
from app.core.rate_limit import hit
from app.modules.alumni.models import AlumniProfile
from app.modules.alumni.service import visible_to_signed_in_member
from app.modules.connections.models import Connection, ConnectionStatus
from app.modules.files.urls import signed_file_path
from app.modules.identity.models import User, UserStatus
from app.modules.messaging import schemas
from app.modules.messaging.events import EventType, MessagingEvent
from app.modules.messaging.models import Conversation, ConversationMember, Message

SEND_LIMIT = 20
SEND_WINDOW_SECONDS = 60
START_LIMIT = 10
START_WINDOW_SECONDS = 3600
PREVIEW_LENGTH = 140
DELETED_ACCOUNT_NAME = "Deleted account"


@dataclass(frozen=True)
class _SendState:
    read_only_reason: schemas.ReadOnlyReason | None
    connected: bool
    blocked_by_me: bool

    @property
    def can_send(self) -> bool:
        return self.read_only_reason is None


def _pair(one: uuid.UUID, two: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """The fixed order a pair is stored in. Python and Postgres order UUIDs the same way."""
    return (one, two) if one < two else (two, one)


def _members(conversation: Conversation) -> tuple[uuid.UUID, uuid.UUID]:
    return (conversation.user_a_id, conversation.user_b_id)


def _other(conversation: Conversation, user_id: uuid.UUID) -> uuid.UUID:
    return conversation.user_b_id if conversation.user_a_id == user_id else conversation.user_a_id


def _text(message: Message) -> str | None:
    """A deleted message's text is never handed out to the people in the thread."""
    return None if message.deleted_at is not None else message.body


def message_response(message: Message) -> schemas.Message:
    return schemas.Message(
        id=message.id,
        conversation_id=message.conversation_id,
        sender_id=message.sender_id,
        body=_text(message),
        deleted=message.deleted_at is not None,
        created_at=message.created_at,
        read_at=message.read_at,
    )


# ------------------------------------------------------------------------------ who may write


def _judge(
    rows: list[Connection], *, user_id: uuid.UUID, other_status: UserStatus | None
) -> _SendState:
    """`rows` are all connection rows between the two people (normally one, or none)."""
    blocked = [c for c in rows if c.status == ConnectionStatus.BLOCKED]
    connected = not blocked and any(c.status == ConnectionStatus.ACCEPTED for c in rows)
    blocked_by_me = any(c.blocked_by == user_id for c in blocked)
    reason: schemas.ReadOnlyReason | None = None
    if other_status != UserStatus.ACTIVE:
        reason = "unavailable"
    elif blocked_by_me:
        reason = "blocked_by_you"
    elif blocked:
        reason = "unavailable"
    elif not connected:
        reason = "connection_ended"
    return _SendState(read_only_reason=reason, connected=connected, blocked_by_me=blocked_by_me)


async def _send_state(db: AsyncSession, user_id: uuid.UUID, other_id: uuid.UUID) -> _SendState:
    """
    Read for a write: the connection rows are share-locked until commit, so a block or removal
    made at the same moment either lands first (and is seen) or waits for this write.
    """
    rows = list(
        (
            await db.scalars(
                select(Connection)
                .where(
                    ((Connection.requester_id == user_id) & (Connection.addressee_id == other_id))
                    | ((Connection.requester_id == other_id) & (Connection.addressee_id == user_id))
                )
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    other_status = await db.scalar(select(User.status).where(User.id == other_id))
    return _judge(rows, user_id=user_id, other_status=other_status)


async def may_deliver(db: AsyncSession, *, sender_id: uuid.UUID, recipient_id: uuid.UUID) -> bool:
    """
    Whether the other person may be told about a message now: both accounts active, an accepted
    connection and no block either way, so the thread is writable.
    """
    if sender_id == recipient_id:
        return False
    rows = list(
        (
            await db.scalars(
                select(Connection)
                .where(
                    (
                        (Connection.requester_id == sender_id)
                        & (Connection.addressee_id == recipient_id)
                    )
                    | (
                        (Connection.requester_id == recipient_id)
                        & (Connection.addressee_id == sender_id)
                    )
                )
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    statuses = (
        await db.scalars(select(User.status).where(User.id.in_((sender_id, recipient_id))))
    ).all()
    if len(statuses) != 2 or any(s != UserStatus.ACTIVE for s in statuses):
        return False
    return _judge(rows, user_id=sender_id, other_status=UserStatus.ACTIVE).can_send


# ------------------------------------------------------------------------------ membership


async def _own_conversation(
    db: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID, *, lock: bool = False
) -> tuple[Conversation, ConversationMember]:
    stmt = (
        select(Conversation, ConversationMember)
        .join(ConversationMember, ConversationMember.conversation_id == Conversation.id)
        .where(Conversation.id == conversation_id, ConversationMember.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update(of=Conversation)
    row = (await db.execute(stmt)).one_or_none()
    if row is None:
        raise NotFoundError("Conversation not found.")
    return row[0], row[1]


async def _own_message(
    db: AsyncSession, user_id: uuid.UUID, message_id: uuid.UUID
) -> tuple[Message, Conversation]:
    """A message in a thread the caller belongs to, whoever sent it."""
    row = (
        await db.execute(
            select(Message, Conversation)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .join(ConversationMember, ConversationMember.conversation_id == Conversation.id)
            .where(Message.id == message_id, ConversationMember.user_id == user_id)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Message not found.")
    return row[0], row[1]


async def _db_now(db: AsyncSession) -> datetime:
    now: datetime = (await db.execute(select(func.clock_timestamp()))).scalar_one()
    return now


# ------------------------------------------------------------------------------ conversations


async def _views(
    db: AsyncSession, user_id: uuid.UUID, conversations: list[Conversation]
) -> list[schemas.Conversation]:
    """The list rows, with a fixed number of queries however many threads there are."""
    if not conversations:
        return []
    ids = [c.id for c in conversations]
    others = {c.id: _other(c, user_id) for c in conversations}
    other_ids = set(others.values())

    statuses: dict[uuid.UUID, UserStatus] = {
        uid: status
        for uid, status in (
            await db.execute(select(User.id, User.status).where(User.id.in_(other_ids)))
        ).all()
    }
    profiles = {
        p.user_id: p
        for p in (
            await db.scalars(select(AlumniProfile).where(AlumniProfile.user_id.in_(other_ids)))
        ).all()
    }
    links: dict[uuid.UUID, list[Connection]] = {}
    for c in (
        await db.scalars(
            select(Connection).where(
                ((Connection.requester_id == user_id) & Connection.addressee_id.in_(other_ids))
                | ((Connection.addressee_id == user_id) & Connection.requester_id.in_(other_ids))
            )
        )
    ).all():
        other = c.addressee_id if c.requester_id == user_id else c.requester_id
        links.setdefault(other, []).append(c)
    # A thread's newest message is the one written at its last_activity_at (times are unique
    # within a thread), so this reads one index entry per thread.
    latest = {
        m.conversation_id: m
        for m in (
            await db.scalars(
                select(Message).where(
                    tuple_(Message.conversation_id, Message.created_at).in_(
                        [(c.id, c.last_activity_at) for c in conversations]
                    )
                )
            )
        ).all()
    }
    unread: dict[uuid.UUID, int] = {
        cid: count
        for cid, count in (
            await db.execute(
                select(Message.conversation_id, func.count())
                .where(
                    Message.conversation_id.in_(ids),
                    Message.sender_id != user_id,
                    Message.read_at.is_(None),
                    Message.deleted_at.is_(None),
                )
                .group_by(Message.conversation_id)
            )
        ).all()
    }

    items = []
    for conversation in conversations:
        other_id = others[conversation.id]
        status = statuses.get(other_id)
        rows = links.get(other_id, [])
        state = _judge(rows, user_id=user_id, other_status=status)
        blocked_by_them = any(
            c.status == ConnectionStatus.BLOCKED and c.blocked_by == other_id for c in rows
        )
        # A suspended or deleted account's profile is not shown here, and a deleted one is named
        # as such. Someone who blocked you looks like a suspended account: showing their name
        # next to "unavailable" would give the block away.
        shown = status == UserStatus.ACTIVE and not blocked_by_them
        profile = profiles.get(other_id) if shown else None
        avatar = None
        if (
            profile is not None
            and profile.avatar_file_id is not None
            and visible_to_signed_in_member(profile.profile_visibility, connected=state.connected)
        ):
            avatar = signed_file_path(profile.avatar_file_id)
        message = latest.get(conversation.id)
        items.append(
            schemas.Conversation(
                id=conversation.id,
                other_user_id=other_id,
                other_profile_id=profile.id if profile else None,
                other_full_name=DELETED_ACCOUNT_NAME
                if status == UserStatus.DELETED
                else (profile.full_name if profile else None),
                other_avatar_url=avatar,
                last_message=schemas.MessagePreview(
                    id=message.id,
                    sender_id=message.sender_id,
                    body=None if message.deleted_at else message.body[:PREVIEW_LENGTH],
                    deleted=message.deleted_at is not None,
                    created_at=message.created_at,
                )
                if message
                else None,
                unread_count=unread.get(conversation.id, 0),
                updated_at=conversation.last_activity_at,
                can_send=state.can_send,
                read_only_reason=state.read_only_reason,
            )
        )
    return items


async def list_conversations(
    db: AsyncSession, user_id: uuid.UUID, *, limit: int, offset: int
) -> tuple[list[schemas.Conversation], int]:
    mine = (
        select(Conversation)
        .join(ConversationMember, ConversationMember.conversation_id == Conversation.id)
        .where(ConversationMember.user_id == user_id, ConversationMember.hidden.is_(False))
    )
    total = await db.scalar(select(func.count()).select_from(mine.subquery()))
    rows = list(
        (
            await db.scalars(
                mine.order_by(Conversation.last_activity_at.desc(), Conversation.id)
                .limit(limit)
                .offset(offset)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    return await _views(db, user_id, rows), int(total or 0)


async def get_conversation(
    db: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID
) -> schemas.Conversation:
    conversation, _ = await _own_conversation(db, user_id, conversation_id)
    return (await _views(db, user_id, [conversation]))[0]


async def _find_pair(db: AsyncSession, user_a: uuid.UUID, user_b: uuid.UUID) -> Conversation | None:
    return await db.scalar(
        select(Conversation).where(
            Conversation.user_a_id == user_a, Conversation.user_b_id == user_b
        )
    )


async def start_conversation(
    db: AsyncSession, user_id: uuid.UUID, other_id: uuid.UUID
) -> tuple[schemas.Conversation, bool]:
    """Opens the thread with a connected person, or returns the one that exists. (view, created)"""
    if other_id == user_id:
        raise ValidationError("You cannot message yourself.")
    state = await _send_state(db, user_id, other_id)
    if state.blocked_by_me:
        raise ForbiddenError(
            "You have blocked this person. Unblock them first.", code="blocked_by_you"
        )
    if not state.can_send:
        # The same answer for a stranger, a block by them, a suspended account and an id that
        # belongs to nobody.
        raise ForbiddenError(
            "You can only message people you are connected with.", code="not_connected"
        )

    user_a, user_b = _pair(user_id, other_id)
    conversation = await _find_pair(db, user_a, user_b)
    created = False
    if conversation is None:
        await hit(
            f"ratelimit:conversation_start:{user_id}",
            limit=START_LIMIT,
            window_seconds=START_WINDOW_SECONDS,
            message="You have started a lot of new conversations. Please try again later.",
            tell_retry_after=True,
        )
        # If the other side (or a second tap) is creating it right now, this waits for them and
        # then inserts nothing.
        new_id = await db.scalar(
            pg_insert(Conversation)
            .values(id=uuid.uuid4(), user_a_id=user_a, user_b_id=user_b)
            .on_conflict_do_nothing(constraint="uq_conversations_pair")
            .returning(Conversation.id)
        )
        if new_id is not None:
            created = True
            db.add_all(
                [
                    ConversationMember(
                        conversation_id=new_id, user_id=member, hidden=member != user_id
                    )
                    for member in (user_a, user_b)
                ]
            )
            await db.flush()
        conversation = await _find_pair(db, user_a, user_b)
        assert conversation is not None
    await db.execute(
        update(ConversationMember)
        .where(
            ConversationMember.conversation_id == conversation.id,
            ConversationMember.user_id == user_id,
        )
        .values(hidden=False)
    )
    return (await _views(db, user_id, [conversation]))[0], created


# ------------------------------------------------------------------------------ messages


async def list_messages(
    db: AsyncSession,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    *,
    limit: int,
    before: str | None,
) -> list[schemas.Message]:
    """Newest first. `before` is a message id from this thread, or a time with its zone."""
    await _own_conversation(db, user_id, conversation_id)
    stmt = select(Message).where(Message.conversation_id == conversation_id)
    if before is not None:
        stmt = stmt.where(await _older_than(db, conversation_id, before))
    rows = (
        await db.scalars(
            stmt.order_by(Message.created_at.desc(), Message.id.desc())
            .limit(limit)
            .execution_options(populate_existing=True)
        )
    ).all()
    return [message_response(m) for m in rows]


async def _older_than(
    db: AsyncSession, conversation_id: uuid.UUID, before: str
) -> ColumnElement[bool]:
    try:
        message_id = uuid.UUID(before)
    except ValueError:
        pass
    else:
        cursor = (
            await db.execute(
                select(Message.created_at, Message.id).where(
                    Message.id == message_id, Message.conversation_id == conversation_id
                )
            )
        ).one_or_none()
        if cursor is None:
            raise NotFoundError("Message not found.")
        return tuple_(Message.created_at, Message.id) < tuple_(cursor.created_at, cursor.id)
    try:
        moment = datetime.fromisoformat(before)
    except ValueError:
        moment = None
    if moment is None or moment.tzinfo is None:
        raise ValidationError(
            "`before` must be a message id or a time such as 2026-01-31T12:00:00Z.",
            code="invalid_cursor",
        )
    return Message.created_at < moment


async def _find_by_key(db: AsyncSession, sender_id: uuid.UUID, key: str) -> Message | None:
    return await db.scalar(
        select(Message)
        .where(Message.sender_id == sender_id, Message.idempotency_key == key)
        .execution_options(populate_existing=True)
    )


def _replay(existing: Message, conversation_id: uuid.UUID, body: str) -> Message:
    if existing.conversation_id != conversation_id or existing.body != body:
        raise ValidationError(
            "This Idempotency-Key was already used for a different message.",
            code="idempotency_key_reused",
        )
    return existing


async def send_message(
    db: AsyncSession,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    *,
    body: str,
    idempotency_key: str,
) -> tuple[Message, MessagingEvent | None]:
    """
    Returns the message and, if this call wrote it, the event to announce after the commit. A
    retry with the same key returns the original and no event; it is answered before the rate
    limit and the connection check, because the message was already accepted.
    """
    await _own_conversation(db, user_id, conversation_id)
    existing = await _find_by_key(db, user_id, idempotency_key)
    if existing is not None:
        return _replay(existing, conversation_id, body), None

    await hit(
        f"ratelimit:message_send:{user_id}",
        limit=SEND_LIMIT,
        window_seconds=SEND_WINDOW_SECONDS,
        message="You are sending messages too quickly. Please wait a minute and try again.",
        tell_retry_after=True,
    )

    conversation, _ = await _own_conversation(db, user_id, conversation_id, lock=True)
    # The same request may have been committed while we waited for the lock.
    existing = await _find_by_key(db, user_id, idempotency_key)
    if existing is not None:
        return _replay(existing, conversation_id, body), None

    state = await _send_state(db, user_id, _other(conversation, user_id))
    if state.blocked_by_me:
        raise ForbiddenError(
            "You have blocked this person. Unblock them first.", code="blocked_by_you"
        )
    if not state.can_send:
        raise ForbiddenError(
            "You can no longer send messages in this conversation.",
            code="conversation_read_only",
        )

    # Strictly later than the message before, even if the server clock steps back.
    created_at = max(await _db_now(db), conversation.last_activity_at + timedelta(microseconds=1))
    message = Message(
        conversation_id=conversation.id,
        sender_id=user_id,
        body=body,
        created_at=created_at,
        idempotency_key=idempotency_key,
    )
    try:
        async with db.begin_nested():
            db.add(message)
            await db.flush()
    except IntegrityError as exc:
        # The same key used at the same moment in another thread, which has its own lock.
        if "uq_messages_sender_idempotency_key" in str(exc.orig):
            existing = await _find_by_key(db, user_id, idempotency_key)
            if existing is not None:
                return _replay(existing, conversation_id, body), None
        raise
    conversation.last_activity_at = created_at
    await db.execute(
        update(ConversationMember)
        .where(ConversationMember.conversation_id == conversation.id)
        .values(hidden=False)
    )
    await db.flush()
    return message, MessagingEvent(
        type=EventType.MESSAGE_CREATED,
        conversation_id=conversation.id,
        member_ids=_members(conversation),
        message_id=message.id,
        actor_user_id=user_id,
    )


async def mark_read(
    db: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID
) -> MessagingEvent | None:
    """Everything in the thread up to now. Returns an event only if the read position moved."""
    conversation, member = await _own_conversation(db, user_id, conversation_id, lock=True)
    now = await _db_now(db)
    await db.execute(
        update(Message)
        .where(
            Message.conversation_id == conversation.id,
            Message.sender_id != user_id,
            Message.read_at.is_(None),
        )
        .values(read_at=now)
    )
    newest = await db.scalar(
        select(Message.id)
        .where(Message.conversation_id == conversation.id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(1)
    )
    moved = newest is not None and newest != member.last_read_message_id
    member.last_read_at = now
    member.last_read_message_id = newest
    await db.flush()
    if not moved:
        return None
    assert newest is not None
    return MessagingEvent(
        type=EventType.CONVERSATION_READ,
        conversation_id=conversation.id,
        member_ids=_members(conversation),
        message_id=newest,
        actor_user_id=user_id,
        read_at=now,
    )


async def delete_message(
    db: AsyncSession, user_id: uuid.UUID, message_id: uuid.UUID
) -> MessagingEvent | None:
    """
    Soft delete of the caller's own message, allowed even in a read-only thread. Deleting twice
    changes nothing and announces nothing.
    """
    message, conversation = await _own_message(db, user_id, message_id)
    if message.sender_id != user_id:
        raise ForbiddenError("You can only delete your own messages.", code="not_your_message")
    changed = await db.scalar(
        update(Message)
        .where(Message.id == message.id, Message.deleted_at.is_(None))
        .values(deleted_at=func.clock_timestamp())
        .returning(Message.id)
        .execution_options(synchronize_session=False)
    )
    if changed is None:
        return None
    return MessagingEvent(
        type=EventType.MESSAGE_DELETED,
        conversation_id=conversation.id,
        member_ids=_members(conversation),
        message_id=message.id,
        actor_user_id=user_id,
    )


async def unread_count(db: AsyncSession, user_id: uuid.UUID) -> schemas.UnreadCount:
    row = (
        await db.execute(
            select(func.count(), func.count(Message.conversation_id.distinct()))
            .select_from(ConversationMember)
            .join(Message, Message.conversation_id == ConversationMember.conversation_id)
            .where(
                ConversationMember.user_id == user_id,
                ConversationMember.hidden.is_(False),
                Message.sender_id != user_id,
                Message.read_at.is_(None),
                Message.deleted_at.is_(None),
            )
        )
    ).one()
    return schemas.UnreadCount(unread_count=row[0], unread_conversations=row[1])


# ------------------------------------------------------------------------------ reports


async def check_reportable(
    db: AsyncSession, *, message_id: uuid.UUID, reporter_user_id: uuid.UUID
) -> None:
    """
    Only someone in the thread can report a message, and not their own. A deleted message can
    still be reported, so removing it quickly does not escape review.
    """
    message, _ = await _own_message(db, reporter_user_id, message_id)
    if message.sender_id == reporter_user_id:
        raise ValidationError("You cannot report your own message.")


async def get_reported_message(
    db: AsyncSession, *, report_id: uuid.UUID, message_id: uuid.UUID
) -> schemas.ReportedMessageResponse:
    """
    For moderation only, which decides who may call it and audits it. Reads one message and its
    sender; there is deliberately no way from here to the rest of the thread.
    """
    row = (
        await db.execute(
            select(Message, User.status, AlumniProfile.id, AlumniProfile.full_name)
            .join(User, User.id == Message.sender_id)
            .outerjoin(AlumniProfile, AlumniProfile.user_id == Message.sender_id)
            .where(Message.id == message_id)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Message not found.")
    message, status, profile_id, full_name = row
    return schemas.ReportedMessageResponse(
        report_id=report_id,
        message_id=message.id,
        body=message.body,
        created_at=message.created_at,
        deleted_at=message.deleted_at,
        sender=schemas.ReportedMessageSender(
            user_id=message.sender_id,
            profile_id=profile_id,
            full_name=full_name,
            account_status=status,
        ),
    )


# ------------------------------------------------------------------------------ data export


async def export_sent_messages(db: AsyncSession, user_id: uuid.UUID) -> list[dict[str, Any]]:
    """
    Every message this person sent, oldest first, with the name of who it went to: "Deleted
    account" once that account is gone, and none while it is suspended, as in the app. A message
    they deleted is included, with the time they deleted it, because we still hold it.
    """
    other_id = case(
        (Conversation.user_a_id == user_id, Conversation.user_b_id),
        else_=Conversation.user_a_id,
    )
    rows = (
        await db.execute(
            select(Message, User.status, AlumniProfile.full_name)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .join(User, User.id == other_id)
            .outerjoin(AlumniProfile, AlumniProfile.user_id == User.id)
            .where(Message.sender_id == user_id)
            .order_by(Message.created_at, Message.id)
        )
    ).all()
    names = {UserStatus.DELETED: DELETED_ACCOUNT_NAME, UserStatus.SUSPENDED: None}
    return [
        {
            "conversation_id": str(m.conversation_id),
            "sent_at": m.created_at.isoformat(),
            "to": names.get(status, full_name),
            "body": m.body,
            "deleted_at": m.deleted_at.isoformat() if m.deleted_at else None,
        }
        for m, status, full_name in rows
    ]
