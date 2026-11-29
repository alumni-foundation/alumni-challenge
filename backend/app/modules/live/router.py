from fastapi import APIRouter, Depends
from starlette.responses import Response

from app.infrastructure.database.session import SessionFactory, get_session_factory
from app.modules.identity.dependencies import StreamCaller, get_stream_caller
from app.modules.identity.service import session_is_live
from app.modules.live import stream

# Under /events because that is the path clients use; nothing to do with the events module.
router = APIRouter(prefix="/events", tags=["live"])


@router.get(
    "/stream",
    response_class=Response,
    responses={200: {"content": {"text/event-stream": {}}, "description": "The event stream."}},
)
async def event_stream(
    caller: StreamCaller = Depends(get_stream_caller),
    sessions: SessionFactory = Depends(get_session_factory),
) -> Response:
    """
    Server-Sent Events for the signed-in person: see "Live events" in
    web/MESSAGING_API_WISHLIST.md. Starts with `retry: 5000` and a `ready` event, pings every
    15 seconds, and replays nothing. The session and account are re-checked every minute.
    429 `too_many_streams` past 5 open streams per person.
    """

    async def _still_allowed() -> bool:
        async with sessions() as db:
            return await session_is_live(db, user_id=caller.user_id, session_id=caller.session_id)

    subscription = await stream.open_subscription(caller.user_id)
    return stream.EventStreamResponse(subscription, stream.frames(subscription, _still_allowed))
