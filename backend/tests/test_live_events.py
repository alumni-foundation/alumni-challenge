"""
Live updates: who is told what, the event stream itself, who may open one and for how long.

The stream is tested at its generator, against the real Redis. Over HTTP only the refusals are
tested: the test transport reads a whole response before returning it, and a stream never ends.
"""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from httpx import AsyncClient
from redis.asyncio.client import PubSub
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Message as AsgiMessage

from app.core.errors.exceptions import RateLimitedError
from app.infrastructure.database.session import get_session_factory
from app.infrastructure.redis import get_redis_client
from app.main import app
from app.modules.identity import service as identity_service
from app.modules.identity.models import Session, User, UserStatus
from app.modules.identity.security import (
    access_token_session_id,
    create_access_token,
    decode_access_token,
)
from app.modules.live import channels, stream
from app.modules.messaging import live
from app.modules.messaging.models import Message
from tests.test_messaging import (
    API,
    Member,
    _member,
    _messages,
    _read,
    _send,
    _sent,
    _thread,
    _unread,
)

STREAM = f"{API}/events/stream"
# Heartbeats and re-checks far enough off not to happen during a test that is not about them.
NEVER = 3600.0


@pytest.fixture
def sessions(client: AsyncClient, db_session: AsyncSession) -> None:
    """Gives the stream route the test's session, which it must not close."""

    @asynccontextmanager
    async def _open() -> AsyncIterator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_session_factory] = lambda: _open


async def _signed_in(db: AsyncSession, member: Member) -> tuple[Session, dict[str, str]]:
    user = await db.get(User, member.user_id)
    assert user is not None
    access, _ = await identity_service.issue_token_pair(db, user=user)
    session_id = access_token_session_id(access)
    session = await db.get(Session, session_id)
    assert session is not None
    return session, {"Authorization": f"Bearer {access}"}


# ---------------------------------------------------------------- who is told what


Heard = dict[uuid.UUID, list[tuple[str, Any]]]


class Listener:
    """Listens on several people's channels at once."""

    def __init__(self, pubsub: PubSub, users: list[uuid.UUID]) -> None:
        self.pubsub = pubsub
        self.users = users

    async def heard(self) -> Heard:
        """Everything published since the last call, per person, once things go quiet."""
        found: Heard = {user: [] for user in self.users}
        by_channel = {channels.user_channel(user): user for user in self.users}
        while True:
            raw = await self.pubsub.get_message(ignore_subscribe_messages=True, timeout=0.3)
            if raw is None:
                return found
            body = json.loads(raw["data"])
            found[by_channel[raw["channel"]]].append((body["event"], body["data"]))


@asynccontextmanager
async def _listening(*members: Member) -> AsyncIterator[Listener]:
    pubsub = get_redis_client().pubsub()
    try:
        await pubsub.subscribe(*(channels.user_channel(m.user_id) for m in members))
        confirmed = 0
        while confirmed < len(members):
            reply = await pubsub.get_message(timeout=2)
            assert reply is not None, "Redis did not confirm the subscription"
            confirmed += reply["type"] == "subscribe"
        yield Listener(pubsub, [m.user_id for m in members])
    finally:
        await pubsub.aclose()  # type: ignore[no-untyped-call]


async def test_a_new_message_reaches_both_people_and_nobody_else(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    outsider = await _member(db_session, "Carol Njeri")

    async with _listening(a, b, outsider) as listener:
        await _sent(client, a, thread, "First\nsecond line")
        heard = await listener.heard()

    as_listed = (await _messages(client, b, thread)).json()[0]
    assert heard == {
        # The sender's other tabs and devices show it too; their unread total is unchanged.
        a.user_id: [("message.created", as_listed)],
        b.user_id: [("message.created", as_listed), ("unread.changed", {"total": 1})],
        outsider.user_id: [],
    }
    assert as_listed["deleted"] is False
    assert as_listed["conversation_id"] == thread
    assert heard[b.user_id][1][1]["total"] == (await _unread(client, b))[0]


async def test_the_unread_total_counts_every_conversation(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    await _sent(client, a, thread)

    async with _listening(b) as listener:
        await _sent(client, a, thread)
        heard = await listener.heard()

    assert heard[b.user_id][-1] == ("unread.changed", {"total": 2})


async def test_a_repeated_send_announces_nothing(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    await _send(client, a, thread, "Hello", "same-key")

    async with _listening(a, b) as listener:
        await _send(client, a, thread, "Hello", "same-key")
        heard = await listener.heard()

    assert heard == {a.user_id: [], b.user_id: []}


async def test_reading_tells_the_other_person_and_updates_the_readers_total(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    outsider = await _member(db_session, "Carol Njeri")
    await _sent(client, a, thread)

    async with _listening(a, b, outsider) as listener:
        await _read(client, b, thread)
        heard = await listener.heard()
        await _read(client, b, thread)
        again = await listener.heard()

    read_at = (await _messages(client, a, thread)).json()[0]["read_at"]
    assert heard == {
        a.user_id: [
            (
                "conversation.read",
                {"conversation_id": thread, "reader_id": str(b.user_id), "read_at": read_at},
            )
        ],
        b.user_id: [("unread.changed", {"total": 0})],
        outsider.user_id: [],
    }
    assert read_at is not None
    assert again == {a.user_id: [], b.user_id: [], outsider.user_id: []}, "nothing new was read"


async def test_deleting_tells_both_people(client: AsyncClient, db_session: AsyncSession) -> None:
    a, b, thread = await _thread(client, db_session)
    outsider = await _member(db_session, "Carol Njeri")
    made = await _sent(client, a, thread)

    async with _listening(a, b, outsider) as listener:
        r = await client.delete(f"{API}/messages/{made['id']}", headers=a.headers)
        assert r.status_code == 204, r.text
        heard = await listener.heard()
        await client.delete(f"{API}/messages/{made['id']}", headers=a.headers)
        again = await listener.heard()

    gone = ("message.deleted", {"conversation_id": thread, "message_id": made["id"]})
    assert heard == {
        a.user_id: [gone],
        b.user_id: [gone, ("unread.changed", {"total": 0})],
        outsider.user_id: [],
    }
    assert again == {a.user_id: [], b.user_id: [], outsider.user_id: []}


async def test_a_refused_action_announces_nothing(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    made = await _sent(client, a, thread)
    outsider = await _member(db_session, "Carol Njeri")

    async with _listening(a, b, outsider) as listener:
        assert (await _send(client, outsider, thread)).status_code == 404
        r = await client.delete(f"{API}/messages/{made['id']}", headers=b.headers)
        assert r.status_code in (403, 404)
        await client.post(f"{API}/conversations/{thread}/read", headers=outsider.headers)
        heard = await listener.heard()

    assert heard == {a.user_id: [], b.user_id: [], outsider.user_id: []}


@pytest.mark.parametrize("failure", [RedisConnectionError, TimeoutError])
async def test_a_failed_publish_does_not_break_the_request_and_is_logged(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    failure: type[Exception],
) -> None:
    a, b, thread = await _thread(client, db_session)
    secret = f"secret-{uuid.uuid4().hex}"

    async def _broken(user_id: uuid.UUID, event: str, data: dict[str, Any]) -> None:
        raise failure(f"could not send {data}")

    monkeypatch.setattr(live, "publish", _broken)
    capfd.readouterr()

    sent = await client.post(
        f"{API}/conversations/{thread}/messages",
        json={"body": secret},
        headers={**a.headers, "Idempotency-Key": "k", "X-Request-ID": "req-send-1"},
    )
    assert sent.status_code == 201, sent.text
    await _read(client, b, thread)
    deleted = await client.delete(f"{API}/messages/{sent.json()['id']}", headers=a.headers)
    assert deleted.status_code == 204, deleted.text

    assert await db_session.scalar(select(func.count()).select_from(Message)) == 1
    out, err = capfd.readouterr()
    failures = [
        line for line in (out + err).splitlines() if "messaging_event_subscriber_failed" in line
    ]
    assert len(failures) == 3
    assert "req-send-1" in failures[0]
    assert secret not in out + err


async def test_publishing_gives_up_on_a_redis_that_does_not_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _hang(*_: object) -> None:
        await asyncio.sleep(NEVER)

    monkeypatch.setattr(channels, "PUBLISH_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(get_redis_client(), "publish", _hang)

    with pytest.raises(TimeoutError):
        await channels.publish(uuid.uuid4(), "unread.changed", {"total": 0})


# ---------------------------------------------------------------- the stream


async def _always() -> bool:
    return True


@asynccontextmanager
async def _stream(
    user_id: uuid.UUID,
    still_allowed: Callable[[], Awaitable[bool]] = _always,
    *,
    heartbeat: float = NEVER,
    recheck: float = NEVER,
) -> AsyncIterator[tuple[stream.Subscription, AsyncGenerator[str, None]]]:
    subscription = await stream.open_subscription(user_id)
    frames = stream.frames(
        subscription, still_allowed, heartbeat_seconds=heartbeat, recheck_seconds=recheck
    )
    try:
        yield subscription, frames
    finally:
        await frames.aclose()
        await subscription.close()


async def _next(frames: AsyncGenerator[str, None]) -> str:
    return await asyncio.wait_for(anext(frames), timeout=3)


async def _skip_opening(frames: AsyncGenerator[str, None]) -> None:
    assert await _next(frames) == "retry: 5000\n\n"
    assert await _next(frames) == "event: ready\ndata: {}\n\n"


async def _ended(frames: AsyncGenerator[str, None]) -> None:
    with pytest.raises(StopAsyncIteration):
        await _next(frames)


async def _slots(user_id: uuid.UUID) -> int:
    return int(await get_redis_client().zcard(stream.slots_key(user_id)))


async def test_the_timings_are_the_documented_ones() -> None:
    assert (stream.HEARTBEAT_SECONDS, stream.RECHECK_SECONDS) == (15, 60)
    assert (stream.RETRY_MILLISECONDS, stream.MAX_STREAMS_PER_USER) == (5000, 5)
    assert stream.SLOT_TTL_SECONDS > 2 * stream.HEARTBEAT_SECONDS


async def test_a_stream_carries_its_owners_events_and_nobody_elses() -> None:
    me, someone_else = uuid.uuid4(), uuid.uuid4()

    async with _stream(me) as (_, frames):
        await _skip_opening(frames)
        await channels.publish(someone_else, "unread.changed", {"total": 9})
        await channels.publish(me, "unread.changed", {"total": 1})

        assert await _next(frames) == 'event: unread.changed\ndata: {"total": 1}\n\n'


async def test_nothing_published_after_opening_is_missed_and_text_stays_on_one_line() -> None:
    me = uuid.uuid4()

    async with _stream(me) as (_, frames):
        # Published before the first frame is even asked for.
        await channels.publish(me, "message.created", {"body": "one\n\ndata: two\r "})
        await _skip_opening(frames)
        frame = await _next(frames)

    event, data, blank, end = frame.split("\n")
    assert (event, blank, end) == ("event: message.created", "", "")
    assert json.loads(data.removeprefix("data: ")) == {"body": "one\n\ndata: two\r "}
    assert "\r" not in data


async def test_a_quiet_stream_pings_and_keeps_its_slot() -> None:
    me = uuid.uuid4()
    redis = get_redis_client()

    async with _stream(me, heartbeat=0.05) as (subscription, frames):
        await _skip_opening(frames)
        await redis.zadd(stream.slots_key(me), {subscription.stream_id: time.time() - 40})

        assert await _next(frames) == ": ping\n\n"
        assert await _next(frames) == ": ping\n\n"
        score = await redis.zscore(stream.slots_key(me), subscription.stream_id)
        assert score is not None and score > time.time() - 5
        assert 0 < await redis.ttl(stream.slots_key(me)) <= stream.SLOT_TTL_SECONDS


@pytest.mark.parametrize("ending", ["revoked", "expired", "suspended", "deleted"])
async def test_the_stream_closes_once_the_person_may_no_longer_receive(
    db_session: AsyncSession, ending: str
) -> None:
    member = await _member(db_session)
    session, _ = await _signed_in(db_session, member)
    user = await db_session.get(User, member.user_id)
    assert user is not None
    checks = 0

    async def _check() -> bool:
        nonlocal checks
        checks += 1
        return await identity_service.session_is_live(
            db_session, user_id=member.user_id, session_id=session.id
        )

    async with _stream(member.user_id, _check, heartbeat=0.04, recheck=0.1) as (sub, frames):
        await _skip_opening(frames)
        while checks < 1:
            assert await _next(frames) == ": ping\n\n"

        if ending == "revoked":
            await identity_service.revoke_session(
                db_session, user_id=member.user_id, session_id=session.id
            )
        elif ending == "expired":
            session.created_at = session.created_at.replace(year=session.created_at.year - 1)
        else:
            user.status = UserStatus(ending)
        await db_session.flush()

        with pytest.raises(StopAsyncIteration):
            for _ in range(20):
                assert await _next(frames) == ": ping\n\n"
        assert sub.end_reason == "access_ended"


async def test_an_event_arriving_when_a_check_is_due_is_not_passed_on_to_a_revoked_session() -> (
    None
):
    me = uuid.uuid4()

    async def _no() -> bool:
        return False

    async with _stream(me, _no, recheck=0.2) as (_, frames):
        await _skip_opening(frames)
        waiting = asyncio.ensure_future(_next(frames))
        await asyncio.sleep(0.25)
        await channels.publish(me, "unread.changed", {"total": 1})

        with pytest.raises(StopAsyncIteration):
            await waiting


async def test_a_failing_check_or_redis_ends_the_stream() -> None:
    async def _database_down() -> bool:
        raise OSError("no database")

    async with _stream(uuid.uuid4(), _database_down, recheck=0.05) as (sub, frames):
        await _skip_opening(frames)
        await _ended(frames)
        assert sub.end_reason == "error"


async def test_each_person_has_five_slots() -> None:
    me, someone_else = uuid.uuid4(), uuid.uuid4()
    mine = [await stream.open_subscription(me) for _ in range(5)]
    try:
        with pytest.raises(RateLimitedError) as refused:
            await stream.open_subscription(me)
        assert (refused.value.status_code, refused.value.code) == (429, "too_many_streams")
        assert await _slots(me) == 5, "a refused stream takes no slot"
        await (await stream.open_subscription(someone_else)).close()

        await mine.pop().close()
        mine.append(await stream.open_subscription(me))
    finally:
        for subscription in mine:
            await subscription.close()
    assert await _slots(me) == 0


async def test_opening_many_at_once_never_gets_past_the_cap() -> None:
    me = uuid.uuid4()

    results = await asyncio.gather(
        *(stream.open_subscription(me) for _ in range(12)), return_exceptions=True
    )
    opened = [r for r in results if isinstance(r, stream.Subscription)]
    try:
        assert len(opened) == 5
        assert all(isinstance(r, RateLimitedError) for r in results if r not in opened)
    finally:
        for subscription in opened:
            await subscription.close()


async def test_slots_left_by_a_dead_worker_come_free() -> None:
    me = uuid.uuid4()
    long_ago = time.time() - stream.SLOT_TTL_SECONDS - 1
    await get_redis_client().zadd(stream.slots_key(me), {f"dead-{n}": long_ago for n in range(5)})

    subscription = await stream.open_subscription(me)

    assert await _slots(me) == 1
    await subscription.close()


async def test_the_response_has_the_headers_and_cleans_up_when_the_client_goes() -> None:
    me = uuid.uuid4()
    subscription = await stream.open_subscription(me)
    response = stream.EventStreamResponse(subscription, stream.frames(subscription, _always))
    sent: list[AsgiMessage] = []
    got_ready, gone = asyncio.Event(), asyncio.Event()

    async def _receive() -> AsgiMessage:
        await gone.wait()
        return {"type": "http.disconnect"}

    async def _send_to_client(message: AsgiMessage) -> None:
        sent.append(message)
        if b"event: ready" in message.get("body", b""):
            got_ready.set()

    running = asyncio.ensure_future(response({"type": "http"}, _receive, _send_to_client))
    await asyncio.wait_for(got_ready.wait(), timeout=3)
    assert await _slots(me) == 1
    gone.set()
    await asyncio.wait_for(running, timeout=3)

    headers = {k.decode(): v.decode() for k, v in sent[0]["headers"]}
    assert headers["content-type"].startswith("text/event-stream")
    assert headers["cache-control"] == "no-cache, no-transform"
    assert headers["x-accel-buffering"] == "no"
    assert headers["connection"] == "keep-alive"
    assert "content-length" not in headers
    assert await _slots(me) == 0
    channel = channels.user_channel(me)
    assert dict(await get_redis_client().pubsub_numsub(channel))[channel] == 0


# ---------------------------------------------------------------- who may open one


async def test_signing_in_names_the_session_in_the_access_token(db_session: AsyncSession) -> None:
    member = await _member(db_session)
    session, headers = await _signed_in(db_session, member)
    token = headers["Authorization"].removeprefix("Bearer ")

    assert decode_access_token(token) == member.user_id
    assert access_token_session_id(token) == session.id
    assert session.user_id == member.user_id


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer not-a-token"}])
async def test_without_sign_in_the_stream_is_401(
    client: AsyncClient, sessions: None, headers: dict[str, str]
) -> None:
    r = await client.get(STREAM, headers=headers)

    assert r.status_code == 401, r.text
    assert r.json()["error"]["code"] == "unauthorized"


async def test_the_stream_refuses_ended_sessions_and_accounts(
    client: AsyncClient, db_session: AsyncSession, sessions: None
) -> None:
    member = await _member(db_session)
    session, headers = await _signed_in(db_session, member)
    no_session = {"Authorization": f"Bearer {create_access_token(member.user_id)}"}
    other = await _member(db_session)
    borrowed = {"Authorization": f"Bearer {create_access_token(other.user_id, session.id)}"}

    assert (await client.get(STREAM, headers=no_session)).status_code == 401
    assert (await client.get(STREAM, headers=borrowed)).status_code == 401

    await identity_service.revoke_session(db_session, user_id=member.user_id, session_id=session.id)
    revoked = await client.get(STREAM, headers=headers)
    assert (revoked.status_code, revoked.json()["error"]["code"]) == (401, "session_revoked")

    _, fresh = await _signed_in(db_session, member)
    user = await db_session.get(User, member.user_id)
    assert user is not None
    user.status = UserStatus.SUSPENDED
    await db_session.flush()
    assert (await client.get(STREAM, headers=fresh)).status_code == 401
    assert await _slots(member.user_id) == 0


async def test_a_sixth_stream_is_429(
    client: AsyncClient, db_session: AsyncSession, sessions: None
) -> None:
    member = await _member(db_session)
    _, headers = await _signed_in(db_session, member)
    held = [await stream.open_subscription(member.user_id) for _ in range(5)]
    try:
        r = await asyncio.wait_for(client.get(STREAM, headers=headers), timeout=5)

        assert r.status_code == 429, r.text
        assert r.json()["error"]["code"] == "too_many_streams"
    finally:
        for subscription in held:
            await subscription.close()
