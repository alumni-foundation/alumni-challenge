import uuid
import uuid as uuid_module
from datetime import UTC, datetime, timedelta

import jwt
from sqlalchemy import ColumnElement, and_, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors.exceptions import ConflictError, UnauthorizedError, ValidationError
from app.core.rate_limit import hit
from app.infrastructure.redis import get_redis_client
from app.modules.domain_events import service as domain_events_service
from app.modules.identity.models import Session, User, UserStatus
from app.modules.identity.security import (
    create_access_token,
    decode_purpose_token,
    generate_refresh_token,
    hash_password_async,
    hash_refresh_token,
    verify_password_async,
)

settings = get_settings()


async def register_user(db: AsyncSession, *, email: str, password: str) -> User:
    existing = await db.scalar(select(User).where(User.email == email))
    if existing is not None:
        # Deliberately vague — do not reveal whether an email is already
        # registered. Prevents account enumeration.
        raise ConflictError("Unable to register with the provided details.")

    user = User(
        email=email,
        password_hash=await hash_password_async(password),
        age_confirmed_at=datetime.now(UTC),
    )
    db.add(user)
    await db.flush()
    return user


# Failed-login lockout: after this many wrong passwords for one email
# within the window, further attempts are rejected outright for the
# lockout period — even a correct password won't get through until it
# expires. This does mean an attacker (or a mistaken user) learns "this
# account is temporarily locked" rather than the usual generic error;
# that's an intentional, standard trade-off (OWASP's guidance) — it costs
# a little account-enumeration resistance to stop unlimited password
# guessing, which matters more.
_LOCKOUT_THRESHOLD = 5
_LOCKOUT_WINDOW_SECONDS = 15 * 60


def _fail_key(email: str) -> str:
    return f"login_fail:{email.lower()}"


def _lockout_key(email: str) -> str:
    return f"login_lockout:{email.lower()}"


_dummy_hash: str | None = None


async def _dummy_password_hash() -> str:
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = await hash_password_async("not-anyone's-password")
    return _dummy_hash


async def authenticate_user(db: AsyncSession, *, email: str, password: str) -> User:
    redis = get_redis_client()
    if await redis.exists(_lockout_key(email)):
        raise UnauthorizedError(
            "Too many failed attempts for this account. Try again in a few minutes."
        )

    user = await db.scalar(select(User).where(User.email == email))
    # Same generic message whether the email doesn't exist or the
    # password is wrong — do not let a client distinguish the two. Hashing takes tens of
    # milliseconds, so an unknown email gets the same work done, or the time taken would
    # give it away.
    stored_hash = user.password_hash if user is not None else await _dummy_password_hash()
    password_ok = await verify_password_async(password, stored_hash)
    if user is None or not password_ok:
        fail_key = _fail_key(email)
        count = await redis.incr(fail_key)
        if count == 1:
            await redis.expire(fail_key, _LOCKOUT_WINDOW_SECONDS)
        if count >= _LOCKOUT_THRESHOLD:
            await redis.set(_lockout_key(email), "1", ex=_LOCKOUT_WINDOW_SECONDS)
        raise UnauthorizedError("Invalid email or password.")

    # Only reached with the right password, so saying "suspended" tells nobody
    # anything they could not already do by owning the account.
    if user.status == UserStatus.SUSPENDED:
        raise UnauthorizedError(
            "This account has been suspended. Contact support if you think this is a mistake.",
            code="account_suspended",
        )
    if user.status != UserStatus.ACTIVE:
        raise UnauthorizedError("This account is not active.")

    await redis.delete(_fail_key(email))
    return user


async def issue_token_pair(
    db: AsyncSession,
    *,
    user: User,
    device_label: str | None = None,
    ip_address: str | None = None,
    family_id: uuid.UUID | None = None,
) -> tuple[str, str]:
    """Creates a new session (refresh token) and a fresh access token."""
    refresh_token = generate_refresh_token()
    session = Session(
        user_id=user.id,
        refresh_token_hash=hash_refresh_token(refresh_token),
        device_label=device_label,
        ip_address=ip_address,
        family_id=family_id,
    )
    db.add(session)
    await db.flush()

    access_token = create_access_token(user.id, session_id=session.id)
    return access_token, refresh_token


def _family_of(session: Session) -> uuid.UUID:
    return session.family_id or session.id


def _same_sign_in(session: Session) -> ColumnElement[bool]:
    """Matches every session that came from the same sign-in as this one, itself included."""
    family = _family_of(session)
    return and_(
        Session.user_id == session.user_id,
        or_(Session.id == family, Session.family_id == family),
    )


async def _sign_in_is_live(db: AsyncSession, *, session: Session) -> bool:
    oldest_allowed = datetime.now(UTC) - timedelta(days=settings.refresh_token_expire_days)
    live = exists().where(
        _same_sign_in(session),
        Session.revoked_at.is_(None),
        Session.created_at >= oldest_allowed,
    )
    return bool(await db.scalar(select(live)))


async def _end_sign_in(db: AsyncSession, *, session: Session) -> None:
    """
    Ends the sign-in this session belongs to. The token may have been rotated since the caller
    learned about this session, so ending only this row could leave the device signed in.
    """
    await db.execute(
        update(Session)
        .where(_same_sign_in(session), Session.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )


def _signed_out() -> UnauthorizedError:
    return UnauthorizedError(
        "You have been signed out. Please log in again.", code="session_revoked"
    )


async def refresh_token_pair(db: AsyncSession, *, refresh_token: str) -> tuple[str, str]:
    """
    Rotates the refresh token: the old one is revoked and a new one issued on every use.

    A token whose sign-in has ended (signed out, revoked, expired, account suspended or deleted)
    is refused with `session_revoked`, and nothing else changes. A token that was rotated away
    and is used again while its sign-in is still live is treated as possible theft.
    """
    token_hash = hash_refresh_token(refresh_token)
    session = await db.scalar(select(Session).where(Session.refresh_token_hash == token_hash))

    if session is None:
        raise UnauthorizedError("Invalid refresh token.")

    user = await db.get(User, session.user_id)
    if user is None or user.status != UserStatus.ACTIVE:
        raise _signed_out()

    if not session.is_active:
        if session.rotated_at is None or not await _sign_in_is_live(db, session=session):
            raise _signed_out()
        # NOTE: this does not take effect. Raising skips the caller's commit, so the
        # revocation is rolled back. Left as it was until reuse handling is decided,
        # because two tabs refreshing at nearly the same moment can arrive here too.
        await _revoke_all_sessions(db, user_id=session.user_id)
        raise UnauthorizedError("This session has been revoked.")

    expires_at = session.created_at + timedelta(days=settings.refresh_token_expire_days)
    if datetime.now(UTC) > expires_at:
        raise _signed_out()

    # Rotate: revoke the used token, issue a new session.
    now = datetime.now(UTC)
    session.revoked_at = now
    session.rotated_at = now
    session.last_used_at = now
    await db.flush()

    return await issue_token_pair(
        db,
        user=user,
        device_label=session.device_label,
        ip_address=session.ip_address,
        family_id=_family_of(session),
    )


async def session_is_live(db: AsyncSession, *, user_id: uuid.UUID, session_id: uuid.UUID) -> bool:
    """
    True while the session is this person's, not revoked and not past its lifetime, and the
    account is active. Always read from the database, never from objects already loaded.
    """
    row = (
        await db.execute(
            select(Session.revoked_at, Session.created_at, User.status)
            .join(User, User.id == Session.user_id)
            .where(Session.id == session_id, Session.user_id == user_id)
        )
    ).one_or_none()
    if row is None or row.revoked_at is not None or row.status != UserStatus.ACTIVE:
        return False
    lifetime = timedelta(days=settings.refresh_token_expire_days)
    return bool(datetime.now(UTC) <= row.created_at + lifetime)


async def sign_in_of(db: AsyncSession, *, session_id: uuid.UUID) -> uuid.UUID | None:
    """The id that stays the same for one sign-in however often its token is rotated."""
    session = await db.get(Session, session_id)
    return None if session is None else _family_of(session)


async def revoke_session(db: AsyncSession, *, user_id: uuid.UUID, session_id: uuid.UUID) -> None:
    session = await db.get(Session, session_id)
    if session is None or session.user_id != user_id:
        # Same 404-shaped response whether it doesn't exist or belongs
        # to someone else — never confirm existence of another user's data.
        from app.core.errors.exceptions import NotFoundError

        raise NotFoundError("Session not found.")
    await _end_sign_in(db, session=session)


async def revoke_session_by_token(
    db: AsyncSession, *, user_id: uuid.UUID, refresh_token: str
) -> None:
    """Used by logout. Only ever ends one of the caller's own sign-ins."""
    token_hash = hash_refresh_token(refresh_token)
    session = await db.scalar(
        select(Session).where(Session.refresh_token_hash == token_hash, Session.user_id == user_id)
    )
    if session is not None:
        await _end_sign_in(db, session=session)


async def _revoke_all_sessions(db: AsyncSession, *, user_id: uuid.UUID) -> None:
    sessions = (
        await db.scalars(
            select(Session).where(Session.user_id == user_id, Session.revoked_at.is_(None))
        )
    ).all()
    now = datetime.now(UTC)
    for s in sessions:
        s.revoked_at = now
    await db.flush()


async def list_active_sessions(db: AsyncSession, *, user_id: uuid.UUID) -> list[Session]:
    result = await db.scalars(
        select(Session)
        .where(Session.user_id == user_id, Session.revoked_at.is_(None))
        .order_by(Session.last_used_at.desc())
    )
    return list(result.all())


EMAIL_VERIFY_EXPIRE_MINUTES = 24 * 60
PASSWORD_RESET_EXPIRE_MINUTES = 30


async def request_email_verification(db: AsyncSession, *, user: User) -> None:
    """
    Queues the email; the worker sends it. Always succeeds from the caller's point of view even
    if already verified: treating that as an error would leak state to a caller who otherwise
    has no way to know.
    """
    if user.email_verified_at is not None:
        return
    await domain_events_service.publish(
        db, event_type="email.verification_requested", payload={"user_id": str(user.id)}
    )


async def confirm_email_verification(db: AsyncSession, *, token: str) -> User:
    try:
        payload = decode_purpose_token(token, purpose="email_verify")
    except jwt.ExpiredSignatureError as exc:
        raise UnauthorizedError("This verification link has expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise UnauthorizedError("This verification link is invalid.") from exc

    user = await db.get(User, uuid_module.UUID(payload["sub"]))
    if user is None:
        raise UnauthorizedError("This verification link is invalid.")
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(UTC)
        await db.flush()

        # Switches on email-domain auto-verify for any profile already
        # declaring this school — see alumni/service.py.
        from app.modules.alumni.service import verify_email_domain_for_user

        await verify_email_domain_for_user(db, user=user)
    return user


async def request_password_reset(db: AsyncSession, *, email: str) -> None:
    """
    Always returns normally, whether or not the email is registered: the response must never
    reveal that. If it IS registered, a reset email is queued; if not, nothing happens and the
    caller cannot tell. The link is made when the email is sent, not now.
    """
    user = await db.scalar(select(User).where(User.email == email))
    if user is None or user.status != UserStatus.ACTIVE:
        return
    await domain_events_service.publish(
        db, event_type="email.password_reset_requested", payload={"user_id": str(user.id)}
    )


async def reset_password(db: AsyncSession, *, token: str, new_password: str) -> None:
    try:
        payload = decode_purpose_token(token, purpose="password_reset")
    except jwt.ExpiredSignatureError as exc:
        raise UnauthorizedError("This reset link has expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise UnauthorizedError("This reset link is invalid.") from exc

    user = await db.get(User, uuid_module.UUID(payload["sub"]))
    # The stamp check is what makes the link single-use: resetting the
    # password rotates the stamp below, so a second attempt with the
    # same (or any other outstanding) token no longer matches.
    if user is None or payload.get("stamp") != str(user.security_stamp):
        raise UnauthorizedError("This reset link is invalid or has already been used.")

    user.password_hash = await hash_password_async(new_password)
    user.security_stamp = uuid_module.uuid4()
    await db.flush()
    # A stolen or guessed-then-reset password shouldn't leave old
    # sessions valid — force every device to sign in again.
    await _revoke_all_sessions(db, user_id=user.id)

    from app.modules.audit.service import record as record_audit

    await record_audit(
        db,
        actor_user_id=user.id,
        action="user.password_reset",
        target_type="user",
        target_id=user.id,
    )


# Wrong guesses at the current password are the thing to limit here: someone holding a stolen
# access token must not be able to guess their way to the password.
PASSWORD_CHANGE_LIMIT = 10
PASSWORD_CHANGE_WINDOW_SECONDS = 900


async def change_password(
    db: AsyncSession,
    *,
    user: User,
    current_password: str,
    new_password: str,
    keep_refresh_token: str | None,
) -> int:
    """
    Changes the password of a signed-in user and signs every other device out. Returns how many
    sessions were revoked.

    The caller says which session to keep by sending that session's refresh token. Without it,
    every session is revoked and the person signs in again. A refresh token that does not
    belong to this user keeps nothing: sessions are matched by their owner AND the token.
    The security stamp changes too, so any password-reset link already in an inbox stops working.
    """
    await hit(
        f"ratelimit:password_change:{user.id}",
        limit=PASSWORD_CHANGE_LIMIT,
        window_seconds=PASSWORD_CHANGE_WINDOW_SECONDS,
    )
    if not await verify_password_async(current_password, user.password_hash):
        raise ValidationError(
            "Your current password is not correct.", code="invalid_current_password"
        )
    if await verify_password_async(new_password, user.password_hash):
        raise ValidationError(
            "Choose a password you have not been using.", code="password_unchanged"
        )

    user.password_hash = await hash_password_async(new_password)
    user.security_stamp = uuid_module.uuid4()

    keep_hash = hash_refresh_token(keep_refresh_token) if keep_refresh_token else None
    sessions = (
        await db.scalars(
            select(Session).where(Session.user_id == user.id, Session.revoked_at.is_(None))
        )
    ).all()
    now = datetime.now(UTC)
    revoked = 0
    for session in sessions:
        if keep_hash is not None and session.refresh_token_hash == keep_hash:
            continue
        session.revoked_at = now
        revoked += 1
    await db.flush()

    from app.modules.audit.service import record as record_audit

    await record_audit(
        db,
        actor_user_id=user.id,
        action="user.password_change",
        target_type="user",
        target_id=user.id,
        context={"sessions_revoked": revoked},
    )
    await domain_events_service.publish(
        db, event_type="email.password_changed", payload={"user_id": str(user.id)}
    )
    return revoked
