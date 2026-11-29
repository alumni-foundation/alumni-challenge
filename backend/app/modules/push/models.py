import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.database.mixins import TimestampMixin, UUIDPrimaryKeyMixin
from app.infrastructure.database.session import Base

ENDPOINT_MAX = 2048
USER_AGENT_MAX = 255


class PushSubscription(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """
    One browser that agreed to receive notifications. The endpoint is an address at the browser
    maker's push service; anyone holding it and our private key can notify that browser, so it is
    never logged or returned.

    `sign_in_id` names the sign-in that subscribed (the id of its first session, which survives
    token rotation). Nothing is sent once that sign-in has ended: signed out, revoked, expired,
    password changed or account suspended.
    """

    __tablename__ = "push_subscriptions"
    __table_args__ = (UniqueConstraint("endpoint", name="uq_push_subscriptions_endpoint"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sign_in_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(ENDPOINT_MAX), nullable=False)
    # The browser's public key and shared secret, base64url: what the payload is encrypted to.
    p256dh: Mapped[str] = mapped_column(String(128), nullable=False)
    auth: Mapped[str] = mapped_column(String(64), nullable=False)
    user_agent: Mapped[str | None] = mapped_column(String(USER_AGENT_MAX), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
