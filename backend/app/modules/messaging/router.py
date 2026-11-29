import uuid

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.http.idempotency import forget_replies, remember_success_only, tag_reply
from app.infrastructure.database.session import get_db_session
from app.modules.identity.dependencies import get_current_user
from app.modules.identity.models import User
from app.modules.messaging import events, schemas, service
from app.modules.messaging import live as _live  # noqa: F401 — subscribes to events

router = APIRouter(tags=["messaging"])


def _reply_tag(message_id: uuid.UUID) -> str:
    return f"message:{message_id}"


@router.get("/conversations", response_model=list[schemas.Conversation])
async def my_conversations(
    response: Response,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> list[schemas.Conversation]:
    """Newest activity first. `X-Total-Count` holds the number of conversations."""
    items, total = await service.list_conversations(db, user.id, limit=limit, offset=offset)
    response.headers["X-Total-Count"] = str(total)
    return items


@router.post(
    "/conversations",
    response_model=schemas.Conversation,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"model": schemas.Conversation, "description": "It already existed."}},
)
async def open_conversation(
    body: schemas.ConversationCreate,
    response: Response,
    db: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> schemas.Conversation:
    """
    The conversation with a connected person: 201 if this call created it, 200 if it was
    already there. 403 `not_connected` or `blocked_by_you` otherwise.
    """
    view, created = await service.start_conversation(db, user.id, body.user_id)
    await db.commit()
    if not created:
        response.status_code = status.HTTP_200_OK
    return view


@router.get("/conversations/{conversation_id}", response_model=schemas.Conversation)
async def one_conversation(
    conversation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> schemas.Conversation:
    """One conversation, shaped like a row of the list. 404 unless you are in it."""
    return await service.get_conversation(db, user.id, conversation_id)


@router.get("/conversations/{conversation_id}/messages", response_model=list[schemas.Message])
async def conversation_messages(
    conversation_id: uuid.UUID,
    limit: int = Query(default=30, ge=1, le=100),
    before: str | None = Query(default=None, max_length=64),
    db: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> list[schemas.Message]:
    """
    Newest first. For the next page pass the id of the oldest message you have as `before`
    (a time also works). Fewer than `limit` results means there is nothing older.
    """
    return await service.list_messages(db, user.id, conversation_id, limit=limit, before=before)


@router.post(
    "/conversations/{conversation_id}/messages",
    response_model=schemas.Message,
    status_code=status.HTTP_201_CREATED,
)
async def send_message(
    conversation_id: uuid.UUID,
    body: schemas.MessageSend,
    request: Request,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=255),
    db: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> schemas.Message:
    """
    Send a fresh `Idempotency-Key` per message and the same one when retrying after a timeout:
    you get the original message back, never a second copy. A refused send is not remembered,
    so the same key can be tried again.
    """
    remember_success_only(request)
    message, event = await service.send_message(
        db, user.id, conversation_id, body=body.body, idempotency_key=idempotency_key
    )
    result = service.message_response(message)
    await db.commit()
    # The saved reply holds the text, so deleting the message has to be able to remove it.
    tag_reply(request, _reply_tag(message.id))
    if event is not None:
        await events.emit(db, event)
    return result


@router.post("/conversations/{conversation_id}/read", status_code=status.HTTP_204_NO_CONTENT)
async def mark_conversation_read(
    conversation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Response:
    """Marks everything in the conversation up to now as read."""
    event = await service.mark_read(db, user.id, conversation_id)
    await db.commit()
    if event is not None:
        await events.emit(db, event)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/messages/unread-count", response_model=schemas.UnreadCount)
async def unread_message_count(
    db: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> schemas.UnreadCount:
    return await service.unread_count(db, user.id)


@router.delete("/messages/{message_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_message(
    message_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Response:
    """Your own messages only. It then has `deleted: true` and no text for both people."""
    event = await service.delete_message(db, user.id, message_id)
    await db.commit()
    # Also when it was deleted already, so that repeating the call finishes a clean-up that
    # failed the first time.
    await forget_replies(_reply_tag(message_id))
    if event is not None:
        await events.emit(db, event)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
