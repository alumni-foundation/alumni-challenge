import uuid

from fastapi import APIRouter, Depends, Header, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors.exceptions import ConflictError
from app.infrastructure.database.session import get_db_session
from app.modules.identity.dependencies import get_current_sign_in, get_current_user
from app.modules.identity.models import User
from app.modules.push import notify as _notify  # noqa: F401 (subscribes to messaging events)
from app.modules.push import schemas, service

router = APIRouter(prefix="/push", tags=["push"])


@router.get("/config", response_model=schemas.PushConfig)
async def push_config(user: User = Depends(get_current_user)) -> schemas.PushConfig:
    settings = get_settings()
    return schemas.PushConfig(
        enabled=settings.push_enabled,
        public_key=settings.vapid_public_key if settings.push_enabled else None,
    )


@router.post("/subscriptions", status_code=status.HTTP_204_NO_CONTENT)
async def add_subscription(
    body: schemas.SubscriptionCreate,
    user_agent: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
    sign_in_id: uuid.UUID = Depends(get_current_sign_in),
) -> Response:
    """Send it again after each sign-in: a repeat refreshes the same row."""
    if not get_settings().push_enabled:
        raise ConflictError("Notifications are not available yet.", code="push_unavailable")
    await service.subscribe(
        db, user_id=user.id, sign_in_id=sign_in_id, data=body, user_agent=user_agent
    )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/subscriptions/remove", status_code=status.HTTP_204_NO_CONTENT)
async def remove_subscription(
    body: schemas.SubscriptionRemove,
    db: AsyncSession = Depends(get_db_session),
    user: User = Depends(get_current_user),
) -> Response:
    """A POST, because the address belongs in the body and not in a URL that gets logged."""
    await service.unsubscribe(db, user_id=user.id, endpoint=body.endpoint)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
