"""
A Server-Sent Events stream for one signed-in person.

Opening a stream takes one of the person's slots and subscribes to their channel BEFORE the
response starts, so a refusal can still be a normal error, and nothing published after the client
sees `ready` is missed. While it runs it holds a Redis connection and no database connection.

There is no replay and no Last-Event-ID: after any reconnect the client reads the current state
from the API.

Slots: a sorted set per person, one member per open stream, scored by when it was last heard
from. Each heartbeat renews the score; a stream whose worker died stops renewing and is dropped
by the next open, and the whole key expires. A single counter could not tell which of its counts
were still alive.
"""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable

import anyio
import structlog
from redis.asyncio.client import PubSub
from redis.exceptions import RedisError
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from app.core.errors.exceptions import RateLimitedError, ServiceBusyError
from app.infrastructure.redis import get_redis_client
from app.modules.live.channels import user_channel

logger = structlog.get_logger("event_stream")

MAX_STREAMS_PER_USER = 5
HEARTBEAT_SECONDS = 15.0
RECHECK_SECONDS = 60.0
RETRY_MILLISECONDS = 5000
# Three missed heartbeats and the slot is free again.
SLOT_TTL_SECONDS = 45
SUBSCRIBE_TIMEOUT_SECONDS = 2.0

# Says whether the person may still receive events.
StillAllowed = Callable[[], Awaitable[bool]]


def slots_key(user_id: uuid.UUID) -> str:
    return f"events:streams:{user_id}"


class Subscription:
    """One open stream's hold on Redis: its slot and its channel. Always `close()` it."""

    def __init__(self, user_id: uuid.UUID, stream_id: str, pubsub: PubSub) -> None:
        self.user_id = user_id
        self.stream_id = stream_id
        self.pubsub = pubsub
        self.opened_at = time.monotonic()
        # Why the stream ended; stays as it is when the client simply went away.
        self.end_reason = "client_gone"
        self._closed = False

    async def renew(self) -> None:
        key = slots_key(self.user_id)
        async with get_redis_client().pipeline(transaction=True) as pipe:
            pipe.zadd(key, {self.stream_id: time.time()})
            pipe.expire(key, SLOT_TTL_SECONDS)
            await pipe.execute()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self.pubsub.aclose()  # type: ignore[no-untyped-call]
            await get_redis_client().zrem(slots_key(self.user_id), self.stream_id)
        except RedisError as exc:
            # The slot expires by itself.
            logger.warning("event_stream_cleanup_failed", error=type(exc).__name__)
        logger.info(
            "event_stream_closed",
            user_id=str(self.user_id),
            stream_id=self.stream_id,
            reason=self.end_reason,
            seconds=round(time.monotonic() - self.opened_at, 1),
        )


async def open_subscription(user_id: uuid.UUID) -> Subscription:
    """429 `too_many_streams` past the cap; 503 if Redis does not answer."""
    redis = get_redis_client()
    key = slots_key(user_id)
    stream_id = uuid.uuid4().hex
    now = time.time()
    unavailable = ServiceBusyError("Live updates are not available right now.")
    try:
        # Add first, then count, in one transaction: of several opening at once, no more than
        # the cap can see a count within it.
        async with redis.pipeline(transaction=True) as pipe:
            pipe.zremrangebyscore(key, "-inf", now - SLOT_TTL_SECONDS)
            pipe.zadd(key, {stream_id: now})
            pipe.zcard(key)
            pipe.expire(key, SLOT_TTL_SECONDS)
            open_now = (await pipe.execute())[2]
        if open_now > MAX_STREAMS_PER_USER:
            await redis.zrem(key, stream_id)
            raise RateLimitedError(
                "You have live updates open in too many tabs or devices. Close one and try again.",
                code="too_many_streams",
            )
        subscription = Subscription(user_id, stream_id, redis.pubsub())
        try:
            async with asyncio.timeout(SUBSCRIBE_TIMEOUT_SECONDS):
                await subscription.pubsub.subscribe(user_channel(user_id))
                # Wait for Redis to confirm: only then is nothing missed.
                while True:
                    reply = await subscription.pubsub.get_message(timeout=SUBSCRIBE_TIMEOUT_SECONDS)
                    if reply is not None and reply["type"] == "subscribe":
                        break
        except BaseException:
            subscription.end_reason = "open_failed"
            await subscription.close()
            raise
    except (RedisError, TimeoutError) as exc:
        logger.warning("event_stream_open_failed", error=type(exc).__name__)
        raise unavailable from exc
    logger.info("event_stream_opened", user_id=str(user_id), stream_id=stream_id)
    return subscription


def _frame(raw: str) -> str:
    message = json.loads(raw)
    # json.dumps never puts a raw new line in its output, so the data is always one line.
    return f"event: {message['event']}\ndata: {json.dumps(message['data'])}\n\n"


async def frames(
    subscription: Subscription,
    still_allowed: StillAllowed,
    *,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
    recheck_seconds: float = RECHECK_SECONDS,
) -> AsyncGenerator[str, None]:
    """
    The text of the stream. Ends when the person may no longer receive events, or when Redis or
    the check fails: the browser reconnects and is checked again from the start.
    """
    yield f"retry: {RETRY_MILLISECONDS}\n\n"
    yield "event: ready\ndata: {}\n\n"
    clock = time.monotonic
    next_ping = clock() + heartbeat_seconds
    next_check = clock() + recheck_seconds
    try:
        while True:
            if clock() >= next_check:
                if not await still_allowed():
                    subscription.end_reason = "access_ended"
                    return
                next_check = clock() + recheck_seconds
            if clock() >= next_ping:
                await subscription.renew()
                yield ": ping\n\n"
                next_ping = clock() + heartbeat_seconds
            wait = max(min(next_ping, next_check) - clock(), 0.0)
            message = await subscription.pubsub.get_message(
                ignore_subscribe_messages=True, timeout=wait
            )
            if message is None:
                continue
            # A check may have come due while waiting: nothing is passed on until it is made.
            if clock() >= next_check:
                if not await still_allowed():
                    subscription.end_reason = "access_ended"
                    return
                next_check = clock() + recheck_seconds
            yield _frame(message["data"])
    except Exception as exc:  # noqa: BLE001 — the response has started: ending it is the answer
        subscription.end_reason = "error"
        logger.error("event_stream_failed", error=type(exc).__name__)


class EventStreamResponse(StreamingResponse):
    """
    Streams `frames` until they end or the client disconnects, whichever comes first, and then
    always closes the subscription. It watches for the disconnect itself rather than waiting for
    a write to fail: behind the app's middleware a write to a gone client is silently dropped.
    """

    def __init__(self, subscription: Subscription, body: AsyncGenerator[str, None]) -> None:
        super().__init__(
            body,
            media_type="text/event-stream",
            headers={
                # no-transform: a proxy that compresses would hold events back to fill a block.
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )
        self.subscription = subscription
        self.frames = body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            async with anyio.create_task_group() as tasks:

                async def _stream() -> None:
                    await self.stream_response(send)
                    tasks.cancel_scope.cancel()

                tasks.start_soon(_stream)
                await self.listen_for_disconnect(receive)
                tasks.cancel_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                await self.frames.aclose()
                await self.subscription.close()
