import uuid
from dataclasses import dataclass

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors.exceptions import UnauthorizedError
from app.infrastructure.database.session import (
    SessionFactory,
    get_db_session,
    get_session_factory,
)
from app.modules.identity.models import User, UserStatus
from app.modules.identity.security import access_token_session_id, decode_access_token
from app.modules.identity.service import session_is_live, sign_in_of

_bearer_scheme = HTTPBearer(auto_error=False)


async def _resolve_user(credentials: HTTPAuthorizationCredentials, db: AsyncSession) -> User:
    try:
        user_id = decode_access_token(credentials.credentials)
    except jwt.ExpiredSignatureError as exc:
        raise UnauthorizedError("Access token has expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise UnauthorizedError("Invalid access token.") from exc

    user = await db.get(User, user_id)
    if user is None or user.status != UserStatus.ACTIVE:
        raise UnauthorizedError("Invalid or inactive account.")

    return user


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: AsyncSession = Depends(get_db_session),
) -> User:
    """
    The single place every protected endpoint gets the authenticated
    user from. Raises UnauthorizedError on any failure — no token,
    expired token, malformed token, or a token for a user that no
    longer exists/is inactive.
    """
    if credentials is None:
        raise UnauthorizedError("Authentication required.")
    return await _resolve_user(credentials, db)


async def get_current_sign_in(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> uuid.UUID:
    """
    For something that should end with the sign-in that made it (a push subscription): the live
    sign-in behind this token.
    """
    assert credentials is not None  # get_current_user has already refused a request without one
    session_id = access_token_session_id(credentials.credentials)
    if session_id is None:
        raise UnauthorizedError("Please refresh your sign-in.")
    if not await session_is_live(db, user_id=user.id, session_id=session_id):
        raise UnauthorizedError("This session has ended.", code="session_revoked")
    sign_in = await sign_in_of(db, session_id=session_id)
    assert sign_in is not None
    return sign_in


@dataclass(frozen=True)
class StreamCaller:
    user_id: uuid.UUID
    session_id: uuid.UUID


async def get_stream_caller(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    sessions: SessionFactory = Depends(get_session_factory),
) -> StreamCaller:
    """
    For a response that stays open: the same checks as get_current_user, made on a database
    session that is closed before the response starts. It also requires the token's session to be
    live, since that is what is re-checked while the connection lasts.
    """
    if credentials is None:
        raise UnauthorizedError("Authentication required.")
    async with sessions() as db:
        user = await _resolve_user(credentials, db)
        session_id = access_token_session_id(credentials.credentials)
        if session_id is None:
            # Issued before tokens named their session: signing in or refreshing fixes it.
            raise UnauthorizedError("Please refresh your sign-in.")
        if not await session_is_live(db, user_id=user.id, session_id=session_id):
            raise UnauthorizedError("This session has ended.", code="session_revoked")
        return StreamCaller(user.id, session_id)


async def get_current_user_optional(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: AsyncSession = Depends(get_db_session),
) -> User | None:
    """
    Same resolution as get_current_user, but returns None instead of
    raising when there's no token or it's invalid — for endpoints
    (like viewing a profile) where anonymous access is legitimate and
    the handler itself decides what an anonymous viewer can see.
    A malformed/expired token here is treated as "anonymous", not an
    error — the caller asked to view public content, a bad token
    shouldn't block that.
    """
    if credentials is None:
        return None
    try:
        return await _resolve_user(credentials, db)
    except UnauthorizedError:
        return None
