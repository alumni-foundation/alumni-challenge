"""
One Redis pub/sub channel per user. Whatever is published there reaches every event stream that
person has open, on whichever API worker holds it. Nothing is stored: with no stream open, the
event is simply gone, and the client reads the current state from the API when it connects.
"""

import asyncio
import json
import uuid
from typing import Any

from app.infrastructure.redis import get_redis_client

# A publish runs inside the request that caused it, so a stalled Redis must not hold it up.
PUBLISH_TIMEOUT_SECONDS = 1.0


def user_channel(user_id: uuid.UUID) -> str:
    return f"events:user:{user_id}"


async def publish(user_id: uuid.UUID, event: str, data: dict[str, Any]) -> None:
    """Raises if Redis cannot be reached in time. The caller decides what that means."""
    async with asyncio.timeout(PUBLISH_TIMEOUT_SECONDS):
        await get_redis_client().publish(
            user_channel(user_id), json.dumps({"event": event, "data": data})
        )
