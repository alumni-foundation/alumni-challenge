"""
Web Push: whose browsers are saved, who is notified and with what, and that none of it can
affect sending a message. No test talks to a real push service.
"""

import base64
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from pywebpush import WebPushException
from requests import Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.infrastructure import push as push_transport
from app.infrastructure.push import PushOutcome, WebPushSender
from app.infrastructure.redis import get_redis_client
from app.modules.connections.models import ConnectionStatus
from app.modules.identity import service as identity_service
from app.modules.identity.models import Session, User, UserStatus
from app.modules.identity.security import access_token_session_id
from app.modules.messaging.models import Message
from app.modules.push import notify, service
from app.modules.push.models import PushSubscription
from app.modules.push.schemas import is_push_endpoint
from tests.test_messaging import API, Member, _connect, _member, _send, _sent, _thread

SUBSCRIPTIONS = f"{API}/push/subscriptions"
SECRET_TEXT = "The password for the gate is mango-42"


@pytest.fixture
def push_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "test-public-key")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "test-private-key")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:test@example.com")
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


class FakeSender:
    def __init__(self, outcomes: dict[str, PushOutcome | Exception] | None = None) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.outcomes = outcomes or {}

    async def send(self, *, endpoint: str, p256dh: str, auth: str, payload: str) -> PushOutcome:
        self.sent.append((endpoint, json.loads(payload)))
        outcome = self.outcomes.get(endpoint, PushOutcome.SENT)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _browser(name: str | None = None, seed: int = 1) -> dict[str, Any]:
    return {
        "endpoint": f"https://fcm.googleapis.com/fcm/send/{name or uuid.uuid4().hex}",
        "keys": {"p256dh": _b64(b"\x04" + bytes([seed]) * 64), "auth": _b64(bytes([seed]) * 16)},
    }


async def _signed_in(db: AsyncSession, member: Member) -> tuple[uuid.UUID, dict[str, str]]:
    user = await db.get(User, member.user_id)
    assert user is not None
    access, _ = await identity_service.issue_token_pair(db, user=user)
    session_id = access_token_session_id(access)
    assert session_id is not None
    return session_id, {"Authorization": f"Bearer {access}"}


async def _subscribed(client: AsyncClient, db: AsyncSession, member: Member) -> str:
    _, headers = await _signed_in(db, member)
    browser = _browser()
    r = await client.post(SUBSCRIPTIONS, json=browser, headers=headers)
    assert r.status_code == 204, r.text
    return str(browser["endpoint"])


async def _rows(db: AsyncSession) -> list[PushSubscription]:
    stmt = select(PushSubscription).execution_options(populate_existing=True)
    return list((await db.scalars(stmt)).all())


async def _queued() -> list[bytes | str]:
    return list(await get_redis_client().zrange("arq:queue", 0, -1))


# ---------------------------------------------------------------- subscribing


async def test_subscribing_saves_the_browser_once(
    client: AsyncClient, db_session: AsyncSession, push_on: None
) -> None:
    member = await _member(db_session)
    sign_in, headers = await _signed_in(db_session, member)
    browser = _browser()

    for _ in range(2):
        r = await client.post(
            SUBSCRIPTIONS, json=browser, headers={**headers, "User-Agent": "Chrome on a phone"}
        )
        assert r.status_code == 204, r.text

    [row] = await _rows(db_session)
    assert (row.user_id, row.sign_in_id) == (member.user_id, sign_in)
    assert row.endpoint == browser["endpoint"]
    assert row.user_agent == "Chrome on a phone"


async def test_it_needs_a_sign_in(client: AsyncClient, db_session: AsyncSession) -> None:
    assert (await client.post(SUBSCRIPTIONS, json=_browser())).status_code == 401
    assert (await client.get(f"{API}/push/config")).status_code == 401


async def test_you_can_only_remove_your_own(
    client: AsyncClient, db_session: AsyncSession, push_on: None
) -> None:
    a, b = await _member(db_session, "Amina Otieno"), await _member(db_session, "Brian Mwangi")
    endpoint = await _subscribed(client, db_session, a)

    theirs = await client.post(
        f"{SUBSCRIPTIONS}/remove", json={"endpoint": endpoint}, headers=b.headers
    )
    assert theirs.status_code == 204
    assert len(await _rows(db_session)) == 1

    mine = await client.post(
        f"{SUBSCRIPTIONS}/remove", json={"endpoint": endpoint}, headers=a.headers
    )
    assert mine.status_code == 204
    assert await _rows(db_session) == []


async def test_a_browser_changes_hands_only_with_its_own_keys(
    client: AsyncClient, db_session: AsyncSession, push_on: None
) -> None:
    a, b = await _member(db_session, "Amina Otieno"), await _member(db_session, "Brian Mwangi")
    _, a_headers = await _signed_in(db_session, a)
    _, b_headers = await _signed_in(db_session, b)
    browser = _browser("shared", seed=1)
    assert (await client.post(SUBSCRIPTIONS, json=browser, headers=a_headers)).status_code == 204

    guessed = await client.post(SUBSCRIPTIONS, json=_browser("shared", 2), headers=b_headers)
    assert guessed.status_code == 409
    assert [r.user_id for r in await _rows(db_session)] == [a.user_id]

    same_browser = await client.post(SUBSCRIPTIONS, json=browser, headers=b_headers)
    assert same_browser.status_code == 204
    assert [r.user_id for r in await _rows(db_session)] == [b.user_id]


LONG_AGO = datetime(2025, 1, 1, tzinfo=UTC)


async def _dated(db: AsyncSession, endpoint: str, **times: datetime) -> None:
    stmt = update(PushSubscription).where(PushSubscription.endpoint == endpoint)
    await db.execute(stmt.values(**times))


async def _full(client: AsyncClient, db: AsyncSession, member: Member) -> list[str]:
    """As many browsers as are kept, created a day apart, oldest first."""
    endpoints = []
    for day in range(service.MAX_SUBSCRIPTIONS_PER_USER):
        endpoints.append(await _subscribed(client, db, member))
        await _dated(db, endpoints[-1], created_at=LONG_AGO + timedelta(days=day))
    return endpoints


async def test_only_a_few_browsers_are_kept(
    client: AsyncClient, db_session: AsyncSession, push_on: None
) -> None:
    member = await _member(db_session)
    endpoints = await _full(client, db_session, member)
    # The oldest of all is still being notified, so it is not the one to go.
    await _dated(db_session, endpoints[0], last_used_at=LONG_AGO + timedelta(days=100))

    first = await _subscribed(client, db_session, member)
    assert {r.endpoint for r in await _rows(db_session)} == {*endpoints, first} - {endpoints[1]}

    second = await _subscribed(client, db_session, member)
    assert {r.endpoint for r in await _rows(db_session)} == {*endpoints, first, second} - {
        endpoints[1],
        endpoints[2],
    }


async def test_among_notified_browsers_the_longest_quiet_one_goes(
    client: AsyncClient, db_session: AsyncSession, push_on: None
) -> None:
    member = await _member(db_session)
    endpoints = await _full(client, db_session, member)
    # Notified in the opposite order to creation: the newest has been quiet longest.
    for age, endpoint in enumerate(endpoints):
        await _dated(db_session, endpoint, last_used_at=LONG_AGO + timedelta(days=100 - age))

    new = await _subscribed(client, db_session, member)

    assert {r.endpoint for r in await _rows(db_session)} == {*endpoints[:-1], new}


async def test_a_tie_is_settled_the_same_way_every_time(
    client: AsyncClient, db_session: AsyncSession, push_on: None
) -> None:
    member = await _member(db_session)
    endpoints = await _full(client, db_session, member)
    for endpoint in endpoints:
        await _dated(db_session, endpoint, created_at=LONG_AGO)
    lowest = min(await _rows(db_session), key=lambda r: r.id).endpoint

    new = await _subscribed(client, db_session, member)

    assert {r.endpoint for r in await _rows(db_session)} == {*endpoints, new} - {lowest}


async def test_each_browser_gets_its_own_creation_time(
    client: AsyncClient, db_session: AsyncSession, push_on: None
) -> None:
    """Even inside one transaction, as here."""
    member = await _member(db_session)
    endpoints = [await _subscribed(client, db_session, member) for _ in range(3)]

    rows = sorted(await _rows(db_session), key=lambda r: r.created_at)

    assert [r.endpoint for r in rows] == endpoints
    assert len({r.created_at for r in rows}) == 3


@pytest.mark.parametrize(
    "url",
    [
        "http://fcm.googleapis.com/fcm/send/x",
        "https://localhost/x",
        "https://169.254.169.254/latest",
        "https://fcm.googleapis.com.evil.example/x",
        "https://evil.example/https://fcm.googleapis.com/",
        "https://user@fcm.googleapis.com/x",
        "https://evil.example\\@fcm.googleapis.com/x",
        "https://fcm.googleapis.com:8080/x",
        "https://evilpush.apple.com/x",
        "https://[::1]/x",
    ],
)
async def test_the_server_is_not_pointed_at_other_hosts(
    client: AsyncClient, db_session: AsyncSession, push_on: None, url: str
) -> None:
    member = await _member(db_session)
    _, headers = await _signed_in(db_session, member)

    r = await client.post(SUBSCRIPTIONS, json={**_browser(), "endpoint": url}, headers=headers)

    assert r.status_code == 422
    assert await _rows(db_session) == []


def test_the_browser_makers_services_are_accepted() -> None:
    for url in (
        "https://fcm.googleapis.com/fcm/send/abc:def",
        "https://updates.push.services.mozilla.com/wpush/v2/abc",
        "https://web.push.apple.com/abc",
        "https://wns2-par02p.notify.windows.com/w/?token=abc%3d",
    ):
        assert is_push_endpoint(url), url


# ---------------------------------------------------------------- queueing


async def test_a_new_message_queues_one_job_without_its_text(
    client: AsyncClient, db_session: AsyncSession, push_on: None
) -> None:
    a, _, thread = await _thread(client, db_session)
    key = uuid.uuid4().hex

    first = await _send(client, a, thread, SECRET_TEXT, key)
    assert first.status_code == 201
    await _send(client, a, thread, SECRET_TEXT, key)  # a retry

    assert await _queued() == [f"push:{first.json()['id']}"]


async def test_a_broken_queue_does_not_affect_sending(
    client: AsyncClient,
    db_session: AsyncSession,
    push_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(message_id: uuid.UUID) -> None:
        raise ConnectionError("queue is down")

    monkeypatch.setattr(notify, "_enqueue", broken)
    a, _, thread = await _thread(client, db_session)

    assert (await _send(client, a, thread)).status_code == 201


async def test_without_keys_push_is_off_and_nothing_fails(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    a, b, thread = await _thread(client, db_session)
    _, headers = await _signed_in(db_session, b)

    config = await client.get(f"{API}/push/config", headers=headers)
    assert config.json() == {"enabled": False, "public_key": None}
    refused = await client.post(SUBSCRIPTIONS, json=_browser(), headers=headers)
    assert refused.status_code == 409
    removed = await client.post(
        f"{SUBSCRIPTIONS}/remove", json={"endpoint": "https://x"}, headers=headers
    )
    assert removed.status_code == 204
    assert (await _send(client, a, thread)).status_code == 201
    assert await _queued() == []
    assert push_transport.build_sender(get_settings()) is None


@pytest.mark.parametrize(
    ("public", "private", "subject", "on"),
    [
        ("pub", "priv", "mailto:a@example.com", True),
        ("pub", "priv", "https://example.com", True),
        ("pub", "priv", "a@example.com", False),
        ("pub", "", "mailto:a@example.com", False),
        ("  ", "priv", "mailto:a@example.com", False),
    ],
)
def test_push_needs_all_three_settings(public: str, private: str, subject: str, on: bool) -> None:
    settings = Settings(vapid_public_key=public, vapid_private_key=private, vapid_subject=subject)

    assert settings.push_enabled is on


# ---------------------------------------------------------------- who is told what


async def test_only_the_recipient_is_told_and_never_the_text(
    client: AsyncClient, db_session: AsyncSession, push_on: None
) -> None:
    a, b, thread = await _thread(client, db_session)
    stranger = await _member(db_session, "Carol Njeri")
    await _subscribed(client, db_session, a)
    theirs = {await _subscribed(client, db_session, b) for _ in range(2)}
    await _subscribed(client, db_session, stranger)
    message = await _sent(client, a, thread, SECRET_TEXT)
    sender = FakeSender()

    assert await service.notify_new_message(db_session, uuid.UUID(message["id"]), sender) == 2

    assert {endpoint for endpoint, _ in sender.sent} == theirs
    for _, payload in sender.sent:
        assert payload == {"body": "New message from Amina", "conversation_id": thread}
    assert "mango" not in json.dumps(sender.sent)
    notified = {r.endpoint for r in await _rows(db_session) if r.last_used_at is not None}
    assert notified == theirs


@pytest.mark.parametrize(
    "change", ["blocked_by_recipient", "blocked_by_sender", "ended", "suspended", "deleted"]
)
async def test_nothing_is_sent_once_the_thread_is_read_only(
    client: AsyncClient, db_session: AsyncSession, push_on: None, change: str
) -> None:
    a = await _member(db_session, "Amina Otieno")
    b = await _member(db_session, "Brian Mwangi")
    connection = await _connect(db_session, a, b)
    r = await client.post(
        f"{API}/conversations", json={"user_id": str(b.user_id)}, headers=a.headers
    )
    message = await _sent(client, a, r.json()["id"])
    await _subscribed(client, db_session, b)

    # After the message was accepted, before the worker got to it.
    if change.startswith("blocked"):
        connection.status = ConnectionStatus.BLOCKED
        connection.blocked_by = b.user_id if change == "blocked_by_recipient" else a.user_id
    elif change == "ended":
        await db_session.delete(connection)
    elif change == "suspended":
        user = await db_session.get(User, a.user_id)
        assert user is not None
        user.status = UserStatus.SUSPENDED
    else:
        row = await db_session.get(Message, uuid.UUID(message["id"]))
        assert row is not None
        row.deleted_at = row.created_at
    await db_session.flush()
    sender = FakeSender()

    assert await service.notify_new_message(db_session, uuid.UUID(message["id"]), sender) == 0
    assert sender.sent == []


async def test_dead_subscriptions_are_removed_and_failures_kept(
    client: AsyncClient, db_session: AsyncSession, push_on: None
) -> None:
    a, b, thread = await _thread(client, db_session)
    ok, gone, failed, crashed = [await _subscribed(client, db_session, b) for _ in range(4)]
    message = await _sent(client, a, thread)
    sender = FakeSender(
        {gone: PushOutcome.GONE, failed: PushOutcome.FAILED, crashed: RuntimeError("boom")}
    )

    assert await service.notify_new_message(db_session, uuid.UUID(message["id"]), sender) == 1

    assert {r.endpoint for r in await _rows(db_session)} == {ok, failed, crashed}


async def test_signing_out_stops_notifications_but_a_refresh_does_not(
    client: AsyncClient, db_session: AsyncSession, push_on: None
) -> None:
    a, b, thread = await _thread(client, db_session)
    user = await db_session.get(User, b.user_id)
    assert user is not None

    access, refresh = await identity_service.issue_token_pair(db_session, user=user)
    headers = {"Authorization": f"Bearer {access}"}
    kept = _browser()
    assert (await client.post(SUBSCRIPTIONS, json=kept, headers=headers)).status_code == 204
    await identity_service.refresh_token_pair(db_session, refresh_token=refresh)

    session_id, other_headers = await _signed_in(db_session, b)
    ended = _browser()
    assert (await client.post(SUBSCRIPTIONS, json=ended, headers=other_headers)).status_code == 204
    await identity_service.revoke_session(db_session, user_id=b.user_id, session_id=session_id)

    message = await _sent(client, a, thread)
    sender = FakeSender()
    await service.notify_new_message(db_session, uuid.UUID(message["id"]), sender)

    assert [endpoint for endpoint, _ in sender.sent] == [kept["endpoint"]]
    assert [r.endpoint for r in await _rows(db_session)] == [kept["endpoint"]]
    # An ended sign-in cannot subscribe again either.
    session = await db_session.get(Session, session_id)
    assert session is not None and session.revoked_at is not None
    again = await client.post(SUBSCRIPTIONS, json=_browser(), headers=other_headers)
    assert again.status_code == 401


async def test_deleting_the_account_removes_its_subscriptions(
    client: AsyncClient, db_session: AsyncSession, push_on: None
) -> None:
    member = await _member(db_session)
    await _subscribed(client, db_session, member)

    r = await client.post(
        f"{API}/auth/me/delete", json={"password": "correct-horse-battery"}, headers=member.headers
    )

    assert r.status_code < 300, r.text
    assert await _rows(db_session) == []


# ---------------------------------------------------------------- the transport


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (404, PushOutcome.GONE),
        (410, PushOutcome.GONE),
        (429, PushOutcome.FAILED),
        (500, PushOutcome.FAILED),
    ],
)
async def test_the_push_services_answer_decides_what_happens(
    monkeypatch: pytest.MonkeyPatch, status: int, outcome: PushOutcome
) -> None:
    def refuse(**kwargs: Any) -> None:
        response = Response()
        response.status_code = status
        raise WebPushException("refused", response=response)

    monkeypatch.setattr(push_transport, "webpush", refuse)
    sender = WebPushSender(private_key="k", subject="mailto:a@example.com")

    result = await sender.send(endpoint="https://x", p256dh="p", auth="a", payload="{}")

    assert result == outcome


async def test_a_real_key_pair_signs_and_encrypts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command's keys work with the library: only the network call is replaced."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from requests import Session as HttpSession

    from app.cli import _generate_vapid_keys

    _generate_vapid_keys()
    keys = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())
    browser_key = ec.generate_private_key(ec.SECP256R1()).public_key()
    p256dh = browser_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    posted: dict[str, Any] = {}

    def post(self: HttpSession, url: str, **kwargs: Any) -> Response:
        posted.update(kwargs, url=url)
        response = Response()
        response.status_code = 201
        return response

    monkeypatch.setattr(HttpSession, "post", post)
    sender = WebPushSender(private_key=keys["VAPID_PRIVATE_KEY"], subject="mailto:a@example.com")

    result = await sender.send(
        endpoint="https://fcm.googleapis.com/fcm/send/x",
        p256dh=_b64(p256dh),
        auth=_b64(b"s" * 16),
        payload=json.dumps({"body": "New message from Amina"}),
    )

    assert result == PushOutcome.SENT
    assert keys["VAPID_PUBLIC_KEY"] in posted["headers"]["authorization"]
    assert b"Amina" not in posted["data"]
