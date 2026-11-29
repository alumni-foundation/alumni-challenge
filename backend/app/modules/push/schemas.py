import base64
import binascii
import re
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator

from app.modules.push.models import ENDPOINT_MAX

# The server posts to whatever address a subscription names, so only the browser makers' push
# services are accepted. Anything else would let a member point our requests at any host.
PUSH_HOSTS = frozenset({"fcm.googleapis.com"})  # Chrome, and most Android browsers
PUSH_HOST_SUFFIXES = (
    ".push.services.mozilla.com",  # Firefox
    ".push.apple.com",  # Safari
    ".notify.windows.com",  # Edge
)
_NETLOC = re.compile(r"[a-z0-9.-]+(:443)?")


def is_push_endpoint(url: str) -> bool:
    # A backslash or a space is read differently by different URL parsers.
    if "\\" in url or any(c.isspace() or not c.isprintable() for c in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme != "https" or not _NETLOC.fullmatch(parts.netloc):
        return False
    host = parts.netloc.removesuffix(":443")
    return host in PUSH_HOSTS or host.endswith(PUSH_HOST_SUFFIXES)


def _decoded_length(value: str) -> int:
    try:
        return len(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
    except (binascii.Error, ValueError):
        return -1


class SubscriptionKeys(BaseModel):
    p256dh: str = Field(max_length=128)
    auth: str = Field(max_length=64)

    @field_validator("p256dh")
    @classmethod
    def _a_public_key(cls, value: str) -> str:
        if _decoded_length(value) != 65:
            raise ValueError("Not a push subscription key.")
        return value

    @field_validator("auth")
    @classmethod
    def _a_shared_secret(cls, value: str) -> str:
        if _decoded_length(value) != 16:
            raise ValueError("Not a push subscription key.")
        return value


class SubscriptionCreate(BaseModel):
    """What `PushSubscription.toJSON()` gives in the browser."""

    endpoint: str = Field(max_length=ENDPOINT_MAX)
    keys: SubscriptionKeys

    @field_validator("endpoint")
    @classmethod
    def _a_known_push_service(cls, value: str) -> str:
        if not is_push_endpoint(value):
            raise ValueError("Not a supported push service address.")
        return value


class SubscriptionRemove(BaseModel):
    endpoint: str = Field(max_length=ENDPOINT_MAX)


class PushConfig(BaseModel):
    enabled: bool
    # The VAPID public key the browser subscribes with. None while push is off.
    public_key: str | None
