import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.mixins import UUIDPrimaryKeyMixin
from app.infrastructure.database.session import Base

BODY_MAX = 2000


class Conversation(UUIDPrimaryKeyMixin, Base):
    """
    One thread per pair of users. The pair is stored in a fixed order (`user_a_id` is the smaller
    id), so the unique constraint holds whichever side opens it. `last_activity_at` is the time
    of the newest message, or of creation while there is none, and is what the list is sorted by.
    """

    __tablename__ = "conversations"
    __table_args__ = (
        UniqueConstraint("user_a_id", "user_b_id", name="uq_conversations_pair"),
        CheckConstraint("user_a_id < user_b_id", name="ck_conversations_pair_order"),
        # "My conversations by last activity": I can be on either side of the pair.
        Index("ix_conversations_user_a_activity", "user_a_id", text("last_activity_at DESC")),
        Index("ix_conversations_user_b_activity", "user_b_id", text("last_activity_at DESC")),
    )

    user_a_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    user_b_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_activity_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ConversationMember(UUIDPrimaryKeyMixin, Base):
    """
    One person's side of a thread: how far they have read, and whether it is left out of their
    list. A thread somebody else opened stays hidden from the other person until it holds a
    message, so pressing "Message" and writing nothing shows them nothing.
    """

    __tablename__ = "conversation_members"
    __table_args__ = (
        UniqueConstraint("conversation_id", "user_id", name="uq_conversation_members_pair"),
        Index("ix_conversation_members_user_id", "user_id"),
    )

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # When this person last marked the thread read, and the newest message it covered.
    last_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_read_message_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "messages.id",
            ondelete="SET NULL",
            name="fk_conversation_members_last_read_message_id_messages",
        ),
        nullable=True,
    )
    hidden: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )


class Message(UUIDPrimaryKeyMixin, Base):
    """
    Plain text. `created_at` is set by the service while it holds the conversation's row lock, so
    within one thread the times rise in the order the messages were committed.

    `read_at` is when the other person first read it; a thread has exactly two people, so one
    column is enough. `deleted_at` is a soft delete: the member API stops showing the text, and
    it stays in the row so that a reported message can still be reviewed.
    """

    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("sender_id", "idempotency_key", name="uq_messages_sender_idempotency_key"),
        CheckConstraint(
            f"char_length(body) BETWEEN 1 AND {BODY_MAX}", name="ck_messages_body_length"
        ),
        # "Messages in a conversation, newest first", and the cursor over them.
        Index(
            "ix_messages_conversation_newest",
            "conversation_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
        # Unread counts and "mark as read" only ever look at these.
        Index(
            "ix_messages_unread",
            "conversation_id",
            "sender_id",
            postgresql_where=text("read_at IS NULL"),
        ),
    )

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    sender_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    body: Mapped[str] = mapped_column(String(BODY_MAX), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()
    )
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
