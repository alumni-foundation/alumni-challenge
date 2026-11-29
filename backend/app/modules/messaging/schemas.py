"""
The shapes in web/MESSAGING_API_WISHLIST.md. Message text is stored and returned as plain text:
nothing here renders, escapes or interprets markup, and the web app shows it as text.
"""

import unicodedata
import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field

from app.modules.identity.models import UserStatus
from app.modules.messaging.models import BODY_MAX

# Cleaning happens before the length check, so this only stops absurd input early.
RAW_BODY_MAX = BODY_MAX * 4


def clean_body(value: str) -> str:
    """
    Removes control characters (and lone surrogates, which the database cannot store), keeping
    new lines and tabs, then trims. The result must be 1 to 2000 characters.
    """
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = "".join(
        ch for ch in value if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cs")
    ).strip()
    if not value:
        raise ValueError("Please write a message.")
    if len(value) > BODY_MAX:
        raise ValueError(f"A message can be at most {BODY_MAX} characters.")
    return value


# Why you cannot write. "unavailable" covers a block by the other person and a suspended or
# deleted account, without saying which.
ReadOnlyReason = Literal["blocked_by_you", "connection_ended", "unavailable"]


class ConversationCreate(BaseModel):
    user_id: uuid.UUID


class MessageSend(BaseModel):
    body: Annotated[str, Field(max_length=RAW_BODY_MAX), AfterValidator(clean_body)]


class MessagePreview(BaseModel):
    id: uuid.UUID
    sender_id: uuid.UUID
    # Null exactly when `deleted` is true.
    body: str | None
    deleted: bool
    created_at: datetime


class Conversation(BaseModel):
    id: uuid.UUID
    other_user_id: uuid.UUID
    other_profile_id: uuid.UUID | None
    other_full_name: str | None
    other_avatar_url: str | None
    last_message: MessagePreview | None
    unread_count: int
    updated_at: datetime
    can_send: bool
    # Null exactly when `can_send` is true.
    read_only_reason: ReadOnlyReason | None


class Message(BaseModel):
    id: uuid.UUID
    conversation_id: uuid.UUID
    sender_id: uuid.UUID
    # Null exactly when `deleted` is true.
    body: str | None
    deleted: bool
    created_at: datetime
    read_at: datetime | None


class UnreadCount(BaseModel):
    unread_count: int
    unread_conversations: int


class ReportedMessageSender(BaseModel):
    user_id: uuid.UUID
    profile_id: uuid.UUID | None
    full_name: str | None
    account_status: UserStatus


class ReportedMessageResponse(BaseModel):
    """What a moderator sees: the one reported message and who sent it. Nothing else."""

    report_id: uuid.UUID
    message_id: uuid.UUID
    body: str
    created_at: datetime
    deleted_at: datetime | None
    sender: ReportedMessageSender
