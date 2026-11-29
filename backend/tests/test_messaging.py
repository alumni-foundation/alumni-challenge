"""
Messaging: who may open, write and read; retries; read state; paging; limits; deleting; reports.

Concurrency (one thread per pair, one message per key, ordering) is in
test_messaging_concurrency.py, which needs real commits.
"""

import base64
import json
import logging
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.http import idempotency
from app.core.http.idempotency import forget_replies
from app.core.permissions.roles import Role
from app.infrastructure.database.session import engine
from app.infrastructure.redis import get_redis_client
from app.modules.alumni.models import AlumniProfile, ProfileVisibility
from app.modules.audit.models import AuditLogEntry
from app.modules.connections.models import Connection, ConnectionStatus
from app.modules.files.models import File, FilePurpose
from app.modules.identity.models import User, UserStatus
from app.modules.identity.security import create_access_token, hash_password
from app.modules.messaging import events, service
from app.modules.messaging.models import Conversation, ConversationMember, Message
from tests.test_alumni_privacy import _grant

API = "/api/v1"
PASSWORD = "correct-horse-battery"
_HASH = hash_password(PASSWORD)


@dataclass
class Member:
    user_id: uuid.UUID
    profile_id: uuid.UUID
    name: str
    headers: dict[str, str]


async def _member(db: AsyncSession, name: str = "Amina Otieno") -> Member:
    user = User(email=f"m-{uuid.uuid4().hex[:12]}@example.com", password_hash=_HASH)
    db.add(user)
    await db.flush()
    profile = AlumniProfile(user_id=user.id, full_name=name)
    db.add(profile)
    await db.flush()
    headers = {"Authorization": f"Bearer {create_access_token(user.id)}"}
    return Member(user.id, profile.id, name, headers)


async def _connect(
    db: AsyncSession, a: Member, b: Member, status: ConnectionStatus = ConnectionStatus.ACCEPTED
) -> Connection:
    row = Connection(requester_id=a.user_id, addressee_id=b.user_id, status=status)
    db.add(row)
    await db.flush()
    return row


async def _open(client: AsyncClient, who: Member, other: Member) -> Response:
    return await client.post(
        f"{API}/conversations", json={"user_id": str(other.user_id)}, headers=who.headers
    )


async def _thread(client: AsyncClient, db: AsyncSession) -> tuple[Member, Member, str]:
    a = await _member(db, "Amina Otieno")
    b = await _member(db, "Brian Mwangi")
    await _connect(db, a, b)
    r = await _open(client, a, b)
    assert r.status_code == 201, r.text
    return a, b, str(r.json()["id"])


async def _send(
    client: AsyncClient, who: Member, thread: str, body: str = "Hello", key: str | None = None
) -> Response:
    return await client.post(
        f"{API}/conversations/{thread}/messages",
        json={"body": body},
        headers={**who.headers, "Idempotency-Key": key or uuid.uuid4().hex},
    )


async def _sent(client: AsyncClient, who: Member, thread: str, body: str = "Hello") -> Any:
    r = await _send(client, who, thread, body)
    assert r.status_code == 201, r.text
    return r.json()


async def _list(client: AsyncClient, who: Member, query: str = "") -> list[dict[str, Any]]:
    r = await client.get(f"{API}/conversations{query}", headers=who.headers)
    assert r.status_code == 200, r.text
    body: list[dict[str, Any]] = r.json()
    return body


async def _messages(client: AsyncClient, who: Member, thread: str, query: str = "") -> Response:
    return await client.get(f"{API}/conversations/{thread}/messages{query}", headers=who.headers)


async def _unread(client: AsyncClient, who: Member) -> tuple[int, int]:
    r = await client.get(f"{API}/messages/unread-count", headers=who.headers)
    assert r.status_code == 200, r.text
    return r.json()["unread_count"], r.json()["unread_conversations"]


async def _read(client: AsyncClient, who: Member, thread: str) -> None:
    r = await client.post(f"{API}/conversations/{thread}/read", headers=who.headers)
    assert r.status_code == 204, r.text


async def _forget_cached_replies() -> None:
    """Empties the middleware's reply cache, so a retry has to be recognised by the database."""
    redis = get_redis_client()
    async for key in redis.scan_iter("idempotency:*"):
        await redis.delete(key)


async def _count(db: AsyncSession, model: type) -> int:
    return int(await db.scalar(select(func.count()).select_from(model)) or 0)


def _code(r: Response) -> str:
    return str(r.json()["error"]["code"])


@pytest.fixture
def announced() -> Iterator[list[events.MessagingEvent]]:
    seen: list[events.MessagingEvent] = []

    async def _record(db: AsyncSession, event: events.MessagingEvent) -> None:
        seen.append(event)

    remove = events.subscribe(_record)
    yield seen
    remove()


# ---------------------------------------------------------------- opening a conversation


async def test_opening_returns_one_thread_whichever_side_asks(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)

    again = await _open(client, a, b)
    other_side = await _open(client, b, a)

    assert (again.status_code, other_side.status_code) == (200, 200)
    assert again.json()["id"] == other_side.json()["id"] == thread
    assert await _count(db_session, Conversation) == 1
    assert await _count(db_session, ConversationMember) == 2
    view = other_side.json()
    assert view == {
        "id": thread,
        "other_user_id": str(a.user_id),
        "other_profile_id": str(a.profile_id),
        "other_full_name": "Amina Otieno",
        "other_avatar_url": None,
        "last_message": None,
        "unread_count": 0,
        "updated_at": view["updated_at"],
        "can_send": True,
        "read_only_reason": None,
    }


async def test_an_empty_thread_is_not_listed_for_the_person_who_did_not_open_it(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)

    assert [c["id"] for c in await _list(client, a)] == [thread]
    assert await _list(client, b) == []

    await _sent(client, a, thread)

    assert [c["id"] for c in await _list(client, b)] == [thread]


async def test_you_cannot_message_yourself(client: AsyncClient, db_session: AsyncSession) -> None:
    a = await _member(db_session)
    r = await _open(client, a, a)
    assert r.status_code == 422, r.text


@pytest.mark.parametrize(
    "status",
    [None, ConnectionStatus.PENDING, ConnectionStatus.DECLINED, ConnectionStatus.REMOVED],
)
async def test_only_connected_people_can_open_a_conversation(
    client: AsyncClient, db_session: AsyncSession, status: ConnectionStatus | None
) -> None:
    a, b = await _member(db_session), await _member(db_session)
    if status is not None:
        await _connect(db_session, a, b, status)

    for who, other in ((a, b), (b, a)):
        r = await _open(client, who, other)
        assert (r.status_code, _code(r)) == (403, "not_connected")
    assert await _count(db_session, Conversation) == 0


async def test_an_unknown_blocking_or_suspended_person_looks_the_same(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    me = await _member(db_session)
    blocker, suspended = await _member(db_session), await _member(db_session)
    await _connect(db_session, me, suspended)
    user = await db_session.get(User, suspended.user_id)
    assert user is not None
    user.status = UserStatus.SUSPENDED
    await db_session.flush()
    r = await client.post(
        f"{API}/connections/block", json={"user_id": str(me.user_id)}, headers=blocker.headers
    )
    assert r.status_code == 201, r.text
    nobody = Member(uuid.uuid4(), uuid.uuid4(), "", {})

    answers = [await _open(client, me, other) for other in (blocker, suspended, nobody)]

    assert [a.status_code for a in answers] == [403, 403, 403]
    assert len({a.text for a in answers}) == 1


# ---------------------------------------------------------------- nobody else gets in


@pytest.mark.parametrize("role", [None, Role.MODERATOR, Role.ADMIN, Role.SUPER_ADMIN])
async def test_non_members_get_404_on_every_route(
    client: AsyncClient, db_session: AsyncSession, role: Role | None
) -> None:
    a, b, thread = await _thread(client, db_session)
    message = await _sent(client, a, thread, "private words")
    outsider = await _member(db_session, "Outsider")
    if role is not None:
        await _grant(db_session, outsider.user_id, role, None)
    nowhere = str(uuid.uuid4())

    async def _every_route(thread_id: str, message_id: str) -> list[Response]:
        h = outsider.headers
        return [
            await client.get(f"{API}/conversations/{thread_id}", headers=h),
            await _messages(client, outsider, thread_id),
            await _messages(client, outsider, thread_id, f"?before={message_id}"),
            await _send(client, outsider, thread_id),
            await client.post(f"{API}/conversations/{thread_id}/read", headers=h),
            await client.delete(f"{API}/messages/{message_id}", headers=h),
            await client.post(
                f"{API}/reports",
                json={"target_type": "message", "target_id": message_id, "reason": "x"},
                headers=h,
            ),
        ]

    real = await _every_route(thread, message["id"])
    made_up = await _every_route(nowhere, nowhere)

    assert [r.status_code for r in real] == [404] * 7
    # A real id answers exactly as an invented one does.
    assert [r.json() for r in real] == [r.json() for r in made_up]
    assert await _list(client, outsider) == []
    assert await _unread(client, outsider) == (0, 0)
    row = await db_session.get(Message, uuid.UUID(message["id"]), populate_existing=True)
    assert row is not None and row.deleted_at is None and row.read_at is None
    assert await _count(db_session, Message) == 1


async def test_signed_out_gets_401_on_every_route(client: AsyncClient) -> None:
    some = uuid.uuid4()
    answers = [
        await client.get(f"{API}/conversations"),
        await client.get(f"{API}/conversations/{some}"),
        await client.post(f"{API}/conversations", json={"user_id": str(some)}),
        await client.get(f"{API}/conversations/{some}/messages"),
        await client.post(
            f"{API}/conversations/{some}/messages",
            json={"body": "x"},
            headers={"Idempotency-Key": "k"},
        ),
        await client.post(f"{API}/conversations/{some}/read"),
        await client.get(f"{API}/messages/unread-count"),
        await client.delete(f"{API}/messages/{some}"),
    ]
    assert [r.status_code for r in answers] == [401] * 8


# ---------------------------------------------------------------- read-only conversations


async def _assert_read_only(
    client: AsyncClient, who: Member, thread: str, code: str = "conversation_read_only"
) -> None:
    r = await _send(client, who, thread, "anyone there?")
    assert (r.status_code, _code(r)) == (403, code)
    [view] = await _list(client, who)
    assert view["can_send"] is False
    history = await _messages(client, who, thread)
    assert [m["body"] for m in history.json()] == ["before"]


async def test_an_ended_connection_makes_the_thread_read_only_for_both(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    await _sent(client, a, thread, "before")
    connection = await db_session.scalar(select(Connection))
    assert connection is not None
    r = await client.delete(f"{API}/connections/{connection.id}", headers=b.headers)
    assert r.status_code == 204, r.text

    await _assert_read_only(client, a, thread)
    await _assert_read_only(client, b, thread)
    assert await _count(db_session, Message) == 1

    # Connecting again opens the same thread again.
    connection.status = ConnectionStatus.ACCEPTED
    await db_session.flush()
    assert (await _send(client, a, thread, "back")).status_code == 201


async def test_a_block_closes_the_thread_and_only_the_blocker_is_told_why(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    await _sent(client, a, thread, "before")
    r = await client.post(
        f"{API}/connections/block", json={"user_id": str(a.user_id)}, headers=b.headers
    )
    assert r.status_code == 201, r.text
    block_id = r.json()["id"]

    await _assert_read_only(client, a, thread)
    await _assert_read_only(client, b, thread, "blocked_by_you")
    reopened = await _open(client, b, a)
    assert (reopened.status_code, _code(reopened)) == (403, "blocked_by_you")

    r = await client.post(f"{API}/connections/{block_id}/unblock", headers=b.headers)
    assert r.status_code == 200, r.text
    # Lifting a block does not restore the connection.
    await _assert_read_only(client, a, thread)


async def test_a_suspended_account_makes_the_thread_read_only_and_hides_the_profile(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    await _sent(client, a, thread, "before")
    user = await db_session.get(User, b.user_id)
    assert user is not None
    user.status = UserStatus.SUSPENDED
    await db_session.flush()

    await _assert_read_only(client, a, thread)
    [view] = await _list(client, a)
    assert (view["other_full_name"], view["other_profile_id"]) == (None, None)
    # The suspended person cannot use the app at all.
    assert (await _send(client, b, thread)).status_code == 401
    assert await _count(db_session, Message) == 1


async def test_a_deleted_account_leaves_a_read_only_thread(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    await _sent(client, a, thread, "before")
    r = await client.post(f"{API}/auth/me/delete", json={"password": PASSWORD}, headers=b.headers)
    assert r.status_code in (200, 204), r.text

    await _assert_read_only(client, a, thread)


async def test_a_deleted_accounts_messages_stay_without_saying_who_it_was(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    profile = await db_session.get(AlumniProfile, b.profile_id)
    assert profile is not None
    picture = File(
        owner_user_id=b.user_id,
        purpose=FilePurpose.AVATAR,
        storage_key=f"test/{uuid.uuid4().hex}",
        mime_type="image/png",
        size_bytes=1,
        width=1,
        height=1,
    )
    db_session.add(picture)
    await db_session.flush()
    profile.avatar_file_id = picture.id
    await db_session.flush()
    theirs = await _sent(client, b, thread, "see you at the reunion")

    r = await client.post(f"{API}/auth/me/delete", json={"password": PASSWORD}, headers=b.headers)
    assert r.status_code in (200, 204), r.text

    [view] = await _list(client, a)
    assert view["other_full_name"] == "Deleted account"
    assert (view["other_profile_id"], view["other_avatar_url"]) == (None, None)
    assert view["can_send"] is False
    assert view["last_message"]["body"] == "see you at the reunion"
    [kept] = (await _messages(client, a, thread)).json()
    assert (kept["id"], kept["body"]) == (theirs["id"], "see you at the reunion")
    assert "Brian" not in str(view) + str(kept)


# ---------------------------------------------------------------- data export


async def _export(client: AsyncClient, who: Member) -> Any:
    r = await client.get(f"{API}/auth/me/export", headers=who.headers)
    assert r.status_code == 200, r.text
    return r.json()["messages_you_sent"]


async def test_the_data_export_holds_the_messages_you_sent(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    first = await _sent(client, a, thread, "first")
    await _sent(client, b, thread, "their words")
    second = await _sent(client, a, thread, "second")
    await client.delete(f"{API}/messages/{second['id']}", headers=a.headers)
    c = await _member(db_session, "Carol Njeri")
    d = await _member(db_session, "David Kiptoo")
    others = {}
    for other in (c, d):
        await _connect(db_session, a, other)
        others[other.user_id] = (await _open(client, a, other)).json()["id"]
        await _sent(client, a, others[other.user_id], "hello")
    for other, status in ((c, UserStatus.SUSPENDED), (d, UserStatus.DELETED)):
        user = await db_session.get(User, other.user_id)
        assert user is not None
        user.status = status
    await db_session.flush()

    mine = await _export(client, a)

    assert [(m["conversation_id"], m["to"], m["body"]) for m in mine] == [
        (thread, "Brian Mwangi", "first"),
        (thread, "Brian Mwangi", "second"),
        (others[c.user_id], None, "hello"),
        (others[d.user_id], "Deleted account", "hello"),
    ]
    assert set(mine[0]) == {"conversation_id", "sent_at", "to", "body", "deleted_at"}
    assert mine[0]["sent_at"][:19] == first["created_at"][:19]
    assert mine[0]["deleted_at"] is None and mine[1]["deleted_at"] is not None
    assert "their words" not in str(mine)
    assert [m["body"] for m in await _export(client, b)] == ["their words"]


# ---------------------------------------------------------------- what gets stored


async def test_the_text_is_stored_plain_with_control_characters_removed(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, _, thread = await _thread(client, db_session)

    made = await _sent(
        client, a, thread, "  <b>Hi</b>\x00\x07 there\r\nsecond\tline \x1b[31m\x7f\x85  "
    )

    assert made["body"] == "<b>Hi</b> there\nsecond\tline [31m"
    row = await db_session.get(Message, uuid.UUID(made["id"]))
    assert row is not None and row.body == made["body"]
    assert made["conversation_id"] == thread
    assert made["sender_id"] == str(a.user_id)
    assert made["read_at"] is None
    assert set(made) == {
        "id",
        "conversation_id",
        "sender_id",
        "body",
        "deleted",
        "created_at",
        "read_at",
    }


@pytest.mark.parametrize("body", ["", "   \n ", "\x00\x01", "x" * 2001, "x" * 9000])
async def test_empty_or_too_long_text_is_refused(
    client: AsyncClient, db_session: AsyncSession, body: str
) -> None:
    a, _, thread = await _thread(client, db_session)
    r = await _send(client, a, thread, body)
    assert r.status_code == 422, r.text
    assert await _count(db_session, Message) == 0


@pytest.mark.parametrize("body", ["x", "x" * 2000, "\x00" + "é" * 2000 + "  "])
async def test_one_to_two_thousand_characters_are_accepted(
    client: AsyncClient, db_session: AsyncSession, body: str
) -> None:
    a, _, thread = await _thread(client, db_session)
    assert (await _send(client, a, thread, body)).status_code == 201


# ---------------------------------------------------------------- retries


async def test_sending_needs_an_idempotency_key(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, _, thread = await _thread(client, db_session)
    url = f"{API}/conversations/{thread}/messages"

    missing = await client.post(url, json={"body": "x"}, headers=a.headers)
    too_long = await client.post(
        url, json={"body": "x"}, headers={**a.headers, "Idempotency-Key": "k" * 256}
    )

    assert (missing.status_code, too_long.status_code) == (422, 422)
    assert await _count(db_session, Message) == 0


@pytest.mark.parametrize("cached", [True, False], ids=["from-cache", "from-database"])
async def test_a_retry_returns_the_original_message_once(
    client: AsyncClient,
    db_session: AsyncSession,
    announced: list[events.MessagingEvent],
    cached: bool,
) -> None:
    a, _, thread = await _thread(client, db_session)
    first = await _send(client, a, thread, "once", "key-1")
    if not cached:
        await _forget_cached_replies()

    retry = await _send(client, a, thread, "once", "key-1")

    assert (first.status_code, retry.status_code) == (201, 201)
    assert retry.json() == first.json()
    assert await _count(db_session, Message) == 1
    assert len(announced) == 1


async def test_a_retry_still_succeeds_after_the_thread_closed_or_the_limit_was_reached(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "SEND_LIMIT", 1)
    a, _, thread = await _thread(client, db_session)
    first = await _send(client, a, thread, "made it", "key-1")
    assert (await _send(client, a, thread, "too fast")).status_code == 429
    connection = await db_session.scalar(select(Connection))
    assert connection is not None
    connection.status = ConnectionStatus.REMOVED
    await db_session.flush()
    await _forget_cached_replies()

    retry = await _send(client, a, thread, "made it", "key-1")

    assert retry.status_code == 201, retry.text
    assert retry.json()["id"] == first.json()["id"]


async def test_a_key_cannot_be_reused_for_something_else(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    c = await _member(db_session)
    await _connect(db_session, a, c)
    other_thread = (await _open(client, a, c)).json()["id"]
    assert (await _send(client, a, thread, "one", "key-1")).status_code == 201

    answers = []
    for target, body in ((thread, "two"), (other_thread, "one")):
        await _forget_cached_replies()
        answers.append(await _send(client, a, target, body, "key-1"))

    assert [(r.status_code, _code(r)) for r in answers] == [(422, "idempotency_key_reused")] * 2
    # Keys belong to a sender: the other person may use the same one.
    assert (await _send(client, b, thread, "mine", "key-1")).status_code == 201
    assert await _count(db_session, Message) == 2


async def _one(client: AsyncClient, who: Member, thread: str) -> Any:
    r = await client.get(f"{API}/conversations/{thread}", headers=who.headers)
    assert r.status_code == 200, r.text
    return r.json()


async def test_one_conversation_is_the_same_as_its_row_in_the_list(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    # Before the first message it is not in the other person's list, but they are in it.
    assert (await _one(client, b, thread))["last_message"] is None
    await _sent(client, a, thread)

    for who in (a, b):
        assert [await _one(client, who, thread)] == await _list(client, who)


async def _reasons(
    client: AsyncClient, a: Member, b: Member, thread: str
) -> tuple[str | None, str | None]:
    views = [await _one(client, who, thread) for who in (a, b)]
    for view in views:
        assert view["can_send"] is (view["read_only_reason"] is None)
    return views[0]["read_only_reason"], views[1]["read_only_reason"]


async def test_the_reason_after_a_connection_ends(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    await _sent(client, a, thread)
    assert await _reasons(client, a, b, thread) == (None, None)
    connection = await db_session.scalar(select(Connection))
    assert connection is not None
    connection.status = ConnectionStatus.REMOVED
    await db_session.flush()

    assert await _reasons(client, a, b, thread) == ("connection_ended", "connection_ended")


async def test_only_the_blocker_is_given_the_block_as_the_reason(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    await _sent(client, a, thread)
    r = await client.post(
        f"{API}/connections/block", json={"user_id": str(a.user_id)}, headers=b.headers
    )
    assert r.status_code == 201, r.text

    assert await _reasons(client, a, b, thread) == ("unavailable", "blocked_by_you")
    assert (await _list(client, a))[0]["read_only_reason"] == "unavailable"


async def test_being_blocked_looks_the_same_as_the_other_account_being_suspended(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    await _sent(client, a, thread)
    r = await client.post(
        f"{API}/connections/block", json={"user_id": str(a.user_id)}, headers=b.headers
    )
    assert r.status_code == 201, r.text
    blocked = await _one(client, a, thread)
    assert await _list(client, a) == [blocked]
    # The blocker still sees who they blocked.
    assert (await _one(client, b, thread))["other_full_name"] == "Amina Otieno"

    block = await db_session.scalar(select(Connection))
    user = await db_session.get(User, b.user_id)
    assert block is not None and user is not None
    block.status, block.blocked_by = ConnectionStatus.ACCEPTED, None
    user.status = UserStatus.SUSPENDED
    await db_session.flush()

    assert await _one(client, a, thread) == blocked
    assert blocked["other_full_name"] is None and blocked["other_profile_id"] is None


@pytest.mark.parametrize("status", [UserStatus.SUSPENDED, UserStatus.DELETED])
@pytest.mark.parametrize("blocked", [False, True])
async def test_a_suspended_or_deleted_account_is_unavailable(
    client: AsyncClient, db_session: AsyncSession, status: UserStatus, blocked: bool
) -> None:
    a, b, thread = await _thread(client, db_session)
    await _sent(client, a, thread)
    if blocked:
        r = await client.post(
            f"{API}/connections/block", json={"user_id": str(b.user_id)}, headers=a.headers
        )
        assert r.status_code == 201, r.text
    user = await db_session.get(User, b.user_id)
    assert user is not None
    user.status = status
    await db_session.flush()

    assert (await _one(client, a, thread))["read_only_reason"] == "unavailable"


async def test_a_refused_send_is_judged_again_on_retry(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, _, thread = await _thread(client, db_session)
    connection = await db_session.scalar(select(Connection))
    assert connection is not None
    connection.status = ConnectionStatus.REMOVED
    await db_session.flush()
    refused = await _send(client, a, thread, "later", "key-1")
    assert (refused.status_code, _code(refused)) == (403, "conversation_read_only")
    assert await _redis_replies() == ""

    connection.status = ConnectionStatus.ACCEPTED
    await db_session.flush()
    retry = await _send(client, a, thread, "later", "key-1")

    assert retry.status_code == 201, retry.text
    assert "Idempotency-Replayed" not in retry.headers
    again = await _send(client, a, thread, "later", "key-1")
    assert (again.headers["Idempotency-Replayed"], again.json()) == ("true", retry.json())
    assert await _count(db_session, Message) == 1


async def test_a_rate_limited_send_goes_through_once_the_limit_clears(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "SEND_LIMIT", 0)
    a, _, thread = await _thread(client, db_session)
    assert (await _send(client, a, thread, "wait", "key-1")).status_code == 429
    monkeypatch.setattr(service, "SEND_LIMIT", 5)

    assert (await _send(client, a, thread, "wait", "key-1")).status_code == 201


async def test_a_key_being_used_right_now_is_still_refused(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, _, thread = await _thread(client, db_session)
    scope = idempotency.caller_scope(a.headers["Authorization"], None)
    path = f"{API}/conversations/{thread}/messages"
    held = idempotency.cache_key("POST", path, scope, "key-1")
    await get_redis_client().set(f"{held}:lock", "1", ex=30)

    r = await _send(client, a, thread, "now", "key-1")

    assert (r.status_code, _code(r)) == (409, "idempotency_in_progress")


# ---------------------------------------------------------------- unread and read


async def test_unread_counts_and_read_state_for_both_sides(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    first = [await _sent(client, a, thread, f"from a {i}") for i in range(3)]

    assert await _unread(client, a) == (0, 0)
    assert await _unread(client, b) == (3, 1)
    assert (await _list(client, b))[0]["unread_count"] == 3
    assert (await _list(client, a))[0]["unread_count"] == 0

    await _read(client, b, thread)

    assert await _unread(client, b) == (0, 0)
    seen = (await _messages(client, a, thread)).json()
    assert all(m["read_at"] for m in seen)
    read_times = {m["id"]: m["read_at"] for m in seen}
    member = await db_session.scalar(
        select(ConversationMember).where(ConversationMember.user_id == b.user_id)
    )
    assert member is not None and member.last_read_at is not None
    assert str(member.last_read_message_id) == first[-1]["id"]

    reply = await _sent(client, b, thread, "from b")
    assert await _unread(client, a) == (1, 1)
    assert await _unread(client, b) == (0, 0)
    await _sent(client, a, thread, "after the read")
    assert await _unread(client, b) == (1, 1)
    await _read(client, b, thread)
    await _read(client, a, thread)

    after = {m["id"]: m for m in (await _messages(client, b, thread)).json()}
    assert after[reply["id"]]["read_at"] is not None
    # The time a message was first read does not move when later ones are read.
    assert {i: after[i]["read_at"] for i in read_times} == read_times
    assert await _unread(client, a) == await _unread(client, b) == (0, 0)


async def test_the_list_is_ordered_by_activity_and_paged(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    me = await _member(db_session)
    others = [await _member(db_session, f"Person {i}") for i in range(3)]
    threads = []
    for other in others:
        await _connect(db_session, me, other)
        threads.append((await _open(client, me, other)).json()["id"])
        await _sent(client, other, threads[-1], "x" * 300)
    await _sent(client, others[0], threads[0], "newest")

    r = await client.get(f"{API}/conversations?limit=2", headers=me.headers)
    rest = await _list(client, me, "?limit=2&offset=2")

    assert r.headers["X-Total-Count"] == "3"
    assert [c["id"] for c in r.json()] == [threads[0], threads[2]]
    assert [c["id"] for c in rest] == [threads[1]]
    top = r.json()[0]
    assert top["last_message"]["body"] == "newest"
    assert top["last_message"]["sender_id"] == str(others[0].user_id)
    assert top["updated_at"] == top["last_message"]["created_at"]
    assert set(top["last_message"]) == {"id", "sender_id", "body", "deleted", "created_at"}
    assert rest[0]["last_message"]["body"] == "x" * 140
    assert top["unread_count"] == 2
    assert await _unread(client, me) == (4, 3)
    assert (await client.get(f"{API}/conversations?limit=101", headers=me.headers)).status_code == (
        422
    )


async def test_the_avatar_follows_the_profile_visibility(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    await _sent(client, a, thread)
    picture = File(
        owner_user_id=b.user_id,
        purpose=FilePurpose.AVATAR,
        storage_key=f"test/{uuid.uuid4().hex}",
        mime_type="image/png",
        size_bytes=1,
        width=1,
        height=1,
    )
    db_session.add(picture)
    await db_session.flush()
    profile = await db_session.get(AlumniProfile, b.profile_id)
    connection = await db_session.scalar(select(Connection))
    assert profile is not None and connection is not None
    profile.avatar_file_id = picture.id

    async def _avatar(visibility: ProfileVisibility, status: ConnectionStatus) -> Any:
        profile.profile_visibility = visibility
        connection.status = status
        await db_session.flush()
        return (await _list(client, a))[0]["other_avatar_url"]

    accepted, removed = ConnectionStatus.ACCEPTED, ConnectionStatus.REMOVED
    assert str(picture.id) in await _avatar(ProfileVisibility.CONNECTIONS_ONLY, accepted)
    assert await _avatar(ProfileVisibility.CONNECTIONS_ONLY, removed) is None
    assert str(picture.id) in await _avatar(ProfileVisibility.MEMBERS_ONLY, removed)
    assert await _avatar(ProfileVisibility.PRIVATE, accepted) is None


# ---------------------------------------------------------------- paging through messages


async def test_cursor_paging_has_no_gaps_and_no_repeats(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "SEND_LIMIT", 100)
    a, b, thread = await _thread(client, db_session)
    sent = [(await _sent(client, a, thread, f"m{i}"))["id"] for i in range(25)]
    newest_first = sent[::-1]

    for cursor in ("id", "created_at"):
        seen: list[str] = []
        query = "?limit=10"
        sizes = []
        while True:
            r = await client.get(f"{API}/conversations/{thread}/messages{query}", headers=b.headers)
            assert r.status_code == 200, r.text
            page = r.json()
            sizes.append(len(page))
            seen += [m["id"] for m in page]
            if len(page) < 10:
                break
            query = f"?limit=10&before={page[-1][cursor].replace('+', '%2B')}"
            # A message arriving while someone scrolls back does not shift the pages.
            await _sent(client, a, thread, "meanwhile")
        # The second walk also meets the two that arrived during the first.
        assert sizes == ([10, 10, 5] if cursor == "id" else [10, 10, 7])
        assert len(seen) == len(set(seen))
        assert [i for i in seen if i in sent] == newest_first


async def test_bad_cursors_and_limits_are_refused(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    c = await _member(db_session)
    await _connect(db_session, a, c)
    other_thread = (await _open(client, a, c)).json()["id"]
    elsewhere = await _sent(client, a, other_thread)

    for query in ("?before=yesterday", "?before=2026-01-01T10:00:00", "?limit=0", "?limit=101"):
        assert (await _messages(client, a, thread, query)).status_code == 422, query
    # A message id from another thread is not a cursor here, even one the caller can see.
    r = await _messages(client, a, thread, f"?before={elsewhere['id']}")
    assert r.status_code == 404, r.text
    assert (await _messages(client, b, thread, "?before=2026-01-01T10:00:00Z")).json() == []


# ---------------------------------------------------------------- limits


async def test_sending_is_limited_per_sender(client: AsyncClient, db_session: AsyncSession) -> None:
    a, b, thread = await _thread(client, db_session)
    for i in range(service.SEND_LIMIT):
        assert (await _send(client, a, thread, f"m{i}")).status_code == 201

    blocked = await _send(client, a, thread, "one too many")

    assert service.SEND_LIMIT == 20
    assert (blocked.status_code, _code(blocked)) == (429, "rate_limited")
    assert "too quickly" in blocked.json()["error"]["message"]
    wait = blocked.json()["error"]["retry_after_seconds"]
    assert 1 <= wait <= service.SEND_WINDOW_SECONDS
    assert blocked.headers["Retry-After"] == str(wait)
    assert (await _send(client, b, thread)).status_code == 201
    assert await _count(db_session, Message) == 21


async def test_starting_new_conversations_has_a_lower_limit(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    me = await _member(db_session)
    others = [await _member(db_session) for _ in range(service.START_LIMIT + 1)]
    for other in others:
        await _connect(db_session, me, other)
    for other in others[:-1]:
        assert (await _open(client, me, other)).status_code == 201

    blocked = await _open(client, me, others[-1])

    assert service.START_LIMIT < service.SEND_LIMIT
    assert (blocked.status_code, _code(blocked)) == (429, "rate_limited")
    assert "new conversations" in blocked.json()["error"]["message"]
    wait = blocked.json()["error"]["retry_after_seconds"]
    assert 1 <= wait <= service.START_WINDOW_SECONDS
    assert blocked.headers["Retry-After"] == str(wait)
    # Opening one that exists is not starting one.
    assert (await _open(client, me, others[0])).status_code == 200
    assert await _count(db_session, Conversation) == service.START_LIMIT


# ---------------------------------------------------------------- deleting


async def test_deleting_your_own_message_hides_the_text_from_both_sides(
    client: AsyncClient, db_session: AsyncSession, announced: list[events.MessagingEvent]
) -> None:
    a, b, thread = await _thread(client, db_session)
    keep = await _sent(client, a, thread, "keep")
    gone = await _sent(client, a, thread, "regret")
    assert await _unread(client, b) == (2, 1)

    theirs = await client.delete(f"{API}/messages/{gone['id']}", headers=b.headers)
    assert (theirs.status_code, _code(theirs)) == (403, "not_your_message")

    for _ in range(2):  # a second tap changes nothing
        r = await client.delete(f"{API}/messages/{gone['id']}", headers=a.headers)
        assert r.status_code == 204, r.text

    for who in (a, b):
        history = (await _messages(client, who, thread)).json()
        assert [(m["id"], m["deleted"], m["body"]) for m in history] == [
            (gone["id"], True, None),
            (keep["id"], False, "keep"),
        ]
        preview = (await _list(client, who))[0]["last_message"]
        assert (preview["deleted"], preview["body"]) == (True, None)
    assert await _unread(client, b) == (1, 1)
    assert (await _list(client, b))[0]["unread_count"] == 1
    row = await db_session.get(Message, uuid.UUID(gone["id"]), populate_existing=True)
    assert row is not None and row.deleted_at is not None and row.body == "regret"
    assert [e.type for e in announced].count(events.EventType.MESSAGE_DELETED) == 1


async def _redis_replies() -> str:
    """Every saved reply in Redis, decoded."""
    redis = get_redis_client()
    found = []
    async for key in redis.scan_iter("idempotency:*"):
        raw = await redis.get(key)
        if raw is not None and not str(key).endswith(":lock"):
            found.append(base64.b64decode(json.loads(raw)["body_b64"]).decode())
    return " ".join(found)


async def test_deleting_a_message_removes_its_saved_send_reply_at_once(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, _, thread = await _thread(client, db_session)
    gone = (await _send(client, a, thread, "take this back", "key-gone")).json()
    await _send(client, a, thread, "leave this", "key-kept")
    # A retry under a newer sign-in saves a second copy, under another Redis key.
    # The reply is saved per Authorization header, which changes with every new sign-in token.
    header = a.headers["Authorization"].replace("Bearer", "bearer")
    again = Member(a.user_id, a.profile_id, a.name, {"Authorization": header})
    assert (await _send(client, again, thread, "take this back", "key-gone")).status_code == 201
    assert (await _redis_replies()).count("take this back") == 2

    r = await client.delete(f"{API}/messages/{gone['id']}", headers=a.headers)

    assert r.status_code == 204, r.text
    saved = await _redis_replies()
    assert "take this back" not in saved
    assert "leave this" in saved
    retry = await _send(client, a, thread, "take this back", "key-gone")
    assert (retry.status_code, retry.json()["id"]) == (201, gone["id"])
    assert (retry.json()["deleted"], retry.json()["body"]) == (True, None)
    assert await _count(db_session, Message) == 2


async def test_a_reply_saved_after_the_delete_is_removed_too(client: AsyncClient) -> None:
    """The delete can land between a send's commit and the saving of its reply."""
    redis = get_redis_client()
    await forget_replies("message:late")
    await redis.set("idempotency:late", "text")

    await idempotency._file_under_tag("message:late", "idempotency:late")

    assert await redis.get("idempotency:late") is None


async def test_a_message_can_still_be_deleted_in_a_read_only_thread(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, _, thread = await _thread(client, db_session)
    made = await _sent(client, a, thread)
    connection = await db_session.scalar(select(Connection))
    assert connection is not None
    connection.status = ConnectionStatus.REMOVED
    await db_session.flush()

    r = await client.delete(f"{API}/messages/{made['id']}", headers=a.headers)

    assert r.status_code == 204, r.text


# ---------------------------------------------------------------- reports


async def _report(client: AsyncClient, who: Member, message_id: str) -> Response:
    return await client.post(
        f"{API}/reports",
        json={"target_type": "message", "target_id": message_id, "reason": "abuse"},
        headers=who.headers,
    )


async def test_a_reported_message_can_be_reviewed_and_nothing_around_it(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    await _sent(client, b, thread, "context that stays private")
    bad = await _sent(client, a, thread, "something nasty")
    await _sent(client, a, thread, "more context that stays private")
    mod = await _member(db_session, "Moderator")
    await _grant(db_session, mod.user_id, Role.MODERATOR, None)
    # Deleting it quickly does not put it out of reach.
    await client.delete(f"{API}/messages/{bad['id']}", headers=a.headers)

    filed = await _report(client, b, bad["id"])
    assert filed.status_code == 201, filed.text
    report_id = filed.json()["id"]
    assert (await _report(client, b, bad["id"])).status_code == 409
    url = f"{API}/reports/{report_id}/message"

    r = await client.get(url, headers=mod.headers)

    assert r.status_code == 200, r.text
    seen = r.json()
    assert seen == {
        "report_id": report_id,
        "message_id": bad["id"],
        "body": "something nasty",
        "created_at": seen["created_at"],
        "deleted_at": seen["deleted_at"],
        "sender": {
            "user_id": str(a.user_id),
            "profile_id": str(a.profile_id),
            "full_name": "Amina Otieno",
            "account_status": "active",
        },
    }
    assert seen["deleted_at"] is not None
    assert "private" not in r.text and thread not in r.text
    assert (await _messages(client, mod, thread)).status_code == 404
    for member in (a, b):
        assert (await client.get(url, headers=member.headers)).status_code == 403

    entry = await db_session.scalar(
        select(AuditLogEntry).where(AuditLogEntry.action == "report.message_view")
    )
    assert entry is not None
    assert (entry.actor_user_id, str(entry.target_id)) == (mod.user_id, bad["id"])
    assert entry.context == {"report_id": report_id, "sender_user_id": str(a.user_id)}

    closed = await client.patch(
        f"{API}/reports/{report_id}", json={"status": "resolved"}, headers=mod.headers
    )
    assert closed.status_code == 200, closed.text
    review = await db_session.scalar(
        select(AuditLogEntry).where(AuditLogEntry.action == "report.review")
    )
    assert review is not None and review.context["reported_target_type"] == "message"
    after = await client.get(url, headers=mod.headers)
    assert (after.status_code, _code(after)) == (403, "report_closed")


async def test_you_cannot_report_your_own_or_a_missing_message(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, _, thread = await _thread(client, db_session)
    mine = await _sent(client, a, thread)

    assert (await _report(client, a, mine["id"])).status_code == 422
    assert (await _report(client, a, str(uuid.uuid4()))).status_code == 404


async def test_the_message_view_only_opens_message_reports(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b = await _member(db_session), await _member(db_session)
    mod = await _member(db_session)
    await _grant(db_session, mod.user_id, Role.MODERATOR, None)
    r = await client.post(
        f"{API}/reports",
        json={"target_type": "profile", "target_id": str(b.profile_id), "reason": "x"},
        headers=a.headers,
    )
    assert r.status_code == 201, r.text

    for report_id in (r.json()["id"], str(uuid.uuid4())):
        got = await client.get(f"{API}/reports/{report_id}/message", headers=mod.headers)
        assert got.status_code == 404, got.text


# ---------------------------------------------------------------- events and logs


async def test_each_change_is_announced_with_ids_only(
    client: AsyncClient, db_session: AsyncSession, announced: list[events.MessagingEvent]
) -> None:
    a, b, thread = await _thread(client, db_session)
    made = await _sent(client, a, thread, "hello")
    await _read(client, b, thread)
    await _read(client, b, thread)  # nothing new: nothing to announce
    await client.delete(f"{API}/messages/{made['id']}", headers=a.headers)

    assert [(e.type.value, e.actor_user_id) for e in announced] == [
        ("message.created", a.user_id),
        ("conversation.read", b.user_id),
        ("message.deleted", a.user_id),
    ]
    for event in announced:
        assert str(event.conversation_id) == thread
        assert str(event.message_id) == made["id"]
        assert set(event.member_ids) == {a.user_id, b.user_id}
        assert "hello" not in repr(event)


async def test_a_failing_subscriber_does_not_fail_the_request(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, _, thread = await _thread(client, db_session)

    async def _broken(db: AsyncSession, event: events.MessagingEvent) -> None:
        raise RuntimeError("redis is down")

    remove = events.subscribe(_broken)
    try:
        r = await _send(client, a, thread)
    finally:
        remove()

    assert r.status_code == 201, r.text
    assert await _count(db_session, Message) == 1


async def test_message_text_never_reaches_the_logs(
    client: AsyncClient,
    db_session: AsyncSession,
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    a, b, thread = await _thread(client, db_session)
    secret = f"secret-{uuid.uuid4().hex}"

    made = (await _send(client, a, thread, secret, "k")).json()
    await _send(client, a, thread, secret + "!", "k")
    await _send(client, a, thread, secret + "x" * 2000)
    await _messages(client, b, thread)
    await _list(client, b)
    await _report(client, b, made["id"])

    out, err = capfd.readouterr()
    assert "request_completed" in out + err + caplog.text, "the capture is not seeing the logs"
    assert secret not in out + err + caplog.text
    # And a database error does not print the values of the statement that failed.
    assert engine.sync_engine.hide_parameters is True
