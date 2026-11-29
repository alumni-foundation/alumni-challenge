"""
What a refused refresh token does, and to whom.

An ended session (signed out, revoked, expired, or on a suspended or deleted account) is refused
with `session_revoked`, and nothing else is touched. Only a token that was rotated away, reused
while its sign-in is still live, is treated as possible theft.

These tests give each request its own database session, closed afterwards, as the running app
does. The shared `client` fixture keeps one session for all requests, so a write that a failing
request flushed but never committed would still be visible to the next one.
"""

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.infrastructure.database.session import get_db_session
from app.main import app
from app.modules.identity import service
from app.modules.identity.models import Session, User, UserStatus

API = "/api/v1/auth"
PASSWORD = "correct-horse-battery"

Tokens = dict[str, Any]


@pytest.fixture
async def real_client(client: AsyncClient, db_session: AsyncSession) -> AsyncClient:
    # Still inside the test's outer transaction, which is rolled back at the end.
    factory = async_sessionmaker(
        bind=await db_session.connection(),
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )

    async def _session_per_request() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = _session_per_request
    return client  # the `client` fixture clears the override


@pytest.fixture
def revoke_all_calls(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """Every attempt to end all of someone's sessions, whether or not it was committed."""
    calls: list[uuid.UUID] = []
    real = service._revoke_all_sessions

    async def spy(db: AsyncSession, *, user_id: uuid.UUID) -> None:
        calls.append(user_id)
        await real(db, user_id=user_id)

    monkeypatch.setattr(service, "_revoke_all_sessions", spy)
    return calls


async def _devices(client: AsyncClient, count: int = 2) -> tuple[str, list[Tokens]]:
    email = f"out-{uuid.uuid4().hex[:10]}@example.com"
    r = await client.post(
        f"{API}/register",
        json={"email": email, "password": PASSWORD, "confirm_18_or_older": True},
    )
    assert r.status_code == 201, r.text
    devices = []
    for number in range(count):
        r = await client.post(
            f"{API}/login",
            json={"email": email, "password": PASSWORD},
            headers={"User-Agent": f"device-{number}"},
        )
        assert r.status_code == 200, r.text
        devices.append(r.json())
    return email, devices


def _bearer(tokens: Tokens) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def _refresh(client: AsyncClient, tokens: Tokens) -> Any:
    return await client.post(f"{API}/refresh", json={"refresh_token": tokens["refresh_token"]})


async def _rotate(client: AsyncClient, tokens: Tokens) -> Tokens:
    r = await _refresh(client, tokens)
    assert r.status_code == 200, r.text
    body: Tokens = r.json()
    return body


async def _assert_signed_out(client: AsyncClient, tokens: Tokens) -> None:
    r = await _refresh(client, tokens)
    assert r.status_code == 401, r.text
    assert r.json()["error"]["code"] == "session_revoked"


async def _session_id(client: AsyncClient, tokens: Tokens, device: str) -> str:
    r = await client.get(f"{API}/sessions", headers=_bearer(tokens))
    assert r.status_code == 200, r.text
    return str(next(s["id"] for s in r.json() if s["device_label"] == device))


async def _logout(client: AsyncClient, tokens: Tokens) -> None:
    r = await client.post(
        f"{API}/logout",
        json={"refresh_token": tokens["refresh_token"]},
        headers=_bearer(tokens),
    )
    assert r.status_code == 204, r.text


# ------------------------------------------------------------- an ended session


@pytest.mark.parametrize("ended_by", ["signing out", "being revoked from another device"])
async def test_an_ended_device_that_refreshes_is_refused_and_nobody_else_is_touched(
    real_client: AsyncClient, revoke_all_calls: list[uuid.UUID], ended_by: str
) -> None:
    _, (a, b) = await _devices(real_client)
    if ended_by == "signing out":
        await _logout(real_client, b)
    else:
        sid = await _session_id(real_client, a, "device-1")
        r = await real_client.delete(f"{API}/sessions/{sid}", headers=_bearer(a))
        assert r.status_code == 204

    await _assert_signed_out(real_client, b)
    await _assert_signed_out(real_client, b)  # asking again changes nothing

    assert revoke_all_calls == []
    await _rotate(real_client, a)


async def test_a_token_rotated_before_the_device_was_ended_is_not_treated_as_theft(
    real_client: AsyncClient, revoke_all_calls: list[uuid.UUID]
) -> None:
    _, (a, b) = await _devices(real_client)
    b_now = await _rotate(real_client, b)
    await _logout(real_client, b_now)

    await _assert_signed_out(real_client, b)
    await _assert_signed_out(real_client, b_now)

    assert revoke_all_calls == []
    await _rotate(real_client, a)


async def test_an_expired_session_is_refused_and_nobody_else_is_touched(
    real_client: AsyncClient, db_session: AsyncSession, revoke_all_calls: list[uuid.UUID]
) -> None:
    _, (a, b) = await _devices(real_client)
    lifetime = timedelta(days=get_settings().refresh_token_expire_days, minutes=1)
    await db_session.execute(
        update(Session)
        .where(Session.device_label == "device-1")
        .values(created_at=Session.created_at - lifetime)
    )
    await db_session.commit()

    await _assert_signed_out(real_client, b)

    assert revoke_all_calls == []
    await _rotate(real_client, a)


@pytest.mark.parametrize("status", [UserStatus.SUSPENDED, UserStatus.DELETED])
@pytest.mark.parametrize("rotated_first", [False, True])
async def test_a_suspended_or_deleted_account_is_refused_without_further_changes(
    real_client: AsyncClient,
    db_session: AsyncSession,
    revoke_all_calls: list[uuid.UUID],
    status: UserStatus,
    rotated_first: bool,
) -> None:
    email, (a, b) = await _devices(real_client)
    if rotated_first:
        await _rotate(real_client, b)
    # Only the status changes, so this proves the account check itself.
    await db_session.execute(update(User).where(User.email == email).values(status=status))
    await db_session.commit()

    await _assert_signed_out(real_client, b)
    await _assert_signed_out(real_client, a)

    assert revoke_all_calls == []


async def test_an_unknown_token_is_simply_invalid(
    real_client: AsyncClient, revoke_all_calls: list[uuid.UUID]
) -> None:
    r = await _refresh(real_client, {"refresh_token": "never-issued"})

    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthorized"
    assert revoke_all_calls == []


# ------------------------------------------------------------- a rotated token


async def test_reusing_a_rotated_token_while_the_sign_in_is_live_still_counts_as_theft(
    real_client: AsyncClient, revoke_all_calls: list[uuid.UUID]
) -> None:
    _, (a, b) = await _devices(real_client)
    b_second = await _rotate(real_client, b)
    b_third = await _rotate(real_client, b_second)

    r = await _refresh(real_client, b)  # two rotations old

    assert r.status_code == 401
    assert r.json()["error"] == {
        "code": "unauthorized",
        "message": "This session has been revoked.",
    }
    assert len(revoke_all_calls) == 1
    # Current behaviour, kept on purpose: the request fails before committing, so the
    # revocation is rolled back and both devices stay signed in. See the pull request.
    await _rotate(real_client, b_third)
    await _rotate(real_client, a)


# ------------------------------------------------------------- ending sessions


async def test_ending_a_session_by_an_id_that_has_since_rotated_still_ends_it(
    real_client: AsyncClient,
) -> None:
    _, (a, b) = await _devices(real_client)
    listed = await _session_id(real_client, a, "device-1")
    b_now = await _rotate(real_client, b)  # B refreshes while A is looking at the list

    r = await real_client.delete(f"{API}/sessions/{listed}", headers=_bearer(a))

    assert r.status_code == 204
    await _assert_signed_out(real_client, b_now)
    await _rotate(real_client, a)


async def test_logging_out_with_a_token_that_has_since_rotated_still_ends_the_sign_in(
    real_client: AsyncClient,
) -> None:
    _, (a, b) = await _devices(real_client)
    b_now = await _rotate(real_client, b)

    await _logout(real_client, b)

    await _assert_signed_out(real_client, b_now)
    await _rotate(real_client, a)


async def test_signing_out_the_other_devices_ends_each_of_them_at_once(
    real_client: AsyncClient, revoke_all_calls: list[uuid.UUID]
) -> None:
    _, (a, b, c) = await _devices(real_client, 3)
    c = await _rotate(real_client, c)
    for device in ("device-1", "device-2"):
        sid = await _session_id(real_client, a, device)
        r = await real_client.delete(f"{API}/sessions/{sid}", headers=_bearer(a))
        assert r.status_code == 204

    listed = await real_client.get(f"{API}/sessions", headers=_bearer(a))
    assert [s["device_label"] for s in listed.json()] == ["device-0"]
    await _assert_signed_out(real_client, b)
    await _assert_signed_out(real_client, c)
    assert revoke_all_calls == []
    await _rotate(real_client, a)


async def test_changing_the_password_ends_the_other_devices_and_keeps_this_one(
    real_client: AsyncClient, revoke_all_calls: list[uuid.UUID]
) -> None:
    _, (a, b, c) = await _devices(real_client, 3)
    a = await _rotate(real_client, a)
    c = await _rotate(real_client, c)

    r = await real_client.post(
        f"{API}/me/password",
        json={
            "current_password": PASSWORD,
            "new_password": "a-much-better-password-9",
            "refresh_token": a["refresh_token"],
        },
        headers=_bearer(a),
    )

    assert r.status_code == 200, r.text
    assert r.json()["sessions_revoked"] == 2
    await _assert_signed_out(real_client, b)
    await _assert_signed_out(real_client, c)
    assert revoke_all_calls == []
    await _rotate(real_client, a)


# ------------------------------------------------------------- two tabs at once


async def test_two_simultaneous_refreshes_of_one_token_both_succeed() -> None:
    """
    Records current behaviour, which is not the intended one: nothing locks the session row, so
    two refreshes that read it before either writes both get a new pair, and one sign-in becomes
    two. It does not trip theft detection. Change this test along with the grace-window decision.

    Needs two real connections, so it commits its own rows and deletes them afterwards.
    """
    engine = create_async_engine(str(get_settings().database_url), poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user = User(email=f"race-{uuid.uuid4().hex[:10]}@example.com", password_hash="x")
    try:
        async with factory() as db:
            db.add(user)
            await db.flush()
            _, token = await service.issue_token_pair(db, user=user)
            await db.commit()

        both_have_read = asyncio.Barrier(2)

        async def tab() -> str:
            async with factory() as db:
                real_get = db.get

                async def get_then_wait(*args: Any, **kwargs: Any) -> Any:
                    found = await real_get(*args, **kwargs)
                    await both_have_read.wait()  # the session row has been read by now
                    return found

                db.get = get_then_wait  # type: ignore[method-assign]
                _, new_token = await service.refresh_token_pair(db, refresh_token=token)
                await db.commit()
                return new_token

        first, second = await asyncio.wait_for(asyncio.gather(tab(), tab()), timeout=10)

        assert first != second
        async with factory() as db:
            live = await db.scalar(
                select(func.count())
                .select_from(Session)
                .where(Session.user_id == user.id, Session.revoked_at.is_(None))
            )
        assert live == 2
    finally:
        async with factory() as db:
            await db.execute(delete(User).where(User.email == user.email))
            await db.commit()
        await engine.dispose()
