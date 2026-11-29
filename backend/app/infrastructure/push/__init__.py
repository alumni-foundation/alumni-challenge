"""
Web Push: one encrypted POST to the browser maker's push service, signed with our VAPID key.
"""

import asyncio
import enum
from typing import Protocol

import requests
import structlog
from pywebpush import WebPushException, webpush

from app.core.config import Settings

logger = structlog.get_logger("push")

TIMEOUT_SECONDS = 10.0
# How long the push service keeps a notification for a phone that is off.
TTL_SECONDS = 24 * 60 * 60


class PushOutcome(enum.Enum):
    SENT = "sent"
    # The subscription no longer exists: forget it.
    GONE = "gone"
    FAILED = "failed"


class PushSender(Protocol):
    async def send(self, *, endpoint: str, p256dh: str, auth: str, payload: str) -> PushOutcome: ...


class WebPushSender:
    def __init__(self, *, private_key: str, subject: str) -> None:
        self._private_key = private_key
        self._subject = subject

    async def send(self, *, endpoint: str, p256dh: str, auth: str, payload: str) -> PushOutcome:
        # The library is blocking.
        return await asyncio.to_thread(self._send, endpoint, p256dh, auth, payload)

    def _send(self, endpoint: str, p256dh: str, auth: str, payload: str) -> PushOutcome:
        with requests.Session() as session:
            # Only the checked address is ever contacted, never one it redirects to.
            session.max_redirects = 0
            try:
                webpush(
                    subscription_info={
                        "endpoint": endpoint,
                        "keys": {"p256dh": p256dh, "auth": auth},
                    },
                    data=payload,
                    vapid_private_key=self._private_key,
                    # A new dict each time: the library writes into it.
                    vapid_claims={"sub": self._subject},
                    ttl=TTL_SECONDS,
                    timeout=TIMEOUT_SECONDS,
                    headers={"urgency": "high"},
                    requests_session=session,
                )
            except WebPushException as exc:
                code = exc.response.status_code if exc.response is not None else None
                if code in (404, 410):
                    return PushOutcome.GONE
                # The status only: the text can repeat the subscription's address.
                logger.warning("push_refused", status=code)
                return PushOutcome.FAILED
            except Exception as exc:  # noqa: BLE001
                logger.warning("push_failed", error=type(exc).__name__)
                return PushOutcome.FAILED
        return PushOutcome.SENT


def build_sender(settings: Settings) -> PushSender | None:
    """None while push is off (any VAPID setting missing)."""
    if not settings.push_enabled:
        return None
    assert settings.vapid_private_key is not None and settings.vapid_subject is not None
    return WebPushSender(
        private_key=settings.vapid_private_key.get_secret_value(),
        subject=settings.vapid_subject,
    )
