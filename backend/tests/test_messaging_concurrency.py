"""
Messaging under real concurrency, and the migration both ways.

Like test_bookings_concurrency.py, these do NOT use the per-test rollback session: every request
gets its own connection and really commits, so the database's constraints and locks are what is
being tested. The users made here are tagged and removed afterwards, which takes their
conversations, messages and connections with them.
"""

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.infrastructure.database.session import get_db_session
from app.main import app
from app.modules.connections.models import Connection, ConnectionStatus
from app.modules.identity.models import User
from app.modules.identity.security import create_access_token
from app.modules.messaging import events, service
from app.modules.messaging.models import Conversation, ConversationMember, Message
from tests.conftest import BACKEND_DIR

API = "/api/v1"
PREFIX = "msgc-"
BEFORE_MESSAGING = "88f2df2f6be6"
ROUNDS = 5


@dataclass
class Person:
    user_id: uuid.UUID
    headers: dict[str, str]


class World:
    def __init__(self, factory: async_sessionmaker[AsyncSession], client: AsyncClient) -> None:
        self.factory = factory
        self.client = client
        self.tag = f"{PREFIX}{uuid.uuid4().hex[:10]}"
        self._n = 0

    async def connected_pair(self) -> tuple[Person, Person]:
        async with self.factory() as db:
            users = []
            for _ in range(2):
                self._n += 1
                user = User(email=f"{self.tag}-{self._n}@example.com", password_hash="unused")
                db.add(user)
                users.append(user)
            await db.flush()
            db.add(
                Connection(
                    requester_id=users[0].id,
                    addressee_id=users[1].id,
                    status=ConnectionStatus.ACCEPTED,
                )
            )
            await db.commit()
        a, b = (
            Person(u.id, {"Authorization": f"Bearer {create_access_token(u.id)}"}) for u in users
        )
        return a, b

    async def thread(self) -> tuple[Person, Person, uuid.UUID]:
        a, b = await self.connected_pair()
        r = await self.client.post(
            f"{API}/conversations", json={"user_id": str(b.user_id)}, headers=a.headers
        )
        assert r.status_code == 201, r.text
        return a, b, uuid.UUID(r.json()["id"])


async def _purge(db: AsyncSession, tag: str) -> None:
    await db.execute(text("DELETE FROM users WHERE email LIKE :em"), {"em": f"{tag}%@example.com"})


@pytest.fixture
async def world() -> AsyncGenerator[World, None]:
    engine = create_async_engine(str(get_settings().database_url), pool_size=20, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _session() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as db:
            yield db

    app.dependency_overrides[get_db_session] = _session
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        w = World(factory, client)
        async with factory() as db:
            await _purge(db, PREFIX)  # leftovers from a crashed earlier run
            await db.commit()
        try:
            yield w
        finally:
            async with factory() as db:
                await _purge(db, w.tag)
                await db.commit()
    app.dependency_overrides.clear()
    await engine.dispose()


async def test_a_pair_gets_one_conversation_however_many_open_it_at_once(world: World) -> None:
    for _ in range(ROUNDS):
        a, b = await world.connected_pair()
        calls = [
            world.client.post(
                f"{API}/conversations", json={"user_id": str(other.user_id)}, headers=who.headers
            )
            for who, other in [(a, b), (b, a)] * 4
        ]

        results = await asyncio.gather(*calls)

        assert sorted(r.status_code for r in results) == [200] * 7 + [201], [
            r.text for r in results
        ]
        assert len({r.json()["id"] for r in results}) == 1
        thread = uuid.UUID(results[0].json()["id"])
        async with world.factory() as db:
            pair = await db.scalar(
                select(func.count())
                .select_from(Conversation)
                .where(
                    Conversation.user_a_id.in_((a.user_id, b.user_id)),
                    Conversation.user_b_id.in_((a.user_id, b.user_id)),
                )
            )
            members = list(
                await db.scalars(
                    select(ConversationMember).where(ConversationMember.conversation_id == thread)
                )
            )
        assert pair == 1
        assert len(members) == 2
        # Both asked for it, so it is in both lists.
        assert [m.hidden for m in members] == [False, False]


async def _send_directly(
    world: World, sender: Person, thread: uuid.UUID, body: str, key: str
) -> uuid.UUID:
    """The service on its own connection: past the middleware's lock, onto the database's."""
    async with world.factory() as db:
        message, _ = await service.send_message(
            db, sender.user_id, thread, body=body, idempotency_key=key
        )
        await db.commit()
        return message.id


async def test_the_same_key_sent_at_once_writes_one_message(world: World) -> None:
    a, _, thread = await world.thread()
    for round_ in range(ROUNDS):
        ids = await asyncio.gather(
            *(_send_directly(world, a, thread, "once", f"key-{round_}") for _ in range(3))
        )
        assert len(set(ids)) == 1
    async with world.factory() as db:
        count = await db.scalar(
            select(func.count()).select_from(Message).where(Message.conversation_id == thread)
        )
    assert count == ROUNDS


async def test_messages_sent_at_once_are_all_kept_in_one_clear_order(world: World) -> None:
    a, b, thread = await world.thread()

    results = await asyncio.gather(
        *(
            world.client.post(
                f"{API}/conversations/{thread}/messages",
                json={"body": f"m{i}"},
                headers={**(a if i % 2 else b).headers, "Idempotency-Key": uuid.uuid4().hex},
            )
            for i in range(16)
        )
    )

    assert [r.status_code for r in results] == [201] * 16, [r.text for r in results]
    async with world.factory() as db:
        times = list(
            await db.scalars(select(Message.created_at).where(Message.conversation_id == thread))
        )
        conversation = await db.get(Conversation, thread)
    assert len(set(times)) == 16
    assert conversation is not None and conversation.last_activity_at == max(times)

    seen: list[str] = []
    query = "?limit=3"
    while True:
        page = (
            await world.client.get(
                f"{API}/conversations/{thread}/messages{query}", headers=a.headers
            )
        ).json()
        seen += [m["id"] for m in page]
        if len(page) < 3:
            break
        query = f"?limit=3&before={page[-1]['id']}"
    assert sorted(seen) == sorted(r.json()["id"] for r in results)


async def test_a_change_is_committed_before_it_is_announced(world: World) -> None:
    a, b, thread = await world.thread()
    seen_by_another_connection: list[tuple[str, bool]] = []

    async def _look(_: AsyncSession, event: events.MessagingEvent) -> None:
        async with world.factory() as db:
            message = await db.get(Message, event.message_id)
        done = (
            message is not None
            and {
                events.EventType.MESSAGE_CREATED: True,
                events.EventType.CONVERSATION_READ: message.read_at is not None,
                events.EventType.MESSAGE_DELETED: message.deleted_at is not None,
            }[event.type]
        )
        seen_by_another_connection.append((event.type.value, done))

    remove = events.subscribe(_look)
    try:
        sent = await world.client.post(
            f"{API}/conversations/{thread}/messages",
            json={"body": "hi"},
            headers={**a.headers, "Idempotency-Key": uuid.uuid4().hex},
        )
        await world.client.post(f"{API}/conversations/{thread}/read", headers=b.headers)
        await world.client.delete(f"{API}/messages/{sent.json()['id']}", headers=a.headers)
    finally:
        remove()

    assert seen_by_another_connection == [
        ("message.created", True),
        ("conversation.read", True),
        ("message.deleted", True),
    ]


async def test_a_block_made_while_sending_waits_for_the_send(world: World) -> None:
    """The send holds the connection row until it commits, so the block cannot slip in between
    the permission check and the write."""
    a, b, thread = await world.thread()
    async with world.factory() as sending:
        await service.send_message(
            sending, a.user_id, thread, body="in flight", idempotency_key="k"
        )
        block = asyncio.create_task(
            world.client.post(
                f"{API}/connections/block", json={"user_id": str(a.user_id)}, headers=b.headers
            )
        )
        done, _ = await asyncio.wait({block}, timeout=0.5)
        assert not done, "the block did not wait for the send in progress"
        await sending.commit()
    assert (await block).status_code == 201

    after = await world.client.post(
        f"{API}/conversations/{thread}/messages",
        json={"body": "too late"},
        headers={**a.headers, "Idempotency-Key": uuid.uuid4().hex},
    )
    assert after.status_code == 403, after.text


async def test_the_migration_goes_up_down_and_up_again() -> None:
    """On a database of its own, so no other test's tables are pulled from under it."""
    parts = urlsplit(str(get_settings().database_url))
    name = f"{parts.path.lstrip('/')}_migration_{uuid.uuid4().hex[:8]}_test"
    url = urlunsplit(parts._replace(path=f"/{name}"))
    admin_dsn = urlunsplit(parts._replace(scheme="postgresql", path="/postgres"))
    plain = urlunsplit(parts._replace(scheme="postgresql", path=f"/{name}"))
    tables = {"conversations", "conversation_members", "messages"}

    async def _alembic(*args: str) -> None:
        await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "alembic", *args],
            cwd=BACKEND_DIR,
            env={**os.environ, "DATABASE_URL": url},
            check=True,
            capture_output=True,
        )

    async def _present() -> set[str]:
        conn = await asyncpg.connect(plain)
        try:
            rows = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        finally:
            await conn.close()
        return tables & {r["tablename"] for r in rows}

    admin = await asyncpg.connect(admin_dsn)
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        try:
            await _alembic("upgrade", "head")
            assert await _present() == tables
            await _alembic("downgrade", BEFORE_MESSAGING)
            assert await _present() == set()
            await _alembic("upgrade", "head")
            assert await _present() == tables
            await _alembic("check")
        finally:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await admin.close()
