"""
Turns "a message was sent" into a queued job. The request only writes to the queue; the worker
does the sending, so a slow or broken push service never holds up or fails a message.
"""

import asyncio
import uuid

from arq.connections import ArqRedis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.infrastructure.redis import get_redis_client
from app.modules.messaging import events
from app.modules.messaging.events import EventType, MessagingEvent

JOB_NAME = "send_message_push"
ENQUEUE_TIMEOUT_SECONDS = 2.0


async def _enqueue(message_id: uuid.UUID) -> None:
    queue = ArqRedis(pool_or_conn=get_redis_client().connection_pool)
    # The job id makes a second announcement of the same message a no-op.
    await queue.enqueue_job(JOB_NAME, str(message_id), _job_id=f"push:{message_id}")


async def queue_push(db: AsyncSession, event: MessagingEvent) -> None:
    if event.type != EventType.MESSAGE_CREATED or not get_settings().push_enabled:
        return
    # A failure is logged by events.emit and goes no further.
    await asyncio.wait_for(_enqueue(event.message_id), ENQUEUE_TIMEOUT_SECONDS)


events.subscribe(queue_push)
